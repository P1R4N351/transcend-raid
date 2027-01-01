#!/usr/bin/env python3
"""A widening or a zone opening that an interruption left half done continues from its recorded sub-steps,
after a plain rerun or after a power cycle, and a later disk can take it over."""
from __future__ import annotations

import copy
import io
import itertools
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from subprocess import CompletedProcess
from unittest import mock

import test_replace_journal as rj
import transcend_assemble as assemble
import transcend_drive_ids as drive_ids
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_replace_journal as replacing
import transcend_sys as system
from transcend_sys import TranscendSysError, part_path

MIB = 1024 * 1024
POOL = "trtest65"
MNT = "/tmp/mnt65"
MD = f"/dev/md/{POOL}_z0"
OTHER = f"/dev/md/{POOL}_z9"
OLD = ["/dev/loop1p1", "/dev/loop2p1"]
NEW = "/dev/loop3p1"
EARLIER = "/dev/loop4p1"
OLD_UUID = "0000000a:00000000:00000000:00000000"


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the tool catches it."""


class Kernel:
    """md arrays by name, the devices that Btrfs uses, the GPT tables, and every command the tool ran. It refuses the
    two things that would lose pool data: wiping a device Btrfs uses, and creating an array over one."""

    def __init__(self, zone0=True):
        self.arrays = {OTHER: self.array("b", "raid5", ["/dev/x1", "/dev/x2"])}
        if zone0:
            self.arrays[MD] = self.array(OLD_UUID, "raid1", OLD)
        self.used = set(self.arrays)
        self.tables = {}
        self.lag = {}
        self.commands = []
        self.kill = None
        self.enospc = None
        self.size = 1 << 30
        self.parked = {}  # inactive arrays without a name that udev made of slices that still carry old metadata
        self.unplugged = set()  # disks

    @staticmethod
    def array(uuid, level, parts):
        return {"uuid": uuid, "level": level, "raid_disks": len(parts), "sync": "idle",
                "members": {p: "in_sync" for p in parts}}

    def kill_after(self, nth):
        self.kill = lambda: len(self.commands) == nth

    def ran(self, argv):
        self.commands.append(list(argv))
        if self.kill and self.kill():
            raise Killed(argv)

    def power_cycle(self):
        """Boot assembles only the arrays that hold pool data; a reshape stopped mid-way waits frozen. The kernel
        reads every partition table afresh."""
        self.lag = {}
        self.arrays = {md: a for md, a in self.arrays.items() if md in self.used}
        for array in self.arrays.values():
            if array["sync"] == "reshape":
                array["sync"] = "frozen"

    def run(self, argv, check=True, **kw):
        argv = list(argv)
        if argv[:2] == ["mdadm", "--grow"] and (argv[2] == "--continue" or any(a.startswith("--raid-devices=") for a in argv)):
            assert kw.get("log_path"), f"{argv} must run detached from the tool"
        if argv[:3] == ["btrfs", "filesystem", "resize"]:
            assert not any(a.get("suspended") for a in self.arrays.values()), "resize would wait on a suspended window"
        if argv[:2] == ["wipefs", "-a"]:
            assert argv[2] not in self.used, f"wiped {argv[2]}, which Btrfs uses"
        elif argv[:3] == ["btrfs", "device", "add"]:
            assert argv[-2] in self.arrays, f"added {argv[-2]}, which does not exist"
            self.used.add(argv[-2])
        elif argv[:2] == ["mdadm", "--manage"]:
            self._manage(argv[2], argv[3], argv[4])
        elif argv[:1] == ["mdadm"] and argv[1] in ("--add", "--grow"):
            self._grow(argv)
        elif argv[:2] == ["partx", "-u"]:
            self.partx_update(argv[2])
        self.ran(argv)
        return CompletedProcess(argv, 0, "", "")

    def _manage(self, md, verb, part):
        members = self.arrays[md]["members"]
        if verb == "--fail" and part in members:
            members[part] = "faulty"
        elif verb == "--remove" and members.get(part) in ("faulty", "spare"):
            del members[part]

    def _grow(self, argv):
        array = self.arrays[argv[3] if argv[2] == "--continue" else argv[2]]
        if argv[1] == "--add":
            array["members"][argv[3]] = "spare"
        elif "--level=5" in argv and len(argv) == 4:
            array["level"] = "raid5"
        elif argv[2] == "--continue":
            array["sync"] = "reshape"
        else:
            width = int(next(a for a in argv if a.startswith("--raid-devices=")).split("=")[1])
            array.update(raid_disks=width, sync="reshape", suspended=True)
            array["members"] = {p: "in_sync" for p in array["members"]}

    def wait(self, real_md, max_polls=None):
        array = self.arrays[real_md]
        assert array["sync"] != "frozen", "waited on a frozen reshape"
        array["sync"] = "idle"

    def release(self, md):
        array = self.arrays[md]
        if array.get("suspended") and array["sync"] == "idle":
            array["suspended"] = False
            return True
        return False

    def evacuate(self, device, mountpoint):
        if device not in self.used:
            raise TranscendSysError(f"{device} is not a device of {mountpoint}")
        if self.enospc:
            if self.enospc == "lost":
                self.used.discard(device)
            self.ran(["btrfs", "device", "remove", device])
            raise TranscendSysError(f"command failed (rc=1): btrfs device remove {device} {mountpoint}\n"
                                    f"stderr: ERROR: error removing device '{device}': No space left on device")
        self.used.discard(device)
        self.ran(["btrfs", "device", "remove", device])

    def create(self, md, level, parts, *, use_bitmap=True, members_cleared=False, md_uuid=None):
        for name, array in self.arrays.items():
            assert name not in self.used or not set(parts) & set(array["members"]), f"created {md} over {name}"
        assert md not in self.arrays, f"created {md} while an array holds the name"
        if any(set(parts) & held for held in self.parked.values()):
            raise TranscendSysError("mdadm: not suitable for this array; create aborted")
        self.arrays[md] = self.array(md_uuid, level, parts)
        self.ran(["mdadm", "--create", md, *parts])
        return md

    def stop(self, md):
        assert md not in self.used, f"stopped {md}, which Btrfs uses"
        if self.arrays.pop(md, None) is not None:
            self.ran(["mdadm", "--stop", md])

    def stop_leftovers(self, parts, beside=(), running=False):
        self.parked = {md: held for md, held in self.parked.items() if not set(parts) & held}

    def md_state(self, md):
        array = self.arrays.get(md)
        if array is None:
            return {"present": False, "real_dev": md, "degraded": -1, "raid_disks": 0, "level": ""}
        return {"present": True, "real_dev": md, "degraded": 0, "raid_disks": array["raid_disks"],
                "level": array["level"], "sync_action": array["sync"]}

    def role(self, md, part):
        return self.arrays.get(md, {"members": {}})["members"].get(part)

    def active(self, md, strict=False):
        if strict and md not in self.arrays:
            raise TranscendSysError(f"mdadm --detail failed for {md}")
        return {p for p, r in self.arrays.get(md, {"members": {}})["members"].items() if r not in ("faulty", "spare")}  # as in _active_md_members

    def devices(self, mountpoint, strict=False):
        return [(n, md) for n, md in enumerate(sorted(self.used), start=1)]

    def append(self, disk, num, start, span, *, part_name, partuuid):
        table = self.tables.setdefault(disk, {})
        self.lag.setdefault(disk, dict(table))
        free = next(n for n in range(1, 129) if part_path(disk, n) not in table)
        table[part_path(disk, free)] = partuuid.lower()
        self.ran(["sfdisk", "--append", disk, part_name])
        self.partx_update(disk)
        if part_path(disk, num) not in self.view(disk):
            raise TranscendSysError(f"appended partition node missing: {part_path(disk, num)}")
        return part_path(disk, num)

    def delete(self, disk, num):
        """While another partition of the disk is open, sfdisk cannot make the kernel reread the table: the kernel
        keeps the number, and udev then finds no GUID for it (measured in a virtual machine, 2026-12-03)."""
        node = part_path(disk, num)
        self.lag.setdefault(disk, dict(self.tables[disk]))
        del self.tables[disk][node]
        self.lag[disk][node] = ""
        self.ran(["sfdisk", "--delete", disk, str(num)])
        self.remove(disk, num)

    def remove(self, disk, num):
        """partx -d --nr N: the kernel drops the number, whatever the table says."""
        view = self.view(disk)
        view.pop(part_path(disk, num), None)
        self.settle_view(disk, view)
        self.ran(["partx", "-d", "--nr", str(num), disk])

    def partx_update(self, disk):
        """partx -u adds or updates the numbers the table has, and keeps a number the table lost (measured)."""
        view = dict(self.tables.get(disk, {}))
        view.update({node: "" for node in self.view(disk) if node not in view})
        self.settle_view(disk, view)

    def settle_view(self, disk, view):
        if view == self.tables.get(disk, {}):
            self.lag.pop(disk, None)
        else:
            self.lag[disk] = view

    def view(self, disk):
        """The partitions the kernel shows, and lsblk reports."""
        return dict(self.lag.get(disk, self.tables.get(disk, {})))

    def gpt(self, disk):
        """The on-disk table, as sfdisk --json reads it."""
        return dict(self.tables.get(disk, {}))

    def patches(self, stack):
        for module in (ops, ext):
            for name, fake in (("run_cmd", self.run), ("create_md_zone", self.create), ("stop_md_zone", self.stop),
                               ("read_md_state", self.md_state), ("md_member_role", self.role)):
                stack.enter_context(mock.patch.object(module, name, fake))
        stack.enter_context(mock.patch.object(ext, "stop_leftovers", self.stop_leftovers))
        stack.enter_context(mock.patch.object(ext, "wait_md_idle", self.wait))
        for name, fake in (("wait_md_idle", self.wait), ("evacuate_btrfs_device", self.evacuate),
                           ("_active_md_members", self.active), ("append_gpt_partition", self.append),
                           ("delete_gpt_partition", self.delete), ("gpt_partuuids", self.gpt),
                           ("remove_kernel_partition", self.remove), ("btrfs_devid", lambda mnt, dev: 2),
                           ("_drive_present", lambda path: path not in self.unplugged),
                           ("btrfs_device_count", lambda mnt: len(self.used)), ("release_stale_suspend", self.release),
                           ("block_size_bytes", lambda dev: self.size)):
            stack.enter_context(mock.patch.object(ops, name, fake))
        stack.enter_context(mock.patch.object(ext, "btrfs_device_list", self.devices))
        stack.enter_context(mock.patch.object(ext.rebind, "_partition_inventory", lambda: []))
        stack.enter_context(mock.patch.object(ext, "partlabel_path", lambda label, partuuid: None))
        stack.enter_context(mock.patch.object(ext, "array_uuid", lambda op, md: self.arrays[md]["uuid"]))
        stack.enter_context(mock.patch.object(replacing, "disk_partuuids", self.view))
        stack.enter_context(mock.patch.object(ops.removal, "_member_md", lambda part: None))


def zone():
    return {"zone_idx": 0, "md_path": MD, "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "raid_level": "raid1",
            "raid_devices": 2, "usable_bytes": 64 * MIB,
            "members": [{"drive_id": f"d{n}", "part_path": p, "part_num": 1} for n, p in enumerate(OLD)]}


class WideningTests(unittest.TestCase):
    """The widening of zone 0 (a two-way mirror) onto d2's slice, interrupted after every command it runs."""

    def widen(self, kernel, progress, saves, *, full=False, tmp="/nonexistent", part=NEW, drive="d2"):
        z = zone()
        journal = {"old_id": None, "new_id": drive, "previous_ids": [], "done": [], "steps": [{"kind": "widen", "zone_idx": 0, "part_num": 1, "widen": progress}]}
        state = {"zones": [z], "drives": [{"drive_id": did, "path": f"/dev/{did}", "partitions": []} for did in ("d0", "d1", drive)], replacing.ADD_KEY: journal}
        usage = {"used_bytes": 64 * MIB if full else 0, "device_size_bytes": 128 * MIB, "free_est_bytes": 0 if full else 512 * MIB}
        with ExitStack() as stack:
            kernel.patches(stack)
            stack.enter_context(mock.patch.object(ops, "btrfs_usage", return_value=usage))
            ops._widen_existing_zone(state=state, z=z, new_drive_id=drive, new_part_path=part, new_part_num=1, redundancy="sdr",
                                     mountpoint=MNT, state_dir=tmp, pool=POOL, progress=progress,
                                     save=lambda: saves.append(copy.deepcopy(progress)))
        return z

    def interrupted(self, nth, *, full=False, power_cycle=False, tmp="/nonexistent"):
        """Run the widening, kill it after its nth command, and run it again from the last saved progress."""
        kernel, saves = Kernel(), []
        kernel.kill_after(nth)
        try:
            self.widen(kernel, {}, saves, full=full, tmp=tmp)
            return kernel, None, saves
        except Killed:
            pass
        kernel.kill = None
        if power_cycle:
            kernel.power_cycle()
        progress = copy.deepcopy(saves[-1]) if saves else {}
        killed_at = len(kernel.commands)
        z = self.widen(kernel, progress, saves, full=full, tmp=tmp)
        return kernel, (z, killed_at), saves

    def assert_widened(self, kernel, z, level="raid5"):
        self.assertIn(MD, kernel.used)
        self.assertEqual(set(kernel.active(MD)), {*OLD, NEW})
        self.assertEqual(kernel.arrays[MD]["level"], level)
        self.assertEqual([m["drive_id"] for m in z["members"]], ["d0", "d1", "d2"])
        self.assertEqual((z["raid_level"], z["raid_devices"]), ("raid5", 3))

    def test_an_uninterrupted_recreate_saves_each_phase_before_the_next_command(self):
        kernel, saves = Kernel(), []
        z = self.widen(kernel, {}, saves)
        self.assertEqual([s["phase"] for s in saves], ["decided", "evacuated", "created", "wiped"])
        self.assertEqual([c[:3] for c in kernel.commands], [
            ["btrfs", "device", "remove"], ["mdadm", "--stop", MD], ["mdadm", "--create", MD],
            ["wipefs", "-a", MD], ["btrfs", "device", "add"]])
        self.assertNotEqual(kernel.arrays[MD]["uuid"], OLD_UUID)
        self.assertEqual(kernel.arrays[MD]["uuid"], saves[0]["new_uuid"], "the UUID is chosen before the array")
        self.assert_widened(kernel, z)

    def test_a_recreate_killed_after_any_command_finishes_on_a_rerun_or_after_a_power_cycle(self):
        for power_cycle in (False, True):
            for nth in range(1, 6):
                with self.subTest(power_cycle=power_cycle, killed_after=nth):
                    kernel, rerun, _ = self.interrupted(nth, power_cycle=power_cycle)
                    self.assertIsNotNone(rerun, "the run was killed")
                    z, killed_at = rerun
                    self.assert_widened(kernel, z)
                    again = [c[:3] for c in kernel.commands[killed_at:]]
                    self.assertNotIn(["btrfs", "device", "remove"], again, "the evacuation ran twice")
                    if nth == 5:
                        self.assertEqual(again, [], "Btrfs already used the new array")

    def test_a_recreate_cut_while_it_cleared_the_old_slices_frees_those_that_udev_holds(self):
        """Once enough of the old slices are cleared, a boot cannot start the old array. udev keeps the others in an
        inactive array without its name (measured in a virtual machine, 2026-12-17: add failed until the next reboot)."""
        for held in ({OLD[0]}, {OLD[1]}, set(OLD)):
            with self.subTest(held=sorted(held)):
                kernel, saves = Kernel(), []
                kernel.kill_after(2)
                with self.assertRaises(Killed):
                    self.widen(kernel, {}, saves)
                kernel.kill = None
                kernel.power_cycle()
                kernel.parked = {"/dev/md77": held, "/dev/md78": {"/dev/loop9p9"}}
                z = self.widen(kernel, copy.deepcopy(saves[-1]), saves)
                self.assert_widened(kernel, z)
                self.assertEqual(kernel.parked, {"/dev/md78": {"/dev/loop9p9"}}, "an array of other slices is not touched")

    def test_a_rerun_keeps_the_planned_array_it_finds(self):
        kernel, rerun, _ = self.interrupted(3)
        again = [c[:2] for c in kernel.commands[rerun[1]:]]
        self.assertEqual(again, [["wipefs", "-a"], ["btrfs", "device"]], "the created array is wiped and added")

    def test_a_rerun_refuses_while_btrfs_still_uses_an_array_it_meant_to_have_evacuated(self):
        kernel, saves = Kernel(), []
        kernel.kill_after(1)
        with self.assertRaises(Killed):
            self.widen(kernel, {}, saves)
        kernel.kill = None
        kernel.used.add(MD)
        progress = dict(saves[-1], phase="evacuated")
        with self.assertRaisesRegex(TranscendSysError, "not the array this operation planned"):
            self.widen(kernel, progress, saves)
        self.assertNotIn(["wipefs", "-a", MD], kernel.commands)

    def test_a_grow_killed_after_any_command_finishes_without_adding_or_reshaping_twice(self):
        for power_cycle in (False, True):
            for nth in range(1, 5):
                with self.subTest(power_cycle=power_cycle, killed_after=nth), tempfile.TemporaryDirectory() as tmp:
                    kernel, rerun, saves = self.interrupted(nth, full=True, power_cycle=power_cycle, tmp=tmp)
                    self.assertEqual(saves[0]["path"], "grow")
                    z, _ = rerun
                    self.assert_widened(kernel, z)
                    adds = [c for c in kernel.commands if c[:2] == ["mdadm", "--add"]]
                    reshapes = [c for c in kernel.commands if any(a.startswith("--raid-devices=") for a in c)]
                    conversions = [c for c in kernel.commands if c == ["mdadm", "--grow", MD, "--level=5"]]
                    self.assertEqual((len(conversions), len(adds), len(reshapes)), (1, 1, 1))
                    continued = [c for c in kernel.commands if c[:3] == ["mdadm", "--grow", "--continue"]]
                    self.assertEqual(len(continued), 1 if (power_cycle and nth == 3) else 0)

    def test_a_level_that_did_not_reach_the_disks_is_changed_again(self):
        """The disks dropped out right before md was to note the new level on them. The command went on as far as it got, and after the restart the array is a mirror again."""
        for nth, phase in ((1, "converted"), (2, "converted"), (2, "added")):
            for spare in (False, True):
                with self.subTest(killed_after=nth, phase=phase, spare=spare), tempfile.TemporaryDirectory() as tmp:
                    kernel, saves = Kernel(), []
                    kernel.kill_after(nth)
                    with self.assertRaises(Killed):
                        self.widen(kernel, {}, saves, full=True, tmp=tmp)
                    kernel.kill = None
                    kernel.arrays[MD].update(level="raid1", members={part: "in_sync" for part in OLD} | ({NEW: "spare"} if spare else {}))
                    z = self.widen(kernel, dict(saves[-1], phase=phase), saves, full=True, tmp=tmp)
                    self.assert_widened(kernel, z)
                    self.assertEqual(kernel.arrays[MD]["raid_disks"], 3)

    def test_a_zone_that_has_lost_a_slice_is_not_reshaped(self):
        """A drive or the new disk dropped out after the command had looked. md can still list its slice as failed, or can have given the drive's place to the new slice by then."""
        cases = (*((f"d{n}", part, f"\\. If d{n} stays away, the new disk takes its place in this zone") for n, part in enumerate(OLD)), ("the new disk", NEW, ", with another disk if it has failed"))
        for (name, part, then), listed in itertools.product(cases, (False, True)):
            with self.subTest(name=name, listed=listed), tempfile.TemporaryDirectory() as tmp:
                kernel, saves = Kernel(), []

                def drops_out():
                    if len(kernel.commands) == 2:  # the level, and the new slice
                        kernel.arrays[MD]["members"][part] = "faulty"
                        if not listed:
                            del kernel.arrays[MD]["members"][part]
                    return False
                kernel.kill = drops_out
                for run in range(2 if part in OLD else 1):  # also when the command is run again
                    with self.assertRaisesRegex(TranscendSysError, f"^{name} has dropped out, so zone 0 was not widened\\. See the kernel log, and run the command again{then}$"):
                        self.widen(kernel, copy.deepcopy(saves[-1]) if saves else {}, saves, full=True, tmp=tmp)
                    self.assertEqual((saves[-1]["phase"], kernel.arrays[MD]["raid_disks"]), ("added", 2))
                if part in OLD:
                    kernel.arrays[MD]["members"][part] = "in_sync"
                self.assert_widened(kernel, self.widen(kernel, copy.deepcopy(saves[-1]), saves, full=True, tmp=tmp))
                self.assertEqual(kernel.arrays[MD]["raid_disks"], 3)

    def test_an_evacuation_that_runs_out_of_space_grows_the_array_in_place(self):
        kernel, saves = Kernel(), []
        kernel.enospc = "kept"
        with tempfile.TemporaryDirectory() as tmp:
            z = self.widen(kernel, {}, saves, tmp=tmp)
        self.assertEqual((saves[0]["path"], saves[1]["path"]), ("recreate", "grow"))
        self.assert_widened(kernel, z)
        self.assertNotIn(["mdadm", "--create", MD], [c[:3] for c in kernel.commands])

    def test_a_grown_array_below_the_btrfs_resize_floor_keeps_its_size_and_the_widening_finishes(self):
        for size, resizes in ((192 * MIB, 0), (256 * MIB, 1)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                kernel, saves = Kernel(), []
                kernel.size = size
                z = self.widen(kernel, {}, saves, full=True, tmp=tmp)
                self.assert_widened(kernel, z)
                done = [c for c in kernel.commands if c[:3] == ["btrfs", "filesystem", "resize"]]
                self.assertEqual(len(done), resizes)

    def test_a_space_failure_after_which_btrfs_no_longer_lists_the_array_stops_the_widening(self):
        kernel, saves = Kernel(), []
        kernel.enospc = "lost"
        with self.assertRaisesRegex(TranscendSysError, "no longer lists it"):
            self.widen(kernel, {}, saves)
        self.assertEqual([s["path"] for s in saves], ["recreate"])

    def test_a_backup_file_for_a_reshape_that_never_started_stops_the_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel, saves = Kernel(), []
            kernel.kill_after(2)
            with self.assertRaises(Killed):
                self.widen(kernel, {}, saves, full=True, tmp=tmp)
            kernel.kill = None
            bak = os.path.join(tmp, f"{POOL}-grow-z0.bak")
            with open(bak, "w", encoding="utf-8") as fh:
                fh.write("critical section")
            progress = copy.deepcopy(saves[-1])
            with self.assertRaisesRegex(TranscendSysError, "never started that reshape"):
                self.widen(kernel, progress, saves, full=True, tmp=tmp)
            self.assertTrue(os.path.exists(bak))


class TailPartitionTests(unittest.TestCase):
    """The tail partition a zone opening needs on another drive, created from a saved plan."""

    def setUp(self):
        self.kernel = Kernel()
        self.drive = {"drive_id": "d0", "path": "/dev/loop1", "partitions": [
            {"part_num": 1, "part_path": "/dev/loop1p1", "partuuid": "g1", "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "zone_idx": 0},
            {"part_num": 2, "part_path": "/dev/loop1p2", "partuuid": "g2", "start_byte": 68 * MIB, "span_bytes": 32 * MIB, "zone_idx": None}]}
        self.kernel.tables["/dev/loop1"] = {"/dev/loop1p1": "g1", "/dev/loop1p2": "g2"}

    def ensure(self, drive, plan, adopt):
        with ExitStack() as stack:
            self.kernel.patches(stack)
            return ops._ensure_tail_partition(drive, 68 * MIB, 64 * MIB, POOL, plan=plan, adopt=adopt)

    def test_the_plan_names_the_number_the_guid_and_the_partition_to_delete(self):
        plan = ext.plan_tail(self.drive, 68 * MIB, 64 * MIB)
        self.assertEqual((plan["part_num"], plan["delete"]), (2, [[2, "g2"]]))
        self.assertEqual(self.kernel.tables["/dev/loop1"]["/dev/loop1p2"], "g2", "planning changes nothing")

    def test_a_rerun_after_a_kill_at_any_point_leaves_one_partition_with_the_planned_guid(self):
        # The run is sfdisk --delete, partx -d, sfdisk --append; it is cut after each of them.
        for nth in (1, 2, 3):
            with self.subTest(killed_after=nth):
                self.setUp()
                plan = ext.plan_tail(self.drive, 68 * MIB, 64 * MIB)
                saved = copy.deepcopy(self.drive)
                self.kernel.kill_after(nth)
                with self.assertRaises(Killed):
                    self.ensure(copy.deepcopy(saved), plan, adopt=False)
                self.kernel.kill = None
                path, num = self.ensure(saved, plan, adopt=True)
                self.assertEqual((path, num), ("/dev/loop1p2", 2))
                self.assertEqual(self.kernel.tables["/dev/loop1"], {"/dev/loop1p1": "g1", "/dev/loop1p2": plan["partuuid"]})
                self.assertEqual(self.kernel.view("/dev/loop1"), self.kernel.tables["/dev/loop1"], "the kernel shows the table")
                self.assertEqual([p["partuuid"] for p in saved["partitions"]], ["g1", plan["partuuid"]])
                deletes = [c for c in self.kernel.commands if c[:2] == ["sfdisk", "--delete"]]
                self.assertEqual(len(deletes), 1, "the deletion ran once")

    def test_a_number_deleted_and_not_appended_again_leaves_the_kernel_after_any_cut(self):
        """Two unattached partitions lie under the tail. The second number is deleted and not appended again, so
        after a run stopped right after its sfdisk only the rerun can take it out of the kernel (partx -u keeps it)."""
        for nth in range(1, 7):
            with self.subTest(killed_after=nth):
                self.kernel = Kernel()
                drive = copy.deepcopy(self.drive)
                drive["partitions"][1]["span_bytes"] = 32 * MIB
                drive["partitions"].append({"part_num": 3, "part_path": "/dev/loop1p3", "partuuid": "g3",
                                            "start_byte": 100 * MIB, "span_bytes": 32 * MIB, "zone_idx": None})
                self.kernel.tables["/dev/loop1"] = {"/dev/loop1p1": "g1", "/dev/loop1p2": "g2", "/dev/loop1p3": "g3"}
                plan = ext.plan_tail(drive, 68 * MIB, 64 * MIB)
                self.assertEqual((plan["part_num"], plan["delete"]), (2, [[2, "g2"], [3, "g3"]]))
                self.kernel.kill_after(nth)
                try:
                    self.ensure(copy.deepcopy(drive), plan, adopt=False)
                except Killed:
                    self.kernel.kill = None
                    self.ensure(drive, plan, adopt=True)
                self.assertEqual(self.kernel.tables["/dev/loop1"], {"/dev/loop1p1": "g1", "/dev/loop1p2": plan["partuuid"]})
                self.assertEqual(self.kernel.view("/dev/loop1"), self.kernel.tables["/dev/loop1"], "the kernel shows the table")

    def test_a_rerun_before_any_deletion_deletes_and_appends_without_refusing(self):
        """Power was lost after the plan was saved and before the first sfdisk: the rerun finds the partition planned for
        deletion still on disk, deletes it, and appends the planned one in its place."""
        plan = ext.plan_tail(self.drive, 68 * MIB, 64 * MIB)
        path, num = self.ensure(self.drive, plan, adopt=True)
        self.assertEqual((path, num), ("/dev/loop1p2", 2))
        self.assertEqual(self.kernel.tables["/dev/loop1"], {"/dev/loop1p1": "g1", "/dev/loop1p2": plan["partuuid"]})
        self.assertEqual(self.kernel.view("/dev/loop1"), self.kernel.tables["/dev/loop1"], "the kernel shows the table")

    def test_a_partition_that_is_neither_planned_nor_to_be_deleted_stops_the_rerun(self):
        plan = ext.plan_tail(self.drive, 68 * MIB, 64 * MIB)
        self.kernel.tables["/dev/loop1"]["/dev/loop1p2"] = "someone-else"
        with self.assertRaisesRegex(TranscendSysError, "not the one planned for deletion"):
            self.ensure(self.drive, plan, adopt=True)
        self.assertEqual([c for c in self.kernel.commands if c[0] == "sfdisk"], [])


class OpeningTests(unittest.TestCase):
    """Zone 5 opens from tails on d0 and d1 and the new disk's slice. The step lives in the saved state, as the
    journal does."""

    MD5 = f"/dev/md/{POOL}_z5"

    def state(self):
        drives = [{"drive_id": f"d{n}", "path": f"/dev/loop{n + 1}", "status": "online", "partitions": []} for n in range(2)]
        for n in (2, 3):
            drives.append({"drive_id": f"d{n}", "path": f"/dev/loop{n + 1}", "partitions": [
                {"part_num": 2, "part_path": f"/dev/loop{n + 1}p2", "start_byte": 132 * MIB, "span_bytes": 64 * MIB,
                 "zone_idx": None}]})
        step = {"kind": "unlock", "zone_idx": 5, "part_num": 2, "start_byte": 132 * MIB, "span_bytes": 64 * MIB,
                "member_ids": ["d0", "d1", "d2"]}
        return {"pool": POOL, "mountpoint": MNT, "redundancy": "sdr", "zones": [], "drives": drives, "step": step,
                "unprotected_tails": [{"drive_id": "d0", "start_byte": 132 * MIB, "span_bytes": 64 * MIB}]}

    def open(self, kernel, state, saves, new_id="d2"):
        journal = {"new_id": new_id, "previous_ids": [] if new_id == "d2" else ["d2"]}
        helpers = {"save_state": lambda *_: saves.append(copy.deepcopy(state)),
                   "ensure_tail_partition": ops._ensure_tail_partition, "active_md_members": kernel.active, "drive_present": lambda path: True}
        with ExitStack() as stack:
            kernel.patches(stack)
            ext._unlock_step(state=state, step=state["step"], journal=journal, new_part=f"/dev/loop{int(new_id[1:]) + 1}p2",
                             state_dir="/tmp", pool=POOL, helpers=helpers)

    def killed(self, nth, power_cycle=False):
        """Open the zone, kill the run after its nth command, and return the kernel and the last saved state."""
        kernel, state, saves = Kernel(zone0=False), self.state(), []
        kernel.kill_after(nth)
        with self.assertRaises(Killed):
            self.open(kernel, state, saves)
        kernel.kill = None
        if power_cycle:
            kernel.power_cycle()
        return kernel, copy.deepcopy(saves[-1])

    def test_the_plan_is_saved_before_any_table_changes(self):
        kernel, state, saves = Kernel(zone0=False), self.state(), []
        kernel.kill_after(1)
        with self.assertRaises(Killed):
            self.open(kernel, state, saves)
        first = saves[0]["step"]["open"]
        self.assertEqual((first["phase"], sorted(first["tails"])), ("planned", ["d0", "d1"]))
        self.assertEqual(len(saves), 1)
        self.assertEqual(kernel.commands, [["sfdisk", "--append", "/dev/loop1", f"{POOL}_d0_p1"]])

    def test_an_opening_killed_after_any_command_finishes_with_each_tail_made_once(self):
        for power_cycle in (False, True):
            for nth in range(1, 6):
                with self.subTest(power_cycle=power_cycle, killed_after=nth):
                    kernel, state = self.killed(nth, power_cycle)
                    killed_at = len(kernel.commands)
                    self.open(kernel, state, [])
                    plan = state["step"]["open"]
                    for disk, did in (("/dev/loop1", "d0"), ("/dev/loop2", "d1")):
                        self.assertEqual(list(kernel.tables[disk].values()), [plan["tails"][did]["partuuid"]])
                    self.assertEqual(kernel.arrays[self.MD5]["uuid"], plan["md_uuid"])
                    self.assertIn(self.MD5, kernel.used)
                    [z] = state["zones"]
                    self.assertEqual([m["part_path"] for m in z["members"]], ["/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p2"])
                    self.assertEqual(state["unprotected_tails"], [])
                    if nth == 5:
                        self.assertEqual(kernel.commands[killed_at:], [], "Btrfs already used the array")

    def test_a_later_disk_rebuilds_an_array_btrfs_does_not_use_and_leaves_one_it_does(self):
        for nth, takeover in ((3, False), (4, False), (5, True)):
            with self.subTest(killed_after=nth):
                kernel, state = self.killed(nth)
                state["step"]["member_ids"] = ["d0", "d1", "d3"]
                self.open(kernel, state, [], new_id="d3")
                [z] = state["zones"]
                self.assertEqual(z["members"][-1]["drive_id"], "d2" if takeover else "d3")
                self.assertEqual(kernel.arrays[self.MD5]["uuid"], state["step"]["open"]["md_uuid"])
                self.assertEqual(kernel.active(self.MD5), {m["part_path"] for m in z["members"]})
                self.assertIn(self.MD5, kernel.used)


class WideningHandoverTests(unittest.TestCase):
    """A later disk, d3, takes over a widening of zone 0 that an earlier disk of the same operation, d2, began."""

    def state(self):
        drives = [{"drive_id": f"d{n}", "path": path.removesuffix("p1"), "partitions": [{"part_num": 1, "part_path": path}]}
                  for n, path in enumerate([*OLD, EARLIER, NEW])]
        return {"pool": POOL, "mountpoint": MNT, "redundancy": "sdr", "zones": [zone()], "drives": drives,
                "step": {"kind": "widen", "zone_idx": 0, "part_num": 1}}

    def widen(self, kernel, state, saves, new_id, full, tmp):
        journal = {"new_id": new_id, "previous_ids": [] if new_id == "d2" else ["d2"]}
        usage = {"used_bytes": 64 * MIB if full else 0, "device_size_bytes": 128 * MIB,
                 "free_est_bytes": 0 if full else 512 * MIB}
        helpers = {"save_state": lambda *_: saves.append(copy.deepcopy(state)),
                   "widen_existing_zone": ops._widen_existing_zone}
        with ExitStack() as stack:
            kernel.patches(stack)
            stack.enter_context(mock.patch.object(ops, "btrfs_usage", return_value=usage))
            ext._widen_step(state=state, z=state["zones"][0], step=state["step"], journal=journal,
                            new_part=EARLIER if new_id == "d2" else NEW, state_dir=tmp, pool=POOL, helpers=helpers)

    def test_the_earlier_slice_leaves_unless_it_holds_pool_data(self):
        for grow, nth, takeover, saved in ((True, 2, False, None), (True, 2, False, "added"), (True, 3, True, None),
                                           (False, 3, False, None), (False, 5, True, None)):
            with self.subTest(grow=grow, killed_after=nth, saved=saved), tempfile.TemporaryDirectory() as tmp:
                kernel, state, saves = Kernel(), self.state(), []
                kernel.kill_after(nth)
                with self.assertRaises(Killed):
                    self.widen(kernel, state, saves, "d2", grow, tmp)
                kernel.kill = None
                state = copy.deepcopy(saves[-1])
                if saved:
                    state["step"]["widen"]["phase"] = saved
                self.widen(kernel, state, [], "d3", grow, tmp)
                ids = [m["drive_id"] for m in state["zones"][0]["members"]]
                self.assertEqual(ids, ["d0", "d1", "d2" if takeover else "d3"])
                self.assertIn(MD, kernel.used)
                self.assertEqual(kernel.active(MD), {*OLD, EARLIER} if takeover else {*OLD, NEW})


class AddJournalTests(unittest.TestCase):
    """cmd_add under its journal, on the pool of test_replace_journal: a killed add finishes on the same disk, or
    moves to another blank disk under a new drive ID."""

    def add(self, world, device, kill_zone=None):
        calls = []

        def widen(*, state, z, new_drive_id, new_part_path, new_part_num, progress, save, **_):
            progress.update(path="grow", phase="decided", new_id=new_drive_id, width=z["raid_devices"] + 1)
            save()
            world.arrays[z["md_path"]][new_part_path] = "spare"
            calls.append((z["zone_idx"], new_drive_id))
            if kill_zone == z["zone_idx"]:
                raise rj.Killed(z["zone_idx"])
            world.arrays[z["md_path"]][new_part_path] = "in_sync"
            progress["phase"] = "grown"
            z["members"].append({"drive_id": new_drive_id, "part_path": new_part_path, "part_num": new_part_num})
            z["raid_devices"] += 1
            return True
        with ExitStack() as stack:
            for name, value in (("pool_lock", ExitStack()), ("_is_mounted", True), ("verify_add_zones_healthy", None),
                                ("_plan_tail_unlocks", ([], [])), ("cmd_status", {"pool": rj.POOL})):
                stack.enter_context(mock.patch.object(ops, name, return_value=value))
            for name, fake in (("_load_operational_state", lambda *_a, **_k: world.load(None, None)),
                               ("save_state", world.save), ("validate_target_device", world.validate),
                               ("write_gpt_partitions", world.write_table), ("_widen_existing_zone", widen),
                               ("_active_md_members", world.active), ("read_md_state", world.md_state),
                               ("_drive_present", lambda path: path in world.attached)):
                stack.enter_context(mock.patch.object(ops, name, side_effect=fake))
            for name, fake in (("run_cmd", world.run), ("md_member_role", world.role), ("wait_md_idle", world.settle),
                               ("validate_target_device", world.validate), ("write_gpt_partitions", world.write_table),
                               ("validate_enrolled_target", lambda dev, loop_only: (dev, 384 * MIB, os.path.basename(dev)))):
                stack.enter_context(mock.patch.object(ext, name, fake))
            stack.enter_context(mock.patch.object(replacing, "disk_partuuids", lambda real: dict(world.tables.get(real, {}))))
            stack.enter_context(mock.patch.object(rebind, "_partition_inventory", side_effect=world.inventory))
            ops.cmd_add(pool=rj.POOL, device=device, state_dir="/tmp", loop_only=True, force_wipe=False)
        return calls

    def holders(self, world, drive_id):
        return [sum(m["drive_id"] == drive_id for m in z["members"]) for z in world.saved["zones"]]

    def test_a_killed_add_finishes_on_the_same_disk_from_the_zone_it_stopped_in(self):
        world = rj.World(rj.whole_state())
        with self.assertRaises(rj.Killed):
            self.add(world, "/dev/loop5", kill_zone=1)
        self.assertEqual(world.saved[replacing.ADD_KEY]["done"], [0])
        calls = self.add(world, "/dev/loop5")
        self.assertEqual(calls, [(1, "d4"), (2, "d4")])
        self.assertNotIn(replacing.ADD_KEY, world.saved)
        self.assertEqual(self.holders(world, "d4"), [1, 1, 1])
        self.assertEqual([d["drive_id"] for d in world.saved["drives"]].count("d4"), 1)

    def test_another_blank_disk_takes_over_and_the_first_disks_spare_leaves_the_array(self):
        world = rj.World(rj.whole_state())
        with self.assertRaises(rj.Killed):
            self.add(world, "/dev/loop5", kill_zone=0)
        first = next(p for p in world.arrays[world.saved["zones"][0]["md_path"]] if p.startswith("/dev/loop5"))
        calls = self.add(world, "/dev/loop6")
        self.assertEqual(calls, [(0, "d5"), (1, "d5"), (2, "d5")])
        self.assertNotIn(first, world.arrays[world.saved["zones"][0]["md_path"]])
        self.assertEqual((self.holders(world, "d5"), self.holders(world, "d4")), ([1, 1, 1], [0, 0, 0]))
        self.assertEqual(next(d for d in world.saved["drives"] if d["drive_id"] == "d4")["status"], "replaced")
        self.assertNotIn(replacing.ADD_KEY, world.saved)


    def test_a_disk_of_the_pool_cannot_take_a_pending_add_over(self):
        world = rj.World(rj.whole_state())
        with self.assertRaises(rj.Killed):
            self.add(world, "/dev/loop5", kill_zone=0)
        with self.assertRaisesRegex(TranscendSysError, "already in pool"):
            self.add(world, "/dev/loop4")
        self.assertNotIn("/dev/loop4", world.tables)


class JournalKindTests(unittest.TestCase):
    """The replace journal and the add journal: one at a time, each named in status, the gate and monitor."""

    def add_state(self):
        state = rj.pool_state()
        replacing.begin(state, old_id=None, new_id="d4", target={"path": "/dev/loop5"}, slices=[(1, 1)],
                        partuuids=["A-1"], steps=[{"kind": "widen", "zone_idx": 0, "part_num": 1}], new_tails=[],
                        which="add")
        return state

    def test_status_and_the_refusal_name_the_pending_add(self):
        state = self.add_state()
        report = replacing.report(state)
        self.assertEqual((report["pending_replace"], report["pending_add"]["new_id"]), (None, "d4"))
        self.assertIn(f"add --pool {rj.POOL} --device /dev/loop5", report["add_status"])
        self.assertIn("--device another blank disk", replacing.refusal(state))

    def test_only_one_journal_may_be_pending(self):
        state = self.add_state()
        state[replacing.KEY] = {"kind": "replace", "new_id": "d9"}
        with self.assertRaisesRegex(TranscendSysError, "both a replace and an add"):
            replacing.pending(state)

    def test_the_gate_lets_only_add_and_status_past_a_pending_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops.save_state(tmp, rj.POOL, self.add_state())
            with mock.patch.object(ops, "refresh_device_paths"), mock.patch.object(ops, "_is_mounted", return_value=False):
                for flags in ({}, {"allow_replace": True}):
                    with self.subTest(**flags), self.assertRaisesRegex(TranscendSysError, "--device /dev/loop5"):
                        ops._load_operational_state(tmp, rj.POOL, True, **flags)
                state = ops._load_operational_state(tmp, rj.POOL, True, allow_add=True)
        self.assertEqual(state[replacing.ADD_KEY]["new_id"], "d4")

    def test_monitor_only_alerts_while_an_add_is_pending(self):
        report = {"pending_add": {"new_id": "d4"}, "degraded_zones": 3, "missing_zones": 0, "mounted": True}
        with mock.patch.object(ops, "cmd_status", return_value=dict(report)), \
             mock.patch.object(ops, "cmd_reprotect", side_effect=AssertionError("reprotect must not run")):
            self.assertEqual(ops.cmd_monitor(pool=rj.POOL, state_dir="/tmp", loop_only=True)["action"], "alert_only")

    def test_only_a_zone_whose_array_a_begun_widening_took_apart_is_passed_over(self):
        world = rj.World()
        gone = world.saved["zones"][2]["md_path"]
        step = {"kind": "widen", "zone_idx": 2, "part_num": 3, "widen": {"phase": "evacuated", "path": "recreate"}}
        world.saved[replacing.KEY] = {"kind": "replace", "old_id": "d1", "new_id": "d4", "previous_ids": [], "done": [],
                                      "steps": [step]}

        def active(md, strict=False):
            if md == gone:
                raise TranscendSysError("mdadm --detail failed")
            return world.active(md)
        helpers = dict(world.helpers(), active_md_members=active, read_md_state=lambda md: {"present": md != gone})
        journal = world.saved[replacing.KEY]
        d1 = next(d for d in world.saved["drives"] if d["drive_id"] == "d1")
        with mock.patch.object(ext, "read_md_state", side_effect=lambda md: {"present": md != gone}):
            self.assertEqual(ext._occupants_online(world.saved, journal, helpers), {"d1": True})
            self.assertTrue(ext._reconcile_recycled_target(world.saved, d1, "/dev/loop9", "s9", rj.POOL, active))
            step["widen"] = {}
            with self.assertRaisesRegex(TranscendSysError, "mdadm --detail failed"):
                ext._occupants_online(world.saved, journal, helpers)
            with self.assertRaisesRegex(TranscendSysError, "mdadm --detail failed"):
                ext._reconcile_recycled_target(world.saved, d1, "/dev/loop9", "s9", rj.POOL, active)

    def test_a_zone_that_has_an_earlier_disk_is_saved_before_the_next_one_takes_its_place(self):
        """The widening or opening ends with the slice of the disk that the command began with, as Btrfs uses the array already."""
        def member(did):
            return {"drive_id": did, "part_path": f"/dev/loop{int(did[1:]) + 1}p1", "part_num": 1}
        for kind in ("widen", "unlock"):
            for holder in ("d4", "d5"):
                zone = {"zone_idx": 7, "md_path": f"/dev/md/{POOL}_z7", "members": [member("d0")]}
                state = {"pool": POOL, "zones": [zone] if kind == "widen" else [], "drives": [{"drive_id": did, "partitions": [
                    {"part_num": 1, "part_path": member(did)["part_path"], "zone_idx": None}]} for did in ("d4", "d5")]}
                journal = {"old_id": None, "new_id": "d5", "previous_ids": ["d4"], "done": [], "steps": [{"kind": kind, "zone_idx": 7, "part_num": 1}]}
                saves, taken = [], []
                def work(z=None, **_):
                    if z is None:
                        state["zones"].append(zone)
                    zone["members"].append(member(holder))
                    return True
                def take_over(*, z, giver, **_):
                    [saved] = saves[-1]["zones"]
                    taken.append((giver, [m["drive_id"] for m in saved["members"]], [d["partitions"][0]["zone_idx"] for d in saves[-1]["drives"]]))
                    z["members"][-1] = member("d5")
                with self.subTest(kind=kind, holder=holder), mock.patch.object(ext, "_occupants_online", return_value={}), mock.patch.object(ext, "_take_over", take_over), \
                        mock.patch.object(ext, "_widen_step", work), mock.patch.object(ext, "_unlock_step", work), \
                        mock.patch.object(ext.recovery_names, "begin_replace"), mock.patch.object(ext, "_lost_member", return_value=None), \
                        mock.patch.object(ext, "require_names"), mock.patch.object(ext, "run_cmd"), mock.patch.object(ext, "md_member_role", return_value="in_sync"):
                    ext._apply_replace_zones(pool=POOL, state=state, journal=journal, parts=["/dev/loop6p1"], drive_rec=state["drives"][1], state_dir="/tmp",
                                             helpers={"save_state": lambda *_: saves.append(copy.deepcopy(state)), "active_md_members": None})
                    self.assertEqual(taken, [("d4", ["d0", "d4"], [7, None])] if holder == "d4" else [])
                    self.assertEqual(([m["drive_id"] for m in saves[-1]["zones"][0]["members"]], saves[-1]["drives"][1]["partitions"][0]["zone_idx"]), (["d0", "d5"], 7))

    def test_an_earlier_disk_is_in_service_in_a_zone_that_was_just_opened(self):
        """Btrfs can use the array of an opened zone before the pool's file has the zone. Otherwise the next disk would be added beside the first one's slice."""
        world = rj.World()
        world.saved["drives"].append({"drive_id": "d4", "path": "/dev/loop5", "partitions": [{"part_num": 4, "part_path": "/dev/loop5p4"}]})
        def online(**progress):
            journal = {"old_id": None, "new_id": "d5", "previous_ids": ["d4"], "done": [], "steps": [{"kind": "unlock", "zone_idx": 7, "part_num": 4, **progress}]}
            def active(md, strict=False):
                return {"/dev/loop5p4"} if md.endswith("_z7") else world.active(md)
            helpers = dict(world.helpers(), active_md_members=active, read_md_state=lambda md: {"present": True}, drive_present=lambda _path: True)
            return ext._occupants_online(world.saved, journal, helpers)
        self.assertEqual([online(open={"phase": "wiped"}), online(open={"phase": "created"}), online()], [{"d4": True}, {"d4": False}, {"d4": False}])

    def test_an_array_that_is_to_grow_gets_a_lost_spare_back(self):
        """The new disk was away for a moment after its slice was added. mdadm needs the spare to begin the reshape. Once that has begun, md is not disturbed."""
        for role, width, uncertain, added in ((None, 3, True, True), ("faulty", 3, True, True), ("spare", 3, True, False), (None, 4, True, False), ("spare", 3, False, False)):
            seen, roles = [], {"/dev/n1": role}

            def run(argv, check=True, **_):
                seen.append(argv[1:3] if argv[1] == "--add" else argv[1])
                if "--remove" in argv or "--add" in argv:
                    roles["/dev/n1"] = "spare" if "--add" in argv else None
            progress = {"phase": "added", "level": "raid5", "width": 4, "transition": None}
            with self.subTest(role=role, width=width, uncertain=uncertain), mock.patch.multiple(
                    ops, run_cmd=run, md_member_role=lambda md, part: roles[part], read_md_state=lambda md: {"raid_disks": width}, _grow_reshape=lambda *_: seen.append("reshape"),
                    btrfs_devid=lambda *_: 1, block_size_bytes=lambda _md: 0, require_names=mock.DEFAULT, _active_md_members=lambda md, strict: set()):
                ops._widen_grow({}, {"md_path": "/dev/md9", "raid_level": "raid5", "members": []}, {}, "/dev/n1", "/mnt", "/tmp/bak", progress, lambda: None, uncertain)
                self.assertEqual(seen[-3:], ["--zero-superblock", ["--add", "/dev/md9"], "reshape"] if added else ["reshape"])

    def test_the_level_is_looked_at_again_only_until_the_array_has_grown(self):
        """A command that goes on without a break knows what md has. And an array of three cannot change to another level any more."""
        for phase, level, uncertain, changed in (("converted", "raid1", True, True), ("added", "raid1", True, True), ("converted", "raid5", True, False), ("added", "raid5", True, False),
                                                 ("added", "raid1", False, False), ("grown", "raid1", True, False)):
            seen, live = [], {"raid_disks": 2, "level": level}

            def run(argv, check=True, **_):
                seen.append(argv[-1] if argv[1] == "--grow" else argv[1])
                live["level"] = "raid5" if "--level=5" in argv else live["level"]
            progress = {"phase": phase, "level": "raid5", "width": 3, "transition": None}
            with self.subTest(phase=phase, level=level, uncertain=uncertain), mock.patch.multiple(
                    ops, run_cmd=run, md_member_role=lambda md, part: "spare", read_md_state=lambda md: dict(live), wait_md_idle=mock.DEFAULT, btrfs_devid=lambda *_: 1,
                    _grow_reshape=lambda *_: seen.append(f"{live['level']} reshaped"), block_size_bytes=lambda _md: 0, require_names=mock.DEFAULT, _active_md_members=lambda md, strict: set()):
                ops._widen_grow({}, {"md_path": "/dev/md9", "raid_level": "raid1", "members": []}, {}, "/dev/n1", "/mnt", "/tmp/bak", progress, lambda: None, uncertain)
            conversions = [what for what in seen if what == "--level=5"]
            self.assertEqual((conversions, seen[-1:]), (["--level=5"] * changed, [] if phase == "grown" else ["raid5 reshaped" if changed else f"{level} reshaped"]))

    def test_the_ids_an_add_holds_are_never_given_out(self):
        state = {"pool": rj.POOL, "drives": [{"drive_id": "d0"}], "next_drive_num": 1,
                 "pending_add": {"new_id": "d1", "previous_ids": ["d2"]}}
        self.assertEqual(drive_ids.allocate(state, []), "d3")


class SysfsTests(unittest.TestCase):
    """The md state that a rerun and status read while a reshape runs."""

    def read(self, raid_disks):
        files = {"degraded": "0\n", "raid_disks": raid_disks, "level": "raid5\n", "sync_action": "reshape\n"}
        real_open, real_exists, real_realpath = open, os.path.exists, os.path.realpath

        def fake_open(path, *args, **kwargs):
            if os.path.dirname(str(path)) == "/sys/block/md127/md" and os.path.basename(str(path)) in files:
                return io.StringIO(files[os.path.basename(str(path))])
            return real_open(path, *args, **kwargs)
        with mock.patch.object(system.os.path, "realpath", side_effect=lambda p: "/dev/md127" if p == MD else real_realpath(p)), \
             mock.patch.object(system.os.path, "exists", side_effect=lambda p: p == "/sys/block/md127/md" or real_exists(p)), \
             mock.patch("builtins.open", fake_open):
            return system.read_md_state(MD)

    def test_a_reshape_reports_the_new_device_count(self):
        self.assertEqual(self.read("5 (4)\n")["raid_disks"], 5)
        self.assertEqual(self.read("4\n")["raid_disks"], 4)
        self.assertEqual(self.read("")["raid_disks"], 0)


class ReshapeHelperTests(unittest.TestCase):
    """The release of a suspended window that outlived its reshape, and the detached run of mdadm --grow."""

    def sysfs(self, tmp, low, high, position, action):
        md = os.path.join(tmp, "md127", "md")
        os.makedirs(md, exist_ok=True)
        for name, value in (("suspend_lo", low), ("suspend_hi", high), ("reshape_position", position),
                            ("sync_action", action)):
            with open(os.path.join(md, name), "w", encoding="utf-8") as fh:
                fh.write(f"{value}\n")
        return md

    def window(self, md):
        vals = []
        for n in ("suspend_lo", "suspend_hi"):
            with open(os.path.join(md, n), encoding="utf-8") as fh:
                vals.append(int(fh.read()))
        return tuple(vals)

    def test_a_window_is_cleared_only_once_its_reshape_has_finished(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(system, "MD_SYSFS", system.Path(tmp)):
            md = self.sysfs(tmp, 0, 12288, "372736", "reshape")
            self.assertFalse(system.release_stale_suspend("/dev/md127"))
            self.assertEqual(self.window(md), (0, 12288))
            md = self.sysfs(tmp, 0, 12288, "none", "idle")
            self.assertTrue(system.release_stale_suspend("/dev/md127"))
            self.assertEqual(self.window(md), (0, 0))
            self.assertFalse(system.release_stale_suspend("/dev/md127"))
            self.assertFalse(system.release_stale_suspend("/dev/md126"))

    def test_an_opening_that_was_cut_frees_the_slices_that_udev_holds(self):
        parts = ["/dev/loop1p7", "/dev/loop2p7"]
        zone7 = {"zone_idx": 7, "md_path": f"/dev/md/{POOL}_z7", "raid_level": "raid1", "span_bytes": 64 * MIB,
                 "members": [{"part_path": p} for p in parts]}
        for uncertain, freed in ((True, True), (False, False)):
            with self.subTest(uncertain=uncertain), ExitStack() as stack:
                kernel = Kernel()
                kernel.parked = {"/dev/md77": {parts[0]}}
                kernel.patches(stack)
                stack.enter_context(mock.patch.object(ext, "registered", side_effect=lambda mnt, dev: dev in kernel.used))
                progress = {"phase": "partitioned", "md_uuid": OLD_UUID}
                build = lambda: ext._open_array({"mountpoint": MNT, "drives": []}, zone7, progress, lambda: None, uncertain, kernel.active)
                if freed:
                    self.assertEqual(build(), os.path.realpath(zone7["md_path"]))
                else:  # nothing can hold the slices of a zone that was never begun: that is an error, not a leftover
                    with self.assertRaisesRegex(TranscendSysError, "not suitable"):
                        build()

    def test_a_leftover_that_cannot_be_stopped_leaves_the_zones_array_as_it_is(self):
        zone = {"zone_idx": 7, "md_path": f"/dev/md/{POOL}_z7", "raid_level": "raid1", "span_bytes": 64 * MIB, "members": [{"part_path": "/dev/loop1p7"}]}
        for module, build in ((ops, lambda: ops._create_widened({"drives": []}, zone, zone, {"transition": None, "level": "raid1", "new_uuid": OLD_UUID}, True)),
                              (ext, lambda: ext._open_array({"mountpoint": MNT, "drives": []}, zone, {"phase": "partitioned", "md_uuid": OLD_UUID}, lambda: None, True, set))):
            with self.subTest(module=module.__name__), mock.patch.object(ext, "stop_leftovers", side_effect=TranscendSysError("holds partitions")), \
                    mock.patch.object(ext, "array_at", return_value=None), mock.patch.object(ext, "stop_md_zone") as stop, \
                    mock.patch.object(module, "require_names"), mock.patch.object(module, "create_md_zone") as create:
                with self.assertRaisesRegex(TranscendSysError, "holds partitions"):
                    build()
                stop.assert_not_called()
                create.assert_not_called()

    def test_an_inactive_array_is_found_by_its_members(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(system, "MD_SYSFS", system.Path(tmp)):
            for md, state, members in (("md125", "inactive", ["loop4p1", "loop1p1"]), ("md126", "clean", ["loop4p2"]),
                                       ("md124", "inactive", ["loop9p1"])):
                os.makedirs(os.path.join(tmp, md, "md"))
                os.makedirs(os.path.join(tmp, md, "slaves"))
                with open(os.path.join(tmp, md, "md", "array_state"), "w", encoding="utf-8") as fh:
                    fh.write(state + "\n")
                for member in members:
                    open(os.path.join(tmp, md, "slaves", member), "w", encoding="utf-8").close()
            self.assertEqual(system.inactive_arrays_holding(["/dev/loop4p1", "/dev/loop4p2"]), ["/dev/md125"])
            self.assertEqual(system.inactive_arrays_holding(["/dev/loop7p1"]), [])
            for running, stopped in ((False, []), (True, ["/dev/md126"])):  # one that runs is only stopped where that is asked for
                with self.subTest(running=running), mock.patch.object(system, "stop_md_zone") as stop, mock.patch.object(system.os.path, "exists", return_value=True):
                    system.stop_leftovers(["/dev/loop4p2"], running=running)
                    self.assertEqual([call.args[0] for call in stop.call_args_list], stopped)
            with mock.patch.object(system, "stop_md_zone") as stop, mock.patch.object(system.os.path, "exists", return_value=True) as exists:
                with self.assertRaisesRegex(TranscendSysError, "md125 holds partitions of this zone and also loop1p1;"):
                    system.stop_leftovers(["/dev/loop4p1", "/dev/loop4p2"])
                stop.assert_not_called()
                for parts, beside in ((["/dev/loop4p1", "/dev/loop1p1", "/dev/loop4p2"], []), (["/dev/loop4p1"], ["/dev/loop1p1", "/dev/loop2p1"])):
                    stop.reset_mock()
                    system.stop_leftovers(parts, beside)
                    stop.assert_called_once_with("/dev/md125")
                system.stop_leftovers(["/dev/loop7p1"], ["/dev/loop1p1"])
                stop.assert_called_once()  # an array with nothing of this zone stays
                exists.side_effect = lambda path: path != "/dev/loop1p1"
                stop.reset_mock()
                system.stop_leftovers(["/dev/loop4p1"])
                stop.assert_called_once_with("/dev/md125")

    def test_a_detached_command_runs_in_its_own_session_with_its_output_in_the_log(self):
        probe = "import os, sys; print('own session' if os.getsid(0) == os.getpid() else 'shared'); sys.exit(3)"
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "grow.log")
            proc = system.run_cmd([sys.executable, "-c", probe], log_path=log, check=False)
            self.assertEqual((proc.returncode, proc.stdout.strip()), (3, "own session"))
            with open(log, encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "own session")
            with self.assertRaisesRegex(TranscendSysError, "own session"):
                system.run_cmd([sys.executable, "-c", probe], log_path=log)


class BootTests(unittest.TestCase):
    """What assembly does with a zone that a pending widening or opening left half done."""

    def journal_state(self, phase, path="recreate", kind="widen"):
        state = {"pool": POOL, "btrfs_uuid": "11111111-2222-3333-4444-555555555555", "zones": [zone()],
                 "drives": [{"drive_id": "d2", "partitions": [{"part_num": 1, "part_path": NEW, "partuuid": "n1"}]}]}
        step = {"kind": kind, "zone_idx": 0 if kind == "widen" else 6, "part_num": 1}
        if kind == "widen":
            step["widen"] = {"phase": phase, "path": path, "new_id": "d2"}
        replacing.begin(state, old_id=None, new_id="d2", target={"path": "/dev/loop3"}, slices=[(1, 1)],
                        partuuids=["n1"], steps=[step], new_tails=[], which="add")
        return state, step

    def test_only_a_begun_step_whose_zone_lacks_its_drive_is_half_done(self):
        state, step = self.journal_state("created")
        self.assertEqual(ops._half_done_steps(state), {0: step})
        state["zones"][0]["members"].append({"drive_id": "d2", "part_path": NEW, "part_num": 1})
        self.assertEqual(ops._half_done_steps(state), {})
        state, step = self.journal_state("created")
        state[replacing.ADD_KEY]["done"].append(0)
        self.assertEqual(ops._half_done_steps(state), {})

    def test_assemble_takes_half_done_steps_through_their_own_boot_paths(self):
        state, step = self.journal_state("created")
        state.update(schema=ops.STATE_SCHEMA, mountpoint=MNT, redundancy="sdr", unprotected_tails=[])
        with ExitStack() as stack:
            for name, value in (("pool_lock", ExitStack()), ("load_state", state), ("refresh_device_paths", None),
                                ("_locate_rebuilt_alias", None), ("save_state", None), ("cmd_status", {}),
                                ("run_cmd", None), ("_zone_candidates", [[*OLD, NEW]])):
                stack.enter_context(mock.patch.object(ops, name, return_value=value))
            widen = stack.enter_context(mock.patch.object(ops, "_widen_boot_device", return_value=None))
            stack.enter_context(mock.patch.object(ops, "_opening_boot_devices", return_value=["/dev/md126"]))
            owned = stack.enter_context(mock.patch.object(ops, "assemble_owned_zone"))
            mount = stack.enter_context(mock.patch.object(ops, "_scan_and_mount_pool", return_value="fs"))
            stack.enter_context(mock.patch.object(ops.rebuild_alias, "restore", return_value=[]))
            stack.enter_context(mock.patch.object(ops.retired, "replay_retired"))
            ops.cmd_assemble(pool=POOL, mountpoint=MNT, state_dir="/tmp", loop_only=True)
        self.assertEqual(widen.call_args.args[2:4], ([*OLD, NEW], step["widen"]))
        owned.assert_not_called()
        self.assertEqual(mount.call_args.args[2], ["/dev/md126"])

    def boot(self, state, progress, blkid, tmp="/nonexistent"):
        with mock.patch.object(ops, "assemble_owned_zone", return_value="/dev/md127") as owned, \
             mock.patch.object(ops, "run_cmd", return_value=CompletedProcess([], blkid[0], blkid[1], "")):
            device = ops._widen_boot_device(state, state["zones"][0], [*OLD, NEW], progress, tmp, True)
        return device, owned

    def test_an_array_btrfs_cannot_use_yet_is_not_assembled(self):
        for phase in ("evacuated", "created"):
            state, step = self.journal_state(phase)
            device, owned = self.boot(state, step["widen"], (0, ""))
            self.assertIsNone(device)
            owned.assert_not_called()

    def test_the_recreated_array_mounts_only_when_it_carries_the_pool(self):
        state, step = self.journal_state("wiped")
        fs = f"TYPE=btrfs\nLABEL={POOL}\nUUID={state['btrfs_uuid']}\n"
        self.assertEqual(self.boot(state, step["widen"], (0, fs))[0], "/dev/md127")
        self.assertIsNone(self.boot(state, step["widen"], (2, ""))[0])
        with self.assertRaisesRegex(TranscendSysError, "foreign Btrfs"):
            self.boot(state, step["widen"], (0, fs.replace("1111", "9999")))

    def test_a_growing_array_is_assembled_with_its_reshape_backup(self):
        state, step = self.journal_state("added", path="grow")
        fs = f"TYPE=btrfs\nLABEL={POOL}\nUUID={state['btrfs_uuid']}\n"
        with tempfile.TemporaryDirectory() as tmp:
            bak = os.path.join(tmp, f"{POOL}-grow-z0.bak")
            open(bak, "w", encoding="utf-8").close()
            with mock.patch.object(system, "MD_SYSFS", system.Path(tmp)):  # never the arrays of the machine that runs the tests
                _, owned = self.boot(state, step["widen"], (0, fs), tmp=tmp)
        self.assertEqual(owned.call_args.kwargs["backup"], bak)

    def test_a_growing_array_that_udev_left_inactive_is_assembled_again_with_its_backup(self):
        state, step = self.journal_state("added", path="grow")
        fs = f"TYPE=btrfs\nLABEL={POOL}\nUUID={state['btrfs_uuid']}\n"
        with tempfile.TemporaryDirectory() as tmp:
            bak = os.path.join(tmp, f"{POOL}-grow-z0.bak")
            open(bak, "w", encoding="utf-8").close()
            for inactive, stops in ((["/dev/md125"], 1), ([], 0)):
                with self.subTest(inactive=inactive), \
                     mock.patch.object(ops, "inactive_arrays_holding", return_value=inactive) as found, \
                     mock.patch.object(ops, "stop_md_zone") as stop:
                    device, owned = self.boot(state, step["widen"], (0, fs), tmp=tmp)
                self.assertEqual((device, stop.call_count, owned.call_args.kwargs["backup"]), ("/dev/md127", stops, bak))
                self.assertEqual(found.call_args.args[0], [*OLD, NEW])
                if stops:
                    stop.assert_called_once_with("/dev/md125")

    def test_assembly_passes_the_backup_file_to_mdadm(self):
        z = zone()
        calls = []
        detached = []

        def run(argv, check=True, **kwargs):
            calls.append(argv)
            if argv[:2] == ["mdadm", "--assemble"]:
                detached.append(kwargs.get("log_path"))
            out = f"MD_NAME=h:{POOL}_z0\nMD_UUID=u\n"
            return CompletedProcess(argv, 0, out, "")
        live = iter([{"present": False, "real_dev": MD}, {"present": True, "real_dev": "/dev/md127"}])
        with mock.patch.object(assemble, "run_cmd", side_effect=run), \
             mock.patch.object(system, "MD_SYSFS", system.Path("/dev/null")), \
             mock.patch.object(assemble, "read_md_state", side_effect=lambda _p: next(live)):
            assemble.assemble_owned_zone(POOL, z, ["/dev/loop1p1"], lambda *_a, **_k: {"/dev/loop1p1"}, False,
                                         backup="/var/lib/transcendraid/p-grow-z0.bak")
        self.assertIn(["mdadm", "--assemble", "--run", "--uuid=u", "--backup-file=/var/lib/transcendraid/p-grow-z0.bak",
                       MD, "/dev/loop1p1"], calls)
        self.assertEqual(detached, ["/var/lib/transcendraid/p-grow-z0.log"], "a reshape's monitor must outlive the tool")


    def test_a_half_done_opening_mounts_its_array_once_it_carries_the_pool(self):
        state = {"pool": POOL, "btrfs_uuid": "11111111-2222-3333-4444-555555555555", "redundancy": "sdr", "zones": [],
                 "drives": [{"drive_id": "d0", "partitions": [{"part_num": 2, "part_path": "/dev/loop1p2"}]},
                            {"drive_id": "d2", "partitions": [{"part_num": 1, "part_path": NEW}]}]}
        step = {"kind": "unlock", "zone_idx": 6, "part_num": 1, "start_byte": 0, "span_bytes": 64 * MIB,
                "member_ids": ["d0", "d2"], "open": {"phase": "wiped", "new_id": "d2", "md_uuid": "u",
                                                     "tails": {"d0": {"part_num": 2, "partuuid": "t", "delete": []}}}}
        fs = f"TYPE=btrfs\nLABEL={POOL}\nUUID={state['btrfs_uuid']}\n"
        labels = {f"{POOL}_d0_p2": "/dev/sdx2"}
        for uuid, expect in (("u", ["/dev/md126"]), ("other", [])):
            with self.subTest(uuid=uuid), \
                 mock.patch.object(ops, "assemble_owned_zone", return_value="/dev/md126") as owned, \
                 mock.patch.object(ops, "partlabel_path", side_effect=lambda label, _own=None: labels.get(label)), \
                 mock.patch.object(ops.removal, "array_uuid", return_value=uuid), \
                 mock.patch.object(ops, "run_cmd", return_value=CompletedProcess([], 0, fs, "")):
                self.assertEqual(ops._opening_boot_devices(state, {6: step}, True), expect)
            self.assertEqual(owned.call_args.args[1]["md_path"], f"/dev/md/{POOL}_z6")
            self.assertEqual(owned.call_args.args[2], ["/dev/sdx2", NEW])
        step["open"]["phase"] = "created"
        with mock.patch.object(ops, "assemble_owned_zone") as owned:
            self.assertEqual(ops._opening_boot_devices(state, {6: step}, True), [])
        owned.assert_not_called()

if __name__ == "__main__":
    unittest.main()
