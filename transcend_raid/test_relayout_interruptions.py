#!/usr/bin/env python3
"""Two interruptions that wedged a pending zone split.

1. A member of the evacuated zone fails, or is detached, while that zone's array is still assembled. md keeps the
   member's slice in the array until the array is stopped, so the array is no longer made of the present slices alone.
   reprotect has by then marked the drive as failed or removed, and must still stop that array and finish the split.
2. A joining drive carries two unattached slices under the lowest piece, and the next piece takes the number of one of
   them. A run killed after that piece's table change must still finish.

The same fake kernel as test_relayout_run.py.
"""
from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

import test_relayout_run as base
import test_relayout_three_pieces as three
import transcend_ops as ops
import transcend_relayout as planner
import transcend_relayout_run as run
from transcend_sys import TranscendSysError, part_path

MIB = base.MIB
KEY = base.KEY
md = base.md
D0_OLD, D1_OLD = "/dev/loop1p2", "/dev/loop2p2"
REFUSAL = "holds a slice of the evacuated zone 1 and is not that zone's array"


class Settled(Exception):
    """Raised right after reprotect has dealt with the pending split."""


def reprotect_until_settled(world):
    """cmd_reprotect up to the end of the pending split. Its repair of the other zones is not part of these tests.
    Returns the saved state and the drive statuses that the run itself goes on with."""
    real, running = run.settle, {}

    def settle(state, helpers, save):
        real(state, helpers, save)
        running.update({d["drive_id"]: d["status"] for d in state["drives"]})
        raise Settled

    with ExitStack() as stack:
        world.patches(stack)
        stack.enter_context(mock.patch.object(run, "settle", settle))
        try:
            ops.cmd_reprotect(pool=base.POOL, state_dir=world.tmp, loop_only=True)
        except Settled:
            return world.load(), running
    raise AssertionError("reprotect did not reach the pending split")


def fail_attached(world, did):
    """The drive stays attached; md marks its slices faulty in every array and keeps them listed."""
    for array in world.arrays.values():
        for path in array["members"]:
            if path.startswith(base.DISK[did] + "p"):
                array["members"][path] = "faulty"


def detach_held(world, did):
    """The disk is detached. md has dropped its slices from the arrays Btrfs uses; an array that Btrfs no longer
    uses, which nothing looks after, still lists its slice."""
    world.attached.discard(base.DISK[did])
    for name, array in world.arrays.items():
        if name in world.used:
            array["members"] = {p: r for p, r in array["members"].items() if not p.startswith(base.DISK[did] + "p")}


class GoneMemberTests(base.SplitCase):
    """The evacuated zone's array still lists the slice of a member that has failed or left."""

    def paused(self, saved):
        """Btrfs has let zone 1 go and its array is still assembled. With `saved` the evacuation is recorded."""
        world = self.world()
        self.assertTrue(world.killed(1))
        if saved:
            with mock.patch.object(world, "stop", side_effect=base.Killed(["before", "the", "stop"])):
                with self.assertRaises(base.Killed):
                    world.relayout()
        self.assertEqual(world.load()[KEY]["phase"], "evacuated" if saved else "planned")
        self.assertEqual(set(world.arrays[md(1)]["members"]), {D0_OLD, D1_OLD})
        self.assertNotIn(md(1), world.used)
        return world

    def assert_finished_without_d1(self, world, settled, status):
        state, running = settled
        self.assertIsNone(state.get(KEY))
        self.assertEqual(running, {"d0": "online", "d1": status, "d2": "online"})
        # Zone 0 still lists d1. Its loss is saved when reprotect has repaired zone 0 too: an absence that passes before
        # then must not retire the drive.
        self.assertEqual([d["status"] for d in state["drives"]], ["online"] * 3)
        self.assertIn(["mdadm", "--stop", md(1)], world.commands)
        self.assertNotIn(md(1), world.arrays)
        self.assertEqual([(z["zone_idx"], z["raid_level"], [m["drive_id"] for m in z["members"]]) for z in state["zones"][1:]],
                         [(2, "raid1", ["d0", "d2"])], "the lower piece is built from the two drives that are left")
        self.assertIn(("d0", 132 * MIB, 64 * MIB, 3), base.shape(state)["tails"], "the upper piece has one drive left")
        self.assertEqual(world.used, {z["md_path"] for z in state["zones"]})
        self.assertEqual(world.signed.get(D1_OLD), "uuid-z1", "the slice of the drive that is gone is not written")
        self.assertEqual(world.tables["/dev/loop2"], {"/dev/loop2p1": "guid-d1-1", D1_OLD: "guid-d1-2"})
        self.assertEqual([c for c in world.commands if "/dev/loop2" in c or D1_OLD in c], [], "no command names that drive")

    def test_a_member_that_failed_while_attached_does_not_keep_the_split_from_finishing(self):
        for saved in (False, True):
            with self.subTest(evacuation_saved=saved):
                world = self.paused(saved)
                fail_attached(world, "d1")
                self.assert_finished_without_d1(world, reprotect_until_settled(world), "failed")

    def test_a_member_that_was_detached_while_the_old_array_held_its_slice_does_not_either(self):
        for saved in (False, True):
            with self.subTest(evacuation_saved=saved):
                world = self.paused(saved)
                detach_held(world, "d1")
                self.assertIn(D1_OLD, world.arrays[md(1)]["members"])
                self.assert_finished_without_d1(world, reprotect_until_settled(world), "removed")

    def assert_refused(self, world):
        """reprotect stops before anything is stopped or cleared, and the split stays pending."""
        before = len(world.commands)
        with ExitStack() as stack:
            world.patches(stack)
            with self.assertRaisesRegex(TranscendSysError, REFUSAL):
                ops.cmd_reprotect(pool=base.POOL, state_dir=world.tmp, loop_only=True)
        self.assertEqual(world.commands[before:], [])
        self.assertEqual(world.load()[KEY]["phase"], "evacuated")
        self.assertIn(md(1), world.arrays)

    def test_an_array_of_another_uuid_with_the_gone_members_slice_is_not_stopped(self):
        world = self.paused(True)
        fail_attached(world, "d1")
        world.arrays[md(1)]["uuid"] = "uuid-foreign"
        self.assert_refused(world)

    def test_an_array_whose_uuid_cannot_be_read_is_not_stopped(self):
        world = self.paused(True)
        fail_attached(world, "d1")
        helpers = world.helpers

        def unreadable():
            def refuse(operation, path):
                raise TranscendSysError(f"cannot verify md UUID at {path}")
            return dict(helpers(), array_uuid=refuse)

        with mock.patch.object(world, "helpers", unreadable):
            self.assert_refused(world)

    def test_a_stranger_beside_the_gone_members_slice_stops_the_clear(self):
        world = self.paused(True)
        fail_attached(world, "d1")
        world.arrays[md(1)]["members"]["/dev/loop9p1"] = "in_sync"
        self.assert_refused(world)

    def test_the_slice_of_a_member_that_is_present_is_never_taken_for_a_gone_ones(self):
        """d2 is not a member of zone 1. Its slice in that zone's array is a stranger also when d2 has failed."""
        world = self.paused(True)
        fail_attached(world, "d2")
        world.arrays[md(1)]["members"]["/dev/loop3p1"] = "faulty"
        self.assert_refused(world)

    def test_an_old_array_that_something_else_is_built_on_is_not_stopped(self):
        world = self.paused(True)
        world.arrays["/dev/md/above"] = world.array("uuid-above", "raid1", [md(1)])
        with self.assertRaisesRegex(TranscendSysError, REFUSAL):
            world.relayout()
        self.assertNotIn(["mdadm", "--stop", md(1)], world.commands)
        self.assertEqual(world.load()[KEY]["phase"], "evacuated")


def two_slice_state():
    """The three-piece pool, with d3's space above zone 0 held by two unattached partitions: 68 to 100 MiB as number
    2 and 100 to 164 MiB as number 3. The lowest piece replaces both, and the middle piece then takes number 3."""
    state = three.pool_state()
    d3 = state["drives"][3]
    assert d3["drive_id"] == "d3" and len(d3["partitions"]) == 1, "d3 has only its zone 0 slice so far"
    low, high = (68 * MIB, 32 * MIB), (100 * MIB, 64 * MIB)
    d3["partitions"] += [base.part("d3", 2, low, None), base.part("d3", 3, high, None)]
    state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] != "d3"]
    state["unprotected_tails"] += [
        {"drive_id": "d3", "start_byte": extent[0], "span_bytes": extent[1], "part_num": num,
         "part_path": part_path(base.DISK["d3"], num)} for num, extent in ((2, low), (3, high))]
    return state


class ReusedNumberTests(base.SplitCase):
    """A later piece takes a partition number that an earlier piece of the same drive deleted."""

    def setUp(self):
        super().setUp()
        disks = mock.patch.dict(base.DISK, {"d3": "/dev/loop4"})
        disks.start()
        self.addCleanup(disks.stop)

    def world(self):
        return base.World(two_slice_state(), tempfile.mkdtemp(dir=self.dir.name))

    def test_the_middle_piece_is_planned_under_a_number_the_lowest_piece_deletes(self):
        self.assertEqual([(p["start_byte"] // MIB, p["member_ids"]) for p in planner.next_split(two_slice_state())["pieces"]],
                         [(68, ["d0", "d1", "d2", "d3"]), (132, ["d0", "d1", "d3"]), (164, ["d0", "d1"])])
        world = self.world()
        self.assertTrue(world.killed(1))
        low, middle = [p["slots"]["d3"] for p in world.load()[KEY]["pieces"][:2]]
        self.assertEqual(sorted(num for num, _guid in low["delete"]), [2, 3])
        self.assertEqual((low["part_num"], middle["part_num"], middle["delete"]), (2, 3, []))

    def test_the_split_ends_with_every_drive_in_the_pieces_it_reaches(self):
        world = self.world()
        world.relayout()
        state = self.assert_consistent(world)
        member = [(1, base.Z0[0], base.Z0[1], 0), (2, 68 * MIB, 64 * MIB, 2), (3, 132 * MIB, 32 * MIB, 3), (4, 164 * MIB, 32 * MIB, 4)]
        self.assertEqual(base.shape(state)["partitions"], {"d0": member, "d1": member, "d2": member[:2], "d3": member[:3]})
        self.assertEqual(state["unprotected_tails"], [])

    def test_each_partition_is_saved_before_the_next_table_change(self):
        world = self.world()
        world.relayout()
        changes = [n for n, c in enumerate(world.commands, start=1) if c[:2] in (["sfdisk", "--delete"], ["sfdisk", "--append"])]
        appends = [n for n, c in enumerate(world.commands, start=1) if c[:2] == ["sfdisk", "--append"]]
        self.assertEqual(len(appends), 9, "three pieces on d0, three on d1, one on d2 and two on d3")
        counts = [count for _state, _used, count in world.saves]
        for done in appends:
            following = next((n for n in changes if n > done), len(world.commands) + 1)
            with self.subTest(append_at=done, next_change_at=following):
                self.assertTrue(any(done <= count < following for count in counts),
                                "the new partition is saved before the next deletion or addition")

    def test_a_split_killed_after_any_command_finishes_on_a_rerun(self):
        whole = self.world()
        whole.relayout()
        expected, total = base.shape(self.assert_consistent(whole)), len(whole.commands)
        self.assertGreater(total, 40)
        for boot in (None, "auto", "data-only"):
            for nth in range(1, total + 1):
                with self.subTest(boot=boot, killed_after=nth):
                    world = self.world()
                    self.assertTrue(world.killed(nth))
                    if boot:
                        world.power_cycle(auto=(boot == "auto"))
                    world.relayout()
                    self.assertEqual(base.shape(self.assert_consistent(world)), expected)
                    adds = [c[-2] for c in world.commands if c[:3] == ["btrfs", "device", "add"]]
                    self.assertEqual(sorted(adds), [md(2), md(3), md(4)], "each piece is added to Btrfs once")
                    for verb in ("--delete", "--append"):
                        ran = sorted(c[2:] for c in world.commands if c[:2] == ["sfdisk", verb])
                        self.assertEqual(ran, sorted(c[2:] for c in whole.commands if c[:2] == ["sfdisk", verb]))


if __name__ == "__main__":
    unittest.main()
