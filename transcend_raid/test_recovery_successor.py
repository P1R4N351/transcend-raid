"""Checkpoint, teardown, and identity boundaries when an evacuated recovery loses another disk."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_recovery_successor as successor
from transcend_sys import TranscendSysError


class RecoverySuccessorTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.ids = [f"d{i}" for i in range(6)]
        self.original = ["d0", "d2", "d3", "d4", "d5"]
        self.selected = ["d0", "d2", "d4", "d5"]
        self.members = {d: {"drive_id": d, "part_num": 1, "part_path": "/dev/"+d} for d in self.ids}
        self.zone = {"zone_idx": 2, "md_path": "/dev/md/trtest_z2", "members": list(self.members.values()),
                     "span_bytes": 64*1024*1024, "raid_level": "raid6", "raid_devices": 6}
        self.pending = {"uuid": "original", "new_uuid": "planned", "recovery_uuid": "first",
                        "recovery_member_ids": self.original.copy(), "remaining": {"0": 3}, "zone_idx": 2,
                        "drive_id": "d0", "fsid": "filesystem", "parts": {d: "guid-"+d for d in self.ids}}
        self.state = {"zones": [{"zone_idx": 0}, self.zone], "btrfs_uuid": "filesystem", "redundancy": "ddr",
                      "pool": "trtest", "pending_remove": self.pending, "drives": [{"drive_id": d,"path": "/dev/"+d} for d in self.ids]}
        self.rows = {d: ("/dev/"+d, "first", None) for d in self.selected}
        self.groups = {}
        self.claim = None
        self.found = {}  # which partitions have a member's name by now
        self.events = []
        self.disk = deepcopy(self.pending)

    def patch(self, obj, field, **kwargs):
        return self.stack.enter_context(patch.object(obj, field, **kwargs))

    def evidence(self, *unused):
        return self.rows.copy(), self.groups.copy(), self.claim

    def save(self):
        self.disk = deepcopy(self.pending)
        self.events.append("save")

    def zero(self, args):
        self.assertEqual(args[:2], ["mdadm", "--zero-superblock"])
        did = args[-1].split("/")[-1]
        self.events.append(("clear", did))
        self.assertNotEqual(self.disk["recovery_uuid"], "first")
        self.rows[did] = (args[-1], None, None)

    def install(self):
        self.patch(successor, "_evidence", side_effect=self.evidence)
        self.patch(successor.removal, "run_cmd", side_effect=self.zero)
        self.patch(successor.removal, "_member_md", side_effect=lambda path: self.rows[path.split("/")[-1]][1])
        self.patch(successor.removal, "_partition_inventory", side_effect=lambda: [{"path": "/dev/"+d, "partuuid": self.found.get(d, "guid-"+d)} for d in self.ids])

    def prepare(self, available=None):
        members = [self.members[d] for d in (self.selected if available is None else available)]
        return successor.prepare(self.state, self.zone, self.pending, members, Mock(), Mock(), self.save)

    def test_precreate_cut_and_return_never_enlarge_chosen_roster(self):
        self.install()
        self.rows = {d: ("/dev/"+d, None, None) for d in self.selected}
        self.assertTrue(self.prepare())
        self.assertEqual(self.events, ["save"])
        self.assertEqual(self.disk["recovery_member_ids"], self.selected)
        self.assertEqual(self.disk["superseded_recoveries"], [{"recovery_uuid": "first", "recovery_member_ids": self.original}])
        self.assertNotEqual(self.disk["recovery_uuid"], "first")
        self.rows["d1"] = ("/dev/d1", "original", None)
        self.rows["d3"] = ("/dev/d3", "first", None)
        self.assertTrue(self.prepare(self.ids))
        self.assertEqual(self.events, ["save"])
        self.assertEqual(self.pending["recovery_member_ids"], self.selected)

    def test_cut_during_clear_reuses_saved_successor_and_preserves_returned_media(self):
        self.install()
        original = self.zero
        def cut(args):
            original(args)
            raise InterruptedError("power cut")
        with patch.object(successor.removal, "run_cmd", side_effect=cut), self.assertRaises(TranscendSysError):
            self.prepare()
        self.assertEqual(self.events, ["save", ("clear", "d0")])
        chosen = self.disk["recovery_uuid"]
        self.pending = deepcopy(self.disk)
        self.state["pending_remove"] = self.pending
        self.rows["d3"] = ("/dev/d3", "first", None)
        self.prepare(self.ids)
        self.assertEqual(self.pending["recovery_uuid"], chosen)
        self.assertEqual(self.events, ["save"]+[("clear",d) for d in self.selected])
        self.assertEqual(self.rows["d3"][1], "first")

    def test_a_disk_that_has_got_the_name_of_a_member_is_not_cleared(self):
        """_evidence looks at one member after another, so it has looked at the others since when one is cleared."""
        self.install()
        self.found = {"d4": "guid-other"}
        with self.assertRaisesRegex(TranscendSysError, "^/dev/d4 is another partition now than when the command began: "):
            self.prepare()
        self.assertEqual(self.events, ["save", ("clear", "d0"), ("clear", "d2")])
        self.found = {}
        self.assertTrue(self.prepare())
        self.assertEqual(self.events, ["save"]+[("clear", d) for d in self.selected], "it goes on when the drive has its name again")

    def test_disappearing_selected_member_is_retryable(self):
        self.install()
        def snapshot(*args):
            if self.events==["save"]:
                self.rows.pop("d5", None)
            return self.evidence()
        with patch.object(successor, "_evidence", side_effect=snapshot), self.assertRaisesRegex(TranscendSysError, "disappeared"):
            self.prepare()
        self.assertEqual(self.events, ["save"])
        prior = self.disk["recovery_uuid"]
        self.prepare(["d0","d2","d4"])
        self.assertNotEqual(self.disk["recovery_uuid"], prior)
        self.assertEqual(self.disk["recovery_member_ids"], ["d0","d2","d4"])
        self.assertEqual([r["recovery_uuid"] for r in self.disk["superseded_recoveries"]], ["first",prior])

    def test_busy_verified_holder_stops_without_any_component_clear(self):
        self.install()
        self.rows = {d: ("/dev/"+d, "first", "md123") for d in self.selected}
        self.groups["/dev/md123"] = ("first", "clean")
        busy = self.patch(successor.removal, "stop_md_zone", side_effect=TranscendSysError("busy"))
        with self.assertRaisesRegex(TranscendSysError, "busy"):
            self.prepare()
        busy.assert_called_once_with("/dev/md123")
        self.assertEqual(self.events, ["save"])

    def test_registered_source_or_reused_uuid_never_touches_arrays(self):
        for roster, registered in [({3:("/dev/md124","first")}, False), ({3:("/dev/md124","survivor")}, True)]:
            with (patch.object(successor.retired, "_mounted_members", return_value=roster),
                  patch.object(successor.removal, "_membership", return_value=registered),
                  patch.object(successor, "_component") as component, self.assertRaises(TranscendSysError)):
                self.prepare()
            component.assert_not_called()
            self.assertEqual(self.events, [])

    def test_foreign_media_or_wrong_predecessor_roster_refuses(self):
        layouts = successor._layouts(self.state,self.zone,self.pending)
        with (patch.object(successor.removal,"partlabel_path",return_value="/dev/d1"),
              patch.object(successor.os.path,"exists",return_value=True),
              patch.object(successor.removal,"_partition_id",return_value="guid-d1"),
              patch.object(successor.quarantine,"_holders",return_value=set()),
              patch.object(successor,"_read_mounts",return_value=set()),
              patch.object(successor.removal,"run_cmd",return_value=CompletedProcess([],0,
                  "MD_UUID=first\nMD_NAME=trtest_z2\nMD_LEVEL=raid6\nMD_DEVICES=5\n",""))):
            for sig in ("foreign","first"):
                with patch.object(successor.removal,"_member_md",return_value=sig), self.assertRaisesRegex(TranscendSysError,"not enrolled"):
                    successor._component(self.state,self.zone,self.pending,layouts,self.members["d1"],Mock())
            with patch.object(successor.removal,"_partition_id",return_value="wrong"), self.assertRaisesRegex(TranscendSysError,"PARTUUID"):
                successor._component(self.state,self.zone,self.pending,layouts,self.members["d1"],Mock())

    def test_a_component_with_a_name_that_mdadm_has_cut_is_the_zones_own(self):
        pool = "p" * 28
        self.state["pool"], self.zone["md_path"] = pool, f"/dev/md/{pool}_z10"
        layouts = successor._layouts(self.state, self.zone, self.pending)
        shape = f"MD_UUID=first\nMD_LEVEL={layouts['first']['raid_level']}\nMD_DEVICES={layouts['first']['raid_devices']}\n"
        with patch.object(successor.removal, "partlabel_path", return_value="/dev/d2"), patch.object(successor.os.path, "exists", return_value=True), \
             patch.object(successor.removal, "_partition_id", return_value="guid-d2"), patch.object(successor.quarantine, "_holders", return_value=set()), \
             patch.object(successor, "_read_mounts", return_value=set()), patch.object(successor.removal, "_member_md", return_value="first"), \
             patch.object(successor.removal, "run_cmd") as examine:
            for shown in (f"{pool}_z1", f"{pool}_z10"):
                examine.return_value = CompletedProcess([], 0, shape + f"MD_NAME={shown}\n", "")
                self.assertEqual(successor._component(self.state, self.zone, self.pending, layouts, self.members["d2"], Mock())[1], "first")
            examine.return_value = CompletedProcess([], 0, shape + f"MD_NAME={pool}_z2\n", "")
            with self.assertRaisesRegex(TranscendSysError, "recovery component name, UUID or recorded geometry changed"):
                successor._component(self.state, self.zone, self.pending, layouts, self.members["d2"], Mock())

    def test_inactive_holder_with_an_extra_slave_is_foreign(self):
        root = Path(self.stack.enter_context(TemporaryDirectory()))
        disk=root/"md123"
        (disk/"slaves").mkdir(parents=True);(disk/"md").mkdir()
        (disk/"md/array_state").write_text("inactive")
        (disk/"slaves/d0").touch();(disk/"slaves/foreign").touch()
        with (patch.object(successor,"MD_SYSFS",root), patch.object(successor.quarantine,"_holders",return_value=set()),
              patch.object(successor,"_read_mounts",return_value=set())):
            with self.assertRaisesRegex(TranscendSysError,"unexpected kernel slaves"):
                successor._verify_holder("/dev/md123",{"/dev/d0"},self.zone,"first",Mock())
            (disk/"slaves/foreign").unlink()
            self.assertEqual(successor._verify_holder("/dev/md123",{"/dev/d0"},self.zone,"first",Mock()),"inactive")

    def test_registration_or_foreign_holder_during_teardown_aborts_before_stop(self):
        self.install()
        for defect in ("registered", "holder"):
            with self.subTest(defect=defect):
                self.events.clear()
                self.pending["recovery_uuid"] = "first"
                self.pending["recovery_member_ids"] = self.original.copy()
                self.pending.pop("superseded_recoveries",None)
                self.rows = {d: ("/dev/"+d, "first", "md123") for d in self.selected}
                self.groups = {"/dev/md123": ("first","clean")}
                calls = []
                def evidence(*args):
                    calls.append(None)
                    if len(calls)==3:
                        if defect=="registered":
                            raise TranscendSysError("registered during recovery")
                        self.groups["/dev/md123"] = ("foreign","clean")
                    return self.evidence()
                with (patch.object(successor, "_evidence",side_effect=evidence),
                      patch.object(successor.removal,"stop_md_zone") as stop, self.assertRaises(TranscendSysError)):
                    self.prepare()
                stop.assert_not_called()
                self.assertEqual(self.events,["save"])

    def test_before_create_requires_all_selected_blank_and_unregistered(self):
        self.rows = {d: ("/dev/"+d, None, None) for d in self.original}
        self.install()
        successor.verify_blank_successor(self.state,self.zone,self.pending,Mock(),Mock())
        for where in ("on-disk","alias","registered"):
            with self.subTest(where=where):
                self.rows["d0"] = ("/dev/d0","first" if where=="on-disk" else None,None)
                self.claim = "/dev/md122" if where=="alias" else None
                error = TranscendSysError("registered") if where=="registered" else None
                with patch.object(successor,"_evidence",side_effect=error or self.evidence), self.assertRaises(TranscendSysError):
                    successor.verify_blank_successor(self.state,self.zone,self.pending,Mock(),Mock())

    def test_history_refuses_repeated_uuid_and_expanding_members(self):
        for entry in ({"recovery_uuid":"first","recovery_member_ids":self.ids},
                      {"recovery_uuid":"prior","recovery_member_ids":self.selected}):
            self.pending["superseded_recoveries"]=[entry]
            with self.subTest(entry=entry),self.assertRaisesRegex(TranscendSysError,"repeat a UUID or do not shrink"):
                successor._layouts(self.state,self.zone,self.pending)

    def test_returned_blank_drive_cannot_expand_committed_members(self):
        self.install()
        self.rows = {d: ("/dev/"+d, None, None) for d in self.ids}
        self.prepare()
        before = deepcopy(self.pending)
        self.prepare(self.ids)
        self.assertEqual(self.pending, before)
        self.assertEqual(self.events, ["save"])
