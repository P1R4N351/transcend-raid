"""A slice that md marked faulty is recorded before a repair can erase md's verdict, left out of the rebuilt
zone, and then quarantined. Nothing takes it back."""
import shutil
import tempfile
import unittest
from copy import deepcopy
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import transcend_member_faults as faults
import transcend_ops as ops
import transcend_remove_resume as resume
from transcend_partial_clear import KickedMemberFault
from transcend_sys import TranscendSysError


class Pool(unittest.TestCase):
    """A four-drive single-redundancy zone 4 (raid5) on loop1p5..loop4p5, and a fake md roster for md127."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="test49-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.members, drives = [], []
        for n in range(1, 5):
            path = self.tmp / f"loop{n}p5"
            path.touch()
            member = {"drive_id": f"d{n}", "part_num": 5, "part_path": str(path)}
            self.members.append(member)
            drives.append({"drive_id": f"d{n}", "path": f"/dev/loop{n}", "status": "online", "size_bytes": 384 << 20,
                           "partitions": [
                dict(member, zone_idx=4, start_byte=4 << 20, span_bytes=64 << 20)]})
        self.zone = {"zone_idx": 4, "md_path": "/dev/md/trtest_z4", "members": self.members, "raid_level": "raid5",
                     "raid_devices": 4, "start_byte": 4 << 20, "span_bytes": 64 << 20}
        self.state = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/pool", "drives": drives,
                      "zones": [self.zone], "unprotected_tails": [], "min_zone_bytes": 64 << 20}
        self.roster = self.tmp / "block" / "md127" / "md"
        self.roster.mkdir(parents=True)

    def flags(self, **states):
        for name, value in states.items():
            entry = self.roster / f"dev-{name}"
            entry.mkdir(exist_ok=True)
            (entry / "state").write_text(value + "\n")

    def part(self, did):
        return next(d for d in self.state["drives"] if d["drive_id"] == did)["partitions"][0]

    def sysfs(self, stack):
        stack.enter_context(mock.patch.object(faults, "MD_SYSFS", self.tmp / "block"))


class VerdictTests(Pool):
    def test_only_a_faulty_flag_is_a_verdict(self):
        self.flags(loop1p5="faulty,blocked", loop2p5="blocked", loop3p5="write_mostly,in_sync", loop4p5="spare")
        with ExitStack() as stack:
            self.sysfs(stack)
            self.assertEqual(faults.faulty_members(self.zone, "/dev/md127"), {("d1", 5)})

    def test_an_array_without_an_md_directory_gives_no_verdict(self):
        with ExitStack() as stack:
            self.sysfs(stack)
            self.assertEqual(faults.faulty_members(self.zone, "/dev/md126"), set())

    def test_a_roster_that_cannot_be_read_stops_the_repair(self):
        (self.roster / "dev-loop1p5").mkdir()
        with ExitStack() as stack:
            self.sysfs(stack)
            with self.assertRaisesRegex(TranscendSysError, "cannot read the member states of /dev/md127"):
                faults.faulty_members(self.zone, "/dev/md127")

    def test_an_oversized_roster_is_refused_after_reading_one_entry_too_many(self):
        consumed = []

        def endless(_self, _pattern):
            for n in range(faults.MAX_ROSTER + 2):
                if n > faults.MAX_ROSTER:
                    raise AssertionError("the roster was read past its bound")
                consumed.append(n)
                yield self.roster / f"dev-loop{n}p9"
        with ExitStack() as stack:
            self.sysfs(stack)
            stack.enter_context(mock.patch.object(type(self.roster), "glob", endless))
            with self.assertRaisesRegex(TranscendSysError, "cannot read the member roster"):
                faults.faulty_members(self.zone, "/dev/md127")
        self.assertEqual(len(consumed), faults.MAX_ROSTER + 1)

    def test_an_oversized_roster_is_refused(self):
        self.flags(**{f"loop{n}p9": "in_sync" for n in range(faults.MAX_ROSTER + 1)})
        with ExitStack() as stack:
            self.sysfs(stack)
            with self.assertRaisesRegex(TranscendSysError, "cannot read the member roster"):
                faults.faulty_members(self.zone, "/dev/md127")


class RecordTests(Pool):
    def test_a_verdict_is_recorded_once_and_an_earlier_one_stays(self):
        self.assertTrue(faults.record_failures(self.state, self.zone, {("d1", 5)}, "md_faulty", "old"))
        self.assertFalse(faults.record_failures(self.state, self.zone, {("d1", 5)}, "md_unheld", "new"))
        self.assertEqual(self.part("d1")["md_failure"], {"zone_idx": 4, "md_uuid": "old", "reason": "md_faulty"})

    def test_a_slice_outside_the_zone_or_without_a_record_is_refused(self):
        other = {"part_num": 6, "part_path": "/dev/loop1p6", "zone_idx": 5, "start_byte": 68 << 20, "span_bytes": 64 << 20}
        self.state["drives"][0]["partitions"].append(dict(other))
        with self.assertRaisesRegex(TranscendSysError, "not a member of zone 4"):
            faults.record_failures(self.state, self.zone, {("d1", 6)}, "md_faulty", "old")
        self.assertEqual(self.state["drives"][0]["partitions"][1], other)
        self.state["drives"][0]["partitions"].pop()
        self.state["drives"][0]["partitions"] = []
        with self.assertRaisesRegex(TranscendSysError, "no partition record"):
            faults.record_failures(self.state, self.zone, {("d1", 5)}, "md_faulty", "old")

    def test_verdicts_are_copied_onto_the_saved_state_which_keeps_an_earlier_one(self):
        saved = deepcopy(self.state)
        faults.record_failures(self.state, self.zone, {("d1", 5), ("d2", 5)}, "md_faulty", "new")
        saved["drives"][1]["partitions"][0]["md_failure"] = {"zone_idx": 4, "md_uuid": "old", "reason": "md_unheld"}
        self.assertTrue(faults.copy_verdicts(self.state, saved))
        self.assertEqual([d["partitions"][0].get("md_failure", {}).get("md_uuid") for d in saved["drives"]],
                         ["new", "old", None, None])
        self.assertFalse(faults.copy_verdicts(self.state, saved))
        saved["drives"][0]["partitions"] = []
        with self.assertRaisesRegex(TranscendSysError, "no saved partition record"):
            faults.copy_verdicts(self.state, saved)

    def test_a_partial_clear_fault_records_held_and_unheld_slices_apart(self):
        paths = [m["part_path"] for m in self.members]
        fault = KickedMemberFault("/dev/md127", frozenset(paths[1:3]), frozenset(paths[2:3]))
        self.assertTrue(faults.record_kicked(self.state, self.zone, fault, "old"))
        self.assertEqual([self.part(d).get("md_failure", {}).get("reason") for d in ("d1", "d2", "d3", "d4")],
                         [None, "md_faulty", "md_unheld", None])

    def test_a_partial_clear_fault_on_a_stranger_is_refused(self):
        for fault, message in ((KickedMemberFault("/dev/md127", frozenset({"/dev/loop9p5"})), "not one of its members"),
                               (KickedMemberFault("/dev/md127", frozenset(), frozenset({self.members[0]["part_path"]})),
                                "not one of its failed members")):
            with self.subTest(fault=fault), self.assertRaisesRegex(TranscendSysError, message):
                faults.record_kicked(self.state, self.zone, fault, "old")
            self.assertEqual(faults.report(self.state), [])


class LifecycleTests(Pool):
    def test_an_already_quarantined_slice_is_left_out_without_a_verdict(self):
        self.part("d3")["reclaim_failed"] = True
        self.assertEqual(faults.excluded(self.state), {("d3", 5)})
        self.assertEqual((faults.pending_zones(self.state), faults.report(self.state)), (set(), []))

    def test_a_recorded_slice_still_in_its_zone_keeps_the_zone_degraded_and_is_not_yet_quarantined(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        self.assertEqual(faults.excluded(self.state), {("d2", 5)})
        self.assertEqual(faults.pending_zones(self.state), {4})
        self.assertEqual(faults.finalize(self.state), set())
        self.assertEqual(faults.report(self.state), [{"drive_id": "d2", "part_num": 5, "zone_idx": 4,
                                                      "reason": "md_faulty"}])

    def test_once_the_zone_leaves_it_out_the_slice_is_quarantined(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        self.zone["members"] = [m for m in self.members if m["drive_id"] != "d2"]
        self.state["unprotected_tails"] = [{"drive_id": "d2", "part_num": 5}, {"drive_id": "d3", "part_num": 7}]
        self.assertEqual(faults.finalize(self.state), {("d2", 5)})
        part = self.part("d2")
        self.assertEqual((part["reclaim_failed"], part["zone_idx"], part["md_failure"]["reason"]), (True, None, "md_faulty"))
        self.assertEqual(part["left_zone"], 4, "assemble recognises the slice's old array by it")
        self.assertEqual(self.state["unprotected_tails"], [{"drive_id": "d3", "part_num": 7}])
        self.assertEqual((faults.pending_zones(self.state), faults.report(self.state)), (set(), []))
        self.assertEqual(ops._quarantined_slices(self.state)[0]["reason"], "md_faulty")


class RebuildTests(Pool):
    """The ordinary repair of zone 4: _reprotect_one_zone with md127 as the live array."""

    def rebuild(self, *, evacuated=None):
        commands, created, saves = [], [], []
        self.events = []

        def evacuate(*_args):
            self.events.append("evacuate")
            if evacuated:
                evacuated()

        def stop(_path):
            self.events.append("stop")
            shutil.rmtree(self.roster)  # the stopped array's member states are gone

        def run(argv, **_kwargs):
            commands.append(list(argv))
            self.events.append(argv[1])

        def create(path, level, parts, **_kwargs):
            self.events.append("create")
            created.append((level, parts))
            return "/dev/md113"
        with ExitStack() as stack:
            self.sysfs(stack)
            for name, value in (("btrfs_device_count", lambda _mnt: 3), ("stop_md_zone", stop), ("run_cmd", run),
                                ("evacuate_btrfs_device", evacuate), ("array_uuid", lambda *_a: "old"),
                                ("read_md_state", lambda _path: {"present": self.roster.is_dir(), "real_dev": "/dev/md127"}),
                                ("create_md_zone", create)):
                stack.enter_context(mock.patch.object(ops, name, value))
            stack.enter_context(mock.patch.object(ops.recovery_names, "begin_rebuild", return_value=None))
            stack.enter_context(mock.patch("transcend_returning_alias.sibling_sources", return_value=[]))
            stack.enter_context(mock.patch("transcend_returning_alias.remember_siblings"))
            updated = ops._reprotect_one_zone(z=self.zone, state=self.state, mountpoint="/pool",
                                              surviving_ids={"d1", "d2", "d3", "d4"},
                                              drive_by_id={d["drive_id"]: d for d in self.state["drives"]},
                                              save=lambda: (saves.append(1), self.events.append("save")))
        return updated, commands, created, saves

    def zeroed(self, commands):
        return [c[-1] for c in commands if c[:2] == ["mdadm", "--zero-superblock"]]

    def test_a_recorded_slice_is_cleared_with_the_old_array_but_left_out_of_the_new_one(self):
        faults.record_failures(self.state, self.zone, {("d1", 5)}, "md_faulty", "old")
        updated, commands, created, _ = self.rebuild()
        paths = [m["part_path"] for m in self.members]
        self.assertEqual(created, [("raid5", paths[1:])])
        self.assertEqual(self.zeroed(commands), paths)
        self.assertEqual([m["drive_id"] for m in updated["members"]], ["d2", "d3", "d4"])

    def test_a_member_md_fails_during_the_evacuation_is_recorded_before_the_stop_and_left_out(self):
        updated, commands, created, saves = self.rebuild(evacuated=lambda: self.flags(loop3p5="faulty"))
        self.assertEqual(self.part("d3")["md_failure"], {"zone_idx": 4, "md_uuid": "old", "reason": "md_faulty"})
        self.assertEqual((len(saves), [m["drive_id"] for m in updated["members"]]), (1, ["d1", "d2", "d4"]))
        self.assertEqual(len(self.zeroed(commands)), 4)
        order = [e for e in self.events if e in ("evacuate", "save", "stop", "create")]
        self.assertEqual(order, ["evacuate", "save", "stop", "create"])

    def test_a_roster_unreadable_after_the_evacuation_stops_the_repair_before_the_stop(self):
        with self.assertRaisesRegex(TranscendSysError, "cannot read the member states"):
            self.rebuild(evacuated=lambda: (self.roster / "dev-loop3p5").mkdir())
        self.assertEqual([e for e in self.events if e in ("stop", "create", "--zero-superblock")], [])

    def test_without_enough_members_left_the_zone_is_dropped_and_the_failed_slices_are_no_tails(self):
        self.state["redundancy"] = "ddr"
        faults.record_failures(self.state, self.zone, {("d1", 5), ("d2", 5)}, "md_faulty", "old")
        updated, _, created, _ = self.rebuild()
        self.assertIsNone(updated)
        self.assertEqual(created, [])
        self.assertEqual(sorted(t["drive_id"] for t in self.state["unprotected_tails"]), ["d3", "d4"])


class RepairTests(Pool):
    """cmd_reprotect: md's verdict is saved before any repair command, and quarantined after the rebuild."""

    def reprotect(self, *, degraded=frozenset({4}), rebuild=lambda **_k: None, prepare=lambda *_a: False,
                  uuid=lambda *_a: "old", finish=lambda *_a: None):
        self.snapshots, self.disk = [], deepcopy(self.state)

        def save(_dir, _pool, state):
            self.snapshots.append(deepcopy(state))
            self.disk = deepcopy(state)
        with ExitStack() as stack:
            self.sysfs(stack)
            stack.enter_context(mock.patch.object(ops, "save_state", save))
            stack.enter_context(mock.patch.object(ops, "load_state", lambda _d, _p: deepcopy(self.disk)))
            for name, value in (("pool_lock", lambda *_a: ExitStack()), ("_is_mounted", lambda _m: True),
                                ("_load_operational_state", lambda *_a, **_k: self.state),
                                ("_surviving_ids_and_degraded", lambda _s: ({"d1", "d2", "d3", "d4"}, set(degraded))),
                                ("read_md_state", lambda _p: {"present": True, "real_dev": "/dev/md127"}),
                                ("array_uuid", uuid), ("_check_shrink_headroom", lambda **_k: None),
                                ("_apply_reprotect_zones", rebuild), ("cmd_status", lambda **_k: {})):
                stack.enter_context(mock.patch.object(ops, name, value))
            stack.enter_context(mock.patch.object(ops.reclaim, "prepare", side_effect=prepare))
            stack.enter_context(mock.patch.object(ops.reclaim, "finish", side_effect=finish))
            return ops.cmd_reprotect(pool="trtest", state_dir="/s", loop_only=True)

    def saved_verdict(self, did):
        """md's verdict on did's slice in the last save so far, or None."""
        last = self.snapshots[-1] if self.snapshots else None
        return next(d for d in last["drives"] if d["drive_id"] == did)["partitions"][0].get("md_failure") if last else None

    def test_the_verdict_is_saved_before_the_repair_and_the_slice_quarantined_after_it(self):
        self.flags(loop2p5="faulty", loop1p5="in_sync")
        seen = []

        def rebuild(**_kwargs):
            seen.append(("rebuild", self.saved_verdict("d2")["reason"]))
            self.zone["members"] = [m for m in self.members if m["drive_id"] != "d2"]
        self.reprotect(rebuild=rebuild, prepare=lambda *_a: seen.append(("reclaim", self.saved_verdict("d2")["reason"])))
        self.assertEqual(seen, [("reclaim", "md_faulty"), ("rebuild", "md_faulty")])
        self.assertEqual((self.part("d2")["reclaim_failed"], self.part("d2")["zone_idx"]), (True, None))
        self.assertEqual(len(self.snapshots), 2)

    def test_reclaim_finds_the_verdict_saved_when_it_takes_the_zone(self):
        self.flags(loop2p5="faulty")
        seen = []
        self.reprotect(prepare=lambda *_a: True, finish=lambda *_a: seen.append(self.saved_verdict("d2")["reason"]))
        self.assertEqual(seen, ["md_faulty"])

    def test_a_roster_that_cannot_be_read_stops_the_repair_before_any_command(self):
        (self.roster / "dev-loop2p5").mkdir()
        touched = []
        with self.assertRaisesRegex(TranscendSysError, "cannot read the member states"):
            self.reprotect(rebuild=lambda **_k: touched.append("rebuild"), prepare=lambda *_a: touched.append("reclaim"))
        self.assertEqual((touched, self.snapshots), ([], []))

    def test_without_its_uuid_a_verdict_is_still_recorded_and_saved(self):
        def unreadable(*_args):
            raise TranscendSysError("cannot verify md UUID at /dev/md127")
        self.flags(loop2p5="faulty")
        self.reprotect(uuid=unreadable)
        self.assertEqual(self.part("d2")["md_failure"], {"zone_idx": 4, "md_uuid": None, "reason": "md_faulty"})
        self.assertEqual(self.saved_verdict("d2")["md_uuid"], None)

    def test_with_nothing_degraded_a_slice_its_zone_already_omits_is_quarantined_and_saved(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        self.zone["members"] = [m for m in self.members if m["drive_id"] != "d2"]
        self.reprotect(degraded=frozenset())
        self.assertEqual((self.part("d2")["reclaim_failed"], len(self.snapshots)), (True, 1))
        self.reprotect(degraded=frozenset())
        self.assertEqual(self.snapshots, [])

    def test_a_zone_that_still_lists_a_recorded_slice_is_degraded_even_when_md_is_healthy(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        live = {"present": True, "degraded": 0, "real_dev": "/dev/md127"}
        with mock.patch.object(ops, "read_md_state", return_value=live), \
                mock.patch.object(ops, "_drive_present", return_value=True), \
                mock.patch.object(ops, "_active_md_members", return_value={m["part_path"] for m in self.members}):
            self.assertEqual(ops._surviving_ids_and_degraded(self.state), ({"d1", "d2", "d3", "d4"}, {4}))

    def test_the_headroom_check_counts_the_zone_without_the_recorded_slice(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        seen = []
        with mock.patch.object(ops, "_quarantine_bound", side_effect=lambda s, ids, loss, blocked: seen.append(blocked) or loss), \
                mock.patch.object(ops, "btrfs_usage", return_value={"used_bytes": 0}):
            ops._check_shrink_headroom(pool="trtest", state=self.state, surviving_ids={"d1", "d2", "d3", "d4"},
                                       mountpoint="/pool", margin=0.9)
        self.assertEqual(seen, [{("d2", 5)}])


class SetRedundancyTests(Pool):
    """set-redundancy rebuilds every zone; a verdict found during an evacuation is saved there too."""

    def test_a_verdict_found_mid_conversion_is_saved_without_the_half_converted_state(self):
        online = [ops.DriveSpec(drive_id=f"d{n}", path=f"/dev/loop{n}", size_bytes=384 << 20) for n in range(1, 5)]
        self.state["unprotected_tails"] = [{"drive_id": "d4", "part_num": 6, "start_byte": 68 << 20, "span_bytes": 1 << 20}]
        disk, saves = deepcopy(self.state), []

        def rebuild(**kwargs):
            faults.record_failures(kwargs["state"], kwargs["z"], {("d2", 5)}, "md_faulty", "old")
            kwargs["save"]()
            return kwargs["z"]
        with ExitStack() as stack:
            for name, value in (("pool_lock", lambda *_a: ExitStack()), ("_is_mounted", lambda _m: True),
                                ("_load_operational_state", lambda *_a, **_k: self.state),
                                ("btrfs_device_count", lambda _m: 3), ("_collect_drive_views", lambda _d: (online, [])),
                                ("btrfs_usage", lambda _m: {"used_bytes": 0}), ("_reprotect_one_zone", rebuild),
                                ("promote_upper_bands", lambda **_k: None), ("cmd_status", lambda **_k: {}),
                                ("load_state", lambda _d, _p: deepcopy(disk)),
                                ("save_state", lambda d, p, state: saves.append(deepcopy(state)))):
                stack.enter_context(mock.patch.object(ops, name, value))
            ops.cmd_set_redundancy(pool="trtest", target_redundancy="ddr", state_dir="/s", loop_only=True)
        midway, final = saves
        self.assertEqual((midway["redundancy"], midway["unprotected_tails"]), ("sdr", disk["unprotected_tails"]))
        self.assertEqual(midway["drives"][1]["partitions"][0]["md_failure"]["reason"], "md_faulty")
        self.assertEqual(final["redundancy"], "ddr")


class StatusTests(Pool):
    def test_status_lists_a_recorded_slice_and_projects_without_it(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        self.zone["usable_bytes"] = 192 << 20
        online = [ops.DriveSpec(drive_id=f"d{n}", path=f"/dev/loop{n}", size_bytes=384 << 20) for n in range(1, 5)]
        blocked = []
        with ExitStack() as stack:
            for name, value in (("_load_operational_state", lambda *_a, **_k: self.state), ("_is_mounted", lambda _m: True),
                                ("btrfs_usage", lambda _m: {"device_size_bytes": 0, "used_bytes": 0, "free_est_bytes": 0}),
                                ("_collect_zone_views", lambda *_a: ([], 0, 0)), ("_collect_drive_views", lambda _d: (online, [])),
                                ("_removal_report", lambda *_a: {}),
                                ("_quarantine_bound", lambda s, ids, loss, b: blocked.append(set(b)) or loss)):
                stack.enter_context(mock.patch.object(ops, name, value))
            status = ops.cmd_status(pool="trtest", state_dir="/s", loop_only=True)
        self.assertEqual(status["md_failed_slices"], [{"drive_id": "d2", "part_num": 5, "zone_idx": 4, "reason": "md_faulty"}])
        self.assertTrue(blocked)
        self.assertTrue(all(b == {("d2", 5)} for b in blocked))


class PendingRemovalTests(Pool):
    def test_the_recovery_survivors_leave_a_recorded_slice_out(self):
        faults.record_failures(self.state, self.zone, {("d2", 5)}, "md_faulty", "old")
        with mock.patch.object(resume, "read_md_state", return_value={"present": False}), \
                mock.patch.object(resume, "partlabel_path", side_effect=lambda label: str(self.tmp / label)):
            for member in self.members:
                (self.tmp / f"trtest_{member['drive_id']}_p5").touch()
            survivors = resume._surviving_zone_members(self.state, self.zone, lambda _p: True, None)
        self.assertEqual([m["drive_id"] for m in survivors], ["d1", "d3", "d4"])


if __name__ == "__main__":
    unittest.main()
