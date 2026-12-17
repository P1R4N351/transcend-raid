"""Cases that reviews raised against the reprotect journal, and guards that no other test covers.
The simulated world is the one of test_reprotect_restart."""
from contextlib import ExitStack, nullcontext
import os
import pathlib
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import transcend_ops as ops
import transcend_remove_resume as resume
import transcend_zone_rebuild as rezone
from test_reprotect_restart import SDR, RestartCase, World, geometry, slice_path, status_of
from transcend_sys import TranscendSysError

BUSY = r"\(it was in use, could not be opened for writing, or did not answer in time\)"
AWAY = r"\(its drive was not attached\)"
UNREAD = r"\(its metadata could not be read\)"
SETTLE = (r"^udev did not finish its queued device events within 90 seconds, so the slices' labels and identities may "
          r"be out of date and none was written; run reprotect again once `udevadm settle` returns$")


def partition(world, drive, part_num):
    return next(p for p in world.saved["drives"][drive]["partitions"] if p["part_num"] == part_num)


def tails(world):
    return [(t["drive_id"], t["part_num"]) for t in world.saved["unprotected_tails"]]


class WriteSideTests(RestartCase):
    def test_udev_that_does_not_settle_before_the_clear_writes_no_slice(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.udev_stuck = True
            with self.assertRaisesRegex(TranscendSysError, SETTLE):
                world.reprotect()
            self.assertFalse([e for e in world.effects if e[0] in ("clear", "probe", "create")])
            self.assertEqual((world.journal()["zone_idx"], world.journal()["phase"]), (1, "clear"))
            self.assertEqual(world.journal().get("suspected", {}), {})
            world.udev_stuck = False
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_udev_that_does_not_settle_before_the_build_creates_nothing(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.hooks[("clear", slice_path(3, 1))] = lambda: setattr(world, "udev_stuck", True)
            with self.assertRaisesRegex(TranscendSysError, SETTLE):
                world.reprotect()
            self.assertIn(("clear", slice_path(3, 1)), world.effects)
            self.assertNotIn(("create", 1), world.effects)
            self.assertEqual(world.journal()["phase"], "clear")
            world.udev_stuck = False
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_slice_whose_node_changes_before_its_clear_is_not_written(self):
        # The node no longer leads to the device held for the slice since its identity was read: nothing is written.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            path = slice_path(3, 1)
            world.vanishing.add(path)
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 1: the slice of d3 is left out if that goes on {AWAY}; "
                                                           r"run reprotect again$"):
                world.reprotect()
            self.assertEqual(world.signs[path], "old-1")
            self.assertNotIn(("clear", path), world.effects)
            self.assertEqual(world.journal()["suspected"], {"d3": 1})

    def test_member_whose_node_leaves_its_held_device_before_the_build_is_not_built_on(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))

            def pinned(members):
                held = {m["part_path"]: world.rdev(m["part_path"]) for m in members}
                held[slice_path(3, 1)] = ("another device", 0)
                return nullcontext(held)

            stack.enter_context(patch.object(rezone, "_pinned", side_effect=pinned))
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 1: the slice of d3 is left out if that goes on {AWAY}; "
                                                           r"run reprotect again$"):
                world.reprotect()
            self.assertNotIn(("create", 1), world.effects)
            self.assertEqual(world.journal()["suspected"], {"d3": 1})

    def test_signed_slice_that_mdadm_cannot_open_is_counted_beside_slices_cleared_earlier(self):
        # Clearing the other slices leaves them blank, so on the next run only their write probes run. The probe opens
        # a slice exclusively for writing as mdadm does: a slice that mdadm cannot open still gets its second count.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            path = slice_path(3, 1)
            world.held_open.add(path)
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 1: the slice of d3 is left out if that goes on {BUSY}; "
                                                           r"run reprotect again$"):
                world.reprotect()
            self.assertEqual((world.signs[slice_path(0, 1)], world.signs[slice_path(1, 1)]), (None, None))
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 1: it is rebuilt without the slice of d3 {BUSY}; "
                                                           r"run reprotect again$"):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d3": "busy"})
            self.finish(world)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(geometry(world)[1], ("raid1", ["d0", "d1"]))
            self.assertEqual(world.signs[path], "old-1")
            self.assertEqual(partition(world, 3, 2).get("reclaim_failed"), True)

    def test_drive_that_goes_away_during_a_write_is_not_a_zone_that_is_away(self):
        # Two slices were attached and cleared in the same run: no slice of the zone is away, the host is to check.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("clear", slice_path(0, 1)))
            path = slice_path(0, 1)
            world.unwritable.add(path)
            world.vanishing.add(path)
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 1: the slice of d0 could not be checked {AWAY}; no other "
                                                           r"slice of the zone passed that step, so none is counted: check the "
                                                           r"host\. The zone's data has been moved off it, and other degraded "
                                                           r"zones wait for this one; run reprotect again$"):
                world.reprotect()
            self.assertNotIn("away", world.journal())
            self.assertEqual((world.signs[slice_path(1, 1)], world.signs[slice_path(3, 1)]), (None, None))
            world.unwritable.clear()
            world.vanishing.clear()
            self.finish(world)
            self.assert_repaired(world, SDR)

    def test_examine_that_fails_passes_wipefs_for_a_slice_whose_wipefs_failed(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            world.examine_fails.add(slice_path(1, 2))
            world.unreadable.add(slice_path(3, 2))
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 2: the slice of d3 is left out if that goes on {UNREAD}; "
                                                           rf"the slice of d1 could not be checked {UNREAD}; run reprotect "
                                                           r"again$"):
                world.reprotect()
            self.assertEqual(world.journal()["suspected"], {"d3": 1})


class PresenceTests(RestartCase):
    def test_absent_drive_whose_node_another_disk_took_is_away_not_attached(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            for drive in world.saved["drives"]:
                drive["serial"] = f"SER-{drive['drive_id']}"
            world.detached |= {1, 3}
            world.node_taken.add(1)
            world.serials["/dev/loop1"] = "SER-other"
            for left in ("2 more runs", "1 more run"):
                with self.assertRaisesRegex(TranscendSysError, rf"^zone 2: the slice of d1 could not be checked {AWAY}; the "
                                                               rf"slice of d3 could not be checked {AWAY}; no slice of the zone "
                                                               r"is attached, so none is counted\. The zone's data has been "
                                                               rf"moved off it; if its drives are still away for {left}, their "
                                                               r"slices are left out and the zone is dropped\. Other degraded "
                                                               r"zones wait for this one; run reprotect again$"):
                    world.reprotect()
            with self.assertRaisesRegex(TranscendSysError, rf"^zone 2: it is rebuilt without the slice of d1 {AWAY}; it is "
                                                           rf"rebuilt without the slice of d3 {AWAY}; run reprotect again$"):
                world.reprotect()
            self.assertEqual(world.journal()["excluded"], {"d1": "absent", "d3": "absent"})

    def test_saved_serial_decides_whether_the_disk_at_a_node_is_the_drive(self):
        drive = {"drive_id": "d1", "serial": "SER-1"}
        answers = ["SER-1", "SER-2", "", TranscendSysError("lsblk failed for /dev/sdb")]
        with patch.object(rezone, "_disk_serial", side_effect=answers):
            self.assertEqual([rezone._same_disk(drive, "/dev/sdb") for _ in answers], [True, False, True, True])
        with patch.object(rezone, "_disk_serial", side_effect=AssertionError("asked a disk saved without a serial")):
            for saved in ("", " ", "sdb", "loop1", "nvme0n1", "mmcblk0"):
                self.assertTrue(rezone._same_disk({"drive_id": "d1", "serial": saved}, "/dev/sdb"))
        with patch.object(rezone, "_probe_lsblk", return_value={"serial": " WD-123 "}):
            self.assertEqual(rezone._disk_serial("/dev/sdb"), "WD-123")
        for error, text in ((ValueError("Expecting value"), "Expecting value"),
                            (FileNotFoundError(2, "No such file or directory", "lsblk"),
                             "[Errno 2] No such file or directory: 'lsblk'")):
            with self.subTest(error=type(error).__name__), patch.object(rezone, "_probe_lsblk", side_effect=error):
                with self.assertRaises(TranscendSysError) as caught:
                    rezone._disk_serial("/dev/sdb")
                self.assertEqual(str(caught.exception), f"cannot read the serial of /dev/sdb: {text}")

    def test_label_that_outlives_its_drive_is_no_slice(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            path = slice_path(3, 1)
            world.detached.add(3)
            world.lingering_labels.add(path)
            world.forbidden.add(path)
            self.count_absence(world)


class HoldTests(unittest.TestCase):
    def test_hold_of_a_node_that_is_gone_is_an_absence_and_a_hold_yields_the_device_number(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(rezone._Finding) as caught:
                with rezone._held(os.path.join(root, "gone")):
                    self.fail("held a node that does not exist")
            self.assertEqual((caught.exception.reason, caught.exception.step), ("absent", "pin"))
            path = os.path.join(root, "slice")
            pathlib.Path(path).write_bytes(b"slice")
            closed = []
            real_close = os.close
            with patch.object(os, "close", side_effect=lambda fd: (closed.append(fd), real_close(fd))):
                with rezone._held(path) as device:
                    self.assertEqual((device, closed), (os.stat(path).st_rdev, []))
            self.assertEqual(len(closed), 1)

    def test_write_probe_refuses_a_slice_that_is_not_the_device_held_for_it(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "slice")
            data = bytes(range(256)) * 2048
            pathlib.Path(path).write_bytes(data)
            held = os.stat(path).st_rdev
            passed = set()
            with self.assertRaises(rezone._Finding) as caught:
                rezone._probe_write(path, passed, held + 1)
            self.assertEqual((caught.exception.reason, caught.exception.step), ("absent", "open"))
            self.assertEqual((passed, pathlib.Path(path).read_bytes()), (set(), data))
            rezone._probe_write(path, passed, held)
            self.assertEqual((passed, pathlib.Path(path).read_bytes()), ({"open", "read", "write"}, data))

    def test_blank_slice_probe_is_bound_to_the_device_held_since_its_identity(self):
        member = {"drive_id": "d3", "part_num": 2, "part_path": slice_path(3, 1)}
        with patch.object(rezone, "_held", side_effect=lambda _: nullcontext(41)), \
                patch.object(rezone, "_identity", return_value="same"), \
                patch.object(resume, "_member_md", return_value=None), \
                patch.object(rezone, "_probe_write") as probe:
            passed = set()
            rezone._zero({}, {"uuid": "old-1"}, member, probe=True, passed=passed)
        probe.assert_called_once_with(member["part_path"], passed, 41)
        self.assertEqual(passed, {"pin", "identity", "wipefs"})

    def test_balance_status_needs_the_paused_answer_and_its_return_code(self):
        state, journal = {"mountpoint": "/mock"}, {"fsid": "fs"}
        cases = ((1, "Balance on '/mock' is paused\n", True), (1, "Balance on '/mock' is running\n", False),
                 (0, "Balance on '/mock' is paused\n", False), (0, "No balance found on '/mock'\n", False))
        for rc, out, paused in cases:
            answer = MagicMock(returncode=rc, stdout=out, stderr="")
            with self.subTest(rc=rc, out=out), patch.object(rezone, "_exclusive_operation", return_value=None), \
                    patch.object(rezone, "run_cmd", return_value=answer):
                self.assertEqual(rezone._balance_paused(state, journal), paused)

    def test_cleared_zone_holds_no_data_whether_or_not_the_pool_is_mounted(self):
        with patch.object(rezone, "_device_total", side_effect=AssertionError("asked the filesystem")):
            for mounted in (True, False):
                self.assertTrue(rezone.holds_no_data({rezone.KEY: {"phase": "clear"}, "mountpoint": "/mock"}, mounted))


class DropTests(RestartCase):
    def dropped(self, stack):
        """Zone 2 with d3 left out earlier: the one remaining slice, d1's, cannot form an array."""
        world = self.killed_at(stack, ("save", 2, "clear"))
        world.saved[rezone.KEY]["excluded"] = {"d3": "unwritable"}
        return world, slice_path(1, 2)

    def test_dropped_zone_slice_that_takes_no_write_or_changed_in_the_sweep_is_no_free_space(self):
        for fault in ("unwritable", "replaced"):
            with self.subTest(fault=fault), ExitStack() as stack:
                world, path = self.dropped(stack)
                if fault == "unwritable":
                    world.unwritable.add(path)
                else:
                    world.replaced_after[path] = 1  # the same partition at attach, another one at the sweep
                world.reprotect()
                self.assertNotIn(rezone.KEY, world.saved)
                self.assertEqual(partition(world, 1, 3).get("reclaim_failed"), True)
                self.assertNotIn(("d1", 3), tails(world))

    def test_dropped_zone_slice_that_only_failed_to_answer_at_attach_is_not_quarantined(self):
        with ExitStack() as stack:
            world, path = self.dropped(stack)
            world.unlabelled.add(path)
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            part = partition(world, 1, 3)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, None))

    def test_slice_that_answers_only_at_the_final_sweep_and_takes_no_write_is_no_free_space(self):
        # Its identity does not answer at attach nor in the drop's own sweep, so neither finds evidence; the sweep
        # before the commit does, and the commit must not give the slice back as free space.
        with ExitStack() as stack:
            world, path = self.dropped(stack)
            world.unwritable.add(path)
            reads = []

            def partition_id(pool, member):
                if member["part_path"] == path:
                    reads.append(path)
                    if len(reads) <= 2:
                        raise TranscendSysError(f"ambiguous or absent PARTUUID at {path}")
                return world.partition_id(pool, member)

            stack.enter_context(patch.object(resume, "_partition_id", side_effect=partition_id))
            world.reprotect()
            self.assertEqual(len(reads), 3)
            self.assertNotIn(rezone.KEY, world.saved)
            part = partition(world, 1, 3)
            self.assertEqual((part["zone_idx"], part.get("reclaim_failed")), (None, True))
            self.assertNotIn(("d1", 3), tails(world))


class CommitTests(RestartCase):
    def excluded(self, stack):
        world = self.killed_at(stack, ("save", 1, "clear"))
        world.unwritable = {slice_path(0, 1)}
        with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d0 \(a write to it "
                                                       r"failed\); run reprotect again$"):
            world.reprotect()
        return world

    def test_commit_frees_only_the_roster_partition_of_a_left_out_drive(self):
        with ExitStack() as stack:
            world = self.excluded(stack)
            spare = {"part_num": 9, "part_path": "/dev/loop0p9", "start_byte": 900 * 1024 ** 2, "span_bytes": 64 * 1024 ** 2,
                     "partuuid": "GPT-loop0p9", "zone_idx": None}
            world.saved["drives"][0]["partitions"].append(dict(spare))
            self.finish(world)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(partition(world, 0, 2).get("reclaim_failed"), True)
            self.assertEqual(partition(world, 0, 9), spare)

    def test_commit_leaves_alone_a_roster_partition_that_claims_another_zone(self):
        # Seen right at zone 1's commit: zone 0's own commit later in the run gives up a claim that its record does
        # not list, as it should.
        with ExitStack() as stack:
            world = self.excluded(stack)
            partition(world, 0, 2)["zone_idx"] = 0
            seen = {}
            world.hooks[("save", None, None)] = lambda: seen.update(partition(world, 0, 2))
            world.reprotect()
            self.assertEqual(geometry(world)[1], ("raid1", ["d1", "d3"]))
            self.assertEqual((seen["zone_idx"], seen.get("reclaim_failed"), seen.get("quarantine_cleanup")), (0, None, None))

    def test_left_out_slice_that_cannot_be_read_is_recorded_with_the_array_it_last_joined(self):
        # The first recovery array was built on d0, d1 and d3; d3 went away and was left out, and the zone was built
        # again without it. Its slice still carries the first array: the cleanup record must name that array.
        with ExitStack() as stack:
            world = self.killed_at(stack, ("create", 1))
            first = world.journal()["recovery_uuid"]
            self.assertEqual(world.journal()["joined"], {"d0": first, "d1": first, "d3": first})
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            self.count_absence(world)
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.signs[slice_path(3, 1)], first)
            self.assertEqual(partition(world, 3, 2)["quarantine_cleanup"]["md_uuid"], first)

    def test_left_out_slice_that_never_joined_and_cannot_be_read_is_recorded_with_the_original_array(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 1, "clear"))
            world.detached.add(3)
            for array in world.arrays.values():
                array["members"] = {p for p in array["members"] if not p.startswith("/dev/loop3p")}
            self.count_absence(world)
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(partition(world, 3, 2)["quarantine_cleanup"]["md_uuid"], "old-1")

    def test_left_out_slice_that_is_read_is_recorded_with_the_array_it_carries(self):
        # A journal saved before joined existed: the slice's own metadata decides.
        with World() as world:
            world.build_loses = {slice_path(3, 1)}
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d3 \(md marked it "
                                                           r"faulty in the recovery array\); run reprotect again$"):
                world.reprotect()
            first = world.journal()["recovery_uuid"]
            del world.saved[rezone.KEY]["joined"]
            world.unwritable.add(slice_path(3, 1))
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertEqual(world.signs[slice_path(3, 1)], first)
            self.assertEqual(partition(world, 3, 2)["quarantine_cleanup"]["md_uuid"], first)

    def test_left_out_slice_that_is_blank_but_unidentified_gets_no_cleanup_record(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("clear", slice_path(0, 1)))
            path = slice_path(0, 1)
            world.unwritable.add(path)
            with self.assertRaisesRegex(TranscendSysError, r"^zone 1: it is rebuilt without the slice of d0 \(a write to it "
                                                           r"failed\); run reprotect again$"):
                world.reprotect()
            self.assertIsNone(world.signs[path])
            world.id_glitch_after[path] = 1  # the build's sweep identifies it; the sweep before the commit cannot
            world.reprotect()
            self.assertNotIn(rezone.KEY, world.saved)
            part = partition(world, 0, 2)
            self.assertEqual(part.get("reclaim_failed"), True)
            self.assertNotIn("quarantine_cleanup", part)


class EvacuationAndSaveTests(RestartCase):
    def test_zone_registered_but_not_whole_after_a_removal_ends_keeps_its_journal(self):
        with ExitStack() as stack:
            # md took d2 back, then dropped it again while the earlier removal ended: registered, but not whole.
            world = self.killed_at(stack, ("save", 2, "evacuate"))
            world.detached.discard(2)
            for idx, array in world.arrays.items():
                array["members"].add(slice_path(2, idx))
            world.sysfs_node, world.busy = False, "device remove"
            real_running = rezone._removal_running

            def removal_ends(journal, error):
                world.busy = "none"
                world.arrays[2]["members"].discard(slice_path(2, 2))
                return real_running(journal, error)

            stack.enter_context(patch.object(rezone, "_removal_running", side_effect=removal_ends))
            self.finish(world)
            self.assertNotIn(rezone.KEY, world.saved)
            self.assertLess(world.effects.index(("evacuate", 2)), world.effects.index(("save", None, None)))

    def test_run_that_leaves_a_zone_for_later_keeps_the_absent_drives_status(self):
        with World() as world:
            with patch.object(ops, "_apply_reprotect_zones"):
                world.reprotect()
            self.assertIn("d2", [m["drive_id"] for z in world.saved["zones"] for m in z["members"]])
            self.assertEqual(status_of(world, "d2"), "online")

    def test_rebuild_stops_before_it_builds_when_answering_slices_cannot_form_an_array(self):
        with ExitStack() as stack:
            world = self.killed_at(stack, ("save", 2, "clear"))
            real_attached = rezone._attached

            def attached(state, zone, journal, present):
                usable, found, passed = real_attached(state, zone, journal, present)
                return usable[:1], found, passed  # a slice missing from the answer without a finding: never so

            stack.enter_context(patch.object(rezone, "_attached", side_effect=attached))
            with self.assertRaisesRegex(AssertionError, r"^zone 2: no geometry for 1 usable slices$"):
                world.reprotect()
            self.assertNotIn(("create", 2), world.effects)


if __name__ == "__main__":
    unittest.main()
