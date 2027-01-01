"""Slices that the pool goes on without, when their disk is attached again.

On Debian 13 (2026-12-27) the new disk of a replace dropped out while md filled its slice of zone 1, and the replace was finished with another disk. The machine
started with all disks attached. md had started zone 1 with the slice of the disk that had dropped out, and without the one of the disk that had taken its place.
assemble said "unverified active members", and the pool did not start by itself. In a simulation the slice also joined a zone that ran without a drive, and the
next replace failed: md did not fill the slice of the new disk, because the place was taken.

On 2026-12-31 a drive dropped out while an add widened zone 0. The new disk took its place in the zones 1 to 7. Then the new disk lost contact, and the machine
started with all disks. md had taken the first drive's slice back into the array of zone 5. The pool ran. But a replace of that drive was refused, because its
disk was in use, and at the next start assemble said "unverified active members"."""
from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import test_old_arrays as old_disks  # as a module, so that its own tests are not collected here again
import transcend_dirty_start as dirty
import transcend_given_up as given_up
import transcend_ops as ops
import transcend_rebind as rebind
import transcend_rebuild_alias as alias
import transcend_sys as storage
from test_undone_start import block
from transcend_sys import TranscendSysError

DISKS = {"d0": "sda", "d1": "sdb", "d2": "sdc", "d3": "sdd"}
FILLING, REPLACING = dirty.FILLING, given_up.REPLACING
NOTE = "md had put {} into the pool's arrays. The pool goes on without it"


def slice_of(number, seen, *, array=1, features=0, level=1, width=2):
    """The superblock of member number of an array. It shows these members in service."""
    page = bytearray(block(number, array=array, out=set(range(8)) - set(seen), level=level, width=width))
    page[dirty.FEATURES] |= features
    return bytes(page)


# md has given the second new disk the number of the first one, which had dropped out while md filled its slice.
OWN = {"/dev/sda1": slice_of(0, {0, 2}), "/dev/sdd1": slice_of(2, {0, 2}), "/dev/sda2": slice_of(0, {0, 2}, array=2), "/dev/sdd2": slice_of(2, {0, 2}, array=2)}
LEFT = "/dev/sdc1"
UNFINISHED = slice_of(2, {0, 1, 2}, features=FILLING | REPLACING)
COMPLETE = slice_of(2, {0, 1, 2})


class Host(old_disks.Machine):
    """Pool tank with two mirrors on d0 and d3. d3 has replaced d1. Another disk, d2, was to do so before, and dropped out. Its slice of zone 0 is left."""

    def __init__(self, test, left=UNFINISHED):
        super().__init__(test)
        self.blocks, self.naps, self.holds_on, self.start = {**OWN, LEFT: left}, [], 0, dirty.Start(False, {}, None, [])
        for where, name, value in ((alias.quarantine, "MD_SYSFS", self.sysfs), (given_up, "run_cmd", self.mdadm), (given_up.time, "sleep", self.naps.append),
                                   (dirty, "_superblocks", lambda paths: {path: self.blocks[path] for path in sorted(paths) if path in self.blocks}), (dirty, "noted", self.noted),
                                   (rebind, "_partition_inventory", self.rows)):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        zones = [{"zone_idx": n, "members": [{"drive_id": did, "part_num": n + 1, "part_path": f"/dev/{DISKS[did]}{n + 1}"} for did in ("d0", "d3")]} for n in (0, 1)]
        self.state = {"pool": "tank", "mountpoint": "/mnt/tank", "zones": zones, "drives": [
            {"drive_id": did, "status": status, "path": "/dev/" + disk, "partitions": [{"part_num": n, "partuuid": f"GUID-{disk.upper()}{n}", "part_path": f"/dev/{disk}{n}"} for n in (1, 2)]}
            for (did, disk), status in zip(DISKS.items(), ("online", "replaced", "replaced", "online"))]}

    def rows(self):
        return [{"path": f"/dev/{disk}{n}", "pkname": "/dev/" + disk, "type": "part", "partlabel": f"tank_{did}_p{n}", "partuuid": f"guid-{disk}{n}"}
                for did, disk in DISKS.items() for n in (1, 2)]

    def mdadm(self, argv, check=True):
        """md lets go of a slice only after some tries. mdadm clears none that is in use."""
        assert argv[0] == "mdadm" and check == ("--zero-superblock" in argv), argv
        self.log.append(" ".join(argv[1:]))
        path, holds = argv[-1], [md for md, _state in self.arrays(os.path.basename(argv[-1]))]
        if "--fail" in argv:
            self.member(holds[0], os.path.basename(path), "faulty")
        elif "--remove" in argv and self.holds_on:
            self.holds_on -= 1
        elif "--remove" in argv:
            self.remove("--manage", argv[2], "--remove", path, check=True)
            self.log.pop()
        elif holds:
            raise TranscendSysError(f"mdadm: Couldn't open {path} for write - not zeroing")
        else:
            del self.blocks[path]

    def noted(self, slices):
        """Every bitmap has one bit: the place has the number of the disk's letter. The array must still run then: a mirror's last bits are cleared when it is stopped."""
        self.log.append("noted " + " ".join(slices))
        return [ord(path[7]) for path in slices]

    def keep_out(self, *left, start=False, **how):
        """What is told, and what was done."""
        self.blocks.update(left)
        del self.log[:]
        return given_up.keep_out(self.state, how.pop("loop_only", False), start=self.start if start else None, **how), list(self.log)


FAIL, REMOVE, CLEAR, LATE = f"--manage /dev/md127 --fail {LEFT}", f"--manage /dev/md127 --remove {LEFT}", f"--zero-superblock {LEFT}", "noted /dev/sdd1"


class KeepOutCase(unittest.TestCase):
    left = UNFINISHED

    def setUp(self):
        self.host = Host(self, self.left)

    def busy(self, _device):
        raise TranscendSysError("mdadm: Cannot get exclusive access")


class UnfinishedTests(KeepOutCase):
    """md had not finished the slice. It is of no use to anybody."""

    def test_at_a_start_the_array_is_stopped_and_the_slice_cleared(self):
        """--fail would make md write to an array that nobody has written to yet. Then a healthy slice that was left out would no longer be current."""
        self.host.array("md127", ["sda1", "sdc1"], "read-auto")
        self.host.array("md126", ["sda2", "sdd2"], "read-auto")
        self.assertEqual(self.host.keep_out(start=True), ([NOTE.format(LEFT)], [LATE, "/dev/md127", CLEAR]))
        self.assertEqual(self.host.blocks, OWN)

    def test_before_that_the_notes_of_the_slice_that_came_too_late_are_read(self):
        """The array was started from one member, and without d3, although it had been written to with both when the power failed."""
        for start, late in ((True, {"/dev/sdd1": [100]}), (False, {})):
            self.host.array("md127", ["sda1", "sdc1"], "read-auto" if start else "clean")
            self.host.keep_out((LEFT, UNFINISHED), start=start)
            self.assertEqual(self.host.start.late, late)
            self.host.start.late = {}
        self.host.array("md125", ["sda1", "sdc1", "sdd1"], "read-auto")
        self.assertNotIn(LATE, self.host.keep_out((LEFT, UNFINISHED), start=True)[1])
        self.assertEqual(self.host.start.late, {}, "it is a member")

    def test_an_array_is_stopped_also_when_such_notes_cannot_be_read(self):
        self.host.array("md127", ["sda1", "sdc1"], "read-auto")
        with mock.patch.object(dirty, "noted", side_effect=TranscendSysError("md's bitmap on /dev/sdd1 cannot be read")):
            self.assertEqual(self.host.keep_out(start=True), ([NOTE.format(LEFT)], ["/dev/md127", CLEAR]))
        self.assertEqual(self.host.start.late, {})

    def test_so_is_one_that_waits_for_its_other_members(self):
        for start in (True, False):
            self.host.array("md127", ["sda1", "sdc1"])
            self.assertEqual(self.host.keep_out((LEFT, UNFINISHED), start=start), ([], ["/dev/md127", CLEAR]))

    def test_an_array_that_is_in_use_goes_on_without_it(self):
        """assemble is called again while the pool is mounted."""
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.before_stop = self.busy
        self.assertEqual(self.host.keep_out(start=True), ([NOTE.format(LEFT)], [LATE, FAIL, REMOVE, CLEAR]))

    def test_while_the_pool_runs_nothing_is_stopped(self):
        """md does not let go of the slice before it has stopped filling it."""
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.holds_on = 3
        self.assertEqual(self.host.keep_out(), ([NOTE.format(LEFT)], [FAIL, *[REMOVE] * 4, CLEAR]))
        self.assertEqual(self.host.naps, [0.5] * 3)

    def test_md_can_hold_on_to_it(self):
        """The next time it is tried again. Until then the others are kept out all the same."""
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.holds_on = 1000
        told, done = self.host.keep_out(("/dev/sdc2", slice_of(2, {0, 1, 2}, array=2, features=FILLING)))
        self.assertEqual((told, done), ([NOTE.format(LEFT)], [FAIL, *[REMOVE] * 20, CLEAR, "--zero-superblock /dev/sdc2"]))
        self.assertEqual(self.host.blocks, {**OWN, LEFT: UNFINISHED})
        self.host.holds_on = 0
        self.assertEqual(self.host.keep_out()[1], [FAIL, REMOVE, CLEAR])

    def test_it_stays_where_the_array_needs_it(self):
        """The other member failed after md had filled this one."""
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.member("md127", "sda1", "faulty")
        for name, value in (("level", "raid1"), ("raid_disks", "2")):
            (self.host.sysfs / "md127" / "md" / name).write_text(value + "\n")
        self.host.before_stop = self.busy
        for start in (True, False):
            self.assertEqual(self.host.keep_out((LEFT, COMPLETE), start=start), ([NOTE.format(LEFT)], [LATE] * start))

    def test_what_md_had_not_finished(self):
        """A spare has no place in the array, or md was filling it for a place, or for that of another slice. For a moment only the last sign is left."""
        for kind, left in (("spare", slice_of(2, {0, 1})), ("in a free place", slice_of(2, {0, 2}, features=FILLING)), ("filled", slice_of(2, {0, 1, 2}, features=REPLACING))):
            with self.subTest(kind):
                self.assertEqual(self.host.keep_out((LEFT, left)), ([], [CLEAR]))

    def test_only_what_is_still_there_is_cleared(self):
        """md can finish a slice while it is a member, and another disk can get its name."""
        for kind, now in (("finished", COMPLETE), ("another slice", slice_of(3, {0}, features=FILLING)), ("gone", None)):
            with self.subTest(kind):
                self.host.array("md127", ["sda1", "sdc1"])
                self.host.before_stop = lambda _: self.host.blocks.pop(LEFT) and now and self.host.blocks.update({LEFT: now})
                self.assertEqual(self.host.keep_out((LEFT, UNFINISHED))[1], ["/dev/md127"])


class CompleteTests(KeepOutCase):
    """md had finished the slice. So it has the files of an earlier time."""
    left = COMPLETE

    def test_it_is_taken_out_but_never_cleared(self):
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.assertEqual(self.host.keep_out(), ([NOTE.format(LEFT)], [FAIL, REMOVE]))
        self.host.array("md125", ["sda1", "sdc1"], "read-auto")
        self.assertEqual(self.host.keep_out(start=True), ([NOTE.format(LEFT)], [LATE, "/dev/md125"]))
        self.assertEqual(self.host.keep_out(start=True), ([], []))
        self.assertEqual(self.host.blocks, {**OWN, LEFT: COMPLETE})

    def test_one_that_has_more_than_the_others_is_left_to_the_user(self):
        """It was used without them. Then they are out of service in its superblock."""
        self.host.array("md127", ["sda1", "sdc1"], "read-auto")
        self.assertEqual(self.host.keep_out((LEFT, slice_of(2, {2})), start=True), ([], []))

    def test_the_others_must_be_there_and_finished(self):
        """The number of d3 in the array is also that of this slice, so it shows nothing about d3."""
        self.host.array("md127", ["sdc1"], "read-auto")
        for d0 in (slice_of(0, {0, 2}, features=FILLING), slice_of(0, {2}), slice_of(0, {0, 2}, array=3)):
            self.assertEqual(self.host.keep_out(("/dev/sda1", d0), start=True), ([], []))

    def test_with_parity_enough_of_them_are_needed(self):
        for level, width, enough in ((5, 3, False), (5, 2, True), (6, 3, True), (6, 4, False)):
            with self.subTest(level=level, width=width):
                self.assertEqual(given_up._others_have_it(slice_of(2, {0, 1, 2}, level=level, width=width), OWN.values()), enough)


class StillUsedTests(KeepOutCase):
    """The drive still serves other zones. Another one has its place in zone 0 since it dropped out during an add, or since a replace has got so far."""
    left = COMPLETE

    def setUp(self):
        super().setUp()
        self.drive = self.host.state["drives"][2]
        self.drive["status"] = "online"

    def test_the_slice_is_taken_out_of_the_array_that_md_has_put_it_into(self):
        self.host.array("md127", ["sda1", "sdc1"], "read-auto")
        self.assertEqual(self.host.keep_out(start=True), ([NOTE.format(LEFT)], [LATE, "/dev/md127"]))
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.assertEqual(self.host.keep_out(), ([NOTE.format(LEFT)], [FAIL, REMOVE]))
        self.assertEqual(self.host.blocks, {**OWN, LEFT: COMPLETE})

    def test_an_array_that_waits_with_it_is_stopped(self):
        self.host.array("md127", ["sdc1"], "inactive")
        self.assertEqual(self.host.keep_out(), ([], ["/dev/md127"]))

    def test_one_that_md_had_not_finished_is_cleared(self):
        self.assertEqual(self.host.keep_out((LEFT, UNFINISHED), start=True), ([], [CLEAR]))

    def test_no_disk_has_to_read_while_the_pool_runs_and_no_array_has_one(self):
        """The health check runs every five minutes, and disks can sleep."""
        for drive in self.host.state["drives"]:
            drive["status"] = "online"
        with mock.patch.object(dirty, "_superblocks", side_effect=lambda paths: self.assertEqual(sorted(paths), []) or {}) as looked:
            self.assertEqual(self.host.keep_out((LEFT, UNFINISHED)), ([], []))
        self.assertEqual(looked.call_count, 2)

    def test_every_one_is_named(self):
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.array("md126", ["sda2", "sdc2"], "clean")
        told, _ = self.host.keep_out(("/dev/sdc2", slice_of(2, {0, 1, 2}, array=2)))
        self.assertEqual(told, ["md had put /dev/sdc1, /dev/sdc2 into the pool's arrays. The pool goes on without them"])

    def test_an_older_array_of_the_zone_is_left_to_the_user(self):
        """The drive is in use, so that array is named, with the command that stops it (transcend_rebuild_alias)."""
        self.host.array("md127", ["sdc1"], "read-auto")
        self.assertEqual(self.host.keep_out((LEFT, slice_of(2, {0, 1, 2}, array=7)), start=True), ([], []))

    def test_one_that_the_zone_lists_is_none_of_them(self):
        self.host.array("md127", ["sda1", "sdc1"], "clean")
        self.host.state["zones"][0]["members"].append({"drive_id": "d2", "part_num": 1, "part_path": LEFT})
        self.assertEqual(self.host.keep_out(), ([], []))


class OldArrayTests(KeepOutCase):
    """The zone was built again since. The slice belongs to its old array, which can have the zone's name."""
    left = slice_of(2, {0, 1, 2}, array=7)

    def test_at_a_start_it_is_stopped(self):
        for state in ("inactive", "read-auto"):
            self.host.array("md127", ["sdc1", "sdc2"], state)
            self.assertEqual(self.host.keep_out(("/dev/sdc2", slice_of(0, {0}, array=7)), start=True), ([], ["/dev/md127"]), "nothing is cleared")

    def test_one_that_is_in_use_goes_on(self):
        self.host.array("md127", ["sdc1"], "clean")
        self.host.before_stop = self.busy
        self.assertEqual(self.host.keep_out(start=True), ([], []))

    def test_while_the_pool_runs_it_is_left_alone(self):
        self.host.array("md127", ["sdc1"], "read-auto")
        self.assertEqual(self.host.keep_out(), ([], []))

    def test_so_is_one_that_has_anything_else(self):
        self.host.array("md127", ["sdc1", "sdx1"], "read-auto")
        self.assertEqual(self.host.keep_out(start=True), ([], []))


class WhichDisksTests(KeepOutCase):
    def test_a_pool_that_uses_all_its_slices_costs_no_look(self):
        listed = {(member["drive_id"], member["part_num"]) for zone in self.host.state["zones"] for member in zone["members"]}
        for drive in self.host.state["drives"]:
            drive["partitions"] = [part for part in drive["partitions"] if (drive["drive_id"], part["part_num"]) in listed]
        with mock.patch.object(rebind, "_partition_inventory", side_effect=AssertionError("not needed")):
            self.assertEqual(self.host.keep_out(), ([], []))

    def test_every_drive_that_the_pool_goes_on_without(self):
        for status, done in (("removed", [CLEAR]), ("failed", [CLEAR]), ("replaced", [CLEAR]), ("online", []), ("missing", [])):
            self.host.state["drives"][2]["status"] = status
            self.assertEqual(self.host.keep_out((LEFT, UNFINISHED)), ([], done), status)

    def test_a_slice_that_a_zone_uses_is_none_of_them(self):
        """A drive that has failed is still listed in the zones that lack it, until they are repaired. md may be filling its slice."""
        self.host.state["drives"][3]["status"] = "failed"
        self.assertEqual(self.host.keep_out(("/dev/sdd1", UNFINISHED)), ([], [CLEAR]))

    def test_the_disks_that_an_unfinished_replace_had_before(self):
        """Not in a zone that is not done: there the command takes the slice out itself, and md can have finished it."""
        self.host.state["drives"][2]["status"] = "online"
        journal = {"new_id": "d3", "old_id": "d1", "previous_ids": ["d2"], "done": [0], "steps": [{"zone_idx": n, "kind": "slot", "part_num": n + 1} for n in (0, 1)]}
        self.host.state["pending_replace"] = journal
        second = "/dev/sdc2", slice_of(2, {0, 1, 2}, array=2, features=FILLING)
        self.assertEqual(self.host.keep_out(second), ([], [CLEAR]))
        journal["done"] = [0, 1]
        self.assertEqual(self.host.keep_out(second)[1], ["--zero-superblock /dev/sdc2"])

    def test_only_loop_devices_with_loop_only(self):
        self.assertEqual(self.host.keep_out(loop_only=True), ([], []))
        rows = [dict(row, path=row["path"].replace("/dev/sd", "/dev/loop")) for row in self.host.rows()]
        self.host.blocks = {path.replace("/dev/sd", "/dev/loop"): page for path, page in self.host.blocks.items()}
        self.assertEqual(self.host.keep_out(loop_only=True, rows=rows), ([], ["--zero-superblock /dev/loopc1"]))

    def test_a_partition_without_a_superblock_or_with_a_foreign_one_is_passed_over(self):
        for page in (bytes(4096), b"\0" + UNFINISHED[1:]):
            self.assertEqual(self.host.keep_out((LEFT, page)), ([], []))


class CallerTests(KeepOutCase):
    """Who asks for it, and when."""

    def setUp(self):
        super().setUp()
        self.directory = self.enterContext(TemporaryDirectory())
        self.file = Path(self.directory, "tank.json")
        self.file.touch()
        self.kept = self.enterContext(mock.patch.object(given_up, "keep_out", return_value=["a note"]))

    def test_a_command_that_changes_the_pool(self):
        for where, name, value in ((ops, "load_state", self.host.state), (ops, "refresh_device_paths", None), (ops, "_array_trouble", None), (alias, "stop_deserted", None),
                                   (alias, "free_names", None), (ops.removal, "account_free_partitions", None), (ops.replacing, "account_unpartitioned_ends", None)):
            self.enterContext(mock.patch.object(where, name, return_value=value))
        ops._load_operational_state(self.directory, "tank", False, read_only=True)
        self.kept.assert_not_called()
        self.kept.side_effect = lambda *_: ops._array_trouble.assert_not_called()
        ops._load_operational_state(self.directory, "tank", True)
        self.kept.assert_called_once_with(self.host.state, True)

    def test_the_start_before_it_looks_at_the_arrays(self):
        rows = self.host.rows()
        for where, name, value in ((ops, "load_state", self.host.state), (ops, "refresh_device_paths", None), (ops, "_zone_candidates", [[], []]), (ops, "run_cmd", None),
                                   (rebind, "adopt_copies", None), (rebind, "_partition_inventory", rows), (rebind, "look_alikes", {}), (ops.old_arrays, "free_names", ["old arrays"])):
            self.enterContext(mock.patch.object(where, name, return_value=value))
        self.enterContext(mock.patch.object(rebind, "with_old_copies", side_effect=TranscendSysError("the slices are looked at")))
        with self.assertRaisesRegex(TranscendSysError, "^old arrays; a note; the slices are looked at$"):
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.directory, loop_only=False)
        self.kept.assert_called_once_with(self.host.state, False, rows, start=mock.ANY)
        self.assertIsInstance(self.kept.call_args.kwargs["start"], dirty.Start)

    def check(self, *, mounted=True, busy=False, others=False):
        """What the health check does before it reads the pool's status."""
        seen = []
        with mock.patch.object(ops, "load_state", return_value=self.host.state), mock.patch.object(ops, "_is_mounted", side_effect={"/mnt/tank": mounted}.get), \
                mock.patch.object(ops, "_pool_operation_active", return_value=busy), \
                mock.patch.object(ops, "cmd_status", side_effect=lambda **_: seen.extend(self.kept.mock_calls) or {"mounted": False, "zones": [], "state": "PROTECTED"}), \
                mock.patch.object(ops, "_classify_monitor_alert", side_effect=lambda status: status), mock.patch.object(ops, "_repairable", return_value=False), \
                ops.pool_lock(self.directory, "tank") if others else nullcontext():
            ops.cmd_monitor(pool="tank", state_dir=self.directory, loop_only=True)
        self.kept.reset_mock()
        return seen

    def test_the_health_check_while_the_pool_is_mounted_and_no_command_is_at_work(self):
        self.assertEqual(self.check(), [mock.call(self.host.state, True)])
        for reason in ({"mounted": False}, {"busy": True}, {"others": True}):
            self.assertEqual(self.check(**reason), [], reason)

    def test_the_health_check_of_a_pool_that_does_not_exist_leaves_no_file(self):
        self.file.unlink()
        self.assertEqual(self.check(), [])
        self.assertEqual(os.listdir(self.directory), [])

    def test_the_health_check_goes_on_when_it_fails(self):
        for error in (TranscendSysError("no answer"), OSError("no such device")):
            self.kept.side_effect = error
            self.assertEqual(self.check(), [mock.call(self.host.state, True)])


if __name__ == "__main__":
    unittest.main()
