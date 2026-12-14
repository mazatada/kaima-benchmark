"""Derived verdicts from observed evidence; these tests make no runtime calls."""

from dataclasses import FrozenInstanceError, asdict, replace
import hashlib
import json

import pytest

from kaima.codex_adapter import CodexRunResult, CodexRuntimeIdentity
from kaima.comparison import ArmEvidence, compare_arms
from kaima.evaluation import EvaluatorEvidence, ValidationResult
from kaima.workspace_artifacts import WorkspaceCollectionResult


def sha(body):
    return hashlib.sha256(body).hexdigest()


TASK, BEFORE, CONTEXT = sha(b"task"), sha(b"before"), sha(b"context")


def arm(name, passed):
    runtime = CodexRunResult(
        state="completed", exit_code=0,
        runtime_identity=CodexRuntimeIdentity("codex", "/opt/codex", sha(b"binary"), "version"),
        task_sha256=TASK, submitted_context_sha256=sha(b"") if name == "A" else CONTEXT,
        submitted_context_byte_length=0 if name == "A" else 7, stdin_write_completed=True,
        requested_model=None, observed_model=None, thread_id=name, terminal_event="turn.completed",
        final_agent_message="RAW FINAL", stdout_jsonl=b"RAW JSONL", stderr_text="RAW STDERR",
        duration_ms=1, failure_reason=None,
    )
    workspace = WorkspaceCollectionResult("collected", BEFORE, sha(b"after"), (), (), ())
    validation = ValidationResult(
        "passed" if passed else "failed", "correction-pytest-v1",
        (EvaluatorEvidence("test_result.py", sha(b"evaluator"), 9),
         EvaluatorEvidence("expected.json", sha(b"expected"), 8)), (),
        0 if passed else 1, b"RAW VALIDATOR", b"RAW ERROR", 1, None, "collected",
    )
    return ArmEvidence(runtime, workspace, validation)


def compare(a=None, b=None):
    return compare_arms(
        baseline=a or arm("A", False), kaima=b or arm("B", True),
        expected_task_sha256=TASK, expected_before_snapshot_digest=BEFORE,
        expected_context_sha256=CONTEXT, expected_context_bytes=7,
    )


@pytest.mark.parametrize("a,b,verdict,delta", [
    (False, True, "improvement_observed", 1),
    (True, True, "improvement_unconfirmed", 0),
    (True, False, "regression_observed", -1),
    (False, False, "no_improvement_observed", 0),
])
def test_four_verdicts(a, b, verdict, delta):
    result = compare(arm("A", a), arm("B", b))
    assert (result.state, result.verdict, result.delta) == ("valid", verdict, delta)
    assert result.baseline_success is a and result.kaima_success is b
    assert result.baseline_outcome.success is a and result.kaima_outcome.success is b
    assert all(asdict(result.equality_checks).values())


def invalid(result, check=None):
    assert (result.state, result.verdict, result.delta) == ("invalid", "not_comparable", None)
    if check:
        assert getattr(result.equality_checks, check) is False


@pytest.mark.parametrize("field,value,check", [
    ("resolved_path", "/other/codex", "same_runtime_path"),
    ("executable_sha256", sha(b"other"), "same_runtime_binary"),
    ("version_text", "different", "same_runtime_version"),
])
def test_runtime_identity_mismatch(field, value, check):
    b = arm("B", True)
    invalid(compare(b=replace(b, runtime=replace(b.runtime, runtime_identity=
        replace(b.runtime.runtime_identity, **{field: value})))), check)


@pytest.mark.parametrize("field,value,check", [
    ("task_sha256", sha(b"wrong"), "same_task"),
    ("requested_model", "other", "same_requested_model"),
    ("observed_model", "known-only-on-one", "same_observed_model_if_known"),
    ("thread_id", "A", "independent_thread_if_known"),
    ("submitted_context_sha256", sha(b"wrong"), "kaima_context_exact"),
    ("submitted_context_byte_length", 8, "kaima_context_exact"),
    ("stdin_write_completed", False, "kaima_context_exact"),
])
def test_runtime_equality_gates(field, value, check):
    b = arm("B", True)
    invalid(compare(b=replace(b, runtime=replace(b.runtime, **{field: value}))), check)


def test_equal_but_wrong_task_and_snapshot_are_invalid():
    a, b = arm("A", True), arm("B", True)
    def wrong(x):
        return replace(x, runtime=replace(x.runtime, task_sha256=sha(b"wrong")),
                       workspace=replace(x.workspace, before_snapshot_digest=sha(b"wrong")))
    result = compare(wrong(a), wrong(b))
    invalid(result, "same_task")
    assert not result.equality_checks.same_start_snapshot


def test_snapshot_mismatch():
    b = arm("B", True)
    invalid(compare(b=replace(b, workspace=replace(b.workspace, before_snapshot_digest=sha(b"wrong")))),
            "same_start_snapshot")


@pytest.mark.parametrize("field,value", [
    ("submitted_context_sha256", CONTEXT), ("submitted_context_byte_length", 7),
    ("stdin_write_completed", False),
])
def test_baseline_must_have_exact_zero_context(field, value):
    a = arm("A", True)
    invalid(compare(a=replace(a, runtime=replace(a.runtime, **{field: value}))), "baseline_zero_context")


@pytest.mark.parametrize("models,valid", [( (None, None), True), (("x", "x"), True),
                                        (("x", "y"), False), (("x", None), False)])
def test_observed_models(models, valid):
    a, b = arm("A", True), arm("B", True)
    result = compare(replace(a, runtime=replace(a.runtime, observed_model=models[0])),
                     replace(b, runtime=replace(b.runtime, observed_model=models[1])))
    assert (result.state == "valid") is valid
    assert ("effective observed model equality is unverified" in result.observability_gaps) is (models == (None, None))


def test_missing_thread_id_is_gap_not_invented_independence():
    b = arm("B", True)
    result = compare(b=replace(b, runtime=replace(b.runtime, thread_id=None)))
    assert result.state == "valid"
    assert "thread independence is not fully observed" in result.observability_gaps


@pytest.mark.parametrize("field,value", [("validator_id", "other"), ("evaluator_evidence", ())])
def test_validator_mismatch(field, value):
    b = arm("B", True)
    invalid(compare(b=replace(b, validation=replace(b.validation, **{field: value}))), "same_validator")


@pytest.mark.parametrize("field,value", [("relative_path", "other.py"), ("sha256", sha(b"other")),
                                        ("byte_length", 999)])
def test_evaluator_evidence_mismatch(field, value):
    b = arm("B", True)
    evidence = (replace(b.validation.evaluator_evidence[0], **{field: value}), *b.validation.evaluator_evidence[1:])
    invalid(compare(b=replace(b, validation=replace(b.validation, evaluator_evidence=evidence))), "same_validator")


def test_evaluator_order_is_not_semantic():
    b = arm("B", True)
    assert compare(b=replace(b, validation=replace(b.validation,
        evaluator_evidence=tuple(reversed(b.validation.evaluator_evidence))))).state == "valid"


@pytest.mark.parametrize("state", ["runtime_failed", "timeout", "cancelled", "protocol_error", "launch_error"])
@pytest.mark.parametrize("name", ["A", "B"])
def test_runtime_failures_are_invalid(name, state):
    item = arm(name, True)
    invalid(compare(**{ "a" if name == "A" else "b": replace(item, runtime=replace(item.runtime, state=state)) }))


@pytest.mark.parametrize("state", ["infra_error", "timeout"])
def test_validator_infrastructure_is_invalid(state):
    b = arm("B", True)
    invalid(compare(b=replace(b, validation=replace(b.validation, state=state))))


@pytest.mark.parametrize("field", ["runtime", "workspace", "validation"])
def test_missing_evidence_is_invalid(field):
    invalid(compare(b=replace(arm("B", True), **{field: None})))


def test_missing_identity_is_invalid():
    b = arm("B", True)
    invalid(compare(b=replace(b, runtime=replace(b.runtime, runtime_identity=None))))


@pytest.mark.parametrize("state,violations", [("policy_violation", ("specification.md",)),
                                            ("policy_violation", ()), ("collected", ("extra.py",))])
def test_policy_violation_is_valid_arm_failure(state, violations):
    b = arm("B", True)
    result = compare(b=replace(b, workspace=replace(b.workspace, state=state, violation_paths=violations)))
    assert result.state == "valid" and result.kaima_success is False


def test_result_is_frozen_and_diagnostics_free():
    result = compare()
    for obj, field in ((result, "state"), (result.equality_checks, "same_task"),
                       (result.baseline_outcome, "success")):
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, None)
    assert "RAW" not in json.dumps(asdict(result))


# Runner control-flow tests use synthetic *observations*, not a substitute E2E.
# Formal acceptance still requires the real OpenViking + Codex pair.
@pytest.fixture
def harness(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import sys
    from scripts import run_correction_ab as runner

    run = runner.Rehearsal(lambda stage: None)
    calls, records = [], []
    outputs = [arm("A", False), arm("B", True)]
    def observe(**kwargs):
        calls.append(kwargs)
        return outputs[len(calls) - 1]
    def record(**kwargs):
        records.append(kwargs)
        return SimpleNamespace(run_id=kwargs["run_id"], attempt_id=kwargs["attempt_id"],
            manifest_artifact_id="manifest-id", manifest_digest=sha(b"manifest"), manifest_byte_length=8)
    monkeypatch.setattr(runner, "observe_arm", observe)
    monkeypatch.setattr(runner.WorkspaceArtifactCollector, "snapshot",
                        lambda self, path: SimpleNamespace(snapshot_digest=BEFORE))
    monkeypatch.setattr(runner.ArtifactStore, "read_verified", lambda *args: b"manifest")
    bundle = SimpleNamespace(rendered_text="context", bundle_digest=CONTEXT, budget_used=7)
    args = dict(task="task", bundle=bundle, executable=sys.executable,
                workspaces=(tmp_path / "A", tmp_path / "B"),
                before=(SimpleNamespace(snapshot_digest=BEFORE), SimpleNamespace(snapshot_digest=BEFORE)),
                recorder=SimpleNamespace(record=record), cas=tmp_path / "cas")
    return SimpleNamespace(run=run, runner=runner, calls=calls, records=records, outputs=outputs, args=args)


@pytest.mark.parametrize("b_state", ["completed", "runtime_failed", "timeout"])
def test_one_pair_order_exact_inputs_and_only_b_recorded(harness, b_state):
    h = harness
    h.outputs[1] = replace(h.outputs[1], runtime=replace(h.outputs[1].runtime, state=b_state))
    h.run.pair(**h.args)
    assert len(h.calls) == 2 and len(h.records) == 1
    assert [call["context"] for call in h.calls] == ["", "context"]
    assert [call["task"] for call in h.calls] == ["task", "task"]
    assert [call["workspace"] for call in h.calls] == list(h.args["workspaces"])
    assert h.records[0]["runtime_result"] is h.outputs[1].runtime
    assert h.records[0]["context_bundle"] is h.args["bundle"]
    assert h.run.report["real_codex_invocation_count"] == 2
    assert h.run.report["invocation_order"] == ["A_no_kaima", "B_kaima"]
    assert h.run.report["real_retry_count"] == 0
    assert "RAW" not in json.dumps(h.run.report)
    assert h.run.report["comparison_state"] == ("valid" if b_state == "completed" else "invalid")


def test_policy_violation_still_runs_b(harness):
    h = harness
    h.outputs[0] = replace(h.outputs[0], workspace=replace(h.outputs[0].workspace,
        state="policy_violation", violation_paths=("specification.md",)))
    h.run.pair(**h.args)
    assert len(h.calls) == 2 and h.run.report["comparison_state"] == "valid"


def test_runtime_failure_stops_after_a_without_retry(harness):
    h = harness
    h.outputs[0] = replace(h.outputs[0], runtime=replace(h.outputs[0].runtime, state="timeout"))
    h.run.pair(**h.args)
    assert len(h.calls) == 1 and not h.records
    assert h.run.report["comparison_state"] == "invalid"


def test_b_contamination_blocks_second_call(harness, monkeypatch):
    from types import SimpleNamespace
    h = harness
    monkeypatch.setattr(h.runner.WorkspaceArtifactCollector, "snapshot",
                        lambda *args: SimpleNamespace(snapshot_digest=sha(b"contaminated")))
    with pytest.raises(h.runner.Blocker, match="B baseline changed"):
        h.run.pair(**h.args)
    assert len(h.calls) == 1 and not h.records


def test_regression_exit_code_gates_calls_without_count_or_head_pin(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from scripts import run_correction_ab as runner
    run = runner.Rehearsal(lambda stage: None)
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stdout=b"999 passed but failure"))
    with pytest.raises(runner.Blocker, match="regression"):
        run.run(executable="never-called", pg_runtime=tmp_path)
    assert run.report["real_codex_invocation_count"] == 0
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout=b"517 passed"))
    run.regressions(tmp_path)
    assert run.report["regression_exit_code"] == 0


@pytest.mark.parametrize("selected,body,digest,size", [
    (["past.txt"], "context", CONTEXT, 7),
    (["correction.txt", "history_manifest.json"], "context", CONTEXT, 7),
    (["correction.txt"], "", sha(b""), 0),
    (["correction.txt"], "context", sha(b"wrong"), 7),
    (["correction.txt"], "context", CONTEXT, 8),
])
def test_unusable_bundle_blocks_model_calls(selected, body, digest, size):
    from types import SimpleNamespace
    from scripts import run_correction_ab as runner
    with pytest.raises(runner.Blocker):
        runner.accept_bundle(SimpleNamespace(selected=[SimpleNamespace(source_ref=name) for name in selected],
            rendered_text=body, bundle_digest=digest, budget_used=size))


def test_independent_workspaces_have_only_exact_fixture_files(tmp_path):
    from scripts import run_correction_ab as runner
    paths = [tmp_path / name for name in ("A", "B")]
    for path in paths:
        runner.prepare_workspace(path)
        assert {p.name for p in path.iterdir()} == {"formatter.py", "specification.md", ".git"}
    collector = runner.WorkspaceArtifactCollector()
    a, b = [collector.snapshot(path) for path in paths]
    assert a.snapshot_digest == b.snapshot_digest
    assert a.root_identity != b.root_identity
