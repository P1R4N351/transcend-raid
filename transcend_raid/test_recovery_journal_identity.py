"""Regression cases for returned drives and MD validation during interrupted reprotection."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import transcend_ops as ops
import transcend_remove_resume as resume
from test_pending_remove_drive_failure import PendingFixture
from transcend_sys import TranscendSysError


class RecoveryJournalTests(TestCase):
    def reprotect(self, fx):
        return ops.cmd_reprotect(pool=fx.pool, state_dir=fx.state_dir, loop_only=True)

    def test_post_create_retry_registers_the_existing_md_without_clearing_or_recreating_it(self):
        with PendingFixture(dead_id="d2", registered=False, z1_uuid="recovered") as fx:
            pending = fx.state["pending_remove"]
            pending.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])
            self.reprotect(fx)
            self.assertEqual(fx.zeroed, [])
            self.assertFalse(any(c[0] in {"stop", "create"} for c in fx.cmds))
            self.assertIn(["wipefs", "-a", "/dev/md126"], fx.cmds)
            self.assertTrue(any(c[:3] == ["btrfs", "device", "add"] for c in fx.cmds))
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual(fx.live_z1_uuid, "recovered")

    def test_planned_remove_preserves_a_committed_recovery_and_directs_reprotect(self):
        with PendingFixture(dead_id="", registered=False) as fx:
            pending = fx.state["pending_remove"]
            pending.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])
            before = deepcopy(fx.state)
            with patch.object(ops, "verify_remove_zone", return_value="other-md"):
                with self.assertRaisesRegex(TranscendSysError, "journaled; run reprotect"):
                    ops.cmd_remove(pool=fx.pool, target="d1", state_dir=fx.state_dir, loop_only=True)
            self.assertEqual(fx.state, before)
            self.assertEqual(fx.cmds, [])

    def test_created_array_must_be_verified_before_wipe_and_before_registration(self):
        for defect in ("uuid", "level", "width", "degraded", "members", "sync", "device", "after-wipe", "registered", "mounted", "holder"):
            with self.subTest(defect=defect), PendingFixture(dead_id="d2", registered=False) as fx:
                def appeared():
                    return any(c[0] == "create" for c in fx.cmds)

                def md(path):
                    out = fx._md_state(path)
                    if appeared() and not path.endswith("_z0"):
                        updates = {"level": {"level": "raid6"}, "width": {"raid_disks": 4},
                                   "degraded": {"degraded": 1}, "sync": {"sync_action": "repair"},
                                   "device": {"real_dev": "/dev/md199"}}
                        out.update(updates.get(defect, {}))
                    return out

                def uuid(_, path):
                    after_wipe = any(c[:2] == ["wipefs", "-a"] for c in fx.cmds)
                    if appeared() and (defect == "uuid" or (defect == "after-wipe" and after_wipe)):
                        return "foreign"
                    return fx.live_z1_uuid

                def active(path, *, strict=True):
                    if appeared() and defect == "members" and path == "/dev/md126":
                        return {"/dev/loop3p2", "/dev/foreign"}
                    return fx._active_members(path, strict)

                def devices(*a, **kw):
                    if appeared() and defect == "registered":
                        return list(fx.registered.items()) + [(7, fx.state["zones"][1]["md_path"])]
                    return list(fx.registered.items())

                with (patch.object(resume, "read_md_state", side_effect=md),
                      patch.object(ops, "_active_md_members", side_effect=active),
                      patch.object(resume.recovery, "_read_mounts", return_value={"/dev/md126"} if defect == "mounted" else set()),
                      patch.object(resume.recovery.quarantine, "_holders", return_value={"dm-1"} if defect == "holder" else set()),
                      patch.object(resume, "array_uuid", side_effect=uuid),
                      patch.object(resume, "btrfs_device_list", side_effect=devices)):
                    with self.assertRaises(TranscendSysError):
                        self.reprotect(fx)
                self.assertTrue(appeared())
                self.assertTrue(fx.state["pending_remove"]["recovery_uuid"])
                self.assertFalse(any(c[:3] == ["btrfs", "device", "add"] for c in fx.cmds))
                if defect != "after-wipe":
                    self.assertFalse(any(c[:2] == ["wipefs", "-a"] for c in fx.cmds))

    def test_return_after_registration_adopts_only_enrolled_roster(self):
        with PendingFixture(dead_id="", registered=True, z1_uuid="recovered") as fx:
            fx.sigs = {"/dev/loop1p2": "recovered", "/dev/loop3p2": "recovered"}
            pr = fx.state["pending_remove"]
            pr.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])
            self.reprotect(fx)
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d1", "d3"])
            self.assertEqual(fx.cmds, [])

    def test_registered_recovery_rejects_inconsistent_evidence(self):
        for defect in ("degraded", "members", "geometry", "foreign-part", "duplicate-roster", "foreign-uuid"):
            with self.subTest(defect=defect), PendingFixture(dead_id="d2", registered=True, z1_uuid="recovered") as fx:
                pr = fx.state["pending_remove"]
                pr.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])
                if defect == "duplicate-roster":
                    pr["recovery_member_ids"].append("d1")
                before = deepcopy(pr)
                if defect == "foreign-part":
                    fx.part_uuids["d3"] = "changed"
                if defect == "foreign-uuid":
                    fx.live_z1_uuid = "other"

                def md(path):
                    live = fx._md_state(path)
                    if not path.endswith("_z0"):
                        live.update({"degraded": {"degraded": 1}, "geometry": {"level": "raid6"}}.get(defect, {}))
                    return live

                def active(path, *, strict=True):
                    if path == "/dev/md126" and defect == "members":
                        return {"/dev/loop1p2"}
                    return fx._active_members(path, strict)

                with (patch.object(resume, "read_md_state", side_effect=md),
                      patch.object(ops, "_active_md_members", side_effect=active)):
                    with self.assertRaises(TranscendSysError):
                        self.reprotect(fx)
                self.assertEqual(fx.state["pending_remove"], before)
                self.assertEqual(fx.cmds, [])


    def test_registered_degraded_recovery_requires_distinct_in_sync_survivors(self):
        with PendingFixture(dead_id="d2", registered=True, z1_uuid="recovered") as fx:
            pr = fx.state["pending_remove"]
            pr.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d2", "d3"])
            def md(path):
                live = fx._md_state(path)
                if not path.endswith("_z0"):
                    live.update(level="raid5", raid_disks=3, degraded=1)
                return live
            with (patch.object(resume, "read_md_state", side_effect=md),
                  patch.object(resume.recovery.quarantine, "_sync_slots", return_value={0})):
                with self.assertRaisesRegex(TranscendSysError, "in-sync"):
                    self.reprotect(fx)
            self.assertIs(fx.state["pending_remove"], pr)
            self.assertEqual(fx.cmds, [])
            with patch.object(resume, "read_md_state", side_effect=md):
                self.reprotect(fx)
            self.assertNotIn("pending_remove", fx.state)

    def test_return_before_create_does_not_clear_or_enroll_returned_slice(self):
        with PendingFixture(dead_id="", registered=False) as fx:
            pr = fx.state["pending_remove"]
            pr.update(recovery_uuid="recovered", recovery_member_ids=["d1", "d3"])
            fx.live_z1_present = False
            fx.sigs["/dev/loop1p2"] = fx.sigs["/dev/loop3p2"] = None

            def md(path):
                out = fx._md_state(path)
                if fx.live_z1_present and not path.endswith("_z0"):
                    out.update(level="raid1", raid_disks=2)
                return out

            def active(path, *, strict=True):
                if path == "/dev/md126":
                    return {k for k,v in fx.sigs.items() if v == "recovered"}
                return fx._active_members(path, strict)

            with (patch.object(resume, "read_md_state", side_effect=md),
                  patch.object(ops, "_active_md_members", side_effect=active)):
                self.reprotect(fx)
            self.assertEqual(fx.sigs["/dev/loop2p2"], "old-md")
            self.assertEqual(fx.zeroed, [])
            self.assertNotIn("pending_remove", fx.state)
            self.assertEqual([m["drive_id"] for m in fx.state["zones"][1]["members"]], ["d1", "d3"])


class ReturningNameTests(TestCase):
    def setup_holder(self):
        from pathlib import Path
        import transcend_rebuild_alias as alias
        import transcend_retired as retired
        from test_recovery_subset_name import RecoverySubsetTests
        f = RecoverySubsetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.checkpoint()
        part = f.paths["d2"]
        Path(part).touch()
        f.labels["trtest_d2_p1"] = part
        f.signatures[part] = f.pending["uuid"]
        f.holders = {part: {"md114"}}
        slave = f.root / "md114/slaves"
        (slave / "d0p1").rename(slave / "d2p1")
        f.map_file.write_text("md114 1.2 original /dev/md/trtest_z3\n")
        f.mock(alias, "_md_identity", return_value="original")
        calls = []
        def stop(command, **kw):
            self.assertEqual(command, ["mdadm", "--stop", "/dev/md114"])
            calls.append(command)
            f.holders[part].clear()
            f.map_file.unlink()
            return type("Result", (), {"returncode": 0})()
        f.mock(retired, "run_cmd", side_effect=stop)
        return f, calls

    def test_journal_proves_and_releases_excluded_singleton_without_wiping_it(self):
        f, calls = self.setup_holder()
        resume.recovery.release_returning_name(f.state, f.zone, f.pending)
        self.assertEqual(len(calls), 1)
        self.assertEqual(f.signatures[f.paths["d2"]], "original")
        self.assertEqual(f.pending["recovery_member_ids"], ["d1", "d3"])

    def test_refuse_mounted_active_wrong_guid_or_additional_slave(self):
        for bad in ("mount", "active", "guid", "extra", "signed-target"):
            with self.subTest(defect=bad):
                f, calls = self.setup_holder()
                if bad == "active":
                    (f.root / "md114/md/array_state").write_text("clean")
                if bad == "guid":
                    f.guids[f.paths["d2"]] = "different"
                if bad == "extra":
                    (f.root / "md114/slaves/extra").touch()
                if bad == "signed-target":
                    f.signatures[f.paths["d3"]] = "foreign"
                with patch.object(resume.recovery, "_read_mounts", return_value={"/dev/md114"} if bad == "mount" else set()):
                    with self.assertRaises(TranscendSysError):
                        resume.recovery.release_returning_name(f.state, f.zone, f.pending)
                self.assertEqual(calls, [])
                f.doCleanups()
