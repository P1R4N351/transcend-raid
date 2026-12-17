"""A returning removal target is retired separately from a planned, genuinely free partition."""
from copy import deepcopy
from unittest.mock import patch

from test_removed_slice_capacity import ReleasedPartitionFixture
import transcend_ops as ops
import transcend_reclaim as reclaim
import transcend_remove_resume as removal


class ExcludedRemovalTargetTests(ReleasedPartitionFixture):
    def _legacy_conflict(self):
        self._release()
        self.state["btrfs_uuid"] = "fsid-1"
        self.state["drives"][1]["status"] = "failed"
        self.part.update(partuuid="guid-d1", recovery_name={
            "fsid": "fsid-1", "devid": 19, "zone_idx": self.zone["zone_idx"],
            "part_num": self.part["part_num"], "md_uuid": "old-md", "recovery_uuid": "recovered-md",
            "parts": {"d1": "guid-d1", "d2": "guid-d2", "d3": "guid-d3"},
        })

    def test_survivor_rebuild_never_grants_claim_on_excluded_signed_target(self):
        self._legacy_conflict()
        pending = {"drive_id": "d1", "parts": {"d1": "guid-d1"}, "new_uuid": "unused-planned-md",
                   "recovery_uuid": "recovered-md", "recovery_member_ids": ["d2", "d3"]}
        receipt = deepcopy(self.part["recovery_name"])
        removal.remember_released_slice(self.state, self.zone, pending)
        self.assertTrue(self.part["reclaim_failed"])
        self.assertNotIn("released_partuuid", self.part)
        self.assertNotIn("released_md_uuid", self.part)
        self.assertEqual(self.part["recovery_name"], receipt)
        self.assertFalse(self._prepare())
        self.add.assert_not_called()

    def test_legacy_conflict_is_retired_on_reload_without_accessing_media(self):
        self._legacy_conflict()
        self.assertTrue(self.state["unprotected_tails"])
        self.sigs[self.part["part_path"]] = "unrelated-md"
        for _ in range(2):
            removal.account_free_partitions(self.state)
        self.assertFalse(self.state["unprotected_tails"])
        self.assertTrue(self.part["reclaim_failed"])
        self.assertNotIn("released_md_uuid", self.part)
        self.assertFalse(self._prepare())
        removal._member_md.assert_not_called()
        self.claim.assert_not_called()
        self.assertEqual(self.sigs[self.part["part_path"]], "unrelated-md")

    def test_unmatched_legacy_receipt_never_authorizes_foreign_partition(self):
        self._legacy_conflict()
        saved = deepcopy(self.state)
        for key, wrong in (("fsid", "other-fs"), ("part_num", 8), ("md_uuid", ""),
                           ("recovery_uuid", "same-md"), ("parts", {"d1": "wrong-guid"})):
            with self.subTest(key=key):
                self.state = deepcopy(saved)
                p = self.state["drives"][1]["partitions"][1]
                p["recovery_name"][key] = wrong
                removal.account_free_partitions(self.state)
                self.assertNotIn("reclaim_failed", p)
                self.sigs[p["part_path"]] = "foreign-md"
                with self.assertRaises(ops.TranscendSysError):
                    reclaim.prepare(self.state, self.zone, self.survivors, self.active_fn, self.save)
                self.add.assert_not_called()

    def test_failed_present_drive_with_no_member_is_not_a_survivor(self):
        self._legacy_conflict()
        self.state["drives"][1]["status"] = "failed"
        for zone in self.state["zones"]:
            zone["members"] = [m for m in zone["members"] if m["drive_id"] != "d1"]
        with patch.object(ops, "_drive_present", return_value=True), \
                patch.object(ops, "read_md_state", return_value={"present": True, "degraded": 0}), \
                patch.object(ops, "_active_md_members", return_value={
                    m["part_path"] for z in self.state["zones"] for m in z["members"]}):
            survivors, _ = ops._surviving_ids_and_degraded(self.state)
        self.assertNotIn("d1", survivors)
        self.assertIn("d0", survivors)

    def test_intentional_release_keeps_blank_authenticated_capacity(self):
        self._release()
        self.assertEqual(self.part["released_md_uuid"], "same-md")
        self.assertEqual(self.part["released_partuuid"], "guid-d1")
        self.assertTrue(self._prepare())
        self.claim.assert_called_once()


    def test_bound_retirement_never_uses_leftover_release_to_claim_a_blank(self):
        self._release()
        self.part["reclaim_failed"] = True
        self.assertFalse(self._prepare())
        self.claim.assert_not_called()
        self.add.assert_not_called()

    def test_online_drive_retains_a_genuine_blank_release(self):
        self._legacy_conflict()
        self.state["drives"][1]["status"] = "online"
        removal.account_free_partitions(self.state)
        self.assertEqual(self.part["released_md_uuid"], "same-md")
        self.assertTrue(self._prepare())
