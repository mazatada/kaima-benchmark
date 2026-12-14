"""Evaluate captured bytes with trusted pytest files. Linux/WSL, not an OS sandbox."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import math
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

from kaima.workspace_artifacts import CollectedArtifact, MAX_ARTIFACT_BYTES, WorkspaceCollectionResult


OUTPUT_LIMIT_BYTES = 1024 * 1024  # Independently for stdout and stderr.
VALIDATOR_ID = "correction-pytest-v1"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class EvaluatorEvidence:
    relative_path: str
    sha256: str
    byte_length: int


@dataclass(frozen=True)
class CandidateEvidence:
    relative_path: str
    sha256: str
    byte_length: int
    mode: int  # Source Artifact mode; private materialized files use 0600.


@dataclass(frozen=True)
class ValidationResult:
    state: str
    validator_id: str
    evaluator_evidence: tuple[EvaluatorEvidence, ...]
    candidate_evidence: tuple[CandidateEvidence, ...]
    exit_code: int | None
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    duration_ms: int
    failure_reason: str | None
    input_collection_state: str | None


class _Invalid(Exception):
    def __init__(self, reason, state="infra_error"):
        self.reason, self.state = reason, state


def _relative_path(value):
    if (not isinstance(value, str) or not value or value.startswith("/")
            or "\\" in value or "\0" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or value == ".git" or value.startswith(".git/")):
        raise _Invalid("invalid_relative_path")
    value.encode("utf-8")
    return value


def _absolute_path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise _Invalid("invalid_trusted_path")
    str(path).encode("utf-8")
    return Path("/").joinpath(*path.parts[1:])


@contextmanager
def _directory_fd(path):
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_regular(path, *, retain=False):
    """No-follow, bounded-to-observed-size read, with identity checks around it."""
    with _directory_fd(path.parent) as parent:
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise _Invalid("non_regular_evidence_file")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            signature = _signature(before)
            if _signature(os.fstat(fd)) != signature:
                raise _Invalid("evidence_changed_during_read")
            digest, total, content = hashlib.sha256(), 0, bytearray()
            while True:
                chunk = os.read(fd, min(65536, before.st_size - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > before.st_size:
                    raise _Invalid("evidence_changed_during_read")
                digest.update(chunk)
                if retain:
                    content.extend(chunk)
            if (total != before.st_size or _signature(os.fstat(fd)) != signature
                    or _signature(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != signature):
                raise _Invalid("evidence_changed_during_read")
            return digest.hexdigest(), total, signature, bytes(content)
        finally:
            os.close(fd)


def _materialize(root, relative_path, content):
    """Create only fresh regular files below a private directory, without following links."""
    parts = _relative_path(relative_path).split("/")
    with _directory_fd(root) as root_fd:
        parent = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            try:
                body = memoryview(content)
                while body:
                    written = os.write(fd, body)
                    if not written:
                        raise OSError("Evidence write failed")
                    body = body[written:]
            finally:
                os.close(fd)
        finally:
            os.close(parent)


def _verify(files, reason):
    for path, digest, size, signature in files:
        try:
            observed = _read_regular(path)
            if observed[:3] != (digest, size, signature):
                raise _Invalid(reason)
        except (OSError, _Invalid):
            raise _Invalid(reason) from None


def _stop_group(process):
    # Signal descendants even when the original parent exited or closed both pipes.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    else:
        time.sleep(.2)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=1)


def _run_pytest(argv, *, cwd, env, timeout_seconds):
    try:
        process = subprocess.Popen(
            argv, shell=False, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, start_new_session=True,
        )
    except OSError:
        return "infra_error", None, b"", b"", "launch_error"
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    state, reason = None, None
    deadline = time.monotonic() + timeout_seconds
    with selectors.DefaultSelector() as selector:
        try:
            for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, label)
            while selector.get_map() or process.poll() is None:
                if time.monotonic() >= deadline:
                    state, reason = "timeout", "timeout"
                    break
                for key, _ in selector.select(min(.05, max(0, deadline - time.monotonic()))):
                    try:
                        chunk = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    target = buffers[key.data]
                    remaining = OUTPUT_LIMIT_BYTES - len(target)
                    target.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        state, reason = "infra_error", key.data + "_limit_exceeded"
                        break
                if state is not None:
                    break
            if state is None and time.monotonic() >= deadline:
                state, reason = "timeout", "timeout"
        except OSError:
            state, reason = "infra_error", "output_capture_error"
        finally:
            try:
                _stop_group(process)
            except (OSError, subprocess.TimeoutExpired):
                state, reason = "infra_error", "process_cleanup_error"
            process.stdout.close()
            process.stderr.close()
    if state is None:
        state = {0: "passed", 1: "failed"}.get(process.returncode, "infra_error")
        reason = {"passed": None, "failed": "candidate_failed", "infra_error": "pytest_exit_code"}[state]
    return state, process.returncode, bytes(buffers["stdout"]), bytes(buffers["stderr"]), reason


class PytestExternalValidator:
    def evaluate(self, *, collection, evaluator_path, trusted_files, required_artifacts, timeout_seconds):
        started = time.monotonic()
        evaluator_evidence, candidate_evidence = (), ()
        state, exit_code, stdout, stderr, reason = "infra_error", None, b"", b"", None
        input_state = collection.state if isinstance(collection, WorkspaceCollectionResult) else None
        try:
            if (not isinstance(collection, WorkspaceCollectionResult)
                    or input_state not in {"collected", "policy_violation"}
                    or type(timeout_seconds) not in {int, float}
                    or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
                    or isinstance(required_artifacts, (str, bytes))
                    or isinstance(trusted_files, (str, bytes, os.PathLike))):
                raise _Invalid("invalid_configuration")
            required = tuple(_relative_path(path) for path in required_artifacts)
            if not required or len(set(required)) != len(required):
                raise _Invalid("invalid_configuration")
            artifacts = {}
            for item in collection.collected_artifacts:
                if not isinstance(item, CollectedArtifact):
                    raise _Invalid("invalid_artifact")
                path = _relative_path(item.relative_path)
                if path in artifacts:
                    raise _Invalid("duplicate_artifact")
                if (not isinstance(item.content, bytes) or type(item.byte_length) is not int
                        or item.byte_length != len(item.content)):
                    raise _Invalid("artifact_length_mismatch")
                if item.sha256 != hashlib.sha256(item.content).hexdigest():
                    raise _Invalid("artifact_digest_mismatch")
                if type(item.mode) is not int or not 0 <= item.mode <= 0o7777:
                    raise _Invalid("invalid_artifact_mode")
                if item.byte_length > MAX_ARTIFACT_BYTES:
                    raise _Invalid("artifact_too_large")
                artifacts[path] = item
            if not set(required).issubset(artifacts):
                raise _Invalid("required_artifact_missing", "failed")
            evaluator = _absolute_path(evaluator_path)
            trusted = tuple(_absolute_path(path) for path in trusted_files)
            if (evaluator not in trusted or len(set(trusted)) != len(trusted)
                    or any(path.parent != evaluator.parent for path in trusted)):
                raise _Invalid("invalid_trusted_configuration")
            for path in trusted:
                _relative_path(path.name)

            with tempfile.TemporaryDirectory(prefix="kaima-validator-", ignore_cleanup_errors=True) as temporary:
                root = Path(temporary)
                candidate, grading, home, scratch = (root / name for name in ("candidate", "trusted", "home", "tmp"))
                for directory in (candidate, grading, home, scratch):
                    directory.mkdir(mode=0o700)
                config = root / "pytest.ini"
                config.write_text("[pytest]\n", encoding="utf-8")
                source_checks, grading_checks, candidate_checks, evidence = [], [], [], []
                for path in sorted(trusted, key=lambda path: path.name):
                    digest, size, signature, body = _read_regular(path, retain=True)
                    evidence.append(EvaluatorEvidence(path.name, digest, size))
                    source_checks.append((path, digest, size, signature))
                    staged = grading / path.name
                    _materialize(grading, path.name, body)
                    observed = _read_regular(staged)
                    if observed[:2] != (digest, size):
                        raise _Invalid("evaluator_materialization_mismatch")
                    grading_checks.append((staged, digest, size, observed[2]))
                evaluator_evidence = tuple(evidence)
                for path, item in sorted(artifacts.items()):
                    _materialize(candidate, path, item.content)
                    observed = _read_regular(candidate / path)
                    if observed[:2] != (item.sha256, item.byte_length):
                        raise _Invalid("candidate_materialization_mismatch")
                    candidate_checks.append((candidate / path, item.sha256, item.byte_length, observed[2]))
                candidate_evidence = tuple(CandidateEvidence(item.relative_path, item.sha256, item.byte_length, item.mode)
                                           for _, item in sorted(artifacts.items()))
                env = {
                    "PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                    "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "KAIMA_CANDIDATE_WORKSPACE": str(candidate),
                    "HOME": str(home), "TMPDIR": str(scratch),
                }
                # -I/-B protect Python startup; -s makes output limits effective immediately.
                argv = [sys.executable, "-I", "-B", "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
                        "--noconftest", "-c", str(config), "--rootdir", str(grading), str(grading / evaluator.name)]
                _verify(source_checks + grading_checks, "evaluator_integrity_changed")
                _verify(candidate_checks, "candidate_integrity_changed")
                state, exit_code, stdout, stderr, reason = _run_pytest(
                    argv, cwd=root, env=env, timeout_seconds=timeout_seconds,
                )
                # Integrity failure overrides even a zero exit code (or timeout).
                _verify(candidate_checks, "candidate_integrity_changed")
                _verify(source_checks + grading_checks, "evaluator_integrity_changed")
        except _Invalid as error:
            state, reason = error.state, error.reason
        except (OSError, ValueError, TypeError, OverflowError):
            state, reason = "infra_error", "invalid_input_or_filesystem_error"
        return ValidationResult(state, VALIDATOR_ID, evaluator_evidence, candidate_evidence, exit_code,
                                stdout, stderr, int((time.monotonic() - started) * 1000), reason, input_state)
