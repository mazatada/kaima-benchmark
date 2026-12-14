"""Run recording with real PostgreSQL/CAS and already-observed synthetic results."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest

from kaima import AccessDenied, InvalidInput, SecretRejected, StorageError
from kaima.codex_adapter import CodexRunResult, CodexRuntimeIdentity
from kaima.context_models import ContextBundle, ContextCandidate, Supersedes
from kaima.evaluation import CandidateEvidence, EvaluatorEvidence, ValidationResult
import kaima.run_manifest as recording
from kaima.run_manifest import RunRecorder, RunIntegrityError, RunIdempotencyConflict
from kaima.workspace_artifacts import CollectedArtifact, WorkspaceChange, WorkspaceCollectionResult, WorkspaceEntry
from test_ingest import ROOT, HISTORY, db, setup, ingest, rows, counts, blob_path


pytestmark = pytest.mark.integration


def digest(body):
    return hashlib.sha256(body).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@pytest.fixture
def run_setup(setup):
    s = setup
    with psycopg.connect(s.dsn) as conn:
        conn.execute("INSERT INTO permissions VALUES ('alice','alpha','run.record')")
    s.history = {name: ingest(s, source_path=HISTORY / name, source_ref=name, idempotency_key=name,
                              media_type="application/json" if name.endswith(".json") else "text/plain")
                 for name in ("past.txt", "correction.txt", "history_manifest.json")}
    s.projection_id = uuid4()
    recipe = {"provider": "openviking", "server_version": "0.4.22", "sdk_version": "0.1.12", "mode": "observed-test"}
    recipe_digest = digest(json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())
    with psycopg.connect(s.dsn) as conn:
        conn.execute("INSERT INTO projections (projection_id,scope_id,provider,provider_version,sdk_version,"
                     "generation,recipe,recipe_digest,status) VALUES (%s,'alpha','openviking','0.4.22','0.1.12',"
                     "1,%s,%s,'completed')", (s.projection_id, Jsonb(recipe), recipe_digest))
        for receipt in s.history.values():
            uri = f"viking://resources/kaima/alpha/g1/{receipt.artifact_id}"
            conn.execute("INSERT INTO projection_sources (projection_id,scope_id,artifact_id,source_digest,provider_uri,status) "
                         "VALUES (%s,'alpha',%s,%s,%s,'completed')",
                         (s.projection_id, receipt.artifact_id, receipt.digest, uri))
    relation = Supersedes(s.history["correction.txt"].artifact_id, s.history["past.txt"].artifact_id)

    def candidate(name, rank, reason="provider_retrieved", rejected=None):
        receipt = s.history[name]
        uri = f"viking://resources/kaima/alpha/g1/{receipt.artifact_id}"
        closure = reason == "supersedes_closure"
        return ContextCandidate(receipt.artifact_id, name, receipt.digest, uri, None if closure else uri + "/content.txt",
                                rank, None if closure else .8, None if closure else 2, reason,
                                (relation,) if name == "correction.txt" else (), rejected)

    text = "訂正されたContext\n大文字と小文字を保持する。\n"
    s.bundle = ContextBundle("alpha", s.projection_id, 1, "query differs from task", s.history["history_manifest.json"].artifact_id,
                             s.history["history_manifest.json"].digest,
                             (candidate("correction.txt", 2, "supersedes_closure"),),
                             (candidate("correction.txt", 1, rejected="duplicate"), candidate("past.txt", 2, rejected="superseded"),
                              candidate("history_manifest.json", 3, rejected="relationship_control")),
                             "utf8_bytes", 8192, len(text.encode()), text, digest(text.encode()))
    task = "Implement the current task.\n"
    s.runtime = CodexRunResult(
        state="completed", exit_code=0,
        runtime_identity=CodexRuntimeIdentity("/usr/bin/codex", "/opt/codex", digest(b"binary"), "test-version"),
        task_sha256=digest(task.encode()), submitted_context_sha256=s.bundle.bundle_digest,
        submitted_context_byte_length=s.bundle.budget_used, stdin_write_completed=True,
        requested_model="requested-only", observed_model=None, thread_id="observed-thread", terminal_event="turn.completed",
        final_agent_message="unpersisted final text", stdout_jsonl=b"unpersisted stdout", stderr_text="unpersisted stderr",
        duration_ms=123, failure_reason=None,
    )
    body = b"def format_tag(namespace, name):\n    return namespace + '/' + name\n"
    output = CollectedArtifact("formatter.py", digest(body), len(body), 0o644, body)
    before = WorkspaceEntry("formatter.py", "file", digest(b"old"), 3, 0o644)
    after = WorkspaceEntry("formatter.py", "file", output.sha256, output.byte_length, output.mode)
    s.workspace = WorkspaceCollectionResult("collected", digest(b"before"), digest(b"after"),
        (WorkspaceChange("formatter.py", "modified", before, after, True),), (output,), ())
    evaluator_dir = s.tmp / "trusted"
    shutil.copytree(ROOT / "fixtures/correction/evaluator", evaluator_dir)
    s.files = {name: evaluator_dir / name for name in ("test_result.py", "expected.json")}
    evaluator_evidence = tuple(EvaluatorEvidence(name, digest(path.read_bytes()), path.stat().st_size)
                               for name, path in sorted(s.files.items()))
    s.validation = ValidationResult("passed", "correction-pytest-v1", evaluator_evidence,
        (CandidateEvidence(output.relative_path, output.sha256, output.byte_length, output.mode),),
        0, b"unpersisted grading stdout", b"unpersisted grading stderr", 20, None, "collected")
    s.recorder = RunRecorder(dsn=s.dsn, data_root=s.root)
    s.args = dict(principal="alice", scope="alpha", run_id=uuid4(), attempt_id=uuid4(), task=task,
                  context_bundle=s.bundle, runtime_result=s.runtime, workspace_result=s.workspace,
                  validation_result=s.validation, trusted_evaluator_files=s.files)
    return s


def record(s, **overrides):
    return s.recorder.record(**(s.args | overrides))


def manifest(s, receipt):
    body = s.recorder._store.read_verified("alpha", receipt.manifest_digest, receipt.manifest_byte_length)
    assert digest(body) == receipt.manifest_digest
    value = json.loads(body)
    assert canonical(value) == body
    return value


def test_successful_record_uses_event_and_artifact_truth(run_setup):
    s = run_setup
    receipt = record(s)
    value = manifest(s, receipt)
    assert receipt.sequence == 11
    assert counts(s) == (11, 11, 4)
    assert value["manifest_version"] == 1 and value["run_id"] == str(s.args["run_id"])
    assert value["context"]["full_context"]["digest"] == value["context"]["submitted_context"]["digest"] == s.bundle.bundle_digest
    assert value["runtime"]["observed_model"] is None
    assert "task_success" not in value and "rendered_text" not in value["context"]
    assert rows(s, "SELECT type,sequence FROM events ORDER BY sequence") == [("artifact.registered", i) for i in range(1, 11)] + [("run.recorded", 11)]
    assert rows(s, "SELECT payload FROM events WHERE event_id=%s", (receipt.event_id,)) == [({
        "run_id": str(receipt.run_id), "attempt_id": str(receipt.attempt_id),
        "manifest_artifact_id": str(receipt.manifest_artifact_id), "manifest_digest": receipt.manifest_digest,
        "manifest_byte_length": receipt.manifest_byte_length,
    },)]
    with pytest.raises(FrozenInstanceError):
        receipt.sequence = 0


def evidence_refs(value):
    return [value["task"], value["retrieval"]["query"], value["context"]["full_context"],
            value["context"]["submitted_context"], *[e["artifact"] for e in value["workspace"].get("outputs", [])],
            *[e["artifact"] for e in value["validation"].get("evaluator_evidence", [])]]


def blobs(s):
    return {p.relative_to(s.root).as_posix(): p.read_bytes() for p in s.root.rglob("*") if p.is_file()}


def assert_rejected_without_writes(s, args, error=RunIntegrityError):
    before, before_blobs = counts(s), blobs(s)
    with pytest.raises(error):
        record(s, **args)
    assert counts(s) == before and blobs(s) == before_blobs
    assert rows(s, "SELECT head_sequence FROM scopes WHERE scope_id='alpha'") == [(3,)]


def changed_output(s, body):
    output = replace(s.workspace.collected_artifacts[0], content=body, sha256=digest(body), byte_length=len(body))
    change = replace(s.workspace.changes[0], after=replace(s.workspace.changes[0].after,
                                                         sha256=output.sha256, byte_length=output.byte_length))
    workspace = replace(s.workspace, changes=(change,), collected_artifacts=(output,))
    validation = replace(s.validation, candidate_evidence=(CandidateEvidence(output.relative_path, output.sha256, output.byte_length, output.mode),))
    return dict(workspace_result=workspace, validation_result=validation)


def changed_context(s, text):
    body = text.encode()
    bundle = replace(s.bundle, rendered_text=text, bundle_digest=digest(body), budget_used=len(body))
    runtime = replace(s.runtime, submitted_context_sha256=digest(body), submitted_context_byte_length=len(body))
    return dict(context_bundle=bundle, runtime_result=runtime)


def test_exact_artifact_roles_source_refs_and_physical_dedup(run_setup):
    s = run_setup
    receipt = record(s)
    value = manifest(s, receipt)
    refs = evidence_refs(value)
    bodies = [s.args["task"].encode(), s.bundle.query.encode(), s.bundle.rendered_text.encode(), s.bundle.rendered_text.encode(),
              s.workspace.collected_artifacts[0].content, *[s.files[name].read_bytes() for name in sorted(s.files)]]
    assert len(refs) == len({ref["artifact_id"] for ref in refs}) == 7
    assert value["task"]["digest"] != value["retrieval"]["query"]["digest"]
    for ref, body in zip(refs, bodies):
        assert s.recorder._store.read_verified("alpha", ref["digest"], ref["byte_length"]) == body
        assert rows(s, "SELECT digest,byte_length,media_type,classification,source_ref FROM artifacts WHERE artifact_id=%s",
                    (ref["artifact_id"],)) == [(digest(body), len(body), ref["media_type"], "internal", None)]
    full, submitted = value["context"]["full_context"], value["context"]["submitted_context"]
    assert full["artifact_id"] != submitted["artifact_id"] and full["digest"] == submitted["digest"]
    assert rows(s, "SELECT DISTINCT storage_locator FROM artifacts WHERE artifact_id=ANY(%s::uuid[])",
                ([full["artifact_id"], submitted["artifact_id"]],)) == [(s.recorder._store.locator("alpha", full["digest"]),)]


def test_identical_task_and_query_are_distinct_logical_artifacts(run_setup):
    s = run_setup
    value = manifest(s, record(s, context_bundle=replace(s.bundle, query=s.args["task"])))
    assert value["task"]["digest"] == value["retrieval"]["query"]["digest"]
    assert value["task"]["artifact_id"] != value["retrieval"]["query"]["artifact_id"]


def test_projection_and_selection_provenance_are_fixed(run_setup):
    s = run_setup
    value = manifest(s, record(s))
    assert value["projection"]["projection_id"] == str(s.projection_id)
    assert set(value["projection"]) == {"projection_id", "scope_id", "provider", "provider_version", "sdk_version",
                                        "generation", "recipe", "recipe_digest", "status", "sources"}
    assert [item["artifact_id"] for item in value["projection"]["sources"]] == sorted(str(r.artifact_id) for r in s.history.values())
    chosen = value["retrieval"]["selected"][0]
    assert chosen["selection_reason"] == "supersedes_closure" and chosen["provider_hit_uri"] is None
    assert chosen["relations"] == [{"current": str(s.history["correction.txt"].artifact_id), "previous": str(s.history["past.txt"].artifact_id)}]
    rejected = value["retrieval"]["rejected"]
    assert [(item["source_ref"], item["rejection_reason"]) for item in rejected] == [
        ("correction.txt", "duplicate"), ("past.txt", "superseded"), ("history_manifest.json", "relationship_control")]
    assert rejected[0]["provider_hit_uri"].endswith("/content.txt") and rejected[0]["provider_rank"] == 1
    assert rejected[0]["provider_score"] == .8 and rejected[0]["provider_level"] == 2
    # Snapshot remains self-contained after the disposable projection is removed.
    with psycopg.connect(s.dsn) as conn:
        conn.execute("DELETE FROM projection_sources")
        conn.execute("DELETE FROM projections")
    assert value == manifest(s, rows_to_receipt(s))


def rows_to_receipt(s):
    with psycopg.connect(s.dsn, row_factory=psycopg.rows.dict_row) as conn:
        artifact_id = conn.execute("SELECT artifact_id FROM idempotency_receipts WHERE operation='run.record'").fetchone()["artifact_id"]
        return s.recorder._receipt(conn, "alpha", artifact_id)


def test_idempotent_retry_revalidates_without_allocating_or_writing(run_setup, monkeypatch):
    s = run_setup
    first = record(s)
    before, stored = counts(s), blobs(s)
    monkeypatch.setattr(recording, "uuid4", lambda: pytest.fail("Retry allocated a new UUID"))
    monkeypatch.setattr(s.recorder._store, "put", lambda *a: pytest.fail("Retry wrote CAS"))
    # Mapping order is not request evidence.
    again = record(s, trusted_evaluator_files=dict(reversed(list(s.files.items()))))
    assert again == first and counts(s) == before and blobs(s) == stored


@pytest.mark.parametrize("field", ["task", "query", "run_id", "runtime", "output", "verdict", "provenance", "projection"])
def test_changed_evidence_conflicts_without_overwriting(run_setup, field):
    s = run_setup
    first = record(s)
    if field == "task":
        args = dict(task="changed", runtime_result=replace(s.runtime, task_sha256=digest(b"changed")))
    elif field == "query":
        args = dict(context_bundle=replace(s.bundle, query="changed"))
    elif field == "run_id":
        args = dict(run_id=uuid4())
    elif field == "runtime":
        args = dict(runtime_result=replace(s.runtime, state="runtime_failed", exit_code=1, terminal_event="turn.failed"))
    elif field == "output":
        args = changed_output(s, b"different exact output")
    elif field == "verdict":
        args = dict(validation_result=replace(s.validation, state="failed", exit_code=1))
    elif field == "provenance":
        args = dict(context_bundle=replace(s.bundle, rejected=(replace(s.bundle.rejected[0], provider_score=.1), *s.bundle.rejected[1:])))
    else:
        with psycopg.connect(s.dsn) as conn:
            conn.execute("UPDATE projections SET provider_version='changed'")
        args = {}
    before, stored = counts(s), blobs(s)
    with pytest.raises(RunIdempotencyConflict):
        record(s, **args)
    assert counts(s) == before and blobs(s) == stored and rows_to_receipt(s) == first


@pytest.mark.parametrize("n", [0, 1, 4])
def test_partial_context_is_exact_byte_prefix_even_mid_utf8(run_setup, n):
    s = run_setup
    full = s.bundle.rendered_text.encode()
    runtime = replace(s.runtime, state="timeout", exit_code=-15, terminal_event=None, stdin_write_completed=False,
                      submitted_context_byte_length=n, submitted_context_sha256=digest(full[:n]))
    value = manifest(s, record(s, runtime_result=runtime))
    ref = value["context"]["submitted_context"]
    assert s.recorder._store.read_verified("alpha", ref["digest"], ref["byte_length"]) == full[:n]
    assert ref["digest"] != value["context"]["full_context"]["digest"]
    assert value["context"]["full_context_submitted"] is False and value["context"]["stdin_write_completed"] is False


@pytest.mark.parametrize("kind", ["task", "bundle_digest", "budget_used", "budget_limit", "negative_length", "oversize_length",
                                   "submitted_hash", "completed_partial", "missing_identity", "wrong_terminal", "wrong_exit"])
def test_context_runtime_corruption_is_rejected(run_setup, kind):
    s = run_setup
    args = {
        "task": dict(task="not the observed task"),
        "bundle_digest": dict(context_bundle=replace(s.bundle, bundle_digest="0" * 64)),
        "budget_used": dict(context_bundle=replace(s.bundle, budget_used=0)),
        "budget_limit": dict(context_bundle=replace(s.bundle, budget_limit=0)),
        "negative_length": dict(runtime_result=replace(s.runtime, submitted_context_byte_length=-1)),
        "oversize_length": dict(runtime_result=replace(s.runtime, submitted_context_byte_length=s.bundle.budget_used + 1)),
        "submitted_hash": dict(runtime_result=replace(s.runtime, submitted_context_sha256="0" * 64)),
        "completed_partial": dict(runtime_result=replace(s.runtime, submitted_context_byte_length=1,
                                                          submitted_context_sha256=digest(s.bundle.rendered_text.encode()[:1]))),
        "missing_identity": dict(runtime_result=replace(s.runtime, runtime_identity=None)),
        "wrong_terminal": dict(runtime_result=replace(s.runtime, terminal_event="turn.failed")),
        "wrong_exit": dict(runtime_result=replace(s.runtime, exit_code=1)),
    }[kind]
    assert_rejected_without_writes(s, args)


@pytest.mark.parametrize("kind", ["missing", "wrong_scope", "wrong_generation", "failed", "recipe", "source_status", "relationship", "candidate"])
def test_projection_mismatch_is_rejected(run_setup, kind):
    s, args = run_setup, {}
    if kind == "missing":
        args["context_bundle"] = replace(s.bundle, projection_id=uuid4())
    elif kind == "wrong_scope":
        args["context_bundle"] = replace(s.bundle, scope_id="beta")
    elif kind == "wrong_generation":
        args["context_bundle"] = replace(s.bundle, generation=2)
    elif kind == "relationship":
        args["context_bundle"] = replace(s.bundle, manifest_digest="0" * 64)
    elif kind == "candidate":
        args["context_bundle"] = replace(s.bundle, selected=(replace(s.bundle.selected[0], digest="0" * 64),))
    else:
        with psycopg.connect(s.dsn) as conn:
            conn.execute({"failed": "UPDATE projections SET status='failed'",
                          "recipe": "UPDATE projections SET recipe_digest=repeat('0',64)",
                          "source_status": "UPDATE projection_sources SET status='failed'"}[kind])
    assert_rejected_without_writes(s, args)


@pytest.mark.parametrize("field,value", [("sha256", "0" * 64), ("byte_length", 0), ("relative_path", "../escape"), ("mode", -1)])
def test_output_corruption_is_rejected(run_setup, field, value):
    s = run_setup
    output = replace(s.workspace.collected_artifacts[0], **{field: value})
    assert_rejected_without_writes(s, dict(workspace_result=replace(s.workspace, collected_artifacts=(output,))))


@pytest.mark.parametrize("field,value", [("sha256", "0" * 64), ("byte_length", 0), ("mode", 0o777), ("relative_path", "other.py")])
def test_validator_candidate_mismatch_is_rejected(run_setup, field, value):
    s = run_setup
    candidate = replace(s.validation.candidate_evidence[0], **{field: value})
    assert_rejected_without_writes(s, dict(validation_result=replace(s.validation, candidate_evidence=(candidate,))))


@pytest.mark.parametrize("kind", ["state", "digest", "length", "changed", "missing", "extra", "duplicate", "symlink", "parent_symlink", "fifo"])
def test_validation_evaluator_mismatches_are_rejected(run_setup, kind):
    s, args = run_setup, {}
    if kind == "state":
        args["validation_result"] = replace(s.validation, input_collection_state="policy_violation")
    elif kind in {"digest", "length"}:
        evidence = replace(s.validation.evaluator_evidence[0], **({"sha256": "0" * 64} if kind == "digest" else {"byte_length": 0}))
        args["validation_result"] = replace(s.validation, evaluator_evidence=(evidence, *s.validation.evaluator_evidence[1:]))
    elif kind == "duplicate":
        args["validation_result"] = replace(s.validation, evaluator_evidence=s.validation.evaluator_evidence * 2)
    elif kind == "missing":
        args["trusted_evaluator_files"] = {"test_result.py": s.files["test_result.py"]}
    elif kind == "extra":
        args["trusted_evaluator_files"] = s.files | {"extra.py": s.files["test_result.py"]}
    elif kind == "changed":
        s.files["test_result.py"].write_bytes(b"changed evaluator")
    elif kind == "parent_symlink":
        link = s.tmp / "link"
        link.symlink_to(s.files["test_result.py"].parent, target_is_directory=True)
        args["trusted_evaluator_files"] = {name: link / name for name in s.files}
    else:
        path = s.files["test_result.py"]
        path.unlink()
        if kind == "symlink":
            path.symlink_to(ROOT / "fixtures/correction/evaluator/test_result.py")
        else:
            os.mkfifo(path)
    assert_rejected_without_writes(s, args)


@pytest.mark.parametrize("kind", ["task", "query", "context", "output", "evaluator", "manifest"])
def test_recognized_secret_rejects_entire_record_before_any_cas_write(run_setup, monkeypatch, kind):
    s, args = run_setup, {}
    secret = b"KAIMA_TEST_SECRET=synthetic-test-only"
    if kind == "task":
        args = dict(task=secret.decode(), runtime_result=replace(s.runtime, task_sha256=digest(secret)))
    elif kind == "query":
        args = dict(context_bundle=replace(s.bundle, query=secret.decode()))
    elif kind == "context":
        args = changed_context(s, secret.decode())
    elif kind == "output":
        args = changed_output(s, secret)
    elif kind == "manifest":
        args = dict(runtime_result=replace(s.runtime, failure_reason=secret.decode()))
    else:
        s.files["test_result.py"].write_bytes(secret)
        evidence = tuple(replace(e, sha256=digest(secret), byte_length=len(secret)) if e.relative_path == "test_result.py" else e
                         for e in s.validation.evaluator_evidence)
        args = dict(validation_result=replace(s.validation, evaluator_evidence=evidence))
    monkeypatch.setattr(s.recorder._store, "put", lambda *a: pytest.fail("CAS write before all secret scans"))
    assert_rejected_without_writes(s, args, SecretRejected)


def test_raw_diagnostic_secrets_never_enter_manifest_or_cas(run_setup):
    s = run_setup
    secret = b"KAIMA_TEST_SECRET=synthetic-diagnostic-only"
    runtime = replace(s.runtime, stdout_jsonl=secret, stderr_text=secret.decode(), final_agent_message=secret.decode())
    validation = replace(s.validation, stdout=secret, stderr=secret)
    receipt = record(s, runtime_result=runtime, validation_result=validation)
    value = manifest(s, receipt)
    assert all(secret not in body for body in blobs(s).values())
    assert value["runtime"]["diagnostics"] == dict(stdout_jsonl_present=True, stdout_jsonl_byte_length=len(secret),
        stderr_present=True, stderr_byte_length=len(secret), final_message_present=True, raw_diagnostics_persisted=False)
    assert value["validation"]["diagnostics"] == dict(stdout_present=True, stdout_byte_length=len(secret),
        stderr_present=True, stderr_byte_length=len(secret), raw_diagnostics_persisted=False)
    # Discarded diagnostics content, with the same metadata, does not create a new logical request.
    assert record(s, runtime_result=replace(runtime, stdout_jsonl=b"x" * len(secret)), validation_result=validation) == receipt


@pytest.mark.parametrize("retry", [False, True])
def test_unauthorized_never_reads_evaluator_cas_or_protected_facts(run_setup, monkeypatch, retry):
    s = run_setup
    if retry:
        record(s)
    with psycopg.connect(s.dsn) as conn:
        conn.execute("DELETE FROM permissions WHERE action='run.record'")
    def forbidden(*a, **kw):
        pytest.fail("Protected evidence touched before authorization")
    monkeypatch.setattr(recording, "read_source", forbidden)
    monkeypatch.setattr(recording, "_projection", forbidden)
    monkeypatch.setattr(recording, "_facts", forbidden)
    monkeypatch.setattr(s.recorder._store, "put", forbidden)
    monkeypatch.setattr(s.recorder._store, "verify", forbidden)
    before, stored = counts(s), blobs(s)
    with pytest.raises(AccessDenied):
        record(s, trusted_evaluator_files={name: s.tmp / "nonexistent" for name in s.files})
    assert counts(s) == before and blobs(s) == stored


@pytest.mark.parametrize("state", ["runtime_failed", "timeout", "cancelled", "protocol_error", "launch_error"])
def test_failed_runtime_without_workspace_or_validation_is_recordable(run_setup, state):
    s = run_setup
    runtime = replace(s.runtime, state=state, exit_code=None, terminal_event=None, runtime_identity=None,
                      submitted_context_byte_length=0, submitted_context_sha256=digest(b""), stdin_write_completed=False)
    value = manifest(s, record(s, runtime_result=runtime, workspace_result=None, validation_result=None, trusted_evaluator_files={}))
    assert value["runtime"]["state"] == state and value["runtime"]["runtime_identity"] is None
    assert value["workspace"] == value["validation"] == {"state": "not_available"}
    assert len(evidence_refs(value)) == 4


def test_policy_violation_and_validator_failed_remain_independent_facts(run_setup):
    s = run_setup
    workspace = replace(s.workspace, state="policy_violation", violation_paths=("notes.txt",),
                        changes=(*s.workspace.changes, WorkspaceChange("notes.txt", "added", None,
                                WorkspaceEntry("notes.txt", "file", digest(b"notes"), 5, 0o644), False)))
    validation = replace(s.validation, state="failed", exit_code=1, input_collection_state="policy_violation")
    value = manifest(s, record(s, workspace_result=workspace, validation_result=validation))
    assert value["workspace"]["state"] == "policy_violation" and value["validation"]["state"] == "failed"
    assert not {"success", "task_success", "passed_run", "winner"} & value.keys()


def test_validation_without_workspace_is_invalid(run_setup):
    assert_rejected_without_writes(run_setup, dict(workspace_result=None), InvalidInput)


@pytest.mark.parametrize("field", ["run_id", "attempt_id"])
def test_run_and_attempt_require_uuid(run_setup, field):
    assert_rejected_without_writes(run_setup, {field: "not-a-uuid"}, InvalidInput)


def test_recorder_never_calls_runtime_provider_or_validator(run_setup, monkeypatch):
    from kaima.codex_adapter import CodexCLIAdapter
    from kaima.context import ContextApplication
    from kaima.evaluation import PytestExternalValidator
    from kaima.openviking_adapter import OpenVikingProjectionAdapter
    def forbidden(*a, **kw):
        pytest.fail("Recorder attempted new observation")
    for cls, method in [(CodexCLIAdapter, "run"), (ContextApplication, "retrieve"),
                         (PytestExternalValidator, "evaluate"), (OpenVikingProjectionAdapter, "find_scoped")]:
        monkeypatch.setattr(cls, method, forbidden)
    assert record(run_setup).sequence == 11


def test_concurrent_retries_and_new_attempts_have_contiguous_events(run_setup):
    s = run_setup
    with ThreadPoolExecutor(max_workers=4) as pool:
        retry = list(pool.map(lambda _: record(s), range(5)))
        fresh = list(pool.map(lambda _: record(s, attempt_id=uuid4()), range(3)))
    assert all(r == retry[0] for r in retry)
    assert sorted(r.sequence for r in fresh) == [19, 27, 35]
    assert rows(s, "SELECT sequence FROM events ORDER BY sequence") == [(i,) for i in range(1, 36)]


def test_commit_failure_rolls_back_rows_and_head_but_allows_orphans(run_setup):
    s = run_setup
    original = blobs(s)
    with psycopg.connect(s.dsn) as conn:
        conn.execute("""CREATE FUNCTION fail_run_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                        BEGIN RAISE EXCEPTION 'injected failure'; END; $$;
                        CREATE CONSTRAINT TRIGGER fail_run_commit AFTER INSERT ON artifacts
                        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail_run_commit();""")
    with pytest.raises(StorageError):
        record(s)
    assert counts(s) == (3, 3, 3) and rows(s, "SELECT head_sequence FROM scopes WHERE scope_id='alpha'") == [(3,)]
    assert len(blobs(s)) > len(original)
    with psycopg.connect(s.dsn) as conn:
        conn.execute("DROP TRIGGER fail_run_commit ON artifacts")
    assert record(s).sequence == 11 and counts(s) == (11, 11, 4)


def test_mid_cas_failure_has_no_db_receipt(run_setup, monkeypatch):
    s = run_setup
    original, calls = s.recorder._store.put, []
    def put(*args):
        calls.append(args[1])
        if len(calls) == 3:
            raise OSError("injected failure")
        return original(*args)
    monkeypatch.setattr(s.recorder._store, "put", put)
    with pytest.raises(StorageError):
        record(s)
    assert counts(s) == (3, 3, 3) and rows(s, "SELECT head_sequence FROM scopes WHERE scope_id='alpha'") == [(3,)]


@pytest.mark.parametrize("kind", ["missing", "corrupt", "symlink"])
def test_idempotent_retry_verifies_manifest_cas_and_fails_closed(run_setup, kind):
    s = run_setup
    receipt = record(s)
    path = s.root / s.recorder._store.locator("alpha", receipt.manifest_digest)
    path.unlink()
    if kind == "corrupt":
        path.write_bytes(b"corrupt")
    elif kind == "symlink":
        path.symlink_to(s.files["test_result.py"])
    with pytest.raises(StorageError):
        record(s)
    assert counts(s) == (11, 11, 4)


@pytest.mark.parametrize("role", ["task", "output", "evaluator"])
def test_idempotent_retry_verifies_referenced_evidence_too(run_setup, role):
    s = run_setup
    value = manifest(s, record(s))
    ref = {"task": value["task"], "output": value["workspace"]["outputs"][0]["artifact"],
           "evaluator": value["validation"]["evaluator_evidence"][0]["artifact"]}[role]
    (s.root / s.recorder._store.locator("alpha", ref["digest"])).write_bytes(b"corrupted evidence")
    with pytest.raises(StorageError):
        record(s)
    assert counts(s) == (11, 11, 4)


def test_permission_and_scope_head_remain_locked_during_evaluator_read(run_setup, monkeypatch):
    s = run_setup
    original, observed = recording.read_source, []
    def read(path):
        if not observed:
            for sql in ("DELETE FROM permissions WHERE action='run.record'",
                        "SELECT head_sequence FROM scopes WHERE scope_id='alpha' FOR UPDATE NOWAIT"):
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    with psycopg.connect(s.dsn) as conn:
                        conn.execute("SET LOCAL lock_timeout='50ms'")
                        conn.execute(sql)
            observed.append(True)
        return original(path)
    monkeypatch.setattr(recording, "read_source", read)
    assert record(s).sequence == 11 and observed == [True]


def test_run_record_permission_does_not_require_ingest_permission(run_setup):
    s = run_setup
    with psycopg.connect(s.dsn) as conn:
        conn.execute("DELETE FROM permissions WHERE principal_id='alice' AND action <> 'run.record'")
    assert record(s).sequence == 11


def test_idempotency_operation_and_principal_are_separate(run_setup):
    s = run_setup
    ingest(s, idempotency_key=str(s.args["attempt_id"]))
    alice = record(s)
    with psycopg.connect(s.dsn) as conn:
        conn.execute("INSERT INTO permissions VALUES ('bob','alpha','run.record')")
    bob = record(s, principal="bob")
    assert alice.manifest_artifact_id != bob.manifest_artifact_id
    assert record(s) == alice and record(s, principal="bob") == bob
    assert rows(s, "SELECT principal_id,operation FROM idempotency_receipts WHERE idempotency_key=%s ORDER BY principal_id,operation",
                (str(s.args["attempt_id"]),)) == [("alice", "artifact.ingest"), ("alice", "run.record"), ("bob", "run.record")]


def test_projection_from_another_scope_cannot_be_recorded(run_setup):
    s = run_setup
    other = uuid4()
    with psycopg.connect(s.dsn) as conn:
        conn.execute("INSERT INTO projections (projection_id,scope_id,provider,provider_version,sdk_version,generation,recipe,recipe_digest,status) "
                     "SELECT %s,'beta',provider,provider_version,sdk_version,generation,recipe,recipe_digest,status FROM projections",
                     (other,))
    assert_rejected_without_writes(s, dict(context_bundle=replace(s.bundle, projection_id=other)))


@pytest.mark.parametrize("statement", ["UPDATE events SET actor_id='bob' WHERE type='run.recorded'",
                                      "DELETE FROM events WHERE type='run.recorded'", "TRUNCATE events CASCADE"])
def test_run_recorded_remains_append_only(run_setup, statement):
    s = run_setup
    record(s)
    with psycopg.connect(s.dsn) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute(statement)
    assert counts(s) == (11, 11, 4)


@pytest.mark.parametrize("db", [3], indirect=True)
def test_migration_004_preserves_existing_artifact_and_receipt_contract(setup):
    s = setup
    first = ingest(s)
    before = rows(s, "SELECT request_digest FROM idempotency_receipts")
    with psycopg.connect(s.dsn) as conn:
        tables_before = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY tablename").fetchall()
        conn.execute((ROOT / "migrations/004_run_manifest.sql").read_text())
        assert conn.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY tablename").fetchall() == tables_before
        conn.execute("INSERT INTO permissions VALUES ('alice','alpha','run.record')")
    assert ingest(s) == first and rows(s, "SELECT request_digest FROM idempotency_receipts") == before
    assert counts(s) == (1, 1, 1)
