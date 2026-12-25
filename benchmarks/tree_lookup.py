"""Measure single-file reads, stat, sparse fetch, and writes through the embedded CLI."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from tri.cli import execute_argv


def run_command(*argv: str) -> dict:
    output, status = execute_argv(list(argv))
    if status != 0 or not output["ok"]:
        raise RuntimeError(output["diagnostics"])
    return output["data"]


def measure(files: int, samples: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="tri-lookup-") as scratch:
        root = Path(scratch) / "repo"
        paths = []
        for index in range(files):
            directory = f"src/package-{index // 250:04d}"
            relative = f"{directory}/file-{index:06d}.txt"
            paths.append(relative)
            if index % 250 == 0:
                (root / directory).mkdir(parents=True)
            (root / relative).write_bytes(f"entry {index}\n".encode())

        env = {key: value for key, value in os.environ.items() if not key.startswith("TRI_")}
        env.update(TRI_HOME=str(Path(scratch) / "home"), TRI_AUTO_REAP="0", TRI_SQLITE_PACK="0")
        with patch.dict(os.environ, env, clear=True):
            run_command("import", str(root), "--name", "app", "--target", "main")
            workspace = run_command("workspace", "create", "app", "--from", "main")["id"]
            fetch_paths = paths[:32]
            fetch_args = [arg for path in fetch_paths for arg in ("--path", path)]
            workloads = {
                "read": (["files", "read", workspace, paths[0]], "text", "entry 0\n"),
                "stat": (["files", "stat", workspace, paths[0]], "size", len(b"entry 0\n")),
                "fetch": (["files", "fetch", workspace, *fetch_args], "bytes", sum(len(f"entry {i}\n".encode()) for i in range(len(fetch_paths)))),
                # Each sample writes different content, so every one stores a new tree.
                "write": (["files", "write", workspace, paths[0], "--text"], "paths", [paths[0]]),
            }
            medians = {}
            for name, (args, key, expected) in workloads.items():
                durations = []
                for sample in range(samples + 1):
                    argv = [*args, f"edit {sample}\n"] if name == "write" else args
                    start = time.perf_counter()
                    result = run_command(*argv)
                    durations.append(time.perf_counter() - start)
                    if result[key] != expected:
                        raise RuntimeError(f"Unexpected {name} result: {result}")
                medians[name] = statistics.median(durations[1:]) * 1_000
    return {"files": files, "samples": samples, "fetch_paths": len(fetch_paths), "median_ms": medians}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=50_000)
    parser.add_argument("--samples", type=int, default=15)
    args = parser.parse_args()
    if args.files < 1 or args.samples < 1:
        parser.error("--files and --samples must be positive")
    print(json.dumps(measure(args.files, args.samples), indent=2))


if __name__ == "__main__":
    main()
