"""Bounded disk-speed operations, including interrupted reshape backup handling."""
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_sys as system
import transcendraid as cli


class OperationTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.root = Path(self.patches.enter_context(TemporaryDirectory()))
        self.patches.enter_context(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("TRANSCENDRAID_OPERATION_TIMEOUT_SEC", None)

    def test_long_evacuation_and_ordinary_probe_have_distinct_budgets(self):
        def slow_evacuation(argv, **options):
            if argv[0] == "btrfs" and options["timeout"] <= 3 * 3600:
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(system.subprocess, "run", side_effect=slow_evacuation) as run:
            system.evacuate_btrfs_device("/dev/md/test", "/test")
            self.assertEqual(run.call_args.kwargs["timeout"], 7 * 24 * 3600)
            system.run_cmd(["true"])
            self.assertEqual(run.call_args.kwargs["timeout"], 120)
            os.environ["TRANSCENDRAID_OPERATION_TIMEOUT_SEC"] = "300"
            with self.assertRaisesRegex(system.TranscendSysError, "timed out after 300s: btrfs device remove"):
                system.evacuate_btrfs_device("/dev/md/test", "/test")

    def test_invalid_budget_exits_before_dispatch(self):
        for raw in ("0", "never", str(system.MAX_OPERATION_TIMEOUT_SEC + 1)):
            with self.subTest(raw=raw), patch.dict(os.environ, {"TRANSCENDRAID_OPERATION_TIMEOUT_SEC": raw}), \
                 patch.object(cli, "_dispatch") as dispatch, patch("sys.stderr"):
                self.assertEqual(cli.main(["monitor", "--pool", "test"]), 2)
                dispatch.assert_not_called()

    def md_wait(self, action, position, duration=None):
        md = self.root / "md9" / "md"
        md.mkdir(parents=True, exist_ok=True)
        action_file = md / "sync_action"
        position_file = md / "reshape_position"
        action_file.write_text(action)
        position_file.write_text(position)
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds
            if duration is not None and elapsed >= duration:
                action_file.write_text("idle")
                position_file.write_text("none")

        with patch.object(system, "MD_SYSFS", self.root), \
             patch.object(system.time, "monotonic", side_effect=lambda: elapsed), \
             patch.object(system.time, "sleep", side_effect=advance):
            system.wait_md_idle("/dev/md9")
        return elapsed

    def test_hour_scale_resync_and_reshape_complete(self):
        for action, position in (("resync", "none"), ("reshape", "32768")):
            with self.subTest(action=action):
                elapsed = self.md_wait(action, position, duration=3 * 3600)
                self.assertGreaterEqual(elapsed, 3 * 3600)
                self.assertLess(elapsed, 3 * 3600 + 30)

    def test_frozen_or_paused_reshape_cannot_report_completion(self):
        with patch.dict(os.environ, {"TRANSCENDRAID_OPERATION_TIMEOUT_SEC": "3"}):
            for action, position in (("frozen", "none"), ("idle", "32768")):
                with self.subTest(action=action), self.assertRaisesRegex(system.TranscendSysError, "within 3s"):
                    self.md_wait(action, position)

    def test_reshape_timeout_keeps_backup_and_retry_cannot_overwrite_it(self):
        zone = {"zone_idx": 0, "md_path": "/dev/md/test_z0", "raid_level": "raid5",
                "usable_bytes": 4096, "members": [{"part_path": f"/dev/stub{i}"} for i in range(3)]}
        backup = self.root / "test-grow-z0.bak"

        def command(argv, **options):
            if "--grow" in argv:
                self.assertEqual(options["timeout"], system.DEFAULT_OPERATION_TIMEOUT_SEC)
                backup.write_bytes(b"reshape critical section")

        def widen():
            ops._widen_existing_zone(z=zone, new_drive_id="d3", new_part_path="/dev/stub3",
                                     new_part_num=1, redundancy="sdr", mountpoint="/mnt/test",
                                     state_dir=str(self.root), pool="test")

        with patch.object(ops, "btrfs_usage", return_value={"used_bytes": 8192, "device_size_bytes": 8192}), \
             patch.object(ops, "run_cmd", side_effect=command) as calls, \
             patch.object(ops, "wait_md_idle", side_effect=system.TranscendSysError("deadline expired")):
            with self.assertRaisesRegex(system.TranscendSysError, "preserve any reshape backup"):
                widen()
            self.assertEqual(backup.read_bytes(), b"reshape critical section")
            calls.reset_mock()
            with self.assertRaisesRegex(system.TranscendSysError, "existing reshape backup"):
                widen()
            calls.assert_not_called()
            self.assertEqual(backup.read_bytes(), b"reshape critical section")


if __name__ == "__main__":
    unittest.main()
