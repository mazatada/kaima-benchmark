"""One explicitly invoked real Codex smoke. Never run by the normal test suite."""

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kaima.codex_adapter import CodexCLIAdapter


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--executable", default="codex")
parser.add_argument("--timeout-seconds", type=float, default=120)
args = parser.parse_args()
task = "Reply with a short confirmation that you received the supplied context. Do not modify any files."
context = "Kaima Task 6 transport smoke.\n短いUTF-8 Contextです。\n"

with tempfile.TemporaryDirectory(prefix="kaima-codex-smoke-") as directory:
    workspace = Path(directory)
    subprocess.run(["git", "init", "-q", str(workspace)], shell=False, check=True, capture_output=True)
    result = CodexCLIAdapter(executable=args.executable).run(
        task=task, context=context, workspace=workspace, timeout_seconds=args.timeout_seconds,
    )
    identity = result.runtime_identity
    # Allowlist operational facts only. Raw JSONL/stderr/message remain in memory:
    # diagnostics can contain credentials or user configuration details.
    diagnostic = (result.stdout_jsonl.decode("utf-8", errors="replace") + result.stderr_text).lower()
    auth_hint = result.state != "completed" and any(marker in diagnostic for marker in (
        "unauthorized", "authentication", "not logged in", "401", "login required", "invalid_api_key",
    ))
    print(json.dumps({
        "state": result.state, "exit_code": result.exit_code,
        "runtime_identity": asdict(identity) if identity else None,
        "argv": [identity.resolved_path, "exec", "--json", "--ephemeral", "--sandbox",
                 "workspace-write", "-C", str(workspace), "--", task] if identity else None,
        "submitted_context_sha256": result.submitted_context_sha256,
        "submitted_context_byte_length": result.submitted_context_byte_length,
        "stdin_write_completed": result.stdin_write_completed,
        "context_digest_matches": result.submitted_context_sha256 == hashlib.sha256(context.encode()).hexdigest(),
        "thread_started_observed": result.thread_id is not None,
        "terminal_event": result.terminal_event,
        "final_agent_message_obtained": result.final_agent_message is not None,
        "requested_model": result.requested_model, "observed_model": result.observed_model,
        "duration_ms": result.duration_ms, "failure_reason": result.failure_reason,
        "authentication_failure_hint": auth_hint,
    }, ensure_ascii=False, indent=2))
raise SystemExit(0 if result.state == "completed" else 1)
