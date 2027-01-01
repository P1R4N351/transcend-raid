"""Planned removal must preserve an intact filesystem on probe and command failures."""
from contextlib import ExitStack
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import transcend_ops as ops
import transcend_remove as guard
import transcend_remove_resume as resume
from transcend_sys import TranscendSysError


class SafeRemovalTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.pool = "trtestremove"
        self.drives = [{"drive_id": f"d{n}", "path": f"/dev/loop{n}", "status": "online", "partitions": []}
                       for n in range(4)]
        self.zones = [
            {"zone_idx": z, "md_path": f"/dev/md/{self.pool}_z{z}", "raid_level": "raid5",
             "raid_devices": 4, "span_bytes": 1 << 26, "start_byte": z << 26,
             "members": [{"drive_id": f"d{d}", "part_path": f"/dev/loop{d}p{z + 1}", "part_num": z + 1}
                         for d in range(4)]}
            for z in range(2)
        ]
        self.state = {"pool": self.pool, "drives": self.drives, "zones": self.zones,
                      "mountpoint": "/unused", "redundancy": "sdr", "unprotected_tails": []}
        self.health = {z["md_path"]: {"present": True, "real_dev": z["md_path"], "degraded": 0,
                                     "sync_action": "idle", "level": "raid5", "raid_disks": 4}
                       for z in self.zones}
        self.active = {z["md_path"]: {m["part_path"] for m in z["members"]} for z in self.zones}
        self.mock(ops, "pool_lock")
        self.mock(ops, "_load_operational_state", return_value=self.state)
        self.mock(ops, "_is_mounted", return_value=True)
        self.mock(ops, "_drive_present", return_value=True)
        self.mock(ops, "_check_shrink_headroom")
        self.mock(ops, "cmd_status")
        self.save = self.mock(ops, "save_state")
        self.probe = self.mock(guard, "read_md_state", side_effect=self.health.__getitem__)
        self.mock(guard, "btrfs_devid", return_value=1)
        self.mock(guard, "array_uuid", return_value="original")
        self.members = self.mock(ops, "_active_md_members", side_effect=lambda p, strict: self.active[p])
        self.command = self.mock(ops, "run_cmd")
        self.evacuate = self.mock(resume, "evacuate_btrfs_device")
        self.wipe = self.mock(resume, "run_cmd")
        self.stop = self.mock(resume, "stop_md_zone")
        self.mock(ops, "btrfs_device_count", return_value=2)
        self.patch_identity_probes()

    def patch_identity_probes(self):
        self.mock(resume, "_shared_fsid", return_value="fsid")
        self.mock(resume, "_mounted_fsid", return_value="fsid")
        self.mock(resume, "_partition_id", side_effect=lambda pool, m: m["part_path"])
        self.mock(resume, "_member_md", return_value="original")
        self.mock(resume, "read_md_state", side_effect=self.health.__getitem__)
        self.mock(resume, "array_uuid", return_value="original")
        self.inventory = self.mock(resume, "btrfs_device_list", return_value=[
            (i + 1, z["md_path"]) for i, z in enumerate(self.zones)])


    def mock(self, module, name, **kwargs):
        return self.stack.enter_context(patch.object(module, name, **kwargs))

    def remove(self):
        ops.cmd_remove(pool=self.pool, target="d0", state_dir="/unused", loop_only=True)

    def assert_untouched(self):
        self.command.assert_not_called()
        self.evacuate.assert_not_called()
        self.stop.assert_not_called()
        self.wipe.assert_not_called()
        self.save.assert_not_called()

    def test_late_degraded_raid5_rejects_healthy_member_before_any_mutation(self):
        self.health[self.zones[-1]["md_path"]]["degraded"] = 1
        with self.assertRaisesRegex(TranscendSysError, "degraded"):
            self.remove()
        self.assert_untouched()

    def test_missing_or_failed_or_incomplete_member_probe_writes_nothing(self):
        late = self.zones[-1]["md_path"]
        for field, value in (("present", False), ("sync_action", "recover"), ("raid_disks", 3)):
            with self.subTest(field=field), patch.dict(self.health[late], {field: value}):
                with self.assertRaises(TranscendSysError):
                    self.remove()
                self.assert_untouched()
        self.active[late].pop()
        with self.assertRaisesRegex(TranscendSysError, "members differ"):
            self.remove()
        self.assert_untouched()
        self.members.side_effect = TranscendSysError("mdadm --detail failed")
        with self.assertRaisesRegex(TranscendSysError, "detail failed"):
            self.remove()
        self.assert_untouched()

    def test_failed_evacuation_stops_before_md_management_or_superblock_clear(self):
        zone = self.zones[-1]
        original = [(i + 1, z["md_path"]) for i, z in enumerate(self.zones)]
        self.inventory.return_value = original
        self.evacuate.side_effect = TranscendSysError("evacuation failed")
        with self.assertRaisesRegex(TranscendSysError, "evacuation failed"):
            self.remove()
        self.evacuate.assert_called_once_with(zone["md_path"], "/unused")
        self.stop.assert_not_called()
        self.wipe.assert_not_called()
        self.assertEqual(self.state["pending_remove"]["uuid"], "original")
        self.assertEqual(self.state["pending_remove"]["phase"], "evacuate")
        self.assertEqual(self.drives[0]["status"], "online")

    def test_a_pool_that_is_too_full_is_told_the_way_on(self):
        """The check before the first zone goes by a plan for the drives that stay. The zones that the pool has can be larger."""
        full = "command failed (rc=1): btrfs device remove /dev/md1 /unused\nstderr: ERROR: error removing device '/dev/md1': No space left on device"
        for error, way_on in ((full, "; the pool is too full to empty zone 1. Delete files or move them away, then run remove again. Until it has ended, the pool takes no other change"),
                              (full.replace("No space left on device", "Input/output error"), "")):
            with self.subTest(error=error[-30:]):
                self.state.pop("pending_remove", None)
                self.evacuate.side_effect = TranscendSysError(error)
                with self.assertRaises(TranscendSysError) as raised:
                    self.remove()
                self.assertEqual(str(raised.exception), error + way_on)
                self.assertEqual(self.state["pending_remove"]["phase"], "evacuate")
                self.stop.assert_not_called()

    def test_failed_evacuation_readback_cannot_stop_or_clear_array(self):
        unchanged = [(i + 1, z["md_path"]) for i, z in enumerate(self.zones)]
        self.inventory.return_value = unchanged
        with self.assertRaisesRegex(TranscendSysError, "still registers"):
            self.remove()
        self.stop.assert_not_called()
        self.wipe.assert_not_called()

    def test_a_zone_that_goes_on_is_built_again_before_the_others_are_given_up(self):
        """A small drive and two large ones: all zones but the first have only the large ones. When one of these leaves, the first one has to be emptied into the others."""
        def zone(idx, level, *drives):
            return dict(self.zones[0], zone_idx=idx, md_path=f"/dev/md/{self.pool}_z{idx}", raid_level=level, raid_devices=len(drives), start_byte=idx << 26,
                        members=[{"drive_id": f"d{d}", "part_path": f"/dev/loop{d}p{idx + 1}", "part_num": idx + 1} for d in drives])

        def process(state, zone, *_):
            order.append(zone["zone_idx"])
            left = [m for m in zone["members"] if m["drive_id"] != "d0"]
            return dict(zone, raid_level="raid1", raid_devices=2, members=left) if len(left) == 2 else None
        for interrupted, expected in ((None, [0, 2, 1]), (1, [1, 0, 2]), (0, [0, 2, 1])):
            with self.subTest(interrupted=interrupted):
                order, zones = [], [zone(0, "raid5", 0, 1, 2), zone(1, "raid1", 0, 1), zone(2, "raid1", 0, 1)]
                self.drives[0]["status"] = "online"
                self.state.update(zones=zones, pending_remove={"drive_id": "d0", "zone_idx": interrupted, "uuid": "original", "phase": "rebuild"})
                self.inventory.side_effect = lambda *_, **__: [(z["zone_idx"] + 1, z["md_path"]) for z in self.state["zones"]]
                with patch.object(ops, "verify_remove_zone", return_value="original"), patch.object(resume, "process_zone", side_effect=process), \
                        patch.object(ops.recovery_names, "advance_removal"), patch.object(resume, "remember_released_slice"), patch.object(ops.rebuild_alias, "require_own_names"):
                    self.remove()
                self.assertEqual((order, [z["zone_idx"] for z in self.state["zones"]]), (expected, [0]))

    def test_retry_refuses_an_array_whose_uuid_changed(self):
        self.state["pending_remove"] = {"drive_id": "d0", "zone_idx": 0, "uuid": "other-uuid"}
        with self.assertRaisesRegex(TranscendSysError, "original md metadata"):
            self.remove()
        self.assert_untouched()

    def test_changed_member_after_evacuation_is_never_zeroed(self):
        zone = deepcopy(self.zones[0])
        pending = {"parts": {m["drive_id"]: m["part_path"] for m in zone["members"]}, "uuid": "original"}
        pending["parts"]["d2"] = "other-partition"
        with patch.object(resume, "_membership", return_value=False), \
             patch.object(resume, "read_md_state", return_value={"present": False}):
            with self.assertRaisesRegex(TranscendSysError, "identity changed"):
                resume._clear_old_zone(self.state, zone, pending, self.members)
        self.wipe.assert_not_called()

    def test_failed_stop_never_clears_old_members(self):
        original = [(i + 1, z["md_path"]) for i, z in enumerate(self.zones)]
        self.evacuate.side_effect = lambda *_: setattr(self.inventory, "return_value", original[:1])
        self.stop.side_effect = TranscendSysError("busy array")
        with self.assertRaisesRegex(TranscendSysError, "busy array"):
            self.remove()
        self.wipe.assert_not_called()
        self.assertEqual(self.state["pending_remove"]["zone_idx"], 1)
        self.assertEqual(self.drives[0]["status"], "online")

    def test_mid_clear_failure_does_not_touch_remaining_members(self):
        zone = self.zones[0]
        pending = {"parts": {m["drive_id"]: m["part_path"] for m in zone["members"]}, "uuid": "original"}
        self.wipe.side_effect = TranscendSysError("wipe failed")
        with patch.object(resume, "_membership", return_value=False), \
             patch.object(resume, "read_md_state", return_value={"present": False}):
            with self.assertRaisesRegex(TranscendSysError, "wipe failed"):
                resume._clear_old_zone(self.state, zone, pending, self.members)
        self.wipe.assert_called_once_with(["mdadm", "--zero-superblock", "/dev/loop0p1"])

    def test_pending_removal_allows_status_but_refuses_other_writers(self):
        # Exercise the unmocked loader directly, with no device side effects.
        self.stack.close()
        self.state["pending_remove"] = {"drive_id": "d0", "zone_idx": 1, "uuid": "original"}
        with patch.object(ops, "load_state", return_value=self.state), \
             patch.object(ops, "refresh_device_paths") as refresh:
            with self.assertRaisesRegex(TranscendSysError, "pending drive removal"):
                ops._load_operational_state("/unused", self.pool, True)
            refresh.assert_not_called()
            self.assertIs(ops._load_operational_state("/unused", self.pool, True, allow_removal=True), self.state)

    def test_zone_not_registered_in_btrfs_refuses_removal_before_first_write(self):
        self.mock(guard, "btrfs_devid", return_value=None)
        with self.assertRaisesRegex(TranscendSysError, "not registered"):
            self.remove()
        self.assert_untouched()

    def test_unaffected_degraded_zone_refuses_removal_before_first_write(self):
        # Btrfs can relocate data to this degraded zone even though d0 is not in it.
        other = self.zones[-1]
        other["members"] = [m for m in other["members"] if m["drive_id"] != "d0"]
        other["raid_devices"] = 3
        health = self.health[other["md_path"]]
        health.update(raid_disks=3, degraded=1)
        self.active[other["md_path"]] = {m["part_path"] for m in other["members"][1:]}
        with self.assertRaisesRegex(TranscendSysError, "degraded"):
            self.remove()
        self.assert_untouched()

    def test_member_replaced_after_identity_probe_is_never_cleared(self):
        zone = self.zones[0]
        pending = {"uuid": "original", "parts": {m["drive_id"]: m["part_path"] for m in zone["members"]}}
        self.mock(resume, "_membership", return_value=False)
        self.mock(resume, "read_md_state", return_value={"present": False})
        self.mock(resume, "_member_md", side_effect=["original"] * len(zone["members"]) + ["foreign"])
        with self.assertRaisesRegex(TranscendSysError, "original md partition changed"):
            resume._clear_old_zone(self.state, zone, pending, self.members)
        self.wipe.assert_not_called()
