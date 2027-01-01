"""A slice with old content that md would take for current (transcend_last_write).

On Debian 13 (2026-12-25) a drive was copied while the pool was stopped. The pool was used with the copy, stopped, and started with the drive again. md
had written number 20 to the other slices and number 19 to those of the drive. It started the zones as complete, and every file that was written
meanwhile could not be read. A copy that was made while the pool was in use had number 20 itself, and the others had number 19 with a later time."""
import os
from pathlib import Path
import shutil
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_assemble as assemble
import transcend_dirty_start as dirty
import transcend_last_write as last_write
import transcend_ops as ops
import transcend_sys as storage
from test_given_up import slice_of
from transcend_sys import DoubtfulDisksError, TranscendSysError

A, B, C, D = (f"/dev/loop{n}p3" for n in range(4))
THEN, SHORTLY, NOW = 1798190891, 1798190966, 1798191266
TIMES = {THEN: "2026-12-25 09:28:11 UTC", SHORTLY: "2026-12-25 09:29:26 UTC", NOW: "2026-12-25 09:34:26 UTC"}
REFUSAL = ("zone {zone} is not started: md wrote last at {then} to {old}, but at {now} to {new}, and takes all of them for current. But it looks as if at least "
           "one of these disks holds an older state, without what the pool wrote since, as an old copy of a drive does, or a drive whose copy was used in its "
           "place. Detach every disk with an older state, most likely {named}, and run assemble again")
APART = ("zone {zone} is not started: its disks were in use without each other. md wrote last at {then} to {old}, but at {now} to {new}, and would go on with "
         "the older state. Detach every disk whose state you do not want to keep, and run assemble again")


CUT_OFF = (". If none of these disks is a copy or was put back to an earlier state, the power failed just when md was writing to them, and nothing is missing. "
           "Then run assemble with --without-missing")
CLOCK = (". If the computer's clock was wrong at the latest of these times, that disk was not in use without the others. Then run assemble with "
         "--without-missing, which goes by the order of md's writes")


def refusal(zone, old, new, named, then=THEN):
    """What is said of a zone whose slices show two times. Those that are named are probably old; none when the disks were in use without each other."""
    which = f"{'the one' if len(named) == 1 else 'those'} with {' and '.join(named)}"
    return (REFUSAL if named else APART).format(zone=zone, then=TIMES[then], now=TIMES[NOW], old=" and ".join(old), new=" and ".join(new), named=which)


def shared(zones, old, new, named, then=THEN):
    """The same for several zones, such as "0 and 1", with their disks."""
    said = refusal(zones, old, new, named, then).replace(f"zone {zones} is not started: its", f"zone {zones} is not started: their")
    return said.replace(f"zone {zones} is", f"zones {zones} are").replace("the one with ", "").replace("those with ", "")


class Superblocks(unittest.TestCase):
    """mdadm --examine on slices. looks holds the number and the time that each one shows, by look; the last goes on. heads holds what else a header
    says: its slot (role), the slots in service (slots), whether the array was being written to (state), and more lines (more)."""

    def setUp(self):
        self.looks, self.heads, self.uuid, self.asked, self.named, self.accepted = {}, {}, {}, [], [], set()
        for module in (last_write, dirty):
            self.enterContext(mock.patch.object(module, "run_cmd", self.run_cmd))

    def run_cmd(self, argv, check=True):
        self.assertEqual((argv[:2], check), (["mdadm", "--examine"], False))
        path, number = argv[-1], self.asked.count(argv[-1])
        if path not in self.looks:
            return CompletedProcess(argv, 1, "", f"mdadm: No md superblock detected on {path}.")
        uuid = self.uuid.get(path, "0:1:2:" + path[-1])
        if "--export" not in argv:
            head = {"role": "Active device " + path.removeprefix("/dev/loop")[0], "slots": "AAA", "state": "clean", "more": "", "level": "raid5", **self.heads.get(path, {})}
            return CompletedProcess(argv, 0, f"     Array UUID : {uuid}\n     Raid Level : {head['level']}\n   Raid Devices : 3\n{head['more']}          State : {head['state']}\n"
                                    f"    Update Time : any\n         Events : 7\n   Device Role : {head['role']}\n   Array State : {head['slots']} ('A' == active, "
                                    "'.' == missing)\n", "")
        self.asked.append(path)
        events, moment = self.looks[path][min(number, len(self.looks[path]) - 1)]
        shown = {"MD_LEVEL": "raid5", "MD_NAME": "any:tank_z2", "MD_UUID": uuid, "MD_UPDATE_TIME": moment, "MD_EVENTS": events}
        return CompletedProcess(argv, 0, "".join(f"{name}={value}\n" for name, value in shown.items() if value is not None), "")


    def agreed(self, zone, what):
        self.named.append((zone, what))
        return zone in self.accepted


class Slices(Superblocks):
    """The slices of zone 2. No other zone shows anything."""

    def setUp(self):
        super().setUp()
        self.looks = {A: [(20, NOW)], B: [(20, NOW)], C: [(19, THEN)]}

    def show(self, *rows, **heads):
        """The slices show these numbers and times, in the order A, B, C, D."""
        self.looks, self.heads = dict(zip((A, B, C, D), ([row] for row in rows))), {globals()[name]: head for name, head in heads.items()}

    def refuse(self, *paths):
        return last_write.refuse_old_slices([{"zone_idx": 1}, {"zone_idx": 2}], [[], list(paths or sorted(self.looks))], {}, self.agreed)

    def assert_refused(self, *paths, old=(C,), new=(A, B), named=(C,), then=THEN, way=""):
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(*paths)
        said = refusal(2, old, new, named, then) + way
        self.assertEqual((str(caught.exception), self.named), (said, [(2, said)] if way else []), "the user is only asked when there is a way out")
        self.named.clear()

    def test_what_is_read(self):
        self.assertEqual(last_write.last_write(C), ("0:1:2:3", "19", str(THEN)))
        self.assertEqual(last_write.last_write(D), ("", "", ""))

    def test_a_drive_that_the_pool_was_used_without_since_it_was_copied_is_old(self):
        self.assert_refused()
        self.assert_refused(A, C, new=(A,))
        self.show((20, NOW), (20, NOW), (20, THEN))  # md had taken the number back
        self.assert_refused()

    def test_an_old_slice_can_say_that_the_array_was_being_written_to(self):
        for then in (THEN, SHORTLY):
            self.show((20, NOW), (20, NOW), (19, then), C={"state": "active"})  # a snapshot of a virtual disk that was in use
            self.assert_refused(then=then)
        self.show((19, NOW), (19, NOW), (20, THEN), C={"state": "active"})  # md takes the number back when the array becomes clean
        self.assert_refused(way=CUT_OFF)

    def test_every_disk_that_is_probably_old_is_named(self):
        self.show((19, THEN), (19, THEN), (20, NOW))
        self.assert_refused(old=(A, B), new=(C,), named=(A, B))
        self.show((19, THEN), (20, NOW), (19, SHORTLY))
        with self.assertRaisesRegex(DoubtfulDisksError, f"at {TIMES[THEN]} to {A}, but at {TIMES[SHORTLY]} to {C}, but at {TIMES[NOW]} to {B}, and takes all .* "
                                                        f"most likely those with {A} and {C}, and run"):
            self.refuse()

    def test_the_lower_number_is_the_old_one_also_when_the_clock_was_wrong(self):
        self.show((20, THEN), (20, THEN), (19, NOW))
        self.assert_refused(old=(A, B), new=(C,))

    def test_slices_that_are_alike_are_started_and_read_once(self):
        self.show((20, NOW), (20, NOW), (20, NOW))
        self.refuse()
        self.assertEqual(self.asked, [A, B, C])
        for rows in ((), ((19, THEN),)):
            self.show(*rows)
            self.refuse()

    def test_a_power_failure_between_the_writes_to_two_members(self):
        """md waits for one round of writes before the next, so that the others are one behind."""
        busy = {"state": "active"}
        for name, rows, heads in (("the array was idle", ((19, SHORTLY), (19, SHORTLY), (20, NOW)), {"C": busy}),
                                  ("and mdadm --force has marked one member as clean", ((20, NOW), (20, NOW), (19, SHORTLY)), {"B": busy}),
                                  ("a member had failed", ((20, NOW), (19, SHORTLY), (19, SHORTLY)), {"A": {"slots": "AA."}}),
                                  ("a member had been rebuilt", ((20, NOW), (19, SHORTLY), (19, SHORTLY)), {"C": {"more": "Recovery Offset : 8 sectors\n"}}),
                                  ("the array was being widened", ((20, NOW), (19, SHORTLY), (19, SHORTLY)), {"A": {"more": "  Reshape pos'n : 8\n"}}),
                                  ("a member had been replaced", ((20, NOW), (19, SHORTLY), (19, SHORTLY)), {"B": {"slots": "ARA"}})):
            self.show(*rows, **heads)
            with self.subTest(name):
                self.refuse()

    def test_a_power_failure_after_a_long_pause_looks_like_an_old_slice(self):
        """Only the user can know that no disk is a copy. A drive can be missing at that start, or a new one can be joining the array."""
        busy, two = {"state": "active"}, {"state": "active", "slots": "AA."}
        joins = {"state": "active", "more": "Recovery Offset : 8 sectors\n"}
        for name, rows, heads, new in (("all are there", ((21, NOW), (21, NOW), (20, THEN)), {"A": busy, "B": busy}, (A, B)),
                                       ("the third drive is missing", ((21, NOW), (20, THEN)), {"A": two}, (A,)),
                                       ("the third drive is new", ((21, NOW), (20, THEN), (21, NOW)), {"A": busy, "B": {"slots": "AA."}, "C": joins}, (A, C))):
            old = B if name != "all are there" else C
            self.show(*rows, **heads)
            with self.subTest(name):
                self.assert_refused(old=(old,), new=new, named=(old,), way=CUT_OFF)
                self.accepted = {2}
                self.assertEqual(self.refuse(), [], "md takes all of them")
                self.accepted = {1}
                self.named.clear()
                self.assert_refused(old=(old,), new=new, named=(old,), way=CUT_OFF)

    def test_a_slice_that_was_used_without_a_newer_one_is_from_a_copy(self):
        self.show((21, THEN), (20, NOW), A={"slots": "AA.", "state": "active"}, B={"slots": ".A."})
        self.assert_refused(old=(A,), new=(B,), named=(A,))

    def test_with_a_wrong_clock_the_order_of_the_writes_counts_when_the_user_says_so(self):
        left = {"slots": "AA."}
        self.show((24, THEN), (24, THEN), (20, NOW), A=left, B=left)
        self.assert_refused(old=(A, B), new=(C,), named=(), way=CLOCK)
        self.accepted = {2}
        self.assertEqual(self.refuse(), [C])

    def test_a_wrong_clock_does_not_explain_a_slice_that_shows_the_same_members(self):
        """md would have shown that it left. So it is a copy, or it was put back to an earlier state."""
        self.show((24, THEN), (24, THEN), (20, NOW))
        self.assert_refused(old=(A, B), new=(C,), named=(), way="")

    def test_nor_does_it_explain_an_old_slice_beside_it(self):
        """The user has said that the clock was wrong when D left. That does not tell anything of B."""
        knows, self.accepted = {"slots": "AAA.", "state": "active"}, {2}
        self.show((24, NOW), (23, THEN), (24, NOW), (20, NOW + 60), A=knows, B=knows, C=knows, D={"slots": "AAAA"})
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse()
        self.assertEqual((str(caught.exception), [zone for zone, _ in self.named]), (refusal(2, (B,), (A, C), (B,)), [2]))

    def test_an_old_slice_beside_a_power_failure(self):
        self.show((21, NOW + 60), (20, NOW), (20, THEN), A={"state": "active"})
        self.assert_refused(new=(B,))
        self.show((20, NOW), (20, NOW), (20, THEN), A={"state": "active"}, B={"state": "active"})
        self.assert_refused()

    def test_what_md_leaves_out_is_no_reason(self):
        for name, rows, heads, left in (("a drive was away", ((21, NOW), (21, NOW), (19, THEN)), {}, [C]),
                                        ("two drives were away, one after the other", ((24, NOW), (18, NOW - 60), (18, THEN)), {}, [B, C]),
                                        ("a member failed while the array was idle", ((20, NOW), (20, NOW), (19, THEN)), {"A": {"slots": "AA."}, "B": {"slots": "AA."}}, [C]),
                                        ("a member was replaced", ((20, NOW), (20, NOW), (20, NOW), (19, THEN)), {"D": {"role": "Active device 2"}}, [D]),
                                        ("one of two halves was used last", ((28, NOW), (23, THEN)), {"A": {"slots": "A."}, "B": {"slots": ".A"}}, [B]),
                                        ("the same, and it is one ahead", ((24, NOW), (23, THEN)), {"A": {"slots": "A."}, "B": {"slots": ".A"}}, [B])):
            self.show(*rows, **heads)
            with self.subTest(name):
                self.assertEqual(self.refuse(), left)

    def test_what_md_takes_is_not_left_out(self):
        for name, rows, heads in (("all are alike", ((20, NOW), (20, NOW), (20, NOW)), {}),
                                  ("the power failed between two writes", ((20, NOW), (20, NOW), (19, NOW - 1)), {"A": {"state": "active"}, "B": {"state": "active"}}),
                                  ("a spare is behind", ((20, NOW), (20, NOW), (18, THEN)), {"C": {"role": "spare"}})):
            self.show(*rows, **heads)
            with self.subTest(name):
                self.assertEqual(self.refuse(), [])

    def test_a_drive_can_have_left_at_the_same_number(self):
        """md lowers the number when an array becomes clean. It can notice then that a drive is gone, and raises it again."""
        busy = {"state": "active"}
        self.show((20, NOW), (20, NOW), (20, THEN), A={"slots": "AA."}, B={"slots": "AA."}, C=busy)
        self.assertEqual(self.refuse(), [C])
        self.show((20, NOW), (20, THEN), (20, THEN), A={"slots": "A.."}, B=busy, C=busy)
        self.assertEqual(self.refuse(), [B, C])
        self.show((20, NOW), (20, THEN), (20, NOW), A={"slots": "AA."}, B=busy, C={"slots": "AA.", "role": "spare"})
        self.assert_refused(old=(B,), new=(A,), named=(B,))  # A shows it in service, so it should have got the last write
        without_a = {"slots": ".AA"}
        self.show((20, NOW), (20, THEN), (20, THEN), A={"slots": "A.."}, B=without_a, C=without_a)
        self.assert_refused(old=(B, C), new=(A,), named=(B, C))
        self.show((20, NOW), (20, THEN), (20, THEN), B=without_a, C=without_a)
        self.assert_refused(old=(B, C), new=(A,), named=(), way=CLOCK)  # by what they show it left, and by the times it was in use after them

    def test_a_spare_can_be_behind(self):
        spare = {"role": "spare"}
        for rows, heads in (((20, NOW), (20, NOW), (20, THEN)), {"C": spare}), (((20, NOW), (20, NOW), (20, THEN)), {"A": spare, "B": spare}):
            self.show(*rows, **heads)
            self.refuse()
        self.show((20, NOW), (20, NOW), (19, THEN), (21, NOW), B=spare, D=spare)
        self.assert_refused(new=(A,))

    def test_what_md_does_not_show_is_no_difference(self):
        for rows in (((None, NOW), (None, THEN)), ((20, None), (20, THEN)), ((None, None), (20, THEN))):
            self.show(*rows)
            self.refuse()

    def test_slices_of_two_arrays_are_not_compared(self):
        """A zone that was built again has slices of its old array beside those of the new one."""
        self.uuid[C] = "4:5:6:7"
        self.refuse()
        self.looks[D], self.uuid[D] = [(20, NOW)], "4:5:6:7"
        self.assert_refused(new=(D,))
        self.looks[D] = [(24, NOW)]
        self.uuid[C] = "0:1:2:3"
        self.assert_refused()

    def test_what_md_writes_between_two_looks_is_no_difference(self):
        self.looks = {A: [(20, THEN), (20, NOW)], B: [(20, NOW)], C: [(20, NOW)]}
        self.assertEqual(self.refuse(), [])
        self.assertEqual(self.asked, [A, B, C] * 2)

    def test_what_md_writes_between_two_looks_is_not_left_out(self):
        self.looks = {A: [(18, THEN), (20, NOW)], B: [(20, THEN), (20, NOW)], C: [(20, NOW)], D: [(17, THEN)]}
        self.heads = {D: {"role": "Active device 1"}}
        self.assertEqual(self.refuse(), [D])
        self.looks[A], self.looks[B], self.asked = [(18, NOW), (20, NOW)], [(20, NOW)], []
        self.assertEqual((self.refuse(), self.asked), ([D], [A, B, C, D] * 2), "also when nothing speaks against the start")


BUSY = (21, NOW, {"state": "active"})
LAGS = (BUSY, BUSY, (20, THEN))  # an old copy of the third disk after a power failure. When one zone is hit after a pause, it looks like this too
AHEAD = ((19, NOW), (19, NOW), (20, THEN, {"state": "active"}))  # the third disk was copied while the array was in use, or the power failed when it became clean
LAGS_SHORTLY, AHEAD_SHORTLY = (BUSY, BUSY, (20, SHORTLY)), ((19, NOW), (19, NOW), (20, SHORTLY, {"state": "active"}))
FAR = ((24, NOW), (24, NOW), (20, THEN))  # md leaves the third disk out
OTHER = ((20, THEN), BUSY, BUSY)
TWO = (BUSY, (20, THEN), (20, THEN))  # two old disks


class HalfFilledTests(Superblocks):
    """A mirror whose new slice (C) md was still filling when the last complete one (B) was gone. A is the slice of the drive that was lost before.

    On Debian 13 (2026-12-27) md wrote 34 more times to the new slice within a tenth of a second. Then it called it a spare, and the pool started by itself. In a
    simulation the power failed in between. The rules then left out the only complete slice as outdated, and the pool did not start although all disks were there."""

    KIND = "Active"

    def setUp(self):
        super().setUp()
        self.blocks = {}
        self.enterContext(mock.patch.object(dirty, "_superblocks", lambda paths: {path: self.blocks[path] for path in paths if path in self.blocks}))
        self.slice(B, 28, 1, {1, 2}, role=1, moment=NOW - 2)
        self.slice(C, 45, 2, {1, 2}, role=0, fills=True)

    def slice(self, path, number, member, shows, *, role, moment=NOW, fills=False, level="raid1", slots="AA"):
        """md's last write to this slice, its number in the array, and the numbers of the members that it shows in service, itself among them."""
        self.looks[path], self.blocks[path] = [(number, moment)], slice_of(member, shows)
        self.heads[path] = {"role": f"{self.KIND if fills else 'Active'} device {role}", "slots": slots, "state": "active", "level": level,
                            "more": "Recovery Offset : 437760 sectors\n" * fills}

    def left_out(self, *others):
        """The slices that mdadm does not get. others are the zones before this one."""
        zones = [*others, sorted(self.looks.keys() - {path for zone in others for path in zone})]
        return sorted(last_write.refuse_old_slices([{"zone_idx": idx} for idx, _ in enumerate(zones)], zones, {}, self.agreed))

    def test_the_mirror_starts_from_the_last_complete_slice(self):
        self.assertEqual(self.left_out(), [C])
        self.slice(A, 17, 0, {0, 1}, role=0, moment=THEN)
        self.assertEqual(self.left_out(), [A, C], "the drive that was lost before has the same slot as the new one")

    def test_so_it_does_until_the_new_one_is_cleared(self):
        """The complete one is written to without the new one, and shows that. Its number can come close to that of the new one, and go beyond."""
        for number, later in ((22, -1), (22, 1), (40, 3600), (43, 3600), (44, 3600), (45, 3600), (46, 3600), (60, 3600)):
            with self.subTest(number=number, later=later):
                self.slice(B, number, 1, {1}, role=1, slots=".A", moment=NOW + later)
                self.assertEqual(self.left_out(), [C])

    def test_mdadm_gets_both_as_long_as_it_can_use_them(self):
        """Then md goes on with the filling."""
        for number, left in ((43, [C]), (44, []), (45, []), (46, [])):
            with self.subTest(number=number):
                self.slice(B, number, 1, {1, 2}, role=1)
                self.assertEqual(self.left_out(), left)

    def test_a_slice_that_dropped_out_before_the_last_complete_one_has_less(self):
        """A mirror of three. md went on with D when it put B out."""
        self.slice(B, 28, 1, {1, 2, 3}, role=1, slots="AAA")
        self.slice(C, 45, 2, {2, 3}, role=0, slots="A.A", fills=True)
        self.assertEqual(self.left_out(), [B])
        self.slice(D, 30, 3, {2, 3}, role=2, slots="A.A")
        self.assertEqual(self.left_out(), [B, C])

    def test_when_two_were_left_one_can_be_one_write_behind(self):
        """As with any other array."""
        self.slice(B, 28, 1, {0, 1, 2}, role=1, slots="AAA", moment=NOW - 2)
        self.slice(C, 45, 2, {0, 1, 2}, role=2, slots="AAA", fills=True)
        for number, left in ((29, [C]), (28, [C]), (27, [C]), (26, [A, C])):
            with self.subTest(number=number):
                self.slice(A, number, 0, {0, 1, 2}, role=0, slots="AAA", moment=NOW - 2)
                self.assertEqual(self.left_out(), left)

    def test_an_unfinished_one_tells_nothing_about_a_later_time(self):
        """The mirror went on without it, and without one that it shows in service."""
        self.slice(A, 28, 0, {0, 2}, role=2, slots="A.A", moment=NOW - 2)
        self.slice(B, 60, 1, {1}, role=1, slots=".A.", moment=NOW + 3600)
        self.slice(C, 45, 2, {0, 2}, role=0, slots="A.A", fills=True)
        self.assertEqual(self.left_out(), [A, C])

    def test_another_slice_in_the_same_place_has_less(self):
        """It was replaced by the last complete one. md's number of the member tells."""
        self.slice(B, 28, 0, {0, 1}, role=1)
        self.assertEqual(self.left_out(), [B])

    def test_a_later_disk_in_the_place_of_the_new_one_counts(self):
        """The replace went on with another disk (D), and md gave it the same number. An earlier disk with this number (also D) has less."""
        self.slice(D, 36, 2, {1, 2}, role=0, moment=NOW + 3600)
        self.assertEqual(self.left_out(), [B, C], "the last complete one was not in use any more")
        self.slice(B, 30, 1, {1, 2}, role=1, moment=NOW + 1800)
        self.assertEqual(self.left_out(), [B, C], "it dropped out later than the new one, but before the other disk")
        self.slice(B, 36, 1, {1, 2}, role=1, moment=NOW + 3600)
        self.assertEqual(self.left_out(), [C])
        for number in (44, 45):
            with self.subTest(number=number):
                self.slice(D, number, 2, {1, 2}, role=0, moment=NOW + 7200)
                self.assertEqual(self.left_out(), [B, C])
        self.slice(D, 36, 2, {1, 2}, role=0, moment=NOW - 3600)
        self.assertEqual(self.left_out(), [C, D])

    def test_a_slice_that_was_to_replace_the_last_complete_one_is_left_out_too(self):
        """The mirror lacked a drive already. mdadm calls the new slice a replacement device then, and both have the same slot."""
        self.KIND = "Replacement"
        self.slice(C, 45, 2, {1, 2}, role=1, slots=".R", fills=True)
        for number, shows, left in ((28, {1, 2}, [C]), (44, {1, 2}, []), (44, {1}, [C]), (45, {1, 2}, [])):
            with self.subTest(number=number, shows=shows):
                self.slice(B, number, 1, shows, role=1, slots=".R" if 2 in shows else ".A", moment=NOW - 2)
                self.assertEqual(self.left_out(), left)
        self.slice(B, 28, 1, {1, 2}, role=1, slots=".R", moment=THEN)
        with self.assertRaisesRegex(DoubtfulDisksError, "most likely the one with /dev/loop1p3"):
            self.left_out()

    def test_all_new_ones_are_left_out(self):
        for path, member, role in ((C, 2, 0), (D, 3, 2)):
            self.slice(path, 45, member, {1, 2, 3}, role=role, slots="AAA", fills=True)
        self.assertEqual(self.left_out(), [C, D])
        self.looks[D] = [(40, NOW)]
        self.assertEqual(self.left_out(), [C, D], "nor does one that is older have the data")

    def test_a_new_one_that_is_complete_has_more(self):
        self.slice(C, 45, 2, {1, 2}, role=0)
        self.assertEqual(self.left_out(), [B])
        self.slice(D, 45, 3, {1, 2, 3}, role=2, slots="AAA", fills=True)
        self.slice(C, 45, 2, {1, 2, 3}, role=0, slots="AAA")
        self.assertEqual(self.left_out(), [B], "md filled the third one from it")

    def test_with_parity_the_start_by_force_decides(self):
        for path in (B, C):
            self.heads[path]["level"] = "raid5"
        self.assertEqual(self.left_out(), [B])

    def test_a_slice_whose_table_cannot_be_read_does_not_count(self):
        for path in (B, C):
            with self.subTest(path=path), mock.patch.dict(self.blocks):
                del self.blocks[path]
                self.assertEqual(self.left_out(), [B])

    def test_a_complete_one_that_is_long_behind_can_be_an_old_copy(self):
        """Unless its disk has the last write to another zone."""
        self.slice(B, 28, 1, {1, 2}, role=1, moment=THEN)
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.left_out()
        said = refusal(0, (B,), (C,), (B,)) + CUT_OFF
        self.assertEqual((str(caught.exception), self.named), (said, [(0, said)]))
        self.accepted = {0}
        self.assertEqual(self.left_out(), [C])
        self.accepted = set()
        zone = ["/dev/loop1p1", "/dev/loop3p1"]
        for member, path in enumerate(zone):
            self.slice(path, 30, member, {0, 1}, role=member)
            self.uuid[path] = "0:1:2:1"
        self.assertEqual(last_write.refuse_old_slices([{"zone_idx": 0}, {"zone_idx": 1}], [zone, [B, C]], {B: "/dev/loop1", zone[0]: "/dev/loop1"}, self.agreed), [C])


def alike(moment):
    """A zone of which all slices have the last write."""
    return ((20, moment),) * 3


class Zones(Superblocks):
    """A disk that a power failure hit was in service until then, and other zones show it. An old disk was not. Each zone has a slice of /dev/loop0,
    /dev/loop1 and /dev/loop2, and these show the number, the time and, if it is another than usual, the rest of the header."""

    def refuse(self, *zones, disks=None):
        shown = {f"/dev/loop{n}p{z}": row for z, rows in enumerate(zones, 1) for n, row in enumerate(rows) if row}
        self.looks, self.heads = {path: [row[:2]] for path, row in shown.items()}, {path: row[2] for path, row in shown.items() if len(row) > 2}
        slices = [[path for path in shown if path.endswith(f"p{z}")] for z in range(1, len(zones) + 1)]
        last_write.refuse_old_slices([{"zone_idx": z} for z in range(len(zones))], slices, {path: path[:-2] for path in shown} if disks is None else disks,
                                     self.agreed)

    def assert_refused(self, *zones, zone=0, old=(2,), new=None, named=None, then=THEN, disks=None, way=CUT_OFF, also=()):
        """The numbers are those of the disks. Those with the earlier time are named unless something else is said. The zones in also are refused too, each with
        the disks that have the earlier time. What the user agrees to is said for each zone, but those with the same disks share a sentence."""
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(*zones, disks=disks)
        said, same = {}, {}
        for idx, gone in ((zone, old), *also):
            rest = [n for n in range(3) if n not in gone] if new is None else new
            about = *gone, "|", *rest, "|", *(gone if named is None else named)
            said[idx] = refusal(idx, *([f"/dev/loop{n}p{idx + 1}" for n in numbers] for numbers in (gone, rest, gone if named is None else named)), then)
            same.setdefault(about if disks is None else idx, []).append((idx, *([f"/dev/loop{n}" for n in numbers] for numbers in (gone, rest, gone if named is None else named))))
        told = [said[ones[0][0]] if len(ones) == 1 else shared(", ".join(str(one[0]) for one in ones[:-1]) + f" and {ones[-1][0]}", *ones[0][1:], then) for ones in same.values()]
        self.assertEqual(str(caught.exception), "; ".join(told) + way)
        self.assertEqual(self.named, [(idx, text + way) for idx, text in said.items()] if way else [])
        self.named.clear()

    def test_a_disk_with_the_last_write_in_another_zone_is_current(self):
        now, rest = alike(NOW), alike(THEN - 86400)
        for zones in ((LAGS, now), (now, LAGS), (AHEAD, now), (now, AHEAD), (LAGS, LAGS, now), (AHEAD, LAGS, now), (LAGS, OTHER), (AHEAD, OTHER), (TWO, now),
                      (LAGS, now, rest), (LAGS, rest, now), (LAGS, alike(NOW - 300)), (LAGS, alike(NOW + 300))):
            self.refuse(*zones)

    def test_a_disk_without_the_last_write_in_any_zone_is_old(self):
        second, third = (1, (2,)), (2, (2,))
        for zones, also in (((LAGS, LAGS), [second]), ((AHEAD, AHEAD), [second]), ((LAGS, AHEAD), [second]), ((LAGS, LAGS, LAGS), [second, third]), ((LAGS, FAR), [])):
            self.assert_refused(*zones, also=also)
        self.assert_refused(FAR, LAGS, zone=1)
        for zones, zone, also in (((LAGS_SHORTLY, LAGS_SHORTLY), 0, [second]), ((LAGS_SHORTLY, FAR), 0, []), ((FAR, LAGS_SHORTLY), 1, [])):
            self.assert_refused(*zones, zone=zone, then=SHORTLY, also=also)

    def test_zones_with_the_same_disks_share_one_sentence(self):
        """A pool can have a dozen zones, and the message was the same text a dozen times. The disks are what the user has to detach."""
        third, others = "/dev/loop2", "/dev/loop0 and /dev/loop1"
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(LAGS, LAGS_SHORTLY, TWO, AHEAD)
        self.assertEqual(str(caught.exception), f"zones 0, 1 and 3 are not started: md wrote last at {TIMES[SHORTLY]} to {third}, but at {TIMES[NOW]} to {others}, and takes all of "
                         "them for current. But it looks as if at least one of these disks holds an older state, without what the pool wrote since, as an old copy of a drive "
                         f"does, or a drive whose copy was used in its place. Detach every disk with an older state, most likely {third}, and run assemble again; "
                         + refusal(2, ["/dev/loop1p3", "/dev/loop2p3"], ["/dev/loop0p3"], ["/dev/loop2p3"]) + CUT_OFF, "the latest of md's writes to a disk counts")
        self.assertEqual([(zone, said.count("zone "), TIMES[THEN] in said) for zone, said in self.named], [(0, 1, True), (1, 1, False), (2, 1, True), (3, 1, True)],
                         "what the user agrees to is saved for each of them")

    def test_halves_share_one_sentence_too(self):
        current, copied = (20, NOW, {"slots": "AA."}), (24, THEN, {"slots": ".A."})
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse((current, copied), (current, copied))
        self.assertEqual(str(caught.exception), f"zones 0 and 1 are not started: their disks were in use without each other. md wrote last at {TIMES[THEN]} to /dev/loop1, but at "
                         f"{TIMES[NOW]} to /dev/loop0, and would go on with the older state. Detach every disk whose state you do not want to keep, and run assemble again" + CLOCK)

    def test_what_to_do_is_part_of_the_question(self):
        """The disks are the same, but one zone can have been cut off, and in the other one the clock can have been wrong."""
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(((20, NOW, {"slots": "AA."}), (24, THEN, {"slots": ".A."})), ((21, NOW, {"slots": "AA."}), (20, THEN, {"slots": "AA."})))
        self.assertEqual(str(caught.exception), refusal(0, ["/dev/loop1p1"], ["/dev/loop0p1"], []) + "; " + refusal(1, ["/dev/loop1p2"], ["/dev/loop0p2"], ["/dev/loop1p2"]) + CLOCK + CUT_OFF)

    def test_the_user_agrees_for_each_zone(self):
        self.accepted = {0, 2}
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(LAGS, LAGS, LAGS)
        self.assertEqual((str(caught.exception), [zone for zone, _ in self.named]), (refusal(1, ["/dev/loop2p2"], ["/dev/loop0p2", "/dev/loop1p2"], ["/dev/loop2p2"]) + CUT_OFF, [0, 1, 2]))
        self.accepted = {0, 1, 2}
        self.refuse(LAGS, LAGS, LAGS)

    def test_a_zone_that_no_power_failure_explains_is_final(self):
        """A clean array of which all members are in service."""
        self.accepted = {0, 1}
        with self.assertRaises(DoubtfulDisksError) as caught:
            self.refuse(LAGS, ((20, NOW), (20, NOW), (19, THEN)))
        self.assertEqual(str(caught.exception), refusal(1, ["/dev/loop2p2"], ["/dev/loop0p2", "/dev/loop1p2"], ["/dev/loop2p2"]))

    def test_with_one_zone_to_go_by_the_time_decides(self):
        """The others show nothing: the third disk has no slice there, or the only one, or md writes to them no more."""
        for rest in ((), (((20, NOW), (20, NOW), None),), ((None, None, (20, NOW)),), (alike(THEN - 86400),), (alike(NOW - 301),), (alike(NOW + 301),)):
            self.assert_refused(LAGS, *rest)
            self.assert_refused(AHEAD, *rest)
            self.refuse(LAGS_SHORTLY, *rest)
            self.refuse(AHEAD_SHORTLY, *rest)
            self.refuse(FAR, *rest)

    def test_every_disk_that_lacks_the_last_write_is_asked_about(self):
        self.assert_refused(TWO, TWO, old=(1, 2), also=[(1, (1, 2))])
        self.assert_refused(TWO, LAGS, old=(1, 2), named=(2,), also=[(1, (2,))])
        self.assert_refused(TWO, OTHER, OTHER, zone=1, old=(0,), also=[(2, (0,))])

    def test_two_old_disks_do_not_clear_each_other(self):
        """The two largest drives have zones of their own."""
        self.assert_refused(TWO, (None, (20, THEN), (20, THEN)), old=(1, 2))
        copied = (21, THEN, {"state": "active"})  # while the array was in use
        self.assert_refused(((20, NOW), copied, copied), (None, copied, copied), old=(1, 2))

    def test_a_drive_that_was_away_is_no_reason(self):
        """The others know that it left. md leaves it out, although it is only one behind, and the health check builds it again."""
        for state in ("clean", "active"):
            knows = (21, NOW, {"slots": "AA.", "state": state})
            self.refuse(*(((knows, knows, (20, THEN)),) * 3))

    def test_an_old_copy_beside_a_drive_that_was_away(self):
        self.assert_refused(((20, SHORTLY), (20, THEN), (21, NOW, {"slots": ".AA", "state": "active"})), old=(1,), new=(2,))

    def test_a_drive_that_is_being_replaced_is_in_service(self):
        knows = (21, NOW, {"slots": "AAR"})
        self.assert_refused(*(((knows, knows, (20, THEN)),) * 2), also=[(1, (2,))])

    def test_halves_that_were_used_without_each_other(self):
        """The number tells which half was used more often, not which one was used last. md would take one half in some zones, and the other in the rest."""
        first, second = (24, THEN, {"slots": "A.."}), (20, NOW, {"slots": ".A."})
        self.assert_refused((first, second), old=(0,), new=(1,), named=(), way="")
        self.assert_refused(alike(NOW), ((21, THEN, {"slots": "A.."}), second), zone=1, old=(0,), new=(1,), named=(), way="")
        for moment in (NOW, NOW + 1):  # the half that md takes was used last
            self.refuse(((24, moment, {"slots": "A.."}), second))

    def test_a_copy_that_was_started_alone(self):
        """It has the higher number, although the pool was in use since. The others show its slot in service: the drive had it."""
        copied, current = (24, THEN, {"slots": ".A."}), (20, NOW, {"slots": "AA."})
        self.assert_refused((current, copied), old=(1,), new=(0,), named=(), way=CLOCK)
        self.assert_refused(alike(NOW), (current, copied), zone=1, old=(1,), new=(0,), named=(), way=CLOCK)
        self.assert_refused((current, copied, current), old=(1,), new=(0, 2), named=(), way=CLOCK)

    def test_a_drive_that_left_while_the_clock_was_wrong_looks_the_same(self):
        left = (24, THEN, {"slots": "AA."})
        self.assert_refused((left, left, (20, NOW)), old=(0, 1), new=(2,), named=(), way=CLOCK)

    def test_a_slice_that_md_takes_was_not_used_alone(self):
        self.assert_refused(((21, THEN, {"slots": "AA."}), (20, NOW, {"slots": ".A."})), old=(0,), new=(1,), way="")

    def test_slices_count_for_their_disk(self):
        third = {"/dev/loop2p1": "/dev/loop2", "/dev/loop2p2": "/dev/loop2"}
        self.refuse(LAGS_SHORTLY, LAGS_SHORTLY, disks={})
        self.assert_refused(LAGS_SHORTLY, LAGS_SHORTLY, disks=third, then=SHORTLY, also=[(1, (2,))])
        self.assert_refused(LAGS, alike(NOW), disks={})
        self.refuse(LAGS, alike(NOW), disks=third)
        self.assert_refused(LAGS, LAGS, disks={f"/dev/loop{n}p{z}": None for n in range(3) for z in (1, 2)}, also=[(1, (2,))])


class ShortlyTests(unittest.TestCase):
    def test_a_few_minutes_before_or_after(self):
        for one, other, close in (("1000", "1000", True), ("1000", "1300", True), ("1300", "1000", True), ("1000", "1301", False), ("1301", "1000", False),
                                  ("", "1000", False), ("1000", "", False)):
            self.assertEqual(last_write.shortly(one, other), close, (one, other))


class GivenToMdadmTests(unittest.TestCase):
    """Which slices mdadm gets when assemble starts a zone. On Debian 13 (2026-12-25) a disk had missed a start while the pool was used. mdadm got its slices too.
    Right after the start md was bringing them up to date, by its log alone, and assemble refused the pool because of them."""

    def given(self, *old):
        start, seen, runs = dirty.Start(False, {}, print, []), [], iter((False, True))
        start.old = set(old)

        def command(argv, **_):
            if argv[0] == "mdadm":
                seen.append(argv[argv.index("/dev/md/tank_z0") + 1:])
            return CompletedProcess(argv, 0, "", "")
        with mock.patch.object(assemble, "run_cmd", command), mock.patch.object(assemble, "_md_identity", return_value="uuid"), \
                mock.patch.object(assemble, "read_md_state", side_effect=lambda _: {"present": next(runs), "real_dev": "/dev/md9"}), \
                mock.patch.object(assemble, "_under_another_name", return_value=None), mock.patch.object(assemble, "stop_unfinished_arrays"):
            zone = {"zone_idx": 0, "md_path": "/dev/md/tank_z0", "members": []}
            self.assertEqual(assemble.assemble_owned_zone("tank", zone, [A, B, C], lambda *_, **__: {A}, False, start=start), "/dev/md9")
        return seen

    def test_only_those_that_are_current(self):
        self.assertEqual((self.given(), self.given(B, D), self.given(A, C)), ([[A, B, C]], [[A, C]], [[B]]))

    def test_without_any_mdadm_would_look_for_some_by_itself(self):
        self.assertEqual(self.given(A, B, C), [[A, B, C]])

    def test_the_start_is_told_which_are_old(self):
        start = dirty.Start(False, {}, print, [])
        with mock.patch.object(ops, "_locate_rebuilt_alias", return_value=None), mock.patch.object(ops, "_zone_boot_device", side_effect=lambda *args: self.assertEqual(start.old, {C, D})), \
                mock.patch.object(ops, "stop_arrays_with"), mock.patch.object(ops, "require_left_out"):
            self.assertEqual(ops._boot_devices({"zones": [{"zone_idx": 0, "members": []}], "drives": []}, [[A, B, C]], [C, D], "/state", False, start, []), ([], {}))


class Arrays(unittest.TestCase):
    """Arrays that udev has started, the way sysfs shows them."""

    def setUp(self):
        super().setUp()
        self.sysfs, self.busy, self.stopped = Path(self.enterContext(TemporaryDirectory())), [], []
        for name, value in (("MD_SYSFS", self.sysfs), ("stop_md_zone", self.stop)):
            self.enterContext(mock.patch.object(storage, name, value))

    def array(self, node, state, *members, out=()):
        for part in ("md", "slaves"):
            (self.sysfs / node / part).mkdir(parents=True)
        (self.sysfs / node / "md" / "array_state").write_text(state + "\n")
        for member in members:
            (self.sysfs / node / "slaves" / os.path.basename(member)).mkdir()
            (self.sysfs / node / "md" / f"dev-{os.path.basename(member)}").mkdir()
            (self.sysfs / node / "md" / f"dev-{os.path.basename(member)}" / "state").write_text("faulty,write_error\n" if member in out else "in_sync\n")

    def stop(self, device):
        if device in self.busy:
            raise TranscendSysError("mdadm: Cannot get exclusive access")
        self.stopped.append(device)
        shutil.rmtree(self.sysfs / os.path.basename(device))


class RunningTests(Arrays):
    """On Debian 13 (2026-12-25) two halves of a pool were used without each other, the second one later and more often. At the start with both, seven zones ran
    with the older half, and one with the newer half and a slice of the older one as a spare. The pool did not mount."""

    def test_an_array_that_has_an_old_slice_is_stopped(self):
        self.array("md120", "read-auto", A, C)
        self.array("md121", "read-auto", A, B)
        self.array("md122", "read-auto", D)
        last_write.stop_arrays_with([C, D])
        self.assertEqual(self.stopped, ["/dev/md120", "/dev/md122"])
        last_write.require_left_out([C, D])

    def test_without_old_slices_nothing_is_stopped(self):
        self.array("md120", "read-auto", A, B, C)
        last_write.stop_arrays_with([])
        last_write.require_left_out([])
        self.assertEqual(self.stopped, [])

    def test_an_array_that_was_written_to_goes_on(self):
        """md has written to all its members then: what was read before that does not tell which of them are old."""
        for number, state in enumerate(("active", "write-pending", "active-idle", "readonly", "inactive", "clear")):
            self.array(f"md{number}", state, A, C)
        last_write.stop_arrays_with([C])
        last_write.require_left_out([C])
        self.assertEqual(self.stopped, [])

    def test_md_does_not_start_arrays_read_only_everywhere(self):
        self.array("md120", "clean", A, C)
        self.array("md121", "clean", A, B)
        last_write.stop_arrays_with([C])
        self.assertEqual(self.stopped, ["/dev/md120"])

    def test_a_member_that_md_has_put_out_does_not_count(self):
        """The pool is mounted, md has put out a drive since, and assemble is called again."""
        self.array("md120", "clean", A, B, C, out=(C,))
        last_write.stop_arrays_with([C])
        last_write.require_left_out([C])
        self.assertEqual(self.stopped, [])
        with self.assertRaisesRegex(DoubtfulDisksError, r"^/dev/md120 runs with outdated slices \(/dev/loop1p3\)[.] Detach"):
            last_write.require_left_out([B, C])

    def test_an_array_that_goes_away_meanwhile_is_no_error(self):
        with mock.patch.object(storage, "running_arrays_holding", return_value=["/dev/md120"]):
            last_write.stop_arrays_with([C])
        self.assertEqual(self.stopped, [])

    def test_an_array_that_cannot_be_stopped_ends_the_start(self):
        self.array("md120", "read-auto", A, C)
        self.busy = ["/dev/md120"]
        with self.assertRaises(DoubtfulDisksError) as caught:
            last_write.stop_arrays_with([C])
        self.assertEqual(str(caught.exception), "/dev/md120 runs with outdated slices (/dev/loop2p3), and cannot be stopped: mdadm: Cannot get exclusive access")

    def test_an_array_that_has_an_old_slice_all_the_same_ends_the_start(self):
        self.array("md120", "read-auto", A, C, D)
        self.array("md121", "read-auto", A, B)
        self.array("md122", "read-auto", B, D)
        with self.assertRaises(DoubtfulDisksError) as caught:
            last_write.require_left_out([D, C])
        self.assertEqual(str(caught.exception), "/dev/md120 runs with outdated slices (/dev/loop2p3 and /dev/loop3p3); /dev/md122 runs with outdated slices "
                                                "(/dev/loop3p3). Detach the disks with these slices, and run assemble again")
        self.assertEqual(self.stopped, [])

    def test_the_zones_are_started_in_between(self):
        """Whatever finds or starts a zone's array sees none with an old slice, and none may have one afterwards."""
        self.array("md120", "read-auto", C)
        self.array("md121", "read-auto", A, B)
        zones = [{"zone_idx": idx, "members": []} for idx in (0, 1)]
        seen = []

        def boot(_state, zone, *_):
            seen.append((zone["zone_idx"], sorted(os.listdir(self.sysfs))))
            return f"/dev/md{120 + zone['zone_idx']}"
        for name, value in (("_locate_rebuilt_alias", lambda _state, zone, *_: seen.append(("alias", zone["zone_idx"], sorted(os.listdir(self.sysfs))))), ("_zone_boot_device", boot)):
            self.enterContext(mock.patch.object(ops, name, value))
        start = lambda: ops._boot_devices({"zones": zones, "drives": []}, [[A, C], [A, B]], [C], "/state", False, dirty.Start(False, {}, print, []), [])
        self.assertEqual(start(), (["/dev/md120", "/dev/md121"], {}))
        self.assertEqual(seen, [("alias", 0, ["md121"]), (0, ["md121"]), ("alias", 1, ["md121"]), (1, ["md121"])])
        self.assertEqual(self.stopped, ["/dev/md120"])
        with mock.patch.object(ops, "_opening_boot_devices", side_effect=lambda *_, **__: self.array("md120", "read-auto", C) or []), \
                self.assertRaisesRegex(DoubtfulDisksError, "^/dev/md120 runs with outdated slices .*loop2p3.*. Detach the disks "):
            start()

    def test_a_slice_that_was_taken_on_purpose_may_run(self):
        """An array that had failed is started again from the slices that were in service until then, and md would leave some of them out. On Debian 13
        (2026-12-25) assemble started such zones, and then refused the pool because of these slices."""
        start, others = dirty.Start(False, {}, print, []), []

        def boot(_state, _zone, *_):
            self.array("md120", "read-auto", A, B, C, *others)
            start.forced.append(({}, dict.fromkeys((A, B, C), b"as it was")))
            return "/dev/md120"
        self.enterContext(mock.patch.object(ops, "_locate_rebuilt_alias", return_value=None))
        self.enterContext(mock.patch.object(ops, "_zone_boot_device", side_effect=boot))
        run = lambda: ops._boot_devices({"zones": [{"zone_idx": 0, "members": []}], "drives": []}, [[A, B, C, D]], [C, D], "/state", False, start, [])
        self.assertEqual(run(), (["/dev/md120"], {}))
        shutil.rmtree(self.sysfs / "md120")
        others.append(D)
        with self.assertRaisesRegex(DoubtfulDisksError, r"^/dev/md120 runs with outdated slices \(/dev/loop3p3\)[.] Detach"):
            run()


class StartedEarlyTests(Arrays, Superblocks):
    """An array of A, B and C. When C appeared, udev had already started it with the other two."""

    def early(self, *rows, state="read-auto", members=(A, B), **heads):
        """The slices show these numbers and times. Whether the array was started too early, and whether that was looked up in them."""
        self.looks, self.heads = {path: [row] for path, row in zip((A, B, C), rows or [(20, NOW)] * 3)}, {globals()[name]: head for name, head in heads.items()}
        self.asked.clear()
        shutil.rmtree(self.sysfs / "md120", ignore_errors=True)
        self.array("md120", state, *members)
        return last_write.started_early("/dev/md120", [A, B, C]), bool(self.asked)

    def test_as_long_as_nothing_was_written_the_last_slice_is_as_good_as_the_others(self):
        for state in ("read-auto", "clean"):
            self.assertEqual(self.early(state=state), (True, True))
        self.assertEqual(self.early((20, NOW), (20, NOW), (19, NOW)), (True, True), "the power had failed between two of md's writes")

    def test_an_array_with_all_its_slices_costs_no_look_at_them(self):
        self.assertEqual(self.early(members=(A, B, C)), (False, False))
        self.assertEqual(self.early(members=(A, B, C, D)), (False, False))

    def test_nor_does_one_that_was_written_to(self):
        for state in ("active", "write-pending", "active-idle", "readonly", "inactive", "clear"):
            self.assertEqual(self.early(state=state), (False, False), state)
        self.assertFalse(last_write.started_early("/dev/md121", [A, B, C]), "it is gone")

    def test_after_a_pause_the_slices_tell(self):
        """The pool was used without C, and then unmounted. md can have taken the number back."""
        for number in (20, 21, 24):
            self.assertEqual(self.early((number, NOW), (number, NOW), (20, THEN), state="clean", A={"slots": "AA."}, B={"slots": "AA."}), (False, True), number)

    def test_a_slice_of_another_array_does_not_count(self):
        self.uuid[C] = "9:9:9:9"
        self.assertEqual(self.early(), (False, True))
        self.assertEqual(self.early(members=(D,)), (False, True))


class StartTests(unittest.TestCase):
    def test_a_pool_is_not_started_with_an_old_slice(self):
        state = {"pool": "tank", "zones": [{"zone_idx": 2, "members": []}], "drives": [], "mountpoint": "/mnt/tank"}
        for name, value in (("load_state", lambda *_: state), ("refresh_device_paths", lambda *_, **__: None), ("_zone_candidates", lambda *_: [[A, B, C]]), ("run_cmd", mock.Mock()),
                            ("refuse_old_slices", mock.Mock(side_effect=TranscendSysError("zone 2 is not started")))):
            self.enterContext(mock.patch.object(ops, name, value))
        rows = [{"path": A, "pkname": "/dev/loop0"}, {"path": "/dev/loop0"}]
        for where, name, value in ((ops.rebind, "adopt_copies", None), (ops.rebind, "_partition_inventory", rows), (ops.rebind, "look_alikes", {"d2": "It is a copy."}),
                                   (ops.rebind, "with_old_copies", [[A, B, C, D]]), (ops.old_arrays, "free_names", ["stopped old arrays"])):
            self.enterContext(mock.patch.object(where, name, return_value=value))
        boot = self.enterContext(mock.patch.object(ops, "_boot_devices"))
        with self.assertRaisesRegex(TranscendSysError, "^stopped old arrays; It is a copy; zone 2 is not started$"):
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.enterContext(TemporaryDirectory()), loop_only=False)
        boot.assert_not_called()
        ops.rebind.with_old_copies.assert_called_once_with(state, rows, [[A, B, C]])
        ops.refuse_old_slices.assert_called_once_with(state["zones"], [[A, B, C, D]], {A: "/dev/loop0", "/dev/loop0": None}, mock.ANY)
        self.assertIs(ops.refuse_old_slices.call_args.args[3].__func__, dirty.Start.agreed)
        ops.refuse_old_slices.side_effect, boot.side_effect = lambda *_: [C], TranscendSysError("the arrays are started")
        with self.assertRaisesRegex(TranscendSysError, "the arrays are started$"):
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.enterContext(TemporaryDirectory()), loop_only=False)
        self.assertEqual(boot.call_args.args[:3], (state, [[A, B, C]], [C]))
        with mock.patch.object(ops, "set_aside", return_value={os.path.realpath(B)}) as aside, self.assertRaisesRegex(TranscendSysError, "the arrays are started$"):
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.enterContext(TemporaryDirectory()), loop_only=False)
        self.assertEqual(aside.call_args.args[:2], (state, [[A, B, C, D]]))
        self.assertIs(aside.call_args.args[2].__func__, dirty.Start.decided)
        self.assertEqual((ops.refuse_old_slices.call_args.args[1], boot.call_args.args[2], boot.call_args.args[5].aside), ([[A, C, D]], [C, B], {B}),
                         "nothing asks about those that are set aside, and nothing uses them")
