"""A copy of a removed drive is attached beside it.

dd and ddrescue copy the GPT labels and the PARTUUIDs with the data, so the label and the GUID check accept either disk,
and udev's by-partlabel link names whichever came last. The old signature was cleared on the disk the link named, and
the receipt of the recorded disk was deleted."""
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import transcend_quarantine as quarantine
import transcend_remove_resume as removal
import transcend_retired as retired
import transcend_sys as storage
from transcend_sys import AmbiguousLabelError, TranscendSysError

LABEL = "trtest_d2_p1"


class LabelFixture(TestCase):
    """Real files stand for the partitions; `labels` is what lsblk and blkid report, `link` what udev's link names."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.disks = {name: str(self.root / f"loop{number}p1") for name, number in (("recorded", 2), ("copy", 3), ("other", 4))}
        for path in self.disks.values():
            Path(path).touch()
        self.labels, self.link, self.zeroed, self.broken = {}, None, [], None
        real_exists, real_realpath = os.path.exists, os.path.realpath
        by_label = "/dev/disk/by-partlabel/" + LABEL
        for target, attr, fake in (
                (storage.os.path, "exists", lambda p: self.link is not None if p == by_label else real_exists(p)),
                (storage.os.path, "realpath", lambda p, **kw: self.link if p == by_label else real_realpath(p, **kw)),
                (storage, "run_cmd", self.command), (removal, "run_cmd", self.command), (quarantine, "run_cmd", self.command)):
            patcher = patch.object(target, attr, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def attach(self, *names, link=None):
        self.labels = {self.disks[name]: LABEL if name != "other" else "trtest_d9_p1" for name in names}
        self.link = self.disks[link] if link else None

    def command(self, args, check=True, **_kwargs):
        out, rc = "", 0
        if args[0] == "lsblk" and "--json" in args:
            if self.broken == "fails":
                raise TranscendSysError("cmd timed out: lsblk")
            out = self.broken if self.broken is not None else json.dumps({"blockdevices": [{"path": path, "partlabel": label} for path, label in self.labels.items()]})
        elif args[0] == "lsblk":
            out = "guid-d2\n"  # a copy has its original's PARTUUID
        elif args[0] == "blkid":
            out = "".join(path + "\n" for path, label in self.labels.items() if args[2] == f"PARTLABEL={label}")
            rc = 0 if out else 2
        elif args[:2] == ["mdadm", "--zero-superblock"]:
            self.zeroed.append(args[2])
        else:
            self.fail(f"unexpected command {args}")
        return CompletedProcess(args, rc, out, "")


class LabelLookupTests(LabelFixture):
    def test_one_partition_with_the_label_is_found_with_and_without_udevs_link(self):
        for link in ("recorded", None):
            with self.subTest(link=link):
                self.attach("recorded", "other", link=link)
                self.assertEqual(storage.partlabel_path(LABEL), self.disks["recorded"])

    def test_two_partitions_with_the_label_are_an_error_that_names_both_whichever_the_link_names(self):
        for link in ("recorded", "copy", None):
            with self.subTest(link=link):
                self.attach("recorded", "copy", "other", link=link)
                with self.assertRaisesRegex(AmbiguousLabelError, "loop2p1, .*loop3p1; detach the copy"):
                    storage.partlabel_path(LABEL)

    def test_an_inventory_that_cannot_be_read_is_an_error_and_not_absence(self):
        self.attach("recorded", link="recorded")
        for broken in ("fails", "", "{}", '{"blockdevices": null}'):
            with self.subTest(lsblk=broken):
                self.broken = broken
                with self.assertRaises(TranscendSysError) as caught:
                    storage.partlabel_path(LABEL)
                self.assertNotIsInstance(caught.exception, AmbiguousLabelError)

    def test_a_label_nobody_carries_is_absent(self):
        self.attach("other")
        self.assertIsNone(storage.partlabel_path(LABEL))


class CopiedDriveTests(LabelFixture):
    """replay_retired at boot: d2 is recorded as removed, and its slice still carries an array the pool dropped."""

    def setUp(self):
        super().setUp()
        self.receipt = {"zone_idx": 4, "part_num": 1, "md_uuid": "old", "parts": {"d2": "guid-d2"}}
        self.part = {"part_num": 1, "part_path": "/dev/loop9p1#detached-d2", "zone_idx": None, "reclaim_failed": True,
                     "quarantine_cleanup": self.receipt}
        self.state = {"pool": "trtest", "btrfs_uuid": "fs", "mountpoint": "/pool", "zones": [],
                      "drives": [{"drive_id": "d2", "status": "removed", "partitions": [self.part]}]}
        for target, attr, value in ((retired, "_mounted_members", {1: ("/dev/md100", "new")}), (quarantine, "_holders", set()),
                                    (removal, "_member_md", "old"), (quarantine, "_durably_blank", True)):
            patcher = patch.object(target, attr, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_neither_disk_is_cleared_while_the_copy_is_attached_and_the_receipt_stays(self):
        for link in ("recorded", "copy"):
            with self.subTest(link=link):
                self.attach("recorded", "copy", link=link)
                retired.replay_retired(self.state)
                self.assertEqual(self.zeroed, [])
                self.assertIn("quarantine_cleanup", self.part)
        self.attach("recorded", link="recorded")
        retired.replay_retired(self.state)
        self.assertEqual(self.zeroed, [self.disks["recorded"]])
        self.assertNotIn("quarantine_cleanup", self.part)

    def test_a_copy_of_one_drive_does_not_hold_up_the_cleanup_of_another(self):
        self.attach("recorded", "copy", link="copy")
        self.labels[self.disks["other"]] = "trtest_d3_p1"
        other = dict(self.part, part_path="/dev/loop8p1#detached-d3", quarantine_cleanup=dict(self.receipt, parts={"d3": "guid-d2"}))
        self.state["drives"].append({"drive_id": "d3", "status": "removed", "partitions": [other]})
        retired.replay_retired(self.state)
        self.assertEqual(self.zeroed, [self.disks["other"]])
        self.assertIn("quarantine_cleanup", self.part)
        self.assertNotIn("quarantine_cleanup", other)

    def test_a_failing_inventory_defers_the_cleanup_and_does_not_stop_assemble(self):
        self.attach("recorded", link="recorded")
        self.broken = "fails"
        retired.replay_retired(self.state)
        self.assertEqual(self.zeroed, [])
        self.assertIn("quarantine_cleanup", self.part)

    def test_the_guid_check_refuses_a_node_whose_label_is_not_unique(self):
        member = {"drive_id": "d2", "part_num": 1, "part_path": self.disks["recorded"]}
        self.attach("recorded", link="recorded")
        quarantine._guid(self.state, member, self.receipt)
        self.attach("recorded", "copy", link="recorded")
        with self.assertRaises(AmbiguousLabelError):
            quarantine._guid(self.state, member, self.receipt)


class SurvivorTests(LabelFixture):
    """The survivors of an evacuated zone set its new width, and the list is saved. A member may be left out when it is
    gone, never because the lookup failed or a copy of it has just been attached."""

    def setUp(self):
        super().setUp()
        self.nodes = {did: self.disks[name] for did, name in (("d0", "recorded"), ("d1", "other"))}
        self.labels = {path: f"trtest_{did}_p1" for did, path in self.nodes.items()}
        members = [{"drive_id": did, "part_num": 1, "part_path": path} for did, path in self.nodes.items()]
        self.zone = {"zone_idx": 0, "md_path": "/dev/md/trtest_z0", "members": members}
        self.state = {"pool": "trtest", "zones": [self.zone],
                      "drives": [{"drive_id": did, "status": "online", "path": path, "partitions": []} for did, path in self.nodes.items()]}

    def survivors(self):
        found = removal._surviving_zone_members(self.state, self.zone, lambda path: True, lambda *args, **kw: set())
        return [member["drive_id"] for member in found]

    def test_a_member_is_never_dropped_by_a_failed_or_an_ambiguous_lookup(self):
        self.assertEqual(self.survivors(), ["d0", "d1"])
        self.broken = "fails"
        with self.assertRaises(TranscendSysError):
            self.survivors()
        self.broken = None
        self.labels[self.disks["copy"]] = "trtest_d1_p1"
        with self.assertRaises(AmbiguousLabelError):
            self.survivors()

    def test_a_member_whose_label_is_really_gone_is_left_out(self):
        del self.labels[self.nodes["d1"]]
        self.assertEqual(self.survivors(), ["d0"])
