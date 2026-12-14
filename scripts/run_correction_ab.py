"""One real correction A/B pair, no retries. Run with the repository venv on Linux/WSL."""

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import psycopg

from scripts.isolated_openviking import MODEL_NAME, MODEL_SHA256, isolated_openviking
from scripts.isolated_postgres import isolated_postgres
from kaima.codex_adapter import CodexCLIAdapter
from kaima.comparison import ArmEvidence, compare_arms
from kaima.context import ContextApplication
from kaima.evaluation import PytestExternalValidator, VALIDATOR_ID
from kaima.ingest import Ingestor
from kaima.openviking_adapter import OpenVikingProjectionAdapter
from kaima.projection import ProjectionApplication
from kaima.run_manifest import RunRecorder
from kaima.storage import ArtifactStore
from kaima.workspace_artifacts import WorkspaceArtifactCollector, WorkspaceCaptureError


FIXTURE = ROOT / "fixtures/correction"
TIMEOUT = 180
VALIDATOR_TIMEOUT = 30
TRUSTED = {name: FIXTURE / "evaluator" / name for name in ("test_result.py", "expected.json")}
ORDER = ("A_no_kaima", "B_kaima")
CLAIM_SCOPE = (
    "single frozen correction fixture", "single A/B pair",
    "same requested Codex execution conditions", "not a statistical benchmark",
    "not evidence of general production improvement",
)


class Blocker(Exception):
    """Only fixed, sanitized facts may be passed here."""


def sha(body):
    return hashlib.sha256(body).hexdigest()


def require(condition, fact):
    if not condition:
        raise Blocker(fact)


@contextmanager
def provider_config(environment):
    # Only the disposable provider SDK configuration changes. Codex config is untouched.
    key = "OPENVIKING_CLI_CONFIG_FILE"
    previous = os.environ.get(key)
    os.environ[key] = environment[key]
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


def evaluator_evidence():
    return [{"relative_path": name, "sha256": sha(path.read_bytes()),
             "byte_length": path.stat().st_size} for name, path in sorted(TRUSTED.items())]


def prepare_workspace(destination):
    shutil.copytree(FIXTURE / "workspace", destination)
    names = {path.name for path in destination.iterdir()}
    require(names == {"formatter.py", "specification.md"}, "unexpected baseline files")
    for name in names:
        require((destination / name).read_bytes() == (FIXTURE / "workspace" / name).read_bytes(),
                "workspace bytes differ from frozen fixture")
    for args in (
        ("init", "-q"), ("add", "formatter.py", "specification.md"),
        ("-c", "user.name=Kaima A/B", "-c", "user.email=kaima-ab@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
         "commit", "-qm", "Frozen fixture baseline"),
    ):
        subprocess.run(["git", *args], cwd=destination, check=True, capture_output=True, timeout=20)


def codex_preflight(executable):
    resolved = shutil.which(executable)
    require(resolved is not None, "Codex executable unavailable")
    path = Path(resolved).resolve(strict=True)
    require(path.is_file() and os.access(path, os.X_OK), "Codex executable unavailable")
    # Public read-only commands, no login flow and no model invocation.
    for args in (("--version",), ("login", "status")):
        result = subprocess.run([str(path), *args], capture_output=True, timeout=15)
        require(result.returncode == 0, "Codex version/auth preflight failed")
    return str(path)


def accept_bundle(bundle):
    selected = {item.source_ref for item in bundle.selected}
    body = bundle.rendered_text.encode("utf-8")
    require(selected == {"correction.txt"}, "correction-only Context unavailable")
    require(bool(body) and sha(body) == bundle.bundle_digest and len(body) == bundle.budget_used,
            "Context bytes/digest invalid")


def observe_arm(*, executable, task, context, workspace, before):
    runtime = CodexCLIAdapter(executable=executable).run(
        task=task, context=context, workspace=workspace, timeout_seconds=TIMEOUT, model=None,
    )
    try:
        collection = WorkspaceArtifactCollector().collect(
            workspace=workspace, baseline=before, allowed_paths=("formatter.py",),
        )
    except (WorkspaceCaptureError, OSError, ValueError):
        collection = None
    validation = None
    if collection is not None:
        validation = PytestExternalValidator().evaluate(
            collection=collection, evaluator_path=TRUSTED["test_result.py"],
            trusted_files=tuple(TRUSTED.values()), required_artifacts=("formatter.py",),
            timeout_seconds=VALIDATOR_TIMEOUT,
        )
    return ArmEvidence(runtime, collection, validation)


def arm_report(evidence):
    runtime, workspace, validation = evidence.runtime, evidence.workspace, evidence.validation
    result = {"runtime_state": runtime.state,
              "runtime_identity": asdict(runtime.runtime_identity) if runtime.runtime_identity else None,
              "task_sha256": runtime.task_sha256,
              "requested_model": runtime.requested_model, "observed_model": runtime.observed_model,
              "thread_id": runtime.thread_id, "duration_ms": runtime.duration_ms,
              "submitted_context_sha256": runtime.submitted_context_sha256,
              "submitted_context_bytes": runtime.submitted_context_byte_length,
              "stdin_write_completed": runtime.stdin_write_completed,
              "workspace_state": workspace.state if workspace else None,
              "validator_state": validation.state if validation else None}
    if workspace is not None:
        result.update(
            before_snapshot_digest=workspace.before_snapshot_digest,
            after_snapshot_digest=workspace.after_snapshot_digest,
            changes=[{"relative_path": item.relative_path, "change_type": item.change_type,
                      "allowed": item.allowed} for item in workspace.changes],
            violations=list(workspace.violation_paths),
            artifacts=[{"relative_path": item.relative_path, "sha256": item.sha256,
                        "byte_length": item.byte_length} for item in workspace.collected_artifacts],
        )
    if validation is not None:
        result.update(validator_id=validation.validator_id,
                      evaluator_evidence=[asdict(item) for item in validation.evaluator_evidence])
    return result


class Rehearsal:
    def __init__(self, progress):
        self.stage = "initialization"
        self.progress = progress
        self.report = {"comparison_id": str(uuid4()), "claim_scope": list(CLAIM_SCOPE),
                       "order": list(ORDER), "invocation_order": [],
                       "real_codex_invocation_count": 0, "real_retry_count": 0}

    def enter(self, stage):
        self.stage = stage
        self.progress(stage)

    def regressions(self, pg_runtime):
        self.enter("regressions")
        # Exit status is the only regression gate; neither HEAD nor test count is pinned.
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/test_projection.py")], cwd=ROOT,
            env=os.environ | {"KAIMA_TEST_PG_RUNTIME": str(pg_runtime)}, capture_output=True,
        )
        self.report["regression_exit_code"] = result.returncode
        passed = re.search(rb"(\d+) passed", result.stdout)
        self.report["regression_passed_count"] = int(passed[1]) if passed else None
        require(result.returncode == 0, "regression runner exit code was nonzero")

    def context(self, dsn, cas, provider):
        self.enter("migrations_and_ingest")
        with psycopg.connect(dsn) as conn:
            for name in ("001_initial.sql", "002_projection.sql", "003_context.sql", "004_run_manifest.sql"):
                conn.execute((ROOT / "migrations" / name).read_text())
            conn.execute("INSERT INTO scopes(scope_id) VALUES ('alpha')")
            conn.execute("INSERT INTO principals VALUES ('alice')")
            for action in ("artifact.ingest", "artifact.project", "context.retrieve", "run.record"):
                conn.execute("INSERT INTO permissions VALUES ('alice','alpha',%s)", (action,))
        ingest = Ingestor(dsn=dsn, data_root=cas)
        receipts = {name: ingest.ingest(
            principal="alice", scope="alpha", source_path=FIXTURE / "history" / name,
            source_ref=name, media_type="application/json" if name.endswith(".json") else "text/plain",
            classification="internal", idempotency_key="ab-" + name,
        ) for name in ("past.txt", "correction.txt", "history_manifest.json")}
        self.enter("real_projection")
        projection = ProjectionApplication(dsn=dsn, data_root=cas, adapter=provider).project(
            principal="alice", scope="alpha", generation=1,
            artifact_ids=[item.artifact_id for item in receipts.values()],
        )
        require(projection.status == "completed", "projection incomplete")
        with psycopg.connect(dsn) as conn:
            sources = conn.execute("SELECT status FROM projection_sources WHERE projection_id=%s",
                                   (projection.projection_id,)).fetchall()
        require(len(sources) == 3 and all(row == ("completed",) for row in sources), "projection sources incomplete")
        self.enter("real_retrieval")
        task = (FIXTURE / "task.txt").read_bytes().decode("utf-8")
        bundle = ContextApplication(dsn=dsn, data_root=cas, adapter=provider).retrieve(
            principal="alice", scope="alpha", generation=1, query=task,
            manifest_artifact_id=receipts["history_manifest.json"].artifact_id, max_context_bytes=8192,
        )
        accept_bundle(bundle)
        self.report["retrieval"] = {
            "projection_id": str(projection.projection_id), "projection_status": projection.status,
            "completed_sources": len(sources), "query_sha256": sha(task.encode()),
            "selected": [item.source_ref for item in bundle.selected],
            "rejected": [{"source_ref": item.source_ref, "reason": item.rejection_reason} for item in bundle.rejected],
        }
        return task, bundle

    def pair(self, *, task, bundle, executable, workspaces, before, recorder, cas):
        self.enter("A_no_kaima")
        self.report["invocation_order"].append(ORDER[0])
        self.report["real_codex_invocation_count"] += 1
        a = observe_arm(executable=executable, task=task, context="", workspace=workspaces[0], before=before[0])
        self.report["A"] = arm_report(a)
        b = ArmEvidence(None, None, None)
        if (a.runtime.state == "completed" and a.workspace is not None
                and a.validation is not None and a.validation.state in {"passed", "failed"}):
            self.enter("B_baseline_recheck")
            recheck = WorkspaceArtifactCollector().snapshot(workspaces[1])
            self.report["B_pre_run_recheck_digest"] = recheck.snapshot_digest
            require(recheck.snapshot_digest == before[1].snapshot_digest, "B baseline changed after A")
            require(Path(executable).is_file() and os.access(executable, os.X_OK), "Codex executable disappeared before B")
            self.enter("B_kaima")
            self.report["invocation_order"].append(ORDER[1])
            self.report["real_codex_invocation_count"] += 1
            b = observe_arm(executable=executable, task=task, context=bundle.rendered_text,
                            workspace=workspaces[1], before=before[1])
            self.report["B"] = arm_report(b) | {"context_bundle_digest": bundle.bundle_digest,
                                              "context_bundle_bytes": bundle.budget_used}
            self.enter("B_run_manifest")
            # Match Task 9's exact evidence set, including a failed validation with no evaluator evidence.
            trusted = {item.relative_path: TRUSTED[item.relative_path]
                       for item in b.validation.evaluator_evidence} if b.validation else {}
            receipt = recorder.record(
                principal="alice", scope="alpha", run_id=uuid4(), attempt_id=uuid4(),
                task=task, context_bundle=bundle, runtime_result=b.runtime,
                workspace_result=b.workspace, validation_result=b.validation, trusted_evaluator_files=trusted,
            )
            # Verify the committed manifest in the disposable SoT before removing it.
            manifest = ArtifactStore(cas).read_verified("alpha", receipt.manifest_digest, receipt.manifest_byte_length)
            require(sha(manifest) == receipt.manifest_digest, "recorded manifest verification failed")
            self.report["B"].update(run_id=str(receipt.run_id), attempt_id=str(receipt.attempt_id),
                                    manifest_artifact_id=str(receipt.manifest_artifact_id),
                                    manifest_digest=receipt.manifest_digest,
                                    manifest_byte_length=receipt.manifest_byte_length)
        self.enter("derived_comparison")
        result = compare_arms(
            baseline=a, kaima=b, expected_task_sha256=sha(task.encode()),
            expected_before_snapshot_digest=before[0].snapshot_digest,
            expected_context_sha256=bundle.bundle_digest, expected_context_bytes=bundle.budget_used,
        )
        self.report.update(comparison_state=result.state, verdict=result.verdict, delta=result.delta,
                           equality_checks=asdict(result.equality_checks), observability_gaps=list(result.observability_gaps))
        self.report["A"]["success"] = result.baseline_success
        self.report.setdefault("B", {})["success"] = result.kaima_success
        identity = a.runtime.runtime_identity
        self.report["runtime_equality"] = {
            "executable_sha256": identity.executable_sha256 if identity and result.equality_checks.same_runtime_binary else None,
            "version_text": identity.version_text if identity and result.equality_checks.same_runtime_version else None,
            "observed_model_status": "known_equal" if result.equality_checks.same_observed_model_if_known and a.runtime.observed_model is not None
                else "unknown_both" if b.runtime and a.runtime.observed_model is None and b.runtime.observed_model is None else "not_equal_or_missing",
        }

    def run(self, *, executable, pg_runtime):
        self.regressions(pg_runtime)
        self.enter("Codex_preflight")
        executable = codex_preflight(executable)
        self.report["codex_auth_preflight_passed"] = True
        self.enter("isolated_infrastructure")
        with tempfile.TemporaryDirectory(prefix="kaima-ab-") as temporary:
            root = Path(temporary)
            with isolated_postgres(pg_runtime) as dsn, isolated_openviking() as environment:
                # Restore provider-only env before Codex: both arms inherit the same user config.
                with provider_config(environment):
                    provider = OpenVikingProjectionAdapter(
                        url=environment["KAIMA_TEST_OPENVIKING_URL"],
                        embedding_identity=f"{MODEL_NAME}@{MODEL_SHA256}",
                    )
                    try:
                        self.report["openviking"] = {"server": provider.server_version(), "sdk": provider.sdk_version,
                                                     "embedding_sha256": MODEL_SHA256}
                        task, bundle = self.context(dsn, root / "cas", provider)
                    finally:
                        provider.close()
                self.enter("both_baselines")
                workspaces = (root / "workspace-A", root / "workspace-B")
                for workspace in workspaces:
                    prepare_workspace(workspace)
                collector = WorkspaceArtifactCollector()
                before = tuple(collector.snapshot(workspace) for workspace in workspaces)
                require(before[0].snapshot_digest == before[1].snapshot_digest, "initial workspace digests differ")
                self.report["initial_A_snapshot_digest"] = before[0].snapshot_digest
                self.report["initial_B_snapshot_digest"] = before[1].snapshot_digest
                self.report["common"] = {
                    "task_sha256": sha(task.encode()), "before_snapshot_digest": before[0].snapshot_digest,
                    "timeout_seconds": TIMEOUT, "requested_model": None, "validator_id": VALIDATOR_ID,
                    "validator_timeout_seconds": VALIDATOR_TIMEOUT, "evaluator_evidence": evaluator_evidence(),
                }
                self.pair(task=task, bundle=bundle, executable=executable, workspaces=workspaces, before=before,
                          recorder=RunRecorder(dsn=dsn, data_root=root / "cas"), cas=root / "cas")
        self.report["cleanup_complete"] = True
        return self.report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", default="codex", help="Existing public CLI executable; no installation or config changes")
    parser.add_argument("--pg-runtime", type=Path, default=ROOT / ".kaima/pg-runtime")
    args = parser.parse_args()
    diagnostics = sys.stderr
    rehearsal = Rehearsal(lambda stage: print(f"Kaima A/B stage: {stage}", file=diagnostics, flush=True))
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    # Child commands capture their output too. Raw diagnostics never enter the report.
    with tempfile.TemporaryFile(mode="w+") as log, redirect_stdout(log), redirect_stderr(log):
        try:
            report = rehearsal.run(executable=args.codex, pg_runtime=args.pg_runtime)
        except (Exception, KeyboardInterrupt) as error:
            report = {
                "status": "BLOCKER", "stage": rehearsal.stage,
                "observed_facts": str(error) if isinstance(error, Blocker) else type(error).__name__,
                "any_real_codex_call_occurred": rehearsal.report["real_codex_invocation_count"] > 0,
                "real_codex_invocation_count": rehearsal.report["real_codex_invocation_count"],
                "why_comparison_cannot_remain_fair": "required stage failed; no retry or efficacy conclusion",
            }
        finally:
            logging.disable(previous_logging)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("comparison_state") == "valid" else 1


if __name__ == "__main__":
    raise SystemExit(main())
