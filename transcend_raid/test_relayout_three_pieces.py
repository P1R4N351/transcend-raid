#!/usr/bin/env python3
"""A zone that two drives end inside, at different offsets, is split into three pieces in one relayout.

Zone 1 spans 68 to 196 MiB on d0 and d1. d2 ends at 132 MiB and d3 at 164 MiB, so the split cuts at both ends: the
lowest piece gains d2 and d3, the middle one gains d3, the top one stays on d0 and d1. The same fake kernel as
test_relayout_run.py; the split is killed after every command and run again.
"""
from __future__ import annotations

import tempfile
import unittest
from unittest import mock

import test_relayout_run as base
import transcend_math as tm
import transcend_relayout as planner
from transcend_sys import part_path

MIB = base.MIB
KEY = base.KEY
md = base.md


def pool_state():
    """test_relayout_run's pool with a fourth drive, d3, that ends at 164 MiB and is in zone 0. Valid only while
    ThreePieceSplitTests.setUp has given the fake a fourth disk."""
    assert "d3" in base.DISK, "the fake has four disks only inside these tests"
    state = base.pool_state()
    d3 = {"drive_id": "d3", "path": base.DISK["d3"], "size_bytes": 164 * MIB + tm.GPT_TAIL_BYTES, "serial": "s-d3",
          "status": "online", "partitions": [base.part("d3", 1, base.Z0, 0)]}
    state["drives"].append(d3)
    zone0 = state["zones"][0]
    zone0["members"].append({"drive_id": "d3", "part_path": part_path(base.DISK["d3"], 1), "part_num": 1})
    zone0.update(raid_devices=4, usable_bytes=tm.compute_zone_usable(base.Z0[1], "raid5", 4))
    state["unprotected_tails"].append({"drive_id": "d3", "start_byte": 68 * MIB, "span_bytes": 96 * MIB, "part_num": None,
                                       "part_path": None})
    return state


class ThreePieceSplitTests(base.SplitCase):
    def setUp(self):
        super().setUp()
        disks = mock.patch.dict(base.DISK, {"d3": "/dev/loop4"})
        disks.start()
        self.addCleanup(disks.stop)

    def world(self):
        return base.World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))

    def test_the_plan_cuts_at_both_drive_ends(self):
        plan = planner.next_split(pool_state())
        self.assertEqual([(p["start_byte"] // MIB, p["span_bytes"] // MIB, p["member_ids"]) for p in plan["pieces"]],
                         [(68, 64, ["d0", "d1", "d2", "d3"]), (132, 32, ["d0", "d1", "d3"]), (164, 32, ["d0", "d1"])])

    def test_the_split_leaves_three_zones_each_with_the_drives_that_reach_it(self):
        world = self.world()
        done = world.relayout()["relayout_done"]
        state = self.assert_consistent(world)
        self.assertEqual(done, {"zone_idx": 1, "pieces": [2, 3, 4]})
        self.assertEqual([(z[0], z[1] // MIB, z[2] // MIB, z[3], z[6]) for z in base.shape(state)["zones"][1:]], [
            (2, 68, 64, "raid5", [("d0", 2), ("d1", 2), ("d2", 2), ("d3", 2)]),
            (3, 132, 32, "raid5", [("d0", 3), ("d1", 3), ("d3", 3)]),
            (4, 164, 32, "raid1", [("d0", 4), ("d1", 4)])])
        self.assertEqual(state["unprotected_tails"], [])
        self.assertEqual(state["next_zone_idx"], 5)
        gained = sum(z["usable_bytes"] for z in state["zones"]) - sum(z["usable_bytes"] for z in pool_state()["zones"])
        self.assertEqual(gained, planner.next_split(pool_state())["gain_bytes"])
        member = [(1, base.Z0[0], base.Z0[1], 0), (2, 68 * MIB, 64 * MIB, 2), (3, 132 * MIB, 32 * MIB, 3), (4, 164 * MIB, 32 * MIB, 4)]
        self.assertEqual(base.shape(state)["partitions"], {"d0": member, "d1": member, "d2": member[:2], "d3": member[:3]})

    def test_every_save_of_an_uninterrupted_split_lists_exactly_the_btrfs_devices(self):
        world = self.world()
        world.relayout()
        self.assertGreater(len(world.saves), 15)
        for state, used, count in world.saves:
            with self.subTest(commands_before_the_save=count):
                self.assertEqual({z["md_path"] for z in state["zones"]}, used)
        added = [count for state, used, count in world.saves if len(used) > len(world.saves[0][1]) - 1]
        self.assertEqual(len({len(used) for _state, used, _count in world.saves}), 4, "two, then three, four and five zones")
        self.assertTrue(added)

    def test_a_three_piece_split_killed_after_any_command_finishes_on_a_rerun(self):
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
