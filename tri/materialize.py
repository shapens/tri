"""Materialize Tri trees into real directories as cheaply as the filesystem allows.

Backends:
- ``clone``: block-level copy-on-write clones from a raw checkout cache
  (APFS ``clonefile``, Linux ``FICLONE`` on btrfs/XFS/bcachefs/ZFS, Windows
  ReFS/Dev Drive ``FSCTL_DUPLICATE_EXTENTS_TO_FILE``). A clone costs metadata
  until one side writes. On macOS a whole base tree is cloned in one call.
- ``copy``: plain file writes. Works everywhere; reported as ``degraded``.

Every materialization records a stat baseline so later scans only read files
whose ``(size, mtime, inode, mode)`` changed. All regular files get the fixed
mtime ``FIXED_MTIME`` so any write is visible even on coarse-timestamp
filesystems.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import stat
import struct
import sys
import tempfile
import time
import unicodedata
import uuid
import zlib
from collections import deque
from concurrent.futures import Executor
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

FIXED_MTIME = 946684800  # 2000-01-01T00:00:00Z: old enough to be stable, new enough for zip tools.
_FIXED_NS = FIXED_MTIME * 1_000_000_000
BACKEND_ENV = "TRI_MATERIALIZE_BACKEND"
RACY_WINDOW_NS = 2_000_000_000


class MaterializeError(Exception):
    def __init__(self, code: str, message: str, **fields: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fields = fields


# ---------------------------------------------------------------------------
# Platform clone primitives


_clonefile_fn: Any = None
_fclonefileat_fn: Any = None
_flistxattr_fn: Any = None
_fgetxattr_fn: Any = None
_acl_get_fd_fn: Any = None
_acl_free_fn: Any = None
_fsetxattr_fn: Any = None
_fchflags_fn: Any = None
if sys.platform == "darwin":  # pragma: no branch
    try:
        import ctypes

        _libc = ctypes.CDLL(None, use_errno=True)
        _clonefile_fn = _libc.clonefile
        _clonefile_fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        _clonefile_fn.restype = ctypes.c_int
        _fclonefileat_fn = _libc.fclonefileat
        _fclonefileat_fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        _fclonefileat_fn.restype = ctypes.c_int
        _flistxattr_fn = _libc.flistxattr
        _flistxattr_fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        _flistxattr_fn.restype = ctypes.c_ssize_t
        _fgetxattr_fn = _libc.fgetxattr
        _fgetxattr_fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
        _fgetxattr_fn.restype = ctypes.c_ssize_t
        _acl_get_fd_fn = _libc.acl_get_fd_np
        _acl_get_fd_fn.argtypes = [ctypes.c_int, ctypes.c_uint]
        _acl_get_fd_fn.restype = ctypes.c_void_p
        _acl_free_fn = _libc.acl_free
        _acl_free_fn.argtypes = [ctypes.c_void_p]
        _acl_free_fn.restype = ctypes.c_int
    except (OSError, AttributeError):  # pragma: no cover
        _clonefile_fn = None
    else:
        try:
            _fsetxattr_fn = _libc.fsetxattr
            _fsetxattr_fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
            _fsetxattr_fn.restype = ctypes.c_int
            _fchflags_fn = _libc.fchflags
            _fchflags_fn.argtypes = [ctypes.c_int, ctypes.c_uint]
            _fchflags_fn.restype = ctypes.c_int
        except AttributeError:  # pragma: no cover
            _fsetxattr_fn = None

_CLONE_NOFOLLOW = 0x0001
_CLONE_NOOWNERCOPY = 0x0002
_DARWIN_AT_FDCWD = -2
_DARWIN_ACL_TYPE_EXTENDED = 0x100
_PROVENANCE_ATTR = b"com.apple.provenance"
_APFS_COMPRESSED_ATTR = b"com.apple.decmpfs"
_APFS_MAX_INLINE_COMPRESSED = 3802
_FICLONE = 0x40049409
_FSCTL_DUPLICATE_EXTENTS_TO_FILE = 0x00098344


@cache
def apfs_accelerator():
    """Load the optional packaged accelerator once, falling back to Python."""
    if sys.platform == "darwin" and hasattr(os, "O_NOFOLLOW_ANY"):
        try:
            from tri import apfs_accel
        except (ImportError, OSError, AttributeError):
            pass
        else:
            return apfs_accel
    return None


def _clonefile(src: Path, dst: Path) -> None:
    import ctypes

    rc = _clonefile_fn(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW | _CLONE_NOOWNERCOPY)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dst))


def _ficlone(src: Path, dst: Path) -> None:
    import fcntl

    with open(src, "rb") as fsrc:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            fcntl.ioctl(fd, _FICLONE, fsrc.fileno())
        except OSError:
            os.close(fd)
            try:
                os.unlink(dst)
            except OSError:
                pass
            raise
        os.close(fd)


def _refs_clone(src: Path, dst: Path) -> None:  # pragma: no cover - Windows only
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class DUPLICATE_EXTENTS_DATA(ctypes.Structure):
        _fields_ = [
            ("FileHandle", wintypes.HANDLE),
            ("SourceFileOffset", ctypes.c_longlong),
            ("TargetFileOffset", ctypes.c_longlong),
            ("ByteCount", ctypes.c_longlong),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    size = src.stat().st_size
    with open(src, "rb") as fsrc, open(dst, "xb") as fdst:
        if size == 0:
            return
        free = wintypes.DWORD()
        sectors = wintypes.DWORD()
        bytes_per_sector = wintypes.DWORD()
        clusters = wintypes.DWORD()
        drive = os.path.splitdrive(os.path.abspath(dst))[0] + "\\"
        if not kernel32.GetDiskFreeSpaceW(drive, ctypes.byref(sectors), ctypes.byref(bytes_per_sector), ctypes.byref(free), ctypes.byref(clusters)):
            raise OSError(ctypes.get_last_error(), "GetDiskFreeSpaceW failed", str(dst))
        cluster = sectors.value * bytes_per_sector.value or 4096
        fdst.truncate(size)
        data = DUPLICATE_EXTENTS_DATA()
        data.FileHandle = msvcrt.get_osfhandle(fsrc.fileno())
        data.SourceFileOffset = 0
        data.TargetFileOffset = 0
        data.ByteCount = (size + cluster - 1) // cluster * cluster
        returned = wintypes.DWORD()
        ok = kernel32.DeviceIoControl(
            wintypes.HANDLE(msvcrt.get_osfhandle(fdst.fileno())),
            _FSCTL_DUPLICATE_EXTENTS_TO_FILE,
            ctypes.byref(data),
            ctypes.sizeof(data),
            None,
            0,
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "FSCTL_DUPLICATE_EXTENTS_TO_FILE failed", str(dst))
        fdst.truncate(size)


def platform_clone_method() -> str | None:
    if sys.platform == "darwin" and _clonefile_fn is not None:
        return "clonefile"
    if sys.platform.startswith("linux"):
        return "ficlone"
    if os.name == "nt":  # pragma: no cover
        return "refs"
    return None


def clone_file(src: Path, dst: Path, method: str) -> None:
    """Clone ``src`` to a new file ``dst`` sharing blocks; raises OSError when unsupported."""
    if method == "clonefile":
        _clonefile(src, dst)
    elif method == "ficlone":
        _ficlone(src, dst)
    elif method == "refs":  # pragma: no cover
        _refs_clone(src, dst)
    else:
        raise OSError(errno.ENOTSUP, f"unknown clone method {method}", str(dst))


def clone_dir_supported() -> bool:
    return sys.platform == "darwin" and _clonefile_fn is not None


def clone_dir(src: Path, dst: Path) -> bool:
    """Clone a whole directory tree in one call (macOS only). ``dst`` must not exist."""
    if not clone_dir_supported():
        return False
    try:
        _clonefile(src, dst)
        return True
    except OSError:
        return False


def clone_file_xattrs(fd: int) -> bytes | None:
    """Return ordinary macOS file provenance, or None for other metadata."""
    import ctypes

    names = ctypes.create_string_buffer(len(_PROVENANCE_ATTR) + 1)
    size = _flistxattr_fn(fd, names, len(names), 0)
    if size == 0:
        return b""
    if size != len(_PROVENANCE_ATTR) + 1:
        return None
    if names.value != _PROVENANCE_ATTR:
        return None
    value = ctypes.create_string_buffer(64)
    size = _fgetxattr_fn(fd, _PROVENANCE_ATTR, value, len(value), 0, 0)
    return b"\x01" + value.raw[:size] if size >= 0 else None


def clone_verified_file(
    src: Path | str, dst: Path | str, digest: str, size: int | None, mode: int, xattrs: bytes | None,
    *, source_dir: int | None = None, target_dir: int | None = None,
    observed: dict[str, tuple[int, str]] | None = None,
) -> bool:
    """Seed an APFS cache file from a Git checkout if it matches the Tri blob."""
    flags = getattr(os, "O_NOFOLLOW_ANY", None)
    if flags is None or _fclonefileat_fn is None or xattrs is None:
        return False
    cloned = accepted = False
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NONBLOCK | flags, dir_fd=source_dir)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (size is not None and info.st_size != size) or info.st_flags:
                return False
            if _fclonefileat_fn(fd, _DARWIN_AT_FDCWD if target_dir is None else target_dir, os.fsencode(dst), _CLONE_NOOWNERCOPY) != 0:
                return False
            cloned = True
        finally:
            os.close(fd)
        accepted = verify_clone(dst, digest, size, mode, xattrs, target_dir, observed)
        return accepted
    except OSError:
        return False
    finally:
        if cloned and not accepted:
            os.unlink(dst, dir_fd=target_dir)


def verify_clone(
    path: Path | str, digest: str, size: int | None, mode: int, xattrs: bytes, dir_fd: int | None = None,
    observed: dict[str, tuple[int, str]] | None = None,
) -> bool:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, dir_fd=dir_fd), "rb") as candidate:
        fd = candidate.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_flags or clone_file_xattrs(fd) != xattrs:
            return False
        if size is not None and info.st_size != size:
            return False
        if info.st_size <= 64 * 1024:
            data = os.pread(fd, info.st_size + 1, 0)
            if len(data) != info.st_size:
                return False
            computed = hashlib.sha256(data).hexdigest()
        elif observed is None:
            computed = hashlib.file_digest(candidate, "sha256").hexdigest()
        else:
            return False
        if observed is None and computed != digest:
            return False
        if stat.S_IMODE(info.st_mode) != mode:
            os.fchmod(fd, mode)
        os.utime(fd, ns=(_FIXED_NS, _FIXED_NS))
        if observed is not None:
            observed[digest] = (info.st_size, computed)
        return True


def _regular_child_names(directory_fd: int) -> set[str] | None:
    names = set()
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                return None
            names.add(entry.name)
    return names


def _has_no_extended_acl(fd: int) -> bool:
    import ctypes

    if _acl_get_fd_fn is None or _acl_free_fn is None:
        return False
    acl = _acl_get_fd_fn(fd, _DARWIN_ACL_TYPE_EXTENDED)
    if acl:
        _acl_free_fn(acl)
        return False
    return ctypes.get_errno() == errno.ENOENT


def _clone_verified_leaf(
    source_fd: int,
    target: Path,
    scratch: Path,
    files: list[tuple[tuple[str, bool], str, int | None]],
    directory_mode: int,
    xattrs: bytes,
    observed: dict[str, tuple[int, str]] | None = None,
) -> bool:
    """Seed a pristine cache leaf after checking the clone against the snapshot."""
    expected = {name for _, name, _ in files}
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if os.fstat(source_fd).st_flags or _regular_child_names(source_fd) != expected:
            return False
        with ExitStack() as cleanup:
            parent_fd = os.open(target.parent, flags)
            cleanup.callback(os.close, parent_fd)
            if not _has_no_extended_acl(parent_fd):
                return False
            # A rejected clone must stay outside the directory that becomes the base.
            staging = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix=".seed-", suffix=".tmp", dir=scratch, ignore_cleanup_errors=True)
            )
            staging_fd = os.open(staging, flags)
            cleanup.callback(os.close, staging_fd)
            reference_attrs = clone_file_xattrs(staging_fd)
            if reference_attrs is None or not _has_no_extended_acl(staging_fd):
                return False
            if _fclonefileat_fn(source_fd, staging_fd, b"leaf", _CLONE_NOOWNERCOPY) != 0:
                return False
            candidate_fd = os.open("leaf", flags, dir_fd=staging_fd)
            cleanup.callback(os.close, candidate_fd)
            info = os.fstat(candidate_fd)
            if info.st_flags or info.st_gid != os.fstat(parent_fd).st_gid or clone_file_xattrs(candidate_fd) != reference_attrs:
                return False
            if _regular_child_names(candidate_fd) != expected:
                return False
            accelerator = apfs_accelerator()
            verified = None
            if accelerator is not None:
                if observed is None:
                    verified = accelerator.verify_files(candidate_fd, files, xattrs, FIXED_MTIME)
                else:
                    verified = accelerator.observe_files(candidate_fd, files, xattrs, FIXED_MTIME, observed)
            if verified is False:
                return False
            if verified is None:
                for (digest, executable), filename, size in files:
                    mode = 0o755 if executable else 0o644
                    if not verify_clone(filename, digest, size, mode, xattrs, candidate_fd, observed):
                        return False
            os.fchmod(candidate_fd, directory_mode)
            os.utime(candidate_fd)
            os.rename("leaf", target.name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
            return True
    except OSError:
        return False


def _compact_apfs_file(filename: str, name: str, parent_fd: int, scratch_fd: int) -> None:
    """Replace a plain cached file with a verified, transparently compressed clone."""
    flags = os.O_NOFOLLOW_ANY
    try:
        with ExitStack() as cleanup:
            source_fd = os.open(filename, os.O_RDONLY | os.O_NONBLOCK | flags, dir_fd=parent_fd)
            cleanup.callback(os.close, source_fd)
            info = os.fstat(source_fd)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_flags
                or info.st_mode & 0o7000 or not info.st_blocks or not 2048 <= info.st_size <= 65536
            ):
                return
            source_attrs = clone_file_xattrs(source_fd)
            if source_attrs is None or not _has_no_extended_acl(source_fd):
                return
            contents = os.pread(source_fd, info.st_size + 1, 0)
            if len(contents) != info.st_size:
                return
            # decmpfs header with the inline zlib codec. APFS exposes the original bytes.
            packed = struct.pack("<IIQ", 0x636D7066, 3, len(contents)) + zlib.compress(contents, 1)
            if len(packed) > min(_APFS_MAX_INLINE_COMPRESSED, len(contents) // 4):
                return
            if _fclonefileat_fn(source_fd, scratch_fd, os.fsencode(name), _CLONE_NOOWNERCOPY) != 0:
                return
            clone_fd = os.open(name, os.O_RDWR | flags, dir_fd=scratch_fd)
            cleanup.callback(os.close, clone_fd)
            clone = os.fstat(clone_fd)
            if (
                (clone.st_mode, clone.st_uid, clone.st_gid, clone.st_birthtime)
                != (info.st_mode, info.st_uid, info.st_gid, info.st_birthtime)
                or clone_file_xattrs(clone_fd) != source_attrs or not _has_no_extended_acl(clone_fd)
            ):
                return
            os.ftruncate(clone_fd, 0)
            if _fsetxattr_fn(clone_fd, _APFS_COMPRESSED_ATTR, packed, len(packed), 0, 0) != 0:
                return
            if _fchflags_fn(clone_fd, stat.UF_COMPRESSED) != 0 or os.pread(clone_fd, len(contents) + 1, 0) != contents:
                return
            os.utime(clone_fd, ns=(info.st_atime_ns, info.st_mtime_ns))
            current = os.stat(filename, dir_fd=parent_fd, follow_symlinks=False)
            if (current.st_ino, current.st_ctime_ns) == (info.st_ino, info.st_ctime_ns):
                os.replace(name, filename, src_dir_fd=scratch_fd, dst_dir_fd=parent_fd)
    except OSError:
        # Any failed trial leaves the original intact or a fully verified replacement.
        return


def compact_apfs_environment(root: Path, build_dir: Path) -> None:
    """Bound compression work on private, newly installed APFS outputs."""
    if not hasattr(os, "O_NOFOLLOW_ANY") or _fsetxattr_fn is None or _fchflags_fn is None or _fclonefileat_fn is None:
        return
    from concurrent.futures import ThreadPoolExecutor
    from itertools import islice

    groups: list[tuple[int, str, list[str]]] = []
    accelerator = apfs_accelerator()
    max_files = 512
    remaining = max_files
    for directory, _, filenames in islice(os.walk(root), 128):
        selected = filenames[:remaining]
        for offset in range(0, len(selected), 64):
            groups.append((max_files - remaining + offset, directory, selected[offset : offset + 64]))
        remaining -= len(selected)
        if not remaining:
            break
    if not groups:
        return

    def compact_group(group: tuple[int, str, list[str]]) -> None:
        offset, directory, filenames = group
        try:
            parent_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
        except OSError:
            return
        try:
            if accelerator is None:
                for index, filename in enumerate(filenames, offset):
                    _compact_apfs_file(filename, str(index), parent_fd, scratch_fd)
                return
            changed = accelerator.compact(parent_fd, scratch_fd, filenames, offset)
            for index, (filename, installed) in enumerate(zip(filenames, changed, strict=True), offset):
                if not installed:
                    _compact_apfs_file(filename, str(index), parent_fd, scratch_fd)
        finally:
            os.close(parent_fd)

    try:
        with ExitStack() as cleanup:
            staging = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=".compact-", dir=build_dir, ignore_cleanup_errors=True))
            scratch_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            cleanup.callback(os.close, scratch_fd)
            if not _has_no_extended_acl(scratch_fd):
                return
            pool = cleanup.enter_context(ThreadPoolExecutor(max_workers=4))
            list(pool.map(compact_group, groups))
    except OSError:
        # The environment remains usable without the space optimization.
        return


_probe_cache: dict[int, str | None] = {}


def probe_clone(directory: Path) -> str | None:
    """Return the clone method that works on ``directory``'s volume, or None."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        dev = directory.stat().st_dev
    except OSError:
        return None
    if dev in _probe_cache:
        return _probe_cache[dev]
    method = platform_clone_method()
    result: str | None = None
    if method is not None:
        probe_dir = directory / f".tri-clone-probe-{uuid.uuid4().hex}"
        try:
            probe_dir.mkdir()
            src = probe_dir / "src"
            src.write_bytes(b"tri clone probe\n" * 64)
            clone_file(src, probe_dir / "dst", method)
            if (probe_dir / "dst").read_bytes() == src.read_bytes():
                result = method
        except OSError:
            result = None
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
    _probe_cache[dev] = result
    return result


# ---------------------------------------------------------------------------
# Helpers


def make_tree_writable(root: Path) -> None:
    _force_writable(root)


def prepare_writable_environment(root: Path) -> None:
    """Normalize the private clone of an installer output."""
    _force_writable(root, private_env=True)



def _update_apfs_package_modes(
    root: Path, directory_mode: int, file_mode: Callable[[int], int],
    masks: tuple[int, int], pool: Executor | None,
) -> int | None:
    """Use one metadata read per ordinary leaf, with the standard walker on fallback."""
    accelerator = apfs_accelerator()
    if accelerator is None:
        return None

    def direct_dirs(parent: Path) -> list[Path] | None:
        with os.scandir(parent) as entries:
            values = []
            for entry in entries:
                if len(values) == 128 or not entry.is_dir(follow_symlinks=False):
                    return None
                values.append(Path(entry.path))
        return values

    try:
        outputs = direct_dirs(root)
        if not outputs or len(outputs) > 4:
            return None
        packages = []
        for output in outputs:
            group = direct_dirs(output)
            if group is None:
                return None
            packages.extend(group)
        if not 16 <= len(packages) <= 256:
            return None
    except OSError:
        return None

    def set_directory(path: Path) -> None:
        try:
            if not path.is_symlink():
                path.chmod(directory_mode)
        except OSError:
            pass

    def update_package(path: Path) -> int:
        set_directory(path)
        native = accelerator.update_regular_leaf(path, *masks)
        if native is not None:
            return native[0]
        if path.is_symlink():
            return 0
        return update_tree_modes(path, directory_mode=directory_mode, file_mode=file_mode)

    for output in outputs:
        set_directory(output)
    if pool is None:
        return sum(map(update_package, packages))
    return sum(pool.map(update_package, packages))

def update_tree_modes(
    root: Path,
    *,
    directory_mode: int,
    file_mode: Callable[[int], int],
    pool: Executor | None = None,
    apfs_modes: tuple[int, int] | None = None,
) -> int:
    """Set descendant modes without following links and return logical file bytes."""

    apfs_update = None
    if sys.platform == "darwin" and hasattr(os, "O_NOFOLLOW_ANY"):
        if apfs_modes is not None:
            size = _update_apfs_package_modes(root, directory_mode, file_mode, apfs_modes, pool)
            if size is not None:
                return size
        try:
            from tri.apfs_tree_modes import update_file_modes as apfs_update
        except (AttributeError, OSError):
            pass

    def file_batches() -> Iterator[tuple[str, list[str], bool]]:
        for dirpath, dirnames, filenames in os.walk(root):
            # Process directory modes before descending into unreadable output.
            for name in dirnames:
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    try:
                        os.chmod(path, directory_mode)
                    except OSError:
                        pass
            use_bulk = 16 <= len(filenames) <= 128
            for offset in range(0, len(filenames), 128):
                yield dirpath, filenames[offset : offset + 128], use_bulk

    def update_files(dirpath: str, filenames: list[str], use_bulk: bool) -> int:
        if use_bulk and apfs_update is not None:
            bulk_size = apfs_update(dirpath, filenames, file_mode)
            if bulk_size is not None:
                return bulk_size
        total = 0
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                info = os.lstat(path)
                total += info.st_size
                if not stat.S_ISLNK(info.st_mode):
                    mode = stat.S_IMODE(info.st_mode)
                    desired = file_mode(mode)
                    if mode != desired:
                        os.chmod(path, desired)
            except OSError:
                pass
        return total

    if pool is None:
        return sum(update_files(*batch) for batch in file_batches())
    pending = deque()
    total = 0
    for batch in file_batches():
        pending.append(pool.submit(update_files, *batch))
        if len(pending) >= 16:
            total += pending.popleft().result()
    return total + sum(future.result() for future in pending)


def _force_writable(root: Path, *, private_env: bool = False, pool: Executor | None = None) -> None:
    if not root.exists() or root.is_symlink():
        return
    mask = 0o7755 if private_env else 0o7777
    update_tree_modes(root, directory_mode=0o700, file_mode=lambda mode: (mode | 0o600) & mask, pool=pool,
                      apfs_modes=(0o600, mask) if private_env else None)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def remove_tree(root: Path) -> None:
    """Delete a directory tree even when parts of it were made read-only."""
    root = Path(root)
    if root.is_symlink() or root.is_file():
        root.unlink()
        return
    if not root.exists():
        return

    def onerror(func: Callable[..., Any], path: str, exc_info: Any) -> None:
        # Unlock what blocked us; the pass below retries the whole tree. Never
        # re-invoke ``func``: for os.open it needs more than a path.
        for target in (os.path.dirname(path), path):
            try:
                if not os.path.islink(target):
                    os.chmod(target, 0o700)
            except OSError:
                pass

    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    shutil.rmtree(root, onerror=onerror)
    if root.exists():
        _force_writable(root)
        shutil.rmtree(root, onerror=onerror)
    if root.exists():
        _force_writable(root)
        shutil.rmtree(root, ignore_errors=True)


def symlink_target_escapes(root: Path, link_path: Path, target: str) -> bool:
    if Path(target).is_absolute() or target.startswith(("/", "\\")):
        return True
    root_resolved = root.resolve(strict=False)
    resolved_target = (link_path.parent / target).resolve(strict=False)
    try:
        return os.path.commonpath([str(root_resolved), str(resolved_target)]) != str(root_resolved)
    except ValueError:
        return True


def stat_key(st: os.stat_result) -> list[int]:
    # ctime cannot be set from userspace and changes on every write, chmod, or
    # utime, so it catches same-size rewrites that preserve mtime (cp -p, tar).
    if os.name == "nt":  # pragma: no cover - st_ctime is creation time on Windows
        return [st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode]
    return [st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode, st.st_ctime_ns]


def _entry_same(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None:
        return False
    return a.get("blob") == b.get("blob") and a.get("mode") == b.get("mode") and a.get("symlink_target") == b.get("symlink_target")


def _under(path: str, prefixes: Iterable[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def _parent_dirs(paths: Iterable[str]) -> set[str]:
    dirs: set[str] = set()
    for path in paths:
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    return dirs


# ---------------------------------------------------------------------------
# Checkout cache


class CheckoutCache:
    """Raw, uncompressed blob files used as clone sources.

    Files live at ``<root>/<hash[:2]>/<hash>`` (``.x`` suffix for executables),
    carry the fixed mtime, and are created atomically. The cache is disposable.
    """

    def __init__(self, root: Path, read_blob: Callable[[str], bytes]) -> None:
        self.root = Path(root)
        self.read_blob = read_blob

    def path(self, digest: str, executable: bool) -> Path:
        return self.root / digest[:2] / (digest + (".x" if executable else ""))

    def path_for(self, digest: str, blob_id: str, executable: bool) -> Path:
        path = self.path(digest, executable)
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(self.read_blob(blob_id))
        os.chmod(tmp, 0o755 if executable else 0o644)
        os.utime(tmp, ns=(_FIXED_NS, _FIXED_NS))
        os.replace(tmp, path)
        return path

    def size_bytes(self) -> int:
        total = 0
        if not self.root.exists():
            return 0
        for dirpath, _, filenames in os.walk(self.root):
            for name in filenames:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
        return total


# ---------------------------------------------------------------------------
# Materialization records


@dataclass
class Attachment:
    """A directory placed at ``rel`` inside a materialization (e.g. an env output)."""

    rel: str
    source: Path
    mode: str  # "clone" | "link" | "copy" | "auto" (clone, else copy) | "clone-only" (clone, else skip)
    prepared: Path | None = None


def _encode_lease_baseline(baseline: dict[str, list[int]]) -> str | None:
    """Pack each stat field as exact deltas from the previous file's value."""
    paths, rows = zip(*baseline.items())
    width = len(rows[0])
    if width not in (4, 5) or any(len(row) != width or not stat.S_ISREG(row[3]) for row in rows):
        return None
    columns = [[column[0], *(right - left for left, right in zip(column, column[1:]))]
               for column in zip(*rows)]
    raw = json.dumps([paths, columns], separators=(",", ":")).encode()
    return base64.b64encode(zlib.compress(raw, level=1)).decode("ascii")


def _decode_lease_baseline(data: str) -> dict[str, list[int]]:
    from itertools import accumulate

    paths, columns = json.loads(zlib.decompress(base64.b64decode(data, validate=True)))
    if len(columns) not in (4, 5) or not all(len(column) == len(paths) for column in columns):
        raise ValueError("invalid stat columns in lease baseline")
    rows = zip(*(accumulate(column) for column in columns), strict=True)
    baseline = {path: list(values) for path, values in zip(paths, rows, strict=True)}
    if len(baseline) != len(paths) or any(not isinstance(path, str) for path in baseline):
        raise ValueError("invalid paths in lease baseline")
    return baseline


@dataclass
class Materialization:
    path: Path
    backend: str
    degraded: bool
    baseline: dict[str, list[int]] = field(default_factory=dict)
    skip_prefixes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    used_base: bool = False
    clone_method: str | None = None
    notes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def content_root(self) -> Path:
        """Directory to read changed files from after the command exits."""
        return self.path

    @property
    def writable_root(self) -> Path:
        """Directory Tri may drop files into before the command starts."""
        return self.path

    def wrap(self, argv: list[str]) -> list[str]:
        return list(argv)

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "degraded": self.degraded,
            "clone_method": self.clone_method,
            "used_base": self.used_base,
            "attachments": list(self.skip_prefixes),
            "skipped_entries": list(self.skipped),
            "notes": list(self.notes),
        }

    def save_baseline(self, file: Path, *, compact_lease: bool = False) -> None:
        file = Path(file)
        file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "backend": self.backend,
            "degraded": self.degraded,
            "clone_method": self.clone_method,
            "skip_prefixes": self.skip_prefixes,
            "skipped": self.skipped,
        }
        if compact_lease and len(self.baseline) >= 512:
            compact = _encode_lease_baseline(self.baseline)
            if compact is not None:
                # Previous readers use a full content scan when cached stats are absent.
                payload["baseline_delta_zlib"] = compact
        if "baseline_delta_zlib" not in payload and len(self.baseline) >= 512:
            raw = json.dumps(self.baseline, separators=(",", ":")).encode()
            compact = base64.b64encode(zlib.compress(raw, level=1)).decode("ascii")
            if len(compact) < len(raw):
                payload["baseline_zlib"] = compact
        if "baseline_zlib" not in payload and "baseline_delta_zlib" not in payload:
            payload["baseline"] = self.baseline
        tmp = file.with_name(f".{file.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")))
        os.replace(tmp, file)

    def update_baseline(self, observed: dict[str, list[int]], deleted: Iterable[str] = ()) -> None:
        """Record stats observed *before* changed files were read, so a write
        racing with an import still shows up on the next scan."""
        # A file modified within the last couple of seconds is "racily clean": on
        # coarse-timestamp filesystems a further same-size write could keep its
        # stat key, so leave the old key and let the next scan re-hash it.
        horizon = time.time_ns() - RACY_WINDOW_NS
        for path, key in observed.items():
            if len(key) > 1 and key[1] >= horizon:
                continue
            self.baseline[path] = key
        for path in deleted:
            self.baseline.pop(path, None)

    def refresh_baseline(self) -> None:
        self.baseline = take_baseline(self.path, self.skip_prefixes)

    def scan(self, entries: dict[str, dict[str, Any]], ignore: Any = None) -> tuple[list[str], list[str]]:
        """Return ``(changed_or_new, deleted)`` paths relative to ``entries``.

        A file is a candidate change when its stat key differs from the baseline
        or it is new; callers confirm by content hash. New files matched by
        ``ignore`` (an ``IgnoreRules``) are skipped, and ignored directories that
        hold no tracked files are not descended into.
        """
        return scan_directory(self.path, self.baseline, entries, ignore=ignore, skip_prefixes=self.skip_prefixes, skipped=self.skipped)

    def release(self) -> None:
        remove_tree(self.path)


def take_baseline(root: Path, skip_prefixes: Iterable[str] = ()) -> dict[str, list[int]]:
    skip = set(skip_prefixes)
    baseline: dict[str, list[int]] = {}

    def walk(directory: str, rel: str) -> None:
        try:
            it = os.scandir(directory)
        except OSError:
            return
        with it:
            for entry in it:
                child = f"{rel}/{entry.name}" if rel else entry.name
                if entry.name == ".git" or child in skip:
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        walk(entry.path, child)
                    elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                        baseline[child] = stat_key(entry.stat(follow_symlinks=False))
                except OSError:
                    continue

    walk(str(root), "")
    return baseline


def scan_directory(
    root: Path,
    baseline: dict[str, list[int]],
    entries: dict[str, dict[str, Any]],
    *,
    ignore: Any = None,
    skip_prefixes: Iterable[str] = (),
    skipped: Iterable[str] = (),
) -> tuple[list[str], list[str]]:
    skip = set(skip_prefixes)
    skipped_set = set(skipped)
    tracked_dirs = _parent_dirs(entries)
    present: set[str] = set()
    changed: list[str] = []

    def walk(directory: str, rel: str) -> None:
        try:
            it = os.scandir(directory)
        except OSError:
            return
        with it:
            for entry in it:
                child = f"{rel}/{entry.name}" if rel else entry.name
                if entry.name == ".git" or child in skip:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if is_dir:
                        if ignore is not None and child not in tracked_dirs and ignore.dir_ignored(child):
                            continue
                        walk(entry.path, child)
                        continue
                    if not (entry.is_file(follow_symlinks=False) or entry.is_symlink()):
                        continue
                    present.add(child)
                    key = baseline.get(child)
                    if key is not None and key == stat_key(entry.stat(follow_symlinks=False)):
                        continue
                    if child not in entries and ignore is not None and ignore.matches(child):
                        continue
                    changed.append(child)
                except OSError:
                    continue

    walk(str(root), "")
    deleted = [
        path
        for path in entries
        if path not in present and path not in skipped_set and not _under(path, skip)
    ]
    return sorted(changed), sorted(deleted)


def load_materialization(path: Path, baseline_file: Path) -> Materialization:
    payload = json.loads(Path(baseline_file).read_text())
    baseline = payload.get("baseline", {})
    if "baseline_zlib" in payload:
        baseline = json.loads(zlib.decompress(base64.b64decode(payload["baseline_zlib"], validate=True)))
    elif "baseline_delta_zlib" in payload:
        try:
            baseline = _decode_lease_baseline(payload["baseline_delta_zlib"])
        except (TypeError, ValueError, zlib.error):
            # Stat data is a cache. Validate content if it could not be decoded.
            baseline = {}
    return Materialization(
        path=Path(path),
        backend=payload.get("backend", "copy"),
        degraded=bool(payload.get("degraded", True)),
        baseline={k: list(v) for k, v in baseline.items()},
        skip_prefixes=list(payload.get("skip_prefixes", [])),
        skipped=list(payload.get("skipped", [])),
        clone_method=payload.get("clone_method"),
    )


# ---------------------------------------------------------------------------
# Materializer


class Materializer:
    def __init__(
        self,
        home: Path,
        cache: CheckoutCache,
        *,
        read_blob: Callable[[str], bytes],
        load_tree: Callable[[str], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.home = Path(home)
        self.cache = cache
        self.read_blob = read_blob
        self.load_tree = load_tree
        self.bases = self.home / "bases"

    # -- capability -------------------------------------------------------

    def clone_method_for(self, directory: Path) -> str | None:
        """Clone method usable between the checkout cache and ``directory``."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.cache.root.mkdir(parents=True, exist_ok=True)
        try:
            if directory.stat().st_dev != self.cache.root.stat().st_dev:
                return None
        except OSError:
            return None
        return probe_clone(self.cache.root)

    def choose_backend(self, dest_parent: Path, requested: str | None = None) -> tuple[str, str | None, list[dict[str, Any]]]:
        requested = (requested or os.environ.get(BACKEND_ENV) or "auto").lower()
        notes: list[dict[str, Any]] = []
        if requested == "copy":
            return "copy", None, notes
        method = self.clone_method_for(dest_parent)
        if method is not None:
            return "clone", method, notes
        if requested == "clone":
            notes.append({"code": "clone_unavailable", "message": "Requested clone backend is not supported here; used copy."})
        return "copy", None, notes

    # -- placing files ----------------------------------------------------

    def _place(
        self, root: Path, path: str, entry: dict[str, Any], method: str | None, skipped: list[str],
        *, base_sources: dict[tuple[str, bool], Path] | None = None,
    ) -> None:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = entry.get("mode", "100644")
        if mode == "120000":
            link = entry.get("symlink_target")
            if not isinstance(link, str):
                link = self.read_blob(entry["blob"]).decode(errors="replace")
            try:
                os.symlink(link, target)
            except OSError:
                # Windows without symlink privilege: leave the entry unmaterialized.
                skipped.append(path)
            return
        executable = mode == "100755"
        digest = entry.get("hash")
        if base_sources is not None and method is not None and isinstance(digest, str):
            key = (digest, executable)
            source = base_sources.get(key) or self.cache.path(digest, executable)
            try:
                clone_file(source, target, method)
                base_sources[key] = target
                return
            except FileNotFoundError:
                # Seed the base directly when there is no raw cache entry.
                base_sources[key] = target
        elif method is not None and isinstance(digest, str):
            src = self.cache.path_for(digest, entry["blob"], executable)
            try:
                clone_file(src, target, method)
            except FileNotFoundError:
                # Cache entry evicted between lookup and clone: recreate it once.
                src = self.cache.path_for(digest, entry["blob"], executable)
                clone_file(src, target, method)
            if method != "clonefile":
                os.chmod(target, 0o755 if executable else 0o644)
                os.utime(target, ns=(_FIXED_NS, _FIXED_NS))
            return
        target.write_bytes(self.read_blob(entry["blob"]))
        os.chmod(target, 0o755 if executable else 0o644)
        os.utime(target, ns=(_FIXED_NS, _FIXED_NS))

    def _check_symlinks(self, root: Path, entries: dict[str, dict[str, Any]]) -> None:
        for path, entry in entries.items():
            if entry.get("mode") != "120000":
                continue
            link = entry.get("symlink_target")
            if not isinstance(link, str):
                link = self.read_blob(entry["blob"]).decode(errors="replace")
            if symlink_target_escapes(root, root / path, link):
                raise MaterializeError("path_escaped_mount", "Stored symlink target escapes the materialized workspace root.", object=path, target=link)

    def ensure_base(self, tree_id: str, entries: dict[str, dict[str, Any]], method: str, donor: Path | None = None) -> Path | None:
        """Build (once) a pristine clone-source directory for a base tree."""
        final = self.bases / tree_id
        if final.is_dir():
            try:
                os.utime(final)
            except OSError:
                pass
            return final
        self.bases.mkdir(parents=True, exist_ok=True)
        tmp = self.bases / f".{tree_id}.{uuid.uuid4().hex}.tmp"
        try:
            skipped: list[str] = []
            if not self._derive_base(tmp, entries, method, skipped):
                tmp.mkdir()
                base_sources = self._seed_base_from_donor(tmp, entries, donor) if donor is not None else {}
                seeded = set(base_sources.values())
                for path, entry in entries.items():
                    if tmp / path not in seeded:
                        self._place(tmp, path, entry, method, skipped, base_sources=base_sources)
            os.rename(tmp, final)
        except OSError:
            remove_tree(tmp)
            return final if final.is_dir() else None
        return final

    def _seed_base_from_donor(
        self, tmp: Path, entries: dict[str, dict[str, Any]], donor: Path,
        observed: dict[str, tuple[int, str]] | None = None,
    ) -> dict[tuple[str, bool], Path]:
        if _fclonefileat_fn is None or _flistxattr_fn is None or _fgetxattr_fn is None or not hasattr(os, "O_NOFOLLOW_ANY"):
            return {}
        try:
            if donor.stat().st_dev != tmp.stat().st_dev:
                return {}
            with tempfile.TemporaryFile(dir=self.bases) as reference:
                xattrs = clone_file_xattrs(reference.fileno())
        except OSError:
            return {}
        if xattrs is None or len({unicodedata.normalize("NFD", path).casefold() for path in entries}) != len(entries):
            return {}

        candidates: dict[tuple[str, bool], tuple[str, int | None]] = {}
        for path, entry in entries.items():
            mode, digest = entry.get("mode", "100644"), entry.get("hash")
            if mode in ("100644", "100755") and isinstance(digest, str):
                candidates.setdefault((digest, mode == "100755"), (path, entry["size"]))

        groups: dict[str, list[tuple[tuple[str, bool], str, int | None]]] = {}
        for key, (path, size) in candidates.items():
            parent, _, filename = path.rpartition("/")
            groups.setdefault(parent, []).append((key, filename, size))

        batch_size = 128
        parents = {directory.rpartition("/")[0] for directory in _parent_dirs(entries)}
        leaves = {
            parent for parent, files in groups.items()
            if parent and parent not in parents and 32 <= len(files) <= batch_size
        }
        directory_mode = stat.S_IMODE(tmp.stat().st_mode)

        def seed_group(group: tuple[str, list[tuple[tuple[str, bool], str, int | None]]]) -> dict[tuple[str, bool], Path]:
            parent, files = group
            target = tmp / parent
            result = {}
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY
            try:
                source_fd = os.open(donor / parent, flags)
            except OSError:
                return result
            try:
                if parent in leaves:
                    if _clone_verified_leaf(source_fd, target, self.bases, files, directory_mode, xattrs, observed):
                        return {key: target / filename for key, filename, _ in files}
                    target.mkdir(exist_ok=True)
                target_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    for key, filename, size in files:
                        digest, executable = key
                        if clone_verified_file(
                            filename, filename, digest, size, 0o755 if executable else 0o644, xattrs,
                            source_dir=source_fd, target_dir=target_fd, observed=observed,
                        ):
                            result[key] = target / filename
                finally:
                    os.close(target_fd)
            finally:
                os.close(source_fd)
            return result

        for parent in groups:
            target = tmp / parent
            (target.parent if parent in leaves else target).mkdir(parents=True, exist_ok=True)
        chunks = [
            (parent, files[start : start + batch_size])
            for parent, files in groups.items()
            for start in range(0, len(files), batch_size)
        ]
        accepted = {}
        if len(chunks) == 1 or len(candidates) < 64:
            for chunk in chunks:
                accepted.update(seed_group(chunk))
            return accepted

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2 if observed is not None else 4) as pool:
            for start in range(0, len(chunks), 16):
                for result in pool.map(seed_group, chunks[start : start + 16]):
                    accepted.update(result)
        return accepted

    def _derive_base(self, tmp: Path, entries: dict[str, dict[str, Any]], method: str, skipped: list[str]) -> bool:
        """Build a base by cloning the most recently used one and applying the
        difference, so a target that moved by one merge costs that merge's files
        instead of the whole tree. Returns False when no donor base is usable."""
        if self.load_tree is None:
            return False
        try:
            candidates = sorted(
                (child for child in self.bases.iterdir() if child.is_dir() and not child.name.startswith(".")),
                key=lambda child: child.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return False
        for donor in candidates[:3]:
            try:
                donor_entries = self.load_tree(donor.name)
            except Exception:
                continue
            if not clone_dir(donor, tmp):
                continue
            try:
                self._apply_delta(tmp, donor_entries, entries, method, skipped)
                return True
            except OSError:
                remove_tree(tmp)
        return False

    def _remove_path(self, root: Path, path: str) -> None:
        target = root / path
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            remove_tree(target)
        parent = target.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def _apply_delta(self, root: Path, base: dict[str, dict[str, Any]], head: dict[str, dict[str, Any]], method: str | None, skipped: list[str]) -> None:
        for path, entry in base.items():
            if not _entry_same(entry, head.get(path)):
                self._remove_path(root, path)
        for path, entry in head.items():
            if _entry_same(entry, base.get(path)):
                continue
            target = root / path
            if target.is_dir() and not target.is_symlink():
                remove_tree(target)
            self._place(root, path, entry, method, skipped)

    def _attach(self, root: Path, attachment: Attachment, method: str | None, notes: list[dict[str, Any]]) -> bool:
        target = root / attachment.rel
        if target.exists() or target.is_symlink():
            notes.append({"code": "attachment_conflict", "path": attachment.rel, "message": "Snapshot already has files at this path; attachment skipped."})
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        source = Path(attachment.source)
        mode = attachment.mode
        if mode == "auto":
            # Tools write into dependency/build dirs (cargo target/, node_modules/.cache),
            # so a run needs a private, writable copy when the volume cannot clone.
            mode = "clone" if method is not None else "copy"
        elif mode == "clone-only":
            if method is None:
                notes.append({"code": "attachment_not_cloned", "path": attachment.rel, "message": "Volume cannot clone; shared directory not attached (use --env-link to symlink it)."})
                return False
            mode = "clone"
        if mode == "link":
            try:
                os.symlink(source, target, target_is_directory=True)
                return True
            except OSError as exc:
                # Windows without symlink privilege: fall back to a private copy.
                notes.append({"code": "attachment_link_failed", "path": attachment.rel, "message": f"Could not symlink the shared directory ({exc}); copied it instead."})
                mode = "copy"
        if mode == "clone" and method is not None:
            if attachment.prepared is not None:
                try:
                    os.rename(attachment.prepared, target)
                except OSError:
                    pass
                else:
                    return True
            if clone_dir(source, target):
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=4) as pool:
                    _force_writable(target, pool=pool)
                return True

            def clone_copy(src: str, dst: str) -> None:
                try:
                    clone_file(Path(src), Path(dst), method)
                    shutil.copystat(src, dst)
                except OSError:
                    shutil.copy2(src, dst)

            shutil.copytree(source, target, symlinks=True, copy_function=clone_copy)
            _force_writable(target)
            return True
        shutil.copytree(source, target, symlinks=True)
        _force_writable(target)
        return True

    # -- entry point -------------------------------------------------------

    def materialize(
        self,
        entries: dict[str, dict[str, Any]],
        dest: Path,
        *,
        base: tuple[str, dict[str, dict[str, Any]]] | None = None,
        attachments: Iterable[Attachment] = (),
        backend: str | None = None,
        donor: Path | None = None,
        capture_baseline: bool = True,
    ) -> Materialization:
        dest = Path(dest)
        if dest.is_symlink():
            raise MaterializeError("path_escaped_mount", "Materialized workspace path cannot be a symlink.", object=str(dest))
        dest = dest.resolve()
        self._check_symlinks(dest, entries)
        if dest.exists():
            remove_tree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        chosen, method, notes = self.choose_backend(dest.parent, backend)
        skipped: list[str] = []
        used_base = False
        if method is not None and base is not None and clone_dir_supported():
            base_dir = self.ensure_base(base[0], base[1], method, donor)
            if base_dir is not None and clone_dir(base_dir, dest):
                used_base = True
                self._apply_delta(dest, base[1], entries, method, skipped)
                skipped.extend(p for p in base[1] if base[1][p].get("mode") == "120000" and p in entries and not (dest / p).is_symlink() and p not in skipped)
        if not used_base:
            dest.mkdir(parents=True, exist_ok=True)
            for path, entry in entries.items():
                self._place(dest, path, entry, method, skipped)
        attached: list[str] = []
        for attachment in attachments:
            if self._attach(dest, attachment, method, notes):
                attached.append(attachment.rel)
        if skipped:
            notes.append({"code": "symlink_unsupported", "paths": sorted(set(skipped)), "message": "Symlinks could not be created here (Windows needs Developer Mode or elevation); these entries were not materialized."})
        mat = Materialization(
            path=dest,
            backend=chosen,
            degraded=chosen == "copy",
            skip_prefixes=attached,
            skipped=sorted(set(skipped)),
            used_base=used_base,
            clone_method=method,
            notes=notes,
        )
        if capture_baseline:
            mat.refresh_baseline()
        return mat
