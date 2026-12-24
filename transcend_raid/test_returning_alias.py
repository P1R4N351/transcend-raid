"""Identity and ownership of a returning disk which reserves the recovered array's name."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_rebuild_alias as alias
import transcend_recovery_identity as recovery
import transcend_returning_alias as returning
from transcend_sys import TranscendSysError


class ReturningAliasTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.members = []
        drives = []
        for n in range(6):
            did = f"d{n}"
            path = Path(tmp.name, did)
            path.touch()
            self.members.append({"drive_id": did, "part_num": 1, "part_path": str(path)})
            drives.append({"drive_id": did, "partitions": [dict(self.members[-1], zone_idx=3, partuuid="guid-"+did)]})
        self.zone = {"zone_idx": 3, "md_path": "/dev/md/trtest_z3", "members": self.members,
                     "start_byte": 4 << 20, "span_bytes": 64 << 20, "raid_devices": 6, "raid_level": "raid6"}
        self.journal = {"uuid": "old", "new_uuid": "planned", "fsid": "fs", "zone_idx": 3, "drive_id": "d0",
                        "parts": {m["drive_id"]: "guid-"+m["drive_id"] for m in self.members},
                        "remaining": {"0": 6}, "phase": "clear", "recovery_uuid": "current",
                        "recovery_member_ids": ["d0","d2","d4","d5"], "superseded_recoveries": [
                            {"recovery_uuid": "prior", "recovery_member_ids": ["d0","d2","d3","d4","d5"]}]}
        self.state = {"pool": "trtest", "redundancy": "ddr", "btrfs_uuid": "fs", "mountpoint": "/pool",
                      "zones": [{"zone_idx": 0}, self.zone], "drives": drives, "pending_remove": self.journal}

    def test_only_the_drive_that_belonged_to_a_generation_can_release_its_array(self):
        records = returning.records(self.state, self.zone)
        claim = ("/dev/md100", "prior")
        for did, allowed in (("d1", False), ("d3", True)):
            path = next(m["part_path"] for m in self.members if m["drive_id"] == did)
            def holders(p):
                return {"md100"} if p == path else set()
            with (self.subTest(did=did), patch.object(returning.quarantine, "_holders", side_effect=holders),
                  patch.object(alias, "_md_identity", return_value="prior"), patch.object(returning.quarantine, "_guid")):
                if allowed:
                    m, record = returning._occupant(self.state, self.zone, records, claim, {6: ("/dev/md102", "sibling")})
                    self.assertEqual((m["drive_id"], record["md_uuid"]), (did, "prior"))
                    for roster in ({6: ("/dev/md100", "other")}, {6: ("/dev/md102", "prior")}):
                        with self.assertRaises(TranscendSysError):
                            returning._occupant(self.state, self.zone, records, claim, roster)
                else:
                    with self.assertRaises(TranscendSysError):
                        returning._occupant(self.state, self.zone, records, claim, {})

    def test_malformed_or_nonshrinking_generations_cannot_authorize_a_claim(self):
        for history in (None, "prior", [None], [{}], [{"recovery_uuid":"prior","recovery_member_ids":["d0"]}],
                        [{"recovery_uuid":"old","recovery_member_ids":["d0","d2","d3","d4","d5"]}]):
            with (self.subTest(history=history), patch.dict(self.journal, superseded_recoveries=history),
                  patch.object(alias, "run_cmd") as mutate, patch.object(alias.os, "symlink") as symlink):
                with self.assertRaises(TranscendSysError):
                    returning.records(self.state, self.zone)
                mutate.assert_not_called()
                symlink.assert_not_called()

    def test_stored_filesystem_devid_and_recovery_uuid_must_match_before_name_release(self):
        records = returning.records(self.state, self.zone)
        device = "/dev/md112"
        roster = {6: ("/dev/md102", "sibling"), 8: (device, "current")}
        for changed in ({"devid":7}, {"devid":8, "fsid":"foreign"}, {"devid":8, "recovery_uuid":"foreign"}):
            with (self.subTest(changed=changed), patch.dict(records[0][1], changed),
                  patch.object(returning.retired, "_mounted_members", return_value=roster),
                  patch.object(alias, "_verify_members", return_value="current"), patch.object(alias, "_registered_id"),
                  patch.object(recovery, "verify_device"), patch.object(returning.retired, "_release_orphan") as stop,
                  patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md100","old"))):
                with self.assertRaisesRegex(TranscendSysError, "mounted recovery identity differs"):
                    returning.restore(self.state, self.zone, (device, "current", records, True), roster, Mock(), {3:device})
                stop.assert_not_called()

    def test_mounted_roster_is_reproved_immediately_before_stopping_and_after_udev_settles(self):
        records = returning.records(self.state, self.zone)
        device = "/dev/md112"
        roster = {6: ("/dev/md102", "sibling"), 8: (device, "current")}
        for changed_at in ("before stop", "after stop"):
            observed = [roster, {}, roster] if changed_at == "before stop" else [roster, roster, {}]
            stops = []
            def release(*args, before_stop, **kwargs):
                before_stop()
                stops.append(args[1])
                return True
            with (self.subTest(changed_at=changed_at), patch.object(returning.retired, "_mounted_members", side_effect=observed),
                  patch.object(alias, "_verify_members", return_value="current"), patch.object(alias, "_registered_id"),
                  patch.object(returning.group, "claimants", return_value=[records[0]]),
                  patch.object(recovery, "verify_device"), patch.object(returning, "_occupant", return_value=records[0]),
                  patch.object(alias, "_rebuild_name_holder", return_value=("/dev/md100","old")),
                  patch.object(alias, "zone_link_snapshot"), patch.object(alias, "remove_stopped_zone_link"),
                  patch.object(alias, "run_cmd"), patch.object(alias.os, "symlink") as link,
                  patch.object(returning.retired, "_release_orphan", side_effect=release)):
                with self.assertRaises(TranscendSysError):
                    returning.restore(self.state, self.zone, (device,"current",records,True), roster, Mock(), {3:device})
                self.assertEqual(len(stops), int(changed_at == "after stop"))
                link.assert_not_called()

    def test_missing_legacy_partuuid_leaves_optional_sibling_receipt_empty(self):
        drives = {d["drive_id"]: d for d in self.state["drives"]}
        omitted = drives["d1"]["partitions"][0]
        omitted["recovery_name"] = {"zone_idx":2}
        omitted.pop("partuuid")
        Path(omitted["part_path"]).unlink()
        with (patch.object(returning, "_registered_identity", return_value=("old", 8)),
              patch("transcend_remove_resume._partition_id", side_effect=lambda pool,m:"guid-"+m["drive_id"])):
            before = deepcopy(drives)
            self.assertEqual(returning.sibling_sources(self.state,self.zone,set(drives)-{"d1"},drives,"/dev/md112"), [])
            self.assertEqual(drives, before)

    def test_foreign_returned_partition_cannot_create_a_sibling_receipt(self):
        drives = {d["drive_id"]: d for d in self.state["drives"]}
        omitted = drives["d1"]["partitions"][0]
        omitted["recovery_name"] = {"zone_idx": 2}
        before = deepcopy(self.state)
        with (patch.object(returning,"_registered_identity",return_value=("old",8)),
              patch("transcend_remove_resume._partition_id",side_effect=lambda pool,m:"other" if m["drive_id"]=="d1" else "guid-"+m["drive_id"])):
            with self.assertRaisesRegex(TranscendSysError,"saved GPT identity"):
                returning.sibling_sources(self.state,self.zone,set(drives)-{"d1"},drives,"/dev/md100")
        self.assertEqual(self.state,before)
