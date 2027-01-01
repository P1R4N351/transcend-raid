"""The pool's file says which drives each zone runs without, for a start at which only such a drive is attached.

A mirror ran on without d1. Later the machine was started with d1 alone. Its superblock shows both drives in service, so nothing on it tells that it is old.
The pool started without a word, with the state from before d1 had dropped out."""
import fcntl
import json
import os
import re
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_dirty_start as dirty
import transcend_last_write as last_write
import transcend_ops as ops
import transcend_service_record as service
import transcend_sys as storage
import transcendraid as cli
from test_dirty_start import numbered
from test_undone_start import block, saved
from transcend_sys import DoubtfulDisksError, TranscendSysError


def a_zone(idx, *drives):
    return {"zone_idx": idx, "md_path": f"/dev/md/tank_z{idx}", "members": [{"drive_id": did, "part_path": f"/dev/{did}p{idx + 1}"} for did in drives]}


def view(idx, degraded=0, **more):
    return {"zone_idx": idx, "real_dev": f"/dev/md{idx}", "degraded": degraded, **more}


class RecordTests(unittest.TestCase):
    """md runs zone 0 without d2, and zone 1 with all its drives."""

    ZONES = [a_zone(0, "d0", "d1", "d2"), a_zone(1, "d1", "d2")]

    def record(self, *views, saved=None, members=("d0p1", "d1p1")):
        """It is noon now, which is 12. Most of the drives on record have been out of service since 7."""
        state = {"zones": self.ZONES, **({} if saved is None else {"out_of_service": saved})}
        asked = []
        found = service.record(state, views, lambda device: asked.append(device) or {f"/dev/{name}" for name in members}, 12)
        self.assertEqual(state.get("out_of_service"), saved, "the caller saves it")
        self.asked = asked
        return found

    def test_it_names_the_drives_whose_slices_the_array_lacks(self):
        self.assertEqual(self.record(view(0, 1), view(1)), {"out_of_service": {"0": {"d2": 12}}})
        self.assertEqual(self.asked, ["/dev/md0"], "a whole array lacks none")
        self.assertEqual(self.record(view(0, 2), view(1), members=("d1p1",)), {"out_of_service": {"0": {"d0": 12, "d2": 12}}})

    def test_the_time_is_that_when_it_was_noticed_first(self):
        self.assertEqual(self.record(view(0, 2), view(1), saved={"0": {"d2": 7}}, members=("d1p1",)), {"out_of_service": {"0": {"d0": 12, "d2": 7}}})

    def test_a_slice_can_be_saved_by_its_link(self):
        with TemporaryDirectory() as folder:
            links = [os.path.join(folder, f"link{n}") for n in range(3)]
            for n, link in enumerate(links):
                os.symlink(os.path.join(folder, f"sd{n}"), link)
            zone = {"zone_idx": 0, "members": [{"drive_id": f"d{n}", "part_path": link} for n, link in enumerate(links)]}
            with mock.patch.object(self, "ZONES", [zone]):
                found = service.record({"zones": [zone]}, [view(0, 1)], lambda _: {os.path.realpath(link) for link in links[:2]}, 12)
        self.assertEqual(found, {"out_of_service": {"0": {"d2": 12}}})

    def test_the_file_of_a_pool_that_never_lacked_a_drive_stays_as_it_is(self):
        self.assertEqual(self.record(view(0), view(1)), {})

    def test_a_drive_that_is_back_in_service_goes_off_the_record(self):
        self.assertEqual(self.record(view(0), view(1), saved={"0": {"d2": 7}, "1": {"d1": 7}}), {"out_of_service": {}})
        self.assertEqual(self.record(view(0, 1), view(1), saved={"0": {"d0": 7, "d2": 7}}), {"out_of_service": {"0": {"d2": 7}}})

    def test_a_zone_that_takes_no_data_keeps_its_record(self):
        """What it lost last is not older than the rest. Nor does an array that nobody can ask tell anything."""
        saved = {"0": {"d2": 7}}
        for row in (view(0, -1), view(0, 2, failure="too few"), view(0, 0, failure="too few")):
            with self.subTest(row=row):
                self.assertEqual(self.record(row, view(1), saved=saved), {"out_of_service": saved})
                self.assertEqual(self.record(row, view(1)), {})
                self.assertEqual(self.asked, [])
        self.assertEqual(self.record(view(0, 1), view(1), saved=saved, members=()), {"out_of_service": saved})
        self.assertEqual(self.record(view(0, 1), view(1), members=()), {})

    def test_a_drive_that_has_no_slice_in_the_zone_any_more_is_not_on_record(self):
        """It was replaced or removed. A drive's ID is not used again."""
        state = {"out_of_service": {"0": {"d2": 7, "d7": 7}, "1": {"d0": 7}}}
        self.assertEqual([service.on_record(state, zone) for zone in self.ZONES], [{"d2": 7}, {}])
        self.assertEqual(service.on_record({}, self.ZONES[0]), {})
        self.assertEqual(self.record(view(0, -1), view(1, -1), saved=state["out_of_service"]), {"out_of_service": {"0": {"d2": 7}}})


    def test_what_a_start_by_force_did_without(self):
        """That zone ran without these drives, and with all others. The other zones stay on record."""
        state = {"out_of_service": {"0": {"d2": 7, "d1": 7}, "1": {"d1": 7}}}
        self.assertEqual(service.runs_without(state, 0, ["d0", "d2"], 12), {"out_of_service": {"0": {"d0": 12, "d2": 7}, "1": {"d1": 7}}})
        self.assertEqual(service.runs_without(state, 1, [], 12), {"out_of_service": {"0": {"d2": 7, "d1": 7}}})
        self.assertEqual(service.runs_without({}, 1, ["d2"], 12), {"out_of_service": {"1": {"d2": 12}}})


class NoteTests(unittest.TestCase):
    """What the health check has noted beside the pool's file while a command was at work."""

    def setUp(self):
        self.path = service.beside(self.enterContext(TemporaryDirectory()), "tank")
        self.state = {"btrfs_uuid": "fs", "out_of_service": {"0": {"d1": 7}, "2": {"d0": 7}}}

    def added(self, record, **more):
        """The record after this one was noted at a time when the state had these values."""
        with open(self.path, "w", encoding="utf-8") as file:
            file.write(service.note({**self.state, **more}, {"out_of_service": record}))
        service.add_note(self.state, self.path)
        return self.state["out_of_service"]

    def test_it_takes_the_place_of_the_record_that_it_was_made_from(self):
        """d1 was on record. While a command was at work it came back, and d0 dropped out. With both on record no drive was left that could have more, and the
        zone started from d1 alone without a question."""
        self.assertEqual(self.added({"0": {"d0": 9}}), {"0": {"d0": 9}})
        self.assertEqual(self.added({}), {})
        del self.state["out_of_service"]
        self.assertEqual(self.added({"1": {"d2": 9}}), {"1": {"d2": 9}})

    def test_it_is_added_to_a_record_that_was_saved_since(self):
        """By a start, which had the lock when the health check looked."""
        self.assertEqual(self.added({"0": {"d1": 9, "d2": 9}, "1": {"d2": 9}}, out_of_service={"0": {"d2": 3}}),
                         {"0": {"d1": 7, "d2": 9}, "1": {"d2": 9}, "2": {"d0": 7}}, "a drive keeps the time when it was noticed first")
        self.assertEqual(self.added({}, out_of_service={}), {"0": {"d1": 7, "d2": 9}, "1": {"d2": 9}, "2": {"d0": 7}})

    def test_that_of_another_filesystem_is_none(self):
        """The pool was made again with the same name."""
        self.assertEqual(self.added({"1": {"d2": 9}}, btrfs_uuid="before"), {"0": {"d1": 7}, "2": {"d0": 7}})

    def test_without_a_note_the_state_stays_as_it_is(self):
        before = json.dumps(self.state)
        service.add_note(self.state, self.path)
        self.assertEqual(json.dumps(self.state), before)
        del self.state["out_of_service"]
        with open(self.path, "w", encoding="utf-8") as file:
            file.write(service.note(self.state, {}))
        service.add_note(self.state, self.path)
        self.assertEqual(self.state, {"btrfs_uuid": "fs"})

    def test_one_that_cannot_be_read_is_an_error(self):
        """The next start would not know which drives are old."""
        for content in ("", "[]", "{}", '{"filesystem": "fs"}', '{"filesystem": "fs", "out_of_service": {}}', "\udcff"):
            with self.subTest(content=content):
                with open(self.path, "w", encoding="utf-8", errors="surrogateescape") as file:
                    file.write(content)
                with self.assertRaisesRegex(TranscendSysError, f"^{self.path} cannot be read, which says what drives the pool ran without: .*[.] If all drives are attached, "
                                                               "delete this file and run the command again$"):
                    service.add_note(self.state, self.path)
        os.unlink(self.path)
        os.mkdir(self.path)
        with self.assertRaisesRegex(TranscendSysError, "cannot be read"):
            service.add_note(self.state, self.path)


class OnlyWithOldTests(unittest.TestCase):
    """The pool was used last without the drives that are on record. Some of its arrays run now. EPOCH is when md wrote last to the slice of d1 in zone 0. It
    wrote an hour later to that of d2, and a minute later in the next zone."""

    EPOCH = 1766500740  # 2025-12-23 14:39 UTC

    def found(self, on_record, running, zones=(("d0", "d1"),), noticed=7200):
        """running: by zone, the drives with which its array runs, or None when that cannot be read. The health check noticed so many seconds after EPOCH which
        drives are out of service."""
        on_record = {idx: {did: self.EPOCH + noticed for did in drives} for idx, drives in on_record.items()}
        arrays = {idx: f"/dev/md{idx}" for idx in running}
        in_service = {f"/dev/md{idx}": None if drives is None else {f"{did}p{idx + 1}" for did in drives} for idx, drives in running.items()}
        with mock.patch.object(storage, "members_in_service", side_effect=in_service.get), \
                mock.patch.object(last_write, "last_write", side_effect=lambda path: ("uuid", "30", str(self.EPOCH + 3600 * (path[5:7] == "d2") + 60 * (int(path[-1]) - 1)))):
            return last_write.only_with_old({"zones": [a_zone(idx, *drives) for idx, drives in enumerate(zones)], "out_of_service": on_record}, arrays)

    def test_it_says_with_what_the_array_runs_and_where_the_rest_is(self):
        self.assertEqual(self.found({"0": ["d1"]}, {0: ["d1"]}), {("d1", "d0", "2025-12-23 14:39 UTC"): [0]})

    def test_one_drive_that_was_in_use_is_enough(self):
        self.assertEqual(self.found({"0": ["d1"]}, {0: ["d0"]}), {})
        self.assertEqual(self.found({"0": ["d1"]}, {0: ["d0", "d1"]}), {})
        self.assertEqual(self.found({"0": ["d1", "d2"]}, {0: ["d0", "d2"]}, [("d0", "d1", "d2")]), {})

    def test_the_time_is_that_of_the_slice_that_was_written_to_first(self):
        self.assertEqual(self.found({"0": ["d1", "d2"]}, {0: ["d1", "d2"]}, [("d0", "d1", "d2", "d3")]), {("d1 and d2", "d0 and d3", "2025-12-23 14:39 UTC"): [0]})
        self.assertEqual(self.found({"0": ["d1", "d2"]}, {0: ["d2"]}, [("d0", "d1", "d2")]), {("d2", "d0", "2025-12-23 15:39 UTC"): [0]})

    def test_a_start_that_was_cut_off_since_does_not_make_the_loss_look_smaller(self):
        """md had written to the slice of d1 again."""
        self.assertEqual(self.found({"0": ["d1"]}, {0: ["d1"]}, noticed=-3600), {("d1", "d0", "2025-12-23 13:39 UTC"): [0]})

    def test_zones_with_the_same_drives_are_named_together(self):
        """With the earliest time: what is lost must not look less than it is."""
        pool = [("d0", "d1"), ("d0", "d1"), ("d0", "d2")]
        self.assertEqual(self.found({"0": ["d1"], "1": ["d1"], "2": ["d2"]}, {1: ["d1"], 0: ["d1"], 2: ["d2"]}, pool),
                         {("d1", "d0", "2025-12-23 14:39 UTC"): [0, 1], ("d2", "d0", "2025-12-23 15:41 UTC"): [2]})

    def test_nothing_is_said_of_a_zone_without_a_record_or_without_an_array(self):
        self.assertEqual(self.found({}, {0: ["d1"]}), {})
        self.assertEqual(self.found({"0": ["d7"]}, {0: ["d1"]}), {})
        self.assertEqual(self.found({"0": ["d1"]}, {}), {})
        self.assertEqual(self.found({"0": ["d1"]}, {0: None}), {})
        self.assertEqual(self.found({"0": ["d0", "d1"]}, {0: ["d1"]}), {}, "no other drive can have more")


class SetAsideTests(unittest.TestCase):
    """The user had let a zone start with drives that had dropped out earlier, because the others were gone. Now those are back. They were not taken then, so they
    kept their number, and it can be the higher one."""

    def setUp(self):
        self.heads, self.writes, self.zones, self.paths, self.asked, self.agrees = {}, {}, [], [], [], True
        for where, name, does in ((last_write, "header", self.heads.get), (last_write, "last_write", lambda path: self.writes.get(path, ("", "", ""))),
                                  (dirty, "_superblocks", lambda paths: {path: numbered(int(path[6]), {n for n, letter in enumerate(self.heads[path]["slots"]) if letter != "."}) for path in paths})):
            self.enterContext(mock.patch.object(where, name, side_effect=does))

    def zone(self, level, *slices, idx=0, **more):
        """A zone whose slices show these numbers, minutes and members in service, in the order of the drives."""
        zone = a_zone(idx, *(f"d{role}" for role in range(len(slices))))
        self.zones.append(zone)
        self.paths.append([member["part_path"] for member in zone["members"]])
        for role, (path, (number, minute, slots)) in enumerate(zip(self.paths[-1], slices)):
            self.writes[path] = f"uuid{idx}", str(number), str(60 * minute)
            self.heads[path] = {"uuid": f"uuid{idx}", "level": level, "width": len(slices), "dirty": False, "events": number, "time": f"minute {minute}", "role": role,
                                "slots": slots, "rebuilding": False, "reshaping": False, **more.get(f"d{role}", {})}

    def aside(self, record, idx=0):
        """The drives whose slices are set aside, when these ones are on record for the zone."""
        def decided(*question):
            self.asked.append(question)
            return self.agrees
        state = {"zones": self.zones, "out_of_service": record if isinstance(record, dict) else {str(idx): dict.fromkeys(record, 1)}}
        return {path.removeprefix("/dev/") for path in last_write.set_aside(state, self.paths, decided)}

    def test_a_slice_with_a_higher_number_that_the_pool_ran_without(self):
        """d1 and d2 had dropped out together, and md noted that on d0. They were started without it since. md takes one that is one behind for current."""
        for number in (22, 23):
            self.setUp()
            self.zone("raid5", (number, 10, "A.."), (22, 90, ".AA"), (22, 90, ".AA"))
            self.assertEqual((self.aside(["d0"]), self.asked), ({"d0p1"}, []), "alone it is not enough for the zone, so there is nothing to choose")

    def test_when_it_is_enough_for_the_zone_the_user_chooses(self):
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        self.assertEqual(self.aside(["d0"]), {"d0p1"})
        self.assertEqual(self.asked, [(0, [["d0", 600]], "zone 0 can start in two states, because its drives were in use without each other: with d1, where md wrote last at 1970-01-01 01:30 "
                                       "UTC, or with d0, where it did so at 1970-01-01 00:10 UTC. The pool's file says that the pool ran without d0. To go on with d1, run assemble with "
                                       "--without-missing. To go on with d0, detach d1 and run assemble again. What only the others have is lost then")])

    def test_until_then_the_pool_is_not_started(self):
        self.agrees = False
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        self.zone("raid6", (41, 11, "AA.."), (41, 11, "AA.."), (26, 91, "..AA"), (26, 90, "..AA"), idx=1)
        with self.assertRaisesRegex(DoubtfulDisksError, "^zone 0 can start in two states, .* lost then; zone 1 can start in two states, because its drives were in use without each other: "
                                    "with d2 and d3, where md wrote last at 1970-01-01 01:31 UTC, or with d0 and d1, where it did so at 1970-01-01 00:11 UTC[.] .* lost then$"):
            self.aside({"0": {"d0": 1}, "1": {"d0": 1, "d1": 1}})
        self.assertEqual([question[:2] for question in self.asked], [(0, [["d0", 600]]), (1, [["d0", 660], ["d1", 660]])])

    def test_zones_with_the_same_question_share_one_sentence(self):
        """A pool can have a dozen zones, and the question was the same text a dozen times. The user agrees for each of them all the same."""
        self.agrees = False
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        self.zone("raid6", (41, 11, "AA.."), (41, 11, "AA.."), (26, 91, "..AA"), (26, 90, "..AA"), idx=1)
        self.zone("raid1", (40, 95, "A."), (25, 90, ".A"), idx=2)
        self.zone("raid1", (41, 12, "A."), (26, 88, ".A"), idx=3)
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.aside({"0": {"d0": 1}, "1": {"d0": 1, "d1": 1}, "2": {"d0": 1}, "3": {"d0": 1}})
        first, second, third = str(caught.exception).split("; ")
        self.assertEqual(first, "zones 0 and 3 can start in two states, because their drives were in use without each other: with d1, where md wrote last at 1970-01-01 01:30 UTC, or "
                         "with d0, where it did so at 1970-01-01 00:12 UTC. The pool's file says that the pool ran without d0. To go on with d1, run assemble with --without-missing. "
                         "To go on with d0, detach d1 and run assemble again. What only the others have is lost then")
        self.assertRegex(second, "^zone 1 can start in two states, because its drives were in use without each other: with d2 and d3, ")
        self.assertRegex(third, "^zone 2 can start in two states, .* the pool ran without d0, but md wrote last to d0[.] ")
        times = ("01:30", "00:10"), ("01:31", "00:11"), ("01:30", "01:35"), ("01:28", "00:12")
        self.assertEqual([(zone, tuple(re.findall("1970-01-01 (..:..)", said))) for zone, _, said in self.asked], [*enumerate(times)])

    def test_when_md_wrote_last_to_them_the_question_says_what_that_can_mean(self):
        """A start with d0 was cut off, or d0 was used by itself, by hand, or the clock was wrong. But the disk with d1 can also be an old copy. In a model that was
        so in all of 59 cases, and the newest data was on none of the disks. d0 can have the lower number too: md did not count further than it had with d1."""
        for number in (40, 20):
            self.setUp()
            self.zone("raid1", (number, 95, "A."), (25, 90, ".A"))
            self.assertEqual(self.aside(["d0"]), {"d0p1"})
            [(_, which, said)] = self.asked
            self.assertEqual(which, [["d0", 95 * 60]])
            self.assertEqual(said, "zone 0 can start in two states, because its drives were in use without each other: with d1, where md wrote last at 1970-01-01 01:30 UTC, or "
                             "with d0, where it did so at 1970-01-01 01:35 UTC. The pool's file says that the pool ran without d0, but md wrote last to d0. If what is attached as d1 is "
                             "an old copy, attach the drive itself instead. To go on with d1, run assemble with --without-missing. To go on with d0, detach d1 and run assemble again. "
                             "What only the others have is lost then")

    def test_the_same_time_says_nothing(self):
        """A start that was cut off can leave that."""
        self.zone("raid1", (40, 90, "A."), (25, 90, ".A"))
        self.assertEqual(self.aside(["d0"]), {"d0p1"})
        [(_, _, said)] = self.asked
        self.assertIn("The pool's file says that the pool ran without d0. To go on with d1, run assemble with --without-missing. ", said)

    def test_one_that_cannot_be_chosen_is_left_to_the_start_rule_then(self):
        self.zone("raid5", (23, 95, "A.."), (22, 90, ".AA"), (22, 90, ".AA"))
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))

    def test_what_md_leaves_out_by_itself_needs_nothing(self):
        self.zone("raid1", (20, 10, "AA"), (25, 90, ".A"))
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))
        self.setUp()
        self.zone("raid6", (10, 46, "A.A."), (17, 90, ".A.A"), (10, 40, "AA.."), (17, 90, ".A.A"))
        self.assertTrue(last_write.contradict(self.heads))
        self.assertEqual((self.aside(["d0", "d2"]), self.asked), (set(), []), "that these two contradict each other does not matter to anyone")

    def test_too_few_are_only_left_out_when_all_of_them_are_older(self):
        for minute, expected in ((11, {"d0p1", "d1p1"}), (95, set())):
            self.setUp()
            self.zone("raid6", (23, 10, "A....."), (23, minute, ".A...."), *[(22, 90, "..AAAA")] * 4)
            self.assertEqual((self.aside(["d0", "d1"]), self.asked), (expected, []))

    def test_two_that_were_not_in_service_together_are_no_state_to_choose(self):
        """d0 had left when d1 and the others were in service, and d1 left later. The two are enough for the array by their number, but it never had the data of
        both. md would go on with d1."""
        self.zone("raid6", (20, 5, "AAAA"), (40, 10, ".AAA"), (25, 90, "..AA"), (25, 90, "..AA"))
        self.assertEqual((self.aside(["d0", "d1"]), self.asked), ({"d0p1", "d1p1"}, []))
        self.setUp()
        self.zone("raid6", (20, 5, "AAAA"), (40, 95, ".AAA"), (25, 90, "..AA"), (25, 90, "..AA"))
        self.assertEqual((self.aside(["d0", "d1"]), self.asked), (set(), []), "md wrote last to d1, so the times decide")

    def test_it_does_not_matter_which_ones_were_together(self):
        def row(member, *members, rebuilding=False):
            return {"level": "raid6", "width": 4, "role": member, "member": member, "members": {*members}, "rebuilding": rebuilding}
        old, one, two = row(0, 0, 1, 2, 3), row(1, 1, 2), row(2, 1, 2)
        for heads, expected in (((old, one, two), True), ((one, two, old), True), ((one, old, two), True), ((old, one), False), ((one,), False), ((), False),
                                ((one, {**two, "rebuilding": True}), False)):
            self.assertIs(last_write._ran_together([*heads]), expected)

    def test_two_that_were_together_are_one(self):
        """The power can have failed when only one of them had md's last number."""
        for last in ((40, 10, "AA.."), (39, 10, "AAAA")):
            self.setUp()
            self.zone("raid6", (40, 10, "AA.."), last, (25, 90, "..AA"), (25, 90, "..AA"))
            self.assertEqual((self.aside(["d0", "d1"]), len(self.asked)), ({"d0p1", "d1p1"}, 1))

    def test_a_drive_that_was_given_back_since_is_in_use(self):
        """The record can be a few minutes old."""
        self.zone("raid1", (40, 90, "AA"), (40, 90, "AA"))
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))
        self.setUp()
        self.zone("raid5", (40, 90, "AA."), (40, 90, "AA."), (35, 80, "AAA"))
        self.assertEqual((self.aside(["d0", "d2"]), self.asked), (set(), []))

    def test_the_newest_of_the_others_tells_who_is_in_service(self):
        """d2 had left while d0 was there, and is not on record yet."""
        self.zone("raid1", (40, 10, "A.."), (25, 90, ".A."), (20, 5, "AAA"))
        self.assertEqual((self.aside(["d0"]), len(self.asked)), ({"d0p1"}, 1))

    def test_without_them_there_must_be_enough(self):
        self.zone("raid5", (40, 10, "AA."), (40, 10, "AA."), (25, 90, "..A"))
        self.assertEqual((self.aside(["d0", "d1"]), self.asked), (set(), []))
        self.assertEqual((self.aside(["d0", "d1", "d2"]), self.asked), (set(), []))
        self.setUp()
        self.zone("raid5", (40, 10, "A.."), (25, 90, ".AA"), (25, 90, ".AA"), d2={"rebuilding": True})
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []), "one that md is still rebuilding does not have the data")

    def test_a_zone_that_can_only_be_started_by_force_without_them(self):
        """d0 and d2 had gone on, then d1 and d3. Now d3 has dropped out as well. md has too few slices, and a start by force would find two states with the same
        number. The handbook was all that the user got."""
        rows = (15, 46, "A.A."), (17, 90, ".A.."), (14, 27, "AAA."), (15, 50, ".A.A")
        self.zone("raid6", *rows)
        self.assertEqual((self.aside(["d0", "d2"]), len(self.asked)), ({"d0p1", "d2p1"}, 1))
        for case, changed in {"a start by force can tell them apart": {0: (13, 46, "A.A.")}, "md has enough of the others": {3: (17, 90, ".A.A"), 1: (17, 90, ".A.A")},
                              "also without them it cannot": {1: (17, 90, ".A.."), 3: (17, 50, "...A")}}.items():
            self.setUp()
            self.zone("raid6", *(changed.get(role, row) for role, row in enumerate(rows)))
            with self.subTest(case=case):
                self.assertEqual((self.aside(["d0", "d2"]), self.asked), (set(), []))
        self.setUp()
        self.zone("raid5", (10, 46, "A..."), (17, 90, ".A.."), (15, 50, ".AA."), (15, 50, ".A.A"))
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []), "d2 and d3 contradict each other, and leaving d0 out is no help")

    def test_only_slices_with_a_header_count(self):
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        self.heads["/dev/d0p1"] = None
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))
        self.writes["/dev/d0p1"] = "", "", ""
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))

    def test_slices_of_another_array_are_not_compared(self):
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        self.writes["/dev/d0p1"] = "another", "40", "600"
        self.assertEqual((self.aside(["d0"]), self.asked), (set(), []))

    def test_without_a_record_no_slice_is_looked_at(self):
        self.zone("raid1", (40, 10, "A."), (25, 90, ".A"))
        with mock.patch.object(last_write, "last_write", side_effect=AssertionError):
            self.assertEqual((self.aside({}), self.aside({"0": {"d7": 1}, "1": {"d0": 1}})), (set(), set()))


class NoteUseTests(unittest.TestCase):
    """What the health check and the end of assemble save. Zone 0 of the mounted pool runs without d1."""

    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.state = {"schema": ops.STATE_SCHEMA, "pool": "tank", "mountpoint": "/mnt/tank", "zones": [a_zone(0, "d0", "d1")], "drives": [], "btrfs_uuid": "fs"}
        self.views, self.mounted, self.used, self.beside = [view(0, 1)], "/dev/md0", {}, service.beside(self.folder, "tank")
        for name, value in (("_collect_zone_views", lambda zones, state: (self.views, 1, 0)), ("mounted_at", lambda path: self.mounted if path == "/mnt/tank" else None),
                            ("_active_md_members", lambda device: {"/dev/d0p1"} if device == "/dev/md0" else set()), ("refresh_device_paths", self.moved)):
            self.enterContext(mock.patch.object(ops, name, value))
        self.enterContext(mock.patch.object(dirty, "used", lambda state: dict(self.used)))
        self.enterContext(mock.patch.object(ops.time, "time", return_value=1766500740.9))
        ops.save_state(self.folder, "tank", self.state)

    def moved(self, state, loop_only, strict_unlabeled=True):
        """The disks have other names than when the state was saved."""
        self.assertEqual((loop_only, strict_unlabeled), (True, False))
        state["zones"][0]["now"] = "elsewhere"

    def note(self, **more):
        said = {}
        ops._note_use(said, "tank", self.folder, True, **more)
        return said

    def saved(self, *keys):
        state = ops.load_state(self.folder, "tank")
        self.assertEqual(state["zones"], self.state["zones"], "nothing else is saved")
        return {key: state.get(key) for key in keys}

    def test_it_saves_which_drives_the_zones_run_without(self):
        self.assertEqual(self.note(), {})
        self.assertEqual(self.saved("out_of_service"), {"out_of_service": {"0": {"d1": 1766500740}}})

    def test_the_file_is_only_written_when_something_has_changed(self):
        self.note()
        with mock.patch.object(ops, "save_state") as save, mock.patch.object(ops.time, "time", return_value=1766501040):
            self.assertEqual(self.note(), {})
            save.assert_not_called()
            self.views = [view(0)]
            self.note()
            save.assert_called_once()
        self.assertEqual(save.call_args.args[2]["out_of_service"], {})

    def test_the_health_check_also_saves_that_the_pool_was_used_since_a_start_by_force(self):
        self.used = {"forced": [], "restarted": {"ab": 7}}
        self.assertEqual(self.note(used=False), {})
        self.assertEqual(self.saved("forced", "restarted"), {"forced": None, "restarted": None}, "assemble itself knows better")
        self.note()
        self.assertEqual(self.saved("forced", "restarted"), self.used)

    def test_the_time_of_a_start_by_force_counts_when_nothing_was_noted_before(self):
        self.used = {"forced": [], "restarted": {"ab": 7}, "out_of_service": {"0": {"d1": 1766500000}}}
        self.note()
        self.assertEqual(self.saved("out_of_service"), {"out_of_service": {"0": {"d1": 1766500000}}})

    def noted(self):
        """What is in the file beside the pool's file."""
        if not os.path.exists(self.beside):
            return None
        with open(self.beside, encoding="utf-8") as file:
            return json.load(file)

    def test_while_another_command_works_on_the_pool_it_writes_to_a_file_of_its_own(self):
        """A replace took three days. On the second one d1 dropped out, and then the power failed. The start with d1 alone did not know that the pool had gone on
        without it, for only the command may write to the pool's file."""
        self.used = {"forced": [], "restarted": {"ab": 7}}
        with ops.pool_lock(self.folder, "tank"):
            self.assertEqual(self.note(), {})
            with mock.patch.object(ops.time, "time", return_value=1766501040):
                self.assertEqual(self.note(), {})
        self.assertEqual(self.noted(), {"filesystem": "fs", "out_of_service": {"0": {"d1": 1766500740}}, "instead_of": {}})
        self.assertEqual(self.saved("out_of_service", "forced"), {"out_of_service": None, "forced": None})

    def test_the_next_health_check_moves_it_to_the_pools_file(self):
        with ops.pool_lock(self.folder, "tank"):
            self.note()
        with mock.patch.object(ops.time, "time", return_value=1766501040):
            self.assertEqual(self.note(), {})
        self.assertEqual((self.saved("out_of_service"), self.noted()), ({"out_of_service": {"0": {"d1": 1766500740}}}, None))

    def test_a_drive_that_is_back_goes_off_that_file_too(self):
        with ops.pool_lock(self.folder, "tank"):
            self.note()
            self.views = [view(0)]
            self.note()
            self.assertEqual(self.noted(), {"filesystem": "fs", "out_of_service": {}, "instead_of": {}})
        self.note()
        self.assertEqual((self.saved("out_of_service"), self.noted()), ({"out_of_service": None}, None))

    def test_that_file_says_which_record_it_takes_the_place_of(self):
        """While the command is at work d0 drops out and d1 is back."""
        self.note()
        self.views, first = [view(0, 1)], self.saved("out_of_service")["out_of_service"]
        with ops.pool_lock(self.folder, "tank"), mock.patch.object(ops, "_active_md_members", lambda _: {"/dev/d1p1"}), mock.patch.object(ops.time, "time", return_value=1766501040):
            for _ in range(2):
                self.note()
                self.assertEqual(self.noted(), {"filesystem": "fs", "out_of_service": {"0": {"d0": 1766501040}}, "instead_of": first})
        self.assertEqual(self.saved("out_of_service"), {"out_of_service": first})
        with mock.patch.object(ops, "_active_md_members", lambda _: {"/dev/d1p1"}):
            self.note()
        self.assertEqual((self.saved("out_of_service"), self.noted()), ({"out_of_service": {"0": {"d0": 1766501040}}}, None))

    def test_a_pool_that_lacks_no_drive_gets_no_such_file(self):
        self.views = [view(0)]
        with ops.pool_lock(self.folder, "tank"):
            self.note()
        self.assertIsNone(self.noted())

    def test_that_file_stays_until_the_pools_file_has_been_saved(self):
        with ops.pool_lock(self.folder, "tank"):
            self.note()
        with mock.patch.object(ops, "save_state", side_effect=OSError(28, "No space left on device")):
            self.assertIn("record_error", self.note())
        self.assertIsNotNone(self.noted())

    def test_not_when_something_else_is_mounted_there(self):
        for mounted in (None, "/dev/sdx1"):
            self.mounted = mounted
            self.assertEqual(self.note(), {})
            self.assertEqual(self.saved("out_of_service"), {"out_of_service": None})
            with ops.pool_lock(self.folder, "tank"):
                self.assertEqual((self.note(), self.noted()), ({}, None))

    def test_an_error_does_not_hide_the_rest_of_the_report(self):
        for name, error in (("save_state", OSError(28, "No space left on device")), ("load_state", TranscendSysError("cannot be read")),
                            ("refresh_device_paths", TranscendSysError("ambiguous"))):
            with self.subTest(name=name), mock.patch.object(ops, name, side_effect=error):
                self.assertEqual(self.note(), {"record_error": f"it cannot be saved which drives the pool runs without: {error}"})
                with ops.pool_lock(self.folder, "tank"):
                    self.assertEqual(self.note(), {}, "the command can be changing the zones just now")


class UsedTests(unittest.TestCase):
    """What the health check saves of starts by force."""

    def test_nothing_of_them_is_put_back_any_more(self):
        state = {"forced": [saved(block(0, events=7), block(1, events=9), without=["d2"]), saved(block(0, array=8, events=5), zone=1)], "restarted": {"07" * 16: 3}, "zones": [],
                 "asked": {}}
        before = json.dumps(state)
        self.assertEqual(dirty.used(state), {"forced": [], "restarted": {"07" * 16: 3, "09" * 16: 9, "08" * 16: 5}, "out_of_service": {"3": {"d2": 150}}})
        self.assertEqual(json.dumps(state), before, "the caller saves it")

    def test_a_pool_that_never_had_one_gets_nothing(self):
        self.assertEqual(dirty.used({"zones": []}), {})


class CommandTests(unittest.TestCase):
    STATUS = {"pool": "tank", "degraded_zones": 0, "missing_zones": 0, "mounted": True, "zones": [], "drives": []}
    ERROR = "it cannot be saved which drives the pool runs without: disk full"

    def monitor(self, *flags, error=None, **more):
        """What the command prints, on both channels, and its exit code. The note fails with this error."""
        def note(st, pool, state_dir, loop_only, **used):
            self.noted.append((pool, state_dir, loop_only, used))
            if error:
                st["record_error"] = error
        self.noted, out, err = [], StringIO(), StringIO()
        with mock.patch.object(ops, "cmd_status", side_effect=lambda **_: dict(self.STATUS, **more)), mock.patch.object(ops, "_note_use", note), \
                mock.patch.object(cli, "_print_status"), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--state-dir", "/s", *flags, "monitor", "--pool", "tank"])
        return code, out.getvalue(), err.getvalue()

    def test_the_health_check_notes_it_when_the_pool_is_mounted(self):
        self.assertEqual(self.monitor()[0], 0)
        self.assertEqual(self.noted, [("tank", "/s", False, {})])
        self.assertEqual(self.monitor(mounted=False)[0], 1)
        self.assertEqual(self.noted, [])

    def test_also_when_a_step_is_pending_that_only_a_person_can_finish(self):
        self.assertEqual(self.monitor(pending_replace={"old": "d1"})[0], 1)
        self.assertEqual(len(self.noted), 1)

    def test_also_while_a_command_works_on_the_pool(self):
        self.monitor(replace_in_progress=True)
        self.assertEqual(len(self.noted), 1)

    def test_when_that_is_not_possible_it_is_an_alarm(self):
        """The next start may take an old drive for current."""
        code, _, said = self.monitor(error=self.ERROR)
        self.assertEqual((code, said), (1, self.ERROR + "\n"))
        code, shown, said = self.monitor("--json", error=self.ERROR)
        self.assertEqual((code, json.loads(shown)["action"], json.loads(shown)["record_error"], said), (1, "alert_only", self.ERROR, ""))

    def test_assemble_notes_it_at_its_end_and_says_when_it_cannot(self):
        out, err = StringIO(), StringIO()
        with mock.patch.object(cli, "cmd_assemble", return_value=dict(self.STATUS, record_error=self.ERROR, power_cut_warnings=["one"], alias_warnings=["two"])), \
                mock.patch.object(cli, "_print_status"), mock.patch.object(cli, "start_pool_timers", return_value={}), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--state-dir", "/s", "assemble", "--pool", "tank", "--mountpoint", "/mnt/tank"])
        self.assertEqual((code, err.getvalue()), (0, f"one\ntwo\n{self.ERROR}\n"))


class LockTests(unittest.TestCase):
    def test_without_waiting_it_says_whether_it_has_the_guard(self):
        with TemporaryDirectory() as folder:
            with ops.pool_lock(folder, "tank") as first, ops.pool_lock(folder, "tank", wait=False) as second:
                self.assertEqual((first, second), (True, False))
                with ops.pool_lock(folder, "other", wait=False) as third:
                    self.assertTrue(third)
            with ops.pool_lock(folder, "tank", wait=False) as again:
                self.assertTrue(again)
                with ops.pool_lock(folder, "tank", wait=False) as second:
                    self.assertFalse(second)

    def test_a_command_waits_for_the_guard(self):
        with TemporaryDirectory() as folder, mock.patch.object(ops.fcntl, "flock") as flock:
            with ops.pool_lock(folder, "tank") as first, ops.pool_lock(folder, "tank", wait=False) as second:
                self.assertEqual((first, second), (True, True))
        self.assertEqual([call.args[1] for call in flock.call_args_list], [fcntl.LOCK_EX, fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN, fcntl.LOCK_UN])

    def test_what_cannot_be_saved_during_a_start_ends_it(self):
        """main shows only errors of this kind as a message."""
        with TemporaryDirectory() as folder:
            state = {"schema": ops.STATE_SCHEMA, "pool": "tank", "mountpoint": "/mnt/tank", "zones": [], "drives": []}
            ops.save_state(folder, "tank", state)
            save = ops._save_parts(folder, "tank", state)
            with mock.patch.object(ops, "save_state", side_effect=OSError(28, "No space left on device")), \
                    self.assertRaisesRegex(TranscendSysError, "^the pool's file cannot be saved: .*No space left on device$"):
                save({"asked": {}})


if __name__ == "__main__":
    unittest.main()
