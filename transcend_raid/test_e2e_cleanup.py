"""Unprivileged teardown tests using a private device tree and command recorder."""
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import e2e_loopback_transcendraid as harness


class CleanupTests(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        tmp = Path(context.name).resolve()
        self.root = tmp / "run"
        self.mount = self.root / "mnt"
        self.mount.mkdir(parents=True)
        self.pool = "trtest_12"
        self.aliases = tmp / "dev-md"
        self.aliases.mkdir()
        self.sys = tmp / "sys"
        self.array = tmp / "md123"
        self.array.touch()
        (self.aliases / "trtest_12_z0").symlink_to(self.array)
        (self.sys / "md123/slaves/loop7p1").mkdir(parents=True)
        (self.sys / "loop7/holders").mkdir(parents=True)
        (self.sys / "loop7/loop7p1/holders").mkdir(parents=True)
        self.marker = self.root / "disk_test.img"
        self.marker.touch()
        self.loops = [
            {"name": "/dev/loop7", "back-file": str(self.marker)},
            {"name": "/dev/loop78", "back-file": str(tmp / "run-peer/disk_test.img")},
        ]
        self.mountinfo = tmp / "mountinfo"
        self.mountinfo.touch()
        self.mutations = []
        self.keep_busy = False
        self.keep_mount = False
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(harness, MD_DIR=self.aliases, SYS_BLOCK=self.sys, MOUNTINFO=self.mountinfo))
        self.stack.enter_context(patch.object(harness, "assert_caan_untouched"))
        self.stack.enter_context(patch.object(harness, "sh", side_effect=self.command))

    def command(self, argv):
        if argv[:2] == ["losetup", "--list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"loopdevices": self.loops}), "")
        if argv[0] == "udevadm":
            return subprocess.CompletedProcess(argv, 0)
        self.mutations.append(argv)
        if argv[0] == "umount":
            if not self.keep_mount:
                self.mountinfo.write_text("")
        elif argv[:2] == ["mdadm", "--stop"]:
            (self.aliases / "trtest_12_z0").unlink()
        elif argv[:2] == ["losetup", "-d"]:
            if not self.keep_busy:
                self.loops = [row for row in self.loops if row["name"] != argv[2]]
        else:
            self.fail(f"unexpected command {argv}")
        return subprocess.CompletedProcess(argv, 0)

    def mounted(self, path, source):
        self.mountinfo.write_text(f"9 8 8:1 / {path} rw - btrfs {source} rw\n")

    def cleanup(self):
        harness._cleanup(str(self.root), str(self.mount), self.pool)

    def test_teardown_proves_exact_ownership_and_order(self):
        self.mounted(self.mount, self.array)
        (self.aliases / "trtest_123_z0").symlink_to(self.array)
        (self.aliases / "trtest_12_z0_other").symlink_to(self.array)
        self.cleanup()
        self.assertEqual(self.mutations, [
            ["umount", str(self.mount)], ["mdadm", "--stop", str(self.array)], ["losetup", "-d", "/dev/loop7"],
        ])
        self.assertTrue((self.aliases / "trtest_123_z0").is_symlink())
        self.assertEqual(len(self.loops), 1)
        self.assertFalse(self.root.exists())

    def test_stopped_array_alias_lingers_after_kernel_removal(self):
        alias = self.aliases / "trtest_12_z1"
        alias.symlink_to(self.array.with_name("md126"))
        loops = {Path("/dev/loop7")}
        self.assertEqual(harness._owned_arrays(self.pool, loops), {self.array})
        (self.sys / "md126").mkdir()
        with self.assertRaises(FileNotFoundError):
            harness._owned_arrays(self.pool, loops)

    def test_foreign_array_member_refused_before_any_change(self):
        (self.sys / "md123/slaves/sda1").mkdir()
        with self.assertRaisesRegex(RuntimeError, "foreign member"):
            self.cleanup()
        self.assertEqual(self.mutations, [])
        self.assertTrue(self.marker.exists())

    def test_unexpected_nested_mount_preserved(self):
        self.mounted(self.mount / "elsewhere", self.array)
        with self.assertRaisesRegex(RuntimeError, "unexpected mount"):
            self.cleanup()
        self.assertEqual(self.mutations, [])
        self.assertTrue(self.marker.exists())

    def test_refuses_unrelated_source_at_test_mount(self):
        self.mounted(self.mount, "/dev/md42")
        with self.assertRaisesRegex(RuntimeError, "unexpected mount"):
            self.cleanup()
        self.assertEqual(self.mutations, [])
        self.assertTrue(self.marker.exists())

    def test_busy_loop_keeps_evidence_after_lazy_detach(self):
        self.keep_busy = True
        with self.assertRaisesRegex(RuntimeError, "still active"):
            self.cleanup()
        self.assertTrue(self.marker.exists())

    def test_loop_holder_blocks_detach(self):
        (self.sys / "loop7/loop7p1/holders/other").touch()
        with self.assertRaisesRegex(RuntimeError, "active holders"):
            self.cleanup()
        self.assertNotIn(["losetup", "-d", "/dev/loop7"], self.mutations)
        self.assertTrue(self.marker.exists())

    def test_no_recursive_deletion_inside_mount_directory(self):
        important = self.mount / "valuable.txt"
        important.write_text("preserve")
        with self.assertRaises(OSError):
            self.cleanup()
        self.assertEqual(important.read_text(), "preserve")

    def test_busy_mount_preserves_workspace_and_active_arrays(self):
        self.keep_mount = True
        self.mounted(self.mount, self.array)
        with self.assertRaisesRegex(RuntimeError, "mounts still present"):
            self.cleanup()
        self.assertEqual(self.mutations, [["umount", str(self.mount)]])
        self.assertTrue(self.marker.exists())

    def test_phase_h_refuses_a_disappearing_foreign_array(self):
        before = ("foreign-uuid", "raid5", "3", ("sda1", "sdb1", "sdc1"))
        harness.assert_caan_untouched.side_effect = [before, None]
        self.stack.enter_context(patch.object(harness.tempfile, "mkdtemp", return_value=str(self.root)))
        self.stack.enter_context(patch.object(harness, "_cleanup"))
        self.stack.enter_context(patch.object(harness, "_phase_a_init", side_effect=RuntimeError("stop")))
        with self.assertRaisesRegex(RuntimeError, "foreign array md0 changed"):
            harness.main()

    def test_no_phase_h_success_when_cleanup_fails(self):
        phases = ("_phase_b_reprotect", "_phase_c_add", "_phase_d_replace",
                  "_phase_e_ddr_double_fail", "_phase_f_monitor_scrub",
                  "_phase_i_online_remove", "_phase_g_assemble_and_bare_recovery")
        for phase in phases:
            self.stack.enter_context(patch.object(harness, phase, return_value={}))
        self.stack.enter_context(patch.object(harness, "_phase_a_init", return_value=({}, {}, {}, {})))
        self.stack.enter_context(patch.object(harness.tempfile, "mkdtemp", return_value=str(self.root)))
        self.stack.enter_context(patch.object(harness, "_cleanup", side_effect=RuntimeError("busy")))
        with patch("builtins.print") as printed, self.assertRaisesRegex(RuntimeError, "busy"):
            harness.main()
        printed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
