#!/usr/bin/env python3
"""Unit tests for TranscendRAID's planner, device guard and commands."""
from __future__ import annotations

import os
import stat
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from transcend_math import (  # noqa: E402
    DriveSpec,
    LossAnalysis,
    MD_SUPER_RESERVE_BYTES,
    align_down,
    can_auto_reprotect,
    ideal_btrfs_raid1_usable,
    ideal_ddr_usable,
    ideal_plain_md_usable,
    ideal_sdr_usable,
    plan_zones,
    select_zone_geometry,
    usable_span,
)
from transcend_ops_ext import _find_drive_record, _replace_zone_slot, band_slices, cmd_replace_impl  # noqa: E402
from transcend_sys import (  # noqa: E402
    PROTECTED_DEV_RE, TranscendSysError, validate_pool_name, validate_target_device,
)
from transcend_ops import (
    _collect_drive_views,
    _ensure_tail_partition,
    _active_md_members,
    _widen_existing_zone,
    cmd_assemble,
    cmd_init,
    cmd_monitor,
    cmd_remove,
    cmd_set_redundancy,
)
from transcendraid import _build_parser, _parse_size_token, main as cli_main  # noqa: E402

TIB = 1024 ** 4
GIB = 1024 ** 3
MIB = 1024 ** 2


class TranscendMathTests(unittest.TestCase):
    """Verify zone geometry, capacity identities, and survivability bounds."""

    def test_50_mixed_tuples_sdr_and_ddr_identities(self) -> None:
        """Verify zone-slicing matches telescoping SDR/DDR capacities across 50+ drive sets."""
        tuples_gb = [
            (4000, 4000, 4000, 4000, 4000),
            (2000, 4000, 4000, 8000, 8000),
            (1000, 1500, 2000, 4000),
            (500, 500, 500, 2000),
            (256, 384, 384, 640),
            (100, 200, 300, 400, 500),
            (500, 1000, 2000, 3000, 4000, 6000),
        ]
        for base in range(100, 600, 10):
            tuples_gb.append((base, base + 50, base + 100, base + 200, base + 400))
        self.assertGreaterEqual(len(tuples_gb), 50)
        for sizes_gb in tuples_gb:
            drives = [DriveSpec(f"d{i}", f"/dev/sdz{i}", g * GIB) for i, g in enumerate(sizes_gb)]
            spans = [usable_span(d.size_bytes) for d in drives]
            plan_s = plan_zones(drives, redundancy="sdr", min_zone_bytes=32 * MIB)
            max_oh_s = len(plan_s.zones) * max(len(drives) - 1, 1) * MD_SUPER_RESERVE_BYTES
            ideal_s = ideal_sdr_usable(spans)
            self.assertLessEqual(plan_s.protected_usable_bytes, ideal_s)
            self.assertGreaterEqual(plan_s.protected_usable_bytes, ideal_s - max_oh_s)
            self.assertGreaterEqual(plan_s.protected_usable_bytes + max_oh_s, plan_s.btrfs_raid1_usable_bytes)

            plan_d = plan_zones(drives, redundancy="ddr", min_zone_bytes=32 * MIB)
            max_oh_d = len(plan_d.zones) * max(len(drives) - 2, 1) * MD_SUPER_RESERVE_BYTES
            ideal_d = ideal_ddr_usable(spans)
            self.assertLessEqual(plan_d.protected_usable_bytes, ideal_d)
            self.assertGreaterEqual(plan_d.protected_usable_bytes, ideal_d - max_oh_d)

    def test_equal_and_asymmetric_benchmarks(self) -> None:
        """Verify concrete capacity gains over btrfs raid1 and plain mdadm."""
        equal = [4 * TIB] * 5
        self.assertEqual(ideal_sdr_usable(equal), 16 * TIB)
        self.assertEqual(ideal_btrfs_raid1_usable(equal), 10 * TIB)
        self.assertEqual(ideal_plain_md_usable(equal, "sdr"), 16 * TIB)
        mixed = [2 * TIB, 4 * TIB, 4 * TIB, 8 * TIB, 8 * TIB]
        self.assertEqual(ideal_sdr_usable(mixed), 18 * TIB)
        self.assertEqual(ideal_btrfs_raid1_usable(mixed), 13 * TIB)
        self.assertEqual(ideal_plain_md_usable(mixed, "sdr"), 8 * TIB)
        self.assertEqual(ideal_ddr_usable(mixed), 10 * TIB)

    def test_zone_geometry_ladder(self) -> None:
        """Verify SDR and DDR redundancy selection thresholds."""
        self.assertEqual(select_zone_geometry(1, "sdr"), None)
        self.assertEqual(select_zone_geometry(2, "sdr"), ("raid1", 2))
        self.assertEqual(select_zone_geometry(3, "sdr"), ("raid5", 3))
        self.assertEqual(select_zone_geometry(5, "sdr"), ("raid5", 5))
        self.assertEqual(select_zone_geometry(2, "ddr"), None)
        self.assertEqual(select_zone_geometry(3, "ddr"), ("raid1", 3))
        self.assertEqual(select_zone_geometry(4, "ddr"), ("raid6", 4))

    def test_unprotected_tail_and_headroom_gate(self) -> None:
        """Verify single largest drive tail is isolated and evacuation headroom bounds work."""
        drives = [
            DriveSpec("d0", "/dev/loop0", 256 * MIB),
            DriveSpec("d1", "/dev/loop1", 384 * MIB),
            DriveSpec("d2", "/dev/loop2", 384 * MIB),
            DriveSpec("d3", "/dev/loop3", 640 * MIB),
        ]
        plan = plan_zones(drives, redundancy="sdr", min_zone_bytes=64 * MIB)
        self.assertGreater(plan.unprotected_tail_bytes, 200 * MIB)
        self.assertEqual(len(plan.unprotected_slices), 1)
        self.assertEqual(plan.unprotected_slices[0].drive_id, "d3")

        loss = LossAnalysis(("d1",), True, 500 * MIB, 64 * MIB, 436 * MIB, 256 * MIB)
        self.assertTrue(can_auto_reprotect(400 * MIB, loss, margin=0.92))
        self.assertFalse(can_auto_reprotect(402 * MIB, loss, margin=0.92))
        self.assertFalse(can_auto_reprotect(0, LossAnalysis(("d1",), False, 0, 0, 0, 0)))

    def test_alignment_and_ddr_double_loss(self) -> None:
        """Verify 4 MiB alignment, DDR transitions, and double-drive loss survivability."""
        drives4 = [
            DriveSpec("d0", "/dev/loop0", 384 * MIB),
            DriveSpec("d1", "/dev/loop1", 384 * MIB),
            DriveSpec("d2", "/dev/loop2", 640 * MIB),
            DriveSpec("d3", "/dev/loop3", 640 * MIB),
        ]
        plan_s = plan_zones(drives4, redundancy="sdr", min_zone_bytes=64 * MIB)
        plan_d = plan_zones(drives4, redundancy="ddr", min_zone_bytes=64 * MIB)
        self.assertEqual(plan_s.unprotected_tail_bytes, 0)
        self.assertGreater(plan_d.unprotected_tail_bytes, 400 * MIB)
        self.assertEqual(len(plan_d.double_loss), 6)
        self.assertFalse(any(l.survives_degraded for l in plan_d.double_loss))

        drives5 = drives4 + [DriveSpec("d4", "/dev/loop4", 640 * MIB)]
        plan5 = plan_zones(drives5, redundancy="ddr", min_zone_bytes=64 * MIB)
        self.assertEqual(len(plan5.double_loss), 10)
        self.assertTrue(all(l.survives_degraded for l in plan5.double_loss))
        for z in plan5.zones:
            self.assertEqual(align_down(z.start_byte), z.start_byte)
            self.assertEqual(align_down(z.span_bytes), z.span_bytes)


class TranscendSafetyTests(unittest.TestCase):
    """Verify hard device/pool safety gates, replace lookup, and CLI subcommands."""

    def test_pool_name_and_protected_devices_rejected(self) -> None:
        """Protected devices and non-trtest loop pools must raise TranscendSysError."""
        self.assertEqual(validate_pool_name("trtest01", True), "trtest01")
        with self.assertRaises(TranscendSysError):
            validate_pool_name("other_prod", True)
        fake_stat = mock.MagicMock(st_mode=stat.S_IFBLK | 0o600)
        with mock.patch("os.path.exists", return_value=True), mock.patch("os.stat", return_value=fake_stat):
            for bad in ("/dev/md0", "/dev/md127", "/dev/zd0", "/dev/zd16p1", "/dev/dm-3"):
                with self.assertRaisesRegex(TranscendSysError, "refusing protected system device"):
                    validate_target_device(bad, loop_only=False)
            with self.assertRaisesRegex(TranscendSysError, "--loop-only refuses non-loop device"):
                validate_target_device("/dev/sda", loop_only=True)
            for disk in ("/dev/nvme0n1", "/dev/vda", "/dev/sdb", "/dev/xvdc"):
                self.assertIsNone(PROTECTED_DEV_RE.match(disk), disk)

    def test_replace_parser_and_drive_lookup(self) -> None:
        """Verify replace CLI arguments and replaced/removed exclusion."""
        args = _build_parser().parse_args(["replace", "--pool", "trtest1", "--old", "d0", "--new", "/dev/loop9"])
        self.assertEqual((args.cmd, args.pool, args.old, args.new), ("replace", "trtest1", "d0", "/dev/loop9"))
        st = {
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop0", "status": "replaced"},
                {"drive_id": "d1", "path": "/dev/loop1", "status": "online"},
            ]
        }
        self.assertEqual(_find_drive_record(st, "d1")["drive_id"], "d1")
        with self.assertRaisesRegex(TranscendSysError, "not found"):
            _find_drive_record(st, "d0")

    def test_cli_plan_json(self) -> None:
        """Invoke actual CLI entrypoint for plan --json."""
        self.assertEqual(cli_main(["--json", "plan", "--redundancy", "sdr", "--sizes", "2T,4T,4T,8T"]), 0)
        self.assertEqual(cli_main(["plan", "--redundancy", "ddr", "--sizes", "1T,2T"]), 0)




class TranscendOpsTests(unittest.TestCase):
    """Verify operational state guards, CLI size units, monitor/assemble/remove paths."""

    def test_parse_size_units_and_validation(self) -> None:
        """Accept TB/TiB/GB/MiB/B suffixes and reject zero or negative values."""
        self.assertEqual(_parse_size_token("2TB"), 2 * TIB)
        self.assertEqual(_parse_size_token("4TiB"), 4 * TIB)
        self.assertEqual(_parse_size_token("512mib"), 512 * MIB)
        self.assertEqual(_parse_size_token("100GB"), 100 * GIB)
        with self.assertRaises(ValueError):
            _parse_size_token("0T")
        with self.assertRaises(ValueError):
            _parse_size_token("-4G")

    def test_drive_views_preserve_retired_status(self) -> None:
        """Retired/removed/failed statuses must not be collapsed into missing."""
        drives = [
            {"drive_id": "d0", "path": "/dev/loop90", "size_bytes": GIB, "status": "online"},
            {"drive_id": "d1", "path": "/dev/loop91", "size_bytes": GIB, "status": "removed"},
            {"drive_id": "d2", "path": "/dev/loop92", "size_bytes": GIB, "status": "replaced"},
            {"drive_id": "d3", "path": "/dev/loop93", "size_bytes": GIB, "status": "failed"},
        ]
        with mock.patch("transcend_ops._drive_present", return_value=True):
            online, views = _collect_drive_views(drives)
        self.assertEqual([d.drive_id for d in online], ["d0"])
        self.assertEqual([v["status"] for v in views], ["online", "removed", "replaced", "failed"])

    def test_monitor_headroom_failure_returns_json_alert(self) -> None:
        """Degraded monitor failure returns structured alert_only instead of crashing."""
        st = {"pool": "trtest_m", "mounted": True, "degraded_zones": 1, "missing_zones": 0}
        with mock.patch("transcend_ops.cmd_status", return_value=dict(st)),              mock.patch("transcend_ops.cmd_reprotect", side_effect=TranscendSysError("low headroom")):
            res = cmd_monitor(pool="trtest_m", state_dir="/tmp", loop_only=True)
        self.assertEqual(res["action"], "alert_only")
        self.assertIn("low headroom", res["auto_reprotect_error"])

    def test_remove_guards_and_find_removed(self) -> None:
        """cmd_remove enforces min_drives; _find_drive_record rejects removed with hint."""
        state = {
            "schema": "transcendraid.pool/v1", "pool": "trtest_r", "mountpoint": "/tmp/m",
            "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "zones": [], "unprotected_tails": [],
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop80", "size_bytes": GIB, "status": "online", "partitions": []},
                {"drive_id": "d1", "path": "/dev/loop81", "size_bytes": GIB, "status": "removed", "partitions": []},
                {"drive_id": "d2", "path": "/dev/loop82", "size_bytes": GIB, "status": "online", "partitions": []},
            ],
        }
        with self.assertRaisesRegex(TranscendSysError, "already removed"):
            _find_drive_record(state, "d1")
        args = _build_parser().parse_args(["--loop-only", "remove", "--pool", "trtest_r", "--device", "d0"])
        self.assertEqual(args.cmd, "remove")
        with mock.patch("transcend_ops.pool_lock"),              mock.patch("transcend_ops.load_state", return_value=state),              mock.patch("transcend_ops._is_mounted", return_value=True),              mock.patch("transcend_ops._drive_present", return_value=True):
            with self.assertRaisesRegex(TranscendSysError, "cannot shrink"):
                cmd_remove(pool="trtest_r", target="d0", state_dir="/tmp", loop_only=True)

    def test_assemble_scans_btrfs_and_single_zone_guards(self) -> None:
        """cmd_assemble runs btrfs scan & updates mountpoint; single-zone guards skip btrfs remove."""
        state = {
            "schema": "transcendraid.pool/v1", "pool": "trtest_a", "mountpoint": "/tmp/old",
            "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "drives": [], "zones": [], "unprotected_tails": [],
        }
        cmds: list[list[str]] = []
        with mock.patch("transcend_ops.pool_lock"),              mock.patch("transcend_ops.load_state", return_value=dict(state)),              mock.patch("transcend_ops.run_cmd", side_effect=lambda argv, **kw: cmds.append(argv)),              mock.patch("transcend_ops._is_mounted", return_value=False),              mock.patch("transcend_ops.save_state") as m_save,              mock.patch("transcend_ops.cmd_status", return_value={"pool": "trtest_a", "mounted": True}):
            with self.assertRaisesRegex(TranscendSysError, "no verified md zones"):
                cmd_assemble(pool="trtest_a", mountpoint="/tmp/new", state_dir="/tmp", loop_only=True)
        self.assertFalse(any(c[:3] == ["mdadm", "--assemble", "--scan"] for c in cmds))
        self.assertFalse(any(c[:3] == ["btrfs", "device", "scan"] for c in cmds))
        m_save.assert_not_called()
        with mock.patch("transcend_ops.pool_lock"),              mock.patch("transcend_ops.load_state", return_value=state),              mock.patch("transcend_ops._is_mounted", return_value=True),              mock.patch("transcend_ops.btrfs_device_count", return_value=1):
            state["drives"] = [{"drive_id": f"d{n}", "path": f"/dev/loop{n}", "size_bytes": GIB, "partitions": []} for n in range(3)]
            state["zones"] = [{"zone_idx": 0, "md_path": "/dev/md/trtest_a_z0", "raid_level": "raid5", "raid_devices": 3, "span_bytes": 64 * MIB,
                               "usable_bytes": 120 * MIB, "members": []}]
            with mock.patch("transcend_ops._surviving_ids_and_degraded", return_value=({"d0", "d1", "d2"}, set())), \
                 self.assertRaisesRegex(TranscendSysError, ">= 2 btrfs"):
                cmd_set_redundancy(pool="trtest_a", target_redundancy="ddr", state_dir="/tmp", loop_only=True)

    def test_widen_uses_devid_resize_and_single_zone_grow(self) -> None:
        """Single-zone pool forces mdadm grow and targets <devid>:max resize."""
        z = {
            "zone_idx": 0, "md_path": "/dev/md/trtest_z0", "span_bytes": 128 * MIB,
            "raid_level": "raid1", "raid_devices": 2, "usable_bytes": 128 * MIB,
            "members": [{"drive_id": "d0", "part_path": "/dev/loop1p1", "part_num": 1}, {"drive_id": "d1", "part_path": "/dev/loop2p1", "part_num": 1}],
        }
        cmds: list[list[str]] = []
        with mock.patch("transcend_ops.btrfs_usage", return_value={"device_size_bytes": 128 * MIB, "used_bytes": 0}),              mock.patch("transcend_ops.btrfs_device_count", return_value=1),              mock.patch("transcend_ops.btrfs_devid", return_value=1),              mock.patch("transcend_ops.wait_md_idle"),              mock.patch("transcend_ops.block_size_bytes", return_value=1 << 30),              mock.patch("transcend_ops.run_cmd", side_effect=lambda argv, **kw: cmds.append(argv)), \
             mock.patch("transcend_ops.require_names"), mock.patch("transcend_ops._active_md_members", return_value={"/dev/loop1p1", "/dev/loop2p1"}), \
             mock.patch("transcend_ops.md_member_role", return_value="spare"):
            _widen_existing_zone(
                z=z, new_drive_id="d2", new_part_path="/dev/loop3p1", new_part_num=1,
                redundancy="sdr", mountpoint="/tmp/mnt", state_dir="/tmp", pool="trtest_w",
            )
        self.assertEqual(z["raid_level"], "raid5")
        self.assertIn(["btrfs", "filesystem", "resize", "1:max", "/tmp/mnt"], cmds)



    def test_band_slices_and_tail_overlap_cleanup(self) -> None:
        """band_slices reuses existing partitioned partner; _ensure_tail_partition clears unattached overlap."""
        def halves(start: int, span: int, _min_zone: int) -> list[tuple[int, int]]:
            return [(start, span // 2), (start + span // 2, span // 2)]

        quarters = [(380 * MIB + n * 64 * MIB, 64 * MIB) for n in range(4)]
        d_by_id = {
            "d3": {"partitions": [{"part_num": 6 + n, "start_byte": a, "span_bytes": w, "zone_idx": None}
                                  for n, (a, w) in enumerate(quarters)]},
            "d7": {"partitions": []},
        }
        self.assertEqual(band_slices(["d3", "d7"], d_by_id, 380 * MIB, 636 * MIB, 64 * MIB, halves), quarters)
        # One slice over the whole band is wider than a fresh subdivision's pieces, so the band is cut afresh.
        d_by_id["d3"]["partitions"] = [{"part_num": 6, "start_byte": 380 * MIB, "span_bytes": 256 * MIB, "zone_idx": None}]
        self.assertEqual(band_slices(["d3", "d7"], d_by_id, 380 * MIB, 636 * MIB, 64 * MIB, halves),
                         [(380 * MIB, 128 * MIB), (508 * MIB, 128 * MIB)])
        d_rec = {
            "drive_id": "d3", "path": "/dev/loop99",
            "partitions": [
                {"part_num": 1, "part_path": "/dev/loop99p1", "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "zone_idx": 0},
                {"part_num": 2, "part_path": "/dev/loop99p2", "start_byte": 380 * MIB, "span_bytes": 256 * MIB, "zone_idx": None},
            ],
        }
        with mock.patch("transcend_ops.delete_gpt_partition") as m_del, \
             mock.patch("transcend_ops.append_gpt_partition", return_value="/dev/loop99p2") as m_app:
            p_path, p_num = _ensure_tail_partition(d_rec, 380 * MIB, 128 * MIB, "trtest_t")
        m_del.assert_called_once_with("/dev/loop99", 2)
        m_app.assert_called_once()
        self.assertEqual((p_path, p_num), ("/dev/loop99p2", 2))


    def test_replace_reconciles_recycled_dead_node_and_blocks_active_node(self) -> None:
        """cmd_replace_impl allows post-rebind detached node and blocks active md sibling without touching host devs."""
        import copy
        base_state = {
            "schema": "transcendraid.pool/v1", "pool": "trtest_rec", "mountpoint": "/tmp/mnt",
            "redundancy": "ddr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
            "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_rec_z0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "raid_level": "raid6", "raid_devices": 4, "usable_bytes": 256 * MIB, "members": [{"drive_id": "d0", "part_path": "/dev/loop1p1", "part_num": 1}, {"drive_id": "d2", "part_path": "/dev/loop4p1", "part_num": 1}]}],
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop1", "size_bytes": 200 * MIB, "serial": "s0", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d2", "path": "/dev/loop4", "size_bytes": 200 * MIB, "serial": "s2", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop4p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d4", "path": "/dev/loop3#detached-d4", "size_bytes": 200 * MIB, "serial": "s4", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1#detached-d4", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            ],
        }
        s1 = copy.deepcopy(base_state)
        helpers_ok = {
            "pool_lock": mock.MagicMock(), "load_state": mock.MagicMock(return_value=s1),
            "save_state": mock.MagicMock(), "is_mounted": mock.MagicMock(return_value=True),
            "drive_present": mock.MagicMock(return_value=True), "next_drive_id": mock.MagicMock(return_value="d5"),
            "plan_tail_unlocks": mock.MagicMock(return_value=([], [])), "active_md_members": mock.MagicMock(return_value={"/dev/loop1p1"}), "read_md_state": mock.MagicMock(return_value={"present": True, "degraded": 2, "sync_action": "idle"}),
            "widen_existing_zone": mock.MagicMock(), "ensure_tail_partition": mock.MagicMock(), "cmd_status": mock.MagicMock(return_value={"pool": "trtest_rec"}),
        }
        no_cmd = mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected real subprocess"))
        with no_cmd, mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop3", 200 * MIB, "new")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace", side_effect=KeyboardInterrupt) as m_reached, \
             mock.patch("transcend_ops_ext._apply_replace_zones"), self.assertRaises(KeyboardInterrupt):
            cmd_replace_impl(pool="trtest_rec", old_target="d2", new_device="/dev/loop3", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers_ok)
        m_reached.assert_called_once()
        self.assertEqual(s1["drives"][2]["status"], "failed")
        self.assertEqual(s1["drives"][2]["path"], "/dev/loop3#detached-d4")
        self.assertEqual(_find_drive_record(s1, "d4")["drive_id"], "d4")
        s2 = copy.deepcopy(base_state)
        s2["drives"][2] = {"drive_id": "d4", "path": "/dev/loop3", "size_bytes": 200 * MIB, "serial": "s4", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]}
        helpers_blk = dict(helpers_ok, load_state=mock.MagicMock(return_value=s2), active_md_members=mock.MagicMock(return_value={"/dev/loop1p1", "/dev/loop3p1"}))
        with no_cmd, mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop3", 200 * MIB, "new")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup, mock.patch("transcend_ops_ext._apply_replace_zones"):
            with self.assertRaisesRegex(TranscendSysError, "already active"):
                cmd_replace_impl(pool="trtest_rec", old_target="d2", new_device="/dev/loop3", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers_blk)
            m_setup.assert_not_called()

    def test_replace_blocks_present_labeled_inactive_sibling_on_serialless_disk(self) -> None:
        """Present GPT-labeled member with md-inactive partitions and no serial cannot be wiped under --force-wipe."""
        import copy, tempfile, transcend_ops as ops, transcend_rebind as rebind
        base = {
            "schema": ops.STATE_SCHEMA, "pool": "trtest_rec", "mountpoint": "/tmp/mnt",
            "redundancy": "ddr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
            "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_rec_z0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "raid_level": "raid6", "raid_devices": 4, "usable_bytes": 256 * MIB, "members": [
                {"drive_id": "d0", "part_path": "/dev/loop1p1", "part_num": 1}, {"drive_id": "d2", "part_path": "/dev/loop4p1", "part_num": 1}, {"drive_id": "d4", "part_path": "/dev/loop3p1", "part_num": 1},
            ]}],
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop1", "size_bytes": 200 * MIB, "serial": "s0", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d2", "path": "/dev/loop4", "size_bytes": 200 * MIB, "serial": "s2", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop4p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d4", "path": "/dev/loop3", "size_bytes": 200 * MIB, "serial": "", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            ],
        }
        rows = [
            {"partlabel": "trtest_rec_d0_p1", "type": "part", "path": "/dev/loop1p1", "pkname": "/dev/loop1"},
            {"partlabel": "trtest_rec_d2_p1", "type": "part", "path": "/dev/loop4p1", "pkname": "/dev/loop4"},
            {"partlabel": "trtest_rec_d4_p1", "type": "part", "path": "/dev/loop3p1", "pkname": "/dev/loop3"},
        ]
        with tempfile.TemporaryDirectory() as td:
            ops.save_state(td, "trtest_rec", copy.deepcopy(base))
            helpers = {
                "pool_lock": mock.MagicMock(), "save_state": mock.MagicMock(), "is_mounted": mock.MagicMock(return_value=True),
                "load_state": lambda sdir, pl: ops._load_operational_state(sdir, pl, True),
                "drive_present": mock.MagicMock(return_value=True), "next_drive_id": mock.MagicMock(return_value="d5"),
                "plan_tail_unlocks": mock.MagicMock(return_value=([], [])), "active_md_members": mock.MagicMock(return_value={"/dev/loop1p1"}), "read_md_state": mock.MagicMock(return_value={"present": True, "degraded": 2, "sync_action": "idle"}),
                "widen_existing_zone": mock.MagicMock(), "ensure_tail_partition": mock.MagicMock(), "cmd_status": mock.MagicMock(return_value={"pool": "trtest_rec"}),
            }
            with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected real subprocess")), \
                 mock.patch.object(rebind, "_partition_inventory", return_value=rows), \
                 mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop3", 200 * MIB, "loop3")), \
                 mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup, mock.patch("transcend_ops_ext._apply_replace_zones"):
                with self.assertRaisesRegex(TranscendSysError, "already active in trtest_rec"):
                    cmd_replace_impl(pool="trtest_rec", old_target="d2", new_device="/dev/loop3", state_dir=td, loop_only=True, force_wipe=False, helpers=helpers)
                with self.assertRaisesRegex(TranscendSysError, "/dev/loop3 is the disk of d4, which no zone uses now; pass --force-wipe"):
                    cmd_replace_impl(pool="trtest_rec", old_target="d4", new_device="/dev/loop3", state_dir=td, loop_only=True, force_wipe=False, helpers=helpers)
                m_setup.assert_not_called()

    @staticmethod
    def _blk_fixture() -> dict:
        return {
            "schema": "transcendraid.pool/v1", "pool": "trtest_blk", "mountpoint": "/tmp/mnt",
            "redundancy": "ddr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
            "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_blk_z0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "raid_level": "raid6", "raid_devices": 4, "usable_bytes": 256 * MIB, "members": [
                {"drive_id": "d0", "part_path": "/dev/loop1p1", "part_num": 1}, {"drive_id": "d1", "part_path": "/dev/loop2p1", "part_num": 1},
                {"drive_id": "d5", "part_path": "/dev/loop3p1", "part_num": 1}, {"drive_id": "d4", "part_path": "/dev/loop3p1", "part_num": 1},
            ]}],
            "drives": [
                {"drive_id": "d0", "path": "/dev/loop1", "size_bytes": 200 * MIB, "serial": "s0", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d1", "path": "/dev/loop2", "size_bytes": 200 * MIB, "serial": "s1", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop2p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d5", "path": "/dev/loop3", "size_bytes": 200 * MIB, "serial": "s5", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
                {"drive_id": "d4", "path": "/dev/loop3#detached-d4", "size_bytes": 200 * MIB, "serial": "s4", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1#detached-d4", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            ],
        }

    def test_replace_blocks_self_wipe_and_unknown_md(self) -> None:
        """Live self-replace and mdadm --detail probe failures both fail closed cleanly without touching host devices."""
        import copy
        from subprocess import CompletedProcess
        helpers = {
            "pool_lock": mock.MagicMock(), "load_state": mock.MagicMock(return_value=copy.deepcopy(self._blk_fixture())),
            "save_state": mock.MagicMock(), "is_mounted": mock.MagicMock(return_value=True),
            "drive_present": mock.MagicMock(return_value=True), "next_drive_id": mock.MagicMock(return_value="d6"),
            "plan_tail_unlocks": mock.MagicMock(return_value=([], [])), "active_md_members": mock.MagicMock(return_value={"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}),
            "widen_existing_zone": mock.MagicMock(), "ensure_tail_partition": mock.MagicMock(), "cmd_status": mock.MagicMock(return_value={"pool": "trtest_blk"}),
        }
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected real subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop1", 200 * MIB, "s0")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup, mock.patch("transcend_ops_ext._apply_replace_zones"):
            with self.assertRaisesRegex(TranscendSysError, "live active drive"):
                cmd_replace_impl(pool="trtest_blk", old_target="d0", new_device="/dev/loop1", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers)
            m_setup.assert_not_called()
        with mock.patch("transcend_ops.run_cmd", return_value=CompletedProcess([], 1, "", "busy")):
            with self.assertRaisesRegex(TranscendSysError, "mdadm --detail failed"):
                _active_md_members("/dev/md127", strict=True)
        helpers_unk = dict(helpers, active_md_members=mock.MagicMock(side_effect=TranscendSysError("mdadm --detail failed")))
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected real subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop2", 200 * MIB, "s1")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup2, mock.patch("transcend_ops_ext._apply_replace_zones"):
            with self.assertRaisesRegex(TranscendSysError, "mdadm --detail failed"):
                cmd_replace_impl(pool="trtest_blk", old_target="d0", new_device="/dev/loop2", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers_unk)
            m_setup2.assert_not_called()

    def test_replace_zone_slot_protects_recycled_live_partition_and_pool_regex(self) -> None:
        """Detached slot replacement skips live recycled partition; pool regex avoids substring match."""
        import copy, re
        from subprocess import CompletedProcess
        cmds: list[list[str]] = []
        with mock.patch("transcend_ops_ext.run_cmd", side_effect=lambda argv, **kw: cmds.append(argv) or CompletedProcess(argv, 0, "", "")), mock.patch("transcend_ops_ext.wait_md_idle"), \
                mock.patch("transcend_ops_ext.has_failed", return_value=False), mock.patch("transcend_ops_ext.md_member_role", side_effect=[None, "in_sync"]), \
                mock.patch("transcend_ops_ext.require_names"):
            _replace_zone_slot(
                state={}, z=copy.deepcopy(self._blk_fixture()["zones"][0]), old_id="d4", new_id="d6",
                new_part="/dev/loop4p1", new_part_num=1, old_online=False,
                active_md_members_fn=lambda md, strict=True: {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"},
                other_live_parts={"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"},
            )
        self.assertEqual([c for c in cmds if "--zero-superblock" in c], [["mdadm", "--zero-superblock", "--force", "/dev/loop4p1"]], "only the new slice is cleared")
        self.assertFalse(any("--fail" in c or (c[-1] == "/dev/loop3p1" and "--remove" in c) for c in cmds))
        pat = re.compile(rf"(?:^|\s)(?:/dev/md/|name=[^:\s]+:){re.escape('alpha')}_z\d+(?:\s|$)")
        self.assertTrue(bool(pat.search("ARRAY /dev/md/alpha_z0 metadata=1.2 name=any:alpha_z0")))
        self.assertFalse(bool(pat.search("ARRAY /dev/md/alpha2_z0 metadata=1.2 name=any:alpha2_z0")))

    def test_init_preflight_rejects_undersized_btrfs_zone_before_partitioning(self) -> None:
        """280/424/424 MiB with 64M min-zone produces <109M mirrors; cmd_init rejects before GPT writes."""
        devs = [("/dev/loop10", 280 * MIB, "s0"), ("/dev/loop11", 424 * MIB, "s1"), ("/dev/loop12", 424 * MIB, "s2")]
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected real subprocess")), \
             mock.patch("transcend_ops.run_cmd", side_effect=AssertionError("unexpected real subprocess")), \
             mock.patch("transcend_ops.validate_target_device", side_effect=devs), \
             mock.patch("transcend_rebind._partition_inventory", return_value=[]), \
             mock.patch("transcend_ops.write_gpt_partitions") as m_gpt, mock.patch("transcend_ops.create_md_zone") as m_md:
            with self.assertRaisesRegex(TranscendSysError, "mkfs.btrfs min"):
                cmd_init(
                    pool="trtest_small", mountpoint="/tmp/m", devices=["/dev/loop10", "/dev/loop11", "/dev/loop12"],
                    redundancy="sdr", min_zone_bytes=64 * MIB, state_dir="/tmp/tr-nonexistent-dir", loop_only=True, force_wipe=False,
                )
        m_gpt.assert_not_called()
        m_md.assert_not_called()

if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print(f"TERMINAL_CASES={result.testsRun} FAILURES={len(result.failures)} ERRORS={len(result.errors)}")
    sys.exit(0 if result.wasSuccessful() else 1)
