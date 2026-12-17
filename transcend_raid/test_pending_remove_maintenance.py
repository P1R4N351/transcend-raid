"""A healthy MD consistency check must not turn a planned removal into recovery."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_remove_resume as resume
from test_pending_remove_drive_failure import PendingFixture
from transcend_sys import TranscendSysError


class PendingRemoveMaintenanceTests(unittest.TestCase):
    def test_reprotect_preserves_healthy_removal_while_another_zone_checks(self):
        with PendingFixture(dead_id="", registered=False) as fx:
            initial = deepcopy(fx.state)

            def md_state(path):
                live = fx._md_state(path)
                if path == fx.state["zones"][0]["md_path"]:
                    live["sync_action"] = "check"
                return live

            with patch.object(resume, "read_md_state", side_effect=md_state):
                with self.assertRaisesRegex(TranscendSysError, "retry"):
                    ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)

            self.assertEqual(fx.state, initial)
            self.assertEqual(fx.cmds, [])
            ops.save_state.assert_not_called()

    def test_check_does_not_mask_missing_array_member(self):
        with PendingFixture(dead_id="", registered=False) as fx:
            active = fx._active_members("/dev/md127") - {"/dev/loop3p1"}
            live = dict(fx._md_state(fx.state["zones"][0]["md_path"]), sync_action="check")
            with patch.object(resume, "read_md_state", return_value=live):
                self.assertTrue(resume._pool_degraded_during_remove(
                    fx.state, fx._drv_present, lambda path, strict: active,
                ))
