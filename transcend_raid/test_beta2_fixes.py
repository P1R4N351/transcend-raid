#!/usr/bin/env python3
"""Targeted unit tests for monitor scrub_due reporting, replace tail preservation, and DDR reprotect ordering."""
import unittest
from copy import deepcopy
from unittest.mock import patch

import transcend_ops as ops
import transcend_replace_journal as replacing


def _base_state(redundancy="sdr"):
    mib = 1024 * 1024
    return {
        "schema": "transcendraid.pool/v1",
        "pool": "t",
        "redundancy": redundancy,
        "mountpoint": "/mnt/t",
        "min_zone_bytes": 64 * mib,
        "drives": [
            {"drive_id": "d0", "path": "/dev/loop0", "size_bytes": 512 * mib, "status": "online",
             "partitions": [{"part_num": 1, "part_path": "/dev/loop0p1", "start_byte": mib, "span_bytes": 128 * mib}]},
            {"drive_id": "d1", "path": "/dev/loop1", "size_bytes": 512 * mib, "status": "online",
             "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": mib, "span_bytes": 128 * mib}]},
            {"drive_id": "d2", "path": "/dev/loop2", "size_bytes": 768 * mib, "status": "online",
             "partitions": [
                 {"part_num": 1, "part_path": "/dev/loop2p1", "start_byte": 256 * mib, "span_bytes": 128 * mib},
                 {"part_num": 2, "part_path": "/dev/loop2p2", "start_byte": 384 * mib, "span_bytes": 128 * mib},
             ]},
        ],
        "zones": [
            {"zone_idx": 0, "md_path": "/dev/md/t_z0", "raid_level": "raid1", "raid_devices": 2,
             "start_byte": mib, "span_bytes": 128 * mib,
             "members": [{"drive_id": "d0", "part_num": 1}, {"drive_id": "d1", "part_num": 1}]},
            {"zone_idx": 1, "md_path": "/dev/md/t_z1", "raid_level": "raid1", "raid_devices": 2,
             "start_byte": 256 * mib, "span_bytes": 128 * mib,
             "members": [{"drive_id": "d0", "part_num": 2}, {"drive_id": "d2", "part_num": 1}]},
        ],
        "unprotected_tails": [],
    }


class MonitorScrubDueTests(unittest.TestCase):
    def test_monitor_alerts_when_scrub_due_is_nonempty(self):
        status = {
            "state": "PROTECTED", "mounted": True, "degraded_zones": 0, "missing_zones": 0,
            "drives": [], "zones": [], "scrub_due": [0],
        }
        with patch.object(ops, "cmd_status", return_value=deepcopy(status)):
            res = ops.cmd_monitor(pool="t", state_dir="/tmp", loop_only=True)
        self.assertEqual(res["action"], "alert_only")
        self.assertEqual(res["scrub_due"], [0])

    def test_monitor_alerts_when_scrub_due_remains_after_reprotect(self):
        degraded = {
            "state": "DEGRADED", "mounted": True, "degraded_zones": 1, "missing_zones": 0,
            "drives": [], "zones": [{"zone_idx": 0, "degraded": True, "sync_action": "idle"}], "scrub_due": [0],
        }
        repaired = {
            "state": "PROTECTED", "mounted": True, "degraded_zones": 0, "missing_zones": 0,
            "drives": [], "zones": [{"zone_idx": 0, "degraded": False, "sync_action": "idle"}], "scrub_due": [0],
        }
        with patch.object(ops, "cmd_status", return_value=degraded), patch.object(ops, "cmd_reprotect", return_value=repaired):
            res = ops.cmd_monitor(pool="t", state_dir="/tmp", loop_only=True)
        self.assertEqual(res["action"], "alert_only")


class ReplaceTailPreservationTests(unittest.TestCase):
    def test_commit_keeps_lower_unpartitioned_tail_and_partitioned_tail_identity(self):
        state = _base_state()
        mib = 1024 * 1024
        lower = {"drive_id": "d2", "start_byte": 128 * mib, "span_bytes": 64 * mib, "part_num": None, "part_path": None}
        part_tail = {"drive_id": "d2", "start_byte": 384 * mib, "span_bytes": 128 * mib, "part_num": 2, "part_path": "/dev/loop2p2"}
        state["unprotected_tails"] = [lower, part_tail]
        journal = {
            "old_id": "d1", "new_id": "d3", "previous_ids": [], "partitioned": True,
            "slices": [(mib, 128 * mib)],
            "new_tails": [{"drive_id": "d2", "start_byte": 384 * mib, "span_bytes": 128 * mib, "part_num": None, "part_path": None}],
        }
        state[replacing.KEY] = journal
        new_drive = {"drive_id": "d3", "path": "/dev/loop3", "size_bytes": 512 * mib, "status": "online",
                     "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": mib, "span_bytes": 128 * mib}]}
        state["drives"].append(new_drive)
        state["zones"][0]["members"] = [{"drive_id": "d0", "part_num": 1}, {"drive_id": "d3", "part_num": 1}]
        replacing.commit(state, journal, new_drive)
        tails = state["unprotected_tails"]
        self.assertTrue(any(t["drive_id"] == "d2" and t["start_byte"] == 128 * mib and t["part_num"] is None for t in tails), tails)
        kept_part = next(t for t in tails if t["drive_id"] == "d2" and t["start_byte"] == 384 * mib)
        self.assertEqual(kept_part["part_num"], 2)
        self.assertEqual(kept_part["part_path"], "/dev/loop2p2")

    def test_commit_drops_retired_drive_tail_and_zone_claimed_tail(self):
        state = _base_state()
        mib = 1024 * 1024
        state["unprotected_tails"] = [
            {"drive_id": "d1", "start_byte": 200 * mib, "span_bytes": 64 * mib, "part_num": None, "part_path": None},
            {"drive_id": "d2", "start_byte": 256 * mib, "span_bytes": 64 * mib, "part_num": None, "part_path": None},
        ]
        journal = {"old_id": "d1", "new_id": "d3", "previous_ids": [], "partitioned": True, "slices": [], "new_tails": []}
        state[replacing.KEY] = journal
        new_drive = {"drive_id": "d3", "path": "/dev/loop3", "size_bytes": 512 * mib, "status": "online", "partitions": []}
        state["drives"].append(new_drive)
        state["zones"][0]["members"] = [{"drive_id": "d0", "part_num": 1}, {"drive_id": "d3", "part_num": 1}]
        replacing.commit(state, journal, new_drive)
        self.assertFalse(any(t["drive_id"] == "d1" for t in state["unprotected_tails"]))
        self.assertFalse(any(t["drive_id"] == "d2" and t["start_byte"] == 256 * mib for t in state["unprotected_tails"]))


class ReprotectOrderTests(unittest.TestCase):
    def test_ddr_reprotect_evacuates_dropping_zone_last(self):
        state = _base_state(redundancy="ddr")
        state["zones"] = [
            {"zone_idx": 0, "members": [{"drive_id": "d0"}, {"drive_id": "d1"}, {"drive_id": "d2"}, {"drive_id": "d3"}]},
            {"zone_idx": 2, "members": [{"drive_id": "d0"}, {"drive_id": "d1"}, {"drive_id": "d2"}]},
        ]
        order = []

        def fake_begin(_st, zone, *_a):
            order.append(zone["zone_idx"])

        with patch.object(ops, "btrfs_device_count", return_value=3),              patch.object(ops.rezone, "begin", side_effect=fake_begin),              patch.object(ops.rezone, "finish"):
            ops._apply_reprotect_zones(
                state=state, surviving_ids={"d0", "d1", "d3"}, target_idxs={0, 2},
                mountpoint="/mnt/t", save=lambda: None, check_headroom=lambda: None,
            )
        self.assertEqual(order, [0, 2])


if __name__ == "__main__":
    unittest.main()
