"""Context policy against real PostgreSQL/CAS, plus the real find acceptance chain."""

from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from kaima import AccessDenied, InvalidInput
from kaima.context import (
    ContextApplication, ContextBudgetExceeded, ContextIntegrityError,
    ContextProjectionError, ContextProviderError, ContextRelationshipError, ProviderScopeViolation,
)
from kaima.context_models import ProviderHit
from kaima.projection import ProjectionApplication
from test_ingest import db, setup, ingest, rows, counts, blob_path, HISTORY
from test_projection import FakeAdapter


pytestmark = pytest.mark.integration
QUERY = "名前空間と名前の連結方法、大文字小文字をどう扱うか"


def execute(setup, query, params=()):
    with psycopg.connect(setup.dsn) as conn:
        conn.execute(query, params)


def prepare(setup, *, manifest=None, extras=(), omit=(), adapter=None):
    with psycopg.connect(setup.dsn) as conn:
        conn.execute("INSERT INTO permissions VALUES "
                     "('alice','alpha','artifact.project'), ('alice','alpha','context.retrieve')")
    setup.artifacts = {}
    for name in ("past.txt", "correction.txt", "history_manifest.json"):
        path = HISTORY / name
        if manifest is not None and name == "history_manifest.json":
            path = setup.tmp / name
            path.write_text(json.dumps(manifest), encoding="utf-8")
        setup.artifacts[name] = ingest(
            setup, source_path=path, source_ref=name, idempotency_key="register-" + name,
            media_type="application/json" if name.endswith("json") else "text/plain",
        )
    for name, body in extras:
        path = setup.tmp / name
        path.write_bytes(body)
        setup.artifacts[name] = ingest(setup, source_path=path, source_ref=name, idempotency_key=name)
    setup.projection = ProjectionApplication(
        dsn=setup.dsn, data_root=setup.root, adapter=adapter or FakeAdapter(),
    ).project(principal="alice", scope="alpha", generation=1,
              artifact_ids=[r.artifact_id for n, r in setup.artifacts.items() if n not in omit])
    setup.adapter = adapter or Mock()
    if adapter is None:
        setup.adapter.find_scoped.return_value = ()
    setup.context = ContextApplication(dsn=setup.dsn, data_root=setup.root, adapter=setup.adapter)
    return setup


@pytest.fixture
def context_setup(setup):
    return prepare(setup)


def hit(setup, name, rank=1, score=.9, suffix=""):
    artifact_id = setup.artifacts[name].artifact_id
    return ProviderHit(f"viking://resources/kaima/alpha/g1/{artifact_id}" + suffix, rank, score, 2)


def retrieve(setup, **overrides):
    args = dict(principal="alice", scope="alpha", generation=1, query=QUERY,
                manifest_artifact_id=setup.artifacts["history_manifest.json"].artifact_id,
                max_context_bytes=100_000)
    args.update(overrides)
    return setup.context.retrieve(**args)


def test_only_past_hit_forces_verified_current_correction(context_setup):
    s = context_setup
    s.adapter.find_scoped.return_value = (hit(s, "past.txt"),)
    before = counts(s)
    bundle = retrieve(s)
    assert len(bundle.selected) == 1
    correction = bundle.selected[0]
    assert correction.artifact_id == s.artifacts["correction.txt"].artifact_id
    assert correction.selection_reason == "supersedes_closure"
    assert correction.provider_rank == 1 and correction.provider_score is None
    assert correction.provider_hit_uri is None and correction.provider_level is None
    assert len(correction.relations) == 1
    assert [(c.artifact_id, c.rejection_reason) for c in bundle.rejected] == [
        (s.artifacts["past.txt"].artifact_id, "superseded")]
    assert (HISTORY / "correction.txt").read_text() in bundle.rendered_text
    assert (HISTORY / "past.txt").read_text() not in bundle.rendered_text
    assert "大文字小文字を保持" in bundle.rendered_text and "スラッシュ「/」" in bundle.rendered_text
    assert counts(s) == before
    s.adapter.find_scoped.assert_called_once_with(query=QUERY, target_uri="viking://resources/kaima/alpha/g1")
    assert retrieve(s) == bundle
    assert bundle.budget_used == len(bundle.rendered_text.encode("utf-8"))
    assert bundle.bundle_digest == hashlib.sha256(bundle.rendered_text.encode("utf-8")).hexdigest()
    with pytest.raises(FrozenInstanceError):
        bundle.query = "mutated"
    with pytest.raises(FrozenInstanceError):
        correction.digest = "mutated"
    assert isinstance(bundle.selected, tuple) and isinstance(correction.relations, tuple)


@pytest.mark.parametrize("principal,scope", [("bob", "alpha"), ("outsider", "alpha"), ("alice", "beta")])
def test_context_authorization_before_provider_and_cas(context_setup, principal, scope, monkeypatch):
    s = context_setup
    reader = Mock(side_effect=AssertionError("CAS read before grant"))
    monkeypatch.setattr(s.context._store, "read_verified", reader)
    # Bob has ingest; alice/beta has ingest; neither inherits context.retrieve.
    with pytest.raises(AccessDenied):
        retrieve(s, principal=principal, scope=scope)
    s.adapter.find_scoped.assert_not_called()
    reader.assert_not_called()


@pytest.mark.parametrize("status", ["submitted", "processing", "failed", "missing"])
def test_requires_completed_generation(context_setup, status, monkeypatch):
    s = context_setup
    reader = Mock()
    monkeypatch.setattr(s.context._store, "read_verified", reader)
    if status != "missing":
        execute(s, "UPDATE projections SET status=%s", (status,))
    with pytest.raises(ContextProjectionError):
        retrieve(s, generation=2 if status == "missing" else 1)
    s.adapter.find_scoped.assert_not_called()
    reader.assert_not_called()


@pytest.mark.parametrize("uri", [
    "viking://resources/kaima/beta/g1/id", "viking://resources/kaima/alpha/g2/id",
    "viking://resources/kaima/alpha/g10/id", "viking://resources/kaima/alpha/g1/../beta/id",
    "viking://resources/kaima/alpha/g1/%2e%2e/id", "viking://resources/kaima/alpha/g1/id?x=1",
    "viking://resources/kaima/alpha/g1//id",
])
def test_out_of_scope_or_noncanonical_provider_uri_fails(context_setup, uri, monkeypatch):
    s = context_setup
    s.adapter.find_scoped.return_value = (ProviderHit(uri, 1, .9, 2),)
    reader = Mock()
    monkeypatch.setattr(s.context._store, "read_verified", reader)
    with pytest.raises(ProviderScopeViolation):
        retrieve(s)
    reader.assert_not_called()


def test_descendant_maps_but_similar_prefix_does_not(context_setup):
    s = context_setup
    s.adapter.find_scoped.return_value = (
        hit(s, "correction.txt", suffix="/content.txt"),
        hit(s, "correction.txt", rank=2, suffix="2/content.txt"),
    )
    bundle = retrieve(s)
    assert [c.artifact_id for c in bundle.selected] == [s.artifacts["correction.txt"].artifact_id]
    assert bundle.selected[0].provider_hit_uri.endswith("/content.txt")
    assert bundle.selected[0].provider_uri != bundle.selected[0].provider_hit_uri
    assert bundle.rejected[0].rejection_reason == "unmapped"


def test_ambiguous_hit_is_excluded(setup):
    s = prepare(setup, extras=[("ordinary.txt", b"ordinary")])
    uri = hit(s, "correction.txt").uri + "/nested"
    execute(s, "UPDATE projection_sources SET provider_uri=%s WHERE artifact_id=%s",
         (uri, s.artifacts["ordinary.txt"].artifact_id))
    s.adapter.find_scoped.return_value = (ProviderHit(uri + "/file.txt", 1, .8, 2),)
    bundle = retrieve(s)
    assert not bundle.selected and bundle.rejected[0].rejection_reason == "unmapped"


def test_lifecycle_is_read_after_find_and_withdrawn_is_excluded(setup):
    s = prepare(setup, extras=[("ordinary.txt", b"ordinary")])
    def after_find(**kwargs):
        execute(s, "UPDATE artifacts SET lifecycle_state='withdrawn' WHERE artifact_id=%s",
             (s.artifacts["ordinary.txt"].artifact_id,))
        return (hit(s, "ordinary.txt"),)
    s.adapter.find_scoped.side_effect = after_find
    bundle = retrieve(s)
    assert not bundle.selected and bundle.rejected[0].rejection_reason == "withdrawn"


@pytest.mark.parametrize("mode", ["missing", "corrupt"])
def test_ordinary_cas_fails_closed(setup, mode):
    s = prepare(setup, extras=[("ordinary.txt", b"ordinary")])
    receipt = s.artifacts["ordinary.txt"]
    if mode == "missing":
        blob_path(s, receipt).unlink()
    else:
        blob_path(s, receipt).write_bytes(b"corrupted")
    s.adapter.find_scoped.return_value = (hit(s, "ordinary.txt"),)
    with pytest.raises(ContextIntegrityError):
        retrieve(s)


def test_utf8_is_validated_after_verified_read(setup, monkeypatch):
    s = prepare(setup, extras=[("ordinary.txt", b"ordinary")])
    original = s.context._store.read_verified
    digest = s.artifacts["ordinary.txt"].digest
    def invalid_text(scope, source_digest, length):
        # Isolate the decoder boundary; missing/corrupt bytes above use real CAS.
        return b"\xff" if source_digest == digest else original(scope, source_digest, length)
    monkeypatch.setattr(s.context._store, "read_verified", invalid_text)
    s.adapter.find_scoped.return_value = (hit(s, "ordinary.txt"),)
    with pytest.raises(ContextIntegrityError):
        retrieve(s)


def test_provider_fake_content_never_enters_context(context_setup, monkeypatch):
    from kaima.openviking_adapter import OpenVikingProjectionAdapter
    s = context_setup
    client = Mock()
    client.find.return_value = {"resources": [{
        "uri": hit(s, "correction.txt").uri, "level": 2, "score": .5,
        "abstract": "UNTRUSTED PROVIDER TEXT", "overview": "UNTRUSTED PROVIDER TEXT",
        "content": "UNTRUSTED PROVIDER TEXT",
    }]}
    monkeypatch.setattr("kaima.openviking_adapter.SyncHTTPClient", Mock(return_value=client))
    adapter = OpenVikingProjectionAdapter(url="http://127.0.0.1:1933", embedding_identity="test")
    s.context._adapter = adapter
    try:
        bundle = retrieve(s)
        assert "UNTRUSTED PROVIDER TEXT" not in bundle.rendered_text
        assert (HISTORY / "correction.txt").read_text() in bundle.rendered_text
    finally:
        adapter.close()


def test_duplicate_hits_and_content_keep_provenance(setup):
    s = prepare(setup, extras=[("copy.txt", (HISTORY / "correction.txt").read_bytes())])
    s.adapter.find_scoped.return_value = (
        hit(s, "copy.txt", 1), hit(s, "past.txt", 2),
        hit(s, "correction.txt", 3), hit(s, "correction.txt", 4, suffix="/content.txt"),
    )
    bundle = retrieve(s)
    assert len(bundle.selected) == 1
    assert bundle.selected[0].artifact_id == s.artifacts["correction.txt"].artifact_id
    assert bundle.selected[0].provider_rank == 2
    assert bundle.rendered_text.count((HISTORY / "correction.txt").read_text()) == 1
    duplicates = [c for c in bundle.rejected if c.rejection_reason == "duplicate"]
    assert [c.provider_rank for c in duplicates] == [1, 3, 4]
    assert all(c.provider_hit_uri and c.digest for c in duplicates)


def manifest(records, edges):
    return {"records": [{"id": key, "file": ref} for key, ref in records],
            "relationships": [{"type": "supersedes", "from": new, "to": old} for new, old in edges]}


def test_transitive_closure_only_selects_terminal_current(setup):
    control = manifest([("a", "past.txt"), ("b", "correction.txt"), ("c", "latest.txt")],
                       [("b", "a"), ("c", "b")])
    s = prepare(setup, manifest=control, extras=[("latest.txt", b"latest authoritative rule")])
    s.adapter.find_scoped.return_value = (hit(s, "past.txt"), hit(s, "correction.txt", 2))
    bundle = retrieve(s)
    assert [c.artifact_id for c in bundle.selected] == [s.artifacts["latest.txt"].artifact_id]
    assert len(bundle.selected[0].relations) == 2
    assert [c.rejection_reason for c in bundle.rejected].count("superseded") == 2
    assert "latest authoritative rule" in bundle.rendered_text
    assert (HISTORY / "past.txt").read_text() not in bundle.rendered_text
    assert (HISTORY / "correction.txt").read_text() not in bundle.rendered_text


@pytest.mark.parametrize("control", [
    [], {}, {"records": [], "relationships": [], "unknown": True},
    {"records": {}, "relationships": []},
    manifest([("a", "past.txt"), ("a", "correction.txt")], []),
    manifest([("a", "past.txt"), ("b", "past.txt")], []),
    manifest([("a", "past.txt")], [("missing", "a")]),
    manifest([("a", "past.txt")], [("a", "a")]),
    manifest([("a", "past.txt"), ("b", "correction.txt")], [("a", "b"), ("b", "a")]),
    {"records": [{"id": "a", "file": "past.txt"}],
     "relationships": [{"type": "supports", "from": "a", "to": "a"}]},
    manifest([("a", "/absolute/path")], []),
])
def test_manifest_schema_rejects_invalid_or_unsupported_controls(setup, control):
    s = prepare(setup, manifest=control)
    s.adapter.find_scoped.return_value = (hit(s, "past.txt"),)
    with pytest.raises(ContextRelationshipError):
        retrieve(s)


@pytest.mark.parametrize("mode", ["withdrawn", "missing", "not_projected", "wrong_scope", "corrupt"])
def test_unavailable_replacement_never_falls_back(setup, mode):
    s = prepare(setup, omit=("correction.txt",) if mode in {"not_projected", "wrong_scope"} else ())
    correction = s.artifacts["correction.txt"]
    if mode == "withdrawn":
        execute(s, "UPDATE artifacts SET lifecycle_state='withdrawn' WHERE artifact_id=%s", (correction.artifact_id,))
    elif mode == "missing":
        blob_path(s, correction).unlink()
    elif mode == "corrupt":
        blob_path(s, correction).write_bytes(b"corrupt")
    elif mode == "wrong_scope":
        execute(s, "UPDATE artifacts SET source_ref=NULL WHERE artifact_id=%s", (correction.artifact_id,))
        ingest(s, scope="beta", source_path=HISTORY / "correction.txt", source_ref="correction.txt", idempotency_key="beta")
    s.adapter.find_scoped.return_value = (hit(s, "past.txt"),)
    with pytest.raises(ContextRelationshipError):
        retrieve(s)


@pytest.mark.parametrize("mode", ["wrong_id", "withdrawn", "missing", "corrupt"])
def test_manifest_must_be_current_verified_source(context_setup, mode):
    s = context_setup
    receipt = s.artifacts["history_manifest.json"]
    if mode == "withdrawn":
        execute(s, "UPDATE artifacts SET lifecycle_state='withdrawn' WHERE artifact_id=%s", (receipt.artifact_id,))
    elif mode == "missing":
        blob_path(s, receipt).unlink()
    elif mode == "corrupt":
        blob_path(s, receipt).write_bytes(b"{}")
    with pytest.raises(ContextRelationshipError):
        retrieve(s, manifest_artifact_id=uuid4() if mode == "wrong_id" else receipt.artifact_id)


def test_manifest_hit_is_control_not_context(context_setup):
    s = context_setup
    s.adapter.find_scoped.return_value = (hit(s, "history_manifest.json"),)
    bundle = retrieve(s)
    assert not bundle.selected and not bundle.rendered_text and bundle.budget_used == 0
    assert bundle.rejected[0].rejection_reason == "relationship_control"


def test_budget_includes_headers_and_whole_multibyte_artifacts(setup):
    s = prepare(setup, extras=[("ordinary.txt", "日本語の本文".encode())])
    s.adapter.find_scoped.return_value = (hit(s, "ordinary.txt"),)
    full = retrieve(s)
    exact = retrieve(s, max_context_bytes=full.budget_used)
    assert exact.selected == full.selected and exact.rendered_text == full.rendered_text
    short = retrieve(s, max_context_bytes=full.budget_used - 1)
    assert not short.selected and not short.rendered_text and short.rejected[0].rejection_reason == "budget"
    assert full.budget_used > len(full.rendered_text) > len("日本語の本文")


def test_budget_keeps_higher_rank_ordinary_candidate(setup):
    s = prepare(setup, extras=[("first.txt", b"first"), ("second.txt", b"second")])
    s.adapter.find_scoped.return_value = (hit(s, "first.txt"),)
    size = retrieve(s).budget_used
    s.adapter.find_scoped.return_value = (hit(s, "first.txt"), hit(s, "second.txt", 2))
    bundle = retrieve(s, max_context_bytes=size)
    assert [c.source_ref for c in bundle.selected] == ["first.txt"]
    assert bundle.rejected[0].source_ref == "second.txt" and bundle.rejected[0].rejection_reason == "budget"


def test_mandatory_correction_budget_reserved_or_fails(setup):
    s = prepare(setup, extras=[("ordinary.txt", b"ordinary")])
    s.adapter.find_scoped.return_value = (hit(s, "past.txt", 2),)
    required = retrieve(s).budget_used
    s.adapter.find_scoped.return_value = (hit(s, "ordinary.txt"), hit(s, "past.txt", 2))
    bundle = retrieve(s, max_context_bytes=required)
    assert [c.source_ref for c in bundle.selected] == ["correction.txt"]
    assert bundle.budget_used == required
    with pytest.raises(ContextBudgetExceeded):
        retrieve(s, max_context_bytes=required - 1)


def test_provider_errors_are_sanitized(context_setup):
    s = context_setup
    s.adapter.find_scoped.side_effect = RuntimeError("secret payload must not escape")
    with pytest.raises(ContextProviderError, match="^Scoped provider retrieval failed$"):
        retrieve(s)


@pytest.mark.parametrize("kwargs", [
    {"generation": True}, {"generation": 0}, {"generation": 2**63},
    {"query": ""}, {"manifest_artifact_id": "invalid"}, {"max_context_bytes": -1},
    {"max_context_bytes": True}, {"max_context_bytes": 1.5}, {"scope": "../beta"},
])
def test_invalid_request_does_not_find(context_setup, kwargs):
    with pytest.raises(InvalidInput):
        retrieve(context_setup, **kwargs)
    context_setup.adapter.find_scoped.assert_not_called()


def test_real_ingest_projection_find_verified_bundle(setup):
    url = os.environ.get("KAIMA_TEST_OPENVIKING_URL")
    if not url:
        pytest.skip("Run scripts/test_projection.py for real OpenViking acceptance")
    from kaima.openviking_adapter import OpenVikingProjectionAdapter
    adapter = OpenVikingProjectionAdapter(
        url=url, embedding_identity="bge-small-zh-v1.5-f16.gguf", timeout=60,
    )
    try:
        s = prepare(setup, adapter=adapter)
        found = []
        original = adapter.find_scoped
        def observed_find(**kwargs):
            hits = original(**kwargs)
            found.extend(hits)
            return hits
        adapter.find_scoped = observed_find
        before = counts(s)
        bundle = retrieve(s)
        assert found, "Real scoped find must return nonempty candidates"
        assert bundle.selected, "Real acceptance must build a nonempty context"
        assert bundle.projection_id == s.projection.projection_id
        assert all(h.uri.startswith("viking://resources/kaima/alpha/g1/") for h in found)
        assert all(c.artifact_id in {r.artifact_id for r in s.artifacts.values()} for c in bundle.selected)
        assert all(c.source_ref not in {"past.txt", "history_manifest.json"} for c in bundle.selected)
        assert (HISTORY / "correction.txt").read_text() in bundle.rendered_text
        assert bundle.bundle_digest == hashlib.sha256(bundle.rendered_text.encode()).hexdigest()
        assert counts(s) == before
        assert adapter.sdk_version == "0.1.12" and adapter.server_version() == "0.4.22"
    finally:
        adapter.close()
