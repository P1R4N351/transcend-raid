"""Verify the maintenance state after existing arrays recover in a different bay order."""
from contextlib import ExitStack
from copy import deepcopy
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_assemble as assembly
import transcend_rebind as binding
from transcend_sys import TranscendSysError


def part(number, path):
    return {"part_num": number, "part_path": path}


def row(pool, did, number, disk):
    return {"partlabel": f"{pool}_{did}_p{number}", "type": "part",
            "path": f"{disk}p{number}", "pkname": disk}


class RecoveryMountTests(unittest.TestCase):
    def test_first_mount_failure_retries_registration_then_mounts(self):
        calls = []

        def command(argv, **kwargs):
            calls.append(argv[0])
            rc = int(argv[0] == "mount" and calls.count("mount") == 1)
            return CompletedProcess(argv, rc, stderr="late registration" if rc else "")

        fsid = "edd7f586-7f3d-456e-8119-cabb4fbe18a4"
        with TemporaryDirectory() as scratch, patch.object(assembly, "_shared_fsid", return_value=fsid), \
             patch.object(assembly, "_mounted_fsid", side_effect=[None, None, None, fsid]), \
             patch.object(assembly, "run_cmd", side_effect=command), patch.object(assembly.time, "sleep") as sleep:
            ops._scan_and_mount_pool("trtestretry", scratch, ["/dev/md125"], fsid)
        self.assertEqual(calls, ["btrfs", "udevadm", "mount", "btrfs", "udevadm", "mount"])
        sleep.assert_called_once_with(1)


class RecoveryStateTests(unittest.TestCase):
    def setUp(self):
        self.pool = "trtestswap"
        self.state = {
            "schema": ops.STATE_SCHEMA, "mountpoint": "/unused", "pool": self.pool, "redundancy": "sdr",
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop0", "status": "online", "partitions": [
                    part(1, "/dev/loop0p1"), part(2, "/dev/loop0p2")]},
                {"drive_id": "d1", "path": "/dev/loop1", "status": "online", "partitions": [part(1, "/dev/loop1p1")]},
                {"drive_id": "d2", "path": "/dev/loop2", "status": "failed", "partitions": [part(1, "/dev/loop2p1")]},
                {"drive_id": "d3", "path": "/dev/loop3", "status": "removed", "partitions": [part(1, "/dev/loop3p1")]},
            ],
            "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtestswap_z0", "members": [
                {"drive_id": f"d{i}", **part(1, f"/dev/loop{i}p1")} for i in range(3)]}],
            "unprotected_tails": [{"drive_id": "d0", **part(2, "/dev/loop0p2")},
                                 {"drive_id": "d1", **part(None, None)}]
        }
        self.rows = [
            row(self.pool, "d0", 1, "/dev/loop4"), row(self.pool, "d0", 2, "/dev/loop4"),
            row(self.pool, "d1", 1, "/dev/loop3"), row("foreign", "d0", 1, "/dev/loop2"),
            row("foreign", "d1", 1, "/dev/loop0"),
        ]
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        self.scratch = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.object(binding, "_partition_inventory", return_value=self.rows))
        stack.enter_context(patch.object(ops, "read_md_state", return_value={"present": True}))
        stack.enter_context(patch.object(ops, "cmd_status"))
        stack.enter_context(patch.object(ops, "_note_use"))
        stack.enter_context(patch.object(ops, "run_cmd"))
        stack.enter_context(patch.object(ops, "_resolve_zone_parts", return_value=[]))
        stack.enter_context(patch.object(ops, "assemble_owned_zone", return_value="/dev/md123"))
        self.mount = stack.enter_context(patch.object(ops, "_scan_and_mount_pool",
                                                     return_value="edd7f586-7f3d-456e-8119-cabb4fbe18a4"))

    def assemble(self):
        ops.save_state(self.scratch, self.pool, self.state)
        ops.cmd_assemble(pool=self.pool, mountpoint="/unused", state_dir=self.scratch, loop_only=True)
        return ops.load_state(self.scratch, self.pool)

    def test_same_mountpoint_preassembled_zones_rebind_every_view(self):
        saved = self.assemble()
        drives = saved["drives"]
        self.assertEqual(drives[0]["path"], "/dev/loop4")
        self.assertEqual([p["part_path"] for p in drives[0]["partitions"]], ["/dev/loop4p1", "/dev/loop4p2"])
        self.assertEqual(drives[1]["path"], "/dev/loop3")
        self.assertEqual(saved["unprotected_tails"][0]["part_path"], "/dev/loop4p2")
        self.assertIsNone(saved["unprotected_tails"][1]["part_path"])
        members = saved["zones"][0]["members"]
        self.assertEqual([m["part_path"] for m in members[:2]], ["/dev/loop4p1", "/dev/loop3p1"])
        self.assertEqual(members[2]["part_path"], drives[2]["partitions"][0]["part_path"])
        self.assertEqual(drives[2]["status"], "failed")
        self.assertTrue(drives[2]["path"].endswith("#detached-d2"))
        self.assertEqual(ops._find_drive_record(saved, "d2"), drives[2])
        self.assertEqual(ops._find_drive_record(saved, "/dev/loop3"), drives[1])
        self.assertEqual(drives[3]["status"], "removed")
        self.state = saved
        self.assertEqual(self.assemble(), saved)

    def test_partial_or_duplicate_identity_stops_before_mount_and_save(self):
        bad_rows = [self.rows[:-1] + [row(self.pool, "d0", 1, "/dev/loop6")],
                    [r for r in self.rows if r["partlabel"] != f"{self.pool}_d0_p2"]]
        for rows in bad_rows:
            with self.subTest(rows=rows), patch.object(binding, "_partition_inventory", return_value=rows):
                with self.assertRaises(TranscendSysError):
                    self.assemble()
                self.mount.assert_not_called()
                self.assertEqual(ops.load_state(self.scratch, self.pool), self.state)

    def test_maintenance_after_recovery_uses_rebound_partition_nodes(self):
        self.assemble()
        self.stack.enter_context(patch.object(ops, "_is_mounted", return_value=True))
        self.stack.enter_context(patch.object(ops, "_drive_present", return_value=True))
        self.stack.enter_context(patch.object(ops, "_check_shrink_headroom"))
        self.stack.enter_context(patch.object(ops, "verify_remove_zone", return_value="verified-uuid"))
        receipt = {"drive_id": "d0", "zone_idx": 0, "uuid": "original", "fsid": "fsid", "phase": "evacuate"}
        with patch.object(ops.removal, "begin", return_value=receipt), \
             patch.object(ops.removal, "process_zone", return_value=None) as evacuate:
            ops.cmd_remove(pool=self.pool, target="d0", state_dir=self.scratch, loop_only=True)
        zone = evacuate.call_args.args[1]
        outgoing = [m["part_path"] for m in zone["members"] if m["drive_id"] == "d0"]
        self.assertEqual(outgoing, ["/dev/loop4p1"])
        # The unprotected tail and the foreign disk at the old bay never go to mdadm.
        self.assertNotIn("/dev/loop4p2", outgoing)
        self.assertNotIn("/dev/loop0p1", outgoing)

    def test_occupied_unidentified_slot_refuses_maintenance_mapping(self):
        rows = [r for r in self.rows if r["partlabel"] != "foreign_d0_p1"]
        with patch.object(binding, "_partition_inventory", return_value=rows), patch.object(binding.os.path, "exists", return_value=True):
            with self.assertRaisesRegex(TranscendSysError, "occupied slot"):
                binding.refresh_device_paths(deepcopy(self.state), True)


    def test_operational_load_isolates_blank_replaced_slot_without_error(self):
        rows = [r for r in self.rows if r["partlabel"] != "foreign_d0_p1"]
        with patch.object(binding, "_partition_inventory", return_value=rows), patch.object(binding.os.path, "exists", return_value=True):
            with self.assertRaises(TranscendSysError):
                binding.refresh_device_paths(deepcopy(self.state), True)
            ops.save_state(self.scratch, self.pool, self.state)
            rebound = ops._load_operational_state(self.scratch, self.pool, True)
        self.assertEqual(rebound["drives"][2]["path"], "/dev/loop2#detached-d2")
        self.assertEqual(rebound["zones"][0]["members"][2]["part_path"], "/dev/loop2p1#detached-d2")


    def test_duplicate_partlabel_raises_ambiguous(self):
        rows = list(self.rows) + [row(self.pool, "d0", 1, "/dev/loop5")]
        with patch.object(binding, "_partition_inventory", return_value=rows):
            with self.assertRaisesRegex(TranscendSysError, "ambiguous partition identity"):
                binding.refresh_device_paths(deepcopy(self.state), True)

if __name__ == "__main__":
    unittest.main()
