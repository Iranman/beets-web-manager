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
import re
import stat
from typing import Iterator, List, Optional, Sequence, Tuple

_CHUNK = 1024 * 1024


class PinnedPathError(OSError):
    """The path cannot be reached below its root without following a link
    (or the platform cannot pin directories)."""


def supported() -> bool:
    """Every ``dir_fd`` / no-follow call the moves use is available (F9)."""
    return (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_NONBLOCK")
            and hasattr(os, "fchmod")
            and all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.unlink, os.mkdir, os.rename, os.link))
            and os.stat in os.supports_follow_symlinks and os.link in os.supports_follow_symlinks)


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


class Stranded(SourceChanged):
    """The source could not be put back after a failed move: it is kept
    under its aside name, ``aside_path`` (F3)."""

    def __init__(self, src: str, aside_path: str, message: str = ""):
        # One argument, so the text has no "[Errno 17]" prefix (R3-7).
        super().__init__(message or (
            f"The file {src} could not be put back; it is kept as {aside_path}. Move away any "
            f"file now at {src}, then run the undo again to put this one back."))
        self.src, self.aside_path = src, aside_path


class LinkUnsupported(PinnedUnsupported):
    """The folder's filesystem has no hard links, which the no-replace
    placement needs (R3-10): refused before anything moves."""


# errno values link() gives on a filesystem (or mount) without hard links.
_NO_LINKS = {errno.EPERM, errno.EXDEV, errno.EMLINK, errno.ENOTSUP, errno.EOPNOTSUPP}

_MOVE_NAME = re.compile(r"\.wm-(incoming|moving)-([0-9a-f]{16})")


def valid_move_names(names: object) -> bool:
    """``names`` is a pair ``new_move_names`` made: the incoming and aside
    names of one move, with the same tag (R3-1)."""
    if not isinstance(names, dict):
        return False
    inc = _MOVE_NAME.fullmatch(str(names.get("incoming") or ""))
    aside = _MOVE_NAME.fullmatch(str(names.get("aside") or ""))
    return bool(inc and aside and inc.group(1) == "incoming" and aside.group(1) == "moving"
                and inc.group(2) == aside.group(2))


def links_work(root: str, path: str) -> bool:
    """Whether hard links work in the deepest existing folder on ``path``'s
    way below ``root`` (R3-10). A private probe file is made, linked and
    removed; any error other than "no links here" is raised."""
    _require()
    parts = split_under(root, path)[:-1]
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parts:
            try:
                nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                break
            os.close(fd)
            fd = nfd
        probe = f".wm-linkprobe-{os.urandom(8).hex()}"
        made = [probe]  # sec R4-2: only names this call created are removed
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd))
        try:
            _link_no_replace(fd, probe, probe + "-2")
            made.append(probe + "-2")
        except OSError as exc:
            if exc.errno in _NO_LINKS:
                return False
            raise
        finally:
            for name in made:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=fd)
        return True
    finally:
        os.close(fd)


def new_move_names() -> dict:
    """The two private names a move uses, independent of the file's own
    name (N-B): the copy is written as ``incoming`` in the target folder,
    and the source is renamed to ``aside`` in its own folder before it is
    removed. A caller records them before the move, so ``settle`` can finish
    or undo a move a crash interrupted (F1)."""
    tag = os.urandom(8).hex()
    return {"incoming": f".wm-incoming-{tag}", "aside": f".wm-moving-{tag}"}


def _identity(st: os.stat_result) -> Tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _inode(st: os.stat_result) -> Tuple[int, int]:
    return st.st_dev, st.st_ino


def _lstat(dfd: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _unlink_if(dfd: int, name: str, inode: Tuple[int, int]) -> bool:
    """Unlink ``name`` only while it is still ``inode`` (N-C). True when it
    was removed. ponytail: a stat/unlink window remains; no unlinkat-by-fd."""
    st = _lstat(dfd, name)
    if st is None or _inode(st) != inode:
        return False
    os.unlink(name, dir_fd=dfd)
    return True


def _link_no_replace(dfd: int, old: str, new: str, *, new_dfd: Optional[int] = None) -> None:
    """Give ``old``'s file the name ``new``; fails (EEXIST) rather than
    replace anything already there."""
    os.link(old, new, src_dir_fd=dfd, dst_dir_fd=dfd if new_dfd is None else new_dfd, follow_symlinks=False)


def _put_back(sfd: int, aside: str, name: str, src: str, aside_path: str) -> None:
    """Undo the aside rename without replacing what appeared at ``name``.
    ``name`` already being the aside's own file (a put-back cut short
    between its link and its unlink) is finished, not stranded (R3-6)."""
    try:
        _link_no_replace(sfd, aside, name)
    except OSError as exc:
        try:
            here, there = _lstat(sfd, name), _lstat(sfd, aside)
        except OSError:
            here = there = None
        if not (exc.errno == errno.EEXIST and here is not None and there is not None
                and _inode(here) == _inode(there)):
            raise Stranded(src, aside_path) from None
    os.unlink(aside, dir_fd=sfd)


def _digest_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, _CHUNK)
        if not chunk:
            return digest.hexdigest()
        digest.update(chunk)


def move_no_clobber(src_root: str, src: str, dst_root: str, dst: str, *, expected_sha256: str = "",
                    names: Optional[dict] = None) -> None:
    """Move ``src`` (below ``src_root``) to ``dst`` (below ``dst_root``)
    without following a link anywhere below either root and without ever
    replacing an existing entry.

    1. The source must be a regular file; it is opened ``O_NONBLOCK`` (a FIFO
       or device never blocks) and must be the file the no-follow stat saw.
    2. The copy is written to ``names["incoming"]`` in the target folder
       (created 0600), given the source's owner when allowed and its
       permission bits without setuid/setgid/sticky, fsynced, checked against
       ``expected_sha256`` and its own re-read, and the source must be
       unchanged. Only then is it linked to ``dst`` (never replacing), so the
       final name only ever holds a complete file (F2).
    3. The source is renamed to ``names["aside"]``, which must still be the
       copied file while ``dst`` is still the copy, and is unlinked.
    A failure puts the source back and removes the copy; a source that cannot
    be put back raises ``Stranded`` and the copy is kept.
    """
    _require()
    names = names or new_move_names()
    inc_name, aside_name = names["incoming"], names["aside"]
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
            if not stat.S_ISREG(st.st_mode) or _inode(st) != _inode(before):
                raise SourceChanged(errno.ESTALE, f"{src} was replaced before the move")
            out_fd = os.open(inc_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
            ours = _inode(os.fstat(out_fd))
            placed = aside = False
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
                if hasattr(os, "fchown"):
                    try:  # F8: the owner, when this process may set it
                        os.fchown(out_fd, st.st_uid, st.st_gid)
                    except PermissionError:
                        pass
                os.fchmod(out_fd, stat.S_IMODE(st.st_mode) & 0o777)  # N-A: no setuid/setgid/sticky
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
                try:
                    _link_no_replace(dfd, inc_name, d_name)
                except OSError as exc:
                    if exc.errno in _NO_LINKS:  # R3-10: nothing moved yet
                        raise LinkUnsupported(exc.errno, f"the folder of {dst} has no hard links") from exc
                    raise
                placed = True
                _unlink_if(dfd, inc_name, ours)
                # R3-2: the copy already has the source's owner, who could
                # rewrite it after the check above; check it again now it is
                # placed, before the source goes.
                if _digest_fd(out_fd) != copied:
                    raise SourceChanged(errno.ESTALE, f"the copy of {src} changed during the move")
                os.fsync(dfd)
                os.rename(s_name, aside_name, src_dir_fd=sfd, dst_dir_fd=sfd)
                aside = True  # only once the rename happened (N-B)
                now = _lstat(sfd, aside_name)
                if now is None or _identity(now) != _identity(st):
                    raise SourceChanged(errno.ESTALE, f"{src} was replaced during the move")
                final = _lstat(dfd, d_name)
                if final is None or _inode(final) != ours:  # N-C
                    raise SourceChanged(errno.ESTALE, f"the copy of {src} was replaced during the move")
                os.unlink(aside_name, dir_fd=sfd)
                aside = False
            except BaseException:
                if aside:
                    # Raises Stranded (and keeps the copy) when it cannot.
                    _put_back(sfd, aside_name, s_name, src, os.path.join(os.path.dirname(src), aside_name))
                with contextlib.suppress(OSError):
                    _unlink_if(dfd, inc_name, ours)
                if placed:
                    with contextlib.suppress(OSError):
                        _unlink_if(dfd, d_name, ours)
                raise
            finally:
                os.close(out_fd)
        finally:
            os.close(in_fd)


def _sha_of(dfd: int, name: str) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    """The content hash and inode of a regular file ``name`` (no-follow)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, None
        return _digest_fd(fd), _inode(st)
    finally:
        os.close(fd)


def settle(src_root: str, src: str, dst_root: str, dst: str, names: dict, expected_sha256: str = "") -> str:
    """Finish or undo a move a crash interrupted (F1), from the names the
    caller recorded before it. Returns what it did: "" (nothing left over),
    "completed" (the copy at ``dst`` is verified identical to the aside
    source, which is removed), "restored" (the aside source is put back at
    ``src``). Raises ``Stranded`` when the aside source can neither be
    proved copied nor put back."""
    _require()
    if not valid_move_names(names):  # R3-1: only a pair new_move_names made
        raise PinnedPathError(errno.EINVAL, "the recorded move names are not the engine's own")
    s_parts, d_parts = split_under(src_root, src), split_under(dst_root, dst)
    did = ""
    try:
        with pinned_dir(dst_root, d_parts[:-1]) as dfd:
            inc = _lstat(dfd, names["incoming"])
            if inc is not None and stat.S_ISREG(inc.st_mode):
                # A copy that was never placed, or the placed copy's second
                # name: either way only ours, by its private name.
                _unlink_if(dfd, names["incoming"], _inode(inc))
            dst_sha, _dst_inode = _sha_of(dfd, d_parts[-1])
    except FileNotFoundError:
        dst_sha = None
    try:
        with pinned_dir(src_root, s_parts[:-1]) as sfd:
            aside_sha, aside_inode = _sha_of(sfd, names["aside"])
            if aside_sha is None:
                return did
            aside_path = os.path.join(os.path.dirname(src), names["aside"])
            if expected_sha256 and aside_sha != expected_sha256.lower():
                # R3-5: not the file this move recorded; it stays where it is.
                raise Stranded(src, aside_path, (
                    f"{aside_path} is not the file this record moved (its content differs), so it "
                    f"was left where it is and {src} was not touched. Check that file and move it "
                    "away, then run the undo again."))
            want = (expected_sha256 or aside_sha).lower()
            if dst_sha is not None and dst_sha == aside_sha == want:
                _unlink_if(sfd, names["aside"], aside_inode)
                return "completed"
            _put_back(sfd, names["aside"], s_parts[-1], src, aside_path)
            return "restored"
    except FileNotFoundError:
        return did


def roots_pair(src: str, dst: str, roots: Sequence[str]) -> Tuple[str, str]:
    """The roots ``src`` and ``dst`` are moved below; refuses a path under
    none of ``roots``."""
    s_root, d_root = root_for(src, roots), root_for(dst, roots)
    if not s_root or not d_root:
        raise PinnedPathError(errno.EXDEV, "the move leaves the configured folders")
    return s_root, d_root
