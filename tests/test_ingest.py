"""Task 3 acceptance against real PostgreSQL, with a new schema for each test."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg import sql
import pytest

from kaima import (
    AccessDenied, IdempotencyConflict, Ingestor, InvalidInput,
    SecretRejected, StorageError,
)
from kaima.ingest import read_source


ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "fixtures/correction/history"
pytestmark = pytest.mark.integration


@pytest.fixture
def db(request):
    base_dsn = os.environ.get("KAIMA_TEST_DSN")
    if not base_dsn:
        pytest.skip("Real PostgreSQL required: run .venv/bin/python scripts/test_postgres.py")
    config = conninfo_to_dict(base_dsn)
    # Never apply migrations or cleanup against another project's database.
    if config.get("dbname") != "kaima_task3_test" or config.get("host") != "127.0.0.1":
        pytest.fail("Integration tests require the isolated local kaima_task3_test database")
    schema = "kaima_test_" + uuid4().hex
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {} ").format(sql.Identifier(schema)))
        try:
            dsn = make_conninfo(base_dsn, options=f"-c search_path={schema}")
            with psycopg.connect(dsn) as conn:
                for migration in sorted((ROOT / "migrations").glob("*.sql"))[:getattr(request, "param", 4)]:
                    conn.execute(migration.read_text())
                conn.execute("INSERT INTO scopes (scope_id) VALUES ('alpha'), ('beta')")
                conn.execute("INSERT INTO principals VALUES ('alice'), ('bob'), ('outsider')")
                conn.execute(
                    "INSERT INTO permissions VALUES "
                    "('alice', 'alpha', 'artifact.ingest'), "
                    "('alice', 'beta', 'artifact.ingest'), "
                    "('bob', 'alpha', 'artifact.ingest')"
                )
            yield dsn
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def setup(db, tmp_path):
    root = tmp_path / "cas"
    api = Ingestor(dsn=db, data_root=root)
    return SimpleNamespace(dsn=db, root=root, api=api, tmp=tmp_path)


def ingest(setup, **overrides):
    args = dict(
        principal="alice", scope="alpha", source_path=HISTORY / "past.txt",
        media_type="text/plain", classification="internal", idempotency_key="request-1",
    )
    args.update(overrides)
    return setup.api.ingest(**args)


def rows(setup, query, params=()):
    with psycopg.connect(setup.dsn) as conn:
        return conn.execute(query, params).fetchall()


def counts(setup):
    return tuple(rows(setup, f"SELECT count(*) FROM {table}")[0][0]
                 for table in ("artifacts", "events", "idempotency_receipts"))


def blob_path(setup, receipt):
    locator = rows(setup, "SELECT storage_locator FROM artifacts WHERE artifact_id = %s",
                   (receipt.artifact_id,))[0][0]
    return setup.root / locator


def test_fixture_artifacts_and_actual_events_are_committed(setup):
    for sequence, name in enumerate(("past.txt", "correction.txt", "history_manifest.json"), 1):
        source = HISTORY / name
        media = "application/json" if name.endswith(".json") else "text/plain"
        receipt = ingest(setup, source_path=source, media_type=media, idempotency_key=name)
        # These queries use new connections: no uncommitted success can pass.
        assert receipt.scope_id == "alpha"
        assert receipt.sequence == sequence
        assert receipt.digest == hashlib.sha256(source.read_bytes()).hexdigest()
        assert receipt.byte_length == source.stat().st_size
        assert "storage_locator" not in asdict(receipt)
        blob = blob_path(setup, receipt)
        assert blob.read_bytes() == source.read_bytes()
        assert blob.relative_to(setup.root).as_posix() == (
            f"projects/alpha/artifacts/sha256/{receipt.digest[:2]}/{receipt.digest[2:4]}/{receipt.digest}"
        )
        assert rows(setup,
            "SELECT e.type, e.actor_id, e.envelope_version, e.schema_version, e.payload, "
            "a.media_type, a.classification FROM artifacts a JOIN events e "
            "ON e.event_id = a.created_by_event AND e.scope_id = a.scope_id "
            "WHERE a.artifact_id = %s", (receipt.artifact_id,),
        ) == [("artifact.registered", "alice", 1, 1, {
            "artifact_id": str(receipt.artifact_id), "digest": receipt.digest,
            "byte_length": receipt.byte_length,
        }, media, "internal")]
    assert counts(setup) == (3, 3, 3)
    assert not list(setup.root.rglob(".tmp-*"))


def test_identical_content_is_physically_separate_between_projects(setup):
    alpha = ingest(setup)
    beta = ingest(setup, scope="beta")
    assert alpha.digest == beta.digest
    assert alpha.artifact_id != beta.artifact_id
    first, second = blob_path(setup, alpha), blob_path(setup, beta)
    assert not os.path.samefile(first, second)
    assert first.stat().st_nlink == second.stat().st_nlink == 1
    assert alpha.sequence == beta.sequence == 1


@pytest.mark.parametrize("overrides", [
    {"principal": "outsider"}, {"principal": "unknown"},
    {"principal": "bob", "scope": "beta"}, {"scope": "unknown"},
])
def test_default_deny_before_cas_write(setup, overrides):
    with pytest.raises(AccessDenied):
        ingest(setup, **overrides)
    assert counts(setup) == (0, 0, 0)
    assert not setup.root.exists()


def test_unauthorized_request_does_not_read_source(setup, monkeypatch):
    source = setup.tmp / "secret.txt"
    source.write_bytes(b"KAIMA_TEST_SECRET=synthetic-test-only-value")
    read_spy = Mock(wraps=read_source)
    monkeypatch.setattr("kaima.ingest.read_source", read_spy)

    with pytest.raises(AccessDenied):
        ingest(setup, principal="outsider", source_path=source)

    read_spy.assert_not_called()
    assert counts(setup) == (0, 0, 0)
    assert not setup.root.exists()


def test_retry_is_same_logical_receipt_and_rechecks_access(setup):
    first = ingest(setup)
    copy = setup.tmp / "same-bytes.txt"
    copy.write_bytes((HISTORY / "past.txt").read_bytes())
    assert ingest(setup, source_path=copy) == first
    assert counts(setup) == (1, 1, 1)
    rows(setup, "DELETE FROM permissions WHERE principal_id = 'alice' AND scope_id = 'alpha' RETURNING 1")
    with pytest.raises(AccessDenied):
        ingest(setup)
    assert counts(setup) == (1, 1, 1)


@pytest.mark.parametrize("overrides", [
    {"source_path": HISTORY / "correction.txt"}, {"media_type": "application/octet-stream"},
])
def test_idempotency_conflict_rejects_content_or_metadata_change(setup, overrides):
    ingest(setup)
    with pytest.raises(IdempotencyConflict):
        ingest(setup, **overrides)
    assert counts(setup) == (1, 1, 1)
    assert len([path for path in setup.root.rglob("*") if path.is_file()]) == 1


def test_idempotency_key_is_bound_to_principal(setup):
    first = ingest(setup)
    second = ingest(setup, principal="bob")
    assert first.artifact_id != second.artifact_id
    assert counts(setup) == (2, 2, 2)
    assert blob_path(setup, first) == blob_path(setup, second)


def test_concurrent_retries_and_new_requests_serialize_within_scope(setup):
    with ThreadPoolExecutor(max_workers=4) as pool:
        retries = list(pool.map(lambda _: ingest(setup), range(6)))
        unique = list(pool.map(lambda i: ingest(setup, idempotency_key=f"next-{i}"), range(6)))
    assert all(receipt == retries[0] for receipt in retries)
    assert sorted(receipt.sequence for receipt in unique) == list(range(2, 8))
    assert counts(setup) == (7, 7, 7)
    assert rows(setup, "SELECT head_sequence FROM scopes WHERE scope_id = 'alpha'") == [(7,)]


@pytest.mark.parametrize("kind", ["symlink", "parent_symlink", "directory", "fifo", "oversize"])
def test_non_regular_or_symlink_sources_are_rejected(setup, kind):
    path = setup.tmp / "source"
    if kind == "symlink":
        path.symlink_to(HISTORY / "past.txt")
    elif kind == "parent_symlink":
        path.symlink_to(HISTORY, target_is_directory=True)
        path = path / "past.txt"
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        with path.open("wb") as stream:
            stream.truncate(8 * 1024 * 1024 + 1)
    with pytest.raises(InvalidInput):
        ingest(setup, source_path=path)
    assert counts(setup) == (0, 0, 0)
    assert not setup.root.exists()


@pytest.mark.parametrize("overrides", [
    {"scope": "../beta"}, {"source_path": "relative.txt"},
    {"classification": "secret"}, {"idempotency_key": ""}, {"media_type": "invalid"},
])
def test_invalid_request_is_rejected(setup, overrides):
    with pytest.raises(InvalidInput):
        ingest(setup, **overrides)
    assert counts(setup) == (0, 0, 0)
    assert not setup.root.exists()


@pytest.mark.parametrize("body", [
    b"KAIMA_TEST_SECRET=synthetic-test-only-value", b"-----BEGIN RSA PRIVATE KEY-----\nfixture",
])
def test_obvious_secret_is_never_registered_or_written(setup, body):
    source = setup.tmp / "secret.txt"
    source.write_bytes(body)
    with pytest.raises(SecretRejected) as error:
        ingest(setup, source_path=source)
    assert "synthetic-test-only-value" not in str(error.value)
    assert counts(setup) == (0, 0, 0)
    assert not setup.root.exists()


@pytest.mark.parametrize("kind", ["blocked_root", "symlink_directory"])
def test_cas_write_failure_has_no_receipt_or_db_records(setup, kind):
    if kind == "blocked_root":
        setup.root.write_text("not a directory")
    else:
        outside = setup.tmp / "outside"
        outside.mkdir()
        setup.root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageError):
        ingest(setup)
    assert counts(setup) == (0, 0, 0)
    assert rows(setup, "SELECT head_sequence FROM scopes WHERE scope_id = 'alpha'") == [(0,)]
    if kind == "symlink_directory":
        assert list(outside.iterdir()) == []


@pytest.mark.parametrize("kind", ["corrupt", "missing", "symlink"])
def test_retry_fails_closed_when_registered_blob_is_damaged(setup, kind):
    receipt = ingest(setup)
    path = blob_path(setup, receipt)
    path.unlink()
    if kind == "corrupt":
        path.write_bytes(b"corrupt")
    elif kind == "symlink":
        path.symlink_to(HISTORY / "past.txt")
    with pytest.raises(StorageError):
        ingest(setup)
    assert counts(setup) == (1, 1, 1)


def test_new_request_does_not_overwrite_corrupt_existing_cas(setup):
    receipt = ingest(setup)
    path = blob_path(setup, receipt)
    path.write_bytes(b"corrupt")
    with pytest.raises(StorageError):
        ingest(setup, idempotency_key="new-key")
    assert path.read_bytes() == b"corrupt"
    assert counts(setup) == (1, 1, 1)
    assert not list(setup.root.rglob(".tmp-*"))


def test_commit_failure_rolls_back_all_db_rows_and_sequence_then_retry_succeeds(setup):
    # A real deferred PG trigger fails at COMMIT, after all ingest SQL ran.
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("""
            CREATE FUNCTION fail_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected commit failure'; END; $$;
            CREATE CONSTRAINT TRIGGER injected_commit_failure AFTER INSERT ON artifacts
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail_commit();
        """)
    with pytest.raises(StorageError):
        ingest(setup)
    assert counts(setup) == (0, 0, 0)
    assert rows(setup, "SELECT head_sequence FROM scopes WHERE scope_id = 'alpha'") == [(0,)]
    orphans = [path for path in setup.root.rglob("*") if path.is_file()]
    assert len(orphans) == 1
    assert orphans[0].read_bytes() == (HISTORY / "past.txt").read_bytes()
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("DROP TRIGGER injected_commit_failure ON artifacts")
    receipt = ingest(setup)
    assert receipt.sequence == 1
    assert counts(setup) == (1, 1, 1)
    assert blob_path(setup, receipt) == orphans[0]


@pytest.mark.parametrize("statement", [
    "UPDATE events SET actor_id = 'bob'", "DELETE FROM events", "TRUNCATE events CASCADE",
])
def test_event_ledger_rejects_mutation(setup, statement):
    ingest(setup)
    with psycopg.connect(setup.dsn) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute(statement)
    assert counts(setup) == (1, 1, 1)
