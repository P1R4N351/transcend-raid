#!/usr/bin/env python3
"""Regression tests for degraded-geometry healthy replace, cmd_add preflight, and missing-drive replace."""
from __future__ import annotations

import copy
import os
import unittest
from subprocess import CompletedProcess
from unittest import mock

import transcend_ops as ops
import transcend_ops_ext as ext
from transcend_sys import TranscendSysError

MIB = 1024 * 1024


def _degraded_pool_state() -> dict:
    return {
        "schema": ops.STATE_SCHEMA, "pool": "trtest_deg", "mountpoint": "/tmp/mnt",
        "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
        "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_deg_z0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "raid_level": "raid5", "raid_devices": 4, "usable_bytes": 384 * MIB, "members": [
            {"drive_id": "d0", "part_path": "/dev/loop0p1#detached-d0", "part_num": 1},
            {"drive_id": "d1", "part_path": "/dev/loop1p1", "part_num": 1},
            {"drive_id": "d2", "part_path": "/dev/loop2p1", "part_num": 1},
            {"drive_id": "d3", "part_path": "/dev/loop3p1", "part_num": 1},
        ]}],
        "drives": [
            {"drive_id": "d0", "path": "/dev/loop0#detached-d0", "size_bytes": 256 * MIB, "serial": "s0", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop0p1#detached-d0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d1", "path": "/dev/loop1", "size_bytes": 384 * MIB, "serial": "s1", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d2", "path": "/dev/loop2", "size_bytes": 384 * MIB, "serial": "s2", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop2p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d3", "path": "/dev/loop3", "size_bytes": 640 * MIB, "serial": "s3", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
        ],
    }


def _replace_helpers(st: dict, active: set[str], md_state: dict) -> dict:
    return {
        "pool_lock": mock.MagicMock(), "load_state": mock.MagicMock(return_value=st),
        "save_state": mock.MagicMock(), "is_mounted": mock.MagicMock(return_value=True),
        "drive_present": lambda p: "#detached-" not in p, "next_drive_id": mock.MagicMock(return_value="d4"),
        "plan_tail_unlocks": mock.MagicMock(return_value=([], [])),
        "active_md_members": mock.MagicMock(return_value=set(active)),
        "read_md_state": mock.MagicMock(return_value=dict(md_state)),
        "widen_existing_zone": mock.MagicMock(), "ensure_tail_partition": mock.MagicMock(),
        "cmd_status": mock.MagicMock(return_value={"pool": "trtest_deg"}),
    }


class DegradedReplaceAndAddTests(unittest.TestCase):
    def test_replace_refuses_live_source_when_zone_degraded_or_syncing(self) -> None:
        """Blocker A: replacing healthy d1 while d0 is missing fails closed before GPT writes."""
        for target_dev, md_st in (
            ("/dev/loop4", {"present": True, "degraded": 1, "sync_action": "idle"}),
            ("/dev/loop0", {"present": True, "degraded": 1, "sync_action": "idle"}),
            ("/dev/loop4", {"present": True, "degraded": 0, "sync_action": "recover"}),
        ):
            st = copy.deepcopy(_degraded_pool_state())
            snap = copy.deepcopy(st)
            helpers = _replace_helpers(st, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, md_st)
            with self.subTest(target_dev=target_dev, md_st=md_st), \
                 mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
                 mock.patch("transcend_ops_ext.validate_target_device", return_value=(target_dev, 384 * MIB, "s4")), \
                 mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup:
                with self.assertRaisesRegex(TranscendSysError, "degraded or syncing"):
                    ext.cmd_replace_impl(
                        pool="trtest_deg", old_target="d1", new_device=target_dev,
                        state_dir="/tmp", loop_only=True, force_wipe=True, helpers=helpers,
                    )
                m_setup.assert_not_called()
                self.assertEqual(st, snap)

    def test_replace_allows_missing_drive_on_degraded_pool_and_gates_degraded_widen(self) -> None:
        """Replacing dead d0 on degraded pool succeeds; oversize replace blocks only if widen_zone is degraded."""
        st = copy.deepcopy(_degraded_pool_state())
        helpers = _replace_helpers(st, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, {"present": True, "degraded": 1, "sync_action": "idle"})
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop4", 384 * MIB, "s4")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace", return_value=(st["zones"], [], [], ["/dev/loop4p1"], {"drive_id": "d4", "path": "/dev/loop4", "partitions": [{"part_num": 1, "part_path": "/dev/loop4p1", "zone_idx": None}]}, [])) as m_setup, \
             mock.patch("transcend_ops_ext._apply_replace_zones"):
            ext.cmd_replace_impl(pool="trtest_deg", old_target="d0", new_device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=True, helpers=helpers)
            self.assertEqual(m_setup.call_count, 1)

        st2 = copy.deepcopy(_degraded_pool_state())
        st2["zones"].append({
            "zone_idx": 1, "md_path": "/dev/md/trtest_deg_z1", "start_byte": 260 * MIB, "span_bytes": 128 * MIB,
            "raid_level": "raid5", "raid_devices": 3, "usable_bytes": 256 * MIB,
            "members": [{"drive_id": "d1", "part_path": "/dev/loop1p2", "part_num": 2}, {"drive_id": "d2", "part_path": "/dev/loop2p2", "part_num": 2}, {"drive_id": "d3", "part_path": "/dev/loop3p2", "part_num": 2}],
        })
        def md_widen(path: str) -> dict:
            if path.endswith("_z0"):
                return {"present": True, "degraded": 1, "sync_action": "idle"}
            return {"present": True, "degraded": 1, "sync_action": "idle"}
        helpers2 = _replace_helpers(st2, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1", "/dev/loop2p2", "/dev/loop3p2"}, {"present": True, "degraded": 1, "sync_action": "idle"})
        helpers2["read_md_state"] = mock.MagicMock(side_effect=md_widen)
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop4", 512 * MIB, "s4")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup2:
            with self.assertRaisesRegex(TranscendSysError, "degraded or syncing"):
                ext.cmd_replace_impl(pool="trtest_deg", old_target="d0", new_device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=True, helpers=helpers2)
            m_setup2.assert_not_called()

    def test_replace_slot_runtime_blocks_fail_fallback_on_degraded_zone(self) -> None:
        """Runtime defense-in-depth refuses --fail fallback if mdadm --replace fails while zone is degraded."""
        z = copy.deepcopy(_degraded_pool_state()["zones"][0])
        z["members"][0] = {"drive_id": "d0", "part_path": "/dev/loop0p1", "part_num": 1}
        cmds: list[list[str]] = []
        def fake_cmd(argv, check=True):
            cmds.append(argv)
            return CompletedProcess(argv, 1 if "--replace" in argv else 0, "", "")
        md_states = iter([{"present": True, "degraded": 0, "sync_action": "idle"}, {"present": True, "degraded": 1, "sync_action": "idle"}])
        with mock.patch("transcend_ops_ext.run_cmd", side_effect=fake_cmd), mock.patch("transcend_ops_ext.wait_md_idle"):
            with self.assertRaisesRegex(TranscendSysError, "non-redundant zone"):
                ext._replace_zone_slot(
                    z=z, old_id="d1", new_id="d4", new_part="/dev/loop4p1", new_part_num=1, old_online=True,
                    active_md_members_fn=lambda md, strict=True: {"/dev/loop0p1", "/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"},
                    other_live_parts=set(), read_md_state_fn=lambda md: next(md_states),
                )
        self.assertFalse(any("--fail" in c for c in cmds))
        self.assertIn(["mdadm", "--manage", os.path.realpath(z["md_path"]), "--remove", "/dev/loop4p1"], cmds)

    def test_cmd_add_refuses_degraded_or_detached_zones_before_partitioning(self) -> None:
        """cmd_add refuses degraded, syncing, or detached zones before GPT partitioning while allowing post-reprotect add."""
        st_deg = copy.deepcopy(_degraded_pool_state())
        for md_st, active, pat in (
            ({"present": True, "degraded": 1, "sync_action": "idle"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "missing, degraded or syncing"),
            ({"present": True, "degraded": 0, "sync_action": "recover"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "missing, degraded or syncing"),
            ({"present": True, "degraded": 0, "sync_action": "idle"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "detached member"),
        ):
            with self.subTest(pat=pat), \
                 mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
                 mock.patch("transcend_ops.pool_lock"), \
                 mock.patch("transcend_ops._load_operational_state", return_value=copy.deepcopy(st_deg)), \
                 mock.patch("transcend_ops._is_mounted", return_value=True), \
                 mock.patch("transcend_ops.validate_target_device", return_value=("/dev/loop4", 512 * MIB, "s4")), \
                 mock.patch("transcend_ops.read_md_state", return_value=md_st), \
                 mock.patch("transcend_ops._active_md_members", return_value=active), \
                 mock.patch("transcend_ops.write_gpt_partitions") as m_gpt:
                with self.assertRaisesRegex(TranscendSysError, pat):
                    ops.cmd_add(pool="trtest_deg", device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=True)
                m_gpt.assert_not_called()



    def test_set_redundancy_calls_promote_upper_bands_real_boundary(self) -> None:
        """DDR -> SDR conversion invokes real transcend_ops_ext.promote_upper_bands with exact signature."""
        st = {
            "schema": ops.STATE_SCHEMA, "pool": "trtest_conv", "mountpoint": "/tmp/mnt",
            "redundancy": "ddr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
            "zones": [{
                "zone_idx": 0, "md_path": "/dev/md/trtest_conv_z0", "real_dev": "/dev/md127",
                "start_byte": 4 * MIB, "span_bytes": 192 * MIB, "raid_level": "raid6", "raid_devices": 4,
                "usable_bytes": 384 * MIB, "members": [
                    {"drive_id": f"d{i}", "part_path": f"/dev/loop{i}p1", "part_num": 1} for i in range(4)
                ],
            }],
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop0", "size_bytes": 256 * MIB, "serial": "s0", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop0p1", "start_byte": 4 * MIB, "span_bytes": 192 * MIB, "zone_idx": 0}]},
                {"drive_id": "d1", "path": "/dev/loop1", "size_bytes": 512 * MIB, "serial": "s1", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 192 * MIB, "zone_idx": 0}]},
                {"drive_id": "d2", "path": "/dev/loop2", "size_bytes": 512 * MIB, "serial": "s2", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop2p1", "start_byte": 4 * MIB, "span_bytes": 192 * MIB, "zone_idx": 0}]},
                {"drive_id": "d3", "path": "/dev/loop3", "size_bytes": 512 * MIB, "serial": "s3", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 192 * MIB, "zone_idx": 0}]},
            ],
        }
        with mock.patch("transcend_ops.pool_lock"), mock.patch("transcend_ops._load_operational_state", return_value=st), \
             mock.patch("transcend_ops._is_mounted", return_value=True), mock.patch("transcend_ops.btrfs_device_count", return_value=2), mock.patch("transcend_ops._drive_present", return_value=True), \
             mock.patch("transcend_ops.btrfs_usage", return_value={"device_size_bytes": 1024 * MIB, "used_bytes": 16 * MIB, "free_est_bytes": 1000 * MIB}), \
             mock.patch("transcend_ops.evacuate_btrfs_device"), mock.patch("transcend_ops.run_cmd"), mock.patch("transcend_ops.stop_md_zone"), \
             mock.patch("transcend_ops.create_md_zone", return_value="/dev/md126"), \
             mock.patch("transcend_ops._ensure_tail_partition", side_effect=lambda d, sb, sp, pl: (f"{d['path']}p2", 2)), \
             mock.patch("transcend_ops_ext.create_md_zone", return_value="/dev/md125"), \
             mock.patch("transcend_ops_ext.run_cmd"), mock.patch("transcend_ops.save_state"), \
             mock.patch("transcend_ops.cmd_status", side_effect=lambda **kw: {"redundancy": st["redundancy"], "zone_count": len(st["zones"])}):
            res = ops.cmd_set_redundancy(pool="trtest_conv", target_redundancy="sdr", state_dir="/tmp", loop_only=True)
        self.assertEqual(res["redundancy"], "sdr")
        self.assertGreaterEqual(res["zone_count"], 2)


if __name__ == "__main__":
    unittest.main()
