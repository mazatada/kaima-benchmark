"""Projection policy/integrity tests use real PG; one test also uses real OpenViking."""

import hashlib
import os
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from kaima import AccessDenied, InvalidInput, StorageError
from kaima.projection import ProjectionApplication, ProjectionConflict, ProjectionFailed
from test_ingest import db, setup, ingest, rows, counts, blob_path, ROOT, HISTORY


pytestmark = pytest.mark.integration


class FakeAdapter:
    """Failure injection at the provider boundary; never a substitute for live acceptance."""
    provider = "openviking"
    sdk_version = "test-double"

    def __init__(self):
        self.calls = []
        self.paths = []
        self.tasks = {}
        self.fail_at = None
        self.timeout_once = False
        self.version = "unknown"

    def server_version(self):
        return self.version

    def recipe(self, server_version):
        return {"provider": self.provider, "server_version": server_version,
                "sdk_version": self.sdk_version, "processing_mode": "vectors_only"}

    def submit(self, path, uri):
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        self.paths.append(path)
        self.calls.append((uri, path.read_bytes()))
        if len(self.calls) == self.fail_at:
            raise RuntimeError("synthetic provider failure: never persist this payload")
        task_id = str(uuid4())
        self.tasks[task_id] = {"task_id": task_id, "status": "completed"}
        return task_id

    def task(self, task_id):
        return self.tasks[task_id]

    def confirm(self, uri):
        assert any(target == uri for target, _ in self.calls)

    def wait(self, task_id, uri, on_status):
        on_status("processing")
        if self.timeout_once:
            self.timeout_once = False
            raise TimeoutError("injected provider timeout")
        self.confirm(uri)


@pytest.fixture
def projection_setup(setup):
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("INSERT INTO permissions VALUES "
                     "('alice', 'alpha', 'artifact.project'), ('alice', 'beta', 'artifact.project')")
    setup.adapter = FakeAdapter()
    setup.projector = ProjectionApplication(dsn=setup.dsn, data_root=setup.root, adapter=setup.adapter)
    setup.receipts = [
        ingest(setup, source_path=HISTORY / name, idempotency_key=name,
               media_type="application/json" if name.endswith(".json") else "text/plain")
        for name in ("past.txt", "correction.txt", "history_manifest.json")
    ]
    return setup


def project(setup, **overrides):
    args = dict(principal="alice", scope="alpha", generation=1,
                artifact_ids=[receipt.artifact_id for receipt in setup.receipts])
    args.update(overrides)
    return setup.projector.project(**args)


def source_snapshot(setup):
    return (
        rows(setup, "SELECT * FROM artifacts ORDER BY artifact_id"),
        rows(setup, "SELECT * FROM events ORDER BY event_id"),
        rows(setup, "SELECT * FROM permissions ORDER BY principal_id, scope_id, action"),
        rows(setup, "SELECT * FROM scopes ORDER BY scope_id"),
        [(receipt.artifact_id, blob_path(setup, receipt).read_bytes()) for receipt in setup.receipts],
    )


def test_projection_materializes_verified_cas_and_records_sources(projection_setup):
    setup = projection_setup
    before = source_snapshot(setup)
    receipt = project(setup)
    assert receipt.status == "completed"
    assert source_snapshot(setup) == before
    assert {body for _, body in setup.adapter.calls} == {value for _, value in before[-1]}
    assert all(not path.exists() for path in setup.adapter.paths)
    mappings = rows(setup, "SELECT scope_id, artifact_id, source_digest, provider_uri, status "
                    "FROM projection_sources WHERE projection_id=%s", (receipt.projection_id,))
    assert len(mappings) == 3
    for scope, artifact_id, digest, uri, status in mappings:
        assert scope == "alpha" and status == "completed"
        assert uri == f"viking://resources/kaima/alpha/g1/{artifact_id}"
        assert any(r.artifact_id == artifact_id and r.digest == digest for r in setup.receipts)
    assert rows(setup, "SELECT provider_version, sdk_version FROM projections") == [("unknown", "test-double")]
    assert len(receipt.recipe_digest) == 64


def test_projection_source_does_not_require_original_ingest_path(projection_setup):
    setup = projection_setup
    original = setup.tmp / "original.txt"
    original.write_text("This input only remains in the CAS after ingest.")
    artifact = ingest(setup, source_path=original, idempotency_key="temporary-input")
    original.unlink()
    project(setup, artifact_ids=[artifact.artifact_id])
    assert setup.adapter.calls[0][1] == blob_path(setup, artifact).read_bytes()


@pytest.mark.parametrize("principal,scope", [("outsider", "alpha"), ("bob", "alpha"), ("alice", "unknown")])
def test_projection_authorizes_before_cas_or_provider(projection_setup, monkeypatch, principal, scope):
    setup = projection_setup
    spy = Mock(side_effect=AssertionError("CAS must not be read"))
    monkeypatch.setattr(setup.projector._store, "read_verified", spy)
    provider = Mock(side_effect=AssertionError("Provider must not be contacted"))
    monkeypatch.setattr(setup.adapter, "server_version", provider)
    with pytest.raises(AccessDenied):
        project(setup, principal=principal, scope=scope)
    spy.assert_not_called()
    provider.assert_not_called()
    assert rows(setup, "SELECT count(*) FROM projections") == [(0,)]


@pytest.mark.parametrize("damage", ["bytes", "missing", "symlink", "length"])
def test_corrupt_cas_is_never_sent_to_provider(projection_setup, damage):
    setup = projection_setup
    receipt = setup.receipts[0]
    path = blob_path(setup, receipt)
    if damage == "bytes":
        path.write_bytes(b"x" * receipt.byte_length)
    elif damage == "missing":
        path.unlink()
    elif damage == "symlink":
        path.unlink()
        path.symlink_to(HISTORY / "past.txt")
    else:
        with psycopg.connect(setup.dsn) as conn:
            conn.execute("UPDATE artifacts SET byte_length=byte_length+1 WHERE artifact_id=%s", (receipt.artifact_id,))
    with pytest.raises(StorageError):
        project(setup)
    assert not setup.adapter.calls
    assert rows(setup, "SELECT count(*) FROM projections") == [(0,)]
    assert counts(setup) == (3, 3, 3)


@pytest.mark.parametrize("change", ["withdrawn", "wrong_scope", "unknown_id"])
def test_projection_rejects_ineligible_artifacts(projection_setup, change):
    setup = projection_setup
    overrides = {}
    if change == "withdrawn":
        with psycopg.connect(setup.dsn) as conn:
            conn.execute("UPDATE artifacts SET lifecycle_state='withdrawn' WHERE artifact_id=%s",
                         (setup.receipts[0].artifact_id,))
    elif change == "wrong_scope":
        overrides["scope"] = "beta"
    else:
        overrides["artifact_ids"] = [uuid4()]
    with pytest.raises(InvalidInput):
        project(setup, **overrides)
    assert not setup.adapter.calls
    assert rows(setup, "SELECT count(*) FROM projections") == [(0,)]


def test_partial_failure_preserves_sor_and_retry_reuses_completed_mappings(projection_setup):
    setup = projection_setup
    before = source_snapshot(setup)
    setup.adapter.fail_at = 3
    with pytest.raises(ProjectionFailed) as error:
        project(setup)
    assert source_snapshot(setup) == before
    assert rows(setup, "SELECT status FROM projections") == [("failed",)]
    assert rows(setup, "SELECT status, count(*) FROM projection_sources GROUP BY status ORDER BY status") == [
        ("completed", 2), ("failed", 1),
    ]
    assert all(not path.exists() for path in setup.adapter.paths)
    setup.adapter.fail_at = None
    receipt = project(setup)
    assert receipt.projection_id == error.value.projection_id
    assert len(setup.adapter.calls) == 4  # Only the failed third submission is retried.
    assert rows(setup, "SELECT count(*) FROM projection_sources") == [(3,)]
    assert project(setup) == receipt
    assert len(setup.adapter.calls) == 4
    assert source_snapshot(setup) == before


def test_timeout_is_failed_and_retry_resumes_saved_task(projection_setup):
    setup = projection_setup
    setup.adapter.timeout_once = True
    with pytest.raises(ProjectionFailed):
        project(setup, artifact_ids=[setup.receipts[0].artifact_id])
    assert rows(setup, "SELECT status FROM projections") == [("failed",)]
    assert rows(setup, "SELECT provider_task_id IS NOT NULL FROM projection_sources") == [(True,)]
    assert project(setup, artifact_ids=[setup.receipts[0].artifact_id]).status == "completed"
    assert len(setup.adapter.calls) == 1


def test_generation_binding_scope_separation_and_authorized_retry(projection_setup):
    setup = projection_setup
    first = project(setup)
    assert project(setup, artifact_ids=list(reversed([r.artifact_id for r in setup.receipts]))) == first
    with pytest.raises(ProjectionConflict):
        project(setup, artifact_ids=[setup.receipts[0].artifact_id])
    second = project(setup, generation=2)
    assert second.projection_id != first.projection_id
    beta = ingest(setup, scope="beta", source_path=HISTORY / "past.txt", idempotency_key="beta")
    other = project(setup, scope="beta", artifact_ids=[beta.artifact_id])
    assert other.projection_id != first.projection_id
    assert beta.digest == setup.receipts[0].digest
    assert setup.adapter.calls[-1][0] == f"viking://resources/kaima/beta/g1/{beta.artifact_id}"
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("DELETE FROM permissions WHERE principal_id='alice' AND action='artifact.project'")
    with pytest.raises(AccessDenied):
        project(setup)


def test_generation_rejects_recipe_change(projection_setup):
    setup = projection_setup
    project(setup)
    setup.adapter.sdk_version = "changed"
    with pytest.raises(ProjectionConflict):
        project(setup)


def test_real_openviking_projects_three_artifacts_and_separates_scopes(projection_setup):
    url = os.environ.get("KAIMA_TEST_OPENVIKING_URL")
    if not url:
        pytest.skip("Run scripts/test_projection.py for real OpenViking acceptance")
    from kaima.openviking_adapter import OpenVikingProjectionAdapter

    setup = projection_setup
    adapter = OpenVikingProjectionAdapter(
        url=url, embedding_identity="bge-small-zh-v1.5-f16@ab9b81d9cd329c712eee379cf0068eabe6a5e2a01d0def61535eba9384085e2c",
    )
    setup.projector = ProjectionApplication(dsn=setup.dsn, data_root=setup.root, adapter=adapter)
    before = source_snapshot(setup)
    try:
        receipt = project(setup)
        assert receipt.status == "completed"
        assert source_snapshot(setup) == before
        assert rows(setup, "SELECT provider_version, sdk_version FROM projections") == [("0.4.22", "0.1.12")]
        mappings = rows(setup, "SELECT artifact_id, source_digest, provider_uri, provider_task_id "
                        "FROM projection_sources ORDER BY artifact_id")
        assert len(mappings) == 3
        for artifact_id, digest, uri, task_id in mappings:
            task = adapter.task(task_id)
            assert task["status"] == "completed"
            assert task["result"]["context_count"] >= 1
            assert task["result"]["queue_status"]["Semantic"]["processed"] == 0
            contents = adapter.client.ls(uri)
            files = [item for item in contents if not item["isDir"] and not item["name"].startswith(".")]
            assert len(files) == 1
            projected = adapter.client.read(files[0]["uri"])
            source = next(r for r in setup.receipts if r.artifact_id == artifact_id)
            body = blob_path(setup, source).read_bytes()
            assert hashlib.sha256(body).hexdigest() == digest
            assert projected.strip() == body.decode("utf-8").strip()
        assert project(setup) == receipt
        assert rows(setup, "SELECT provider_task_id FROM projection_sources ORDER BY artifact_id") == [(m[3],) for m in mappings]
        beta = ingest(setup, scope="beta", source_path=HISTORY / "past.txt", idempotency_key="beta")
        other = project(setup, scope="beta", artifact_ids=[beta.artifact_id])
        assert other.projection_id != receipt.projection_id
        assert rows(setup, "SELECT provider_uri FROM projection_sources WHERE scope_id='beta'") == [
            (f"viking://resources/kaima/beta/g1/{beta.artifact_id}",),
        ]
    finally:
        adapter.close()
