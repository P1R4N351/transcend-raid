"""Unit tests for displaced rebuild alias recovery, reprotect placeholder filtering, and retired guards."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_assemble as assemble
import transcend_remove_resume as removal
import transcend_remove as md_remove
import transcend_ops as ops
import transcend_rebuild_alias as rebuild_alias
import transcend_reclaim as reclaim
import transcend_retired as retired
import transcend_sys as tsys
from test_btrfs_missing_devices import mounted_kernel
from test_reclaim_registered_recovery import RegisteredRecoveryTests
MIB = 1024 * 1024
from transcend_sys import TranscendSysError


class RebuildAliasTests(TestCase):
    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.tmp = Path(self.mocks.enter_context(TemporaryDirectory()))
        self.parts = [self.tmp / "loop3p5", self.tmp / "loop4p5", self.tmp / "loop1p5"]
        for part in self.parts:
            part.touch()
        self.md_path = "/dev/md/trtest_z4"
        self.rec = {"zone_idx": 4, "part_num": 5, "md_uuid": "old-uu",
                    "parts": {"d1": "g-d1", "d3": "g-d3", "d4": "g-d4"},
                    "evacuated": {"fsid": "11111111-1111-1111-1111-111111111111", "devid": 9, "recovery_uuid": "new-uu"}}
        self.state = {
            "pool": "trtest", "mountpoint": "/mnt/trtest", "btrfs_uuid": "11111111-1111-1111-1111-111111111111",
            "zones": [{"zone_idx": 4, "md_path": self.md_path, "raid_level": "raid1", "raid_devices": 2,
                       "members": [{"drive_id": "d3", "part_num": 5, "part_path": str(self.parts[0])},
                                   {"drive_id": "d4", "part_num": 5, "part_path": str(self.parts[1])}]}],
            "drives": [{"drive_id": "d1", "partitions": [{"part_num": 5, "part_path": str(self.parts[2]),
                                                          "zone_idx": None, "reclaim_failed": True,
                                                          "quarantine_cleanup": self.rec}]}],
        }
        self.zone = self.state["zones"][0]
        self.configure_kernel_fixture()

    def configure_kernel_fixture(self):
        self.labels = {}
        self.ids = {}
        for number, did in enumerate(("d3", "d4", "d1")):
            path = str(self.parts[number])
            self.labels[f"trtest_{did}_p5"] = path
            self.ids[path] = "g-" + did
        self.active_paths = {str(p) for p in self.parts[:2]}
        self.md_state = {"present": True, "degraded": 0, "sync_action": "idle", "level": "raid1", "raid_disks": 2}
        self.device = "/dev/md122"
        self.filesystem = {"TYPE": "btrfs", "LABEL": "trtest", "UUID": self.state["btrfs_uuid"]}
        self.md_uuids = {path: "new-uu" for path in self.active_paths | {self.device}}
        self.holders = {path: {"md122"} for path in self.active_paths}
        self.holders[str(self.parts[2])] = {"md126"}
        self.mocks.enter_context(patch.object(rebuild_alias.quarantine, "_holders", side_effect=lambda p: self.holders.get(p, set())))
        self.mocks.enter_context(patch.object(removal, "partlabel_path", side_effect=self.labels.get))
        self.mocks.enter_context(patch.object(removal, "run_cmd", side_effect=self.read_partuuid))
        self.mocks.enter_context(patch.object(assemble, "run_cmd", side_effect=self.md_export))
        self.mocks.enter_context(patch.object(rebuild_alias.quarantine, "MD_SYSFS", self.tmp))
        for position, part in enumerate(self.parts[:2]):
            slot = self.tmp / "md122" / "md" / ("dev-" + part.name)
            slot.mkdir(parents=True)
            (slot / "slot").write_text(str(position))
            (slot / "state").write_text("in_sync")
        self.mocks.enter_context(patch.object(rebuild_alias, "read_md_state", return_value=self.md_state))
        self.read_roster = retired._mounted_members
        self.roster = self.mocks.enter_context(patch.object(retired, "_mounted_members", return_value={9: (self.device, "new-uu")}))
        self.release_orphan = retired._release_orphan
        self.release = self.mocks.enter_context(patch.object(retired, "_release_orphan", return_value=True))
        self.probes = self.mocks.enter_context(patch.object(rebuild_alias, "run_cmd", return_value=Mock(
            returncode=0, stdout="fsid 11111111-1111-1111-1111-111111111111\ndev_item.devid 9\n")))

    def read_partuuid(self, args, **_kwargs):
        self.assertEqual(args[:-1], ["lsblk", "--nodeps", "--raw", "--noheadings", "--output", "PARTUUID"])
        return Mock(returncode=0, stdout=self.ids[args[-1]])

    def md_export(self, args, **_kwargs):
        if args[0] == "blkid":
            self.assertEqual(args, ["blkid", "-p", "-o", "export", self.device])
            return Mock(returncode=0, stdout="\n".join(f"{key}={value}" for key, value in self.filesystem.items()))
        self.assertIn(args[1], ("--examine", "--detail"))
        return Mock(returncode=0, stdout=f"MD_NAME=host:trtest_z4\nMD_UUID={self.md_uuids[args[-1]]}\n")

    def active(self, device, *, strict):
        self.assertTrue(strict)
        self.assertEqual(device, self.device)
        return self.active_paths

    def locate(self):
        return rebuild_alias.locate(self.state, self.zone, self.active)

    def replace_both(self):
        for i, did in enumerate(("d6", "d7")):
            self.zone["members"][i]["drive_id"] = did
            path = str(self.parts[i])
            self.ids[path] = "g-" + did
            self.labels[f"trtest_{did}_p5"] = path
            self.state["drives"].append({"drive_id": did, "partitions": [
                {"part_num": 5, "part_path": path, "zone_idx": 4}]})

    def prepare_signed_retired_part(self):
        self.replace_both()
        del self.rec["evacuated"]
        self.excluded = str(self.parts[2])
        self.signatures = {self.excluded: ['linux_raid_member']}
        self.excluded_uuid = "old-uu"
        self.mocks.enter_context(patch.object(removal, "run_cmd", side_effect=self.disk_probe))
        self.mocks.enter_context(patch.object(md_remove, "run_cmd", side_effect=self.retired_md_export))

    def disk_probe(self, args, **kwargs):
        if args[0] != "wipefs":
            return self.read_partuuid(args, **kwargs)
        self.assertEqual(args, ["wipefs", "--no-act", "--json", "--output", "TYPE", self.excluded])
        signatures = [{"type": t} for t in self.signatures[args[-1]]]
        return Mock(returncode=0, stdout=json.dumps({"signatures": signatures}))

    def retired_md_export(self, args, **_kwargs):
        self.assertEqual(args, ["mdadm", "--examine", "--export", self.excluded])
        return Mock(returncode=0, stdout=f"MD_UUID={self.excluded_uuid}\n")

    def test_both_replacements_without_evacuation_use_signed_retired_component(self):
        self.prepare_signed_retired_part()
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_legacy_proof_requires_original_excluded_partuuid_md_uuid_and_fsid(self):
        self.prepare_signed_retired_part()
        for where, change in ((self.ids, {self.excluded: "other-guid"}),
                              (self.labels, {"trtest_d1_p5": str(self.parts[0])}),
                              (self.signatures, {self.excluded: []}),
                              (self.signatures, {self.excluded: ["btrfs"]}),
                              (self.filesystem, {"LABEL": "wrong"})):
            with self.subTest(change=change), patch.dict(where, change), self.assertRaises(TranscendSysError):
                self.attempt_binding()
        self.excluded_uuid = "foreign-md-uuid"
        with self.assertRaises(TranscendSysError):
            self.attempt_binding()
        self.release.assert_not_called()

    def test_legacy_proof_reverified_after_mount(self):
        self.prepare_signed_retired_part()
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.excluded_uuid = "changed"
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def test_consistency_maintenance_can_bind_only_with_synced_enrolled_slots(self):
        flags = self.tmp / "md122/md/dev-loop4p5/state"
        for action in ("check", "repair", "resync"):
            with self.subTest(action=action):
                self.md_state["sync_action"] = action
                flags.write_text("in_sync")
                self.assertEqual(self.attempt_binding(), [])
                flags.write_text("spare")
                with self.assertRaises(TranscendSysError):
                    self.locate()
        self.md_state["sync_action"] = "reshape"
        flags.write_text("in_sync")
        with self.assertRaises(TranscendSysError):
            self.locate()

    def test_assigned_recovering_slot_can_bind_against_synced_survivor(self):
        self.md_state.update(sync_action="recover", degraded=1)
        (self.tmp / "md122/md/dev-loop4p5/state").write_text("spare")
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_foreign_unslotted_blocked_and_unreadable_recovery_members_refuse(self):
        self.md_state.update(sync_action="recover", degraded=1)
        live = self.tmp / "md122/md/dev-loop3p5"
        target = self.tmp / "md122/md/dev-loop4p5"
        for slot, flags in (("none", "spare"), ("0", "spare"), ("2", "spare"), ("1", "faulty,spare"),
                            ("1", "blocked,spare"), ("1", "replacement,spare"), ("1", "in_sync"), ("1", "unknown")):
            (target / "slot").write_text(slot)
            (target / "state").write_text(flags)
            with self.subTest(slot=slot, flags=flags), self.assertRaises(TranscendSysError):
                self.attempt_binding()
        (target / "slot").write_text("1")
        (target / "state").write_text("spare")
        for degraded in (0, 2):
            with self.subTest(degraded=degraded), patch.dict(self.md_state, {"degraded": degraded}), self.assertRaises(TranscendSysError):
                self.attempt_binding()
        (live / "state").write_text("spare")
        self.md_state["degraded"] = 2
        with self.assertRaises(TranscendSysError):
            self.attempt_binding()
        self.release.assert_not_called()

    def test_rebuilding_parity_arrays_require_enough_readable_members(self):
        paths = set()
        for slot in range(5):
            path = "/dev/loop" + str(20 + slot) + "p5"
            paths.add(path)
            member = self.tmp / "md122/md" / ("dev-" + Path(path).name)
            member.mkdir()
            (member / "slot").write_text(str(slot))
        for level, minimum in (("raid5", 4), ("raid6", 3)):
            for readable in (minimum, minimum - 1):
                for index, path in enumerate(sorted(paths)):
                    flags = self.tmp / "md122/md" / ("dev-" + Path(path).name) / "state"
                    flags.write_text("in_sync" if index < readable else "spare")
                live = {"level": level, "degraded": 5 - readable}
                with self.subTest(level=level, readable=readable):
                    if readable == minimum:
                        rebuild_alias._verify_recovery_slots(self.device, paths, 5, live)
                    else:
                        with self.assertRaises(TranscendSysError):
                            rebuild_alias._verify_recovery_slots(self.device, paths, 5, live)

    def unregister_owner(self):
        self.registered.remove((9, self.device))
        self.kernel.set_roster(self.state["btrfs_uuid"], self.registered)
        info = self.tmp / self.state["btrfs_uuid"] / "devinfo/9"
        (info / "missing").unlink()
        info.rmdir()
        self.probes.side_effect = self.blank_owner_probe

    def blank_owner_probe(self, args, **_kwargs):
        if args[0] == "blkid":
            return Mock(returncode=2, stdout="", stderr="")
        return self.probes.return_value

    def test_evacuated_source_binds_after_mount_and_never_enters_btrfs_scan(self):
        self.owner_fixture()
        self.unregister_owner()
        for phase in ("clear", "evacuate"):
            with self.subTest(phase=phase):
                self.owner["phase"] = phase
                binding = self.locate()
                self.assertIsNotNone(binding)
                self.assertFalse(binding[3])
                self.assertEqual(self.attempt_binding(), [])

    def test_unregistered_original_requires_idle_holder_and_exclusive_md_uuid(self):
        self.owner_fixture()
        self.unregister_owner()
        self.owner["phase"] = "clear"
        with patch.dict(self.holders, {self.device: {"dm-1"}}):
            self.assertTrue(self.attempt_binding())
        with patch.dict(self.md_uuids, {"/dev/md120": "new-uu"}):
            self.assertTrue(self.attempt_binding())
        self.registered[:] = [(7, "/dev/md121"), (8, "/dev/md120")]
        self.assertTrue(self.attempt_binding())
        self.release.assert_not_called()

    def rebuilt_owner(self):
        self.owner_fixture()
        self.zone.update(raid_level="raid5", raid_devices=3, span_bytes=128 * MIB)
        self.zone["members"].append({"drive_id": "d5", "part_num": 5, "part_path": str(self.tmp / "d5-detached")})
        self.owner.update(phase="add", drive_id="d5")
        self.owner["parts"]["d5"] = "g-d5"
        self.md_uuids.update(dict.fromkeys(self.md_uuids, "planned-uu"))

    def test_precreated_rebuild_partitions_stay_out_of_btrfs_scans(self):
        self.rebuilt_owner()
        self.owner["phase"] = "rebuild"
        self.unregister_owner()
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.assertFalse(binding[3])
        self.assertEqual(self.attempt_binding(), [])
        self.probes.side_effect = None
        self.assertFalse(self.locate()[3])

    def parked_precreate_fixture(self):
        self.rebuilt_owner()
        self.owner["phase"] = "rebuild"
        self.unregister_owner()
        for sibling in self.state["zones"][1:]:
            sibling["members"] = []
        self.target = removal.rebuilt_zone(self.state, self.zone, self.owner["drive_id"])
        vacant = self.zone["members"][-1]
        Path(vacant["part_path"]).touch()
        self.ids[vacant["part_path"]] = "g-d5"
        self.labels["trtest_d5_p5"] = vacant["part_path"]
        self.parked = True
        self.canonical_holder = "/dev/md126"
        self.name_has_link = True
        self.keep_map_after_stop = False
        self.md_map = self.tmp / "mdadm-map"
        self.mocks.enter_context(patch.object(rebuild_alias, "MDADM_MAP", self.md_map, create=True))
        self.disk = self.tmp / "md126"
        (self.disk / "slaves").mkdir(parents=True)
        (self.disk / "slaves" / self.parts[2].name).touch()
        (self.disk / "md").mkdir()
        (self.disk / "md/array_state").write_text("inactive")
        self.mocks.enter_context(patch.object(retired, "MD_SYSFS", self.tmp))
        self.release.side_effect = self.release_orphan
        self.md_uuids[str(self.parts[2])] = self.rec["md_uuid"]
        for member in self.zone["members"]:
            self.holders[member["part_path"]] = set()
        self.signatures_before_create = {m["part_path"]: None for m in self.zone["members"]}
        self.signatures_before_create[str(self.parts[2])] = self.rec["md_uuid"]
        self.mocks.enter_context(patch.object(removal, "_member_md", side_effect=self.signatures_before_create.get))
        self.mocks.enter_context(patch.object(removal, "read_md_state", return_value={"present": False}))
        self.stop_parked = self.mocks.enter_context(patch.object(retired, "run_cmd", side_effect=self.stop_before_create))
        self.create = self.mocks.enter_context(patch.object(removal, "create_md_zone", side_effect=self.create_after_stop))
        self.probes.side_effect = lambda *args, **kwargs: Mock(returncode=0, stdout="", stderr="")
        self.mock_parked_alias_paths()

    def mock_parked_alias_paths(self):
        realpath = rebuild_alias.os.path.realpath
        path_exists = rebuild_alias.os.path.lexists
        exists = rebuild_alias.os.path.exists
        self.mocks.enter_context(patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: (
            self.canonical_holder if p == self.md_path and self.parked and self.name_has_link else realpath(p))))
        self.mocks.enter_context(patch.object(rebuild_alias.os.path, "lexists", side_effect=lambda p: (
            (self.parked and self.name_has_link) if p == self.md_path else path_exists(p))))
        self.mocks.enter_context(patch.object(rebuild_alias.os.path, "exists", side_effect=lambda p: (
            (self.parked and self.name_has_link) if p == self.md_path else exists(p))))

    def stop_before_create(self, args, **_kwargs):
        self.assertEqual(args, ["mdadm", "--stop", "/dev/md126"])
        self.parked = False
        if not self.keep_map_after_stop:
            self.md_map.unlink(missing_ok=True)
        self.holders[str(self.parts[2])].clear()
        return Mock(returncode=0)

    def create_after_stop(self, path, level, paths, **kwargs):
        if self.parked:
            raise TranscendSysError("simulated kernel refuses occupied array name")
        self.assertEqual((path, level), (self.md_path, "raid1"))
        self.assertEqual(set(paths), {str(p) for p in self.parts[:2]})
        self.assertTrue(kwargs["members_cleared"])
        self.assertEqual(kwargs["md_uuid"], self.owner["new_uuid"])
        raise StopIteration("replacement would now be created")

    def rebuild_parked_owner(self):
        removal._rebuild(self.state, self.zone, self.target, self.owner, self.active, Mock())

    def test_map_only_reservation_releases_the_matching_retired_array(self):
        self.parked_precreate_fixture()
        self.name_has_link = False
        self.md_map.write_text(f"md126 1.2 old-uu {self.md_path}\n")
        with self.assertRaisesRegex(StopIteration, "replacement would now be created"):
            self.rebuild_parked_owner()
        self.stop_parked.assert_called_once()
        self.create.assert_called_once()

    def test_mdadm_map_uuid_matches_examine_uuid_in_either_word_byte_order(self):
        component = "809a7815:7222432f:be0ab639:a2c29e37"
        mapped = "15789a80:2f432272:39b60abe:379ec2a2"
        self.assertTrue(rebuild_alias._map_matches_component(mapped, component))
        self.assertTrue(rebuild_alias._map_matches_component(component, component))
        self.assertFalse(rebuild_alias._map_matches_component(mapped[:-1] + "3", component))
        self.assertFalse(rebuild_alias._map_matches_component("0" * 35, component))

    def test_foreign_ambiguous_or_conflicting_map_reservations_refuse_stop(self):
        self.parked_precreate_fixture()
        (self.tmp / "md140").mkdir()
        records = (f"md140 1.2 old-uu {self.md_path}\n",
                   f"md126 1.2 stranger {self.md_path}\n",
                   f"md126 1.2 old-uu {self.md_path}\nmd126 1.2 old-uu {self.md_path}\n",
                   f"md126 old-uu {self.md_path}\n")
        for content in records:
            self.md_map.write_text(content)
            with self.subTest(content=content), self.assertRaises(TranscendSysError):
                self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_retired_holder_cannot_change_number_inside_final_stop_check(self):
        self.parked_precreate_fixture()
        part = dict(self.state["drives"][0]["partitions"][0], drive_id="d1")
        self.assertFalse(self.release_orphan(self.state, part, self.rec, set(), expected_device="/dev/md140"))
        self.stop_parked.assert_not_called()

    def test_replacement_cannot_claim_a_name_still_reserved_after_udev_settles(self):
        self.parked_precreate_fixture()
        self.md_map.write_text(f"md126 1.2 old-uu {self.md_path}\n")
        self.keep_map_after_stop = True
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_called_once()
        self.create.assert_not_called()

    def test_rebuild_releases_only_the_proven_retired_name_before_create(self):
        self.parked_precreate_fixture()
        with self.assertRaisesRegex(StopIteration, "replacement would now be created"):
            self.rebuild_parked_owner()
        self.stop_parked.assert_called_once()
        self.create.assert_called_once()
        self.assertEqual(self.owner["phase"], "rebuild")
        self.assertIn("quarantine_cleanup", self.state["drives"][0]["partitions"][0])

    def test_parked_holder_must_be_the_one_claiming_the_rebuild_name(self):
        self.parked_precreate_fixture()
        self.canonical_holder = "/dev/md140"
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_parked_rebuild_never_releases_when_original_or_new_uuid_is_registered(self):
        self.parked_precreate_fixture()
        for uuid in (self.owner["uuid"], self.owner["new_uuid"], self.rec["md_uuid"]):
            with self.subTest(uuid=uuid), patch.dict(self.md_uuids, {"/dev/md120": uuid}), self.assertRaises(TranscendSysError):
                self.rebuild_parked_owner()
            self.stop_parked.assert_not_called()
            self.create.assert_not_called()

    def test_rebuild_rechecks_cleared_partitions_after_releasing_retired_holder(self):
        self.parked_precreate_fixture()

        def stop_then_attach(args, **kwargs):
            result = self.stop_before_create(args, **kwargs)
            self.signatures_before_create[str(self.parts[1])] = "arrived-after-stop"
            return result

        self.stop_parked.side_effect = stop_then_attach
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_called_once()
        self.create.assert_not_called()
        self.assertEqual(self.owner["phase"], "rebuild")

    def test_rebuild_rechecks_membership_after_releasing_retired_holder(self):
        self.parked_precreate_fixture()

        def stop_then_register(args, **kwargs):
            result = self.stop_before_create(args, **kwargs)
            self.registered.append((9, self.md_path))
            return result

        self.stop_parked.side_effect = stop_then_register
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_called_once()
        self.create.assert_not_called()

    def test_rebuild_refuses_reservation_change_between_proof_and_stop(self):
        self.parked_precreate_fixture()
        self.name_has_link = False
        initial = f"md126 1.2 old-uu {self.md_path}\n"
        moved = f"md140 1.2 old-uu {self.md_path}\n"
        reservation = Mock()
        reservation.read_text.side_effect = (initial, moved)
        with patch.object(rebuild_alias, "MDADM_MAP", reservation), self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_unreadable_reservation_prevents_create_with_a_command_error(self):
        self.parked_precreate_fixture()
        reservation = Mock()
        reservation.read_text.side_effect = OSError("map unavailable")
        with patch.object(rebuild_alias, "MDADM_MAP", reservation), self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_rebuild_refuses_duplicate_claimants_for_same_name(self):
        self.parked_precreate_fixture()
        parts = self.state["drives"][0]["partitions"]
        parts.append(dict(parts[0]))
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_rebuild_never_releases_occupied_foreign_or_unproven_name(self):
        self.parked_precreate_fixture()
        retired_path = str(self.parts[2])
        for source, change in ((self.ids, {retired_path: "foreign-guid"}),
                               (self.signatures_before_create, {retired_path: "foreign-md"}),
                               (self.signatures_before_create, {str(self.parts[0]): "foreign-md"}),
                               (self.holders, {"/dev/md126": {"dm-2"}}),
                               (self.holders, {retired_path: {"md126", "md140"}}),
                               (self.owner, {"fsid": "foreign"}), (self.owner, {"remaining": {"1": 8, "2": 7}})):
            with self.subTest(change=change), patch.dict(source, change), self.assertRaises(TranscendSysError):
                self.rebuild_parked_owner()
        (self.disk / "md/array_state").write_text("active")
        with self.assertRaises(TranscendSysError):
            self.rebuild_parked_owner()
        self.stop_parked.assert_not_called()
        self.create.assert_not_called()

    def test_saved_add_uses_planned_member_set_and_md_uuid(self):
        self.rebuilt_owner()
        binding = self.locate()
        self.assertEqual(binding[:2], (self.device, "planned-uu"))
        self.assertTrue(binding[3])
        self.assertEqual(self.attempt_binding(), [])

    def test_registered_fallback_recovery_uses_matching_outer_and_inner_receipts(self):
        self.rebuilt_owner()
        self.owner.pop("drive_id")
        self.owner.pop("new_uuid")
        self.owner.update(phase="evacuate", recovery_uuid="planned-uu", recovery_member_ids=["d3", "d4"])
        del self.state["pending_remove"]
        self.state["pending_reclaim"] = {"drive_id": "d5", "zone_idx": 4, "devid": 9, "md_uuid": "new-uu",
                                         "parts": dict(self.owner["parts"]), "fallback": self.owner}
        self.assertEqual(self.attempt_binding(), [])
        self.release.reset_mock()
        for changes in ({"md_uuid": "stranger"}, {"parts": {"d5": "g-d5"}}, {"drive_id": "stranger"}):
            with self.subTest(changes=changes), patch.dict(self.state["pending_reclaim"], changes):
                self.assertIsNone(self.attempt_binding())
        self.release.assert_not_called()

    def test_cmd_assemble_scans_only_the_remaining_registered_devices(self):
        self.owner_fixture()
        self.unregister_owner()
        self.owner["phase"] = "clear"
        with ExitStack() as mocks:
            for method in ("pool_lock", "run_cmd", "refresh_device_paths", "save_state"):
                mocks.enter_context(patch.object(ops, method))
            mocks.enter_context(patch.object(ops, "load_state", return_value=self.state))
            mocks.enter_context(patch.object(ops, "_resolve_zone_parts", return_value=[]))
            mocks.enter_context(patch.object(ops, "_active_md_members", side_effect=self.active))
            mocks.enter_context(patch.object(ops, "assemble_owned_zone", side_effect=lambda pool, zone, *args, **_: zone["md_path"]))
            mount = mocks.enter_context(patch.object(ops, "_scan_and_mount_pool", return_value=self.state["btrfs_uuid"]))
            mocks.enter_context(patch.object(ops, "cmd_status", return_value={"mounted": True}))
            mocks.enter_context(patch.object(rebuild_alias.os, "makedirs"))
            link = mocks.enter_context(patch.object(rebuild_alias.os, "symlink"))
            mocks.enter_context(patch.object(rebuild_alias.os.path, "lexists", return_value=False))
            mocks.enter_context(patch.object(rebuild_alias.os.path, "realpath",
                                side_effect=lambda p: self.device if p == self.md_path and link.called else p))
            mocks.enter_context(patch.object(reclaim, "replay_quarantine"))
            status = ops.cmd_assemble(pool="trtest", mountpoint="/mnt/trtest", state_dir=str(self.tmp), loop_only=False)
        self.assertEqual(status, {"mounted": True})
        self.assertEqual(mount.call_args.args[2], ["/dev/md120", "/dev/md121"])
        link.assert_called_once_with(self.device, self.md_path)

    def test_foreign_filesystem_and_changed_mount_refuse_parked_owner(self):
        self.owner_fixture()
        self.unregister_owner()
        self.owner["phase"] = "clear"
        self.probes.side_effect = None
        with patch.dict(self.filesystem, {"UUID": "22222222-2222-2222-2222-222222222222"}), self.assertRaises(TranscendSysError):
            self.attempt_binding()
        self.probes.side_effect = self.blank_owner_probe
        binding = self.locate()
        self.assertFalse(binding[3])
        self.owner["phase"] = "evacuate"
        self.probes.side_effect = None
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def owner_fixture(self):
        self.state["redundancy"] = "sdr"
        for idx, path in ((1, "/dev/md120"), (2, "/dev/md121")):
            self.state["zones"].append({"zone_idx": idx, "md_path": path})
        self.owner = {"zone_idx": 4, "drive_id": "d3", "phase": "evacuate", "uuid": "new-uu",
                      "new_uuid": "planned-uu", "fsid": self.state["btrfs_uuid"],
                      "parts": {"d3": "g-d3", "d4": "g-d4"}, "remaining": {"1": 7, "2": 8}}
        self.state["pending_remove"] = self.owner
        self.registered = [(7, "/dev/md120"), (8, "/dev/md121"), (9, self.device)]
        self.kernel = mounted_kernel(self, self.state["btrfs_uuid"], self.registered)
        info = self.tmp / self.state["btrfs_uuid"] / "devinfo"
        for devid, _ in self.registered:
            entry = info / str(devid)
            entry.mkdir(parents=True)
            (entry / "missing").write_text("0")
        self.roster.side_effect = self.read_roster
        self.mocks.enter_context(patch.object(tsys, "BTRFS_SYSFS", self.tmp))
        self.mocks.enter_context(patch.object(removal, "_mounted_fsid", return_value=self.state["btrfs_uuid"]))
        self.mocks.enter_context(patch.object(removal, "_verify_recovery_fs_idle"))
        self.mocks.enter_context(patch.object(removal, "btrfs_device_list", side_effect=lambda *a, **k: self.registered))
        self.mocks.enter_context(patch.object(removal, "array_uuid", side_effect=lambda probe, p: self.md_uuids.get(p, "uuid-" + p)))

    def attempt_binding(self):
        binding = self.locate()
        if not binding:
            return None
        with patch.object(rebuild_alias.os, "makedirs"), patch.object(rebuild_alias.os, "symlink") as link, \
             patch.object(rebuild_alias.os.path, "lexists", return_value=False), \
             patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: self.device if p == self.md_path and link.called else p):
            warnings = rebuild_alias.restore(self.state, {4: binding}, self.active)
            if not warnings:
                link.assert_called_once_with(self.device, self.md_path)
            else:
                link.assert_not_called()
            return warnings

    def test_removal_source_displaced_before_evacuation_restores_and_keeps_checkpoint(self):
        self.owner_fixture()
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()
        self.assertEqual(self.release.call_args.args[-1], {path for _, path in self.registered})
        self.assertEqual(self.state["pending_remove"]["phase"], "evacuate")

    def test_owner_journal_refuses_foreign_source_and_changed_component_identity(self):
        self.owner_fixture()
        for updates in ({"uuid": "planned-uu"}, {"drive_id": "d9"}, {"parts": {"d3": "g-d3"}},
                        {"parts": {"d3": "g-d3", "d4": "g-d3"}}, {"parts": {"d3": "g-d3", "d4": "foreign"}},
                        {"parts": {"d3": "g-d3", "d4": "g-d4", "d9": "g-d9"}}):
            with self.subTest(updates=updates), patch.dict(self.owner, updates):
                try:
                    result = self.attempt_binding()
                except TranscendSysError:
                    continue
                self.assertIsNone(result)
        self.release.assert_not_called()

    def test_unresolved_rebuild_and_incomplete_owner_journals_defer(self):
        self.owner_fixture()
        for updates in ({"phase": "rebuild"}, {"phase": "add"}, {"phase": None}, {"fsid": "foreign"},
                        {"remaining": {"1": 7}}, {"remaining": {"1": 7, "2": 8, "4": 9}},
                        {"recovery_uuid": "partial-uu"}, {"recovery_member_ids": ["d4"]}):
            with self.subTest(updates=updates), patch.dict(self.owner, updates):
                self.assertIsNone(self.attempt_binding())
        with patch.dict(self.state, {"pending_reclaim": {"zone_idx": 1}}):
            self.assertIsNone(self.attempt_binding())
        self.release.assert_not_called()

    def test_owner_must_match_every_registered_sibling_and_its_own_devid(self):
        self.owner_fixture()
        expected = self.registered.copy()
        for rows in ([(8, "/dev/md120"), (7, "/dev/md121"), expected[2]],
                     [expected[0], (8, "/dev/md144"), expected[2]], expected[:-1], expected[1:],
                     expected + [(10, "/dev/md143")], expected[:2] + [(11, self.device)]):
            self.registered[:] = rows
            self.kernel.set_roster(self.state["btrfs_uuid"], rows)
            with self.subTest(rows=rows):
                if rows[0] == (8, "/dev/md120"):
                    self.assertIsNotNone(self.read_roster(self.state, {4: self.device}))
                self.assertTrue(self.attempt_binding())
        self.release.assert_not_called()

    def test_owner_receipt_is_rechecked_if_it_changes_after_locate(self):
        self.owner_fixture()
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.owner["parts"]["d4"] = "changed-while-mounting"
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def test_cleanup_receipt_requires_distinct_guids_and_identifiable_excluded_part(self):
        for recorded in ("g-d3", ""):
            with self.subTest(guid=recorded), patch.dict(self.rec["parts"], {"d1": recorded}):
                with self.assertRaisesRegex(TranscendSysError, "ambiguous retired partition identities"):
                    self.locate()

    def kick_enrolled_slice(self, index):
        path = str(self.parts[index])
        self.holders[path] = set()
        self.active_paths.remove(path)
        self.md_state["degraded"] = 1
        sysfs = self.tmp / "md122"
        dev = sysfs / "md" / ("dev-" + self.parts[index].name)
        self.assertTrue(dev.is_dir())
        dev.rename(sysfs / "kicked-member")
        slaves = sysfs / "slaves"
        slaves.mkdir()
        (slaves / self.parts[1 - index].name).touch()
        return path

    def simulate_blank_partition(self, index):
        self.blank_path = str(self.parts[index])
        self.wipe_answer = '{"signatures":[]}'
        self.probes.side_effect = self.partition_probe
        self.mocks.enter_context(patch.object(assemble, "run_cmd", side_effect=self.blank_md_export))

    def blank_md_export(self, args, **kwargs):
        if args[:2] == ["mdadm", "--examine"] and args[-1] == self.blank_path:
            return Mock(returncode=1, stdout="", stderr="No md superblock detected")
        return self.md_export(args, **kwargs)

    def partition_probe(self, args, **_kwargs):
        if args[0] != "wipefs":
            return self.probes.return_value
        self.assertEqual(args, ["wipefs", "--no-act", "--json", "--output", "TYPE", self.blank_path])
        if isinstance(self.wipe_answer, Exception):
            raise self.wipe_answer
        return Mock(returncode=0, stdout=self.wipe_answer, stderr="")

    def test_kicked_blank_partition_with_verified_gpt_identity_preserves_pool(self):
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_kicked_blank_requires_its_enrolled_guid_and_label(self):
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        for source, change in ((self.ids, {self.blank_path: "foreign-guid"}), (self.labels, {"trtest_d4_p5": str(self.parts[0])})):
            with self.subTest(change=change), patch.dict(source, change):
                self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_blank_uncorrelated_replacement_requires_its_own_historical_guid(self):
        self.replace_both()
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_matching_owner_checkpoint_can_identify_a_replacement_blank_slice(self):
        self.replace_both()
        self.owner_fixture()
        self.owner.update(drive_id="d6", parts={"d6": "g-d6", "d7": "g-d7"})
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_foreign_md_uuid_cannot_be_overruled_by_a_blank_secondary_probe(self):
        path = self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        self.md_uuids[path] = "foreign-uuid"
        with patch.object(assemble, "run_cmd", side_effect=self.md_export):
            self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_kicked_partition_rejects_foreign_ambiguous_or_failed_signature_probe(self):
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        for reported in ('{"signatures":[{"type":"btrfs"}]}', '{"signatures":[{"type":"linux_raid_member"}]}',
                         '{"signatures":null}', '{"signatures":{}}', '{"signatures":""}', '{}', 'unauditable',
                         OSError("short read"), TranscendSysError("wipefs failed")):
            with self.subTest(reported=reported):
                self.wipe_answer = reported
                self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_blank_signature_is_forbidden_for_active_or_retained_faulty_part(self):
        self.simulate_blank_partition(1)
        self.assert_kicked_binding_deferred()
        self.retain_faulty_slice(1, "none")
        self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_kicked_blank_partition_still_has_to_be_blank_after_mount(self):
        self.kick_enrolled_slice(1)
        self.simulate_blank_partition(1)
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.wipe_answer = '{"signatures":[{"type":"xfs"}]}'
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def retain_faulty_slice(self, index, number):
        path = self.kick_enrolled_slice(index)
        self.holders[path] = {"md122"}
        sysfs = self.tmp / "md122"
        member = sysfs / "md" / ("dev-" + self.parts[index].name)
        (sysfs / "kicked-member").rename(member)
        (member / "state").write_text("faulty,blocked")
        (member / "slot").write_text(number)
        (sysfs / "slaves" / self.parts[index].name).touch()
        return member

    def test_attached_first_slice_retained_faulty_in_correct_md(self):
        self.retain_faulty_slice(0, "none")
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_attached_second_slice_retained_faulty_in_correct_md(self):
        self.retain_faulty_slice(1, "1")
        self.assertEqual(self.attempt_binding(), [])
        self.release.assert_called_once()

    def test_retained_fault_requires_explicit_unreadable_role_and_unambiguous_slot(self):
        member = self.retain_faulty_slice(0, "-1")
        self.assertIsNotNone(self.locate())
        for flags in ("blocked", "in_sync", "blocked,in_sync", "faulty,in_sync", "spare", "faulty,spare",
                      "faulty,replacement", "write_error", "faulty,unrecognized"):
            (member / "state").write_text(flags)
            with self.subTest(flags=flags):
                self.assert_kicked_binding_deferred()
        (member / "state").write_text("faulty,blocked,write_error")
        for slot in ("1", "2", "-2", "unreadable"):
            (member / "slot").write_text(slot)
            with self.subTest(slot=slot):
                self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_retained_fault_requires_exact_slaves_and_single_correct_holder(self):
        index = 1
        member = self.retain_faulty_slice(index, "none")
        path = str(self.parts[index])
        for holders in ({"md123"}, {"md122", "md123"}, set()):
            with self.subTest(holders=holders), patch.dict(self.holders, {path: holders}):
                self.assert_kicked_binding_deferred()
        root = self.tmp / "md122"
        extra = root / "slaves" / "unexpected"
        extra.touch()
        self.assert_kicked_binding_deferred()
        extra.unlink()
        (root / "slaves" / self.parts[index].name).unlink()
        self.assert_kicked_binding_deferred()
        (root / "slaves" / self.parts[index].name).touch()
        member.rename(root / "removed-slot")
        self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_retained_fault_and_degraded_count_cannot_change_before_name_restore(self):
        member = self.retain_faulty_slice(1, "1")
        binding = self.locate()
        self.assertIsNotNone(binding)
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.md_state["degraded"] = 0
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
            self.md_state["degraded"] = 1
            (member / "state").write_text("in_sync")
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def assert_kicked_slice_recovers(self, index):
        path = self.kick_enrolled_slice(index)
        self.assertTrue(self.parts[index].exists())
        self.assertEqual(self.md_uuids[path], "new-uu")
        self.assertEqual(self.attempt_binding(), [])
        self.assertEqual(self.active_paths, {str(self.parts[1 - index])})
        self.release.assert_called_once()

    def test_first_enrolled_slice_kicked_while_attached(self):
        self.assert_kicked_slice_recovers(0)

    def test_second_enrolled_slice_kicked_while_attached(self):
        self.assert_kicked_slice_recovers(1)

    def assert_kicked_binding_deferred(self):
        try:
            result = self.attempt_binding()
        except (OSError, TranscendSysError):
            return
        if result is not None:
            self.assertTrue(result, "unsafe alias was bound")

    def test_kicked_slice_remains_attributable_to_its_enrolled_array(self):
        path = self.kick_enrolled_slice(1)
        survivor = str(self.parts[0])
        for source, change in ((self.md_uuids, {path: "other-uu"}), (self.ids, {path: "foreign-guid"}),
                               (self.labels, {"trtest_d4_p5": survivor}), (self.holders, {path: {"dm-4"}}),
                               (self.holders, {path: {"md123"}}), (self.holders, {path: {"md122", "md123"}}),
                               (self.holders, {survivor: set()}), (self.md_state, {"degraded": 0})):
            with self.subTest(change=change), patch.dict(source, change):
                self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_kicked_slice_cannot_appear_in_kernel_slaves_or_keep_an_md_slot(self):
        self.kick_enrolled_slice(1)
        sysfs = self.tmp / "md122"
        for entry in (sysfs / "slaves" / self.parts[1].name, sysfs / "slaves/loop88p5", sysfs / "md" / ("dev-" + self.parts[1].name)):
            with self.subTest(entry=entry):
                entry.mkdir()
                self.assert_kicked_binding_deferred()
                entry.rmdir()
        (sysfs / "slaves" / self.parts[0].name).unlink()
        self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_active_survivor_must_be_readable_and_md_roster_exact(self):
        self.kick_enrolled_slice(1)
        survivor = self.tmp / "md122/md" / ("dev-" + self.parts[0].name)
        for attr, value in (("state", "faulty"), ("state", "spare"), ("slot", "none"), ("slot", "2")):
            path = survivor / attr
            original = path.read_text()
            with self.subTest(attr=attr, value=value):
                path.write_text(value)
                self.assert_kicked_binding_deferred()
                path.write_text(original)
        self.active_paths.add(str(self.parts[2]))
        self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_holder_acquired_after_mount_prevents_release_or_alias_write(self):
        path = self.kick_enrolled_slice(1)
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.holders[path] = {"md123"}
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def test_underwidth_parity_array_with_kicked_slice_cannot_bind(self):
        self.kick_enrolled_slice(0)
        for level, width in (("raid5", 3), ("raid6", 4)):
            self.zone.update(raid_level=level, raid_devices=width)
            self.md_state.update(level=level, raid_disks=width, degraded=width - 1)
            missing = [{"drive_id": f"d{i}", "part_num": 5, "part_path": str(self.tmp / f"absent-{i}")}
                       for i in range(6, 6 + width - 2)]
            self.zone["members"][2:] = missing
            with self.subTest(level=level):
                self.assert_kicked_binding_deferred()
        self.release.assert_not_called()

    def test_kicked_slice_identity_is_proven_again_after_mount(self):
        path = self.kick_enrolled_slice(0)
        binding = self.locate()
        self.assertIsNotNone(binding)
        self.md_uuids[path] = "different-uuid"
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def test_unmistakable_retired_array_remains_excluded_when_all_signatures_match(self):
        with patch.dict(self.md_uuids, dict.fromkeys(self.md_uuids, "old-uu")):
            with self.assertRaisesRegex(TranscendSysError, "evacuation receipt"):
                self.locate()
        self.release.assert_not_called()

    def test_legacy_receipt_still_requires_a_saved_filesystem_identity(self):
        del self.rec["evacuated"]
        self.state["btrfs_uuid"] = ""
        with self.assertRaisesRegex(TranscendSysError, "canonical recovered-zone identity"):
            self.locate()

    def test_other_removal_fsid_must_match_even_with_matching_devid(self):
        self.state["pending_remove"] = {"zone_idx": 1, "fsid": "foreign", "remaining": {"4": 9}}
        self.assertIn("journal", " ".join(self.attempt_binding()))
        self.release.assert_not_called()

    def test_roster_io_failure_is_a_deferral_and_preserves_retired_holder(self):
        binding = self.locate()
        for error in (OSError("sysfs gone"), TranscendSysError("unconfirmed fsid")):
            self.roster.side_effect = error
            with self.subTest(reason=str(error)):
                warnings = rebuild_alias.restore(self.state, {4: binding}, self.active)
                self.assertIn(str(error), " ".join(warnings))
        self.release.assert_not_called()

    def test_remainder_relaxation_requires_one_saved_owner(self):
        self.owner_fixture()
        remaining = [(7, "/dev/md120"), (8, "/dev/md121")]
        self.assertTrue(retired._matches_journal_roster(self.state, {}, remaining))
        with patch.dict(self.state, {"pending_reclaim": {"fallback": self.owner}}):
            self.assertFalse(retired._matches_journal_roster(self.state, {}, remaining))
        self.state["zones"] = self.state["zones"][1:]
        self.assertFalse(retired._matches_journal_roster(self.state, {}, remaining))

    def test_both_drives_replaced_still_prove_enrolled_alias(self):
        self.replace_both()
        self.assertEqual(self.locate()[:2], (self.device, "new-uu"))

    def test_both_new_drives_require_distinct_new_guids_and_correct_labels(self):
        self.replace_both()
        path = str(self.parts[0])
        for guid in ("g-d1", "g-d3", "g-d7", "", "ambiguous id"):
            with self.subTest(guid=guid), patch.dict(self.ids, {path: guid}), self.assertRaises(TranscendSysError):
                self.locate()
        with patch.dict(self.labels, {"trtest_d6_p5": str(self.parts[2])}), self.assertRaises(TranscendSysError):
            self.locate()

    def test_other_journal_zone_can_recover_but_owned_zone_uses_journal(self):
        for journal in ("pending_remove", "pending_reclaim"):
            with self.subTest(journal=journal), patch.dict(self.state, {journal: {"zone_idx": 0}}):
                self.assertEqual(self.locate()[:2], (self.device, "new-uu"))
                self.state[journal]["zone_idx"] = 4
                self.assertIsNone(self.locate())

    def test_obsolete_and_foreign_identity_evidence_refuses_displaced_device(self):
        path = str(self.parts[0])
        excluded = self.state["drives"][0]
        for dst, changes in (
                (self.md_uuids, {path: "other-uu"}),
                (excluded, {"drive_id": "d3"}), (self.rec["evacuated"], {"fsid": "foreign-fsid"}),
                (self.ids, {path: "wrong-partuuid"}), (self.zone, {"md_path": "/dev/md/foreign"}),
                (self.md_state, {"present": False}),
                (self.md_state, {"degraded": 1}), (self.md_state, {"sync_action": "recover"}),
                (self.md_state, {"level": "raid0"}), (self.md_state, {"raid_disks": 3})):
            with self.subTest(changes=changes), patch.dict(dst, changes), self.assertRaises(TranscendSysError):
                self.locate()

    def test_displaced_md_must_have_expected_filesystem_before_scan(self):
        for change in ({"TYPE": ""}, {"LABEL": "foreign"}, {"UUID": "22222222-2222-2222-2222-222222222222"}):
            with self.subTest(change=change), patch.dict(self.filesystem, change), self.assertRaises(TranscendSysError):
                self.locate()

    def test_both_slots_and_exact_active_paths_are_required(self):
        slot = self.tmp / "md122/md/dev-loop4p5/slot"
        slot.write_text("0")
        with self.assertRaises(TranscendSysError):
            self.locate()
        slot.write_text("1")
        self.active_paths.add(str(self.parts[2]))
        with self.assertRaises(TranscendSysError):
            self.locate()

    def test_only_one_common_md_holder_and_matching_retirement_yield_candidate(self):
        member = str(self.parts[0])
        with patch.dict(self.holders, {member: set()}), self.assertRaises(TranscendSysError):
            self.locate()
        for holders in ({"md122", "md123"}, {"md124"}):
            with self.subTest(holders=holders), patch.dict(self.holders, {member: holders}):
                self.assertIsNone(self.locate())
        with patch.dict(self.holders, {p: {"dm-4"} for p in self.active_paths}):
            self.assertIsNone(self.locate())
        part = self.state["drives"][0]["partitions"][0]
        for dst, changes in ((part, {"reclaim_failed": False}), (part, {"zone_idx": 3}),
                             (self.rec, {"zone_idx": 3}), (self.rec, {"part_num": 7}),
                             (self.zone["members"][0], {"quarantined_slot": True})):
            with self.subTest(changes=changes), patch.dict(dst, changes):
                self.assertIsNone(self.locate())

    def test_pending_removal_devid_mismatch_defers_before_touching_retired_holder(self):
        self.state["pending_remove"] = {"zone_idx": 0, "remaining": {"4": 41}, "fsid": self.state["btrfs_uuid"]}
        binding = self.locate()
        self.assertIsNotNone(binding)
        with patch.object(rebuild_alias.os, "symlink") as link:
            warnings = rebuild_alias.restore(self.state, {4: binding}, self.active)
        self.assertTrue(warnings)
        link.assert_not_called()
        self.release.assert_not_called()

    def test_changed_uuid_or_incomplete_roster_stands_down_before_release(self):
        binding = self.locate()
        for p in self.md_uuids:
            self.md_uuids[p] = "changed-uu"
        with patch.object(rebuild_alias.os, "symlink") as link:
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
            self.roster.return_value = None
            self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        link.assert_not_called()
        self.release.assert_not_called()

    def test_occupied_canonical_name_retains_owner(self):
        binding = self.locate()
        with patch.object(rebuild_alias.os.path, "lexists", return_value=True), \
             patch.object(rebuild_alias.os, "makedirs"), patch.object(rebuild_alias.os, "symlink") as symlink:
            warnings = rebuild_alias.restore(self.state, {4: binding}, self.active)
        self.assertIn("occupied", " ".join(warnings))
        symlink.assert_not_called()

    def test_assemble_keeps_mount_and_state_when_alias_proof_defers(self):
        self.ids[str(self.parts[0])] = "foreign-partuuid"
        with ExitStack() as mocks:
            for method in ("pool_lock", "run_cmd", "refresh_device_paths", "save_state"):
                mocks.enter_context(patch.object(ops, method))
            mocks.enter_context(patch.object(ops, "load_state", return_value=self.state))
            mocks.enter_context(patch.object(ops, "_resolve_zone_parts", return_value=list(self.active_paths)))
            mocks.enter_context(patch.object(reclaim, "replay_quarantine"))
            base = mocks.enter_context(patch.object(ops, "assemble_owned_zone", return_value="/dev/md121"))
            mount = mocks.enter_context(patch.object(ops, "_scan_and_mount_pool", return_value=self.state["btrfs_uuid"]))
            replay = mocks.enter_context(patch.object(retired, "replay_retired"))
            mocks.enter_context(patch.object(ops, "cmd_status", return_value={"mounted": True}))
            status = ops.cmd_assemble(pool="trtest", mountpoint="/mnt/trtest", state_dir=str(self.tmp), loop_only=False)
            ops.save_state.assert_called_once_with(str(self.tmp), "trtest", self.state)
        self.assertTrue(status["mounted"])
        self.assertIn("zone 4", " ".join(status["alias_warnings"]))
        base.assert_called_once()
        mount.assert_called_once_with("trtest", "/mnt/trtest", ["/dev/md121"], self.state["btrfs_uuid"])
        replay.assert_called_once_with(self.state)
        self.release.assert_not_called()

    def test_locate_and_restore_binds_symlink_and_rejects_devid_mismatch(self):
        zone = self.state["zones"][0]
        active = Mock(return_value={str(self.parts[0]), str(self.parts[1])})
        binding = rebuild_alias.locate(self.state, zone, active)
        self.assertEqual(binding[0], "/dev/md122")
        self.assertEqual(binding[1], "new-uu")
        with patch.object(rebuild_alias.os, "makedirs"), patch.object(rebuild_alias.os, "symlink") as sym, \
             patch.object(rebuild_alias.os.path, "lexists", return_value=False), \
             patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: "/dev/md122" if p == self.md_path and sym.called else p):
            rebuild_alias.restore(self.state, {4: binding}, active)
        sym.assert_called_once_with("/dev/md122", self.md_path)
        self.release.assert_called_once()
        with patch.object(rebuild_alias, "run_cmd", return_value=Mock(returncode=0, stdout="fsid 22222222-2222-2222-2222-222222222222\ndev_item.devid 9\n")):
            self.assertIn("differs", " ".join(rebuild_alias.restore(self.state, {4: binding}, active)))

    def test_displaced_degraded_raid1_uses_only_proven_synchronized_survivor(self):
        absent = self.parts[1]
        absent.unlink()
        self.active_paths.remove(str(absent))
        self.md_state["degraded"] = 1
        self.assertEqual(self.locate()[:2], (self.device, "new-uu"))
        for mismatch in (0, 2):
            with self.subTest(degraded=mismatch), patch.dict(self.md_state, {"degraded": mismatch}), self.assertRaises(TranscendSysError):
                self.locate()
        (self.tmp / "md122/md/dev-loop3p5/state").write_text("faulty")
        with self.assertRaises(TranscendSysError):
            self.locate()
        self.parts[0].unlink()
        self.assertIsNone(self.locate())

    def test_loop_only_and_already_canonical_guards(self):
        with self.assertRaises(TranscendSysError):
            rebuild_alias.locate(self.state, self.zone, self.active, loop_only=True)
        with patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: self.device if p == self.md_path else p):
            self.assertIsNone(self.locate())

    def test_missing_array_uuid_is_rejected_even_if_component_probes_also_fail(self):
        def unavailable_md(args, **kwargs):
            return Mock(returncode=1, stdout="") if args[0] == "mdadm" else self.md_export(args, **kwargs)

        with patch.object(assemble, "run_cmd", side_effect=unavailable_md), self.assertRaisesRegex(TranscendSysError, "missing recovered MD UUID"):
            self.locate()

    def test_post_mount_roster_identity_must_match_kernel_device_and_uuid(self):
        binding = self.locate()
        for path, uuid in ((self.device, "another-uuid"), ("/dev/md123", "new-uu")):
            with self.subTest(path=path, uuid=uuid):
                self.roster.return_value = {9: (path, uuid)}
                self.assertTrue(rebuild_alias.restore(self.state, {4: binding}, self.active))
        self.release.assert_not_called()

    def test_post_mount_recheck_reports_identity_change(self):
        binding = self.locate()
        for path in self.md_uuids:
            self.md_uuids[path] = "changed-uu"
        warnings = rebuild_alias.restore(self.state, {4: binding}, self.active)
        self.assertIn("changed during mount", " ".join(warnings))
        self.release.assert_not_called()

    def test_bind_race_checks_final_name_target(self):
        binding = self.locate()
        with patch.object(rebuild_alias.os.path, "lexists", return_value=False), patch.object(rebuild_alias.os, "makedirs"), \
             patch.object(rebuild_alias.os, "symlink", side_effect=FileExistsError):
            self.assertIn("could not be bound", " ".join(rebuild_alias.restore(self.state, {4: binding}, self.active)))

    def test_stop_md_zone_unlinks_dangling_manual_symlink(self):
        dangling = self.tmp / "trtest_z4"
        dangling.symlink_to("/dev/nonexistent-md122")
        self.assertTrue(dangling.is_symlink())
        with patch.object(tsys, "run_cmd") as rc:
            tsys.stop_md_zone(str(dangling))
        self.assertFalse(dangling.is_symlink())
        rc.assert_called_once()


class ReprotectSlotAndGuardTests(TestCase):
    def test_reprotect_excludes_quarantined_slot_and_wipes_before_btrfs_add(self):
        z = {"zone_idx": 3, "md_path": "/dev/md/trtest_z3", "start_byte": 4 * MIB,
             "span_bytes": 128 * MIB, "raid_level": "raid1", "raid_devices": 2,
             "members": [{"drive_id": "d4", "part_num": 4, "part_path": "/dev/loop4p4"},
                         {"drive_id": "d5", "part_num": 4, "part_path": "/dev/loop5p4"},
                         {"drive_id": "d3", "part_num": 4, "part_path": "/dev/loop3p4#detached-d3", "quarantined_slot": True}]}
        state = {"redundancy": "ddr", "unprotected_tails": [], "drives": [
            {"drive_id": "d4", "partitions": [{"part_num": 4, "zone_idx": 3}]},
            {"drive_id": "d5", "partitions": [{"part_num": 4, "zone_idx": 3}]}]}
        by_id = {d["drive_id"]: d for d in state["drives"]}
        cmds = []
        with patch.object(ops, "btrfs_device_count", return_value=2), patch.object(ops, "evacuate_btrfs_device"), \
             patch.object(ops, "stop_md_zone"), patch.object(ops, "run_cmd", side_effect=lambda a, **k: cmds.append(a) or Mock(returncode=0)), \
             patch.object(ops, "create_md_zone", return_value="/dev/md126") as mk:
            dropped = ops._reprotect_one_zone(z=z, state=state, mountpoint="/mnt/t", surviving_ids={"d4", "d5", "d3"}, drive_by_id=by_id, save=lambda: None)
        self.assertIsNone(dropped)
        mk.assert_not_called()
        self.assertEqual([t["drive_id"] for t in state["unprotected_tails"]], ["d4", "d5"])
        z["members"].append({"drive_id": "d6", "part_num": 4, "part_path": "/dev/loop6p4"})
        cmds.clear()
        with patch.object(ops, "btrfs_device_count", return_value=2), patch.object(ops, "evacuate_btrfs_device"), \
             patch.object(ops, "stop_md_zone"), patch.object(ops, "run_cmd", side_effect=lambda a, **k: cmds.append(a) or Mock(returncode=0)), \
             patch.object(ops, "create_md_zone", return_value="/dev/md126") as mk:
            rebuilt = ops._reprotect_one_zone(z=z, state=state, mountpoint="/mnt/t", surviving_ids={"d4", "d5", "d6", "d3"}, drive_by_id=by_id, save=lambda: None)
        self.assertEqual(len(rebuilt["members"]), 3)
        self.assertLess(cmds.index(["wipefs", "-a", "/dev/md126"]), cmds.index(["btrfs", "device", "add", "-f", "/dev/md126", "/mnt/t"]))

    def test_cmd_assemble_invokes_retired_replay_and_retired_guards(self):
        state = {"pool": "trtest", "mountpoint": "/mnt/t", "btrfs_uuid": "11111111-1111-1111-1111-111111111111", "zones": [], "drives": []}
        with patch.object(ops, "pool_lock"), patch.object(ops, "load_state", return_value=state), \
             patch.object(ops, "run_cmd"), patch.object(ops, "refresh_device_paths"), \
             patch.object(ops, "_scan_and_mount_pool", return_value="11111111-1111-1111-1111-111111111111"), \
             patch.object(ops.rebuild_alias, "restore", return_value=[]) as reb_res, \
             patch.object(ops.retired, "replay_retired") as rep, patch.object(ops, "save_state"), \
             patch.object(ops, "cmd_status", return_value={"state": "PROTECTED"}):
            self.assertEqual(ops.cmd_assemble(pool="trtest", mountpoint="/mnt/t", state_dir="/tmp", loop_only=True)["state"], "PROTECTED")
        reb_res.assert_called_once_with(state, {}, ops._active_md_members)
        rep.assert_called_once_with(state)
        state_open = {"pending_reclaim": {"zone_idx": 1}, "zones": [], "drives": [{"drive_id": "d1", "partitions": [{"part_num": 5, "part_path": "/dev/loop1p5", "quarantine_cleanup": {"zone_idx": 1}}]}]}
        with patch.object(retired, "_mounted_members") as mm:
            retired.replay_retired(state_open)
        mm.assert_not_called()

    def test_release_orphan_requires_empty_holders_after_stop(self):
        with TemporaryDirectory() as tmp:
            md = Path(tmp) / "md127"
            (md / "slaves").mkdir(parents=True)
            (md / "slaves/loop11p5").touch()
            (md / "md").mkdir()
            (md / "md/array_state").write_text("inactive")
            holders = {"/dev/loop11p5": {"md127"}, "/dev/md127": set()}
            with patch.object(retired, "MD_SYSFS", Path(tmp)), patch.object(retired.quarantine, "_holders", side_effect=lambda p: holders[p]), \
                 patch.object(retired.removal, "_member_md", return_value="old"), patch.object(retired.quarantine, "_guid"), \
                 patch.object(retired, "run_cmd", return_value=Mock(returncode=0)):
                ok = retired._release_orphan({}, {"part_path": "/dev/loop11p5"}, {"md_uuid": "old"}, set())
            self.assertFalse(ok)
            holders["/dev/loop11p5"].clear()
            with patch.object(retired, "MD_SYSFS", Path(tmp)), patch.object(retired.quarantine, "_holders", side_effect=lambda p: holders[p]), \
                 patch.object(retired.removal, "_member_md", return_value="old"), patch.object(retired.quarantine, "_guid"), \
                 patch.object(retired, "run_cmd", return_value=Mock(returncode=0)):
                self.assertTrue(retired._release_orphan({}, {"part_path": "/dev/loop11p5"}, {"md_uuid": "old"}, set()))


class FallbackEvacuationProofTest(RegisteredRecoveryTests):
    def test_finish_fallback_commits_evacuated_proof_onto_receipt(self):
        part = self.state["drives"][1]["partitions"][-1]
        part["part_num"] = 2
        part["zone_idx"] = None
        part["reclaim_failed"] = True
        part["quarantine_cleanup"] = {"zone_idx": 1, "part_num": 2, "parts": self.parts, "md_uuid": "original"}
        self.assertFalse(self.finish())
        self.assertEqual(part["quarantine_cleanup"]["evacuated"],
                         {"fsid": "fsid-1", "devid": 12, "recovery_uuid": "rebuilt"})
