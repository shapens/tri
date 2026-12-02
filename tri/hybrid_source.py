"""Bound optional staging work for a disposable independently checked checkout."""
from __future__ import annotations

import base64
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import ctypes
import os
from pathlib import PurePosixPath
from threading import Lock
import unicodedata

from tri.apfs_accel import library
from tri.materialize import FIXED_MTIME, clone_dir, clone_file, probe_clone


class PackedSource(ctypes.Structure):
    _fields_ = [('name', ctypes.c_char_p), ('plain', ctypes.c_char_p), ('packed', ctypes.c_char_p),
                ('size', ctypes.c_size_t), ('packed_size', ctypes.c_size_t), ('mode', ctypes.c_uint32)]


write_packed = library.tri_write_packed_source
write_packed.argtypes = (ctypes.c_int, ctypes.POINTER(PackedSource), ctypes.c_size_t, ctypes.c_int64,
                         ctypes.POINTER(ctypes.c_uint8))
write_packed.restype = ctypes.c_size_t


class HybridImportStage:
    """Place every entry from pinned Git stream bytes in a private template."""
    def __init__(self, stack, staging, entries, installer_path=None):
        self.entries = entries
        self.root = staging
        self.futures = []
        self.failed = False
        self.members = {}
        self.groups = {}
        directories = defaultdict(list)
        for path, row in entries.items():
            parent, _, name = path.rpartition('/')
            directories[parent].append((path, name, row))
        for parent, rows in directories.items():
            for start in range(0, len(rows), 64):
                section = rows[start:start + 64]
                group = (parent, start)
                self.groups[group] = (len(section), [])
                for path, name, row in section:
                    self.members[row['hash']] = group, path, name, row['mode']
        self.root.mkdir()
        self.installer = installer_path
        self.installer_tasks = {}
        if installer_path is not None:
            installer_path.mkdir()
            self.installer_gate = Lock()
            self.installer_workers = stack.enter_context(ThreadPoolExecutor(max_workers=2))
            self.parent_groups = {parent: 0 for parent in directories}
            for parent, _ in self.groups:
                self.parent_groups[parent] += 1
            self.names_by_parent = {parent: tuple(name for _, name, _ in rows)
                                    for parent, rows in directories.items()}
            self.ancestors = {str(ancestor) for parent in directories if parent
                              for ancestor in PurePosixPath(parent).parents}
        self.writer = stack.enter_context(ThreadPoolExecutor(max_workers=4))

    @classmethod
    def start(cls, stack, materializer, repo, staging, entries):
        if not entries or probe_clone(staging.parent) != 'clonefile':
            return None
        if len({unicodedata.normalize('NFD', name).casefold() for name in entries}) != len(entries):
            return None
        return cls(stack, staging, entries)

    def add_blob(self, oid, data, packed, prefix):
        if self.failed or oid not in self.members:
            return
        group, path, name, mode = self.members[oid]
        digest, inline = packed
        if len(data) < 2048:
            encoded = b''
        elif inline is not None and len(data) <= 65536:
            encoded = base64.b64decode(inline)
            if not encoded.startswith(prefix):
                self.failed = True
                return
            encoded = encoded[len(prefix):]
        else:
            self.failed = True
            return
        expected, complete = self.groups[group]
        complete.append((path, name, mode, digest, data, encoded))
        if len(complete) == expected:
            try:
                task = self.writer.submit(self.place_leaf, group[0], complete)
            except RuntimeError:
                self.failed = True
            else:
                self.futures.append(task)

    @staticmethod
    def place_small(directory, name, mode, data):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        handle = os.open(name, flags, 0o600, dir_fd=directory)
        with os.fdopen(handle, 'wb') as file:
            file.write(data)
            file.flush()
            os.fchmod(handle, 0o755 if mode == '100755' else 0o644)
            timestamp = FIXED_MTIME * 1000000000
            os.utime(handle, ns=(timestamp, timestamp))

    def place_leaf(self, parent, items):
        folder = self.root / parent
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
        try:
            packed = []
            for _, name, mode, _, data, encoded in items:
                if encoded:
                    packed.append(PackedSource(os.fsencode(name), data, encoded, len(data), len(encoded),
                                               0o755 if mode == '100755' else 0o644))
                else:
                    self.place_small(fd, name, mode, data)
            records = (PackedSource * len(packed))(*packed)
            outcomes = (ctypes.c_uint8 * len(records))()
            if write_packed(fd, records, len(records), FIXED_MTIME, outcomes) != len(records):
                return None
            observed = {path: (mode, len(data), digest) for path, _, mode, digest, data, _ in items}
        finally:
            os.close(fd)
        if self.installer is not None:
            with self.installer_gate:
                self.parent_groups[parent] -= 1
                if self.parent_groups[parent] == 0:
                    self.installer_tasks[parent] = self.installer_workers.submit(self.clone_installer_leaf, parent)
        return observed

    def clone_installer_leaf(self, parent):
        source = self.root / parent
        target = self.installer / parent
        try:
            if parent and parent not in self.ancestors:
                target.parent.mkdir(parents=True, exist_ok=True)
                return clone_dir(source, target)
            target.mkdir(parents=True, exist_ok=True)
            for name in self.names_by_parent[parent]:
                clone_file(source / name, target / name, "clonefile")
            return True
        except OSError:
            return False

    def installer_complete(self):
        return len(self.installer_tasks) == len(self.parent_groups) and all(
            task.result() for task in self.installer_tasks.values()
        )

    def result(self):
        if self.failed or len(self.futures) != len(self.groups):
            return None
        try:
            captured = {}
            for task in self.futures:
                placed = task.result()
                if placed is None:
                    return None
                captured.update(placed)
            return captured if len(captured) == len(self.entries) else None
        except (OSError, RuntimeError, ValueError, KeyError):
            return None

class ConcurrentImportStage:
    """Move the bounded, disposable manifest lookup off Git's critical path."""

    def __init__(self, stack, staging, manifest, installer_path):
        self.stack = stack
        self.staging = staging
        self.manifest = manifest
        self.installer_path = installer_path
        self.installer_ready = False
        self.stage = None
        self.failed = False
        self.queued = []
        self.queued_bytes = 0

    def start_if_ready(self):
        if self.failed or self.stage is not None or not self.manifest.done():
            return
        try:
            entries = self.manifest.result()
            if entries and len({unicodedata.normalize('NFD', name).casefold() for name in entries}) == len(entries):
                self.stage = HybridImportStage(self.stack, self.staging, entries, self.installer_path)
        except (OSError, RuntimeError, ValueError):
            pass
        if self.stage is None:
            self.abort()
            return
        for blob in self.queued:
            self.stage.add_blob(*blob)
        self.queued.clear()

    def abort(self):
        self.queued.clear()
        self.failed = True

    def add_blob(self, oid, data, packed, prefix):
        self.start_if_ready()
        if self.failed:
            return
        if self.stage is not None:
            self.stage.add_blob(oid, data, packed, prefix)
            return
        self.queued_bytes += len(data)
        if self.queued_bytes > 4 * 1024 * 1024 or len(self.queued) >= 1024:
            self.abort()
            return
        self.queued.append((oid, data, packed, prefix))

    def result(self):
        self.start_if_ready()
        if self.stage is None or self.failed:
            return None
        observed = self.stage.result()
        if observed is not None and self.installer_path is not None:
            # Every source writer is done. Only the tail of the second tree
            # can still be running. Publish it only alongside observed data.
            self.installer_ready = self.stage.installer_complete()
        return observed
