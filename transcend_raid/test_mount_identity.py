"""Exercise saved-state assembly with foreign filesystems, renamed members, and degraded md."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import patch

import transcend_assemble as assembly
import transcend_ops as ops
from transcend_sys import TranscendSysError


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
        self.mock(ops, "pool_lock", return_value=nullcontext())
        self.mock(ops, "load_state", side_effect=lambda *_: deepcopy(self.state))
        self.mock(ops, "refresh_device_paths")
        self.mock(ops, "partlabel_path", side_effect=lambda name: self.partition if name.endswith("_d0_p1") else None)
        self.mock(ops.os.path, "exists", side_effect=lambda path: str(path) == self.partition)
        self.mock(ops.os.path, "realpath", side_effect=lambda path: str(path))
        self.mock(ops, "cmd_status", return_value={"mounted": True})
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
        with self.assertRaisesRegex(TranscendSysError, "unverified active"):
            self.assemble()
        self.active.return_value = {self.partition}
        self.state["btrfs_uuid"] = self.foreign
        with self.assertRaisesRegex(TranscendSysError, "inconsistent Btrfs"):
            self.assemble()
        self.assertFalse(any(c[0] in ("mount", "btrfs") for c in self.commands))
        self.save.assert_not_called()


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
