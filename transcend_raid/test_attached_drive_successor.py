"""Prove an all-sibling drive loss before superseding an unregistered array."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_recovery_successor as successor
from transcend_sys import TranscendSysError


class AttachedDriveSuccessorTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.zone = {"zone_idx": 2}
        self.state = {"pool": "test", "drives": [], "zones": [self.zone]}
        self.live = {}
        self.labels = {}
        self.signatures = {}
        self.holders = {}
        self.active = {}
        for idx in (0, 1):
            path = "/dev/d3p" + str(idx + 1)
            real = "/dev/md" + str(120 + idx)
            name = "/dev/md/test_z" + str(idx)
            member = {"drive_id": "d3", "part_num": idx + 1, "part_path": path}
            self.state["zones"].append({"zone_idx": idx, "members": [member], "md_path": name,
                                        "raid_level": "raid6", "raid_devices": 4})
            self.live[name] = {"present": True, "degraded": 1, "sync_action": "idle",
                               "real_dev": real, "level": "raid6", "raid_disks": 4}
            self.labels["test_d3_p" + str(idx + 1)] = path
            self.signatures[path] = self.signatures[real] = "array-" + str(idx)
            self.active[real] = {"/dev/peer0", "/dev/peer1", "/dev/peer2"}
            self.holders[path] = {Path(real).name}
            disk = self.root / Path(real).name
            (disk / "slaves").mkdir(parents=True)
            for slot, child in enumerate(sorted(self.active[real]) + [path]):
                node = disk / "md" / ("dev-" + Path(child).name)
                node.mkdir(parents=True)
                (node / "slot").write_text(str(slot))
                (node / "state").write_text("faulty,blocked" if child == path else "in_sync")
                (disk / "slaves" / Path(child).name).touch()
        self.stack.enter_context(patch.object(successor, "MD_SYSFS", self.root))
        for obj, name, fn in (
            (successor.removal, "read_md_state", self.live.__getitem__),
            (successor.removal, "partlabel_path", lambda label, _own=None: self.labels.get(label)),
            (successor.removal, "array_uuid", lambda _, real: self.signatures.get(real)),
            (successor.removal, "_member_md", self.signatures.get),
            (successor.quarantine, "_holders", self.holders.__getitem__),
        ):
            self.stack.enter_context(patch.object(obj, name, side_effect=fn))

    def verify(self):
        successor._verify_sibling_losses(self.state, self.zone, "d3", lambda dev, strict: self.active[dev])

    def test_all_siblings_failed_through_retention_or_removal(self):
        self.verify()
        path = "/dev/d3p2"
        self.holders[path] = set()
        root = self.root / "md121"
        (root / "slaves/d3p2").unlink()
        with self.assertRaisesRegex(TranscendSysError, "contradictory"):
            self.verify()
        slot = root / "md/dev-d3p2"
        (slot / "slot").unlink()
        (slot / "state").unlink()
        slot.rmdir()
        self.verify()
        self.active["/dev/md121"].add(path)
        with self.assertRaisesRegex(TranscendSysError, "participates"):
            self.verify()

    def test_insufficient_evidence_on_any_one_sibling_refuses(self):
        for updated in ({"degraded": 0}, {"present": False}, {"sync_action": "recover"},
                        {"raid_disks": 3}, {"level": "raid5"}):
            with patch.dict(self.live["/dev/md/test_z1"], updated), self.subTest(updated=updated):
                with self.assertRaisesRegex(TranscendSysError, "stable failed sibling"):
                    self.verify()
        for dev_uuid, md_uuid in (("foreign", "array-1"), (None, None)):
            changes = {"/dev/d3p2": dev_uuid, "/dev/md121": md_uuid}
            with patch.dict(self.signatures, changes), self.assertRaisesRegex(TranscendSysError, "identity changed"):
                self.verify()
        with patch.dict(self.labels, {"test_d3_p2": "/dev/foreign"}), self.assertRaises(TranscendSysError):
            self.verify()
        with patch.dict(self.holders, {"/dev/d3p2": {"md199"}}), self.assertRaises(TranscendSysError):
            self.verify()
        flag = self.root / "md121/md/dev-d3p2/state"
        flag.write_text("in_sync,blocked")
        with self.assertRaisesRegex(TranscendSysError, "faulty state"):
            self.verify()
        self.state["zones"] = [self.zone]
        with self.assertRaisesRegex(TranscendSysError, "no registered sibling"):
            self.verify()

    def test_holder_must_fault_the_exact_excluded_recovery_component(self):
        pending = {"uuid": "original", "new_uuid": "planned"}
        rows = {d: ("/dev/" + d, "recovery", "md122") for d in ("d0", "d3")}
        def classify(signature, retained):
            return successor._holder_kind("/dev/md122", set(), {}, signature, Mock(), pending, rows, None, retained)
        def probe(device, paths, layout, signature, active, permit, detached=None):
            self.assertIsNone(detached)
            if permit != signature:
                raise TranscendSysError("strict active-array check")
            return "faulty:/dev/d3"
        with patch.object(successor, "_verify_holder", side_effect=probe):
            self.assertEqual(classify("recovery", ["d0"]), "faulty:/dev/d3")
            with self.assertRaisesRegex(TranscendSysError, "excluded recovery"):
                classify("recovery", ["d0", "d3"])
            for signature in ("original", "planned"):
                with self.assertRaisesRegex(TranscendSysError, "strict active-array"):
                    classify(signature, ["d0"])

    def test_untested_sibling_never_checkpoints_or_stops_the_predecessor(self):
        ids = ["d0", "d2", "d3", "d4", "d5"]
        pending = {"recovery_uuid": "first", "recovery_member_ids": ids}
        rows = {did: ("/dev/" + did, "first", "md122") for did in ids}
        groups = {"/dev/md122": ("first", "faulty:/dev/d3")}
        retained = [{"drive_id": did} for did in ids if did != "d3"]
        save = Mock()
        with (patch.object(successor, "_evidence", return_value=(rows, groups, None)),
              patch.object(successor, "_verify_sibling_losses", side_effect=TranscendSysError("unknown sibling")),
              patch.object(successor.removal, "_rebuilt_for_members", return_value={"raid_level": "raid6"}),
              patch.object(successor, "_settle") as settle):
            with self.assertRaisesRegex(TranscendSysError, "unknown sibling"):
                successor.prepare(self.state, self.zone, pending, retained, Mock(), Mock(), save)
            save.assert_not_called()
            settle.assert_not_called()
        self.assertEqual(pending, {"recovery_uuid": "first", "recovery_member_ids": ids})
