"""Inject process death after actual simulated kernel effects and reload durable state."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
import unittest
from unittest.mock import patch

import transcend_quarantine as quarantine
import transcend_ops as ops
import transcend_remove_resume as resume
from transcend_sys import TranscendSysError


class PowerLoss(Exception):
    """The last command completed but the caller never returned or saved."""


class StorageFixture(ExitStack):
    def __init__(self, fault):
        super().__init__()
        self.pool = "trtestpower"
        self.old_path = "/dev/md/trtestpower_z1"
        self.other_path = "/dev/md/trtestpower_z0"
        self.old_uuid = "old-md"
        self.live = self.old_uuid
        self.fault = fault
        self.effect_log = []
        drives = [{"drive_id": f"d{i}", "path": f"/dev/loop{i}", "status": "online", "partitions": []}
                  for i in range(4)]
        def zone(idx, members):
            return {"zone_idx": idx, "md_path": [self.other_path, self.old_path][idx],
                    "raid_level": "raid5", "raid_devices": len(members),
                    "start_byte": 4 << 20, "span_bytes": 64 << 20,
                    "members": [{"drive_id": f"d{i}", "part_num": idx+1,
                                 "part_path": f"/dev/loop{i}p{idx+1}"} for i in members]}
        self.old_zone = zone(1, range(4))
        self.state = {"schema": ops.STATE_SCHEMA, "pool": self.pool, "mountpoint": "/mock",
                      "redundancy": "sdr", "zones": [zone(0, range(1,4)), self.old_zone], "drives": drives,
                      "unprotected_tails": []}
        self.signatures = {m["part_path"]: self.old_uuid for m in self.old_zone["members"]}
        self.ids = {m["drive_id"]: "gpt-" + m["drive_id"] for m in self.old_zone["members"]}
        self.registered = {1: self.other_path, 2: self.old_path}
        self.mock_probes()

    def mock_probes(self):
        self.install(ops, "pool_lock", return_value=nullcontext())
        self.install(ops, "_load_operational_state", side_effect=lambda *a, **k: deepcopy(self.state))
        self.install(ops, "save_state", side_effect=lambda directory, pool, state: setattr(self, "state", deepcopy(state)))
        self.install(ops, "_drive_present", return_value=True)
        self.install(ops, "_is_mounted", return_value=True)
        self.install(ops, "_check_shrink_headroom")
        self.install(ops, "cmd_status", return_value={"mounted": True})
        self.install(ops, "verify_remove_zone", side_effect=self.verify)
        self.install(ops, "_active_md_members", side_effect=self.active)
        self.install(resume, "verify_remove_zone", side_effect=self.verify)
        self.install(resume, "_shared_fsid", return_value="btrfs-fsid")
        self.install(resume, "_mounted_fsid", return_value="btrfs-fsid")
        self.install(quarantine, "_holders", return_value=set())
        self.install(resume, "btrfs_device_list", side_effect=lambda *a, **k: list(self.registered.items()))
        self.install(resume, "_partition_id", side_effect=lambda pool, member: self.ids[member["drive_id"]])
        self.install(resume, "_member_md", side_effect=self.signatures.get)
        self.install(resume, "read_md_state", side_effect=self.health)
        self.install(resume, "array_uuid", side_effect=lambda op, path: self.live)
        self.install(resume, "wait_md_idle")
        self.install(resume, "stop_md_zone", side_effect=self.stop)
        self.install(resume, "create_md_zone", side_effect=self.create)
        self.install(resume, "evacuate_btrfs_device", side_effect=self.evacuate)
        self.install(resume, "run_cmd", side_effect=self.command)

    def install(self, module, name, **kwargs):
        return self.enter_context(patch.object(module, name, **kwargs))

    def stop_at(self, point):
        if self.fault == point:
            self.fault = None
            raise PowerLoss(point)

    def active(self, path, strict):
        return {p for p, uuid in self.signatures.items() if uuid is not None and uuid == self.live}

    def health(self, path):
        return {"present": bool(self.live), "real_dev": path,
                "level": "raid5", "raid_disks": 4 if self.live == self.old_uuid else 3,
                "degraded": 0, "sync_action": "idle"}

    def verify(self, z, mountpoint, active):
        if z["md_path"] == self.other_path:
            return "other-md"
        if self.old_path not in self.registered.values() or not self.live:
            raise TranscendSysError("zone is not registered")
        return self.live

    def evacuate(self, device, mount):
        if self.live != self.old_uuid or device not in self.registered.values():
            raise AssertionError("replayed evacuation")
        self.effect_log.append("evacuate")
        del self.registered[2]
        self.stop_at("evacuate")

    def stop(self, path):
        if path in self.registered.values():
            raise AssertionError("stopped registered array")
        self.effect_log.append("stop")
        self.live = None
        self.stop_at("stop")

    def create(self, path, level, parts, *, md_uuid, **kwargs):
        if self.live or any(self.signatures[p] for p in parts):
            raise AssertionError("creation touched a live array or uncleared member")
        self.effect_log.append("create")
        for part in parts:
            self.signatures[part] = md_uuid
            self.stop_at("partial-create")
        self.live = md_uuid
        self.stop_at("create")
        return path

    def command(self, argv, **kwargs):
        if argv[:2] == ["mdadm", "--zero-superblock"]:
            path = argv[-1]
            if self.live or not self.signatures[path]:
                raise AssertionError("attempted to clear a live or blank partition")
            self.effect_log.append(("clear", path, self.signatures[path]))
            self.signatures[path] = None
            self.stop_at("clear")
        elif argv[:2] == ["wipefs", "-a"]:
            if (argv[-1] != self.old_path or self.old_path in self.registered.values()
                    or not self.live or self.live == self.old_uuid):
                raise AssertionError("wiped a registered or unidentified MD device")
            self.effect_log.append("signature wipe")
            self.stop_at("signature wipe")
        elif argv[:3] == ["btrfs", "device", "add"]:
            if self.old_path in self.registered.values() or not self.live or self.live == self.old_uuid:
                raise AssertionError("duplicate or incorrect device add")
            self.effect_log.append("add")
            self.registered[3] = self.old_path
            self.stop_at("add")
        else:
            raise AssertionError(f"unexpected command {argv}")

    def remove(self):
        ops.cmd_remove(pool=self.pool, target="d0", state_dir="/mock", loop_only=True)


class RemovalCrashTests(unittest.TestCase):
    def test_resume_after_each_irreversible_command_and_repeat(self):
        for fault in ("evacuate", "stop", "clear", "partial-create", "create", "signature wipe", "add"):
            with self.subTest(fault=fault), StorageFixture(fault) as world:
                with self.assertRaises(PowerLoss):
                    world.remove()
                self.assertEqual(world.state["pending_remove"]["zone_idx"], 1)
                world.remove()
                self.assertNotIn("pending_remove", world.state)
                self.assertEqual(world.state["drives"][0]["status"], "removed")
                self.assertEqual(world.effect_log.count("evacuate"), 1)
                self.assertEqual(world.effect_log.count("add"), 1)
                self.assertEqual(len([e for e in world.effect_log if isinstance(e, tuple)
                                      and e[2] == world.old_uuid]), 4)
                self.assertEqual(len(world.registered), 2)
                self.assertEqual(world.state["zones"][1]["raid_devices"], 3)
                effects = list(world.effect_log)
                with self.assertRaisesRegex(TranscendSysError, "already removed"):
                    world.remove()
                self.assertEqual(world.effect_log, effects)

    def test_legacy_uuid_only_checkpoint_after_evacuation_replays_without_second_removal(self):
        with StorageFixture(None) as world:
            world.state["pending_remove"] = {"drive_id": "d0", "zone_idx": 1, "uuid": world.old_uuid}
            del world.registered[2]
            world.remove()
            self.assertNotIn("pending_remove", world.state)
            self.assertNotIn("evacuate", world.effect_log)
            self.assertEqual(world.effect_log.count("add"), 1)

    def test_reused_gpt_identity_is_not_cleared_after_a_crash(self):
        with StorageFixture("stop") as world:
            with self.assertRaises(PowerLoss):
                world.remove()
            world.ids["d1"] = "foreign-gpt"
            effects = list(world.effect_log)
            with self.assertRaisesRegex(TranscendSysError, "partition identity changed"):
                world.remove()
            self.assertEqual(world.effect_log, effects)
