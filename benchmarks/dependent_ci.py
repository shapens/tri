"""Compare deferred verification with a batched Git stack on a synthetic parser change."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tri.cli import execute_argv

BASE = "def read_count(value):\n    return int(value)\n"
UPSTREAM = BASE + "\ndef read_count_v2(value):\n    return int(value.strip())\n"
BROKEN = UPSTREAM.replace("value.strip()", "value.strip()[:-1]")
DOWNSTREAM = "from src.parser import read_count_v2\n\ndef format_count(value):\n    return f'Count: {read_count_v2(value)}'\n"
CHECK = """from pathlib import Path
import time

time.sleep({delay})
from src import parser
assert parser.read_count('12') == 12
if hasattr(parser, 'read_count_v2'):
    assert parser.read_count_v2(' 12 ') == 12
if Path('src/report.py').exists():
    from src.report import format_count
    assert format_count(' 12 ') == 'Count: 12'
"""


def fixture(repo: Path, delay: float) -> None:
    (repo / "src").mkdir(parents=True)
    (repo / "src/parser.py").write_text(BASE)
    (repo / "check.py").write_text(CHECK.format(delay=delay))


def git(repo: Path, *args: str) -> str:
    run = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return run.stdout.strip()


def git_commit(repo: Path, title: str) -> str:
    git(repo, "add", "src", "check.py")
    git(repo, "-c", "user.name=CI benchmark", "-c", "user.email=benchmark@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", title)
    return git(repo, "rev-parse", "HEAD")


def git_stack(root: Path, *, fail: bool, delay: float, edit: float) -> dict:
    repo = root / "repo"
    fixture(repo, delay)
    git(repo, "init", "-b", "main")
    git(repo, "config", "core.hooksPath", str(root / "no-hooks"))
    git_commit(repo, "Base")
    started = time.perf_counter()
    git(repo, "switch", "-c", "upstream")
    (repo / "src/parser.py").write_text(BROKEN if fail else UPSTREAM)
    git_commit(repo, "Add parser interface")
    git(repo, "switch", "-c", "downstream")
    assert "def read_count_v2" in (repo / "src/parser.py").read_text()
    time.sleep(edit)
    (repo / "src/report.py").write_text(DOWNSTREAM)
    candidate = git_commit(repo, "Consume parser interface")
    outcomes = []
    while True:
        run = subprocess.run([sys.executable, "-B", "check.py"], cwd=repo, capture_output=True)
        outcomes.append("failed" if run.returncode else "passed")
        if run.returncode == 0:
            assert git(repo, "rev-parse", "HEAD") == candidate
            git(repo, "branch", "-f", "main", candidate)
            break
        if not fail or len(outcomes) != 1:
            raise RuntimeError(run.stderr.decode())
        (repo / "src/parser.py").write_text(UPSTREAM)
        candidate = git_commit(repo, "Repair parser interface")
    return {"seconds": time.perf_counter() - started, "checks": outcomes, "downstream_reapplies": 0}


def tri(*args: str) -> dict:
    output, _ = execute_argv(list(args))
    if not output["ok"]:
        raise RuntimeError(output["diagnostics"])
    return output["data"]


def workspace(actor: str) -> str:
    return tri("--actor", actor, "workspace", "create", "app", "--from", "main")["id"]


def merge(actor: str, ws: str, path: str, contents: str) -> dict:
    tri("--actor", actor, "files", "write", ws, path, "--text", contents)
    change = tri("--actor", actor, "changeset", "create", ws, "--title", path)
    return tri("--actor", actor, "changeset", "merge", change["id"], "--target", "main")


def verify() -> dict:
    [result] = tri("verify", "run", "app", "--limit", "1")["processed"]
    return result


def head() -> str:
    [target] = tri("targets", "list", "app")["targets"]
    return target["snapshot"]


def tri_deferred(root: Path, *, fail: bool, delay: float, edit: float) -> dict:
    repo = root / "repo"
    fixture(repo, delay)
    command = shlex.join([sys.executable, "-B", "check.py"])
    with patch.dict(os.environ, {"TRI_HOME": str(root / "store"), "TRI_AUTO_REAP": "0"}):
        os.environ.pop("TRI_ACTOR", None)
        tri("import", str(repo), "--name", "app", "--target", "main")
        tri("checks", "set-create", "app", "unit", "--required-check", command)
        tri("merge-rules", "add", "app", "fast-src", "--path", "src/*", "--verify-after", "unit")
        started = time.perf_counter()
        merge("agent:a", workspace("agent:a"), "src/parser.py", BROKEN if fail else UPSTREAM)
        with ThreadPoolExecutor(max_workers=1) as executor:
            upstream = executor.submit(verify)
            downstream = workspace("agent:b")
            assert "def read_count_v2" in tri("--actor", "agent:b", "files", "read", downstream, "src/parser.py")["text"]
            time.sleep(edit)
            merge("agent:b", downstream, "src/report.py", DOWNSTREAM)
            if upstream.done():
                raise RuntimeError("Downstream integration missed the overlap window. Increase --check-seconds.")
            outcomes = [upstream.result(), verify()]
        if fail:
            assert [item["status"] for item in outcomes] == ["reverted", "reverted"], outcomes
            # The downstream edit is reusable, but its changeset must be integrated again.
            merge("agent:a", workspace("agent:a"), "src/parser.py", UPSTREAM)
            merge("agent:b", workspace("agent:b"), "src/report.py", DOWNSTREAM)
            outcomes.extend([verify(), verify()])
        release = outcomes[-1]
        assert release["status"] == "verified", release
        candidate = head()
        assert tri("files", "read", candidate, "src/parser.py")["text"] == UPSTREAM
        assert tri("files", "read", candidate, "src/report.py")["text"] == DOWNSTREAM
        checks = [check["status"] for outcome in outcomes for check in outcome["checks"]]
        tested = release["result"]["tested_snapshot"]
        recheck = tested != candidate
        tested_report, _ = execute_argv(["files", "read", tested, "src/report.py"])
        tested_downstream = tested_report["ok"] and tested_report["data"]["text"] == DOWNSTREAM
        if recheck:
            # A passing reconstructed snapshot cannot certify the integration head.
            checkout = workspace("service:ci")
            final = tri("run", checkout, "--sandbox", "--no-import-changes", "--", sys.executable, "-B", "check.py")
            assert final["snapshot_before"] == candidate and final["status"] == "passed", final
            checks.append(final["status"])
        return {
            "seconds": time.perf_counter() - started,
            "checks": checks,
            "downstream_reapplies": int(fail),
            "exact_snapshot_recheck": recheck,
            "downstream_present_in_verifier_snapshot": tested_downstream,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-seconds", type=float, default=1.5)
    parser.add_argument("--edit-seconds", type=float, default=0.4)
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if not 0 <= args.edit_seconds < args.check_seconds or args.trials < 1:
        parser.error("require 0 <= edit seconds < check seconds and at least one trial")

    for trial in range(1, args.trials + 1):
        for fail in (False, True):
            for run in (git_stack, tri_deferred):
                with tempfile.TemporaryDirectory(prefix="tri-dependent-ci-") as directory:
                    result = run(Path(directory), fail=fail, delay=args.check_seconds, edit=args.edit_seconds)
                print(json.dumps({"trial": trial, "workflow": run.__name__, "upstream_failure": fail, **result}), flush=True)


if __name__ == "__main__":
    main()
