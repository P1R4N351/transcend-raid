"""Kernel readback and transaction behavior when mdadm rejects a released-slice add."""
from copy import deepcopy
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

import transcend_quarantine as quarantine
import transcend_reclaim as reclaim
import transcend_reclaim_replace as recovery
import transcend_remove_resume as removal
from test_removed_slice_capacity import ReleasedPartitionFixture
from transcend_sys import TranscendSysError


class RejectedAddTests(ReleasedPartitionFixture):
    def setUp(self):
        super().setUp()
        self._release()
        self.assertTrue(self._prepare())
        self.devices.return_value = [(7, self.state["zones"][0]["md_path"]), (19, self.zone["md_path"])]
        self.headroom = Mock(side_effect=TranscendSysError("insufficient room"))
        slots = patch.object(quarantine, "_sync_slots", return_value={0})
        self.slots = slots.start()
        self.addCleanup(slots.stop)
        self.add.side_effect = TranscendSysError("mdadm add rejected")

    def finish(self):
        return reclaim.finish(self.state, self.active_fn, self.save, self.headroom)

    @patch.object(quarantine, "_holders", return_value=set())
    @patch.object(quarantine, "_media_header_cleared", return_value=True)
    def test_rejected_blank_slice_journals_replaceable_fallback_before_headroom(self, readback, holders):
        before = deepcopy(self.state)
        with patch.object(removal, "evacuate_btrfs_device") as evacuate:
            for _ in range(2):
                with self.assertRaisesRegex(TranscendSysError, "insufficient room"):
                    self.finish()
                self.state = deepcopy(self.receipts[-1])
            evacuate.assert_not_called()
        receipt = self.state["pending_reclaim"]
        self.assertEqual(receipt["displaced"], {"drive_id": "d2", "part_num": 2})
        self.assertEqual(receipt["fallback"]["phase"], "evacuate")
        self.assertEqual(receipt["fallback"]["quarantined"], {"d1": 2})
        self.assertEqual(self.state["zones"][0], before["zones"][0])
        self.assertEqual(self.state["zones"][1]["members"], [before["zones"][1]["members"][1]])
        self.assertTrue(self.state["drives"][1]["partitions"][1]["reclaim_failed"])
        self.assertEqual(self.state["unprotected_tails"], [])
        with (patch.object(recovery, "read_md_state", return_value=self.live),
              patch.object(recovery, "refresh_device_paths")):
            draft = recovery.restore_for_replace(self.state, "d2", self.active_fn, True)
            restored = recovery.restore_for_replace(self.state, "d2", self.active_fn, True, expected=draft)
        self.assertNotIn("pending_reclaim", restored)
        self.assertEqual({m["drive_id"] for m in restored["zones"][1]["members"]}, {"d2", "d3"})
        self.assertTrue(restored["drives"][1]["partitions"][1]["reclaim_failed"])
        self.add.assert_called_once()

    def test_error_after_kernel_accepted_add_completes_without_quarantine(self):
        def accepted(cmd):
            self.active.add(cmd[-1])
            self.sigs[cmd[-1]] = "same-md"
            self.live["degraded"] = 0
            raise TranscendSysError("mdadm add rejected")
        self.add.side_effect = accepted
        self.assertTrue(self.finish())
        self.assertNotIn("pending_reclaim", self.receipts[-1])
        self.assertFalse(self.part.get("reclaim_failed"))
        self.headroom.assert_not_called()
        self.add.assert_called_once()

    def test_timeout_preserves_checkpoint_until_ordinary_replay(self):
        def timeout(cmd):
            raise TranscendSysError("add timed out") from TimeoutExpired(cmd, 60)
        self.add.side_effect = timeout
        original = deepcopy(self.state)
        with self.assertRaisesRegex(TranscendSysError, "timed out"):
            self.finish()
        self.assertEqual(self.receipts, [original])
        self.assertEqual(self.state, original)
        self.headroom.assert_not_called()

    def test_partial_signature_with_foreign_holder_preserves_checkpoint(self):
        def partially_added(cmd):
            self.sigs[cmd[-1]] = "same-md"
            raise TranscendSysError("mdadm exited after writing the header")
        self.add.side_effect = partially_added
        original = deepcopy(self.state)
        with patch.object(quarantine, "_holders", return_value={"md7"}):
            with self.assertRaisesRegex(TranscendSysError, "foreign holder"):
                self.finish()
        self.assertEqual(self.receipts, [original])
        self.assertEqual(self.state, original)
        self.headroom.assert_not_called()

    def test_reject_readback_preserves_checkpoint_on_identity_or_membership_change(self):
        original = deepcopy(self.state)
        claimant = "/dev/loop1p2"
        for change in ("signature", "guid", "devid", "foreign", "sync", "holder", "slots"):
            def reject(cmd):
                if change == "signature":
                    self.sigs[claimant] = "foreign"
                elif change == "guid":
                    self.guids["d1"] = "foreign-guid"
                elif change == "devid":
                    self.devices.return_value = [(20, self.zone["md_path"])]
                elif change == "foreign":
                    self.active.add("/dev/loop99p2")
                elif change == "sync":
                    self.live["sync_action"] = "check"
                elif change == "holder":
                    self.claim.side_effect = OSError("busy")
                elif change == "slots":
                    self.slots.return_value = set()
                raise TranscendSysError("mdadm add rejected")
            with self.subTest(change=change):
                self.add.side_effect = reject
                with self.assertRaises(TranscendSysError):
                    self.finish()
                self.assertEqual(self.receipts, [original])
                self.assertEqual(self.state, original)
                self.headroom.assert_not_called()
                self.add.assert_called_once()
                self.add.reset_mock()
            self.active.discard("/dev/loop99p2")
            self.sigs.pop(claimant, None)
            self.guids["d1"] = "guid-d1"
            self.devices.return_value = [(7, self.state["zones"][0]["md_path"]), (19, self.zone["md_path"])]
            self.live["sync_action"] = "idle"
            self.claim.side_effect = None
            self.slots.return_value = {0}
