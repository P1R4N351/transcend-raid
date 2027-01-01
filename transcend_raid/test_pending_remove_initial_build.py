"""The recovery slot of a new RAID5 is not itself an intervening drive failure."""
from copy import deepcopy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import transcend_ops as ops
import transcend_remove_resume as resume
from test_pending_remove_drive_failure import PendingFixture
from transcend_sys import TranscendSysError


class InitialBuildFixture(PendingFixture):
    def __init__(self):
        super().__init__(dead_id="", registered=False)
        self.pending = self.state["pending_remove"]
        self.pending.update(zone_idx=0, phase="rebuild", remaining={"1": 2})
        self.part_uuids = {f"d{i}": f"gpt-{i}" for i in range(4)}
        self.pending["parts"] = dict(self.part_uuids)
        root = Path(self.enter_context(TemporaryDirectory()))
        self.enter_context(patch.object(resume, "MD_SYSFS", root))
        for slot, drive in enumerate((0, 2, 3)):
            member = root / "md127" / "md" / f"dev-loop{drive}p1"
            member.mkdir(parents=True)
            (member / "slot").write_text(str(slot))
            (member / "state").write_text("spare" if slot == 2 else "in_sync")
        self.members = {f"/dev/loop{i}p1" for i in (0, 2, 3)}
        self.sigs = {path: "new-md" for path in self.members}
        self.live_z1_uuid, self.work = "new-md", "recover"
        self.display = {"mounted": True, "missing_zones": 0, "degraded_zones": 1,
                        "pending_remove": deepcopy(self.pending)}
        ops.cmd_status.side_effect = lambda **kwargs: dict(self.display)

    def _active_members(self, path, strict=True):
        if path.endswith("_z0") or path == "/dev/md127":
            return self.members.copy()
        return {f"/dev/loop{i}p2" for i in (1, 2, 3)}

    def _md_state(self, path):
        building = path.endswith("_z0")
        return {"present": True, "real_dev": "/dev/md127" if building else "/dev/md126",
                "degraded": int(building), "sync_action": self.work if building else "idle",
                "level": "raid5", "raid_disks": 3}


class PendingInitialBuildTests(unittest.TestCase):
    def test_initial_build_is_observed_and_journal_survives(self):
        with InitialBuildFixture() as fx:
            original = deepcopy(fx.state)
            st = ops.cmd_monitor(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(st["action"], "removal_syncing")
            with self.assertRaisesRegex(TranscendSysError, "retry"):
                ops.cmd_reprotect(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(fx.state, original)
            self.assertEqual(fx.cmds, [])
            ops.save_state.assert_not_called()

    def test_so_it_is_when_md_holds_the_build_back(self):
        """The power failed while md built the array. After the restart md waits for the first write (Debian sets start_ro=1). When md does not begin even then, something is wrong."""
        for begins in (True, False):
            with self.subTest(begins=begins), InitialBuildFixture() as fx:
                fx.work, original = "idle", deepcopy(fx.state)
                with patch.object(resume, "wake_array", side_effect=lambda path: setattr(fx, "work", "recover" if begins else "idle")) as woken:
                    if begins:
                        self.assertEqual(ops.cmd_monitor(pool=fx.pool, state_dir="/tmp", loop_only=True)["action"], "removal_syncing")
                    else:
                        self.assertIs(resume._pool_degraded_during_remove(fx.state, fx._drv_present, fx._active_members), True)
                self.assertEqual([call.args for call in woken.call_args_list], [("/dev/md127",)])
                self.assertEqual((fx.state, fx.cmds), (original, []))

    def test_only_the_array_that_the_removal_makes_is_woken(self):
        """An old array can have the name of the zone. md would begin to write to it."""
        with InitialBuildFixture() as fx:
            fx.work, fx.live_z1_uuid = "idle", "old-md"
            with patch.object(resume, "wake_array") as woken:
                self.assertIs(resume._pool_degraded_during_remove(fx.state, fx._drv_present, fx._active_members), True)
            woken.assert_not_called()

    def test_an_array_of_another_pool_with_the_zones_name_is_named(self):
        """Nothing else is done, whatever the journal says. Only the user can know whether that array is needed."""
        for command, committed in ((ops.cmd_reprotect, False), (ops.cmd_reprotect, True), (ops.cmd_monitor, False)):
            with self.subTest(command=command.__name__, committed=committed), InitialBuildFixture() as fx:
                if committed:
                    fx.state["pending_remove"].update(recovery_uuid="made", recovery_member_ids=["d2", "d3"])
                original = deepcopy(fx.state)
                words = {"pool": fx.pool, "state_dir": "/tmp", "loop_only": True}
                with patch.object(ops.rebuild_alias, "strange_array", side_effect=lambda zone: f"{zone['md_path']} is strange" if zone["zone_idx"] == 0 else None), patch.object(resume, "wake_array") as woken:
                    if command is ops.cmd_monitor:
                        self.assertEqual(command(**words)["auto_reprotect_error"], "/dev/md/trtestx3_z0 is strange")
                    else:
                        with self.assertRaisesRegex(TranscendSysError, "^/dev/md/trtestx3_z0 is strange$"):
                            command(**words)
                self.assertEqual((fx.state, fx.cmds), (original, []))
                woken.assert_not_called()

    def test_still_attached_drive_losing_its_md_slot_is_a_failure(self):
        with InitialBuildFixture() as fx:
            fx.members.remove("/dev/loop2p1")
            self.assertTrue(resume._pool_degraded_during_remove(fx.state, fx._drv_present, fx._active_members))

    def test_foreign_rebuilt_member_is_not_reported_as_normal_sync(self):
        with InitialBuildFixture() as fx:
            fx.part_uuids["d2"] = "reused-gpt"
            original = deepcopy(fx.state)
            st = ops.cmd_monitor(pool=fx.pool, state_dir="/tmp", loop_only=True)
            self.assertEqual(st["action"], "alert_only")
            self.assertEqual(fx.state, original)
            self.assertEqual(fx.cmds, [])
            ops.save_state.assert_not_called()
