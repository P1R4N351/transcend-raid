"""Regression tests for guarded pending_remove reconciliation on drive failure (X1/X2/X3)."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_rebuild_alias as rebuild_alias
import transcend_remove_resume as resume
import transcend_zone_rebuild as rezone
from transcend_sys import TranscendSysError

MIB = 1024 ** 2


def _make_state(pool: str, pending: dict) -> dict:
    """Build two-zone mixed-size pool fixture matching Phase A + pending_remove."""
    z0 = {
        "zone_idx": 0, "md_path": f"/dev/md/{pool}_z0", "real_dev": "/dev/md127",
        "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "raid_level": "raid5",
        "raid_devices": 4, "usable_bytes": 192 * MIB,
        "members": [{"drive_id": f"d{i}", "part_num": 1, "part_path": f"/dev/loop{i}p1"} for i in range(4)],
    }
    z1 = {
        "zone_idx": 1, "md_path": f"/dev/md/{pool}_z1", "real_dev": "/dev/md126",
        "start_byte": 68 * MIB, "span_bytes": 64 * MIB, "raid_level": "raid1",
        "raid_devices": 2, "usable_bytes": 64 * MIB,
        "members": [{"drive_id": f"d{i}", "part_num": 2, "part_path": f"/dev/loop{i}p2"} for i in (1, 2, 3)],
    }
    z1["raid_level"], z1["raid_devices"], z1["usable_bytes"] = "raid5", 3, 128 * MIB
    sizes = [256 * MIB, 384 * MIB, 384 * MIB, 640 * MIB]
    drives = [
        {"drive_id": f"d{i}", "path": f"/dev/loop{i}", "size_bytes": sizes[i], "serial": "", "status": "online",
         "partitions": [{"part_num": 1, "part_path": f"/dev/loop{i}p1", "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "zone_idx": 0}]
         + ([{"part_num": 2, "part_path": f"/dev/loop{i}p2", "start_byte": 68 * MIB, "span_bytes": 64 * MIB, "zone_idx": 1}] if i >= 1 else [])}
        for i in range(4)
    ]
    return {
        "schema": ops.STATE_SCHEMA, "pool": pool, "mountpoint": "/tmp/m",
        "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 2,
        "btrfs_uuid": "fsid-1", "drives": drives, "zones": [z0, z1],
        "unprotected_tails": [], "pending_remove": pending,
    }


class PendingFixture(ExitStack):
    """Stateful mock harness exercising real resume reconciliation against X1/X2/X3."""

    def __init__(self, *, dead_id: str, registered: bool, z1_uuid: str = "old-md"):
        super().__init__()
        self.pool = "trtestx3"
        self.dead = dead_id
        self.pending = {
            "drive_id": "d1", "zone_idx": 1, "uuid": "old-md", "new_uuid": "new-md", "phase": "clear",
            "fsid": "fsid-1", "parts": {f"d{i}": f"puuid-d{i}" for i in (1, 2, 3)}, "remaining": {"0": 1},
        }
        self.state = _make_state(self.pool, dict(self.pending))
        self.live_z1_uuid = z1_uuid
        self.live_z1_present = True
        self.registered = {1: f"/dev/md/{self.pool}_z0"}
        if registered:
            self.registered[2] = f"/dev/md/{self.pool}_z1"
        self.sigs = {f"/dev/loop{i}p2": z1_uuid for i in (1, 2, 3) if f"d{i}" != dead_id}
        self.part_uuids = {f"d{i}": f"puuid-d{i}" for i in (1, 2, 3) if f"d{i}" != dead_id}
        self.zeroed: list[str] = []
        self.cmds: list[list[str]] = []
        self._install_mocks()

    def _install_mocks(self) -> None:
        self.state_dir = self.enter_context(TemporaryDirectory())
        md_map = Path(self.state_dir) / "map"
        md_map.touch()
        self.enter_context(patch.object(rebuild_alias, "MDADM_MAP", md_map))
        self.enter_context(patch.object(ops, "pool_lock", return_value=nullcontext()))
        self.enter_context(patch.object(ops, "refresh_device_paths"))
        self.enter_context(patch.object(ops, "load_state", side_effect=lambda *_: self.state))
        self.enter_context(patch.object(ops, "save_state", side_effect=lambda sd, p, st: None))
        self.enter_context(patch.object(ops, "_is_mounted", return_value=True))
        self.enter_context(patch.object(ops, "_drive_present", side_effect=self._drv_present))
        self.enter_context(patch.object(ops, "_active_md_members", side_effect=self._active_members))
        self.enter_context(patch.object(ops, "read_md_state", side_effect=self._md_state))
        self.enter_context(patch.object(ops, "_check_shrink_headroom"))
        self.enter_context(patch.object(ops, "_apply_reprotect_zones"))
        self.enter_context(patch.object(ops, "cmd_status", side_effect=lambda **kw: {"state": "PROTECTED", "pending_remove": self.state.get("pending_remove"), "drives": self.state["drives"]}))
        self.enter_context(patch.object(resume.recovery, "_read_mounts", return_value=set()))
        self.enter_context(patch.object(resume.recovery.quarantine, "_holders", return_value=set()))
        self.enter_context(patch.object(resume.recovery.quarantine, "_sync_slots",
                                        side_effect=lambda real, paths, width: set(range(len(paths)))))
        self.enter_context(patch.object(resume, "read_md_state", side_effect=self._md_state))
        self.enter_context(patch.object(resume, "_mounted_fsid", return_value="fsid-1"))
        self.enter_context(patch.object(resume, "btrfs_device_list", side_effect=lambda *a, **k: list(self.registered.items())))
        self.enter_context(patch.object(resume, "partlabel_path", side_effect=self._lbl_path))
        # Presence asks the drive's labels too when its node is gone; they lead where resume's do.
        self.enter_context(patch.object(rezone, "partlabel_path", side_effect=self._lbl_path))
        self.enter_context(patch.object(resume.os.path, "exists", side_effect=lambda p: p in self.sigs or p.endswith("_z1")))
        self.enter_context(patch.object(resume, "_partition_id", side_effect=lambda p, m: self.part_uuids[m["drive_id"]]))
        self.enter_context(patch.object(resume, "_partition_inventory", side_effect=lambda: [{"path": f"/dev/loop{did[1:]}p2", "partuuid": guid} for did, guid in self.part_uuids.items()]))
        self.enter_context(patch.object(resume, "_member_md", side_effect=lambda p: self.sigs.get(p)))
        self.enter_context(patch.object(resume, "array_uuid", side_effect=lambda op, p: self.live_z1_uuid or "none"))
        self.enter_context(patch.object(resume, "stop_md_zone", side_effect=self._stop_z1))
        self.enter_context(patch.object(resume, "create_md_zone", side_effect=self._create_z1))
        self.enter_context(patch.object(resume, "wait_md_idle"))
        self.enter_context(patch.object(resume, "run_cmd", side_effect=self._run_cmd))
        self.enter_context(patch.object(resume, "verify_remove_zone", side_effect=lambda z, m, act: self.live_z1_uuid))

    def _drv_present(self, path: str) -> bool:
        return self.dead == "" or not path.endswith(self.dead[-1])

    def _lbl_path(self, lbl: str, _own=None) -> str | None:
        did = lbl.split("_")[1]
        p = f"/dev/loop{did[-1]}p{lbl[-1]}"
        return p if did != self.dead else None

    def _active_members(self, path: str, strict: bool = True) -> set[str]:
        if path.endswith("_z0") or path == "/dev/md127":
            return {f"/dev/loop{i}p1" for i in range(4) if f"d{i}" != self.dead}
        return set(self.sigs) if self.live_z1_present else set()

    def _md_state(self, path: str) -> dict:
        if path.endswith("_z0"):
            deg = 1 if self.dead else 0
            return {"present": True, "real_dev": "/dev/md127", "degraded": deg, "sync_action": "idle", "level": "raid5", "raid_disks": 4}
        if not self.live_z1_present:
            return {"present": False, "real_dev": path, "degraded": 0, "sync_action": "missing"}
        deg = 1 if (self.dead and self.live_z1_uuid == "old-md") else 0
        lvl = "raid5" if self.live_z1_uuid == "old-md" or len(self.sigs) != 2 else "raid1"
        return {"present": True, "real_dev": "/dev/md126", "degraded": deg, "sync_action": "idle", "level": lvl, "raid_disks": len(self.sigs) + deg}

    def _stop_z1(self, path: str) -> None:
        self.live_z1_present = False
        self.cmds.append(["stop", path])

    def _create_z1(self, path: str, level: str, parts: list[str], *, md_uuid: str, **kw) -> str:
        self.live_z1_uuid = md_uuid
        self.live_z1_present = True
        for p in parts:
            self.sigs[p] = md_uuid
        self.cmds.append(["create", path, level, *parts])
        return "/dev/md126"

    def _run_cmd(self, argv: list[str], **kw) -> None:
        self.cmds.append(argv)
        if argv[:2] == ["mdadm", "--zero-superblock"]:
            self.zeroed.append(argv[-1])
            self.sigs[argv[-1]] = None
        elif argv[:3] == ["btrfs", "device", "add"]:
            self.registered[3] = f"/dev/md/{self.pool}_z1"


class PendingRemoveDriveFailureTests(unittest.TestCase):
    def test_healthy_pending_remove_still_refuses_reprotect_and_replace(self) -> None:
        with PendingFixture(dead_id="", registered=False) as fx:
            with self.assertRaisesRegex(TranscendSysError, "pending drive removal"):
                ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            with patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop9", 640 * MIB, "")):
                with self.assertRaisesRegex(TranscendSysError, "pending drive removal"):
                    ops.cmd_replace(pool=fx.pool, old_target="d1", new_device="/dev/loop9", state_dir="/tmp", loop_only=True, force_wipe=False)
            self.assertEqual(fx.cmds, [])
            self.assertIsNotNone(fx.state.get("pending_remove"))

    def test_x3_evacuated_d1_dies_reconciles_via_reprotect_and_clears_checkpoint(self) -> None:
        with PendingFixture(dead_id="d1", registered=False) as fx:
            res = ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(res["state"], "PROTECTED")
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual(fx.state["drives"][1]["status"], "removed")
            self.assertEqual(fx.state["zones"][1]["raid_level"], "raid1")
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d2", "d3"])
            self.assertEqual(sorted(fx.zeroed), ["/dev/loop2p2", "/dev/loop3p2"])
            self.assertIn(f"/dev/md/{fx.pool}_z1", fx.registered.values())

    def test_x2_evacuated_d2_dies_preserves_healthy_d1_online(self) -> None:
        with PendingFixture(dead_id="d2", registered=False) as fx:
            ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual(fx.state["drives"][1]["status"], "online")
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d1", "d3"])
            self.assertEqual(fx.state["zones"][1]["raid_level"], "raid1")

    def test_x3_evacuated_d1_dies_reconciles_before_replace(self) -> None:
        with PendingFixture(dead_id="d1", registered=False) as fx:
            seen_states: list[tuple[bool, list[str]]] = []
            def _fake_apply(**kw):
                seen_states.append(("pending_remove" not in kw["state"], [m["drive_id"] for m in fx.state["zones"][1]["members"]]))
                # Stands in for the zone steps: the new drive takes d1's places.
                for zone in kw["state"]["zones"]:
                    for member in zone["members"]:
                        if member["drive_id"] == "d1":
                            member["drive_id"] = kw["journal"]["new_id"]
            with (
                patch("transcend_rebind._partition_inventory", return_value=[]),
                patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop9", 384 * MIB, "")),
                patch("transcend_ops_ext.write_gpt_partitions", side_effect=lambda d, s, **k: [f"{d}p{i}" for i in range(1, len(s) + 1)]),
                patch("transcend_ops_ext._apply_replace_zones", side_effect=_fake_apply),
            ):
                ops.cmd_replace(pool=fx.pool, old_target="d1", new_device="/dev/loop9", state_dir="/tmp", loop_only=True, force_wipe=False)
            self.assertEqual(seen_states, [(True, ["d2", "d3"])])
            self.assertEqual(fx.state["drives"][1]["status"], "replaced")

    def test_post_add_registered_new_uuid_adopted_without_stop_or_wipe(self) -> None:
        with PendingFixture(dead_id="d1", registered=True, z1_uuid="new-md") as fx:
            fx.sigs = {f"/dev/loop{i}p2": "new-md" for i in (2, 3)}
            ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d2", "d3"])
            self.assertEqual(fx.cmds, [])

    def test_foreign_partuuid_refuses_evacuated_recovery_before_zero_superblock(self) -> None:
        def left_at_that(state, surviving_ids, present, save, error):
            raise error  # how reprotect goes on without that slice is tested in test_emptied_by_remove.py
        with PendingFixture(dead_id="d1", registered=False) as fx, patch.object(rezone, "take_over", side_effect=left_at_that):
            fx.part_uuids["d2"] = "foreign-partuuid"
            with self.assertRaisesRegex(TranscendSysError, "partition identity changed"):
                ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(fx.zeroed, [])

    def test_a_disk_that_has_got_a_name_after_the_checks_is_not_written_to(self) -> None:
        """The slices that are left were checked and cleared one after another. md writes to all of them then, whatever is on them."""
        def left_at_that(state, surviving_ids, present, save, error):
            raise error
        for drive, found in (("d2", "puuid-other"), ("d3", "puuid-other"), ("d3", None)):
            with self.subTest(drive=drive, found=found), PendingFixture(dead_id="d1", registered=False) as fx, patch.object(rezone, "take_over", side_effect=left_at_that):
                own, path = fx.part_uuids[drive], f"/dev/loop{drive[1]}p2"
                with patch.object(resume, "_prepare_blank_rebuild", side_effect=lambda *_: fx.part_uuids.update({drive: found})), self.assertRaisesRegex(
                        TranscendSysError, f"^{path} is another partition now than when the command began: "):
                    ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
                self.assertNotIn("create", [argv[0] for argv in fx.cmds])
                fx.part_uuids[drive] = own
                ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
                self.assertNotIn("pending_remove", fx.state)

    def test_a_journal_of_the_first_version_has_no_identities_to_compare(self) -> None:
        with PendingFixture(dead_id="d1", registered=False) as fx, patch.object(resume, "_normalize_pending_metadata", side_effect=lambda state, zone, pending, save: pending):
            del fx.state["pending_remove"]["parts"]
            ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertIn("create", [argv[0] for argv in fx.cmds])
            self.assertNotIn("pending_remove", fx.state)

    def test_monitor_attempts_reprotect_when_pending_zone_missing_during_x3(self) -> None:
        st = {"pool": "trtestx3", "mounted": True, "degraded_zones": 1, "missing_zones": 1,
              "zones": [{"zone_idx": 1, "sync_action": "missing"}],
              "pending_remove": {"drive_id": "d1", "zone_idx": 1}}
        with patch.object(ops, "cmd_status", return_value=dict(st)),              patch.object(ops, "cmd_reprotect", return_value={"pool": "trtestx3", "degraded_zones": 0, "missing_zones": 0}) as rep:
            res = ops.cmd_monitor(pool="trtestx3", state_dir="/tmp", loop_only=True)
        self.assertEqual((res["action"], rep.call_count), ("auto_reprotected", 1))

    def test_between_zones_foreign_fsid_refuses_clearing_checkpoint(self) -> None:
        with PendingFixture(dead_id="d1", registered=False) as fx:
            fx.state["pending_remove"] = {"drive_id": "d1", "zone_idx": None}
            with patch.object(resume, "_mounted_fsid", return_value="foreign-fsid"):
                with self.assertRaisesRegex(TranscendSysError, "is not filesystem fsid-1"):
                    ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(fx.state["pending_remove"], {"drive_id": "d1", "zone_idx": None})

    def test_x2_kill_after_recovery_btrfs_add_resumes_same_boot(self) -> None:
        class RecoveryKill(RuntimeError):
            pass
        with PendingFixture(dead_id="d2", registered=False) as fx:
            orig_run = fx._run_cmd
            kill_next = [True]
            def _kill_after_add(argv, **kw):
                orig_run(argv, **kw)
                if kill_next[0] and argv[:3] == ["btrfs", "device", "add"]:
                    kill_next[0] = False
                    raise RecoveryKill("simulated kill after btrfs device add")
            with patch.object(resume, "run_cmd", side_effect=_kill_after_add):
                with self.assertRaises(RecoveryKill):
                    ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(fx.state["pending_remove"]["recovery_member_ids"], ["d1", "d3"])
            before_cmds = len(fx.cmds)
            before_zero = len(fx.zeroed)
            res = ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(res["state"], "PROTECTED")
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual(fx.state["drives"][1]["status"], "online")
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d1", "d3"])
            self.assertEqual((len(fx.cmds), len(fx.zeroed)), (before_cmds, before_zero))

    def test_x2_kill_after_recovery_btrfs_add_cold_boot_pending_boot_device(self) -> None:
        with PendingFixture(dead_id="d2", registered=True, z1_uuid="rec-md") as fx:
            fx.sigs = {f"/dev/loop{i}p2": "rec-md" for i in (1, 3)}
            fx.state["pending_remove"]["recovery_uuid"] = "rec-md"
            fx.state["pending_remove"]["recovery_member_ids"] = ["d1", "d3"]
            z1 = fx.state["zones"][1]
            with patch.object(resume, "assemble_owned_zone", return_value="/dev/md126") as asm,                  patch.object(resume, "run_cmd") as blk:
                blk.return_value = type("R", (), {"returncode": 0, "stdout": f"TYPE=btrfs\nLABEL={fx.pool}\nUUID=fsid-1\n"})()
                dev = resume.pending_boot_device(fx.state, z1, [], fx._active_members, True)
                self.assertEqual(dev, "/dev/md126")
                self.assertEqual(asm.call_args[0][2], ["/dev/loop1p2", "/dev/loop3p2"])
                blk.return_value = type("R", (), {"returncode": 2, "stdout": ""})()
                self.assertIsNone(resume.pending_boot_device(fx.state, z1, [], fx._active_members, True))


if __name__ == "__main__":
    unittest.main()
