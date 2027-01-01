"""Cold boot after the first genuine MD header clear of a journaled attached-fault retry."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_rebuild_alias as alias
import transcend_recovery_successor as successor
import transcend_remove_resume as removal
import transcend_returning_alias as returning
from transcend_sys import TranscendSysError


class ColdAttachedClearTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.md = root / "md123"
        (self.md / "md").mkdir(parents=True)
        (self.md / "slaves").mkdir()
        (self.md / "md/array_state").write_text("inactive")
        self.paths = {d: str(root / f"loop{i}p5") for i, d in enumerate(("d1", "d2", "d3", "d4"), 1)}
        for did in ("d1", "d3", "d4"):
            Path(self.paths[did]).touch()
        self.roles = {self.paths["d3"]: 1, self.paths["d4"]: 2}
        self.holders = {p: {"md123"} for p in self.roles}
        for path in self.roles:
            (self.md / "slaves" / Path(path).name).touch()
        self.install_journal()
        self.replace(successor, "MD_SYSFS", new=root)
        self.replace(successor.quarantine, "_holders", side_effect=lambda p: self.holders.get(p, set()))
        self.replace(successor, "_read_mounts", return_value=set())
        self.replace(removal, "partlabel_path", side_effect=lambda label, _own=None: self.paths[label.split("_")[-2]])
        self.guids = {p: d + "-guid" for d, p in self.paths.items()}
        self.uuids = {p: "committed" for p in self.roles}
        self.blank = '[]'
        self.replace(removal, "run_cmd", side_effect=self.read)
        self.replace(alias, "run_cmd", side_effect=self.read)
        self.replace(removal, "array_uuid", side_effect=lambda op, path: self.uuids[path])

    def install_journal(self):
        members = [{"drive_id": d, "part_num": 5, "part_path": p} for d, p in self.paths.items()]
        self.zone = {"zone_idx": 4, "md_path": "/dev/md/trtest_coldpartial_z4", "members": members,
                     "raid_devices": 4, "raid_level": "raid5", "span_bytes": 64 * 1024**2}
        self.journal = {"zone_idx": 4, "drive_id": "d1", "phase": "clear", "fsid": "filesystem",
                        "uuid": "original", "new_uuid": "planned", "recovery_uuid": "committed",
                        "recovery_member_ids": ["d1","d3","d4"], "remaining": {"1": 3},
                        "parts": {d: d + "-guid" for d in self.paths},
                        "attached_recovery_fault": {"drive_id": "d3", "uuid": "committed"}}
        self.state = {"pool": "trtest_coldpartial", "redundancy": "sdr", "btrfs_uuid": "filesystem",
                      "zones": [{"zone_idx": 1}, self.zone], "pending_remove": self.journal,
                      "drives": [{"drive_id": d, "path": p, "partitions": []} for d, p in self.paths.items()]}

    def replace(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def read(self, args, **kwargs):
        path = args[-1]
        if args[0] == "lsblk":
            result = self.guids[path]
        elif args[:2] == ["wipefs", "--no-act"]:
            sig = '[{"type":"linux_raid_member"}]' if path in self.uuids else self.blank
            result = '{"signatures":' + sig + '}'
        elif args[:3] == ["mdadm", "--examine", "--export"]:
            result = f"MD_NAME=host:trtest_coldpartial_z4\nMD_LEVEL=raid5\nMD_DEVICES=3\nMD_UUID={self.uuids[path]}\n"
        elif args[:2] == ["mdadm", "--examine"]:
            result = f"Device Role : Active device {self.roles[path]}\n"
        else:
            self.fail(f"unexpected writable or unrelated command {args}")
        return CompletedProcess(args, 0, result, "")

    def chosen(self):
        return removal._pending_boot_target(self.state, self.zone, [], self.journal)

    def test_inactive_header_clear_stays_out_of_assemble_and_mounted_alias_repair(self):
        saved = deepcopy(self.state)
        active = Mock()
        with (patch.object(removal, "assemble_owned_zone") as assemble,
              patch.object(alias, "restore") as restore,
              patch.object(alias, "read_md_state", side_effect=TranscendSysError("incomplete running geometry"))):
            self.assertIsNone(removal.pending_boot_device(self.state, self.zone, [], active, False))
            returning.restore_mounted(self.state, self.zone, self.journal, active)
        assemble.assert_not_called()
        restore.assert_not_called()
        active.assert_not_called()
        self.assertEqual(saved, self.state)

    def test_only_stable_inactive_partial_clear_is_excluded_from_boot(self):
        for phase in ("add", "evacuate"):
            with self.subTest(phase=phase), patch.dict(self.journal, phase=phase):
                self.assertIsNotNone(self.chosen())
        mark = self.journal.pop("attached_recovery_fault")
        self.assertIsNotNone(self.chosen())
        self.journal["attached_recovery_fault"] = mark
        for state in ("active", "read-auto", "unknown"):
            (self.md / "md/array_state").write_text(state)
            self.assertIsNotNone(self.chosen())
        (self.md / "md/array_state").write_text("inactive")
        with patch.dict(self.uuids, {self.paths["d1"]: "committed"}):
            self.assertIsNotNone(self.chosen())
        self.assertIsNone(self.chosen())

    def test_wrong_guid_foreign_generation_and_invalid_mark_refuse(self):
        path = self.paths["d4"]
        for mapping, key, value in ((self.guids, path, "new-partition"), (self.uuids, path, "foreign"),
                                    (self.journal["attached_recovery_fault"], "uuid", "planned"),
                                    (self.journal["attached_recovery_fault"], "drive_id", "d2")):
            with self.subTest(value=value), patch.dict(mapping, {key: value}), self.assertRaises(TranscendSysError):
                self.chosen()
        self.blank = "null"
        with self.assertRaisesRegex(TranscendSysError, "empty signature inventory"):
            self.chosen()

    def test_duplicate_and_out_of_range_component_roles_and_extra_slaves_refuse(self):
        for slot in (1, 3):
            with patch.dict(self.roles, {self.paths["d4"]: slot}), self.assertRaisesRegex(TranscendSysError, "slot"):
                self.chosen()
        with patch.dict(self.holders, {"/dev/md123": {"dm-1"}}), self.assertRaises(TranscendSysError):
            self.chosen()
        (self.md / "slaves/foreign").touch()
        with self.assertRaisesRegex(TranscendSysError, "kernel slaves"):
            self.chosen()

    def test_state_change_during_identity_probe_refuses(self):
        original = self.read
        def change(args, **kwargs):
            result = original(args, **kwargs)
            if args[:2] == ["mdadm", "--examine"]:
                (self.md / "md/array_state").write_text("active")
            return result
        with patch.object(removal, "run_cmd", side_effect=change), self.assertRaisesRegex(TranscendSysError, "changed state"):
            self.chosen()
