"""Differential tests: the Rust reader and Python must agree on the same store.

Set TRI_CONFORMANCE_STORE to a built ``tri-store`` binary to run them."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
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

    def rust(self, *args: str, code: str | None = None) -> bytes:
        result = subprocess.run([BINARY, args[0], str(self.home), *args[1:]], capture_output=True, timeout=60)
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
        import base64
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


if __name__ == "__main__":
    unittest.main()
