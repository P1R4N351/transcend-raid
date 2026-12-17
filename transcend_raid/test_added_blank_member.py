"""Recovery of a blank RAID5 member added after an older retirement receipt."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import test_rebuild_alias_and_reprotect_slot as support
import transcend_assemble as assemble
import transcend_rebuild_alias as alias


class AddedBlankTests(TestCase):
    def setUp(self):
        fx = support.RebuildAliasTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx = fx
        nodes = fx.tmp / "dev"
        nodes.mkdir()
        self.parent = nodes / "loop5"
        self.parent.touch()
        self.blank = self.parent.with_name("loop5p5")
        self.sibling = self.parent.with_name("loop5p1")
        self.add_member()
        self.add_sibling()
        self.install_geometry(self.blank, self.partition)
        self.install_geometry(self.sibling, self.witness_part)
        self.set_probes()

    def add_member(self):
        f = self.fx
        self.blank.touch()
        self.member = {"drive_id": "d5", "part_num": 5, "part_path": str(self.blank)}
        self.partition = dict(self.member, start_byte=128 * support.MIB, span_bytes=64 * support.MIB, zone_idx=4)
        self.drive = {"drive_id": "d5", "path": str(self.parent), "status": "online",
                      "partitions": [self.partition]}
        f.state["drives"].append(self.drive)
        f.zone.update(raid_level="raid5", raid_devices=3, start_byte=self.partition["start_byte"],
                      span_bytes=self.partition["span_bytes"])
        f.zone["members"].append(self.member)
        f.md_state.update(level="raid5", raid_disks=3, degraded=1)
        f.labels["trtest_d5_p5"] = str(self.blank)
        f.ids[str(self.blank)] = "guid-five"
        self.set_slaves("md122", f.parts[:2])
        self.assertNotIn("d5", f.rec["parts"])

    def set_slaves(self, kernel_name, members):
        slaves = self.fx.tmp / kernel_name / "slaves"
        slaves.mkdir(parents=True)
        for p in members:
            (slaves / p.name).touch()

    def add_sibling(self):
        f = self.fx
        self.sibling.touch()
        self.witness = {"drive_id": "d5", "part_num": 1, "part_path": str(self.sibling)}
        self.witness_part = dict(self.witness, start_byte=4 * support.MIB, span_bytes=32 * support.MIB, zone_idx=0)
        self.drive["partitions"].append(self.witness_part)
        other_members = [{"drive_id": did, "part_num": 1, "part_path": str(self.parent.parent / f"loop{did[1:]}p1")}
                         for did in ("d0", "d1", "d3", "d4")]
        f.state["zones"].append({"zone_idx": 0, "md_path": "/dev/md/trtest_z0", "raid_level": "raid5",
                                 "start_byte": self.witness_part["start_byte"], "span_bytes": self.witness_part["span_bytes"],
                                 "raid_devices": 5, "members": other_members + [self.witness]})
        f.labels["trtest_d5_p1"] = str(self.sibling)
        f.ids[str(self.sibling)] = "guid-one"
        f.holders[str(self.sibling)] = {"md120"}
        self.sibling_slot = f.tmp / "md120" / "md" / ("dev-" + self.sibling.name)
        self.sibling_slot.mkdir(parents=True)
        (self.sibling_slot / "slot").write_text("0")
        (self.sibling_slot / "state").write_text("in_sync")
        self.sibling_paths = {m["part_path"] for m in other_members + [self.witness]}
        self.set_slaves("md120", [Path(p) for p in sorted(self.sibling_paths)])
        self.sibling_fs = dict(f.filesystem)
        self.sibling_uuid = "md-zero"
        self.sibling_name = "trtest_z0"
        self.sibling_detail_uuid = "md-zero"
        f.roster.return_value = {9: (f.device, "new-uu"), 1: ("/dev/md120", self.sibling_uuid)}

    def install_geometry(self, path, entry):
        directory = self.fx.tmp / self.parent.name / path.name
        directory.mkdir(parents=True)
        (directory / "partition").write_text(str(entry["part_num"]))
        (directory / "start").write_text(str(entry["start_byte"] // 512))
        (directory / "size").write_text(str(entry["span_bytes"] // 512))

    def set_probes(self):
        f = self.fx
        self.wipe = []
        self.kicked_uuid = None
        f.probes.side_effect = self.probe
        f.mocks.enter_context(patch.object(assemble, "run_cmd", side_effect=self.md_export))
        self.active_witness = set(self.sibling_paths)
        active_before = f.active
        f.active = lambda dev, *, strict: self.active_witness if dev == "/dev/md120" and strict else active_before(dev, strict=strict)

    def probe(self, args, **_kwargs):
        if args[0] == "wipefs":
            self.assertEqual(args[-1], str(self.blank))
            return Mock(returncode=0, stdout=json.dumps({"signatures": self.wipe}), stderr="")
        return self.fx.probes.return_value

    def md_export(self, args, **kwargs):
        if args[:2] == ["mdadm", "--examine"] and args[-1] == str(self.blank):
            if self.kicked_uuid:
                return Mock(returncode=0, stdout=f"MD_NAME=host:trtest_z4\nMD_UUID={self.kicked_uuid}\n")
            return Mock(returncode=1, stdout="", stderr="No md superblock detected")
        if args[-1] in (str(self.sibling), "/dev/md120", "/dev/md/trtest_z0"):
            if args[0] == "blkid":
                return Mock(returncode=0, stdout="\n".join(f"{k}={v}" for k, v in self.sibling_fs.items()))
            uuid = self.sibling_uuid if args[1] == "--examine" else self.sibling_detail_uuid
            return Mock(returncode=0, stdout=f"MD_NAME=host:{self.sibling_name}\nMD_UUID={uuid}\n")
        return self.fx.md_export(args, **kwargs)

    def assert_refused(self):
        self.fx.assert_kicked_binding_deferred()
        self.fx.release.assert_not_called()

    def test_enrolled_partuuid_recovers_without_a_sibling(self):
        self.partition["partuuid"] = "guid-five"
        self.fx.holders[str(self.sibling)] = set()
        self.assertEqual(self.fx.attempt_binding(), [])
        self.fx.release.assert_called_once()

    def test_saved_partuuid_mismatch_is_fatal_even_with_verified_sibling(self):
        self.partition["partuuid"] = "other-guid"
        self.assert_refused()

    def test_blank_added_member_on_witnessed_legacy_drive(self):
        self.assertEqual(self.fx.attempt_binding(), [])
        self.fx.release.assert_called_once()

    def test_legacy_blank_without_an_assigned_sibling_refuses(self):
        self.fx.holders[str(self.sibling)] = set()
        self.assert_refused()

    def test_positive_gpt_evidence_never_overrides_a_foreign_signature(self):
        self.partition["partuuid"] = "guid-five"
        self.wipe = [{"type": "ext4"}]
        self.assert_refused()

    def test_older_contradictory_receipt_cannot_be_overridden(self):
        self.fx.rec["parts"]["d5"] = "old-guid"
        self.partition["partuuid"] = "guid-five"
        self.assert_refused()

    def test_witness_requires_the_same_physical_gpt_parent_and_recorded_extents(self):
        f = self.fx
        for path in (self.blank, self.sibling):
            geometry = f.tmp / self.parent.name / path.name
            for key in ("start", "size"):
                before = (geometry / key).read_text()
                with self.subTest(path=path.name, field=key):
                    (geometry / key).write_text(str(int(before) + 8))
                    try:
                        self.assert_refused()
                    finally:
                        (geometry / key).write_text(before)
            with self.subTest(path=path.name, field="parent"):
                elsewhere = f.tmp / "other-drive"
                geometry.rename(elsewhere)
                try:
                    self.assert_refused()
                finally:
                    elsewhere.rename(geometry)

    def test_witness_requires_a_synchronized_member_on_the_expected_sibling_md(self):
        original = self.fx.holders[str(self.sibling)]
        for holders in ({"md122"}, {"md120", "md199"}):
            with self.subTest(holders=holders):
                self.fx.holders[str(self.sibling)] = holders
                self.assert_refused()
        self.fx.holders[str(self.sibling)] = original
        for role in ("spare", "faulty,blocked"):
            with self.subTest(role=role):
                (self.sibling_slot / "state").write_text(role)
                self.assert_refused()

    def test_witness_rejects_foreign_md_and_foreign_filesystem_identity(self):
        self.sibling_name = "anotherpool_z0"
        self.assert_refused()
        self.sibling_name = "trtest_z0"
        self.sibling_detail_uuid = "wrong-uuid"
        self.assert_refused()
        self.sibling_detail_uuid = self.sibling_uuid
        for change in ({"TYPE": "ext4"}, {"LABEL": "other"}, {"UUID": "99999999-9999-9999-9999-999999999999"}):
            with self.subTest(change=change), patch.dict(self.sibling_fs, change):
                self.assert_refused()

    def test_mounted_roster_must_still_identify_the_same_witness(self):
        f = self.fx
        binding = f.locate()
        self.assertIsNotNone(binding)
        for roster in ({9: (f.device, "new-uu")}, {9: (f.device, "new-uu"), 1: ("/dev/md120", "wrong")}):
            with self.subTest(roster=roster):
                f.roster.return_value = roster
                self.assertTrue(alias.restore(f.state, {4: binding}, f.active))
                f.release.assert_not_called()

    def test_post_mount_change_to_the_witness_prevents_holder_release(self):
        f = self.fx
        binding = f.locate()
        self.assertIsNotNone(binding)
        (self.sibling_slot / "state").write_text("faulty")
        self.assertTrue(alias.restore(f.state, {4: binding}, f.active))
        f.release.assert_not_called()

    def test_legacy_witness_requires_valid_guid_label_and_strict_md_membership(self):
        f = self.fx
        for source, key, value in ((f.ids, str(self.sibling), f.ids[str(self.blank)]),
                                   (f.labels, "trtest_d5_p1", str(self.blank)),
                                   (self.witness_part, "partuuid", "changed-guid"),
                                   (self.witness, "quarantined_slot", True)):
            with self.subTest(key=key), patch.dict(source, {key: value}):
                self.assert_refused()
        self.active_witness.clear()
        self.assert_refused()

    def test_signed_kicked_member_keeps_working_when_optional_witness_is_unavailable(self):
        self.kicked_uuid = "new-uu"
        node = self.fx.tmp / self.parent.name / self.sibling.name
        (node / "size").unlink()
        self.assertEqual(self.fx.attempt_binding(), [])
        self.fx.release.assert_called_once()

    def test_unreadable_optional_sibling_does_not_hide_a_second_verified_witness(self):
        f = self.fx
        path = self.sibling.with_name("loop5p2")
        path.touch()
        member = {"drive_id": "d5", "part_num": 2, "part_path": str(path)}
        part = dict(member, zone_idx=1, start_byte=40 * support.MIB, span_bytes=32 * support.MIB)
        self.drive["partitions"].append(part)
        f.state["zones"].insert(0, {"zone_idx": 1, "md_path": "/dev/md/trtest_z1", "members": [member],
                                    "raid_devices": 2, "start_byte": part["start_byte"], "span_bytes": part["span_bytes"]})
        self.install_geometry(path, part)
        (f.tmp / self.parent.name / path.name / "size").unlink()
        self.assertEqual(f.attempt_binding(), [])
        f.release.assert_called_once()
