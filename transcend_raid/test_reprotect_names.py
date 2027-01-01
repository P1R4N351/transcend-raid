"""Name receipts and stale claims across a journaled reprotect.

Receipts (recovery_name) say which array is a zone's current one, so that assemble can take the zone's
name back from the old array of a drive that returns. A rebuild without a journal wrote them after its last step. The journaled
rebuild can stop anywhere, so it checks them before its first step and writes them with the zone's new record. In every
state that reaches the disk, the receipts of a zone that no journal owns must name the array that zone has. The
old slices of a drive without receipts are found by the zone they belonged to, so a rebuild must not forget it."""
import os
import unittest
from contextlib import ExitStack
from copy import deepcopy
from unittest.mock import patch

import transcend_ops as ops
import transcend_quarantine as quarantine
import transcend_rebuild_alias as alias
import transcend_remove_resume as resume
import transcend_returning_alias as returning
import transcend_zone_rebuild as rezone
from test_reprotect_restart import FSID, POOL, SDR, PowerLoss, RestartCase, World, clean_run, md, slice_path, stale_dev, zone_of
from transcend_sys import AmbiguousLabelError, TranscendSysError


def receipt(idx, number, old, current, devid):
    return {"zone_idx": idx, "part_num": number, "md_uuid": old, "recovery_uuid": current, "devid": devid, "fsid": FSID,
            "parts": {"d4": f"gpt-loop4p{number}"}, "generations": {}, "ancestors": []}


class NamesWorld(World):
    """d4 left the pool earlier and holds receipts for zones 0 and 1. Zone 2 was recovered without d2 just now, and d2
    holds its receipt; d2 is still listed in zones 0 and 1, which this reprotect rebuilds."""

    def __init__(self, kill_after=None, redundancy="sdr"):
        self.bad_saves = []
        super().__init__(kill_after, redundancy)
        for drive in self.saved["drives"]:
            for part in drive["partitions"]:
                part["partuuid"] = part["partuuid"].lower()
        zone = next(z for z in self.saved["zones"] if z["zone_idx"] == 2)
        zone.update(raid_level="raid1", raid_devices=2, members=[m for m in zone["members"] if m["drive_id"] != "d2"])
        self.arrays[2].update(level="raid1", width=2)
        self.shapes["old-2"] = ("raid1", 2)
        self.signs[slice_path(2, 2)] = "older-2"
        part = self.part("d2", 3)
        part.update(zone_idx=None, recovery_name=receipt(2, 3, "older-2", "old-2", 3))
        self.saved["drives"].append({"drive_id": "d4", "path": "/dev/loop4#detached-d4", "size_bytes": 1, "serial": "", "status": "removed",
                                     "partitions": [{"part_num": idx + 1, "part_path": f"/dev/loop4p{idx + 1}#detached-d4", "zone_idx": None,
                                                     "start_byte": 0, "span_bytes": 1, "partuuid": f"gpt-loop4p{idx + 1}",
                                                     "recovery_name": receipt(idx, idx + 1, f"older-{idx}", f"old-{idx}", idx + 1)}
                                                    for idx in (0, 1)]})
        self.enter_context(patch.object(alias, "_md_identity", side_effect=lambda how, path, name: self.uuid(how, path)))

    def part(self, did, number, state=None):
        drive = next(d for d in (state or self.saved)["drives"] if d["drive_id"] == did)
        return next(p for p in drive["partitions"] if p["part_num"] == number)

    def wrong_receipts(self, state):
        """Receipts of a zone that no journal owns and that do not name the zone's registered array and device ID."""
        owned = (state.get(rezone.KEY) or {}).get("zone_idx")
        ids = {path: devid for devid, path in self.registered.items()}
        wrong = []
        for drive in state["drives"]:
            for part in drive["partitions"]:
                got = part.get("recovery_name")
                if got and got["zone_idx"] != owned:
                    array = self.arrays.get(got["zone_idx"])
                    if not array or (got["recovery_uuid"], got["devid"]) != (array["uuid"], ids.get(md(got["zone_idx"]))):
                        wrong.append((drive["drive_id"], part["part_num"], got["recovery_uuid"], got["devid"]))
        return wrong

    def save(self, directory, pool, state):
        self.bad_saves += self.wrong_receipts(state)
        return super().save(directory, pool, state)


class NamesCase(RestartCase):
    def assert_names(self, world):
        self.assertEqual(world.bad_saves, [])
        self.assertEqual(world.wrong_receipts(world.saved), [])
        for did, number, old in (("d4", 1, "older-0"), ("d4", 2, "older-1"), ("d2", 1, "old-0"), ("d2", 2, "old-1"), ("d2", 3, "older-2")):
            part = world.part(did, number)
            self.assertEqual((part["recovery_name"]["md_uuid"], part["zone_idx"]), (old, None), (did, number))
        self.assertNotEqual(world.part("d4", 1)["recovery_name"]["recovery_uuid"], "old-0")
        self.assertEqual(world.part("d2", 3)["recovery_name"]["recovery_uuid"], "old-2")
        self.assertEqual(world.part("d2", 1)["recovery_name"]["parts"], {f"d{d}": f"gpt-loop{d}p1" for d in range(4)})


class ReceiptWalkTests(NamesCase):
    def test_the_rebuild_moves_old_receipts_and_writes_those_of_the_drive_it_leaves_behind(self):
        with NamesWorld() as world:
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assert_names(world)

    def test_every_saved_state_names_the_right_arrays_whatever_step_is_the_last(self):
        with NamesWorld() as world:
            world.reprotect()
            total = len(world.effects)
        self.assertGreater(total, 25)
        for point in range(total):
            for reboot in (False, True):
                with self.subTest(point=point, reboot=reboot), NamesWorld(point) as world:
                    with self.assertRaises(PowerLoss):
                        world.reprotect()
                    self.assertEqual(world.wrong_receipts(world.saved), [])
                    if reboot:
                        world.reboot()
                    self.finish(world, reboot=reboot)
                    self.assert_names(world)

    def refused(self, change, words):
        with NamesWorld() as world:
            change(world)
            before = deepcopy(world.saved["zones"])
            with self.assertRaisesRegex(TranscendSysError, words):
                world.reprotect()
            self.assertEqual(([z for z in world.saved["zones"] if z["zone_idx"] == 1], [e for e in world.effects if e[:2] in (("evacuate", 1), ("stop", 1))]),
                             ([z for z in before if z["zone_idx"] == 1], []))
            self.assertNotIn(rezone.KEY, world.saved)

    def test_a_receipt_that_names_another_array_is_refused_before_the_first_step(self):
        # A wrong array is refused when the pool is loaded; a wrong Btrfs device ID only here.
        self.refused(lambda w: w.part("d4", 2)["recovery_name"].update(recovery_uuid="foreign"), "^zone 1: canonical name does not identify")
        self.refused(lambda w: w.part("d4", 2)["recovery_name"].update(devid=99), "z1: registered source differs from the saved zone")

    def test_a_slice_recorded_for_another_zone_is_refused_before_the_first_step(self):
        self.refused(lambda w: w.part("d2", 2).update(zone_idx=7), "z1: the slice of d2 in zone 1 is recorded for another zone")

    def test_a_slice_that_never_recorded_its_zone_still_gets_its_receipt(self):
        with NamesWorld() as world:
            world.part("d2", 2)["zone_idx"] = None  # add and replace build zones this way
            world.reprotect()
            self.assert_names(world)

    def test_a_dropped_zone_leaves_no_receipt(self):
        with NamesWorld() as world:
            state = deepcopy(world.saved)
            zone = next(z for z in state["zones"] if z["zone_idx"] == 1)
            journal = {"zone_idx": 1, "uuid": "old-1", "fsid": FSID, "names": [{"member": zone["members"][2], "record": {}}]}
            rezone._settle_names(state, zone, journal, None)
            self.assertNotIn("recovery_name", world.part("d4", 2, state))
            self.assertIn("recovery_name", world.part("d4", 1, state))
            self.assertNotIn("recovery_name", world.part("d2", 2, state))


class ReservedNameTests(NamesCase):
    """After a boot, assemble bound the zones' names. Then d4, which left earlier, was plugged in again. udev parked its
    old array of zone 1, and mdadm's map reserves the name for it while the link leads to the zone's own array."""

    def plugged_in(self, world, stale):
        world.stale[1] = stale
        old = lambda path: world.stale.get(zone_of(path)[0])

        def single_holder(path):
            if old(path) and world.arrays.get(zone_of(path)[0]):
                raise TranscendSysError("canonical name differs from mdadm's reservation")
            return world.name_holder(path)
        world.enter_context(patch.object(alias, "_rebuild_name_holder", side_effect=single_holder))
        world.enter_context(patch.object(alias, "_mapped_name_holder",
                                         side_effect=lambda path: (stale_dev(zone_of(path)[0]), None) if old(path) else (None, None)))
        world.enter_context(patch.object(os.path, "lexists", side_effect=lambda path: bool(world.arrays.get(zone_of(path)[0]))))

    def test_the_rebuild_stops_the_old_array_that_reserves_the_zones_name(self):
        with NamesWorld() as world:
            self.plugged_in(world, {"uuid": "older-1", "members": {"/dev/loop4p2"}})
            world.forbidden = {"/dev/loop4p2"}  # neither read nor written
            world.reprotect()
            self.assertLess(world.effects.index(("evacuate", 1)), world.effects.index(("unpark-stale", 1)))
            self.assertLess(world.effects.index(("unpark-stale", 1)), world.effects.index(("create", 1)))
            self.assertNotIn(rezone.KEY, world.saved)
            self.assert_names(world)

    def test_an_array_that_is_no_old_one_of_the_pool_is_refused_before_the_first_step(self):
        for name, stale in (("another disk's", {"uuid": "older-1", "members": {"/dev/sdz3"}}),
                            ("running", {"uuid": "older-1", "members": {"/dev/loop4p2"}, "running": True})):
            with self.subTest(name=name), NamesWorld() as world:
                self.plugged_in(world, stale)
                with self.assertRaisesRegex(TranscendSysError, "z1: /dev/md/trtestrestart_z1 leads to .*, but mdadm reserves the name for "
                                                               "/dev/md81, which is not an old array of this pool"):
                    world.reprotect()
                self.assertFalse([effect for effect in world.effects if effect[1:2] == (1,)], "zone 1 was left alone")
                self.assertIn(("create", 0), world.effects, "zone 0 was repaired")
                self.assertNotIn(rezone.KEY, world.saved)

    def test_every_array_that_has_the_name_is_listed(self):
        one, two = "/dev/md1", "/dev/md2"
        for link, mapped, expected in ((None, None, set()), (one, None, {one}), (None, two, {two}), (one, one, {one}), (one, two, {one, two})):
            with self.subTest(link=link, mapped=mapped), patch.object(alias, "_mapped_name_holder", return_value=(mapped, None)), \
                    patch.object(os.path, "lexists", return_value=link is not None), patch.object(os.path, "realpath", return_value=link):
                self.assertEqual(alias.name_holders("/dev/md/p_z1"), expected)


class CopyWorld(World):
    """A byte copy of a drive can be attached beside it: every label of the drive is then carried twice."""

    def __init__(self, *args, **kwargs):
        self.copied = set()
        self.zeroed = []
        super().__init__(*args, **kwargs)

    def label(self, name, _own=None):
        path = super().label(name)
        if path and int(name[len(POOL) + 2:].split("_p")[0]) in self.copied:
            raise AmbiguousLabelError(f"2 partitions are labeled {name}: {path}, /dev/loop9p1; detach the copy")
        return path

    def zero(self, path, journal):
        super().zero(path, journal)
        self.zeroed.append(path)


class CopiedDriveTests(RestartCase):
    """A copy says nothing about which of the two is the pool's drive. That is neither "absent" nor "usable"."""

    def attach_copy(self, world, drive=3):
        world.copied, cleared, built = {drive}, len(world.zeroed), len([e for e in world.effects if e[0] == "create"])
        for _ in range(3):
            with self.assertRaisesRegex(TranscendSysError, "detach the copy"):
                world.reprotect()
        self.assertFalse([path for path in world.zeroed[cleared:] if path.startswith(f"/dev/loop{drive}p")])
        self.assertEqual(len([e for e in world.effects if e[0] == "create"]), built)
        self.assertNotIn(f"d{drive}", dict(world.journal().get("excluded") or {}, **(world.journal().get("away") or {})))
        world.copied = set()

    def test_a_copy_attached_at_the_start_is_refused_before_anything_changes(self):
        with CopyWorld() as world:
            before = deepcopy(world.saved)
            self.attach_copy(world)
            self.assertEqual((world.effects, world.saved), ([], before))
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_a_copy_attached_after_any_step_stops_the_run_and_the_drive_stays_in_its_zones(self):
        steps = clean_run()
        last = steps.index(("add", 0))
        self.assertEqual([step[0] for step in steps[last + 1:]], ["save"] * (len(steps) - last - 1))  # only the commit is left
        for point in range(last + 1):
            with self.subTest(point=point), CopyWorld(point) as world:
                with self.assertRaises(PowerLoss):
                    world.reprotect()
                self.attach_copy(world)
                self.finish(world)
                self.assert_repaired(world, SDR)


class SlowUdevTests(RestartCase):
    def test_the_rebuild_gives_udev_the_time_that_one_slow_event_can_take(self):
        """udev was seen to need 25 and 45 s for one md event, and the stop of the old array queues one."""
        waits = []

        def command(world, argv, **kwargs):
            if argv[:2] == ["udevadm", "settle"]: waits.append(int(argv[2].removeprefix("--timeout=")))
            return World.command(world, argv, **kwargs)
        with World() as world, patch.object(rezone, "run_cmd", side_effect=lambda argv, **kw: command(world, argv, **kw)):
            world.reprotect()
            self.assert_repaired(world, SDR)
        self.assertGreaterEqual(waits.count(90), 2 * len(SDR), "before the clear and before the build of every zone")


class LeftZoneTests(RestartCase):
    def test_a_lost_drives_slices_keep_the_number_of_the_zone_they_left(self):
        with World() as world:
            world.reprotect()
            parts = {d["drive_id"]: d["partitions"] for d in world.saved["drives"]}
            self.assertEqual([(p["zone_idx"], p.get("left_zone")) for p in parts["d2"]], [(None, 0), (None, 1), (None, 2)])
            self.assertEqual([p.get("left_zone") for did in ("d0", "d1", "d3") for p in parts[did]], [None] * 8)

    def test_a_slice_that_the_rebuild_itself_left_out_is_recorded_for_cleanup_instead(self):
        with World() as world:
            world.unwritable = {slice_path(0, 1)}
            next(p for d in world.saved["drives"] if d["drive_id"] == "d0" for p in d["partitions"] if p["part_num"] == 2)["left_zone"] = 7
            for _ in range(4):
                try:
                    world.reprotect()
                    break
                except TranscendSysError:
                    continue
            part = next(p for d in world.saved["drives"] if d["drive_id"] == "d0" for p in d["partitions"] if p["part_num"] == 2)
            self.assertEqual((part["zone_idx"], part["reclaim_failed"], part.get("left_zone")), (None, True, None))


class JournalLookupTests(unittest.TestCase):
    """What assemble may believe about a zone while its reprotect is pending. Zone 1 was raid6 on d0, d1, d2, d3 and d5. d3
    and d5 were lost; the pool never saved a partition identity for d5. Zone 1 is rebuilt on d0 and d1, because d2's slice
    failed meanwhile. d4 left the pool earlier."""

    def setUp(self):
        self.zone = {"zone_idx": 1, "md_path": "/dev/md/p_z1", "start_byte": 0, "span_bytes": 8 << 20, "raid_level": "raid6", "raid_devices": 5,
                     "members": [{"drive_id": f"d{n}", "part_num": 2, "part_path": f"/dev/loop{n}p2"} for n in (0, 1, 2, 3, 5)]}
        part = {"part_num": 2, "start_byte": 0, "span_bytes": 8 << 20}
        self.named = dict(part, part_path="/dev/loop4p2", zone_idx=None, partuuid="g4", recovery_name=receipt(1, 2, "older-1", "old-1", 2))
        self.left = dict(part, part_path="/dev/loop4p2", zone_idx=None, partuuid="g4", left_zone=1)
        drives = [{"drive_id": f"d{n}", "status": "online", "partitions": [dict(part, part_path=f"/dev/loop{n}p2", zone_idx=1, partuuid=f"g{n}")]}
                  for n in (0, 1, 2, 3, 5)]
        drives[2]["partitions"][0]["zone_idx"] = None  # add and replace do not always record the zone
        del drives[4]["partitions"][0]["partuuid"]
        self.d4 = {"drive_id": "d4", "status": "failed", "partitions": [self.named]}
        self.state = {"pool": "p", "redundancy": "sdr", "btrfs_uuid": FSID, "zones": [{"zone_idx": 0}, self.zone], "drives": drives + [self.d4]}
        self.signed = {f"/dev/loop{n}p2": "new-1" if n < 2 else "older-1" if n == 4 else "old-1" for n in range(6)}
        stack = self.enterContext(ExitStack())
        put = lambda module, name, **kw: stack.enter_context(patch.object(module, name, **kw))
        put(alias, "partlabel_path", side_effect=lambda label, _own=None: "/dev/loop" + label[3] + "p2")
        put(alias, "_md_identity", side_effect=lambda how, path, name: self.signed[path])
        put(alias.group, "layout", return_value=["raid6", 5])
        put(os.path, "exists", return_value=True)
        put(resume, "_partition_id", side_effect=lambda pool, member: "g" + member["drive_id"][1])
        put(quarantine, "current_path", side_effect=lambda state, drive, part: part["part_path"])

    def journal(self, phase, **more):
        if phase != "evacuate":  # the proven evacuation narrows the saved record to the roster
            self.zone["members"] = self.zone["members"][:3]
        self.state["pending_reprotect"] = dict({"zone_idx": 1, "uuid": "old-1", "phase": phase, "fsid": FSID, "remaining": {"0": 1},
                                                "parts": {"d0": "g0", "d1": "g1", "d2": "g2"}, "roster": ["d0", "d1", "d2"]}, **more)

    BUILT = {"recovery_uuid": "new-1", "recovery_member_ids": ["d0", "d1"], "superseded": ["try-1"]}

    def test_receipts_hold_until_the_zone_is_evacuated(self):
        saved = [("d4", self.named["recovery_name"])]
        self.assertEqual([(m["drive_id"], r) for m, r in returning.records(self.state, self.zone)], saved)
        for phase, more, expected in (("evacuate", {}, saved), ("clear", {}, []), ("clear", self.BUILT, []), ("add", {}, [])):
            with self.subTest(phase=phase, built=bool(more)):
                self.journal(phase, **more)
                self.assertEqual([(m["drive_id"], r) for m, r in returning.records(self.state, self.zone)], expected)

    def test_once_the_recovery_array_stands_the_lists_are_those_the_commit_will_write(self):
        before = deepcopy(self.state["drives"])
        self.journal("add", **self.BUILT)
        (old, moved), (failed, first), (lost, second) = returning.records(self.state, self.zone)
        self.assertEqual((old["drive_id"], moved), ("d4", {k: v for k, v in dict(self.named["recovery_name"], recovery_uuid="new-1").items() if k != "devid"}))
        self.assertEqual([(m["drive_id"], m["part_path"]) for m in (failed, lost)], [("d2", "/dev/loop2p2"), ("d3", "/dev/loop3p2")])
        for record in (first, second):
            self.assertEqual(record, {
                "zone_idx": 1, "part_num": 2, "md_uuid": "old-1", "recovery_uuid": "new-1", "fsid": FSID,
                "parts": {"d0": "g0", "d1": "g1", "d2": "g2", "d3": "g3"}, "ancestors": ["try-1"], "generations": {"old-1": ["raid6", 5]}})
        self.assertEqual(self.state["drives"], before, "the saved receipts change only with the commit")

    def test_a_cleanup_that_waits_hides_neither_the_receipts_nor_the_rebuilds_list(self):
        waiting = {"zone_idx": 1, "part_num": 2, "md_uuid": "left-1", "parts": {"d6": "g6"}}
        self.state["drives"].append({"drive_id": "d6", "status": "removed", "partitions": [
            dict(self.left, part_path="/dev/loop6p2", partuuid="g6", left_zone=None, reclaim_failed=True, quarantine_cleanup=waiting)]})
        found = lambda: [m["drive_id"] for m, _ in alias._displaced(self.state, self.zone)]
        self.assertEqual(found(), ["d6", "d4"])
        self.journal("add", **self.BUILT)
        self.assertEqual(found(), ["d6", "d4", "d2", "d3"])
        self.state["pending_remove"] = {"zone_idx": 1, "uuid": "old-1", "phase": "evacuate", "drive_id": "d0"}
        self.assertEqual(found(), ["d6"], "a removal's own list describes the slices of the cleanups")

    def test_a_removal_journal_still_answers_for_its_zone(self):
        self.state["pending_remove"] = {"zone_idx": 1, "uuid": "old-1", "phase": "evacuate", "drive_id": "d0"}
        self.assertEqual(returning.records(self.state, self.zone), [])

    def claims(self):
        self.d4["partitions"] = [self.left]
        return [(m["drive_id"], r["zone_idx"], r["md_uuid"]) for m, r in alias._stale_claims(self.state, self.zone)]

    def test_a_slice_that_left_the_zone_in_a_rebuild_is_still_recognised(self):
        self.signed.update({path: "old-1" for path in ("/dev/loop0p2", "/dev/loop1p2")})
        for status in ("failed", "removed", "online"):  # online: the drive is back before the rest of the pool is repaired
            with self.subTest(status=status):
                self.d4["status"] = status
                self.assertEqual(self.claims(), [("d4", 1, "older-1")])
        self.left["zone_idx"] = 0  # its space belongs to another zone now
        self.assertEqual(self.claims(), [])
        self.left.update(zone_idx=None, left_zone=0)
        self.assertEqual(self.claims(), [])

    def test_stale_claims_are_judged_against_the_array_that_stands_for_the_zone(self):
        for phase, more, live, expected in (("evacuate", {}, "old-1", 1), ("clear", {}, "old-1", 0), ("add", {}, "new-1", 0), ("add", self.BUILT, "new-1", 1)):
            with self.subTest(phase=phase, built=bool(more)):
                self.signed.update({path: live for path in ("/dev/loop0p2", "/dev/loop1p2")})
                self.journal(phase, **more)
                self.assertEqual(len(self.claims()), expected)


class MonitorTests(unittest.TestCase):
    def monitored(self, journal_zone, missing):
        zones = [{"zone_idx": i, "sync_action": "missing" if i in missing else "idle"} for i in range(3)]
        status = {"missing_zones": len(missing), "degraded_zones": 0, "zones": zones, "mounted": True, "state": "CRITICAL",
                  "pending_remove": None, "pending_reclaim": None, rezone.KEY: {"zone_idx": journal_zone}}
        with patch.object(ops, "cmd_status", return_value=status), patch.object(ops, "cmd_reprotect", return_value=dict(status)) as repair:
            ops.cmd_monitor(pool="p", state_dir="/s", loop_only=True)
        return repair.called

    def test_monitor_resumes_only_when_the_missing_zone_is_the_journaled_one(self):
        self.assertEqual([self.monitored(1, {1}), self.monitored(1, {2}), self.monitored(1, {1, 2})], [True, False, False])


if __name__ == "__main__":
    unittest.main()
