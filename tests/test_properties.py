"""Generated checks against Tri's storage, CLI and historical failure cases."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

try:
    from hypothesis import assume, example, given, settings, strategies as st
except ModuleNotFoundError as exc:
    if exc.name != "hypothesis":
        raise
    raise unittest.SkipTest("install tri-vcs[verification] for generated tests") from None

from tri import cli, overlay, remote, sandbox, trees
from tri.locking import FileLock
from tri.materialize import Attachment, CheckoutCache, Materializer, remove_tree
from tri.objectstore import S3ObjectStore
from tri.textmerge import merge_three_way

segment = st.text(alphabet="abcdef0123456789", min_size=1, max_size=8)
paths = st.lists(segment, min_size=1, max_size=6).map("/".join)
# Few names, so that generated trees and changes often overlap.
crowded_paths = st.lists(st.sampled_from("abc"), min_size=1, max_size=4).map("/".join)
contents = st.binary(max_size=48)
file_map = st.dictionaries(paths, contents, max_size=20)

quick = settings(max_examples=24, deadline=None)


@contextmanager
def project():
    with tempfile.TemporaryDirectory(prefix="tri-property-") as tmp:
        root = Path(tmp)
        env = {
            "TRI_HOME": str(root / "home"),
            "TRI_AUTO_REAP": "0",
            "TRI_SQLITE_PACK": "0",
            "TRI_DEFER_CLEANUP": "0",
        }
        with mock.patch.dict(os.environ, env):
            os.environ.pop("TRI_ACTOR", None)
            os.environ.pop("TRI_RESPONSE", None)
            repo = root / "repo"
            repo.mkdir()
            (repo / "README.md").write_bytes(b"baseline\n")
            with closing(cli.Store()) as store:
                command(store, "import", str(repo), "--name", "app", "--target", "main")
                yield root, store


def command(store, *args, error=None, actor="actor_local"):
    output, status = cli.execute_argv(list(args), store=store, actor=actor)
    if error is not None:
        if status == 0 or output["diagnostics"][0]["code"] != error:
            raise AssertionError(output)
        return output
    if status != 0 or not output["ok"]:
        raise AssertionError(output)
    return output["data"]


def tree_entry(data):
    digest = hashlib.sha256(data).hexdigest()
    return {"blob": f"blob_{digest[:16]}", "hash": digest, "size": len(data), "mode": "100644"}


def batch_args(workspace, records):
    return ("files", "write-batch", workspace, "--entries-json", json.dumps(records))


class TreeProperties(unittest.TestCase):
    @given(entries=file_map, queries=st.lists(paths, max_size=20))
    @example(entries={"a": b"parent file", "a/a": b"child file", "b/a": b"child file"}, queries=["a", "a/a", "b/a", "c/a"])
    def test_point_lookup_roundtrip_and_canonical_identity(self, entries, queries):
        flat = {path: tree_entry(data) for path, data in entries.items()}
        root_id, digest, emitted = trees.build_tree_nodes(flat)
        reverse_root, reverse_digest, _ = trees.build_tree_nodes(dict(reversed(list(flat.items()))))
        self.assertEqual((root_id, digest), (reverse_root, reverse_digest))

        nodes = {node_id: trees.decode_node(payload) for node_id, _, payload in emitted}
        expected = {path: {key: value for key, value in entry.items() if key != "hash"} for path, entry in flat.items()}
        flattened, visited = trees.flatten(root_id, nodes.__getitem__)
        self.assertEqual(flattened, expected)
        self.assertEqual(visited, set(nodes))
        for path in [*queries, *entries]:
            load = mock.Mock(wraps=nodes.__getitem__)
            self.assertEqual(trees.find_entry(root_id, path, load), expected.get(path))
            self.assertLessEqual(load.call_count, path.count("/") + 1)

    @settings(max_examples=300, deadline=None)
    @given(
        entries=st.dictionaries(crowded_paths, contents, max_size=12),
        changes=st.dictionaries(crowded_paths, st.none() | contents, max_size=6),
    )
    @example(entries={"a/b": b"1"}, changes={"a/b": None, "a": b"1"})
    @example(entries={"a": b"1"}, changes={"a": None, "a/b": b"1"})
    @example(entries={"a/b/c": b"1"}, changes={"a/b/c": None})
    @example(entries={"a/b": b"1"}, changes={"a": b"2"})
    def test_incremental_update_matches_a_full_rebuild(self, entries, changes):
        flat = {path: tree_entry(data) for path, data in entries.items()}
        assume(trees.path_collision(flat) is None)
        root_id, _, emitted = trees.build_tree_nodes(flat)
        stored = {node_id: payload for node_id, _, payload in emitted}
        expected = dict(flat)
        for path, data in changes.items():
            if data is None:
                expected.pop(path, None)
            else:
                expected[path] = tree_entry(data)
        load = mock.Mock(side_effect=lambda node_id: trees.decode_node(stored[node_id]))
        update = {path: None if data is None else tree_entry(data) for path, data in changes.items()}
        if trees.path_collision(expected) is not None:
            with self.assertRaises(trees.PathCollision):
                trees.update_tree(root_id, update, load)
            return
        new_id, digest, nodes = trees.update_tree(root_id, update, load)
        self.assertEqual((new_id, digest), trees.build_tree_nodes(expected)[:2])
        parents = {""} | {path[:index] for path in changes for index, char in enumerate(path) if char == "/"}
        self.assertLessEqual(max(load.call_count, len(nodes)), len(parents))
        stored.update((node_id, payload) for node_id, _, payload in nodes)
        flattened, _ = trees.flatten(new_id, lambda node_id: trees.decode_node(stored[node_id]))
        self.assertEqual(flattened, {path: {key: value for key, value in entry.items() if key != "hash"} for path, entry in sorted(expected.items())})

    @quick
    @given(depth=st.integers(min_value=1, max_value=7), siblings=st.integers(min_value=2, max_value=12), raw=contents)
    def test_fetch_reads_shared_ancestors_once(self, depth, siblings, raw):
        directory = "/".join(f"dir{i}" for i in range(depth))
        selected = [f"{directory}/file{i}" for i in range(siblings)]
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
            records = {path: {"base64": base64.b64encode(raw).decode()} for path in selected}
            records.update({f"other{i}/unrelated": str(i) for i in range(siblings)})
            command(store, *batch_args(ws, records))
            args = [flag for path in selected for flag in ("--path", path)]
            with mock.patch.object(store, "_tree_row_text", wraps=store._tree_row_text) as read_node:
                data = command(store, "files", "fetch", ws, *args, "--hashes-only")
            self.assertEqual([entry["path"] for entry in data["files"]], selected)
            self.assertEqual({entry["hash"] for entry in data["files"]}, {hashlib.sha256(raw).hexdigest()})
            self.assertEqual(read_node.call_count, depth + 1)
            self.assertEqual(len({call.args[0] for call in read_node.call_args_list}), depth + 1)

    @quick
    @given(compressed=st.booleans(), raw=contents)
    def test_point_reads_accept_legacy_flat_trees(self, compressed, raw):
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")
            path = "legacy/path.txt"
            entry = tree_entry(raw)
            payload = json.dumps({path: {key: value for key, value in entry.items() if key != "hash"}}).encode()
            stored = "TRIJ1:" + base64.b64encode(zlib.compress(payload)).decode() if compressed else payload.decode()
            digest = hashlib.sha256(payload).hexdigest()
            with store.conn:
                store.put_blob(raw)
                store.conn.execute("INSERT INTO trees (id, hash, entries_json, created_at) VALUES (?, ?, ?, ?)", (f"tree_{digest[:16]}", digest, stored, cli.utcnow()))
                store.conn.execute("UPDATE snapshots SET root_tree_id = ? WHERE id = ?", (f"tree_{digest[:16]}", ws["head_snapshot"]))
            data = command(store, "files", "fetch", ws["id"], "--path", path, "--path", "legacy/missing")
            self.assertEqual(data["missing"], ["legacy/missing"])
            self.assertEqual(base64.b64decode(data["files"][0]["content"]), raw)
            self.assertEqual(command(store, "files", "stat", ws["id"], path)["hash"], entry["hash"])

    @quick
    @given(raw=st.one_of(contents, st.binary(max_size=8).map(zlib.compress), st.binary(max_size=1)))
    @example(raw=b"")
    def test_blob_marker_never_changes_raw_bytes(self, raw):
        payload = b"TRIZ1\0" + raw
        with project() as (root, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
            command(store, "files", "write", ws, "blob.bin", "--base64", base64.b64encode(payload).decode())
            store._blob_cache.clear()
            loaded = command(store, "files", "read", ws, "blob.bin")
            data = base64.b64decode(loaded["text"]) if loaded["encoding"] == "base64" else loaded["text"].encode()
            self.assertEqual(data, payload)
            backup = root / "backup"
            command(store, "backup", "create", str(backup))
            self.assertTrue(command(store, "backup", "verify", str(backup), "--deep")["ok"])
            digest = hashlib.sha256(payload).hexdigest()
            (backup / "objects" / "blobs" / digest[:2] / digest).write_bytes(b"TRIZ1\0broken")
            result = command(store, "backup", "verify", str(backup), "--deep", error="backup_incomplete")
            self.assertEqual(result["data"]["problems"], [{"kind": "corrupt_blob", "blob": loaded["blob"]}])


class WorkspaceProperties(unittest.TestCase):
    @quick
    @given(
        actions=st.lists(st.tuples(st.sampled_from(("a", "src/a", "src//a", "src/./a", "src\\b")), contents, st.sampled_from(("100644", "100755", "120000"))), min_size=1, max_size=8),
        order=st.lists(st.sampled_from(("a", "src/a", "src/b", "missing")), min_size=1, max_size=12),
        window=st.tuples(st.integers(-3, 52), st.integers(-3, 55)),
        budget=st.integers(1, 80),
    )
    def test_atomic_batch_and_sparse_reads_follow_a_flat_file_model(self, actions, order, window, budget):
        aliases = {"src//a": "src/a", "src/./a": "src/a", "src\\b": "src/b"}
        expected = {aliases.get(path, path): (raw, mode) for path, raw, mode in actions}
        records = [{"path": path, "base64": base64.b64encode(raw).decode(), "mode": mode} for path, raw, mode in actions]
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")
            first = ws["head_snapshot"]
            result = command(store, *batch_args(ws["id"], records), "--expect-head", first)
            self.assertEqual(result["paths"], sorted(expected))
            command(store, *batch_args(ws["id"], {"stale.txt": "never"}), "--expect-head", first, error="stale_workspace_head")
            ops = command(store, "operations", "list", ws["id"])["operations"]
            self.assertEqual([op["id"] for op in ops], [result["operation"]])
            self.assertEqual(command(store, "workspace", "inspect", ws["id"])["head_snapshot"], result["snapshot"])
            command(store, "files", "stat", first, result["paths"][0], error="path_not_found")

            args = [flag for path in order for flag in ("--path", path)]
            store._blob_cache.clear()
            fetched = command(store, "files", "fetch", ws["id"], *args, "--max-bytes", str(budget))
            missing, deferred, files = [], [], []
            used = 0
            for path in order:
                if path not in expected:
                    missing.append(path)
                    continue
                value, mode = expected[path]
                if files and used + len(value) > budget:
                    deferred.append(path)
                    continue
                used += len(value)
                files.append({"path": path, "hash": hashlib.sha256(value).hexdigest(), "mode": mode, "size": len(value), "encoding": "base64", "content": base64.b64encode(value).decode()})
            self.assertEqual(fetched["files"], files)
            self.assertEqual((fetched["missing"], fetched["deferred"], fetched["bytes"]), (missing, deferred, used))

            path = result["paths"][0]
            raw, mode = expected[path]
            offset, limit = window
            data = command(store, "files", "read", ws["id"], path, "--offset", str(offset), "--limit", str(limit))
            chunk = raw[max(0, offset):max(0, offset) + max(0, limit)]
            self.assertEqual(base64.b64decode(data["text"]) if data["encoding"] == "base64" else data["text"].encode(), chunk)
            self.assertEqual(data["eof"], max(0, offset) + len(chunk) >= len(raw))
            stat = command(store, "files", "stat", ws["id"], path)
            self.assertEqual((stat["hash"], stat["size"], stat["mode"]), (hashlib.sha256(raw).hexdigest(), len(raw), mode))

    @quick
    @given(name=segment, child=segment, parent_first=st.booleans())
    def test_path_collision_refuses_atomic_write_and_legacy_snapshot_can_be_repaired(self, name, child, parent_first):
        parent, nested = f"src/{name}", f"src/{name}/{child}"
        ordered = [parent, nested] if parent_first else [nested, parent]
        with project() as (root, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")
            records = [{"path": path, "text": "content"} for path in ordered]
            command(store, *batch_args(ws["id"], records), error="invalid_path")
            self.assertEqual(command(store, "workspace", "inspect", ws["id"])["head_snapshot"], ws["head_snapshot"])
            self.assertEqual(command(store, "operations", "list", ws["id"])["operations"], [])

            # Simulate a tree stored by an older release, bypassing the new write guard.
            tree_id, _, nodes = trees.build_tree_nodes({path: tree_entry(b"content") for path in ordered})
            with store.conn:
                store.put_blob(b"content")
                store._store_tree_rows(nodes)
                store.conn.execute("UPDATE snapshots SET root_tree_id = ? WHERE id = ?", (tree_id, ws["head_snapshot"]))
            for path in ordered:
                self.assertEqual(command(store, "files", "read", ws["id"], path)["text"], "content")
            command(store, "files", "ls", ws["id"], "src", error="invalid_path")
            mount = root / "checkout"
            command(store, "workspace", "mount", ws["id"], str(mount), error="invalid_path")
            self.assertFalse(mount.exists())
            client = mock.Mock()
            client.command.return_value = {"ok": True, "data": command(store, "files", "list", ws["id"])}
            refused = remote.remote_mount(client, [], ws["id"], mount, [])
            self.assertEqual(refused["diagnostics"][0]["code"], "invalid_path")
            client.command.assert_called_once_with(["files", "list", ws["id"]])
            self.assertFalse(mount.exists())
            command(store, "files", "delete", ws["id"], parent)
            self.assertEqual(command(store, "files", "read", ws["id"], nested)["text"], "content")

    @settings(max_examples=8, deadline=None)
    @given(name=segment, parent_first=st.booleans())
    def test_merge_rejects_a_collision_between_two_valid_snapshots(self, name, parent_first):
        parent = f"src/{name}"
        paths = [parent, f"{parent}/child"] if parent_first else [f"{parent}/child", parent]
        with project() as (_, store):
            check = shlex.join([sys.executable, "-c", "pass"])
            command(store, "checks", "set-create", "app", "unit", "--required-check", check)
            command(store, "merge-rules", "add", "app", "src", "--path", "src/**", "--verify-after", "unit")
            changes = []
            for path in paths:
                ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
                command(store, "files", "write", ws, path, "--text", "content")
                changes.append(command(store, "changeset", "create", ws, "--title", path)["id"])
            command(store, "changeset", "merge", changes[0], "--target", "main")
            [before] = command(store, "targets", "list", "app")["targets"]
            command(store, "changeset", "merge", changes[1], "--target", "main", error="invalid_path")
            [after] = command(store, "targets", "list", "app")["targets"]
            self.assertEqual(after["snapshot"], before["snapshot"])

    @quick
    @given(
        # Directory components cannot contain a dot, so every file path is a leaf.
        files=st.dictionaries(paths.map(lambda path: f"{path}.txt"), contents, min_size=1, max_size=5),
        fail_at=st.sampled_from(("policy.evaluated", "workspace.write_file_batch")),
    )
    def test_staged_snapshot_operations_and_events_roll_back_together(self, files, fail_at):
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")

            def counts():
                return tuple(store.row(f"SELECT COUNT(*) AS n FROM {name}", ())["n"] for name in ("snapshots", "operations", "events"))

            before = counts()
            create_event = store.create_event

            def inject_failure(**values):
                if values["kind"] == fail_at:
                    raise cli.TriError("invalid_command", "injected failure")
                return create_event(**values)

            records = {path: {"base64": base64.b64encode(raw).decode()} for path, raw in files.items()}
            with mock.patch.object(store, "create_event", side_effect=inject_failure):
                failure = command(store, *batch_args(ws["id"], records), error="invalid_command")
            self.assertEqual(failure["diagnostics"][0]["message"], "injected failure")
            self.assertEqual(counts(), before)
            self.assertEqual(store.get_workspace(ws["id"])["head_snapshot_id"], ws["head_snapshot"])
            saved = command(store, *batch_args(ws["id"], records), "--expect-head", ws["head_snapshot"])
            self.assertEqual(store.get_workspace(ws["id"])["head_snapshot_id"], saved["snapshot"])

    @quick
    @given(name=segment, value=contents)
    def test_hidden_file_metadata_is_projected_consistently(self, name, value):
        owner = "agent:owner"
        outsider = "agent:reader"
        hidden = f"vault/{name}.txt"
        with project() as (_, store):
            command(store, "packages", "declare", "app", "vault", "--path", "vault/**", "--visibility", "private")
            ws = command(store, "workspace", "create", "app", "--from", "main", "--visibility", "public", actor=owner)["id"]
            command(store, *batch_args(ws, {hidden: {"base64": base64.b64encode(value).decode()}, "open.txt": "public"}), actor=owner)
            for options in ([], ["--hashes-only"]):
                data = command(store, "files", "fetch", ws, "--path", "open.txt", "--path", hidden, *options, actor=outsider, error="policy_denied")
                self.assertEqual(data["data"], {})
            command(store, "files", "read", ws, hidden, actor=outsider, error="policy_denied")
            stat = command(store, "files", "stat", ws, hidden, actor=outsider)
            self.assertFalse(stat["visible"])
            self.assertTrue(all(stat[key] is None for key in ("hash", "size", "blob", "mode", "symlink_target")))
            self.assertEqual({item["path"] for item in command(store, "files", "list", ws, actor=outsider)["files"]}, {"README.md", "open.txt"})
            self.assertEqual(command(store, "files", "ls", ws, actor=outsider)["directories"], [])

    @quick
    @given(name=segment, nested=st.booleans(), pattern=st.sampled_from(("_", "?", "[_]")))
    def test_one_hidden_child_does_not_hide_visible_siblings(self, name, nested, pattern):
        directory = "docs/nested" if nested else "docs"
        visible = f"{directory}/{name}.md"
        hidden = f"{directory}/_"
        with project() as (_, store):
            actor = "agent:reader"
            ws = command(store, "workspace", "create", "app", "--from", "main", "--hide-path", f"{directory}/{pattern}", actor=actor)["id"]
            command(store, *batch_args(ws, {visible: "documentation", hidden: "private"}), actor=actor)
            listed = command(store, "files", "ls", ws, directory, actor=actor)
            self.assertEqual([item["path"] for item in listed["files"]], [visible])
            self.assertEqual(listed["redacted_skipped"], 1)
            self.assertEqual([item["path"] for item in command(store, "files", "ls", ws, actor=actor)["directories"]], ["docs"])

    @settings(max_examples=8, deadline=None)
    @given(revisions=st.lists(segment, min_size=2, max_size=2, unique=True))
    def test_refresh_invalidates_old_approvals_and_keeps_comments(self, revisions):
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
            path = "edit.txt"
            command(store, "files", "write", ws, path, "--text", revisions[0])
            command(store, "run", ws, "--no-import-changes", "--", sys.executable, "-c", "pass")
            change = command(store, "changeset", "create", ws, "--title", "revision")
            review = command(store, "review", "create", change["id"])["id"]
            action = command(store, "review", "comment", review, "--body", "provenance", "--path", path)["action"]
            command(store, "review", "approve", review)
            self.assertFalse(command(store, "changeset", "refresh", change["id"])["updated"])
            self.assertEqual(command(store, "review", "inspect", review)["status"], "approved")
            command(store, "files", "write", ws, path, "--text", revisions[1])
            command(store, "run", ws, "--no-import-changes", "--", sys.executable, "-c", "pass")
            fresh = command(store, "changeset", "refresh", change["id"])
            self.assertEqual(fresh["previous_head_snapshot"], change["head_snapshot"])
            self.assertNotEqual(fresh["head_snapshot"], change["head_snapshot"])
            current_review = command(store, "review", "inspect", review)
            self.assertEqual(current_review["status"], "open")
            self.assertEqual(current_review["approved_reviewers"], [])
            self.assertEqual(command(store, "review", "action-inspect", action["id"])["body"], "provenance")


class HistoricalProperties(unittest.TestCase):
    @quick
    @given(actors=st.lists(segment, min_size=2, max_size=2, unique=True), day=st.integers(1, 28))
    def test_reclaimed_job_refuses_the_previous_runner(self, actors, day):
        former, current = [f"service:{actor}" for actor in actors]
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
            queued = command(store, "run", ws, "--runner", "remote", "--wait", "0", "--", sys.executable, "-c", "pass")
            job = queued["id"]
            self.assertEqual(command(store, "runner", "claim", actor=former)["job"]["id"], job)
            deadline = f"2000-02-{day:02d}T00:00:00Z"
            with store.conn:
                store.conn.execute("UPDATE run_jobs SET lease_expires_at = ? WHERE id = ?", (deadline, job))
            fetch = ("runner", "fetch", job, "--path", "README.md")
            complete = ("runner", "complete", job, "--result", '{"exit_status":0}')
            with mock.patch.object(cli, "utcnow", return_value=deadline):
                for args in (fetch, complete):
                    refused = command(store, *args, actor=former, error="policy_denied")
                    self.assertEqual(refused["diagnostics"][0]["reason"], "claim_expired")
            self.assertEqual(store.get_workspace(ws)["head_snapshot_id"], queued["snapshot"])
            command(store, "runner", "secrets", job, actor=former, error="policy_denied")
            self.assertEqual(command(store, "runner", "claim", actor=current)["job"]["id"], job)
            command(store, *fetch, actor=former, error="policy_denied")
            command(store, *complete, actor=former, error="policy_denied")
            self.assertEqual([file["path"] for file in command(store, *fetch, actor=current)["files"]], ["README.md"])

    @settings(max_examples=8, deadline=None)
    @given(name=segment, raw=contents)
    def test_a_runner_claim_accepts_only_one_concurrent_completion(self, name, raw):
        runner = f"service:{name}"
        with project() as (_, store):
            ws = command(store, "workspace", "create", "app", "--from", "main")["id"]
            command(store, "run", ws, "--runner", "remote", "--wait", "0", "--", sys.executable, "-c", "pass")
            job = command(store, "runner", "claim", actor=runner)["job"]["id"]
            result = json.dumps({"exit_status": 0, "written": [{"path": "result.bin", "content": base64.b64encode(raw).decode()}]})
            ready = Barrier(2)

            def complete():
                with closing(cli.Store()) as other:
                    ready.wait(timeout=10)
                    output, _ = cli.execute_argv(["runner", "complete", job, "--result", result], store=other, actor=runner)
                    return "ok" if output["ok"] else output["diagnostics"][0]["code"]

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(list(pool.map(lambda _: complete(), range(2))), ["ok", "policy_denied"])
            self.assertEqual(len(command(store, "operations", "list", ws)["operations"]), 1)
            self.assertEqual(store.row("SELECT COUNT(*) AS n FROM check_runs WHERE workspace_id = ?", (ws,))["n"], 1)

    @quick
    @given(branch=st.sampled_from(("main", "master", "team/base", "trunk")), target=st.sampled_from(("main", "integration")))
    def test_explicit_import_target_is_independent_of_git_starting_branch(self, branch, target):
        with project() as (root, store):
            repo = root / "git"
            repo.mkdir()
            (repo / "tracked.txt").write_bytes(b"tracked\n")
            git = ["git", "-c", "user.name=Tri", "-c", "user.email=tri@example.invalid", "-c", "commit.gpgsign=false"]
            for args in (("init", "-b", branch), ("add", "tracked.txt"), ("commit", "-m", "fixture")):
                subprocess.run([*git, *args], cwd=repo, capture_output=True, check=True)
            imported = command(store, "import", str(repo), "--name", "source", "--target", target)
            self.assertEqual(imported["target"]["name"], target)
            ws = command(store, "workspace", "create", "source", "--from", target)["id"]
            self.assertEqual(command(store, "files", "read", ws, "tracked.txt")["text"].rstrip("\r\n"), "tracked")

    @given(device=st.integers(0, 100), inode=st.integers(1, 200), marks=st.lists(segment, min_size=2, max_size=2, unique=True))
    def test_reused_inode_does_not_match_a_stamped_mount(self, device, inode, marks):
        root = Path("mount")
        stat = SimpleNamespace(st_dev=device, st_ino=inode)
        getxattr = mock.Mock(return_value=marks[0].encode())
        with mock.patch.object(cli.os, "stat", return_value=stat), mock.patch.object(cli.os, "getxattr", getxattr, create=True):
            original = cli.directory_identity(root)
            self.assertTrue(cli.same_directory(root, original))
            getxattr.return_value = marks[1].encode()
            self.assertFalse(cli.same_directory(root, original))
            self.assertTrue(cli.same_directory(root, f"{device}:{inode}"))

    @quick
    @given(older=st.integers(1, 100), transient_errors=st.integers(0, 4), name=segment)
    def test_trash_retries_a_racing_remover_and_respects_grace(self, older, transient_errors, name):
        with tempfile.TemporaryDirectory() as tmp:
            store = SimpleNamespace(home=Path(tmp))
            trash = cli.trash_dir(store)
            now = 1_000
            young = trash / f"{now}-{name}"
            old = trash / f"{now - older}-old"
            young.mkdir(parents=True)
            old.mkdir()
            remove = mock.Mock(side_effect=[OSError("transient")] * transient_errors + [None])

            def try_remove(path):
                remove(path)
                remove_tree(path)

            with mock.patch.object(cli, "time", SimpleNamespace(time=lambda: now)), mock.patch.object(cli, "remove_tree", side_effect=try_remove):
                self.assertEqual(cli.empty_trash(store, min_age_seconds=older), 1)
            self.assertTrue(young.is_dir())
            self.assertFalse(old.exists())
            self.assertEqual(remove.call_count, transient_errors + 1)

    @quick
    @given(raw=contents, executable=st.booleans(), name=segment)
    def test_overlay_recreates_an_evicted_link_source(self, raw, executable, name):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = tree_entry(raw)
            entry["mode"] = "100755" if executable else "100644"
            read_blob = mock.Mock(return_value=raw)
            cache = CheckoutCache(root / "cache", read_blob)
            link = overlay._link_or_copy

            def attempt(source, target):
                if calls.call_count == 1:
                    source.chmod(0o600)
                    source.unlink()
                link(source, target)

            with mock.patch.object(overlay, "_link_or_copy", side_effect=attempt) as calls:
                base = overlay.ensure_link_base(root / "bases", cache, read_blob, "tree_fixture", {name: entry})
            self.assertEqual((base / name).read_bytes(), raw)
            self.assertEqual(read_blob.call_count, 2)

    @quick
    @given(raw=contents, edited=contents)
    def test_writable_environment_layers_isolate_the_frozen_source(self, raw, edited):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / "env"
            env.mkdir()
            source = env / "dep"
            source.write_bytes(raw)
            try:
                source.chmod(0o444)
                with mock.patch.object(cli, "probe_clone", return_value=None):
                    twin = cli.writable_env_layer(env)
                (twin / "dep").write_bytes(edited)
                self.assertEqual(source.read_bytes(), raw)

                run = root / "run"
                run.mkdir()
                read_blob = mock.Mock()
                materializer = Materializer(root, CheckoutCache(root / "checkout", read_blob), read_blob=read_blob)
                self.assertTrue(materializer._attach(run, Attachment("deps", env, "auto"), None, []))
                (run / "deps" / "dep").write_bytes(edited)
                self.assertEqual(source.read_bytes(), raw)
            finally:
                source.chmod(0o600)

    @quick
    @given(host=st.sampled_from(("127.0.0.1", "0.0.0.0", "localhost")))
    def test_server_bind_avoids_resolver_calls(self, host):
        with mock.patch.object(cli.socket, "getfqdn", side_effect=AssertionError("reverse DNS")):
            with cli.TriHTTPServer((host, 0), cli.TriAPIHandler) as server:
                self.assertEqual(server.server_name, server.server_address[0])
                self.assertGreater(server.server_port, 0)

    @unittest.skipIf(os.environ.get("TRI_DATABASE_URL"), "SQLite pack format")
    @quick
    @given(close_order=st.permutations([0, 1, 2]))
    def test_store_packs_only_when_the_last_reader_closes(self, close_order):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TRI_HOME": tmp}):
            root = Path(tmp)
            with closing(cli.Store(pack_on_close=True)):
                pass
            packed = root / "tri.sqlite3.tri"
            live = root / "tri.sqlite3"
            original = packed.read_bytes()
            stores = {index: cli.Store(pack_on_close=True) for index in range(3)}
            try:
                with stores[0].conn:
                    stores[0].conn.execute("INSERT INTO store_meta (key, value) VALUES (?, ?)", ("test", "updated"))
                for index in close_order:
                    stores.pop(index).close()
                    self.assertEqual(live.is_file(), bool(stores))
                    self.assertEqual(packed.read_bytes() == original, bool(stores))
            finally:
                for store in stores.values():
                    store.close()
            with closing(cli.Store(pack_on_close=True)) as store:
                self.assertEqual(store.row("SELECT value FROM store_meta WHERE key = ?", ("test",))["value"], "updated")

    @quick
    @given(finished=st.booleans(), failed=st.booleans(), key=segment)
    def test_run_lease_releases_before_deletion_or_leaves_salvage(self, finished, failed, key):
        with project() as (_, store):
            lease = cli.RunLease(store, kind="run", key=key, workspace_id=None, before_snapshot=None)
            lease.command_finished = finished

            def check_release(store, path):
                self.assertEqual(store.row("SELECT status FROM disk_leases WHERE id = ?", (lease.id,))["status"], "released")
                with FileLock(path / ".holder.lock") as holder:
                    self.assertTrue(holder.acquire(exclusive=True, blocking=False))
                remove_tree(path)

            with mock.patch.object(cli, "discard_tree", side_effect=check_release):
                try:
                    lease.finish(failed)
                finally:
                    lease.holder.close()
            self.assertEqual(lease.dir.exists(), finished and failed)
            if lease.dir.exists():
                with FileLock(lease.dir / ".holder.lock") as holder:
                    self.assertTrue(holder.acquire(exclusive=True, blocking=False))

    @quick
    @given(prefix=paths, path_style=st.booleans())
    def test_s3_provisioning_signs_the_bucket_root(self, prefix, path_style):
        endpoint = "http://127.0.0.1:9000" if path_style else None
        with mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "test-key", "AWS_SECRET_ACCESS_KEY": "test-secret"}):
            store = S3ObjectStore("tri-test", prefix, f"s3://tri-test/{prefix}", endpoint=endpoint, region="us-east-1")
        with mock.patch("tri.objectstore.request.urlopen") as open_url:
            response = open_url.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b""
            store.create_bucket()
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:9000/tri-test" if path_style else "https://tri-test.s3.us-east-1.amazonaws.com/")
        self.assertEqual((request.get_method(), request.data), ("PUT", b""))
        self.assertTrue(request.get_header("Authorization").startswith("AWS4-HMAC-SHA256 Credential=test-key/"))

    @quick
    @given(dirs=st.lists(segment, min_size=1, max_size=4))
    def test_remove_tree_recovers_read_only_subtrees(self, dirs):
        if os.name == "nt":
            self.skipTest("Unix directory permission bits")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "stage"
            leaf = root.joinpath(*dirs)
            leaf.mkdir(parents=True)
            (leaf / "file").write_bytes(b"contents")
            leaf.chmod(0)
            try:
                remove_tree(root)
                self.assertFalse(root.exists())
            finally:
                if leaf.exists():
                    leaf.chmod(0o700)

    @given(argv=st.lists(st.text(alphabet="abcXYZ09 \t\n/'\"\\:é", max_size=18), min_size=1, max_size=9))
    def test_recipe_argv_roundtrips_posix_quoting(self, argv):
        self.assertEqual(cli.split_command(shlex.join(argv)), argv)

    @quick
    @given(kind=st.sampled_from((FileNotFoundError, PermissionError, OSError)), name=segment)
    def test_unstartable_commands_produce_failed_check_status(self, kind, name):
        exe = f"missing-{name}"
        with mock.patch.object(sandbox.subprocess, "run", side_effect=kind("cannot launch")):
            result = sandbox.run(None, [exe], cwd=Path.cwd(), env={})
        self.assertEqual((result.returncode, result.stdout, result.timed_out), (127, b"", False))
        self.assertIn(exe.encode(), result.stderr)

    @given(scheme=st.sampled_from(("https", "http", "ssh", "git+ssh")), credential=st.text(alphabet="abcdef0123456789:@/ #%?é", min_size=1, max_size=25))
    def test_mirror_redacts_url_userinfo(self, scheme, credential):
        remote = f"{scheme}://{quote(credential, safe='')}@example.invalid/repo"
        self.assertEqual(cli.redact_remote_url(remote), f"{scheme}://***@example.invalid/repo")
        public = f"{scheme}://example.invalid/repo"
        self.assertEqual(cli.redact_remote_url(public), public)

    @quick
    @given(old=segment, new=segment, ending=st.sampled_from((b"", b"\n", b"\r\n", b"\r")), after=st.sampled_from((b"", b"\n", b"\r\n", b"\r")))
    @example(old="a", new="b", ending=b"", after=b"")
    def test_git_patch_preserves_line_endings_and_final_newline(self, old, new, ending, after):
        before, expected = b"-" + old.encode() + ending, b"+" + new.encode() + after
        store = SimpleNamespace(read_blob={"old": before, "new": expected}.__getitem__)
        patch = cli.patch_for_path(store, "file.txt", {"blob": "old"}, {"blob": "new"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file.txt"
            path.write_bytes(before)
            result = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn"], cwd=tmp, input=patch.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(path.read_bytes(), expected)

    @unittest.skipIf(os.name == "nt", "Unix executable bit")
    @quick
    @given(raw=segment, initially_executable=st.booleans())
    def test_git_patch_applies_regular_file_mode_only_changes(self, raw, initially_executable):
        content = raw.encode() + b"\n"
        old_mode, new_mode = ("100755", "100644") if initially_executable else ("100644", "100755")
        store = SimpleNamespace(read_blob=lambda blob_id: content)
        patch = cli.patch_for_path(store, "file.txt", {"blob": "same", "mode": old_mode}, {"blob": "same", "mode": new_mode})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file.txt"
            path.write_bytes(content)
            path.chmod(int(old_mode, 8) & 0o777)
            result = subprocess.run(["git", "apply"], cwd=tmp, input=patch.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), int(new_mode, 8) & 0o777)
            self.assertEqual(path.read_bytes(), content)

    @given(width=st.integers(3, 40), first=st.integers(0, 39), second=st.integers(0, 39))
    def test_disjoint_text_edits_commute_and_overlap_conflicts(self, width, first, second):
        base = [f"base {index}\n".encode() for index in range(width)]
        a, b = first % width, second % width
        ours, theirs = list(base), list(base)
        ours[a], theirs[b] = b"ours\n", b"theirs\n"
        join = b"".join
        merged = merge_three_way(join(base), join(ours), join(theirs))
        if abs(a - b) <= 1:
            self.assertIsNone(merged)
        else:
            expected = list(base)
            expected[a], expected[b] = ours[a], theirs[b]
            self.assertEqual(merged, join(expected))
        self.assertEqual(merged, merge_three_way(join(base), join(theirs), join(ours)))
