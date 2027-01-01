"""Exercise saved-state assembly with foreign filesystems, renamed members, and degraded md."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import mock_open, patch

import transcend_assemble as assembly
import transcend_ops as ops
import transcend_sys as storage
from transcend_sys import DoubtfulDisksError, TranscendSysError


class SavedMountIdentityTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.pool = "trtestmine"
        self.mountpoint = "/synthetic"
        self.owned = "/dev/md124"
        self.path = "/dev/md/trtestmine_z0"
        self.partition = "/dev/loop11p1"
        self.md_uuid = "01234567:89abcdef:01234567:89abcdef"
        self.target = "02b433d3-aa18-4764-9aca-fadc3f9cb409"
        self.foreign = "7fd34eb7-369e-4c4d-bcb1-b764c1520ebd"
        self.mounted = None
        self.fail_once = False
        self.wrong_post_mount = False
        self.commands = []
        self.state = {"pool": self.pool, "drives": [], "mountpoint": "/old", "zones": [
            {"zone_idx": 0, "md_path": self.path, "members": [
                {"drive_id": "d0", "part_num": 1, "part_path": self.partition},
                {"drive_id": "d1", "part_num": 1, "part_path": "/dev/loop12p1"}]}]}
        self.live = {"present": True, "real_dev": self.owned}
        self.mock(storage, "MD_SYSFS", new=Path("/dev/null"))  # never the arrays of the machine that runs the tests
        self.mock(ops, "pool_lock", return_value=nullcontext())
        self.mock(ops, "load_state", side_effect=lambda *_: deepcopy(self.state))
        self.mock(ops, "refresh_device_paths")
        self.mock(ops, "partlabel_path", side_effect=lambda name, _own=None: self.partition if name.endswith("_d0_p1") else None)
        self.mock(ops.os.path, "exists", side_effect=lambda path: str(path) == self.partition)
        self.mock(ops.os.path, "realpath", side_effect=lambda path: str(path))
        self.mock(ops, "cmd_status", return_value={"mounted": True})
        self.mock(ops, "_note_use")
        self.save = self.mock(ops, "save_state")
        self.active = self.mock(ops, "_active_md_members", return_value={self.partition})
        self.mock(ops, "run_cmd", side_effect=self.command)
        self.mock(assembly, "run_cmd", side_effect=self.command)
        self.mock(assembly, "read_md_state", side_effect=lambda path: self.live.copy())
        self.mock(assembly, "_mounted_fsid", side_effect=lambda path: self.mounted)
        self.mock(assembly.os, "makedirs")
        self.mock(assembly.time, "sleep")

    def mock(self, obj, key, **kwargs):
        return self.stack.enter_context(patch.object(obj, key, **kwargs))

    def command(self, argv, **kwargs):
        self.commands.append(argv)
        output, rc = "", 0
        if argv[0] == "mdadm":
            if argv[1] in ("--examine", "--detail"):
                output = f"MD_NAME=host:{self.pool}_z0\nMD_UUID={self.md_uuid}\n"
            elif argv[1] == "--assemble":
                self.live["present"] = True
        elif argv[0] == "blkid":
            self.assertEqual(argv[-1], self.owned)
            output = f"TYPE=btrfs\nLABEL={self.pool}\nUUID={self.target}\n"
        elif argv[0] == "mount":
            self.assertEqual(argv, ["mount", "-t", "btrfs", self.owned, self.mountpoint])
            if self.fail_once:
                self.fail_once = False
                rc = 32
            else:
                self.mounted = self.foreign if self.wrong_post_mount else self.target
        return CompletedProcess(argv, rc, output, "transient failure" if rc else "")

    def assemble(self):
        return ops.cmd_assemble(pool=self.pool, mountpoint=self.mountpoint, state_dir="/none", loop_only=True)

    def test_occupied_by_foreign_filesystem_aborts_without_mount_or_save(self):
        self.mounted = self.foreign
        with self.assertRaisesRegex(TranscendSysError, "different Btrfs"):
            self.assemble()
        self.assertFalse(any(c[0] in ("mount", "btrfs") for c in self.commands))
        self.save.assert_not_called()

    def test_matching_mounted_filesystem_is_idempotent(self):
        self.mounted = self.target
        self.assemble()
        self.assertFalse(any(c[0] == "mount" for c in self.commands))
        self.assertEqual(self.save.call_args.args[-1]["btrfs_uuid"], self.target)

    def test_empty_pool_never_mounts_another_disk_sharing_its_label(self):
        self.state["zones"] = []
        with self.assertRaisesRegex(TranscendSysError, "no verified"):
            self.assemble()
        self.assertFalse(any(c[0] in ("mount", "btrfs", "blkid") for c in self.commands))
        self.save.assert_not_called()

    def test_inactive_degraded_zone_and_first_mount_failure_use_only_verified_devices(self):
        self.live["present"] = False
        self.fail_once = True
        self.assemble()
        self.assertIn(["mdadm", "--assemble", "--run", "--uuid=" + self.md_uuid, self.path, self.partition],
                      self.commands)
        scans = [c for c in self.commands if c[:3] == ["btrfs", "device", "scan"]]
        self.assertEqual(scans, [["btrfs", "device", "scan", self.owned]] * 2)
        self.assertEqual(sum(c[0] == "mount" for c in self.commands), 2)
        self.assertEqual(self.save.call_args.args[-1]["btrfs_uuid"], self.target)

    def test_mount_success_with_wrong_observed_uuid_never_updates_state(self):
        self.wrong_post_mount = True
        with self.assertRaisesRegex(TranscendSysError, "unexpected identity"):
            self.assemble()
        self.save.assert_not_called()

    def test_foreign_md_member_and_mismatched_saved_fsid_both_fail_closed(self):
        self.active.return_value = {"/dev/loop40p1"}
        with self.assertRaisesRegex(DoubtfulDisksError, "unverified active"), patch.object(ops, "stop_unused_arrays", return_value=[]) as stop:
            self.assemble()
        stop.assert_called_once()
        self.active.return_value = {self.partition}
        self.state["btrfs_uuid"] = self.foreign
        with self.assertRaisesRegex(TranscendSysError, "inconsistent Btrfs"):
            self.assemble()
        self.assertFalse(any(c[0] in ("mount", "btrfs") for c in self.commands))
        self.save.assert_not_called()


class ShowToBtrfsTests(TestCase):
    """The kernel's list of the Btrfs devices that it has seen. It keeps the newer state when a device comes again with an older one."""
    OWN, OTHERS = ["/dev/md126", "/dev/md127"], ["/dev/sdx", "/dev/sdy"]

    def setUp(self):
        self.seen = {"/dev/sdx": 7, "/dev/sdy": 7}          # the state of every device that the kernel has seen, by its name
        self.there = {**self.seen, **dict.fromkeys(self.OWN, 12)}  # the state that is on each device
        self.scans, self.trouble = [], ()

    def run_cmd(self, argv, check=True, **_):
        self.assertEqual(argv[:3], ["btrfs", "device", "scan"])
        self.scans.append(" ".join(argv[3:]))
        refused = []
        if argv[3:] == ["--forget"]:
            self.seen = {}
        else:
            for name in argv[3:] or list(self.there):
                if name in self.trouble or self.seen.get(name, 0) > self.there[name]:
                    refused.append(f"ERROR: device scan failed on '{name}': File exists")
                else:
                    self.seen[name] = self.there[name]
        if refused and check:
            raise TranscendSysError(refused[0])
        return CompletedProcess(argv, 1 if refused else 0, "", "\n".join(refused))

    def show(self):
        with patch.object(assembly, "run_cmd", side_effect=self.run_cmd):
            assembly.show_to_btrfs(self.OWN)

    def test_nothing_is_forgotten_as_long_as_it_takes_the_arrays(self):
        self.show()
        self.assertEqual((self.scans, self.seen), (["/dev/md126 /dev/md127"], self.there))

    def test_it_has_to_forget_the_newer_state_of_an_array_that_was_stopped(self):
        """Two halves of a pool were used without each other. The one that md had started is detached now. It had been used more often."""
        self.seen["/dev/md126"] = 14
        self.show()
        self.assertEqual(self.scans, ["/dev/md126 /dev/md127", "--forget", "", "/dev/md126 /dev/md127"])
        self.assertEqual(self.seen, self.there, "the other filesystem can be mounted as before")

    def test_trouble_with_another_filesystem_is_none_of_the_pool(self):
        self.seen["/dev/md126"], self.trouble = 14, ("/dev/sdy",)
        self.show()
        self.assertEqual(self.seen, {"/dev/sdx": 7, "/dev/md126": 12, "/dev/md127": 12})

    def test_an_array_that_it_still_does_not_take_ends_the_start(self):
        self.trouble = ("/dev/md127",)
        with self.assertRaisesRegex(TranscendSysError, "/dev/md127': File exists"):
            self.show()
        self.assertEqual(self.scans, ["/dev/md126 /dev/md127", "--forget", "", "/dev/md126 /dev/md127"])


class MountedAtTests(TestCase):
    """The kernel's table of mounts."""
    TABLE = ("/dev/md127 /mnt/tank btrfs rw 0 0\n/dev/md/tank_z0 /mnt/my\\040pool btrfs rw 0 0\ntmpfs /mnt/\udcff tmpfs rw 0 0\n"
             "/dev/sda1 /mnt/twice ext4 rw 0 0\n//nas/my\\040share /mnt/twice cifs rw 0 0\n")

    def test_what_is_mounted_where(self):
        links = {"/dev/md/tank_z0": "/dev/md126", "/mnt/link": "/mnt/tank"}
        with patch.object(storage, "open", mock_open(read_data=self.TABLE), create=True) as opened, \
                patch.object(storage.os.path, "realpath", side_effect=lambda path: links.get(path, path)):
            for path, source in (("/mnt/tank", "/dev/md127"), ("/mnt/link", "/dev/md127"), ("/mnt/my pool", "/dev/md126"), ("/mnt/twice", "//nas/my share"),
                                 ("/mnt/\udcff", "tmpfs"), ("/mnt/none", None), ("/mnt/my", None)):
                self.assertEqual((storage.mounted_at(path), ops._is_mounted(path)), (source, source is not None), path)
        self.assertEqual(opened.call_args.kwargs["errors"], "surrogateescape", "a path can have bytes that are no text")


class MountedFilesystemProbeTests(TestCase):
    def test_exact_escaped_mountpoint_reads_kernel_mounted_fsid(self):
        fsid = "02b433d3-aa18-4764-9aca-fadc3f9cb409"
        inventory = "7 1 0:7 / /mnt/drive\\040one rw - btrfs /dev/md125 rw\n"
        with patch.object(assembly.Path, "read_text", return_value=inventory), \
             patch.object(assembly, "run_cmd", return_value=CompletedProcess([], 0, f"Label: 'mine'  uuid: {fsid}\n", "")) as call:
            self.assertEqual(assembly._mounted_fsid("/mnt/drive one"), fsid)
            call.assert_called_once_with(["btrfs", "filesystem", "show", "--raw", "/mnt/drive one"])
            self.assertIsNone(assembly._mounted_fsid("/mnt/drive"))

    def test_non_btrfs_mount_is_never_accepted(self):
        inventory = "7 1 8:2 / /mnt/drive rw - ext4 /dev/sdz1 rw\n"
        with patch.object(assembly.Path, "read_text", return_value=inventory), patch.object(assembly, "run_cmd") as call:
            with self.assertRaisesRegex(TranscendSysError, "another filesystem"):
                assembly._mounted_fsid("/mnt/drive")
            call.assert_not_called()
