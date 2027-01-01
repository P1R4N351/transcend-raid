"""Operator-visible recovery for an interrupted removal, through the public CLI."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_sys as storage
import transcendraid as cli


class JournalMonitorTests(unittest.TestCase):
    pool = "trtest_journal"

    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory, self.pool + ".json")
        self.zone = {"zone_idx": 0, "md_path": "/dev/md/test", "raid_level": "raid1",
                     "raid_devices": 2, "usable_bytes": 4096,
                     "members": [{"drive_id": f"d{n}", "part_num": 1, "part_path": f"/dev/loop{n}p1"} for n in range(2)]}
        self.pending = {"drive_id": "d0", "zone_idx": 0, "phase": "clear"}
        self.save(self.pending)
        self.enterContext(patch.object(storage, "MD_SYSFS", Path("/dev/null")))  # never the arrays of this machine
        self.enterContext(patch.object(ops, "refresh_device_paths"))
        self.enterContext(patch.object(ops, "_is_mounted", return_value=True))
        self.enterContext(patch.object(ops, "mounted_at", return_value="/dev/md/test"))
        self.enterContext(patch.object(ops, "btrfs_usage", return_value={
            "device_size_bytes": 4096, "used_bytes": 0, "free_est_bytes": 4096}))
        self.drive = self.enterContext(patch.object(ops, "_drive_present", return_value=True))
        self.md = self.enterContext(patch.object(ops, "read_md_state", return_value={
            "real_dev": "/dev/md/test", "present": True, "degraded": 0, "sync_action": "idle"}))
        self.repair = self.enterContext(patch.object(ops, "cmd_reprotect"))

    def save(self, pending):
        drives = [{"drive_id": f"d{i}", "path": f"/dev/loop{i}", "size_bytes": 256 << 20, "partitions": []}
                  for i in range(2)]
        state = {"schema": ops.STATE_SCHEMA, "pool": self.pool, "mountpoint": "/mnt/test",
                 "redundancy": "sdr", "min_zone_bytes": 32 << 20, "unprotected_tails": [],
                 "zones": [self.zone], "drives": drives}
        if pending:
            state["pending_remove"] = pending
        ops.save_state(self.directory, self.pool, state)

    def invoke(self, command, *, human=False):
        output = StringIO()
        flags = [] if human else ["--json"]
        with redirect_stdout(output):
            rc = cli.main(["--state-dir", self.directory, "--loop-only", *flags,
                           command, "--pool", self.pool])
        return rc, output.getvalue() if human else json.loads(output.getvalue())

    def test_stopped_only_zone_loses_a_member_and_monitor_repairs_or_directs_manual_reprotect(self):
        """No other zone lists the drive. The removal cannot go on without it."""
        self.repair.side_effect = ops.TranscendSysError("there is no room")
        self.md.return_value = {"real_dev": "/dev/md/test", "present": False, "degraded": -1}
        self.drive.side_effect = lambda path: path != "/dev/loop1"
        before = self.path.read_bytes()
        rc, view = self.invoke("monitor")
        self.assertEqual((rc, view["action"], view["missing_zones"], view["degraded_zones"], view["auto_reprotect_error"]),
                         (1, "alert_only", 1, 0, "there is no room"))
        self.assertIn(f"reprotect --pool {self.pool}", view["removal_status"])
        self.assertIn("d1", view["removal_status"])
        self.assertIn(f"reprotect --pool {self.pool}", self.invoke("monitor", human=True)[1])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.repair.call_count, 2)

    def test_numeric_partial_clear_holder_directs_reprotect_only_for_a_proven_fault(self):
        from transcend_partial_clear import KickedMemberFault
        self.save(dict(self.pending, uuid="original"))
        self.md.return_value = {"real_dev": None, "present": False, "degraded": -1}
        before = self.path.read_bytes()
        fault = KickedMemberFault("/dev/md125", frozenset({"/dev/loop1p1"}))
        with patch("transcend_partial_clear.inspect", return_value=(False, fault)) as inspect:
            for command in ("status", "monitor"):
                rc, result = self.invoke(command)
                self.assertEqual(rc, int(command == "monitor"))
                self.assertIn("d1", result["removal_status"])
                self.assertIn(f"reprotect --pool {self.pool}", result["removal_status"])
                self.assertNotIn("--device", result["removal_status"])
            self.assertIn(f"reprotect --pool {self.pool}", self.invoke("monitor", human=True)[1])
            self.assertTrue(inspect.called)
        with patch("transcend_partial_clear.inspect", return_value=(True, "/dev/md125")):
            self.assertIn(f"remove --pool {self.pool} --device d0", self.invoke("monitor")[1]["removal_status"])
        with patch("transcend_partial_clear.inspect", side_effect=ops.TranscendSysError("foreign holder")):
            rc, result = self.invoke("monitor")
            self.assertEqual((rc, result["action"]), (1, "alert_only"))
            self.assertIn("foreign holder", result["removal_status"])
            self.assertNotIn("--pool", result["removal_status"])
        self.assertEqual(self.path.read_bytes(), before)
        self.repair.assert_not_called()

    def test_evacuating_a_missing_registered_btrfs_owner_avoids_retry_guidance(self):
        self.save(dict(self.pending, uuid="original", phase="evacuate", fsid="fs", remaining={"1": 2}))
        self.md.return_value = {"real_dev": None, "present": False, "degraded": -1}
        before = self.path.read_bytes()
        with patch.object(ops.removal, "_membership", side_effect=ops.TranscendSysError("registered device missing")) as check:
            for command in ("status", "monitor"):
                rc, view = self.invoke(command)
                self.assertEqual(rc, int(command == "monitor"))
                self.assertIn("registered device missing", view["removal_status"])
                self.assertIn("mounted Btrfs", view["removal_status"])
                self.assertNotIn("--pool", view["removal_status"])
            with ops.pool_lock(self.directory, self.pool):
                self.assertEqual(self.invoke("monitor")[1]["action"], "alert_only")
            self.assertEqual(check.call_count, 2)
        with patch.object(ops.removal, "_membership", return_value=True):
            self.assertIn("still registered", self.invoke("monitor")[1]["removal_status"])
        with patch.object(ops.removal, "_membership", return_value=False):
            self.assertIn(f"remove --pool {self.pool} --device d0", self.invoke("monitor")[1]["removal_status"])
        self.assertEqual(self.path.read_bytes(), before)
        self.repair.assert_not_called()

    def test_healthy_md_with_unlocked_journal_names_resume_in_status_and_monitor(self):
        before = self.path.read_bytes()
        resume = f"remove --pool {self.pool} --device d0"
        for command, expected in (("status", 0), ("monitor", 1)):
            with self.subTest(command=command):
                rc, view = self.invoke(command)
                self.assertEqual((rc, view["state"], view["pending_remove"]),
                                 (expected, "PROTECTED", self.pending))
                self.assertIn(resume, view["removal_status"])
                self.assertIn(resume, self.invoke(command, human=True)[1])
                if command == "monitor":
                    self.assertEqual(view["action"], "alert_only")
        self.assertEqual(self.path.read_bytes(), before)
        self.repair.assert_not_called()

    def test_active_removal_and_completed_removal_are_distinct(self):
        with ops.pool_lock(self.directory, self.pool):
            rc, view = self.invoke("monitor")
            self.assertEqual((rc, view["action"]), (0, "removal_in_progress"))
            self.assertNotIn("--device", view["removal_status"])
        self.save(None)
        rc, view = self.invoke("monitor")
        self.assertEqual((rc, view["action"], view.get("removal_status")), (0, "none", None))
        self.repair.assert_not_called()

    def test_unreadable_lock_reports_unknown_and_alerts(self):
        with patch.object(ops, "_pool_operation_active", return_value=None):
            rc, view = self.invoke("monitor")
        self.assertEqual((rc, view["action"], view["removal_in_progress"]), (1, "alert_only", None))
        self.assertIn("Cannot read the pool lock", view["removal_status"])
        self.repair.assert_not_called()

    def test_recovery_uuid_uses_reprotect_even_when_all_drives_return(self):
        self.save(dict(self.pending, recovery_uuid="saved"))
        rc, view = self.invoke("monitor")
        self.assertEqual(rc, 1)
        self.assertIn(f"reprotect --pool {self.pool}", view["removal_status"])
        self.assertNotIn("--device", view["removal_status"])
