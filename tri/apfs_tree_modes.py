"""Read modes and logical sizes together for ordinary macOS directory entries."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import os
import stat
import struct


ATTR_CMN_NAME = 0x00000001
ATTR_CMN_OBJTYPE = 0x00000008
ATTR_CMN_ACCESSMASK = 0x00020000
ATTR_CMN_RETURNED_ATTRS = 0x80000000
ATTR_FILE_DATALENGTH = 0x00000200
FSOPT_PACK_INVAL_ATTRS = 0x00000008
VREG = 1

_COMMON = ATTR_CMN_NAME | ATTR_CMN_OBJTYPE | ATTR_CMN_ACCESSMASK | ATTR_CMN_RETURNED_ATTRS
_REQUEST = struct.pack("=HHIIIII", 5, 0, _COMMON, 0, 0, ATTR_FILE_DATALENGTH, 0)
_RECORD = struct.Struct("=6IiIII")
_SIZE = struct.Struct("=q")
_READ = ctypes.CDLL(None, use_errno=True).getattrlistbulk
_READ.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint64)
_READ.restype = ctypes.c_int


def _read_regular_files(fd: int, remaining: set[bytes]) -> list[tuple[bytes, int, int]] | None:
    scratch = ctypes.create_string_buffer(32 * 1024)
    data = memoryview(scratch).cast("B")
    matched = []
    seen = 0
    while remaining:
        count = _READ(fd, _REQUEST, scratch, len(scratch), FSOPT_PACK_INVAL_ATTRS)
        if count <= 0:
            return None
        offset = 0
        for _ in range(count):
            capacity = len(data) - offset
            if capacity < _RECORD.size:
                return None
            length, common, _, _, files, _, name_offset, name_length, kind, mode = _RECORD.unpack_from(data, offset)
            if not _RECORD.size <= length <= capacity or common & _COMMON != _COMMON:
                return None
            # The name's offset is relative to its attrreference, after the length and attribute bitmap.
            start = 24 + name_offset
            if start < _RECORD.size or not 0 < name_length <= length - start:
                return None
            end = offset + start + name_length
            if data[end - 1] != 0:
                return None
            name = bytes(data[offset + start:end - 1])
            if name in remaining:
                if kind != VREG or not files & ATTR_FILE_DATALENGTH or start < _RECORD.size + _SIZE.size:
                    return None
                size, = _SIZE.unpack_from(data, offset + _RECORD.size)
                if size < 0:
                    return None
                matched.append((name, stat.S_IMODE(mode), size))
                remaining.remove(name)
            offset += length
        seen += count
        if seen > 256 and remaining:
            return None
    return matched


def update_file_modes(directory: str, filenames: list[str], file_mode: Callable[[int], int]) -> int | None:
    """Apply regular-file modes and return their logical size, or request the portable walk."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
    except OSError:
        return None
    try:
        files = _read_regular_files(fd, {os.fsencode(name) for name in filenames})
        if files is None:
            return None
        total = 0
        for name, mode, size in files:
            desired = file_mode(mode)
            if desired != mode:
                os.chmod(name, desired, dir_fd=fd, follow_symlinks=False)
            total += size
        return total
    except (OSError, ValueError, NotImplementedError):
        return None
    finally:
        os.close(fd)
