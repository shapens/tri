"""Read a pinned Git tree in one fast-export process, with a tree-ID check."""

from __future__ import annotations

import hashlib
import io
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO


GitRecords = tuple[list[tuple[str, str, str]], dict[str, bytes]]


def tree_matches(records: list[tuple[bytes, bytes, str]], expected: str) -> bool:
    algorithm = "sha256" if len(expected) == 64 else "sha1"
    root: dict = {}
    for path, mode, oid in records:
        parts = path.split(b"/")
        if any(part in (b"", b".", b"..") for part in parts):
            return False
        leaf = root
        for part in parts[:-1]:
            leaf = leaf.setdefault(part, {})
            if not isinstance(leaf, dict):
                return False
        if parts[-1] in leaf:
            return False
        leaf[parts[-1]] = mode, bytes.fromhex(oid)

    def digest(tree: dict) -> bytes:
        entries = []
        for name in sorted(tree, key=lambda key: key + (b"/" if isinstance(tree[key], dict) else b"")):
            child = tree[name]
            mode, oid = (b"40000", digest(child)) if isinstance(child, dict) else child
            entries.append(mode + b" " + name + b"\0" + oid)
        data = b"".join(entries)
        return hashlib.new(algorithm, b"tree " + str(len(data)).encode() + b"\0" + data).digest()

    return digest(root).hex() == expected


def read_data(stream: BinaryIO, header: bytes) -> bytes:
    prefix, _, count = header.partition(b" ")
    if prefix != b"data":
        raise ValueError("missing fast-export data header")
    length = int(count)
    if length < 0:
        raise ValueError("invalid fast-export data length")
    chunk_limit = 8 * 1024 * 1024
    if length <= chunk_limit:
        data = stream.read(length)
        if len(data) != length:
            raise ValueError("truncated fast-export data")
        return data
    parts = []
    remaining = length
    while remaining:
        count = min(remaining, chunk_limit)
        data = stream.read(count)
        if len(data) != count:
            raise ValueError("truncated fast-export data")
        parts.append(data)
        remaining -= count
    return b"".join(parts)


def parse_export(data: bytes, commit: str, tree: str) -> GitRecords | None:
    return parse_export_stream(io.BytesIO(data), commit, tree)


def parse_export_stream(
    stream: BinaryIO, commit: str, tree: str, visit_blob: Callable[[str, bytes], None] | None = None,
) -> GitRecords | None:
    algorithm = "sha256" if len(tree) == 64 else "sha1"
    marks: dict[bytes, str] = {}
    blobs: dict[str, bytes] = {}
    records = []
    found_commit = found_tree = False
    for line in stream:
        header = line.rstrip(b"\n")
        if not header or header.startswith(b"reset ") or header == b"done":
            continue
        if header == b"blob" and not found_commit:
            mark = stream.readline().strip().removeprefix(b"mark ")
            oid = stream.readline().strip().removeprefix(b"original-oid ").decode("ascii")
            if not mark.startswith(b":") or mark in marks or len(bytes.fromhex(oid)) * 2 != len(tree):
                return None
            payload = read_data(stream, stream.readline())
            digest = hashlib.new(algorithm, b"blob " + str(len(payload)).encode() + b"\0")
            digest.update(payload)
            if digest.hexdigest() != oid:
                return None
            marks[mark] = oid
            blobs[oid] = payload
            if visit_blob is not None:
                visit_blob(oid, payload)
        elif header.startswith(b"commit ") and not found_commit:
            found_commit = True
            if not stream.readline().startswith(b"mark :"):
                return None
            if stream.readline().strip() != b"original-oid " + commit.encode("ascii"):
                return None
            for metadata in stream:
                if metadata.startswith(b"data "):
                    read_data(stream, metadata)
                    break
                if not metadata.startswith((b"author ", b"committer ", b"encoding ")):
                    return None
        elif header == b"deleteall" and found_commit and not found_tree:
            found_tree = True
        elif header.startswith(b"M ") and found_tree:
            _, mode, mark, path = header.split(b" ", 3)
            if path.startswith(b'"'):
                if not path.endswith(b'"') or b"\\" in path:
                    return None  # ls-tree -z handles Git's escaped path edge cases
                path = path[1:-1]
            if mode == b"160000":
                oid = mark.decode("ascii")
            elif mode in (b"100644", b"100755", b"120000"):
                oid = marks[mark]
            else:
                return None
            records.append((path, mode, oid))
        else:
            return None
    if not found_tree or not tree_matches(records, tree):
        return None
    selected = [(path.decode("utf-8"), mode.decode("ascii"), oid) for path, mode, oid in records if mode != b"160000"]
    return selected, {oid: blobs[oid] for _, _, oid in selected}


def read_git_tree(
    repo: Path, commit: str, tree: str, *, visit_blob: Callable[[str, bytes], None] | None = None,
) -> GitRecords | None:
    command = ["git", "-C", str(repo), "fast-export", "--full-tree", "--show-original-ids", "--max-count=1", commit]
    if visit_blob is None:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode:
            return None
        try:
            return parse_export(result.stdout, commit, tree)
        except (ValueError, KeyError, RecursionError):
            return None

    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        assert process.stdout is not None
        try:
            records = parse_export_stream(process.stdout, commit, tree, visit_blob)
        except (ValueError, KeyError, RecursionError):
            records = None
        if records is None:
            process.kill()
            return None
        return records if process.wait() == 0 else None
