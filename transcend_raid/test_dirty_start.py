"""A pool that was being written to when the power failed and that lacks a drive starts again (transcend_dirty_start).

The headers are those that mdadm v4.4 printed in the device runs of 2026-12-17: the four members left of a raid5 of five
say AA.AA when d2 was lost before the power cut, and AAAAA when it was in service."""
import contextlib
import io
import unittest
from contextlib import ExitStack, nullcontext
from subprocess import CompletedProcess
from unittest import mock

import transcend_assemble as assemble
import transcend_dirty_start as dirty
import transcend_ops as ops
import transcend_rebuild_alias as alias
import transcend_sys as storage
import transcendraid as cli
from transcend_sys import TranscendSysError

UUID, OTHER = "2f1d5c1e:77a1b2c3:00112233:44556677", "99999999:77a1b2c3:00112233:44556677"
PATH = "/dev/md/trtestcut_z3"
TEXT = """/dev/loop0p1:
          Magic : a92b4efc
        Version : 1.2
    Feature Map : 0x1
     Array UUID : {uuid}
           Name : any:trtestcut_z3
  Creation Time : Thu Dec 17 12:32:20 2026
     Raid Level : {level}
   Raid Devices : {width}

 Avail Dev Size : 380928 sectors (186.00 MiB 195.04 MB)
     Array Size : 761856 KiB (744.00 MiB 780.14 MB)
    Data Offset : 4096 sectors
   Super Offset : 8 sectors
{extra}   Unused Space : before=4016 sectors, after=0 sectors
          State : {state}
    Device UUID : 5b0c5d8e:0f2d7f0a:5f3b1e55:0c8e5f1{role}

Internal Bitmap : 8 sectors from superblock
    Update Time : Thu Dec 17 12:32:45 2026
  Bad Block Log : 512 entries available at offset 24 sectors
       Checksum : 3e6a8d5c - correct
         Events : {events}

         Layout : left-symmetric
     Chunk Size : 512K

   Device Role : {place}
   Array State : {slots} ('A' == active, '.' == missing, 'R' == replacing)
"""


def slice_of(drive):
    return f"/dev/loop{drive}p4"


def text(role, slots="AA.AA", *, uuid=UUID, level="raid5", width=5, state="active", events=24, extra="", place=None):
    return TEXT.format(uuid=uuid, level=level, width=width, state=state, events=events, extra=extra, role=role, slots=slots,
                       place=place or f"Active device {role}")


def rows(texts):
    """The headers of these texts by slice: the drive's number is the key."""
    with mock.patch.object(dirty, "run_cmd", side_effect=lambda argv, **_: CompletedProcess(argv, 0, texts[argv[-1]], "")):
        return {path: dirty.header(path) for path in texts}


def left(*drives, **fields):
    return {slice_of(d): text(d, **fields) for d in drives}


def policy_of(without_missing=False, state=None, mark=lambda idx: None):
    return dirty.Start(without_missing, state or {}, mark)


class HeaderTests(unittest.TestCase):
    def test_the_fields_that_decide_are_read(self):
        row = rows(left(3))[slice_of(3)]
        self.assertEqual(row, {"uuid": UUID, "level": "raid5", "width": 5, "dirty": True, "events": 24, "role": 3, "slots": "AA.AA",
                               "rebuilding": False, "reshaping": False})
        self.assertFalse(rows(left(3, state="clean"))[slice_of(3)]["dirty"])
        self.assertTrue(rows(left(3, extra="Recovery Offset : 1024 sectors\n"))[slice_of(3)]["rebuilding"])
        for line in ("  Reshape pos'n : 8192 (8.00 MiB 8.39 MB)\n  Delta Devices : 1 (4->5)\n", "      New Level : raid6\n"):
            self.assertTrue(rows(left(3, extra=line))[slice_of(3)]["reshaping"], line)

    def test_a_slice_that_cannot_vouch_for_the_array_has_no_header(self):
        good = text(3)
        cases = {"a spare": text(3, place="spare"), "no slot map": good.replace("Array State", "Other State"),
                 "two event counts": good.replace("         Events : 24\n", "         Events : 24\n         Events : 25\n"),
                 "a width that is no number": text(3, width="many"), "an unreadable map": text(3, slots="?"), "nothing": ""}
        for name, said in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(rows({slice_of(3): said})[slice_of(3)])
        with mock.patch.object(dirty, "run_cmd", return_value=CompletedProcess([], 1, good, "mdadm: No md superblock detected")):
            self.assertIsNone(dirty.header(slice_of(3)))


class SurvivorTests(unittest.TestCase):
    def check(self, texts, expected):
        self.assertEqual(dirty.survivors(rows(texts)), expected)

    def test_a_drive_that_was_out_before_the_cut_is_not_waited_for_and_one_in_service_is(self):
        four = [slice_of(d) for d in (0, 1, 3, 4)]
        self.check(left(0, 1, 3, 4), (four, False, False))
        self.check(left(0, 1, 3, 4, slots="AAAAA"), (four, True, True))

    def test_dual_redundancy_starts_with_one_or_two_members_missing(self):
        self.check(left(0, 1, 3, 4, level="raid6"), ([slice_of(d) for d in (0, 1, 3, 4)], False, False))
        self.check(left(0, 1, 4, level="raid6", slots="AA..A"), ([slice_of(d) for d in (0, 1, 4)], False, False))
        self.check(left(0, 1, 4, level="raid6", slots="AA.AA"), ([slice_of(d) for d in (0, 1, 4)], True, False))
        self.check(left(0, 1, 4, level="raid6", slots="AAAAA"), ([slice_of(d) for d in (0, 1, 4)], True, True))
        self.check(left(0, 1, level="raid6", slots="AA..."), None)

    def test_a_stale_slice_of_a_returned_drive_is_neither_used_nor_missed(self):
        texts = dict(left(0, 1, 3, 4), **left(2, slots="AAAAA", events=19))
        self.check(texts, ([slice_of(d) for d in (0, 1, 3, 4)], False, False))

    def test_like_md_one_missed_update_is_accepted_and_two_are_not(self):
        self.check(dict(left(0, 1, 3), **left(4, events=23)), ([slice_of(d) for d in (0, 1, 3, 4)], False, False))
        self.check(dict(left(0, 1, 3), **left(4, events=22)), None)

    def test_a_drive_that_failed_right_at_the_cut_is_left_out_like_md_does(self):
        """Its own header is one event behind and still has every slot in service; those of the others do not."""
        texts = dict(left(0, 1, 3, 4, events=25), **left(2, slots="AAAAA", events=24))
        self.check(texts, ([slice_of(d) for d in (0, 1, 3, 4)], False, False))
        self.check(dict(texts, **left(4, slots="AAAAA", events=24)), ([slice_of(d) for d in (0, 1, 3, 4)], False, False))

    def test_the_newest_headers_decide_what_was_in_service(self):
        four = [slice_of(d) for d in (0, 1, 3, 4)]
        self.check(dict(left(0, 1, events=25), **left(3, 4, slots="AAAAA")), (four, False, False))
        self.check(dict(left(0, 1, events=25, slots="AAAAA"), **left(3, 4)), (four, True, True))
        self.check(dict(left(0, 1, events=25, state="clean"), **left(3, 4)), None)

    def test_a_member_that_md_was_rebuilding_is_started_with_but_replaces_nobody(self):
        rebuilt = left(2, slots="AAAAA", extra="Recovery Offset : 1024 sectors\n")
        self.check(dict(left(0, 1, 3, 4, slots="AAAAA"), **rebuilt), ([slice_of(d) for d in range(5)], False, True))
        self.check(dict(left(0, 1, 3, slots="AAAAA"), **rebuilt), None)

    def test_anything_else_is_left_to_md_and_the_user(self):
        whole = left(0, 1, 2, 3, 4, slots="AAAAA")
        cases = {"not written to": left(0, 1, 3, 4, state="clean"), "a mirror": left(0, 1, level="raid1", width=3, slots="AA."),
                 "whole": whole, "too few": left(0, 1, 3), "a reshape": left(0, 1, 3, 4, extra="  Delta Devices : 1 (4->5)\n"),
                 "a replacement": left(0, 1, 3, 4, slots="AARAA"), "a wider map": left(0, 1, 3, 4, slots="AA.AAA"),
                 "a narrower map": left(0, 1, 2, level="raid6", slots="AAA."),
                 "a member that is out": left(0, 1, 3, 4, slots="AA..A"),
                 "two maps": dict(left(0, 1, 3), **left(4, slots="AAAAA")),
                 "two widths": dict(left(0, 1, 3), **left(4, width=6)), "two levels": dict(left(0, 1, 3), **left(4, level="raid6")),
                 "one slot twice": dict(left(0, 1, 3), **{slice_of(4): text(3)}),
                 "a slot beyond the width": dict(left(0, 1, 3), **{slice_of(4): text(7)})}
        for name, texts in cases.items():
            with self.subTest(case=name):
                self.check(texts, None)


class StartTests(unittest.TestCase):
    """dirty.start with everything it does, in order."""

    def setUp(self):
        self.texts, self.said, self.calls = left(0, 1, 3, 4), "", []
        self.zone = {"zone_idx": 3, "members": [{"drive_id": f"d{d}", "part_path": slice_of(d)} for d in range(5)]}
        self.named, self.stack = set(), ExitStack()
        self.addCleanup(self.stack.close)
        put = lambda where, name, **kw: self.stack.enter_context(mock.patch.object(where, name, **kw))
        put(dirty, "run_cmd", side_effect=self.command)
        put(dirty, "stop_leftovers", side_effect=lambda parts: self.calls.append(["stop", *parts]))
        self.find = put(dirty, "_created_array", side_effect=lambda names, uuid: self.calls.append(["find", sorted(names), uuid]) or "/dev/md9")
        self.bind = put(dirty, "bind_md_name", side_effect=lambda path, node: self.calls.append(["bind", path, node]))
        self.holders = put(alias, "name_holders", side_effect=lambda path: self.named)
        self.lookup = put(alias, "lookup", return_value=(self.zone, ["an older slice"]))

    def command(self, argv, **_):
        if argv[:2] == ["mdadm", "--examine"]:
            return CompletedProcess(argv, 0, self.texts[argv[-1]], "")
        self.calls.append(argv)
        return CompletedProcess(argv, 1 if self.said else 0, "", self.said)

    def start(self, without_missing=False, mark=None):
        """The result of one start and its policy, with an empty list of steps before it."""
        self.calls.clear()
        policy = policy_of(without_missing, {"the": "state"}, mark or (lambda idx: self.calls.append(["mark", idx])))
        return dirty.start(self.zone, PATH, UUID, list(self.texts), policy), policy

    def steps(self):
        return [call[0] for call in self.calls]

    def test_the_array_is_started_from_its_survivors_and_noted(self):
        self.texts.update(left(2, slots="AAAAA", events=19))
        runs, policy = self.start()
        self.assertTrue(runs)
        self.assertEqual(self.calls[0], ["stop", *self.texts], "what udev parked goes first, the stale slice included")
        self.assertEqual(self.calls[1:], [
            ["mark", 3], ["mdadm", "--assemble", "--force", "--run", f"--uuid={UUID}", PATH, *[slice_of(d) for d in (0, 1, 3, 4)]],
            ["find", ["loop0p4", "loop1p4", "loop3p4", "loop4p4"], UUID.replace(":", "")], ["bind", PATH, "/dev/md9"]])
        self.assertEqual((policy.started, policy.waiting, policy.failed, policy.renamed), ({"d2": [3]}, {}, {}, set()))

    def test_beside_an_old_array_that_has_the_name_it_gets_the_one_udev_would_give_it(self):
        self.named = {__file__}
        runs, policy = self.start()
        self.assertFalse(runs, "it does not run under the zone's name")
        self.assertEqual((self.steps(), self.calls[2][5]), (["stop", "mark", "mdadm", "find"], PATH + "_0"))
        self.assertEqual((policy.started, policy.renamed, policy.failed), ({"d2": [3]}, {3}, {}))
        self.assertEqual(self.lookup.call_args.args, ({"the": "state"}, self.zone))

    def test_beside_any_other_array_that_has_the_name_nothing_is_started(self):
        self.named, self.lookup.return_value = {__file__}, None
        for holders, reason in ((None, "has its name and is no old array of this zone[.] Stop that array, then run assemble again"),
                                (TranscendSysError("ambiguous mdadm rebuild-name reservation"), "^ambiguous mdadm rebuild-name reservation$")):
            with self.subTest(reason=reason):
                self.holders.side_effect = holders or (lambda path: self.named)
                runs, policy = self.start()
                self.assertEqual((runs, self.steps(), policy.started, policy.renamed), (False, ["stop"], {}, set()))
                self.assertEqual(list(policy.failed.values()), [[3]])
                self.assertRegex(next(iter(policy.failed)), reason)

    def test_a_dangling_link_does_not_take_the_name(self):
        self.named, self.lookup.return_value = {"/dev/md-that-is-gone"}, None
        runs, policy = self.start()
        self.assertTrue(runs)
        self.assertEqual((self.calls[2][5], policy.renamed), (PATH, set()))

    def test_a_drive_that_was_in_service_is_waited_for_unless_the_user_says_otherwise(self):
        self.texts = left(0, 1, 3, 4, slots="AAAAA")
        runs, policy = self.start()
        self.assertEqual((runs, self.calls, policy.waiting, policy.started), (False, [], {("d2", True): [3]}, {}))
        runs, policy = self.start(without_missing=True)
        self.assertEqual((runs, policy.waiting, policy.started), (True, {}, {"d2": [3]}))

    def test_an_array_that_md_still_does_not_start_is_reported_with_its_reason(self):
        self.said = "mdadm: failed to RUN_ARRAY: Input/output error\n"
        runs, policy = self.start()
        self.assertEqual((runs, self.steps(), policy.started), (False, ["stop", "mark", "mdadm"], {}))
        self.assertEqual(policy.failed, {"mdadm: failed to RUN_ARRAY: Input/output error": [3]})

    def test_what_is_in_the_way_is_reported_and_nothing_is_marked(self):
        """An inactive array that also holds a slice of something else."""
        with mock.patch.object(dirty, "stop_leftovers", side_effect=TranscendSysError("the inactive array /dev/md7 holds sdz1")):
            runs, policy = self.start()
        self.assertEqual((runs, self.calls, policy.failed), (False, [], {"the inactive array /dev/md7 holds sdz1": [3]}))

    def test_the_zone_stays_marked_whatever_happens_once_the_array_was_started(self):
        """udev can be slow, and the name can be taken in the meantime. The array runs then, and counts as clean."""
        for step in (self.find, self.bind):
            with self.subTest(step=step):
                step.side_effect, before = TranscendSysError("not in time"), step.side_effect
                runs, policy = self.start()
                step.side_effect = before
                self.assertEqual((runs, policy.failed, policy.started), (False, {"not in time": [3]}, {}))
                self.assertLess(self.steps().index("mark"), self.steps().index("mdadm"))

    def test_nothing_is_started_when_the_mark_cannot_be_saved(self):
        with self.assertRaisesRegex(OSError, "read-only"):
            self.start(mark=mock.Mock(side_effect=OSError("read-only file system")))
        self.assertEqual(self.steps(), ["stop"])

    def test_slices_of_another_array_or_without_a_header_do_not_count(self):
        for texts in (dict(left(0, 1, 3), **left(4, uuid=OTHER)), dict(left(0, 1, 3), **{slice_of(4): ""}), {slice_of(0): ""}):
            self.texts = texts
            runs, policy = self.start(without_missing=True)
            self.assertEqual((runs, self.calls, policy.started), (False, [], {}))

    def test_a_member_under_rebuild_is_named_when_no_drive_is_away(self):
        self.texts = dict(left(0, 1, 3, 4, slots="AAAAA"), **left(2, slots="AAAAA", extra="Recovery Offset : 1024 sectors\n"))
        runs, policy = self.start()
        self.assertEqual((runs, policy.started), (True, {"the member that md was rebuilding": [3]}))


class PolicyTextTests(unittest.TestCase):
    def test_the_zones_of_one_drive_share_a_note(self):
        policy = policy_of()
        policy.started = {"d2": [0, 3, 1], "d4": [5]}
        first, second = policy.warnings()
        self.assertRegex(first, "^zones 0, 1 and 3 were being written to when the power failed, and started without d2[.] .*run scrub")
        self.assertRegex(second, "^zone 5 was being written to when the power failed, and started without d4[.]")

    def test_a_failed_mount_says_first_what_keeps_the_zones_from_starting(self):
        error, policy = TranscendSysError("no verified md zones for trtestcut"), policy_of()
        self.assertIs(policy.refusal(error, []), error)
        policy.waiting, policy.failed, policy.idle = {("d2", True): [0, 1]}, {"some reason": [4]}, {0, 1, 4}
        self.assertRegex(str(policy.refusal(error, [])), "^zones 0 and 1 were being written to when the power failed[.] d2 had been in service "
                         "until then .*attach what is missing and run assemble again, and nothing is lost[.] .*--without-missing: .*; zone 4 was "
                         "being written to .* while a member was missing, and cannot be used: some reason; no verified md zones for trtestcut$")

    def test_a_failed_mount_also_names_the_other_zones_without_an_array_and_what_was_started(self):
        error, policy = TranscendSysError("could not mount"), policy_of()
        policy.failed, policy.idle, policy.started = {"some reason": [4]}, {2, 4, 5}, {"d2": [0]}
        self.assertRegex(str(policy.refusal(error, ["a note"])), "^zone 4 was .*: some reason; zones 2 and 5 have no usable array; zone 0 was being "
                         "written to when the power failed, and started without d2[.] .*; a note; could not mount$")

    def test_one_zone_without_an_array_is_named_too(self):
        policy = policy_of()
        policy.idle = {2}
        self.assertEqual(str(policy.refusal(TranscendSysError("could not mount"), [])), "zone 2 has no usable array; could not mount")

    def test_the_loss_is_ruled_out_only_when_the_array_would_be_whole_again(self):
        policy = policy_of()
        policy.waiting = {("d2 and d3", False): [1]}
        said = str(policy.refusal(TranscendSysError("x"), []))
        self.assertRegex(said, "Of d2 and d3, at least one had been in service until then: attach what you have and run assemble again[.]")
        self.assertNotIn("nothing is lost", said)


class AssembleTests(unittest.TestCase):
    """The start is tried only for an array that mdadm itself did not start."""

    def owned(self, states, started, running=UUID, **kwargs):
        zone = {"zone_idx": 3, "md_path": PATH, "members": []}
        live, asked = iter([{"present": state, "real_dev": "/dev/md9"} for state in states]), []
        with mock.patch.object(assemble, "run_cmd", return_value=CompletedProcess([], 0, "", "")), \
                mock.patch.object(assemble, "_md_identity", side_effect=lambda probe, *_: UUID if probe == "--examine" else running), \
                mock.patch.object(assemble, "read_md_state", side_effect=lambda _: next(live)), \
                mock.patch.object(dirty, "start", side_effect=lambda *args: asked.append(args) or started):
            got = assemble.assemble_owned_zone("trtestcut", zone, [slice_of(0)], lambda *_, **__: {slice_of(0)}, False, **kwargs)
        return got, asked

    def test_a_started_array_is_verified_like_any_other(self):
        policy = policy_of()
        got, asked = self.owned([False, False, True], True, start=policy)
        self.assertEqual(got, "/dev/md9")
        self.assertEqual((asked[0][1:3], list(asked[0][3]), asked[0][4]), ((PATH, UUID), [slice_of(0)], policy))

    def test_only_assemble_may_start_one(self):
        """Any other command gives no policy: it could not mark the zone for the scrub."""
        self.assertEqual(self.owned([False, False], True), (None, []))

    def test_another_array_that_runs_under_the_name_is_named_with_the_way_out(self):
        for running in (OTHER, None):  # None: mdadm cannot say
            with self.assertRaisesRegex(TranscendSysError, "^/dev/md9 has the name trtestcut_z3, but is another array or unreadable[.] "
                                        "Stop that array, then run assemble again$"):
                self.owned([True], False, running=running, start=policy_of())

    def test_an_array_that_runs_is_not_touched(self):
        self.assertEqual(self.owned([False, True], False, start=policy_of()), ("/dev/md9", []))
        self.assertEqual(self.owned([True], False, start=policy_of()), ("/dev/md9", []))


class CommandTests(unittest.TestCase):
    """What assemble, status, scrub and the command line make of it."""

    def setUp(self):
        self.state = {"pool": "trtestcut", "zones": [], "drives": [], "mountpoint": "/old", "btrfs_uuid": "fs"}
        self.saved = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (("pool_lock", nullcontext()), ("run_cmd", None), ("refresh_device_paths", None), ("_zone_candidates", []),
                            ("_scan_and_mount_pool", "fs"), ("_is_mounted", True), ("btrfs_scrub_summary", {"raw_rc": 0})):
            setattr(self, name, self.stack.enter_context(mock.patch.object(ops, name, return_value=value)))
        self.stack.enter_context(mock.patch.object(ops, "load_state", side_effect=lambda *_: dict(self.state)))
        self.stack.enter_context(mock.patch.object(ops, "save_state", side_effect=lambda _d, _p, state: self.saved.append(dict(state))))
        self.stack.enter_context(mock.patch.object(ops, "cmd_status", side_effect=lambda **_: {"pool": "trtestcut"}))
        self.stack.enter_context(mock.patch.object(ops.rebuild_alias, "restore", return_value=[]))
        self.stack.enter_context(mock.patch.object(ops.retired, "replay_retired"))

    def assemble(self, note, **kwargs):
        """One assemble whose boot step does something with the policy; returns the policy it was given."""
        seen = []

        def boot(_state, _parts, _dir, _loop, start, warnings):
            seen.append(start); note(start); warnings.append("a name note")
            return ["/dev/md9"], {}
        with mock.patch.object(ops, "_boot_devices", side_effect=boot):
            try:
                result = ops.cmd_assemble(pool="trtestcut", mountpoint="/new", state_dir="/s", loop_only=True, **kwargs)
            except (TranscendSysError, OSError) as error:
                result = error
        return result, seen[0]

    def marks(self):
        return [(state.get("scrub_due"), state["mountpoint"]) for state in self.saved]

    def test_assemble_marks_a_zone_at_once_and_says_what_it_started(self):
        self.state["scrub_due"] = [7]
        result, policy = self.assemble(lambda start: (start.mark(3), start.mark(0), start.started.update({"d2": [3, 0]})))
        self.assertEqual(self.marks(), [([3, 7], "/old"), ([0, 3, 7], "/old"), ([0, 3, 7], "/new")], "the marks alone, then everything")
        self.assertRegex(result["power_cut_warnings"][0], "^zones 0 and 3 were being written to")
        self.assertFalse(policy.without_missing)
        self.assertEqual((policy.state["pool"], policy.state["mountpoint"]), ("trtestcut", "/new"), "the state that it works on")
        result, policy = self.assemble(lambda start: None, without_missing=True)
        self.assertTrue(policy.without_missing)
        self.assertNotIn("power_cut_warnings", result)

    def test_a_pool_without_such_a_zone_gets_no_mark(self):
        self.assemble(lambda start: None)
        self.assertEqual(self.marks(), [(None, "/new")])

    def test_the_mark_outlives_a_mount_that_fails_and_a_command_that_ends_early(self):
        def ends(start):
            start.mark(3)
            raise OSError("anything")
        error, _ = self.assemble(ends)
        self.assertEqual((str(error), self.marks()), ("anything", [([3], "/old")]))
        self.saved.clear()
        self._scan_and_mount_pool.side_effect = TranscendSysError("could not mount")
        error, _ = self.assemble(lambda start: (start.mark(3), start.started.update({"d2": [3]}), start.waiting.update({("d4", True): [1]})))
        self.assertRegex(str(error), "^zone 1 was being written to .*d4 had been in service until then.*; zone 3 was being written to .*, and "
                         "started without d2.*; a name note; could not mount$")
        self.assertEqual(self.marks(), [([3], "/old")], "nothing else is saved")
        self.saved.clear()
        error, _ = self.assemble(lambda start: None)
        self.assertEqual((str(error), self.saved), ("a name note; could not mount", []))

    def test_every_way_of_starting_an_array_gets_the_policy(self):
        policy, seen = policy_of(), []
        note = lambda name, result: mock.patch.object(ops if not isinstance(name, tuple) else name[0], name if isinstance(name, str) else name[1],
                                                      side_effect=lambda *_a, start=None, **_k: seen.append((name if isinstance(name, str) else name[1], start)) or result)
        zones = [{"zone_idx": idx, "md_path": f"/dev/md/z{idx}", "members": []} for idx in range(5)]
        state = dict(self.state, zones=zones, pending_remove={"zone_idx": 0}, pending_reprotect={"zone_idx": 1}, pending_relayout={"zone_idx": 3})
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(ops, "_half_done_steps", return_value={2: {"widen": {}}}))
            stack.enter_context(mock.patch.object(ops, "_locate_rebuilt_alias", return_value=None))
            for name in ((ops.removal, "pending_boot_device"), (ops.rezone, "boot_device"), "_widen_boot_device", "_evacuating_boot_device",
                         "_owned_boot_device"):
                stack.enter_context(note(name, "/dev/md9"))
            for name in ("_opening_boot_devices", "_relayout_boot_devices"):
                stack.enter_context(note(name, ["/dev/md9"]))
            devices, renamed = ops._boot_devices(state, [[]] * 5, "/s", True, policy, [])
        self.assertEqual((len(devices), renamed), (7, {}))
        self.assertEqual([name for name, _ in seen], ["pending_boot_device", "boot_device", "_widen_boot_device", "_evacuating_boot_device",
                                                      "_owned_boot_device", "_opening_boot_devices", "_relayout_boot_devices"])
        self.assertTrue(all(start is policy for _, start in seen))

    def boot(self, locate, owned):
        """_boot_devices for three saved zones: what it returns, the policy and the warnings."""
        zones = [{"zone_idx": idx, "md_path": f"/dev/md/z{idx}", "members": []} for idx in range(3)]
        policy, said = policy_of(), ["an earlier note"]
        with mock.patch.object(ops, "_locate_rebuilt_alias", side_effect=locate), mock.patch.object(ops, "_owned_boot_device", side_effect=owned):
            devices, renamed = ops._boot_devices(dict(self.state, zones=zones), [[]] * 3, "/s", True, policy, said)
        return devices, sorted(renamed), policy, said

    def test_an_array_started_beside_an_old_one_is_found_through_its_members(self):
        for found, devices, names, notes, idle in ((True, ["/dev/md120"], [1], [], {0, 2}), (False, [], [], ["zone 1 second look"], {0, 1, 2})):
            looks = []

            def locate(_state, zone, _loop, said):
                looks.append(zone["zone_idx"])
                if zone["zone_idx"] != 1:
                    return None
                if looks.count(1) == 2 and found:
                    return ("/dev/md120", "uuid", [], True)
                said.append(f"zone 1 {'first' if looks.count(1) == 1 else 'second'} look")
                return None

            def owned(_state, zone, _parts, _loop, start):
                if zone["zone_idx"] == 1:
                    start.renamed.add(1)
            with self.subTest(found=found):
                got, renamed, policy, said = self.boot(locate, owned)
                self.assertEqual((got, renamed, said, looks), (devices, names, ["an earlier note", *notes], [0, 1, 1, 2]))
                self.assertEqual(policy.idle, idle)

    def test_the_zones_without_an_array_are_noted_and_those_with_one_are_not(self):
        bound = {1: ("/dev/md7", "uuid", [], True), 2: ("/dev/md8", "uuid", [], False)}
        for runs, idle in (("/dev/md9", set()), (None, {0})):
            got, renamed, policy, _ = self.boot(lambda _state, zone, _loop, _said: bound.get(zone["zone_idx"]), lambda *_a, **_k: runs)
            self.assertEqual((got, renamed, policy.idle), ([device for device in (runs, "/dev/md7") if device], [1, 2], idle))

    def test_the_policy_reaches_the_start_in_every_one_of_them(self):
        policy, seen = policy_of(), []
        owned = lambda *_a, start=None, **_k: seen.append(start)
        zone = {"zone_idx": 3, "md_path": PATH, "members": [], "raid_level": "raid5", "raid_devices": 5}
        with ExitStack() as stack:
            for module in (ops, ops.removal, ops.rezone):
                stack.enter_context(mock.patch.object(module, "assemble_owned_zone", side_effect=owned))
            stack.enter_context(mock.patch.object(ops.reclaim, "replay_quarantine"))
            stack.enter_context(mock.patch.object(ops.reclaim, "boot_parts", return_value=[]))
            stack.enter_context(mock.patch.object(ops.reclaim, "quarantine_members"))
            stack.enter_context(mock.patch.object(ops.reclaim, "_verified_signatures", return_value={}))
            stack.enter_context(mock.patch.object(ops.removal, "_pending_boot_target", return_value=(zone, [__file__], "u")))
            stack.enter_context(mock.patch.object(ops.removal, "_member_md", return_value="u"))
            stack.enter_context(mock.patch.object(ops.relayout_journal, "wiped_pieces", return_value=[{"build_ids": ["d0"], "md_uuid": "u"}]))
            stack.enter_context(mock.patch.object(ops.relayout_run, "piece_zone", return_value=zone))
            stack.enter_context(mock.patch.object(ops, "opened_zone", return_value=zone))
            stack.enter_context(mock.patch.object(ops, "slice_of", return_value=None))
            state = {"pool": "trtestcut"}
            ops._owned_boot_device(state, zone, [], True, start=policy)
            ops._owned_boot_device(dict(state, pending_reclaim={"zone_idx": 3}), zone, [], True, start=policy)
            fallback = {"zone_idx": 3, "md_uuid": "u", "fallback": {"recovery_uuid": None}}
            ops._owned_boot_device(dict(state, pending_reclaim=fallback), zone, [], True, start=policy)
            ops._widen_boot_device(state, zone, [], {"path": "recreate", "phase": "decided"}, "/s", True, start=policy)
            ops._evacuating_boot_device(state, zone, [], True, start=policy)
            step = {"kind": "unlock", "part_num": 1, "open": {"phase": "wiped", "new_id": "d5", "md_uuid": "u"}}
            ops._opening_boot_devices(state, {4: step}, True, start=policy)
            ops._relayout_boot_devices(state, True, start=policy)
            ops.removal.pending_boot_device(dict(state, pending_remove={}), zone, [], None, True, start=policy)
            ops.rezone.boot_device(dict(state, pending_reprotect={"phase": "evacuate", "uuid": "u"}), zone, [__file__], None, True, start=policy)
        self.assertEqual((len(seen), [start is policy for start in seen]), (9, [True] * 9))

    def test_a_scrub_that_found_nothing_takes_the_mark_away_and_one_that_failed_does_not(self):
        self.state["scrub_due"] = [0, 3]
        with mock.patch.object(storage, "run_cmd", return_value=None) as run:
            ops.cmd_scrub(pool="trtestcut", state_dir="/s", loop_only=True)
        self.assertEqual(run.call_args.args[0], ["btrfs", "scrub", "start", "-B", "/old"])
        self.assertEqual(run.call_args.kwargs["timeout"], storage.DEFAULT_OPERATION_TIMEOUT_SEC)
        self.assertEqual([("scrub_due" in state, state["mountpoint"]) for state in self.saved], [(False, "/old")])
        self.saved.clear()
        failed = TranscendSysError("command failed (rc=3): btrfs scrub start -B /old\\nstderr: ERROR: there are 3 uncorrectable errors")
        with mock.patch.object(storage, "run_cmd", side_effect=failed), \
                self.assertRaisesRegex(TranscendSysError, "3 uncorrectable errors; Btrfs found damaged data .*checksum error.*delete them and run scrub again until it finds nothing"):
            ops.cmd_scrub(pool="trtestcut", state_dir="/s", loop_only=True)
        self.assertEqual(self.saved, [])

    def test_a_scrub_without_a_mark_saves_nothing(self):
        with mock.patch.object(storage, "run_cmd", return_value=None):
            ops.cmd_scrub(pool="trtestcut", state_dir="/s", loop_only=True)
        self.assertEqual(self.saved, [])

    def test_an_evacuation_that_meets_a_damaged_block_says_what_to_do(self):
        for said, hint in (("ERROR: error removing device '/dev/md125': Input/output error", True),
                           ("ERROR: error removing device '/dev/md125': No space left on device", False)):
            with self.subTest(said=said), mock.patch.object(storage, "run_cmd", side_effect=TranscendSysError(said)), \
                    self.assertRaises(TranscendSysError) as caught:
                storage.evacuate_btrfs_device("/dev/md125", "/mnt")
            self.assertEqual("Restore or delete them and run scrub again until it finds nothing" in str(caught.exception), hint)
            self.assertTrue(str(caught.exception).startswith(said))

    def test_the_command_line_takes_the_option_and_prints_the_notes(self):
        status = {"pool": "p", "mountpoint": "/m", "state": "DEGRADED", "redundancy": "sdr", "drives": [], "zones": [], "raw_bytes": 0,
                  "protected_usable_bytes": 0, "used_bytes": 0, "free_est_bytes": 0, "unprotected_tail_bytes": 0, "scrub_due": [0, 3]}
        for argv, expected in (([], False), (["--without-missing"], True)):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "cmd_assemble", return_value=dict(status, power_cut_warnings=["the note"], alias_warnings=["a name"])) as run, \
                    mock.patch.object(cli, "start_pool_timers", return_value={"action": "started", "units": []}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["assemble", "--pool", "p", "--mountpoint", "/m", *argv]), 0)
            self.assertEqual(run.call_args.kwargs["without_missing"], expected)
            self.assertIn("run scrub: zones 0, 3 were being written to when the power failed", out.getvalue())
            self.assertEqual(err.getvalue(), "the note\na name\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli._print_status(dict(status, scrub_due=[]))
        self.assertNotIn("run scrub", out.getvalue())


class StatusTests(unittest.TestCase):
    def test_status_reports_the_zones_that_wait_for_a_scrub(self):
        state = {"pool": "trtestcut", "zones": [], "drives": [], "mountpoint": "/m", "redundancy": "sdr", "unprotected_tails": [], "min_zone_bytes": 1}
        with mock.patch.object(ops, "_is_mounted", return_value=False), mock.patch.object(ops, "_removal_report", return_value={}), \
                mock.patch.object(ops, "_relayout_report", return_value={}), mock.patch.object(ops.replacing, "report", return_value={}):
            for mark, expected in ((None, []), ([0, 3], [0, 3])):
                with mock.patch.object(ops, "_load_operational_state", return_value=dict(state, **({"scrub_due": mark} if mark else {}))):
                    self.assertEqual(ops.cmd_status(pool="trtestcut", state_dir="/s", loop_only=True)["scrub_due"], expected)


if __name__ == "__main__":
    unittest.main()
