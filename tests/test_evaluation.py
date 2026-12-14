"""Task 8 evaluates captured bytes, using the unchanged trusted pytest evaluator."""

from dataclasses import FrozenInstanceError, replace
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

import kaima.evaluation as evaluation
from kaima.evaluation import PytestExternalValidator
from kaima.workspace_artifacts import CollectedArtifact, WorkspaceArtifactCollector, WorkspaceCollectionResult


ROOT = Path(__file__).resolve().parents[1]
EVALUATOR = ROOT / "fixtures/correction/evaluator/test_result.py"
CORRECT = b"def format_tag(namespace, name):\n    return namespace + '/' + name\n"


def artifact(content=CORRECT, path="formatter.py"):
    return CollectedArtifact(path, hashlib.sha256(content).hexdigest(), len(content), 0o644, content)


def collection(*artifacts, state="collected"):
    return WorkspaceCollectionResult(state, "before", "after", (), tuple(artifacts), ())


def evaluate(value, evaluator=EVALUATOR, trusted=None, timeout=10):
    return PytestExternalValidator().evaluate(
        collection=value, evaluator_path=evaluator,
        trusted_files=trusted if trusted is not None else (evaluator, evaluator.with_name("expected.json")),
        required_artifacts=("formatter.py",), timeout_seconds=timeout,
    )


@pytest.mark.parametrize("body,state,code", [
    (CORRECT, "passed", 0),
    (CORRECT.replace(b"'/'", b"':'"), "failed", 1),
    (b"def format_tag(namespace, name):\n    return (namespace + '/' + name).lower()\n", "failed", 1),
    (b"def format_tag(namespace, name):\n    return 'alpha/beta'\n", "failed", 1),
    ((ROOT / "fixtures/correction/workspace/formatter.py").read_bytes(), "failed", 1),
    (b"def format_tag(:\n", "failed", 1),
], ids=["correct", "colon", "lowercase", "hardcoded", "unimplemented", "syntax_error"])
def test_frozen_evaluator_verdict(body, state, code):
    result = evaluate(collection(artifact(body)))
    assert (result.state, result.exit_code) == (state, code), (result.failure_reason, result.stdout, result.stderr)
    assert result.candidate_evidence[0].sha256 == hashlib.sha256(body).hexdigest()
    assert result.candidate_evidence[0].byte_length == len(body)


def test_missing_artifact_does_not_launch_pytest(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Must not launch pytest"))
    result = evaluate(collection())
    assert (result.state, result.failure_reason, result.exit_code) == ("failed", "required_artifact_missing", None)


def test_uses_collected_bytes_after_runtime_workspace_is_removed(tmp_path):
    workspace = tmp_path / "runtime"
    shutil.copytree(ROOT / "fixtures/correction/workspace", workspace)
    collector = WorkspaceArtifactCollector()
    before = collector.snapshot(workspace)
    (workspace / "formatter.py").write_bytes(CORRECT)
    captured = collector.collect(workspace=workspace, baseline=before, allowed_paths=("formatter.py",))
    shutil.rmtree(workspace)
    assert evaluate(captured).state == "passed"


def synthetic(tmp_path, source, name="test_synthetic.py"):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return path


def no_launch(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Must not launch pytest"))


@pytest.mark.parametrize("change,reason", [
    ({"sha256": "0" * 64}, "artifact_digest_mismatch"),
    ({"byte_length": 1}, "artifact_length_mismatch"),
    ({"content": bytearray(CORRECT)}, "artifact_length_mismatch"),
    ({"mode": -1}, "invalid_artifact_mode"),
    ({"mode": True}, "invalid_artifact_mode"),
])
def test_corrupt_artifact_fails_before_launch(monkeypatch, change, reason):
    no_launch(monkeypatch)
    result = evaluate(collection(replace(artifact(), **change)))
    assert (result.state, result.failure_reason, result.exit_code) == ("infra_error", reason, None)


def test_duplicate_artifact_fails_before_launch(monkeypatch):
    no_launch(monkeypatch)
    result = evaluate(collection(artifact(), artifact()))
    assert (result.state, result.failure_reason) == ("infra_error", "duplicate_artifact")


@pytest.mark.parametrize("path", ["/absolute", "../formatter.py", "./formatter.py", "dir//file", "a/../b",
                                     "dir/./file", "a\\b", "bad\0file", "", ".git", ".git/config", "bad\udcff"])
def test_unsafe_artifact_path_fails_before_launch(monkeypatch, path):
    no_launch(monkeypatch)
    assert evaluate(collection(artifact(path=path))).state == "infra_error"


def test_colliding_paths_fail_before_launch(monkeypatch):
    no_launch(monkeypatch)
    result = evaluate(collection(artifact(), artifact(b"child", "formatter.py/child")))
    assert result.state == "infra_error"


def test_artifact_over_task7_limit_fails_before_launch(monkeypatch):
    no_launch(monkeypatch)
    result = evaluate(collection(artifact(b"x" * (8 * 1024 * 1024 + 1))))
    assert (result.state, result.failure_reason) == ("infra_error", "artifact_too_large")


@pytest.mark.parametrize("mutation", ["unchanged", "deleted", "symlink", "directory"])
def test_task7_missing_required_artifact_is_failed_without_pytest(tmp_path, monkeypatch, mutation):
    workspace = tmp_path / "runtime"
    shutil.copytree(ROOT / "fixtures/correction/workspace", workspace)
    collector = WorkspaceArtifactCollector()
    before = collector.snapshot(workspace)
    if mutation != "unchanged":
        (workspace / "formatter.py").unlink()
    if mutation == "symlink":
        (workspace / "formatter.py").symlink_to(tmp_path / "missing-external-target")
    if mutation == "directory":
        (workspace / "formatter.py").mkdir()
    captured = collector.collect(workspace=workspace, baseline=before, allowed_paths=("formatter.py",))
    no_launch(monkeypatch)
    result = evaluate(captured)
    assert (result.state, result.failure_reason) == ("failed", "required_artifact_missing")


def test_policy_violation_is_independent_of_validator_pass():
    value = collection(artifact(), state="policy_violation")
    result = evaluate(value)
    assert (result.state, result.input_collection_state) == ("passed", "policy_violation")
    assert value.state == "policy_violation"
    assert not hasattr(result, "task_success")


def test_evidence_identity_order_and_immutability():
    value = collection(artifact(path="z.txt"), artifact(), artifact(path="a.txt"))
    result = evaluate(value)
    assert result.state == "passed"
    assert result.validator_id == "correction-pytest-v1"
    assert [e.relative_path for e in result.candidate_evidence] == ["a.txt", "formatter.py", "z.txt"]
    assert [e.relative_path for e in result.evaluator_evidence] == ["expected.json", "test_result.py"]
    for evidence in result.evaluator_evidence:
        body = (EVALUATOR.parent / evidence.relative_path).read_bytes()
        assert (evidence.sha256, evidence.byte_length) == (hashlib.sha256(body).hexdigest(), len(body))
    assert all(e.mode == 0o644 for e in result.candidate_evidence)
    assert isinstance(result.candidate_evidence, tuple) and isinstance(result.evaluator_evidence, tuple)
    with pytest.raises(FrozenInstanceError):
        result.state = "failed"
    with pytest.raises(FrozenInstanceError):
        result.candidate_evidence[0].sha256 = "wrong"
    with pytest.raises(FrozenInstanceError):
        result.evaluator_evidence[0].byte_length = 0
    assert result.duration_ms >= 0


def test_private_materialization_environment_argv_and_cleanup(tmp_path, monkeypatch):
    dangerous_env = {
        "OPENAI_API_KEY": "synthetic-key", "CODEX_HOME": "synthetic-codex-home",
        "SSH_AUTH_SOCK": "synthetic-ssh-socket", "GITHUB_TOKEN": "synthetic-github-token",
        "AWS_SECRET_ACCESS_KEY": "synthetic-cloud-key", "PYTHONPATH": "synthetic-pythonpath",
        "PYTEST_ADDOPTS": "--invalid-host-option", "PYTEST_PLUGINS": "missing_host_plugin",
        "HOME": "/synthetic-host-home",
    }
    for key, value in dangerous_env.items():
        monkeypatch.setenv(key, value)
    path = synthetic(tmp_path, '''import os, stat
from pathlib import Path
def test_environment():
    for key in ("OPENAI_API_KEY", "CODEX_HOME", "SSH_AUTH_SOCK", "GITHUB_TOKEN",
                "AWS_SECRET_ACCESS_KEY", "PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        assert key not in os.environ
    root = Path(os.environ["KAIMA_CANDIDATE_WORKSPACE"])
    assert root.is_absolute() and stat.S_IMODE(root.stat().st_mode) == 0o700
    assert {p.name for p in root.iterdir()} == {"formatter.py"}
    assert (root / "formatter.py").is_file() and not (root / "formatter.py").is_symlink()
    assert stat.S_IMODE((root / "formatter.py").stat().st_mode) == 0o600
    home = Path(os.environ["HOME"])
    assert home.is_absolute() and list(home.iterdir()) == []
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert os.environ["PYTHONNOUSERSITE"] == "1"
    assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    os.write(1, b"SYNTHETIC-STDOUT-SECRET")
    os.write(2, b"SYNTHETIC-STDERR-SECRET")
''')
    original, launches = subprocess.Popen, []

    def observe(argv, **kwargs):
        launches.append((argv, kwargs))
        assert kwargs["shell"] is False and kwargs["start_new_session"] is True
        assert argv[:5] == [sys.executable, "-I", "-B", "-m", "pytest"]
        assert "--noconftest" in argv and "-s" in argv
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert set(kwargs["env"]) == {"PATH", "LANG", "LC_ALL", "PYTHONNOUSERSITE",
                                        "PYTHONDONTWRITEBYTECODE", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                                        "KAIMA_CANDIDATE_WORKSPACE", "HOME", "TMPDIR"}
        candidate = Path(kwargs["env"]["KAIMA_CANDIDATE_WORKSPACE"])
        assert (candidate / "formatter.py").read_bytes() == CORRECT
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    result = evaluate(collection(artifact()), path, (path,))
    assert result.state == "passed", (result.stdout, result.stderr)
    assert b"SYNTHETIC-STDOUT-SECRET" in result.stdout and b"SYNTHETIC-STDERR-SECRET" not in result.stdout
    assert b"SYNTHETIC-STDERR-SECRET" in result.stderr and b"SYNTHETIC-STDOUT-SECRET" not in result.stderr
    assert "SYNTHETIC-STDOUT-SECRET" not in repr(result) and "SYNTHETIC-STDERR-SECRET" not in repr(result)
    assert len(launches) == 1
    assert not Path(launches[0][1]["cwd"]).exists()


def test_shell_metacharacters_and_nested_candidate_paths(tmp_path, monkeypatch):
    parent = tmp_path / "日本語 space ' ; $(touch SHELL_SENTINEL)"
    parent.mkdir()
    path = synthetic(parent, "def test_ok():\n    assert True\n", name="test_評価 ' ; $.py")
    # Also exercise unusual absolute candidate paths via the temp parent.
    monkeypatch.setattr(evaluation.tempfile, "tempdir", str(parent))
    extra = "日本語 dir ' ; $/file ' ; $.txt"
    result = evaluate(collection(artifact(), artifact(b"extra", extra)), path, (path,))
    assert result.state == "passed", (result.stdout, result.stderr)
    assert extra in [e.relative_path for e in result.candidate_evidence]
    assert not (parent / "SHELL_SENTINEL").exists()


def test_does_not_load_ambient_pytest_configuration_or_conftest(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --invalid-inherited-option\n")
    (tmp_path / "conftest.py").write_text("raise RuntimeError('Ambient conftest executed')\n")
    path = synthetic(tmp_path, "def test_ok():\n    assert True\n")
    result = evaluate(collection(artifact()), path, (path,))
    assert result.state == "passed", (result.stdout, result.stderr)


@pytest.mark.parametrize("change", ["content", "delete", "symlink"])
def test_self_mutating_candidate_overrides_exit_zero(tmp_path, change):
    target = tmp_path / "outside.py"
    target.write_bytes(CORRECT)
    mutation = {
        "content": "Path(__file__).write_bytes(b'changed after capture')",
        "delete": "Path(__file__).unlink()",
        "symlink": f"Path(__file__).unlink(); Path(__file__).symlink_to({str(target)!r})",
    }[change]
    body = ("from pathlib import Path\n" + mutation + "\n").encode() + CORRECT
    result = evaluate(collection(artifact(body)))
    assert result.exit_code == 0
    assert (result.state, result.failure_reason) == ("infra_error", "candidate_integrity_changed")
    assert target.read_bytes() == CORRECT


@pytest.mark.parametrize("change", ["source", "staged", "support"])
def test_evaluator_mutation_overrides_exit_zero(tmp_path, change):
    path = tmp_path / "test_mutation.py"
    support = tmp_path / "expected.json"
    support.write_text("{}")
    target = {"source": repr(str(path)), "staged": "__file__", "support": repr(str(support))}[change]
    path.write_text(f"from pathlib import Path\nPath({target}).write_text('changed')\ndef test_ok():\n    assert True\n")
    result = evaluate(collection(artifact()), path, (path, support))
    assert result.exit_code == 0
    assert (result.state, result.failure_reason) == ("infra_error", "evaluator_integrity_changed")


def test_materialization_mismatch_prevents_launch(monkeypatch):
    original = evaluation._materialize

    def corrupt(root, path, body):
        original(root, path, body)
        if root.name == "candidate":
            (root / path).write_bytes(b"different bytes")

    monkeypatch.setattr(evaluation, "_materialize", corrupt)
    no_launch(monkeypatch)
    result = evaluate(collection(artifact()))
    assert (result.state, result.failure_reason) == ("infra_error", "candidate_materialization_mismatch")


@pytest.mark.parametrize("ancestor", [False, True])
def test_prelaunch_candidate_symlink_race_does_not_follow(tmp_path, monkeypatch, ancestor):
    external = tmp_path / "outside"
    external.mkdir()
    (external / "formatter.py").write_bytes(b"MUST NOT READ")
    original, changed = evaluation._read_regular, []

    def replace_after_initial_check(path, **kwargs):
        value = original(path, **kwargs)
        if path.parent.name == "candidate" and not changed:
            changed.append(path)
            path.unlink()
            if ancestor:
                path.parent.rmdir()
                path.parent.symlink_to(external, target_is_directory=True)
            else:
                path.symlink_to(external / "formatter.py")
        return value

    original_read = os.read

    def guard(fd, size):
        assert os.readlink(f"/proc/self/fd/{fd}") != str(external / "formatter.py")
        return original_read(fd, size)

    monkeypatch.setattr(evaluation, "_read_regular", replace_after_initial_check)
    monkeypatch.setattr(os, "read", guard)
    no_launch(monkeypatch)
    result = evaluate(collection(artifact()))
    assert (result.state, result.failure_reason) == ("infra_error", "candidate_integrity_changed")
    assert (external / "formatter.py").read_bytes() == b"MUST NOT READ"


@pytest.mark.parametrize("code,expected", [(0, "passed"), (1, "failed"), (2, "infra_error"), (3, "infra_error"),
                                           (4, "infra_error"), (5, "infra_error"), (17, "infra_error")])
def test_process_exit_code_not_stdout_controls_verdict(tmp_path, code, expected):
    path = synthetic(tmp_path, f"import os\nos.write(1, b'PASSED FAILED whatever')\nos._exit({code})\n")
    result = evaluate(collection(artifact()), path, (path,))
    assert (result.state, result.exit_code) == (expected, code)


def test_real_no_tests_collected_is_infra_error(tmp_path):
    path = synthetic(tmp_path, "answer = 42\n")
    result = evaluate(collection(artifact()), path, (path,))
    assert (result.state, result.exit_code) == ("infra_error", 5)


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory", "fifo", "ancestor_symlink"])
def test_unsafe_evaluator_fails_without_launch(tmp_path, monkeypatch, kind):
    real = synthetic(tmp_path, "def test_ok():\n    pass\n")
    path = tmp_path / "test_bad.py"
    if kind == "symlink":
        path.symlink_to(real)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "ancestor_symlink":
        parent = tmp_path / "link"
        parent.symlink_to(tmp_path, target_is_directory=True)
        path = parent / real.name
    no_launch(monkeypatch)
    start = time.monotonic()
    assert evaluate(collection(artifact()), path, (path,)).state == "infra_error"
    assert time.monotonic() - start < 1


@pytest.mark.parametrize("configuration", [
    {"trusted_files": ()}, {"trusted_files": (EVALUATOR, EVALUATOR)},
    {"trusted_files": EVALUATOR}, {"trusted_files": None},
    {"trusted_files": (EVALUATOR, ROOT / "README.md")}, {"evaluator_path": "relative.py"},
    {"required_artifacts": "formatter.py"}, {"required_artifacts": ()},
    {"required_artifacts": ("formatter.py", "formatter.py")}, {"required_artifacts": ("../escape",)},
    {"timeout_seconds": 0}, {"timeout_seconds": -1}, {"timeout_seconds": float("nan")},
    {"timeout_seconds": float("inf")}, {"timeout_seconds": True}, {"collection": None},
])
def test_invalid_configuration_is_infra_error(monkeypatch, configuration):
    no_launch(monkeypatch)
    args = dict(collection=collection(artifact()), evaluator_path=EVALUATOR,
                trusted_files=(EVALUATOR, EVALUATOR.with_name("expected.json")),
                required_artifacts=("formatter.py",), timeout_seconds=10)
    args.update(configuration)
    result = PytestExternalValidator().evaluate(**args)
    assert result.state == "infra_error"


def test_launch_failure_is_infra_error_without_exception_text(monkeypatch):
    def denied(*args, **kwargs):
        raise OSError("SYNTHETIC-SENSITIVE-LAUNCH-DETAIL")
    monkeypatch.setattr(subprocess, "Popen", denied)
    result = evaluate(collection(artifact()))
    assert (result.state, result.failure_reason, result.exit_code) == ("infra_error", "launch_error", None)
    assert "SYNTHETIC-SENSITIVE" not in repr(result)


def test_timeout_and_cleanup(tmp_path, monkeypatch):
    path = synthetic(tmp_path, "import time\ntime.sleep(30)\n")
    original, roots = evaluation._run_pytest, []

    def observe(*args, **kwargs):
        roots.append(kwargs["cwd"])
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluation, "_run_pytest", observe)
    start = time.monotonic()
    result = evaluate(collection(artifact()), path, (path,), timeout=.3)
    assert result.state == "timeout"
    assert time.monotonic() - start < 3
    assert roots and not roots[0].exists()


def process_running(pid):
    status = Path(f"/proc/{pid}/stat")
    return status.exists() and status.read_text().split()[2] != "Z"


def test_timeout_kills_sigterm_ignoring_child_group(tmp_path):
    pidfile = tmp_path / "child.pid"
    child = ("import os, signal, time; from pathlib import Path; "
             "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             f"Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(30)")
    path = synthetic(tmp_path, "import subprocess, sys, signal, time\n"
                     "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                     f"subprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(30)\n")
    try:
        result = evaluate(collection(artifact()), path, (path,), timeout=.7)
        assert result.state == "timeout"
        assert pidfile.exists(), "Child did not start before the timeout"
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 1
        while process_running(pid) and time.monotonic() < deadline:
            time.sleep(.01)
        assert not process_running(pid)
    finally:
        if pidfile.exists() and process_running(int(pidfile.read_text())):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("fd,label", [(1, "stdout"), (2, "stderr")])
def test_output_overflow_is_bounded_and_terminates(tmp_path, fd, label):
    path = synthetic(tmp_path, f"import os, time\nfor _ in range(1000):\n    os.write({fd}, b'x' * 65536)\ntime.sleep(30)\n")
    start = time.monotonic()
    result = evaluate(collection(artifact()), path, (path,), timeout=5)
    assert (result.state, result.failure_reason) == ("infra_error", label + "_limit_exceeded")
    assert len(getattr(result, label)) == evaluation.OUTPUT_LIMIT_BYTES
    assert len(result.stdout) <= evaluation.OUTPUT_LIMIT_BYTES and len(result.stderr) <= evaluation.OUTPUT_LIMIT_BYTES
    assert time.monotonic() - start < 3
