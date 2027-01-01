"""DDR replacement with a second failed member still attached or already quarantined."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from test_removed_slice_capacity import ReleasedPartitionFixture
import transcend_reclaim as reclaim
import transcend_reclaim_replace as recovery
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_quarantine as quarantine
import transcend_rebind as rebind
import transcend_remove_resume as removal


class SecondSlotTests(ReleasedPartitionFixture):
    def setUp(self):
        # Reuse the same insufficient-headroom fallback exercised by public d2 replacement.
        super().setUp()
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.clean = self.mocks.enter_context(patch.object(reclaim, "quarantine_members", return_value=set()))
        self.mocks.enter_context(patch.object(removal, "evacuate_btrfs_device",
                                              side_effect=AssertionError("evacuation before headroom")))
        self._release()
        self.assertTrue(self._prepare())
        self.devices.return_value = [(7, self.state["zones"][0]["md_path"]), (19, self.zone["md_path"])]
        self.sigs["/dev/loop1p2"] = "same-md"
        with self.assertRaisesRegex(ops.TranscendSysError, "insufficient"):
            reclaim.finish(self.state, self.active_fn, self.save,
                                     Mock(side_effect=ops.TranscendSysError("insufficient")))
        self.mocks.enter_context(patch.object(recovery, "read_md_state", return_value=self.live))
        self.mocks.enter_context(patch.object(recovery, "refresh_device_paths"))
        self._add_second()

    def _add_second(self):
        self.state["redundancy"] = "ddr"
        self.zone["raid_devices"] = self.live["raid_disks"] = 3
        self.live["degraded"] = 2
        self.missing = dict(drive_id="d0", part_num=2, part_path="/dev/loop0p2")
        self.zone["members"].append(self.missing)
        self.sigs[self.missing["part_path"]] = "same-md"
        self.guids["d0"] = "guid-d0"
        self.state["pending_reclaim"]["parts"]["d0"] = "guid-d0"
        second = dict(self.part, part_num=2, part_path="/dev/loop0p2", zone_idx=1)
        second.pop("reclaim_failed", None)
        self.state["drives"][0]["partitions"].append(second)
        self.slots = self.mocks.enter_context(patch.object(quarantine, "_sync_slots", return_value={2}))
        self.holders = self.mocks.enter_context(patch.object(quarantine, "_holders", return_value=set()))

    def _restore(self):
        return recovery.restore_for_replace(self.state, "d2", self.active_fn, True)

    def test_inactive_signed_secondary_member_stays_in_roster(self):
        draft = self._restore()
        members = draft["zones"][1]["members"]
        self.assertEqual({m["drive_id"] for m in members}, {"d0", "d2", "d3"})
        self.assertFalse(any(m.get("quarantined_slot") for m in members))
        self.slots.assert_called()

    def _prior_quarantine(self):
        self.zone["members"].remove(self.missing)
        part = self.state["drives"][0]["partitions"][-1]
        part.update(zone_idx=None, reclaim_failed=True)
        self.state["pending_reclaim"]["fallback"]["quarantined"]["d0"] = 2

    def test_prior_quarantine_preserves_second_replacement_without_reenrolling_disk(self):
        self._prior_quarantine()
        draft = self._restore()
        zone = draft["zones"][1]
        reserved = next(m for m in zone["members"] if m["drive_id"] == "d0")
        self.assertTrue(reserved["quarantined_slot"])
        self.assertTrue(reserved["part_path"].endswith("#detached-d0"))
        self.assertIsNone(draft["drives"][0]["partitions"][-1]["zone_idx"])
        self.assertTrue(draft["drives"][0]["partitions"][-1]["reclaim_failed"])

    def test_cold_rebind_keeps_quarantined_slot_out_of_assembly_and_preserves_cleanup(self):
        self._prior_quarantine()
        draft = self._restore()
        zone = draft["zones"][1]
        saved = next(m for m in zone["members"] if m["drive_id"] == "d0")
        rows = [{"type": "part", "path": part["part_path"], "pkname": drive["path"],
                 "partlabel": f"trtest44_{drive['drive_id']}_p{part['part_num']}"}
                for drive in draft["drives"] for part in drive["partitions"]]
        with patch.object(rebind, "_partition_inventory", return_value=rows):
            rebind.refresh_device_paths(draft, True)
        self.assertEqual(saved["part_path"], "/dev/loop0p2#detached-d0")
        with (patch.object(ops, "partlabel_path", side_effect=lambda label, _own=None: "/dev/" + label) as labels,
              patch.object(ops.os.path, "exists", return_value=True)):
            ops._resolve_zone_parts(draft, zone)
        self.assertNotIn("trtest44_d0_p2", [c.args[0] for c in labels.call_args_list])
        receipt = dict(self.state["pending_reclaim"], post_handoff=True, fallback={"quarantined": {"d0": 2}})
        self.assertEqual(set(quarantine._omitted(draft, zone, receipt)), {"d0"})
        with (patch.object(ext, "run_cmd") as mdadm, patch.object(ext, "wait_md_idle"), patch.object(ext, "md_member_role", side_effect=[None, "in_sync"]),
              patch.object(rebind, "_partition_inventory", return_value=rows)):  # os.close is a mock here, so a real lsblk would never end
            ext._replace_zone_slot(state=draft, z=zone, old_id="d0", new_id="d7", new_part="/dev/newp2",
                                   new_part_num=2, old_online=False, active_md_members_fn=self.active_fn)
        args = [c.args[0] for c in mdadm.call_args_list]
        self.assertIn(["mdadm", "--manage", zone["md_path"], "--add", "/dev/newp2"], args)
        self.assertFalse(any(any("loop0p2" in arg for arg in cmd) for cmd in args))
        self.assertEqual({m["drive_id"] for m in zone["members"]}, {"d2", "d3", "d7"})

    def test_still_held_member_requires_the_original_md_and_an_explicit_fault(self):
        before = deepcopy(self.state)
        self.holders.return_value = {"md126"}
        with (patch.object(quarantine, "read_md_state", return_value=self.live),
              patch.object(Path, "read_text") as flags):
            for value in ("in_sync", "spare", "replacement", "faulty,in_sync", "blocked",
                          "faulty,spare", "faulty,replacement", "faulty,unknown"):
                flags.return_value = value
                with self.subTest(value=value), self.assertRaises(ops.TranscendSysError):
                    self._restore()
            flags.return_value = "faulty"
            self.assertEqual(len(self._restore()["zones"][1]["members"]), 3)
            self.holders.return_value = {"md999"}
            with self.assertRaises(ops.TranscendSysError):
                self._restore()
        self.assertEqual(self.state, before)

    def test_active_or_foreign_quarantined_component_refused_before_handoff(self):
        self._prior_quarantine()
        path = self.missing["part_path"]
        for active, signed in ((True, "same-md"), (False, "foreign")):
            with self.subTest(active=active, signed=signed):
                if active:
                    self.active.add(path)
                self.sigs[path] = signed
                with self.assertRaises(ops.TranscendSysError):
                    self._restore()
                self.active.discard(path)
        self.assertNotIn("quarantined_slot", self.state["zones"][1]["members"][0])

    def test_reenumerated_retired_secondary_must_be_probe_verified_again(self):
        self._prior_quarantine()
        part = self.state["drives"][0]["partitions"][-1]
        self.state["drives"][0]["status"] = "removed"
        part["part_path"] += "#detached-d0"
        def reappear(state, loop_only, **kw):
            drive = state["drives"][0]
            if drive["status"] == "failed":
                drive["partitions"][-1]["part_path"] = "/dev/loop8p2"
        self.sigs["/dev/loop8p2"] = "foreign"
        with patch.object(recovery, "refresh_device_paths", side_effect=reappear):
            with self.assertRaises(ops.TranscendSysError):
                self._restore()

    def _claimant_synced_before_secondary_loss(self):
        self._prior_quarantine()
        claimant = {"drive_id": "d1", "part_num": 2, "part_path": "/dev/loop1p2"}
        self.zone["members"].append(claimant)
        self.state["pending_reclaim"]["fallback"]["quarantined"].pop("d1")
        self.part["zone_idx"] = self.zone["zone_idx"]
        self.part.pop("reclaim_failed")
        self.active.add(claimant["part_path"])
        self.live["degraded"] = 1
        self.slots.return_value = {0, 1}

    def test_synced_claimant_stays_in_service_and_next_exchange_exposes_only_its_spare_extent(self):
        self._claimant_synced_before_secondary_loss()
        draft = self._restore()
        zone = draft["zones"][1]
        self.assertEqual({m["drive_id"] for m in zone["members"]}, {"d1", "d2", "d3"})
        self.assertEqual(zone["raid_devices"], 3)
        self.assertEqual(zone["usable_bytes"], self.zone["usable_bytes"])
        self.assertFalse(any(m.get("quarantined_slot") for m in zone["members"]))
        self.assertEqual(draft["drives"][0]["partitions"][-1]["replacement_tail_zone_idx"], 1)
        self.assertEqual(self.active, {"/dev/loop1p2", "/dev/loop3p2"})
        def create_parts(dev, slices, **kw):
            return [dev + "p" + str(n + 1) for n in range(len(slices))]
        with patch.object(ext, "write_gpt_partitions", side_effect=create_parts) as write:
            old, widening, _, _, fresh, tails = ext._setup_new_drive_for_replace(
                pool=self.state["pool"], state=draft, old_id="d0", new_id="d7", real_new="/dev/loop7",
                size_bytes=draft["drives"][1]["size_bytes"], serial="", plan_tail_unlocks_fn=lambda *_: ([], []))
        self.assertEqual([z["zone_idx"] for z in old], [0])
        self.assertEqual(widening, [])
        self.assertEqual(tails, [{"drive_id": "d7", "part_num": 2, "part_path": "/dev/loop7p2",
                                  "start_byte": zone["start_byte"], "span_bytes": zone["span_bytes"]}])
        self.assertEqual(fresh["partitions"][1]["zone_idx"], None)
        self.assertEqual(write.call_args.args[1].count((zone["start_byte"], zone["span_bytes"])), 1)

    def test_signed_but_unsynced_claimant_cannot_assume_a_data_slot(self):
        self._claimant_synced_before_secondary_loss()
        self.slots.return_value = {1}
        with self.assertRaises(ops.TranscendSysError):
            self._restore()
        self.slots.return_value = {0, 1}
        self.active.remove("/dev/loop1p2")
        self.live["degraded"] = 2
        with self.assertRaises(ops.TranscendSysError):
            self._restore()

    def test_checkpoint_with_a_different_claimant_cannot_duplicate_a_saved_slot(self):
        self._claimant_synced_before_secondary_loss()
        self.state["pending_reclaim"]["drive_id"] = "d99"
        with self.assertRaises(ops.TranscendSysError):
            self._restore()
        self.assertNotIn("replacement_tail_zone_idx", self.state["drives"][0]["partitions"][-1])

    def test_inactive_claimant_cannot_substitute_for_already_detached_secondary(self):
        self._claimant_synced_before_secondary_loss()
        part = self.state["drives"][0]["partitions"][-1]
        part["part_path"] += "#detached-d0"
        self.active.remove("/dev/loop1p2")
        self.slots.return_value = {1}
        self.live["degraded"] = 2
        with self.assertRaisesRegex(ops.TranscendSysError, "reclaimed slot did not remain"):
            self._restore()

    def test_secondary_with_reused_label_and_another_partuuid_refuses_handoff(self):
        self._prior_quarantine()
        self.guids["d0"] = "foreign-guid"
        with self.assertRaisesRegex(ops.TranscendSysError, "identity changed"):
            self._restore()
        self.assertNotIn("replacement_tail_zone_idx", self.state["drives"][0]["partitions"][-1])
