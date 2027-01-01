#!/usr/bin/env python3
"""init, add and replace on a disk that its old arrays still hold: with --force-wipe they stop those and go on."""
import errno
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import transcend_old_arrays as old_arrays
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_sys as storage
from transcend_sys import TranscendSysError

MIB = 1024 * 1024
STILL_SERVES = (" is still in use by d1 of pool media[.] If other zones run without this drive, the health check repairs them, and so does reprotect[.] .*start the computer once "
                "without this drive and use the pool[.] .*this command gives it its place back$")


class Reached(Exception):
    """The command got past the check of its disk."""


class Machine:
    """Disks and md arrays the way sysfs, lsblk and the kernel's exclusive claim show them, and the directory of the saved pools.
    hides: an lsblk that leaves out an array that was never started, because its size is zero.
    late: the arrays that a timer of udev's is going to start, once fire() is called."""

    def __init__(self, test, hides=False):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.sysfs, self.state_dir, self.systemd = Path(tmp.name) / "block", os.path.join(tmp.name, "state"), os.path.join(tmp.name, "systemd")
        self.sysfs.mkdir()
        os.mkdir(self.state_dir)
        os.mkdir(self.systemd)
        self.hides, self.mounts, self.log, self.above, self.labels, self.late, self.failed = hides, set(), [], {}, {}, set(), set()
        self.unread = set()  # the partitions of disks that did not answer when udev looked at them
        self.on_settle, self.before_stop = lambda: None, lambda dev: None
        self.real_open = os.open
        for patcher in (mock.patch.object(storage, "MD_SYSFS", self.sysfs), mock.patch.object(storage, "_read_mounts", return_value=self.mounts),
                        mock.patch.object(storage, "SYSTEMD_RUN_DIR", self.systemd),
                        mock.patch.object(storage, "_whole_target", side_effect=self.whole), mock.patch.object(storage, "_ends", return_value=(b"", b"")), mock.patch.object(storage, "run_cmd", side_effect=self.run),
                        mock.patch.object(storage, "stop_md_zone", side_effect=self.stop), mock.patch.object(storage.os, "open", self.open),
                        mock.patch.object(storage, "partlabel_path", side_effect=lambda label: self.labels.get(label)),
                        mock.patch.object(old_arrays, "_partuuid", side_effect=self.shown), mock.patch.object(ops.rebind, "_partition_inventory", return_value=[])):
            patcher.start()
            test.addCleanup(patcher.stop)

    def disk(self, name, parts=0):
        (self.sysfs / name).mkdir()
        for num in range(1, parts + 1):
            (self.sysfs / name / f"{name}{num}").mkdir()
            (self.sysfs / name / f"{name}{num}" / "partition").write_text(f"{num}\n")

    def array(self, md, members, state="inactive", metadata="1.2"):
        (self.sysfs / md / "md").mkdir(parents=True)
        (self.sysfs / md / "slaves").mkdir()
        (self.sysfs / md / "md" / "array_state").write_text(state + "\n")
        (self.sysfs / md / "md" / "metadata_version").write_text(metadata + "\n")
        for name in members:
            self.join(md, name)
        if state == "inactive":
            self.late.add(md)

    def state(self, md, word):
        (self.sysfs / md / "md" / "array_state").write_text(word + "\n")

    def join(self, md, name):
        (self.sysfs / md / "slaves" / name).mkdir()
        (self.sysfs / md / "md" / ("dev-" + name) / "block").mkdir(parents=True)
        (self.sysfs / md / "md" / ("dev-" + name) / "block" / "dev").write_text("8:33\n")
        self.member(md, name, "in_sync")

    def member(self, md, name, word):
        """What md says of a member: in_sync, or faulty once it has put it out after errors."""
        (self.sysfs / md / "md" / ("dev-" + name) / "state").write_text(word + "\n")

    def pool(self, name, drives, zones=(), **extra):
        """Save a pool: {drive ID: (status, [node, ...])}, and the (drive ID, partition number) pairs its one zone lists."""
        state = {"pool": name, "zones": [{"members": [{"drive_id": did, "part_num": num} for did, num in zones]}] if zones else [],
                 "drives": [{"drive_id": did, "status": status, "partitions": [
                     {"part_num": num, "partuuid": (self.guid("/dev/" + node) or "").upper() or None} for num, node in enumerate(nodes, 1)]}
                            for did, (status, nodes) in drives.items()], "pending_replace": None, **extra}
        Path(self.state_dir, name + ".json").write_text(json.dumps(state))

    @staticmethod
    def guid(path):
        """Partitions have a PARTUUID, whole disks have none."""
        name = os.path.basename(path)
        return "Guid-" + name if name[-1].isdigit() else None

    def shown(self, path):
        """What lsblk shows of it, which has it from udev."""
        return None if os.path.basename(path) in self.unread else self.guid(path)

    def arrays(self, node):
        """The arrays that hold a node: (name, state)."""
        states = [md / "md" / "array_state" for md in sorted(self.sysfs.glob("md*")) if (md / "slaves" / node).exists()]
        return [(path.parts[-3], path.read_text().strip()) for path in states if path.exists()]

    def whole(self, dev, loop_only):
        """The lsblk record of a disk."""
        def node(name, kind):
            above = [{"path": "/dev/" + md, "type": "raid1", "children": self.above.get(md, [])} for md, state in self.arrays(name)
                     if not (self.hides and state == "inactive")]
            return {"path": "/dev/" + name, "type": kind, "size": 3072 * MIB, "serial": "SN-" + name, "children": above}
        disk = os.path.basename(dev)
        record = node(disk, "disk")
        for part in sorted(p.name for p in (self.sysfs / disk).iterdir()):
            record["children"].append({**node(part, "part"), "fstype": "linux_raid_member"})
        return dev, record

    def run(self, argv, check=True, **_):
        if argv[0] == "systemctl":
            return self.systemctl(*argv[1:], check=check)
        if argv[0] == "mdadm":
            return self.remove(*argv[1:], check=check)
        if argv[0] == "wipefs":  # of a whole disk: what is on its partitions, lsblk names
            return mock.Mock(stdout='{"signatures": [{"type": "gpt", "usage": "partition-table"}]}')
        if argv[:2] == ["sfdisk", "--json"]:  # of a disk on which Linux shows no partition
            return mock.Mock(returncode=0, stdout='{"partitiontable": {}}')
        if argv[0] == "blkid":  # what the disk itself says. Nothing for a whole disk, and then it ends with 2
            assert argv[1:-1] == ["-p", "-s", "PART_ENTRY_UUID", "-o", "value"] and not check, (argv, check)
            return mock.Mock(stdout=(self.guid(argv[-1]) or "").lower() + "\n")
        assert argv == storage.SETTLE_UDEV, argv
        self.log.append("settle")
        self.on_settle()

    def systemctl(self, verb, unit, check):
        md = unit.removeprefix("mdadm-last-resort@").removesuffix(".timer")
        assert (verb, unit, check) == ("stop", f"mdadm-last-resort@{md}.timer", False), (verb, unit, check)
        self.late.discard(md)

    def remove(self, manage, dev, verb, *nodes, check):
        assert (manage, verb, check) == ("--manage", "--remove", True) and nodes, (manage, verb, check, nodes)
        for name in map(os.path.basename, nodes):
            assert "faulty" in (self.sysfs / os.path.basename(dev) / "md" / ("dev-" + name) / "state").read_text(), f"md does not let go of {name}, which is in service"
            shutil.rmtree(self.sysfs / os.path.basename(dev) / "md" / ("dev-" + name))
            (self.sysfs / os.path.basename(dev) / "slaves" / name).rmdir()
        self.log.append(" ".join([dev, "without", *nodes]))

    def stop(self, dev):
        self.before_stop(dev)
        shutil.rmtree(self.sysfs / os.path.basename(dev))
        self.log.append(dev)

    def fire(self):
        """The timers elapse: an array that is there starts, and the start of one that is gone fails."""
        for md in sorted(self.late):
            if (self.sysfs / md).exists():
                (self.sysfs / md / "md" / "array_state").write_text("read-auto\n")
            else:
                self.failed.add(md)
        self.late.clear()

    def open(self, path, flags, *args, **kwargs):
        if not str(path).startswith("/dev/sd"):
            return self.real_open(path, flags, *args, **kwargs)
        assert flags & os.O_EXCL, "a disk is only opened to claim it"
        disk = os.path.basename(path)
        if any(self.arrays(name) for name in [disk, *(p.name for p in (self.sysfs / disk).iterdir())]):
            raise OSError(errno.EBUSY, "Device or resource busy")
        return self.real_open(os.devnull, os.O_RDONLY)


class CommandTests(unittest.TestCase):
    """The four ways to the check of a disk, on a disk whose two old slices sit in arrays that never started."""

    def machine(self, hides=False):
        machine = Machine(self, hides)
        machine.disk("sdc", 2)
        machine.disk("sdd")
        machine.array("md118", ["sdc1"])
        machine.array("md119", ["sdc2"])
        return machine

    def commands(self, machine, force_wipe=True):
        common = {"state_dir": machine.state_dir, "loop_only": False, "force_wipe": force_wipe}
        state = {"pool": "tank", "drives": [], "zones": [], "unprotected_tails": []}
        lost = {**state, "drives": [{"drive_id": "d1", "path": "/dev/sdx#detached-d1", "status": "missing", "partitions": []}]}
        helpers = {"active_md_members": lambda *_, **__: set(), "drive_present": lambda path: False, "next_drive_id": lambda state: "d2"}
        self.journal = {"old_id": None, "slices": [(4 * MIB, 60 * MIB)]}
        return {
            "init": (ops, "_validate_init_layout", lambda: ops.cmd_init(
                pool="tank", mountpoint="/mnt/tank", devices=["/dev/sdc", "/dev/sdd"], redundancy="sdr", min_zone_bytes=64 * MIB, **common)),
            "add": (ops, "verify_add_zones_healthy", lambda: ops._start_add(pool="tank", state=state, device="/dev/sdc", helpers={}, **common)),
            "replace": (ext, "_leave_own_disk", lambda new="/dev/sdc": ext._start_replace(
                pool="tank", state=lost, old_target="d1", new_device=new, helpers=helpers, **common)),
            "move": (ext.replacing, "retarget", lambda new="/dev/sdc": ext._move_replace(
                pool="tank", state=lost, journal=self.journal, new_device=new, helpers=helpers, **common)),
        }

    def test_each_command_takes_a_disk_whose_old_arrays_never_started(self):
        for hides in (False, True):
            for name in ("init", "add", "replace", "move"):
                with self.subTest(command=name, lsblk_hides_inactive_arrays=hides):
                    machine = self.machine(hides)
                    module, following, run = self.commands(machine)[name]
                    with mock.patch.object(module, following, side_effect=Reached), self.assertRaises(Reached):
                        run()
                    looks = 2 if name in ("replace", "move") else 1  # they stop nothing before the zones have been checked too
                    self.assertEqual(machine.log, ["settle"] * looks + ["/dev/md118", "/dev/md119"])

    def test_replace_stops_nothing_before_every_check_has_passed(self):
        """The zones can turn out not to be ready for a replace, and the disk to be that of another drive."""
        for name, check in (("replace", "_reconcile_replace_pending_remove"), ("replace", "_reconcile_recycled_target"), ("replace", "_preflight_replace_zones"),
                            ("move", "_refuse_enrolled_target"), ("move of a replace", "_reconcile_recycled_target"), ("move to a small disk", None)):
            with self.subTest(command=name, check=check):
                machine = self.machine()
                run = self.commands(machine)[name.partition(" ")[0]][2]
                if name == "move of a replace":
                    self.journal["old_id"] = "d1"
                if check is None:
                    self.journal["slices"].append((64 * MIB, 3072 * MIB))
                with mock.patch.object(ext, check or "rebind", side_effect=TranscendSysError("too small, or not now")), self.assertRaisesRegex(TranscendSysError, "too small"):
                    run()
                self.assertEqual(machine.log, ["settle"])

    def test_replace_looks_at_the_disk_first(self):
        """It settles a pending removal later, which can change the pool."""
        machine = self.machine()
        machine.mounts.add("/dev/sdd")
        with mock.patch.object(ext, "_reconcile_replace_pending_remove", side_effect=AssertionError), self.assertRaisesRegex(TranscendSysError, "mounted target .*: /dev/sdd"):
            self.commands(machine)["replace"][2]("/dev/sdd")

    def test_replace_without_force_wipe_looks_at_no_array(self):
        for name in ("replace", "move"):
            with self.subTest(command=name):
                machine = self.machine()
                module, following, run = self.commands(machine, force_wipe=False)[name]
                with mock.patch.object(module, following, side_effect=Reached), self.assertRaises(Reached):
                    run("/dev/sdd")
                self.assertEqual(machine.log, [])

    def test_replace_looks_at_the_disk_once_more_when_its_arrays_are_gone(self):
        for name in ("replace", "move"):
            with self.subTest(command=name):
                machine = self.machine()
                machine.before_stop = lambda dev: machine.mounts.add("/dev/sdc2")
                module, following, run = self.commands(machine)[name]
                with mock.patch.object(module, following, side_effect=Reached), self.assertRaisesRegex(TranscendSysError, "mounted target or descendant: /dev/sdc2"):
                    run()
                self.assertEqual(machine.log, ["settle"] * 2 + ["/dev/md118", "/dev/md119"])

    def test_init_frees_an_array_across_its_own_disks(self):
        machine = Machine(self)
        machine.disk("sdc", 1)
        machine.disk("sdd", 1)
        machine.array("md118", ["sdc1", "sdd1"])
        with mock.patch.object(ops, "_validate_init_layout", side_effect=Reached), self.assertRaises(Reached):
            self.commands(machine)["init"][2]()
        self.assertEqual(machine.log, ["settle", "/dev/md118"])

    def test_without_force_wipe_each_command_refuses_and_stops_nothing(self):
        for name in ("init", "add", "replace", "move"):
            with self.subTest(command=name):
                machine = self.machine(hides=True)
                with self.assertRaisesRegex(TranscendSysError, "pass --force-wipe"):
                    self.commands(machine, force_wipe=False)[name][2]()
                self.assertEqual(machine.log, [])

    def test_each_command_refuses_a_drive_of_another_pool_that_is_stopped(self):
        """No array holds the drive then. Wiping it would take that pool a drive."""
        for name in ("init", "add", "replace", "move"):
            with self.subTest(command=name):
                machine = Machine(self)
                machine.disk("sdc", 2)
                machine.disk("sdd")
                machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"])}, zones=[("d1", 1)])
                with self.assertRaisesRegex(TranscendSysError, "^refusing target: /dev/sdc1 is still in use by d1 of pool media; .*destroy the pool first$"):
                    self.commands(machine)[name][2]()


class ReleaseTests(unittest.TestCase):
    """Which arrays are stopped. /dev/sdc is the disk given to the command; sdd is another disk."""

    def setUp(self):
        self.machine = Machine(self)
        self.machine.disk("sdc", 2)
        self.machine.disk("sdd", 2)

    def release(self, *disks, given_up="", zones=()):
        """given_up: the drive that is replaced, as a message names it. zones: those of its pool, as its state has them."""
        drive, _, pool = given_up.partition(" of pool ")
        old_arrays.release(["/dev/" + disk for disk in disks or ["sdc"]], loop_only=False, state_dir=self.machine.state_dir,
                           given_up=old_arrays.GivenUp({"pool": pool, "zones": list(zones)}, drive) if given_up else None)

    def stopped(self):
        return [line for line in self.machine.log if line != "settle"]

    def refused(self, message, *disks, **more):
        with self.assertRaisesRegex(TranscendSysError, message):
            self.release(*disks, **more)
        self.assertEqual(self.stopped(), [], "a refused command stops nothing")

    def test_an_empty_disk_needs_nothing(self):
        """Another pool's file that cannot be read does not matter."""
        Path(self.machine.state_dir, "broken.json").write_text("{")
        self.machine.disk("sde")
        self.machine.array("md120", ["sdd1"])
        self.release("sde")
        self.assertEqual(self.machine.log, ["settle"])

    def test_a_disk_with_partitions_waits_for_every_saved_pool(self):
        """Also when it is given twice, and also when no array holds it: one of the pools may be stopped."""
        Path(self.machine.state_dir, "broken.json").write_text("{")
        for disks in (["sdc"], ["sdc", "sdc", "sdc"]):
            with self.subTest(disks=disks):
                self.refused("cannot tell whether a saved pool uses this disk: .*/broken.json is not readable as a pool", *disks)

    def test_a_disk_with_partitions_that_no_pool_uses_is_free(self):
        self.machine.pool("media", {"d1": ("removed", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d2", 1)])
        self.release()
        self.assertEqual(self.machine.log, ["settle"])

    def test_an_array_on_the_whole_disk_is_stopped(self):
        """Such a disk has no partitions."""
        self.machine.disk("sde")
        self.machine.array("md118", ["sde"])
        self.release("sde")
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_a_disk_may_be_given_by_a_link(self):
        link = os.path.join(self.machine.state_dir, "ata-DISK_1234")
        os.symlink("/dev/sdc", link)
        self.machine.array("md118", ["sdc1"])
        with mock.patch.object(storage, "_whole_target", side_effect=lambda dev, loop_only: self.machine.whole(os.path.realpath(dev), loop_only)):
            old_arrays.release([link], loop_only=False, state_dir=self.machine.state_dir)
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_no_timer_is_left_to_start_an_array_that_was_stopped(self):
        """The disk has just been plugged in."""
        self.machine.array("md118", ["sdc1"])
        self.machine.array("md119", ["sdc2"])
        self.release()
        self.machine.fire()
        self.assertEqual(self.machine.failed, set())

    def test_no_array_starts_while_another_is_being_stopped(self):
        self.machine.array("md118", ["sdc1"])
        self.machine.array("md119", ["sdc2"])
        self.machine.before_stop = lambda dev: self.machine.fire()
        self.release()
        self.assertEqual((self.stopped(), self.machine.failed), (["/dev/md118", "/dev/md119"], set()))

    def test_an_array_that_is_going_away_holds_nothing(self):
        self.machine.array("md117", ["sdc2"])
        (self.machine.sysfs / "md117" / "md" / "array_state").unlink()
        self.machine.array("md118", ["sdc1"])
        self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_a_disk_that_was_just_plugged_in_is_seen_with_all_its_arrays(self):
        self.machine.on_settle = lambda: self.machine.array("md118", ["sdc1"])
        self.release()
        self.assertEqual(self.machine.log, ["settle", "/dev/md118"])

    def test_a_member_on_another_disk_keeps_the_array(self):
        self.machine.array("md118", ["sdc1", "sdd1"])
        self.machine.array("md119", ["sdc2"])
        self.refused("/dev/md118, an array that was never started, also holds /dev/sdd1, .*mdadm --stop /dev/md118")

    def test_a_member_whose_disk_was_unplugged_does_not_keep_it(self):
        """md still lists it while the array waits, but nobody can say what it was."""
        self.machine.array("md118", ["sdc1"])
        (self.machine.sysfs / "md118" / "slaves" / "sdz1").symlink_to("../../../gone/sdz1")
        with mock.patch.object(old_arrays, "_partuuid", side_effect=lambda path: self.assertNotEqual(path, "/dev/sdz1")):
            self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_disks_given_together_free_each_other(self):
        self.machine.array("md118", ["sdc1", "sdd1"])
        self.release("sdc", "sdd")
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_two_drives_that_left_together_come_back_one_after_the_other(self):
        for status in ("removed", "failed", "replaced"):
            with self.subTest(status=status):
                self.setUp()
                self.machine.pool("tank", {"d0": ("online", []), "d3": ("removed", ["sdc1"]), "d4": (status, ["sdd1"])})
                self.machine.array("md118", ["sdc1", "sdd1"])
                self.release()
                self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_a_slice_that_no_zone_lists_does_not_keep_the_array(self):
        self.machine.pool("tank", {"d1": ("online", ["sdd1", "sdd2"]), "d3": ("removed", ["sdc1"])}, zones=[("d1", 2)])
        self.machine.array("md118", ["sdc1", "sdd1"])
        self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_a_slice_that_a_zone_lists_keeps_the_array(self):
        for status in ("online", "removed"):
            with self.subTest(status=status):
                self.setUp()
                self.machine.pool("tank", {"d1": (status, ["sdd1"]), "d3": ("removed", ["sdc1"])}, zones=[("d1", 1)])
                self.machine.array("md118", ["sdc1", "sdd1"])
                self.refused("also holds /dev/sdd1")

    def test_a_slice_on_record_twice_proves_nothing(self):
        self.machine.pool("tank", {"d3": ("removed", ["sdc1"]), "d4": ("removed", ["sdd1"])})
        self.machine.pool("copy", {"d4": ("removed", ["sdd1"])})
        self.machine.array("md118", ["sdc1", "sdd1"])
        self.refused("also holds /dev/sdd1")

    def test_a_drive_that_a_saved_pool_has_in_service_is_refused_by_name(self):
        """Whether its array runs or not or is not there, and also when no zone lists the slice yet. Stopping the array by hand is no way out."""
        for zones in ([("d1", 1)], []):
            for state in ("inactive", "clean", None):
                with self.subTest(zones=zones, state=state):
                    self.setUp()
                    self.machine.pool("media", {"d1": ("online", ["sdc1"])}, zones=zones)
                    if state:
                        self.machine.array("md118", ["sdc1"], state=state)
                    self.refused("^refusing target: /dev/sdc1 is still in use by d1 of pool media; [^`]*$")

    def test_the_drive_that_is_given_up_may_have_its_slices(self):
        """Its own disk is to take its place: it was away while the pool was used, and md takes none of its slices."""
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d1", 2), ("d2", 2)])
        self.machine.array("md110", ["sdd1"], "clean")  # the pool runs on the other drive
        self.release(given_up="d1 of pool media")
        self.assertEqual(self.stopped(), [])
        self.machine.array("md118", ["sdc1"])
        self.release(given_up="d1 of pool media")
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_it_may_not_while_an_array_that_runs_has_one(self):
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d1", 2), ("d2", 2)])
        self.machine.array("md110", ["sdc2", "sdd2"], "clean")
        self.refused("^refusing target: /dev/sdc2" + STILL_SERVES, given_up="d1 of pool media")
        self.machine.state("md110", "inactive")
        self.refused("^refusing target: /dev/md110, an array that was never started, also holds /dev/sdd2, ", given_up="d1 of pool media")

    def test_an_old_array_that_was_started_from_its_slice_does_not_count(self):
        """The second zone was built again without the drive while it was away, and no longer lists its slice. Then mdadm's timer has started the old mirror from that slice."""
        for listed, number in ((False, 2), (True, 1)):
            with self.subTest(listed=listed):
                self.setUp()
                self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d2", 2)])
                for md, name in (("md110", "sdd1"), ("md111", "sdd2"), ("md118", f"sdc{number}")):
                    self.machine.array(md, [name], "clean")
                self.refused(f"^refusing target: /dev/sdc[12] is still in use by d1 of pool media; ")
                if listed:
                    self.refused("^refusing target: /dev/sdc1" + STILL_SERVES, given_up="d1 of pool media")
                else:
                    self.release(given_up="d1 of pool media")
                    self.assertEqual(self.stopped(), ["/dev/md118"])

    def put_out(self, *nodes, state="clean", **pool):
        """A pool of two drives, d1 on sdc, that is mounted and runs in md110 and md111. md has put these slices out."""
        self.setUp()
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d1", 2), ("d2", 2)], **pool)
        for number in (1, 2):
            self.machine.array(f"md11{number}", [f"sdc{number}", f"sdd{number}"], state)
            self.machine.mounts.add(f"/dev/md11{number}")
        for node in nodes:
            self.machine.member("md11" + node[-1], node, "faulty")

    def test_slices_that_md_has_put_out_are_taken_out_of_arrays_that_go_on(self):
        """A drive with a loose cable. md holds its slices until it is told to let them go."""
        for word in ("faulty", "faulty,write_error", "blocked,faulty"):
            self.put_out("sdc1", "sdc2")
            self.machine.member("md112", "sdc2", word)
            with self.subTest(word=word):
                self.release(given_up="d1 of pool media")
                self.assertEqual(self.stopped(), ["/dev/md111 without /dev/sdc1", "/dev/md112 without /dev/sdc2"])
                self.assertEqual(self.machine.arrays("sdd1") + self.machine.arrays("sdd2"), [("md111", "clean"), ("md112", "clean")])

    def test_two_of_them_in_one_array(self):
        self.put_out("sdc1")
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d1", 2)])
        shutil.rmtree(self.machine.sysfs / "md112")
        self.machine.join("md111", "sdc2")
        self.machine.member("md111", "sdc2", "faulty")
        self.release(given_up="d1 of pool media")
        self.assertEqual(self.stopped(), ["/dev/md111 without /dev/sdc1 /dev/sdc2"])

    def test_they_stay_when_one_array_uses_the_drive_or_nobody_gives_it_up(self):
        for out, given_up in ((("sdc1",), "d1 of pool media"), (("sdc2",), "d1 of pool media"), (("sdc1", "sdc2"), ""), (("sdc1", "sdc2"), "d2 of pool media")):
            with self.subTest(out=out, given_up=given_up):
                self.put_out(*out)
                self.refused("^refusing target: /dev/sdc[12]" + (STILL_SERVES if given_up == "d1 of pool media" else " is still in use by d1 of pool media; remove the drive from that pool"),
                             given_up=given_up)

    def test_nobody_is_told_to_start_without_a_drive_that_a_zone_needs(self):
        """The first zone runs only with this drive, because md has put the other one out there. The second zone runs without this drive."""
        self.put_out("sdd1", "sdc2")
        zones = [zone_of(idx, "raid1", f"sdc{idx - 110}", f"sdd{idx - 110}") for idx in (111, 112)]
        self.refused("^refusing target: /dev/sdc1 belongs to d1 of pool media, and zone 111 may need it, .*[.] Do not wipe this disk before the others are back$",
                     given_up="d1 of pool media", zones=zones)
        self.refused("^refusing target: /dev/sdc1" + STILL_SERVES, given_up="d1 of pool media", zones=zones[1:])

    def test_nothing_is_taken_out_before_the_disk_has_passed_the_other_checks(self):
        self.put_out("sdc1", "sdc2")
        self.machine.mounts.add("/dev/sdc2")
        self.refused("mounted target or descendant: /dev/sdc2", given_up="d1 of pool media")

    def test_only_slices_of_that_drive_are_taken_out(self):
        """The array of somebody else has put out a partition of the disk. No pool has it on record, or the drive has left its pool."""
        self.machine.disk("sde", 1)
        for status, nodes in (("online", ["sdc1"]), ("removed", ["sdc1", "sdc2"])):
            shutil.rmtree(self.machine.sysfs / "md120", ignore_errors=True)
            self.machine.pool("media", {"d1": ("online", ["sdc1"]), "d3": (status, nodes[1:])}, zones=[("d1", 1)])
            self.machine.array("md120", ["sdc2", "sde1"], "clean")
            self.machine.member("md120", "sdc2", "faulty")
            with self.subTest(status=status):
                self.refused("active holder: /dev/md120", given_up="d1 of pool media")

    def test_an_array_that_has_put_out_only_one_of_two_slices_stays(self):
        """The pool no longer uses the drive, but this array does."""
        self.machine.pool("media", {"d1": ("failed", ["sdc1", "sdc2"])})
        self.machine.array("md120", ["sdc1", "sdc2", "sdd1"], "clean")
        self.machine.member("md120", "sdc1", "faulty")
        self.refused("active holder: /dev/md120", given_up="d1 of pool media")

    def test_a_slice_that_an_array_keeps_as_a_spare_was_not_put_out(self):
        self.put_out("sdc1", "sdc2")
        self.machine.member("md112", "sdc2", "spare")
        self.refused("^refusing target: /dev/sdc2" + STILL_SERVES, given_up="d1 of pool media")

    def test_an_array_that_never_started_is_stopped_whatever_it_says_of_the_slice(self):
        self.machine.pool("media", {"d1": ("online", ["sdc1"])}, zones=[("d1", 1)])
        self.machine.array("md118", ["sdc1"])
        self.machine.member("md118", "sdc1", "faulty")
        self.release(given_up="d1 of pool media")
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_an_array_in_which_something_else_fails_meanwhile_is_judged_again(self):
        self.put_out("sdc1", "sdc2")
        settled = []

        def next_look():
            settled.append(len(self.stopped()))
            self.machine.on_settle = lambda: settled.append(len(self.stopped()))
        self.machine.on_settle = next_look
        real, looks = old_arrays._arrays_on, []

        def look(nodes):
            looks.append(nodes)
            if len(looks) == 3:  # the second array, right before its slice is taken out
                self.machine.member("md112", "sdd2", "faulty")
            return real(nodes)
        with mock.patch.object(old_arrays, "_arrays_on", look):
            self.release(given_up="d1 of pool media")
        self.assertEqual((settled, self.stopped()), ([0, 1], ["/dev/md111 without /dev/sdc1", "/dev/md112 without /dev/sdc2"]))

    def test_its_disk_stays_while_a_zone_may_need_it(self):
        """A second drive has dropped out too. The array of the zone has failed, and the slice of the first one can be what brings it back."""
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1), ("d2", 1), ("d1", 2), ("d2", 2)])
        zones = [zone_of(idx, "raid1", f"sdc{idx - 109}", f"sdd{idx - 109}") for idx in (110, 111)]
        for idx in (110, 111):
            self.machine.array(f"md{idx}", [f"sdc{idx - 109}", f"sdd{idx - 109}"], "clean")
            self.machine.member(f"md{idx}", f"sdc{idx - 109}", "faulty")
        (self.machine.sysfs / "md111" / "md" / "dev-sdd2" / "block" / "dev").unlink()
        self.refused("^refusing target: /dev/sdc1 belongs to d1 of pool media, and zone 111 may need it, because too few of its other members are in service[.] "
                     "Do not wipe this disk before the others are back$", given_up="d1 of pool media", zones=zones)
        self.refused("^refusing target: /dev/sdc1 is still in use by d1 of pool media; ", given_up="d2 of pool media", zones=zones)
        self.release(given_up="d1 of pool media", zones=zones[:1])
        self.assertEqual(self.stopped(), ["/dev/md110 without /dev/sdc1", "/dev/md111 without /dev/sdc2"])

    def test_only_slices_that_the_pool_still_uses_can_be_needed(self):
        self.machine.pool("media", {"d1": ("failed", ["sdc1", "sdc2", "sdx3"])}, zones=[("d1", 3)])
        self.release(given_up="d1 of pool media", zones=[zone_of(3, "raid1", "sdc3", "sdd1")])
        self.assertEqual(self.stopped(), [])

    def test_nobody_else_may(self):
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("online", ["sdd1", "sdd2"])}, zones=[("d1", 1)])
        for given_up in ("d2 of pool media", "d1 of pool tank", ""):
            self.refused("^refusing target: /dev/sdc1 is still in use by d1 of pool media; ", given_up=given_up)
        self.machine.pool("media", {"d1": ("online", ["sdd1"])}, pending_add={"partuuids": [self.machine.guid("/dev/sdc2")]})
        self.refused("^refusing target: /dev/sdc2 is still in use by the unfinished add of pool media; ", given_up="d1 of pool media")

    def test_every_partition_of_every_disk_is_looked_up(self):
        for node in ("sdc1", "sdc2", "sdd1", "sdd2"):
            with self.subTest(node=node):
                self.setUp()
                self.machine.pool("media", {"d1": ("online", [node])}, zones=[("d1", 1)])
                self.refused(f"/dev/{node} is still in use by d1 of pool media", "sdc", "sdd")

    def test_a_disk_that_did_not_answer_udev_is_recognised_all_the_same(self):
        """Then lsblk shows no PARTUUID for its partitions, and the disk looked like one that no pool knows."""
        self.machine.pool("media", {"d1": ("online", ["sdc1", "sdc2"]), "d2": ("removed", ["sdd1"])}, zones=[("d1", 2)])
        self.machine.unread = {"sdc1", "sdc2", "sdd1", "sdd2"}
        self.refused("^refusing target: /dev/sdc1 is still in use by d1 of pool media; ")
        self.release("sdd")
        self.assertEqual(self.machine.log, ["settle", "settle"])

    def test_a_slice_that_a_zone_still_lists_is_in_service_whatever_the_status(self):
        self.machine.pool("media", {"d1": ("removed", ["sdc1"])}, zones=[("d1", 1)])
        self.machine.array("md118", ["sdc1"])
        self.refused("is still in use by d1 of pool media")

    def test_a_drive_without_a_status_is_in_service(self):
        self.machine.pool("media", {"d1": (None, ["sdc1"])})
        self.machine.array("md118", ["sdc1"])
        self.refused("is still in use by d1 of pool media")

    def test_a_slice_that_only_an_unfinished_operation_names_is_in_use(self):
        for journal, target in (({"pending_add": {"partuuids": ["gUID-sdc1"]}}, "the unfinished add of pool media"),
                                ({"pending_replace": {"partuuids": ["gUID-sdc1"], "parts": None}}, "the unfinished replace of pool media"),
                                ({"pending_reprotect": {"parts": {"d1": "gUID-sdc1"}, "partuuids": None}}, "the unfinished reprotect of pool media")):
            with self.subTest(target=target):
                self.setUp()
                self.machine.pool("media", {"d1": ("online", [])}, **journal)
                self.refused("is still in use by " + target)

    def test_a_retired_slice_that_an_unfinished_operation_names_keeps_the_array(self):
        self.machine.pool("tank", {"d3": ("removed", ["sdc1"]), "d4": ("removed", ["sdd1"])}, pending_reclaim={"parts": {"d4": "gUID-sdd1"}})
        self.machine.array("md118", ["sdc1", "sdd1"])
        self.refused("also holds /dev/sdd1")

    def test_a_pool_of_the_first_version_is_recognised_by_its_labels(self):
        """It saved no PARTUUIDs."""
        for status, stops in (("online", False), ("removed", True)):
            with self.subTest(status=status):
                self.setUp()
                self.machine.labels["media_d1_p1"] = "/dev/sdc1"
                self.machine.pool("media", {"d1": (status, ["sdx", "sdy"])})
                self.machine.array("md118", ["sdc1"], state="read-auto" if stops else "inactive")
                if stops:
                    self.release()
                    self.assertEqual(self.stopped(), ["/dev/md118"])
                else:
                    self.refused("/dev/sdc1 is still in use by d1 of pool media")

    def test_a_whole_disk_matches_no_partition_that_has_no_name(self):
        self.machine.pool("media", {"d1": ("online", ["sdx"])})
        self.machine.array("md118", ["sdc"])
        self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_a_running_array_is_stopped_only_when_every_slice_has_left_its_pool(self):
        for other, stops in ((("removed", ["sdd1"]), True), (("removed", []), False)):
            with self.subTest(other=other):
                self.setUp()
                self.machine.pool("tank", {"d3": ("removed", ["sdc1"]), "d4": other})
                self.machine.array("md118", ["sdc1", "sdd1"], state="read-auto")
                if stops:
                    self.release()
                    self.assertEqual(self.stopped(), ["/dev/md118"])
                else:
                    self.refused("active holder: /dev/md118; .*mdadm --stop /dev/md118")

    def test_a_running_array_without_any_record_is_refused_also_when_all_of_it_is_on_the_disk(self):
        self.machine.array("md118", ["sdc1"], state="clean")
        self.refused("active holder: /dev/md118")

    def test_the_container_of_a_firmware_raid_is_refused(self):
        self.machine.array("md127", ["sdc"], metadata="external:imsm")
        self.refused("active holder: /dev/md127")

    def test_anything_else_in_the_way_is_found_before_an_array_is_stopped(self):
        def mounted():
            self.machine.mounts.add("/dev/sdc2")

        def stacked():
            self.machine.above["md118"] = [{"path": "/dev/mapper/vault", "type": "crypt"}]

        def mounted_above():
            self.machine.mounts.add("/dev/md118")
        for obstacle, message in ((mounted, "mounted target or descendant: /dev/sdc2"), (stacked, "active holder: .*vault$"),
                                  (mounted_above, "mounted target or descendant: /dev/md118$")):
            with self.subTest(obstacle=obstacle.__name__):
                self.setUp()
                self.machine.pool("tank", {"d3": ("removed", ["sdc1"])})
                self.machine.array("md118", ["sdc1"], state="read-auto")
                obstacle()
                self.refused(message)

    def test_every_disk_is_checked_before_an_array_is_stopped(self):
        self.machine.array("md118", ["sdc1"])
        self.machine.mounts.add("/dev/sdd2")
        self.refused("mounted target or descendant: /dev/sdd2", "sdc", "sdd")

    def test_a_slice_that_joined_meanwhile_has_not_been_judged(self):
        self.machine.array("md118", ["sdc1"])
        self.machine.array("md119", ["sdc2"])
        self.machine.before_stop = lambda dev: dev == "/dev/md118" and self.machine.join("md119", "sdd2")
        with self.assertRaisesRegex(TranscendSysError, "/dev/md119, an array that was never started, also holds /dev/sdd2"):
            self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_an_array_that_starts_meanwhile_is_judged_again(self):
        """udev's timer fired between the look and the stop."""
        for left in (True, False):
            with self.subTest(left=left):
                self.setUp()
                if left:
                    self.machine.pool("tank", {"d3": ("removed", ["sdc1", "sdc2"])})
                self.machine.array("md118", ["sdc1"])
                self.machine.array("md119", ["sdc2"])
                self.machine.before_stop = lambda dev: dev == "/dev/md118" and self.machine.state("md119", "read-auto")
                if left:
                    self.release()
                    self.assertEqual(self.machine.log, ["settle", "/dev/md118", "settle", "/dev/md119"])
                else:
                    with self.assertRaisesRegex(TranscendSysError, "active holder: /dev/md119; .*mdadm --stop /dev/md119"):
                        self.release()
                    self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_an_array_that_changes_all_the_time_is_left_alone(self):
        self.machine.pool("tank", {"d3": ("removed", ["sdc1"])})
        self.machine.array("md118", ["sdc1"])
        states = iter(["read-auto", "inactive"] * 9)
        with mock.patch.object(storage, "cancel_late_start", side_effect=lambda dev: self.machine.state("md118", next(states))), \
                self.assertRaisesRegex(TranscendSysError, "^/dev/md118 changed while the disk was being checked; run the command again$"):
            self.release()
        self.assertEqual(self.machine.log, ["settle"] * 3)

    def test_an_array_that_is_gone_meanwhile_needs_no_stop(self):
        self.machine.array("md118", ["sdc1"])
        self.machine.array("md119", ["sdc2"])
        self.machine.before_stop = lambda dev: dev == "/dev/md118" and shutil.rmtree(self.machine.sysfs / "md119")
        self.release()
        self.assertEqual(self.stopped(), ["/dev/md118"])

    def test_somebody_else_may_stop_arrays_at_the_same_time(self):
        """One look is enough, however many of them go away by themselves."""
        self.machine.disk("sde", 6)
        for number in range(6):
            self.machine.array(f"md12{number}", [f"sde{number + 1}"])
        self.machine.before_stop = lambda dev: shutil.rmtree(self.machine.sysfs / f"md12{int(dev[-1]) + 1}")
        old_arrays.release(["/dev/sde"], loop_only=False, state_dir=self.machine.state_dir)
        self.assertEqual(self.machine.log, ["settle", "/dev/md120", "/dev/md122", "/dev/md124"])

    def test_a_saved_pool_that_cannot_be_read_is_named(self):
        for text in ("{", "[]", '{"pool": "media"}', '{"pool": "media", "zones": [], "drives": [{}]}'):
            with self.subTest(text=text):
                self.setUp()
                Path(self.machine.state_dir, "media.json").write_text(text)
                self.machine.array("md118", ["sdc1"])
                self.refused("cannot tell whether a saved pool uses this disk: .*/media.json")


def zone_of(idx, level, *nodes, width=None):
    """A zone of the pool's state with a slice on each of these nodes, in the array md<idx>. The drive of sda is d0 here, except that those of the pool
    above are d1 (sdc) and d2 (sdd)."""
    return {"zone_idx": idx, "md_path": f"/dev/md{idx}", "raid_level": level, "raid_devices": width or len(nodes),
            "members": [{"drive_id": {"sdc": "d1", "sdd": "d2"}.get(node[:3], "d" + str(ord(node[2]) - ord("a") + 6)), "part_path": "/dev/" + node} for node in nodes]}


class NeededTests(unittest.TestCase):
    """why_needed: whether every zone can do without a drive. sdc is the disk of d1."""

    def needed(self, level, nodes, others="in_sync", state="clean", change=lambda machine: None, taken=()):
        """What is said of d1 when md says this of the other members. taken: the slices that the array has, if not all of them."""
        machine = Machine(self)
        zone = zone_of(120, level, *nodes)
        if state:
            machine.array("md120", taken or nodes, state)
            for node, word in zip([node for node in taken or nodes if node[:3] != "sdc"], [others] if isinstance(others, str) else others):
                machine.member("md120", node, word)
        change(machine)
        return old_arrays.why_needed({"zones": [zone]}, "d1")

    REASON = "zone 120 may need it, because too few of its other members are in service"

    def test_a_mirror_needs_one_of_the_others(self):
        for word in ("in_sync", "in_sync,write_error,want_replacement", "write_mostly,in_sync"):
            self.assertEqual(self.needed("raid1", ["sda1", "sdc1"], word), "", word)
        for word in ("faulty", "faulty,in_sync,blocked", "spare", "", "in_sync_not"):
            self.assertEqual(self.needed("raid1", ["sda1", "sdc1"], word), self.REASON, word)
        self.assertEqual(self.needed("raid1", ["sda1", "sdb1", "sdc1"], ["faulty", "in_sync"]), "")

    def test_parity_arrays_can_do_without_one_or_two(self):
        five = ["sda1", "sdb1", "sdc1", "sdd1", "sde1"]
        for level, nodes, words, able in (("raid5", five[:4], [], True), ("raid5", five[:4], ["faulty"], False), ("raid6", five, [], True), ("raid6", five, ["faulty"], True),
                                          ("raid6", five, ["faulty"] * 2, False), ("raid10", five[:4], [], False)):
            with self.subTest(level=level, out=len(words)):
                self.assertEqual(self.needed(level, nodes, words), "" if able else self.REASON)

    def test_an_array_that_does_not_run_holds_nothing(self):
        for state, able in (("clean", True), ("active", True), ("read-auto", True), ("write-pending", True), ("inactive", False), ("clear", False), ("broken", False), (None, False)):
            with self.subTest(state=state):
                self.assertEqual(self.needed("raid1", ["sda1", "sdc1"], state=state), "" if able else self.REASON)

    def test_md_goes_on_listing_a_disk_that_is_gone(self):
        def pulled_out(machine):
            (machine.sysfs / "md120" / "md" / "dev-sda1" / "block" / "dev").unlink()

        def forgotten(machine):
            (machine.sysfs / "md120" / "md" / "dev-sda1" / "state").unlink()
        for change in (pulled_out, forgotten):
            with self.subTest(change=change.__name__):
                self.assertEqual(self.needed("raid1", ["sda1", "sdc1"], change=change), self.REASON)

    def test_a_member_that_is_no_slice_of_the_zone_does_not_count(self):
        """The zone's name leads to an array of something else, or a slice is away."""
        self.assertEqual(self.needed("raid1", ["sda1", "sdc1"], taken=["sde1", "sdc1"]), self.REASON)
        self.assertEqual(self.needed("raid1", ["sda1#detached-d6", "sdc1"], taken=["sda1", "sdc1"]), self.REASON)

    def test_the_name_of_a_zone_is_a_link_to_its_array(self):
        machine, zone = Machine(self), zone_of(120, "raid1", "sda1", "sdc1")
        machine.array("md120", ["sda1", "sdc1"], "clean")
        zone["md_path"] = os.path.join(machine.state_dir, "tank_z120")
        os.symlink("/dev/md120", zone["md_path"])
        self.assertEqual(old_arrays.why_needed({"zones": [zone]}, "d1"), "")

    def test_only_zones_that_list_the_drive_are_asked(self):
        for zones, said in (([zone_of(7, "raid1", "sda1", "sdb1")], ""), ([zone_of(7, "raid1", "sda1", "sdb1"), zone_of(8, "raid1", "sda2", "sdc2")], "zone 8 may need it, ")):
            Machine(self)
            self.assertEqual(old_arrays.why_needed({"zones": zones}, "d1").partition("because")[0], said)


class UnusedTests(unittest.TestCase):
    """stop_unused_arrays, for a pool that is not started because one of its disks has to be detached first."""

    def setUp(self):
        self.machine = Machine(self)
        for disk in ("sda", "sdb", "sdc"):
            self.machine.disk(disk, 2)
        for md, members, state in (("md1", ["sda1", "sdb1"], "read-auto"), ("md2", ["sda2"], "inactive"), ("md3", ["sdb2"], "clean"), ("md4", ["sdc1"], "clean")):
            self.machine.array(md, members, state)

    def test_every_array_of_these_partitions_is_stopped_whether_it_runs_or_not(self):
        self.assertEqual(storage.stop_unused_arrays(["/dev/sda1", "/dev/sda2", "/dev/sdb1", "/dev/sdb2"]), [])
        self.assertEqual(sorted(self.machine.log), ["/dev/md1", "/dev/md2", "/dev/md3"])

    def test_one_that_is_in_use_is_returned_and_the_others_are_stopped(self):
        def in_use(device):
            if device in ("/dev/md1", "/dev/md2"):
                raise TranscendSysError("mdadm: Cannot get exclusive access")
        self.machine.before_stop = in_use
        self.assertEqual(sorted(storage.stop_unused_arrays(["/dev/sda1", "/dev/sda2", "/dev/sdb2"])), ["/dev/md1", "/dev/md2"])
        self.assertEqual(self.machine.log, ["/dev/md3"])


class SysTests(unittest.TestCase):
    """The two places in transcend_sys that deal with what a disk's earlier use left behind."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.commands = Path(tmp.name), []
        (self.root / "md118" / "md").mkdir(parents=True)
        (self.root / "systemd").mkdir()
        self.state("inactive")
        exists = os.path.exists
        for patcher in (mock.patch.object(storage, "MD_SYSFS", self.root), mock.patch.object(storage, "SYSTEMD_RUN_DIR", str(self.root / "systemd")),
                        mock.patch.object(storage, "run_cmd", side_effect=lambda argv, **kw: self.commands.append((argv, kw))),
                        mock.patch.object(storage.os.path, "exists", side_effect=lambda path: path in ("/dev/md118", "/dev/sdc7") or exists(path)),
                        mock.patch.object(storage, "zone_link_snapshot"), mock.patch.object(storage, "remove_stopped_zone_link")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def state(self, text):
        (self.root / "md118" / "md" / "array_state").write_text(text + "\n")

    def stop(self):
        self.commands.clear()
        storage.stop_md_zone("/dev/md118")
        return [argv for argv, _ in self.commands if argv[0] != "udevadm"]

    def test_the_timer_goes_before_an_array_that_was_never_started(self):
        self.assertEqual(self.stop(), [["systemctl", "stop", "mdadm-last-resort@md118.timer"], ["mdadm", "--stop", "/dev/md118"]])
        self.assertEqual(self.commands[0][1], {"check": False}, "most arrays have no such timer")

    def test_no_other_array_has_a_timer_to_stop(self):
        for change in (lambda: self.state("clean"), lambda: self.state("read-auto"), (self.root / "md118" / "md" / "array_state").unlink):
            change()
            self.assertEqual(self.stop(), [["mdadm", "--stop", "/dev/md118"]])

    def test_a_machine_without_systemd_has_no_timers(self):
        (self.root / "systemd").rmdir()
        self.assertEqual(self.stop(), [["mdadm", "--stop", "/dev/md118"]])

    def test_an_appended_partition_starts_without_an_old_superblock(self):
        """udev would put the new partition into the old array otherwise, and the new array could not have it."""
        self.assertEqual(storage.append_gpt_partition("/dev/sdc", 7, 3 * MIB, MIB, part_name="tank_d4_p7"), "/dev/sdc7")
        self.assertEqual(self.commands[0][0], ["sfdisk", "--append", "--no-reread", "--wipe-partitions", "always", "/dev/sdc"])


if __name__ == "__main__":
    unittest.main()
