"""A faulted data member is distinct from the planned blank in an evacuated RAID5."""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import test_partial_clear as support
import transcend_ops as ops
import transcend_partial_clear as clear
import transcend_remove_resume as resume
import transcend_zone_rebuild as rezone
from transcend_sys import TranscendSysError


class InterruptedClearFaultTests(TestCase):
    def setUp(self):
        f = support.PartialClearTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        f.paths.append("/dev/loop14p5")
        self.blank, self.kicked, self.left, self.right = f.paths
        f.members[:] = [{"drive_id": f"d{n}", "part_num": 5, "part_path": p} for n, p in enumerate(f.paths, 1)]
        f.pending.update(parts={m["drive_id"]: "gpt-" + m["drive_id"] for m in f.members}, drive_id="d1")
        f.zone.update(raid_devices=4, start_byte=4 << 20, span_bytes=64 << 20)
        # Each drive records its zone slice, as every saved state does; a repair records md's verdict on it.
        f.state["drives"] = [{"drive_id": m["drive_id"], "path": p[:-2], "status": "online",
                              "partitions": [{"part_num": 5, "part_path": p, "zone_idx": f.zone["zone_idx"],
                                              "start_byte": 4 << 20, "span_bytes": 64 << 20}]}
                             for m, p in zip(f.members, f.paths)]
        f.state.update(redundancy="sdr", unprotected_tails=[])
        f.remaining["members"] = [{"drive_id": m["drive_id"], "part_path": m["part_path"][:-1] + "1", "part_num": 1}
                                  for m in f.members]
        f.signatures[self.right] = "old"
        f.signed.add(self.right)
        f.holders[self.right] = {"md171"}
        (f.disk / "slaves" / Path(self.right).name).touch()
        f.live.update(real_dev=f.device, raid_disks=4, degraded=2)
        f.array_state.write_text("clean")
        f.map_target = f.device
        self.active = {self.left, self.right}
        self.historical_role = "Device Role : Active device 1\n"
        f.commands.side_effect = self.read_historical_role
        self.roles = {}
        for path, slot, flags in ((self.kicked, "none", "faulty,blocked"), (self.left, "2", "in_sync"),
                                  (self.right, "3", "in_sync")):
            directory = f.disk / "md" / ("dev-" + Path(path).name)
            directory.mkdir()
            (directory / "slot").write_text(slot)
            (directory / "state").write_text(flags)
            self.roles[path] = directory
        self.install_public_route()

    def install_public_route(self):
        f = self.f
        self.stopped = False
        f.stop.side_effect = self.stop
        f.active_members.side_effect = self.active_members
        f.replace(resume, "read_md_state", self.live_state)
        f.replace(ops, "pool_lock", Mock(return_value=nullcontext()))
        f.replace(ops, "_load_operational_state", Mock(return_value=f.state))
        f.replace(ops, "_is_mounted", Mock(return_value=True))
        self.present = f.replace(ops, "_drive_present", Mock(return_value=True))
        f.replace(ops, "_active_md_members", f.active_members)
        self.saved = f.replace(ops, "save_state", Mock())
        # These tests are about the removal's own repair. How reprotect goes on after its refusal is tested in test_emptied_by_remove.py.
        f.replace(rezone, "take_over", self.left_at_that)
        f.replace(ops, "_surviving_ids_and_degraded", Mock(return_value=({"d1","d2","d3","d4"}, set())))
        self.evacuated_recovery = resume._reconcile_evacuated_zone
        self.normal = f.replace(resume, "_reconcile_registered_zone", Mock(side_effect=AssertionError("zone is evacuated")))
        self.degraded = f.replace(resume, "_reconcile_evacuated_zone", Mock(side_effect=self.after_proof))
        self.post = {"state": "PROTECTED", "degraded_zones": 0, "missing_zones": 0}
        self.pre = {"state": "DEGRADED", "degraded_zones": 1, "missing_zones": 0, "mounted": True,
                    "pending_remove": f.pending, "zones": []}
        f.replace(ops, "cmd_status", Mock(side_effect=lambda **_: self.post.copy() if self.degraded.called else self.pre.copy()))

    def left_at_that(self, state, surviving_ids, present, save, error):
        raise error

    def live_state(self, path):
        f = self.f
        if path == f.remaining["md_path"]:
            return {"real_dev": "/dev/md172", "present": True, "degraded": 0}
        return dict(f.live, present=not self.stopped)

    def read_historical_role(self, command, **_kwargs):
        self.assertEqual(command, ["mdadm", "--examine", self.kicked])
        return Mock(returncode=0, stdout=self.historical_role)

    def unhold_signed_member(self):
        f = self.f
        f.holders[self.kicked].clear()
        directory = self.roles[self.kicked]
        (directory / "state").unlink()
        (directory / "slot").unlink()
        directory.rmdir()
        (f.disk / "slaves" / Path(self.kicked).name).unlink()

    def active_members(self, path, *, strict):
        self.assertTrue(strict)
        if path == "/dev/md172":
            return {m["part_path"] for m in self.f.remaining["members"]}
        self.assertEqual(path, self.f.device)
        return set(self.active)

    def stop(self, device):
        self.assertEqual(device, self.f.device)
        self.stopped = True
        self.f.drop_holders(device)

    def after_proof(self, state, zone, pending, *_):
        self.assertIs(pending, self.f.pending)
        self.assertEqual(pending["phase"], "clear")
        self.f.stop.assert_called_once_with(self.f.device)
        self.assertTrue(all(not self.f.holders[p] for p in self.f.paths))
        return zone

    def reprotect(self):
        return ops.cmd_reprotect(pool=self.f.state["pool"], state_dir="/mock", loop_only=True)

    def verdicts(self, state):
        """A copy of state without md's recorded verdicts, and those verdicts by (drive, partition)."""
        copy, found = deepcopy(state), {}
        for drive in copy["drives"]:
            for part in drive["partitions"]:
                if "md_failure" in part:
                    found[(drive["drive_id"], part["part_num"])] = part.pop("md_failure")
        return copy, found

    def assert_only_the_verdict_changed(self, before, saves_before):
        """The repair records md's verdict on the kicked slice and saves it before the release that then refuses. Nothing
        else in the state may change, and nothing else is saved."""
        old, earlier = self.verdicts(before)
        new, recorded = self.verdicts(self.f.state)
        self.assertEqual(new, old)
        added = set(recorded) - set(earlier)
        self.assertLessEqual(added, {("d2", 5)})
        for key in added:
            self.assertEqual((recorded[key]["zone_idx"], recorded[key]["md_uuid"]), (4, self.f.pending["uuid"]))
            self.assertIn(recorded[key]["reason"], ("md_faulty", "md_unheld"))
        self.assertEqual(self.saved.call_count - saves_before, 1 if added else 0)

    def assert_untouched(self):
        f = self.f
        before, saves = deepcopy(f.state), self.saved.call_count
        with self.assertRaises(TranscendSysError):
            self.reprotect()
        self.assert_only_the_verdict_changed(before, saves)
        f.stop.assert_not_called()
        for call in f.commands.call_args_list:
            self.assertEqual(call.args[0], ["mdadm", "--examine", self.kicked])
        f.unlink.assert_not_called()
        self.degraded.assert_not_called()

    def test_monitor_routes_attached_fault_to_evacuated_recovery(self):
        f = self.f
        status = ops.cmd_monitor(pool=f.state["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(status["action"], "auto_reprotected", status)
        self.degraded.assert_called_once()
        self.normal.assert_not_called()
        self.assertNotIn("pending_remove", f.state)
        self.assertEqual(len({c.args[0] for c in self.present.call_args_list}), 4)

    def test_planned_clear_never_stops_or_zeros_a_known_second_fault(self):
        f = self.f
        with self.assertRaisesRegex(TranscendSysError, " lacks one of its disks[.] .* Run reprotect: "):
            resume._clear_old_zone(f.state, f.zone, f.pending, f.active_members)
        f.stop.assert_not_called()
        f.commands.assert_not_called()

    def test_roles_cannot_infer_a_fault_from_omitted_or_ambiguous_members(self):
        for flags in ("blocked", "spare", "in_sync", "faulty,in_sync", "faulty,spare", "write_error"):
            with self.subTest(flags=flags):
                (self.roles[self.kicked] / "state").write_text(flags)
                self.assert_untouched()

    def test_strict_membership_must_agree_with_the_healthy_in_sync_slots(self):
        for path, flags in ((self.left, "spare"), (self.right, "in_sync,blocked"), (self.right, "faulty")):
            field = self.roles[path] / "state"
            with self.subTest(path=path, flags=flags):
                field.write_text(flags)
                try:
                    self.assert_untouched()
                finally:
                    field.write_text("in_sync")
        self.active.add(self.blank)
        self.assert_untouched()

    def test_faulty_and_healthy_slot_numbers_must_be_distinct_and_in_range(self):
        for path, number in ((self.left, "3"), (self.kicked, "2"), (self.kicked, "4"), (self.right, "none"),
                             (self.left, "unknown")):
            field = self.roles[path] / "slot"
            old = field.read_text()
            with self.subTest(path=path, number=number):
                field.write_text(number)
                try:
                    self.assert_untouched()
                finally:
                    field.write_text(old)

    def test_kernel_must_account_for_exactly_the_signed_slaves_and_roles(self):
        f = self.f
        for entry in (f.disk / "slaves" / "loop91p5", f.disk / "md" / "dev-loop91p5"):
            with self.subTest(entry=entry):
                entry.mkdir()
                try:
                    self.assert_untouched()
                finally:
                    entry.rmdir()
        (self.roles[self.kicked] / "slot").unlink()
        self.assert_untouched()

    def test_holder_and_component_identity_disagreement_prevents_recovery_writes(self):
        f = self.f
        for where, updates in ((f.holders, {self.kicked: {"md171", "md5"}}),
                               (f.holders, {self.blank: {"md171"}}),
                               (f.pending["parts"], {"d2": "another-partuuid"})):
            with self.subTest(updates=updates), patch.dict(where, updates):
                self.assert_untouched()

    def test_foreign_member_inside_a_mixed_clear_cannot_enter_generic_recovery(self):
        self.f.signatures[self.kicked] = "foreign"
        self.assert_untouched()

    def test_fault_count_and_evacuated_pool_registration_must_still_match(self):
        f = self.f
        for values in ({"degraded": 1}, {"degraded": 3}, {"raid_disks": 3}, {"level": "raid1"}, {"sync_action": "reshape"}):
            with self.subTest(values=values), patch.dict(f.live, values):
                self.assert_untouched()
        f.roster.append((12, f.device))
        self.assert_untouched()

    def test_signed_holderless_fault_requires_its_distinct_former_active_slot(self):
        self.unhold_signed_member()
        self.assertEqual(self.reprotect()["state"], "PROTECTED")
        self.degraded.assert_called_once()

    def test_unheld_signed_component_with_ambiguous_or_reused_role_is_untouched(self):
        self.unhold_signed_member()
        for role in ("", "Device Role : spare", "Device Role : Active device 2",
                     "Device Role : Active device 4", "Device Role : Active device 1\nDevice Role : Active device 0"):
            with self.subTest(role=role):
                self.historical_role = role
                self.assert_untouched()

    def test_detached_signed_component_cannot_hide_a_sysfs_slave_or_slot(self):
        self.unhold_signed_member()
        for entry in (self.f.disk / "slaves" / Path(self.kicked).name, self.roles[self.kicked]):
            with self.subTest(entry=entry):
                entry.mkdir()
                try:
                    self.assert_untouched()
                finally:
                    entry.rmdir()

    def test_fault_must_still_match_the_original_observation_before_release(self):
        f = self.f
        def change_held_fault(*_args):
            self.unhold_signed_member()
        with patch.object(resume, "_verify_recovery_fs_idle", side_effect=change_held_fault):
            self.assert_untouched()

    def test_canonical_link_snapshot_does_not_hide_a_changed_fault(self):
        self.f.capture.side_effect = lambda *_: self.unhold_signed_member()
        self.assert_untouched()

    def test_stop_must_release_the_array_before_generic_clearing_can_run(self):
        f = self.f
        before, state = deepcopy(f.pending), deepcopy(f.state)
        f.stop.side_effect = lambda device: None
        with self.assertRaises(TranscendSysError):
            self.reprotect()
        f.stop.assert_called_once_with(f.device)
        self.assertEqual(f.pending, before)
        f.commands.assert_not_called()
        self.degraded.assert_not_called()
        self.assert_only_the_verdict_changed(state, 0)
        self.assertEqual(self.verdicts(f.state)[1][("d2", 5)]["reason"], "md_faulty")

    def test_signed_unheld_component_must_retain_its_md_identity_and_be_unmounted(self):
        f = self.f
        self.unhold_signed_member()
        f.identity.side_effect = lambda mode, path, name: "foreign" if path == self.kicked else "old"
        self.assert_untouched()
        f.identity.side_effect = None
        f.mounts.return_value = {self.kicked}
        self.assert_untouched()

    def test_recovery_refuses_a_fault_while_reshape_or_repair_owns_the_array(self):
        f = self.f
        for action in ("reshape", "resync", "repair", "check"):
            with self.subTest(action=action), patch.dict(f.live, {"sync_action": action}):
                self.assert_untouched()

    def test_reclaimed_canonical_name_cannot_trigger_another_stop_or_create(self):
        self.check_after_numeric_stop("canonical")

    def test_new_holder_on_a_survivor_prevents_clearing_after_numeric_stop(self):
        self.check_after_numeric_stop("component")

    def check_after_numeric_stop(self, reclaim):
        f = self.f
        def reclaim_after_release(*args):
            f.stop.assert_called_once_with(f.device)
            if reclaim == "canonical":
                self.stopped = False
            else:
                f.holders[self.kicked] = {"md199"}
            return self.evacuated_recovery(*args)
        self.degraded.side_effect = reclaim_after_release
        labels = {f"{f.state['pool']}_{m['drive_id']}_p{m['part_num']}": m["part_path"] for m in f.members}
        exists = resume.os.path.exists
        f.replace(resume, "partlabel_path", lambda label, _own=None: labels.get(label))
        f.replace(resume.os.path, "exists", lambda path: path in f.paths or exists(path))
        with patch.object(resume, "_clear_evacuated_members") as wipe, patch.object(resume, "create_md_zone") as create:
            reason = "array was reclaimed before clearing" if reclaim == "canonical" else "holder conflicts with a live or registered array"
            with self.assertRaisesRegex(TranscendSysError, reason):
                self.reprotect()
            wipe.assert_not_called()
            create.assert_not_called()
        f.stop.assert_called_once_with(f.device)
        f.commands.assert_not_called()
        # The one save is md's verdict on the kicked slice, made before the release stopped the leftover.
        self.assertEqual(self.saved.call_count, 1)
        self.assertEqual(self.verdicts(self.saved.call_args.args[2])[1][("d2", 5)]["reason"], "md_faulty")

    def test_broken_raid5_with_a_held_fault_reaches_evacuated_recovery(self):
        self.f.array_state.write_text("broken")
        result = ops.cmd_monitor(pool=self.f.state["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(result["action"], "auto_reprotected", result)
        self.degraded.assert_called_once()
        self.f.stop.assert_called_once_with(self.f.device)

    def test_the_kicked_slice_is_recorded_before_recovery_and_quarantined_once_the_zone_omits_it(self):
        """md's verdict is saved before release stops the leftover; the recovery's own survivor selection leaves
        the slice out; and the recovery's own last save quarantines it (replace runs this recovery too, without
        reprotect's last step)."""
        f = self.f
        f.array_state.write_text("broken")
        snapshots = []
        self.saved.side_effect = lambda _dir, _pool, state: snapshots.append(deepcopy(state))
        stop = f.stop.side_effect

        def stop_after_the_verdict_is_saved(device):
            self.assertEqual(self.verdicts(snapshots[-1])[1][("d2", 5)]["reason"], "md_faulty")
            return stop(device)
        f.stop.side_effect = stop_after_the_verdict_is_saved
        labels = {f"{f.state['pool']}_{m['drive_id']}_p{m['part_num']}": m["part_path"] for m in f.members}
        f.replace(resume, "partlabel_path", lambda label, _own=None: labels.get(label))
        exists = resume.os.path.exists
        f.replace(resume.os.path, "exists", lambda path: path in f.paths or exists(path))

        def recover(state, zone, pending, drive_present_fn, active_members, *_rest):
            survivors = resume._surviving_zone_members(state, zone, drive_present_fn, active_members)
            self.assertEqual([m["drive_id"] for m in survivors], ["d1", "d3", "d4"])
            return dict(zone, members=survivors, raid_devices=len(survivors))
        self.degraded.side_effect = recover
        self.assertEqual(self.reprotect()["state"], "PROTECTED")
        f.stop.assert_called_once_with(f.device)
        recovered = next(s for s in snapshots if not s.get("pending_remove"))
        part = next(d for d in recovered["drives"] if d["drive_id"] == "d2")["partitions"][0]
        self.assertEqual((part.get("reclaim_failed"), part["zone_idx"], part["md_failure"]["reason"]),
                         (True, None, "md_faulty"))

    def test_broken_raid5_with_a_proven_unheld_fault_reaches_evacuated_recovery(self):
        self.unhold_signed_member()
        self.f.array_state.write_text("broken")
        self.assertEqual(self.reprotect()["state"], "PROTECTED")
        self.degraded.assert_called_once()
        self.f.stop.assert_called_once_with(self.f.device)

    def test_broken_raid6_recovers_only_after_losing_more_than_two_slots(self):
        f = self.f
        f.zone["raid_level"] = f.live["level"] = "raid6"
        f.array_state.write_text("broken")
        self.assert_untouched()
        self.active.remove(self.left)
        (self.roles[self.left] / "state").write_text("faulty")
        f.live["degraded"] = 3
        self.assertEqual(self.reprotect()["state"], "PROTECTED")
        self.degraded.assert_called_once()

    def test_readable_mirror_or_unknown_level_cannot_claim_the_broken_exception(self):
        f = self.f
        f.array_state.write_text("broken")
        for level in ("raid1", "raid0", "unknown"):
            with self.subTest(level=level), patch.dict(f.zone, {"raid_level": level}), patch.dict(f.live, {"level": level}):
                self.assert_untouched()

    def test_planned_array_requires_a_known_stable_state_before_stop(self):
        f = self.f
        self.active.add(self.kicked)
        (self.roles[self.kicked] / "state").write_text("in_sync")
        (self.roles[self.kicked] / "slot").write_text("1")
        f.live["degraded"] = 1
        for state in ("broken", "write-pending", "unrecognized"):
            with self.subTest(array_state=state):
                f.array_state.write_text(state)
                with self.assertRaises(TranscendSysError):
                    resume._clear_old_zone(f.state, f.zone, f.pending, f.active_members)
                f.stop.assert_not_called()
                f.commands.assert_not_called()

    def test_broken_state_never_overrides_identity_topology_or_transition_checks(self):
        f = self.f
        f.array_state.write_text("broken")
        with patch.dict(f.live, {"sync_action": "recover"}):
            self.assert_untouched()
        with patch.dict(f.live, {"degraded": 3}):
            self.assert_untouched()
        with patch.dict(f.signatures, {self.kicked: "foreign"}):
            self.assert_untouched()
        with patch.dict(f.holders, {self.blank: {"md171"}}):
            self.assert_untouched()
        for status in ("broken-pending", "suspended", "unknown"):
            with self.subTest(status=status):
                f.array_state.write_text(status)
                self.assert_untouched()

    def test_broken_array_requires_a_saved_original_member_for_every_slot(self):
        f = self.f
        f.array_state.write_text("broken")
        f.zone["raid_devices"] = 5
        f.live.update(raid_disks=5, degraded=3)
        self.assert_untouched()

    def test_write_pending_with_a_confirmed_held_fault_recovers_through_monitor(self):
        f = self.f
        f.array_state.write_text("write-pending")
        for flags in ("faulty", "faulty,blocked"):
            with self.subTest(flags=flags):
                (self.roles[self.kicked] / "state").write_text(flags)
                ordinary, evidence = f.inspect()
                self.assertFalse(ordinary)
                self.assertEqual(evidence.faulty_paths, {self.kicked})
                self.assertFalse(evidence.unheld_paths)
        result = ops.cmd_monitor(pool=f.state["pool"], state_dir="/mock", loop_only=True)
        self.assertEqual(result["action"], "auto_reprotected", result)
        self.degraded.assert_called_once()
        self.normal.assert_not_called()
        f.stop.assert_called_once_with(f.device)

    def test_write_pending_requires_signed_members_to_remain_held(self):
        f = self.f
        f.array_state.write_text("write-pending")
        self.unhold_signed_member()
        self.assert_untouched()
        # A second demonstrably faulty slot still held by the array cannot vouch for the unheld slice.
        self.active.remove(self.left)
        (self.roles[self.left] / "state").write_text("faulty")
        f.live["degraded"] = 3
        self.assert_untouched()

    def test_write_pending_requires_an_idle_below_quorum_array_with_exact_geometry(self):
        f = self.f
        f.array_state.write_text("write-pending")
        for level in ("raid1", "raid6", "unknown"):
            with self.subTest(level=level), patch.dict(f.live, {"level": level}), patch.dict(f.zone, {"raid_level": level}):
                self.assert_untouched()
        for change in ({"degraded": 1}, {"degraded": 3}, {"sync_action": "recover"}, {"raid_disks": 5}):
            with self.subTest(change=change), patch.dict(f.live, change):
                self.assert_untouched()
        with patch.dict(f.zone, {"raid_devices": 5}), patch.dict(f.live, {"raid_disks": 5, "degraded": 3}):
            self.assert_untouched()

    def test_write_pending_requires_a_faulty_slot_and_the_original_unregistered_array(self):
        f = self.f
        f.array_state.write_text("write-pending")
        state_file = self.roles[self.kicked] / "state"
        for flags in ("blocked", "spare", "faulty,in_sync", "faulty,spare"):
            with self.subTest(flags=flags):
                state_file.write_text(flags)
                self.assert_untouched()
        state_file.write_text("faulty,blocked")
        with patch.dict(f.pending["parts"], {"d2": "changed-guid"}):
            self.assert_untouched()
        with patch.dict(f.signatures, {self.kicked: "foreign"}):
            self.assert_untouched()
        f.roster.append((22, f.device))
        self.assert_untouched()

    def test_write_pending_rechecks_held_fault_immediately_before_numeric_stop(self):
        f = self.f
        f.array_state.write_text("write-pending")
        f.capture.side_effect = lambda *_: self.unhold_signed_member()
        self.assert_untouched()
        f.capture.assert_called_once()

    def test_write_pending_rechecks_degraded_count_and_member_guid_before_stop(self):
        f = self.f
        f.array_state.write_text("write-pending")
        measured = dict(f.pending["parts"])
        f.replace(resume, "_partition_id", lambda pool, member: measured[member["drive_id"]])
        for source, update in ((f.live, {"degraded": 1}), (measured, {"d2": "other-guid"})):
            with self.subTest(change=update), patch.dict(source):
                f.capture.side_effect = lambda *_: source.update(update)
                self.assert_untouched()
                f.capture.assert_called_once()
                f.capture.reset_mock()
