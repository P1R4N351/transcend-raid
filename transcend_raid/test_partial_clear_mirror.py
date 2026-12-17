"""Interrupted clears of two-way SDR and three-way DDR mirrors with a retained last slot."""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import test_partial_clear_second_fault as support
import transcend_ops as ops
import transcend_remove_resume as resume
from transcend_sys import TranscendSysError


class PartialMirrorTests(TestCase):
    def setUp(self):
        self.route = support.InterruptedClearFaultTests()
        self.route.setUp()
        self.addCleanup(self.route.doCleanups)
        self.f = self.route.f
        self.zeros = []

    def configure(self, width, signed, array_state):
        f, route = self.f, self.route
        for child in list((f.disk / "slaves").iterdir()):
            child.unlink()
        for directory in route.roles.values():
            for child in directory.iterdir():
                child.unlink()
            directory.rmdir()
        f.paths[:] = f.paths[:width]
        f.members[:] = [dict(drive_id=f"d{n}", part_num=5, part_path=p) for n, p in enumerate(f.paths, 2)]
        f.pending.update(parts={m["drive_id"]: "gpt-" + m["drive_id"] for m in f.members},
                         drive_id=f.members[-1]["drive_id"], new_uuid="next-array")
        f.zone.update(raid_level="raid1", raid_devices=width)
        f.state["redundancy"] = "sdr" if width == 2 else "ddr"
        f.state["drives"] = [{"drive_id": m["drive_id"], "status": "online", "path": m["part_path"][:-2],
                              "partitions": [dict(m, zone_idx=4, start_byte=f.zone["start_byte"], span_bytes=f.zone["span_bytes"])]}
                             for m in f.members]
        others = [{"drive_id": did, "status": "online", "path": disk,
                   "partitions": [{"part_num": 1, "part_path": disk + "p1", "zone_idx": 0}]}
                  for did, disk in (("d0", "/dev/loop8"), ("d1", "/dev/loop9"))]
        f.state["drives"][:0] = others
        f.remaining["members"] = [{"drive_id": d["drive_id"], "part_num": 1, "part_path": d["path"] + "p1"}
                                  for d in others]
        f.signed = set(f.paths[-signed:])
        f.signatures = {p: "old" if p in f.signed else None for p in f.paths}
        f.replace(resume, "_member_md", f.signatures.__getitem__)
        self.survivor = f.paths[-1]
        route.active = {self.survivor}
        f.holders = {p: {"md171"} if p in f.signed else set() for p in f.paths}
        f.live.update(level="raid1", raid_disks=width, degraded=width-1, sync_action="idle")
        f.array_state.write_text(array_state)
        self.install_slots()
        f.commands.side_effect = self.clear_original
        f.replace(ops, "_check_shrink_headroom", Mock())
        f.replace(ops, "verify_remove_zone", Mock(return_value="other-md"))

    def install_slots(self):
        f = self.f
        self.slots = {}
        for n, p in enumerate(f.paths):
            if p not in f.signed:
                continue
            (f.disk / "slaves" / Path(p).name).touch()
            slot = f.disk / "md" / ("dev-" + Path(p).name)
            slot.mkdir()
            self.slots[p] = slot
            (slot / "state").write_text("in_sync" if p == self.survivor else "faulty,blocked")
            (slot / "slot").write_text(str(n) if p == self.survivor else "none")

    def clear_original(self, cmd, **_kwargs):
        self.assertEqual(cmd[:2], ["mdadm", "--zero-superblock"])
        path = cmd[-1]
        self.f.stop.assert_called_once_with(self.f.device)
        self.assertIn(path, self.f.signed)
        self.assertFalse(self.f.holders[path])
        self.assertEqual(self.f.signatures[path], "old")
        self.zeros.append(path)
        self.f.signatures[path] = None
        return Mock(returncode=0)

    def planned_completion(self, width, array_state):
        self.configure(width, 1, array_state)
        f = self.f
        original = deepcopy(f.state)
        status = ops.cmd_monitor(pool=f.state["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(status["action"], "alert_only", status)
        self.assertIn("retry the planned removal", status["auto_reprotect_error"])
        self.assertIn("no additional failed member identified", status["auto_reprotect_error"])
        self.assertEqual(f.state, original)
        self.route.degraded.assert_not_called()
        f.stop.assert_not_called()
        self.remove()
        self.assertEqual(self.zeros, [self.survivor])
        self.assertNotIn("pending_remove", f.state)
        self.assertEqual(f.state["drives"][-1]["status"], "removed")
        self.route.degraded.assert_not_called()

    def remove(self):
        f = self.f
        return ops.cmd_remove(pool=f.state["pool"], target=f.pending["drive_id"], state_dir="/mock", loop_only=True)

    def test_broken_two_way_mirror_resumes_planned_remove(self):
        self.planned_completion(2, "broken")

    def test_broken_three_way_mirror_cut_after_second_clear_resumes_planned_remove(self):
        self.planned_completion(3, "broken")

    def test_healthy_mirror_with_one_planned_blank_resumes_without_reprotection(self):
        self.planned_completion(2, "clean")

    def test_read_auto_mirror_without_a_separately_faulty_slot_remains_planned(self):
        self.planned_completion(2, "read-auto")

    def check_independent_fault(self, state):
        self.configure(3, 2, state)
        f = self.f
        status = ops.cmd_monitor(pool=f.state["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(status["action"], "auto_reprotected", status)
        self.route.degraded.assert_called_once()
        f.stop.assert_called_once_with(f.device)
        f.commands.assert_not_called()

    def test_broken_three_way_mirror_cut_after_first_clear_reprotects(self):
        self.check_independent_fault("broken")

    def test_idle_three_way_write_pending_with_held_fault_reprotects(self):
        self.check_independent_fault("write-pending")

    def reject_planned_write(self):
        f = self.f
        before = deepcopy(f.state)
        with self.assertRaises(TranscendSysError):
            self.remove()
        self.assertEqual(f.state, before)
        f.stop.assert_not_called()
        f.commands.assert_not_called()
        self.route.saved.assert_not_called()

    def test_single_signed_write_pending_or_unknown_state_never_authorizes_planned_writes(self):
        self.configure(2, 1, "write-pending")
        self.reject_planned_write()
        self.f.array_state.write_text("unknown")
        self.reject_planned_write()

    def test_last_mirror_member_needs_positive_slot_identity_and_matching_geometry(self):
        self.configure(2, 1, "broken")
        slot = self.slots[self.survivor]
        for field, value in (("state", "faulty,in_sync"), ("state", "spare"), ("slot", "none"), ("slot", "2")):
            with self.subTest(field=field, value=value):
                original = (slot / field).read_text()
                (slot / field).write_text(value)
                try:
                    self.reject_planned_write()
                finally:
                    (slot / field).write_text(original)
        for field, value in (("degraded", 0), ("raid_disks", 3), ("sync_action", "recover")):
            with self.subTest(field=field), patch.dict(self.f.live, {field: value}):
                self.reject_planned_write()

    def test_last_mirror_member_must_account_for_all_slaves_and_slot_entries(self):
        self.configure(3, 1, "broken")
        for entry in (self.f.disk / "slaves" / "loop23p5", self.f.disk / "md" / "dev-loop23p5"):
            with self.subTest(entry=entry):
                entry.mkdir()
                try:
                    self.reject_planned_write()
                finally:
                    entry.rmdir()

    def test_broken_mirror_requires_enrolled_mode_roster_and_unmounted_component(self):
        self.configure(3, 1, "broken")
        f = self.f
        for source, change in ((f.state, {"redundancy": "sdr"}), (f.pending["parts"], {"d4": "aliased-gpt"}),
                               (f.signatures, {self.survivor: "foreign"}), (f.holders, {f.paths[0]: {"md299"}})):
            with self.subTest(change=change), patch.dict(source, change):
                self.reject_planned_write()
        f.mounts.return_value = {self.survivor}
        self.reject_planned_write()

    def test_broken_last_mirror_slot_is_rechecked_after_the_name_snapshot(self):
        self.configure(2, 1, "broken")
        def lose_survivor(*_args):
            (self.slots[self.survivor] / "state").write_text("faulty,blocked")
        self.f.capture.side_effect = lose_survivor
        self.reject_planned_write()
        self.f.capture.assert_called_once()

    def test_write_pending_mirror_with_recovery_in_progress_cannot_stop_or_clear(self):
        self.configure(3, 2, "write-pending")
        self.f.live["sync_action"] = "recover"
        self.route.assert_untouched()
        self.reject_planned_write()

    def test_broken_mirror_with_two_readable_signed_slots_is_not_a_last_slot_exception(self):
        self.configure(3, 2, "broken")
        f, route = self.f, self.route
        second = f.paths[-2]
        (self.slots[second] / "slot").write_text("1")
        (self.slots[second] / "state").write_text("in_sync")
        route.active.add(second)
        f.live["degraded"] = 1
        self.reject_planned_write()

    def test_released_fault_requires_its_own_historical_role_and_broken_mirror_state(self):
        self.configure(3, 2, "write-pending")
        f = self.f
        released = f.paths[-2]
        f.holders[released].clear()
        for entry in self.slots[released].iterdir():
            entry.unlink()
        self.slots[released].rmdir()
        (f.disk / "slaves" / Path(released).name).unlink()
        f.commands.side_effect = self.route.read_historical_role
        self.route.historical_role = "Device Role : Active device 1\n"
        self.route.assert_untouched()
        f.array_state.write_text("broken")
        self.route.historical_role = "Device Role : Active device 2\n"
        self.route.assert_untouched()
        self.route.historical_role = "Device Role : Active device 1\n"
        self.assertEqual(self.route.reprotect()["state"], "PROTECTED")
        self.route.degraded.assert_called_once()

    def test_registration_arriving_after_mirror_proof_preserves_the_array(self):
        self.configure(2, 1, "broken")
        f = self.f
        f.capture.side_effect = lambda *_: f.roster.append((19, f.device))
        self.reject_planned_write()
        f.capture.assert_called_once()
