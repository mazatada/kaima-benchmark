"""Filesystem evidence tests. Known bytes are compared; generated code is never executed."""

from dataclasses import FrozenInstanceError, asdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
from unittest.mock import Mock

import pytest

from kaima.codex_adapter import CodexCLIAdapter
import kaima.workspace_artifacts as filesystem
from kaima.workspace_artifacts import (
    MAX_ARTIFACT_BYTES, WorkspaceArtifactCollector, WorkspaceArtifactTooLarge, WorkspaceCaptureError,
)


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/correction/workspace"
OUTPUT = ('# 日本語、改行と引用符を含む既知bytes\r\n'
          'def format_tag(namespace: str, name: str) -> str:\n'
          '    return f"{namespace}/{name}"\n').encode("utf-8")


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    shutil.copytree(FIXTURE, root)
    return root


@pytest.fixture
def collector():
    return WorkspaceArtifactCollector()


def collect(collector, workspace, before, allowed_paths=("formatter.py",)):
    return collector.collect(workspace=workspace, baseline=before, allowed_paths=allowed_paths)


def by_path(snapshot):
    return {entry.relative_path: entry for entry in snapshot.entries}


def test_fixture_baseline_and_exact_immutable_collection(collector, workspace):
    before = collector.snapshot(workspace)
    assert [entry.relative_path for entry in before.entries] == ["formatter.py", "specification.md"]
    identity = before.root_identity
    assert (identity.resolved_root, identity.st_dev, identity.st_ino) == (
        str(workspace.resolve()), workspace.stat().st_dev, workspace.stat().st_ino,
    )
    (workspace / "formatter.py").write_bytes(OUTPUT)
    result = collect(collector, workspace, before)
    assert result.state == "collected" and not result.violation_paths
    assert [(c.relative_path, c.change_type, c.allowed) for c in result.changes] == [("formatter.py", "modified", True)]
    artifact, = result.collected_artifacts
    assert artifact.content == OUTPUT
    assert artifact.sha256 == hashlib.sha256(OUTPUT).hexdigest() == result.changes[0].after.sha256
    assert artifact.byte_length == len(OUTPUT) == result.changes[0].after.byte_length
    assert artifact.mode == stat.S_IMODE((workspace / "formatter.py").stat().st_mode)
    assert result.before_snapshot_digest == before.snapshot_digest
    assert result.after_snapshot_digest == collector.snapshot(workspace).snapshot_digest
    assert not hasattr(result.changes[0], "content")
    assert repr(OUTPUT) not in repr(result) and repr(OUTPUT) not in repr(artifact)
    (workspace / "formatter.py").write_bytes(b"later unrelated contents")
    assert artifact.content == OUTPUT
    for item, attr, value in [(result, "state", "task_success"), (before, "snapshot_digest", "bad"),
                               (identity, "st_ino", 0), (artifact, "content", b"bad"),
                               (result.changes[0], "allowed", False), (before.entries[0], "mode", 0)]:
        with pytest.raises(FrozenInstanceError):
            setattr(item, attr, value)
    assert all(isinstance(value, tuple) for value in
               (before.entries, result.changes, result.collected_artifacts, result.violation_paths))


@pytest.mark.parametrize("git_kind", ["directory", "file", "symlink", "fifo"])
def test_root_git_is_excluded_before_open_or_stat(collector, workspace, tmp_path, git_kind, monkeypatch):
    before = collector.snapshot(workspace)
    git = workspace / ".git"
    if git_kind == "directory":
        git.mkdir()
        os.mkfifo(git / "must-not-be-read")
    elif git_kind == "file":
        git.write_text("gitdir: /outside/worktree-metadata\n")
    elif git_kind == "symlink":
        git.symlink_to(tmp_path / "nonexistent-outside")
    else:
        os.mkfifo(git)
    original_stat = os.stat
    def no_git_stat(path, *args, **kwargs):
        assert path != ".git"
        return original_stat(path, *args, **kwargs)
    monkeypatch.setattr(filesystem.os, "stat", no_git_stat)
    assert collector.snapshot(workspace).snapshot_digest == before.snapshot_digest
    assert collect(collector, workspace, before).changes == ()


def test_only_root_git_is_excluded_and_no_git_commands_are_used(collector, workspace, monkeypatch):
    nested = workspace / "sub" / ".git"
    nested.mkdir(parents=True)
    (nested / "config").write_bytes(b"nested content")
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("No Git/runtime subprocess")))
    paths = by_path(collector.snapshot(workspace))
    assert {"sub", "sub/.git", "sub/.git/config"} <= paths.keys()


def test_unexpected_change_preserves_allowed_evidence_and_never_restores_files(collector, workspace):
    before = collector.snapshot(workspace)
    (workspace / "formatter.py").write_bytes(OUTPUT)
    (workspace / "specification.md").write_bytes(b"unexpected specification")
    result = collect(collector, workspace, before)
    assert result.state == "policy_violation" and result.violation_paths == ("specification.md",)
    assert result.collected_artifacts[0].content == OUTPUT
    assert (workspace / "specification.md").read_bytes() == b"unexpected specification"
    assert result.changes[1].allowed is False


@pytest.mark.parametrize("name", ["notes.txt", ".env", ".hidden", "debug.log", "formatter.py.bak",
                                  "__pycache__", ".pytest_cache"])
def test_ignored_hidden_untracked_and_empty_directory_changes_are_observed(collector, workspace, name):
    (workspace / ".gitignore").write_text("*\n")
    before = collector.snapshot(workspace)
    target = workspace / name
    if name in {"__pycache__", ".pytest_cache"}:
        target.mkdir()
    else:
        target.write_bytes(b"unexpected bytes")
    result = collect(collector, workspace, before)
    assert result.state == "policy_violation" and result.violation_paths == (name,)
    assert [(c.relative_path, c.change_type) for c in result.changes] == [(name, "added")]
    assert not result.collected_artifacts and target.exists()


def test_gitignore_changes_are_evidence(collector, workspace):
    before = collector.snapshot(workspace)
    (workspace / ".gitignore").write_text("secret.env\n")
    result = collect(collector, workspace, before)
    assert result.violation_paths == (".gitignore",)


def test_dirty_baseline_and_mtime_only_changes_are_not_artifact_changes(collector, workspace):
    (workspace / "existing-untracked").write_bytes(b"already dirty")
    (workspace / ".hidden").write_bytes(b"baseline hidden")
    before = collector.snapshot(workspace)
    file = workspace / "formatter.py"
    info = file.stat()
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns + 10_000_000))
    result = collect(collector, workspace, before)
    assert result.state == "collected" and result.changes == () and result.collected_artifacts == ()
    assert result.after_snapshot_digest == before.snapshot_digest


@pytest.mark.parametrize("name,violation", [("formatter.py", False), ("specification.md", True)])
def test_deleted_allowed_and_unexpected_files(collector, workspace, name, violation):
    before = collector.snapshot(workspace)
    (workspace / name).unlink()
    result = collect(collector, workspace, before)
    assert result.state == ("policy_violation" if violation else "collected")
    change, = result.changes
    assert change.change_type == "deleted" and change.after is None
    assert change.allowed is not violation and not result.collected_artifacts


def test_empty_directory_deletion_is_observed(collector, workspace):
    (workspace / "empty").mkdir()
    before = collector.snapshot(workspace)
    (workspace / "empty").rmdir()
    result = collect(collector, workspace, before)
    assert result.violation_paths == ("empty",)
    assert result.changes[0].change_type == "deleted" and result.changes[0].before.kind == "directory"


def test_mode_only_file_change_collects_same_exact_bytes(collector, workspace):
    before = collector.snapshot(workspace)
    file = workspace / "formatter.py"
    body = file.read_bytes()
    file.chmod(file.stat().st_mode ^ stat.S_IXUSR)
    result = collect(collector, workspace, before)
    change, = result.changes
    assert change.change_type == "modified" and change.before.sha256 == change.after.sha256
    assert change.before.mode != change.after.mode
    assert result.collected_artifacts[0].content == body


def test_directory_mode_change_is_observed(collector, workspace):
    directory = workspace / "directory"
    directory.mkdir(mode=0o700)
    before = collector.snapshot(workspace)
    directory.chmod(0o750)
    result = collect(collector, workspace, before)
    assert result.violation_paths == ("directory",)
    assert result.changes[0].change_type == "modified"
    assert result.changes[0].after.mode == 0o750


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_allowed_file_type_change_never_follows_or_collects_non_file(collector, workspace, tmp_path, kind, monkeypatch):
    before = collector.snapshot(workspace)
    external = tmp_path / "outside"
    external.write_bytes(b"OUTSIDE MUST NOT BE READ")
    external_identity = (external.stat().st_dev, external.stat().st_ino)
    original_read = os.read
    def guard(fd, size):
        info = os.fstat(fd)
        assert (info.st_dev, info.st_ino) != external_identity
        return original_read(fd, size)
    monkeypatch.setattr(filesystem.os, "read", guard)
    output = workspace / "formatter.py"
    output.unlink()
    output.symlink_to(external) if kind == "symlink" else output.mkdir()
    result = collect(collector, workspace, before)
    assert result.state == "policy_violation" and result.violation_paths == ("formatter.py",)
    assert result.changes[0].change_type == "type_changed" and result.changes[0].after.kind == kind
    assert not result.collected_artifacts


def test_existing_symlinks_are_metadata_only_and_changed_target_is_observed(collector, workspace, tmp_path, monkeypatch):
    external = tmp_path / "external-dir"
    external.mkdir()
    os.mkfifo(external / "never-read")
    (workspace / "link").symlink_to(external, target_is_directory=True)
    (workspace / "dangling").symlink_to("../does-not-exist")
    original_scandir = os.scandir
    def guard(fd):
        assert os.fstat(fd).st_ino != external.stat().st_ino
        return original_scandir(fd)
    monkeypatch.setattr(filesystem.os, "scandir", guard)
    before = collector.snapshot(workspace)
    assert by_path(before)["link"].link_target == str(external)
    assert by_path(before)["dangling"].link_target == "../does-not-exist"
    assert collect(collector, workspace, before).state == "collected"
    (workspace / "link").unlink()
    (workspace / "link").symlink_to("/another-outside-target")
    result = collect(collector, workspace, before, allowed_paths=("link",))
    assert result.state == "policy_violation" and result.changes[0].change_type == "modified"
    assert not result.collected_artifacts


@pytest.mark.parametrize("previous_kind", ["directory", "symlink"])
def test_type_change_to_regular_file_can_be_collected(collector, workspace, previous_kind):
    target = workspace / "new.py"
    target.mkdir() if previous_kind == "directory" else target.symlink_to("/unread")
    before = collector.snapshot(workspace)
    target.rmdir() if previous_kind == "directory" else target.unlink()
    target.write_bytes(OUTPUT)
    result = collect(collector, workspace, before, allowed_paths=("new.py",))
    assert result.state == "collected" and result.changes[0].change_type == "type_changed"
    assert result.collected_artifacts[0].content == OUTPUT


@pytest.mark.parametrize("kind", ["fifo", "socket"])
def test_special_object_fails_before_read_and_does_not_hang(collector, workspace, kind, monkeypatch):
    special = workspace / "a-special"
    connection = None
    if kind == "fifo":
        os.mkfifo(special)
    else:
        connection = socket.socket(socket.AF_UNIX)
        connection.bind(str(special))
    read = Mock(side_effect=AssertionError("Special object must not be read"))
    monkeypatch.setattr(filesystem.os, "read", read)
    started = time.monotonic()
    try:
        with pytest.raises(WorkspaceCaptureError, match="Special"):
            collector.snapshot(workspace)
        assert time.monotonic() - started < 1
        read.assert_not_called()
    finally:
        if connection:
            connection.close()


@pytest.mark.parametrize("invalid", ["../formatter.py", "/absolute/file", "./formatter.py", ".git", ".git/config",
                                     "dir//file", "backslash\\file", "a\0b", "", "dir/../file", "dir/", "\udcff"])
def test_allowed_paths_reject_noncanonical_values_before_capture(collector, workspace, invalid, monkeypatch):
    before = collector.snapshot(workspace)
    capture = Mock(side_effect=AssertionError("Must validate paths first"))
    monkeypatch.setattr(collector, "_capture", capture)
    with pytest.raises(ValueError):
        collect(collector, workspace, before, allowed_paths=(invalid,))
    capture.assert_not_called()


def test_allowed_paths_are_exact_and_patterns_are_not_expanded(collector, workspace):
    (workspace / "sub").mkdir()
    before = collector.snapshot(workspace)
    (workspace / "formatter.py").write_bytes(OUTPUT)
    (workspace / "sub/formatter.py").write_bytes(OUTPUT)
    result = collect(collector, workspace, before, allowed_paths=("*.py",))
    assert result.violation_paths == ("formatter.py", "sub/formatter.py") and not result.collected_artifacts
    result = collect(collector, workspace, before)
    assert result.violation_paths == ("sub/formatter.py",)
    assert [a.relative_path for a in result.collected_artifacts] == ["formatter.py"]


def test_new_parent_directory_is_not_implicitly_allowed(collector, workspace):
    before = collector.snapshot(workspace)
    (workspace / "new").mkdir()
    (workspace / "new/output").write_bytes(b"allowed bytes")
    result = collect(collector, workspace, before, allowed_paths=("new/output",))
    assert result.violation_paths == ("new",)
    assert result.collected_artifacts[0].content == b"allowed bytes"


def test_unicode_names_binary_content_and_empty_file_are_preserved(collector, workspace):
    before = collector.snapshot(workspace)
    (workspace / "日本語.txt").write_bytes(b"\x00\xff\r\n")
    (workspace / "empty").write_bytes(b"")
    result = collect(collector, workspace, before, allowed_paths=("日本語.txt", "empty"))
    assert result.state == "collected"
    assert [(a.relative_path, a.content) for a in result.collected_artifacts] == [("empty", b""), ("日本語.txt", b"\x00\xff\r\n")]


def test_secret_like_output_is_exact_in_memory_evidence_without_redaction_or_repr(collector, workspace):
    before = collector.snapshot(workspace)
    synthetic = b"KAIMA_TEST_SECRET=synthetic-test-only\n"
    (workspace / "formatter.py").write_bytes(synthetic)
    result = collect(collector, workspace, before)
    assert result.state == "collected" and result.collected_artifacts[0].content == synthetic
    assert synthetic.decode().strip() not in repr(result)


def test_invalid_utf8_filename_fails_without_lossy_conversion(collector, workspace):
    fd = os.open(os.fsencode(workspace) + b"/invalid-\xff", os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace)


def test_digest_and_order_are_independent_of_root_and_creation_order(collector, workspace, tmp_path):
    (workspace / "z").mkdir()
    (workspace / "z/last").write_bytes(b"last")
    (workspace / "a").write_bytes(b"first")
    other = tmp_path / "different-temporary-root"
    shutil.copytree(workspace, other)
    before, copy = collector.snapshot(workspace), collector.snapshot(other)
    assert before.root_identity != copy.root_identity
    assert before.entries == copy.entries and before.snapshot_digest == copy.snapshot_digest
    logical = {"snapshot_version": 1, "entries": [asdict(entry) for entry in before.entries]}
    encoded = json.dumps(logical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert before.snapshot_digest == hashlib.sha256(encoded).hexdigest()
    assert str(workspace) not in encoded.decode()
    for name in ("z/last", "formatter.py", "a"):
        (workspace / name).write_bytes(OUTPUT)
    result = collect(collector, workspace, before, allowed_paths=("z/last", "a", "formatter.py"))
    assert [a.relative_path for a in result.collected_artifacts] == ["a", "formatter.py", "z/last"]
    assert [c.relative_path for c in result.changes] == ["a", "formatter.py", "z/last"]
    assert result == collect(collector, workspace, before, allowed_paths=("formatter.py", "a", "z/last"))


def test_rename_is_deleted_plus_added(collector, workspace):
    before = collector.snapshot(workspace)
    (workspace / "formatter.py").rename(workspace / "renamed.py")
    result = collect(collector, workspace, before)
    assert [(c.relative_path, c.change_type) for c in result.changes] == [("formatter.py", "deleted"), ("renamed.py", "added")]
    assert result.violation_paths == ("renamed.py",)


@pytest.mark.parametrize("size", [MAX_ARTIFACT_BYTES, MAX_ARTIFACT_BYTES + 1], ids=["exact-limit", "over-limit"])
def test_changed_artifact_size_limit(collector, workspace, size):
    before = collector.snapshot(workspace)
    body = b"x" * size
    (workspace / "formatter.py").write_bytes(body)
    if size > MAX_ARTIFACT_BYTES:
        with pytest.raises(WorkspaceArtifactTooLarge):
            collect(collector, workspace, before)
    else:
        artifact, = collect(collector, workspace, before).collected_artifacts
        assert artifact.content == body and artifact.sha256 == hashlib.sha256(body).hexdigest()


def test_large_other_file_is_streamed_and_unchanged_allowed_file_is_not_collected(collector, workspace):
    big = workspace / "large.bin"
    with big.open("wb") as stream:
        for _ in range(12):
            stream.write(b"x" * 1024 * 1024)
    tracemalloc.start()
    try:
        before = collector.snapshot(workspace)
        _, peak = tracemalloc.get_traced_memory()
        assert peak < MAX_ARTIFACT_BYTES // 2
    finally:
        tracemalloc.stop()
    entry = by_path(before)["large.bin"]
    assert entry.byte_length == 12 * 1024 * 1024 and entry.sha256
    assert not hasattr(entry, "content")
    result = collect(collector, workspace, before, allowed_paths=("large.bin",))
    assert result.state == "collected" and not result.collected_artifacts


def test_large_unexpected_output_keeps_hash_evidence_without_collecting_bytes(collector, workspace):
    before = collector.snapshot(workspace)
    big = workspace / "unexpected.bin"
    with big.open("wb") as stream:
        for _ in range(12):
            stream.write(b"x" * 1024 * 1024)
    tracemalloc.start()
    try:
        result = collect(collector, workspace, before)
        _, peak = tracemalloc.get_traced_memory()
        assert peak < MAX_ARTIFACT_BYTES // 2
    finally:
        tracemalloc.stop()
    assert result.state == "policy_violation" and result.violation_paths == ("unexpected.bin",)
    assert result.changes[0].after.byte_length == 12 * 1024 * 1024
    assert result.changes[0].after.sha256 and not result.collected_artifacts


@pytest.mark.parametrize("kind", ["relative", "missing", "file", "symlink", "symlink-parent"])
def test_invalid_workspace_root_fails(collector, workspace, tmp_path, kind):
    path = tmp_path / "invalid"
    if kind == "relative":
        path = Path("relative")
    elif kind == "file":
        path.write_bytes(b"not directory")
    elif kind == "symlink":
        path.symlink_to(workspace, target_is_directory=True)
    elif kind == "symlink-parent":
        path.symlink_to(tmp_path, target_is_directory=True)
        path = path / "workspace"
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(path)


def test_root_replacement_or_different_root_is_rejected_before_file_reads(collector, workspace, tmp_path, monkeypatch):
    before = collector.snapshot(workspace)
    workspace.rename(tmp_path / "original-root")
    shutil.copytree(FIXTURE, workspace)
    read = Mock(side_effect=AssertionError("Wrong root must not be read"))
    monkeypatch.setattr(filesystem, "_read_file", read)
    with pytest.raises(WorkspaceCaptureError, match="root differs"):
        collect(collector, workspace, before)
    with pytest.raises(WorkspaceCaptureError, match="root differs"):
        collect(collector, tmp_path / "original-root", before)
    read.assert_not_called()


@pytest.mark.parametrize("phase", ["snapshot", "collect"])
def test_root_replacement_during_capture_fails(collector, workspace, tmp_path, monkeypatch, phase):
    before = collector.snapshot(workspace)
    original = filesystem._read_file
    swapped = False
    def replace_root(*args):
        nonlocal swapped
        result = original(*args)
        if not swapped:
            workspace.rename(tmp_path / "moved-root")
            shutil.copytree(FIXTURE, workspace)
            swapped = True
        return result
    monkeypatch.setattr(filesystem, "_read_file", replace_root)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace) if phase == "snapshot" else collect(collector, workspace, before)


@pytest.mark.parametrize("mutation", ["overwrite", "grow", "replace", "new_entry"])
def test_mutation_during_file_read_is_capture_error(collector, workspace, tmp_path, monkeypatch, mutation):
    target = workspace / "formatter.py"
    target.write_bytes(b"a" * 200000)
    info = target.stat()
    original_read, mutated = os.read, False
    def changing_read(fd, size):
        nonlocal mutated
        chunk = original_read(fd, size)
        if os.fstat(fd).st_ino == info.st_ino and chunk and not mutated:
            mutated = True
            if mutation == "overwrite":
                target.write_bytes(b"b" * 200000)
                os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            elif mutation == "grow":
                with target.open("ab") as stream:
                    stream.write(b"growth")
            elif mutation == "replace":
                target.rename(tmp_path / "old-file")
                target.write_bytes(b"replacement")
            else:
                (workspace / "new-entry").write_bytes(b"added during capture")
        return chunk
    monkeypatch.setattr(filesystem.os, "read", changing_read)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace)
    assert mutated


def test_modification_after_early_hash_is_detected_by_metadata_recheck(collector, workspace, monkeypatch):
    early = workspace / "a.txt"
    early.write_bytes(b"early")
    (workspace / "z.txt").write_bytes(b"later")
    original = filesystem._read_file
    def change_early(parent_fd, name, expected, retain):
        result = original(parent_fd, name, expected, retain)
        if name == "z.txt":
            early.write_bytes(b"changed after its hash")
        return result
    monkeypatch.setattr(filesystem, "_read_file", change_early)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace)


def test_file_to_symlink_race_is_never_followed(collector, workspace, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside-secret")
    original, original_read = filesystem._read_file, os.read
    def swap(parent_fd, name, expected, retain):
        if name == "formatter.py":
            (workspace / name).unlink()
            (workspace / name).symlink_to(outside)
        return original(parent_fd, name, expected, retain)
    def guard(fd, size):
        assert os.fstat(fd).st_ino != outside.stat().st_ino
        return original_read(fd, size)
    monkeypatch.setattr(filesystem, "_read_file", swap)
    monkeypatch.setattr(filesystem.os, "read", guard)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace)


def test_directory_to_symlink_race_does_not_traverse_external_tree(collector, workspace, tmp_path, monkeypatch):
    nested = workspace / "a-directory"
    nested.mkdir()
    (nested / "file").write_bytes(b"original")
    external = tmp_path / "external-tree"
    external.mkdir()
    os.mkfifo(external / "would-be-unsafe")
    original = filesystem._open_directory
    def swap(parent_fd, name, expected):
        if name == "a-directory":
            nested.rename(tmp_path / "moved-directory")
            nested.symlink_to(external, target_is_directory=True)
        return original(parent_fd, name, expected)
    monkeypatch.setattr(filesystem, "_open_directory", swap)
    with pytest.raises(WorkspaceCaptureError):
        collector.snapshot(workspace)


@pytest.mark.parametrize("state", ["completed", "runtime_failed", "timeout", "cancelled"])
def test_fake_codex_to_filesystem_evidence_is_independent_of_runtime_state(collector, workspace, tmp_path, state):
    subprocess.run(["git", "init", "-q", str(workspace)], check=True, capture_output=True)
    before = collector.snapshot(workspace)
    binary = tmp_path / "fake-codex"
    body = OUTPUT if state == "completed" else b"partial output\n"
    terminal = "turn.completed" if state == "completed" else "turn.failed"
    script = (
        f"#!{sys.executable}\nimport json,sys,time\nfrom pathlib import Path\n"
        "if sys.argv[1:] == ['--version']:\n    print('codex-cli fake-workspace-test')\n    sys.exit(0)\n"
        "sys.stdin.buffer.read()\n"
        f"Path('formatter.py').write_bytes({body!r})\n"
        "print(json.dumps({'type':'thread.started','thread_id':'fake-public-id'}),flush=True)\n"
        "print('separate runtime diagnostic',file=sys.stderr,flush=True)\n"
    )
    if state in {"timeout", "cancelled"}:
        script += "time.sleep(120)\n"
    else:
        script += (f"print(json.dumps({{'type':{terminal!r}}}),flush=True)\n"
                   f"sys.exit({0 if state == 'completed' else 7})\n")
    binary.write_text(script)
    binary.chmod(0o700)
    cancel = threading.Event()
    thread = None
    if state == "cancelled":
        def cancel_after_output():
            deadline = time.monotonic() + 3
            while (workspace / "formatter.py").read_bytes() != body and time.monotonic() < deadline:
                time.sleep(.01)
            cancel.set()
        thread = threading.Thread(target=cancel_after_output)
        thread.start()
    try:
        run = CodexCLIAdapter(executable=binary).run(
            task="Write the known test bytes", context="test-only context", workspace=workspace,
            timeout_seconds=.8 if state == "timeout" else 5, cancel_event=cancel,
        )
    finally:
        if thread:
            thread.join(timeout=4)
    assert run.state == state
    result = collect(collector, workspace, before)
    assert result.state == "collected" and result.violation_paths == ()
    assert [(c.relative_path, c.change_type) for c in result.changes] == [("formatter.py", "modified")]
    artifact, = result.collected_artifacts
    assert artifact.content == body and artifact.sha256 == hashlib.sha256(body).hexdigest()
    if state in {"completed", "runtime_failed"}:
        assert b"thread.started" in run.stdout_jsonl and run.thread_id == "fake-public-id"
        assert run.stderr_text == "separate runtime diagnostic\n"
    if state == "completed":
        assert run.terminal_event == "turn.completed" and run.exit_code == 0
    elif state == "runtime_failed":
        assert run.terminal_event == "turn.failed" and run.exit_code == 7
