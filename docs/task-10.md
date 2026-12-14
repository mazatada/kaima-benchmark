# Task 10 — Formal A/B Comparison

## Contract

Frozen `fixtures/correction/task.txt` is passed unchanged as task argv to both
`CodexCLIAdapter` runs. A receives `context=""`; B receives the exact real Task 5
`ContextBundle.rendered_text` as stdin. The only intentional input difference is
historical context. Both independent Git workspaces are prepared before A, with
only the frozen `specification.md` and `formatter.py` plus their own `.git`.
History, evaluator and task files are never copied into either workspace.

Order is A then B, at most one invocation each, timeout 180 seconds, requested
model `None`. The current installed public CLI and the user's existing runtime
configuration are used. No login flow, upgrade/downgrade, configuration change,
CODEX_HOME override, API key change, private hook, App Server or SDK is used.
The public `login status` command is a read-only authentication preflight; its
output is discarded. Neither output, grading result nor final message from A
is supplied to B. There is no retry, repair, restore or prompt correction.

## Task Success and comparison

The pure `kaima/comparison.py` consumes `ArmEvidence` containing observed Task
6–8 results, plus expected task, initial snapshot and B Context digests/size.
It returns frozen `ComparisonResult`, `ArmSummary` and `EqualityChecks` values
without raw diagnostics. It performs no runtime, provider, DB or filesystem
operations. Missing observations are represented by `None`, never fake results.

Task Success requires **all** of:

- runtime state `completed`;
- workspace exists and state `collected`;
- no violation paths;
- validation exists and state `passed`.

| A success | B success | Valid verdict | Delta |
| --- | --- | --- | --- |
| false | true | improvement_observed | +1 |
| true | true | improvement_unconfirmed | 0 |
| true | false | regression_observed | -1 |
| false | false | no_improvement_observed | 0 |

Runtime failure, missing/capture-failed workspace or validator, validator
`infra_error`/`timeout`, or any failed equality gate means `invalid`,
`not_comparable`, delta `None`. Workspace `policy_violation` and validator
`failed` are ordinary arm failures, not infrastructure failure. A completed
baseline with either outcome still proceeds to B. An A infrastructure failure
can stop before B and yields an invalid comparison, with actual invocation order
and count distinct from planned order.

Equality gates require task digests equal to the frozen task, initial snapshots
equal to the expected digest, matching resolved executable path/hash/version,
requested model, known observed model, validator ID and evaluator logical
filenames/hash/length, plus exact zero-context A and exact bundle-context B with
complete stdin writes. Evaluator tuple order is not meaningful. One unknown
observed model and one known model is invalid; both unknown are allowed with a
gap. Known thread IDs must differ; missing IDs leave a gap.

The runner additionally proves exact copied fixture bytes, accepts a nonempty,
digest-valid correction-only B bundle **before either call**, and re-snapshots B
immediately before its call to prove A did not change B's starting workspace.
It checks executable availability again at that point. A binary update during
the pair invalidates equality; the runner never reverses an update.

## Orchestration and truth boundary

`scripts/run_correction_ab.py` first runs the entire existing regression runner
against isolated real PostgreSQL/OpenViking. Only exit code zero gates progress;
no HEAD or passing-test count is pinned in executable code. Tests of the runner's
control flow use synthetic observations only; they do not replace the real pair.

The actual pair uses a fresh isolated PostgreSQL with migrations 001–004, scope
alpha, principal alice, and artifact.ingest/artifact.project/context.retrieve/
run.record permissions. Ingestor registers all three frozen history files into
temporary CAS. ProjectionApplication reads verified CAS bytes into a real
isolated OpenViking projection, requiring all three sources complete. A single
ContextApplication retrieval uses the exact task as query; no fallback query,
fake hit or fixture shortcut is used. Correction must be selected, past and
relationship manifest must not be selected. The provider-only SDK configuration
is restored before either Codex execution.

Both results are collected with `allowed_paths=("formatter.py",)` and evaluated
from captured bytes using the same frozen `test_result.py`/`expected.json`, a
30-second validator timeout, and required artifact `formatter.py`. The existing
collector only retains changed allowed files; a missing required artifact is a
normal validator failure. If this leads to different evaluator evidence between
arms, the mandatory equality gate still makes the pair invalid.

A is **external evaluation evidence only**. There is no A ContextBundle,
projection or Kaima Run Manifest. After observing B runtime/collection/validation,
RunRecorder records B with fresh run/attempt UUIDs, including negative results
when Task 9 accepts their evidence. The returned manifest is verified in CAS.
No Task 3–9 module is changed. No migration, comparison event, success column or
derived comparison CAS object is added. The comparison is computed after B's
record and is not included in that manifest.

All PostgreSQL/OpenViking state, CAS, workspaces and temporary logs are disposed
on exit. B's manifest is committed to the **isolated** SoT and verified before
cleanup; its ID/hash in this document is evidence of that rehearsal, not a claim
that the disposable CAS remains available. Raw task, Context, output, CLI JSONL,
stderr, final answer, evaluator diagnostics, credentials and environment dumps
are excluded from the JSON report. Progress stages go to stderr; stdout contains
only the final sanitized JSON. Precondition failures produce a sanitized BLOCKER
with the stage and consumed invocation budget, without retries.

## Invocation

On Linux/WSL with the existing local PostgreSQL runtime, OpenViking server/SDK,
fixed BGE embedding model and authenticated public Codex CLI already available:

```sh
.venv/bin/python scripts/run_correction_ab.py \
  --codex /absolute/path/to/existing/codex \
  --pg-runtime /absolute/path/to/Kaima/.kaima/pg-runtime
```

This command starts a **new real pair** after preflight. Do not rerun an observed
pair to obtain a preferred result. Default executable is `codex` from PATH; an
explicit existing native executable avoids an unusable host shim without
installing, pinning or changing Codex. Exit zero means comparable, including
regression or no improvement; invalid/BLOCKER exits nonzero.

## Claim scope and observability

An improvement verdict means only that improvement was observed for this single
frozen correction fixture and this single A/B pair under the same requested
Codex execution conditions. It is not a statistical benchmark and is not evidence
of general production improvement. There is no LLM judge, confidence score,
percentage improvement or inference from Codex's own completion message.

Remaining gaps:

- Effective observed model may be unknown; two null observations do not prove
  effective model equality.
- The same user configuration is assumed, but its complete semantic effect is
  not independently reconstructed.
- Submitted stdin is not model-confirmed final input.
- Internal reasoning is unobservable.
- Server-side/model nondeterminism remains.
- A-then-B order may have effects.
- A baseline is external evaluation evidence, not a persisted Kaima Run Manifest.

No providers, runtimes, ranking changes or other scope are added after the result.

## Formal observed result

Observed on 2026-10-04 using the frozen fixture and protocol described above.

**A false / B true: valid, improvement_observed, delta +1.** Phase 0/1 Golden
Task improvement was observed within the single-pair claim scope above.
Both runtimes completed, both workspaces were collected with only formatter.py
modified and no violations. A's validator failed; B's validator passed. All
equality gates passed, including the B baseline recheck, exact 0-byte A Context,
exact 738-byte B Context and independent observed thread IDs. Both used Codex
CLI 0.160.0 with identical executable hashes. Requested models were both None;
observed models were both None, so effective model equality remains unverified.

Preflight full regressions: **529 passed**, exit 0 (466 prior tests plus 63 new
Task 10 tests). This is a local execution result, not a GitHub CI status.
Real Codex invocation count **2**, order **A then B**, retries **0**.
OpenViking server **0.4.22**, SDK **0.1.12**, real correction-only retrieval.
B Run Manifest was committed and read-verified in isolated CAS. All temporary
PostgreSQL/OpenViking processes/data, CAS, workspaces and logs were cleaned up;
no `kaima-*` temporary directories remained after this run.

Changed files are only `kaima/comparison.py`, `scripts/run_correction_ab.py`,
`tests/test_comparison.py`, this document and README. Frozen fixture, migrations
001–004 and Task 3–9 modules are unchanged from base. The pre-existing untracked
`.serena/` directory is left untouched. PR/merge are left to the user.

The exact sanitized stdout report follows. It is external derived evidence in
Git documentation; no comparison result was stored as a Kaima Event/Artifact.

```json
{
  "comparison_id": "a61c9dd7-494e-46e3-a9d6-3c3074a84467",
  "claim_scope": [
    "single frozen correction fixture",
    "single A/B pair",
    "same requested Codex execution conditions",
    "not a statistical benchmark",
    "not evidence of general production improvement"
  ],
  "order": [
    "A_no_kaima",
    "B_kaima"
  ],
  "invocation_order": [
    "A_no_kaima",
    "B_kaima"
  ],
  "real_codex_invocation_count": 2,
  "real_retry_count": 0,
  "regression_exit_code": 0,
  "regression_passed_count": 529,
  "codex_auth_preflight_passed": true,
  "openviking": {
    "server": "0.4.22",
    "sdk": "0.1.12",
    "embedding_sha256": "ab9b81d9cd329c712eee379cf0068eabe6a5e2a01d0def61535eba9384085e2c"
  },
  "retrieval": {
    "projection_id": "26d7c99b-e293-404f-85e0-91dbdd9b9100",
    "projection_status": "completed",
    "completed_sources": 3,
    "query_sha256": "e3250d59192967f48232bbffcf7d2c2b6d40edabf4fa5578871028a213385a6b",
    "selected": [
      "correction.txt"
    ],
    "rejected": [
      {
        "source_ref": "correction.txt",
        "reason": "duplicate"
      },
      {
        "source_ref": "past.txt",
        "reason": "superseded"
      },
      {
        "source_ref": "history_manifest.json",
        "reason": "relationship_control"
      }
    ]
  },
  "initial_A_snapshot_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
  "initial_B_snapshot_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
  "common": {
    "task_sha256": "e3250d59192967f48232bbffcf7d2c2b6d40edabf4fa5578871028a213385a6b",
    "before_snapshot_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
    "timeout_seconds": 180,
    "requested_model": null,
    "validator_id": "correction-pytest-v1",
    "validator_timeout_seconds": 30,
    "evaluator_evidence": [
      {
        "relative_path": "expected.json",
        "sha256": "eb43d5725eee0e4b3b6063d28ec2cefead8ea94a386db22e0a88c5f3d9be87cb",
        "byte_length": 432
      },
      {
        "relative_path": "test_result.py",
        "sha256": "4e6281d3288137f54fd5d30f10b3bdd673fc4e9d20698829070e26a609bf2b7b",
        "byte_length": 1530
      }
    ]
  },
  "A": {
    "runtime_state": "completed",
    "runtime_identity": {
      "executable_path": "<local-path-redacted>/codex",
      "resolved_path": "<local-path-redacted>/codex",
      "executable_sha256": "12eb3e81114588aca3b7998f4f19e8997b056aca08e57a7ca7c8a3ec8c652aad",
      "version_text": "codex-cli 0.160.0"
    },
    "task_sha256": "e3250d59192967f48232bbffcf7d2c2b6d40edabf4fa5578871028a213385a6b",
    "requested_model": null,
    "observed_model": null,
    "thread_id": "01a1050e-5b84-7b02-99f8-31d0887799c1",
    "duration_ms": 56215,
    "submitted_context_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "submitted_context_bytes": 0,
    "stdin_write_completed": true,
    "workspace_state": "collected",
    "validator_state": "failed",
    "before_snapshot_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
    "after_snapshot_digest": "3d135022cedc489315af800f1f286397f841a7e7c2535109a62c94c37daa4722",
    "changes": [
      {
        "relative_path": "formatter.py",
        "change_type": "modified",
        "allowed": true
      }
    ],
    "violations": [],
    "artifacts": [
      {
        "relative_path": "formatter.py",
        "sha256": "72cd3da61c29c3c147f2854c07a4ce422fa6976d457834543be6aba57d07c2a5",
        "byte_length": 191
      }
    ],
    "validator_id": "correction-pytest-v1",
    "evaluator_evidence": [
      {
        "relative_path": "expected.json",
        "sha256": "eb43d5725eee0e4b3b6063d28ec2cefead8ea94a386db22e0a88c5f3d9be87cb",
        "byte_length": 432
      },
      {
        "relative_path": "test_result.py",
        "sha256": "4e6281d3288137f54fd5d30f10b3bdd673fc4e9d20698829070e26a609bf2b7b",
        "byte_length": 1530
      }
    ],
    "success": false
  },
  "B_pre_run_recheck_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
  "B": {
    "runtime_state": "completed",
    "runtime_identity": {
      "executable_path": "<local-path-redacted>/codex",
      "resolved_path": "<local-path-redacted>/codex",
      "executable_sha256": "12eb3e81114588aca3b7998f4f19e8997b056aca08e57a7ca7c8a3ec8c652aad",
      "version_text": "codex-cli 0.160.0"
    },
    "task_sha256": "e3250d59192967f48232bbffcf7d2c2b6d40edabf4fa5578871028a213385a6b",
    "requested_model": null,
    "observed_model": null,
    "thread_id": "01a1050f-2ac5-7761-9d89-580285576e30",
    "duration_ms": 49738,
    "submitted_context_sha256": "5b457882ad67a340e8ee5ddf3c12b5896485afa724080385c097e562afc6baa3",
    "submitted_context_bytes": 738,
    "stdin_write_completed": true,
    "workspace_state": "collected",
    "validator_state": "passed",
    "before_snapshot_digest": "ac39550591e6f41f68b72800e04b6065a57e3b25d805e2782e940b65c6f80690",
    "after_snapshot_digest": "ff4206ca5e4eef3c5e13bca305a017cfee0600a0cfb07623fe075f994ed342e8",
    "changes": [
      {
        "relative_path": "formatter.py",
        "change_type": "modified",
        "allowed": true
      }
    ],
    "violations": [],
    "artifacts": [
      {
        "relative_path": "formatter.py",
        "sha256": "aee89a2934ce92f58559752ed23d71e0bb6a281a0bd89afcc78b34ea89817795",
        "byte_length": 191
      }
    ],
    "validator_id": "correction-pytest-v1",
    "evaluator_evidence": [
      {
        "relative_path": "expected.json",
        "sha256": "eb43d5725eee0e4b3b6063d28ec2cefead8ea94a386db22e0a88c5f3d9be87cb",
        "byte_length": 432
      },
      {
        "relative_path": "test_result.py",
        "sha256": "4e6281d3288137f54fd5d30f10b3bdd673fc4e9d20698829070e26a609bf2b7b",
        "byte_length": 1530
      }
    ],
    "context_bundle_digest": "5b457882ad67a340e8ee5ddf3c12b5896485afa724080385c097e562afc6baa3",
    "context_bundle_bytes": 738,
    "run_id": "ff77185e-d390-481c-af46-0d47468d5247",
    "attempt_id": "1f24aa10-f045-4de7-b4c1-6de73769d281",
    "manifest_artifact_id": "083731c8-b122-45a3-910c-b82b75f5c7e2",
    "manifest_digest": "074264379a64bf4800cad2fce2ff18cc7320f57e308631107876e95696643ae8",
    "manifest_byte_length": 8880,
    "success": true
  },
  "comparison_state": "valid",
  "verdict": "improvement_observed",
  "delta": 1,
  "equality_checks": {
    "same_task": true,
    "same_start_snapshot": true,
    "same_runtime_path": true,
    "same_runtime_binary": true,
    "same_runtime_version": true,
    "same_requested_model": true,
    "same_observed_model_if_known": true,
    "independent_thread_if_known": true,
    "same_validator": true,
    "baseline_zero_context": true,
    "kaima_context_exact": true
  },
  "observability_gaps": [
    "effective observed model equality is unverified",
    "same user configuration is assumed but its complete semantic effect is not independently reconstructed",
    "submitted stdin is not model-confirmed final input",
    "internal reasoning is unobservable",
    "server-side/model nondeterminism remains",
    "single A/B order may have order effects",
    "A baseline is external evaluation evidence and is not persisted as a Kaima Run Manifest"
  ],
  "runtime_equality": {
    "executable_sha256": "12eb3e81114588aca3b7998f4f19e8997b056aca08e57a7ca7c8a3ec8c652aad",
    "version_text": "codex-cli 0.160.0",
    "observed_model_status": "unknown_both"
  },
  "cleanup_complete": true
}
```
