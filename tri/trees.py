"""Directory-level, content-addressed tree nodes.

A snapshot's tree is stored as one node per directory, ``{"d": {name: tree_id},
"f": {name: entry}}``. Unchanged directories hash to the same node, so an edit
writes only the nodes on the path from the changed file to the root, instead
of re-recording every path in the repository.
"""

from __future__ import annotations

import base64
import hashlib
import json
import zlib
from typing import Any, Callable

HIER_PREFIX = "TRIH1:"
HIER_COMPRESSED_PREFIX = "TRIH1Z:"


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def is_hierarchical(stored: str) -> bool:
    return stored.startswith(HIER_PREFIX) or stored.startswith(HIER_COMPRESSED_PREFIX)


def encode_node(node: dict[str, Any]) -> tuple[str, str]:
    """Return ``(digest, stored_text)`` for a node payload."""
    raw = _dumps(node)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    compressed = base64.b64encode(zlib.compress(raw.encode())).decode()
    if len(compressed) + len(HIER_COMPRESSED_PREFIX) < len(raw) + len(HIER_PREFIX):
        return digest, HIER_COMPRESSED_PREFIX + compressed
    return digest, HIER_PREFIX + raw


def decode_node(stored: str) -> dict[str, Any]:
    if stored.startswith(HIER_COMPRESSED_PREFIX):
        return json.loads(zlib.decompress(base64.b64decode(stored[len(HIER_COMPRESSED_PREFIX) :])).decode())
    return json.loads(stored[len(HIER_PREFIX) :])


def path_collision(entries: dict[str, dict[str, Any]]) -> str | None:
    """Return a file path that is also an ancestor of another entry."""
    for path in entries:
        parent, _, _ = path.rpartition("/")
        while parent:
            if parent in entries:
                return parent
            parent, _, _ = parent.rpartition("/")
    return None


def build_tree_nodes(entries: dict[str, dict[str, Any]]) -> tuple[str, str, list[tuple[str, str, str]]]:
    """Return ``(root_id, root_digest, nodes)`` with nodes as ``(tree_id, digest, stored)``
    in bottom-up order, for callers that write them in bulk.

    Entry ``hash`` fields are dropped because the blob row supplies them.
    """
    nodes: list[tuple[str, str, str]] = []
    root: dict[str, Any] = {"d": {}, "f": {}}
    for path, entry in entries.items():
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            node = node["d"].setdefault(part, {"d": {}, "f": {}})
        compact = dict(entry)
        compact.pop("hash", None)
        node["f"][parts[-1]] = compact

    def emit(node: dict[str, Any]) -> tuple[str, str]:
        payload = {"d": {name: emit(child)[0] for name, child in node["d"].items()}, "f": node["f"]}
        digest, stored = encode_node(payload)
        tree_id = f"tree_{digest[:16]}"
        nodes.append((tree_id, digest, stored))
        return tree_id, digest

    root_id, digest = emit(root)
    return root_id, digest, nodes


class PathCollision(ValueError):
    """A path would be both a file and a directory."""


def update_tree(
    root_id: str, changes: dict[str, dict[str, Any] | None], load_node: Callable[[str], dict[str, Any]],
) -> tuple[str, str, list[tuple[str, str, str]]]:
    """Apply ``changes`` (``None`` deletes a path) to a stored tree.

    Returns what ``build_tree_nodes`` returns for the resulting files, but loads
    and emits only the directories on the changed paths. Collisions are checked
    in those directories; the rest of the tree is taken as stored.
    """
    nodes: list[tuple[str, str, str]] = []

    def apply(node_id: str | None, changes: dict[str, dict[str, Any] | None], *, is_root: bool = False) -> tuple[str, str] | None:
        node = load_node(node_id) if node_id is not None else {}
        dirs, files = dict(node.get("d", {})), dict(node.get("f", {}))
        nested: dict[str, dict[str, dict[str, Any] | None]] = {}
        for path, entry in changes.items():
            name, separator, rest = path.partition("/")
            if separator:
                nested.setdefault(name, {})[rest] = entry
            elif entry is None:
                files.pop(name, None)
            else:
                files[name] = {key: value for key, value in entry.items() if key != "hash"}
        for name, below in nested.items():
            child = apply(dirs.get(name), below)
            if child is None:
                dirs.pop(name, None)
            else:
                dirs[name] = child[0]
        if dirs.keys() & files.keys():
            raise PathCollision
        if not dirs and not files and not is_root:
            return None
        digest, stored = encode_node({"d": dirs, "f": files})
        tree_id = f"tree_{digest[:16]}"
        nodes.append((tree_id, digest, stored))
        return tree_id, digest

    root = apply(root_id, changes, is_root=True)
    assert root is not None
    return *root, nodes


def find_entry(tree_id: str, path: str, load_node: Callable[[str], dict[str, Any]]) -> dict[str, Any] | None:
    """Find a file by its exact path, visiting only its ancestor directories."""
    parts = path.split("/")
    node = load_node(tree_id)
    for part in parts[:-1]:
        child_id = node.get("d", {}).get(part)
        if child_id is None:
            return None
        node = load_node(child_id)
    return node.get("f", {}).get(parts[-1])


def flatten(tree_id: str, load_node: Callable[[str], dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Return ``(entries, node_ids)`` for a hierarchical tree."""
    entries: dict[str, dict[str, Any]] = {}
    nodes: set[str] = set()

    def walk(node_id: str, prefix: str) -> None:
        nodes.add(node_id)
        node = load_node(node_id)
        for name, entry in node.get("f", {}).items():
            entries[prefix + name] = dict(entry)
        for name, child in node.get("d", {}).items():
            walk(child, prefix + name + "/")

    walk(tree_id, "")
    return dict(sorted(entries.items())), nodes
