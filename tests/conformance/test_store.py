"""Differential tests: the Rust store and Python must agree on the same store.

Set TRI_CONFORMANCE_STORE to a built ``tri-store`` binary to run them."""

from __future__ import annotations

import base64
import json
import os
import random
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tri import cli

BINARY = os.environ.get("TRI_CONFORMANCE_STORE", "")
STORAGE_ENV = ("TRI_DATABASE_URL", "TRI_DATABASE_SCHEMA", "TRI_OBJECT_STORE", "TRI_HOME", "TRI_SQLITE_JOURNAL")

CONTENT = {
    "README.md": b"hello\n",
    "empty": b"",
    "src/app.py": b"print('compressible')\n" * 500,
    "src/lib/deep/er/util.py": bytes(range(256)) * 9,
    "src/caf\u00e9 \U0001f600/\u007f \"quoted\".txt": b"unicode path\n",
    # Raw bytes that start with the compression marker must stay raw.
    "marker": cli.COMPRESSED_BLOB_MAGIC + b"raw",
}


@unittest.skipUnless(BINARY, "set TRI_CONFORMANCE_STORE to a tri-store binary")
class StoreConformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="tri-store-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        clean = {key: value for key, value in os.environ.items() if key not in STORAGE_ENV}
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rust(self, *args: str, code: str | None = None, stdin: bytes = b"") -> bytes:
        result = subprocess.run([BINARY, args[0], str(self.home), *args[1:]], input=stdin, capture_output=True, timeout=60)
        if code is None:
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(json.loads(result.stderr)["code"], code)
        return b""

    def write(self, content: dict[str, bytes], *, inline: bool = False, flat: bool = False, pack: bool = False) -> str:
        store = cli.Store(self.home, pack_on_close=pack)
        try:
            with store.conn:
                entries = {}
                for path, data in content.items():
                    blob = store.put_blob(data, inline_data=cli.inline_import_blob(data) if inline else None)
                    entries[path] = {"blob": blob["id"], "hash": blob["hash"], "size": blob["size"], "mode": "100644"}
                snapshot = store.create_snapshot("proj_test", entries, parents=[], source="test", actor="actor_local")["id"]
                if flat:
                    text = cli.COMPRESSED_TREE_JSON_PREFIX + self.flat_text(entries)
                    store.conn.execute("UPDATE trees SET entries_json = ? WHERE id = ?", (text, store.snapshot_tree_id(snapshot)))
            return snapshot
        finally:
            store.close()

    @staticmethod
    def flat_text(entries: dict) -> str:
        import zlib

        return base64.b64encode(zlib.compress(cli.dumps(entries).encode())).decode()

    def assert_agrees(self, snapshot: str, content: dict[str, bytes]) -> None:
        # Rust first: opening the store from Python would unpack it.
        listed = json.loads(self.rust("files", snapshot))
        for path, data in content.items():
            self.assertEqual(self.rust("read", snapshot, path), data, path)
        store = cli.Store(self.home, pack_on_close=False)
        try:
            expected = store.load_snapshot_tree(snapshot)
            self.assertEqual({path: store.read_blob(entry["blob"]) for path, entry in expected.items()}, content)
        finally:
            store.close()
        for entry in (*expected.values(), *listed.values()):
            entry.pop("hash", None)
        self.assertEqual(listed, expected)

    def test_reads_every_stored_form(self) -> None:
        for name, options in {"files": {}, "inline": {"inline": True}, "flat": {"flat": True}, "packed": {"pack": True}}.items():
            with self.subTest(name):
                self.home = self.home.with_name(name)
                snapshot = self.write(CONTENT, **options)
                self.assertEqual((self.home / "tri.sqlite3.tri").exists(), name == "packed")
                self.assert_agrees(snapshot, CONTENT)

    def test_reads_committed_rows_while_a_wal_writer_is_open(self) -> None:
        os.environ["TRI_SQLITE_JOURNAL"] = "WAL"
        first = self.write(CONTENT)
        store = cli.Store(self.home, pack_on_close=False)
        try:
            store.conn.execute("BEGIN IMMEDIATE")
            store.conn.execute("DELETE FROM snapshots")
            self.assertEqual(self.rust("read", first, "README.md"), b"hello\n")
        finally:
            store.conn.rollback()
            store.close()

    def test_reads_wal_stores_that_nobody_has_open(self) -> None:
        os.environ["TRI_SQLITE_JOURNAL"] = "WAL"
        for name, pack in {"idle": False, "packed": True}.items():
            with self.subTest(name):
                self.home = self.home.with_name(name)
                snapshot = self.write(CONTENT, pack=pack)
                self.assertEqual((self.home / "tri.sqlite3.tri").exists(), pack)
                # Some SQLite builds leave an empty WAL behind, and some remove it.
                for sidecar in self.home.glob("tri.sqlite3-*"):
                    if sidecar.name.endswith("-wal"):
                        self.assertEqual(sidecar.stat().st_size, 0)
                    sidecar.unlink()
                self.assert_agrees(snapshot, CONTENT)

    def test_verify_recomputes_python_digests(self) -> None:
        self.write(CONTENT)
        second = {**CONTENT, "src/app.py": b"changed\n"}
        self.write(second)
        report = json.loads(self.rust("verify"))
        self.assertEqual(report["snapshots"], 2)
        self.assertEqual(report["blobs"], len(set(CONTENT.values()) | set(second.values())))
        self.assertEqual(report["purged"], 0)

    def test_missing_paths_match_python(self) -> None:
        snapshot = self.write(CONTENT)
        store = cli.Store(self.home, pack_on_close=False)
        self.addCleanup(store.close)
        for path in ("nope", "src", "src/", "/README.md", "README.md/x", "src/lib/nope/util.py", ""):
            with self.subTest(path):
                self.assertIsNone(store.load_snapshot_entry(snapshot, path))
                self.rust("read", snapshot, path, code="path_not_found")
        self.rust("read", "snap_missing", "README.md", code="path_not_found")

    def test_purged_and_damaged_content_is_refused(self) -> None:
        snapshot = self.write(CONTENT)
        store = cli.Store(self.home, pack_on_close=False)
        try:
            entries = store.load_snapshot_tree(snapshot)
            with store.conn:
                store.conn.execute("UPDATE blobs SET purged_at = ? WHERE id = ?", (cli.utcnow(), entries["README.md"]["blob"]))
        finally:
            store.close()
        self.rust("read", snapshot, "README.md", code="content_purged")
        self.assertEqual(json.loads(self.rust("verify"))["purged"], 1)
        digest = entries["src/app.py"]["hash"]
        (self.home / "objects" / "blobs" / digest[:2] / digest).write_bytes(b"damaged")
        self.rust("read", snapshot, "src/app.py", code="corrupt")
        self.rust("verify", code="corrupt")

    def rust_write(self, base: str, changes: dict[str, bytes | None], *, code: str | None = None) -> dict:
        records = {path: None if data is None else {"base64": base64.b64encode(data).decode()} for path, data in changes.items()}
        output = self.rust("write", base, "actor_local", stdin=json.dumps(records).encode(), code=code)
        return json.loads(output) if code is None else {}

    def assert_write_agrees(self, base: str, changes: dict[str, bytes | None]) -> str:
        """Write in Rust, then require Python to derive the same tree and snapshot."""
        written = self.rust_write(base, changes)
        store = cli.Store(self.home, pack_on_close=False)
        try:
            entries = {}
            for path, data in changes.items():
                blob = None if data is None else store.put_blob(data)
                entries[path] = blob and {"blob": blob["id"], "size": blob["size"], "mode": "100644"}
            tree = store.update_tree(store.snapshot_tree_id(base), entries)
            expected = store.create_tree_snapshot("proj_test", tree, parents=[base], source="tri-store", actor="actor_local")
            expected["snapshot"] = expected.pop("id")
            self.assertEqual({**written, "snapshot": ""}, {**expected, "snapshot": ""})
            columns = "project_id, root_tree_id, parent_ids_json, source, content_fingerprint, created_by, metadata_json"
            rows = [tuple(store.row(f"SELECT {columns} FROM snapshots WHERE id = ?", (item["snapshot"],))) for item in (written, expected)]
            self.assertEqual(rows[0], rows[1])
            store.conn.rollback()
        finally:
            store.close()
        return written["snapshot"]

    def test_writes_match_python_on_every_stored_form(self) -> None:
        changes = {
            "README.md": b"changed\n",
            "empty": None,
            "src/lib/deep/er/util.py": None,
            "src/new/file": b"compressible " * 400,
            "caf\u00e9/\U0001f600": cli.COMPRESSED_BLOB_MAGIC + b"raw 2",
            "missing/path": None,
        }
        expected = {path: data for path, data in {**CONTENT, **changes}.items() if data is not None}
        for name, options in {"files": {}, "inline": {"inline": True}, "flat": {"flat": True}, "packed": {"pack": True}}.items():
            with self.subTest(name):
                self.home = self.home.with_name(name)
                base = self.write(CONTENT, **options)
                snapshot = self.assert_write_agrees(base, changes)
                self.assert_agrees(snapshot, expected)
                self.assert_agrees(base, CONTENT)
                self.rust("verify")

    def test_generated_writes_match_python(self) -> None:
        rng = random.Random(7)
        content = {"a/b/c": b"0"}
        snapshot = self.write(content)
        refused = 0
        for step in range(60):
            changes = {}
            for _ in range(rng.randint(1, 4)):
                path = "/".join(rng.choice("abc") for _ in range(rng.randint(1, 4)))
                changes[path] = None if rng.random() < 0.4 else b"%d" % rng.randint(0, 5)
            after = {path: data for path, data in {**content, **changes}.items() if data is not None}
            with self.subTest(step=step, changes=changes):
                if cli.path_collision(after) is not None:
                    refused += 1
                    self.rust_write(snapshot, changes, code="invalid_path")
                    continue
                snapshot = self.assert_write_agrees(snapshot, changes)
                content = after
                self.assertEqual(json.loads(self.rust("files", snapshot)).keys(), content.keys())
        self.assertTrue(5 < refused < 55, refused)
        self.assert_agrees(snapshot, content)
        self.rust("verify")

    def test_refused_writes_leave_nothing(self) -> None:
        base = self.write(CONTENT)

        def counts() -> list[int]:
            store = cli.Store(self.home, pack_on_close=False)
            try:
                return [store.row(f"SELECT COUNT(*) AS n FROM {table}", ())["n"] for table in ("blobs", "trees", "snapshots")]
            finally:
                store.close()

        before = counts()
        for path in ("README.md/x", "src", "", "/abs", "a//b", "../up", "a/./b", "a/", "a\\b"):
            with self.subTest(path):
                self.rust_write(base, {path: b"new", "other": b"also new"}, code="invalid_path")
        self.rust_write("snap_missing", {"a": b"new"}, code="path_not_found")
        for name in ("TRI_OBJECT_STORE", "TRI_DATABASE_URL"):
            with self.subTest(name), mock.patch.dict(os.environ, {name: "set"}):
                self.rust_write(base, {"a": b"new"}, code="unsupported")
        self.assertEqual(counts(), before)

    def test_writes_restore_purged_content(self) -> None:
        self.write(CONTENT)
        base = self.write({"keep": b"keep"})
        elsewhere = self.home / "old-layout"
        store = cli.Store(self.home, pack_on_close=False)
        try:
            with store.conn:
                store.conn.execute("UPDATE blobs SET purged_at = ?, object_path = ?", (cli.utcnow(), str(elsewhere)))
                store.conn.execute("UPDATE trees SET purged_at = ?, entries_json = '' WHERE id != ?", (cli.utcnow(), store.snapshot_tree_id(base)))
        finally:
            store.close()
        for path in (self.home / "objects" / "blobs").glob("*/*"):
            path.unlink()
        snapshot = self.rust_write(base, {**CONTENT, "keep": b"keep"})["snapshot"]
        self.assert_agrees(snapshot, {**CONTENT, "keep": b"keep"})

    def test_python_and_rust_write_at_the_same_time(self) -> None:
        for journal in ("DELETE", "WAL"):
            with self.subTest(journal):
                self.home = self.home.with_name(journal)
                os.environ["TRI_SQLITE_JOURNAL"] = journal
                base = self.write(CONTENT)
                with ThreadPoolExecutor(8) as pool:
                    rust = [pool.submit(self.rust_write, base, {"shared": b"same", f"rust/{i}": b"%d" % i}) for i in range(16)]
                    # Packing on close makes Rust and Python take turns unpacking.
                    python = [pool.submit(self.write, {"shared": b"same", f"python/{i}": b"%d" % i}, pack=True) for i in range(16)]
                    snapshots = [future.result()["snapshot"] for future in rust]
                    others = [future.result() for future in python]
                for i in range(16):
                    self.assert_agrees(snapshots[i], {**CONTENT, "shared": b"same", f"rust/{i}": b"%d" % i})
                    self.assert_agrees(others[i], {"shared": b"same", f"python/{i}": b"%d" % i})
                self.assertEqual(json.loads(self.rust("verify"))["snapshots"], 33)

    def test_garbage_collection_keeps_old_content_a_new_snapshot_uses(self) -> None:
        base = self.write(CONTENT)
        store = cli.Store(self.home, pack_on_close=False)
        try:
            old = "2020-01-01T00:00:00Z"
            with store.conn:
                store.conn.execute("UPDATE snapshots SET created_at = ?", (old,))
                for table in ("blobs", "trees"):
                    store.conn.execute(f"UPDATE {table} SET created_at = ?, last_referenced_at = ?", (old, old))
            snapshot = self.rust_write(base, {"src/app.py": b"new\n"})["snapshot"]
            purged = cli.gc_apply(store, retention_days=1, grace_seconds=3600)
        finally:
            store.close()
        # Only the replaced file and the two directories above it.
        self.assertEqual((purged["blobs"], purged["trees"]), (1, 2))
        self.assert_agrees(snapshot, {**CONTENT, "src/app.py": b"new\n"})


if __name__ == "__main__":
    unittest.main()
