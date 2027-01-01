"""A removal has emptied a zone, and the removal's own repair cannot build it again. That repair always takes the same drives. reprotect then goes on with
the journal of an ordinary repair, which leaves out a drive that fails."""
import io
import os
import unittest
from contextlib import redirect_stderr
from copy import deepcopy
from unittest.mock import patch

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebuild_alias as alias
import transcend_recovery_names as names
import transcend_remove_resume as resume
import transcend_returning_alias as returning
import transcend_zone_rebuild as rezone
from test_reprotect_restart import FSID, SDR, PowerLoss, RestartCase, World, fail_in_place, geometry, md, slice_path, stale_dev, status_of
from transcend_sys import TranscendSysError

ERROR = "md could not build /dev/md9"
D0, D1, D2, D3 = (slice_path(drive, 1) for drive in range(4))
WITHOUT_D3 = {**SDR, 1: ("raid1", ["d0", "d1"])}
LEFT_OUT = r"^zone 1: it is rebuilt without the slice of d3 \(md marked it faulty in the recovery array\); run reprotect again$"


class Emptied(World):
    """d3 was to leave. The removal has emptied zone 1 when d2 was lost. The removal's own repair fails every time, with nothing more done than what a test sets up."""

    def __init__(self, lost=(2,), **journal):
        super().__init__()
        self.detached = set(lost)
        for idx, array in self.arrays.items():
            array["members"] = {slice_path(int(m["drive_id"][1:]), idx) for m in self.saved["zones"][idx]["members"] if int(m["drive_id"][1:]) not in lost}
        del self.registered[2]
        self.arrays[1] = None
        self.saved["pending_remove"] = {
            "drive_id": "d3", "zone_idx": 1, "uuid": "old-1", "new_uuid": "new-1", "phase": "rebuild", "fsid": FSID, "remaining": {"0": 1, "2": 3},
            "parts": {m["drive_id"]: "gpt-" + os.path.basename(m["part_path"]) for m in self.saved["zones"][1]["members"]}, **journal}
        self.older = self.enter_context(patch.object(resume, "_reconcile_evacuated_zone", side_effect=TranscendSysError(ERROR)))
        self.names = self.enter_context(patch.object(returning, "restore_mounted"))

    def recorded(self, made_of, in_service, faulty=(), spare=(), runs=True):
        """The removal's repair has recorded an array of these slices, and md did not fill it."""
        self.saved["pending_remove"].update(recovery_uuid="rec-1", recovery_member_ids=[f"d{path[9]}" for path in made_of])
        self.shapes["rec-1"] = ("raid5", len(made_of))
        self.unbuilt.add("rec-1")
        self.signs.update(dict.fromkeys(made_of, "rec-1"))
        there = {"uuid": "rec-1", "level": "raid5", "width": len(made_of), "members": set(in_service), "faulty": set(faulty), "spare": set(spare), "building": False}
        if runs:
            self.arrays[1] = there
        else:
            self.parked[1] = {"uuid": "rec-1", "members": {path for path in made_of if self.attached(path)}}

    def reprotect(self):
        self.said = io.StringIO()
        with redirect_stderr(self.said):
            return super().reprotect()

    def part(self, did, number=2):
        return next(p for d in self.saved["drives"] if d["drive_id"] == did for p in d["partitions"] if p["part_num"] == number)


def out_of_service():
    """md has put d3's slice out of the array that the removal's repair had built."""
    world = Emptied()
    world.recorded((D0, D1, D3), (D0, D1), faulty=(D3,))
    return world


def lost_meanwhile(runs=True):
    """d2 was lost while md filled d3's slice, so two members were missing at that moment, and the array has failed."""
    world = Emptied()
    world.recorded((D0, D1, D2, D3), (D0, D1), spare=(D3,), runs=runs)
    return world


class HealthCheckTests(unittest.TestCase):
    def test_a_removal_that_lacks_a_drive_is_repaired_even_if_no_other_zone_lists_the_drive(self):
        """The zone that was emptied is no reason, because it holds no data. The removal itself cannot go on, and a person would have to know the way out."""
        emptied, other = {"zone_idx": 1, "sync_action": "missing", "degraded": -1, "members": ["d0", "d1"]}, {"zone_idx": 0, "sync_action": "idle", "degraded": 0, "members": ["d0", "d3"]}
        st = {"mounted": True, "degraded_zones": 0, "missing_zones": 1, "zones": [other, emptied], "drives": [{"drive_id": "d0", "status": "online"}, {"drive_id": "d1", "status": "missing"}],
              "pending_remove": {"drive_id": "d2", "zone_idx": 1, "phase": "clear"}}
        self.assertTrue(ops._repairable(st))
        for change in ({"pending_remove": None, "missing_zones": 0}, {"drives": st["drives"][:1]}, {"drives": [dict(st["drives"][1], status="removed")]}, {"mounted": False}, {"failed_zones": [0]},
                       {"pending_remove": {"zone_idx": 0}}, {"drives": [{"drive_id": "d3", "status": "missing"}]}):  # an earlier version can have left a lost drive that no zone needs
            with self.subTest(change=change):
                self.assertFalse(ops._repairable({**st, **change}))

    def test_remove_says_what_to_do_when_a_drive_is_not_attached(self):
        """Nothing is looked up for a partition that is not there."""
        zone = {"zone_idx": 1, "members": [{"drive_id": "d0", "part_num": 2, "part_path": "/dev/loop1p2"}, {"drive_id": "d1", "part_num": 2, "part_path": "/dev/loop2p2#detached-d1"}]}
        with patch.object(resume, "_partition_id", return_value="gpt") as looked, patch.object(resume, "_member_md", return_value=None):
            with self.assertRaisesRegex(TranscendSysError, "^d1 is not attached, so the removal cannot go on. Attach it and run remove again, or run reprotect: it gives the removal up and "
                                                           "builds zone 1 from the drives that are attached$"):
                resume._checked_members({"pool": "tank"}, zone, {"drive_id": "d1", "parts": {"d0": "gpt", "d1": "gpt"}})
            self.assertEqual([call.args[1]["drive_id"] for call in looked.call_args_list], ["d0"])


class TakenOverTests(RestartCase):
    def ends(self, world, expected, runs):
        """It ends in exactly this many runs. Returns what the runs before the last one said."""
        errors = []
        for _ in range(runs - 1):
            with self.assertRaises(TranscendSysError) as caught:
                world.reprotect()
            errors.append(str(caught.exception))
        world.reprotect()
        self.assertNotIn("pending_remove", world.saved)
        self.assert_repaired(world, expected)
        self.assertEqual(world.older.call_count, 1)
        return errors

    def test_a_slice_that_md_puts_out_again_is_left_out(self):
        with out_of_service() as world:
            self.assertRegex(self.ends(world, WITHOUT_D3, 2)[0], LEFT_OUT)
            part = world.part("d3")
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed"), status_of(world, "d3")), (None, True, "online"))
            self.assertEqual([e for e in world.effects if e[0] == "create"][0], ("create", 1))

    def test_the_saved_zone_lists_only_the_slices_that_the_repair_uses(self):
        with out_of_service() as world:
            with self.assertRaises(TranscendSysError):
                world.reprotect()
            self.assertEqual([m["drive_id"] for m in world.saved["zones"][1]["members"]], ["d0", "d1", "d3"])
            self.assertEqual((world.saved[rezone.KEY]["phase"], "pending_remove" in world.saved), ("clear", False))

    def test_a_lost_drive_that_was_in_no_other_zone_is_removed(self):
        """That is saved before the zone is built again: it can take hours, and status goes by the file."""
        for cut in (True, False):
            with self.subTest(cut=cut), lost_meanwhile() as world:
                for idx in (0, 2):
                    zone = world.saved["zones"][idx]
                    zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d2"]
                    zone.update(raid_level="raid5" if len(zone["members"]) == 3 else "raid1", raid_devices=len(zone["members"]))
                    world.arrays[idx].update(level=zone["raid_level"], width=zone["raid_devices"])
                    world.signs[slice_path(2, idx)] = None
                    world.part("d2", idx + 1).update(zone_idx=None, left_zone=idx)
                if cut:
                    with patch.object(rezone, "finish", side_effect=PowerLoss), self.assertRaises(PowerLoss):
                        world.reprotect()
                    self.assertEqual((status_of(world, "d2"), "pending_remove" in world.saved, rezone.KEY in world.saved), ("removed", False, True))
                    continue
                world.reprotect()
                self.assertEqual((status_of(world, "d2"), geometry(world)[1]), ("removed", ("raid5", ["d0", "d1", "d3"])))

    def test_a_lost_drive_is_removed_too_when_the_removals_own_repair_can_build_the_zone(self):
        """No zone lists d2 any more then, and none is degraded. Also when the drive was in service at the last start."""
        for there in (True, False):
            with self.subTest(there=there), Emptied(lost=() if there else (2,)) as world:
                for idx in (0, 2):
                    zone = world.saved["zones"][idx]
                    zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d2"]
                    zone.update(raid_level="raid5" if len(zone["members"]) == 3 else "raid1", raid_devices=len(zone["members"]))
                    world.arrays[idx].update(level=zone["raid_level"], width=zone["raid_devices"], members={m["part_path"] for m in zone["members"]})
                    world.part("d2", idx + 1).update(zone_idx=None, left_zone=idx)
                left = [m for m in world.saved["zones"][1]["members"] if there or m["drive_id"] != "d2"]
                built = dict(world.saved["zones"][1], members=left, raid_level="raid5", raid_devices=len(left))
                world.older.side_effect = lambda *_: world.arrays.update({1: {"uuid": "new-1", "level": "raid5", "width": len(left), "members": {m["part_path"] for m in left}, "faulty": set(),
                                                                              "building": False}}) or world.registered.update({4: 1}) or built
                with patch.object(resume, "_pool_degraded_during_remove", return_value=True):
                    world.reprotect()
                self.assertEqual((world.older.call_count, "pending_remove" in world.saved, status_of(world, "d2")), (1, False, "online" if there else "removed"))
                self.assertEqual([m["drive_id"] for m in world.saved["zones"][1]["members"]], ["d0", "d1", "d2", "d3"] if there else ["d0", "d1", "d3"])

    def test_what_is_on_record_names_the_array_that_the_repair_has_built(self):
        """At an earlier repair the slice of a lost drive was left behind. Every command compares that record with the array that Btrfs uses."""
        record = {"zone_idx": 1, "recovery_uuid": "earlier", "devid": 4, "fsid": FSID}
        with Emptied() as world:
            state = deepcopy(world.saved)
        state["drives"] += [{"drive_id": f"d{number}", "status": "removed", "partitions": [{"part_num": 1, "recovery_name": dict(record, zone_idx=idx)}]} for number, idx in ((7, 1), (8, 0), (9, 1))]
        zone, pending = state["zones"][1], state["pending_remove"]
        records = lambda state: [part.get("recovery_name") for drive in state["drives"][-3:] for part in drive["partitions"]]
        for updated, expected in ((dict(zone, raid_devices=3), dict(record, recovery_uuid="new-1", devid=9)), (None, None)):
            draft = deepcopy(state)
            with self.subTest(updated=bool(updated)), patch.object(returning, "_registered_identity", return_value=("new-1", 9)) as asked, patch.object(returning, "remember") as remember:
                remember.side_effect = lambda state, *_: self.assertEqual(records(state)[0], expected, "what is new on record comes after that")
                resume._commit_reconciled_zone(draft, zone, updated, pending)
                self.assertEqual(records(draft), [expected, dict(record, zone_idx=0), expected])
                self.assertEqual([call.args[1:] for call in asked.call_args_list], [(updated, updated["md_path"])] if updated else [])
        with patch.object(returning, "_registered_identity") as asked, patch.object(returning, "remember"):
            resume._commit_reconciled_zone(dict(deepcopy(state), drives=[]), zone, zone, pending)
            asked.assert_not_called()

    def test_assemble_puts_right_what_an_earlier_version_left_on_record(self):
        """Version 0.2.0-beta.3 left the UUID of the array before. Every command refused from then on, with the advice to run assemble."""
        record, own = {"zone_idx": 1, "recovery_uuid": "earlier", "devid": 4, "fsid": FSID}, {"/dev/loop1p2", "/dev/loop2p2"}
        zones = [{"zone_idx": n, "md_path": f"/dev/md/tank_z{n}", "raid_level": "raid1", "raid_devices": 2, "members": [{"part_path": f"/dev/loop{m}p{n + 1}"} for m in (1, 2)]} for n in (0, 1)]
        live = {"present": True, "real_dev": "/dev/md7", "level": "raid1", "raid_disks": 2}
        for what, uuid, members, shape, asked, trouble in (("stale", "new-1", own, {}, ("new-1", 9), None), ("right", "earlier", own, {}, None, None), ("a foreign member", "new-1", own | {"/dev/sdx1"}, {}, None, None),
                                                           ("no member", "new-1", set(), {}, None, None), ("another shape", "new-1", own, {"raid_disks": 3}, None, None), ("another level", "new-1", own, {"level": "raid5"}, None, None),
                                                           ("Btrfs does not use it", "new-1", own, {}, TranscendSysError("not registered"), "not registered")):
            state = {"zones": zones, "drives": [{"drive_id": "d7", "partitions": [{"part_num": 2, "recovery_name": dict(record)}]}]}
            with self.subTest(what), patch.object(names, "read_md_state", return_value=dict(live, **shape)) as looks, patch.object(alias, "_md_identity", return_value=uuid), \
                    patch.object(returning, "_registered_identity", side_effect=[asked]) as registered:
                said = ["a note", "zone 1 name binding deferred: the record differs", "zone 1: something else", "zone 10 name binding deferred: the record differs"]
                told = names.renew(state, lambda device, strict: members, said)
                self.assertEqual(state["drives"][0]["partitions"][0]["recovery_name"], dict(record, recovery_uuid="new-1", devid=9) if what == "stale" else record)
                self.assertEqual(told, [text for text in said if what != "stale" or text != said[1]]
                                 + ([f"zone 1: what is on record of an earlier loss does not name its array, and could not be put right: {trouble}"] if trouble else []))
                self.assertEqual((registered.call_count, [call.args for call in looks.call_args_list]), (int(asked is not None), [("/dev/md/tank_z1",)]))

    def test_the_first_run_says_why_the_removal_is_given_up(self):
        for lost_later in (False, True):
            with self.subTest(lost_later=lost_later), (lost_meanwhile if lost_later else out_of_service)() as world:
                try:
                    world.reprotect()
                except TranscendSysError:
                    self.assertFalse(lost_later)
                self.assertEqual(world.said.getvalue(), "zone 1: the removal is given up. The repair begins again, and leaves out a drive that fails. The first try ended with: " + ERROR + "\n")

    def test_an_array_that_failed_when_one_more_drive_was_lost_is_built_again_at_once(self):
        for runs in (True, False):
            with self.subTest(runs=runs), lost_meanwhile(runs) as world:
                self.ends(world, SDR, 1)
                self.assertEqual((world.part("d2")["zone_idx"], world.part("d2")["left_zone"], status_of(world, "d2")), (None, 1, "removed"))

    def test_an_array_that_cannot_get_its_name_back_is_built_again(self):
        with lost_meanwhile() as world:
            world.names.side_effect = TranscendSysError(ERROR)
            world.reprotect()
            self.assert_repaired(world, SDR)
            self.assertEqual((world.older.call_count, "pending_remove" in world.saved), (0, False))

    def test_a_slice_that_takes_no_write_is_left_out(self):
        with Emptied() as world:
            world.unwritable = {D3}
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d3 \(a write to it failed\); run reprotect again$"):
                world.reprotect()
            world.reprotect()
            self.assertEqual((geometry(world), world.unsaved_changes(), world.older.call_count), (WITHOUT_D3, [], 1))
            # Nothing can clear it: its record says which array it still carries.
            self.assertEqual((world.part("d3")["reclaim_failed"], world.part("d3")["quarantine_cleanup"]["md_uuid"]), (True, "old-1"))

    def test_a_partition_that_is_not_the_recorded_one_is_never_written(self):
        with Emptied() as world:
            world.replaced_parts = {D1}
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d1 \(it is another partition now, "):
                world.reprotect()
            world.reprotect()
            self.assertEqual((geometry(world), world.unsaved_changes()), ({**SDR, 1: ("raid1", ["d0", "d3"])}, []))
            self.assertEqual(world.signs[D1], "old-1")

    def test_a_slice_in_a_strange_array_stops_the_repair_until_the_array_is_gone(self):
        with Emptied() as world:
            world.stale[1] = {"uuid": "strange", "members": {D1}, "running": True, "named": False}
            for _ in range(3):
                before = dict(world.signs)
                with self.assertRaisesRegex(TranscendSysError, f"^{stale_dev(1)} claims the pending reprotect zone 1 and cannot be released; inspect it"):
                    world.reprotect()
                self.assertEqual((world.signs, [e for e in world.effects if e[0] != "save"]), (before, []))
            world.stale[1] = None
            world.reprotect()
            self.assert_repaired(world, SDR)

    def test_what_is_left_of_the_old_array_is_stopped_and_cleared(self):
        for runs in (True, False):
            with self.subTest(runs=runs), Emptied() as world:
                world.signs[D0] = None  # the removal was cleared halfway
                if runs:
                    world.arrays[1] = {"uuid": "old-1", "level": "raid5", "width": 4, "members": {D1}, "faulty": {D3}, "building": False}
                else:
                    world.parked[1] = {"uuid": "old-1", "members": {D1, D3}}
                self.ends(world, SDR, 1)

    def test_a_drive_that_has_failed_in_every_zone_is_left_alone(self):
        with Emptied() as world:
            fail_in_place(world, 2)
            world.reprotect()
            self.assertEqual((geometry(world), world.unsaved_changes(), world.signs[D2], status_of(world, "d2")), (SDR, [], "old-1", "failed"))

    def test_a_slice_that_md_failed_before_is_left_out_from_the_beginning(self):
        with Emptied() as world:
            world.part("d3")["md_failure"] = {"zone_idx": 1, "md_uuid": "old-1", "reason": "md_faulty"}
            self.ends(world, WITHOUT_D3, 1)
            self.assertEqual(world.effects.count(("create", 1)), 1)

    def test_slices_can_carry_any_array_that_the_removal_has_made(self):
        with Emptied(superseded_recoveries=[{"recovery_uuid": "gen-1", "recovery_member_ids": ["d0", "d1", "d2", "d3"]}],
                     recovery_uuid="rec-1", recovery_member_ids=["d0", "d1", "d3"]) as world:
            world.signs.update({D0: "new-1", D1: "gen-1", D3: "rec-1"})
            self.ends(world, SDR, 1)

    def test_a_pool_whose_file_does_not_name_its_filesystem_yet(self):
        with out_of_service() as world:
            del world.saved["btrfs_uuid"]
            self.ends(world, WITHOUT_D3, 2)
            self.assertEqual(world.saved["btrfs_uuid"], FSID)

    def test_a_slice_that_cannot_be_read_any_more_keeps_the_record_of_its_last_array(self):
        with out_of_service() as world:
            with self.assertRaisesRegex(TranscendSysError, LEFT_OUT):
                world.reprotect()
            world.unreadable.add(D3)
            world.reprotect()
            self.assertEqual(world.part("d3")["quarantine_cleanup"]["md_uuid"], "rec-1")

    def test_zones_that_the_drive_had_left_already_stay_without_it(self):
        with Emptied(lost=()) as world:
            world.recorded((D0, D1, D2, D3), (D0, D1, D2), faulty=(D3,))
            zone = world.saved["zones"][2]
            zone.update(raid_level="raid1", raid_devices=2, members=[m for m in zone["members"] if m["drive_id"] != "d3"])
            world.arrays[2].update(level="raid1", width=2, members={slice_path(1, 2), slice_path(2, 2)})
            world.signs[slice_path(3, 2)] = None
            with self.assertRaisesRegex(TranscendSysError, LEFT_OUT):
                world.reprotect()
            self.assertIsNone(world.part("d3", 3)["zone_idx"])
            world.reprotect()
            self.assertEqual(geometry(world), {0: ("raid5", ["d0", "d1", "d2", "d3"]), 1: ("raid5", ["d0", "d1", "d2"]), 2: ("raid1", ["d1", "d2"])})
            self.assertEqual([(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]], [("d3", 3)])

    def test_it_goes_on_after_a_power_cut_at_any_point(self):
        for scene, expected in ((out_of_service, WITHOUT_D3), (lost_meanwhile, SDR)):
            with scene() as world:
                self.finish_any(world)
                total = len(world.effects)
            self.assertGreater(total, 15)
            for point in range(total):
                for reboot in (False, True):
                    with self.subTest(scene=scene.__name__, point=point, reboot=reboot), scene() as world:
                        world.kill_after = point
                        with self.assertRaises(PowerLoss):
                            self.finish_any(world)
                        if reboot:
                            world.reboot()
                        self.finish_any(world)
                        self.assertNotIn("pending_remove", world.saved)
                        # After a restart md has forgotten which slice it had put out, and the model's d3 works then.
                        self.assertIn(geometry(world), (expected, SDR) if reboot else (expected,))
                        self.assertEqual(world.unsaved_changes(), [])

    def finish_any(self, world):
        for _ in range(4):
            try:
                world.reprotect()
            except TranscendSysError as error:
                self.assertRegex(str(error), "run reprotect again$")
                continue
            return
        self.fail("reprotect did not finish")


class KeptTests(unittest.TestCase):
    def refused(self, world, message):
        before = deepcopy(world.saved)
        with self.assertRaisesRegex(TranscendSysError, message):
            world.reprotect()
        self.assertEqual((world.saved, world.effects, world.said.getvalue()), (before, [], ""))

    def test_a_zone_that_is_in_the_filesystem_again_stays_with_the_removal(self):
        with Emptied() as world:
            def added(*_):
                world.registered[4] = md(1)
                raise TranscendSysError(ERROR)
            world.older.side_effect = added
            self.refused(world, f"^{ERROR}$")

    def test_a_removal_without_the_slices_identities_stays_as_it_is(self):
        for parts in ({}, None, {"d0": "gpt-loop0p2", "d1": "gpt-loop1p2", "d2": "gpt-loop2p2"}):
            with self.subTest(parts=parts), Emptied(parts=parts) as world:
                self.refused(world, f"^{ERROR}$")

    def test_a_zone_of_which_no_slice_is_left_stays_as_it_is(self):
        with Emptied() as world:
            state = deepcopy(world.saved)
            with self.assertRaisesRegex(TranscendSysError, f"^{ERROR}$"):
                rezone.take_over(state, set(), None, None, TranscendSysError(ERROR))
            self.assertEqual(state, world.saved)

    def test_nothing_is_done_while_a_device_of_the_filesystem_is_missing(self):
        with Emptied() as world:
            world.missing_device = True
            self.refused(world, "^cannot prove the evacuation of zone 1: a filesystem device is missing$")


class ReplaceTests(unittest.TestCase):
    def test_a_replace_that_cannot_finish_the_removal_first_names_reprotect(self):
        state = {"pending_remove": {"drive_id": "d3", "zone_idx": 1}}
        def fails(*_):
            raise resume.NotRebuilt(ERROR)
        helpers = {"reconcile_pending_remove": fails, "drive_present": None, "active_md_members": None}
        with patch.object(ext, "_find_drive_record"), patch.object(ext, "_refuse_disk_of_another_drive"), self.assertRaises(TranscendSysError) as caught:
            ext._reconcile_replace_pending_remove(pool="tank", state_dir="/mock", state=state, old_target="d2", real_new="/dev/loop9", serial="", helpers=helpers)
        self.assertEqual(str(caught.exception), f"zone 1, which a removal has emptied, could not be built again: {ERROR}. Run reprotect, which leaves out a drive that fails")


if __name__ == "__main__":
    unittest.main()
