"""Resume after Btrfs accepted the recovery array but one of its members then failed."""
from contextlib import ExitStack
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_quarantine as quarantine
import transcend_reclaim as reclaim
import transcend_reclaim_replace as replacement
import transcend_remove as removing
import transcend_remove_resume as removal
from test_pending_remove_drive_failure import _make_state
from transcend_sys import TranscendSysError


class RegisteredRecoveryTests(TestCase):
    def setUp(self):
        self.state = _make_state("trtest44", {})
        del self.state["pending_remove"]
        self.zone = self.state["zones"][1]
        self.zone["members"] = self.zone["members"][1:]
        # Existing fallback retained two members of an original three-wide RAID5.
        self.members = self.zone["members"]
        self.paths = [m["part_path"] for m in self.members]
        self.parts = {did: "guid-" + did for did in ("d1", "d2", "d3")}
        self.fallback = {"phase": "evacuate", "fsid": "fsid-1", "uuid": "original",
                         "parts": self.parts, "remaining": {"0": 11}, "zone_idx": 1,
                         "quarantined": {"d1": 2}, "recovery_uuid": "rebuilt",
                         "recovery_member_ids": ["d2", "d3"]}
        self.state["pending_reclaim"] = {"drive_id": "d1", "devid": 12, "zone_idx": 1, "parts": self.parts,
                                         "md_uuid": "original", "fallback": self.fallback}
        self.live = {"present": True, "level": "raid1", "raid_disks": 2, "sync_action": "idle",
                     "degraded": 1, "real_dev": "/dev/md126"}
        self.signs = dict.fromkeys(self.paths, "rebuilt")
        self.guids = self.parts.copy()
        self.active = Mock(return_value={self.paths[0]})
        self.slots = Mock(return_value={0})
        self.save = Mock()
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        def mock(mod, name, **kw):
            return self.mocks.enter_context(patch.object(mod, name, **kw))
        for mod in (reclaim, removing):
            mock(mod, "read_md_state", return_value=self.live)
        self.uuid = mock(removal, "array_uuid", return_value="rebuilt")
        self.mount = mock(removal, "_mounted_fsid", return_value="fsid-1")
        self.devices = mock(removal, "btrfs_device_list", return_value=[
            (11, self.state["zones"][0]["md_path"]), (13, self.zone["md_path"])])
        mock(removal, "_partition_id", side_effect=lambda _, m: self.guids[m["drive_id"]])
        mock(removal, "_member_md", side_effect=self.signs.get)
        mock(quarantine, "_sync_slots", side_effect=self.slots)
        self.holders = mock(quarantine, "_holders", return_value=set())
        self.rebuild = mock(removal, "_reconcile_evacuated_zone")
        self.evict = mock(reclaim, "quarantine_members")

    def finish(self):
        return reclaim.finish(self.state, self.active, self.save)

    def test_one_lost_slot_after_registration_commits_known_degraded_layout(self):
        with self.assertRaisesRegex(TranscendSysError, "run reprotect"):
            replacement.restore_for_replace(self.state, "d3", self.active, True)
        self.assertFalse(self.finish())
        self.assertNotIn("pending_reclaim", self.state)
        rebuilt = self.state["zones"][1]
        self.assertEqual((rebuilt["raid_level"], rebuilt["raid_devices"]), ("raid1", 2))
        self.assertEqual(rebuilt["members"], self.members)
        self.assertEqual(rebuilt["real_dev"], self.live["real_dev"])
        self.save.assert_called_once()
        self.rebuild.assert_not_called()
        self.evict.assert_not_called()

    def test_detached_member_is_preserved_in_the_registered_roster(self):
        self.members[-1]["part_path"] += "#detached-d3"
        del self.signs[self.paths[-1]]
        self.assertFalse(self.finish())
        self.assertEqual(self.state["zones"][1]["members"][-1], self.members[-1])
        self.assertEqual(self.state["zones"][1]["raid_devices"], 2)
        self.holders.assert_not_called()
        self.rebuild.assert_not_called()

    def test_reregistered_device_during_recovery_keeps_the_checkpoint(self):
        with patch.object(reclaim, "_registered_id", side_effect=[13, 14]):
            self.assert_preserved()

    def test_ambiguous_or_foreign_evidence_preserves_the_checkpoint(self):
        changes = [
            (self.live, "level", "raid5"), (self.live, "raid_disks", 3),
            (self.live, "degraded", 2), (self.live, "sync_action", "recover"),
            (self.signs, self.paths[0], None), (self.signs, self.paths[1], "foreign"),
            (self.guids, "d2", "foreign-guid"), (self.guids, "d3", "foreign-guid"),
            (self.fallback, "recovery_member_ids", ["d2", "d2", "d3"]),
            (self.state, "btrfs_uuid", "foreign-fsid"),
        ]
        for table, key, value in changes:
            with self.subTest(key=key, value=value), patch.dict(table, {key: value}):
                self.assert_preserved()
        for probe, answer in ((self.slots, set()), (self.active, {"/dev/foreign"}),
                              (self.uuid, "unknown"), (self.holders, {"md999"}),
                              (self.devices, [(98, self.state["zones"][0]["md_path"]), (13, self.zone["md_path"])])):
            original = probe.return_value
            try:
                with self.subTest(answer=answer):
                    probe.return_value = answer
                    self.assert_preserved()
            finally:
                probe.return_value = original

    def assert_preserved(self):
        before = deepcopy(self.state)
        with self.assertRaises(TranscendSysError):
            self.finish()
        self.assertEqual(self.state, before)
        self.save.assert_not_called()
        self.rebuild.assert_not_called()
        self.evict.assert_not_called()
