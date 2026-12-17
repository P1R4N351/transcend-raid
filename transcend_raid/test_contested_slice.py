"""A slice that two saved partition records claim.

One record was eligible for the retired cleanup and the other was not. The name restoration filtered the records first
and then saw one claim, so it stopped the shared holder; the cleanup that follows found no holder and cleared both
signatures. The claim is now judged over every saved record, before a stop and before a clear."""
import os
from copy import deepcopy
from unittest.mock import Mock, patch

import transcend_quarantine as quarantine
import transcend_rebuild_alias as alias
import transcend_retired as retired
import transcend_returning_group as group
from test_retired_shared_holder import SharedHolderFixture
from transcend_sys import TranscendSysError

ROSTER = {9: ("/dev/md122", "new")}


class ContestedFixture(SharedHolderFixture):
    def setUp(self):
        super().setUp()
        for did, part in self.parts.items():
            part["partuuid"] = f"g-{did}"
        self.zeroed = []
        self.mock(quarantine, "run_cmd", side_effect=self.zero)
        self.mock(quarantine, "_durably_blank", side_effect=lambda state, member, record: self.signed[member["part_path"]] is None)
        self.mock(retired, "_mounted_members", return_value=ROSTER)

    def zero(self, args, **_kwargs):
        self.assertEqual(args[:2], ["mdadm", "--zero-superblock"])
        self.zeroed.append(args[2])
        self.signed[args[2]] = None
        return Mock(returncode=0)

    def duplicate(self, did="d1", first=False, **change):
        """A second record for the slice, saved for another array and not eligible for cleanup unless told otherwise."""
        dup = dict(deepcopy(self.parts[did]), **{"reclaim_failed": False, **change})
        dup["quarantine_cleanup"]["md_uuid"] = "other"
        rows = self.state["drives"][int(did[1])]["partitions"]
        rows.insert(0 if first else len(rows), dup)
        return rows, dup

    def records_left(self):
        return {d["drive_id"]: sum("quarantine_cleanup" in p for p in d["partitions"]) for d in self.state["drives"]}


class ContestedTests(ContestedFixture):
    def contested(self, did="d1"):
        return quarantine.contested(self.state, self.member(did))

    def test_one_record_for_a_slice_does_not_contest_it(self):
        self.assertEqual((self.contested("d0"), self.contested("d1")), (False, False))

    def test_a_second_record_contests_it_by_number_by_node_and_by_guid_alone(self):
        elsewhere = str(self.root / "loop5p9")
        only = {"number": {"part_path": elsewhere, "partuuid": "g-x"}, "node": {"part_num": 9, "partuuid": "g-x"},
                "guid": {"part_num": 9, "part_path": elsewhere}, "detached": {"part_num": 9, "part_path": "/dev/loop1p2#detached-d1"}}
        for key, change in only.items():
            with self.subTest(key=key):
                rows, dup = self.duplicate(**change)
                self.assertEqual((self.contested("d0"), self.contested("d1")), (False, True))
                rows.remove(dup)

    def test_a_guid_known_only_from_the_other_record_still_counts(self):
        self.duplicate(part_num=9, part_path=str(self.root / "loop5p9"))
        bare = {"drive_id": "d1", "part_num": 2, "part_path": self.paths["d1"]}
        self.assertTrue(quarantine.contested(self.state, bare))

    def test_a_record_on_another_drive_can_contest_it(self):
        rows = self.state["drives"][0]["partitions"]
        rows.append({"part_num": 7, "part_path": self.paths["d1"], "zone_idx": 4})
        self.assertEqual((self.contested("d0"), self.contested("d1")), (False, True))

    def test_records_without_a_guid_do_not_contest_each_other(self):
        for part in self.parts.values():
            del part["partuuid"]
        self.assertEqual((self.contested("d0"), self.contested("d1")), (False, False))


class RestoreThenReplayTests(ContestedFixture):
    """The order of cmd_assemble: restore the zone's name, then replay the retired cleanup."""

    def setUp(self):
        super().setUp()
        self.link = self.root / "dev-md" / "trtest_z1"
        self.link.parent.mkdir()
        self.link.symlink_to("/dev/md127")
        self.zone["md_path"] = str(self.link)
        self.mock(alias, "_verify_members", return_value="new")
        self.mock(alias, "_registered_id")
        self.mock(alias, "run_cmd", return_value=Mock(returncode=0))

    def stop(self, args, **kwargs):
        result = super().stop(args, **kwargs)
        self.link.unlink()
        return result

    def assemble(self):
        binding = ("/dev/md122", "new", alias._records(self.state, self.zone), True)
        try:
            alias._restore_name(self.state, self.zone, binding, ROSTER, Mock(), {1: "/dev/md122"})
            error = ""
        except TranscendSysError as exc:
            error = str(exc)
        retired.replay_retired(self.state)
        return error

    def test_an_ineligible_duplicate_keeps_the_holder_both_signatures_and_both_records(self):
        for did in ("d0", "d1"):
            for first in (True, False):
                for eligible in (True, False):
                    with self.subTest(duplicated=did, first=first, eligible=eligible):
                        self.setUp()
                        rows, dup = self.duplicate(did, first, reclaim_failed=eligible)
                        for attempt in ("assemble", "monitor"):
                            self.assertIn("canonical MD name is occupied", self.assemble())
                            self.assertEqual((self.stops, self.zeroed), ([], []), attempt)
                            self.assertEqual(self.records_left(), {"d0": 1, "d1": 1, did: 2})
                        rows.remove(dup)
                        self.assertEqual(self.assemble(), "")
                        self.assertEqual((self.stops, sorted(self.zeroed)), (["/dev/md127"], sorted(self.paths.values())))
                        self.assertEqual(self.records_left(), {"d0": 0, "d1": 0})
                        self.assertEqual(os.readlink(self.link), "/dev/md122")

    def test_a_contested_slice_alone_in_the_holder_keeps_it(self):
        (self.disk / "slaves" / os.path.basename(self.paths["d0"])).unlink()
        self.holders[self.paths["d0"]] = set()
        self.duplicate("d1")
        self.assertIn("canonical MD name is occupied", self.assemble())
        self.assertEqual((self.stops, self.zeroed, self.records_left()), ([], [self.paths["d0"]], {"d0": 0, "d1": 2}))


class ChokePointTests(ContestedFixture):
    def test_without_a_holder_only_the_slice_recorded_once_is_cleared(self):
        for path in self.paths.values():
            self.holders[path] = set()
        self.duplicate("d1")
        retired.replay_retired(self.state)
        self.assertEqual((self.zeroed, self.records_left()), ([self.paths["d0"]], {"d0": 0, "d1": 2}))

    def test_the_clear_itself_refuses_a_contested_slice(self):
        self.holders[self.paths["d1"]] = set()
        rows, dup = self.duplicate("d1")
        self.assertFalse(quarantine._clear(self.state, self.member("d1"), self.records["d1"]))
        self.assertEqual(self.zeroed, [])
        rows.remove(dup)
        self.assertTrue(quarantine._clear(self.state, self.member("d1"), self.records["d1"]))
        self.assertEqual(self.zeroed, [self.paths["d1"]])

    def test_a_returning_cohort_with_a_contested_slice_is_refused(self):
        entries = [(self.member(did), dict(self.records[did], generations={"old": ["raid5", 4]})) for did in self.paths]
        slots = {self.paths["d0"]: 0, self.paths["d1"]: 1}
        with patch.object(group, "_read_mounts", return_value={}), patch.object(alias, "_md_identity", return_value="old"), \
                patch.object(group, "_role", side_effect=lambda path, layout: slots[path]):
            self.assertEqual(len(group._cohort(self.state, self.zone, entries, ("/dev/md127", "old"), ROSTER)), 2)
            self.duplicate("d1")
            with self.assertRaisesRegex(TranscendSysError, "not the exact inactive excluded array"):
                group._cohort(self.state, self.zone, entries, ("/dev/md127", "old"), ROSTER)
