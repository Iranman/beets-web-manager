"""File moves below a configured root through pinned directory descriptors.

The rollback and undo of an import move files between the library and the
engine's quarantine folder (#893 review F4, SEC-008). Every directory below
the configured root is opened ``O_DIRECTORY|O_NOFOLLOW`` relative to its
parent's descriptor, and the file itself is opened ``O_NOFOLLOW``, so a path
component that is, or is swapped for, a symbolic link makes the step fail
instead of being followed. The configured root itself (an allowed root, the
quarantine root) is operator configuration and is opened normally.

Platforms without ``dir_fd`` support refuse (``PinnedPathError``); Linux,
the supported platform, has it.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
from typing import Iterator, List, Optional, Sequence, Tuple

_CHUNK = 1024 * 1024


class PinnedPathError(OSError):
    """The path cannot be reached below its root without following a link
    (or the platform cannot pin directories)."""


def supported() -> bool:
    return (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
            and all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.unlink, os.mkdir)))


def _require() -> None:
    if not supported():
        raise PinnedUnsupported(errno.ENOTSUP, "this platform can't move files safely "
                                "(no pinned directory operations)")


def split_under(root: str, path: str) -> List[str]:
    """``path``'s components below ``root``, lexically; refuses ``..``, an
    empty remainder and a path outside ``root``."""
    base = os.path.normpath(os.path.abspath(root))
    full = os.path.normpath(os.path.abspath(path))
    try:
        if os.path.commonpath([base, full]) != base or full == base:
            raise PinnedPathError(errno.EXDEV, f"{path} is not below {root}")
    except ValueError as exc:
        raise PinnedPathError(errno.EXDEV, f"{path} is not below {root}") from exc
    parts = os.path.relpath(full, base).split(os.sep)
    if any(p in ("", ".", "..") for p in parts):
        raise PinnedPathError(errno.EINVAL, f"{path} has an unsafe component")
    return parts


def root_for(path: str, roots: Sequence[str]) -> Optional[str]:
    """The longest of ``roots`` that lexically contains ``path``."""
    best = None
    for root in roots:
        if not root:
            continue
        try:
            split_under(root, path)
        except PinnedPathError:
            continue
        if best is None or len(os.path.abspath(root)) > len(os.path.abspath(best)):
            best = root
    return best


@contextlib.contextmanager
def pinned_dir(root: str, parts: Sequence[str], *, create: bool = False) -> Iterator[int]:
    """A descriptor for ``root/parts...``, every component opened without
    following links; ``create`` makes missing directories (``mkdir`` with
    ``dir_fd``)."""
    _require()
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(root, flags)
    try:
        for name in parts:
            try:
                nfd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o755, dir_fd=fd)
                nfd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PinnedPathError(exc.errno, f"{name} below {root} is not a plain directory") from exc
                raise
            os.close(fd)
            fd = nfd
        yield fd
    finally:
        os.close(fd)


def is_plain_file(root: str, path: str) -> bool:
    """Whether ``path`` is a regular file reached below ``root`` through
    plain directories only (no link anywhere below the root)."""
    try:
        parts = split_under(root, path)
        with pinned_dir(root, parts[:-1]) as dfd:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def parents_are_plain(root: str, path: str) -> bool:
    """Whether every EXISTING directory on ``path``'s way below ``root`` is a
    plain directory (missing ones are made, plain, by the move)."""
    try:
        parts = split_under(root, path)
    except PinnedPathError:
        return False
    if not supported():
        return False
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            try:
                nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            os.close(fd)
            fd = nfd
        try:
            st = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        return not stat.S_ISLNK(st.st_mode)
    finally:
        os.close(fd)


class PinnedUnsupported(PinnedPathError):
    """This platform cannot pin directories (no ``dir_fd``): refuse."""


class SourceChanged(OSError):
    """The source changed while it was being moved: refused, source kept."""


def _identity(st: os.stat_result) -> Tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _put_back(dfd: int, tmp: str, name: str) -> None:
    """Undo the move-aside rename without replacing anything that appeared
    at ``name`` meanwhile (link then unlink, never rename over)."""
    try:
        os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
    except OSError:
        log_name = f"{name} was taken meanwhile; the source stays as {tmp}"
        raise SourceChanged(errno.EEXIST, log_name) from None
    os.unlink(tmp, dir_fd=dfd)


def move_no_clobber(src_root: str, src: str, dst_root: str, dst: str, *, expected_sha256: str = "") -> None:
    """Move ``src`` (below ``src_root``) to ``dst`` (below ``dst_root``)
    without following a link anywhere below either root and without ever
    replacing an existing entry.

    - The source must be a regular file (a FIFO or device is refused without
      opening it for long: ``O_NONBLOCK``), and the descriptor opened must be
      the file the no-follow stat saw.
    - The target is created ``O_CREAT|O_EXCL|O_NOFOLLOW`` with mode 0600,
      filled, given the source's permission bits, and fsynced.
    - The copied bytes must hash to ``expected_sha256`` (when given) and the
      source must be unchanged (size, mtime) since it was opened.
    - The source name is first renamed to a random name in its own pinned
      folder, that name must still be the copied file, and only then is it
      unlinked; any failure puts it back and removes the partial copy.
    """
    _require()
    s_parts, d_parts = split_under(src_root, src), split_under(dst_root, dst)
    with pinned_dir(src_root, s_parts[:-1]) as sfd, pinned_dir(dst_root, d_parts[:-1], create=True) as dfd:
        s_name, d_name = s_parts[-1], d_parts[-1]
        before = os.stat(s_name, dir_fd=sfd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise PinnedPathError(errno.EINVAL, f"{src} is not a regular file")
        try:
            in_fd = os.open(s_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PinnedPathError(exc.errno, f"{src} is a link") from exc
            raise
        try:
            st = os.fstat(in_fd)
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
                raise SourceChanged(errno.ESTALE, f"{src} was replaced before the move")
            out_fd = os.open(d_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
            tmp = None
            try:
                digest = hashlib.sha256()
                while True:
                    chunk = os.read(in_fd, _CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out_fd, view):]
                os.fchmod(out_fd, stat.S_IMODE(st.st_mode))
                if os.utime in os.supports_fd:
                    os.utime(out_fd, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.fsync(out_fd)
                copied = digest.hexdigest()
                if expected_sha256 and copied != expected_sha256.lower():
                    raise SourceChanged(errno.EIO, f"{src} no longer has the recorded content")
                if _digest_fd(out_fd) != copied:
                    raise OSError(errno.EIO, f"copy of {src} did not verify")
                if _identity(os.fstat(in_fd)) != _identity(st):
                    raise SourceChanged(errno.ESTALE, f"{src} changed during the move")
                # P4: take the name aside first, so whatever is unlinked is
                # provably the file that was copied.
                tmp = f".{s_name}.wm-moving-{os.urandom(8).hex()}"
                os.rename(s_name, tmp, src_dir_fd=sfd, dst_dir_fd=sfd)
                aside = os.stat(tmp, dir_fd=sfd, follow_symlinks=False)
                if (aside.st_dev, aside.st_ino) != (st.st_dev, st.st_ino) or _identity(aside) != _identity(st):
                    raise SourceChanged(errno.ESTALE, f"{src} was replaced during the move")
                os.unlink(tmp, dir_fd=sfd)
                tmp = None
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(d_name, dir_fd=dfd)
                if tmp is not None:
                    _put_back(sfd, tmp, s_name)
                raise
            finally:
                os.close(out_fd)
        finally:
            os.close(in_fd)


def _digest_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, _CHUNK)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)


def roots_pair(src: str, dst: str, roots: Sequence[str]) -> Tuple[str, str]:
    """The roots ``src`` and ``dst`` are moved below; refuses a path under
    none of ``roots``."""
    s_root, d_root = root_for(src, roots), root_for(dst, roots)
    if not s_root or not d_root:
        raise PinnedPathError(errno.EXDEV, "the move leaves the configured folders")
    return s_root, d_root
