# Tri verification audit

The baseline is `3b0908c`. The audit reviewed the 55 commits reachable from that revision and tested the CLI, HTTP API, native worker path, and PostgreSQL with S3-compatible object storage. Coverage of platform-dependent backends depends on the runners and services available.

## Sparse file access

Median elapsed time over 21 samples after one warm-up per command. The fixture uses 250 files per directory and distinct file contents. Each sample opens a SQLite store through the embedded CLI with packing and automatic reaping disabled. The fetch requests 32 files in the same directory and returns their contents. Import and fixture creation are outside the timed section.

| Files | Command | Baseline | Revised | Speedup |
| ---: | --- | ---: | ---: | ---: |
| 1,000 | `files read` | 3.99 ms | 0.77 ms | 5.2× |
| 1,000 | `files stat` | 4.77 ms | 0.80 ms | 6.0× |
| 1,000 | `files fetch` | 7.19 ms | 2.69 ms | 2.7× |
| 50,000 | `files read` | 555.06 ms | 1.67 ms | 333× |
| 50,000 | `files stat` | 603.85 ms | 0.90 ms | 673× |
| 50,000 | `files fetch` | 448.80 ms | 4.05 ms | 111× |

Measured on macOS ARM64 with Python 3.11.8. The lookup now decodes the requested path's ancestors, shares decoded nodes within a fetch, and hydrates only the returned metadata. Cost still depends on the size of those nodes and the bytes returned. Legacy flat snapshots still require decoding their single tree row. Full listings, writes, checkouts, and network transport are outside this benchmark.

```sh
repo=$PWD
baseline=$(mktemp -d)
git archive 3b0908c | tar -x -C "$baseline"
(cd "$baseline" && PYTHONPATH="$baseline" python3 "$repo/benchmarks/tree_lookup.py" --files 50000 --samples 21)
python3 -m benchmarks.tree_lookup --files 50000 --samples 21
```

During the initial audit, production Python and Go sources went from 29,691 to 29,562 physical lines. The 129-line reduction removes unused materialization and tree paths and consolidates request and batch parsing. The generated contract files are unchanged.

## Coverage and conformance

| Measurement | Baseline | Revised |
| --- | ---: | ---: |
| Python combined statement and branch coverage, local suite | 67.19% | 68.15% |
| Python with additional PostgreSQL, S3, and regional-cache coverage | | 72.38% |
| Go statement coverage, race-enabled unit suite | 75.3% | 75.4% |
| Go statement coverage including native server integration | | 83.0% |

During the initial audit, the instrumented Python suite passed in four shards with 392 tests and 30 skips. The final targeted runs passed all 26 generated properties and nine model tests, including four added after the shards started. All 17 replicated-storage tests passed with local PostgreSQL and SeaweedFS. The instrumented native server passed all 27 conformance tests. Go race tests and a 10-second frame fuzz run passed. [SeaweedFS release used in the local test](https://github.com/seaweedfs/seaweedfs/releases/tag/4.56)

The expanded Python measurement covered 12,517 of 16,644 statements and 3,777 of 5,868 branches. Runtime verification of Linux FUSE, gVisor, and Windows Job Objects remains outside this macOS run. Linux and Windows native binaries cross-compiled successfully.

The follow-up serial suite ran 397 tests with 30 skips and zero failures. Focused reruns verified collision handling and runner-claim expiry on SQLite and PostgreSQL.

## Invariants

The generated tests exercise the implementation, including legacy snapshots, missing and hidden paths, byte ranges, rollback after an injected failure, and the number of nodes fetched. The solver checks the specifications below for arbitrary symbolic values. Database isolation, unique snapshot IDs, well-formed tree nodes, and stable visibility decisions during a request are assumptions used by the corresponding models.

| Invariant | Evidence and scope |
| --- | --- |
| Exact-path lookup agrees with flattening | Induction on the number of path components, checked against generated trees and old flat-tree encodings. |
| Equal entries yield a canonical tree | Generated tests reorder entries and compare root IDs. Canonical JSON and compact entries determine each node's digest. The argument assumes distinct stored node digests do not collide on their abbreviated IDs. |
| Batch writes preserve untouched paths and the final write wins | SMT proof over arbitrary path-to-content maps. The CLI property compares writes, normalized aliases, and sparse reads with a flat dictionary model. |
| Failed or stale batches leave the committed workspace unchanged | SMT proof under atomic commit and a unique next head. A CLI property injects an error after staging the snapshot and verifies the head, operations, and events roll back. Concurrent HTTP and PostgreSQL tests cover multiple writers. |
| A reverted path retains later disjoint edits | SMT proof for path-level three-way merge. An overlapping edit with three distinct values produces a conflict in the model. Generated text tests cover separated changes and the conservative behavior around touching hunks. |
| Hidden content does not change visible file metadata | SMT proof for a fixed visibility mask and visible entries. Generated properties check file listing, metadata, reads, and fetches. Full-envelope privacy also depends on the policy and diagnostics tests. |
| GC preserves objects live at mark or touched after it | SMT proof assuming the write timestamp is at least the mark timestamp. The same model produces a counterexample if the wall clock moves backward. The mark and sweep integration tests cover concurrent re-references under the normal clock assumption. |
| Passing checks apply to the tested snapshot | SMT proof when the tested snapshot equals the target. The solver finds a counterexample when the snapshots differ, and the dependent verification scenario produced a reconstruction distinct from the integration head. |
| A refreshed code revision needs fresh approvals | SMT proof for approvals bound to the base and head pair. The CLI property checks that refresh revokes prior approvals and preserves comments. |
| A runner claim expires at its deadline and accepts at most one result | SMT proof over the guarded state transition. Generated tests exercise expired claims before reaping, reclaims, and simultaneous submissions on SQLite and PostgreSQL. |
| A merge result must remain free of file/directory collisions | The solver produces a collision from the union of two valid trees. Generated tests cover rejected merges, atomic batch rollback, and repair of older trees. |

For the exact-path proof, a one-component path can only be emitted by the current node's file map. Every descendant emitted by flattening includes a slash and so has a different key. For a path of two or more components, its first component selects exactly one child directory in both algorithms. Removing that component reduces the lookup to the same claim for a shorter path. A missing child yields no matching flattened path. The argument also holds when two directory entries share a content-addressed node.

### Counterexamples found in the implementation

| Prior assumption | Result |
| --- | --- |
| The compression prefix always identifies compressed bytes | A short raw blob starting with the prefix could fail to read or decode to different bytes. Reads and deep backup verification now use the stored digest to distinguish the formats. |
| The text patch can be applied with arbitrary line endings | A changed final line without a newline could produce a malformed patch. The export now marks unterminated lines and uses Git's LF line boundaries. |
| Text patch export represents an executable-bit change | A regular file with identical bytes and a changed mode produced an empty patch body. The export now emits the Git mode headers. |
| A hidden example child implies the directory is hidden | A rule matching only `docs/_` could suppress visible siblings. Directory traversal now prunes only when the directory itself is hidden or a matching wildcard covers the entire subtree. |
| Every accepted tree can be checked out to a filesystem | A stored snapshot can contain both `a` and `a/b`. New snapshots reject the collision atomically. Older snapshots still support point reads. A workspace can be repaired by deleting one of the colliding paths. Since file writes began updating only the changed directories, they reject a collision in those directories and leave one stored elsewhere in an older tree as it is. Materialized checkouts and directory listings report a structured error when both paths are in the requested view. |
| An expired runner claim always prevents a result | A claimant could submit results before the queue noticed expiry. Fetch and completion now reject expired claims directly. Completion rechecks expiry after acquiring the claim row and permits one result per claim. |

## Historical regressions

The inventory is scoped to Git history reachable from the baseline. The original platform scenarios remain in the suite alongside the generated checks.

| Changes | Behavior and coverage |
| --- | --- |
| `ec5a735` | Generated identities reuse the device and inode while changing the stored marker. A marked lease rejects the replacement. |
| `3ef6eda` | Both health aliases propagate the worker's store status, even when readiness succeeds. The native tests vary routes and authentication headers. |
| `1a273f7` | Generated transient removals and cache evictions exercise retry boundaries. The original cache-clearing scenario still checks that unused entries are removed while active leases survive. |
| `0f4ad43` | Generated launch errors report exit 127. The existing sandbox matrix covers OS-specific filesystem and newline handling. |
| `e23b73d`, `cfc35a5`, `2947e22`, `1490ae6` | Generated mirror URLs and file-policy checks cover data-dependent redaction. The existing CLI, batch, and HTTP leak sweep checks the other historical export, review-anchor, provenance, lease, and secret routes with canaries. |
| `2ea5aa9`, `9f122b8` | Generated patch round trips, recipe arguments, and lease lifecycles exercise line endings, quoting, and lock release before deletion. |
| `abf527d` | Generated close order verifies that the final holder packs the store and preserves committed changes. The existing subprocess regression checks overlapping open and unpack. |
| `fb90e47`, `5ca7cca` | Generated bind addresses and environment contents cover DNS-free startup, private copy fallback, and the writable lower layer. The existing doctor test checks the degraded warning. |
| `5cf680a`, `f392d9e` | Generated inaccessible directories, Git starting branches, and S3 prefixes cover cleanup, explicit target selection, and bucket provisioning. The gVisor setup and toolchain selection have dedicated CI jobs. |
| `2a9cec6`, `f3b1078`, `87d614c` | Generated reclaim and rollback scenarios exercise runner ownership and atomic file changes. The existing platform scenarios still cover stale-run scheduling, orphan directories, GC write races, and overlay caller identity. |
| `a93f61a`, `8648218`, `e9ef81b` | Test or CI harness fixes for Windows cleanup, overlay expectations, and matrix paths. They remain checked by platform jobs and workflow validation. |

An exhaustive conversion of all historical failures to generated properties remains incomplete. The retained scenarios make platform and integration gaps visible separately from the generated checks.
