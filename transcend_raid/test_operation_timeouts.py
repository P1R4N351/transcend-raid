"""Bounded disk-speed operations, including interrupted reshape backup handling."""
import ast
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

    def calls(self):
        """Every command the tool starts with its words written out: (file, words, the expression of its time limit)."""
        for path in sorted(Path(ops.__file__).parent.glob("transcend_*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                name = ast.unparse(node.func).split(".")[-1] if isinstance(node, ast.Call) else ""
                if name not in ("run_cmd", "with_damage_hint") or not isinstance(node.args[0], ast.List):
                    continue
                words = [word.value if isinstance(word, ast.Constant) else "?" for word in node.args[0].elts]
                limits = [key.value for key in node.keywords if key.arg == "timeout"] + node.args[2:3]
                yield path.name, words, ast.unparse(limits[0]) if limits else None

    def test_what_grows_with_the_pool_has_the_long_limit(self):
        """A scrub reads all data, and a mount every block group. A change of the filesystem waits until what is in memory is on
        the disks. A new filesystem or device may be discarded first. None of them fits the limit for small commands."""
        grows = (["mkfs.btrfs"], ["mount"], ["umount"], ["btrfs", "scrub", "start"], ["btrfs", "device", "add"],
                 ["btrfs", "device", "remove"], ["btrfs", "filesystem", "resize"])
        found = {tuple(start): [limit for _, words, limit in self.calls() if words[:len(start)] == start] for start in grows}
        self.assertEqual({start: len(limits) for start, limits in found.items()},
                         {("mkfs.btrfs",): 1, ("mount",): 3, ("umount",): 2, ("btrfs", "scrub", "start"): 1, ("btrfs", "device", "add"): 4,
                          ("btrfs", "device", "remove"): 2, ("btrfs", "filesystem", "resize"): 1})
        self.assertEqual({limit for limits in found.values() for limit in limits}, {"operation_timeout_seconds()"})

    def test_a_scrub_takes_its_limit_from_the_setting(self):
        for setting, limit in ((None, 7 * 24 * 3600), ("90000", 90000)):
            with self.subTest(setting=setting), patch.dict(os.environ, {"TRANSCENDRAID_OPERATION_TIMEOUT_SEC": setting} if setting else {}), \
                    patch.object(ops, "load_state", return_value={"mountpoint": "/m"}), patch.object(ops, "_is_mounted", return_value=True), \
                    patch.object(ops, "cmd_status", return_value={}), patch.object(ops, "btrfs_scrub_summary", return_value={}), \
                    patch.object(system, "run_cmd") as run:
                ops.cmd_scrub(pool="trtestlimit", state_dir="/s", loop_only=True)
                run.assert_called_once_with(["btrfs", "scrub", "start", "-B", "/m"], timeout=limit)

    def test_the_scrub_unit_leaves_the_limit_to_the_tool(self):
        unit = (Path(ops.__file__).parent / "systemd" / "transcendraid-scrub@.service").read_text(encoding="utf-8")
        self.assertIn("\nTimeoutStartSec=infinity\n", unit)

    def test_every_wait_for_udev_that_can_stop_a_command_is_the_long_one(self):
        """At boot the disks and arrays of a large pool queue many events. A command that gives up after a few seconds would
        leave the pool unmounted. A wait that may run out without consequence can stay short."""
        self.assertEqual(system.SETTLE_UDEV, ["udevadm", "settle", "--timeout=90"])
        short = [path for path, words, _ in self.calls() if words[:2] == ["udevadm", "settle"]]
        unchecked = sum(Path(ops.__file__).with_name(path).read_text(encoding="utf-8").count('"settle", "--timeout=10"], check=False)')
                        for path in set(short))
        self.assertEqual(len(short), unchecked, "a short wait that stops the command")
        self.assertGreater(unchecked, 0)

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
                "usable_bytes": 4096, "members": [{"drive_id": f"d{i}", "part_path": f"/dev/stub{i}"} for i in range(3)]}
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
             patch.object(ops, "run_cmd", side_effect=command) as calls, patch.object(ops, "require_names"), \
             patch.object(ops, "_active_md_members", return_value={f"/dev/stub{i}" for i in range(3)}), patch.object(ops, "md_member_role", return_value="spare"), \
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
