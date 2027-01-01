"""Independent guard regressions for the name reservation of a retired array."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import test_recovery_subset_name as support
import test_rebuild_alias_and_reprotect_slot as alias_support
import transcend_assemble as assemble
import transcend_rebuild_alias as alias
import transcend_remove_resume as removal
import transcend_retired as retired
import transcend_sys as system


class ParkedReservationTests(TestCase):
    def setUp(self):
        self.f = support.RecoverySubsetTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.checkpoint()

    def test_extra_map_column_cannot_authorize_a_stop(self):
        f = self.f
        f.map_file.write_text("md114 1.2 parked extra /dev/md/trtest_z3\n")
        f.assert_refusal_before_writes()

    def test_one_map_entry_and_a_link_naming_another_array_preserve_both(self):
        f = self.f
        f.manual_name("/dev/md222")
        f.assert_manual_refusal_preserves_checkpoint("/dev/md222")
        self.assertEqual(f.map_file.read_text(), "md114 1.2 parked /dev/md/trtest_z3\n")

    def test_registered_owner_rejects_release_even_with_a_complete_mounted_roster(self):
        f = self.f
        f.registered.append((7, f.zone["md_path"]))
        f.uuids[f.zone["md_path"]] = "unrelated-live-owner"
        f.kernel.set_roster(f.state["btrfs_uuid"], f.registered)
        info = f.root / f.state["btrfs_uuid"] / "devinfo/7"
        info.mkdir()
        (info / "missing").write_text("0")
        self.assertIsNotNone(retired._mounted_members(f.state, {}))
        f.assert_refusal_before_writes()

    def test_parked_uuid_cannot_equal_the_original_transaction_uuid(self):
        self.f.pending["uuid"] = self.f.records["md_uuid"]
        self.f.assert_refusal_before_writes()

    def test_matching_component_uuid_with_the_wrong_array_name_cannot_release(self):
        f = self.f
        f.mock(assemble, "run_cmd", return_value=SimpleNamespace(
            returncode=0, stdout="MD_NAME=host:other_z3\nMD_UUID=parked\n"))
        f.assert_refusal_before_writes()

    def test_retirement_and_owner_records_must_agree_on_the_survivor_gpt_identity(self):
        self.f.records["parts"]["d1"] = "other-incident"
        self.f.assert_refusal_before_writes()

    def test_vanished_expected_holder_is_a_failed_release_without_a_checkpoint(self):
        f = self.f
        f.holders[f.paths["d0"]].clear()
        part = dict(f.state["drives"][0]["partitions"][0], drive_id="d0")
        persist = Mock()
        self.assertTrue(retired._release_orphan(f.state, part, f.records, set()))
        self.assertFalse(retired._release_orphan(f.state, part, f.records, set(), expected_device="/dev/md114",
                                                before_stop=persist))
        persist.assert_not_called()
        self.assertEqual(f.writes, [])

    def test_registered_owner_never_releases_a_parked_name_on_a_stale_second_snapshot(self):
        f = self.f
        removal._prepare_blank_rebuild(f.state, f.zone, f.pending, {"d1": None, "d3": None}, registered=True)
        self.assertEqual(f.writes, [])
        self.assertTrue(f.map_file.exists())

    def test_partial_restart_releases_parked_name_after_verified_component_clear(self):
        f = alias_support.RebuildAliasTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.parked_precreate_fixture()
        path = str(f.parts[0])
        f.signatures_before_create[path] = f.owner["new_uuid"]
        original = removal.run_cmd
        clears = []
        def clear_or_read(command, **kwargs):
            if command[:2] == ["mdadm", "--zero-superblock"]:
                self.assertEqual(command[-1], path)
                f.stop_parked.assert_not_called()
                clears.append(path)
                f.signatures_before_create[path] = None
                return Mock(returncode=0)
            return original(command, **kwargs)
        with patch.object(removal, "run_cmd", side_effect=clear_or_read), patch.object(system, "MD_SYSFS", Path("/dev/null")):  # never the arrays of this machine
            with self.assertRaisesRegex(StopIteration, "replacement would now be created"):
                f.rebuild_parked_owner()
        self.assertEqual(clears, [path])
        f.stop_parked.assert_called_once()
        f.create.assert_called_once()


class KernelNameLifetimeTests(TestCase):
    def test_relative_udev_link_with_a_live_target_survives_stop(self):
        with TemporaryDirectory() as td, patch.object(system, "run_cmd") as command:
            target = Path(td, "md121")
            target.touch()
            name = Path(td, "canonical")
            name.symlink_to(target.name)
            system.stop_md_zone(str(name))
            command.assert_any_call(["mdadm", "--stop", str(target)])
            self.assertEqual(os.readlink(name), target.name)

    def test_reused_link_inode_with_different_ctime_is_preserved(self):
        with TemporaryDirectory() as td:
            target = Path(td, "md120")
            name = Path(td, "canonical")
            target.touch()
            name.symlink_to(target)
            after = os.lstat(name)
            earlier = SimpleNamespace(st_dev=after.st_dev, st_ino=after.st_ino, st_ctime_ns=after.st_ctime_ns - 1)
            system.remove_stopped_zone_link(str(name), (earlier, True))
            self.assertEqual(os.readlink(name), str(target))

    def test_disappearing_md_geometry_gives_a_retriable_domain_error(self):
        with patch.object(system.os.path, "exists", return_value=True), \
                patch("builtins.open", side_effect=FileNotFoundError("vanished sysfs")):
            with self.assertRaisesRegex(system.TranscendSysError, "incomplete or changed"):
                system.read_md_state("/dev/md120")
