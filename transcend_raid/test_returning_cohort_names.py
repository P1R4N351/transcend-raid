"""Returning MD generations, complete inactive cohorts, and kernel-number reuse."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_returning_alias as fixtures
import transcend_ops as ops
import transcend_rebuild_alias as alias
import transcend_recovery_names as names
import transcend_returning_alias as returning
import transcend_returning_group as group
from transcend_sys import TranscendSysError


class ReturningCohortTests(TestCase):
    def setUp(self):
        self.base = fixtures.ReturningAliasTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.base.journal["phase"] = "add"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.entries = returning.records(self.base.state, self.base.zone)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.disk = self.root / "md114"
        (self.disk / "slaves").mkdir(parents=True)
        (self.disk / "md").mkdir()
        (self.disk / "md/array_state").write_text("inactive")
        self.sigs, self.roles, self.guids, self.holders = {}, {}, {}, {}
        for slot, (m, r) in enumerate(self.entries):
            did, p = m["drive_id"], m["part_path"]
            self.sigs[p] = r["md_uuid"]
            self.roles[p] = slot
            self.guids[p] = r["parts"][did]
            self.holders[p] = {"md114"}
            (self.disk / "slaves" / Path(p).name).touch()
        self.patch(group.retired, "MD_SYSFS", new=self.root)
        self.patch(group, "_read_mounts", return_value=set())
        self.patch(group.quarantine, "_holders", side_effect=lambda p: self.holders.get(p, set()))
        self.patch(alias, "_md_identity", side_effect=lambda mode, p, name: self.sigs[p])
        self.patch(alias.removal, "_partition_id", side_effect=lambda pool, m: self.guids[m["part_path"]])
        self.commands = self.patch(group.retired, "run_cmd", side_effect=self.command)

    def patch(self, module, key, **kwargs):
        return self.stack.enter_context(patch.object(module, key, **kwargs))

    def command(self, args, **opts):
        if args[:2] == ["mdadm","--examine"]:
            return SimpleNamespace(stdout=f"Raid Level : raid6\nRaid Devices : 6\nDevice Role : Active device {self.roles[args[2]]}\n")
        self.assertEqual(args, ["mdadm","--stop","/dev/md114"])
        self.holders.clear()
        return SimpleNamespace(returncode=0)

    def release(self, callback=lambda: None):
        group.release(self.base.state, self.base.zone, self.entries, ("/dev/md114",None), {9:("/dev/md115","other")}, callback)

    def test_exact_two_member_original_only_stops_its_own_inactive_holder(self):
        self.release()
        self.assertEqual([c.args[0] for c in self.commands.call_args_list if "--stop" in c.args[0]],
                         [["mdadm","--stop","/dev/md114"]])
        self.assertEqual(set(self.sigs.values()), {"old"})

    def test_extra_slave_or_mixed_generations_cannot_stop(self):
        extra = self.disk / "slaves" / "foreign"
        extra.touch()
        with self.assertRaisesRegex(TranscendSysError, "exact inactive"):
            self.release()
        extra.unlink()
        member = self.entries[1][0]["part_path"]
        self.sigs[member] = "prior"
        layout = self.entries[1][1]["generations"]["prior"]
        self.patch(group, "_role", side_effect=lambda path, supplied: self.roles[path])
        with self.assertRaisesRegex(TranscendSysError,"one distinct"):
            self.release()
        self.assertNotEqual(layout, [])
        self.assertFalse(any("--stop" in c.args[0] for c in self.commands.call_args_list))

    def test_changed_guid_geometry_role_or_active_state_never_stops(self):
        second = self.entries[1][0]["part_path"]
        first = self.entries[0][0]["part_path"]
        for field in ("guid", "geometry", "duplicate slot", "active", "holder after recheck"):
            with self.subTest(field=field), ExitStack() as stack:
                if field == "guid":
                    stack.enter_context(patch.dict(self.guids,{second:"changed"}))
                elif field == "geometry":
                    stack.enter_context(patch.dict(self.entries[1][1]["generations"],old=["raid5",5]))
                elif field == "duplicate slot":
                    stack.enter_context(patch.dict(self.roles,{second:self.roles[first]}))
                elif field == "active":
                    (self.disk/"md/array_state").write_text("clean")
                def recheck():
                    if field == "holder after recheck":
                        self.holders[second] = {"md114","md120"}
                with self.assertRaises(TranscendSysError):
                    self.release(recheck)
                self.assertFalse(any("--stop" in c.args[0] for c in self.commands.call_args_list))
                (self.disk/"md/array_state").write_text("inactive")

    def test_missing_map_uuid_uses_signed_component_and_preserves_legacy_singleton(self):
        member, record = self.entries[0]
        path = member["part_path"]
        for signed, needs in (("old", False), ("planned", True), ("foreign", True)):
            with self.subTest(signed=signed), patch.dict(self.sigs, {path: signed}):
                self.assertEqual(group.needs_generation_proof([(member, record)], ("/dev/md114", None), "trtest_z3"), needs)
        legacy = dict(record)
        del legacy["generations"]
        self.assertFalse(group.needs_generation_proof([(member, legacy)], ("/dev/md114", None), "trtest_z3"))
        with self.assertRaisesRegex(TranscendSysError, "not enrolled"):
            group.release(self.base.state, self.base.zone, [(member, legacy), self.entries[1]],
                          ("/dev/md114", None), {}, lambda: None)
        self.assertFalse(any("--stop" in c.args[0] for c in self.commands.call_args_list))

    def test_the_geometry_of_an_unrecorded_slice_is_read_from_its_superblock(self):
        path = self.entries[0][0]["part_path"]
        self.assertEqual(group.layout(path), ["raid6", 6])
        for text in ("Raid Devices : 6\n", "Raid Level : raid6\n", "Raid Level : raid6\nRaid Devices : 6\nRaid Devices : 5\n", ""):
            with self.subTest(text=text), patch.object(group.retired, "run_cmd", return_value=SimpleNamespace(stdout=text)):
                self.assertIsNone(group.layout(path))

    def test_planned_uuid_requires_drive_membership_and_rebuild_or_add_phase(self):
        self.base.journal.update(recovery_member_ids=["d1","d2","d4","d5"],superseded_recoveries=[])
        for phase, allowed in (("add",True),("rebuild",True),("clear",False)):
            with self.subTest(phase=phase), patch.dict(self.base.journal,phase=phase):
                generations = {m["drive_id"]:r["generations"] for m,r in returning.records(self.base.state,self.base.zone)}
                self.assertNotIn("planned", generations["d0"])
                self.assertEqual("planned" in generations["d3"], allowed)


class UdevRecoveryNameTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "canonical"
        self.uid = "01234567:89abcdef:01234567:89abcdef"
        self.actual = {1:"/dev/md123",4:"/dev/md125"}
        self.roster = {3:("/dev/md123","other"),7:("/dev/md125",self.uid)}
        self.zone = {"md_path":str(self.path),"zone_idx":4,"raid_level":"raid5","raid_devices":3}
        self.part = {"zone_idx":None,"recovery_name":{"zone_idx":4,"recovery_uuid":self.uid}}
        self.state = {"zones":[{"zone_idx":1,"md_path":"/dev/md/test_z1"},self.zone],
                      "drives":[{"partitions":[self.part]}],"btrfs_uuid":"fs","pool":"test"}

    def test_manual_numeric_link_can_be_removed_only_for_proven_sibling(self):
        self.path.symlink_to("/dev/md123")
        with patch.object(alias,"_md_identity",return_value="other"), patch.object(alias,"run_cmd") as info:
            info.return_value.stdout = str(self.path)
            with self.assertRaisesRegex(TranscendSysError,"udev owns"):
                names.discard_reused_number(self.state,self.zone,"/dev/md125",self.roster,self.actual)
            self.assertTrue(self.path.is_symlink())
            info.return_value.stdout = "md/test_z1"
            names.discard_reused_number(self.state,self.zone,"/dev/md125",{},self.actual)
            self.assertTrue(self.path.is_symlink())
            names.discard_reused_number(self.state,self.zone,"/dev/md125",self.roster,self.actual)
        self.assertFalse(self.path.is_symlink())

    def test_bound_name_follows_udev_uuid_and_never_points_at_reused_numeric_device(self):
        original, replacement, stable = (self.root/n for n in ("md122","md127","udev-uuid"))
        original.touch(); replacement.touch()
        stable.symlink_to(original)
        def actual(*args):
            return (str(self.path.resolve()),None) if self.path.is_symlink() else (None,None)
        with patch.object(names,"_stable_link",return_value=str(stable)), patch.object(names,"claim",side_effect=actual):
            names.bind(str(self.path),str(original),self.uid)
        self.assertEqual(self.path.readlink(), stable)
        stable.unlink()
        self.assertFalse(self.path.exists())
        stable.symlink_to(replacement)
        self.assertEqual(self.path.resolve(), replacement)

    def test_status_and_writes_refuse_wrong_md_even_if_kernel_geometry_matches(self):
        self.zone.update(usable_bytes=1024,members=[])
        live = {"present":True,"real_dev":"/dev/md123","level":"raid5","raid_disks":3,"degraded":0,"sync_action":"idle"}
        for geometry_matches in (True,False):
            with (self.subTest(geometry_matches=geometry_matches), patch.dict(live,raid_disks=3 if geometry_matches else 4),
                  patch.object(ops,"read_md_state",return_value=live), patch.object(alias,"_md_identity",return_value="other"),
                  patch.object(ops,"load_state",return_value=dict(self.state,zones=[self.zone])),
                  patch.object(ops.removal,"account_free_partitions"), patch.object(ops,"refresh_device_paths")):
                views, degraded, missing = ops._collect_zone_views([self.zone],self.state)
                self.assertEqual((missing,degraded,views[0]["sync_action"]),(1,0,"missing"))
                self.assertIn("assemble",views[0]["identity_error"])
                with self.assertRaisesRegex(TranscendSysError,"restore"):
                    ops._load_operational_state("/mock","trtest",True)
                self.assertIn("zones",ops._load_operational_state("/mock","trtest",True,read_only=True))

    def test_registered_removal_replaces_a_receipt_only_for_its_proved_next_generation(self):
        journal={"uuid":self.uid,"new_uuid":"next","fsid":"fs"}
        updated=dict(self.zone,raid_level="raid1",raid_devices=2)
        with patch.object(returning,"_registered_identity",return_value=("other",9)), self.assertRaises(TranscendSysError):
            names.advance_removal(self.state,self.zone,updated,journal)
        self.assertEqual(self.part["recovery_name"]["recovery_uuid"], self.uid)
        with patch.object(returning,"_registered_identity",return_value=("next",9)):
            names.advance_removal(self.state,self.zone,updated,journal)
        self.assertEqual((self.part["recovery_name"]["recovery_uuid"],self.part["recovery_name"]["devid"]),("next",9))
        with patch.dict(journal,uuid="next"):
            names.advance_removal(self.state,updated,None,journal)
        self.assertNotIn("recovery_name",self.part)
