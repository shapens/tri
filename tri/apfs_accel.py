"""Bindings for the optional APFS accelerator shipped with Tri."""

import ctypes
import os

from tri import _apfs_native


class SourceEntry(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("size", ctypes.c_uint64),
        ("mode", ctypes.c_uint32),
        ("digest", ctypes.c_ubyte * 32),
    ]


library = ctypes.CDLL(_apfs_native.__file__)
_verify = library.tri_verify_source_leaf
_verify.argtypes = [ctypes.c_int, ctypes.POINTER(SourceEntry), ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int64]
_verify.restype = ctypes.c_int
_observe = library.tri_observe_source_leaf
_observe.argtypes = _verify.argtypes
_observe.restype = ctypes.c_int


def verify_files(fd, files, xattrs, mtime):
    if any(size is None or not 0 <= size <= 65536 for _, _, size in files):
        return None
    entries = (SourceEntry * len(files))()
    for slot, ((digest, executable), filename, size) in zip(entries, files, strict=True):
        try:
            decoded = bytes.fromhex(digest)
        except ValueError:
            return False
        if len(decoded) != 32 or decoded.hex() != digest:
            return False
        slot.name = os.fsencode(filename)
        slot.size = size
        slot.mode = 0o755 if executable else 0o644
        slot.digest[:] = decoded
    return bool(_verify(fd, entries, len(entries), xattrs, len(xattrs), mtime))


def observe_files(fd, files, xattrs, mtime, observations):
    entries = (SourceEntry * len(files))()
    for slot, ((_, executable), filename, _) in zip(entries, files, strict=True):
        slot.name = os.fsencode(filename)
        slot.mode = 0o755 if executable else 0o644
    if not _observe(fd, entries, len(entries), xattrs, len(xattrs), mtime):
        return False
    for slot, ((digest, _), _, _) in zip(entries, files, strict=True):
        observations[digest] = slot.size, bytes(slot.digest).hex()
    return True


_leaf = library.tri_update_regular_leaf
_leaf.argtypes = (ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_int64), ctypes.POINTER(ctypes.c_size_t))
_leaf.restype = ctypes.c_int


def update_regular_leaf(directory, set_bits, keep_bits):
    total = ctypes.c_int64()
    count = ctypes.c_size_t()
    if _leaf(os.fsencode(directory), set_bits, keep_bits, ctypes.byref(total), ctypes.byref(count)):
        return total.value, count.value
    return None


_direct = library.tri_direct_compact
_direct.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_char_p), ctypes.c_size_t,
                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint8))
_direct.restype = ctypes.c_size_t


def compact(parent, scratch, filenames, index):
    encoded = (ctypes.c_char_p * len(filenames))(*(os.fsencode(name) for name in filenames))
    outcomes = (ctypes.c_uint8 * len(filenames))()
    changed = _direct(parent, scratch, encoded, index, len(filenames), outcomes)
    assert changed == sum(outcomes)
    return outcomes
