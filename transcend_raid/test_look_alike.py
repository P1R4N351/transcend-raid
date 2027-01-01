"""The disk of an earlier pool with the same name, whose partitions have the labels of one of the pool's own drives.

The drives of every pool are counted from d0, so such labels are nothing unusual. On Debian 13 (2026-12-25) an old disk in place of a drive that
had failed kept the whole pool from starting ("conflicting md UUIDs"), and beside that drive it stopped every command ("ambiguous partition
identity"). The pool's own partitions are told by the PARTUUIDs that it has on record. A copy of a drive can have got others, and is told by
its md arrays. Whether it has all that the pool wrote is told by the time of md's last write."""
import ast
from contextlib import redirect_stdout
from copy import deepcopy
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from uuid import NAMESPACE_OID, uuid5

import transcend_last_write as last_write
import transcend_late_drives as late_drives
import transcend_ops as ops
import transcend_rebind as rebind
import transcend_remove_resume as removal
import transcend_replace_journal as replacing
import transcend_sys as storage
import transcendraid as cli
from transcend_sys import AmbiguousLabelError, DoubtfulDisksError, TranscendSysError

OWN, OLD, MIB = "/dev/loop12", "/dev/loop20", 1024 * 1024  # d2 of pool tank, and the disk that was d2 of the earlier pool tank
BY_LABEL = "/dev/disk/by-partlabel/"
EARLIER, NOW = (18, 1798190891), (18, 1798191266)  # md's last write: its number, which a clean stop takes back, and its time


def guid(disk, number):
    return str(uuid5(NAMESPACE_OID, f"{disk} {number}"))


class Bench:
    """Disks with two partitions each, as lsblk, blkid, mdadm and udev's links show them. A link leads to the disk that was attached last."""

    def __init__(self, test):
        self.disks, self.links, self.unlisted, self.examined, real, there = {}, True, None, [], os.path.realpath, os.path.exists
        self.serials = {}  # a disk shows its name in place of a serial number, unless one is given here
        self.known = lambda path: any(row["path"] == path for row in self.rows()) or path in self.disks
        for where, name, value in ((os.path, "exists", lambda path: self.exists(str(path)) if str(path).startswith("/dev/") else there(path)),
                                   (os.path, "realpath", lambda path, **more: self.follow(path) if str(path).startswith("/dev/") else real(path, **more)),
                                   (storage, "run_cmd", self.run), (ops, "run_cmd", self.run), (removal, "run_cmd", self.run), (rebind, "run_cmd", self.run),
                                   (last_write, "run_cmd", self.run)):
            test.enterContext(mock.patch.object(where, name, value))
        for number in range(3):
            self.attach(f"/dev/loop1{number}", f"d{number}")

    def attach(self, disk, did, like=None, reported=True, member=None):
        """A disk that was drive `did` of a pool named tank. A copy has the PARTUUIDs of the disk that it is like, and it is a member of the pool's
        arrays, as the disks /dev/loop10 to /dev/loop13 are."""
        self.disks.pop(disk, None)
        pool = "own" if member or like == OWN or disk.startswith("/dev/loop1") else "old"
        self.disks[disk] = [{"path": f"{disk}p{n}", "pkname": disk, "type": "part", "partlabel": f"tank_{did}_p{n}", "array": f"{pool}:{n}",
                             "partuuid": guid(like or disk, n) if reported else None, "serial": None, "written": NOW} for n in (1, 2)]

    def rows(self):
        return [row for rows in self.disks.values() for row in rows]

    def exists(self, path):
        return self.links and self.follow(path) != path if path.startswith(BY_LABEL) else self.known(path)

    def follow(self, path):
        nodes = [row["path"] for row in self.rows() if path == BY_LABEL + row["partlabel"]]
        return nodes[-1] if nodes else path

    def run(self, argv, check=True, **_):
        code, out = 0, ""
        if argv[0] == "lsblk" and "--json" in argv:
            asked = argv[argv.index("--output") + 1].lower().split(",")
            blank = dict.fromkeys(("path", "pkname", "type", "partlabel", "partuuid", "serial"))
            disks = [{**blank, "path": disk, "type": "disk", "serial": self.serials.get(disk, disk[-2:])} for disk in self.disks]
            out = json.dumps({"blockdevices": [{name: row[name] for name in asked} for row in [*disks, *self.rows()] if row["path"] != self.unlisted]})
        elif argv[0] in ("lsblk", "blkid"):
            found = [row["partuuid"] or "" for row in self.rows() if row["path"] == argv[-1]] if argv[0] == "lsblk" else \
                [row["path"] for row in self.rows() if "PARTLABEL=" + row["partlabel"] == argv[2]]
            code, out = 0 if found else 2, "".join(line + "\n" for line in found)
        elif argv[:3] == ["mdadm", "--examine", "--export"]:
            array, (number, moment) = next(((row["array"], row["written"]) for row in self.rows() if row["path"] == argv[3]), (None, NOW))
            code, out = (0, f"MD_NAME=any:tank_z{int(argv[3][-1]) - 1}\nMD_UUID={array}\nMD_UPDATE_TIME={moment}\nMD_EVENTS={number}\n") if array else (1, "")
            self.examined.append(argv[3])
        else:
            assert argv == storage.SETTLE_UDEV, argv
        if code and check:
            raise TranscendSysError(f"cmd failed: {argv}")
        return CompletedProcess(argv, code, out, "")


def saved(**more):
    """Pool tank, as it was saved when its drives d0, d1 and d2 were /dev/loop10, /dev/loop11 and /dev/loop12."""
    drives = [{"drive_id": f"d{n}", "path": f"/dev/loop1{n}", "size_bytes": 256 * MIB, "status": "online", "partitions": [
        {"part_num": p, "part_path": f"/dev/loop1{n}p{p}", "partuuid": guid(f"/dev/loop1{n}", p), "start_byte": p * 64 * MIB, "span_bytes": 64 * MIB,
         "zone_idx": p - 1} for p in (1, 2)]} for n in range(3)]
    zones = [{"zone_idx": z, "md_path": f"/dev/md/tank_z{z}", "raid_level": "raid5", "raid_devices": 3, "usable_bytes": 128 * MIB, "start_byte": (z + 1) * 64 * MIB,
              "span_bytes": 64 * MIB, "members": [{"drive_id": f"d{n}", "part_num": z + 1, "part_path": f"/dev/loop1{n}p{z + 1}"} for n in range(3)]}
             for z in range(2)]
    return {"schema": ops.STATE_SCHEMA, "pool": "tank", "mountpoint": "/mnt/tank", "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "drives": drives,
            "zones": zones, "unprotected_tails": [], **more}


def first(state, value, *others):
    """Another PARTUUID for the first partition of d2, or for the partitions that are named."""
    for number, part in others or ((2, 0),):
        state["drives"][number]["partitions"][part]["partuuid"] = value
    return state


class BenchCase(unittest.TestCase):
    def setUp(self):
        self.bench = Bench(self)
        self.state = saved()


class LookupTests(BenchCase):
    """partlabel_path, asked for the first partition of d2."""

    def find(self, state=None):
        found = []
        for self.bench.links in (True, False):  # udev may not have made its link yet
            try:
                found.append(storage.partlabel_path(*storage.own_label(state or self.state, "d2", 1)))
            except AmbiguousLabelError as error:
                found.append(str(error))
        self.assertEqual(found[0], found[1])
        return found[0]

    def test_the_pools_own_partition_is_found_whichever_disk_came_last(self):
        for disk, like in ((OLD, None), (OWN, OWN)):
            self.bench.attach(disk, "d2", like)
            with self.subTest(last=disk):
                self.assertEqual(self.find(), OWN + "p1")

    def test_the_old_disk_is_not_the_drive_that_is_gone(self):
        del self.bench.disks[OWN]
        self.assertIsNone(self.find())
        self.bench.attach(OLD, "d2")
        self.assertIsNone(self.find())

    def test_a_copy_that_has_the_partuuids_as_well_is_an_error(self):
        self.bench.attach(OLD, "d2", like=OWN)
        self.assertEqual(self.find(), "2 partitions are labeled tank_d2_p1: /dev/loop12p1, /dev/loop20p1; detach the copy")

    def test_a_partuuid_that_is_not_reported_proves_nothing(self):
        self.bench.attach(OLD, "d2", reported=False)
        self.assertIn("detach the copy", self.find())
        del self.bench.disks[OWN]
        self.assertEqual(self.find(), OLD + "p1")

    def test_upper_and_lower_case_are_the_same(self):
        self.assertEqual(self.find(first(self.state, guid(OWN, 1).upper())), OWN + "p1")
        self.bench.disks[OWN][0]["partuuid"] = guid(OWN, 1).upper()
        self.assertEqual(self.find(saved()), OWN + "p1")

    def test_the_label_decides_for_a_partition_that_was_saved_without_a_partuuid(self):
        every = [(number, part) for number in range(3) for part in range(2)]
        for state in (first(saved(), None), first(saved(), None, *every), first(saved(), "unknown", *every)):
            self.bench.attach(OLD, "d2")
            self.assertIn("detach the copy", self.find(state))
            del self.bench.disks[OLD]
            self.assertEqual(self.find(state), OWN + "p1")
        self.bench.attach(OLD, "d2")
        self.assertEqual(self.find(first(saved(), None, (2, 1), (1, 0))), OWN + "p1", "others that were saved without one do not matter")

    def test_a_partition_that_only_udev_shows_yet_counts(self):
        self.bench.unlisted = OWN + "p1"
        self.assertEqual(self.find(), OWN + "p1")

    def test_a_partition_that_an_unfinished_operation_made_again_is_the_pools(self):
        self.bench.disks[OWN][0]["partuuid"] = guid("planned", 1)
        self.assertIsNone(self.find())
        self.assertEqual(self.find(saved(pending_add={"steps": [{"open": {"tails": {"d2": {"partuuid": guid("planned", 1)}}}}]})), OWN + "p1")


class PathTests(BenchCase):
    """refresh_device_paths, which every command calls when it loads the saved state."""

    def paths(self, state=None):
        state = state or self.state
        rebind.refresh_device_paths(state, True)
        self.assertEqual([d["path"] for d in state["drives"][:2]], ["/dev/loop10", "/dev/loop11"])
        member = state["zones"][0]["members"][2]["part_path"]
        self.assertEqual(member, state["drives"][2]["partitions"][0]["part_path"])
        return state["drives"][2]["path"], member

    def test_beside_the_old_disk_the_drive_is_where_it_was(self):
        self.bench.attach(OLD, "d2")
        self.assertEqual(self.paths(), (OWN, OWN + "p1"))

    def test_the_old_disk_in_place_of_the_drive_is_not_taken_for_it(self):
        for node in (OLD, OWN):  # it can also have got the name that the drive had
            with self.subTest(node=node):
                self.bench.disks.pop(OWN, None)
                self.bench.attach(node, "d2", like=OLD)
                for row in self.bench.disks[node]:
                    row["array"] = row["array"].replace("own", "old")
                self.assertEqual(self.paths(saved()), (OWN + "#detached-d2", OWN + "p1#detached-d2"))

    def test_a_record_that_is_no_partuuid_does_not_count(self):
        every = [(number, part) for number in range(3) for part in range(2)]
        self.assertEqual(self.paths(first(saved(), "unknown", *every)), (OWN, OWN + "p1"))

    def test_without_a_saved_partuuid_the_two_disks_cannot_be_told_apart(self):
        self.bench.attach(OLD, "d2")
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop12p1 and /dev/loop20p1 have the same label tank_d2_p1; detach the disk"):
            self.paths(first(self.state, None))


class CopyTests(BenchCase):
    """Drive d2 was copied to another disk, and the partitions there got other PARTUUIDs (sgdisk --randomize-guids)."""
    BOTH = "/dev/loop12p1 and /dev/loop20p1 have the same label tank_d2_p1; detach the disk that is not part of this pool$"

    def setUp(self):
        super().setUp()
        self.bench.attach(OLD, "d2", member=True)

    def where(self, state=None):
        """The node of d2, and the PARTUUIDs that are saved for it."""
        state = state or self.state
        rebind.refresh_device_paths(state, True)
        return state["drives"][2]["path"], [part["partuuid"] for part in state["drives"][2]["partitions"]]

    def test_the_copy_takes_the_place_of_the_drive(self):
        del self.bench.disks[OWN]
        self.assertEqual(self.where(), (OLD, [guid(OLD, 1), guid(OLD, 2)]))
        self.assertEqual(storage.partlabel_path(*storage.own_label(self.state, "d2", 2)), OLD + "p2")
        self.assertEqual(rebind.look_alikes(self.state, {"d2"}), {})

    def test_once_saved_it_does_not_depend_on_the_other_members(self):
        del self.bench.disks[OWN]
        self.where()
        self.bench.disks, self.bench.examined = {OLD: self.bench.disks[OLD]}, []
        self.assertEqual((self.where()[0], self.bench.examined), (OLD, []))

    def test_the_drive_can_come_back_in_place_of_the_copy(self):
        del self.bench.disks[OWN]
        self.where()
        del self.bench.disks[OLD]
        self.bench.attach(OWN, "d2")
        self.assertEqual(self.where(), (OWN, [guid(OWN, 1), guid(OWN, 2)]))

    def test_beside_the_drive_it_is_refused_like_every_copy(self):
        with self.assertRaisesRegex(TranscendSysError, self.BOTH):
            self.where()
        self.assertEqual(self.state, saved())

    def test_two_copies_are_refused(self):
        del self.bench.disks[OWN]
        self.bench.attach("/dev/loop21", "d2", member=True)
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop20p1 and /dev/loop21p1 have the same label tank_d2_p1; detach the disk"):
            self.where()

    def test_one_array_is_enough_and_so_is_one_other_member(self):
        del self.bench.disks[OWN]
        self.bench.disks[OLD][0]["array"] = None  # zone 0 was built again since, and the copy was left out
        self.bench.disks["/dev/loop10"][1]["array"] = None
        self.assertEqual(self.where()[0], OLD)

    def written(self, copied, others, *zones):
        """Which disk is d2 when md wrote last to the copy's slices in these zones at one time, and to all other slices at another."""
        for disk, rows in self.bench.disks.items():
            for zone, row in enumerate(rows):
                row["written"] = copied if disk == OLD and zone in zones else others
        return self.where(saved())

    def test_a_copy_that_lacks_what_the_pool_wrote_since_does_not_take_the_place_of_the_drive(self):
        del self.bench.disks[OWN]
        for case, copied, others in (("the pool was used without the drive", EARLIER, (24, NOW[1])), ("and stopped cleanly with the copy", EARLIER, NOW),
                                     ("more than five minutes", (18, NOW[1] - 301), NOW), ("the clock went back", (18, NOW[1] + 301), NOW)):
            with self.subTest(case=case):
                self.assertEqual(self.written(copied, others, 0, 1), (OWN + "#detached-d2", [guid(OWN, 1), guid(OWN, 2)]))

    def test_a_copy_that_was_made_after_a_power_failure_takes_the_place_of_the_drive(self):
        """The failure came between the writes to two members of an array. Whether the copy lacks anything is not told by one array: refuse_old_slices asks all."""
        del self.bench.disks[OWN]
        for case, copied, zones in (("zone 0 was hit", EARLIER, (0,)), ("zone 1 was hit", EARLIER, (1,)), ("both, shortly after a write", (17, NOW[1] - 300), (0, 1)),
                                    ("in the same second", (17, NOW[1]), (0, 1)), ("shortly before one", (19, NOW[1] + 300), (0, 1))):
            with self.subTest(case=case):
                self.assertEqual(self.written(copied, NOW, *zones), (OLD, [guid(OLD, 1), guid(OLD, 2)]))

    def test_one_other_member_that_was_written_to_at_the_same_time_is_enough(self):
        del self.bench.disks[OWN]
        for row in (row for disk, rows in self.bench.disks.items() if disk not in (OLD, "/dev/loop11") for row in rows):
            row["written"] = (19, NOW[1] + 900)
        self.assertEqual(self.where()[0], OLD)

    def test_an_old_copy_beside_the_drive_or_beside_a_newer_one_is_refused_too(self):
        for row in self.bench.disks[OLD]:
            row["written"] = EARLIER
        with self.assertRaisesRegex(TranscendSysError, self.BOTH):
            self.where()
        del self.bench.disks[OWN]
        self.bench.attach("/dev/loop21", "d2", member=True)
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop20p1 and /dev/loop21p1 have the same label tank_d2_p1; detach the disk"):
            self.where()

    def test_a_single_partition_that_got_another_partuuid(self):
        for array, there in (("own:2", OWN), ("old:2", None)):
            self.bench.disks = {disk: rows for disk, rows in self.bench.disks.items() if disk != OLD}
            self.bench.disks[OWN][1].update(partuuid=guid(OLD, 2), array=array)
            with self.subTest(array=array):
                if there:
                    self.assertEqual(self.where(saved()), (OWN, [guid(OWN, 1), guid(OLD, 2)]))
                else:
                    with self.assertRaisesRegex(TranscendSysError, "incomplete or conflicting partition identities for d2"):
                        self.where(saved())

    def test_what_is_in_no_array_with_the_pools_drives_is_no_copy(self):
        del self.bench.disks[OWN]
        disks = self.bench.disks
        for case in ("arrays of another pool", "no array at all", "no other drive is there", "in no zone"):
            self.bench.disks, state = {disk: [dict(row) for row in rows] for disk, rows in disks.items()}, saved()
            if case == "arrays of another pool":
                self.bench.attach(OLD, "d2")
            if case == "no array at all":
                for row in self.bench.rows():
                    row["array"] = None
            if case == "no other drive is there":
                del self.bench.disks["/dev/loop10"], self.bench.disks["/dev/loop11"]
            for zone in state["zones"] if case == "in no zone" else ():
                zone["members"] = zone["members"][:2]
            with self.subTest(case=case):
                self.assertEqual(self.where(state), (OWN + "#detached-d2", [guid(OWN, 1), guid(OWN, 2)]))

    def test_beside_the_drive_a_disk_that_is_in_no_array_is_no_copy_either(self):
        """Although the drive's own slices are in none: that they have this in common says nothing."""
        for row in self.bench.rows():
            row["array"] = None
        self.assertEqual(self.where(), (OWN, [guid(OWN, 1), guid(OWN, 2)]))

    def test_without_such_a_disk_no_superblock_is_read(self):
        del self.bench.disks[OLD]
        self.assertEqual((self.where()[0], self.bench.examined), (OWN, []))


class StartTests(BenchCase):
    """What assemble takes for the members of a zone."""

    def test_the_slices_of_the_old_disk_are_no_members(self):
        for node in (OLD, OWN):
            with self.subTest(node=node):
                self.bench.disks.pop(OWN, None)
                self.bench.attach(node, "d2", like=OLD)
                self.assertEqual(ops._zone_candidates("tank", saved()), [["/dev/loop10p1", "/dev/loop11p1"], ["/dev/loop10p2", "/dev/loop11p2"]])

    def test_a_member_whose_label_is_lost_is_known_by_the_name_in_its_md_superblock(self):
        self.bench.disks[OWN][0]["partlabel"] = "other"
        self.assertEqual(ops._zone_candidates("tank", self.state)[0], ["/dev/loop10p1", "/dev/loop11p1", "/dev/loop12p1"])

    def test_the_slice_of_another_drive_that_has_the_name_now_is_no_member(self):
        """A drive is missing at a start, and the disk of one that was replaced before gets its name. Its old slices have the names of the zones as well."""
        state = saved()
        slices = [dict(part, partuuid=guid(OLD, part["part_num"])) for part in state["drives"][2]["partitions"]]
        state["drives"].append(dict(state["drives"][2], drive_id="d9", status="replaced", partitions=slices))
        for label, there in (("tank_d9_p1", False), ("other", True), ("", True)):
            self.bench.attach(OWN, "d9", like=OLD)
            self.bench.disks[OWN][0].update(partlabel=label, partuuid=guid(OLD, 1))
            with self.subTest(label=label):
                self.assertEqual(ops._zone_candidates("tank", deepcopy(state))[0], ["/dev/loop10p1", "/dev/loop11p1", *([OWN + "p1"] if there else [])])
        self.bench.attach(OWN, "d2")
        with self.subTest("its own label, which udev does not know yet"), mock.patch.object(ops, "partlabel_path", return_value=None):
            self.assertEqual(ops._zone_candidates("tank", state)[0], ["/dev/loop10p1", "/dev/loop11p1", OWN + "p1"])

    def test_the_partitions_that_an_operation_planned(self):
        self.bench.attach(OLD, "d2")
        zone = self.state["zones"][0]
        self.assertEqual(ops._planned_parts(self.state, zone), ["/dev/loop10p1", "/dev/loop11p1", "/dev/loop12p1"])
        del self.bench.disks[OWN]
        rebind.refresh_device_paths(self.state, True)
        self.assertEqual(ops._planned_parts(self.state, zone)[2], OWN + "p1#detached-d2")

    def test_the_slices_of_a_disk_that_is_being_added(self):
        self.bench.attach("/dev/loop13", "d3")
        self.bench.attach(OLD, "d3")  # the earlier pool had four drives
        journal = {"old_id": None, "new_id": "d3", "previous_ids": [], "partitioned": True, "partuuids": [guid("/dev/loop13", 1), guid("/dev/loop13", 2)],
                   "steps": [{"zone_idx": 0, "part_num": 1, "kind": "widen"}], "done": []}
        find = lambda: replacing.boot_parts(saved(pending_add=journal), storage.partlabel_path, ops._partuuid_of)
        self.assertEqual(find(), {0: ["/dev/loop13p1"]})
        del self.bench.disks["/dev/loop13"]
        self.assertEqual(find(), {})


class IdentityTests(BenchCase):
    """removal._partition_id, which every repair asks before it writes."""

    def test_the_partition_is_known_beside_the_old_disk(self):
        self.bench.attach(OLD, "d2")
        for shown in (guid(OWN, 1), guid(OWN, 1).upper()):
            self.bench.disks[OWN][0]["partuuid"] = shown
            self.assertEqual(removal._partition_id("tank", {"drive_id": "d2", "part_num": 1, "part_path": OWN + "p1"}), shown)

    def test_a_node_that_is_not_the_partition_is_refused(self):
        self.bench.attach(OLD, "d2")
        self.bench.attach("/dev/loop11", "d1", reported=False)
        for path, reason in ((OWN + "p1#detached-d2", "ambiguous or absent PARTUUID at "), ("/dev/loop11p1", "ambiguous or absent PARTUUID at "),
                             ("/dev/loop10p1", "cannot identify removal partition tank_d2_p1 at "), (OWN + "p2", "cannot identify removal partition tank_d2_p1 at ")):
            with self.subTest(path=path), self.assertRaisesRegex(TranscendSysError, reason + path):
                removal._partition_id("tank", {"drive_id": "d2", "part_num": 1, "part_path": path})


class SerialTests(BenchCase):
    """The serial number of a drive whose place a copy has taken was that of its first disk for good. So add and replace refused this disk as one of
    the pool, though it was not."""

    def serials(self):
        rebind.refresh_device_paths(self.state, False)
        return [drive.get("serial") for drive in self.state["drives"]]

    def test_the_serial_number_is_that_of_the_disk_which_has_the_partitions(self):
        self.state["drives"][2]["serial"] = "first disk"
        self.assertEqual(self.serials(), ["10", "11", "12"])
        del self.bench.disks[OWN]
        self.bench.attach(OLD, "d2", like=OWN)
        self.assertEqual(self.serials(), ["10", "11", "20"])

    def test_a_missing_drive_and_a_disk_that_shows_none_keep_what_was_saved(self):
        self.state["drives"][1]["serial"], self.state["drives"][2]["serial"] = "saved 1", "saved 2"
        self.bench.serials["/dev/loop11"] = None
        del self.bench.disks[OWN]
        self.bench.attach(OLD, "d2")
        self.assertEqual(self.serials(), ["10", "saved 1", "saved 2"])


class NoteTests(BenchCase):
    """Whoever looks for the drive is told about the disk that they may take for it."""
    NOTE = ("/dev/loop20 has partitions with the labels of d2, but with other PARTUUIDs than the pool saved, and they are in no md array with the pool's "
            "drives: it is a disk of another pool with this name, or an old copy. The pool does not use it.")
    OLD_COPY = ("/dev/loop20 was d2 or is a copy of it, but the pool was used without it since then, so it lacks what was written. The pool does not use it: "
                "detach it.")

    def setUp(self):
        super().setUp()
        self.dir = self.enterContext(TemporaryDirectory())
        idle = {"present": True, "real_dev": "/dev/md100", "degraded": 1, "raid_disks": 3, "level": "raid5", "sync_action": "idle"}
        for name, value in (("load_state", lambda *_: self.state), ("read_md_state", lambda _: idle), ("_is_mounted", lambda _: True), ("_relayout_report", lambda *_: {}),
                            ("_active_md_members", lambda _: set()), ("_drive_present", os.path.exists), ("btrfs_usage", lambda _: {"device_size_bytes": 1, "used_bytes": 0, "free_est_bytes": 1})):
            self.enterContext(mock.patch.object(ops, name, value))

    def notes(self, *before):
        """What status says about each drive, after a change to the saved state."""
        self.state = saved()
        for change in before:
            self.state["drives"][2].update(change)
        view = ops.cmd_status(pool="tank", state_dir=self.dir, loop_only=False)
        return view, [(drive["status"], drive["look_alike"]) for drive in view["drives"]]

    def test_status_names_the_old_disk_under_the_missing_drive(self):
        del self.bench.disks[OWN]
        self.assertEqual(self.notes()[1], [("online", None), ("online", None), ("missing", None)])
        self.bench.attach(OLD, "d2")
        self.bench.attach("/dev/loop21", "d2")
        view, notes = self.notes()
        self.assertEqual(notes, [("online", None), ("online", None), ("missing", self.NOTE)])
        with redirect_stdout(StringIO()) as shown:
            cli._print_status(view)
        self.assertIn(f"missing\n    {self.NOTE}\n", shown.getvalue())
        self.assertEqual(shown.getvalue().count("PARTUUIDs"), 1)

    def test_status_says_why_an_old_copy_is_not_used(self):
        del self.bench.disks[OWN]
        self.bench.attach(OLD, "d2", member=True)
        for row in self.bench.disks[OLD]:
            row["written"] = EARLIER
        self.assertEqual(self.notes()[1], [("online", None), ("online", None), ("missing", self.OLD_COPY)])

    def test_a_disk_is_named_under_each_drive_that_it_can_be_taken_for(self):
        for disk in ("/dev/loop11", OWN):
            del self.bench.disks[disk]
        self.bench.attach(OLD, "d2")
        self.bench.disks[OLD][1]["partlabel"] = "tank_d1_p2"
        self.assertEqual(self.notes()[1], [("online", None), ("missing", self.NOTE.replace("d2", "d1")), ("missing", self.NOTE)])

    def test_a_start_knows_a_copy_before_it_looks_for_the_arrays(self):
        del self.bench.disks[OWN]
        self.bench.attach(OLD, "d2", member=True)
        boot = self.enterContext(mock.patch.object(ops, "_boot_devices", side_effect=TranscendSysError("far enough")))
        self.enterContext(mock.patch.object(ops.old_arrays, "free_names", return_value=[]))
        with self.assertRaisesRegex(TranscendSysError, "^far enough$"):
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.dir, loop_only=False)
        self.assertEqual(boot.call_args.args[1], [[f"/dev/loop10p{n}", f"/dev/loop11p{n}", f"{OLD}p{n}"] for n in (1, 2)])

    def test_nothing_is_said_of_a_drive_that_is_there_or_has_left(self):
        self.bench.attach(OLD, "d2")
        self.assertEqual(self.notes()[1][2], ("online", None))
        del self.bench.disks[OWN]
        for status in ("removed", "replaced", "failed"):
            self.assertEqual(self.notes({"status": status})[1][2], (status, None))

    def test_a_drive_that_is_there_or_has_left_is_not_absent(self):
        for path, status, absent in ((OWN, "online", False), ("/dev/loop99", "online", True), ("/dev/loop99", "missing", True), ("/dev/loop99", "removed", False),
                                     ("/dev/loop99", "replaced", False), ("/dev/loop99", "failed", False)):
            state = saved()
            state["drives"][2].update(path=path, status=status)
            self.assertEqual(rebind.absent_drives(state), {"d2"} if absent else set(), (path, status))

    def test_a_start_that_fails_names_the_old_disk(self):
        del self.bench.disks[OWN]
        self.bench.attach(OLD, "d2")
        for name in ("_is_mounted", "_boot_devices"):
            value = {"return_value": False} if name == "_is_mounted" else {"side_effect": TranscendSysError("no verified md zones for tank")}
            self.enterContext(mock.patch.object(ops, name, **value))
        self.enterContext(mock.patch.object(ops.old_arrays, "free_names", return_value=["stopped old arrays"]))
        with self.assertRaises(TranscendSysError) as caught:
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.dir, loop_only=False)
        self.assertEqual(str(caught.exception), f"stopped old arrays; {self.NOTE[:-1]}; no verified md zones for tank")


    def test_a_start_names_every_disk_when_nothing_shows_that_they_are_the_pools(self):
        """The partitions of all drives got other PARTUUIDs, or only disks of the earlier pool are there."""
        for number in range(3):
            self.bench.attach(f"/dev/loop1{number}", f"d{number}", like=f"other {number}")
        self.enterContext(mock.patch.object(ops, "_is_mounted", return_value=False))
        self.enterContext(mock.patch.object(ops.old_arrays, "free_names", return_value=[]))
        with self.assertRaises(TranscendSysError) as caught:
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.dir, loop_only=False)
        notes = [self.NOTE[:-1].replace(OLD, f"/dev/loop1{number}").replace("d2", f"d{number}") for number in range(3)]
        self.assertEqual(str(caught.exception), "; ".join(["zones 0 and 1 have no usable array", *notes, "no verified md zones for tank"]))


class RestTests(BenchCase):
    """After a refusal because of a disk that has to be detached, no array of the pool runs. On Debian 13 (2026-12-25) mdadm's monthly check had written
    the same number and time to all members of the arrays that udev had started, and the pool then started with the old disk."""
    OLD_DISK = "^zone 0 is not started: md wrote last at .* Detach every disk with an older state, most likely the one with /dev/loop20p1, and run assemble again$"
    HINT = " Stop them by hand with `mdadm --stop`: once md has written to them, nothing shows any more which disk is the old one$"

    def setUp(self):
        super().setUp()
        self.dir, self.stops, self.busy, self.mounted = self.enterContext(TemporaryDirectory()), [], [], None
        self.sysfs = Path(self.enterContext(TemporaryDirectory()))
        slots = {"/dev/loop10": 0, "/dev/loop11": 1, OWN: 2, OLD: 2, "/dev/loop21": 1}
        head = lambda path: {"role": slots[path[:-2]], "slots": "AAA", "dirty": False, "rebuilding": False, "reshaping": False}
        for where, name, value in ((ops, "load_state", lambda *_: deepcopy(self.state)), (ops, "mounted_at", lambda path: self.mounted if path == "/mnt/tank" else None),
                                   (storage, "MD_SYSFS", self.sysfs), (storage, "stop_md_zone", self.stop),
                                   (ops, "_boot_devices", mock.Mock(side_effect=TranscendSysError("no verified md zones for tank"))),
                                   (ops.old_arrays, "free_names", lambda *_: []), (last_write, "header", head)):
            self.enterContext(mock.patch.object(where, name, value))

    def udev(self):
        """udev has put every slice into its array: /dev/md1<zone> for the pool's, /dev/md2<zone> for those of another pool. Those of zone 1 do not run."""
        for row in self.bench.rows():
            pool, number = row["array"].split(":")
            array = self.sysfs / f"md{('own', 'old').index(pool) + 1}{int(number) - 1}"
            for part in ("md", "slaves"):
                (array / part).mkdir(parents=True, exist_ok=True)
            (array / "md" / "array_state").write_text("read-auto\n" if number == "1" else "inactive\n")
            (array / "slaves" / row["path"].rpartition("/")[2]).mkdir(exist_ok=True)

    def stop(self, device):
        with open(os.path.join(self.dir, "tank.lock"), encoding="utf-8") as lock, self.assertRaises(BlockingIOError, msg="no other command may start them meanwhile"):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if device in self.busy:
            raise TranscendSysError("mdadm: Cannot get exclusive access")
        self.stops.append(device)
        shutil.rmtree(self.sysfs / os.path.basename(device))

    def start(self, says, doubtful=True, stopped=("/dev/md10", "/dev/md11")):
        """The start is refused, and then these arrays are stopped."""
        self.stops.clear()
        self.udev()
        with self.assertRaisesRegex(TranscendSysError, says) as caught:
            ops.cmd_assemble(pool="tank", mountpoint="/mnt/other", state_dir=self.dir, loop_only=False)
        self.assertEqual(isinstance(caught.exception, DoubtfulDisksError), doubtful)
        self.assertEqual(sorted(self.stops), list(stopped if doubtful else ()))

    def old_disk(self, like):
        """In place of d2 there is a disk that the pool was not used with since it was copied."""
        self.bench.disks.pop(OWN, None)
        self.bench.attach(OLD, "d2", like=like, member=True)
        for row in self.bench.disks[OLD]:
            row["written"] = EARLIER

    def test_an_old_disk(self):
        self.old_disk(like=OWN)
        self.start(self.OLD_DISK)

    def test_an_old_copy_with_other_partuuids_which_md_may_have_taken(self):
        self.old_disk(like=None)
        self.start("^/dev/loop20 was d2 or is a copy of it, .*: detach it; " + self.OLD_DISK[1:])

    def test_a_copy_beside_its_drive(self):
        for like, says in ((OWN, "^2 partitions are labeled tank_d2_p1: /dev/loop12p1, /dev/loop20p1; detach the copy$"),
                           (None, "^ambiguous partition identity .*/dev/loop12p1 and /dev/loop20p1 have the same label tank_d2_p1; detach the disk")):
            self.bench.attach(OLD, "d2", like=like, member=True)
            with self.subTest(like=like):
                self.start(says)

    def test_a_copy_that_was_made_before_the_drive_got_another_partition(self):
        self.old_disk(like=OWN)
        del self.bench.disks[OLD][1]
        self.start("^incomplete or conflicting partition identities for d2; if a copy of a drive is attached, detach the copy$")

    def test_a_disk_with_partitions_of_two_drives(self):
        """An older copy has slices that another drive has got since."""
        self.bench.disks[OWN][1]["pkname"] = "/dev/loop13"
        self.bench.disks[OWN][1]["path"] = "/dev/loop13p2"
        self.start("^incomplete or conflicting partition identities for d2; if a copy of a drive is attached, detach the copy$")
        for row in self.bench.disks[OWN]:
            row.update(pkname="/dev/loop11", path=f"/dev/loop11p{int(row['path'][-1]) + 2}", partlabel=row["partlabel"][:-1] + str(int(row["path"][-1]) + 2))
        for part in self.state["drives"][2]["partitions"]:
            part["part_num"] += 2
        self.start("^drive IDs d2 and d1 resolve to /dev/loop11; if a copy of a drive is attached, detach the copy$")

    def test_a_member_that_is_not_the_pools(self):
        ops._boot_devices.side_effect = DoubtfulDisksError("unverified active members in tank_z0: /dev/sdx1")
        self.start("^unverified active members in tank_z0: /dev/sdx1$")

    def test_what_could_not_be_stopped_is_named(self):
        self.old_disk(like=OWN)
        self.busy = ["/dev/md10"]
        self.start(self.OLD_DISK[:-1] + r"\. These arrays could not be stopped: /dev/md10\." + self.HINT, stopped=["/dev/md11"])
        self.busy = ["/dev/md10", "/dev/md11"]
        self.start(self.OLD_DISK[:-1] + r"\. These arrays could not be stopped: /dev/md11, /dev/md10\." + self.HINT, stopped=[])

    def test_an_error_on_the_way_does_not_hide_the_refusal(self):
        real = ops.refuse_old_slices

        def then_lsblk_fails(*asked):
            self.enterContext(mock.patch.object(rebind, "_partition_inventory", side_effect=TranscendSysError("lsblk failed")))
            real(*asked)
        for like, note in ((OWN, ""), (None, "the disks could not be compared with the missing drives: lsblk failed; ")):
            self.old_disk(like=like)
            with self.subTest(like=like), mock.patch.object(ops, "refuse_old_slices", then_lsblk_fails), mock.patch.object(rebind, "_partition_inventory", rebind._partition_inventory):
                self.start(f"^{note}{self.OLD_DISK[1:-1]}" + r"\. The pool's arrays could not be stopped: lsblk failed\." + self.HINT, stopped=[])

    def test_the_arrays_of_a_pool_that_is_mounted_stay(self):
        self.bench.attach(OLD, "d2", like=OWN)
        self.mounted = "/dev/md10"
        self.start("detach the copy$", stopped=[])

    def test_another_filesystem_at_the_pools_path_is_no_reason_to_let_them_run(self):
        self.bench.attach(OLD, "d2", like=OWN)
        for self.mounted in ("/dev/sdz1", "tmpfs"):
            self.start("detach the copy$")

    def test_after_any_other_refusal_they_stay(self):
        self.start("^no verified md zones for tank$", doubtful=False)

    def test_the_disks_of_another_pool_are_none_of_this(self):
        """Two have the labels of d1 and d2, one has others, but no array of this pool holds them. That one of the three is out of date is no reason, and
        their arrays are not stopped."""
        self.bench.attach("/dev/loop22", "d0")
        for row in self.bench.disks["/dev/loop22"]:
            row["partlabel"] = row["partlabel"].replace("tank", "media")
        self.bench.attach("/dev/loop21", "d1")
        self.bench.attach(OLD, "d2")
        for row in self.bench.disks[OLD]:
            row["written"] = EARLIER
        self.start("^no verified md zones for tank$", doubtful=False)
        ops._boot_devices.side_effect = DoubtfulDisksError("unverified active members")
        self.start("^unverified active members$")
        self.assertEqual(sorted(array.name for array in self.sysfs.iterdir()), ["md20", "md21"])


class LateDriveTests(unittest.TestCase):
    """The start waits for a drive whose own partitions udev has not found, whatever labels there are."""

    def test_the_label_of_an_old_disk_does_not_end_the_wait(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for name in ("LABELS", "GUIDS"):
            (root / name).mkdir()
            self.enterContext(mock.patch.object(late_drives, name, root / name))
        state = first(saved(), guid(OWN, 1).upper())
        for number in range(3):
            (root / "LABELS" / f"tank_d{number}_p1").touch()
        self.assertEqual(late_drives.absent(state), ["d0", "d1", "d2"])
        for disk in ("/dev/loop10", "/dev/loop11", OWN):
            (root / "GUIDS" / guid(disk, 1)).touch()
        self.assertEqual(late_drives.absent(state), [])
        (root / "GUIDS" / guid(OWN, 1)).unlink()
        self.assertEqual(late_drives.absent(state), ["d2"])
        self.assertEqual(late_drives.absent(first(state, None)), [], "a partition that was saved without a PARTUUID is known by its label")


class CallTests(unittest.TestCase):
    def test_every_lookup_by_label_gives_the_partuuids(self):
        bare, given = [], 0
        for path in sorted(Path(storage.__file__).parent.glob("transcend*.py")):
            for call in (node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Call)):
                if getattr(call.func, "id", getattr(call.func, "attr", "")) in ("partlabel_path", "find_label"):
                    full = len(call.args) == 2 or isinstance(call.args[0], ast.Starred)
                    given += full
                    bare += [] if full else [path.name]
        self.assertEqual(bare, ["transcend_destroy.py", "transcend_old_arrays.py"], "these two ask only for a partition that was saved without a PARTUUID")
        self.assertGreater(given, 10)


if __name__ == "__main__":
    unittest.main()
