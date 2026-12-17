"""The monitor CLI must report unresolved pool health to both scripts and operators."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcendraid as cli


def status(degraded=0, missing=0, mounted=True):
    return {"pool": "trtest_monitor", "degraded_zones": degraded, "missing_zones": missing,
            "mounted": mounted, "pending_remove": None}


class MonitorExitTests(unittest.TestCase):
    def invoke(self, before, outcome=None):
        stdout = StringIO()
        with patch.object(ops, "cmd_status", return_value=before), \
             patch.object(ops, "cmd_reprotect", side_effect=[outcome]) as repair, redirect_stdout(stdout):
            rc = cli.main(["--json", "monitor", "--pool", "trtest_monitor"])
        return rc, json.loads(stdout.getvalue()), repair.call_count

    def test_healthy_and_verified_repair_return_zero(self):
        for initial, repaired, expected_action, calls in (
            (status(), None, "none", 0), (status(degraded=1), status(), "auto_reprotected", 1)
        ):
            with self.subTest(action=expected_action):
                rc, result, count = self.invoke(initial, repaired)
                self.assertEqual((rc, result["action"], count, result["degraded_zones"]), (0, expected_action, calls, 0))

    def test_unresolved_and_unmounted_degraded_alert_with_detail(self):
        for initial, repaired, reason, calls in (
            (status(degraded=1), ops.TranscendSysError("insufficient headroom"), "headroom", 1),
            (status(degraded=1), status(degraded=1), "after reprotection", 1),
            (status(degraded=1, mounted=False), None, "must be mounted", 0)
        ):
            with self.subTest(reason=reason):
                rc, result, count = self.invoke(initial, repaired)
                self.assertEqual((rc, result["action"], count, result["degraded_zones"]), (1, "alert_only", calls, 1))
                self.assertIn(reason, result["auto_reprotect_error"])

    def test_missing_zones_alert_before_or_after_repair(self):
        for initial, repaired, calls in (
            (status(degraded=1, missing=2), None, 0), (status(degraded=1), status(missing=2), 1)
        ):
            with self.subTest(repair_calls=calls):
                rc, result, count = self.invoke(initial, repaired)
                self.assertEqual((rc, result["action"], count, result["critical_missing_zones"]), (1, "alert_only", calls, 2))

    def test_monitor_executable_preserves_missing_zone_json_and_status_behavior(self):
        with TemporaryDirectory() as directory:
            pool = "trtest_monitor"
            zone = {"zone_idx": 0, "md_path": f"{directory}/absent-test-array", "raid_level": "raid1",
                    "raid_devices": 2, "usable_bytes": 4096, "members": []}
            state = {"schema": ops.STATE_SCHEMA, "pool": pool, "mountpoint": f"{directory}/absent",
                     "redundancy": "sdr", "unprotected_tails": [], "zones": [zone], "drives": []}
            (Path(directory) / f"{pool}.json").write_text(json.dumps(state))
            for subcommand, expected in (("monitor", 1), ("status", 0)):
                with self.subTest(subcommand=subcommand):
                    result = subprocess.run([sys.executable, "-B", cli.__file__, "--state-dir", directory, "--loop-only",
                                             "--json", subcommand, "--pool", pool], text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    output = json.loads(result.stdout)
                    self.assertEqual((output["state"], output["missing_zones"]), ("CRITICAL", 1))
                    if subcommand == "monitor":
                        self.assertEqual(output["action"], "alert_only")


if __name__ == "__main__":
    unittest.main()
