"""SMT checks over small specifications of Tri's transactions and tree views.

All paths, heads and contents are symbolic. The CLI properties exercise the
implementation behind these models. See docs/verification.md for assumptions.
"""

from __future__ import annotations

import unittest
from typing import NamedTuple

try:
    import z3
except ModuleNotFoundError as exc:
    if exc.name != "z3":
        raise
    raise unittest.SkipTest("install tri-vcs[verification] for invariant models") from None


PATH, CONTENT = z3.DeclareSort("Path"), z3.DeclareSort("Content")
CONTENT_MAP = z3.ArraySort(PATH, CONTENT)
PATH_SET = z3.ArraySort(PATH, z3.BoolSort())


def apply_edit(tree, writes, touched):
    path = z3.Const("edit_path", PATH)
    return z3.Lambda(path, z3.If(touched[path], writes[path], tree[path]))


class Workspace(NamedTuple):
    head: z3.ArithRef
    tree: z3.ArrayRef
    operations: z3.ArithRef
    events: z3.ArithRef


def commit(workspace, expected, new_head, tree, valid, saved):
    accepted = z3.And(workspace.head == expected, valid, saved)
    return Workspace(
        z3.If(accepted, new_head, workspace.head),
        z3.If(accepted, tree, workspace.tree),
        workspace.operations + z3.If(accepted, 1, 0),
        workspace.events + z3.If(accepted, 1, 0),
    )


def reverted_path(base, integrated, current):
    # Path-level three-way merge with input (integrated, current, base).
    conflict = z3.And(current != integrated, base != integrated, current != base)
    return z3.If(current == integrated, base, current), conflict


class InvariantModels(unittest.TestCase):
    def solver(self, *conditions):
        solver = z3.Solver()
        solver.set(timeout=5_000)
        solver.add(*conditions)
        return solver

    def prove(self, claim, *assumptions):
        solver = self.solver(*assumptions, z3.Not(claim))
        result = solver.check()
        self.assertEqual(result, z3.unsat, solver.model() if result == z3.sat else solver.reason_unknown())

    def test_batch_preserves_unedited_paths_and_is_last_write_wins(self):
        base, first, last = z3.Consts("base first last", CONTENT_MAP)
        a, b = z3.Consts("a b", PATH_SET)
        path = z3.Const("path", PATH)
        merged = apply_edit(apply_edit(base, first, a), last, b)[path]
        self.prove(merged == base[path], z3.Not(a[path]), z3.Not(b[path]))
        self.prove(merged == last[path], b[path])
        self.prove(merged == first[path], a[path], z3.Not(b[path]))

    def test_disjoint_edits_commute_for_every_path(self):
        base, first, last = z3.Consts("base first last", CONTENT_MAP)
        a, b = z3.Consts("a b", PATH_SET)
        path = z3.Const("path", PATH)
        forward = apply_edit(apply_edit(base, first, a), last, b)
        backward = apply_edit(apply_edit(base, last, b), first, a)
        self.prove(forward[path] == backward[path], z3.Not(z3.And(a[path], b[path])))

    def test_failed_or_stale_batches_leave_all_state_unchanged(self):
        head, requested, new_head, n, e = z3.Ints("head requested new_head n e")
        before, after = z3.Consts("before after", CONTENT_MAP)
        valid, saved = z3.Bools("valid saved")
        workspace = Workspace(head, before, n, e)
        committed = commit(workspace, requested, new_head, after, valid, saved)
        self.prove(z3.And(*(a == b for a, b in zip(committed, workspace))),
                   z3.Or(head != requested, z3.Not(valid), z3.Not(saved)))

    def test_first_commit_from_a_head_precludes_a_second_commit_from_it(self):
        head, next_head, losing_head, n, e = z3.Ints("head next_head losing_head n e")
        before, winner, loser = z3.Consts("before winner loser", CONTENT_MAP)
        workspace = Workspace(head, before, n, e)
        first = commit(workspace, head, next_head, winner, True, True)
        second = commit(first, head, losing_head, loser, True, True)
        self.prove(z3.And(second.head == next_head, second.tree == winner, second.operations == n + 1, second.events == e + 1), head != next_head)

    def test_revert_recovers_the_base_and_retains_a_disjoint_later_edit(self):
        base, a, b = z3.Consts("base a b", CONTENT)
        touched_a, touched_b = z3.Bools("touched_a touched_b")
        integrated = z3.If(touched_a, a, base)
        current = z3.If(touched_b, b, integrated)
        reverted, conflict = reverted_path(base, integrated, current)
        self.prove(z3.And(z3.Not(conflict), reverted == z3.If(touched_b, b, base)),
                   z3.Not(z3.And(touched_a, touched_b)))

        overlapping = self.solver(z3.Distinct(base, a, b), touched_a, touched_b, conflict)
        self.assertEqual(overlapping.check(), z3.sat)

    def test_visible_metadata_is_independent_of_hidden_contents(self):
        first, second = z3.Consts("first second", CONTENT_MAP)
        visible = z3.Const("visible", PATH_SET)
        omitted = z3.Const("omitted", CONTENT)
        path = z3.Const("path", PATH)
        first_view = z3.If(visible[path], first[path], omitted)
        second_view = z3.If(visible[path], second[path], omitted)
        self.prove(first_view == second_view, z3.Implies(visible[path], first[path] == second[path]))

    def test_gc_sweep_keeps_objects_live_at_mark_or_touched_since(self):
        live, exists, purged = z3.Bools("live exists purged")
        referenced, marked = z3.Ints("referenced marked")
        sweep = z3.And(exists, z3.Not(purged), z3.Not(live), referenced < marked)
        self.prove(z3.Not(sweep), z3.Or(live, referenced >= marked))
        # Wall-clock regressions break the time-based guard even when a writer
        # ran after mark. Model a candidate re-referenced with an earlier time.
        clock_regression = self.solver(sweep, referenced == 9, marked == 10)
        self.assertEqual(clock_regression.check(), z3.sat)

    def test_passing_candidate_does_not_alone_certify_target(self):
        candidate, target = z3.Consts("candidate target", CONTENT_MAP)
        checked_path = z3.Const("checked_path", PATH)
        required = z3.Const("required", CONTENT)
        self.prove(target[checked_path] == required, candidate == target, candidate[checked_path] == required)
        different = self.solver(candidate[checked_path] == required, target[checked_path] != required)
        self.assertEqual(different.check(), z3.sat)

    def test_an_approval_for_an_old_revision_cannot_approve_changed_code(self):
        old_base, old_head, new_base, new_head = z3.Ints("old_base old_head new_base new_head")
        previously_approved = z3.Bool("previously_approved")
        same_revision = z3.And(old_base == new_base, old_head == new_head)
        effective_approval = z3.And(previously_approved, same_revision)
        self.prove(z3.Not(effective_approval), z3.Not(same_revision))
        self.prove(effective_approval == previously_approved, same_revision)

    def test_an_expired_or_consumed_claim_cannot_accept_a_completion(self):
        claimed, correct_runner = z3.Bools("claimed correct_runner")
        accepted_at, retried_at, expires_at = z3.Ints("accepted_at retried_at expires_at")
        accepted = z3.And(claimed, correct_runner, accepted_at < expires_at)
        self.prove(z3.Not(accepted), accepted_at >= expires_at)
        still_claimed = z3.And(claimed, z3.Not(accepted))
        second_accepts = z3.And(still_claimed, correct_runner, retried_at < expires_at)
        self.prove(z3.Not(second_accepts), accepted)

    def test_a_prefix_collision_can_arise_from_two_valid_trees(self):
        first_file, first_child, second_file, second_child = z3.Bools("first_file first_child second_file second_child")
        first_valid = z3.Not(z3.And(first_file, first_child))
        second_valid = z3.Not(z3.And(second_file, second_child))
        union_collides = z3.And(z3.Or(first_file, second_file), z3.Or(first_child, second_child))
        solver = self.solver(first_valid, second_valid, first_file, second_child, union_collides)
        self.assertEqual(solver.check(), z3.sat)
