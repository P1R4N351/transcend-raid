"""Regression cases for failure of a released partition while its MD slot is rebuilding."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from unittest.mock import Mock, patch

import transcend_ops as ops
import transcend_rebind as rebind
import transcend_reclaim as reclaim
import transcend_remove_resume as removal
from test_removed_slice_capacity import ReleasedPartitionFixture


class ReclaimMemberFailureTests(ReleasedPartitionFixture):
    def test_new_registered_md_uuid_declines_an_old_optional_receipt(self):
        self._release()
        self.uuid.return_value = "rebuilt-md"
        self.sigs["/dev/loop3p2"] = "rebuilt-md"
        self.assertFalse(self._prepare())
        self.assertNotIn("pending_reclaim", self.state)
        self.assertEqual({m["drive_id"] for m in self.zone["members"]}, {"d2", "d3"})
        self.assertIsNone(self.part["zone_idx"])
        self.add.assert_not_called()

    def test_a_released_slice_is_not_taken_when_a_second_one_is_missing(self):
        """d0 lost contact for a moment, after d2 had been lost: it is attached, but md has put its slice out. The zone is built again, whether or not the receipt is stale."""
        self._release()
        self.zone["members"].append({"drive_id": "d0", "part_num": 2, "part_path": "/dev/loop0p2"})
        self.zone["raid_devices"], self.guids["d0"] = 3, "guid-d0"
        self.live.update(raid_disks=3, degraded=2)
        for uuid in ("same-md", "newer-md"):
            with self.subTest(uuid=uuid):
                self.uuid.return_value = uuid
                self.sigs.update({"/dev/loop0p2": uuid, "/dev/loop3p2": uuid})
                before = deepcopy(self.state)
                self.assertIs(self._prepare(), False)
                self.assertEqual((self.state, self.receipts), (before, []))
                self.add.assert_not_called()

    def test_foreign_signature_during_pending_reclaim_preserves_reservation(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "foreign-md"
        before = deepcopy(self.state)
        with self.assertRaises(ops.TranscendSysError):
            reclaim.finish(self.state, self.active_fn, self.save)
        self.assertEqual(self.state, before)
        self.assertEqual(self.receipts, [before])
        self.add.assert_not_called()

    def test_unrecorded_active_member_blocks_before_any_fallback_write(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "same-md"
        self.active.add("/dev/loop9p2")
        before = deepcopy(self.state)
        with self.assertRaises(ops.TranscendSysError):
            reclaim.finish(self.state, self.active_fn, self.save)
        self.assertEqual(self.state, before)
        self.assertEqual(self.receipts, [before])
        self.add.assert_not_called()

    def _fallback_devices(self):
        """Model Btrfs membership separately from the checkpoint, including a completed evacuation."""
        remaining = self.state["zones"][0]["md_path"]
        self.devices.return_value = [(7, remaining), (19, self.zone["md_path"])]
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.object(reclaim, "quarantine_members", return_value=set()))
        def evacuate(*args, **kwargs):
            self.assertIn("fallback", self.receipts[-1]["pending_reclaim"])
            self.devices.return_value = [(7, remaining)]
        self.evacuate = mocks.enter_context(patch.object(removal, "evacuate_btrfs_device", side_effect=evacuate))
        self.rebuild = mocks.enter_context(patch.object(removal, "_reconcile_evacuated_zone", return_value=None))
        self.headroom = Mock()

    def _assert_retired(self, expected_adds=0):
        checkpoint = self.receipts[-1]
        self.assertNotIn("pending_reclaim", checkpoint)
        self.assertEqual([z["zone_idx"] for z in checkpoint["zones"]], [0])
        part = checkpoint["drives"][1]["partitions"][1]
        self.assertTrue(part["reclaim_failed"])
        self.assertIsNone(part["zone_idx"])
        self.assertNotIn("released_partuuid", part)
        self.assertNotIn("released_md_uuid", part)
        removal.account_free_partitions(checkpoint)
        self.assertFalse(any(t["drive_id"] == "d1" and t.get("part_num") == 2
                             for t in checkpoint["unprotected_tails"]))
        self.assertEqual(self.add.call_count, expected_adds)

    def test_signed_inactive_claimant_releases_checkpoint_for_remaining_array_repairs(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "same-md"
        self._fallback_devices()
        self.assertFalse(reclaim.finish(self.state, self.active_fn, self.save, self.headroom))
        self._assert_retired()
        self.assertEqual(self.receipts[-1]["drives"][1]["status"], "online")
        self.evacuate.assert_called_once()
        self.headroom.assert_called()

    def test_write_fault_during_slot_add_falls_back_without_adding_the_slice_again(self):
        self._release()
        self.assertTrue(self._prepare())
        self._fallback_devices()
        def fail_claimant(_):
            self.active.remove("/dev/loop1p2")
            self.live["degraded"] = 1
        self.idle.side_effect = fail_claimant
        self.assertFalse(reclaim.finish(self.state, self.active_fn, self.save, self.headroom))
        self._assert_retired(expected_adds=1)
        self.assertEqual(self.sigs["/dev/loop1p2"], "same-md")
        self.evacuate.assert_called_once()

    def test_headroom_refusal_preserves_registered_data(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "same-md"
        self._fallback_devices()
        self.headroom.side_effect = ops.TranscendSysError("insufficient room")
        with self.assertRaisesRegex(ops.TranscendSysError, "insufficient room"):
            reclaim.finish(self.state, self.active_fn, self.save, self.headroom)
        self.evacuate.assert_not_called()
        self.rebuild.assert_not_called()
        self.assertIn("pending_reclaim", self.receipts[-1])

    def test_sigkill_after_fallback_evacuation_reuses_the_remaining_btrfs_devices(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "same-md"
        self._fallback_devices()
        evacuate = self.evacuate.side_effect
        def interrupt(*args, **kw):
            evacuate(*args, **kw)
            raise KeyboardInterrupt
        self.evacuate.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            reclaim.finish(self.state, self.active_fn, self.save, self.headroom)
        self.state = deepcopy(self.receipts[-1])
        original = self.devices.return_value
        self.devices.return_value = [(7, "/dev/md/unrelated")]
        with self.assertRaises(ops.TranscendSysError):
            reclaim.finish(self.state, self.active_fn, self.save, self.headroom)
        self.assertIn("fallback", self.state["pending_reclaim"])
        self.rebuild.assert_not_called()
        self.devices.return_value = original
        self.assertFalse(reclaim.finish(self.state, self.active_fn, self.save, self.headroom))
        self._assert_retired()
        self.evacuate.assert_called_once()
        self.rebuild.assert_called_once()

    def test_cold_boot_uses_only_signed_survivor_when_claimant_drive_is_detached(self):
        self._release()
        self.assertTrue(self._prepare())
        drive = self.state["drives"][1]
        drive["path"] += "#detached-d1"
        for part in drive["partitions"]:
            part["part_path"] += "#detached-d1"
        for zone in self.state["zones"]:
            for member in zone["members"]:
                if member["drive_id"] == "d1":
                    member["part_path"] += "#detached-d1"
        del self.guids["d1"]
        self.assertEqual(reclaim.boot_parts(self.state, self.zone), ["/dev/loop3p2"])
        self._fallback_devices()
        self.assertFalse(reclaim.finish(self.state, self.active_fn, self.save, self.headroom))
        self._assert_retired()
        self.add.assert_not_called()

    def test_rebind_distinguishes_a_missing_partition_from_an_occupied_foreign_slot(self):
        self._release()
        self.assertTrue(self._prepare())
        rows = [{"type": "part", "path": p["part_path"], "pkname": d["path"],
                 "partlabel": f"{self.state['pool']}_{d['drive_id']}_p{p['part_num']}"}
                for d in self.state["drives"] if d["status"] == "online"
                for p in d["partitions"] if p["part_path"] != "/dev/loop1p2"]
        with patch.object(rebind, "_partition_inventory", return_value=rows):
            missing = deepcopy(self.state)
            rebind.refresh_device_paths(missing, True)
            self.assertEqual(missing["drives"][1]["path"], "/dev/loop1")
            self.assertEqual(missing["drives"][1]["partitions"][1]["part_path"], "/dev/loop1p2#detached-d1")
            rows.append({"type": "part", "path": "/dev/loop1p2", "pkname": "/dev/loop1", "partlabel": "foreign"})
            before = deepcopy(self.state)
            with self.assertRaises(ops.TranscendSysError):
                rebind.refresh_device_paths(self.state, True)
            self.assertEqual(self.state, before)

    def test_future_allocations_leave_failed_slice_and_partition_table_untouched(self):
        self._release()
        self.part["reclaim_failed"] = True
        drive = self.state["drives"][1]
        start, width = self.part["start_byte"], self.part["span_bytes"]
        before = deepcopy(drive)
        with (patch.object(ops, "delete_gpt_partition") as delete,
              patch.object(ops, "append_gpt_partition") as append):
            for offset, length in ((start, width), (start + width // 2, width)):
                with self.subTest(offset=offset), self.assertRaises(ops.TranscendSysError):
                    ops._ensure_tail_partition(drive, offset, length, self.state["pool"])
            self.assertEqual(drive, before)
            delete.assert_not_called()
            append.assert_not_called()

    def test_new_drive_planning_excludes_failed_extent_from_new_zones_and_tails(self):
        self._release()
        self.part["reclaim_failed"] = True
        self.state["zones"].remove(self.zone)
        with patch.object(ops, "_drive_present", return_value=True):
            zones, tails = ops._plan_tail_unlocks(self.state, "d4", self.state["drives"][3]["size_bytes"])
        lo, span = self.part["start_byte"], self.part["span_bytes"]
        def overlaps(record):
            return record["start_byte"] < lo + span and lo < record["start_byte"] + record["span_bytes"]
        self.assertTrue(any(overlaps(z) and "d3" in z["member_ids"] for z in zones))
        self.assertFalse(any(overlaps(z) and "d1" in z["member_ids"] for z in zones))
        self.assertFalse(any(overlaps(t) and t["drive_id"] == "d1" for t in tails))

    def test_public_reprotect_continues_work_on_other_degraded_zones(self):
        self._release()
        self.assertTrue(self._prepare())
        self.sigs["/dev/loop1p2"] = "same-md"
        self._fallback_devices()
        def degraded(state):
            return self.survivors, {z["zone_idx"] for z in state["zones"]}
        with (patch.object(ops, "pool_lock", return_value=nullcontext()),
              patch.object(ops, "_load_operational_state", return_value=self.state),
              patch.object(ops, "_is_mounted", return_value=True),
              patch.object(ops, "_active_md_members", self.active_fn),
              patch.object(ops, "_surviving_ids_and_degraded", side_effect=degraded),
              patch.object(ops, "_check_shrink_headroom", self.headroom),
              patch.object(ops, "_apply_reprotect_zones") as repair,
              patch.object(ops, "save_state", side_effect=lambda *_: self.save()),
              patch.object(ops, "cmd_status", return_value={"state": "PROTECTED"})):
            ops.cmd_reprotect(pool=self.state["pool"], state_dir="/tmp", loop_only=True)
        self._assert_retired()
        self.assertEqual(repair.call_args.kwargs["target_idxs"], {0})
        self.assertIn("d1", repair.call_args.kwargs["surviving_ids"])

    def test_monitor_resumes_only_a_missing_zone_from_its_own_persisted_fallback(self):
        recovered = {"degraded_zones": 0, "missing_zones": 0, "mounted": True}
        for missing_idx, expected in ((4, "auto_reprotected"), (3, "alert_only")):
            with self.subTest(missing_idx=missing_idx):
                health = dict(recovered, missing_zones=1,
                              pending_reclaim={"zone_idx": 4, "fallback": {"phase": "evacuate"}},
                              zones=[{"zone_idx": missing_idx, "sync_action": "missing"}])
                with (patch.object(ops, "cmd_status", return_value=health),
                      patch.object(ops, "cmd_reprotect", return_value=dict(recovered)) as retry):
                    result = ops.cmd_monitor(pool=self.state["pool"], state_dir="/tmp", loop_only=True)
                self.assertEqual(result["action"], expected)
                self.assertEqual(retry.call_count, int(missing_idx == 4))

    def test_status_and_headroom_exclude_quarantined_capacity(self):
        self._release()
        self.part["reclaim_failed"] = True
        self.state["unprotected_tails"].clear()
        self.state["zones"].remove(self.zone)
        lower = self.state["zones"][0]
        lower["members"] = [m for m in lower["members"] if m["drive_id"] in self.survivors]
        lower["raid_devices"] = 3
        lower["usable_bytes"] = ops.compute_zone_usable(lower["span_bytes"], "raid5", 3)
        expected = ops.compute_zone_usable(lower["span_bytes"], "raid1", 2)
        usage = {"used_bytes": 1 << 20, "device_size_bytes": lower["usable_bytes"], "free_est_bytes": 0}
        with (patch.object(ops, "_load_operational_state", return_value=self.state),
              patch.object(ops, "_drive_present", return_value=True),
              patch.object(ops, "_collect_zone_views", return_value=([], 0, 0)),
              patch.object(ops, "_is_mounted", return_value=True), patch.object(ops, "btrfs_usage", return_value=usage),
              patch.object(rebind, "_partition_inventory", return_value=[])):  # os.close is a mock here, so a real lsblk would never end
            result = ops.cmd_status(pool=self.state["pool"], state_dir="/tmp", loop_only=True)
            with self.assertRaisesRegex(ops.TranscendSysError, "headroom"):
                ops._check_shrink_headroom(pool=self.state["pool"], state=self.state, surviving_ids=self.survivors,
                                           mountpoint=self.state["mountpoint"], margin=0.9, emptied={lower["zone_idx"]})
        self.assertEqual(result["quarantined_bytes"], self.part["span_bytes"])
        self.assertEqual([(p["drive_id"], p["part_num"]) for p in result["quarantined_slices"]], [("d1", 2)])
        self.assertEqual(result["unprotected_tail_bytes"], 0)
        self.assertTrue(result["survivability"])
        for loss in result["survivability"]:
            self.assertEqual(loss["post_reprotect_usable_bytes"], expected)
            self.assertFalse(loss["can_auto_reprotect"])

    def _ddr_zone(self):
        self.state["redundancy"] = "ddr"
        self.zone.update(raid_level="raid6", raid_devices=4)
        self.live.update(level="raid6", raid_disks=4)
        for number in (4, 5):
            did, path = f"d{number}", f"/dev/loop{number}"
            drive = deepcopy(self.state["drives"][3])
            drive.update(drive_id=did, path=path)
            for part in drive["partitions"]:
                part["part_path"] = f"{path}p{part['part_num']}"
            self.state["drives"].append(drive)
            self.zone["members"].append({"drive_id": did, "part_num": 2, "part_path": path + "p2"})
            self.guids[did] = "guid-" + did
            self.sigs[path + "p2"] = "same-md"
            self.active.add(path + "p2")
            self.survivors.add(did)
        self._release()
        self.assertTrue(self._prepare())

    def _another_loss(self, slots, later):
        """d4 drops out of the zone, before the repair is started again or while md fills the slice of d1. md says which slots are in sync."""
        self._ddr_zone()
        self._fallback_devices()
        def drops_out(*_):
            self.active.remove("/dev/loop4p2")
            self.live["degraded"] = 1
        if later:
            self.idle.side_effect = drops_out
        else:
            self.active.add("/dev/loop1p2")
            self.sigs["/dev/loop1p2"] = "same-md"
            drops_out()
        with patch.object(reclaim.quarantine, "_sync_slots", return_value=slots) as filled:
            ended = reclaim.finish(self.state, self.active_fn, self.save, self.headroom)
        filled.assert_called_once_with("/dev/md126", {"/dev/loop1p2"}, 4)
        self.assertEqual(self.add.call_count, later)
        self.assertNotIn("pending_reclaim", self.receipts[-1])
        self.assertEqual(self.receipts[-1], self.state)
        return ended

    def test_a_slice_that_md_has_filled_ends_this_repair_also_when_another_drive_has_dropped_out(self):
        """That one is a loss of its own: replace takes its own disk or another one for it, or the zone is built again. Before, only the drive that had been lost first could be
        replaced, and with single redundancy that was refused as well."""
        self.assertTrue(self._another_loss({1}, later=False))
        self.assertEqual({m["drive_id"] for m in self.zone["members"]}, {"d1", "d3", "d4", "d5"})
        self.assertEqual((self.part["zone_idx"], self.part.get("released_partuuid"), self.part.get("reclaim_failed")), (1, None, None))
        self.evacuate.assert_not_called()

    def test_it_does_too_when_that_happens_while_md_fills_the_slice(self):
        self.assertTrue(self._another_loss({1}, later=True))
        self.evacuate.assert_not_called()

    def test_a_slice_that_is_not_filled_does_not_end_it(self):
        self.assertFalse(self._another_loss(set(), later=False))
        self.evacuate.assert_called_once()

    def test_ddr_second_loss_preserves_the_still_blank_claimant_as_one_available_tail(self):
        self._ddr_zone()
        self.claim.reset_mock()
        failed = next(m for m in self.zone["members"] if m["drive_id"] == "d4")
        self.active.remove(failed["part_path"])
        failed["part_path"] += "#detached-d4"
        self.live["degraded"] = 2
        self._fallback_devices()
        self.assertFalse(reclaim.finish(self.state, self.active_fn, self.save, self.headroom))
        self.assertTrue(self.state["drives"][4]["partitions"][1]["reclaim_failed"])
        self.claim.assert_called_once_with("/dev/loop1p2", removal.os.O_RDONLY | removal.os.O_EXCL)
        self.assertFalse(self.part.get("reclaim_failed"))
        self.assertNotIn("released_partuuid", self.part)
        for _ in range(2):
            removal.account_free_partitions(self.state)
        tails = [(t["drive_id"], t.get("part_num"), t["span_bytes"]) for t in self.state["unprotected_tails"]]
        self.assertEqual(tails.count(("d1", 2, self.part["span_bytes"])), 1)
        self.assertFalse(any(did == "d4" and num == 2 for did, num, _ in tails))
        self.add.assert_not_called()
