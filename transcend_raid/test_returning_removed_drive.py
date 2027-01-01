"""A drive that reprotect recorded as removed is attached again at boot.

The paths of a removed or replaced drive are not refreshed when the state is loaded: the rebind looks only for the
drives that are still enrolled. So the saved paths of such a drive's partitions still carry the detached mark, or name
a node that has since gone to another disk. The code that restores a zone's name, and the cleanup of retired slices,
must find such a partition by its GPT label and must treat it as absent when the label is not there.
"""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from test_btrfs_missing_devices import FSID, mounted_kernel

import transcend_quarantine as quarantine
import transcend_rebuild_alias as alias
import transcend_retired as retired
import transcend_returning_alias as returning
import transcend_sys as storage
from transcend_sys import TranscendSysError

POOL = "trtest"


class CurrentPathTests(TestCase):
    """quarantine.current_path: the saved path for a drive the rebind refreshes, the label's node for one it skips."""

    def path(self, status, saved, found):
        drive = {"drive_id": "d2", "status": status} if status else {"drive_id": "d2"}
        part = {"part_num": 1, "part_path": saved}
        with patch.object(quarantine.removal, "partlabel_path", side_effect=lambda label, _own=None: found.get(label)) as lookup:
            return quarantine.current_path({"pool": POOL, "drives": []}, drive, part), [call.args[0] for call in lookup.call_args_list]

    def test_a_drive_the_rebind_refreshes_keeps_its_saved_path_and_is_not_looked_up(self):
        for status in ("online", "failed", None):
            with self.subTest(status=status):
                self.assertEqual(self.path(status, "/dev/loop2p1", {f"{POOL}_d2_p1": "/dev/loop9p1"}), ("/dev/loop2p1", []))

    def test_a_removed_or_replaced_drive_is_where_its_label_is_now(self):
        for status in ("removed", "replaced"):
            for saved in ("/dev/loop2p1#detached-d2", "/dev/loop2p1"):
                with self.subTest(status=status, saved=saved):
                    self.assertEqual(self.path(status, saved, {f"{POOL}_d2_p1": "/dev/loop7p1"}),
                                     ("/dev/loop7p1", [f"{POOL}_d2_p1"]))

    def test_without_its_label_it_is_absent_whatever_node_was_saved(self):
        for status in ("removed", "replaced"):
            for saved in ("/dev/loop2p1#detached-d2", "/dev/loop2p1"):
                with self.subTest(status=status, saved=saved):
                    path, asked = self.path(status, saved, {f"{POOL}_d9_p1": "/dev/loop7p1"})
                    self.assertEqual((path, asked), ("/dev/loop2p1#detached-d2", [f"{POOL}_d2_p1"]))


class ReturningRecordTests(TestCase):
    """The name receipts of a zone that was reprotected without a journal: an uninterrupted reprotect leaves them on
    the partitions of the drive it left out."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.live = str(Path(tmp.name, "loop7p1"))
        Path(self.live).touch()
        self.other = str(Path(tmp.name, "loop2p1"))
        Path(self.other).touch()
        self.receipt = {"zone_idx": 3, "part_num": 1, "md_uuid": "old", "parts": {"d0": "g0", "d1": "g1", "d2": "g2"},
                        "recovery_uuid": "current", "fsid": "fs", "generations": {}, "ancestors": []}
        self.gone = {"part_num": 1, "part_path": self.other + "#detached-d2", "zone_idx": None, "partuuid": "g2",
                     "recovery_name": self.receipt}
        members = [{"drive_id": did, "part_num": 1, "part_path": f"/dev/{did}p1"} for did in ("d0", "d1")]
        self.zone = {"zone_idx": 3, "md_path": "/dev/md/trtest_z3", "members": members}
        self.state = {"pool": POOL, "btrfs_uuid": "fs", "mountpoint": "/pool", "zones": [{"zone_idx": 0}, self.zone],
                      "drives": [{"drive_id": m["drive_id"], "status": "online", "partitions": [dict(m, zone_idx=3)]}
                                 for m in members] + [{"drive_id": "d2", "status": "removed", "partitions": [self.gone]}]}
        self.claim = ("/dev/md127", "old")

    def records(self, found):
        with patch.object(quarantine.removal, "partlabel_path", side_effect=lambda label, _own=None: found.get(label)):
            return returning.records(self.state, self.zone)

    def occupant(self, records):
        held = []

        def holders(path):
            held.append(path)
            return {"md127"} if path == self.live else set()

        with (patch.object(returning.quarantine, "_holders", side_effect=holders),
              patch.object(alias, "_md_identity", return_value="old"), patch.object(returning.quarantine, "_guid") as guid):
            try:
                return returning._occupant(self.state, self.zone, records, self.claim, {6: ("/dev/md102", "sibling")}), guid, held
            except TranscendSysError as error:
                return str(error), guid, held

    def test_the_returned_drives_slice_is_the_claimants_member(self):
        records = self.records({f"{POOL}_d2_p1": self.live})
        self.assertEqual([(m["drive_id"], m["part_path"]) for m, _ in records], [("d2", self.live)])
        found, guid, _held = self.occupant(records)
        self.assertEqual((found[0]["drive_id"], found[0]["part_path"], found[1]["md_uuid"]), ("d2", self.live, "old"))
        self.assertEqual(guid.call_args.args[1]["part_path"], self.live, "the GUID is checked on the node the label names")
        self.assertEqual(self.gone["part_path"], self.other + "#detached-d2", "the saved state is not rewritten")

    def test_a_drive_that_is_not_back_has_no_member_to_offer(self):
        records = self.records({})
        self.assertEqual([m["part_path"] for m, _ in records], [self.other + "#detached-d2"])
        found, guid, held = self.occupant(records)
        self.assertIn("no unique excluded member", found)
        guid.assert_not_called()
        self.assertEqual(held, [], "nothing is asked about a partition that is not there")

    def test_the_node_it_once_had_is_not_taken_for_it(self):
        """The saved path names a node that exists again, on another disk, and the label is nowhere."""
        self.gone["part_path"] = self.other
        records = self.records({})
        self.assertEqual([m["part_path"] for m, _ in records], [self.other + "#detached-d2"])
        found, guid, held = self.occupant(records)
        self.assertIn("no unique excluded member", found)
        self.assertNotIn(self.other, held)
        guid.assert_not_called()

    def test_a_drive_that_is_still_enrolled_keeps_the_path_the_rebind_gave_it(self):
        self.state["drives"][2]["status"] = "failed"
        self.gone["part_path"] = self.live
        with patch.object(quarantine.removal, "partlabel_path") as lookup:
            records = returning.records(self.state, self.zone)
        self.assertEqual([m["part_path"] for m, _ in records], [self.live])
        lookup.assert_not_called()


class ExcludedMemberTests(TestCase):
    """The same under a removal journal: the members a recovery left out are named by the zone's own roster."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.members, drives = [], []
        for n in range(6):
            did = f"d{n}"
            path = Path(tmp.name, did)
            path.touch()
            self.members.append({"drive_id": did, "part_num": 1, "part_path": str(path)})
            drives.append({"drive_id": did, "status": "online", "partitions": [dict(self.members[-1], zone_idx=3, partuuid="guid-" + did)]})
        self.zone = {"zone_idx": 3, "md_path": "/dev/md/trtest_z3", "members": self.members,
                     "start_byte": 4 << 20, "span_bytes": 64 << 20, "raid_devices": 6, "raid_level": "raid6"}
        journal = {"uuid": "old", "new_uuid": "planned", "fsid": "fs", "zone_idx": 3, "drive_id": "d0",
                   "parts": {m["drive_id"]: "guid-" + m["drive_id"] for m in self.members},
                   "remaining": {"0": 6}, "phase": "clear", "recovery_uuid": "current",
                   "recovery_member_ids": ["d0", "d2", "d4", "d5"], "superseded_recoveries": [
                       {"recovery_uuid": "prior", "recovery_member_ids": ["d0", "d2", "d3", "d4", "d5"]}]}
        self.state = {"pool": POOL, "redundancy": "ddr", "btrfs_uuid": "fs", "mountpoint": "/pool",
                      "zones": [{"zone_idx": 0}, self.zone], "drives": drives, "pending_remove": journal}
        self.live = self.members[3]["part_path"]

    def test_an_excluded_member_on_a_removed_drive_is_found_by_its_label(self):
        self.state["drives"][3]["status"] = "removed"
        self.members[3]["part_path"] = "/dev/loop4p1#detached-d3"
        with patch.object(quarantine.removal, "partlabel_path", side_effect=lambda label, _own=None: {f"{POOL}_d3_p1": self.live}.get(label)) as lookup:
            records = returning.records(self.state, self.zone)
        paths = {m["drive_id"]: m["part_path"] for m, _ in records}
        self.assertEqual(paths, {"d1": self.members[1]["part_path"], "d3": self.live})
        self.assertEqual([call.args[0] for call in lookup.call_args_list], [f"{POOL}_d3_p1"])
        self.assertEqual(self.members[3]["part_path"], "/dev/loop4p1#detached-d3", "the zone's saved roster is not rewritten")

    def test_remember_still_finds_the_excluded_partitions_of_the_saved_state(self):
        self.state["drives"][3]["status"] = "removed"
        self.members[3]["part_path"] = "/dev/loop4p1#detached-d3"
        with (patch.object(quarantine.removal, "partlabel_path", side_effect=lambda label, _own=None: {f"{POOL}_d3_p1": self.live}.get(label)),
              patch("transcend_remove_resume.btrfs_device_list", return_value=[(8, "/dev/md112")]),
              patch.object(returning.os.path, "realpath", side_effect=lambda p: "/dev/md112" if p == "/dev/md/trtest_z3" else p)):
            returning.remember(self.state, self.zone, {"md_path": "/dev/md/trtest_z3"}, self.state["pending_remove"])
        named = {d["drive_id"]: d["partitions"][0].get("recovery_name", {}).get("devid") for d in self.state["drives"]}
        self.assertEqual(named, {"d0": None, "d1": 8, "d2": None, "d3": 8, "d4": None, "d5": None})


class RetiredReplayTests(TestCase):
    """The deferred cleanup of a retired slice on a drive that was recorded as removed."""

    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.sys = Path(self.mocks.enter_context(TemporaryDirectory()))
        self.mock(storage, "BTRFS_SYSFS", new=self.sys)
        self.mock(retired, "MD_SYSFS", new=self.sys)
        self.live = "/dev/loop11p5"
        self.rec = {"zone_idx": 4, "part_num": 5, "parts": {"d1": "guid-1"}, "md_uuid": "old"}
        self.part = {"part_num": 5, "part_path": "/dev/loop3p5#detached-d1", "zone_idx": None, "reclaim_failed": True,
                     "quarantine_cleanup": self.rec}
        zone = {"zone_idx": 0, "md_path": "/dev/md100", "members": [{"drive_id": "d0", "part_num": 1}]}
        self.state = {"mountpoint": "/mnt/test", "pool": POOL, "btrfs_uuid": FSID, "zones": [zone],
                      "drives": [{"drive_id": "d1", "status": "removed", "partitions": [self.part]}]}
        info = self.sys / FSID / "devinfo/9"
        info.mkdir(parents=True)
        (info / "missing").write_text("0")
        self.mock(retired.removal, "_mounted_fsid", return_value=FSID)
        self.mock(retired.removal, "_verify_recovery_fs_idle")
        mounted_kernel(self, FSID, [(9, "/dev/md100")])
        self.mock(retired.removal, "btrfs_device_list", return_value=[(9, "/dev/md100")])
        self.mock(retired.removal, "array_uuid", return_value="new")
        self.identified = self.mock(retired.removal, "_partition_id", return_value="guid-1")
        self.mock(retired.removal, "_member_md", return_value="old")
        self.asked = []
        self.mock(retired.quarantine, "_holders", side_effect=lambda path: self.asked.append(path) or set())
        self.clear = self.mock(retired.quarantine, "_clear", return_value=True)
        self.stop = self.mock(retired, "run_cmd")

    def mock(self, obj, attr, **kwargs):
        return self.mocks.enter_context(patch.object(obj, attr, **kwargs))

    def replay(self, found):
        with patch.object(quarantine.removal, "partlabel_path", side_effect=lambda label, _own=None: found.get(label)):
            retired.replay_retired(self.state)

    def test_the_slice_of_a_returned_drive_is_cleared_at_the_node_its_label_names(self):
        self.replay({f"{POOL}_d1_p5": self.live})
        self.assertNotIn("quarantine_cleanup", self.part)
        self.assertEqual(self.clear.call_args.args[1]["part_path"], self.live)
        self.assertEqual(self.identified.call_args.args[1]["part_path"], self.live, "the GUID is checked on that node")
        self.assertEqual(self.asked, [self.live])
        self.assertEqual(self.part["part_path"], "/dev/loop3p5#detached-d1", "the saved path is left to the rebind")

    def test_the_cleanup_waits_while_the_drive_is_away(self):
        for saved in ("/dev/loop3p5#detached-d1", "/dev/loop3p5"):
            with self.subTest(saved=saved):
                self.part["part_path"] = saved
                self.replay({})
                self.assertIn("quarantine_cleanup", self.part)
                self.clear.assert_not_called()
                self.identified.assert_not_called()
                self.assertEqual(self.asked, [])

    def test_a_changed_partition_guid_still_stops_the_cleanup(self):
        self.identified.return_value = "someone-else"
        self.replay({f"{POOL}_d1_p5": self.live})
        self.assertIn("quarantine_cleanup", self.part)
        self.clear.assert_not_called()
