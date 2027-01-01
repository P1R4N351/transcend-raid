"""A zone that starts from slices which md had put out long ago.

On Debian 13 (2026-12-25) md put the slices of one of two drives out of two zones, after errors, while the pool went on. After that the machine was started
with only this drive. All zones started. Two of them had an older state of the filesystem than the others, and the pool was mounted all the same."""
import os
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_dirty_start as dirty
import transcend_last_write as last_write
import transcend_rebind as rebind
import transcend_sys as storage
from test_dirty_start import policy_of
from transcend_sys import DoubtfulDisksError, TranscendSysError

MAGIC = b"_BHRfS_M"


def head(role, slots, events=30, level="raid1", uuid="u", **more):
    """The header of a slice. md knows each member by its slot, unless more has another number for it."""
    return {"uuid": uuid, "level": level, "width": len(slots), "events": events, "role": role, "slots": slots, "member": role,
            "members": {slot for slot, letter in enumerate(slots) if letter == "A"}, **more}


def as_they_are(heads):
    """In place of with_tables, which reads md's numbers from the disks: here the headers have them."""
    return {part: dict(row) for part, row in heads.items()}


class SavedStateTests(unittest.TestCase):
    def setUp(self):
        self.device = os.path.join(self.enterContext(TemporaryDirectory()), "array")

    def saved(self, *parts):
        """What is read from an array that has these bytes behind the fields that nobody asks for."""
        with open(self.device, "wb") as array:
            array.write(b"\xff" * (65536 + 64) + b"".join(parts))
        return last_write._saved_state(self.device)

    def test_it_is_the_number_behind_the_signature(self):
        self.assertEqual(self.saved(MAGIC, struct.pack("<Q", 0x1122334455667788), b"\xff" * 64), 0x1122334455667788)

    def test_in_a_slice_the_array_begins_later(self):
        with open(self.device, "wb") as part:
            part.write(b"\xff" * (1536 + 65536 + 64) + MAGIC + struct.pack("<Q", 41))
        self.assertEqual((last_write._saved_state(self.device, 1536), last_write._saved_state(self.device)), (41, None))

    def test_an_array_can_have_none(self):
        for parts in ((bytes(8), struct.pack("<Q", 7)), (MAGIC, bytes(7)), ()):
            self.assertIsNone(self.saved(*parts))
        self.assertIsNone(last_write._saved_state(self.device + "-gone"))


class OthersTests(unittest.TestCase):
    """The drives with which an array does not run, and that can have more than those with which it does. The array md0 runs with the slices of d0, d1 and so
    on. The other drives come behind them. None is a slice that cannot be read, or whose superblock shows no slot."""

    OLD, DOUBTFUL = "the disk in its place lacks what this drive had", "the serial number does not confirm the disk in its place"

    def check(self, enough, running, others, doubtful=(), passed=(), place=(), **more):
        rows = {f"/dev/md0-p{n}": row for n, row in enumerate([*running, *others])}
        with mock.patch.object(storage, "running_members", side_effect=lambda device: [f"{device}-p{n}" for n in range(len(running))]), \
                mock.patch.object(last_write, "header", side_effect=rows.get), mock.patch.object(last_write, "with_tables", side_effect=as_they_are), \
                mock.patch.object(last_write, "_doubtful", side_effect=lambda parts, drives, serials: sorted({drives[part] for part in parts} & serials)):
            found = last_write._others("/dev/md0", {path: f"d{n}" for n, path in enumerate(rows)}, set(doubtful), set(passed), set(place))
        here = {f"d{n}" for n in range(len(running))}
        self.assertEqual((found.here, found.doubtful, found.more), (here, here & set(doubtful), more))
        self.assertEqual(found.lacked(), [f"{did} ({why})" if why else did for did, why in more.items()] if enough else [])

    def test_a_drive_that_is_away_can_have_gone_on_with_a_mirror(self):
        """Also when it was no longer in service at the last write to the other one: the mirror can have been started from it alone later."""
        for slots in ("AA", "A."):
            self.check(True, [head(0, slots)], [None], d1="")
        self.check(True, [head(0, "A.")], [head(1, "AA", uuid="another array")], d1="")
        self.check(True, [head(0, "A..")], [None, None], d1="", d2="")

    def test_one_that_can_be_read_dropped_out_earlier(self):
        self.check(False, [head(0, "A.")], [head(1, "AA", 20)])
        self.check(False, [head(0, "AA"), head(1, "AA")], [])
        self.check(False, [head(0, "AAA", 29), head(1, ".A.")], [head(2, "AAA", 20)])

    def test_unless_the_disk_in_its_place_can_be_a_copy(self):
        self.check(True, [head(0, "A.")], [head(1, "AA", 20)], doubtful=["d0", "d1"], d1=self.DOUBTFUL)
        self.check(True, [head(0, "A.")], [None], doubtful=["d1"], d1="")

    def test_when_the_array_still_shows_it_in_service_it_is_an_old_copy(self):
        self.check(True, [head(0, "AA")], [head(1, "AA", 20)], d1=self.OLD)
        self.check(True, [head(0, "AAA", 29), head(1, ".AA")], [head(2, "AAA", 28)], d2=self.OLD)
        self.check(False, [head(0, "AA")], [head(1, "AA", 29)])  # it left at the last write

    def test_not_when_another_drive_has_its_slot(self):
        """md knows that one by another number. It can be away as well. When a member has been removed from the array, its number is given again."""
        seen = {"members": {0, 2}}
        for number in (1, 2):
            self.check(False, [head(0, "AA", **seen), head(1, "AA", member=2, **seen)], [head(1, "AA", 20, member=number)])
        self.check(True, [head(0, "AA", **seen)], [head(1, "AA", 20), None], place=["d1", "d2"], d2="")
        self.check(True, [head(0, "AA", **seen)], [head(1, "AA", 20), head(1, "AA", 20, member=2, **seen)], place=["d1", "d2"], d2=self.OLD)

    def test_a_parity_array_needs_enough_of_them(self):
        five, six = ({"level": level} for level in ("raid5", "raid6"))
        self.check(False, [head(n, "AAA", **five) for n in (0, 1)], [None], d2="")
        self.check(True, [head(n, "AAAA", **six) for n in (0, 1)], [None, None], d2="", d3="")
        self.check(True, [head(n, "AAA.", **six) for n in (0, 1)], [head(2, "AAA.", 20, **six), None], d2=self.OLD, d3="")
        self.check(False, [head(n, "AAA..", **six) for n in (0, 1, 2)], [None, None], d3="", d4="")

    def test_a_drive_whose_place_another_one_has_got_can_have_nothing(self):
        self.check(False, [head(0, "A.")], [None], passed=["d1"])
        self.check(True, [head(0, "A.")], [None, None], passed=["d1"], d2="")
        self.check(False, [head(0, "AA")], [head(1, "AA", 20)], passed=["d1"])

    def test_drives_that_had_the_same_place_count_once(self):
        """After an unfinished replace both can have what is missing. But no array ran with the two of them."""
        six = {"level": "raid6"}
        two = [head(n, "AAAA", **six) for n in (0, 1)]
        self.check(False, two, [None, None], place=["d2", "d3"], d2="", d3="")
        self.check(True, two, [None, None, None], place=["d2", "d3"], d2="", d3="", d4="")
        self.check(False, two, [None, None, None], place=["d2", "d3", "d4"], d2="", d3="", d4="")
        self.check(True, two, [None, None], place=["d1", "d2"], d2="", d3="")
        self.check(True, [head(0, "AA")], [None, None], place=["d1", "d2"], d1="", d2="")

    def test_a_member_that_runs_is_not_away(self):
        self.check(False, [None, head(1, "AA")], [])
        self.check(True, [None, head(1, "AAA")], [None], d2="")
        self.check(False, [None], [None], doubtful=["d0", "d1"])


class OldZonesTests(unittest.TestCase):
    """The pool of drives d1 and d2, with d1 attached and d2 away, unless others says something else. Btrfs saved these states on its zones."""

    COPY = "d1 itself (the serial number does not confirm the disk in its place)"

    def old(self, *states, others=None, runs=None, saved="WD-1", other="WD-2", unreadable=(), slices=None, level=1):
        """others has the superblocks of d2's slices by zone, and runs the drives whose slices are in use in place of d1's. d1's slices in the zones in
        unreadable cannot be read, and are not there at all. slices has the states of the filesystem in slices, whose arrays begin at 1 MiB."""
        page = bytearray(4096)
        page[dirty.LEVEL], page[dirty.DATA] = level.to_bytes(4, "little"), (2048).to_bytes(8, "little")
        saved_in = lambda device, start=0: {part: (1 << 20, state) for part, state in (slices or {}).items()}.get(device, (0, self.states.get(device)))
        self.states = {f"/dev/md{idx}": state for idx, state in enumerate(states)}
        rows = [row for n in (1, 2) for row in [{"path": f"/dev/loop{n}", "type": "disk", "serial": f"WD-{n}"}, *(
            {"path": f"/dev/loop{n}p{idx}", "pkname": f"/dev/loop{n}"} for idx in range(len(states)))]]
        heads = {f"/dev/loop1p{idx}": head(1, ".A") for idx in range(len(states))} | {f"/dev/loop2p{idx}": row for idx, row in (others or {}).items()}
        heads |= {f"/dev/loop1p{idx}": None if idx in unreadable else head(1, "AA", 20) for idx in runs or {}}
        rows = [row for row in rows if row["path"] not in {f"/dev/loop1p{idx}" for idx in unreadable}]
        zones = [{"zone_idx": idx, "members": [{"drive_id": f"d{n}", "part_path": f"/dev/loop{n}p{idx}"} for n in (2, 1)]} for idx in range(len(states))]
        with mock.patch.object(last_write, "_saved_state", side_effect=lambda device, start=0: saved_in(device)[1] if saved_in(device)[0] == start else 10 ** 6), \
                mock.patch.object(last_write, "header", side_effect=heads.get) as self.read, \
                mock.patch.object(last_write, "with_tables", side_effect=as_they_are), \
                mock.patch.object(last_write, "_superblocks", side_effect=lambda parts: {part: bytes(page) for part in parts if part in (slices or {})}), \
                mock.patch.object(storage, "running_members", side_effect=lambda device: [f"/dev/loop{(runs or {}).get(int(device[-1]), 1)}p{device[-1]}"]), \
                mock.patch.object(rebind, "_partition_inventory", return_value=rows):
            return last_write.old_zones({"zones": zones}, {idx: f"/dev/md{idx}" for idx in range(len(states)) if idx != 3}, {"d1": saved, "d2": other})

    def test_a_zone_that_is_two_states_behind_is_old(self):
        self.assertEqual(self.old(12, 10, 12), {"d2": [1]})
        self.assertEqual(self.old(12, 10, 3), {"d2": [1, 2]})

    def test_a_drive_whose_place_another_one_has_got_is_not_asked_for(self):
        with mock.patch.object(last_write, "superseded", side_effect=lambda _state, zone: {"d2"} if zone["zone_idx"] == 1 else set()):
            self.assertEqual(self.old(12, 10, 3), {"d2": [2]})

    def test_one_state_can_be_lost_in_a_power_failure(self):
        self.assertEqual(self.old(12, 11, 12), {})
        self.assertEqual(self.old(12, 12, 12), {})
        self.read.assert_not_called()

    def test_with_all_its_drives_it_has_all_there_is(self):
        """The zone was no longer written to after errors, and Btrfs went on without it."""
        self.assertEqual(self.old(12, 10, 12, others={1: head(0, "AA", 20)}), {})

    def test_unless_its_disk_can_be_an_old_copy(self):
        """The pool went on in this zone with d1 alone. Then an old copy of d1 took its place."""
        there = {idx: head(0, "AA", 20) for idx in range(3)}
        for saved in ("WD-9", None):
            self.assertEqual(self.old(12, 10, 3, others=there, saved=saved), {self.COPY: [1, 2]})
            self.assertEqual(self.old(12, 11, 12, others=there, saved=saved), {})
            self.assertEqual(self.old(12, 10, 12, saved=saved), {"d2": [1]}, "the drive that is away counts first")
        self.assertEqual(self.old(12, 10, 12, others=there, other="WD-9"), {"d2 (the serial number does not confirm the disk in its place)": [1]})

    def test_another_zone_can_show_that_the_disk_is_an_old_copy(self):
        """An old copy that shows the same serial number, such as a virtual disk that was put back to a snapshot. Zone 0 runs with the slice of d2, and still
        shows d1 in service. But the slice of d1 is older."""
        others = {0: head(0, "AA"), 1: head(0, "AA", 20), 2: head(0, "AA", 20)}
        copy = "d1 itself (in another zone, the disk in its place lacks what this drive had)"
        self.assertEqual(self.old(12, 10, 12, others=others, runs={0: 2}), {copy: [1]})
        self.assertEqual(self.old(12, 11, 12, others=others, runs={0: 2}), {})
        self.assertEqual(self.old(12, 10, 12, others=others, runs={0: 2, 1: 2}), {}, "this zone does not run with that disk")
        self.assertEqual(self.old(12, 10, 12, others=others, runs={0: 2}, unreadable=[0]), {}, "a slice that cannot be read shows nothing about the disk")

    def test_the_slice_with_the_newest_state_is_not_on_an_old_copy(self):
        """The pool went on with d1 alone. Then md started zone 1 from the slice of d2 and what was left of a disk that had been given up, and counted on. So
        d1 looks like an old copy. What it has shows that it is none, and that nothing is missing."""
        zone = {"others": {1: head(0, "AA")}, "runs": {1: 2}}
        for state in (12, 11, 13):
            with self.assertRaises(DoubtfulDisksError) as caught:
                self.old(12, 10, 12, **zone, slices={"/dev/loop1p1": state})
            self.assertEqual(str(caught.exception), "zone 1 is older than the rest of the pool. What was written there since is on d1, but md went on with the older "
                                                    "state on d2. Detach d2 and run assemble again")
        copy = {"d1 (the disk in its place lacks what this drive had)": [1]}
        for more in ({"slices": {"/dev/loop1p1": 10}}, {"slices": {"/dev/loop1p1": None}}, {}, {"slices": {"/dev/loop1p1": 12}, "level": 5}):
            self.assertEqual(self.old(12, 10, 12, **zone, **more), copy, more)
        self.assertEqual(self.old(12, 11, 12, **zone, slices={"/dev/loop1p1": 12}), {}, "a power failure")
        self.assertEqual(self.old(12, 10, 12, others={1: head(0, "AA", uuid="another array")}, slices={"/dev/loop2p1": 12}), {"d2": [1]})
        self.assertEqual(self.old(12, 10, 12, others={0: head(0, "AA")}, runs={0: 2}, slices={"/dev/loop1p0": 12}), {"d2": [1]}, "zone 0 is not older")

    def test_nothing_is_known_about_a_slice_that_no_drive_has(self):
        there = {idx: head(0, "AA", 20) for idx in range(3)}
        self.assertEqual(self.old(12, 10, 12, others=there, runs={1: 3}), {"/dev/loop3p1 itself (the serial number does not confirm the disk in its place)": [1]})

    def test_an_array_without_the_filesystem_is_not_judged(self):
        self.assertEqual(self.old(12, None, 12), {})
        self.assertEqual(self.old(None, None), {})
        self.assertEqual(self.old(12, 12, 12, 5), {}, "nor is a zone without an array")

    def test_every_drive_that_can_have_the_rest_is_named(self):
        members = [{"drive_id": f"d{n}", "part_path": f"/dev/loop{n}p7"} for n in (4, 1, 3, 2)]
        heads = {f"/dev/loop{n}p7": head(n - 1, "AAAA", level="raid6") for n in (1, 2)}
        with mock.patch.object(last_write, "_saved_state", side_effect={"a": 1, "b": 9}.get), mock.patch.object(last_write, "header", side_effect=heads.get), \
                mock.patch.object(storage, "running_members", return_value=["/dev/loop1p7", "/dev/loop2p7"]), \
                mock.patch.object(last_write, "with_tables", side_effect=as_they_are), \
                mock.patch.object(rebind, "_partition_inventory", return_value=[]):
            zones = [{"zone_idx": idx, "members": members} for idx in (7, 8)]
            self.assertEqual(last_write.old_zones({"zones": zones}, {7: "a", 8: "b"}, {}), {"d3 and d4": [7]})


class AcceptTests(unittest.TestCase):
    """What the start does about such zones, and about those that run only with drives that the pool was used without. state is the pool's state, and saved
    what was saved of it on the way."""

    BEHIND = {"d2": [4, 1], "d3 and d4": [0]}
    ALONE = {("d1", "d2", "2026-12-23 14:39 UTC"): [5], ("d1 and d5", "d2 and d4", "2026-12-23 14:40 UTC"): [3, 2]}
    OLDER = "older than the rest of the pool. What was written there since can be on "
    REFUSAL = (f"zones 1 and 4 are {OLDER}d2; zone 0 is {OLDER}d3 and d4; zone 5 runs only with d1, and the pool was used without it. What was written there after "
               "2026-12-23 14:39 UTC is on d2; zones 2 and 3 run only with d1 and d5, and the pool was used without them. What was written there after 2026-12-23 14:40 UTC "
               "is on d2 and d4. Attach what is missing and run assemble again. If that is not possible, run assemble with --without-missing. What was written there since "
               "is lost then")

    def setUp(self):
        self.state, self.saved = {}, []

    def policy(self, without_missing=False):
        return policy_of(without_missing, self.state, lambda parts: self.saved.append(parts) or self.state.update(parts))

    def refused(self, behind, alone, without_missing=False):
        """The error. What it names is saved, and no zone is used."""
        policy = self.policy(without_missing)
        with self.assertRaises(DoubtfulDisksError) as caught, policy.asking():
            policy.accept(behind, alone)
        self.assertEqual((sorted(self.state["asked"]), policy.behind, policy.alone, self.state.get("scrub_due")),
                         (sorted(str(idx) for zones in [*behind.values(), *alone.values()] for idx in zones), {}, {}, None))
        return str(caught.exception)

    def test_without_such_a_zone_nothing_happens(self):
        policy = self.policy()
        policy.accept({}, {})
        self.assertEqual((policy.behind, policy.alone, policy.named, policy.warnings(), self.saved), ({}, {}, {}, [], []))

    def test_the_drives_with_the_newer_slices_are_asked_for(self):
        for _ in range(2):  # only the option means yes
            self.assertEqual(self.refused(self.BEHIND, self.ALONE), self.REFUSAL)
        self.assertEqual(self.state["asked"]["4"], [f"zone 4 is {self.OLDER}d2"], "every zone by itself")

    def test_when_the_user_says_so_the_zones_are_used(self):
        """Those that are older than the rest are marked for a scrub. When all of them are equally old, they fit together."""
        self.refused(self.BEHIND, self.ALONE)
        policy = self.policy(True)
        policy.accept(self.BEHIND, self.ALONE)
        self.assertEqual(self.state["scrub_due"], [0, 1, 4])
        lost = "What was written there since is lost: run scrub, which finds the damaged files"
        self.assertEqual(policy.warnings(), [
            f"zones 1 and 4 are older than the rest of the pool, and started without d2. {lost}", f"zone 0 is older than the rest of the pool, and started without d3 and d4. {lost}",
            "zone 5 runs only with d1, and the pool was used without it. What was written there after 2026-12-23 14:39 UTC is on d2, and is not in use",
            "zones 2 and 3 run only with d1 and d5, and the pool was used without them. What was written there after 2026-12-23 14:40 UTC is on d2 and d4, and is not in use"])

    def test_the_user_must_know_of_all_of_them(self):
        """Zones 1 and 4 had been named. Now others had failed and were started by force, and only beside them zone 0 looks old."""
        for behind, alone in (({}, {}), ({"d2": [1, 4]}, self.ALONE), ({"d2": [0, 1, 4]}, self.ALONE), (self.BEHIND, {("d1", "d2", "2026-12-23 14:38 UTC"): [2, 3, 5]})):
            self.state.clear()
            if behind:
                self.refused(behind, alone)
            self.assertEqual(self.refused(self.BEHIND, self.ALONE, True), f"{self.REFUSAL}. {dirty.NEW_REASON}")
            self.policy(True).accept(self.BEHIND, self.ALONE)
            self.state.pop("scrub_due")
            self.policy(True).accept({"d2": [1]}, {})  # and all the others have come back

    def test_that_ends_when_the_pool_runs(self):
        self.refused(self.BEHIND, self.ALONE)
        policy = self.policy(True)
        policy.accept(self.BEHIND, self.ALONE)
        policy.remember()
        self.assertNotIn("asked", self.state)
        policy.remember()

    def test_when_the_pool_does_not_start_after_all_the_drives_are_named_again(self):
        alone = {("d1", "d2", "2026-12-23 14:39 UTC"): [5]}
        self.refused({"d2": [4, 1]}, alone)
        policy = self.policy(True)
        policy.accept({"d2": [4, 1]}, alone)
        self.assertEqual(str(policy.refusal(TranscendSysError("could not mount"), ["a note"])),
                         f"zones 1 and 4 are {self.OLDER}d2; zone 5 runs only with d1, and the pool was used without it. What was written there after "
                         "2026-12-23 14:39 UTC is on d2; a note; could not mount")


if __name__ == "__main__":
    unittest.main()
