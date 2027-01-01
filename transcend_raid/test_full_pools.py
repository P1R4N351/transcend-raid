#!/usr/bin/env python3
"""A nearly full pool that survives two failures, and has zones on three drives: mdadm cannot turn such a mirror into the RAID6 that a fourth drive needs, so the
zone has to be emptied. add and replace say how much has to be deleted, and go on when that is done. The model knows how much data the pool holds."""
from __future__ import annotations

import itertools
import json
import re
import unittest
from unittest import mock

import test_drive_lost_meanwhile as lost
import test_reprotect_restart as restart
import transcend_ops as ops
from test_drive_lost_meanwhile import MIB, NEW, OTHER, lists, pool_state, zone_path
from transcend_sys import TranscendSysError

CHAINS = 100
ASKS = re.compile(r"^zone (\d+) has to be emptied before it can take a fourth drive, because mdadm cannot turn a mirror of three into a RAID6\. The pool is too full for "
                  r"that\. Delete files or move them away until (\d+) MiB more are free, then run (add|replace) again(\. Until it has ended, the pool takes no other change)?$")


class Pool(lost.Machine):
    """`data`: what the pool holds. Btrfs can empty a zone when that fits in the other zones, less `reserve`, which the estimate does not know. Whoever runs a
    command deletes as much as it asks for, and runs it again."""

    def __init__(self, state, data, reserve=0, late=False):
        super().__init__(state, full=False, late=late)
        self.data, self.reserve, self.asked, self.deleted = data, reserve, [], 0

    def room(self, md):
        array = self.arrays[md]
        return ops.compute_zone_usable(64 * MIB, array["level"], array["raid_disks"])

    def usage(self, _mnt):
        size = sum(map(self.room, self.used))
        return {"used_bytes": self.data, "device_size_bytes": size, "free_est_bytes": size - self.data}

    def run(self, argv, check=True, **kw):
        if argv[:3] == ["btrfs", "filesystem", "sync"]:  # the next commit gives back what was deleted
            assert kw.get("timeout", 0) > 3600, "a busy pool needs time for that"
            self.data, self.deleted = self.data - self.deleted, 0
        return super().run(argv, check=check, **kw)

    def evacuate(self, device, mountpoint):
        self.enospc = "kept" if self.data > sum(map(self.room, self.used - {device})) - self.reserve else None
        super().evacuate(device, mountpoint)

    def command(self, *words):
        for _ in range(3):
            try:
                return super().command(*words)
            except TranscendSysError as error:
                asks = ASKS.match(str(error))
                if not asks:
                    raise
                assert (asks[3], bool(asks[4])) == (words[0], bool(self.state.get("pending_add") or self.state.get("pending_replace"))), error
                self.asked.append((int(asks[1]), int(asks[2])))
                self.deleted += int(asks[2]) * MIB
        raise AssertionError(f"it asks again and again: {self.asked}")

    def stopped_at(self, point, *words):
        stopped = super().stopped_at(point, *words)
        if not (self.state.get("pending_add") or self.state.get("pending_replace")):
            self.nothing_new = True  # it has only looked how full the pool is
        return stopped

    def refusal(self, *words):
        """What the command says, when nobody deletes anything."""
        try:
            super().command(*words)
        except TranscendSysError as error:
            return str(error)
        return None


class FullPoolTests(lost.Histories, unittest.TestCase):
    LAYOUTS = {"equal": ("ddr", {"d0": 2, "d1": 2, "d2": 2}), "one smaller": ("ddr", {"d0": 1, "d1": 2, "d2": 2, "d3": 2}),
               "room above": ("ddr", {"d0": 1, "d1": 2, "d2": 3, "d3": 3}), "above three": ("ddr", {"d0": 1, "d1": 2, "d2": 2}),
               "recovered": ("ddr", {"d0": 1, "d1": 2, "d2": 2, "d3": 2}, 9, True), "a single zone": ("ddr", {"d0": 1, "d1": 1, "d2": 1})}
    UNFIT = ("a single zone",)
    complete = {}

    def how_full(self, rnd, level):
        return rnd.choice([.5, .8, .96, .99])

    def machine(self, layout, full, late=False, reserve=0):
        """`full`: to this share, or not at all."""
        pool = Pool(pool_state(*self.LAYOUTS[layout]), 0, reserve, late)
        pool.data = int(pool.usage(None)["device_size_bytes"] * full)
        return pool

    def test_add_is_refused_before_it_changes_anything(self):
        pool = self.machine("equal", 0.99)
        before = json.dumps([pool.saved, pool.tables, pool.arrays])
        self.assertRegex(pool.refusal("add", NEW), "^zone 0 has to be emptied .* then run add again$")
        self.assertEqual((json.dumps([pool.saved, pool.tables, pool.arrays]), pool.commands), (before, [["btrfs", "filesystem", "sync", lost.rs.MNT]]))
        pool.command("add", NEW)
        self.assert_right(pool, [], ())
        self.assertEqual([idx for idx, _ in pool.asked], [0])

    def test_nor_is_it_refused_because_of_a_later_zone(self):
        """The first one grows where it is and gives room, which can be enough."""
        for full, asked in ((0.8, []), (0.99, [1])):
            pool = self.machine("recovered", full)
            pool.command("add", NEW)
            self.assert_right(pool, [], (full,))
            self.assertEqual([idx for idx, _ in pool.asked], asked)

    def test_a_replace_first_gives_the_new_disk_the_old_drives_places(self):
        """A failing drive can be replaced however full the pool is."""
        for layout in ("one smaller", "recovered"):
            with self.subTest(layout):
                pool = self.machine(layout, 0.99)
                for _ in range(2):
                    self.assertRegex(pool.refusal("replace", "d0", NEW), "^zone 1 has to be emptied .* then run replace again. Until it has ended, the pool takes no other change$")
                self.assertTrue(pool.state["pending_replace"])
                self.assertFalse(lists(pool.state, "d0"))
                for zone in pool.state["zones"]:
                    self.assertEqual(pool.in_sync(zone["md_path"]), {member["part_path"] for member in zone["members"]})
                pool.command("replace", "d0", NEW)
                self.assert_right(pool, [], (layout,))
                self.assertEqual(len(pool.asked), 1)

    def test_a_zone_that_is_opened_gives_the_room(self):
        for layout, words in (("room above", ("replace", "d0")), ("room above", ("add",)), ("above three", ("add",))):
            with self.subTest(layout, words=words):
                pool = self.machine(layout, 0.96)
                pool.command(*words, NEW)
                self.assert_right(pool, [], (layout, words))
                self.assertEqual(pool.asked, [])

    def test_what_it_asks_for_is_enough_and_needed(self):
        for layout, words in (("equal", ("add",)), ("one smaller", ("replace", "d0")), ("one smaller", ("add",))):
            for percent in range(40, 101, 3):
                with self.subTest(layout, words=words, percent=percent):
                    pool = self.machine(layout, percent / 100)
                    said = pool.refusal(*words, NEW)
                    if said:
                        zone, missing = (int(number) for number in ASKS.match(said).groups()[:2])
                        self.assertGreater(missing, 0)
                        pool.data -= (missing - 1) * MIB
                        self.assertEqual(ASKS.match(pool.refusal(*words, NEW)).groups()[:2], (str(zone), "1"))
                        pool.data -= MIB
                        self.assertIsNone(pool.refusal(*words, NEW), "the other zones have more room then")
                    self.assert_right(pool, [], (layout, words, percent))

    def test_it_is_tried_with_little_room_to_spare(self):
        pool = self.machine("equal", 0.485)  # the other zone is full to 97 % then
        self.assertIsNone(pool.refusal("add", NEW))
        self.assertIsNotNone(self.machine("equal", 0.49).refusal("add", NEW))

    def test_btrfs_runs_out_of_space_all_the_same(self):
        """The estimate was wrong. The zone stays as it is, and it is tried again."""
        for layout, idx, reserve in (("equal", 0, 40), ("recovered", 1, 120)):
            with self.subTest(layout):
                pool = self.machine(layout, 0.4, reserve=reserve * MIB)
                said = [ASKS.match(pool.refusal("add", NEW)) for _ in range(2)]
                self.assertEqual([(int(asks[1]), int(asks[2]) >= 6) for asks in said], [(idx, True)] * 2)
                [step] = [step for step in pool.state["pending_add"]["steps"] if step["zone_idx"] == idx]
                self.assertEqual((step["widen"]["path"], step["widen"]["phase"]), ("recreate", "decided"))
                self.assertEqual(pool.arrays[zone_path(idx)], pool.array(f"old-{idx}", "raid1", [f"/dev/loop{n + (layout != 'equal')}p{idx + 1}" for n in (1, 2, 3)]))
                pool.reserve = 0
                self.assertIsNone(pool.refusal("add", NEW))
                self.assert_right(pool, [], (layout,))

    def test_it_asks_for_a_good_margin_then(self):
        """The other zones hold 936 MiB, and are to be full to 90 % at most."""
        zone = {"zone_idx": 4, "raid_level": "raid1", "raid_devices": 3, "usable_bytes": 64 * MIB}
        for used, missing in ((900, 58), (800, 7)):
            usage = {"device_size_bytes": 1000 * MIB, "used_bytes": used * MIB, "free_est_bytes": (1000 - used) * MIB}
            error = TranscendSysError("command failed (rc=1): btrfs device remove\nstderr: ERROR: error removing device: No space left on device")
            with mock.patch.object(ops, "evacuate_btrfs_device", side_effect=error), mock.patch.object(ops, "btrfs_usage", return_value=usage), \
                    self.assertRaisesRegex(TranscendSysError, f"^zone 4 has to be emptied .* until {missing} MiB more are free, then run add again$"):
                ops._evacuate_for_widen({}, zone, "/dev/md4", "/mnt", None)

    def test_an_earlier_version_planned_what_mdadm_refuses(self):
        """Its add or replace ended with an error at every attempt."""
        for layout, disk in (("equal", NEW), ("equal", OTHER), ("recovered", NEW), ("recovered", OTHER)):
            with self.subTest(layout, disk=disk):
                pool = self.machine(layout, 0.2)
                with mock.patch.object(ops, "_grows_in_place", return_value=True), mock.patch.object(ops, "_bytes_to_free", return_value=1):
                    self.assertEqual(pool.refusal("add", NEW), "mdadm: Can only convert a 2-device array to RAID5")
                [step] = [step for step in pool.state["pending_add"]["steps"] if step.get("widen", {}).get("phase") == "decided"]
                self.assertEqual(step["widen"]["path"], "grow")
                self.assertIsNone(pool.refusal("add", disk))
                self.assert_right(pool, [], (layout, disk))

    def test_there_is_no_other_zone(self):
        pool = self.machine("a single zone", 0)
        before = pool.saved
        self.assertEqual(pool.refusal("add", NEW), "zone 0 cannot take a fourth drive: mdadm cannot turn a mirror of three into a RAID6, and the pool has no other "
                                                   "zone that could take its data")
        self.assertEqual((pool.saved, pool.commands), (before, []))

    def test_it_is_killed_and_goes_on(self):
        for layout, words in (("equal", ("add",)), ("one smaller", ("replace", "d0")), ("room above", ("replace", "d0")), ("recovered", ("replace", "d0"))):
            for disk in (NEW, OTHER):
                self.histories(layout, [], commands=(words,), full=0.99, disk=disk)

    def test_chains(self):
        for seed, works_on, cable in itertools.product(range(CHAINS), (False, True), (False, True)):
            with self.subTest(seed, works_on=works_on, cable=cable):
                self.chain(seed, works_on, cable)

    def test_the_new_disk_was_away_for_a_moment(self):
        for layout, words, start in (("equal", ("add",), None), ("one smaller", ("replace", "d0"), "soon"), ("room above", ("replace", "d0"), "late")):
            points = next(n for n in range(1, 160) if not self.away(layout, words, n, full=0.99, start=start))
            self.assertGreater(points, 8, "it did several things")

    def test_a_drive_is_lost_meanwhile(self):
        for layout, words, did in (("equal", ("add",), "d1"), ("one smaller", ("replace", "d0"), "d2"), ("room above", ("replace", "d0"), "d3"),
                                   ("recovered", ("replace", "d0"), "d1")):
            for start in (None, "with them"):
                self.histories(layout, [did], commands=(words,), full=0.99, start=start)


REAL_CHECK = ops._check_shrink_headroom  # before a test puts another one in its place


class RoomTests(unittest.TestCase):
    """Before a zone is emptied, the other zones that the pool has must have room for all data. What a plan for new drives of these sizes would give does not count."""

    @staticmethod
    def pool(*zones, ends=0, **more):
        """`zones`: the size of each, in units of 64 MiB, and its drives. Every drive has `ends` such units after its last zone, and those in `more` have so many besides. No zone uses them."""
        names = sorted({did for _, dids in zones for did in dids})
        sizes = {did: sum(size for size, dids in zones if did in dids) + ends + more.get(did, 0) for did in names}
        return {"pool": "trtest", "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "unprotected_tails": [],
                "drives": [{"drive_id": did, "path": f"/dev/{did}", "size_bytes": sizes[did] * 64 * MIB + 8 * MIB, "partitions": []} for did in names],
                "zones": [{"zone_idx": idx, "span_bytes": size * 64 * MIB, "usable_bytes": ops.compute_zone_usable(size * 64 * MIB, *ops.select_zone_geometry(len(dids), "sdr")),
                           "members": [{"drive_id": did, "part_num": idx + 1} for did in dids]} for idx, (size, dids) in enumerate(zones)]}

    def most(self, state, survivors, **emptied):
        """So many bytes the pool can hold at most when the check is to let the command begin. A refusal names that limit."""
        named = set()

        def allowed(used):
            with mock.patch.object(ops, "btrfs_usage", return_value={"used_bytes": used}):
                try:
                    REAL_CHECK(pool="trtest", state=state, surviving_ids=survivors, mountpoint="/pool", margin=0.9, **emptied)
                except TranscendSysError as error:
                    self.assertRegex(str(error), rf"^insufficient evacuation headroom in trtest: used={used} ceiling=\d+$")
                    named.add(int(str(error).rpartition("=")[2]))
                    return False
            return True
        low, high = 0, 100 * 64 * MIB
        for _ in range(40):
            half = (low + high) // 2
            low, high = (half, high) if allowed(half) else (low, half)
        self.assertEqual(named, {low})
        return low

    def test_free_ends_give_no_room(self):
        unit = ops.compute_zone_usable(64 * MIB, "raid1", 2)
        for ends in (0, 1, 6):
            with self.subTest(ends=ends):  # d2 leaves a pool of three: both zones become mirrors, one after the other
                self.assertEqual(self.most(self.pool((1, ("d0", "d1", "d2")), (1, ("d0", "d1", "d2")), ends=ends), {"d0", "d1"}), int(unit * 0.9))

    def test_a_large_zone_that_stays_as_it_is_gives_room(self):
        state = self.pool((1, ("d0", "d1", "d2")), (7, ("d1", "d2")), ends=1)
        self.assertEqual(self.most(state, {"d1", "d2"}), int(ops.compute_zone_usable(7 * 64 * MIB, "raid1", 2) * 0.9))

    def test_a_zone_that_only_lacks_a_slice_is_emptied_too(self):
        state = self.pool((2, ("d0", "d1")), (3, ("d0", "d1")), ends=9)
        two, three = (ops.compute_zone_usable(size * 64 * MIB, "raid1", 2) for size in (2, 3))
        for emptied, room in (({0}, three), ({1}, two), ({0, 1}, two)):
            with self.subTest(emptied=emptied):
                self.assertEqual(self.most(state, {"d0", "d1"}, emptied=emptied), int(room * 0.9))

    def test_what_the_others_hold_when_their_turn_has_not_come(self):
        """The highest zone comes first. Until a zone is built again without d3, it holds as much as before."""
        everyone = ("d0", "d1", "d2", "d3")
        for sizes, room in (((1, 7), (1, 4)), ((7, 1), (1, 3))):  # the small zone still has four drives, or only three
            with self.subTest(sizes=sizes):
                state = self.pool(*((size, everyone) for size in sizes), ends=9)
                self.assertEqual(self.most(state, {"d0", "d1", "d2"}), int(ops.compute_zone_usable(room[0] * 64 * MIB, "raid5", room[1]) * 0.9))

    def test_zones_that_are_given_up_hold_data_until_the_others_are_built_again(self):
        """Without d1 there is one zone left, and it can only be emptied into those that go."""
        for zones in (((2, ("d0", "d1", "d2")), (6, ("d0", "d1"))), ((6, ("d0", "d1")), (2, ("d0", "d1", "d2")))):
            with self.subTest(zones=zones):
                self.assertEqual(self.most(self.pool(*zones, d2=6), {"d0", "d2"}), int(ops.compute_zone_usable(2 * 64 * MIB, "raid1", 2) * 0.9))

    def test_a_slice_that_failed_gives_no_room(self):
        """md has put d3 out of zone 1 after errors, so that zone is built again with the other three."""
        state = self.pool((1, ("d0", "d1", "d2", "d3")), (1, ("d0", "d1", "d2", "d3")), ends=9)
        state["drives"][3]["partitions"] = [{"part_num": 1}, {"part_num": 2, "md_failure": {"zone_idx": 1, "md_uuid": None, "reason": "md_faulty"}}]
        three, four = (ops.compute_zone_usable(64 * MIB, "raid5", width) for width in (3, 4))
        for emptied, room in ((set(), four), ({1}, four), ({0, 1}, three)):
            with self.subTest(emptied=emptied):
                self.assertEqual(self.most(state, {"d0", "d1", "d2", "d3"}, emptied=emptied), int(room * 0.9))

    def test_reprotect_does_not_begin_to_empty_a_zone_without_room(self):
        """d2 is there, and one zone lacks its slice. Then the pool gets fuller just before the zone is emptied."""
        room = 2 * ops.compute_zone_usable(64 * MIB, "raid5", 4)
        most = int(room * ops.DEFAULT_REBUILD_MARGIN)
        for looks, refused in (([most, most], False), ([most + 1], True), ([0, most + 1], True)):
            with self.subTest(looks=looks), restart.World() as world:
                world.detached.clear()
                for idx in (0, 1):
                    world.arrays[idx]["members"].add(restart.slice_path(2, idx))
                for zone in world.saved["zones"]:
                    zone["usable_bytes"] = ops.compute_zone_usable(64 * MIB, zone["raid_level"], zone["raid_devices"])
                for drive in world.saved["drives"]:
                    drive["size_bytes"] += 20 * 64 * MIB
                world.enter_context(mock.patch.object(ops, "_check_shrink_headroom", REAL_CHECK))
                world.enter_context(mock.patch.object(ops, "btrfs_usage", side_effect=[{"used_bytes": used} for used in looks]))
                if not refused:
                    world.reprotect()
                    self.assertEqual([effect for effect in world.effects if effect[0] == "evacuate"], [("evacuate", 2)])
                    continue
                with self.assertRaisesRegex(TranscendSysError, rf"^insufficient evacuation headroom in {restart.POOL}: used={most + 1} ceiling={most}$"):
                    world.reprotect()
                self.assertEqual([effect for effect in world.effects if effect[0] != "save"], [])
                self.assertNotIn(ops.rezone.KEY, world.saved)


if __name__ == "__main__":
    unittest.main()
