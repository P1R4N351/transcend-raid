"""The parked claimant of a zone's name holds the recorded retired slice and a slice of a drive that left the
pool. The resumed remove may stop it only when every further slice is proven retired; otherwise it names the slice."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import transcend_rebuild_alias as alias
import transcend_retired as retired
from transcend_sys import TranscendSysError

BAND = {"start_byte": 4 << 20, "span_bytes": 64 << 20}


class Parked(unittest.TestCase):
    """md123 holds d1's recorded slice (loop0p5) and d2's slice (loop5p5); d2 has status removed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="test51-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.anchor = str(self.tmp / "loop0p5")
        Path(self.anchor).touch()
        drives = [{"drive_id": "d1", "status": "online", "partitions": [
            dict(BAND, part_num=5, part_path=self.anchor, zone_idx=None, reclaim_failed=True, partuuid="guid-d1")]},
                  {"drive_id": "d2", "status": "removed", "partitions": [
            dict(BAND, part_num=5, part_path="/dev/loop5p5", zone_idx=4, partuuid="guid-d2")]}]
        members = []
        for n in (3, 4, 5):
            member = {"drive_id": f"d{n}", "part_num": 5, "part_path": f"/dev/loop{n + 10}p5"}
            members.append(member)
            drives.append({"drive_id": f"d{n}", "status": "online", "partitions": [
                dict(BAND, part_num=5, part_path=member["part_path"], zone_idx=4, partuuid=f"guid-d{n}")]})
        self.zone = dict(BAND, zone_idx=4, md_path="/dev/md/trtest_z4", members=members)
        self.state = {"pool": "trtest", "drives": drives, "zones": [self.zone]}
        self.pending = {"drive_id": "d5", "parts": {"d3": "guid-d3", "d4": "guid-d4", "d5": "guid-d5"}}
        self.record = {"md_uuid": "retired"}
        self.part = dict(drives[0]["partitions"][0], drive_id="d1")
        self.held = [(self.part, self.record)]
        self.slaves(["loop0p5", "loop5p5"])
        self.sectors = {"loop5p5": (BAND["start_byte"] // 512, BAND["span_bytes"] // 512)}
        self.guids = {"/dev/loop5p5": "guid-d2"}
        self.labels = {"trtest_d2_p5": "/dev/loop5p5"}
        self.uuids = {self.anchor: "retired", "/dev/loop5p5": "retired"}
        self.holders = {self.anchor: {"md123"}, "/dev/loop5p5": {"md123"}, "/dev/md123": set()}

    def returned_drive(self, n):
        """A further drive dN with status removed whose zone-4 slice loopNp5 has every saved identity."""
        did, slave = f"d{n}", f"/dev/loop{n}p5"
        self.state["drives"].append({"drive_id": did, "status": "removed", "partitions": [
            dict(BAND, part_num=5, part_path=slave, zone_idx=4, partuuid=f"guid-{did}")]})
        self.sectors[f"loop{n}p5"] = (BAND["start_byte"] // 512, BAND["span_bytes"] // 512)
        self.guids[slave], self.labels[f"trtest_{did}_p5"] = f"guid-{did}", slave
        self.uuids[slave], self.holders[slave] = "retired", {"md123"}
        return f"loop{n}p5"

    def recorded_slice(self, n):
        """A further retired slice with a cleanup record of its own, on dN, which is still in the pool."""
        path, did = str(self.tmp / f"loop{n}p5"), f"d{n}"
        Path(path).touch()
        part = dict(BAND, part_num=5, part_path=path, zone_idx=None, reclaim_failed=True, partuuid=f"guid-{did}")
        self.state["drives"].append({"drive_id": did, "status": "online", "partitions": [part]})
        self.uuids[path], self.holders[path] = "retired", {"md123"}
        self.held.append((dict(part, drive_id=did), {"md_uuid": "retired"}))
        return f"loop{n}p5"

    def slaves(self, names):
        root = self.tmp / "block" / "md123"
        for entry in (root / "slaves").glob("*") if (root / "slaves").is_dir() else []:
            entry.unlink()
        (root / "slaves").mkdir(parents=True, exist_ok=True)
        for name in names:
            (root / "slaves" / name).touch()  # sysfs links; only their names are read
        (root / "md").mkdir(parents=True, exist_ok=True)
        (root / "md" / "array_state").write_text("inactive\n")

    def fake(self, stack):
        (self.tmp / "class").mkdir(exist_ok=True)
        for slave, (start, size) in self.sectors.items():
            (self.tmp / "class" / slave).mkdir(parents=True, exist_ok=True)
            (self.tmp / "class" / slave / "start").write_text(f"{start}\n")
            (self.tmp / "class" / slave / "size").write_text(f"{size}\n")
        for target, name, value in ((retired, "MD_SYSFS", self.tmp / "block"), (alias, "CLASS_BLOCK", self.tmp / "class"),
                                    (alias, "_partuuid", self.guids.get), (alias, "partlabel_path", lambda label, _own=None: self.labels.get(label)),
                                    (alias.removal, "_member_md", self.uuids.get),
                                    (alias.quarantine, "_holders", lambda path: set(self.holders.get(path, set())))):
            stack.enter_context(mock.patch.object(target, name, value))

    def proven(self):
        with ExitStack() as stack:
            self.fake(stack)
            return alias._proven_returned_slices(self.state, self.zone, "/dev/md123", self.held, self.pending)


class ProofTests(Parked):
    def test_a_slice_of_a_removed_drive_with_its_saved_identity_is_proven(self):
        self.assertEqual(self.proven(), frozenset({"/dev/loop5p5"}))

    def test_a_drive_that_failed_or_was_replaced_counts_as_gone_and_a_missing_or_online_one_does_not(self):
        for status, ok in (("failed", True), ("replaced", True), ("missing", False), ("online", False)):
            with self.subTest(status=status):
                self.state["drives"][1]["status"] = status
                if ok:
                    self.assertEqual(self.proven(), frozenset({"/dev/loop5p5"}))
                else:
                    with self.assertRaisesRegex(TranscendSysError, f"whose status is {status}; nothing was stopped"):
                        self.proven()

    def test_each_identity_proof_is_required(self):
        d2 = self.state["drives"][1]["partitions"][0]
        cases = (("no saved partuuid", lambda: d2.pop("partuuid"), "matches no single saved partition"),
                 ("no partuuid at all", lambda: (d2.pop("partuuid"), self.guids.pop("/dev/loop5p5")),
                  "matches no single saved partition"),
                 ("two records", lambda: self.state["drives"][2]["partitions"][0].update(partuuid="guid-d2"),
                  "matches no single saved partition"),
                 ("enrolled", lambda: self.zone["members"].append({"drive_id": "d2", "part_num": 5}), "still uses"),
                 ("in the journal", lambda: self.pending["parts"].update(d2="guid-d2"), "still uses"),
                 ("the journal's drive", lambda: self.pending.update(drive_id="d2"), "still uses"),
                 ("saved band", lambda: (d2.update(start_byte=68 << 20),
                                         self.sectors.update(loop5p5=((68 << 20) // 512, BAND["span_bytes"] // 512))),
                  "outside zone 4's band"),
                 ("kernel band", lambda: self.sectors.update(loop5p5=(1, 2)), "outside zone 4's band"),
                 ("label", lambda: self.labels.pop("trtest_d2_p5"), "does not carry the label of d2 partition 5"),
                 ("md identity", lambda: self.uuids.update({"/dev/loop5p5": "other"}), "another md identity"),
                 ("holders", lambda: self.holders.update({"/dev/loop5p5": {"md123", "md119"}}), "has other holders"))
        for name, change, message in cases:
            with self.subTest(case=name):
                self.setUp()
                d2 = self.state["drives"][1]["partitions"][0]
                change()
                with self.assertRaisesRegex(TranscendSysError, f"/dev/loop5p5 .*{message}"):
                    self.proven()

    def test_an_unknown_third_slice_stops_the_release(self):
        self.slaves(["loop0p5", "loop5p5", "loop9p5"])
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop9p5 matches no single saved partition; nothing was stopped"):
            self.proven()

    def test_a_claimant_without_the_recorded_slice_or_with_too_many_is_refused(self):
        self.slaves(["loop5p5"])
        with self.assertRaisesRegex(TranscendSysError, r"its members are \['loop5p5'\]"):
            self.proven()
        self.slaves(["loop0p5"] + [f"loop{n}p9" for n in range(alias.MAX_RETURNED + 1)])
        with self.assertRaisesRegex(TranscendSysError, "its members are"):
            self.proven()

    def test_a_claimant_gone_from_sysfs_is_left_to_the_stop_which_reads_the_same_roster(self):
        with ExitStack() as stack:
            self.fake(stack)
            self.assertEqual(alias._proven_returned_slices(self.state, self.zone, "/dev/md99", self.held, self.pending), frozenset())
            self.assertFalse(retired._release_orphan(self.state, self.part, self.record, set(), expected_device="/dev/md99"))

    def test_the_bound_holds_even_when_every_further_slice_would_pass(self):
        names = [self.returned_drive(n) for n in range(20, 20 + alias.MAX_RETURNED)]
        self.slaves(["loop0p5"] + names)
        self.assertEqual(len(self.proven()), alias.MAX_RETURNED)
        self.slaves(["loop0p5"] + names + [self.returned_drive(20 + alias.MAX_RETURNED)])
        with self.assertRaisesRegex(TranscendSysError, "its members are"):
            self.proven()

    def test_two_returned_slices_are_both_proven(self):
        self.slaves(["loop0p5", "loop5p5", self.returned_drive(6)])
        self.assertEqual(self.proven(), frozenset({"/dev/loop5p5", "/dev/loop6p5"}))

    def test_a_second_recorded_slice_has_its_own_proof_and_the_returned_one_still_needs_one(self):
        self.slaves(["loop0p5", "loop5p5", self.recorded_slice(7)])
        self.assertEqual(self.proven(), frozenset({"/dev/loop5p5"}))
        self.state["drives"][1]["status"] = "missing"
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop5p5 belongs to d2, whose status is missing; nothing was stopped"):
            self.proven()

    def test_every_recorded_slice_must_be_in_the_roster(self):
        self.recorded_slice(7)
        with self.assertRaisesRegex(TranscendSysError, r"its members are \['loop0p5', 'loop5p5'\]"):
            self.proven()

    def test_a_claimant_with_only_the_recorded_slice_has_nothing_further_to_prove(self):
        self.slaves(["loop0p5"])
        self.assertEqual(self.proven(), frozenset())


class PartuuidTests(unittest.TestCase):
    def test_exactly_one_partuuid_is_an_identity(self):
        seen = []
        for out, expected in (("guid-a\n", "guid-a"), ("", None), ("guid-a guid-b\n", None)):
            with self.subTest(out=out), mock.patch.object(alias, "run_cmd",
                                                          lambda argv, **_k: seen.append(argv) or SimpleNamespace(stdout=out)):
                self.assertEqual(alias._partuuid("/dev/loop5p5"), expected)
        self.assertEqual(seen[0], ["lsblk", "--nodeps", "--raw", "--noheadings", "--output", "PARTUUID", "/dev/loop5p5"])


class StopTests(Parked):
    """retired._release_orphan stops the claimant only when its roster is exactly the recorded and returned slices."""

    def release(self, returned):
        commands = []

        def run(argv, **_kwargs):
            commands.append(list(argv))
            if argv[:2] == ["mdadm", "--stop"]:  # the stop frees every member; after_stop is a holder that stays
                for path in self.holders:
                    self.holders[path] = set() if self.holders[path] == {"md123"} else self.holders[path]
                self.holders["/dev/loop5p5"] = set(self.after_stop)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        with ExitStack() as stack:
            self.fake(stack)
            stack.enter_context(mock.patch.object(retired, "run_cmd", run))
            stack.enter_context(mock.patch.object(retired.quarantine, "_guid"))
            done = retired._release_orphan(self.state, self.part, self.record, set(), expected_device="/dev/md123",
                                           returned=returned)
        return done, commands

    def setUp(self):
        super().setUp()
        self.after_stop = set()

    def test_the_claimant_is_stopped_with_its_proven_returned_slice(self):
        done, commands = self.release(frozenset({"/dev/loop5p5"}))
        self.assertEqual((done, commands), (True, [["mdadm", "--stop", "/dev/md123"]]))

    def test_without_the_proof_a_two_slice_claimant_is_still_refused(self):
        self.assertEqual(self.release(frozenset()), (False, []))

    def test_a_returned_slice_must_still_be_in_the_roster_and_carry_the_retired_uuid_at_the_stop(self):
        self.slaves(["loop0p5"])
        self.assertEqual(self.release(frozenset({"/dev/loop5p5"})), (False, []))
        self.slaves(["loop0p5", "loop5p5"])
        self.uuids["/dev/loop5p5"] = "other"
        self.assertEqual(self.release(frozenset({"/dev/loop5p5"})), (False, []))

    def test_two_returned_slices_are_stopped_together_and_each_is_checked(self):
        self.slaves(["loop0p5", "loop5p5", self.returned_drive(6)])
        both = frozenset({"/dev/loop5p5", "/dev/loop6p5"})
        self.assertEqual(self.release(both), (True, [["mdadm", "--stop", "/dev/md123"]]))
        self.uuids["/dev/loop6p5"] = "other"
        self.assertEqual(self.release(both), (False, []))

    def test_a_returned_slice_still_held_after_the_stop_fails_the_release(self):
        self.after_stop = {"md119"}
        done, commands = self.release(frozenset({"/dev/loop5p5"}))
        self.assertEqual((done, len(commands)), (False, 1))


class ReleaseTests(Parked):
    """release_parked_rebuild_name hands the proven slices to the stop, or names the one it cannot prove."""

    def release(self, *, real_stop=False, before_link=lambda: None, before_stop=None):
        calls, self.stops = [], []

        def stop(argv, **_kwargs):
            self.stops.append(list(argv))
            self.holders.update({self.anchor: set(), "/dev/loop5p5": set()})
            return SimpleNamespace(returncode=0)
        with ExitStack() as stack:
            self.fake(stack)
            for name, value in (("_records", lambda *_a: self.held),
                                ("_blank_rebuild_evidence", lambda *_a: ("members", "uuid")),
                                ("_map_matches_component", lambda *_a: True), ("_md_identity", lambda *_a: "retired"),
                                ("_verify_excluded_records", lambda *_a: None),
                                ("zone_link_snapshot", lambda *_a: before_link()),
                                ("run_cmd", lambda *_a, **_k: SimpleNamespace(returncode=0)),
                                ("remove_stopped_zone_link", lambda *_a: None)):
                stack.enter_context(mock.patch.object(alias, name, value))
            for name, value in (("_mounted_members", lambda *_a: {1: ("/dev/md124", "live")}),
                                ("_matches_journal_roster", lambda *_a: True), ("run_cmd", stop)):
                stack.enter_context(mock.patch.object(retired, name, value))
            if not real_stop:
                stack.enter_context(mock.patch.object(retired, "_release_orphan",
                                                      lambda *a, **k: calls.append(k.get("returned")) or True))
            stack.enter_context(mock.patch.object(alias.quarantine, "_guid"))
            stack.enter_context(mock.patch.object(alias.removal, "_membership", return_value=set()))
            holders = iter([("/dev/md123", None), ("/dev/md123", None), (None, None)])  # claim, before stop, after
            stack.enter_context(mock.patch.object(alias, "_rebuild_name_holder", lambda _p: next(holders)))
            alias.release_parked_rebuild_name(self.state, self.zone, self.pending, before_stop=before_stop)
        return calls

    def test_the_proven_returned_slice_is_handed_to_the_stop(self):
        self.assertEqual(self.release(), [frozenset({"/dev/loop5p5"})])

    def test_with_the_real_stop_the_claimant_is_stopped_once(self):
        self.release(real_stop=True)
        self.assertEqual(self.stops, [["mdadm", "--stop", "/dev/md123"]])

    def test_a_claimant_of_two_recorded_slices_and_a_returned_one_is_stopped_once(self):
        self.slaves(["loop0p5", "loop5p5", self.recorded_slice(7)])
        self.release(real_stop=True)
        self.assertEqual(self.stops, [["mdadm", "--stop", "/dev/md123"]])

    def test_a_second_slice_without_its_record_or_claimed_by_two_records_stops_nothing(self):
        self.slaves(["loop0p5", "loop5p5", self.recorded_slice(7)])
        second = self.held.pop()
        with self.assertRaisesRegex(TranscendSysError, "loop7p5 matches no single saved partition; nothing was stopped"):
            self.release(real_stop=True)
        self.assertEqual(self.stops, [])
        self.held.append(second)
        self.state["drives"][-1]["partitions"].append(dict(self.state["drives"][-1]["partitions"][0], reclaim_failed=False))
        with self.assertRaisesRegex(TranscendSysError, "cannot release the inactive retired rebuild-name claimant"):
            self.release(real_stop=True)
        self.assertEqual(self.stops, [])

    def test_a_slice_joining_after_the_proof_stops_nothing(self):
        def join():
            self.slaves(["loop0p5", "loop5p5", self.returned_drive(6)])
        with self.assertRaisesRegex(TranscendSysError, "cannot release the inactive retired rebuild-name claimant"):
            self.release(real_stop=True, before_link=join)
        self.assertEqual(self.stops, [])

    def test_a_slice_joining_while_the_state_is_saved_stops_nothing(self):
        """The save before the stop takes time, and udev can add a slice to a parked array at any moment."""
        for change in (lambda: self.slaves(["loop0p5", "loop5p5", self.returned_drive(6)]), lambda: self.slaves(["loop0p5"])):
            self.slaves(["loop0p5", "loop5p5"])
            with self.assertRaisesRegex(TranscendSysError, "cannot release the inactive retired rebuild-name claimant"):
                self.release(real_stop=True, before_stop=change)
            self.assertEqual(self.stops, [])

    def test_a_slice_that_cannot_be_proven_is_named_and_nothing_is_stopped(self):
        self.state["drives"][1]["status"] = "missing"
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop5p5 belongs to d2, whose status is missing"):
            self.release()


if __name__ == "__main__":
    unittest.main()
