"""set-redundancy as a journaled conversion: killed after any step it can be run again, or the other way round, and no state
that reaches the disk names a zone whose array is gone.

The simulated kernel of test_reprotect_restart runs the zones' steps and refuses every command that the journal on disk does not
allow at that moment. Opening new zones afterwards is the work of the split's executor, which test_relayout_run simulates; here
it is replaced by a stub, except where its journal is the subject."""
import contextlib
import io
import unittest
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from unittest.mock import Mock, patch

import test_relayout_run as split
import test_reprotect_names as names
import test_reprotect_restart as restart
import transcend_convert as convert
import transcend_half_removed as half_removed
import transcend_math as tm
import transcend_member_faults as faults
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebuild_alias as alias
import transcend_relayout_journal as journaling
import transcend_relayout_run as run
import transcend_remove_resume as resume
import transcend_zone_rebuild as rezone
import transcendraid as cli
from test_reprotect_restart import MIB, POOL, PowerLoss, geometry, slice_path
from transcend_sys import TranscendSysError

ALL = ["d0", "d1", "d2", "d3"]
SINGLE = {0: ("raid5", ALL), 1: ("raid5", ALL), 2: ("raid5", ["d1", "d2", "d3"]), 3: ("raid1", ["d2", "d3"])}
DOUBLE = {0: ("raid6", ALL), 1: ("raid6", ALL), 2: ("raid1", ["d1", "d2", "d3"])}
# The same zones, as they are after the two drives' mirror has left the pool and has not been opened again.
SINGLE_AGAIN = {idx: shape for idx, shape in SINGLE.items() if idx != 3}
LEFT_OUT = [("d2", 4), ("d3", 4)]


class Pool(restart.World):
    """Four drives, all attached. Zones 0 and 1 are on all of them, zone 2 is on three and, at single redundancy only, zone 3
    on two. Every zone's usable bytes are those of its array."""

    def __init__(self, kill_after=None, redundancy="sdr"):
        super().__init__(kill_after, redundancy)
        self.detached = set()
        for zone in self.saved["zones"]:
            zone["usable_bytes"] = tm.compute_zone_usable(zone["span_bytes"], zone["raid_level"], zone["raid_devices"])
            self.arrays[zone["zone_idx"]]["members"] = {m["part_path"] for m in zone["members"]}
        self.enter_context(patch.object(ops, "array_uuid", side_effect=self.uuid))
        self.opened = self.enter_context(patch.object(ops.relayout_run, "run", side_effect=self.open_zones))

    def open_zones(self, state, helpers, save):
        del state[journaling.KEY]
        save()

    def convert(self, target, margin=tm.DEFAULT_REBUILD_MARGIN):
        return ops.cmd_set_redundancy(pool=POOL, target_redundancy=target, state_dir="/mock", loop_only=True, margin=margin)

    def lose(self, drive):
        """The drive's node is gone, and md has dropped its slices."""
        self.detached.add(drive)
        for array in self.arrays.values():
            if array:
                array["members"] = {p for p in array["members"] if not p.startswith(f"/dev/loop{drive}p")}


@contextmanager
def pool(kill_after=None, redundancy="sdr"):
    with patch.dict(restart.LAYOUT, {3: (2, 3)} if redundancy == "sdr" else {}), Pool(kill_after, redundancy) as world:
        yield world


def effects_of(target):
    """How many effects the whole conversion to target has, and what they are."""
    with pool(redundancy=convert.other(target)) as world:
        world.convert(target)
        return list(world.effects)


class ConvertCase(unittest.TestCase):
    def finish(self, world, target, reboot=False, attempts=4):
        for _ in range(attempts):
            try:
                return world.convert(target)
            except PowerLoss:
                if reboot:
                    world.reboot()
        self.fail("set-redundancy did not finish")

    def assert_converted(self, world, redundancy, zones, tails=()):
        """The pool has the redundancy, no journal is left, and every array is a saved zone's and a device of the filesystem."""
        self.assertEqual((world.saved["redundancy"], [k for k in world.saved if k.startswith("pending_")]), (redundancy, []))
        self.assertEqual(geometry(world), zones)
        self.assertEqual(world.unsaved_changes(), [])
        self.assertEqual(sorted(world.registered.values()), sorted(restart.md(idx) for idx in zones))
        self.assertEqual(sorted((t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]), sorted(tails))
        for zone in world.saved["zones"]:
            self.assertEqual(zone["usable_bytes"], tm.compute_zone_usable(zone["span_bytes"], zone["raid_level"], zone["raid_devices"]))

    def killed(self, stack, target, step, occurrence=0):
        """A pool whose conversion to target lost power right after the given effect."""
        effects = effects_of(target)
        at = [n for n, effect in enumerate(effects) if effect == step][occurrence]
        world = stack.enter_context(pool(at, convert.other(target)))
        with self.assertRaises(PowerLoss):
            world.convert(target)
        world.effects.clear()
        return world


class WalkTests(ConvertCase):
    def test_a_whole_conversion_builds_every_zone_again_one_after_the_other(self):
        for target, zones, tails, order in (("ddr", DOUBLE, LEFT_OUT, [2, 1, 0, 3]), ("sdr", SINGLE_AGAIN, (), [2, 1, 0])):
            with self.subTest(target), pool(redundancy=convert.other(target)) as world:
                world.convert(target)
                self.assert_converted(world, target, zones, tails)
                self.assertEqual([e[1] for e in world.effects if e[0] == "evacuate"], order, "the mirror that has to go stays until the end")
                self.assertEqual(world.effects[0], ("save", None, None), "the conversion is recorded before anything else")
                self.assertEqual(world.effects[1], ("save", 2, "evacuate"))

    def test_killed_after_any_step_the_pool_is_whole_and_the_same_command_finishes(self):
        for target, zones, tails in (("ddr", DOUBLE, LEFT_OUT), ("sdr", SINGLE_AGAIN, ())):
            total = len(effects_of(target))
            self.assertGreater(total, 50)
            for point in range(total):
                for reboot in (False, True):
                    with self.subTest(target=target, point=point, reboot=reboot), pool(point, convert.other(target)) as world:
                        with self.assertRaises(PowerLoss):
                            world.convert(target)
                        self.assertEqual(world.unsaved_changes(), [], "every zone without a journal has the array that its record names")
                        if reboot:
                            world.reboot()
                        self.finish(world, target, reboot)
                        self.assert_converted(world, target, zones, tails)

    def test_killed_after_any_step_the_other_redundancy_goes_back(self):
        for target, back, zones, tails in (("ddr", "sdr", SINGLE, ()), ("sdr", "ddr", DOUBLE, ())):
            total = len(effects_of(target))
            for point in range(0, total, 2):
                with self.subTest(target=target, point=point), pool(point, back) as world:
                    with self.assertRaises(PowerLoss):
                        world.convert(target)
                    if world.saved["redundancy"] == target or (target == "ddr" and 3 not in geometry(world)):
                        continue  # nothing is left to undo, or the mirror has left already (see OpeningTests)
                    world.reboot()
                    self.finish(world, back, reboot=True)
                    self.assert_converted(world, back, zones, tails)

    def test_repairs_and_monitors_in_between_do_not_lose_the_way(self):
        for target, zones, tails in (("ddr", DOUBLE, LEFT_OUT), ("sdr", SINGLE_AGAIN, ())):
            for point in range(0, len(effects_of(target)), 3):
                with self.subTest(target=target, point=point), pool(point, convert.other(target)) as world:
                    with self.assertRaises(PowerLoss):
                        world.convert(target)
                    converted = len(convert.unconverted(world.saved, convert.other(target)))
                    world.reprotect()
                    self.assertNotIn(rezone.KEY, world.saved)
                    self.assertEqual(world.unsaved_changes(), [])
                    if world.saved.get(convert.KEY):
                        self.assertGreaterEqual(len(convert.unconverted(world.saved, convert.other(target))), converted, "a repair undoes nothing")
                    self.finish(world, target)
                    self.assert_converted(world, target, zones, tails)

    def test_while_a_conversion_is_pending_the_pool_counts_as_single_redundancy(self):
        for target in ("ddr", "sdr"):
            with self.subTest(target), pool(redundancy=convert.other(target)) as world:
                seen = []
                world.enter_context(patch.object(ops, "save_state", side_effect=lambda d, p, s: (seen.append(deepcopy(s)), world.save(d, p, s))))
                world.convert(target)
                pending = [s for s in seen if s.get(convert.KEY)]
                self.assertEqual({(s["redundancy"], s[convert.KEY]["target"]) for s in pending}, {("sdr", target)})
                self.assertEqual(seen[-1]["redundancy"], target)
                self.assertEqual({s[rezone.KEY]["redundancy"] for s in pending if s.get(rezone.KEY)}, {target})


class TurnTests(ConvertCase):
    def test_an_array_built_for_the_old_target_is_given_up_for_one_with_another_uuid(self):
        for step in (("create", 2), ("built", 2), ("save", 2, "add")):
            for reboot in (False, True):
                with self.subTest(step=step, reboot=reboot), ExitStack() as stack:
                    world = self.killed(stack, "ddr", step)
                    journal = deepcopy(world.journal())
                    self.assertEqual(journal["recovery_geometry"], ["raid1", 3])
                    if reboot:
                        world.reboot()
                    world.convert("sdr")
                    self.assert_converted(world, "sdr", SINGLE)
                    self.assertNotIn(journal["recovery_uuid"], {a["uuid"] for a in world.arrays.values()})
                    self.assertEqual([e for e in world.effects if e[0] == "evacuate"], [], "nothing is moved twice")

    def test_a_registered_array_of_the_old_target_is_taken_over_and_then_converted_back(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("add", 2))
            world.convert("sdr")
            self.assert_converted(world, "sdr", SINGLE)
            self.assertEqual([e for e in world.effects if e[0] == "evacuate"], [("evacuate", 2)])

    def test_a_zone_that_still_holds_its_data_is_let_go(self):
        for target in ("sdr", "ddr"):
            with self.subTest(target), ExitStack() as stack:
                world = self.killed(stack, "ddr", ("save", 2, "evacuate"))
                world.convert(target)
                # Turned round, the new target is saved first. Then the journal goes, and only a zone that is still wanted gets a new one.
                turned, journal_gone = ("save", 2, "evacuate"), ("save", None, None)
                self.assertEqual(world.effects[:2], [turned, journal_gone] if target == "sdr" else [journal_gone, ("save", 2, "evacuate")])
                self.assert_converted(world, target, SINGLE if target == "sdr" else DOUBLE, () if target == "sdr" else LEFT_OUT)

    def test_a_repair_lets_go_of_a_zone_that_still_holds_its_data_and_moves_nothing(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "evacuate"))
            world.reprotect()
            self.assertEqual(world.effects, [("save", None, None)])
            self.assertEqual((geometry(world), world.saved[convert.KEY]), (SINGLE, {"target": "ddr"}))

    def test_a_removal_that_still_runs_keeps_the_journal(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "evacuate"))
            world.busy = "device remove"
            with self.assertRaisesRegex(TranscendSysError, "filesystem operation in progress"):
                world.convert("ddr")
            self.assertEqual(world.journal()["phase"], "evacuate")
            world.sysfs_node = False  # an older kernel does not report it: the running process is the sign
            with self.assertRaisesRegex(TranscendSysError, "in progress"):
                world.convert("ddr")
            self.assertEqual(world.journal()["phase"], "evacuate")
            world.busy = "none"
            world.convert("ddr")
            self.assert_converted(world, "ddr", DOUBLE, LEFT_OUT)

    def test_a_removal_that_ended_between_the_two_looks_has_emptied_the_zone(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "evacuate"))
            looks = iter([True, False, False, False])
            world.enter_context(patch.object(rezone, "_registered", side_effect=lambda *_a: next(looks)))
            journal = world.saved[rezone.KEY]
            zone = next(z for z in world.saved["zones"] if z["zone_idx"] == 2)
            world.registered = {i: p for i, p in world.registered.items() if p != restart.md(2)}
            save = Mock()
            self.assertIsNotNone(rezone._evacuate(world.saved, zone, journal, save, Mock(), world.active, True))
            self.assertEqual((journal["phase"], world.saved.get(rezone.KEY)), ("clear", journal))


class LossTests(ConvertCase):
    """d1, a member of three zones, is lost while the conversion is pending."""
    REPAIRED = {0: ("raid5", ["d0", "d2", "d3"]), 1: ("raid5", ["d0", "d2", "d3"]), 2: ("raid1", ["d2", "d3"]), 3: ("raid1", ["d2", "d3"])}
    DOUBLE_LEFT = {0: ("raid1", ["d0", "d2", "d3"]), 1: ("raid1", ["d0", "d2", "d3"])}

    def repaired(self, world, limit=12):
        """What the monitor does: reprotect, as long as it asks for another run."""
        for _ in range(limit):
            try:
                return world.reprotect()
            except TranscendSysError as error:
                self.assertRegex(str(error), "run reprotect again")
        self.fail("reprotect did not finish")

    def test_reprotect_repairs_at_single_redundancy_wherever_the_conversion_stopped(self):
        for target in ("ddr", "sdr"):
            for point in range(0, len(effects_of(target)) - 1, 2):
                with self.subTest(target=target, point=point), pool(point, convert.other(target)) as world:
                    with self.assertRaises(PowerLoss):
                        world.convert(target)
                    if not world.saved.get(convert.KEY):
                        continue
                    world.reboot()
                    world.lose(1)
                    self.repaired(world)
                    after = geometry(world)
                    for zone in world.saved["zones"]:
                        self.assertNotIn("d1", [m["drive_id"] for m in zone["members"]])
                        if zone["zone_idx"] != 3:  # every other zone had a slice of d1
                            self.assertEqual(tm.zone_redundancy(zone["raid_level"], zone["raid_devices"]), "sdr")
                    self.assertEqual(sorted(set(after) | {3}), [0, 1, 2, 3], "no zone is given up that two drives can still hold")
                    self.assertEqual((world.saved["redundancy"], world.saved[convert.KEY]), ("sdr", {"target": target}))
                    self.assertEqual(world.unsaved_changes(), [])
                    self.assertEqual(restart.status_of(world, "d1"), "removed")

    def test_after_the_repair_the_conversion_can_be_finished_or_undone(self):
        for end, zones in (("ddr", self.DOUBLE_LEFT), ("sdr", self.REPAIRED)):
            with self.subTest(end), ExitStack() as stack:
                world = self.killed(stack, "ddr", ("save", None, None), occurrence=2)  # zones 2 and 1 are done
                self.assertEqual([z["zone_idx"] for z in convert.unconverted(world.saved, "ddr")], [0, 3])
                world.lose(1)
                self.repaired(world)
                self.assertEqual(geometry(world), self.REPAIRED)
                world.convert(end)
                self.assert_converted(world, end, zones, [("d2", 3), ("d3", 3), *LEFT_OUT] if end == "ddr" else ())

    def test_without_a_repair_the_command_takes_the_degraded_zones_first_and_leaves_the_drive_out(self):
        for end, zones in (("ddr", self.DOUBLE_LEFT), ("sdr", self.REPAIRED)):
            with self.subTest(end), ExitStack() as stack:
                world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)  # zone 2 is done
                world.lose(1)
                world.convert(end)
                self.assert_converted(world, end, zones, [("d2", 3), ("d3", 3), *LEFT_OUT] if end == "ddr" else ())
                self.assertEqual(restart.status_of(world, "d1"), "removed")

    def test_a_zone_that_was_emptied_for_double_redundancy_falls_back_when_two_drives_are_left(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "clear"))
            world.lose(1)
            self.repaired(world)
            self.assertEqual(geometry(world)[2], ("raid1", ["d2", "d3"]))

    def test_a_conversion_that_stops_names_its_own_commands_and_not_reprotect(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "clear"))
            world.lose(1)
            with self.assertRaisesRegex(TranscendSysError, (
                    r"^zone 2: the slice of d1 is left out if that goes on \([^()]*\); the conversion is pending, 0 of 4 zones have the new redundancy: "
                    "finish it with")):
                world.convert("ddr")

    def test_a_drive_lost_while_the_command_runs_stops_it_before_the_next_zone(self):
        with pool() as world:
            begin = rezone.begin

            def second(state, zone, *args):
                if zone["zone_idx"] == 1 and 1 not in world.detached:
                    world.lose(1)
                begin(state, zone, *args)
            world.enter_context(patch.object(rezone, "begin", second))
            with self.assertRaisesRegex(TranscendSysError, (
                    "surviving drive d1 has no labelled slice for zone 1; the conversion is pending, 1 of 4 zones have the new redundancy: finish it with "
                    "`set-redundancy --pool trtestrestart --redundancy ddr`, or go back with `set-redundancy --pool trtestrestart --redundancy sdr`$")):
                world.convert("ddr")
            self.assertEqual((world.saved.get(rezone.KEY), world.saved[convert.KEY]), (None, {"target": "ddr"}))
            self.assertEqual(world.unsaved_changes(), [])
            world.convert("ddr")
            self.assert_converted(world, "ddr", self.DOUBLE_LEFT, [("d2", 3), ("d3", 3), *LEFT_OUT])

    def test_a_member_that_md_fails_during_an_evacuation_is_left_out_and_quarantined(self):
        with pool() as world:
            bad = slice_path(1, 1)
            world.hooks[("evacuate", 1)] = lambda: (world.arrays[1]["members"].discard(bad), world.arrays[1]["faulty"].add(bad))
            world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {
                (m["drive_id"], m["part_num"]) for m in zone["members"] if "faulty" in world.member_flags(device, m["part_path"])}))
            world.convert("ddr")
            self.assert_converted(world, "ddr", {**DOUBLE, 1: ("raid1", ["d0", "d2", "d3"])}, LEFT_OUT)
            part = next(p for d in world.saved["drives"] if d["drive_id"] == "d1" for p in d["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["md_failure"]["reason"], part["reclaim_failed"], part["zone_idx"]), ("md_faulty", True, None))

    def test_a_zone_that_lost_a_slice_before_the_conversion_is_built_once_and_one_that_loses_it_on_the_way_twice(self):
        bad = slice_path(1, 1)
        for before, order in ((True, [1, 2, 0, 3]), (False, [2, 1, 0, 3, 1])):
            with self.subTest(before=before), pool() as world:
                fail = lambda array=world.arrays[1]: (array["members"].discard(bad), array["faulty"].add(bad))
                if before:
                    fail()
                else:
                    world.hooks[("evacuate", 1)] = fail
                world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {
                    (m["drive_id"], m["part_num"]) for m in zone["members"] if "faulty" in world.member_flags(device, m["part_path"])}))
                built, create = [], rezone._create

                def recorded(state, zone, journal, members, shape, *args):
                    built.append((zone["zone_idx"], shape))
                    create(state, zone, journal, members, shape, *args)
                world.enter_context(patch.object(rezone, "_create", recorded))
                world.convert("ddr")
                self.assertEqual([e[1] for e in world.effects if e[0] == "evacuate"], order)
                self.assertEqual([shape for idx, shape in built if idx == 1], [("raid1", 3)] if before else [("raid5", 3), ("raid1", 3)])
                self.assert_converted(world, "ddr", {**DOUBLE, 1: ("raid1", ["d0", "d2", "d3"])}, LEFT_OUT)

    def test_a_slice_that_md_failed_before_the_start_stays_out_wherever_the_command_is_killed(self):
        """md keeps its verdict in the running array only, so a reboot loses what no command has saved."""
        bad = slice_path(1, 1)
        with ExitStack() as stack:
            total = self.failed_before(stack, bad, None)
        for point in range(total):
            with self.subTest(point=point), ExitStack() as stack:
                self.failed_before(stack, bad, point)

    def failed_before(self, stack, bad, point):
        """md has failed the slice of d1 in zone 1 when the conversion starts. Returns how many effects a whole conversion has."""
        world = stack.enter_context(pool(point))
        world.arrays[1]["members"].discard(bad)
        world.arrays[1]["faulty"].add(bad)
        world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {
            (m["drive_id"], m["part_num"]) for m in zone["members"] if "faulty" in world.member_flags(device, m["part_path"])}))
        try:
            world.convert("ddr")
        except PowerLoss:
            world.reboot()
            self.finish(world, "ddr", reboot=True)
        self.assert_converted(world, "ddr", {**DOUBLE, 1: ("raid1", ["d0", "d2", "d3"])}, LEFT_OUT)
        part = next(p for d in world.saved["drives"] if d["drive_id"] == "d1" for p in d["partitions"] if p["part_num"] == 2)
        self.assertEqual((part["md_failure"]["reason"], part["reclaim_failed"]), ("md_faulty", True))
        return len(world.effects)

    def test_a_zone_that_must_leave_because_md_failed_a_slice_takes_data_until_the_end(self):
        bad = slice_path(1, 2)
        with pool() as world:
            world.arrays[2]["members"].discard(bad)
            world.arrays[2]["faulty"].add(bad)
            world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {
                (m["drive_id"], m["part_num"]) for m in zone["members"] if "faulty" in world.member_flags(device, m["part_path"])}))
            world.convert("ddr")
            self.assertEqual([e[1] for e in world.effects if e[0] == "evacuate"], [1, 0, 2, 3])
            self.assert_converted(world, "ddr", {idx: shape for idx, shape in DOUBLE.items() if idx != 2}, [("d2", 3), ("d3", 3), *LEFT_OUT])

    def test_a_zone_that_falls_back_to_two_slices_on_the_way_leaves_the_pool_in_the_same_run(self):
        with pool() as world:
            bad = slice_path(1, 2)
            world.hooks[("evacuate", 2)] = lambda: (world.arrays[2]["members"].discard(bad), world.arrays[2]["faulty"].add(bad))
            world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {
                (m["drive_id"], m["part_num"]) for m in zone["members"] if "faulty" in world.member_flags(device, m["part_path"])}))
            world.convert("ddr")
            self.assert_converted(world, "ddr", {idx: shape for idx, shape in DOUBLE.items() if idx != 2}, [("d2", 3), ("d3", 3), *LEFT_OUT])
            self.assertEqual([e[1] for e in world.effects if e[0] == "evacuate"], [2, 1, 0, 3, 2])

    def test_a_pool_whose_zones_never_get_whole_ends_the_command(self):
        with pool() as world:
            begin = world.enter_context(patch.object(rezone, "begin"))
            world.enter_context(patch.object(rezone, "finish"))
            with self.assertRaisesRegex(TranscendSysError, "^the zones of trtestrestart keep losing members; inspect its drives; nothing was converted"):
                world.convert("ddr")
            self.assertEqual(begin.call_count, 4 * 6, "four zones, and a pass for every drive and two more")

    def test_a_failed_slice_that_nothing_can_identify_is_quarantined_too(self):
        """The zone's journal does not name it, so the zone's commit leaves it alone."""
        with pool() as world:
            bad, part = slice_path(1, 1), next(p for d in world.saved["drives"] if d["drive_id"] == "d1" for p in d["partitions"] if p["part_num"] == 2)
            del part["partuuid"]
            world.arrays[1]["members"].discard(bad)
            world.arrays[1]["faulty"].add(bad)
            world.enter_context(patch.object(resume, "_partition_id", side_effect=lambda name, member: self.unreadable(world, name, member, bad)))
            world.enter_context(patch.object(faults, "faulty_members", side_effect=lambda zone, device: {("d1", 2)} if zone["zone_idx"] == 1 else set()))
            world.convert("ddr")
            part = next(p for d in world.saved["drives"] if d["drive_id"] == "d1" for p in d["partitions"] if p["part_num"] == 2)
            self.assertEqual((geometry(world)[1], part["zone_idx"], part["reclaim_failed"]), (("raid1", ["d0", "d2", "d3"]), None, True))

    @staticmethod
    def unreadable(world, name, member, bad):
        if member["part_path"] == bad:
            raise TranscendSysError(f"ambiguous or absent PARTUUID at {bad}")
        return world.partition_id(name, member)

    def test_the_commit_retires_a_drive_that_is_gone_and_that_no_zone_lists(self):
        with pool() as world:
            world.saved["drives"].append({"drive_id": "d4", "path": "/dev/loop4", "size_bytes": 64 * MIB, "serial": "", "status": "online", "partitions": []})
            world.saved["unprotected_tails"].append({"drive_id": "d4", "start_byte": MIB, "span_bytes": 62 * MIB, "part_path": None, "part_num": None})
            world.detached.add(4)
            world.convert("ddr")
            self.assertEqual((world.opened.call_count, restart.status_of(world, "d4")), (0, "removed"))
            self.assertNotIn("d4", [t["drive_id"] for t in world.saved["unprotected_tails"]])

    def test_no_zone_is_opened_on_a_drive_that_is_gone(self):
        for lost, openings in ((None, 1), (2, 0)):
            with self.subTest(lost=lost), pool(redundancy="ddr") as world:
                for drive in world.saved["drives"][2:]:
                    drive["size_bytes"] += 64 * MIB  # a band above zone 2 that only d2 and d3 reach
                if lost:
                    world.lose(lost)
                world.convert("sdr")
                self.assertEqual((world.saved["redundancy"], world.opened.call_count), ("sdr", openings))

    def test_a_repair_that_was_interrupted_keeps_its_own_headroom_check(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)  # zone 2 is done
            world.lose(1)
            world.kill_after = 0
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual((world.journal()["phase"], "redundancy" in world.journal()), ("evacuate", False))
            world.effects.clear()

            def check(**kwargs):
                if kwargs["state"]["redundancy"] == "sdr":  # the pool's, and not the conversion's target
                    raise TranscendSysError("insufficient evacuation headroom")
            world.enter_context(patch.object(ops, "_check_shrink_headroom", side_effect=check))
            with self.assertRaisesRegex(TranscendSysError, "^insufficient evacuation headroom; the conversion is pending, 1 of 4 zones"):
                world.convert("ddr")
            self.assertEqual(world.effects, [("save", None, None)], "nothing was moved, and the repair's journal is withdrawn")

    def test_a_roster_that_cannot_be_read_after_the_evacuation_stops_before_the_array_does(self):
        with pool() as world:
            calls = iter([set(), TranscendSysError("cannot read the member states of /dev/md")])

            def members(_zone, _device):
                answer = next(calls, set())
                if isinstance(answer, Exception):
                    raise answer
                return answer
            world.enter_context(patch.object(faults, "faulty_members", side_effect=members))
            with self.assertRaisesRegex(TranscendSysError, "cannot read the member states"):
                world.convert("ddr")
            self.assertEqual(([e for e in world.effects if e[0] == "stop"], world.journal()["phase"]), ([], "evacuate"))
            world.convert("ddr")
            self.assert_converted(world, "ddr", DOUBLE, LEFT_OUT)


class NamedPool(names.NamesWorld):
    """The pool of test_reprotect_names with d2 attached and back in the zones that still list it. d4, which left earlier, has the name
    receipts of zones 0 and 1, and d2 has that of zone 2, which was built without it."""

    def __init__(self, kill_after=None):
        super().__init__(kill_after)
        self.detached = {4}
        self.shapes["older-2"] = ("raid5", 3)
        for idx in (0, 1):
            self.arrays[idx]["members"] = {slice_path(d, idx) for d in range(4)}
        self.opened = self.enter_context(patch.object(ops.relayout_run, "run", side_effect=lambda state, helpers, save: (state.pop(journaling.KEY), save())))

    def convert(self, target):
        return ops.cmd_set_redundancy(pool=POOL, target_redundancy=target, state_dir="/mock", loop_only=True)

    def reboot(self):
        """udev also makes an inactive array of the slice that d2 still has from zone 2's earlier array."""
        own = slice_path(2, 2)
        old, self.signs[own] = self.signs[own], None
        super().reboot()
        self.signs[own] = old
        self.stale[2] = {"uuid": old, "members": {own}, "named": self.arrays[2] is None}


class ReceiptTests(ConvertCase):
    def test_the_name_receipts_follow_every_zone_whatever_step_is_the_last(self):
        with NamedPool() as world:
            world.convert("ddr")
            total = len(world.effects)
            self.assertEqual((world.bad_saves, geometry(world)), ([], {0: ("raid6", ALL), 1: ("raid6", ALL)}))
            for number in (1, 2):
                self.assertNotIn(world.part("d4", number)["recovery_name"]["recovery_uuid"], ("old-0", "old-1"))
            self.assertNotIn("recovery_name", world.part("d2", 3), "zone 2 is gone, and no array is left to name")
            self.assertEqual(world.opened.call_count, 1, "three drives reach its band, so a zone with double redundancy can be opened there")
        for point in range(0, total, 2):
            for reboot in (False, True):
                with self.subTest(point=point, reboot=reboot), NamedPool(point) as world:
                    with self.assertRaises(PowerLoss):
                        world.convert("ddr")
                    if reboot:
                        world.reboot()
                    self.finish(world, "ddr", reboot)
                    self.assertEqual((world.bad_saves, world.wrong_receipts(world.saved)), ([], []))


class RefusalTests(ConvertCase):
    def test_a_conversion_that_fails_before_anything_was_converted_leaves_the_pool_as_it_was(self):
        for target in ("ddr", "sdr"):
            with self.subTest(target), pool(redundancy=convert.other(target)) as world:
                before = deepcopy(world.saved)
                world.no_space = {2}
                with self.assertRaisesRegex(TranscendSysError, r"No space left on device.*; nothing was converted, and the pool stays at (sdr|ddr)$") as raised:
                    world.convert(target)
                self.assertTrue(str(raised.exception).endswith(convert.other(target)))
                self.assertEqual(world.saved, before)

    def test_out_of_space_later_keeps_what_is_done_and_says_how_to_go_on(self):
        with pool() as world:
            world.no_space = {1}
            with self.assertRaisesRegex(TranscendSysError, (
                    "No space left on device.*; the conversion is pending, 1 of 4 zones have the new redundancy: finish it with")):
                world.convert("ddr")
            self.assertEqual((geometry(world)[2], world.saved[convert.KEY], rezone.KEY in world.saved), (DOUBLE[2], {"target": "ddr"}, False))
            world.no_space = set()
            world.convert("sdr")
            self.assert_converted(world, "sdr", SINGLE)

    def checked(self, world, used):
        """The real headroom check, with this much data in the pool."""
        world.enter_context(patch.object(ops, "_check_shrink_headroom", REAL_HEADROOM))
        world.enter_context(patch.object(ops, "btrfs_usage", return_value={"used_bytes": used}))

    def test_too_few_drives_too_little_capacity_and_too_little_room_on_the_way_are_refused_before_the_first_step(self):
        capacity = sum(tm.compute_zone_usable(64 * MIB, level, len(members)) for level, members in DOUBLE.values())
        for label, prepare, words in (
                ("drives", lambda w: (w.lose(0), w.lose(1)), "cannot convert trtestrestart to ddr: it needs 3 drives and has 2$"),
                ("capacity", lambda w: self.checked(w, capacity), "cannot convert trtestrestart to ddr: insufficient evacuation headroom"),
                ("single zone", lambda w: setattr(w, "registered", {1: restart.md(0)}), "requires >= 2 btrfs zone devices")):
            with self.subTest(label), pool() as world:
                prepare(world)
                before = deepcopy(world.saved)
                with self.assertRaisesRegex(TranscendSysError, words):
                    world.convert("ddr")
                self.assertEqual((world.saved, world.effects), (before, []))

    def test_the_room_is_counted_on_the_zones_as_they_are_and_not_on_a_fresh_plan(self):
        with pool(redundancy="ddr") as world:
            rest = int(2 * tm.compute_zone_usable(64 * MIB, "raid6", 4) * tm.DEFAULT_REBUILD_MARGIN)  # zone 2 is emptied into the other two first
            world.enter_context(patch.object(ops, "btrfs_usage", side_effect=lambda _m: {"used_bytes": used}))
            used = rest + 1
            with self.assertRaisesRegex(TranscendSysError, rf"^cannot convert trtestrestart to sdr: insufficient room on the way: used={used} room={rest}$"):
                world.convert("sdr")
            self.assertEqual((world.effects, world.saved["redundancy"]), ([], "ddr"))
            used = rest
            world.convert("sdr")
            self.assert_converted(world, "sdr", SINGLE_AGAIN)

    def test_free_ends_give_no_room(self):
        """The drives have free ends that no zone uses. New drives of these sizes would get zones there."""
        shapes = (DOUBLE[1], DOUBLE[2], SINGLE[3])  # while zone 0 is built again; zone 3 leaves the pool at the end
        most = int(sum(tm.compute_zone_usable(64 * MIB, level, len(members)) for level, members in shapes) * tm.DEFAULT_REBUILD_MARGIN)
        for extra in (0, 1):
            with self.subTest(extra=extra), pool() as world:
                for drive in world.saved["drives"]:
                    drive["size_bytes"] += 20 * 64 * MIB
                self.checked(world, most + extra)
                if not extra:
                    world.convert("ddr")
                    self.assertEqual((world.saved["redundancy"], geometry(world)), ("ddr", DOUBLE))
                    continue
                before = deepcopy(world.saved)
                with self.assertRaisesRegex(TranscendSysError, rf"^cannot convert {POOL} to ddr: insufficient room on the way: used={most + 1} room={most}$"):
                    world.convert("ddr")
                self.assertEqual((world.saved, world.effects), (before, []))

    def test_an_interrupted_repair_needs_room_for_a_zone_that_only_lacks_a_slice(self):
        """Zone 2 has double redundancy already, and holds less than the pool's redundancy would allow. Zone 1 lacks a slice of a drive that the others use."""
        shapes = (SINGLE[0], DOUBLE[2], SINGLE[3])
        most = int(sum(tm.compute_zone_usable(64 * MIB, level, len(members)) for level, members in shapes) * tm.DEFAULT_REBUILD_MARGIN)
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            for drive in world.saved["drives"]:
                drive["size_bytes"] += 20 * 64 * MIB
            world.arrays[1]["members"].discard(slice_path(1, 1))
            world.kill_after = 0
            with self.assertRaises(PowerLoss):
                world.reprotect()
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"], geometry(world)[2]), (1, "evacuate", DOUBLE[2]))
            world.effects.clear()
            self.checked(world, most + 1)
            with self.assertRaisesRegex(TranscendSysError, rf"^insufficient evacuation headroom in {POOL}: used={most + 1} ceiling={most}; the conversion is pending, 1 of 4 zones"):
                world.convert("ddr")
            self.assertEqual(world.effects, [("save", None, None)], "nothing was moved, and the repair's journal is withdrawn")

    def test_the_headroom_is_checked_again_before_every_evacuation(self):
        with pool() as world:
            answers = iter([None, None, TranscendSysError("insufficient evacuation headroom")])

            def check(**kwargs):
                self.assertEqual((kwargs["state"]["redundancy"], world.saved["redundancy"]), ("ddr", "sdr"))
                answer = next(answers)
                if answer:
                    raise answer
            world.enter_context(patch.object(ops, "_check_shrink_headroom", side_effect=check))
            with self.assertRaisesRegex(TranscendSysError, (
                    "^cannot convert trtestrestart to ddr: insufficient evacuation headroom; the conversion is pending, 1 of 4 zones")):
                world.convert("ddr")
            self.assertEqual([e for e in world.effects if e[0] == "evacuate"], [("evacuate", 2)])
            self.assertNotIn(rezone.KEY, world.saved)

    def test_a_conversion_that_lacks_only_its_last_save_is_ended_without_another_look_at_the_room(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=4)
            self.assertEqual((world.saved[convert.KEY], convert.unconverted(world.saved, "ddr")), ({"target": "ddr"}, []))
            world.enter_context(patch.object(ops, "_check_shrink_headroom", side_effect=TranscendSysError("insufficient evacuation headroom")))
            world.convert("ddr")
            self.assertEqual(world.effects, [("save", None, None)])
            self.assert_converted(world, "ddr", DOUBLE, LEFT_OUT)

    def test_a_name_that_is_reserved_for_another_array_is_refused_before_the_first_step(self):
        with pool() as world:
            world.enter_context(patch.object(alias, "_mapped_name_holder",
                                             side_effect=lambda path: ("/dev/md77", None) if path.endswith("_z0") else (None, None)))
            with self.assertRaisesRegex(TranscendSysError, "mdadm reserves the name for /dev/md77"):
                world.convert("ddr")
            self.assertEqual((world.effects, convert.KEY in world.saved), ([], False))

    def test_an_unmounted_pool_is_not_converted_and_the_same_redundancy_changes_nothing(self):
        with pool() as world:
            world.convert("sdr")
            self.assertEqual(world.effects, [])
            world.enter_context(patch.object(ops, "_is_mounted", return_value=False))
            with self.assertRaisesRegex(TranscendSysError, "must be mounted to convert redundancy"):
                world.convert("ddr")
            world.convert("sdr")
            self.assertEqual(world.effects, [])

    def test_other_commands_name_both_ways_to_end_a_pending_conversion(self):
        common = {"pool": POOL, "state_dir": "/mock", "loop_only": True}
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            for name, command in (("add", lambda: ops.cmd_add(device="/dev/loop7", force_wipe=False, **common)),
                                  ("remove", lambda: ops.cmd_remove(target="d1", **common)), ("relayout", lambda: ops.cmd_relayout(**common))):
                with self.subTest(name), self.assertRaisesRegex(TranscendSysError, (
                        "^pending conversion to ddr; finish it with `set-redundancy --pool trtestrestart --redundancy ddr`, or go back with "
                        "`set-redundancy --pool trtestrestart --redundancy sdr`$")):
                    command()
            self.assertEqual(world.effects, [])
            state = ops._load_operational_state("/mock", POOL, True, allow_conversion=True)
            self.assertEqual(state[convert.KEY], {"target": "ddr"})

    def test_a_conversion_does_not_start_beside_another_pending_operation(self):
        for key, value, words in (("pending_reprotect", {"zone_idx": 2, "phase": "clear"}, "^pending zone reprotection; run reprotect first"),
                                  (journaling.KEY, {"zone_idx": 1, "pieces": [{"zone_idx": 4}], "done": [], "phase": "planned"},
                                   "^pending split of zone 1 into zones 4"),
                                  ("pending_reclaim", {"zone_idx": 1}, "^a repair of zone 1 is unfinished: run reprotect first$")):
            with self.subTest(key), pool() as world:
                world.saved[key] = value
                with self.assertRaisesRegex(TranscendSysError, words):
                    world.convert("ddr")
                self.assertEqual(world.effects, [])

    def test_a_zone_in_the_middle_is_not_handed_to_a_replace(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("evacuate", 2))
            with self.assertRaisesRegex(TranscendSysError, "^pending zone reprotection; run reprotect first"):
                ops.cmd_replace(pool=POOL, old_target="d1", new_device="/dev/loop7", state_dir="/mock", loop_only=True, force_wipe=False)
            self.assertEqual(world.effects, [])

    def test_between_two_zones_a_replace_and_a_scrub_can_run(self):
        with ExitStack() as stack:
            self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            stack.enter_context(patch.object(ext, "validate_target_device", side_effect=TranscendSysError("reached the replace")))
            with self.assertRaisesRegex(TranscendSysError, "reached the replace"):
                ops.cmd_replace(pool=POOL, old_target="d1", new_device="/dev/loop7", state_dir="/mock", loop_only=True, force_wipe=False)
            scrub = stack.enter_context(patch.object(ops, "with_damage_hint"))
            stack.enter_context(patch.object(ops, "btrfs_scrub_summary"))
            ops.cmd_scrub(pool=POOL, state_dir="/mock", loop_only=True)
            scrub.assert_called_once()


class PlanTests(unittest.TestCase):
    def state(self, *shapes):
        zones = [{"zone_idx": idx, "raid_level": level, "raid_devices": width, "span_bytes": span * MIB,
                  "usable_bytes": tm.compute_zone_usable(span * MIB, level, width)} for idx, (level, width, span) in enumerate(shapes)]
        return {"pool": "p", "redundancy": "sdr", "zones": zones}

    def test_no_array_belongs_to_both_redundancies(self):
        for count in range(2, 13):
            single, double = tm.select_zone_geometry(count, "sdr"), tm.select_zone_geometry(count, "ddr")
            self.assertEqual(tm.zone_redundancy(*single), "sdr")
            if double:
                self.assertEqual(tm.zone_redundancy(*double), "ddr")

    def test_degraded_zones_come_first_zones_without_enough_drives_last_and_else_the_highest(self):
        state = self.state(("raid5", 4, 64), ("raid5", 4, 64), ("raid1", 2, 64), ("raid5", 3, 64), ("raid6", 4, 64), ("raid6", 4, 64))
        usable = {0: 4, 1: 4, 2: 2, 3: 3, 4: 3, 5: 4}
        rows = convert.plan(state, "ddr", usable, {0, 4})
        self.assertEqual([z["zone_idx"] for z, _ in rows], [4, 0, 3, 1, 2], "zone 5 is converted and whole")
        self.assertEqual([after for _, after in rows], [60 * MIB, 120 * MIB, 60 * MIB, 120 * MIB, 0])

    def test_the_room_is_the_least_of_all_steps(self):
        state = self.state(("raid5", 3, 64), ("raid5", 3, 64), ("raid1", 2, 64))  # 120, 120 and 60 MiB
        steps = lambda usable: convert.plan(state, "ddr", usable, set())
        self.assertEqual(convert.room(state, steps({0: 3, 1: 3, 2: 2})), 120 * MIB, "60 + 60 while zone 2 leaves")
        small = self.state(("raid5", 3, 64), ("raid1", 2, 64))
        self.assertEqual(convert.room(small, convert.plan(small, "ddr", {0: 3, 1: 2}, set())), 60 * MIB)
        down = self.state(("raid6", 4, 64), ("raid1", 3, 64))  # 120 and 60 MiB
        self.assertEqual(convert.room(down, convert.plan(down, "sdr", {0: 4, 1: 3}, set())), 120 * MIB, "zone 1 is emptied first, then 60 grow to 120")
        self.assertEqual(convert.room(down, convert.plan(down, "sdr", {0: 4, 1: 3}, {0})), 60 * MIB, "zone 0 is degraded and comes first")

    def test_a_turn_changes_the_zone_of_a_conversion_and_not_the_zone_of_a_repair(self):
        state = dict(self.state(), pending_reprotect={"redundancy": "ddr"})
        convert.begin(state, "sdr")
        self.assertEqual((state[convert.KEY], state["pending_reprotect"]), ({"target": "sdr"}, {"redundancy": "sdr"}))
        state["pending_reprotect"] = {"zone_idx": 1}
        convert.begin(state, "ddr")
        self.assertEqual((state[convert.KEY], state["pending_reprotect"], state["redundancy"]), ({"target": "ddr"}, {"zone_idx": 1}, "sdr"))

    def test_only_a_conversion_that_has_converted_nothing_is_withdrawn(self):
        state = dict(self.state(("raid6", 4, 64), ("raid6", 4, 64)), pending_conversion={"target": "sdr"})
        self.assertTrue(convert.withdraw(state))
        self.assertEqual((state["redundancy"], convert.KEY in state), ("ddr", False))
        for change in ({"pending_reprotect": {"zone_idx": 1}}, {"zones": self.state(("raid6", 4, 64), ("raid5", 4, 64))["zones"]}):
            state = dict(self.state(("raid6", 4, 64), ("raid6", 4, 64)), pending_conversion={"target": "sdr"}, **change)
            self.assertFalse(convert.withdraw(state))
            self.assertEqual((state["redundancy"], state[convert.KEY]), ("sdr", {"target": "sdr"}))

    def test_a_pool_gets_only_the_redundancy_that_all_its_zones_have(self):
        with self.assertRaises(AssertionError):
            convert.commit(dict(self.state(("raid6", 4, 64), ("raid5", 4, 64)), pending_conversion={"target": "ddr"}), "ddr")


class GeometryTests(unittest.TestCase):
    """What a zone is built as: for the redundancy its conversion names, else for the pool's."""

    def test_the_level_follows_the_conversion_until_the_zone_has_lost_a_slice(self):
        for slices, wanted, pools, count, level in (
                (4, "ddr", "sdr", 4, ("raid6", 4)), (4, "ddr", "sdr", 3, ("raid5", 3)), (4, "ddr", "sdr", 2, ("raid1", 2)), (4, "ddr", "sdr", 1, None),
                (3, "ddr", "sdr", 3, ("raid1", 3)), (3, "ddr", "sdr", 2, ("raid1", 2)), (2, "ddr", "sdr", 2, None), (4, "sdr", "sdr", 4, ("raid5", 4)),
                (None, None, "sdr", 3, ("raid5", 3)), (None, None, "ddr", 2, None)):
            journal = {"redundancy": wanted, "slices": slices} if wanted else {}
            with self.subTest(slices=slices, wanted=wanted, pool=pools, count=count):
                self.assertEqual(rezone._geometry({"redundancy": pools}, journal, count), level)

    def test_single_redundancy_on_one_slice_fewer_has_the_room_that_double_redundancy_was_planned_with(self):
        for count in range(3, 33):
            planned, left = tm.select_zone_geometry(count, "ddr"), tm.select_zone_geometry(count - 1, "sdr")
            self.assertEqual(tm.compute_zone_usable(64 * MIB, *planned), tm.compute_zone_usable(64 * MIB, *left))

    def test_a_recorded_array_keeps_the_level_it_was_recorded_with(self):
        zone = {"zone_idx": 0, "span_bytes": 64 * MIB, "members": [{"drive_id": d, "part_path": "p"} for d in ALL]}
        pending = {"recovery_uuid": "u", "recovery_member_ids": ALL, "recovery_geometry": ["raid6", 4], "phase": "add"}
        target, _parts, uuid = resume._pending_boot_target({"redundancy": "sdr"}, zone, [], pending)
        self.assertEqual((target["raid_level"], target["raid_devices"], target["usable_bytes"], uuid), ("raid6", 4, 120 * MIB, "u"))
        self.assertEqual(resume._rebuilt_for_members({"redundancy": "sdr"}, zone, ALL)["raid_level"], "raid5")

    def test_the_proof_of_a_blank_rebuild_uses_the_recorded_level(self):
        seen = []
        pending = {"recovery_uuid": "new", "recovery_member_ids": ALL, "recovery_geometry": ["raid6", 4], "uuid": "old", "phase": "clear", "parts": {}}
        with patch.object(alias, "_owner_journal", return_value=pending), patch.object(alias, "_journal_matches_state", return_value=True), \
                patch.object(alias.removal, "_rebuilt_for_members", side_effect=lambda s, z, ids, geometry=None: seen.append((ids, geometry))):
            with self.assertRaisesRegex(TranscendSysError, "cannot prove degraded rebuild checkpoint geometry"):
                alias._blank_rebuild_evidence({}, {}, pending)
        self.assertEqual(seen, [(ALL, ["raid6", 4])])

    def test_another_level_gets_another_uuid_and_the_same_one_keeps_it(self):
        members = [{"drive_id": d, "part_path": f"/{d}"} for d in ALL]
        for recorded, superseded in ((["raid6", 4], ["old"]), (["raid5", 4], None), (None, None)):
            journal = {"roster": ALL, "recovery_uuid": "old", "recovery_member_ids": ALL, **({"recovery_geometry": recorded} if recorded else {})}
            with self.subTest(recorded=recorded), patch.object(rezone.removal, "_prepare_blank_rebuild"), \
                    patch.object(rezone, "_checkpoint", return_value=None), \
                    patch.object(rezone, "_pinned", side_effect=RuntimeError("far enough")), self.assertRaisesRegex(RuntimeError, "far enough"):
                rezone._create({}, {}, journal, members, ("raid5", 4), Mock(), Mock())
            self.assertEqual((journal.get("superseded"), journal["recovery_uuid"] == "old", journal["recovery_geometry"]),
                             (superseded, superseded is None, ["raid5", 4]))


class MountTests(ConvertCase):
    def test_a_torn_removal_of_a_conversions_zone_may_be_finished_at_the_boot(self):
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", 2, "evacuate"))
            self.assertEqual(half_removed.in_transit(world.saved, {}), {2})
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            self.assertEqual(half_removed.in_transit(world.saved, {}), set(), "between two zones no array is on the move")

    def test_new_zones_that_are_being_opened_may_leave_an_array_behind_but_no_saved_zone_may_lack_its_own(self):
        state = {"btrfs_uuid": "f", journaling.KEY: {"zone_idx": None}}
        self.assertEqual(half_removed.in_transit(state, {}), {None})
        for idle, finished in ((set(), True), ({1}, False)):
            plain = Mock(side_effect=[half_removed.MountFailed("missing device"), "f"])
            with self.subTest(idle=idle), patch.object(half_removed, "_mount_degraded", return_value=True), patch.object(half_removed, "_take_out") as take_out:
                if finished:
                    self.assertEqual(half_removed.mount(plain, state, "/mnt", ["/dev/md1"], idle, {}, []), "f")
                else:
                    with self.assertRaises(half_removed.MountFailed):
                        half_removed.mount(plain, state, "/mnt", ["/dev/md1"], idle, {}, [])
                self.assertEqual(take_out.called, finished)


class OpeningTests(split.SplitCase):
    """After the change to single redundancy, two drives can protect what they share above the highest zone. The split's simulated
    disks and kernel run this part."""

    def opening(self, tail="partitioned"):
        """Nothing above zone 0 is used yet. d0 and d1 have 128 MiB there, in one partition each (or in none), and d2 has 64 MiB."""
        state = split.pool_state()
        state["zones"] = state["zones"][:1]
        for drive in state["drives"][:2]:
            drive["partitions"][1]["zone_idx"] = None
            if tail != "partitioned":
                del drive["partitions"][1]
        state["unprotected_tails"] += [{"drive_id": d, "start_byte": split.Z1[0], "span_bytes": split.Z1[1], "part_num": 2 if tail == "partitioned" else None,
                                        "part_path": split.part_path(split.DISK[d], 2) if tail == "partitioned" else None} for d in ("d0", "d1")]
        world = split.World(state, split.tempfile.mkdtemp(dir=self.dir.name))
        online = [tm.DriveSpec(d["drive_id"], d["path"], d["size_bytes"]) for d in state["drives"]]
        run.open_zones(state, ext.plan_upper_bands(state, online, ops._subdivide_span))
        ops.save_state(world.tmp, split.POOL, state)
        return world

    def finish(self, world, command="set-redundancy"):
        with ExitStack() as stack:
            world.patches(stack)
            if command == "relayout":
                return ops.cmd_relayout(pool=split.POOL, state_dir=world.tmp, loop_only=True)
            stack.enter_context(patch.object(ops, "_surviving_ids_and_degraded",
                                             lambda s: ({d["drive_id"] for d in s["drives"] if d["path"] in world.attached}, set())))
            if command == "reprotect":
                return ops.cmd_reprotect(pool=split.POOL, state_dir=world.tmp, loop_only=True)
            return ops.cmd_set_redundancy(pool=split.POOL, target_redundancy="sdr", state_dir=world.tmp, loop_only=True)

    def killed(self, world, nth):
        world.kill_after(nth)
        with self.assertRaises(split.Killed):
            self.finish(world)
        world.kill = None

    def test_the_plan_cuts_the_bands_like_new_ones_and_numbers_the_zones_past_all_others(self):
        for tail in ("partitioned", "unpartitioned"):
            world = self.opening(tail)
            state = world.load()
            journal = state[journaling.KEY]
            with self.subTest(tail):
                self.assertEqual((journal["zone_idx"], journal["phase"], journal["done"], state["next_zone_idx"]), (None, "cleared", [], 6))
                self.assertEqual([(p["zone_idx"], p["start_byte"] // MIB, p["span_bytes"] // MIB, p["member_ids"]) for p in journal["pieces"]],
                                 [(2, 68, 32, ["d0", "d1", "d2"]), (3, 100, 32, ["d0", "d1", "d2"]), (4, 132, 32, ["d0", "d1"]), (5, 164, 32, ["d0", "d1"])])
                old = {did: [[2, f"guid-{did}-2"]] if tail == "partitioned" else [] for did in ("d0", "d1")}
                for did, numbers in (("d0", [2, 3, 4, 5]), ("d1", [2, 3, 4, 5]), ("d2", [2, 3])):
                    slots = [p["slots"][did] for p in journal["pieces"] if did in p["slots"]]
                    self.assertEqual([(s["part_num"], s["delete"]) for s in slots], [(n, old.get(did, []) if n == 2 else []) for n in numbers])
                identities = [s["partuuid"] for p in journal["pieces"] for s in p["slots"].values()] + [p["md_uuid"] for p in journal["pieces"]]
                self.assertEqual(len(set(identities)), 14, "every partition and every array has an identity of its own")
                self.assertEqual([len(d["partitions"]) for d in state["drives"]], [2, 2, 1] if tail == "partitioned" else [1, 1, 1],
                                 "the plan changes no drive record")

    def test_a_zone_number_is_never_given_out_twice(self):
        state = split.pool_state()
        state["zones"] = state["zones"][:1]
        for drive in state["drives"][:2]:
            del drive["partitions"][1]
        online = [tm.DriveSpec(d["drive_id"], d["path"], d["size_bytes"]) for d in state["drives"]]
        for counter, first in ((None, 1), (0, 1), (9, 9)):
            state["next_zone_idx"] = counter
            if counter is None:
                del state["next_zone_idx"]
            self.assertEqual(ext.plan_upper_bands(state, online, ops._subdivide_span)[0]["zone_idx"], first)

    def test_killed_after_any_command_the_rerun_opens_the_same_zones(self):
        reference = self.opening()
        self.finish(reference)
        expected, total = split.shape(self.assert_consistent(reference)), len(reference.commands)
        self.assertEqual([(z[0], z[3], z[4]) for z in expected["zones"]], [(0, "raid5", 3), (2, "raid5", 3), (3, "raid5", 3), (4, "raid1", 2), (5, "raid1", 2)])
        self.assertEqual((expected["tails"], expected["next"]), ([], 6))
        for command in ("set-redundancy", "relayout", "reprotect"):
            for nth in range(1, total + 1):
                for cycle in (False, True):
                    with self.subTest(command=command, nth=nth, cycle=cycle):
                        world = self.opening()
                        self.killed(world, nth)
                        if cycle:
                            world.power_cycle()
                        self.finish(world, command)
                        self.assertEqual(split.shape(self.assert_consistent(world)), expected)

    def test_a_drive_that_is_lost_on_the_way_is_left_out_and_what_it_alone_shared_stays_unprotected(self):
        world = self.opening()
        self.killed(world, 1)
        world.lose("d1")
        self.finish(world)
        state = world.load()
        self.assertEqual([(z["zone_idx"], z["raid_level"], [m["drive_id"] for m in z["members"]]) for z in state["zones"]],
                         [(0, "raid5", ["d0", "d1", "d2"]), (2, "raid1", ["d0", "d2"]), (3, "raid1", ["d0", "d2"])])
        self.assertNotIn(journaling.KEY, state)
        self.assertEqual(sorted((t["start_byte"] // MIB, t["span_bytes"] // MIB) for t in state["unprotected_tails"] if t["drive_id"] == "d0"),
                         [(132, 32), (164, 32)])

    def test_the_journal_says_that_zones_are_opened_and_relayout_finishes_it(self):
        world = self.opening()
        state = world.load()
        self.assertEqual(journaling.refusal(state), "pending opening of new zones 2, 3, 4, 5; finish it with `relayout --pool trtest80`")
        self.assertTrue(journaling.opens_only(state))
        self.assertFalse(journaling.opens_only({journaling.KEY: {"zone_idx": 0}}))
        self.assertEqual(self.finish(world, "relayout")["relayout_done"], {"zone_idx": None, "pieces": [2, 3, 4, 5]})
        self.assertEqual([z["zone_idx"] for z in self.assert_consistent(world)["zones"]], [0, 2, 3, 4, 5])

    def test_nothing_is_recorded_when_no_band_can_be_opened(self):
        state = split.pool_state()
        before = deepcopy(state)
        online = [tm.DriveSpec(d["drive_id"], d["path"], d["size_bytes"]) for d in state["drives"]]
        run.open_zones(state, ext.plan_upper_bands(state, online, ops._subdivide_span))
        self.assertEqual(state, before)


class OpeningAfterConversionTests(ConvertCase):
    def test_the_new_zones_are_recorded_by_the_save_that_ends_the_conversion(self):
        with pool(redundancy="ddr") as world:
            piece, saves = {"zone_idx": 9}, []

            def plan(state, online, _cut):
                saves.append((state["redundancy"], [d.drive_id for d in online]))
                return [piece]

            def save(directory, name, state):
                saves.append((state["redundancy"], state.get(convert.KEY), state.get(journaling.KEY)))
                world.save(directory, name, state)
            world.enter_context(patch.object(ops, "plan_upper_bands", plan))
            world.enter_context(patch.object(ops, "save_state", save))
            world.convert("sdr")
            self.assertEqual(saves.pop(0), ("sdr", ALL), "before it begins, to check the names")
            at = saves.index(("sdr", ALL))
            self.assertEqual(saves[at - 1], ("sdr", {"target": "sdr"}, None))
            self.assertEqual(saves[at + 1], ("sdr", None, {"zone_idx": None, "phase": "cleared", "pieces": [piece], "done": []}))
            self.assertEqual((world.opened.call_count, world.saved["next_zone_idx"]), (1, 10))

    def test_a_new_zone_whose_name_is_taken_stops_the_conversion_before_it_begins(self):
        with pool(redundancy="ddr") as world:
            world.enter_context(patch.object(ops, "plan_upper_bands", lambda state, online, _cut: [{"zone_idx": 9, "for": state["redundancy"], "on": [d.drive_id for d in online]}]))
            check = world.enter_context(patch.object(ops.rebuild_alias, "require_unused_names", side_effect=TranscendSysError("the name is taken")))
            before = deepcopy(world.saved)
            with self.assertRaisesRegex(TranscendSysError, "^the name is taken$"):
                world.convert("sdr")
            check.assert_called_once_with(POOL, [{"zone_idx": 9, "for": "sdr", "on": ALL}])
            self.assertEqual((world.effects, world.saved), ([], before))
            check.side_effect = None
            world.convert("sdr")
            self.assertEqual((world.saved["redundancy"], check.call_count), ("sdr", 2))

    def test_the_names_are_looked_at_again_after_an_interruption(self):
        """Disks of an earlier pool can have been attached since."""
        for name, times in (("require_unused_names", 2), ("require_own_names", 2)):
            with self.subTest(name=name), pool(kill_after=12, redundancy="ddr") as world:
                world.enter_context(patch.object(ops, "plan_upper_bands", lambda state, online, _cut: [{"zone_idx": 9}]))
                check = world.enter_context(patch.object(ops.rebuild_alias, name))
                with self.assertRaises(PowerLoss):
                    world.convert("sdr")
                world.reboot()
                check.side_effect = TranscendSysError("the name is taken")
                with self.assertRaisesRegex(TranscendSysError, "^the name is taken; the conversion is pending, 1 of 3 zones have the new redundancy: finish it with"):
                    world.convert("sdr")
                self.assertEqual((world.saved[convert.KEY], world.opened.call_count, check.call_count), ({"target": "sdr"}, 0, times))
                check.side_effect = None
                world.convert("sdr")
                self.assertEqual((world.saved["redundancy"], world.opened.call_count, check.call_count), ("sdr", 1, times + 1), "once for each run")

    def test_a_mirror_that_had_to_leave_is_opened_again_on_the_partitions_it_had(self):
        with pool() as world:
            world.convert("ddr")
            recorded = []
            world.opened.side_effect = lambda state, helpers, save: (recorded.append(deepcopy(state[journaling.KEY])), world.open_zones(state, helpers, save))
            world.convert("sdr")
            (piece,) = recorded[0]["pieces"]
            self.assertEqual((piece["zone_idx"], piece["start_byte"], piece["span_bytes"], piece["member_ids"]),
                             (3, (4 + 3 * 64) * MIB, 64 * MIB, ["d2", "d3"]))
            self.assertEqual({did: (slot["part_num"], slot["partuuid"], slot["delete"]) for did, slot in piece["slots"].items()},
                             {"d2": (4, "GPT-loop2p4", []), "d3": (4, "GPT-loop3p4", [])})

    def test_openings_that_were_interrupted_are_finished_first_whatever_is_asked_for(self):
        for asked, redundancy in (("sdr", "sdr"), ("ddr", "ddr")):
            with self.subTest(asked), pool(redundancy="sdr") as world:
                world.saved[journaling.KEY] = {"zone_idx": None, "phase": "cleared", "pieces": [{"zone_idx": 9}], "done": []}
                world.convert(asked)
                self.assertEqual((world.opened.call_count, world.saved["redundancy"], journaling.KEY in world.saved), (1, redundancy, False))
                self.assertEqual(world.effects[0], ("save", None, None))

    def test_a_drive_without_a_place_in_any_zone_is_marked_before_zones_are_opened(self):
        with pool() as world:
            world.saved[journaling.KEY] = {"zone_idx": None, "phase": "cleared", "pieces": [{"zone_idx": 9}], "done": []}
            restart.fail_in_place(world, 1)
            seen = []

            def opening(state, helpers, save):
                seen.append({d["drive_id"]: d["status"] for d in state["drives"]})
                world.open_zones(state, helpers, save)
            world.opened.side_effect = opening
            world.convert("sdr")
            self.assertEqual(seen[0]["d1"], "failed")


REAL_HEADROOM = ops._check_shrink_headroom


class ReportTests(unittest.TestCase):
    STATE = {"pool": "p", "redundancy": "sdr", "pending_conversion": {"target": "ddr"},
             "zones": [{"raid_level": "raid6", "raid_devices": 4}, {"raid_level": "raid5", "raid_devices": 4}]}

    def test_the_status_line_says_how_far_it_got_and_how_to_end_it(self):
        both = "finish it with `set-redundancy --pool p --redundancy ddr`, or go back with `set-redundancy --pool p --redundancy sdr`"
        for running, end in ((False, f"It was interrupted: {both}."), (True, "A pool operation holds the lock. Check status when it finishes."),
                             (None, "Cannot read the pool lock. Check for an active operation before you go on.")):
            with self.subTest(running=running):
                self.assertEqual(convert.report(self.STATE, running), {
                    "pending_conversion": {"target": "ddr"}, "conversion_in_progress": running,
                    "conversion_status": f"Conversion to ddr: 1 of 2 zones have the new redundancy. {end}"})
        self.assertEqual(convert.report({"zones": []}, None), {"pending_conversion": None, "conversion_status": None, "conversion_in_progress": None})

    def status(self, state, active):
        with ExitStack() as stack:
            for name, value in (("_load_operational_state", lambda *a, **k: state), ("_is_mounted", lambda _m: True),
                                ("btrfs_usage", lambda _m: {"device_size_bytes": 0, "used_bytes": 0, "free_est_bytes": 0}),
                                ("_collect_zone_views", lambda *_a: ([], 0, 0)), ("_collect_drive_views", lambda _d: ([], []))):
                stack.enter_context(patch.object(ops, name, value))
            self.view = stack.enter_context(patch.object(ops, "relayout_view", return_value={"splits": []}))
            stack.enter_context(patch.object(ops, "_pool_operation_active", return_value=active))
            return ops.cmd_status(pool="trtest", state_dir="/s", loop_only=True)

    def test_status_reports_a_pending_conversion_and_plans_no_splits_meanwhile(self):
        plain = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/m", "drives": [], "unprotected_tails": [],
                 "zones": [{"zone_idx": 0, "raid_level": "raid5", "raid_devices": 4, "usable_bytes": 1}]}
        status = self.status(plain, True)
        self.assertEqual((status["conversion_status"], status["conversion_in_progress"], status["relayout"]), (None, None, {"splits": []}))
        status = self.status(dict(plain, pending_conversion={"target": "ddr"}), True)
        self.assertEqual((status["pending_conversion"], status["conversion_in_progress"], status["relayout"]), ({"target": "ddr"}, True, None))
        self.assertIn("0 of 1 zones", status["conversion_status"])
        self.view.assert_not_called()

    def test_the_command_line_prints_the_status_line(self):
        data = {"pool": "p", "mountpoint": "/m", "state": "PROTECTED", "redundancy": "sdr", "raw_bytes": 0, "protected_usable_bytes": 0, "used_bytes": 0,
                "free_est_bytes": 0, "unprotected_tail_bytes": 0, "drives": [], "zones": []}
        for extra, shown in (({"conversion_status": "Conversion to ddr: half done."}, True), ({"conversion_status": None}, False), ({}, False)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli._print_status(dict(data, **extra))
            self.assertEqual("  Conversion to ddr: half done.\n" in out.getvalue(), shown)
            self.assertNotIn("None", out.getvalue())


class ConversionStatusTests(ConvertCase):
    def test_the_status_of_a_pool_in_a_conversion_can_be_read(self):
        with ExitStack() as stack:
            self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            status = restart.REAL_STATUS(pool=POOL, state_dir="/mock", loop_only=True)
            self.assertEqual((status["redundancy"], status[convert.KEY], status["conversion_in_progress"]), ("sdr", {"target": "ddr"}, False))
            self.assertIn("Conversion to ddr: 1 of 4 zones have the new redundancy. It was interrupted: finish it with", status["conversion_status"])


class MonitorTests(unittest.TestCase):
    BASE = {"degraded_zones": 0, "missing_zones": 0, "mounted": True, "zones": [], "drives": [{"status": "online"}]}

    def monitor(self, *looks, after=None):
        """What monitor does when status answers with these, one after the other."""
        with patch.object(ops, "cmd_status", side_effect=[dict(self.BASE, **look) for look in looks]) as status, patch.object(ops, "_note_use"), \
                patch.object(ops, "cmd_reprotect", return_value=dict(self.BASE, **(after or {}))) as reprotect:
            result = ops.cmd_monitor(pool="trtest", state_dir="/s", loop_only=True)
        self.assertEqual(status.call_count, len(looks))
        return result["action"], reprotect.called

    def running(self, phase="evacuate", first=0, second=0, drive="online"):
        """A conversion that works on zone 1 of two; first and second are how many members the zones lack, -1 when the array is gone."""
        return {"pending_conversion": {"target": "ddr"}, "conversion_in_progress": True, "pending_reprotect": {"zone_idx": 1, "phase": phase},
                "zones": [{"zone_idx": 0, "degraded": first}, {"zone_idx": 1, "degraded": second}], "drives": [{"status": "online"}, {"status": drive}],
                "degraded_zones": (first > 0) + (second > 0), "missing_zones": (first < 0) + (second < 0)}

    def test_a_running_conversion_is_left_alone(self):
        for phase, second in (("evacuate", 0), ("clear", 0), ("clear", -1), ("clear", 1), ("add", 1), ("add", 0)):
            with self.subTest(phase=phase, second=second):
                self.assertEqual(self.monitor(self.running(phase, second=second)), ("conversion_in_progress", False))

    def test_what_lacks_redundancy_beside_the_zone_that_is_built_is_reported(self):
        for phase, first, second, drive in (("evacuate", 1, 0, "online"), ("clear", 1, -1, "online"), ("add", -1, 0, "online"), ("evacuate", 0, 1, "online"),
                                            ("clear", 0, -1, "missing"), ("evacuate", 0, 0, "missing")):
            hurt = self.running(phase, first, second, drive)
            with self.subTest(phase=phase, first=first, second=second, drive=drive):
                self.assertEqual(self.monitor(hurt, hurt), ("alert_only", False))

    def test_only_a_second_look_counts_because_the_command_goes_on_between_two_reads(self):
        hurt = self.running("evacuate", second=-1)  # zone 1 was emptied and stopped after the state had been read
        self.assertEqual(self.monitor(hurt, self.running("clear", second=-1)), ("conversion_in_progress", False))
        self.assertEqual(self.monitor(hurt, {}), ("none", False), "it has ended meanwhile")
        left = {"pending_conversion": {"target": "ddr"}, "conversion_in_progress": False}
        self.assertEqual(self.monitor(hurt, dict(left, degraded_zones=1), after=left), ("alert_only", True), "it has stopped meanwhile")

    def test_an_interrupted_conversion_is_an_alert_also_after_the_monitor_has_repaired_the_pool(self):
        pending = {"pending_conversion": {"target": "ddr"}, "conversion_in_progress": False}
        self.assertEqual(self.monitor(pending), ("alert_only", False))
        self.assertEqual(self.monitor(dict(pending, degraded_zones=1), after=pending), ("alert_only", True))
        self.assertEqual(self.monitor(dict(pending, pending_reprotect={"zone_idx": 1}), after=pending), ("alert_only", True))
        self.assertEqual(self.monitor({"degraded_zones": 1}), ("auto_reprotected", True))
        self.assertEqual(self.monitor({}), ("none", False))


class ReprotectStatusTests(ConvertCase):
    def test_reprotect_reads_the_status_after_it_has_let_go_of_the_lock(self):
        """Otherwise its own lock makes a pending conversion look like a running one, and monitor would not report it."""
        with ExitStack() as stack:
            world = self.killed(stack, "ddr", ("save", None, None), occurrence=1)
            held = []

            @contextmanager
            def lock(*_args):
                held.append(True)
                yield
                held.clear()
            stack.enter_context(patch.object(ops, "pool_lock", lock))
            stack.enter_context(patch.object(ops, "cmd_status", side_effect=lambda **_k: {"held": list(held)}))
            self.assertEqual(world.reprotect(), {"held": []})
            self.assertEqual(world.convert("ddr"), {"held": []})


class WidenTests(unittest.TestCase):
    def test_a_replacement_widens_each_zone_at_the_redundancy_it_has(self):
        for level, width, redundancy in (("raid6", 4, "ddr"), ("raid1", 3, "ddr"), ("raid5", 4, "sdr"), ("raid1", 2, "sdr")):
            widen = Mock()
            with self.subTest(level=level, width=width):
                ext._widen_step(state={"redundancy": "sdr", "mountpoint": "/m"}, z={"raid_level": level, "raid_devices": width}, step={"part_num": 1},
                                journal={"new_id": "d9"}, new_part="/dev/x", state_dir="/s", pool="p",
                                helpers={"save_state": Mock(), "widen_existing_zone": widen})
                self.assertEqual(widen.call_args.kwargs["redundancy"], redundancy)


    def test_a_replacement_opens_no_zone_while_a_conversion_is_pending(self):
        """On the way from double to single redundancy two drives could share a band that the new one does not reach. Planned now, it would get a
        partition behind its own end. The conversion's end opens the band."""
        size = {"d0": 64, "d1": 64, "d2": 64, "d3": 192, "d4": 192}
        state = {"redundancy": "sdr", "min_zone_bytes": 64 * MIB, "zones": [{"zone_idx": 0, "start_byte": 4 * MIB, "span_bytes": 64 * MIB}],
                 "drives": [{"drive_id": did, "path": f"/dev/{did}", "size_bytes": tm.GPT_HEAD_BYTES + tm.GPT_TAIL_BYTES + span * MIB, "status": "online",
                             "partitions": [{"part_num": 1, "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "zone_idx": 0}]} for did, span in size.items()]}
        plans = {}
        with patch.object(ops, "_drive_present", return_value=True):
            for reach in (64, 192):
                for pending in (None, {"target": "sdr"}, {"target": "ddr"}):
                    zones, tails = ops._plan_tail_unlocks(dict(state, pending_conversion=pending), "new", (4 + reach) * MIB)
                    plans[reach, bool(pending)] = ([(z["start_byte"] // MIB, z["member_ids"]) for z in zones], sorted({t["drive_id"] for t in tails}))
        self.assertEqual(plans[192, False][0], [(68, ["d3", "d4", "new"]), (132, ["d3", "d4", "new"])], "without a conversion the new drive's bands are opened")
        self.assertEqual((plans[64, True], plans[192, True]), (([], ["d3", "d4"]), ([], ["d3", "d4", "new"])))
        self.assertEqual(plans[64, False], ([], ["d3", "d4"]), "nor is a band that it does not reach")


class UsableSliceTests(unittest.TestCase):
    def test_absent_quarantined_failed_and_placeholder_slices_are_not_counted(self):
        member = lambda did, **more: {"drive_id": did, "part_num": 1, "part_path": f"/{did}", **more}
        part = lambda **more: {"part_num": 1, "part_path": "/x", "start_byte": 0, "span_bytes": 1, "zone_idx": 0, **more}
        state = {"zones": [{"zone_idx": 0, "members": [member("d0"), member("d1"), member("d2"), member("d3"), member("d4", quarantined_slot=True)]}],
                 "drives": [{"drive_id": "d0", "partitions": [part()]}, {"drive_id": "d1", "partitions": [part(reclaim_failed=True)]},
                            {"drive_id": "d2", "partitions": [part(md_failure={"zone_idx": 0, "reason": "md_faulty"})]},
                            {"drive_id": "d3", "partitions": [part()]}, {"drive_id": "d4", "partitions": [part()]}]}
        self.assertEqual(ops._usable_slices(state, {"d0", "d1", "d2", "d4"}), {0: 1})
        self.assertEqual(ops._usable_slices(state, {"d0", "d1", "d2", "d3", "d4"}), {0: 2})


if __name__ == "__main__":
    unittest.main()
