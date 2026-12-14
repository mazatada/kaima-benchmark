"""Real migration and backward compatible ingest identity tests."""

import hashlib
import json
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from kaima import IdempotencyConflict, InvalidInput
from kaima.ingest import SourceRefConflict
from test_ingest import db, setup, ingest, rows, counts, ROOT, HISTORY


pytestmark = pytest.mark.integration


def test_source_ref_retry_and_explicit_conflicts(setup):
    receipt = ingest(setup, source_ref="past.txt")
    assert ingest(setup, source_ref="past.txt") == receipt
    for ref in (None, "different.txt"):
        with pytest.raises(IdempotencyConflict, match="source_ref"):
            ingest(setup, source_ref=ref)
    with pytest.raises(SourceRefConflict):
        ingest(setup, source_ref="past.txt", idempotency_key="another-key")
    assert counts(setup) == (1, 1, 1)
    assert rows(setup, "SELECT source_ref FROM artifacts") == [("past.txt",)]
    payload = rows(setup, "SELECT payload FROM events")[0][0]
    assert set(payload) == {"artifact_id", "digest", "byte_length"}
    assert len(list(setup.root.rglob(receipt.digest))) == 1


def test_source_ref_is_not_inferred_and_unique_only_within_scope(setup):
    ingest(setup)
    ingest(setup, idempotency_key="another-null")
    with pytest.raises(IdempotencyConflict):
        ingest(setup, source_ref="past.txt")
    ingest(setup, source_ref="logical.txt", idempotency_key="named")
    ingest(setup, scope="beta", source_ref="logical.txt", idempotency_key="named")
    assert rows(setup, "SELECT count(*) FROM artifacts WHERE source_ref IS NULL") == [(2,)]
    with pytest.raises(psycopg.errors.UniqueViolation):
        rows(setup, "UPDATE artifacts SET source_ref='logical.txt' WHERE source_ref IS NULL")


@pytest.mark.parametrize("ref", ["/tmp/source", "C:\\secret", "../past.txt", "dir/past.txt", "", ".", "..", "line\nbreak", 123, "a" * 256])
def test_invalid_source_ref_is_not_an_os_path(setup, ref):
    with pytest.raises(InvalidInput):
        ingest(setup, source_ref=ref)
    assert counts(setup) == (0, 0, 0)


@pytest.mark.parametrize("db", [2], indirect=True)
def test_migration_003_preserves_existing_receipt_algorithm_and_null_refs(setup):
    body = (HISTORY / "past.txt").read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    old_request_digest = hashlib.sha256(json.dumps(
        [digest, len(body), "text/plain", "internal"], separators=(",", ":"),
    ).encode()).hexdigest()
    artifact_id, event_id = uuid4(), uuid4()
    locator = setup.api._store.put("alpha", body, digest)
    with psycopg.connect(setup.dsn) as conn:
        conn.execute(
            "INSERT INTO events VALUES (%s,'alpha',1,1,'artifact.registered',1,DEFAULT,'alice',%s)",
            (event_id, Jsonb({"artifact_id": str(artifact_id), "digest": digest, "byte_length": len(body)})),
        )
        conn.execute(
            "INSERT INTO artifacts (artifact_id,scope_id,digest,byte_length,media_type,classification,"
            "storage_locator,created_by_event) VALUES (%s,'alpha',%s,%s,'text/plain','internal',%s,%s)",
            (artifact_id, digest, len(body), locator, event_id),
        )
        conn.execute(
            "INSERT INTO idempotency_receipts VALUES ('alice','alpha','artifact.ingest','request-1',%s,%s,%s)",
            (old_request_digest, artifact_id, event_id),
        )
        conn.execute("UPDATE scopes SET head_sequence=1 WHERE scope_id='alpha'")
        conn.execute((ROOT / "migrations/003_context.sql").read_text())
    assert rows(setup, "SELECT source_ref FROM artifacts") == [(None,)]
    assert ingest(setup).artifact_id == artifact_id
    assert counts(setup) == (1, 1, 1)
    with pytest.raises(IdempotencyConflict):
        ingest(setup, source_ref="past.txt")
    assert rows(setup, "SELECT request_digest FROM idempotency_receipts") == [(old_request_digest,)]
    assert rows(setup, "SELECT action FROM permissions WHERE action='context.retrieve'") == []
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("INSERT INTO permissions VALUES ('alice','alpha','context.retrieve')")
