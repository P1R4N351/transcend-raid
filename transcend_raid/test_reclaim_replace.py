"""Replacement of a lost member when a registered reclaim fallback cannot evacuate."""
import re
from contextlib import ExitStack
from copy import deepcopy
from unittest.mock import Mock, patch

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_reclaim as reclaim
import transcend_reclaim_replace as recovery
import transcend_remove_resume as removal
from test_removed_slice_capacity import ReleasedPartitionFixture
from test_pending_remove_drive_failure import MIB


class FullPoolReplacementTests(ReleasedPartitionFixture):
    def setUp(self):
        super().setUp()
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.clean = self.mocks.enter_context(patch.object(reclaim, "quarantine_members", create=True, return_value=set()))
        self._release()
        self.assertTrue(self._prepare())
        self.devices.return_value = [(7, self.state["zones"][0]["md_path"]), (19, self.zone["md_path"])]
        self.sigs["/dev/loop1p2"] = "same-md"
        self.mocks.enter_context(patch.object(removal, "evacuate_btrfs_device",
                                              side_effect=AssertionError("evacuation without headroom")))
        with self.assertRaisesRegex(ops.TranscendSysError, "insufficient"):
            reclaim.finish(self.state, self.active_fn, self.save,
                           Mock(side_effect=ops.TranscendSysError("insufficient evacuation headroom")))
        self.saved = deepcopy(self.state)
        self.clean.reset_mock()
        self.mocks.enter_context(patch.object(recovery, "read_md_state", return_value=self.live))
        self.mocks.enter_context(patch.object(recovery, "refresh_device_paths"))

    def _restore(self, target="d2", expected=None):
        return recovery.restore_for_replace(self.state, target, self.active_fn, True, expected=expected)

    def test_registered_old_slot_can_be_restored_from_new_and_legacy_receipts(self):
        for _ in range(2):
            recovered = self._restore()
            self.assertEqual({m["drive_id"] for m in recovered["zones"][1]["members"]}, {"d2", "d3"})
            self.assertEqual(recovered["drives"][2]["status"], "failed")
            self.assertTrue(recovered["drives"][1]["partitions"][1]["reclaim_failed"])
            self.assertNotIn("pending_reclaim", recovered)
            self.assertEqual(self.state["zones"], self.saved["zones"])
            self.state["pending_reclaim"].pop("displaced", None)
        self.assertTrue(all(not c.kwargs["clean"] for c in self.clean.call_args_list))

    def _second_loss(self):
        self.state["redundancy"] = "ddr"
        self.zone["raid_devices"] = self.live["raid_disks"] = 3
        self.live["degraded"] = 2
        self.zone["members"].append(dict(drive_id="d0", part_num=2, part_path="/dev/loop0p2#detached-d0"))
        self.state["pending_reclaim"]["parts"]["d0"] = "missing-guid"
        return self.mocks.enter_context(patch.object(recovery.quarantine, "_sync_slots", return_value={2}))

    def test_ddr_replacement_retains_second_lost_slot_with_verified_source(self):
        slots = self._second_loss()
        recovered = self._restore()
        roster = {m["drive_id"] for m in recovered["zones"][1]["members"]}
        self.assertEqual(roster, {"d0", "d2", "d3"})
        slots.assert_called_once_with(self.live["real_dev"], {"/dev/loop3p2"}, 3)
        self.assertIn("pending_reclaim", self.state)

    def test_two_losses_require_tolerant_geometry_and_an_independent_synced_slot(self):
        slots = self._second_loss()
        slots.return_value = set()
        with self.assertRaisesRegex(ops.TranscendSysError, "insufficient verified"):
            self._restore()
        slots.return_value = {2}
        self.zone["raid_level"] = self.live["level"] = "raid5"
        with self.assertRaisesRegex(ops.TranscendSysError, "insufficient verified"):
            self._restore()
        self.clean.assert_not_called()

    def test_an_ambiguous_old_checkpoint_is_preserved(self):
        del self.state["pending_reclaim"]["displaced"]
        extra = deepcopy(self.state["drives"][2])
        extra["drive_id"] = "previous"
        self.state["drives"].append(extra)
        with self.assertRaisesRegex(ops.TranscendSysError, "exactly one displaced"):
            self._restore()
        self.clean.assert_not_called()

    def test_a_drive_that_other_zones_still_list_is_known_by_the_receipt(self):
        """It was lost, but the pool's file does not say so as long as a zone lists it."""
        self.state["drives"][2]["status"] = "online"
        recovered = self._restore()
        self.assertEqual(({m["drive_id"] for m in recovered["zones"][1]["members"]}, recovered["drives"][2]["status"]), ({"d2", "d3"}, "failed"))
        del self.state["pending_reclaim"]["displaced"]
        with self.assertRaisesRegex(ops.TranscendSysError, "exactly one displaced"):
            self._restore()

    def test_other_commands_name_the_way_out_when_the_repair_cannot_end(self):
        receipt, wait = self.state["pending_reclaim"], "a repair of zone 1 is unfinished: run reprotect first"
        way = wait + ". If that ends with an error, put a new disk in the place of d2: run `replace --old d2 --new <disk>`"
        fallback = receipt["fallback"]
        self.assertEqual(reclaim.refusal(self.state), way)
        for changed, expected in ((None, way), (dict(fallback, phase="clear"), wait), (dict(fallback, recovery_uuid="new"), wait)):
            receipt["fallback"] = changed
            self.assertEqual(reclaim.refusal(self.state), expected)
            with self.subTest(changed=changed), patch.object(ops, "load_state", return_value=self.state), self.assertRaisesRegex(ops.TranscendSysError, f"^{re.escape(expected)}$"):
                ops._load_operational_state("/s", "trtest44", True)
        with self.assertRaisesRegex(ops.TranscendSysError, f"^{wait}$"):
            self._restore()
        receipt["fallback"] = fallback
        self.assertEqual(reclaim.refusal(dict(self.state, pending_remove={"zone_idx": 1})), wait, "no replace can begin")
        receipt["displaced"] = None
        self.assertEqual(reclaim.refusal(self.state), wait)

    def test_wrong_target_and_reappeared_live_original_are_refused(self):
        with self.assertRaisesRegex(ops.TranscendSysError, "^replace d2 first: an unfinished repair was filling its place$"):
            self._restore("d1")
        self.active.add("/dev/loop2p1")
        with self.assertRaisesRegex(ops.TranscendSysError, "active MD members"):
            self._restore()
        self.clean.assert_not_called()

    def test_evacuated_or_replaced_btrfs_device_cannot_hand_off(self):
        self.devices.return_value = [(7, self.state["zones"][0]["md_path"])]
        with self.assertRaisesRegex(ops.TranscendSysError, "no longer registered"):
            self._restore()
        self.devices.return_value.append((98, self.zone["md_path"]))
        with self.assertRaisesRegex(ops.TranscendSysError, "no longer registered"):
            self._restore()
        self.clean.assert_not_called()

    def test_foreign_array_and_unknown_survivor_are_refused(self):
        self.uuid.return_value = "foreign"
        with self.assertRaisesRegex(ops.TranscendSysError, "identity or geometry"):
            self._restore()
        self.uuid.return_value = "same-md"
        self.active.add("/dev/foreign-partition")
        with self.assertRaisesRegex(ops.TranscendSysError, "not ready"):
            self._restore()
        self.assertEqual(self.state, self.saved)

    def _replace(self, size, device="/dev/loop9"):
        self.mocks.enter_context(patch.object(ops, "_load_operational_state", return_value=self.state))
        self.mocks.enter_context(patch.object(ops, "_is_mounted", return_value=True))
        self.mocks.enter_context(patch.object(ops, "_drive_present", return_value=False))
        self.mocks.enter_context(patch.object(ops, "_active_md_members", self.active_fn))
        self.mocks.enter_context(patch.object(ops, "read_md_state", return_value=self.live))
        self.mocks.enter_context(patch.object(ops, "pool_lock", return_value=ExitStack()))
        self.mocks.enter_context(patch.object(ext, "validate_target_device", return_value=(device, size, "")))
        self.mocks.enter_context(patch.object(ops.rebind, "_partition_inventory", return_value=[]))
        self.checkpoints = []
        self.save_mock = self.mocks.enter_context(patch.object(ops, "save_state",
            side_effect=lambda sd, pool, state: self.checkpoints.append(deepcopy(state))))
        self.setup = self.mocks.enter_context(patch.object(ext, "_setup_new_drive_for_replace", side_effect=KeyboardInterrupt))
        return ops.cmd_replace(pool="trtest44", old_target="d2", new_device=device,
                               state_dir="/tmp", loop_only=True, force_wipe=False)

    def test_handoff_persists_a_cleanup_marker_for_unavailable_faulted_media(self):
        def mark(state, zone, receipt, active_fn, *, clean):
            if clean:
                state["drives"][1]["partitions"][1]["quarantine_cleanup"] = {"md_uuid": receipt["md_uuid"]}
            return set()
        self.clean.side_effect = mark
        draft = self._restore()
        committed = self._restore(expected=draft)
        self.assertEqual(committed["drives"][1]["partitions"][1]["quarantine_cleanup"]["md_uuid"], "same-md")

    def test_small_or_live_target_refused_before_cleanup_or_commit(self):
        for size, target, why in ((32*MIB, "/dev/loop9", "smaller"), (384*MIB, "/dev/loop1", "already active")):
            with self.assertRaisesRegex(ops.TranscendSysError, why):
                self._replace(size,target)
            self.save_mock.assert_not_called()
            self.setup.assert_not_called()
        self.assertTrue(all(not c.kwargs["clean"] for c in self.clean.call_args_list))
        self.assertEqual(self.state, self.saved)

    def test_valid_target_commits_recoverable_layout_before_new_disk_io(self):
        with self.assertRaises(KeyboardInterrupt):
            self._replace(384*MIB)
        self.assertEqual([c.kwargs["clean"] for c in self.clean.call_args_list], [False, True])
        self.save_mock.assert_called_once()
        persisted = self.checkpoints[0]
        self.assertEqual(persisted["drives"][2]["status"], "failed")
        self.assertNotIn("pending_reclaim", persisted)
        self.assertEqual({m["drive_id"] for m in persisted["zones"][1]["members"]}, {"d2","d3"})
        self.setup.assert_called_once()
