"""D2 regressions for registered-array repair with an interrupted, journalled slot add."""
from contextlib import ExitStack
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_ops as ops
import transcend_reclaim as reclaim
import transcend_remove_resume as removal
from test_pending_remove_drive_failure import _make_state, MIB


class ReleasedPartitionFixture(TestCase):
    def setUp(self):
        s = self.state = _make_state("trtest44", {"drive_id": "d1", "zone_idx": 1,
                                                  "new_uuid": "same-md", "parts": {"d1": "guid-d1"}})
        self.zone = s["zones"][1]
        self.zone.update(raid_level="raid1", raid_devices=2, usable_bytes=60 * MIB)
        self.zone["members"] = [m for m in self.zone["members"] if m["drive_id"] != "d1"]
        self.part = s["drives"][1]["partitions"][1]
        self.survivors = {"d0", "d1", "d3"}
        s["drives"][2]["status"] = "removed"
        self.active = {"/dev/loop3p2"}
        self.sigs = {"/dev/loop3p2": "same-md"}
        self.guids = {"d1": "guid-d1", "d3": "guid-d3"}
        self.live = {"present": True, "level": "raid1", "raid_disks": 2, "sync_action": "idle",
                     "real_dev": "/dev/md126", "degraded": 1}
        self.receipts = []
        def save():
            self.receipts.append(deepcopy(self.state))
        self.save = save
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        def mock(ns, name, **kw):
            return mocks.enter_context(patch.object(ns, name, **kw))
        mock(removal, "_partition_id", side_effect=lambda pool, m: self.guids[m["drive_id"]])
        mock(removal, "_member_md", side_effect=self.sigs.get)
        self.claim = mock(removal.os, "open", return_value=34)
        mock(removal.os, "close")
        self.mount = mock(removal, "_mounted_fsid", return_value="fsid-1")
        self.devices = mock(removal, "btrfs_device_list", return_value=[(19, self.zone["md_path"])])
        self.uuid = mock(removal, "array_uuid", return_value="same-md")
        mock(reclaim, "read_md_state", return_value=self.live)
        self.active_fn = Mock(side_effect=lambda *a, **kw: self.active.copy())
        self.idle = mock(reclaim, "wait_md_idle")
        def add(cmd):
            self.assertEqual(cmd, ["mdadm", "--manage", "/dev/md126", "--add", "/dev/loop1p2"])
            self.assertTrue(self.receipts[-1]["pending_reclaim"])
            self.active.add(cmd[-1])
            self.sigs[cmd[-1]] = "same-md"
            self.live["degraded"] = 0
        self.add = mock(reclaim, "run_cmd", side_effect=add)

    def _release(self, between=False):
        if between:
            removal.remember_released_slice(self.state, self.zone, self.state["pending_remove"])
            self.state["pending_remove"] = {"drive_id": "d1", "zone_idx": None}
        removal._sync_orphan_partitions(self.state, "d1", lambda _: True)
        del self.state["pending_remove"]

    def _prepare(self):
        return reclaim.prepare(self.state, self.zone, self.survivors, self.active_fn, self.save)


class ReleasedPartitionTests(ReleasedPartitionFixture):
    def test_cancelled_remove_restores_registered_mirror_once(self):
        self._release()
        self.assertTrue(self._prepare())
        reclaim.finish(self.state, self.active_fn, self.save)
        self.assertEqual(self.zone["usable_bytes"], 60 * MIB)
        self.assertEqual(self.part["zone_idx"], 1)
        self.assertEqual({m["drive_id"] for m in self.zone["members"]}, {"d1", "d3"})
        self.assertNotIn("pending_reclaim", self.state)
        self.assertEqual(self.state["unprotected_tails"], [])
        self.assertFalse(self._prepare())
        self.add.assert_called_once()

    def test_between_zone_receipt_survives_sigkill_after_add(self):
        self._release(between=True)
        self.assertTrue(self._prepare())
        self.idle.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            reclaim.finish(self.state, self.active_fn, self.save)
        self.state = deepcopy(self.receipts[-1])
        self.assertEqual(self.state["unprotected_tails"], [])
        self.assertEqual(self.state["drives"][1]["partitions"][1]["zone_idx"], 1)
        self.idle.side_effect = None
        reclaim.finish(self.state, self.active_fn, self.save)
        self.assertNotIn("pending_reclaim", self.state)
        self.add.assert_called_once()

    def test_previously_healed_pool_excludes_tails_on_retired_drives(self):
        for status in ("removed", "failed", "replaced"):
            with self.subTest(status=status):
                drive = next(d for d in self.state["drives"] if d["drive_id"] == "d2")
                drive["status"] = status
                present_tail = {"drive_id": "d3", "start_byte": 256 * MIB, "span_bytes": 64 * MIB}
                self.state["unprotected_tails"] = [dict(present_tail, drive_id="d2"), present_tail]
                removal.account_free_partitions(self.state)
                self.assertIn(present_tail, self.state["unprotected_tails"])
                self.assertFalse(any(t["drive_id"] == "d2" for t in self.state["unprotected_tails"]))

    def test_legacy_orphan_reported_without_automatic_write(self):
        self.state.pop("pending_remove")
        self.part["zone_idx"] = None
        for _ in range(2):
            removal.account_free_partitions(self.state)
        self.assertEqual([(t["drive_id"], t["span_bytes"]) for t in self.state["unprotected_tails"]],
                         [("d1", 64 * MIB)])
        self.assertFalse(self._prepare())
        self.add.assert_not_called()

    def test_foreign_guid_signature_and_holder_refused_before_write(self):
        self._release()
        self.guids["d1"] = "foreign-guid"
        with self.assertRaises(ops.TranscendSysError):
            self._prepare()
        self.guids["d1"] = "guid-d1"
        self.sigs["/dev/loop1p2"] = "foreign-md"
        with self.assertRaises(ops.TranscendSysError):
            self._prepare()
        self.sigs.pop("/dev/loop1p2")
        self.claim.side_effect = OSError("busy")
        with self.assertRaises(ops.TranscendSysError):
            self._prepare()
        self.assertEqual(self.receipts, [])
        self.add.assert_not_called()

    def test_wrong_registered_device_or_array_refuses_replay(self):
        self._release()
        self.assertTrue(self._prepare())
        self.devices.return_value = [(20, self.zone["md_path"])]
        with self.assertRaises(ops.TranscendSysError):
            reclaim.finish(self.state, self.active_fn, self.save)
        self.devices.return_value = [(19, self.zone["md_path"])]
        self.uuid.return_value = "foreign-md"
        with self.assertRaises(ops.TranscendSysError):
            reclaim.finish(self.state, self.active_fn, self.save)
        self.assertIn("pending_reclaim", self.state)
        self.add.assert_not_called()

    def test_boot_parts_uses_recorded_ids_before_and_after_add(self):
        self._release()
        self.assertTrue(self._prepare())
        self.assertEqual(reclaim.boot_parts(self.state, self.zone), ["/dev/loop3p2"])
        self.sigs["/dev/loop1p2"] = "same-md"
        self.assertEqual(set(reclaim.boot_parts(self.state, self.zone)), {"/dev/loop1p2", "/dev/loop3p2"})
        self.sigs["/dev/loop1p2"] = "different-md"
        with self.assertRaises(ops.TranscendSysError):
            reclaim.boot_parts(self.state, self.zone)
        self.guids["d1"] = "foreign-guid"
        with self.assertRaises(ops.TranscendSysError):
            reclaim.boot_parts(self.state, self.zone)

    def test_monitor_finishes_healthy_pending_and_other_mutators_refuse(self):
        self._release()
        self.assertTrue(self._prepare())
        with patch.object(ops, "load_state", return_value=self.state):
            for allow_removal in (True, False):
                with self.assertRaisesRegex(ops.TranscendSysError, "run reprotect"):
                    ops._load_operational_state("/tmp", "trtest44", True, allow_removal=allow_removal)
            with self.assertRaisesRegex(ops.TranscendSysError, "run reprotect"):
                ops.cmd_scrub(pool="trtest44", state_dir="/tmp", loop_only=True)
        healthy = {"degraded_zones": 0, "missing_zones": 0, "mounted": True}
        with (patch.object(ops, "cmd_status", return_value=dict(healthy, pending_reclaim=self.state["pending_reclaim"])),
              patch.object(ops, "cmd_reprotect", return_value=dict(healthy)) as retry):
            result = ops.cmd_monitor(pool="trtest44", state_dir="/tmp", loop_only=True)
            self.assertEqual(result["action"], "auto_reprotected")
            retry.assert_called_once()
