"""A degraded evacuation may create a new MD only from its checkpointed, blank survivors."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import os

import transcend_assemble as assemble
from test_btrfs_missing_devices import FSID, mounted_kernel

import transcend_rebuild_alias as alias
import transcend_remove_resume as removal
import transcend_retired as retired
import transcend_sys as storage
from transcend_sys import TranscendSysError


class RecoverySubsetTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.paths = {did: str(self.root / (did + "p1")) for did in ("d0", "d1", "d2", "d3")}
        self.guids = {self.paths[did]: "guid-" + did for did in self.paths}
        self.raw_inventories = {}
        self.signatures = dict.fromkeys(self.paths.values())
        self.signatures[self.paths["d0"]] = "parked"
        self.members = [{"drive_id": d, "part_num": 1, "part_path": self.paths[d]} for d in ("d1", "d2", "d3")]
        self.zone = {"zone_idx": 3, "md_path": "/dev/md/trtest_z3", "raid_level": "raid5", "raid_devices": 3,
                     "start_byte": 0, "span_bytes": 128 * 1024 * 1024, "members": self.members}
        self.state = {"pool": "trtest", "redundancy": "sdr", "btrfs_uuid": FSID, "mountpoint": "/mnt/test",
                      "zones": [{"zone_idx": 0, "md_path": "/dev/md100", "members": []}, self.zone], "drives": []}
        self.pending = {"zone_idx": 3, "uuid": "original", "new_uuid": "planned", "drive_id": "d2", "phase": "rebuild",
                        "fsid": FSID, "remaining": {"0": 4}, "parts": {d: "guid-" + d for d in ("d1", "d2", "d3")}}
        self.state["pending_remove"] = self.pending
        self.records = {"zone_idx": 3, "md_uuid": "parked", "part_num": 1, "parts": {d: "guid-" + d for d in self.paths}}
        self.make_disks()
        self.make_kernel()
        self.wire_commands()

    def make_disks(self):
        self.labels = {}
        for did, path in self.paths.items():
            disk = self.root / ("disk-" + did)
            part = {"part_num": 1, "part_path": path, "zone_idx": 3}
            if did == "d0":
                part.update(zone_idx=None, reclaim_failed=True, quarantine_cleanup=self.records)
            if did != "d2":
                disk.touch()
                Path(path).touch()
                self.labels[f"trtest_{did}_p1"] = path
            self.state["drives"].append({"drive_id": did, "path": str(disk), "partitions": [part]})

    def make_kernel(self):
        self.map_file = self.root / "md-map"
        self.map_file.write_text("md114 1.2 parked /dev/md/trtest_z3\n")
        info = self.root / FSID / "devinfo/4"
        info.mkdir(parents=True)
        (info / "missing").write_text("0")
        kernel = self.root / "md114"
        (kernel / "slaves").mkdir(parents=True)
        (kernel / "slaves/d0p1").touch()
        (kernel / "md").mkdir()
        (kernel / "md/array_state").write_text("inactive")
        self.holders = {self.paths["d0"]: {"md114"}}
        self.registered = [(4, "/dev/md100")]
        self.kernel = mounted_kernel(self, FSID, self.registered)
        self.uuids = {"/dev/md100": "other-md", self.paths["d0"]: "parked"}
        self.writes = []
        self.saved = []
        self.after_stop = lambda: None

    def wire_commands(self):
        self.mock(alias, "MDADM_MAP", new=self.map_file)
        self.mock(alias, "zone_link_snapshot", return_value=None, create=True)
        self.mock(alias, "remove_stopped_zone_link", create=True)
        lexists = os.path.lexists
        self.mock(alias.os.path, "lexists", side_effect=lambda p: False if p == self.zone["md_path"] else lexists(p))
        self.mock(retired, "MD_SYSFS", new=self.root)
        self.mock(alias.quarantine, "MD_SYSFS", new=self.root)
        self.mock(storage, "BTRFS_SYSFS", new=self.root)
        self.mock(removal, "_mounted_fsid", return_value=FSID)
        self.mock(removal, "_verify_recovery_fs_idle")
        self.mock(removal, "partlabel_path", side_effect=lambda label, _own=None: self.labels.get(label))
        self.mock(removal, "array_uuid", side_effect=lambda probe, path: self.uuids.get(path, self.signatures.get(path)))
        self.mock(removal, "verify_remove_zone", side_effect=self.read_registered_zone)
        realpath = os.path.realpath
        self.mock(alias.os.path, "realpath", side_effect=lambda p: ("/dev/md120" if p == self.zone["md_path"] and "create" in self.writes else realpath(p)))
        self.mock(removal, "btrfs_device_list", side_effect=lambda *a, **k: list(self.registered))
        self.mock(removal, "read_md_state", side_effect=self.postcreate_geometry)
        self.mock(removal, "wait_md_idle")
        self.mock(alias.quarantine, "_holders", side_effect=lambda path: self.holders.get(path, set()))
        self.mock(removal, "_partition_inventory", side_effect=lambda: [{"path": os.path.realpath(path), "partuuid": guid} for path, guid in self.guids.items() if Path(path).exists()])
        self.mock(assemble, "run_cmd", side_effect=self.md_export)
        for module in (alias, removal, retired):
            self.mock(module, "run_cmd", side_effect=self.command)
        self.create = self.mock(removal, "create_md_zone", side_effect=self.create_md)

    def mock(self, module, name, **kwargs):
        return self.stack.enter_context(patch.object(module, name, **kwargs))

    def md_export(self, args, **_kwargs):
        self.assertEqual(args, ["mdadm", "--examine", "--export", self.paths["d0"]])
        return SimpleNamespace(returncode=0, stdout="MD_NAME=host:trtest_z3\nMD_UUID=parked\n", stderr="")

    def command(self, args, **_kwargs):
        result = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "lsblk":
            result.returncode, result.stdout = (0, self.guids[args[-1]]) if Path(args[-1]).exists() else (32, "")
        elif args[:2] == ["wipefs", "--no-act"]:
            self.assertTrue(Path(args[-1]).exists(), args)
            signed = self.signatures[args[-1]]
            normal = json.dumps({"signatures": [{"type": "linux_raid_member"}] if signed else []})
            result.stdout = self.raw_inventories.get(args[-1], normal)
        elif args == ["mdadm", "--stop", "/dev/md114"]:
            self.writes.append("stop")
            self.holders[self.paths["d0"]].clear()
            self.map_file.unlink()
            self.after_stop()
        elif args == ["udevadm", "settle", "--timeout=90"]:
            pass
        elif args == ["wipefs", "-a", "/dev/md120"]:
            self.writes.append("wipe-created-array")
        elif args[:3] == ["btrfs", "device", "add"] and args[-2:] == ["/dev/md120", "/mnt/test"]:
            self.registered.append((9, "/dev/md120"))
            self.kernel.set_roster(FSID, self.registered)
            self.writes.append("register")
        else:
            self.fail(f"unexpected storage command {args}")
        return result

    def postcreate_geometry(self, path):
        if path == self.zone["md_path"] and "create" in self.writes:
            return dict(present=True, real_dev="/dev/md120", level="raid1", raid_disks=2, sync_action="idle", degraded=0)
        return {"present": False}

    def create_md(self, name, level, parts, *, md_uuid, members_cleared, use_bitmap):
        if self.map_file.exists():
            raise TranscendSysError("simulated kernel refuses name held by parked MD")
        self.assertEqual((name, level), (self.zone["md_path"], "raid1"))
        self.assertEqual(parts, [self.paths["d1"], self.paths["d3"]])
        self.assertEqual(md_uuid, self.pending["recovery_uuid"])
        self.assertEqual(self.pending["recovery_member_ids"], ["d1", "d3"])
        self.assertTrue(members_cleared)
        self.uuids["/dev/md120"] = md_uuid
        self.signatures.update(dict.fromkeys(parts, md_uuid))
        self.writes.append("create")
        return "/dev/md120"

    def read_registered_zone(self, zone, mountpoint, active_members):
        self.assertEqual((zone["real_dev"], mountpoint), ("/dev/md120", "/mnt/test"))
        self.assertIn((9, zone["real_dev"]), self.registered)
        return self.uuids[zone["real_dev"]]

    def fallback(self):
        self.state.pop("pending_remove")
        self.pending["parts"]["d0"] = "guid-d0"
        self.pending.pop("new_uuid")
        self.pending.pop("drive_id")
        self.pending["phase"] = "evacuate"
        self.state["pending_reclaim"] = {"zone_idx": 3, "drive_id": "d2", "md_uuid": "original",
                                         "parts": dict(self.pending["parts"]), "devid": 9, "fallback": self.pending}

    def reconcile(self):
        def save():
            self.saved.append((self.pending["recovery_uuid"], list(self.pending["recovery_member_ids"])))
        def active(path, *, strict):
            return {self.paths[d] for d in ("d1", "d3")} if path == "/dev/md120" else set()
        return removal._reconcile_evacuated_zone(self.state, self.zone, self.pending, os.path.exists, active, save)

    def check_recovery(self):
        update = self.reconcile()
        self.assertEqual(update["members"], [self.members[0], self.members[2]])
        self.assertEqual(self.saved, [(self.pending["recovery_uuid"], ["d1", "d3"])])
        self.assertEqual(self.writes, ["stop", "create", "wipe-created-array", "register"])
        self.create.assert_called_once()
        self.assertEqual(self.signatures[self.paths["d0"]], "parked")

    def test_degraded_removal_creates_only_the_saved_survivor_subset(self):
        self.check_recovery()

    def test_degraded_reclaim_fallback_creates_only_the_saved_survivor_subset(self):
        self.fallback()
        self.check_recovery()


    def checkpoint(self):
        self.pending.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])

    def release(self):
        alias.release_parked_rebuild_name(self.state, self.zone, self.pending)

    def assert_refusal_before_writes(self):
        with self.assertRaises(TranscendSysError):
            self.release()
        self.assertEqual(self.writes, [])
        self.create.assert_not_called()

    def test_existing_clear_checkpoint_resumes_without_replacing_its_saved_uuid(self):
        self.checkpoint()
        self.pending["phase"] = "clear"
        self.reconcile()
        self.assertEqual(self.saved, [])
        self.assertEqual(self.uuids["/dev/md120"], "recovered")
        self.assertEqual(self.writes, ["stop", "create", "wipe-created-array", "register"])

    def test_rejects_malformed_absent_or_unrecorded_survivors(self):
        self.checkpoint()
        for ids in (["d1"], ["d1", "d3", "d3"], ["d1", "foreign"], ["d1", "d2"], []):
            with self.subTest(ids=ids), patch.dict(self.pending, {"recovery_member_ids": ids}):
                self.assert_refusal_before_writes()
        with patch.dict(self.pending, {"phase": "unknown"}):
            self.assert_refusal_before_writes()

    def test_only_genuine_fallback_receipt_can_own_checkpoint(self):
        self.fallback()
        self.checkpoint()
        outer = self.state["pending_reclaim"]
        for changes in ({"md_uuid": "foreign"}, {"parts": {"d1": "guid-d1"}}, {"zone_idx": 0}):
            with self.subTest(changes=changes), patch.dict(outer, changes):
                self.assert_refusal_before_writes()
        with patch.dict(self.state, {"pending_remove": self.pending}):
            self.assert_refusal_before_writes()

    def test_all_survivors_must_have_expected_guid_no_holder_and_an_empty_signature_list(self):
        self.checkpoint()
        path = self.paths["d3"]
        for source, change in ((self.guids, {path: "foreign-guid"}), (self.holders, {path: {"md555"}}),
                               (self.raw_inventories, {path: '{"signatures":null}'}),
                               (self.raw_inventories, {path: '{"signatures":[{"type":"xfs"}]}'})):
            with self.subTest(change=change), patch.dict(source, change):
                self.assert_refusal_before_writes()

    def test_recovery_uuid_must_differ_from_all_enrolled_parked_and_checkpoint_uuids(self):
        self.checkpoint()
        for identity in ("original", "planned", "other-md", "parked", ""):
            with self.subTest(identity=identity), patch.dict(self.pending, {"recovery_uuid": identity}):
                self.assert_refusal_before_writes()

    def test_degraded_removal_refuses_an_original_uuid_reused_for_planned_rebuild(self):
        self.checkpoint()
        self.pending["new_uuid"] = self.pending["uuid"]
        self.assert_refusal_before_writes()

    def test_actual_recovery_never_creates_when_an_enrolled_survivor_has_another_holder(self):
        self.holders[self.paths["d3"]] = {"md777"}
        with self.assertRaises(TranscendSysError):
            self.reconcile()
        self.assertEqual(self.writes, [])
        self.create.assert_not_called()

    def assert_post_stop_change_defers_create(self):
        with self.assertRaises(TranscendSysError):
            self.reconcile()
        self.assertEqual(self.writes, ["stop"])
        self.create.assert_not_called()
        self.assertEqual(self.saved[-1][1], ["d1", "d3"])

    def test_post_stop_survivor_guid_is_verified_again(self):
        path = self.paths["d3"]
        self.after_stop = lambda: self.guids.update({path: "changed"})
        self.assert_post_stop_change_defers_create()

    def test_post_stop_survivor_signature_is_verified_again(self):
        self.fallback()
        self.after_stop = lambda: self.raw_inventories.update({self.paths["d1"]: '{"signatures":[{"type":"ext4"}]}'})
        self.assert_post_stop_change_defers_create()

    def test_post_stop_survivor_holder_is_verified_again(self):
        self.after_stop = lambda: self.holders.update({self.paths["d3"]: {"md202"}})
        self.assert_post_stop_change_defers_create()

    def manual_name(self, target="/dev/md114"):
        from transcend_sys import remove_stopped_zone_link, zone_link_snapshot
        self.legacy_link = self.root / "legacy-name"
        self.legacy_link.symlink_to(target)
        name = self.zone["md_path"]
        islink, lexists, realpath = os.path.islink, os.path.lexists, os.path.realpath
        self.mock(alias.os.path, "islink", side_effect=lambda p: islink(self.legacy_link) if p == name else islink(p))
        self.mock(alias.os.path, "lexists", side_effect=lambda p: lexists(self.legacy_link) if p == name else lexists(p))
        self.mock(alias.os.path, "realpath", side_effect=lambda p: (
            realpath(self.legacy_link) if p == name and lexists(self.legacy_link) else realpath(p)))
        self.mock(alias, "zone_link_snapshot", side_effect=lambda path, dev: zone_link_snapshot(str(self.legacy_link), dev))
        self.mock(alias, "remove_stopped_zone_link", side_effect=lambda path, snapshot: remove_stopped_zone_link(str(self.legacy_link), snapshot))
        self.read_owner = []
        self.mock(removal, "read_md_state", side_effect=self.geometry_from_link)

    def geometry_from_link(self, path):
        if path != self.zone["md_path"]:
            return self.postcreate_geometry(path)
        linked = self.legacy_link.is_symlink()
        self.read_owner.append((linked, list(self.writes)))
        if linked:
            dev = os.readlink(self.legacy_link)
            if dev == "/dev/md114":
                raise TranscendSysError("inactive holder has no readable degraded count")
            return {"present": True, "real_dev": dev}
        return self.postcreate_geometry(path)

    def test_releases_original_manual_link_before_reading_owner_geometry(self):
        self.manual_name()
        self.after_stop = lambda: self.assertEqual(self.saved, [(self.pending["recovery_uuid"], ["d1", "d3"])])
        self.check_recovery()
        self.assertTrue(self.read_owner)
        self.assertFalse(self.legacy_link.is_symlink())
        for linked, writes in self.read_owner:
            self.assertFalse(linked)
            self.assertIn("stop", writes)

    def test_reused_manual_name_keeps_new_link_and_prevents_create(self):
        self.manual_name()
        def install_replacement():
            replacement = self.root / "replacement"
            replacement.symlink_to("/dev/md222")
            replacement.replace(self.legacy_link)
        self.after_stop = install_replacement
        with self.assertRaises(TranscendSysError):
            self.reconcile()
        self.assertEqual(os.readlink(self.legacy_link), "/dev/md222")
        self.assertEqual(self.writes, ["stop"])
        self.create.assert_not_called()

    def assert_manual_refusal_preserves_checkpoint(self, expected_path):
        before = dict(self.pending)
        with self.assertRaises(TranscendSysError):
            self.reconcile()
        self.assertEqual(os.readlink(self.legacy_link), expected_path)
        self.assertEqual(self.writes, [])
        self.create.assert_not_called()
        self.assertEqual(self.saved, [])
        self.assertEqual(self.pending, before)

    def test_active_claimant_matching_link_number_preserves_link_and_journal(self):
        self.manual_name()
        (self.root / "md114/md/array_state").write_text("active")
        self.assert_manual_refusal_preserves_checkpoint("/dev/md114")

    def test_foreign_signature_at_matching_holder_preserves_link_and_journal(self):
        self.manual_name()
        self.uuids[self.paths["d0"]] = "foreign"
        self.assert_manual_refusal_preserves_checkpoint("/dev/md114")

    def test_conflicting_reservations_leave_original_link_and_journal(self):
        self.manual_name()
        (self.root / "md222").mkdir()
        self.map_file.write_text("md114 1.2 parked /dev/md/trtest_z3\nmd222 1.2 foreign /dev/md/trtest_z3\n")
        self.assert_manual_refusal_preserves_checkpoint("/dev/md114")

    def test_unrelated_active_link_is_not_the_retired_claim(self):
        self.manual_name("/dev/md222")
        self.map_file.write_text("md222 1.2 foreign /dev/md/trtest_z3\n")
        self.uuids["/dev/md222"] = "foreign"
        self.assert_manual_refusal_preserves_checkpoint("/dev/md222")
