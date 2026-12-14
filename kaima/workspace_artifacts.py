"""Synchronous, read-only filesystem evidence. No Git, runtime, DB or validator calls."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat


MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
SNAPSHOT_VERSION = 1
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class WorkspaceCaptureError(Exception):
    """No stable, safely traversed snapshot was obtained."""


class WorkspaceArtifactTooLarge(WorkspaceCaptureError):
    """A changed allowed regular file exceeds the in-memory artifact limit."""


@dataclass(frozen=True)
class WorkspaceRootIdentity:
    resolved_root: str
    st_dev: int
    st_ino: int


@dataclass(frozen=True)
class WorkspaceEntry:
    relative_path: str
    kind: str
    sha256: str | None = None
    byte_length: int | None = None
    mode: int | None = None
    link_target: str | None = None


@dataclass(frozen=True)
class WorkspaceSnapshot:
    snapshot_version: int
    root_identity: WorkspaceRootIdentity
    entries: tuple[WorkspaceEntry, ...]
    snapshot_digest: str


@dataclass(frozen=True)
class WorkspaceChange:
    relative_path: str
    change_type: str
    before: WorkspaceEntry | None
    after: WorkspaceEntry | None
    allowed: bool


@dataclass(frozen=True)
class CollectedArtifact:
    relative_path: str
    sha256: str
    byte_length: int
    mode: int
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class WorkspaceCollectionResult:
    state: str
    before_snapshot_digest: str
    after_snapshot_digest: str
    changes: tuple[WorkspaceChange, ...]
    collected_artifacts: tuple[CollectedArtifact, ...]
    violation_paths: tuple[str, ...]


def _relative_path(value):
    if (not isinstance(value, str) or not value or value.startswith("/")
            or "\\" in value or "\0" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or value == ".git" or value.startswith(".git/")):
        raise ValueError("Expected a canonical workspace-relative POSIX path outside root .git")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("Workspace paths must be valid UTF-8") from None
    return value


def _workspace_path(workspace):
    path = Path(workspace)
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise ValueError("Expected an absolute workspace directory without '..' or NUL")
    str(path).encode("utf-8")
    return Path("/").joinpath(*path.parts[1:])


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _unchanged(before, after):
    if _signature(before) != _signature(after):
        raise WorkspaceCaptureError("Workspace object changed during capture")


@contextmanager
def _open_root(path):
    # Open every component with NOFOLLOW, including the root and its ancestors.
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_directory(parent_fd, name, expected):
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    try:
        _unchanged(expected, os.fstat(fd))
        yield fd
        _unchanged(expected, os.fstat(fd))
        _unchanged(expected, os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
    finally:
        os.close(fd)


def _names(fd, prefix):
    with os.scandir(fd) as stream:
        # Root .git is excluded before stat/open, regardless of its object kind.
        names = [entry.name for entry in stream if prefix or entry.name != ".git"]
    for name in names:
        _relative_path(prefix + name)
    return sorted(names)


def _read_file(parent_fd, name, expected, retain):
    # NONBLOCK prevents a file -> FIFO substitution from hanging before fstat.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise WorkspaceCaptureError("Only regular files can be read")
        _unchanged(expected, opened)
        digest, length = hashlib.sha256(), 0
        content = bytearray() if retain else None
        while True:
            # One byte beyond the observed size detects growth without an unbounded read.
            chunk = os.read(fd, min(65536, expected.st_size - length + 1))
            if not chunk:
                break
            length += len(chunk)
            if length > expected.st_size:
                raise WorkspaceCaptureError("Workspace file grew during capture")
            digest.update(chunk)
            if content is not None:
                content.extend(chunk)
        _unchanged(opened, os.fstat(fd))
        _unchanged(opened, os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
        if length != opened.st_size:
            raise WorkspaceCaptureError("Workspace file size changed during capture")
        return digest.hexdigest(), length, bytes(content) if content is not None else None
    finally:
        os.close(fd)


def _walk(fd, prefix, entries, observed, contents, retain_paths):
    directory_before = os.fstat(fd)
    for name in _names(fd, prefix):
        relative = prefix + name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        observed[relative] = _signature(info)
        if stat.S_ISREG(info.st_mode):
            retain = relative in retain_paths and info.st_size <= MAX_ARTIFACT_BYTES
            digest, length, content = _read_file(fd, name, info, retain)
            entries.append(WorkspaceEntry(relative, "file", digest, length, stat.S_IMODE(info.st_mode)))
            if content is not None:
                contents[relative] = content
        elif stat.S_ISDIR(info.st_mode):
            entries.append(WorkspaceEntry(relative, "directory", mode=stat.S_IMODE(info.st_mode)))
            with _open_directory(fd, name, info) as child_fd:
                _walk(child_fd, relative + "/", entries, observed, contents, retain_paths)
        elif stat.S_ISLNK(info.st_mode):
            target = os.readlink(name, dir_fd=fd)
            target.encode("utf-8")
            _unchanged(info, os.stat(name, dir_fd=fd, follow_symlinks=False))
            entries.append(WorkspaceEntry(relative, "symlink", link_target=target))
        else:
            raise WorkspaceCaptureError("Special filesystem objects are unsupported")
    _unchanged(directory_before, os.fstat(fd))


def _verify_tree(fd, prefix, observed, seen):
    """Recheck metadata after all reads, including early entries in the traversal."""
    directory_before = os.fstat(fd)
    for name in _names(fd, prefix):
        relative = prefix + name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if observed.get(relative) != _signature(info):
            raise WorkspaceCaptureError("Workspace tree changed during capture")
        seen.add(relative)
        if stat.S_ISDIR(info.st_mode):
            with _open_directory(fd, name, info) as child_fd:
                _verify_tree(child_fd, relative + "/", observed, seen)
    _unchanged(directory_before, os.fstat(fd))


def _snapshot_digest(entries):
    encoded = json.dumps(
        {"snapshot_version": SNAPSHOT_VERSION, "entries": [asdict(entry) for entry in entries]},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class WorkspaceArtifactCollector:
    def snapshot(self, workspace) -> WorkspaceSnapshot:
        snapshot, _ = self._capture(workspace, retain_paths=frozenset())
        return snapshot

    def collect(self, *, workspace, baseline, allowed_paths) -> WorkspaceCollectionResult:
        if not isinstance(baseline, WorkspaceSnapshot) or baseline.snapshot_version != SNAPSHOT_VERSION:
            raise ValueError("Expected a supported WorkspaceSnapshot baseline")
        if isinstance(allowed_paths, (str, bytes)):
            raise ValueError("allowed_paths must be an explicit collection of exact paths")
        allowed = frozenset(_relative_path(path) for path in allowed_paths)
        after, contents = self._capture(workspace, retain_paths=allowed, expected_root=baseline.root_identity)
        before_entries = {entry.relative_path: entry for entry in baseline.entries}
        after_entries = {entry.relative_path: entry for entry in after.entries}
        changes, artifacts, violations = [], [], []
        for path in sorted(before_entries.keys() | after_entries.keys()):
            old, new = before_entries.get(path), after_entries.get(path)
            if old == new:
                continue
            kind = ("added" if old is None else "deleted" if new is None
                    else "type_changed" if old.kind != new.kind else "modified")
            permitted = path in allowed
            changes.append(WorkspaceChange(path, kind, old, new, permitted))
            if not permitted or (new is not None and new.kind != "file"):
                violations.append(path)
            if permitted and new is not None and new.kind == "file":
                if new.byte_length > MAX_ARTIFACT_BYTES:
                    raise WorkspaceArtifactTooLarge("Changed allowed artifact exceeds 8 MiB")
                artifacts.append(CollectedArtifact(path, new.sha256, new.byte_length, new.mode, contents[path]))
        return WorkspaceCollectionResult(
            "policy_violation" if violations else "collected", baseline.snapshot_digest, after.snapshot_digest,
            tuple(changes), tuple(artifacts), tuple(violations),
        )

    @staticmethod
    def _capture(workspace, *, retain_paths, expected_root=None):
        try:
            path = _workspace_path(workspace)
            with _open_root(path) as fd:
                start = os.fstat(fd)
                identity = WorkspaceRootIdentity(str(path), start.st_dev, start.st_ino)
                if expected_root is not None and identity != expected_root:
                    raise WorkspaceCaptureError("Workspace root differs from the baseline")
                entries, observed, contents = [], {}, {}
                _walk(fd, "", entries, observed, contents, retain_paths)
                seen = set()
                _verify_tree(fd, "", observed, seen)
                if seen != observed.keys():
                    raise WorkspaceCaptureError("Workspace entries disappeared during capture")
                _unchanged(start, os.fstat(fd))
                with _open_root(path) as current_fd:
                    _unchanged(start, os.fstat(current_fd))
            ordered = tuple(sorted(entries, key=lambda entry: entry.relative_path))
            return WorkspaceSnapshot(SNAPSHOT_VERSION, identity, ordered, _snapshot_digest(ordered)), contents
        except (OSError, ValueError, TypeError, RecursionError):
            raise WorkspaceCaptureError("Workspace capture failed; unsafe path, object or filesystem operation") from None
