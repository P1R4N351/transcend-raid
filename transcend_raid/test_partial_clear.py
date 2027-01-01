"""Planned removal interrupted between two real component-clearing operations."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import transcend_partial_clear as clear
import transcend_remove_resume as resume
import transcend_sys as sysops
from transcend_sys import TranscendSysError


class PartialClearTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.device = "/dev/md171"
        self.canonical = "/dev/md/trtestpartial_z4"
        self.paths = ["/dev/loop11p5", "/dev/loop12p5", "/dev/loop13p5"]
        self.members = [{"drive_id": f"d{i}", "part_num": 5, "part_path": path}
                        for i, path in enumerate(self.paths)]
        self.zone = {"zone_idx": 4, "md_path": self.canonical, "raid_level": "raid5",
                     "raid_devices": 3, "members": self.members}
        self.remaining = {"zone_idx": 0, "md_path": "/dev/md/trtestpartial_z0"}
        self.pending = {"zone_idx": 4, "phase": "clear", "uuid": "old",
                        "fsid": "original-fs", "remaining": {"0": 8},
                        "parts": {m["drive_id"]: "gpt-" + m["drive_id"] for m in self.members}}
        self.state = {"pool": "trtestpartial", "mountpoint": "/pool", "btrfs_uuid": "original-fs",
                      "drives": [{"path": p, "status": "online"} for p in self.paths],
                      "zones": [self.zone, self.remaining], "pending_remove": self.pending}
        self.signatures = dict.fromkeys(self.paths, "old")
        self.signatures[self.paths[0]] = None
        self.signed = set(self.paths[1:])
        self.holders = {p: {"md171"} if p in self.signed else set() for p in self.paths}
        self.holders[self.device] = set()
        self.kernel = Path(self.stack.enter_context(TemporaryDirectory()))
        self.disk = self.kernel / "md171"
        (self.disk / "md").mkdir(parents=True)
        (self.disk / "slaves").mkdir()
        for path in self.signed:
            (self.disk / "slaves" / Path(path).name).touch()
        self.array_state = self.disk / "md" / "array_state"
        self.array_state.write_text("inactive")
        self.live = {"present": True, "level": "raid5", "raid_disks": 3,
                     "degraded": 1, "sync_action": "idle"}
        self.map_target = None
        self.roster = [(8, self.remaining["md_path"])]
        self.install_storage_probes()

    def install_storage_probes(self):
        self.replace(clear, "MD_SYSFS", self.kernel)
        self.mounts = self.replace(clear, "_read_mounts", Mock(return_value=set()))
        self.replace(clear, "left_slices", Mock(return_value=set()))
        self.replace(clear.os.path, "lexists", lambda p: p == self.canonical and self.map_target is not None)
        realpath = clear.os.path.realpath
        self.replace(clear.os.path, "realpath", lambda p: self.map_target if p == self.canonical and self.map_target else realpath(p))
        self.replace(clear.quarantine, "_holders", lambda p: self.holders.get(p, set()))
        self.identity = self.replace(clear, "_md_identity", Mock(return_value="old"))
        self.replace(resume, "_partition_id", lambda pool, m: "gpt-" + m["drive_id"])
        self.replace(resume, "_member_md", self.signatures.__getitem__)
        self.replace(resume, "_mounted_fsid", lambda path: "original-fs")
        self.replace(resume, "btrfs_device_list", lambda path, strict: self.roster)
        self.replace(resume, "read_md_state", lambda path: self.live)
        self.active_members = Mock(return_value=self.signed)
        self.stop = self.replace(resume, "stop_md_zone", Mock(side_effect=self.drop_holders))
        self.capture = self.replace(clear, "zone_link_snapshot", Mock(return_value=(None, False)))
        self.unlink = self.replace(clear, "remove_stopped_zone_link", Mock())
        self.commands = self.replace(resume, "run_cmd", Mock(side_effect=AssertionError("unexpected write")))

    def replace(self, module, name, value):
        return self.stack.enter_context(patch.object(module, name, value))

    def drop_holders(self, device):
        self.assertEqual(device, self.device)
        for path in self.paths:
            self.holders[path] = set()

    def inspect(self):
        return clear.inspect(self.state, self.zone, self.pending, self.active_members)

    def release(self):
        clear.release(self.state, self.zone, self.pending, self.active_members)

    def assert_refused_before_stop(self):
        before = deepcopy(self.pending)
        with self.assertRaises(TranscendSysError):
            self.release()
        self.assertEqual(self.state["pending_remove"], before)
        self.stop.assert_not_called()
        self.unlink.assert_not_called()
        self.commands.assert_not_called()

    def test_partial_holder_release_rechecks_missing_btrfs_owner_before_stopping(self):
        from subprocess import CompletedProcess
        from test_btrfs_missing_devices import HEADER, FIRST

        # Reproduce the mounted owner's disappearance after the first evacuation check.
        with (patch.object(resume, "_membership", return_value=False),
              patch.object(resume, "btrfs_device_list", sysops.btrfs_device_list),
              patch.object(sysops, "run_cmd", return_value=CompletedProcess([], 0, HEADER + FIRST, ""))):
            self.assert_refused_before_stop()

    def test_observation_reads_identity_and_preserves_journal_with_no_effects(self):
        before = deepcopy(self.state)
        self.assertEqual(self.inspect(), (True, self.device))
        self.assertEqual(self.state, before)
        examined = {c.args[1] for c in self.identity.call_args_list}
        self.assertEqual(examined, self.signed)
        self.stop.assert_not_called()
        self.capture.assert_not_called()
        self.commands.assert_not_called()

    def test_absent_canonical_link_releases_only_inactive_recorded_device(self):
        self.release()
        self.stop.assert_called_once_with(self.device)
        self.capture.assert_called_once_with(self.canonical, self.device)
        self.assertEqual(self.inspect(), (True, None))
        self.commands.assert_not_called()

    def test_manual_link_to_running_old_array_releases_captured_link(self):
        self.array_state.write_text("clean")
        self.map_target = self.device
        original = (object(), True)
        self.capture.return_value = original
        self.release()
        self.active_members.assert_called_with(self.device, strict=True)
        self.stop.assert_called_once_with(self.device)
        self.unlink.assert_called_once_with(self.canonical, original)

    def test_release_without_kernel_holder_stops_nothing(self):
        self.drop_holders(self.device)
        self.assertEqual(self.inspect(), (True, None))
        self.release()
        self.stop.assert_not_called()
        self.unlink.assert_not_called()

    def test_old_or_different_journal_shapes_do_not_claim_holder(self):
        for field in ("parts", "fsid", "remaining", "uuid", "phase"):
            with self.subTest(missing=field), patch.dict(self.pending):
                self.pending.pop(field)
                self.assertEqual(self.inspect(), (False, None))
        for value in ({"phase": "rebuild"}, {"phase": "add"}, {"recovery_uuid": "recovery"}):
            with self.subTest(value=value), patch.dict(self.pending, value):
                self.assertEqual(self.inspect(), (False, None))
        for signatures in ([None] * 3, ["old"] * 3):
            with self.subTest(signatures=signatures), patch.dict(self.signatures, zip(self.paths, signatures)):
                self.assertEqual(self.inspect(), (False, None))
        with patch.dict(self.signatures, zip(self.paths, [None, "old", "other"])):
            self.assert_refused_before_stop()
        self.stop.assert_not_called()

    def test_changed_partuuid_and_duplicate_journal_ids_refuse_before_stop(self):
        original = dict(self.pending["parts"])
        for value in ("changed", original["d1"]):
            with self.subTest(value=value), patch.dict(self.pending["parts"], {"d0": value}):
                self.assert_refused_before_stop()

    def test_registered_array_and_changed_remaining_filesystem_refuse(self):
        for roster in ([(8, "/dev/md301")], [(8, self.remaining["md_path"]), (9, self.device)]):
            self.roster = roster
            self.assert_refused_before_stop()

    def test_foreign_canonical_target_and_whole_array_holder_refuse(self):
        self.map_target = "/dev/md198"
        self.assert_refused_before_stop()
        self.map_target = self.device
        self.holders[self.device] = {"dm-2"}
        self.assert_refused_before_stop()

    def test_separate_mount_on_unregistered_array_refuses_before_stop(self):
        # The pool's own devid list is unchanged when someone mounts another
        # filesystem using this device in a different directory.
        self.mounts.return_value = {self.device}
        self.assert_refused_before_stop()

    def test_inaccessible_mount_evidence_and_missing_sysfs_refuse(self):
        self.mounts.side_effect = OSError("mount table unavailable")
        self.assert_refused_before_stop()
        self.mounts.side_effect = None
        self.array_state.unlink()
        self.assert_refused_before_stop()

    def test_replaced_symlink_after_stop_is_preserved(self):
        local_link = self.kernel / "canonical"
        local_link.symlink_to(self.device)
        self.map_target = self.device
        self.capture.side_effect = lambda path, device: sysops.zone_link_snapshot(str(local_link), device)
        self.unlink.side_effect = lambda path, snapshot: sysops.remove_stopped_zone_link(str(local_link), snapshot)

        def replace_after_stop(device):
            self.drop_holders(device)
            local_link.unlink()
            local_link.symlink_to("/dev/md198")

        self.stop.side_effect = replace_after_stop
        self.release()
        self.assertEqual(str(local_link.readlink()), "/dev/md198")
        self.stop.assert_called_once_with(self.device)
        self.commands.assert_not_called()

    def test_foreign_component_holder_or_multiple_holders_refuse(self):
        for idx, holder in ((0, {"md171"}), (1, {"dm-0"}), (1, {"md172"}), (2, set())):
            with self.subTest(idx=idx, holder=holder), patch.dict(self.holders, {self.paths[idx]: holder}):
                self.assert_refused_before_stop()

    def test_unexpected_slave_component_name_or_uuid_refuse(self):
        outsider = self.disk / "slaves" / "loop96p2"
        outsider.touch()
        self.assert_refused_before_stop()
        outsider.unlink()
        self.identity.return_value = "foreign"
        self.assert_refused_before_stop()
        self.identity.side_effect = TranscendSysError("wrong component MD name")
        self.assert_refused_before_stop()

    def test_a_slice_can_wait_without_the_others(self):
        """Its drive was unplugged and plugged in again after the array had been stopped. To stop what waits writes nothing."""
        (self.disk / "slaves" / "loop13p5").unlink()
        self.holders["/dev/loop13p5"].clear()
        self.array_state.write_text("clean")
        self.assertRaises(TranscendSysError, self.release)
        self.array_state.write_text("inactive")
        self.assertEqual(self.inspect(), (True, self.device))
        self.release()
        self.stop.assert_called_once_with(self.device)

    def test_an_old_slice_of_a_drive_that_was_replaced_can_wait_with_them(self):
        """The drive is attached again, and its slice still has the array's UUID. An array that runs has put such a slice out."""
        old, listed = self.disk / "slaves" / "loop14p5", self.replace(clear, "left_slices", Mock(return_value={"/dev/loop14p5", "/dev/loop15p5"}))
        self.assertEqual(self.inspect(), (True, self.device))
        listed.assert_not_called()
        old.touch()
        for state in ("clean", "read-auto"):
            self.array_state.write_text(state)
            self.assert_refused_before_stop()
        self.array_state.write_text("inactive")
        (self.disk / "slaves" / "loop96p2").touch()
        self.assert_refused_before_stop()
        (self.disk / "slaves" / "loop96p2").unlink()
        (self.disk / "slaves" / "loop12p5").unlink()
        self.assert_refused_before_stop()
        (self.disk / "slaves" / "loop12p5").touch()
        self.release()
        self.stop.assert_called_once_with(self.device)

    def test_nor_does_the_link_of_a_disk_that_was_unplugged_since(self):
        (self.disk / "slaves" / "loop14p5").symlink_to("../../../gone/loop14p5")
        self.release()
        self.stop.assert_called_once_with(self.device)

    def test_running_array_must_match_geometry_active_set_and_identity(self):
        self.array_state.write_text("clean")
        for change in ({"level": "raid1"}, {"raid_disks": 4}, {"degraded": 0},
                       {"sync_action": "reshape"}, {"present": False}):
            with self.subTest(change=change), patch.dict(self.live, change):
                self.assert_refused_before_stop()
        self.active_members.return_value = {self.paths[1]}
        self.assert_refused_before_stop()
        self.active_members.return_value = self.signed
        self.identity.side_effect = lambda mode, path, name: "foreign" if mode == "--detail" else "old"
        self.assert_refused_before_stop()

    def test_changed_holder_between_observation_and_stop_preserves_journal(self):
        self.capture.side_effect = lambda *args: self.holders[self.paths[2]].clear()
        self.assert_refused_before_stop()

    def test_changed_proof_between_observation_and_stop_preserves_journal(self):
        self.capture.side_effect = lambda *args: self.signatures.update({self.paths[1]: "foreign"})
        self.assert_refused_before_stop()

    def test_still_held_or_changed_proof_after_stop_prevents_further_clearing(self):
        def changed(device):
            self.drop_holders(device)
            self.signatures[self.paths[1]] = "foreign"

        for action in (lambda device: None, changed):
            with self.subTest(action=action), patch.dict(self.holders), patch.dict(self.signatures):
                self.stop.side_effect = action
                before = deepcopy(self.pending)
                with self.assertRaises(TranscendSysError):
                    resume._clear_old_zone(self.state, self.zone, self.pending, self.active_members)
                self.assertEqual(self.pending, before)
                self.commands.assert_not_called()

    def test_partial_clear_does_not_mask_independent_drive_or_zone_loss(self):
        with patch.object(resume, "_other_zone_has_all_members", return_value=True):
            self.assertFalse(resume._pool_degraded_during_remove(self.state, lambda path: True, self.active_members))
            self.assertTrue(resume._pool_degraded_during_remove(self.state, lambda path: path != self.paths[0],
                                                                self.active_members))
        with patch.object(resume, "_other_zone_has_all_members", return_value=False):
            self.assertTrue(resume._pool_degraded_during_remove(self.state, lambda path: True, self.active_members))
        self.stop.assert_not_called()
        self.commands.assert_not_called()
