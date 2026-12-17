"""A slice that md marked faulty stays out of the zone that the journaled reprotect builds.

md keeps its verdict on a member only as long as the array runs: the stop of the old array erases it, and so does a power
cut. The rebuild therefore takes the verdict over into the saved state before its first step, asks md once more before it
stops the array, and quarantines the slice with the zone's new record."""
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import transcend_member_faults as faults
import transcend_ops as ops
import transcend_zone_rebuild as rezone
from test_reprotect_restart import SDR, PowerLoss, RestartCase, World, geometry, slice_path, status_of, zone_of
from transcend_sys import TranscendSysError

KICKED = slice_path(3, 1)
WITHOUT_D3 = {0: ("raid5", ["d0", "d1", "d2", "d3"]), 1: ("raid5", ["d0", "d1", "d2"]), 2: ("raid5", ["d1", "d2", "d3"])}


class FaultWorld(World):
    """All four drives are attached. md has marked d3's slice of zone 1 faulty, and d3 serves zones 0 and 2. The verdict is
    the running array's: whoever stops the array, or cuts the power, erases it."""

    def __init__(self, kill_after=None, redundancy="sdr", lost=(), kicked=(KICKED,)):
        self.dead = set()  # slices whose drive answers neither an identity nor a signature read
        super().__init__(kill_after, redundancy)
        self.detached = set(lost)
        for idx, array in self.arrays.items():
            zone = next(z for z in self.saved["zones"] if z["zone_idx"] == idx)
            array["members"] = {m["part_path"] for m in zone["members"] if int(m["drive_id"][1:]) not in self.detached}
        for path in kicked:
            self.kick(path)
        self.enter_context(patch.object(faults, "faulty_members", side_effect=self.faulty_members))
        self.enter_context(patch.object(ops, "_array_uuid_or_none", side_effect=lambda device: self.uuid("--detail", device)))

    def kick(self, path):
        array = self.arrays[int(path.rsplit("p", 1)[1]) - 1]
        array["members"].discard(path)
        array["faulty"].add(path)

    def faulty_members(self, zone, device):
        array = self.arrays.get(zone_of(device)[0])
        return {(m["drive_id"], m["part_num"]) for m in zone["members"] if array and m["part_path"] in array["faulty"]}

    def partition_id(self, pool, member):
        if member["part_path"] in self.dead:
            raise TranscendSysError(f"ambiguous or absent PARTUUID at {member['part_path']}")
        return super().partition_id(pool, member)

    def sign(self, path):
        if path in self.dead:
            raise TranscendSysError(f"command failed (rc=1): wipefs --no-act {path}\nstderr: Input/output error")
        return super().sign(path)

    def part(self, did="d3", number=2):
        return next(p for d in self.saved["drives"] if d["drive_id"] == did for p in d["partitions"] if p["part_num"] == number)


class FaultCase(RestartCase):
    def assert_left_out(self, world, expected=WITHOUT_D3, cleared=True):
        self.assertNotIn(rezone.KEY, world.saved)
        self.assertEqual(geometry(world), expected)
        part = world.part()
        self.assertEqual((part["zone_idx"], part.get("reclaim_failed"), part["md_failure"]["reason"], part["md_failure"]["md_uuid"]),
                         (None, True, "md_faulty", "old-1"))
        self.assertNotIn(("d3", 2), {(t["drive_id"], t.get("part_num")) for t in world.saved["unprotected_tails"]})
        self.assertFalse([e for e in world.effects if e[0] in ("signed", "probe") and e[1] == KICKED], "nothing was built on it")
        if cleared:
            self.assertIsNone(world.signs[KICKED])
            self.assertNotIn("quarantine_cleanup", part)
        self.assertEqual([q["reason"] for q in ops._quarantined_slices(world.saved)], ["md_faulty"])
        self.assertEqual(faults.report(world.saved), [])


class KickedSliceTests(FaultCase):
    def test_the_slice_is_cleared_left_out_and_quarantined_and_the_other_zones_keep_the_drive(self):
        with FaultWorld() as world:
            world.reprotect()
            self.assert_left_out(world)
            self.assertEqual(status_of(world, "d3"), "online")
            self.assertEqual({e[1] for e in world.effects if e[0] == "evacuate"}, {1}, "zones 0 and 2 are healthy")

    def test_the_verdict_is_saved_before_the_first_command_and_status_lists_it_until_the_commit(self):
        with FaultWorld(0) as world:
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual(world.effects, [("save", None, None)])
            self.assertEqual(faults.report(world.saved), [{"drive_id": "d3", "part_num": 2, "zone_idx": 1, "reason": "md_faulty"}])

    def test_a_verdict_that_comes_after_the_command_has_recorded_the_others_is_saved_with_the_journal(self):
        """The zone's own step asks md again before it saves its journal, so a power cut during the evacuation does not lose it."""
        with FaultWorld(0) as world:
            world.enter_context(patch.object(ops, "_record_member_faults"))
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertIn(rezone.KEY, world.saved)
            world.reboot()  # md forgets which member it had failed
            self.finish(world, reboot=True)
            self.assert_left_out(world)

    def test_a_kill_after_any_step_also_with_a_reboot_never_takes_the_slice_back(self):
        with FaultWorld() as world:
            world.reprotect()
            total = len(world.effects)
        self.assertGreater(total, 12)
        for point in range(total):
            for reboot in (False, True):
                with self.subTest(point=point, reboot=reboot), FaultWorld(point) as world:
                    with self.assertRaises(PowerLoss):
                        world.reprotect()
                    if reboot:
                        world.reboot()  # md forgets which member it had failed
                    self.finish(world, reboot=reboot)
                    self.assert_left_out(world)

    def test_a_slice_that_md_took_back_is_still_left_out(self):
        for phase in ("before", "in the journal"):
            with self.subTest(phase=phase), FaultWorld(0 if phase == "before" else 1) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                self.assertEqual((world.saved.get(rezone.KEY) or {}).get("phase"), None if phase == "before" else "evacuate")
                world.arrays[1]["faulty"].clear()
                world.arrays[1]["members"].add(KICKED)  # a re-add by hand, or by udev after a boot
                world.reprotect()
                self.assert_left_out(world)

    def test_a_drive_that_answers_no_read_does_not_hold_up_the_repair(self):
        with FaultWorld() as world:
            world.dead = {KICKED}
            world.reprotect()
            self.assert_left_out(world, cleared=False)
            self.assertEqual(world.part()["quarantine_cleanup"]["md_uuid"], "old-1", "assemble retries the clear")
            self.assertEqual(world.part()["quarantine_cleanup"]["parts"]["d3"], "gpt-loop3p2")

    def test_a_slice_without_any_identity_is_left_alone_and_quarantined(self):
        for change in ("unread", "another partition"):
            with self.subTest(change=change), FaultWorld() as world:
                if change == "unread":
                    del world.part()["partuuid"]
                    world.dead = {KICKED}
                else:
                    world.replaced_parts = {KICKED}
                world.reprotect()
                self.assert_left_out(world, cleared=False)
                self.assertEqual((world.signs[KICKED], world.part().get("left_zone")), ("old-1", 1))

    def test_a_member_that_fails_during_the_evacuation_is_left_out_as_well(self):
        sdr = {0: SDR[0], 1: ("raid1", ["d0", "d1"]), 2: SDR[2]}
        with FaultWorld(lost={2}, kicked=()) as world:
            world.hooks[("evacuate", 1)] = lambda: world.kick(KICKED)
            world.reprotect()
            self.assert_left_out(world, sdr)
        for later in (0, 1):  # killed right after the evacuation, or after the save that follows it
            with self.subTest(killed_after=later), FaultWorld(lost={2}, kicked=()) as world:
                world.hooks[("evacuate", 1)] = lambda: (world.kick(KICKED), setattr(world, "kill_after", len(world.effects) - 1 + later))
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                self.finish(world)
                self.assert_left_out(world, sdr)

    def test_another_array_under_the_name_gives_no_verdict_on_the_evacuated_one(self):
        with FaultWorld() as world:
            journal = {"uuid": "old-1", "parts": {"d3": "gpt-loop3p2"}}
            zone = next(z for z in world.saved["zones"] if z["zone_idx"] == 1)
            world.arrays[1]["uuid"] = "foreign"
            rezone._late_faults(world.saved, zone, journal)
            self.assertNotIn("excluded", journal)
            world.arrays[1] = None
            rezone._late_faults(world.saved, zone, journal)
            self.assertNotIn("excluded", journal)

    def test_a_zone_left_with_too_few_slices_is_dropped_and_the_failed_ones_are_no_free_space(self):
        other = slice_path(2, 1)
        with FaultWorld(redundancy="ddr", kicked=(KICKED, other)) as world:
            world.reprotect()
            self.assertEqual(geometry(world), {0: ("raid6", ["d0", "d1", "d2", "d3"]), 2: ("raid1", ["d1", "d2", "d3"])})
            self.assertEqual(sorted((t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]), [("d0", 2), ("d1", 2)])
            self.assertEqual([(q["drive_id"], q["part_num"], q["reason"]) for q in ops._quarantined_slices(world.saved)],
                             [("d2", 2, "md_faulty"), ("d3", 2, "md_faulty")])
            self.assertEqual((world.signs[KICKED], world.signs[other]), (None, None))

    def test_a_quarantined_member_without_a_verdict_is_left_out_too(self):
        with FaultWorld(kicked=()) as world:
            world.arrays[1]["members"].discard(KICKED)
            world.part()["reclaim_failed"] = True
            world.reprotect()
            self.assertEqual(geometry(world), WITHOUT_D3)
            self.assertFalse([e for e in world.effects if e[0] == "signed" and e[1] == KICKED])

    def test_only_failed_slices_left_is_refused_before_the_first_step(self):
        with FaultWorld() as world:
            zone = next(z for z in world.saved["zones"] if z["zone_idx"] == 1)
            for did in ("d0", "d1", "d2", "d3"):
                world.part(did)["reclaim_failed"] = True
            with self.assertRaisesRegex(TranscendSysError, "cannot identify the surviving slices of zone 1"):
                rezone._identify(world.saved, zone, "old-1", {"d0", "d1", "d2", "d3"}, {"d0", "d1", "d2", "d3"})


if __name__ == "__main__":
    unittest.main()
