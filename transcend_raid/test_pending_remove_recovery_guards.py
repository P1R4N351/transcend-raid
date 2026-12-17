"""Public pending-remove recovery must prove identities and persist its intent before storage writes."""
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import test_pending_remove_drive_failure as fixtures
import transcend_ops as ops
import transcend_remove_resume as removal
from transcend_sys import TranscendSysError


class SimulatedPowerCut(Exception):
    pass


class RecoveryGuardTests(TestCase):
    def reprotect(self, f, state_dir="/mock"):
        return ops.cmd_reprotect(pool=f.pool, state_dir=state_dir, loop_only=True)

    def assert_journal_retained(self, f, before):
        self.assertEqual(f.state["pending_remove"], before)
        self.assertFalse(f.zeroed)

    def test_registered_original_uuid_is_adopted_without_storage_writes(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), fixtures.PendingFixture(dead_id="d1", registered=True) as f:
                if legacy:
                    del f.state["pending_remove"]["parts"]
                saved = deepcopy(f.state["zones"][1])
                self.reprotect(f)
                actual = next(z for z in f.state["zones"] if z["zone_idx"] == saved["zone_idx"])
                self.assertEqual(actual["members"], saved["members"])
                self.assertEqual((actual["raid_level"], actual["raid_devices"]), ("raid5", 3))
                self.assertNotIn("pending_remove", f.state)
                self.assertEqual(f.cmds, [])

    def test_registered_foreign_uuid_is_not_adopted_even_when_original_geometry_matches(self):
        with fixtures.PendingFixture(dead_id="d1", registered=True, z1_uuid="different-array") as f:
            before = deepcopy(f.state["pending_remove"])
            read_state = f._md_state
            def matching_geometry(path):
                live = read_state(path)
                if path == f.state["zones"][1]["md_path"]:
                    live.update(level="raid5", raid_disks=3, degraded=1)
                return live
            with patch.object(removal, "read_md_state", side_effect=matching_geometry):
                with self.assertRaises(TranscendSysError):
                    self.reprotect(f)
            self.assert_journal_retained(f, before)
            self.assertEqual(f.cmds, [])

    def test_registered_original_uuid_alone_cannot_override_changed_level_or_width(self):
        with fixtures.PendingFixture(dead_id="d1", registered=True) as f:
            before = deepcopy(f.state["pending_remove"])
            read_state = f._md_state
            def swapped_geometry(path):
                live = read_state(path)
                if path == f.state["zones"][1]["md_path"]:
                    live.update(level="raid1", raid_disks=2)
                return live
            with patch.object(removal, "read_md_state", side_effect=swapped_geometry):
                with self.assertRaises(TranscendSysError):
                    self.reprotect(f)
            self.assert_journal_retained(f, before)
            self.assertEqual(f.cmds, [])

    def test_stop_requires_the_journaled_md_uuid_and_only_enrolled_active_members(self):
        for failure in ("foreign UUID", "foreign member"):
            with self.subTest(failure=failure), fixtures.PendingFixture(dead_id="d1", registered=False) as f:
                before = deepcopy(f.state["pending_remove"])
                if failure == "foreign UUID":
                    f.live_z1_uuid = "foreign"
                else:
                    f.sigs["/dev/loop99p2"] = "old-md"
                with self.assertRaises(TranscendSysError):
                    self.reprotect(f)
                self.assert_journal_retained(f, before)
                self.assertEqual(f.cmds, [])

    def test_each_zero_rechecks_partition_guid_and_md_signature_after_the_inventory(self):
        for failure in ("gpt", "md"):
            with self.subTest(failure=failure), fixtures.PendingFixture(dead_id="d1", registered=False) as f:
                before = deepcopy(f.state["pending_remove"])
                target = "/dev/loop2p2"
                probes = []
                def read(path):
                    value = f.sigs.get(path)
                    if path == "/dev/loop3p2" and not f.live_z1_present and not f.zeroed and not probes:
                        # The final inventory just measured both surviving members. Change the first before its wipe.
                        probes.append(path)
                        if failure == "gpt":
                            f.part_uuids["d2"] = "new-partition"
                        else:
                            f.sigs[target] = "new-md"
                    return value
                with patch.object(removal, "_member_md", side_effect=read):
                    with self.assertRaises(TranscendSysError):
                        self.reprotect(f)
                self.assertTrue(probes)
                self.assert_journal_retained(f, before)
                self.assertEqual([cmd[0] for cmd in f.cmds], ["stop"])

    def test_partial_guid_map_does_not_authorize_wiping_a_rebound_survivor(self):
        with fixtures.PendingFixture(dead_id="d1", registered=False) as f:
            del f.state["pending_remove"]["parts"]["d2"]
            f.part_uuids["d2"] = "rebound"
            before = deepcopy(f.state["pending_remove"])
            with self.assertRaises(TranscendSysError):
                self.reprotect(f)
            self.assert_journal_retained(f, before)
            self.assertEqual(f.cmds, [])

    def test_exclusive_filesystem_operation_blocks_stop_zero_create_and_journal_save(self):
        for operation in ("balance", "device replace"):
            with self.subTest(operation=operation), fixtures.PendingFixture(dead_id="d1", registered=False) as f:
                before = deepcopy(f.state["pending_remove"])
                attribute = "/sys/fs/btrfs/fsid-1/exclusive_operation"
                exists = removal.os.path.exists
                def read(path, *args, **kwargs):
                    self.assertEqual(path, attribute)
                    return StringIO(operation + "\n")
                with patch.object(removal.os.path, "exists", side_effect=lambda p: p == attribute or exists(p)), \
                     patch.object(removal, "open", side_effect=read, create=True) as read_op, \
                     patch.object(ops, "save_state") as save:
                    with self.assertRaisesRegex(TranscendSysError, "operation in progress"):
                        self.reprotect(f)
                    read_op.assert_called_once()
                    save.assert_not_called()
                self.assert_journal_retained(f, before)
                self.assertEqual(f.cmds, [])

    def test_create_uses_the_durable_checkpoint_and_reuses_it_after_interruption(self):
        save = ops.save_state
        with TemporaryDirectory() as directory, fixtures.PendingFixture(dead_id="d1", registered=False) as f:
            destination = Path(directory, f.pool + ".json")
            save(directory, f.pool, f.state)
            observed = []
            def create(path, level, members, *, md_uuid, **options):
                disk = json.loads(destination.read_text())["pending_remove"]
                self.assertEqual(disk["recovery_uuid"], md_uuid)
                self.assertEqual(disk["recovery_member_ids"], ["d2", "d3"])
                self.assertEqual(members, ["/dev/loop2p2", "/dev/loop3p2"])
                observed.append(md_uuid)
                if len(observed) == 1:
                    raise SimulatedPowerCut()
                return f._create_z1(path, level, members, md_uuid=md_uuid, **options)
            with patch.object(ops, "save_state", side_effect=save), patch.object(removal, "create_md_zone", side_effect=create):
                with self.assertRaises(SimulatedPowerCut):
                    self.reprotect(f, directory)
                f.state = json.loads(destination.read_text())
                self.reprotect(f, directory)
            self.assertEqual(len(observed), 2)
            self.assertEqual(observed[0], observed[1])
            self.assertNotIn("pending_remove", json.loads(destination.read_text()))


class MonitorRecoveryBoundsTests(TestCase):
    def check_monitor(self, missing, owner, expected_calls):
        zone_ids = (0, 1, 2)
        before = {"pool": "trtest44", "mounted": True, "degraded_zones": 1, "missing_zones": len(missing),
                  "pending_remove": {"drive_id": "d1", "zone_idx": owner},
                  "zones": [{"zone_idx": z, "sync_action": "missing" if z in missing else "idle"} for z in zone_ids]}
        after = dict(before, degraded_zones=0, missing_zones=0, pending_remove=None)
        with patch.object(ops, "cmd_status", return_value=before), patch.object(ops, "cmd_reprotect", return_value=after) as repair:
            result = ops.cmd_monitor(pool=before["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(repair.call_count, expected_calls)
        self.assertEqual(result["action"], "auto_reprotected" if expected_calls else "alert_only")

    def test_monitor_recovers_one_missing_journal_owner_only(self):
        self.check_monitor({1}, owner=1, expected_calls=1)
        self.check_monitor({1, 2}, owner=1, expected_calls=0)
        self.check_monitor({1}, owner=None, expected_calls=0)

    def test_monitor_leaves_a_missing_unrelated_zone_for_explicit_recovery(self):
        self.check_monitor({2}, owner=1, expected_calls=0)
