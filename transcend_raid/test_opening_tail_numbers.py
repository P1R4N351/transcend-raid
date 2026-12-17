#!/usr/bin/env python3
"""A zone opening that replaces a tail partition under another partition number, interrupted.

d0 has a free partition number below its tail partition, and the zone opens on only part of that tail. The opening
deletes the tail partition (number 3) and creates the zone's partition under the lowest free number (2). The saved
tail still named partition 3 until the opening finished, so a run that stopped in between left a state the tool could
not load ("partition ('d0', 3) absent from saved drive records"), and the add or replace could never be finished.
The tail is now pruned in the save that records the drive's new table.
"""
from __future__ import annotations

import copy
import unittest
from contextlib import ExitStack
from unittest import mock

import test_resumable_steps as rs
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind

MIB = rs.MIB
POOL = rs.POOL
ZONE = (132 * MIB, 64 * MIB)
TAIL = (132 * MIB, 128 * MIB)


def pool_state():
    """d0: partition 1 in zone 0, number 2 free, partition 3 an unattached tail twice the size of the zone to open.
    d2 is the disk of a pending add; its partition 2 is the opening zone's slice. The journal is in the state, as the
    add keeps it."""
    d0 = {"drive_id": "d0", "path": "/dev/loop1", "status": "online", "size_bytes": 400 * MIB, "partitions": [
        {"part_num": 1, "part_path": "/dev/loop1p1", "partuuid": "g1", "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "zone_idx": 0},
        {"part_num": 3, "part_path": "/dev/loop1p3", "partuuid": "g3", "start_byte": TAIL[0], "span_bytes": TAIL[1], "zone_idx": None}]}
    d2 = {"drive_id": "d2", "path": "/dev/loop3", "status": "online", "size_bytes": 400 * MIB, "partitions": [
        {"part_num": 2, "part_path": "/dev/loop3p2", "partuuid": "n2", "start_byte": ZONE[0], "span_bytes": ZONE[1], "zone_idx": None}]}
    step = {"kind": "unlock", "zone_idx": 5, "part_num": 2, "start_byte": ZONE[0], "span_bytes": ZONE[1], "member_ids": ["d0", "d2"]}
    journal = {"kind": "add", "old_id": None, "new_id": "d2", "previous_ids": [], "target": {"path": "/dev/loop3"},
               "slices": [list(ZONE)], "partuuids": ["n2"], "steps": [step], "done": [], "partitioned": True, "new_tails": []}
    tail = {"drive_id": "d0", "start_byte": TAIL[0], "span_bytes": TAIL[1], "part_num": 3, "part_path": "/dev/loop1p3"}
    return {"pool": POOL, "mountpoint": rs.MNT, "redundancy": "sdr", "zones": [], "drives": [d0, d2], "pending_add": journal,
            "unprotected_tails": [tail]}


class World:
    def __init__(self):
        self.kernel = rs.Kernel(zone0=False)
        self.kernel.tables = {"/dev/loop1": {"/dev/loop1p1": "g1", "/dev/loop1p3": "g3"}, "/dev/loop3": {"/dev/loop3p2": "n2"}}
        self.saves = []

    def inventory(self, state):
        return [{"path": node, "pkname": drive["path"], "type": "part",
                 "partlabel": f"{POOL}_{drive['drive_id']}_p{node.rsplit('p', 1)[1]}"}
                for drive in state["drives"] for node in sorted(self.kernel.view(drive["path"]))]

    def open(self, state):
        helpers = {"save_state": lambda *_: self.saves.append(copy.deepcopy(state)),
                   "ensure_tail_partition": ops._ensure_tail_partition, "active_md_members": self.kernel.active}
        journal = state["pending_add"]
        with ExitStack() as stack:
            self.kernel.patches(stack)
            stack.enter_context(mock.patch.object(ext, "_slot_step"))
            ext._unlock_step(state=state, step=journal["steps"][0], journal=journal, new_part="/dev/loop3p2", state_dir="/tmp",
                             pool=POOL, helpers=helpers, online={})

    def load(self):
        """The last saved state, with its paths refreshed from the partitions the kernel shows, as every command
        loads it."""
        state = copy.deepcopy(self.saves[-1])
        with mock.patch.object(rebind, "_partition_inventory", lambda: self.inventory(state)):
            rebind.refresh_device_paths(state, True, strict_unlabeled=False)
        return state


class OpeningTailNumberTests(unittest.TestCase):
    def test_the_zone_takes_the_free_number_below_the_tail_it_replaces(self):
        plan = ext.plan_tail(pool_state()["drives"][0], *ZONE)
        self.assertEqual((plan["part_num"], plan["delete"]), (2, [[3, "g3"]]))

    def test_an_uninterrupted_opening_leaves_the_rest_of_the_tail_unpartitioned(self):
        world, state = World(), pool_state()
        world.open(state)
        self.assertEqual([(t["drive_id"], t["start_byte"], t["span_bytes"], t["part_num"]) for t in state["unprotected_tails"]],
                         [("d0", 196 * MIB, 64 * MIB, None)])
        self.assertEqual([(p["part_num"], p["start_byte"], p["span_bytes"]) for p in state["drives"][0]["partitions"]],
                         [(1, 4 * MIB, 64 * MIB), (2, *ZONE)])
        self.assertIn(rs.OpeningTests.MD5, world.kernel.used)

    def test_the_state_saved_after_any_command_loads_and_the_rerun_finishes(self):
        whole = World()
        whole.open(pool_state())
        total = len(whole.kernel.commands)
        self.assertGreaterEqual(total, 6)
        for nth in range(1, total + 1):
            with self.subTest(killed_after=nth):
                world, state = World(), pool_state()
                world.kernel.kill_after(nth)
                with self.assertRaises(rs.Killed):
                    world.open(state)
                world.kernel.kill = None
                loaded = world.load()
                for tail in loaded["unprotected_tails"]:
                    numbers = [p["part_num"] for p in loaded["drives"][0]["partitions"]]
                    self.assertTrue(tail["part_num"] is None or tail["part_num"] in numbers, "a saved tail names a saved partition")
                world.open(loaded)
                self.assertEqual([(t["drive_id"], t["start_byte"], t["span_bytes"], t["part_num"]) for t in loaded["unprotected_tails"]],
                                 [("d0", 196 * MIB, 64 * MIB, None)])
                table = world.kernel.tables["/dev/loop1"]
                self.assertEqual(sorted(table), ["/dev/loop1p1", "/dev/loop1p2"])
                self.assertEqual(world.kernel.view("/dev/loop1"), table, "the kernel shows the table")
                self.assertEqual(len([c for c in world.kernel.commands if c[:2] == ["sfdisk", "--delete"]]), 1)
                self.assertIn(rs.OpeningTests.MD5, world.kernel.used)
                [zone] = loaded["zones"]
                self.assertEqual([(m["drive_id"], m["part_num"]) for m in zone["members"]], [("d0", 2), ("d2", 2)])

    def test_a_journal_whose_tables_an_earlier_version_saved_still_releases_its_tail(self):
        """Before this change the tail was pruned only once the zone had opened. A journal that such a version left in
        phase "partitioned" still names the whole tail; here the zone's partition took the tail's own number, so that
        state loads. Finishing it must leave only what the zone did not take."""
        world, state = World(), pool_state()
        d0 = state["drives"][0]
        d0["partitions"][1] = {"part_num": 2, "part_path": "/dev/loop1p2", "partuuid": "t2", "start_byte": ZONE[0],
                               "span_bytes": ZONE[1], "zone_idx": None}
        state["unprotected_tails"][0].update(part_num=2, part_path="/dev/loop1p2")
        world.kernel.tables["/dev/loop1"] = {"/dev/loop1p1": "g1", "/dev/loop1p2": "t2"}
        state["pending_add"]["steps"][0]["open"] = {"phase": "partitioned", "new_id": "d2", "md_uuid": "0000000b:00000000:00000000:00000000",
                                                    "tails": {"d0": {"part_num": 2, "partuuid": "t2", "delete": [[2, "g2"]]}}}
        world.saves.append(copy.deepcopy(state))
        loaded = world.load()
        self.assertEqual([(t["start_byte"], t["span_bytes"], t["part_num"]) for t in loaded["unprotected_tails"]], [(*TAIL, 2)])
        world.open(loaded)
        self.assertEqual([(t["drive_id"], t["start_byte"], t["span_bytes"], t["part_num"]) for t in loaded["unprotected_tails"]],
                         [("d0", 196 * MIB, 64 * MIB, None)])
        self.assertEqual([c for c in world.kernel.commands if c[0] == "sfdisk"], [], "the tables were already written")
        self.assertIn(rs.OpeningTests.MD5, world.kernel.used)


if __name__ == "__main__":
    unittest.main()
