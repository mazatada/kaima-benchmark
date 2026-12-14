"""Public codex exec boundary for Linux/WSL. No DB, policy, selection or evaluation."""

from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import time


@dataclass(frozen=True)
class CodexRuntimeIdentity:
    executable_path: str
    resolved_path: str
    executable_sha256: str
    version_text: str


@dataclass(frozen=True)
class CodexRunResult:
    state: str
    exit_code: int | None
    runtime_identity: CodexRuntimeIdentity | None
    task_sha256: str
    submitted_context_sha256: str
    submitted_context_byte_length: int
    stdin_write_completed: bool
    requested_model: str | None
    observed_model: str | None
    thread_id: str | None
    terminal_event: str | None
    final_agent_message: str | None = field(repr=False)
    stdout_jsonl: bytes = field(repr=False)
    stderr_text: str = field(repr=False)
    duration_ms: int
    failure_reason: str | None


@dataclass(frozen=True)
class _Capture:
    state: str | None = None
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    written: int = 0
    write_completed: bool = False


def _kill_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def _capture(argv, *, workspace, body, deadline, cancel_event):
    """Drain both pipes while writing exact bytes; bound shutdown even for inherited pipes."""
    if cancel_event is not None and cancel_event.is_set():
        return _Capture(state="cancelled")
    if time.monotonic() >= deadline:
        return _Capture(state="timeout")
    try:
        process = subprocess.Popen(
            argv, shell=False, cwd=workspace, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
        )
    except OSError:
        return _Capture(state="launch_error")
    stdout, stderr = bytearray(), bytearray()
    written, write_completed = 0, False
    stopped, terminate_at, kill_at = None, None, None
    with selectors.DefaultSelector() as selector:
        def close(stream):
            try:
                selector.unregister(stream)
            except KeyError:
                pass
            stream.close()

        try:
            for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, label)
            if body:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                process.stdin.close()
                write_completed = True
            while selector.get_map() or process.poll() is None:
                now = time.monotonic()
                if stopped is None:
                    if cancel_event is not None and cancel_event.is_set():
                        stopped = "cancelled"
                    elif now >= deadline:
                        stopped = "timeout"
                if stopped is not None and terminate_at is None:
                    _kill_group(process, signal.SIGTERM)
                    terminate_at = now
                    if not process.stdin.closed:
                        close(process.stdin)
                # Always signal the group, even if the original parent already exited.
                if terminate_at is not None and kill_at is None and now - terminate_at >= .25:
                    _kill_group(process, signal.SIGKILL)
                    kill_at = now
                if kill_at is not None and now - kill_at >= .5:
                    break
                for key, _ in selector.select(.05):
                    stream = key.fileobj
                    if key.data == "stdin":
                        try:
                            size = os.write(stream.fileno(), body[written:written + 65536])
                            written += size
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            close(stream)
                            continue
                        if written == len(body):
                            close(stream)
                            write_completed = True
                    else:
                        try:
                            chunk = os.read(stream.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if chunk:
                            (stdout if key.data == "stdout" else stderr).extend(chunk)
                        else:
                            close(stream)
            # EOF/exit can end the loop in the same iteration as a cancel/deadline.
            # Do not issue completed just because there is no next select cycle.
            if stopped is None:
                if cancel_event is not None and cancel_event.is_set():
                    stopped = "cancelled"
                elif time.monotonic() >= deadline:
                    stopped = "timeout"
        except OSError:
            stopped = stopped or "protocol_error"
        finally:
            # On cancellation, a child may have closed its pipes yet kept running.
            if stopped is not None or process.poll() is None:
                _kill_group(process, signal.SIGKILL)
            for stream in (process.stdin, process.stdout, process.stderr):
                if not stream.closed:
                    close(stream)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                stopped = stopped or "timeout"
    return _Capture(stopped, process.returncode, bytes(stdout), bytes(stderr), written, write_completed)


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Ambiguous JSON object")
        value[key] = item
    return value


def _invalid_constant(value):
    raise ValueError("Not a JSON number")


def _interpret(raw):
    """Only public events. Unknown optional types stay in the untouched raw stream."""
    thread_id, final_message, terminal = None, None, None
    invalid, failed, error_seen = False, False, False
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return True, False, None, None, None
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line, object_pairs_hook=_object, parse_constant=_invalid_constant)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError()
            kind = event["type"]
            if kind == "thread.started":
                value = event.get("thread_id")
                if isinstance(value, str):
                    thread_id = value
            elif kind == "turn.started":
                terminal = None
            elif kind == "turn.completed":
                terminal = kind
            elif kind == "turn.failed":
                failed, terminal = True, kind
            elif kind == "error":
                error_seen = True
            elif kind == "item.completed":
                item = event.get("item")
                if not isinstance(item, dict):
                    raise ValueError()
                if item.get("type") == "agent_message":
                    if not isinstance(item.get("text"), str):
                        raise ValueError()
                    final_message = item["text"]
        except (ValueError, TypeError, RecursionError):
            invalid = True
    if failed:
        terminal = "turn.failed"
    elif error_seen and terminal != "turn.completed":
        failed, terminal = True, "error"
    return invalid, failed, thread_id, terminal, final_message


def _utf8(value, label, *, nonempty=False, nul_ok=False):
    if not isinstance(value, str) or (not nul_ok and "\0" in value) or (nonempty and not value.strip()):
        raise ValueError(f"{label} must be a {'nonempty ' if nonempty else ''}NUL-free string")
    try:
        return value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"{label} must be UTF-8 encodable") from None


def _signature(path):
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class CodexCLIAdapter:
    def __init__(self, *, executable="codex"):
        self.executable = os.fspath(executable)

    def run(self, *, task, context, workspace, timeout_seconds, cancel_event=None, model=None):
        started = time.monotonic()
        task_bytes = _utf8(task, "task", nonempty=True)
        if task == "-":
            raise ValueError("The CLI reserves task '-' for stdin-as-instruction mode")
        context_bytes = _utf8(context, "context", nul_ok=True)
        if model is not None:
            _utf8(model, "model", nonempty=True)
            if model.startswith("-"):
                raise ValueError("model must not start with an option prefix")
        if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        workspace = Path(workspace)
        if not workspace.is_absolute() or workspace.is_symlink() or not workspace.is_dir():
            raise ValueError("workspace must be an absolute existing directory, not a symlink root")
        workspace = workspace.resolve(strict=True)
        deadline = started + timeout_seconds
        identity = None

        def result(state, *, capture=None, reason=None, parsed=(False, False, None, None, None)):
            capture = capture or _Capture()
            return CodexRunResult(
                state, capture.exit_code, identity, hashlib.sha256(task_bytes).hexdigest(),
                hashlib.sha256(context_bytes[:capture.written]).hexdigest(), capture.written,
                capture.write_completed, model, None, parsed[2], parsed[3], parsed[4],
                capture.stdout, capture.stderr.decode("utf-8", errors="replace"),
                round((time.monotonic() - started) * 1000), reason,
            )

        if os.name != "posix":
            return result("launch_error", reason="Linux/WSL is required")
        # A public Git check only; do not collect worktree files, status or diffs.
        git = _capture(["git", "-C", str(workspace), "rev-parse", "--is-inside-work-tree"],
                       workspace=workspace, body=b"", deadline=deadline, cancel_event=cancel_event)
        if git.state:
            return result(git.state, reason="Workspace check did not complete")
        if git.exit_code != 0 or git.stdout.strip() != b"true":
            raise ValueError("workspace must be inside a Git working tree")
        try:
            found = shutil.which(self.executable)
            if found is None:
                return result("launch_error", reason="Codex executable not found")
            executable_path = str(Path(found).absolute())
            resolved = Path(found).resolve(strict=True)
            if not stat.S_ISREG(resolved.stat().st_mode):
                return result("launch_error", reason="Codex executable is not a regular file")
            signature = _signature(resolved)
            with resolved.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            version = _capture([str(resolved), "--version"], workspace=workspace, body=b"",
                               deadline=deadline, cancel_event=cancel_event)
            if version.state:
                return result(version.state, reason="Codex version probe did not complete")
            if version.exit_code != 0 or not version.stdout.strip():
                return result("launch_error", reason="Codex version probe failed")
            version_text = version.stdout.decode("utf-8").strip()
            if _signature(resolved) != signature:
                return result("launch_error", reason="Codex executable changed during identity capture")
            identity = CodexRuntimeIdentity(executable_path, str(resolved), digest, version_text)
        except (OSError, ValueError):
            return result("launch_error", reason="Codex runtime identity could not be captured")
        argv = [str(resolved), "exec", "--json", "--ephemeral", "--sandbox", "workspace-write",
                "-C", str(workspace)]
        if model is not None:
            argv.extend(["--model", model])
        argv.extend(["--", task])
        capture = _capture(argv, workspace=workspace, body=context_bytes,
                           deadline=deadline, cancel_event=cancel_event)
        parsed = _interpret(capture.stdout)
        invalid, failed, _, terminal, _ = parsed
        if capture.state:
            return result(capture.state, capture=capture, parsed=parsed, reason="Codex process did not complete normally")
        if capture.exit_code != 0 or failed:
            return result("runtime_failed", capture=capture, parsed=parsed, reason="Codex runtime reported failure")
        if invalid or terminal != "turn.completed" or not capture.write_completed:
            return result("protocol_error", capture=capture, parsed=parsed,
                          reason="Valid completion and complete stdin transport are required")
        return result("completed", capture=capture, parsed=parsed)
