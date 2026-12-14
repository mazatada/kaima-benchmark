"""Small Linux/WSL CAS. All directory traversal uses no-follow descriptors."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
from uuid import uuid4


MAX_BYTES = 8 * 1024 * 1024


def absolute_path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("An absolute path without '..' is required")
    return path


@contextmanager
def directory(path, *, create=False):
    """Open each component separately; never follow a symlink, including parents."""
    path = absolute_path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_regular(parent_fd, name):
    # NONBLOCK avoids hanging on a FIFO before fstat rejects it.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("Expected a regular file no larger than 8 MiB")
        body = stream.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("File exceeds 8 MiB")
        return body


def read_source(path):
    path = absolute_path(path)
    with directory(path.parent) as parent_fd:
        return read_regular(parent_fd, path.name)


class ArtifactStore:
    def __init__(self, root):
        self.root = absolute_path(root)

    @staticmethod
    def locator(scope_id, digest):
        return f"projects/{scope_id}/artifacts/sha256/{digest[:2]}/{digest[2:4]}/{digest}"

    def _verify(self, parent_fd, name, digest, byte_length):
        body = read_regular(parent_fd, name)
        if len(body) != byte_length or hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("CAS integrity check failed")
        return body

    def read_verified(self, scope_id, digest, byte_length):
        """Read-side helper; the application must authorize before calling."""
        path = self.root / self.locator(scope_id, digest)
        with directory(path.parent) as parent_fd:
            return self._verify(parent_fd, path.name, digest, byte_length)

    def verify(self, scope_id, digest, byte_length):
        path = self.root / self.locator(scope_id, digest)
        with directory(path.parent) as parent_fd:
            self._verify(parent_fd, path.name, digest, byte_length)

    def put(self, scope_id, body, digest):
        locator = self.locator(scope_id, digest)
        path = self.root / locator
        with directory(path.parent, create=True) as parent_fd:
            temp_name = f".tmp-{uuid4().hex}"
            fd = os.open(
                temp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=parent_fd,
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._verify(parent_fd, temp_name, digest, len(body))
                try:
                    # Atomic no-replace publication on the same filesystem.
                    # This link is only temp -> final within this one project.
                    os.link(
                        temp_name, path.name, src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd, follow_symlinks=False,
                    )
                except FileExistsError:
                    pass
                self._verify(parent_fd, path.name, digest, len(body))
            finally:
                os.unlink(temp_name, dir_fd=parent_fd)
                os.fsync(parent_fd)
        return locator
