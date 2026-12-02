"""Compare ready-to-edit checkout startup on APFS with identical dependencies."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import platform
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from benchmarks.fanout import ROOT, Volume, make_fixture, make_volume, run


FIXTURE = {"source_files": 2000, "file_size": 4096, "dep_files": 5000, "dep_file_size": 4096}


def prepare_checkout(name: str, volume: Volume, attempt: int) -> tuple[float, Path, dict | None]:
    repo = volume.root / "repo"
    checkout = volume.root / f"checkout-{attempt}"
    env = {key: value for key, value in os.environ.items() if not key.startswith("TRI_")}
    env.update(TRI_HOME=str(volume.root / "tri-home"), TRI_MATERIALIZE_BACKEND="clone", TRI_AUTO_REAP="0")
    steps = None
    start = time.perf_counter()
    if name == "git-coworktree":
        if attempt == 0:
            (repo / ".worktreeinclude").write_text("node_modules/\n")
            install_start = time.perf_counter()
            run([sys.executable, "tools/install.py"], repo)
            add_start = time.perf_counter()
        result = run(["git", "coworktree", "add", "-q", "-b", f"attempt-{attempt}", str(checkout), "main"], repo)
        if attempt == 0:
            steps = {
                "include": (install_start - start) * 1000,
                "install": (add_start - install_start) * 1000,
                "worktree.add": (time.perf_counter() - add_start) * 1000,
            }
        if "warning:" in result.stderr:
            raise RuntimeError(result.stderr)
    else:
        commands = []
        if attempt == 0:
            commands = [
                {"argv": ["import", str(repo), "--name", "app"], "name": "import"},
                {"argv": [
                    "env", "define", "app", "deps", "--install",
                    f"{shlex.quote(sys.executable)} tools/install.py",
                    "--key-file", "deps.lock", "--output", "node_modules",
                ]},
            ]
        commands.extend([
            {"argv": ["workspace", "create", "app", "--from", "main"], "as": "workspace"},
            {"argv": ["workspace", "mount", "${workspace.data.id}", str(checkout)]},
        ])
        result = subprocess.run(
            [sys.executable, "-m", "tri", "batch", "-"],
            cwd=ROOT, env=env, input=json.dumps({"commands": commands}), capture_output=True, text=True,
        )
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        rows = json.loads(result.stdout)["data"]["results"]
        if rows[-1]["data"]["materialization"]["backend"] != "clone":
            raise RuntimeError("Tri did not select the APFS clone backend")
        if attempt == 0:
            steps = {row["name"]: row["wall_ms"] for row in rows}
    return time.perf_counter() - start, checkout, steps


def settled_checkout_bytes(name: str, volume: Volume) -> tuple[int, bool]:
    """Measure retained disk after any background installer cleanup finishes."""
    trash = volume.root / "tri-home" / "trash"
    deadline = time.monotonic() + 30
    while name == "tri" and trash.is_dir() and any(trash.iterdir()):
        if time.monotonic() >= deadline:
            return volume.settled(), True
        time.sleep(0.1)
    return volume.settled(), False


def observe_retained_allocation(volumes: dict[str, Volume]) -> dict[str, list[int]]:
    """Read all volumes until retained allocation has stopped changing.

    APFS can post allocation updates several seconds after the first steady
    reading. Sample all arms together to avoid favoring the last volume read.
    """
    started = time.monotonic()
    quiet_since = dict.fromkeys(volumes, started)
    samples = {name: [volume.used()] for name, volume in volumes.items()}
    while True:
        time.sleep(0.5)
        readings = {name: volume.used() for name, volume in volumes.items()}
        now = time.monotonic()
        for name, reading in readings.items():
            if reading != samples[name][-1]:
                quiet_since[name] = now
            samples[name].append(reading)
        quiet = all(now - quiet_since[name] >= 1.5 and len(set(values[-4:])) == 1
                    for name, values in samples.items())
        if now - started >= 5 and quiet:
            return samples
        if now - started >= 15:
            raise RuntimeError("Retained APFS allocation did not stabilize within 15 seconds")


def verify_retained_checkouts(volumes: dict[str, Volume], checkouts: int) -> None:
    """Check source edits and dependency isolation after all measurements."""
    peer_source = volumes["git-coworktree"].root / "repo"
    dependency = Path("node_modules/pkg0/mod0.js")
    sampled = (dependency, Path("node_modules/pkg99/mod4999.js"))
    expected = {path: (peer_source / path).read_bytes() for path in sampled}
    for name, volume in volumes.items():
        for attempt in range(checkouts):
            checkout = volume.root / f"checkout-{attempt}"
            if (checkout / "src/attempt.txt").read_text() != f"attempt {attempt}\n":
                raise RuntimeError(f"{name} changed a retained checkout's source edit")
            for path, contents in expected.items():
                if (checkout / path).read_bytes() != contents:
                    raise RuntimeError(f"{name} changed a retained checkout's dependency at {path}")

        (volume.root / "checkout-0" / dependency).write_bytes(b"private dependency edit\n")
        for attempt in range(1, checkouts):
            if (volume.root / f"checkout-{attempt}" / dependency).read_bytes() != expected[dependency]:
                raise RuntimeError(f"{name} shared a dependency edit between retained checkouts")
        if (peer_source / dependency).read_bytes() != expected[dependency]:
            raise RuntimeError(f"{name} changed the source dependency")


def measure_round(names: tuple[str, str], root: Path, round_number: int, checkouts: int) -> list[dict]:
    with ExitStack() as cleanup:
        volumes = {}
        initial_bytes = {}
        for name in names:
            volume = make_volume(root, f"{name}-{round_number}", "apfs")
            cleanup.callback(volume.close)
            if volume.measure != "volume-used":
                raise RuntimeError(f"{name} could not obtain APFS volume allocation measurements")
            volumes[name] = volume
            make_fixture(volume.root / "repo", **FIXTURE)
            initial_bytes[name] = volume.settled()

        times: dict[str, list[float]] = {name: [] for name in names}
        cold_bytes: dict[str, int] = {}
        cold_cleanup_pending: dict[str, bool] = {}
        cold_steps: dict[str, dict | None] = {}
        ambient_load: list[float] = []
        for attempt in range(checkouts):
            order = names if attempt % 2 == 0 else names[::-1]
            ambient_load.append(os.getloadavg()[0])
            results = {name: prepare_checkout(name, volumes[name], attempt) for name in order}
            for name, (elapsed, checkout, steps) in results.items():
                times[name].append(elapsed)
                volume = volumes[name]
                repo = volume.root / "repo"
                (checkout / "src" / "attempt.txt").write_text(f"attempt {attempt}\n")
                output = run([sys.executable, "tools/check.py"], checkout).stdout.strip()
                if output != f"ok attempt {attempt} {FIXTURE['dep_files']}" or (repo / "src" / "attempt.txt").read_text() != "base\n":
                    raise RuntimeError(f"{name} checkout failed its edit-and-check validation")
                if attempt == 0:
                    used, cold_cleanup_pending[name] = settled_checkout_bytes(name, volume)
                    cold_bytes[name] = used - initial_bytes[name]
                    cold_steps[name] = steps
        retained = {name: settled_checkout_bytes(name, volumes[name]) for name in names}
        retained_samples = observe_retained_allocation(volumes)
        verify_retained_checkouts(volumes, checkouts)
        return [
            {
                "tool": name,
                "round": round_number,
                "cold_seconds": times[name][0],
                "warm_seconds": times[name][1:],
                "cold_bytes": cold_bytes[name],
                "retained_bytes": retained_samples[name][-1] - initial_bytes[name],
                "retained_bytes_at_first_reading": retained[name][0] - initial_bytes[name],
                "retained_apfs_samples_bytes": [value - initial_bytes[name] for value in retained_samples[name]],
                "cold_cleanup_pending": cold_cleanup_pending[name],
                "retained_cleanup_pending": retained[name][1],
                "retained_checkouts_verified": checkouts,
                "cold_steps_ms": cold_steps[name],
                "load_before_pairs": ambient_load,
            }
            for name in names
        ]


def summarize(samples: list[dict], name: str) -> dict:
    selected = [row for row in samples if row["tool"] == name]
    return {
        "cold_seconds": statistics.median(row["cold_seconds"] for row in selected),
        "first_warm_seconds": statistics.median(row["warm_seconds"][0] for row in selected),
        "warm_seconds": statistics.median(value for row in selected for value in row["warm_seconds"]),
        "cold_bytes": statistics.median(row["cold_bytes"] for row in selected),
        "retained_bytes": statistics.median(row["retained_bytes"] for row in selected),
    }


def paired_deltas(samples: list[dict]) -> dict:
    rounds: dict[int, dict[str, dict]] = {}
    for sample in samples:
        rounds.setdefault(sample["round"], {})[sample["tool"]] = sample
    pairs = [(pair["tri"], pair["git-coworktree"]) for pair in rounds.values()]
    return {
        "cold_seconds": statistics.median(tri["cold_seconds"] - git["cold_seconds"] for tri, git in pairs),
        "first_warm_seconds": statistics.median(tri["warm_seconds"][0] - git["warm_seconds"][0] for tri, git in pairs),
        "warm_seconds": statistics.median(
            tri_time - git_time
            for tri, git in pairs
            for tri_time, git_time in zip(tri["warm_seconds"], git["warm_seconds"], strict=True)
        ),
        "cold_bytes": statistics.median(tri["cold_bytes"] - git["cold_bytes"] for tri, git in pairs),
        "retained_bytes": statistics.median(tri["retained_bytes"] - git["retained_bytes"] for tri, git in pairs),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", default=5, type=int)
    parser.add_argument("--checkouts", default=4, type=int, help="checkouts per tool per round, including the cold checkout")
    args = parser.parse_args()
    if args.rounds < 1 or args.checkouts < 2:
        parser.error("use at least one round and two checkouts per round")
    coworktree = shutil.which("git-coworktree")
    if sys.platform != "darwin" or coworktree is None:
        parser.error("this benchmark requires macOS and git-coworktree on PATH")
    with open(coworktree, "rb") as executable:
        coworktree_hash = hashlib.file_digest(executable, "sha256").hexdigest()

    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        os.environ.pop(key, None)
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0")
    names = ("tri", "git-coworktree")
    samples = []
    with tempfile.TemporaryDirectory(prefix="tri-checkout-startup-") as temp:
        for round_number in range(args.rounds):
            order = names if round_number % 2 == 0 else names[::-1]
            samples.extend(measure_round(order, Path(temp), round_number, args.checkouts))
    print(json.dumps({
        "platform": platform.platform(),
        "python": platform.python_version(),
        "git": run(["git", "--version"], ROOT).stdout.strip(),
        "git_coworktree_sha256": coworktree_hash,
        "fixture": FIXTURE,
        "rounds": args.rounds,
        "checkouts_per_round": args.checkouts,
        "medians": {name: summarize(samples, name) for name in names},
        "paired_median_deltas_tri_minus_git_coworktree": paired_deltas(samples),
        "paired_median_retained_bytes_at_first_reading": paired_deltas([
            dict(row, retained_bytes=row["retained_bytes_at_first_reading"]) for row in samples
        ])["retained_bytes"],
        "samples": samples,
    }, indent=2))


if __name__ == "__main__":
    main()
