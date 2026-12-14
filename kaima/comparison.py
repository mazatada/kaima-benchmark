"""Pure external A/B evaluation of observed evidence. No persistence or execution."""

from dataclasses import dataclass, field
import hashlib

from kaima.codex_adapter import CodexRunResult
from kaima.evaluation import ValidationResult
from kaima.workspace_artifacts import WorkspaceCollectionResult


OBSERVABILITY_GAPS = (
    "same user configuration is assumed but its complete semantic effect is not independently reconstructed",
    "submitted stdin is not model-confirmed final input",
    "internal reasoning is unobservable",
    "server-side/model nondeterminism remains",
    "single A/B order may have order effects",
    "A baseline is external evaluation evidence and is not persisted as a Kaima Run Manifest",
)


@dataclass(frozen=True)
class ArmEvidence:
    runtime: CodexRunResult | None = field(repr=False)
    workspace: WorkspaceCollectionResult | None = field(repr=False)
    validation: ValidationResult | None = field(repr=False)


@dataclass(frozen=True)
class ArmSummary:
    name: str
    runtime_state: str | None
    workspace_state: str | None
    validation_state: str | None
    success: bool


@dataclass(frozen=True)
class EqualityChecks:
    same_task: bool
    same_start_snapshot: bool
    same_runtime_path: bool
    same_runtime_binary: bool
    same_runtime_version: bool
    same_requested_model: bool
    same_observed_model_if_known: bool
    independent_thread_if_known: bool
    same_validator: bool
    baseline_zero_context: bool
    kaima_context_exact: bool


@dataclass(frozen=True)
class ComparisonResult:
    state: str
    verdict: str
    baseline_success: bool
    kaima_success: bool
    delta: int | None
    baseline_outcome: ArmSummary
    kaima_outcome: ArmSummary
    equality_checks: EqualityChecks
    observability_gaps: tuple[str, ...]


def _summary(name, arm):
    runtime = arm.runtime.state if arm.runtime is not None else None
    workspace = arm.workspace.state if arm.workspace is not None else None
    validation = arm.validation.state if arm.validation is not None else None
    success = (runtime == "completed" and workspace == "collected"
               and not arm.workspace.violation_paths and validation == "passed")
    return ArmSummary(name, runtime, workspace, validation, success)


def _evaluator(validation):
    return sorted((e.relative_path, e.sha256, e.byte_length) for e in validation.evaluator_evidence)


def compare_arms(*, baseline: ArmEvidence, kaima: ArmEvidence,
                 expected_task_sha256: str, expected_before_snapshot_digest: str,
                 expected_context_sha256: str, expected_context_bytes: int) -> ComparisonResult:
    """Compare component results; expected hashes come from the runner's preflight.

    A missing observation is never replaced with a fabricated component result.
    Policy violations and a completed validator's negative verdict remain task failures.
    This function trusts component evidence, and does not re-read source bytes.
    """
    a, b = baseline.runtime, kaima.runtime
    aw, bw = baseline.workspace, kaima.workspace
    av, bv = baseline.validation, kaima.validation
    runtimes = a is not None and b is not None
    workspaces = aw is not None and bw is not None
    validators = av is not None and bv is not None
    ai = a.runtime_identity if a is not None else None
    bi = b.runtime_identity if b is not None else None

    def identity_matches(attribute):
        return (ai is not None and bi is not None and bool(getattr(ai, attribute))
                and getattr(ai, attribute) == getattr(bi, attribute))

    checks = EqualityChecks(
        same_task=runtimes and a.task_sha256 == b.task_sha256 == expected_task_sha256,
        same_start_snapshot=workspaces and aw.before_snapshot_digest == bw.before_snapshot_digest == expected_before_snapshot_digest,
        same_runtime_path=identity_matches("resolved_path"),
        same_runtime_binary=identity_matches("executable_sha256"),
        same_runtime_version=identity_matches("version_text"),
        same_requested_model=runtimes and a.requested_model == b.requested_model,
        same_observed_model_if_known=runtimes and a.observed_model == b.observed_model,
        independent_thread_if_known=runtimes and (
            a.thread_id is None or b.thread_id is None or a.thread_id != b.thread_id),
        same_validator=validators and av.validator_id == bv.validator_id and _evaluator(av) == _evaluator(bv),
        baseline_zero_context=a is not None and a.stdin_write_completed
            and a.submitted_context_byte_length == 0
            and a.submitted_context_sha256 == hashlib.sha256(b"").hexdigest(),
        kaima_context_exact=b is not None and b.stdin_write_completed
            and b.submitted_context_sha256 == expected_context_sha256
            and b.submitted_context_byte_length == expected_context_bytes,
    )
    a_summary, b_summary = _summary("A_no_kaima", baseline), _summary("B_kaima", kaima)
    operational = all(
        arm.runtime_state == "completed"
        and arm.workspace_state in {"collected", "policy_violation"}
        and arm.validation_state in {"passed", "failed"}
        for arm in (a_summary, b_summary)
    )
    valid = operational and all(vars(checks).values())
    gaps = list(OBSERVABILITY_GAPS)
    if runtimes and a.observed_model is None and b.observed_model is None:
        gaps.insert(0, "effective observed model equality is unverified")
    if not runtimes or a.thread_id is None or b.thread_id is None:
        gaps.append("thread independence is not fully observed")
    verdicts = {
        (False, True): "improvement_observed",
        (True, True): "improvement_unconfirmed",
        (True, False): "regression_observed",
        (False, False): "no_improvement_observed",
    }
    return ComparisonResult(
        "valid" if valid else "invalid",
        verdicts[a_summary.success, b_summary.success] if valid else "not_comparable",
        a_summary.success, b_summary.success,
        int(b_summary.success) - int(a_summary.success) if valid else None,
        a_summary, b_summary, checks, tuple(gaps),
    )
