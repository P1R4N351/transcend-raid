"""A removed MD slot can still belong to a present, journaled recovery member."""
from copy import deepcopy
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import Mock

import test_attached_recovery_fault as fixtures
import transcend_recovery_identity as identity
import transcend_recovery_successor as successor
import transcend_remove_resume as removal
from transcend_sys import TranscendSysError


class DetachedRecoveryFaultTests(TestCase):
    def setUp(self):
        self.f = f = fixtures.AttachedFaultTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.install_kernel()
        f.replace(successor.quarantine, "MD_SYSFS", new=f.disk.parent)
        self.lost = "/dev/d2"
        self.signed = {path: "committed" for path in f.paths}
        self.held = f.active.copy()
        self.role = "Active device 1"
        self.events = []
        (f.disk / "slaves/d2").unlink()
        entry = f.disk / "md/dev-d2"
        (entry / "slot").unlink()
        (entry / "state").unlink()
        entry.rmdir()
        f.state["btrfs_uuid"] = f.journal["fsid"] = "filesystem"
        f.journal["parts"] = {d: "guid-" + d for d in f.ids}
        self.mounted = {1: ("/dev/md125", "other-zone")}
        f.replace(successor, "_layouts", return_value={"committed": f.target})
        f.replace(successor.retired, "_mounted_members", side_effect=lambda *a: self.mounted.copy())
        f.replace(removal, "_membership", return_value=False)
        f.replace(removal, "partlabel_path", side_effect=lambda label, _own=None: "/dev/" + label.split("_")[1])
        f.replace(removal.os.path, "exists", side_effect=lambda path: path in f.paths)
        f.replace(removal, "_partition_id", side_effect=lambda pool, member: "guid-" + member["drive_id"])
        f.replace(removal, "_member_md", side_effect=lambda path: self.signed[path])
        f.replace(removal, "_partition_inventory", side_effect=lambda: [{"path": "/dev/" + d, "partuuid": "guid-" + d} for d in f.ids])
        f.replace(successor.alias, "_require_blank_inventory")
        f.replace(successor.quarantine, "_holders", side_effect=lambda p: {"md122"} if p in self.held else set())
        f.replace(successor.alias, "_rebuild_name_holder", side_effect=lambda p: (f.real, None) if self.held else (None, None))
        self.witness = f.replace(identity, "_has_working_sibling", return_value=True)
        f.replace(successor, "zone_link_snapshot", return_value=None)
        f.replace(removal, "stop_md_zone", side_effect=self.stop)
        self.runner = f.replace(removal, "run_cmd", side_effect=self.command)

    def stop(self, device):
        self.assertEqual(device, self.f.real)
        self.assertEqual(self.f.saved[-1]["attached_recovery_fault"], self.f.mark)
        self.events.append("stop")
        self.held.clear()
        self.f.live["present"] = False

    def command(self, argv):
        if argv[1:3] == ["--examine", "--export"]:
            output = "MD_UUID=committed\nMD_NAME=node:trtest_z2\nMD_LEVEL=raid5\nMD_DEVICES=4\n"
        elif argv[1] == "--examine":
            self.assertEqual(argv[2], self.lost)
            output = "    Device Role : " + self.role + "\n"
        else:
            self.assertEqual(argv[:2], ["mdadm", "--zero-superblock"])
            self.assertFalse(self.held)
            self.assertEqual(self.signed[argv[2]], "committed")
            self.events.append(("clear", argv[2]))
            self.signed[argv[2]] = None
            output = ""
        return CompletedProcess(argv, 0, output, "")

    def test_proven_detached_member_retries_same_recorded_generation_after_first_clear(self):
        def cut(argv):
            result = self.command(argv)
            if argv[1] == "--zero-superblock":
                raise InterruptedError("cut after clear")
            return result
        self.runner.side_effect = cut
        with self.assertRaisesRegex(TranscendSysError, "cut after clear"):
            self.f.retry()
        self.assertEqual(self.events, ["stop", ("clear", "/dev/d0")])
        self.f.journal = deepcopy(self.f.saved[-1])
        self.runner.side_effect = self.command
        self.f.retry()
        self.assertEqual(self.events, ["stop"] + [("clear", "/dev/" + d) for d in self.f.ids])
        self.assertEqual(self.f.journal["recovery_uuid"], "committed")
        self.assertEqual(self.f.journal["recovery_member_ids"], self.f.ids)
        self.assertEqual(len(self.f.saved), 1)

    def test_unheld_slot_must_match_the_only_vacancy_in_the_complete_kernel_roster(self):
        for role in ("Active device 0", "Active device 12", "spare", "Faulty device"):
            with self.subTest(role=role), self.assertRaises(TranscendSysError):
                self.role = role
                self.f.retry()
        self.role = "Active device 1"
        (self.f.disk / "md/dev-d2").mkdir()
        with self.assertRaises(TranscendSysError):
            self.f.retry()
        self.assertFalse(self.events)
        self.assertFalse(self.f.saved)

    def test_detached_foreign_partition_and_unverified_parent_drive_refuse_before_save(self):
        self.signed[self.lost] = "foreign"
        with self.assertRaises(TranscendSysError):
            self.f.retry()
        self.signed[self.lost] = "committed"
        self.witness.return_value = False
        with self.assertRaisesRegex(TranscendSysError, "enrolled drive"):
            self.f.retry()
        self.assertFalse(self.events)
        self.assertFalse(self.f.saved)

    def test_copy_with_the_same_ids_on_a_different_block_device_cannot_be_cleared(self):
        duplicate = "/dev/copy"
        f = self.f
        self.signed[duplicate] = "committed"
        f.replace(removal, "partlabel_path", side_effect=lambda label, _own=None:
                  duplicate if "_d2_" in label else "/dev/" + label.split("_")[1])
        f.replace(removal.os.path, "exists", side_effect=lambda path: path in self.signed)
        with self.assertRaisesRegex(TranscendSysError, "enrolled block device"):
            f.retry()
        self.assertFalse(self.events)
        self.assertFalse(f.saved)

    def test_a_registered_array_and_an_in_progress_rebuild_are_never_stopped(self):
        self.mounted[2] = (self.f.real, "committed")
        with self.assertRaisesRegex(TranscendSysError, "absent from mounted"):
            self.f.retry()
        del self.mounted[2]
        self.f.live.update(degraded=0, sync_action="resync")
        self.f.retry()
        self.assertFalse(self.events)
        self.assertFalse(self.f.saved)

    def test_mount_registration_after_checkpoint_stops_before_first_write(self):
        def save():
            self.f.saved.append(deepcopy(self.f.journal))
            self.mounted[2] = (self.f.real, "committed")
        with self.assertRaisesRegex(TranscendSysError, "absent from mounted"):
            identity.retry_attached_fault(self.f.state, self.f.target, self.f.journal,
                                          Mock(), self.f.active_fn, save)
        self.assertTrue(self.f.saved)
        self.assertFalse(self.events)
