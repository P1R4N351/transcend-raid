"""Inject process death after actual simulated kernel effects and reload durable state."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
import unittest
from unittest.mock import patch

import transcend_quarantine as quarantine
import transcend_ops as ops
import transcend_partial_clear as clear
import transcend_rebuild_alias as alias
import transcend_remove_resume as resume
from transcend_sys import SETTLE_UDEV, TranscendSysError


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
        self.held, self.starts = set(), True  # the slices in an array that does not have the zone's name, and whether md can start the array that was made last
        self.freed = []  # the names that were freed of old arrays, and after how many effects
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
        self.install(resume, "_partition_inventory", side_effect=lambda: [{"path": m["part_path"], "partuuid": self.ids[m["drive_id"]]} for m in self.old_zone["members"]])
        self.install(resume, "_member_md", side_effect=self.signatures.get)
        self.install(resume, "read_md_state", side_effect=self.health)
        self.install(resume, "array_uuid", side_effect=lambda op, path: self.live)
        self.install(resume, "wait_md_idle")
        self.install(resume, "stop_md_zone", side_effect=self.stop)
        self.install(resume, "stop_unused_arrays", side_effect=self.let_go)
        self.install(alias, "free_names", side_effect=lambda state, paths: paths and self.freed.append((len(self.effect_log), *paths)))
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

    def let_go(self, parts):
        if self.held & set(parts):
            self.effect_log.append("let go")
            self.held = set()
        return []

    def restart(self, starts=True, held=True):
        """The machine starts again. udev puts the slices that have a superblock into an array without the zone's name."""
        self.live, self.starts = None, starts
        self.held = {path for path, uuid in self.signatures.items() if uuid} if held else set()

    def create(self, path, level, parts, *, md_uuid, **kwargs):
        if self.live or self.held or any(self.signatures[p] for p in parts):
            raise AssertionError("creation touched a live array or uncleared member")
        self.starts = True
        self.effect_log.append("create")
        for part in parts:
            self.signatures[part] = md_uuid
            self.stop_at("partial-create")
        self.live = md_uuid
        self.stop_at("create")
        return path

    def command(self, argv, **kwargs):
        if argv[:3] == ["mdadm", "--assemble", "--run"]:
            uuids = {self.signatures[path] for path in argv[5:]}
            if argv[3:5] != ["--uuid=" + next(iter(uuids)), self.old_path] or len(uuids) != 1:
                raise AssertionError(f"not the array that these slices belong to: {argv}")
            self.effect_log.append("assemble")
            if self.starts and not self.held:
                self.live = uuids.pop()
            elif kwargs.get("check", True):
                raise TranscendSysError("command failed (rc=1): " + " ".join(argv))
        elif argv == SETTLE_UDEV:
            pass
        elif argv[:2] == ["mdadm", "--zero-superblock"]:
            path = argv[-1]
            if self.live or not self.signatures[path]:
                raise AssertionError("attempted to clear a live or blank partition")
            if path in self.held:
                raise TranscendSysError("command failed (rc=2): " + " ".join(argv))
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

    def test_the_old_array_is_let_go_before_its_slices_are_cleared(self):
        """After a restart it has no name, or another one, when the old slice of another drive had taken the zone's name first."""
        for fault, cleared in (("stop", 0), ("clear", 1)):
            with self.subTest(fault=fault), StorageFixture(fault) as world:
                with self.assertRaises(PowerLoss):
                    world.remove()
                self.assertEqual(world.state["pending_remove"]["phase"], "clear")
                before = len(world.effect_log)
                world.restart()
                world.remove()
                self.assertEqual(world.effect_log[before:], ["let go", *(("clear", f"/dev/loop{n}p2", world.old_uuid) for n in range(cleared, 4)), "create", "signature wipe", "add"])

    def test_an_array_of_another_pool_has_the_zones_name(self):
        """Its disks were attached while the machine was off. The error names that array before anything else is done. When it is gone, the removal goes on."""
        for fault in ("evacuate", "stop", "create"):
            with self.subTest(fault=fault), StorageFixture(fault) as world:
                with self.assertRaises(PowerLoss):
                    world.remove()
                before = list(world.effect_log), dict(world.signatures)
                with patch.object(alias, "strange_array", side_effect=lambda zone: "a strange one" if zone["zone_idx"] == 1 else None), self.assertRaisesRegex(TranscendSysError, "^a strange one$"):
                    world.remove()
                self.assertEqual((world.effect_log, world.signatures), before)
                world.remove()
                self.assertNotIn("pending_remove", world.state)

    def test_a_drive_that_takes_no_write_is_told(self):
        """It can be read, so the removal goes on as far as this each time. md knows nothing of it."""
        for fault in (None, "partial-create"):
            with self.subTest(fault=fault), StorageFixture(fault) as world:
                if fault:
                    with self.assertRaises(PowerLoss):
                        world.remove()
                    world.restart()
                works = resume.run_cmd

                def fails(argv, **how):
                    if argv == ["mdadm", "--zero-superblock", "/dev/loop1p2"]:
                        raise TranscendSysError("command failed (rc=2): mdadm: Could not zero superblock on /dev/loop1p2")
                    return works(argv, **how)
                with patch.object(resume, "run_cmd", side_effect=fails), self.assertRaisesRegex(
                        TranscendSysError, "^command failed .* Could not zero superblock on /dev/loop1p2[.] Its drive may have failed: .* unplug that drive and run reprotect: .* gives the removal up[.] Do not unplug it if "):
                    world.remove()
                world.remove()
                self.assertNotIn("pending_remove", world.state)

    def interrupted(self, world):
        with self.assertRaises(PowerLoss):
            world.remove()
        self.assertEqual(world.state["pending_remove"]["phase"], "rebuild")
        return world.state["pending_remove"]["new_uuid"], len(world.effect_log)

    def test_an_array_that_md_cannot_start_any_more_is_made_again(self):
        """Another drive failed while md filled the last member, and the machine was started again since. The array never held anything."""
        for held in (True, False):
            with self.subTest(held=held), StorageFixture("create") as world:
                new, before = self.interrupted(world)
                world.restart(starts=False, held=held)
                world.remove()
                self.assertNotIn("pending_remove", world.state)
                self.assertEqual(world.effect_log[before:], ["let go"] * held + ["assemble", *(("clear", f"/dev/loop{n}p2", new) for n in (1, 2, 3)), "create", "signature wipe", "add"])
                self.assertIn((world.effect_log.index("create", before), world.old_path), world.freed)

    def test_an_array_that_runs_under_another_name_gets_the_zones_name(self):
        """After a restart, when the old slice of another drive had taken the name first."""
        with StorageFixture("create") as world:
            _, before = self.interrupted(world)
            world.restart()
            world.remove()
            self.assertEqual(world.effect_log[before:], ["let go", "assemble", "signature wipe", "add"])

    def test_slices_of_an_array_that_was_half_made_are_let_go_before_they_are_cleared(self):
        with StorageFixture("partial-create") as world:
            new, before = self.interrupted(world)
            world.restart()
            world.remove()
            self.assertEqual(world.effect_log[before:], ["let go", ("clear", "/dev/loop1p2", new), "create", "signature wipe", "add"])

    def test_an_array_that_btrfs_may_have_been_given_is_never_made_again(self):
        with StorageFixture("signature wipe") as world:
            with self.assertRaises(PowerLoss):
                world.remove()
            self.assertEqual(world.state["pending_remove"]["phase"], "add")
            world.restart(starts=False)
            before, signs = len(world.effect_log), dict(world.signatures)
            with self.assertRaisesRegex(TranscendSysError, "^command failed .*mdadm --assemble --run"):
                world.remove()
            self.assertEqual((world.effect_log[before:], world.signatures), (["let go", "assemble"], signs))

    def test_nothing_is_cleared_when_what_is_there_does_not_fit_the_journal(self):
        """After the restart Btrfs has the zone again, another array runs under its name, the old one lacks a disk or has a strange one, or one slice has lost its superblock after Btrfs may have got the array."""
        blank = lambda world: world.signatures.update({"/dev/loop1p2": None})
        cases = [("stop", "clear", lambda world: world.registered.update({2: world.old_path}), "^original zone is still registered"),
                 ("stop", "clear", lambda world: (setattr(world, "live", "foreign-md"), world.signatures.update(dict.fromkeys(world.signatures, "foreign-md"))), "^original md identity changed before stop"),
                 ("stop", "clear", lambda world: (setattr(world, "live", world.old_uuid), blank(world)), "^/dev/md/trtestpower_z1 lacks one of its disks[.] .* Run reprotect: "),
                 ("stop", "clear", lambda world: (setattr(world, "live", world.old_uuid), world.signatures.update({"/dev/loop8p2": world.old_uuid})), "^original md identity changed before stop"),
                 ("partial-create", "rebuild", lambda world: world.registered.update({3: world.old_path}), "^partial replacement has uncertain Btrfs membership"),
                 ("signature wipe", "add", blank, "^partial replacement has uncertain Btrfs membership")]
        for number, (fault, phase, change, error) in enumerate(cases):
            with self.subTest(number, fault=fault), StorageFixture(fault) as world:
                with self.assertRaises(PowerLoss):
                    world.remove()
                self.assertEqual(world.state["pending_remove"]["phase"], phase)
                world.live = None
                change(world)
                before, signs = list(world.effect_log), dict(world.signatures)
                with patch.object(clear, "release"), self.assertRaisesRegex(TranscendSysError, error):
                    world.remove()
                self.assertEqual((world.effect_log, world.signatures), (before, signs))

    def test_a_slice_that_changes_after_the_array_was_let_go_is_not_cleared(self):
        for fault, error in (("stop", "^original md partition changed at /dev/loop2p2$"), ("create", "^partial replacement md UUID changed$")):
            with self.subTest(fault=fault), StorageFixture(fault) as world:
                with self.assertRaises(PowerLoss):
                    world.remove()
                world.restart(starts=False, held=False)
                with patch.object(resume, "stop_unused_arrays", side_effect=lambda paths: world.signatures.update({"/dev/loop2p2": "foreign-md"})) as let_go, \
                        patch.object(resume, "_started_again", return_value={"present": False}), self.assertRaisesRegex(TranscendSysError, error):
                    world.remove()
                let_go.assert_called_once()
                self.assertEqual(world.signatures["/dev/loop2p2"], "foreign-md")

    def test_the_zones_name_is_free_before_its_array_is_made(self):
        """Also when the old slice of a drive that left before has it, and no record says so."""
        with StorageFixture(None) as world:
            world.remove()
            self.assertIn((world.effect_log.index("create"), world.old_path), world.freed)
            self.assertIn((world.effect_log.index("evacuate"), world.old_path), world.freed, "and before the zone is emptied")

    def test_a_disk_that_has_got_a_name_after_the_checks_is_not_written_to(self):
        """Each slice is checked before its old superblock is cleared, one after another. md writes to all of them afterwards, whatever is on them."""
        for fault, drive, found in ((None, "d1", "gpt-other"), (None, "d2", "gpt-other"), (None, "d3", None), ("partial-create", "d1", "gpt-other"), ("clear", "d3", "gpt-other")):
            with self.subTest(fault=fault, drive=drive, found=found), StorageFixture(fault) as world:
                if fault:
                    with self.assertRaises(PowerLoss):
                        world.remove()
                    world.restart()
                before, path = world.effect_log.count("create"), f"/dev/loop{drive[1]}p2"

                def exchanged(state, zone, pending, signatures, registered):
                    if not any(signatures.values()):
                        world.ids[drive] = found
                with patch.object(resume, "_prepare_blank_rebuild", side_effect=exchanged), self.assertRaisesRegex(
                        TranscendSysError, f"^{path} is another partition now than when the command began: disks were unplugged meanwhile, .* Run the command again[.]"):
                    world.remove()
                self.assertEqual(world.effect_log.count("create"), before)
                self.assertIsNone(world.signatures[path])
                world.ids[drive] = "gpt-" + drive
                world.remove()
                self.assertNotIn("pending_remove", world.state)

    def test_an_array_that_lacks_a_disk_is_not_given_to_btrfs(self):
        """Its disk failed while md built it. Only a repair builds the zone again without that disk, so the error names it."""
        target = {"md_path": "/dev/md/x", "raid_level": "raid5", "raid_devices": 3, "members": [{"part_path": path} for path in "abc"]}
        whole, lacks = {"level": "raid5", "raid_disks": 3, "sync_action": "idle", "degraded": 0, "real_dev": "/dev/md5"}, "^/dev/md/x lacks one of its disks[.] That disk may have failed: .* Run reprotect: "
        for changed, members, error in (({}, "abc", None), ({"degraded": 1}, "abc", lacks), ({}, "ab", lacks), ({}, "abcd", lacks), ({"degraded": 1}, "ab", lacks),
                                        ({"level": "raid1"}, "abc", "geometry"), ({"raid_disks": 4}, "abc", "geometry"), ({"sync_action": "resync"}, "abc", "geometry")):
            with self.subTest(changed=changed, members=members), patch.object(resume, "read_md_state", return_value={**whole, **changed}):
                active = lambda device, strict: set(members)
                if error:
                    with self.assertRaisesRegex(TranscendSysError, error):
                        resume._verify_build(target, active)
                else:
                    self.assertIsNone(resume._verify_build(target, active))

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
            world.restart()
            effects = list(world.effect_log)
            with self.assertRaisesRegex(TranscendSysError, "partition identity changed"):
                world.remove()
            self.assertEqual(world.effect_log, effects)
