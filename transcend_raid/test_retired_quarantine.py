"""Mounted replay of an excluded MD component after its original zone is retired."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from test_btrfs_missing_devices import FSID, mounted_kernel

import transcend_retired as retired
import transcend_sys as storage


class RetiredReplayTests(TestCase):
    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.sys = Path(self.mocks.enter_context(TemporaryDirectory()))
        self.mocks.enter_context(patch.object(storage, "BTRFS_SYSFS", self.sys))
        self.mocks.enter_context(patch.object(retired, "MD_SYSFS", self.sys))
        self.rec = {"zone_idx": 4, "part_num": 5, "parts": {"d1": "guid-1"}, "md_uuid": "old"}
        self.path = "/dev/loop11p5"
        self.part = {"part_num": 5, "part_path": self.path, "zone_idx": None, "reclaim_failed": True,
                     "quarantine_cleanup": self.rec}
        self.zone = {"zone_idx": 0, "md_path": "/dev/md100", "members": [{"drive_id": "d1", "part_num": 1}]}
        self.state = {"mountpoint": "/mnt/test", "pool": "trtest", "btrfs_uuid": FSID,
                      "drives": [{"drive_id": "d1", "partitions": [self.part]}], "zones": [self.zone]}
        self.info = self.sys / FSID / "devinfo/9"
        self.info.mkdir(parents=True)
        (self.info / "missing").write_text("0")
        self.fsid = self.mock(retired.removal, "_mounted_fsid", return_value=FSID)
        self.mock(retired.removal, "_verify_recovery_fs_idle")
        self.kernel = mounted_kernel(self, FSID, [(9, "/dev/md100")])
        self.devices = self.mock(retired.removal, "btrfs_device_list", return_value=[(9, "/dev/md100")])
        self.uuid = self.mock(retired.removal, "array_uuid", return_value="new")
        self.guid = self.mock(retired.removal, "_partition_id", return_value="guid-1")
        self.md = self.mock(retired.removal, "_member_md", return_value="old")
        self.holders = {self.path: set(), "/dev/md127": set()}
        self.mock(retired.quarantine, "_holders", side_effect=lambda path: self.holders[path])
        self.clear = self.mock(retired.quarantine, "_clear", return_value=True)
        self.stop = self.mock(retired, "run_cmd", side_effect=self.stop_parked)

    def mock(self, obj, attr, **kwargs):
        return self.mocks.enter_context(patch.object(obj, attr, **kwargs))

    def stop_parked(self, args, **_):
        self.assertEqual(args, ["mdadm", "--stop", "/dev/md127"])
        self.holders[self.path].clear()
        return Mock(returncode=0)

    def test_displaced_md_path_must_be_the_device_registered_at_mount(self):
        self.devices.return_value = [(9, "/dev/md101")]
        self.kernel.set_roster(FSID, [(9, "/dev/md101")])
        self.assertIsNone(retired._mounted_members(self.state))
        self.assertEqual(retired._mounted_members(self.state, {0: "/dev/md101"}), {9: ("/dev/md101", "new")})
        self.assertIsNone(retired._mounted_members(self.state, {0: "/dev/md102"}))

    def test_legacy_inactive_name_uses_the_mount_when_devinfo_is_absent(self):
        self.info.parent.rename(self.sys / "hidden-devinfo")
        self.assertEqual(retired._mounted_members(self.state), {9: ("/dev/md100", "new")})
        self.assertEqual(self.kernel.info_calls, 2)
        self.kernel.missing.add(9)
        self.assertIsNone(retired._mounted_members(self.state))
        self.stop.assert_not_called()
        self.clear.assert_not_called()

    def test_evacuated_journal_owner_can_be_absent_from_exact_remaining_roster(self):
        self.state["zones"].append({"zone_idx": 3, "md_path": "/dev/md103"})
        self.devices.return_value = [(9, "/dev/md101")]
        self.kernel.set_roster(FSID, [(9, "/dev/md101")])
        actual = {0: "/dev/md101"}
        journal = {"zone_idx": 3, "remaining": {"0": 9}, "fsid": FSID}
        for key, payload in (("pending_remove", journal), ("pending_reclaim", {"zone_idx": 3, "fallback": journal})):
            with self.subTest(key=key), patch.dict(self.state, {key: payload}):
                self.assertEqual(retired._mounted_members(self.state, actual), {9: ("/dev/md101", "new")})
                for change in ({"zone_idx": 4}, {"zone_idx": 0}, {"remaining": {"0": 11}},
                               {"remaining": {}}, {"remaining": {"0": 9, "3": 7}}, {"fsid": "foreign"}):
                    with self.subTest(change=change), patch.dict(journal, change):
                        self.assertIsNone(retired._mounted_members(self.state, actual))
                self.assertIsNone(retired._mounted_members(self.state, {0: "/dev/md102"}))
                self.assertIsNone(retired._mounted_members(self.state, {**actual, 3: "/dev/md444"}))
                with patch.object(retired.removal, "btrfs_device_list", return_value=[(9, "/dev/md101"), (7, "/dev/md222")]):
                    self.assertIsNone(retired._mounted_members(self.state, actual))
                self.kernel.missing.add(9)
                self.assertIsNone(retired._mounted_members(self.state, actual))
                self.kernel.missing.discard(9)
        self.assertIsNone(retired._mounted_members(self.state, actual))

    def test_legacy_removed_zone_deferred_write_retries_until_verified_blank(self):
        self.clear.side_effect = (False, True)
        retired.replay_retired(self.state)
        self.assertIn("quarantine_cleanup", self.part)
        retired.replay_retired(self.state)
        retired.replay_retired(self.state)
        self.assertNotIn("quarantine_cleanup", self.part)
        self.assertEqual(self.clear.call_count, 2)
        self.stop.assert_not_called()

    def test_rebuilt_zone_reuses_devid_only_on_committed_recovery_uuid_and_path(self):
        self.zone["zone_idx"] = 4
        self.rec["evacuated"] = {"fsid": FSID, "devid": 9, "recovery_uuid": "elsewhere"}
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.rec["evacuated"]["recovery_uuid"] = "new"
        self.rec["evacuated"]["fsid"] = "foreign"
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.rec["evacuated"]["fsid"] = FSID
        retired.replay_retired(self.state)
        self.clear.assert_called_once()

    def test_removed_zone_devid_reused_by_another_enrolled_array(self):
        self.rec["evacuated"] = {"fsid": FSID, "devid": 9, "recovery_uuid": None}
        self.zone["zone_idx"] = 0
        self.uuid.return_value = "old"
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.uuid.return_value = "new-zone-zero"
        self.devices.return_value = [(9, "/dev/md500")]
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.devices.return_value = [(9, self.zone["md_path"])]
        retired.replay_retired(self.state)
        self.clear.assert_called_once()

    def test_same_zone_legacy_receipt_requires_different_live_md_uuid(self):
        self.zone["zone_idx"] = 4
        self.uuid.return_value = "old"
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.uuid.return_value = "new"
        retired.replay_retired(self.state)
        self.clear.assert_called_once()

    def test_incomplete_mount_or_disk_identity_never_authorizes_clear(self):
        self.fsid.return_value = "foreign"
        retired.replay_retired(self.state)
        self.fsid.return_value = FSID
        self.kernel.missing.add(9)
        retired.replay_retired(self.state)
        self.kernel.missing.discard(9)
        self.devices.return_value = [(9, "/dev/md444")]
        retired.replay_retired(self.state)
        self.devices.return_value = [(9, "/dev/md100")]
        self.guid.return_value = "foreign"
        retired.replay_retired(self.state)
        self.clear.assert_not_called()
        self.stop.assert_not_called()
        self.guid.return_value = "guid-1"
        retired.replay_retired(self.state)
        self.clear.assert_called_once()

    def test_parked_verified_sole_component_only(self):
        self.holders[self.path].add("md127")
        md = self.sys / "md127"
        (md / "slaves").mkdir(parents=True)
        (md / "slaves/loop11p5").touch()
        (md / "md").mkdir()
        status = md / "md/array_state"
        status.write_text("active")
        retired.replay_retired(self.state)
        status.write_text("inactive")
        self.md.return_value = "foreign"
        retired.replay_retired(self.state)
        self.md.return_value = "old"
        self.holders["/dev/md127"].add("dm-2")
        retired.replay_retired(self.state)
        self.holders["/dev/md127"].clear()
        unrelated = md / "slaves/loop12p5"
        unrelated.touch()
        retired.replay_retired(self.state)
        self.stop.assert_not_called()
        self.clear.assert_not_called()
        unrelated.unlink()
        retired.replay_retired(self.state)
        self.stop.assert_called_once()
        self.clear.assert_called_once()

    def test_retirement_persisted_with_evacuated_device_and_recovery_identity(self):
        zone = dict(self.zone, zone_idx=4)
        receipt = dict(self.rec, devid=9, fallback={"fsid": FSID, "recovery_uuid": "new"})
        retired.remember_evacuated(self.state, zone, receipt)
        self.assertEqual(self.rec["evacuated"], {"fsid": FSID, "devid": 9, "recovery_uuid": "new"})
