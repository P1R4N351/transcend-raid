"""A public add or replacement must preserve authority to operate on a previously recovered zone."""
import os
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_rebuild_alias as alias
import transcend_recovery_identity as identity
import transcend_recovery_names as names
import transcend_remove_resume as removal
import transcend_replace_journal as replacing
import transcend_sys as storage

MIB = 1024 * 1024


class WidenRecoveryNamesTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(TemporaryDirectory())
        self.zone = dict(zone_idx=0, md_path="/dev/md/trtest_z0", start_byte=4*MIB,
                         span_bytes=64*MIB, usable_bytes=64*MIB, raid_level="raid1", raid_devices=2)
        self.zone["members"] = [dict(drive_id=f"d{i}", part_num=1, part_path=f"/dev/loop{i}p1") for i in range(2)]
        self.state = dict(pool="trtest", mountpoint="/pool", btrfs_uuid="fs", zones=[self.zone], redundancy="sdr",
                          min_zone_bytes=64*MIB, drives=[self.drive(i) for i in range(4)], unprotected_tails=[])
        self.uuid, self.devid = "previous", 7
        self.level, self.width = "raid1", 2
        self.active = {m["part_path"] for m in self.zone["members"]}
        self.present = True
        self.saved, self.actions = [], []
        self.usage = dict(used_bytes=0, device_size_bytes=4*64*MIB,free_est_bytes=4*64*MIB)
        self.configure_operations()

    def drive(self, i):
        p = dict(part_num=1, partuuid=f"guid-d{i}", part_path=f"/dev/loop{i}p1", start_byte=4*MIB,
                 span_bytes=64*MIB, zone_idx=0 if i < 2 else None)
        if i >= 2:
            p["recovery_name"] = dict(zone_idx=0, part_num=1, md_uuid=f"historical-{i}", recovery_uuid="previous",
                                      devid=7, fsid="fs", generations={f"historical-{i}":["raid1",2]},
                                      parts={f"d{j}":f"guid-d{j}" for j in range(4)})
        return dict(drive_id=f"d{i}", path=f"/dev/loop{i}", serial=f"serial{i}", status="online" if i < 2 else "failed",
                    size_bytes=128*MIB, partitions=[p])

    def nothing_detached(self, argv, check):
        self.assertIn(argv[2], [os.path.realpath(zone["md_path"]) for zone in self.state["zones"]])
        self.assertEqual((argv[:2], argv[3:], check), (["mdadm", "--manage"], ["--fail", "detached", "--remove", "detached"], False))

    def mock(self, obj, key, **kw):
        return self.stack.enter_context(patch.object(obj, key, **kw))

    def configure_operations(self):
        self.mock(storage, "MD_SYSFS", new=Path("/dev/null"))  # never the arrays of the machine that runs the tests
        self.mock(ext, "partlabel_path", return_value=None)  # nor its disks
        self.mock(ext, "run_cmd", side_effect=self.nothing_detached)
        self.mock(ext, "stop_md_zone", side_effect=lambda _: self.actions.append("stop"))
        self.mock(ext, "md_member_role", side_effect=lambda _real, part: "in_sync" if part in self.active else None)
        for module in (ops, ext):
            self.mock(module, "validate_target_device", return_value=("/dev/loop4",128*MIB,"serial4"))
            self.mock(module, "write_gpt_partitions", return_value=["/dev/loop4p1"])
        for key, result in (("pool_lock",nullcontext()),("_load_operational_state",self.state),("_is_mounted",True),
                            ("verify_add_zones_healthy",None),("_drive_present",True),("_plan_tail_unlocks",([],[])),
                            ("btrfs_device_count",3),("btrfs_usage",self.usage),("wait_md_idle",None),
                            ("block_size_bytes",1<<30)):
            self.mock(ops,key,return_value=result)
        self.mock(ext,"_preflight_replace_zones")
        self.mock(ext,"_reconcile_recycled_target",return_value=set())
        self.mock(ops,"_active_md_members",side_effect=lambda *_a, **_k:self.active)
        self.mock(ops,"md_member_role",side_effect=lambda _real,part:"spare" if part in self.active else None)
        self.mock(ops,"evacuate_btrfs_device",side_effect=self.evacuate)
        self.mock(ops,"create_md_zone",side_effect=self.create)
        self.mock(ops,"btrfs_devid",side_effect=lambda *_:self.devid)
        self.mock(ops,"run_cmd",side_effect=self.command)
        self.mock(ops,"save_state",side_effect=lambda *_:self.saved.append(deepcopy(self.state)))
        self.mock(ops,"cmd_status",side_effect=self.status)
        for module in (ops,removal):
            self.mock(module,"read_md_state",side_effect=self.live)
        self.mock(identity,"_read_mounts",return_value=set())
        self.mock(rebind,"_partition_inventory",return_value=[])
        self.mock(identity.quarantine,"_holders",return_value=set())
        self.mock(removal,"_mounted_fsid",return_value="fs")
        self.mock(removal,"btrfs_device_list",side_effect=lambda *_a, **_k: [(3,"/dev/md113")]+(
            [(self.devid,self.zone["md_path"])] if self.present else []))
        self.mock(alias,"_md_identity",side_effect=lambda *_:self.uuid)
        self.mock(removal,"array_uuid",side_effect=lambda *_:self.uuid)
        self.mock(removal,"_member_md",side_effect=lambda _:self.uuid)
        self.mock(removal,"_partition_id",side_effect=self.guid)

    def guid(self, pool, member):
        drive=next(d for d in self.state["drives"] if d["drive_id"] == member["drive_id"])
        return drive["partitions"][0]["partuuid"]

    def live(self, path):
        return dict(real_dev=self.zone["md_path"],present=True,level=self.level,raid_disks=self.width,
                    sync_action="idle",degraded=0)

    def status(self, **_):
        views, _, missing = ops._collect_zone_views([self.state["zones"][0]],self.state)
        return dict(state="CRITICAL" if missing else "PROTECTED",zones=views)

    def evacuate(self,*_):
        self.actions.append("evacuate")
        self.present=False

    def create(self,path,level,parts,**kw):
        self.uuid = kw.get("md_uuid") or "random-generated"
        self.level,self.width,self.active = level,len(parts),set(parts)
        return path

    def command(self, argv, **_):
        self.actions.append(tuple(argv))
        if argv[:3] == ["btrfs","device","add"]:
            self.devid,self.present=12,True
        if argv[:2] == ["mdadm","--add"]:
            self.active.add(argv[-1])
        if any(a=="--raid-devices=3" for a in argv):
            self.level,self.width="raid5",3

    def public(self, operator):
        self.before=deepcopy(self.state)
        common=dict(pool="trtest",state_dir=self.tmp,loop_only=True,force_wipe=False)
        if operator=="replace":
            return ops.cmd_replace(old_target="d2",new_device="/dev/loop4",**common)
        return ops.cmd_add(device="/dev/loop4",**common)

    def assert_nothing_durable(self):
        """A refused replace or add may save its own journal, but no zone or receipt changes."""
        receipts=lambda state:[d["partitions"][0].get("recovery_name") for d in state["drives"][2:4]]
        for snapshot in self.saved:
            self.assertEqual(snapshot["zones"],self.before["zones"])
            self.assertEqual(receipts(snapshot),receipts(self.before))

    def check_transition(self,result):
        self.assertEqual(result["state"],"PROTECTED",result)
        receipts=[d["partitions"][0]["recovery_name"] for d in self.state["drives"][2:4]]
        added=self.state["drives"][4]["partitions"][0]
        for i,r in enumerate(receipts,2):
            self.assertEqual((r["recovery_uuid"],r["devid"]),(self.uuid,self.devid))
            self.assertEqual(r["parts"].get("d4"),added["partuuid"])
            self.assertEqual(r["generations"],{f"historical-{i}":["raid1",2]})
        self.assertEqual(names.begin_rebuild(self.state,self.zone,self.zone["md_path"])["uuid"],self.uuid)
        self.assertGreaterEqual(len(self.saved),2)

    def test_public_add_recreated_array_updates_both_receipts(self):
        self.check_transition(self.public("add"))

    def test_public_replace_failed_excluded_drive_updates_both_receipts(self):
        self.check_transition(self.public("replace"))

    def test_nearly_full_online_growth_preserves_uuid_and_devid(self):
        self.usage["used_bytes"]=4*64*MIB
        self.check_transition(self.public("add"))
        self.assertEqual((self.uuid,self.devid),("previous",7))

    def test_foreign_registered_source_refuses_before_evacuating(self):
        self.uuid="wrong"
        with self.assertRaises(ops.TranscendSysError):
            self.public("replace")
        self.assertNotIn("evacuate",self.actions)
        self.assert_nothing_durable()

    def test_failure_on_the_next_zone_leaves_completed_geometry_and_receipts_durable(self):
        self.state["zones"].append(dict(self.zone,zone_idx=1,md_path="/dev/md/trtest_z1"))
        ops.write_gpt_partitions.return_value=["/dev/loop4p1","/dev/loop4p2"]
        widen=ops._widen_existing_zone
        def interrupt(**args):
            if args["z"]["zone_idx"]==1:
                raise ops.TranscendSysError("interrupted second zone")
            return widen(**args)
        with patch.object(ops,"_widen_existing_zone",side_effect=interrupt), self.assertRaisesRegex(ops.TranscendSysError,"second zone"):
            self.public("add")
        # The add journal is saved before and after the table; the last save holds the widened zone.
        checkpoint=self.saved[-1]
        self.assertEqual([m["drive_id"] for m in checkpoint["zones"][0]["members"]],["d0","d1","d4"])
        self.assertEqual(checkpoint["drives"][4]["partitions"][1]["zone_idx"],None)
        for drive in checkpoint["drives"][2:4]:
            self.assertEqual(drive["partitions"][0]["recovery_name"]["recovery_uuid"],self.uuid)

    def test_postcreate_wrong_array_refuses_before_wipe_and_receipt_commit(self):
        create=self.create
        def wrong(*args,**kwargs):
            device=create(*args,**kwargs)
            self.uuid="other"
            return device
        ops.create_md_zone.side_effect=wrong
        with self.assertRaises(ops.TranscendSysError):
            self.public("add")
        self.assertNotIn(("wipefs","-a",self.zone["md_path"]),self.actions)
        self.assert_nothing_durable()

    def test_public_next_remove_advances_both_widened_receipts(self):
        self.check_transition(self.public("add"))
        source=self.uuid
        self.state["zones"].append(dict(self.zone,zone_idx=1,md_path="/dev/md113",members=self.zone["members"][:2]))
        self.mock(ops,"_check_shrink_headroom")
        self.mock(ops,"verify_remove_zone",side_effect=lambda z,*_: self.uuid if z["zone_idx"]==0 else "sibling")
        self.mock(removal,"_shared_fsid",return_value="fs")
        def registered_replacement(state,zone,active,save):
            journal=state["pending_remove"]
            self.assertEqual(journal["uuid"],source)
            self.assertEqual(set(journal["parts"]),{"d0","d1","d4"})
            self.uuid,self.devid=journal["new_uuid"],19
            self.active={m["part_path"] for m in zone["members"] if m["drive_id"]!="d4"}
            self.level,self.width="raid1",2
            return dict(zone,members=zone["members"][:2],raid_level=self.level,raid_devices=self.width)
        self.mock(removal,"process_zone",side_effect=registered_replacement)
        result=ops.cmd_remove(pool="trtest",target="d4",state_dir=self.tmp,loop_only=True)
        self.assertEqual(result["state"],"PROTECTED")
        self.assertEqual(self.state["drives"][4]["status"],"removed")
        for drive in self.state["drives"][2:4]:
            self.assertEqual(drive["partitions"][0]["recovery_name"]["devid"],19)

    def test_assemble_puts_right_a_completed_widen_whose_successor_an_earlier_version_did_not_save(self):
        self.unsaved_successor(registered=True)

    def test_it_stays_critical_when_btrfs_does_not_use_the_array(self):
        self.unsaved_successor(registered=False)

    def unsaved_successor(self, registered):
        original = [deepcopy(d["partitions"][0]["recovery_name"]) for d in self.state["drives"][2:4]]
        self.public("add")
        for drive, stale in zip(self.state["drives"][2:4], original):
            drive["partitions"][0]["recovery_name"] = dict(stale)
        self.mock(ops,"load_state",return_value=self.state)
        self.mock(ops,"_resolve_zone_parts",return_value=list(self.active))
        self.mock(ops,"refresh_device_paths")
        self.mock(ops,"assemble_owned_zone",return_value="/dev/md120")
        self.mock(ops,"_scan_and_mount_pool",return_value="fs")
        self.mock(alias,"read_md_state",side_effect=self.live)
        self.mock(names,"read_md_state",side_effect=self.live)
        if not registered:
            self.mock(removal,"btrfs_device_list",return_value=[(self.devid,"/dev/md121")])
        exists=os.path.exists
        self.mock(alias.os.path,"exists",side_effect=lambda path: path in self.active or exists(path))
        identity.quarantine._holders.side_effect=lambda path: {"md120"} if path in self.active else set()
        result=ops.cmd_assemble(pool="trtest",mountpoint="/pool",state_dir=self.tmp,loop_only=True)
        self.assertEqual(result["state"],"PROTECTED" if registered else "CRITICAL")
        for words in ("recorded recovery identity","could not be put right"):  # what is right now is no warning any more
            self.assertEqual(any(words in message for message in result.get("alias_warnings",[])),not registered)
        self.assertNotIn(self.uuid,[record["recovery_uuid"] for record in original])
        expected=[dict(record,recovery_uuid=self.uuid,devid=self.devid) for record in original] if registered else original
        for state in (self.state,self.saved[-1]):
            self.assertEqual([d["partitions"][0]["recovery_name"] for d in state["drives"][2:4]],expected)

    def test_changed_online_device_id_refuses_before_resize(self):
        self.usage["used_bytes"]=4*64*MIB
        def change_devid(argv,**kw):
            self.command(argv,**kw)
            if any(a=="--raid-devices=3" for a in argv):
                self.devid=10
        ops.run_cmd.side_effect=change_devid
        with self.assertRaisesRegex(ops.TranscendSysError,"before resize"):
            self.public("add")
        self.assertFalse(any(isinstance(a,tuple) and a[:3]==("btrfs","filesystem","resize") for a in self.actions))
        self.assert_nothing_durable()

    def test_mixed_replace_does_not_checkpoint_replaced_while_another_zone_uses_the_drive(self):
        old=self.state["drives"][2]
        member=dict(drive_id="d2",part_num=2,part_path="/dev/loop2p2")
        second=dict(self.zone,zone_idx=1,md_path="/dev/md/trtest_z1",members=[self.zone["members"][0],member])
        self.state["zones"].append(second)
        ext.write_gpt_partitions.return_value=["/dev/loop4p1","/dev/loop4p2"]
        order=[dict(kind="widen",zone_idx=0,part_num=1),dict(kind="slot",zone_idx=1,part_num=2)]  # as an earlier version saved it
        with patch.object(ext,"_journal_steps",return_value=order),patch.object(ext,"_replace_zone_slot",side_effect=ops.TranscendSysError("interrupted slot")):
            with self.assertRaisesRegex(ops.TranscendSysError,"interrupted slot"):
                self.public("replace")
        self.assertTrue(self.saved)
        for snapshot in self.saved:
            self.assertEqual(snapshot["drives"][2]["status"],"failed")
            self.assertIn("d2",[m["drive_id"] for m in snapshot["zones"][1]["members"]])
        self.assertEqual(self.saved[-1]["zones"][0]["raid_devices"],3)

    def test_disagreement_between_one_historical_guid_and_an_enrolled_disk_prevents_widen(self):
        rec = self.state["drives"][3]["partitions"][0]["recovery_name"]
        rec["parts"]["d0"]="different"
        with self.assertRaisesRegex(ops.TranscendSysError,"historical recovery partition"):
            self.public("add")
        self.assertFalse(self.actions)
        self.assert_nothing_durable()

    def test_low_estimated_space_selects_online_grow_despite_raw_headroom(self):
        self.usage.update(device_size_bytes=1021313024,used_bytes=686587904,free_est_bytes=68157440)
        self.zone.update(span_bytes=80*MIB,usable_bytes=80*MIB)
        self.check_transition(self.public("replace"))
        self.assertNotIn("evacuate",self.actions)
        self.assertEqual((self.uuid,self.devid),("previous",7))

    def test_enospc_falls_back_only_while_original_is_registered_and_idle(self):
        self.usage["free_est_bytes"]=240*MIB
        self.mock(removal,"_verify_recovery_fs_idle")
        ops.evacuate_btrfs_device.side_effect=ops.TranscendSysError(
            "command failed (rc=1): btrfs device remove /dev/md120 /pool\nstderr: ERROR: removing device: No space left on device")
        self.check_transition(self.public("replace"))
        removal._verify_recovery_fs_idle.assert_called_once()
        self.assertEqual((self.uuid,self.devid),("previous",7))
        self.assertNotIn("stop",self.actions)

    def test_enospc_with_changed_registration_or_pending_operation_cannot_grow(self):
        self.usage["free_est_bytes"]=240*MIB
        self.mock(removal,"_verify_recovery_fs_idle")
        for change in ("unregistered","new devid","busy"):
            self.present,self.devid=True,7
            removal._verify_recovery_fs_idle.side_effect=ops.TranscendSysError("busy") if change=="busy" else None
            def failure(*_):
                if change=="unregistered":
                    self.present=False
                if change=="new devid":
                    self.devid=98
                raise ops.TranscendSysError("stderr: ERROR: removing device: No space left on device")
            ops.evacuate_btrfs_device.side_effect=failure
            with self.subTest(change=change), self.assertRaises(ops.TranscendSysError):
                self.public("add")
            self.assertFalse(self.actions)
            self.assert_nothing_durable()
            self.state["drives"]=self.state["drives"][:4]

    def test_non_capacity_evacuation_error_does_not_try_online_grow(self):
        self.usage["free_est_bytes"]=240*MIB
        ops.evacuate_btrfs_device.side_effect=ops.TranscendSysError("stderr: ERROR: Input/output error")
        with self.assertRaisesRegex(ops.TranscendSysError,"Input/output"):
            self.public("replace")
        self.assertFalse(self.actions)
        self.assert_nothing_durable()

    def test_absent_estimate_does_not_authorize_evacuation(self):
        del self.usage["free_est_bytes"]
        self.check_transition(self.public("replace"))
        self.assertNotIn("evacuate",self.actions)
        self.assertEqual((self.uuid,self.devid),("previous",7))

    def slot_command(self, argv, **_):
        """mdadm --manage applied to the fixture's kernel view of the zone."""
        self.actions.append(tuple(argv))
        if argv[:2] == ["mdadm", "--manage"]:
            for flag in ("--fail", "--remove", "--replace"):
                if flag in argv:
                    self.active.discard(argv[argv.index(flag) + 1])
            if "--add" in argv:
                self.active.add(argv[argv.index("--add") + 1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def replace_enrolled(self, *, online):
        """Public replace of enrolled member d1 by /dev/loop4 through the real slot replacement."""
        self.assertIn("d1", [m["drive_id"] for m in self.zone["members"]])
        self.assertEqual(len(self.receipts()), 2)
        self.mock(ext, "run_cmd", side_effect=self.slot_command)
        self.mock(ext, "wait_md_idle")
        ops._drive_present.return_value = online
        if online:
            ext._reconcile_recycled_target.return_value = set(self.active)
        else:
            self.active.discard("/dev/loop1p1")
        return ops.cmd_replace(old_target="d1", new_device="/dev/loop4", pool="trtest", state_dir=self.tmp,
                               loop_only=True, force_wipe=False)

    def receipts(self, state=None):
        return [d["partitions"][0]["recovery_name"] for d in (state or self.state)["drives"][2:4]]

    def check_receipts_untouched(self, before):
        self.assertEqual(self.receipts(), before)
        for snapshot in self.saved:
            self.assertEqual(self.receipts(snapshot), before)

    def check_enrolled_replacement(self, online):
        result = self.replace_enrolled(online=online)
        self.assertEqual(result["state"], "PROTECTED", result)
        self.assertEqual([m["drive_id"] for m in self.zone["members"]], ["d0", "d4"])
        added = self.state["drives"][4]["partitions"][0]["partuuid"]
        for receipt in self.receipts():
            self.assertEqual(receipt["parts"].get("d4"), added)
            self.assertEqual(receipt["parts"].get("d1"), "guid-d1")
            # The next cold boot with a returning claimant verifies the live members against this receipt.
            identity.verify_device(self.state, self.zone, receipt, self.zone["md_path"], self.uuid,
                                   ops._active_md_members, registered=True)

    def test_the_zone_that_a_command_has_begun_to_widen_need_not_be_as_it_was_saved(self):
        """The array is the widened one by now, and the pool's file gets that when the step ends. Until then the command has to be able to go on, and status must
        not call the zone missing. Every other zone is still as it was saved."""
        live, step = {"present": True, "real_dev": "/dev/md0", "level": "raid5", "raid_disks": 3}, {"kind": "widen", "zone_idx": 0, "part_num": 1}
        def error(**journal):
            state = dict(self.state, **({"pending_add": {"steps": [], "done": [], **journal}} if journal else {}))
            return names.completed_identity_error(state, self.zone, live)
        for journal in ({}, {"steps": [step]}, {"steps": [dict(step, widen={"phase": "created"})], "done": [0]}, {"steps": [dict(step, zone_idx=1, widen={"phase": "created"})]}):
            with self.subTest(journal):
                self.assertIn("live MD geometry differs from the saved zone", error(**journal) or "")
        self.assertIsNone(error(steps=[dict(step, zone_idx=1), dict(step, widen={"phase": "created"})]))

    def two_disks(self):
        """The command was run with d4 first, and then with d5. Returns the slices of both."""
        for i in (4, 5):
            self.state["drives"].append(dict(drive_id=f"d{i}", path=f"/dev/loop{i}", status="online", partitions=[
                dict(part_num=1, partuuid=f"guid-d{i}", part_path=f"/dev/loop{i}p1", start_byte=4*MIB, span_bytes=64*MIB, zone_idx=None)]))
        return [dict(drive_id=f"d{i}", part_num=1, part_path=f"/dev/loop{i}p1") for i in (4, 5)]

    def receipt_disks(self):
        return [sorted(set(d["partitions"][0]["recovery_name"]["parts"]) - {"d0", "d1", "d2", "d3"}) for d in self.state["drives"][2:4]]

    def goes_on_with_d5(self, *steps, widen=None):
        """The rest of the command, which began with d4. Returns the drives that the zone had in the pool's file when d5 took over."""
        journal, before = dict(old_id=None, new_id="d5", previous_ids=["d4"], done=[], steps=list(steps)), []
        def slot(*, z, giver, new_id, new_part, **_):
            before.extend(m["drive_id"] for m in self.saved[-1]["zones"][0]["members"])
            z["members"] = [dict(m, drive_id=new_id, part_path=new_part) if m["drive_id"] == giver else m for m in z["members"]]
        helpers = dict(save_state=lambda *_: self.saved.append(deepcopy(self.state)), widen_existing_zone=widen, active_md_members=None)
        with patch.object(ext, "_occupants_online", return_value={"d4": True}), patch.object(ext, "_drop_unrecorded"), patch.object(ext, "_slot_step", side_effect=slot), \
             patch.object(ext, "_lost_member", return_value=None), patch.object(ext, "run_cmd"), patch.object(ext, "md_member_role", return_value="in_sync"):
            ext._apply_replace_zones(pool="trtest", state=self.state, journal=journal, parts=["/dev/loop5p1"], drive_rec=self.state["drives"][5], state_dir=self.tmp, helpers=helpers)
        self.assertEqual([m["drive_id"] for m in self.state["zones"][0]["members"]], ["d0", "d1", "d5"])
        self.assertEqual((journal["done"], self.saved[-1]), ([0], self.state))
        return before

    def test_the_receipts_follow_a_widening_to_another_disk(self):
        """The first disk's slice leaves as long as no data is on it. Otherwise the widening ends with it, and the next disk takes its place over. When that is
        cut off, the pool's file already has the zone as it is."""
        first, _second = self.two_disks()
        begun = names.begin_widen(self.state, self.zone, [*self.zone["members"], first], self.zone["md_path"], lambda *_a, **_k: self.active, True)
        self.assertEqual(begun["parts"], {"d0": "guid-d0", "d1": "guid-d1", "d4": "guid-d4"})
        before = deepcopy(self.state)
        def widen(*, state, z, new_drive_id, new_part_path, new_part_num, progress, **_):
            z["members"].append(dict(drive_id=new_drive_id, part_path=new_part_path, part_num=new_part_num))
            for part in names._receipt_parts(state, z):
                part["recovery_name"]["parts"].update(progress["transition"]["parts"])
            return True
        for in_use, receipts, at_takeover in ((False, ["d5"], []), (True, ["d4", "d5"], ["d0", "d1", "d4"])):
            self.state.clear(); self.state.update(deepcopy(before))
            step = dict(kind="widen", zone_idx=0, part_num=1, widen=dict(path="recreate", phase="created", new_id="d4", transition=deepcopy(begun)))
            with self.subTest(in_use=in_use), patch.object(ext, "_earlier_slice_in_use", return_value=in_use):
                self.assertEqual(self.goes_on_with_d5(step, widen=widen), at_takeover)
                self.assertEqual(self.receipt_disks(), [receipts, receipts])

    def test_the_receipts_follow_a_place_that_an_earlier_disk_had_taken(self):
        """The first disk had widened the zone before the command went on with the next one."""
        self.zone["members"].append(self.two_disks()[0])
        self.saved.append(deepcopy(self.state))
        self.assertEqual(self.goes_on_with_d5(dict(kind="widen", zone_idx=0, part_num=1)), ["d0", "d1", "d4"])
        self.assertEqual(self.receipt_disks(), [["d5"], ["d5"]])

    def test_online_replace_of_an_enrolled_member_carries_both_receipts_to_its_slot(self):
        self.check_enrolled_replacement(online=True)
        self.assertIn(("mdadm", "--manage", self.zone["md_path"], "--add", "/dev/loop4p1", "--replace", "/dev/loop1p1", "--with",
                       "/dev/loop4p1"), self.actions)

    def test_replace_of_a_missing_enrolled_member_carries_both_receipts_to_its_slot(self):
        self.check_enrolled_replacement(online=False)

    def test_replacement_guid_recorded_for_another_drive_refuses_before_any_slot_changes(self):
        guid = self.guid
        self.mock(removal, "_partition_id", side_effect=lambda pool, m: "guid-d3" if m["drive_id"] == "d4"
                  else guid(pool, m))
        before = deepcopy(self.receipts())
        with self.assertRaisesRegex(ops.TranscendSysError, "replacement member conflicts"):
            self.replace_enrolled(online=True)
        self.assertFalse([a for a in self.actions if isinstance(a, tuple) and a[:2] == ("mdadm", "--manage")
                          and ("--add" in a or "--replace" in a)])
        self.check_receipts_untouched(before)

    def test_replacement_partition_changing_during_the_slot_leaves_receipts_unchanged(self):
        guid, seen = self.guid, []
        def drifting(pool, m):
            if m["drive_id"] != "d4":
                return guid(pool, m)
            seen.append(m)
            return "guid-early" if len(seen) == 1 else "guid-late"
        self.mock(removal, "_partition_id", side_effect=drifting)
        before = deepcopy(self.receipts())
        with self.assertRaisesRegex(ops.TranscendSysError, "changed during the slot replace"):
            self.replace_enrolled(online=True)
        self.assertEqual(len(seen), 2)
        self.check_receipts_untouched(before)

    def test_a_slot_recorded_with_another_partition_leaves_receipts_unchanged(self):
        slot = ext._replace_zone_slot
        def misrecord(**kw):
            slot(**kw)
            kw["z"]["members"][-1] = dict(kw["z"]["members"][-1], part_path="/dev/loop9p1")
        before = deepcopy(self.receipts())
        with patch.object(ext, "_replace_zone_slot", side_effect=misrecord), \
                self.assertRaisesRegex(ops.TranscendSysError, "not the partition bound"):
            self.replace_enrolled(online=True)
        self.check_receipts_untouched(before)

    def test_resumed_slot_replace_cut_after_the_exchange_carries_both_receipts(self):
        cut = []
        def settle(real):
            if not cut and "/dev/loop4p1" in self.active:
                cut.append(real)
                raise ops.TranscendSysError("cut after the exchange")
        self.mock(ext, "wait_md_idle", side_effect=settle)
        self.mock(ext, "run_cmd", side_effect=self.slot_command)
        ops._drive_present.return_value = True
        ext._reconcile_recycled_target.return_value = set(self.active)
        common = dict(old_target="d1", new_device="/dev/loop4", pool="trtest", state_dir=self.tmp,
                      loop_only=True, force_wipe=False)
        with self.assertRaisesRegex(ops.TranscendSysError, "cut after the exchange"):
            ops.cmd_replace(**common)
        self.assertEqual([m["drive_id"] for m in self.zone["members"]], ["d0", "d1"])
        self.assertIn("/dev/loop4p1", self.active)
        new = next(d for d in self.state["drives"] if d["drive_id"] == "d4")
        self.mock(ext, "validate_enrolled_target", return_value=("/dev/loop4", 128*MIB, "serial4"))
        self.mock(replacing, "disk_partuuids", return_value={p["part_path"]: p["partuuid"] for p in new["partitions"]})
        result = ops.cmd_replace(**common)
        self.assertEqual(result["state"], "PROTECTED", result)
        self.assertEqual([m["drive_id"] for m in self.zone["members"]], ["d0", "d4"])
        added = new["partitions"][0]["partuuid"]
        for receipt in self.receipts():
            self.assertEqual(receipt["parts"].get("d4"), added)
            identity.verify_device(self.state, self.zone, receipt, self.zone["md_path"], self.uuid,
                                   ops._active_md_members, registered=True)
        # The receipts were saved with the step that finished the slot, not later.
        finished = next(s for s in self.saved if 0 in (s.get(replacing.KEY) or {}).get("done", []))
        self.assertEqual([r["parts"].get("d4") for r in self.receipts(finished)], [added, added])
        self.assertEqual(len(cut), 1)
