"""A zone whose array has lost more members than it can do without.

On Debian 13 (2026-12-25) two of four drives were pulled out of a running pool, one after the other. The raid5 arrays had lost one member too many, and md
took no more data for them. status said DEGRADED all the same, the health check began a repair, and `replace` rewrote a disk that was needed. After a
restart with all drives nothing started these arrays. mdadm --assemble --force did, but from all four slices: also from those of the drive that had left
first and lacked what was written since."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import re
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock
import zlib

import transcend_assemble as assemble
import transcend_dirty_start as dirty
import transcend_ops as ops
import transcend_rebind as rebind
import transcend_rebuild_alias as alias
import transcend_sys as storage
import transcendraid as cli
from test_dirty_start import FURTHER, OTHER, PATH, UUID, WIDENING, left, numbered, policy_of, slice_of, superblock_of
from test_running_operation import BUILT, GONE, POOL, RunningCase
from transcend_sys import TranscendSysError


def head(role, events, slots, time="later", **more):
    """The header of one slice: its slot, the number of md's last write to it, and the slots that it shows in service. md knows each member by its slot."""
    return {"uuid": UUID, "level": "raid5", "width": len(slots), "dirty": False, "events": events, "time": time, "role": role, "slots": slots,
            "rebuilding": False, "reshaping": "", "member": role, "members": {slot for slot, letter in enumerate(slots) if letter != "."}, **more}


class LastInServiceTests(unittest.TestCase):
    """d0 to d4 are slices. d0 and d1 are left in service. A raid5 of four can do without one member, a raid6 of five without two."""

    def check(self, expected, **heads):
        self.assertEqual(dirty.last_in_service(heads), expected)

    LEFT = {"d0": head(0, 30, "AA.."), "d1": head(1, 30, "AA..")}
    LAST, BEFORE = head(2, 25, "AAA."), head(3, 18, "AAAA", "earlier")

    def test_it_takes_the_slices_that_are_left_and_the_one_that_left_last(self):
        self.check((["d0", "d1", "d2"], ["d2"], True), **self.LEFT, d2=self.LAST, d3=self.BEFORE)
        self.check((["d0", "d1", "d2"], ["d2"], True), **self.LEFT, d2=self.LAST)
        self.check((["d0", "d1", "d2"], ["d2"], True), d0=head(0, 30, "AA.."), d1=head(1, 29, "AA.."), d2=self.LAST)

    def test_it_takes_all_that_left_at_the_same_moment(self):
        self.check((["d0", "d1", "d2", "d3"], ["d2", "d3"], True), **self.LEFT, d2=head(2, 25, "AAAA"), d3=head(3, 25, "AAAA"))

    def test_a_drive_that_is_not_attached_can_have_been_in_service_longer(self):
        self.check((["d0", "d1", "d3"], ["d3"], False), **self.LEFT, d3=self.BEFORE)
        self.check((["d0", "d1", "d2"], ["d2"], False), **self.LEFT, d2=head(2, 25, "AAAA"))

    def test_an_array_that_was_started_again_went_on_without_the_drives_that_were_left_out(self):
        """d2 and d3 left, and the array failed. Then d1 dropped out too. The array was started again from the others, and one more left later."""
        again = {"d0": head(0, 45, "A..A"), "d3": head(3, 45, "A..A")}
        self.check((["d0", "d1", "d3"], ["d1"], False), **again, d1=head(1, 30, "AA.."))
        self.check((["d0", "d1", "d3"], ["d1"], True), **again, d1=head(1, 43, "AA.A"))

    def test_any_slice_can_show_that_it_was_started_again(self):
        """copy is a copy of d1 from the time after the first failure, when d0 had dropped out too. d0 is in service now, but d2 is as it was before."""
        left = {"d0": head(0, 40, "AA.."), "d1": head(1, 40, "AA.."), "d2": self.LAST}
        self.check((["d0", "d1", "d2"], ["d2"], True), **left)
        self.check((["d0", "d1", "d2"], ["d2"], False), **left, copy=head(1, 35, ".A.."))

    def test_the_number_from_before_the_last_start_by_force_tells_too(self):
        """d3 left, then d2. The array was started again without d2, went on with d3, and failed once more. Now d2 is attached, and d3 is away. d2 can be one
        ahead of the slices that were taken then: the power failed when only d2 had md's last write."""
        for restarted, certain in ((0, True), (23, True), (24, False), (25, False), (30, False)):
            with self.subTest(restarted=restarted):
                self.assertEqual(dirty.last_in_service({**self.LEFT, "d2": self.LAST}, restarted), (["d0", "d1", "d2"], ["d2"], certain))

    def test_a_slot_that_was_filled_anew_proves_nothing(self):
        """A raid6 of four. d2 and d3 left, then the pool was used with only those two. d0 was given back to them, and they left again. d1 shows slot 0 in
        service, but that was the old slice of d0. md knows the new one by another number."""
        six = {"level": "raid6"}
        new, d1 = head(0, 40, "A...", member=4, members={4}, **six), head(1, 25, "AA..", **six)
        self.check((["d0", "d1"], ["d1"], False), d0=new, d1=d1)
        self.check((["d0", "d1"], ["d1"], True), d0=dict(new, member=0, members={0}), d1=d1)

    def test_one_that_was_being_rebuilt_may_be_unknown(self):
        """A raid6 of five that lacked d3. d1 and d2 left at the moment when a new drive took the slot of d4. They have never seen it, but it has no data yet."""
        left = {"level": "raid6", "members": {0, 5}}
        pair = {name: head(slot, 25, "AAA.A", level="raid6") for name, slot in (("d1", 1), ("d2", 2))}
        self.check((["d0", "d1", "d2", "new"], ["d1", "d2"], True), d0=head(0, 30, "A...A", **left), new=head(4, 30, "A...A", rebuilding=True, member=5, **left), **pair)
        self.check((["d0", "d1", "d2", "new"], ["d1", "d2"], False), d0=head(0, 30, "A...A", **left), new=head(4, 30, "A...A", member=5, **left), **pair)

    def test_those_that_left_together_start_alone_when_the_others_can_have_gone_on(self):
        """A raid6 of four was used with two of its drives, and later with the other two. The two that left have the data of one moment, and need no other."""
        six = {"level": "raid6"}
        pair = {"d0": head(0, 12, "AAAA", **six), "d1": head(1, 12, "AAAA", **six)}
        self.check((["d0", "d1"], ["d0", "d1"], False), d3=head(3, 20, "..AA", **six), **pair)
        self.check((["d0", "d1", "d3"], ["d0", "d1"], True), d3=head(3, 20, "...A", members={3}, **six), **{name: dict(row, slots="AA.A") for name, row in pair.items()})
        self.check((["d0", "d2", "d3"], ["d0"], False), d2=head(2, 20, "..AA.", **six), d3=head(3, 20, "..AA.", **six), d0=head(0, 12, "AAAA.", **six))

    def test_a_power_failure_can_hit_two_starts_in_a_row(self):
        """md was writing its headers both times, and the same drives got them. So the others are two behind, but nothing else was written."""
        late = {f"d{d}": head(d, 10, "AAAA") for d in range(3)}
        self.check((["d0", "d1", "d2", "d3"], ["d0", "d1", "d2"], False), d3=head(3, 12, "AAAA"), **late)
        self.check((["d0", "d2", "d3"], ["d0", "d2"], False), d3=head(3, 12, "A.AA"), d0=head(0, 10, "A.AA"), d2=head(2, 10, "A.AA"), d1=self.BEFORE | {"role": 1, "events": 5})
        self.check((["d0", "d2", "d3"], ["d0", "d2"], False), d3=head(3, 12, "AAAA"), d0=late["d0"], d2=late["d2"])
        self.check(([], [], False), d3=head(3, 12, "AAAA"), d0=late["d0"])
        self.check(([], [], False), d3=head(3, 12, "AAAA"), **late | {"d2": head(2, 10, "AAAA", rebuilding=True), "d1": late["d1"] | {"rebuilding": True}})

    def test_old_copies_of_single_drives_are_not_taken_for_that(self):
        """They do not agree with each other."""
        d3, late = head(3, 12, "AAAA"), {"d0": head(0, 10, "AAAA"), "d1": head(1, 10, "AAAA")}
        for changed in (head(2, 10, "AAAA", "earlier"), head(2, 9, "AAAA"), head(2, 10, "AAA.")):
            self.check(([], [], False), d3=d3, d2=changed, **late)
        self.check(([], [], False), d3=d3, copy=head(1, 10, "AAAA"), **late)

    def test_a_slice_that_was_replaced_since_is_none_of_them(self):
        """md knows the slice that took the place of d1 by another number. The newest header shows the slot in service, but that is not d1. Its slice did not agree
        with the others, and so none of them was taken."""
        seen = {"members": {0, 2, 3, 5}}
        d3, late = head(3, 12, "AAAA", **seen), {"d0": head(0, 10, "AAAA", **seen), "d2": head(2, 10, "AAAA", **seen)}
        for old in (head(1, 4, "AAAA", "earlier"), head(1, 10, "AAAA")):
            self.check((["d0", "d2", "d3"], ["d0", "d2"], False), d3=d3, d1=old, **late)
        self.check((["d0", "d1", "d2", "d3"], ["d0", "d1", "d2"], False), d3=d3, d1=head(1, 10, "AAAA", member=5, **seen), **late)

    def test_they_are_better_than_one_that_had_left_before(self):
        """A raid6 of four. d1 was out of service for weeks."""
        six = {"level": "raid6"}
        d1, d3 = head(1, 5, "AAAA", "earlier", **six), head(3, 12, "A.AA", **six)
        self.check((["d0", "d2", "d3"], ["d0", "d2"], False), d3=d3, d1=d1, d0=head(0, 10, "A.AA", **six), d2=head(2, 10, "A.AA", **six))
        self.check((["d1", "d3"], ["d1"], False), d3=d3, d1=d1)

    def test_members_also_drop_out_once_the_array_has_failed(self):
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), d0=head(0, 33, "A..."), d1=head(1, 30, "AA.."), d2=self.LAST, d3=self.BEFORE)

    def test_one_that_missed_only_the_last_note_is_better_than_one_that_left_long_ago(self):
        """d3 dropped out long ago. Then d1 and d2 go in one moment. md's last note that shows both in service still reached d1, but not d2. d2 lacks nothing, for md
        waits with new data until it has noted that d2 is gone, and the array had failed by then."""
        both = {"d0": head(0, 30, "A..."), "d1": head(1, 29, "AAA."), "d2": head(2, 28, "AAA.", "before"), "d3": self.BEFORE}
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), **both)
        self.check((["d0", "d1", "d2"], ["d2"], True), **{**both, "d0": head(0, 30, "AA..")})
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), **both, copy=head(1, 28, "AAA.", "before"))
        self.assertEqual(dirty.last_in_service(both, 26), (["d0", "d1", "d2"], ["d1", "d2"], True))
        self.assertEqual(dirty.last_in_service(both, 27), (["d0", "d1", "d2"], ["d1", "d2"], False))

    def test_a_controller_that_fails_takes_its_drives_one_after_the_other(self):
        """All were in service. md's last note with all of them still reached d0 and d1, the next one d0 alone. The number can also be higher on those that missed
        the note, because md lowers it when a whole array becomes clean."""
        d0, others = head(0, 30, "A..."), lambda *numbers: {f"d{d}": head(d, number, "AAAA") for d, number in enumerate(numbers, 1)}
        for numbers in ((29, 28, 28), (28, 29, 28), (28, 28, 29)):
            with self.subTest(numbers=numbers):
                self.check((["d0", "d1", "d2", "d3"], ["d1", "d2", "d3"], True), d0=d0, **others(*numbers))
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), d0=d0, d3=self.BEFORE, **others(29, 28))
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), d0=d0, d1=head(1, 29, "AAA."), d2=head(2, 28, "AAAA"), d3=self.BEFORE)
        self.check((["d0", "d2", "d3"], ["d2", "d3"], True), d0=d0, **others(28, 29, 29))
        self.check(([], [], False), d0=d0, d3=self.BEFORE, **others(29, 27))

    def test_only_when_that_is_certain(self):
        """Otherwise it can be an old copy, or a slice that was replaced since. Then d3 is what there is, or nothing, and two of them contradict each other."""
        both, old = {"d0": head(0, 30, "A..."), "d1": head(1, 29, "AAA."), "d3": self.BEFORE}, (["d0", "d1", "d3"], ["d1", "d3"], False)
        for text, expected, others in (("two writes behind", old, {"d2": head(2, 27, "AAA.")}),
                                       ("not the member that md had there", old, {"d2": head(2, 28, "AAA.", member=4, members={0, 1, 4})}),
                                       ("never filled", old, {"d2": head(2, 28, "AAA.", rebuilding=True)}),
                                       ("a drive and its copy", ([], [], True), {"d2": head(2, 28, "AAA."), "copy": head(2, 28, "AAA.")}),
                                       ("two moments", ([], [], True), {"d2": head(2, 28, "AAA."), "copy": head(2, 28, "AAA.", "before")})):
            with self.subTest(text=text):
                self.check(expected, **both, **others)

    def test_it_is_only_taken_when_it_is_needed(self):
        """A raid6 of five needs three members. d3 missed the note too, but d0 to d2 are enough. And a note that shows it out of service says nothing for it."""
        six = lambda *place, **more: head(*place, level="raid6", **more)
        left = {"d0": six(0, 30, "A...."), "d1": six(1, 29, "AAAA."), "d2": six(2, 29, "AAAA.")}
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), **left, d3=six(3, 28, "AAAA."))
        self.check((["d0", "d1", "d3"], ["d1", "d3"], False), d0=left["d0"], d1=six(1, 29, "AAA.."), d3=six(3, 28, "AAAA."))

    def test_all_that_missed_the_note_can_be_taken(self):
        """A zone of three needs two. d0 and d1 go in one moment, and md's last note with both reached only d1. When d0 counts too, the array cannot have gone on
        with it after d1 had left."""
        three = {"d0": head(0, 28, "AAA"), "d1": head(1, 29, "AAA"), "d2": head(2, 31, "..A")}
        self.check((["d1", "d2"], ["d1"], False), **three)
        for changed, restarted, expected in (({}, 0, (["d0", "d1", "d2"], ["d0", "d1"], True)), ({}, 26, (["d0", "d1", "d2"], ["d0", "d1"], True)),
                                             ({}, 27, (["d0", "d1"], ["d0", "d1"], False)), ({"d0": head(0, 27, "AAA")}, 0, (["d1", "d2"], ["d1"], False))):
            with self.subTest(changed=changed, restarted=restarted):
                self.assertEqual(dirty.last_in_service({**three, **changed}, restarted, True), expected)

    def test_a_raid6_fails_with_the_third_that_leaves(self):
        six = {"level": "raid6"}
        left = {"d0": head(0, 30, "AA...", **six), "d1": head(1, 30, "AA...", **six)}
        before = {"d3": head(3, 20, "AAAA.", **six), "d4": head(4, 10, "AAAAA", **six)}
        self.check((["d0", "d1", "d2"], ["d2"], True), **left, d2=head(2, 25, "AAA..", **six), **before)
        self.check((["d0", "d1", "d3"], ["d3"], False), **left, **before)
        self.check((["d0", "d1", "d3"], ["d3"], False), d0=head(0, 30, "AAA..", **six), d1=head(1, 30, "AAA..", **six), **before)
        self.check(None, **{f"d{d}": head(d, 30, "AAA..", **six) for d in range(3)}, **before)

    def test_the_number_can_be_the_same_before_and_after_a_drive_left(self):
        """md had lowered it, because the array became clean, when it noticed that the drive was gone."""
        whole = {"d2": head(2, 30, "AAAA", "earlier"), "d3": head(3, 30, "AAAA", "earlier")}
        self.check((["d0", "d1", "d2", "d3"], ["d2", "d3"], True), **self.LEFT, **whole)
        self.check((["d0", "d1", "d2"], ["d2"], True), **self.LEFT, d2=head(2, 30, "AAA."), d3=whole["d3"])

    def test_a_slice_whose_slot_was_in_service_later_is_old(self):
        self.check(([], [], False), d0=head(0, 30, "A..A"), d1=head(1, 25, "AAAA"), d2=head(2, 12, "AAAA"))
        left = {"d0": head(0, 30, "A..A"), "new": head(3, 30, "A..A", rebuilding=True), "d1": head(1, 25, "AA.A")}
        self.check((["d0", "d1", "d2", "new"], ["d1", "d2"], False), **left, d2=head(2, 24, "AAAA"))
        # The drive that "new" replaces shows that slot 2 was in service when it left. So this slice of slot 2 had been replaced before.
        self.check(([], [], False), **left, d2=head(2, 12, "AAAA"), d3=head(3, 20, "AAAA"))
        # d4 and d3 left one after the other, and were replaced. Then three drives left at once, d2 and the two new ones.
        six = {"level": "raid6"}
        self.check((["d0", "d1", "d2"], ["d2"], False), d0=head(0, 30, "AA...", **six), d1=head(1, 30, "AA...", **six), d2=head(2, 25, "AAAAA", **six), d3=head(3, 8, "AAAA.", **six))

    def test_the_slot_of_a_member_that_is_being_rebuilt_proves_nothing(self):
        """Its drive may have come later. Until then another one had the slot, and the array went on with that."""
        left = {"d1": head(1, 30, ".AAA"), "d2": head(2, 30, ".AAA")}
        self.check((["d0", "d1", "d2", "d3"], ["d0"], False), **left, d3=head(3, 30, ".AAA", rebuilding=True), d0=head(0, 25, "AAAA"))
        self.check(None, **left, d3=head(3, 30, ".AAA"), d0=head(0, 25, "AAAA"))

    def test_a_member_that_left_while_it_was_being_rebuilt_is_no_help(self):
        self.check(([], [], False), **self.LEFT, d2=head(2, 25, "AAA.", rebuilding=True))
        self.check((["d0", "d1", "d3"], ["d3"], False), **self.LEFT, d2=head(2, 25, "AAA.", rebuilding=True), d3=self.BEFORE)

    def test_what_is_attached_can_be_too_little(self):
        self.check(([], [], False), **self.LEFT)
        self.check(([], [], False), d0=self.LEFT["d0"], d2=self.LAST)

    def test_an_array_with_enough_members_is_left_to_md(self):
        self.check(None, d0=head(0, 30, "AAA."), d1=head(1, 30, "AAA."), d2=head(2, 30, "AAA."), d3=self.BEFORE)

    def test_a_member_that_is_missing_can_have_been_in_service_to_the_end(self):
        """The array has not failed: d3 left long ago, and d2 is not attached. What was written in between is only on d2."""
        two = {"d0": head(0, 30, "AAA."), "d1": head(1, 30, "AAA.")}
        self.check(([], [], False), **two)
        self.check((["d0", "d1", "d3"], ["d3"], False), **two, d3=self.BEFORE)

    def test_a_new_member_that_is_missing_was_still_being_rebuilt(self):
        """d1 left while md rebuilt d3, a new drive. The others have everything, but another drive can have been in that slot when d1 left."""
        three = {"d0": head(0, 30, "A.AA"), "d2": head(2, 30, "A.AA"), "d1": head(1, 25, "AAAA")}
        self.check((["d0", "d1", "d2"], ["d1"], False), **three)
        self.check((["d0", "d1", "d2", "d3"], ["d1"], False), **three, d3=head(3, 30, "A.AA", rebuilding=True))

    def test_a_member_that_md_was_copying_to_its_replacement_is_in_service(self):
        """mdadm shows an R for it. The replacement has no header here."""
        copied = {"d0": head(0, 30, "AR.."), "d1": head(1, 30, "AR..")}
        self.check((["d0", "d1", "d2"], ["d2"], True), **copied, d2=head(2, 25, "ARA."), d3=self.BEFORE)
        self.check((["d0", "d1", "d2"], ["d1", "d2"], True), d0=head(0, 33, "A..."), d1=copied["d1"], d2=head(2, 25, "ARA."))
        self.check((["d0", "d1", "d2"], ["d2"], True), **self.LEFT, d2=head(2, 25, "AAR."), d3=self.BEFORE)
        self.check(([], [], True), **copied, d2=head(2, 30, "A.R."), d3=self.BEFORE)

    def test_headers_that_do_not_agree_are_left_to_the_user(self):
        cases = {"two levels": {"d2": dict(self.LAST, level="raid6")}, "two widths": {"d2": dict(self.LAST, width=5)},
                 "a map of another width": {"d0": head(0, 30, "AA...", width=4), "d1": head(1, 30, "AA...", width=4), "d2": head(2, 25, "AAA..", width=4)},
                 "one that left in the middle of a reshape": {"d2": dict(self.LAST, reshaping="8192, 1 (3->4)")}}
        for name, heads in cases.items():
            with self.subTest(case=name):
                self.check(None, **{**self.LEFT, **heads})
        mirror = {"level": "raid1"}
        self.check(None, d0=head(0, 30, "A.", **mirror), d1=head(1, 25, "AA", **mirror))

    def test_headers_that_contradict_each_other(self):
        """mdadm --assemble --force gives all slices that it takes the same number, and can show all of them in service in one header."""
        for case in ({"d2": head(2, 30, "AAAA"), "d3": head(3, 30, "AAAA", "earlier")}, {"d2": self.LAST, "d3": dict(self.LAST)},
                     {"d2": head(2, 30, "..AA"), "d3": head(3, 30, "..AA")}):
            with self.subTest(case=case):
                self.check(([], [], True), **self.LEFT, **case)

    def test_a_slice_that_a_start_by_force_left_out_comes_last(self):
        """d2 had left last, and was away. The array was started again from the others, and one of these dropped out soon. Now all are attached."""
        left = {"d1": head(1, 16, ".A."), "d0": head(0, 14, "AA.")}
        for number in (13, 14, 15):
            with self.subTest(number=number):
                self.check((["d0", "d1"], ["d0"], True), **left, d2=head(2, number, "..A", "earlier"))
        self.check((["d1", "d2"], ["d2"], False), d1=left["d1"], d2=head(2, 15, "..A", "earlier"))
        six = {"level": "raid6"}
        self.check((["d1", "d2"], ["d2"], True), d1=head(1, 16, ".A..", **six), d2=head(2, 13, ".AA.", **six),
                   d0=head(0, 15, "A..A", "earlier", **six), d3=head(3, 15, "A..A", "earlier", **six))

    def test_it_is_taken_when_the_others_are_too_few(self):
        """d0 is gone, and old is what d1 was before it was replaced."""
        self.check((["d1", "d2"], ["d2"], False), d1=head(1, 16, ".A."), d2=head(2, 15, "..A"), old=head(1, 12, "AAA", "earlier"))

    def test_the_others_left_when_a_new_drive_was_added(self):
        """The new drive is there for d3. The others dropped out when md began to write to it, so they do not show it in service."""
        new, last = head(3, 15, "...A", rebuilding=True), {f"d{n}": head(n, 13, "AAA.") for n in range(3)}
        old = {f"old{n}": head(n, 12, "AAAA", "earlier", level="raid6") for n in range(3)}
        self.check((["d0", "d1", "d2", "new"], ["d0", "d1", "d2"], False), **last, new=new, old3=head(3, 12, "AAAA", "earlier"))
        self.check((["d0", "d1", "d2", "new"], ["d0", "d1", "d2"], True), new=new, **{name: dict(row, slots="AAAA") for name, row in last.items()})
        self.check((["d0", "d1", "d2", "new"], ["d0", "d1", "d2"], False), **{name: dict(row, level="raid6") for name, row in last.items()}, new=dict(new, level="raid6"), **old)


def uncertain(taken, away=None, since="2026-12-17 12:32 UTC"):
    """What the user has to agree to when newer data can be elsewhere: taken are the slices that md had put out."""
    way = (f"Newer data can be on {away}. Attach what is missing and run assemble again. If that is not possible" if away else
           "It cannot be told whether this is the newest data. If all drives are attached")
    were = "they were" if " and " in taken else "it was"
    return (f"{way}, run assemble with --without-missing: it takes {taken} as {were} at {since}. What was written after that can be lost then, and older files "
            "can be damaged")


LOSS = "What was written after 2026-12-17 12:32 UTC can be lost"


class StartAgainTests(unittest.TestCase):
    """dirty.start for an array that has failed, with everything it does, in order."""

    def setUp(self):
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, slots="AAA.", events=25), **self.of(3, slots="AAAA", events=18))
        self.calls, self.said, self.numbers = [], "", {}
        self.addCleanup(time.tzset)
        self.zone_of("UTC")  # mdadm shows local time
        self.zone = {"zone_idx": 3, "members": [{"drive_id": f"d{d}", "part_path": slice_of(d)} for d in range(4)]}
        self.saved = {"drives": [{"drive_id": f"d{d}", "serial": f"SN-{d}"} for d in range(4)]}
        self.serials = {d: f"SN-{d}" for d in range(4)}
        self.names = self.enterContext(mock.patch.object(alias, "name_holders", return_value=set()))
        note = lambda name, answer=None: lambda *said: self.calls.append([name, *said]) or answer
        for where, name, does in ((dirty, "run_cmd", self.command), (dirty, "stop_leftovers", note("stop")),
                                  (dirty, "_notes", lambda path: superblock_of(path, len(self.calls))), (dirty, "_superblocks", self.superblocks), (dirty, "_superblock", superblock_of),
                                  (dirty, "_created_array", lambda _names, _uuid: "/dev/md9"), (dirty, "bind_md_name", note("name")),
                                  (alias, "lookup", lambda *_: True), (rebind, "_partition_inventory", self.inventory)):
            self.enterContext(mock.patch.object(where, name, side_effect=does))

    @staticmethod
    def of(*drives, **fields):
        return left(*drives, width=4, state="clean", **fields)

    def zone_of(self, name):
        self.enterContext(mock.patch.dict(os.environ, TZ=name))
        time.tzset()

    def command(self, argv, **_):
        if argv[:2] == ["mdadm", "--examine"]:
            return CompletedProcess(argv, 0, self.texts[argv[-1]], "")
        self.calls.append(argv)
        return CompletedProcess(argv, 1 if self.said else 0, "", self.said)

    def superblocks(self, paths):
        """md knows each member by its slot, unless self.numbers has another number for the drive. Each superblock shows those that mdadm shows in service, and
        the same time. After an unfinished replace all but the replaced d3 know d4 in slot 3."""
        found = {}
        for path in paths:
            drive, slots = int(path[9]), re.search(r"Array State : (\S+)", self.texts[path])[1]
            at = int(time.mktime(time.strptime(re.search(r"Update Time : (.+)", self.texts[path])[1])))
            places, point = {3: 4} if "pending_replace" in self.saved and drive != 3 else {}, re.search(r"Reshape pos'n : (\d+)", self.texts[path])
            found[path] = numbered(self.numbers.get(drive, drive), {places.get(slot, slot) for slot, letter in enumerate(slots) if letter != "."}, at, point and 2 * int(point[1]))
        return found

    def inventory(self):
        return [row for d, serial in self.serials.items() for row in ({"path": f"/dev/loop{d}", "type": "disk", "serial": serial},
                                                                      {"path": slice_of(d), "type": "part", "pkname": f"/dev/loop{d}", "serial": None})]

    def start(self, without_missing=False, aside=()):
        """One start. When the user gives --without-missing, an attempt before that has named everything. The slices of the drives in aside are set aside."""
        if without_missing:
            self.saved["asked"] = self.start(aside=aside)[1].named
        self.calls.clear()
        policy = policy_of(without_missing, self.saved, lambda parts: self.calls.append(["save", *parts]))
        policy.aside = {slice_of(drive) for drive in aside}
        return dirty.start(self.zone, PATH, UUID, list(self.texts), policy), policy

    def forced(self, *drives, options=()):
        return ["mdadm", "--assemble", "--force", "--run", *options, f"--uuid={UUID}", PATH, *map(slice_of, drives)]

    def test_it_starts_from_the_slices_that_were_in_service_until_it_failed(self):
        runs, policy = self.start()
        self.assertTrue(runs)
        self.assertEqual(self.calls, [["stop", list(self.texts)], ["save", "scrub_due"], ["save", "forced"], self.forced(0, 1, 2), ["name", PATH, "/dev/md9"]])
        self.assertEqual([before for _, before in policy.forced], [{slice_of(d): superblock_of(slice_of(d), 2) for d in range(3)}], "as they were before the start by force")
        self.assertEqual((policy.revived, policy.halted, policy.started, policy.failed, policy.named, policy.told), ({("d3", ""): [3]}, {}, {}, {}, {}, set()))

    def test_with_all_members_md_computes_the_parity_again(self):
        self.texts.update(self.of(2, 3, slots="AAAA", events=25))
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2, 3, options=["--update=resync"]), {("", ""): [3]}))

    def test_not_while_one_of_them_was_being_rebuilt(self):
        self.texts = dict(self.of(1, 2, slots=".AAA", events=30), **self.of(3, slots=".AAA", events=30, extra="Recovery Offset : 1024 sectors\n"),
                          **self.of(0, slots="AAAA", events=25))
        runs, policy = self.start()
        self.assertEqual((runs, self.calls), (False, []))
        self.assertEqual((policy.halted, policy.named), ({uncertain("d0"): [3]}, {"3": [uncertain("d0")]}))
        runs, policy = self.start(without_missing=True)
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(1, 2, 3, 0)[:-4] + [slice_of(d) for d in range(4)], {("", LOSS): [3]}))

    def test_a_drive_that_is_away_is_asked_for(self):
        del self.texts[slice_of(3)]
        for last, reason in ((self.of(2, slots="AAAA", events=25), uncertain("d2", away="d3")),
                             ({}, "What is attached does not have all the data: attach d2 and d3 as well, and run assemble again")):
            del self.texts[slice_of(2)]
            self.texts.update(last)
            with self.subTest(reason=reason):
                runs, policy = self.start()
                self.assertEqual((runs, self.calls, policy.halted, policy.revived), (False, [], {reason: [3]}, {}))
                runs, policy = self.start(without_missing=True)
                self.assertEqual((runs, policy.revived, policy.told), (True, {("d3", LOSS): [3]}, {3}) if last else (False, {}, set()))
                self.assertEqual(policy.halted, {} if last else {reason: [3]}, "without enough slices no option helps")

    def test_the_user_agrees_only_to_what_the_attempt_before_had_named(self):
        """The attempt before had more drives, or the same with an older slice."""
        del self.texts[slice_of(3)]
        self.texts.update(self.of(2, slots="AAAA", events=25))
        for asked in ({}, {"3": [uncertain("d2")]}, {"3": [uncertain("d2", away="d3", since="2026-12-17 12:31 UTC")]}, {"2": [uncertain("d2", away="d3")]}):
            policy = policy_of(True, {**self.saved, "asked": asked}, None)
            self.assertFalse(dirty.start(self.zone, PATH, UUID, list(self.texts), policy))
            self.assertEqual((self.calls, policy.halted, policy.named), ([], {uncertain("d2", away="d3"): [3]}, {"3": [uncertain("d2", away="d3")]}))

    def test_a_drive_that_the_pool_was_used_without_is_not_taken_unasked(self):
        """The superblocks look certain. But the pool's file says that the pool went on without d2: another slice that would tell so is not attached."""
        for out, asks in (({"3": {"d2": 1}}, True), ({"3": {"d0": 1, "d3": 1}}, True), ({"3": {"d3": 1}}, False), ({"3": {}}, False), ({"2": {"d2": 1}}, False)):
            self.saved["out_of_service"] = out
            runs, policy = self.start()
            self.assertEqual((runs, policy.halted), (not asks, {uncertain("d2"): [3]} if asks else {}), out)
        self.saved["out_of_service"] = {"3": {"d2": 1}}
        self.assertEqual(self.start(without_missing=True)[1].told, {3}, "nothing more has to be asked before the mount")

    def test_a_slice_that_was_left_out_at_the_last_start_by_force_is_not_taken_unasked(self):
        self.saved["restarted"] = {OTHER.replace(":", ""): 99}
        self.assertTrue(self.start()[0], "that was another array")
        self.saved["restarted"][UUID.replace(":", "")] = 25
        runs, policy = self.start()
        self.assertEqual((runs, self.calls), (False, []))
        self.assertEqual(policy.halted, {uncertain("d2"): [3]})
        self.assertTrue(self.start(without_missing=True)[0])

    def test_a_drive_that_was_given_back_is_known_by_its_new_number(self):
        """d2 shows slot 0 in service, but with the slice that d0 had before."""
        self.numbers[0] = 4
        self.assertRegex(next(iter(self.start()[1].halted)), "^It cannot be told whether this is the newest data[.]")

    def test_a_slice_whose_superblock_is_gone_by_then_does_not_count(self):
        with mock.patch.object(dirty, "_superblocks", side_effect=lambda paths: self.superblocks([path for path in paths if path != slice_of(2)])):
            self.assertRegex(next(iter(self.start()[1].halted)), "^Newer data can be on d2[.]")
        with mock.patch.object(dirty, "_superblocks", return_value={}):
            runs, policy = self.start()
        self.assertEqual((runs, self.calls, policy.halted), (False, [], {}))

    def test_with_all_drives_attached_it_can_still_be_too_little(self):
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, 3, slots="AAAA", events=25, extra="Recovery Offset : 1024 sectors\n"))
        runs, policy = self.start(without_missing=True)
        self.assertEqual((runs, self.calls, policy.halted), (False, [], {"What is attached does not have all the data": [3]}))

    def test_drives_that_went_one_after_the_other_start_the_zone_again(self):
        """Each of them missed one more of md's notes. An old copy from the time when all were in service can look like one of them."""
        self.texts = dict(self.of(0, slots="A...", events=30), **self.of(1, slots="AAAA", events=29), **self.of(2, 3, slots="AAAA", events=28))
        runs, policy = self.start()
        self.assertEqual((runs, policy.halted, policy.told), (True, {}, set()))
        self.assertIn(self.forced(0, 1, 2, 3, options=["--update=resync"]), self.calls)
        with mock.patch.dict(self.serials, {2: "SN-9"}):
            self.assertRegex(next(iter(self.start()[1].halted)), "^This needs the slices of d2, but the serial number does not confirm the drive")

    def test_two_drives_that_went_in_one_moment_need_no_question(self):
        """md's last note with both of them reached only d1. The zone lacks none of them afterwards. When d0 can be something else, only d1 is offered."""
        self.texts = dict(self.of(0, slots="AAAA", events=28), **self.of(1, slots="AAAA", events=29), **self.of(2, 3, slots="..AA", events=31))
        copy = {**self.texts, slice_of(9): self.texts[slice_of(0)]}
        runs, policy = self.start()
        self.assertEqual((runs, policy.halted, policy.told), (True, {}, set()))
        self.assertIn(self.forced(0, 1, 2, 3, options=["--update=resync"]), self.calls)
        for text, where, changed in (("another disk", self.serials, {0: "SN-9"}), ("on record as out of service", self.saved, {"out_of_service": {"3": {"d0": 1}}}),
                                     ("two disks", self.numbers, {9: 0})):
            with self.subTest(text=text), mock.patch.dict(where, changed), mock.patch.object(self, "texts", copy if text == "two disks" else self.texts):
                self.assertRegex(next(iter(self.start()[1].halted)), "^It cannot be told whether this is the newest data[.].* it takes d1 as it was at ")
                self.assertTrue(self.start(without_missing=True)[0])
                self.assertIn(self.forced(1, 2, 3), self.calls)

    def test_a_disk_that_may_be_a_copy_of_the_drive_that_left_is_not_taken(self):
        """A copy that was made earlier, with one drive less in service, looks like the drive itself."""
        reason = ("This needs the slices of d2, but the serial number does not confirm the drive: the disk shows another one or none, or a second disk shows the "
                  "same. If it can be an older copy, attach the drive itself and run assemble again. If not, run assemble with --without-missing")
        for changed in ({2: "SN-9"}, {2: None}, {3: "SN-2"}):
            with self.subTest(changed=changed), mock.patch.dict(self.serials, changed):
                runs, policy = self.start()
                self.assertEqual((runs, self.calls, policy.halted), (False, [], {reason: [3]}))
                runs, policy = self.start(without_missing=True)
                self.assertEqual((runs, policy.told), (True, set()), "the pool can still be older than another drive has it")
        with mock.patch.dict(self.saved["drives"][2], serial=None):
            self.assertEqual(self.start()[1].halted, {reason: [3]}, "none was saved")
            with mock.patch.dict(self.serials, {2: None}):
                self.assertEqual(self.start()[1].halted, {reason: [3]}, "two times nothing is not the same")
        real = rebind._partition_inventory
        with mock.patch.object(rebind, "_partition_inventory", side_effect=lambda: [dict(row, serial=row["serial"] or "SN-2") for row in real()]):
            self.assertTrue(self.start()[0], "lsblk can show it for the partitions too")
        with mock.patch.dict(self.serials, {0: "SN-9", 3: None}):
            self.assertTrue(self.start()[0], "md itself goes on with those that are left, and d3 is not taken")

    def test_a_slice_that_is_no_member_by_the_pools_record_is_named_by_its_node(self):
        self.zone["members"][2]["part_path"] = "/dev/gone"
        self.assertRegex(next(iter(self.start()[1].halted)), f"^This needs the slices of {slice_of(2)}, but")

    def test_since_when_something_can_be_missing(self):
        """That is the time of md's last write to the slice that left first."""
        rows = [{"time": f"Fri Dec {day} 01:02:59 2026"} for day in (" 4", "11", " 1")]
        self.assertEqual(dirty._last_time(rows), "2026-12-01 01:02 UTC")
        self.assertEqual(dirty._last_time([{"time": "2026-12-04T01:02:59"}, *rows]), "2026-12-04T01:02:59", "as mdadm shows it, when it is in another form")
        self.zone_of("EST5EDT")
        self.assertEqual(dirty._last_time(rows), "2026-12-01 06:02 UTC", "mdadm shows local time")
        self.assertEqual(dirty._last_time([{"time": "Wed Jul  1 23:30:00 2026"}]), "2026-07-02 03:30 UTC")
        self.zone_of("UTC")
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, slots="AAAA", events=25))
        self.texts = {path: text.replace("Dec 17", "Dec 18") if path != slice_of(2) else text for path, text in self.texts.items()}
        self.assertEqual(self.start()[1].halted, {uncertain("d2", away="d3"): [3]})

    def test_the_loss_begins_when_the_first_of_them_left(self):
        """d2 dropped out, and d1 the day after. d3 had gone before."""
        self.texts = dict(self.of(0, slots="A...", events=30), **self.of(1, slots="AA..", events=27, time="Fri Dec 18 08:00:00 2026"), **self.of(2, slots="AAAA", events=25))
        self.assertEqual(self.start()[1].halted, {uncertain("d1 and d2", away="d3"): [3]})

    def test_a_start_that_was_cut_off_does_not_make_the_loss_look_smaller(self):
        """It had given d2 a new number and the time of that start. What was there before has been saved. d2 shows the 17th now. When it cannot have got that from
        the start, another disk had been in its place, with an old copy of d2. That one's notes tell nothing of d2."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, slots="AAAA", events=25))
        moment = lambda day: int(time.mktime((2026, 12, day, 9, 30, 0, 0, 0, 0)))
        for starts, since in (({10: 3, 15: 14}, "2026-12-03 09:30 UTC"), ({15: 3, 16: 14}, "2026-12-14 09:30 UTC"),
                              ({10: 3, 20: 14}, "2026-12-03 09:30 UTC"), ({18: 3, 20: 14}, "2026-12-17 12:32 UTC")):
            self.saved["forced"] = [{"at": moment(at), "notes": {bytes(16).hex(): zlib.compress(numbered(2, {0, 1, 2, 3}, moment(day))).hex()}} for at, day in starts.items()]
            with self.subTest(starts=starts):
                self.assertEqual(self.start()[1].halted, {uncertain("d2", away="d3", since=since): [3]})

    def unfinished(self, which="replace", record=(), **filled):
        """A replace of d3 by d4, or an add of d4, that was cut off. filled says of the slices of these two that are attached whether md has filled them, and the
        pool's file has these drives on record."""
        self.saved["drives"] = [{"drive_id": f"d{d}", "serial": f"SN-{d}", "partitions": [{"part_num": 4, "part_path": slice_of(d)}]} for d in range(5)]
        self.saved[f"pending_{which}"] = {"old_id": "d3" if which == "replace" else None, "new_id": "d4", "previous_ids": [], "done": [], "steps": [
            {"kind": "slot", "zone_idx": 3, "part_num": 4}]}
        self.saved["out_of_service"] = {"3": dict.fromkeys(record, 1)}
        self.serials[4] = "SN-4"
        self.enterContext(mock.patch.object(dirty, "filled", side_effect={slice_of(int(did[1])): there for did, there in filled.items()}.get))

    def test_after_an_unfinished_replace_the_new_disk_is_asked_for(self):
        """d4 was in service with d2 until the array failed. Nobody can attach d3 any more."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, slots="AAAA", events=25))
        self.unfinished()
        self.assertEqual(self.start()[1].halted, {uncertain("d2", away="d3 and d4"): [3]}, "md may not have got far with d4")
        self.unfinished(record=["d3"])
        self.assertEqual(self.start()[1].halted, {uncertain("d2", away="d4"): [3]})
        policy = self.start(without_missing=True)[1]
        self.assertEqual(policy.revived, {("d4", LOSS): [3]})
        self.assertEqual([policy.forced[0][0][key] for key in ("without", "away")], [["d3", "d4"]] * 2, "when d4 is back, the user is asked which state to use")
        self.unfinished(d4=False)
        self.assertEqual(self.start()[1].halted, {uncertain("d2", away="d3"): [3]}, "d4 is attached, and has nothing")

    def test_the_new_disk_is_a_drive_of_the_pool_like_the_others(self):
        """d4 left last, and is taken again. The old slice of d3 is attached too."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **left(4, width=4, state="clean", slots="AA.A", events=25, place="Active device 3"), **self.of(3, slots="AAAA", events=18))
        self.unfinished(d3=True, d4=True)
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 4), {("d2", ""): [3]}))
        start = policy.forced[0][0]
        self.assertEqual((start["without"], start["away"]), (["d2", "d3"], ["d2"]), "a drive that is not there counts later, when it is back")
        self.serials[4] = "SN-9"
        self.assertRegex(next(iter(self.start()[1].halted)), "^This needs the slices of d4, but the serial number does not confirm the drive")
        self.saved["out_of_service"]["3"] = {"d4": 1}
        self.assertEqual(self.start()[1].halted, {uncertain("d4", away="d2"): [3]}, "nor is it certain when the pool went on without d4")

    def test_the_slice_of_the_replaced_drive_is_not_taken(self):
        """The zone ran without d0 and d1, then only with these and d2. d4 has got everything that d3 had, and more. But only the slice of d3 shows d0 and d1 in
        service, as md's notes on them do. The user was to agree to data that was weeks older."""
        self.texts = dict(self.of(0, 1, slots="AAA.", events=30), **left(4, width=4, state="clean", slots="..AA", events=26, place="Active device 3"),
                          **self.of(3, slots="AAAA", events=18, time="Tue Dec  1 08:00:00 2026"))
        self.unfinished(d3=True, d4=True)
        self.assertEqual(self.start()[1].halted, {uncertain("d4", away="d2"): [3]})
        runs, policy = self.start(without_missing=True)
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 4), {("d2", LOSS): [3]}))

    def test_a_slice_from_before_the_array_was_widened_is_not_needed(self):
        """d3 had dropped out before md widened the array from three members to four, or while it did so. Its header shows that for ever, and that did not agree with the others. When d2
        dropped out too, the pool did not start any more, although d0, d1 and d2 have all the data, and nobody was told what to do."""
        for name, was in {"before": {"width": 3, "slots": "AAA"}, "in the meantime": {"width": 4, "slots": "AAAA", "extra": WIDENING}, "as a mirror": {"level": "raid1", "width": 4, "slots": "AAAA"}}.items():
            self.texts.update(left(3, place="Active device 2", state="clean", events=18, **was))
            runs, policy = self.start()
            self.assertEqual((runs, self.calls and self.calls[3], policy.revived), (True, self.forced(0, 1, 2), {("d3", ""): [3]}), name)
            later = {slice_of(3): self.texts[slice_of(3)].replace("Dec 17", "Dec 18")}
            for other, texts in {"md wrote to it later": later, "md wrote to it last": {slice_of(3): self.texts[slice_of(3)].replace("Events : 18", "Events : 30")}}.items():
                with self.subTest(case=name, other=other), mock.patch.dict(self.texts, texts):
                    self.assertEqual((self.start()[0], self.calls), (False, []))

    def test_an_array_that_failed_while_it_was_widened_starts_like_any_other(self):
        """d3 had dropped out first, and md had gone on with the widening. Then d2 did, and the array failed. The headers of the other three show the same point, so they
        have the same data. It goes on from there."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30, extra=FURTHER), **self.of(2, slots="AAA.", events=25, extra=FURTHER),
                          **self.of(3, slots="AAAA", events=18, extra=WIDENING))
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2), {("d3", ""): [3]}))
        self.texts.update(self.of(2, 3, slots="AAAA", events=25, extra=FURTHER))
        policy = policy_of(state=self.saved)
        self.assertTrue(dirty.start(self.zone, PATH, UUID, list(self.texts), policy, "/s/tank-grow-z3.bak"), "both dropped out at the same moment")
        self.assertEqual(self.calls[-2], self.forced(0, 1, 2, 3, options=("--update=resync", "--backup-file=/s/tank-grow-z3.bak")))

    def test_those_that_left_when_md_noted_how_far_it_had_got_can_show_an_earlier_point(self):
        """Seen on Debian 13 (2026-12-31): both old drives lost contact while an add widened a zone. The new one alone got the next point. All have what is needed from the
        earlier one on (test_undone_start has how the others get it), but the pool did not start any more. d3 had left before, and is not needed."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30, extra=FURTHER), **self.of(2, slots="AAA.", events=25, extra=WIDENING),
                          **self.of(3, slots="AAAA", events=18, extra=FURTHER.replace("12288", "4096")))
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2), {("d3", ""): [3]}))
        self.texts.update(self.of(2, 3, slots="AAAA", events=25, extra=WIDENING))
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2, 3, options=["--update=resync"]), {("", ""): [3]}))

    def test_when_md_can_have_gone_on_since_they_do_not_have_all_the_data(self):
        """Then it has written over data that the old order needs. The user cannot have it started all the same. d2 is away in the first case. In the second one the pool
        has noted that the zone ran without d2. The last two cannot come from a failure at such a moment."""
        both, lacks = self.of(0, 1, slots="AA..", events=30, extra=FURTHER), "What is attached does not have all the data"
        for case, others, record, told in (
                ("another one can have stayed", self.of(3, slots="AAAA", events=25, extra=WIDENING), {}, f"{lacks}: attach d2 as well, and run assemble again"),
                ("the pool has noted it", self.of(2, 3, slots="AAAA", events=25, extra=WIDENING), {"3": {"d2": 1}}, lacks),
                ("a later point", self.of(2, 3, slots="AAAA", events=25, extra=FURTHER.replace("12288", "16384")), {}, dirty.CONTRADICTORY),
                ("not the same point", dict(self.of(2, slots="AAAA", events=25, extra=WIDENING), **self.of(3, slots="AAAA", events=25, extra=FURTHER)), {}, dirty.CONTRADICTORY)):
            self.texts, self.saved["out_of_service"] = dict(both, **others), record
            for agreed in (False, True):
                runs, policy = self.start(without_missing=agreed)
                with self.subTest(case=case, agreed=agreed):
                    self.assertEqual((runs, self.calls, policy.halted), (False, [], {told: [3]}))
            self.texts = {path: text.replace("Reshape pos'n", "Something else").replace("Delta Devices", "Else") for path, text in self.texts.items()}
            self.assertEqual(self.start(without_missing=True)[0], True, "without a widening it is up to the user")

    def test_a_point_that_only_some_of_them_have_speaks_against_a_start(self):
        """mdadm says that the array was getting wider, but one of the superblocks does not have the feature. Such slices contradict each other."""
        for points in ((None, 7), (7, None)):
            rows = {part: {"point": point, "events": number} for part, point, number in zip("ab", points, (5, 6))}
            self.assertIs(dirty._go_together(rows, ["a", "b"], True), False)

    def test_after_other_slices_were_written_to_udev_can_have_put_them_into_an_array(self):
        with mock.patch.object(dirty, "_agree", side_effect=lambda before: self.calls.append(["agree", *before]) or True):
            self.assertTrue(self.start()[0])
        self.assertEqual(self.calls[1:7], [["save", "scrub_due"], ["save", "forced"], ["agree", *map(slice_of, range(3))], storage.SETTLE_UDEV, ["stop", list(self.texts)],
                                           self.forced(0, 1, 2)], "also d3, which is not used")

    def test_nobody_is_sent_to_look_for_it(self):
        """It is attached, and has nothing that the others need."""
        self.texts.update(left(3, place="Active device 2", state="clean", events=18, width=3, slots="AAA"))
        del self.texts[slice_of(2)]
        self.assertEqual(self.start()[1].halted, {"What is attached does not have all the data: attach d2 as well, and run assemble again": [3]})

    def test_a_new_slice_that_md_was_filling_is_taken_along(self):
        """d3 was dead. md had filled a part of d4 when d2 dropped out, and goes on with that when the array runs again."""
        self.texts = dict(self.of(0, 1, slots="AA.A", events=30), **left(4, width=4, state="clean", slots="AA.A", events=30, place="Active device 3",
                                                                       extra="Recovery Offset : 1024 sectors\n"), **self.of(2, slots="AAAA", events=25))
        self.unfinished(d4=False)
        runs, policy = self.start(without_missing=True)
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2, 4), {("d3", LOSS): [3]}))

    def test_an_array_that_lacks_a_member_for_an_unfinished_add_is_not_whole(self):
        """It has five places already. The zone lists the drives that it had before, and all of them were taken: mdadm got the option for a whole array, and refused."""
        five = {"level": "raid5", "width": 5, "state": "clean"}
        self.texts = dict(left(0, 1, 2, slots="AAA..", events=30, **five), **left(3, slots="AAAA.", events=25, **five))
        self.unfinished("add", d4=False)
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3], policy.revived), (True, self.forced(0, 1, 2, 3), {("", ""): [3]}))
        self.unfinished("add")
        self.assertEqual(self.start()[1].revived, {("d4", ""): [3]})

    def test_slices_that_are_set_aside_are_not_used(self):
        """The user has chosen the others. d3 is attached, so nobody is sent to look for it."""
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, slots="AAAA", events=25), **self.of(3, slots="..AA", events=31))
        runs, policy = self.start(aside=[3])
        self.assertEqual((runs, policy.halted), (False, {uncertain("d2"): [3]}))
        runs, policy = self.start(aside=[3], without_missing=True)
        self.assertEqual((runs, self.calls[0], self.calls[3], policy.revived), (True, ["stop", list(self.texts)], self.forced(0, 1, 2), {("d3", LOSS): [3]}))
        self.assertEqual((policy.forced[0][0]["without"], policy.forced[0][0]["away"]), (["d3"], []))

    def test_what_a_start_did_without_is_saved(self):
        """d3 is away, or it is attached and left out."""
        self.start()
        for away in ([], ["d3"]):
            start = self.start()[1].forced[0][0]
            self.assertEqual((start["zone"], start["without"], start["away"]), (3, ["d3"], away))
            self.texts.pop(slice_of(3), None)

    def test_contradictory_headers_are_told_and_nothing_is_done(self):
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, 3, slots="AAAA", events=30))
        self.texts[slice_of(3)] = self.texts[slice_of(3)].replace("Dec 17", "Dec 16")
        for option in (False, True):
            runs, policy = self.start(without_missing=option)
            self.assertEqual((runs, self.calls, list(policy.halted.values())), (False, [], [[3]]))
            self.assertRegex(next(iter(policy.halted)), "^md's notes on its members contradict each other, as after mdadm --assemble --force[.] The handbook says ")

    def test_whether_they_contradict_each_other_can_be_asked_before(self):
        headers = lambda: {part: dirty.header(part) for part in self.texts}
        self.assertFalse(dirty.contradict(headers()))
        self.texts = dict(self.of(0, 1, slots="AA..", events=30), **self.of(2, 3, slots="..AA", events=30))
        self.assertTrue(dirty.contradict(headers()))
        with mock.patch.object(dirty, "_superblocks", return_value={}):
            self.assertFalse(dirty.contradict(headers()), "the disks are gone by now")

    def test_a_slice_whose_superblock_cannot_be_read_is_not_used(self):
        with mock.patch.object(dirty, "_notes", side_effect=TranscendSysError("cannot be read")):
            runs, policy = self.start()
        self.assertEqual((runs, [call[0] for call in self.calls], policy.halted, policy.forced), (False, ["stop", "save"], {"cannot be read": [3]}, []))

    def changed(self, path):
        """What is said when another partition has this name by now."""
        return {f"{path} is another partition now than when the command began: {storage.OTHER_NAMES}": [3]}

    def test_a_slice_is_only_taken_when_it_still_is_the_one_that_was_judged(self):
        """Two drives drop out for a moment and come back under each other's name: d3, which lacks data, is where d2 was. Or a disk that is none of the pool's is there.
        In a simulation a zone was started from d3 then, without a question."""
        judged = dict(self.texts)
        for case, now in {"the outdated drive": judged[slice_of(3)], "a slice of another array": self.of(2, slots="AAA.", events=25, uuid=OTHER)[slice_of(2)], "no superblock": ""}.items():
            for path in map(slice_of, range(3)):
                with self.subTest(case=case, path=path), mock.patch.object(self, "texts", dict(judged)), \
                        mock.patch.object(dirty, "stop_leftovers", side_effect=lambda _parts: self.texts.update({path: now})):
                    runs, policy = self.start()
                    self.assertEqual((runs, self.calls, policy.halted, policy.forced), (False, [["save", "scrub_due"]], self.changed(path), []))

    def test_what_is_saved_of_it_was_read_before_it_was_judged_again(self):
        """Otherwise these notes can be those of the other slice."""
        def read(path):
            if path == slice_of(2):
                self.texts[path] = self.texts[slice_of(3)]
            return superblock_of(path)
        with mock.patch.object(dirty, "_notes", side_effect=read):
            self.assertEqual(self.start()[1].halted, self.changed(slice_of(2)))

    def test_right_before_mdadm_takes_them_they_are_looked_at_once_more(self):
        """udev and the arrays that it had made can have taken some time. What was written to the slices is put back like after every start that fails."""
        late = lambda: [call[0] for call in self.calls].count("stop") == 2
        for path in map(slice_of, range(3)):
            with self.subTest(path=path), mock.patch.object(dirty, "_agree", return_value=True), \
                    mock.patch.object(dirty, "_superblock", side_effect=lambda at: superblock_of(slice_of(3) if late() and at == path else at)):
                runs, policy = self.start()
                self.assertEqual((runs, [call[0] for call in self.calls], policy.halted), (False, ["stop", "save", "save", "udevadm", "stop"], self.changed(path)))
                self.assertEqual(len(policy.forced), 1)

    def test_what_mdadm_says_is_the_reason(self):
        self.said = "mdadm: failed to RUN_ARRAY: Input/output error\n"
        runs, policy = self.start()
        self.assertEqual((runs, [call[0] for call in self.calls], policy.halted), (False, ["stop", "save", "save", "mdadm"], {self.said.strip(): [3]}))
        self.assertEqual((policy.revived, policy.failed), ({}, {}))
        self.assertEqual(list(policy.forced[0][1]), [slice_of(d) for d in range(3)], "mdadm can have changed some of them before it gave up")

    def test_beside_an_old_array_that_has_the_name_it_runs_under_another(self):
        self.names.return_value = {__file__}
        runs, policy = self.start()
        self.assertEqual((runs, self.calls[3][5], self.calls[4:], policy.renamed, policy.revived), (False, PATH + "_0", [], {3}, {("d3", ""): [3]}))

    def test_an_array_that_was_being_written_to_when_the_power_failed(self):
        self.texts = left(0, 1, 2, width=4, slots="AAA.")
        runs, policy = self.start()
        self.assertEqual((runs, [call[0] for call in self.calls], policy.started, policy.revived), (True, ["stop", "save", "save", "mdadm", "name"], {("d3", ""): [3]}, {}))

    def test_slices_of_another_array_do_not_count(self):
        self.texts.update(self.of(2, slots="AAA.", events=25, uuid=OTHER))
        self.assertRegex(next(iter(self.start()[1].halted)), "^Newer data can be on d2[.]")
        self.texts = {path: "" for path in self.texts}
        runs, policy = self.start()
        self.assertEqual((runs, self.calls, policy.halted), (False, [], {}))


class PolicyTextTests(unittest.TestCase):
    def test_what_assemble_says_of_the_zones_that_it_started_again(self):
        policy = policy_of()
        policy.revived, policy.started = {("", ""): [4], ("d2", LOSS): [1, 0]}, {("d2", ""): [3]}
        damaged = "Blocks that were being written then may be damaged: run scrub, which finds them, also in older files"
        self.assertEqual(policy.warnings(), [
            f"zone 3 was being written to when the power failed, and started without d2. {damaged}",
            f"zone 4 could not start, because too many of its drives had dropped out or are missing. It was started again. {damaged}",
            f"zones 0 and 1 could not start, because too many of their drives had dropped out or are missing. They were started again without d2. {LOSS}. {damaged}"])
        policy.after = "This was undone, because the pool did not start"
        self.assertEqual([said for said in policy.warnings() if LOSS in said], [], "nothing is lost then")

    def test_a_start_that_fails_gives_the_reason_for_each_zone_once(self):
        policy = policy_of()
        policy.halted, policy.idle, policy.revived = {"Some reason": [1, 0]}, {0, 1, 5}, {("d2", ""): [3]}
        self.assertRegex(str(policy.refusal(TranscendSysError("could not mount"), ["a note"])),
                         "^zones 0 and 1 could not start, because too many of their drives had dropped out or are missing[.] Some reason; zone 5 has no usable array; zone 3 could not start, .*; "
                         "a note; could not mount$")


class AssembleTests(unittest.TestCase):
    """assemble_owned_zone. The array runs under the zone's name, and has failed."""

    def setUp(self):
        self.zone = {"zone_idx": 3, "md_path": PATH, "members": []}
        self.live, self.log, self.uuid = [True, False, True], [], UUID
        self.failed = self.enterContext(mock.patch.object(assemble, "has_failed", return_value=True))
        self.stop = self.enterContext(mock.patch.object(assemble, "stop_md_zone", side_effect=lambda device: self.log.append(["stop", device])))
        self.enterContext(mock.patch.object(storage, "MD_SYSFS", Path("/dev/null")))
        self.enterContext(mock.patch.object(assemble, "run_cmd", side_effect=self.command))
        self.enterContext(mock.patch.object(assemble, "_md_identity", side_effect=lambda probe, *_: UUID if probe == "--examine" else self.uuid))
        self.enterContext(mock.patch.object(assemble, "read_md_state", side_effect=lambda _: {"present": self.live.pop(0), "real_dev": "/dev/md9"}))
        self.start = self.enterContext(mock.patch.object(dirty, "start", side_effect=lambda *args: self.log.append(["start", list(args[3])]) or True))

    def command(self, argv, **_):
        if argv[0] == "mdadm":
            self.log.append(argv[argv.index(PATH) + 1:])
        return CompletedProcess(argv, 0, "", "")

    def owned(self, start, slices=(0, 1, 2)):
        paths = [slice_of(d) for d in slices]
        return assemble.assemble_owned_zone("trtestcut", self.zone, paths, lambda *_, **__: set(paths[:1]), False, start=start)

    def test_it_is_stopped_and_started_again_from_all_slices(self):
        self.assertEqual(self.owned(policy_of()), "/dev/md9")
        self.assertEqual(self.log, [["stop", "/dev/md9"], [slice_of(d) for d in (0, 1, 2)], ["start", [slice_of(d) for d in (0, 1, 2)]]])

    def test_only_assemble_stops_it(self):
        self.live = [True]
        self.assertEqual((self.owned(None), self.log), ("/dev/md9", []))

    def test_an_array_that_has_not_failed_runs_on(self):
        self.live, self.failed.return_value = [True], False
        self.assertEqual((self.owned(policy_of()), self.log), ("/dev/md9", []))

    def test_another_array_that_has_the_name_is_not_stopped(self):
        self.uuid, self.live = OTHER, [True, True]
        with self.assertRaisesRegex(TranscendSysError, "^/dev/md9 has the name trtestcut_z3, but is another array"):
            self.owned(policy_of())
        self.assertEqual(self.log, [])

    def test_also_when_it_runs_under_another_name(self):
        with mock.patch.object(assemble, "_under_another_name", return_value="/dev/md8"), mock.patch.object(assemble, "_give_name") as give:
            self.live = [False, True, False, False, True]
            self.assertEqual(self.owned(policy_of()), "/dev/md9")
        self.assertEqual([entry[0] for entry in self.log], ["stop", slice_of(0), "start"])
        give.assert_not_called()  # the new one has the zone's name

    def test_while_it_is_in_use_the_way_out_is_a_restart(self):
        self.stop.side_effect = TranscendSysError("Cannot get exclusive access")
        with self.assertRaisesRegex(TranscendSysError, "^zone 3 has failed, and /dev/md9 is still in use[.] Restart the machine with all drives attached, or unmount "
                                    r"the pool, and run assemble again \(Cannot get exclusive access\)$"):
            self.owned(policy_of())

    def test_mdadm_is_asked_first_and_the_start_by_force_gets_the_old_slices_too(self):
        policy, all_three = policy_of(), [slice_of(d) for d in (0, 1, 2)]
        policy.old, self.live = {slice_of(0), "/dev/another"}, [False, False, True]
        self.owned(policy)
        self.assertEqual(self.log, [all_three[1:], ["start", all_three]])


class HasFailedTests(unittest.TestCase):
    """storage.has_failed with a directory in place of /sys/block."""

    def setUp(self):
        self.md = Path(self.enterContext(TemporaryDirectory())) / "md9" / "md"
        self.enterContext(mock.patch.object(storage, "MD_SYSFS", self.md.parent.parent))
        self.md.mkdir(parents=True)

    def array(self, level, width, *members, state="clean"):
        """Each member is what md says of it. One that ends with "gone" has lost its disk."""
        for name, text in (("level", level), ("raid_disks", width), ("array_state", state)):
            (self.md / name).write_text(f"{text}\n")
        for number, word in enumerate(members):
            member = self.md / f"dev-loop{number}p1"
            (member / "block").mkdir(parents=True, exist_ok=True)
            (member / "state").write_text(word.removesuffix(" gone") + "\n")
            (member / "block" / "dev").unlink(missing_ok=True)
            if not word.endswith(" gone"):
                (member / "block" / "dev").write_text("7:1\n")
        return storage.has_failed("/dev/md9")

    def test_an_array_fails_with_the_first_member_too_many(self):
        there, gone = "in_sync", "in_sync gone"
        for level, width, enough, too_few in (("raid5", 4, (there, there, there, gone), (there, there, gone, gone)),
                                              ("raid6", "4 (5)", (there, there, "faulty", gone), (there, "faulty", gone, "spare")),
                                              ("raid1", 2, (there, gone), (gone, gone))):
            with self.subTest(level=level):
                self.assertFalse(self.array(level, width, *enough))
                self.assertTrue(self.array(level, width, *too_few))
        link = self.md.parent.parent / "tank_z9"
        link.symlink_to("/dev/md9")
        self.assertTrue(storage.has_failed(str(link)), "the name of a zone is a link to its array")

    def test_a_member_that_an_array_cannot_do_without(self):
        there = "in_sync"
        for level, width, members, expected in (("raid5", 4, (there, there, there), True), ("raid5", 4, (there, there, there, there), False),
                                                ("raid6", 5, (there, there, there, "faulty", there), False), ("raid6", 5, (there, there, there, "faulty", there + " gone"), True),
                                                ("raid1", 2, (there,), True), ("raid1", 2, (there, there), False), ("raid5", 4, ("spare", there, there), False)):
            self.array(level, width, *members)
            with self.subTest(level=level, members=members):
                self.assertIs(storage.needs_member("/dev/md9", "/dev/loop0p1"), expected)
            for member in self.md.glob("dev-*"):
                (member / "state").write_text("faulty\n")
        self.assertIs(storage.needs_member("/dev/md8", "/dev/loop0p1"), False)

    def test_what_an_array_can_lose(self):
        there, losses = "in_sync", [set(), {"loop0p1"}, {"loop1p1"}, {"loop0p1", "loop1p1"}, {"loop9p1"}]
        for level, width, members, expected in (("raid5", 3, (there, there, there), [True, True, True, False, True]), ("raid5", 3, ("spare", there, there), [True, True, False, False, True]),
                                                ("raid6", 4, (there, there, there, there), [True] * 5), ("raid6", 4, (there, there, there, there + " gone"), [True, True, True, False, True]),
                                                ("raid1", 2, (there, there), [True, True, True, False, True]), ("raid5", 4, (there, there), [False] * 5)):
            self.array(level, width, *members)
            with self.subTest(level=level, members=members):
                self.assertEqual(storage.lives_without("/dev/md9", losses), expected)
            for member in self.md.glob("dev-*"):
                (member / "state").write_text("faulty\n")
        self.array("raid1", 2, there, there, state="inactive")
        self.assertEqual([storage.lives_without(device, losses) for device in ("/dev/md8", "/dev/md9")], [[False] * 5] * 2, "it does not run")

    def test_an_array_that_does_not_run_has_not_failed(self):
        self.assertFalse(self.array("raid5", 4, "in_sync", state="inactive"))
        self.assertFalse(storage.has_failed("/dev/md8"))
        self.assertTrue(self.array("raid5", 4, "in_sync"))
        for name in ("level", "raid_disks"):
            with self.subTest(gone=name):
                self.array("raid5", 4, "in_sync")
                (self.md / name).unlink()
                self.assertFalse(storage.has_failed("/dev/md9"))
        self.assertFalse(self.array("raid5", "", "in_sync"), "the kernel fills it in a moment later")


class IfLostTests(RunningCase):
    """What status says about the loss of each drive that is attached. Three zones, each over all drives, with a directory in place of /sys/block."""

    def setUp(self):
        super().setUp()
        self.sysfs, self.used = Path(self.enterContext(TemporaryDirectory())), 0
        self.enterContext(mock.patch.object(storage, "MD_SYSFS", self.sysfs))
        self.btrfs_usage.side_effect = lambda _: {"device_size_bytes": 4096, "used_bytes": self.used, "free_est_bytes": 4096}
        for where, name, answer in ((ops.rebuild_alias, "strange_array", None), (ops, "_active_md_members", set()), (rebind, "_partition_inventory", []), (ops, "nameless", [])):
            self.enterContext(mock.patch.object(where, name, return_value=answer))

    def pool(self, redundancy, level, width, out=(), gone=()):
        """`out`: what md says of a slice when it is not in service, as (zone, drive, word). The drives in `gone` are unplugged, and md has not noticed."""
        state, out = self.state, {(zone, drive): word for zone, drive, word in out}
        self.gone, self.arrays = {f"/dev/loop{drive}" for drive in gone}, {}
        slices = [[{"part_num": n + 1, "part_path": f"/dev/loop{i}p{n + 1}", "start_byte": n << 30, "span_bytes": 1 << 30, "zone_idx": n} for n in range(3)] for i in range(width)]
        state["drives"] = [{"drive_id": f"d{i}", "path": f"/dev/loop{i}", "size_bytes": 4 << 30, "partitions": slices[i]} for i in range(width)]
        for n, zone in enumerate(state["zones"]):
            zone.update(raid_level=level, raid_devices=width, members=[{"drive_id": f"d{i}", "part_num": n + 1, "part_path": f"/dev/loop{i}p{n + 1}"} for i in range(width)],
                        usable_bytes=ops.compute_zone_usable(1 << 30, level, width))
            missing = sum(where == n for where, _ in out)
            self.arrays[n] = {"present": True, "degraded": missing, "sync_action": "idle"}
            md = self.sysfs / f"z{n}" / "md"
            for i in range(width):
                (md / f"dev-loop{i}p{n + 1}" / "block").mkdir(parents=True, exist_ok=True)
                (md / f"dev-loop{i}p{n + 1}" / "state").write_text(out.get((n, i), "in_sync") + "\n")
                (md / f"dev-loop{i}p{n + 1}" / "block" / "dev").unlink(missing_ok=True)
                if i not in gone:
                    (md / f"dev-loop{i}p{n + 1}" / "block" / "dev").write_text("7:1\n")
            for name, text in (("level", level), ("raid_disks", width), ("array_state", "clean")):
                (md / name).write_text(f"{text}\n")
        state["redundancy"] = redundancy

    def check(self, survives, again, *, begin=None, **changed):
        """`survives` and `again` name the attached drives without which the pool keeps its data, and those whose loss the others have the room for."""
        self.begin(begin, **changed)
        rows = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)["survivability"]
        self.assertEqual([row["if_lost"] for row in rows], [[d["drive_id"]] for d in self.state["drives"] if d["path"] not in self.gone])
        for field, expected in (("survives_degraded", survives), ("can_auto_reprotect", again), ("post_reprotect_usable_bytes", again)):
            self.assertEqual("".join(row["if_lost"][0][1] for row in rows if row[field]), expected, field)
        return rows

    def test_a_whole_pool(self):
        for redundancy, level, width, survives, again in (("sdr", "raid1", 2, "01", ""), ("sdr", "raid5", 4, "0123", "0123"), ("ddr", "raid1", 3, "012", ""), ("ddr", "raid6", 5, "01234", "01234")):
            with self.subTest(redundancy=redundancy, width=width):
                self.pool(redundancy, level, width)
                self.check(survives, again)

    def test_a_pool_that_lacks_a_drive(self):
        for redundancy, level, width, gone, survives, again in (("sdr", "raid1", 2, (1,), "", ""), ("sdr", "raid5", 4, (3,), "", ""), ("ddr", "raid1", 3, (2,), "01", ""), ("ddr", "raid1", 3, (0, 2), "", ""),
                                                                ("ddr", "raid6", 5, (4,), "0123", "0123"), ("ddr", "raid6", 5, (0, 4), "", "")):
            with self.subTest(redundancy=redundancy, width=width, gone=gone):
                self.pool(redundancy, level, width, gone=gone)
                self.check(survives, again)

    def test_a_pool_without_any_drive(self):
        self.pool("sdr", "raid5", 4, gone=(0, 1, 2, 3))
        self.assertEqual(self.check("", ""), [])

    def test_a_drive_that_is_out_of_service_in_one_zone(self):
        """The pool can do without that drive only."""
        for word in ("faulty", "spare", "in_sync,faulty"):
            with self.subTest(word=word):
                self.pool("sdr", "raid5", 4, out=[(1, 3, word)])
                self.check("3", "3")
        self.pool("sdr", "raid5", 4, out=[(0, 2, "faulty"), (1, 3, "faulty")])
        self.check("", "")
        self.pool("ddr", "raid6", 5, out=[(0, 2, "faulty"), (1, 3, "faulty"), (1, 4, "spare")])
        self.check("34", "34")

    def test_a_zone_that_has_failed_or_is_missing_keeps_nothing(self):
        self.pool("sdr", "raid5", 4, out=[(1, 2, "faulty"), (1, 3, "faulty")])
        self.check("", "")
        self.pool("sdr", "raid5", 4)
        self.arrays[2] = GONE
        self.check("", "")
        self.pool("sdr", "raid5", 4)
        with mock.patch.object(ops, "_zone_md_state", side_effect=lambda zone, state: dict(self.arrays[zone["zone_idx"]], real_dev=zone["md_path"],
                                                                                         **({"identity_error": "another array"} if zone["zone_idx"] == 2 else {}))):
            self.check("", "")

    def test_a_zone_that_a_command_has_emptied_does_not_count(self):
        self.enterContext(mock.patch.object(ops, "_registered", side_effect=lambda _mountpoint, md_path: md_path[-1] != "1"))
        for work in ("removal", "add"):
            with self.subTest(work=work):
                self.pool("sdr", "raid5", 4)
                self.arrays[1] = GONE
                self.check("0123", "0123", begin=work)
        self.pool("sdr", "raid5", 4)
        self.arrays[1] = GONE
        self.is_mounted.return_value = False  # Btrfs cannot be asked, but the record of the repair says that the zone is empty
        with mock.patch.object(ops.rezone, "holds_no_data", return_value=True):
            self.check("0123", "0123", begin="conversion")
        self.arrays[2] = GONE
        with mock.patch.object(ops.rezone, "holds_no_data", return_value=True):
            self.check("", "", begin="conversion")

    def test_the_others_need_the_room_for_all_data(self):
        self.pool("sdr", "raid5", 4)
        room = self.check("0123", "0123")[0]["post_reprotect_usable_bytes"]
        self.used = room + 1
        self.begin(None)
        rows = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)["survivability"]
        self.assertEqual([(row["survives_degraded"], row["can_auto_reprotect"], row["post_reprotect_usable_bytes"]) for row in rows], [(True, False, room)] * 4)

    def test_only_the_zones_that_the_pool_has_give_room(self):
        """The drives have a quarter free at their ends. New drives of these sizes would get zones there, but this pool has none."""
        self.pool("sdr", "raid5", 4)
        zone = ops.compute_zone_usable(1 << 30, "raid5", 3)
        most = int(2 * zone * ops.DEFAULT_REBUILD_MARGIN)
        for used, again in ((most, "0123"), (most + 1, "")):
            with self.subTest(again=again):
                self.used = used
                self.begin(None)
                rows = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)["survivability"]
                self.assertEqual("".join(row["if_lost"][0][1] for row in rows if row["can_auto_reprotect"]), again)
                self.assertEqual({row["post_reprotect_usable_bytes"] for row in rows}, {3 * zone})

    def test_a_zone_that_lacks_a_slice_now_is_built_again_too(self):
        """Zone 1 is on the other three drives, has twice the size, and lacks a slice. When d0 is lost, the health check empties that zone as well."""
        self.pool("sdr", "raid5", 4, out=[(1, 3, "faulty")])
        zone = self.state["zones"][1]
        zone.update(raid_devices=3, span_bytes=2 << 30, members=zone["members"][1:], usable_bytes=ops.compute_zone_usable(2 << 30, "raid5", 3))
        (self.sysfs / "z1" / "md" / "raid_disks").write_text("3\n")
        for name in ("block/dev", "state"):
            (self.sysfs / "z1" / "md" / "dev-loop0p2" / name).unlink()
        for drive in self.state["drives"]:
            drive["size_bytes"] = 8 << 30
        small, large = (ops.compute_zone_usable(size << 30, "raid5", 3) for size in (1, 2))
        most = int((small + self.state["zones"][0]["usable_bytes"]) * ops.DEFAULT_REBUILD_MARGIN)  # zone 2 has been built again on three drives then, and zone 0 has not
        for used, again in ((most, [True]), (most + 1, [False])):
            with self.subTest(again=again):
                self.used = used
                self.begin(None)
                rows = [row for row in ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)["survivability"] if row["if_lost"] == ["d0"]]
                self.assertEqual([(row["survives_degraded"], row["post_reprotect_usable_bytes"]) for row in rows], [(True, 2 * small + large)])
                self.assertEqual([row["can_auto_reprotect"] for row in rows], again)


class PoolTests(RunningCase):
    """What status, monitor and the commands make of it. Every zone is a raid5 of four."""

    def setUp(self):
        super().setUp()
        self.failed, self.fails_meanwhile, self.repairs = {1}, set(), []
        self.enterContext(mock.patch.object(ops, "has_failed", side_effect=lambda device: int(device[-1]) in self.failed))
        for where, name, answer in ((ops.rebuild_alias, "strange_array", None), (ops, "_active_md_members", set()), (rebind, "_partition_inventory", [])):
            self.enterContext(mock.patch.object(where, name, return_value=answer))

    def reprotect(self, **asked):
        self.repairs.append(asked["pool"])
        if self.fails_meanwhile:
            self.failed, self.arrays = self.fails_meanwhile, {}
        return super().reprotect(**asked)

    def test_status_says_critical_and_what_to_do(self):
        self.begin(None)
        code, output = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn(f"TranscendRAID {POOL} (/mnt/test) \u2014 CRITICAL", output)
        self.assertIn("sync=idle\n    too many of its members have dropped out, and md takes no more data for it. Restart the machine with all drives attached, "
                      "and run assemble if the pool is not started by then. Do not wipe any of these drives before that\n  zone z02", output)
        view = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)
        self.assertEqual((view["failed_zones"], view["degraded_zones"], view["missing_zones"]), (1, 0, 0))
        self.assertEqual([zone.get("failure") for zone in view["zones"]], [None, ops.FAILURE, None])
        self.failed = set()
        view = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)
        self.assertEqual((view["state"], view["failed_zones"]), ("PROTECTED", 0))

    def test_an_array_that_is_gone_has_not_failed(self):
        self.begin(None)
        self.arrays = {1: GONE}
        view = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)
        self.assertEqual((view["state"], view["failed_zones"], view["missing_zones"]), ("CRITICAL", 0, 1))

    def test_the_health_check_only_raises_an_alarm(self):
        """md can call the array whole until it has to write to a disk that is gone."""
        self.begin(None)
        for array in ({}, {1: BUILT}, {2: BUILT}):
            with self.subTest(array=array):
                self.arrays = array
                view = self.monitor()
                self.assertEqual((view["action"], view["state"], self.repairs), ("alert_only", "CRITICAL", []))
        self.failed = set()
        self.monitor()
        self.assertEqual(self.repairs, [POOL], "a zone that only lacks a member is repaired")
        self.fails_meanwhile = {1}
        self.assertEqual((self.monitor()["action"], self.repairs), ("alert_only", [POOL, POOL]), "and another one fails while that goes on")

    def test_a_zone_that_a_command_has_emptied_holds_nothing(self):
        """Its new array can fail while md builds it. That is no failure as long as Btrfs does not use the array: when the command has ended, the health check has it built again."""
        self.enterContext(mock.patch.object(ops, "nameless", return_value=[]))
        for failed, used, action, state, count in (({1}, False, "removal_in_progress", "PROTECTED", 0), ({1}, True, "removal_in_progress", "PROTECTED", 1),
                                                   ({2}, False, "alert_only", "CRITICAL", 1), ({1, 2}, False, "alert_only", "CRITICAL", 1)):
            with self.subTest(failed=failed, used=used), mock.patch.object(ops, "_registered", return_value=used):
                self.failed, self.arrays, self.repairs = failed, {idx: BUILT for idx in failed & {1}}, []  # md can still call the array of zone 2 whole
                view = self.running("removal")
                self.assertEqual((view["action"], view["state"], view["failed_zones"], self.repairs), (action, state, count, []))
                self.monitor()
                self.assertEqual(self.repairs, [POOL] if (failed, used) == ({1}, False) else [])

    def test_commands_that_change_the_pool_refuse(self):
        self.begin(None)
        with self.assertRaisesRegex(TranscendSysError, "^zone 1 has failed: too many of its members have dropped out, .*Do not wipe any of these drives before that$"):
            ops._load_operational_state(self.directory, POOL, True)
        ops._load_operational_state(self.directory, POOL, True, read_only=True)
        with mock.patch.object(ops.rebuild_alias, "strange_array", return_value="another array has its name"), \
                self.assertRaisesRegex(TranscendSysError, "^zone 0: another array has its name$"):
            ops._load_operational_state(self.directory, POOL, True)
        self.failed = set()
        ops._load_operational_state(self.directory, POOL, True)

    def test_assemble_gives_the_notes_also_when_only_failed_zones_were_started(self):
        state = {"pool": POOL, "zones": [], "drives": [], "mountpoint": "/m", "btrfs_uuid": "fs"}

        def boot(_state, _parts, _old, _dir, _loop, start, _warnings):
            start.revived["d3", ""] = [1]
            return [], {}
        with mock.patch.object(ops, "pool_lock", return_value=nullcontext()), mock.patch.object(ops, "run_cmd"), mock.patch.object(ops, "load_state", return_value=state), \
                mock.patch.object(ops, "save_state"), mock.patch.object(rebind, "_partition_inventory", return_value=[]), \
                mock.patch.object(ops.old_arrays, "free_names", return_value=[]), mock.patch.object(ops, "_boot_devices", side_effect=boot), \
                mock.patch.object(ops, "_scan_and_mount_pool", return_value="fs"), mock.patch.object(ops, "cmd_status", return_value={}), \
                mock.patch.object(ops, "_note_use"):
            result = ops.cmd_assemble(pool=POOL, mountpoint="/m", state_dir=self.directory, loop_only=True)
        self.assertRegex(result["power_cut_warnings"][0], "^zone 1 could not start, because too many of its drives had dropped out or are missing[.] It was started again without d3[.]")

    def test_the_scrub_that_is_due_is_explained(self):
        for due, named in (([0, 3], "zones 0, 3"), ([7], "zone 7")):
            output = StringIO()
            with redirect_stdout(output):
                cli._print_status({"pool": "p", "mountpoint": "/m", "state": "DEGRADED", "redundancy": "sdr", "drives": [], "zones": [], "raw_bytes": 0,
                                   "protected_usable_bytes": 0, "used_bytes": 0, "free_est_bytes": 0, "unprotected_tail_bytes": 0, "scrub_due": due})
            self.assertIn(f"  run scrub: files in {named} can be damaged, because the pool was started after a power failure or after too many drives had dropped "
                          "out, or without a drive that can have newer data\n", output.getvalue())


if __name__ == "__main__":
    unittest.main()
