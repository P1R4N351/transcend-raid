"""Verify single-slot recovery on retry, while preserving the creator's strict guards."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_recovery_identity as identity
import transcend_recovery_successor as successor
import transcend_remove_resume as removal
from transcend_sys import TranscendSysError


class AttachedFaultTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.real = "/dev/md122"
        self.md = "/dev/md/trtest_z2"
        self.ids = ["d0","d2","d3","d4"]
        self.members = [{"drive_id":d,"part_num":1,"part_path":"/dev/"+d} for d in self.ids]
        self.target = {"zone_idx":2,"md_path":self.md,"members":self.members,"raid_devices":4,"raid_level":"raid5"}
        self.journal = {"uuid":"original","new_uuid":"planned","recovery_uuid":"committed","recovery_member_ids":self.ids.copy()}
        self.mark = {"uuid":"committed","drive_id":"d2"}
        self.state = {"zones":[self.target],"drives":[],"pool":"trtest","mountpoint":"/mnt/trtest"}
        self.live = {"present":True,"real_dev":self.real,"raid_disks":4,"level":"raid5","degraded":1,"sync_action":"idle"}
        self.paths = {m["part_path"] for m in self.members}
        self.active = self.paths-{"/dev/d2"}
        self.active_fn = Mock(side_effect=lambda *args,**kwargs:self.active.copy())
        self.rows = {d:("/dev/"+d,"committed","md122") for d in self.ids}
        self.groups={self.real:("committed","faulty:/dev/d2")}
        self.saved = []
        self.disk = None

    def replace(self,obj,name,**kwargs):
        return self.stack.enter_context(patch.object(obj,name,**kwargs))

    def save(self):
        self.saved.append(deepcopy(self.journal))

    def retry(self):
        identity.retry_attached_fault(self.state,self.target,self.journal,Mock(),self.active_fn,self.save)

    def install_recovery(self):
        self.replace(removal,"read_md_state",side_effect=lambda *args:self.live.copy())
        self.replace(removal,"array_uuid",return_value="committed")
        self.witness=self.replace(identity,"_has_working_sibling",return_value=True)
        self.replace(successor,"_evidence",side_effect=lambda *a:(self.rows.copy(),self.groups.copy(),self.real if self.groups else None))
        self.settle=self.replace(successor,"_settle")

    def install_kernel(self):
        root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.replace(successor,"MD_SYSFS",new=root)
        self.replace(successor.quarantine,"_holders",return_value=set())
        self.replace(successor,"_read_mounts",return_value=set())
        self.replace(removal,"read_md_state",side_effect=lambda *a:self.live.copy())
        self.replace(removal,"array_uuid",return_value="committed")
        self.disk=root/"md122"
        (self.disk/"md").mkdir(parents=True)
        (self.disk/"slaves").mkdir()
        (self.disk/"md/array_state").write_text("clean")
        for number,d in enumerate(self.ids):
            (self.disk/"slaves"/d).touch()
            slot=self.disk/"md"/("dev-"+d)
            slot.mkdir()
            (slot/"slot").write_text(str(number))
            (slot/"state").write_text("faulty,blocked" if d=="d2" else "in_sync")

    def verify(self, permitted="committed"):
        return successor._verify_holder(self.real,self.paths,self.target,"committed",self.active_fn,permitted)

    def test_only_proven_retained_fault_and_in_sync_distinct_survivors_qualify(self):
        self.install_kernel()
        self.assertEqual(self.verify(),"faulty:/dev/d2")
        (self.disk/"md/dev-d2/slot").write_text("none")
        self.assertEqual(self.verify(),"faulty:/dev/d2")
        with self.assertRaises(TranscendSysError):
            self.verify(None)
        for flags in ("spare","blocked","faulty,in_sync","faulty,replacement"):
            (self.disk/"md/dev-d2/state").write_text(flags)
            with self.subTest(flags=flags),self.assertRaises(TranscendSysError):
                self.verify()
        (self.disk/"md/dev-d2/state").write_text("faulty")
        (self.disk/"md/dev-d2/slot").write_text("0")
        with self.assertRaises(TranscendSysError):
            self.verify()
        (self.disk/"md/dev-d2/slot").write_text("none")
        (self.disk/"md/dev-d0/state").write_text("spare")
        with self.assertRaises(TranscendSysError):
            self.verify()

    def test_wrong_geometry_partial_recovery_and_unrelated_holders_refuse(self):
        self.install_kernel()
        for changed in ({"level":"raid1"},{"raid_disks":3},{"degraded":2},{"sync_action":"recover"}):
            with patch.dict(self.live,changed),self.subTest(changed=changed),self.assertRaises(TranscendSysError):
                self.verify()
        with patch.object(removal,"array_uuid",return_value="foreign"),self.assertRaises(TranscendSysError):
            self.verify()
        with patch.object(successor,"_read_mounts",return_value={self.real}),self.assertRaises(TranscendSysError):
            self.verify()
        (self.disk/"slaves/foreign").touch()
        with self.assertRaises(TranscendSysError):
            self.verify()

    def test_retry_saves_same_generation_before_stop_and_resumes_after_partial_clear(self):
        self.install_recovery()
        def cut(*args):
            self.assertEqual(self.saved[-1]["attached_recovery_fault"],self.mark)
            self.assertEqual(self.saved[-1]["recovery_uuid"],"committed")
            self.assertEqual(self.saved[-1]["recovery_member_ids"],self.ids)
            raise OSError("simulated crash after save")
        self.settle.side_effect=cut
        with self.assertRaisesRegex(TranscendSysError,"after save"):
            self.retry()
        self.journal=deepcopy(self.saved[-1])
        self.live["present"]=False
        self.groups.clear()
        self.rows={d:("/dev/"+d,None if d=="d0" else "committed",None) for d in self.ids}
        self.settle.side_effect=None
        self.retry()
        self.assertEqual(len(self.saved),1)
        self.assertEqual(self.settle.call_count,2)
        self.assertEqual(self.settle.call_args.args[-3:],(self.ids,None,"committed"))

    def test_sibling_and_enrolled_target_must_agree_before_saving(self):
        self.install_recovery()
        self.witness.return_value=False
        with self.assertRaisesRegex(TranscendSysError,"enrolled drive"):
            self.retry()
        self.witness.return_value=True
        self.rows["d2"]=("/dev/d2","committed","md199")
        with self.assertRaisesRegex(TranscendSysError,"complete enrolled"):
            self.retry()
        self.assertFalse(self.saved)
        self.settle.assert_not_called()

    def test_fresh_healthy_creation_after_checkpoint_is_not_torn_down(self):
        self.install_recovery()
        self.journal["attached_recovery_fault"]=self.mark
        self.live["degraded"]=0
        self.groups[self.real]=("committed","clean")
        self.retry()
        self.settle.assert_not_called()
        self.assertFalse(self.saved)

    def test_new_fault_during_creator_wait_cannot_trigger_wipe_or_registration(self):
        self.install_kernel()
        with (patch.object(removal,"wait_md_idle") as wait,patch.object(removal,"_membership",return_value=False),
              patch.object(identity,"_read_mounts",return_value=set()),patch.object(removal,"run_cmd") as mutate,
              patch.object(identity,"retry_attached_fault") as retry):
            with self.assertRaisesRegex(TranscendSysError,"degraded state"):
                removal._register_recovery(self.state,self.target,self.target,self.journal,self.active_fn,self.real)
            wait.assert_called_once_with(self.real)
            mutate.assert_not_called()
            retry.assert_not_called()

    def test_busy_stop_or_switched_fault_never_clears_any_member(self):
        self.journal["attached_recovery_fault"]=self.mark
        with (patch.object(successor,"_evidence",side_effect=lambda *args:(self.rows.copy(),self.groups.copy(),None)),
              patch.object(removal,"stop_md_zone",side_effect=TranscendSysError("busy")) as stop,
              patch.object(removal,"run_cmd") as clear):
            with self.assertRaisesRegex(TranscendSysError,"busy"):
                successor._settle(self.state,self.target,self.journal,Mock(),self.active_fn,self.ids,None,"committed")
            stop.assert_called_once_with(self.real)
            self.groups[self.real]=("committed","faulty:/dev/d0")
            with self.assertRaisesRegex(TranscendSysError,"faulty recovery slot changed"):
                successor._settle(self.state,self.target,self.journal,Mock(),self.active_fn,self.ids,None,"committed")
            self.assertEqual(stop.call_count,1)
            clear.assert_not_called()

    def test_sibling_witness_requires_label_holder_and_in_sync_slot(self):
        sibling=dict(self.target,zone_idx=1,md_path="/dev/md/trtest_z1")
        self.state["zones"].append(sibling)
        with (patch.object(removal,"partlabel_path",return_value="/dev/d2") as label,
              patch.object(removal,"read_md_state",return_value=self.live),
              patch.object(identity.quarantine,"_holders",return_value={"md122"}) as holders,
              patch.object(identity.quarantine,"_sync_slots",return_value={1}) as slots):
            active=Mock(return_value={"/dev/d2"})
            self.assertTrue(identity._has_working_sibling(self.state,self.target,"d2",active))
            label.return_value="/dev/foreign"
            self.assertFalse(identity._has_working_sibling(self.state,self.target,"d2",active))
            label.return_value="/dev/d2";holders.return_value={"md199"}
            self.assertFalse(identity._has_working_sibling(self.state,self.target,"d2",active))
            holders.return_value={"md122"};slots.return_value=set()
            self.assertFalse(identity._has_working_sibling(self.state,self.target,"d2",active))

    def test_registered_fault_with_marker_adopts_without_unregistered_teardown(self):
        from test_pending_remove_drive_failure import PendingFixture
        import transcend_ops as ops
        with PendingFixture(dead_id="",registered=True,z1_uuid="recovered") as fx:
            fx.sigs={"/dev/loop1p2":"recovered","/dev/loop3p2":"recovered"}
            pending=fx.state["pending_remove"]
            pending.update(recovery_uuid="recovered",recovery_member_ids=["d1","d3"],
                           attached_recovery_fault={"uuid":"recovered","drive_id":"d1"})
            def live(path):
                out=fx._md_state(path)
                if path.endswith("_z1"):
                    out["degraded"]=1
                return out
            def active(path,strict=True):
                return {"/dev/loop3p2"} if path=="/dev/md126" else fx._active_members(path,strict)
            with (patch.object(removal,"read_md_state",side_effect=live),patch.object(ops,"_active_md_members",side_effect=active),
                  patch.object(identity.quarantine,"_sync_slots",return_value={1}),patch.object(identity,"retry_attached_fault") as retry):
                removal.reconcile_degraded_pending_remove(fx.state,ops._drive_present,ops._active_md_members,lambda:None)
                retry.assert_not_called()
            self.assertNotIn("pending_remove",fx.state)
            self.assertFalse(fx.cmds)
