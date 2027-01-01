"""A replace or add that was interrupted, and that md went on with by itself.

`replace` gives md the slice of the new disk, and the zone lists it in the pool's file when md has filled it. That can take days. When the command is killed or
the machine restarts meanwhile, md fills it all the same. The new disk is in service then, and the replaced drive is not, but the file still lists that one.
In a simulation (2026-12-26) whoever asked the list was wrong. A pool started with the replaced drive alone, with its data of 20 days ago, without a question.
A question named a drive that is gone for good. The health check did not note that the new disk had dropped out. And status took the pool's own array, which ran
with the new disk alone, for one of another pool."""
import os
from pathlib import Path
import unittest
from unittest import mock

import transcend_dirty_start as dirty
import transcend_last_write as last_write
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_rebuild_alias as alias
import transcend_replace_journal as replacing
import transcend_service_record as service
import transcend_sys as storage
from test_dirty_start import numbered, policy_of
from test_look_alike import EARLIER, OLD, BenchCase, saved as a_pool
from test_names_taken import CommandCase, md
from test_old_zones import as_they_are
from test_undone_start import SliceCase, block
from transcend_sys import TranscendSysError


def slices(*drives, part=1):
    return [{"drive_id": did, "part_num": part, "part_path": f"/dev/{did}p{part}"} for did in drives]


def pool(*listed, disks=("d3",), which="pending_replace", **journal):
    """Zone 0 lists these drives, d0 to d2 as a rule. md has got a slice of d3 to take the place of d1, or that of a disk that came after d3."""
    drives = [{"drive_id": did, "partitions": [{"part_num": n, "part_path": f"/dev/{did}p{n}"} for n in (1, 2)]} for did in ("d0", "d1", "d2", *disks)]
    steps = [{"kind": "slot", "zone_idx": 0, "part_num": 1}, {"kind": "slot", "zone_idx": 1, "part_num": 2}]
    return {"pool": "tank", "drives": drives, "zones": [{"zone_idx": 0, "md_path": "/dev/md/tank_z0", "members": slices(*listed or ("d0", "d1", "d2"))}],
            which: {"old_id": "d1", "new_id": (disks or ("d3",))[-1], "previous_ids": [*disks[:-1]], "done": [], "steps": steps, **journal}}


def names(members):
    return [member["drive_id"] for member in members]


class JoiningTests(unittest.TestCase):
    """Which slices an unfinished replace or add has for a zone."""

    def joined(self, state, idx=0):
        zone = state["zones"][idx]
        return replacing.with_joining(state, zone), zone

    def test_that_of_the_new_disk_belongs_to_the_zone_too(self):
        found, zone = self.joined(pool())
        self.assertEqual(found, dict(zone, members=[*zone["members"], *slices("d3")]))
        self.assertEqual(names(zone["members"]), ["d0", "d1", "d2"], "the steps of the command still go by the list")

    def test_so_do_those_of_the_disks_that_the_command_had_before(self):
        self.assertEqual(names(self.joined(pool(disks=("d3", "d4")))[0]["members"]), ["d0", "d1", "d2", "d3", "d4"])
        self.assertEqual(names(self.joined(pool("d0", "d3", "d2", disks=("d3", "d4")))[0]["members"]), ["d0", "d3", "d2", "d4"], "one that is listed is not there twice")

    def test_every_zone_gets_the_slice_that_was_meant_for_it(self):
        state = pool()
        state["zones"].append({"zone_idx": 1, "members": slices("d1", "d2", part=2)})
        self.assertEqual(self.joined(state, 1)[0]["members"], slices("d1", "d2", "d3", part=2))

    def test_an_add_has_no_replaced_drive(self):
        state = pool(which="pending_add", old_id=None)
        self.assertEqual(names(self.joined(state)[0]["members"]), ["d0", "d1", "d2", "d3"])
        self.assertEqual(names(replacing.rivals(state, state["zones"][0])), ["d3"])

    def test_a_zone_that_was_opened_gets_that_of_the_next_disk(self):
        """All slices come at once when the zone is opened. When the command goes on with another disk, that one takes a place in the zone over, as in any other."""
        opens = [{"kind": "unlock", "zone_idx": 0, "part_num": 1}]
        state = pool("d0", "d3", disks=("d3", "d4"), steps=opens)
        self.assertEqual(names(self.joined(state)[0]["members"]), ["d0", "d3", "d4"])
        self.assertEqual(names(replacing.rivals(state, state["zones"][0])), ["d4", "d3"])
        zone = state["zones"].pop()
        self.assertEqual((replacing.with_joining(state, zone), replacing.rivals(state, zone)), (zone, []), "it is not there yet")

    def test_there_are_none_once_the_zone_lists_them(self):
        for case, state in {"no command": {**pool(), "pending_replace": None}, "the step is done": pool(done=[0]),
                            "no step for the zone": pool(steps=[]), "the new disk has no partitions yet": pool(disks=())}.items():
            with self.subTest(case=case):
                found, zone = self.joined(state)
                self.assertEqual((names(found["members"]), names(replacing.rivals(state, zone))), (["d0", "d1", "d2"], ["d1"] if "new disk" in case else []))

    def test_those_for_one_place_come_in_the_order_in_which_they_can_have_got_it(self):
        state = pool(disks=("d3", "d4", "d5"))
        self.assertEqual(replacing.rivals(state, state["zones"][0]), slices("d5", "d4", "d3", "d1"))
        state = pool("d0", "d4", "d2", disks=("d3", "d4", "d5"))
        self.assertEqual(names(replacing.rivals(state, state["zones"][0])), ["d5", "d4", "d3"], "d4 took the place over from d1, which the zone lists no more")


class FilledTests(SliceCase):
    """Whether a slice has the data of its array, as its superblock tells it."""

    def filled(self, features=0, **fields):
        page = bytearray(block(0, **fields))
        page[8] = features
        self.put(0, bytes(page))
        return dirty.filled(self.slices[0])

    def test_it_is_when_md_has_nothing_left_to_do(self):
        """Bit 0 is for a bitmap, 1 for a slice that md is still filling, and 4 for one that is filled in exchange for another one. md leaves that one there for
        a moment when it has ended."""
        for features, expected in ((0, True), (1, True), (2, False), (3, False), (16, True), (17, True), (18, False), (19, False)):
            with self.subTest(features=features):
                self.assertIs(self.filled(features), expected)

    def test_a_spare_and_a_partition_of_no_array_never_had_any(self):
        self.assertIs(self.filled(out=(0,)), False)
        self.assertIs(self.filled(out=(1,)), True)
        self.assertIs(self.filled(magic=bytes(4)), False)

    def test_of_one_that_cannot_be_read_nothing_is_known(self):
        os.unlink(self.slices[0])
        self.assertIsNone(dirty.filled(self.slices[0]))


class FilledCase(unittest.TestCase):
    """The slices that are attached, and whether they are filled. The others are away."""

    def setUp(self):
        self.there, self.read = {}, []
        self.enterContext(mock.patch.object(dirty, "filled", side_effect=lambda path: self.read.append(path) or self.there.get(path)))

    def attach(self, **there):
        self.there = {f"/dev/{did}p1": filled for did, filled in there.items()}


class SupersededTests(FilledCase):
    """Which of the slices for one place cannot have the newest data."""

    def passed(self, *record, disks=("d3",), **there):
        self.attach(**there)
        state = pool(disks=disks)
        state["out_of_service"] = {"0": dict.fromkeys(record, 7)}
        return dirty.superseded(state, state["zones"][0])

    def test_a_new_disk_that_is_not_filled_has_nothing_and_from_then_on_the_replaced_drive_gets_nothing(self):
        self.assertEqual(self.passed(d1=True, d3=False), {"d3"})
        self.assertEqual(self.passed(d3=False), {"d3"})
        self.assertEqual((self.passed(d1=True, d3=True), self.passed(d3=True)), ({"d1"}, {"d1"}))

    def test_while_the_new_disk_is_away_it_can_be_either(self):
        self.assertEqual((self.passed(d1=True), self.passed()), (set(), set()))

    def test_the_pool_went_on_without_the_one_that_is_on_record(self):
        self.assertEqual((self.passed("d1", d1=True), self.passed("d1")), ({"d1"}, {"d1"}))
        self.assertEqual((self.passed("d3", d1=True), self.passed("d3")), ({"d3"}, {"d3"}))

    def test_when_all_are_on_record_that_tells_nothing(self):
        self.assertEqual(self.passed("d1", "d3", d1=True), set())
        self.assertEqual(self.passed("d1", "d3", d1=True, d3=True), {"d1"})
        self.assertEqual(self.passed("d1", "d3", d3=False), {"d3"})

    def test_the_disks_that_the_command_had_before_come_in_between(self):
        self.assertEqual(self.passed(disks=("d3", "d4"), d4=False, d3=True, d1=True), {"d4", "d1"})
        self.assertEqual(self.passed(disks=("d3", "d4"), d3=True, d1=True), {"d1"})
        self.assertEqual(self.passed(disks=("d3", "d4"), d4=True), {"d3", "d1"})
        self.assertEqual(self.passed(disks=("d3", "d4"), d4=False), {"d4"})
        self.assertEqual(self.passed("d3", disks=("d3", "d4"), d4=False), {"d4", "d3"})

    def test_without_such_a_command_no_slice_is_read(self):
        state = {**pool(), "pending_replace": None}
        self.assertEqual((dirty.superseded(state, state["zones"][0]), self.read), (set(), []))


class OutdoneTests(FilledCase):
    """Which slices are of no use when an array has to be started by force, because a later drive has had their place."""

    def old(self, disks=("d3",), slots=("d1", "d3", "d4"), **written):
        """written has for each drive that is attached the time and the number of md's last write. md has filled those in slots."""
        self.attach(**{did: did in slots for did in written})
        state = pool(disks=disks)
        blocks = {f"/dev/{did}p1": block(int(did[1]), written=at, events=number) for did, (at, number) in written.items()}
        return sorted(path[5:7] for path in dirty._outdone(state, state["zones"][0], blocks))

    def test_that_of_the_replaced_drive_once_md_has_filled_the_new_one(self):
        self.assertEqual(self.old(d0=(90, 5), d1=(50, 20), d3=(80, 25)), ["d1"])
        self.assertEqual(self.old(d1=(50, 20), d3=(80, 25), slots=["d1"]), [], "md was still filling it, so the zone needs the other one")

    def test_not_when_the_zone_went_on_with_the_earlier_one(self):
        """It was started by force from the replaced drive, when the new disk was away. md's number began again with that of an earlier time."""
        self.assertEqual(self.old(d1=(80, 21), d3=(50, 25)), [])

    def test_within_a_second_the_number_tells(self):
        self.assertEqual((self.old(d1=(50, 20), d3=(50, 21)), self.old(d1=(50, 20), d3=(50, 20)), self.old(d1=(50, 21), d3=(50, 20))), (["d1"], ["d1"], []))

    def test_the_disks_that_the_command_had_before_too(self):
        two = {"disks": ("d3", "d4")}
        self.assertEqual(self.old(**two, d1=(40, 1), d3=(60, 2), d4=(80, 3)), ["d1", "d3"])
        self.assertEqual(self.old(**two, d1=(40, 1), d3=(60, 2)), ["d1"], "d4 is away")
        self.assertEqual(self.old(**two, d1=(40, 1), d3=(60, 2), d4=(80, 3), slots=("d1", "d3")), ["d1"], "d4 has not got everything yet")
        self.assertEqual(self.old(**two, d1=(70, 1), d3=(60, 2), d4=(80, 3)), ["d1", "d3"])

    def test_a_disk_whose_slice_is_not_there_changes_nothing(self):
        self.assertEqual((self.old(d1=(50, 20)), self.old(d3=(50, 20)), self.old()), ([], [], []))
        self.assertEqual(self.read, ["/dev/d1p1", "/dev/d3p1"], "only slices of the array are looked at")


class RecordTests(FilledCase):
    """What the health check notes of the zone while the pool runs. It is noon, which is 12."""

    def noted(self, degraded, *active, saved=None, **there):
        self.attach(**there)
        state = {**pool(), **({} if saved is None else {"out_of_service": {"0": saved}})}
        view = {"zone_idx": 0, "real_dev": "/dev/md9", "degraded": degraded}
        found = service.record(state, [view], lambda device: {f"/dev/{did}p1" for did in active} if device == "/dev/md9" else None, 12)
        return found.get("out_of_service", {}).get("0", {})

    def test_the_replaced_drive_from_the_moment_when_md_has_filled_the_new_disk(self):
        """The array has all its members then. That made the health check believe that no drive was out."""
        self.assertEqual(self.noted(0, "d0", "d2", "d3", d3=True), {"d1": 12})
        self.assertEqual(self.noted(0, "d0", "d2", "d3", saved={"d1": 7}, d3=True), {"d1": 7})

    def test_while_md_fills_it_the_replaced_drive_is_out_or_still_in(self):
        self.assertEqual(self.noted(1, "d0", "d2", "d3", d3=False), {"d1": 12})
        self.assertEqual(self.noted(0, "d0", "d1", "d2", "d3", d3=False), {}, "it is exchanged for a drive that still works")

    def test_the_new_disk_when_it_drops_out_unless_it_was_never_filled(self):
        self.assertEqual(self.noted(1, "d0", "d2", d3=True), {"d1": 12, "d3": 12})
        self.assertEqual(self.noted(1, "d0", "d2"), {"d1": 12, "d3": 12}, "when it cannot be read it can have been")
        self.assertEqual(self.noted(1, "d0", "d2", d3=False), {"d1": 12})
        self.assertEqual(self.noted(1, "d3", d0=False, d1=False, d3=True), {"d0": 12, "d1": 12, "d2": 12}, "nobody asks that of a drive that the zone lists")

    def test_an_array_that_tells_nothing_keeps_the_record(self):
        self.assertEqual((self.noted(0, saved={"d3": 7}), self.noted(1, saved={"d3": 7}), self.noted(-1, saved={"d3": 7})), ({"d3": 7},) * 3)

    def test_once_the_command_has_ended_the_replaced_drive_goes_off(self):
        state = {**pool("d0", "d3", "d2", done=[0]), "out_of_service": {"0": {"d1": 7}}}
        self.assertEqual(service.record(state, [{"zone_idx": 0, "real_dev": "/dev/md9", "degraded": 0}], lambda _: set(), 12), {"out_of_service": {}})


class OnlyOldTests(FilledCase):
    """The array of the zone runs only with drives that are on record."""

    def found(self, running, *record, **there):
        """What it says of the array: with which drives it runs, and on which the rest can be."""
        self.attach(**there)
        state = {**pool(), "out_of_service": {"0": dict.fromkeys(record, 7200)}}
        with mock.patch.object(last_write, "last_write", return_value=("uuid", "30", "3600")), \
                mock.patch.object(storage, "members_in_service", return_value={f"{did}p1" for did in running}):
            return [key[:2] for key in last_write.only_with_old(state, {0: "/dev/md9"})]

    def test_the_replaced_drive_alone(self):
        """The pool had gone on with the new disk for 20 days, and came up with what was on this drive. Nobody asked."""
        self.assertEqual(self.found(["d1"], "d1", d1=True), [("d1", "d0 and d2 and d3")])

    def test_the_new_disk_when_it_had_dropped_out(self):
        self.assertEqual(self.found(["d3"], "d1", "d3", d3=True), [("d3", "d0 and d2")])
        self.assertEqual(self.found(["d3"], "d0", "d1", "d2", d3=True), [], "it went on by itself")

    def test_only_those_are_named_that_can_have_the_rest(self):
        self.assertEqual(self.found(["d0"], "d0", d3=True), [("d0", "d2 and d3")])
        self.assertEqual(self.found(["d0"], "d0", d3=False), [("d0", "d1 and d2")])
        self.assertEqual(self.found(["d0"], "d0"), [("d0", "d1 and d2 and d3")])
        self.assertEqual(self.found(["d0"], "d0", "d1", "d2", d3=False), [("d0", "d3")], "a zone that the pool was used without needs a question, whoever has the rest")


class SetAsideTests(FilledCase):
    """The slices of a zone at a start, and which of them are not to be used, because the pool ran without them."""

    def aside(self, record, level="raid5", width=3, **found):
        """found has for each drive that is attached the number and the minute of md's last write, and the numbers of the members that its superblock shows in service.
        md knows each drive by the number in its name, and d3 has the slot of d1. md has filled all of them."""
        self.attach(**dict.fromkeys(found, True))
        heads, writes, blocks, self.asked = {}, {}, {}, []
        for did, (number, moment, members) in found.items():
            path, slots = f"/dev/{did}p1", {1 if member == "3" else int(member) for member in members}
            writes[path], blocks[path] = ("uuid", str(number), str(60 * moment)), numbered(int(did[1]), {*map(int, members)})
            heads[path] = {"uuid": "uuid", "level": level, "width": width, "dirty": False, "events": number, "time": f"minute {moment}", "role": 1 if did == "d3" else int(did[1]),
                           "slots": "".join("A" if slot in slots else "." for slot in range(width)), "rebuilding": False, "reshaping": False}
        state = {**pool(), "out_of_service": {"0": dict.fromkeys(record, 7)}}
        with mock.patch.object(last_write, "header", side_effect=heads.get), mock.patch.object(last_write, "last_write", side_effect=writes.get), \
                mock.patch.object(dirty, "_superblocks", side_effect=lambda paths: {path: blocks[path] for path in paths}):
            out = last_write.set_aside(state, [[*heads]], lambda idx, which, what: self.asked.append((which, what)) or True)
        return sorted(path[5:7] for path in out)

    def test_the_replaced_drive_makes_no_second_state(self):
        """d3 took the place of d1. Then d2 dropped out, and md wrote a lower number to the others since. d2 and what is left of d1 look like enough for the zone, but it
        never ran with these two alone."""
        found = {"d0": (40, 90, "03"), "d3": (40, 90, "03"), "d2": (41, 60, "032"), "d1": (20, 10, "012")}
        self.assertEqual((self.aside(["d1", "d2"], **found), self.asked), (["d1", "d2"], []))

    def test_the_slot_of_the_replaced_drive_is_in_service_but_not_that_drive(self):
        """Its number is the higher one: md would have gone on with it. md knows the members by their numbers, and the pool's file is right about d1."""
        found = {"d0": (40, 90, "03"), "d1": (41, 10, "01")}
        self.assertEqual((self.aside(["d1"], level="raid1", width=2, **found), self.asked), (["d1"], []))
        found["d0"] = 40, 90, "01"
        self.assertEqual((self.aside(["d1"], level="raid1", width=2, **found), self.asked), ([], []), "here it was given back since")
        found = {"d0": (40, 90, "01"), "d1": (40, 90, "01"), "d3": (41, 10, "03")}
        self.assertEqual((self.aside(["d3"], level="raid1", width=2, **found), self.asked), (["d3"], []), "and here the new disk was put out, and d1 went on")

    def test_what_cannot_be_used_is_not_named_in_the_question(self):
        """d2 is enough for the zone, so there are two states."""
        found = {"d0": (40, 90, "0"), "d2": (41, 60, "032"), "d1": (42, 95, "012"), "d3": (39, 50, "032")}
        self.assertEqual(self.aside(["d1", "d2", "d3"], level="raid1", **found), ["d1", "d2", "d3"])
        (which, said), = self.asked
        self.assertEqual(which, [["d2", 3600], ["d3", 3000]])
        self.assertRegex(said, "with d0, where md wrote last at 1970-01-01 01:30 UTC, or with d2 and d3, where it did so at 1970-01-01 01:00 UTC[.] The pool's file says that the pool ran "
                               "without d2 and d3[.] To go on")


class BootTests(FilledCase):
    def test_each_start_checks_the_zones_with_the_pools_file(self):
        """They are compared with each other, and with the record."""
        state, start = pool(), policy_of()
        for name, answer in (("_locate_rebuilt_alias", None), ("_zone_boot_device", "/dev/md9"), ("stop_arrays_with", None), ("require_left_out", None),
                             ("_opening_boot_devices", []), ("_relayout_boot_devices", [])):
            self.enterContext(mock.patch.object(ops, name, return_value=answer))
        with mock.patch.object(ops, "old_zones", return_value={}) as older, mock.patch.object(ops, "only_with_old", return_value={}) as alone:
            ops._boot_devices(state, [[]], [], "/s", True, start, [])
        older.assert_called_once_with(state, {0: "/dev/md9"}, start.serials)
        alone.assert_called_once_with(state, {0: "/dev/md9"})

    def old(self, *here, states=(3, 9), level="raid5", slots="AAA", **there):
        """The zone runs with these drives, and lacks what was written to another one. there says of the slices that are attached whether md has filled them. md
        took d3 for d1, so slot 1 is that of number 3."""
        self.attach(**there)
        state = pool()
        state["zones"].append({"zone_idx": 7, "md_path": "/dev/md/tank_z7", "members": slices("d0", part=3)})
        seen = {{"1": 3}.get(slot, int(slot)) for slot in "012" if slots[int(slot)] == "A"}
        heads = {f"/dev/{did}p1": {"uuid": "u", "level": level, "width": len(slots), "events": 30 if did in here else 20, "member": int(did[1]), "members": seen} for did in there}
        with mock.patch.object(last_write, "_saved_state", side_effect=dict(zip(("/dev/md0", "/dev/md7"), states)).get), \
                mock.patch.object(last_write, "header", side_effect=heads.get), mock.patch.object(last_write, "_doubtful", return_value=[]), \
                mock.patch.object(last_write, "with_tables", side_effect=as_they_are), \
                mock.patch.object(storage, "running_members", side_effect={"/dev/md0": [f"/dev/{did}p1" for did in here], "/dev/md7": ["/dev/d0p3"]}.get):
            return last_write.old_zones(state, {0: "/dev/md0", 7: "/dev/md7"}, {})

    def test_the_new_disk_can_have_what_an_older_zone_lacks(self):
        mirror = {"level": "raid1", "slots": "AA."}
        self.assertEqual(self.old("d0", d0=True, d1=True, d2=True, **mirror), {"d3": [0]}, "what is left of d1 dropped out before")
        self.assertEqual(self.old("d0", d0=True, d2=True, d3=False, **mirror), {"d1": [0]}, "md has not filled d3, so it has nothing")

    def test_the_new_disk_and_the_replaced_drive_count_once(self):
        """The array needs two of its three members, and d1 and d3 are only one."""
        self.assertEqual(self.old("d0", "d2", d0=True, d2=True), {})
        self.assertEqual(self.old("d0", "d2", d0=True, d2=True, level="raid1"), {"d1 and d3": [0]})


class NameTests(CommandCase):
    """d1 was replaced by d2, which is /dev/sdc. d0 has dropped out since then, so the array of zone 0 runs with the slice of d2 alone."""

    def setUp(self):
        super().setUp()
        self.host.disk("sdc", 3)
        self.state["drives"].append({"drive_id": "d2", "path": "/dev/sdc", "size_bytes": 1, "status": "online", "partitions": [
            {"part_num": n, "part_path": f"/dev/sdc{n}", "start_byte": n, "span_bytes": 1, "zone_idx": None} for n in (1, 2)]})
        self.state["pending_replace"] = {"kind": "replace", "old_id": "d1", "new_id": "d2", "previous_ids": [], "target": {"path": "/dev/sdc"}, "done": [],
                                         "steps": [{"kind": "slot", "zone_idx": n, "part_num": n + 1} for n in (0, 1)], "slices": [], "partuuids": [], "new_tails": [],
                                         "partitioned": True}

    def load(self, used=("md100", "md101"), **how):
        """Btrfs uses these arrays."""
        with mock.patch.object(ext, "btrfs_device_list", return_value=[(n, f"/dev/{md}") for n, md in enumerate(used)]):
            return ops._load_operational_state(self.host.state_dir, "tank", False, allow_replace=True, **how)

    def test_that_is_the_pools_own_array(self):
        self.host.named("md100", "tank_z0", ["sdc1"])
        self.host.named("md101", "tank_z1", ["sda2", "sdb2"])
        self.assertEqual(self.status()[1], [None, None])
        self.assertIs(self.load(), self.state)

    def test_the_command_does_not_go_on_while_btrfs_uses_an_array_that_has_no_zones_name(self):
        """It goes by the names, and would take the zone for empty. When an old half of the zone has the name, that one is in the way."""
        self.host.named("md100", "tank_z0_0", ["sdc1"])
        self.host.named("md101", "tank_z1", ["sda2", "sdb2"])
        nowhere = "^Btrfs uses /dev/md100, but no zone's name leads there. Run assemble: it gives an array its name, or says what is in the way$"
        with self.assertRaisesRegex(TranscendSysError, nowhere):
            self.load()
        self.assertIs(self.load(read_only=True), self.state, "what the pool is like can always be read")
        with mock.patch.object(ops, "_is_mounted", return_value=False):
            self.assertIs(self.load(), self.state, "Btrfs can only tell when the pool is mounted")
        self.host.named("md120", "tank_z0", ["sdb1"])
        self.state["drives"][1]["status"] = "replaced"
        with self.assertRaisesRegex(TranscendSysError, nowhere):
            self.load()
        del self.state["pending_replace"]
        self.assertIs(self.load(), self.state, "without such a command nothing goes by the names alone")

    def test_under_another_name_it_is_found_as_well(self):
        self.host.named("md100", "tank_z0_0", ["sdc1"])
        zone = self.host.zones[0]
        self.assertEqual(alias.name_error(self.state, zone), "the zone's array runs as /dev/md100, not under the name /dev/md/tank_z0; run assemble, which gives it its name")

    def test_a_strange_array_is_still_one(self):
        self.host.named("md120", "tank_z0", ["sdx1"])
        self.assertRegex(self.status()[1][0], "^/dev/md/tank_z0 leads to /dev/md120, which holds none of the zone's partitions")
        with self.assertRaisesRegex(TranscendSysError, "^zone 0: /dev/md/tank_z0 leads to /dev/md120"):
            self.load()

    def test_when_the_step_of_the_zone_is_done_its_list_is_all(self):
        self.state["pending_replace"]["done"] = [0]
        self.host.named("md100", "tank_z0", ["sdc1"])
        self.assertRegex(self.status()[1][0], "which holds none of the zone's partitions")


class CopyTests(BenchCase):
    """An old copy of the new disk d3, whose partitions have other PARTUUIDs, is in its place. d0 has dropped out, so no other slice of the zone tells its age but
    those of drives that are listed."""

    def setUp(self):
        super().setUp()
        self.bench.attach("/dev/loop13", "d3")
        slots = [{"part_num": p, "part_path": f"/dev/loop13p{p}", "partuuid": self.bench.disks["/dev/loop13"][p - 1]["partuuid"]} for p in (1, 2)]
        self.state = a_pool(pending_replace={"old_id": "d1", "new_id": "d3", "previous_ids": [], "done": [], "steps": [
            {"kind": "slot", "zone_idx": p - 1, "part_num": p} for p in (1, 2)]})
        self.state["drives"].append({"drive_id": "d3", "path": "/dev/loop13", "size_bytes": 1, "status": "online", "partitions": slots})
        self.bench.attach(OLD, "d3", member=True)
        del self.bench.disks["/dev/loop13"]

    def adopted(self):
        """Whether the copy is taken for the drive, and what a start gets for the members of each zone."""
        rows = rebind._partition_inventory()
        rebind.adopt_copies(self.state, rows)
        taken = [part["partuuid"] == row["partuuid"] for part, row in zip(self.state["drives"][3]["partitions"], self.bench.disks[OLD])]
        return taken, rebind.with_old_copies(self.state, rows, [["zone 0"], ["zone 1"]])

    def test_a_current_one_takes_the_place_of_the_new_disk(self):
        self.assertEqual(self.adopted(), ([True, True], [["zone 0"], ["zone 1"]]))

    def test_an_old_one_does_not_but_md_can_have_taken_its_slices(self):
        for row in self.bench.disks[OLD]:
            row["written"] = EARLIER
        self.assertEqual(self.adopted(), ([False, False], [["zone 0", OLD + "p1"], ["zone 1", OLD + "p2"]]))

    def test_the_slices_of_the_new_disk_tell_the_age_of_a_copy_too(self):
        """All drives that the zones list are away, except the one of which this is a copy."""
        self.bench.disks = {OLD: self.bench.disks.pop(OLD)}
        self.bench.attach("/dev/loop13", "d3")
        for row in self.bench.disks[OLD]:
            row["partlabel"] = row["partlabel"].replace("_d3_", "_d0_")
        self.assertEqual(rebind._copy_age(self.state, {("d0", 1): self.bench.disks[OLD][0]}, {("d3", 1): self.bench.disks["/dev/loop13"][0]}), "current")


if __name__ == "__main__":
    unittest.main()
