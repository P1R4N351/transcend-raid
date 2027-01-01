"""What status and monitor say while a command works on the pool.

A remove, replace, add, relayout or set-redundancy holds the pool's lock while it runs. A zone that it has emptied to build it again holds no
data, so an array that is gone there is no reason for an alert. A drive that is gone, or a zone with data that lacks a member, is."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import transcend_ops as ops
import transcend_replace_journal as replacing
import transcend_sys as storage
import transcendraid as cli

POOL = "trtest_running"
HOLDS = "A pool operation holds the lock. Check status when it finishes."
WORKS = ("removal", "replace", "add", "relayout", "conversion")
GONE = {"present": False, "degraded": -1, "sync_action": "missing"}
BUILT = {"present": True, "degraded": 1, "sync_action": "recover"}
WHOLE = {"present": True, "degraded": 0, "sync_action": "idle"}


class RunningCase(unittest.TestCase):
    """Zones 0, 1 and 2 on drives d0 to d3. The commands work on zone 1."""

    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.arrays = {}
        self.gone = set()
        zones = [{"zone_idx": n, "md_path": f"/dev/md/z{n}", "raid_level": "raid5", "raid_devices": 4, "usable_bytes": 4096, "start_byte": n << 30,
                  "span_bytes": 1 << 30, "members": [{"drive_id": f"d{i}", "part_num": n + 1, "part_path": f"/dev/loop{i}p{n + 1}"} for i in range(4)]}
                 for n in range(3)]
        drives = [{"drive_id": f"d{i}", "path": f"/dev/loop{i}", "size_bytes": 4 << 30, "partitions": []} for i in range(4)]
        self.state = {"schema": ops.STATE_SCHEMA, "pool": POOL, "mountpoint": "/mnt/test", "redundancy": "sdr", "min_zone_bytes": 32 << 20,
                      "unprotected_tails": [], "zones": zones, "drives": drives}
        for name, answer in (("refresh_device_paths", {}), ("_note_use", {}), ("_is_mounted", {"return_value": True}), ("_relayout_report", {"side_effect": self.report}),
                             ("btrfs_usage", {"return_value": {"device_size_bytes": 4096, "used_bytes": 0, "free_est_bytes": 4096}}),
                             ("_drive_present", {"side_effect": lambda path: path not in self.gone}),
                             ("read_md_state", {"side_effect": lambda path: dict(self.arrays.get(int(path[-1]), WHOLE), real_dev=path)})):
            setattr(self, name.strip("_"), self.enterContext(patch.object(ops, name, **answer)))
        self.enterContext(patch.object(ops, "cmd_reprotect", side_effect=self.reprotect))
        self.enterContext(patch.object(storage, "MD_SYSFS", Path("/dev/null")))  # never the arrays of the machine that runs the tests

    REPORT, ACTIVE = staticmethod(ops._relayout_report), staticmethod(ops._pool_operation_active)

    def reprotect(self, **_asked):
        """It would wait for the lock, so monitor must not call it while a command works. Here it changes nothing."""
        self.assertFalse(self.ACTIVE(self.directory, POOL))
        return ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)

    def report(self, state, _pool_state, running=False):
        """The splits that a healthy pool could make are not planned here."""
        return self.REPORT(state, "no plan", running)

    def begin(self, work, **changed):
        """Save the pool as this command leaves it while it works on zone 1."""
        state = json.loads(json.dumps(self.state))
        if work == "removal":
            state["pending_remove"] = {"drive_id": "d3", "zone_idx": 1, "phase": "rebuild", **changed}
        elif work == "relayout":
            state["pending_relayout"] = {"zone_idx": 1, "phase": "planned", "pieces": [{"zone_idx": 3}, {"zone_idx": 4}], "done": [], **changed}
        elif work == "conversion":
            state.update(pending_conversion={"target": "ddr"}, pending_reprotect={"zone_idx": 1, "phase": "clear", **changed})
        elif work:
            steps = [{"kind": "widen", "zone_idx": n, "part_num": n + 1} for n in range(3)]
            steps[1]["widen"] = {"path": "recreate", "phase": "evacuated", **changed}
            journal = replacing.begin(state, old_id=None if work == "add" else "d3", new_id="d4", target={"path": "/dev/loop9"}, slices=[(0, 1)],
                                      partuuids=["guid"], steps=steps, new_tails=[], which=work)
            journal["done"].append(0)
        ops.save_state(self.directory, POOL, state)
        return state

    def run_cli(self, command, *flags):
        output = StringIO()
        with redirect_stdout(output):
            code = cli.main(["--state-dir", self.directory, "--loop-only", *flags, command, "--pool", POOL])
        return code, output.getvalue()

    def monitor(self):
        code, output = self.run_cli("monitor", "--json")
        view = json.loads(output)
        self.assertEqual(code, int(view["action"] == "alert_only"))
        return view

    def running(self, work, **changed):
        """What monitor says while the command holds the lock."""
        self.begin(work, **changed)
        with ops.pool_lock(self.directory, POOL):
            return self.monitor()


class RunningTests(RunningCase):
    def test_a_command_at_work_is_no_alert_and_one_that_stopped_is(self):
        for work in WORKS:
            field = f"{work}_in_progress"
            with self.subTest(work=work):
                view = self.running(work)
                self.assertEqual((view["action"], view[field]), (field, True))
                view = self.monitor()  # the lock is free: the command was interrupted
                self.assertEqual((view["action"], view[field]), ("alert_only", False))
                with patch.object(ops, "_pool_operation_active", return_value=None):
                    view = self.monitor()
                self.assertEqual((view["action"], view[field]), ("alert_only", None), "nobody can tell")
                self.assertIn("Cannot read the pool lock.", view[f"{work}_status"])

    def test_the_zone_that_is_built_again_is_no_alert_and_the_pool_stays_protected(self):
        for work in ("removal", "replace", "add"):
            for array in (GONE, BUILT):
                with self.subTest(work=work, array=array["sync_action"]):
                    self.arrays = {1: array}
                    view = self.running(work)
                    self.assertEqual((view["action"], view["state"]), (f"{work}_in_progress", "PROTECTED"))
                    self.assertEqual((view["missing_zones"], view["degraded_zones"]), (int(array is GONE), int(array is BUILT)), "the counts stay as they are")
                    self.assertEqual(self.monitor()["state"], "PROTECTED", "nothing is lost when the command stops here either")

    def test_what_else_lacks_redundancy_is_an_alert_also_while_a_command_works(self):
        for work in WORKS:
            for other, state in ((GONE, "CRITICAL"), (BUILT, "DEGRADED")):
                with self.subTest(work=work, other=other["sync_action"]):
                    self.arrays = {1: GONE, 2: other} if work != "relayout" else {2: other}
                    view = self.running(work)
                    self.assertEqual((view["action"], view["state"]), ("alert_only", state))
            with self.subTest(work=work, gone="/dev/loop2"):
                self.arrays, self.gone = {}, {"/dev/loop2"}
                self.assertEqual(self.running(work)["action"], "alert_only")
                self.gone = set()

    def test_only_a_zone_that_was_emptied_is_passed_over(self):
        for work, changed in (("removal", {"phase": "evacuate"}), ("removal", {"phase": "add"}), ("removal", {"recovery_uuid": "of the survivors"}),
                              ("add", {"phase": "decided"}), ("add", {"phase": "wiped"}), ("add", {"path": "grow"}),
                              ("replace", {"phase": "decided"}), ("replace", {"phase": "wiped"}), ("replace", {"path": "grow"})):
            with self.subTest(work=work, changed=changed):
                self.arrays = {1: GONE}
                view = self.running(work, **changed)
                self.assertEqual((view["action"], view["state"]), ("alert_only", "CRITICAL"))
                self.arrays = {1: BUILT}
                view = self.running(work, **changed)
                self.assertEqual((view["action"], view["state"]), ("alert_only", "DEGRADED"))

    def test_a_widening_that_is_done_says_nothing_about_its_zone(self):
        state = self.begin("add")
        self.assertEqual(replacing.emptied_zone(state), 1)
        state["pending_add"]["steps"][1]["widen"]["phase"] = "created"
        self.assertEqual(replacing.emptied_zone(state), 1)
        state["pending_add"]["done"].append(1)
        self.assertIsNone(replacing.emptied_zone(state))
        self.assertIsNone(replacing.emptied_zone(self.state))

    def test_only_a_second_look_counts_because_the_command_goes_on_between_two_reads(self):
        reads = []

        def read(path):
            reads.append(path)
            return dict(GONE if path == "/dev/md/z2" and len(reads) <= 3 else WHOLE, real_dev=path)
        self.read_md_state.side_effect = read
        self.assertEqual(self.running("add")["action"], "add_in_progress")
        self.assertEqual(len(reads), 6)
        reads.clear()
        self.assertEqual(self.running("removal")["action"], "removal_in_progress")

    def test_a_command_that_ends_while_status_reads_did_not_stop_halfway(self):
        self.begin("add")
        lock = ops.pool_lock(self.directory, POOL)
        lock.__enter__()
        load = ops._load_operational_state

        def loaded_and_then_it_ends(*args, **kwargs):
            state = load(*args, **kwargs)
            lock.__exit__(None, None, None)
            return state
        with patch.object(ops, "_load_operational_state", side_effect=loaded_and_then_it_ends):
            view = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)
        self.assertTrue(view["add_in_progress"])

    def looks(self, bad, held=True):
        """status while the partition tables disagree with the saved state at the first `bad` looks: its answer, or the error, and the looks."""
        self.begin("relayout")
        self.refresh_device_paths.reset_mock()
        self.refresh_device_paths.side_effect = [ops.TranscendSysError("incomplete or conflicting partition identities for d3")] * bad + [None]
        with patch.object(ops.time, "sleep") as pause, ops.pool_lock(self.directory, POOL) if held else nullcontext():
            try:
                said = ops.cmd_status(pool=POOL, state_dir=self.directory, loop_only=True)["relayout_in_progress"]
            except ops.TranscendSysError as error:
                said = str(error)
        looks = self.refresh_device_paths.call_count
        self.assertEqual([call.args for call in pause.call_args_list], [(1,)] * (looks - 1))
        return said, looks

    def test_a_table_that_a_command_is_changing_is_looked_at_again(self):
        error = "incomplete or conflicting partition identities for d3"
        self.assertEqual(self.looks(0), (True, 1))
        self.assertEqual(self.looks(1), (True, 2))
        self.assertEqual(self.looks(9), (True, 10))
        self.assertEqual(self.looks(99), (error, 10), "it does not wait for ever")
        self.assertEqual(self.looks(1, held=False), (error, 1), "no command is at work: that is how the disks are")

    def test_a_command_that_begins_or_ends_during_a_look_explains_the_table_too(self):
        for before, after in ((True, False), (False, True)):
            with self.subTest(before=before, after=after), patch.object(ops, "_pool_operation_active", side_effect=[before, after, False, False]):
                self.assertEqual(self.looks(1, held=False), (False, 2))
        with patch.object(ops, "_pool_operation_active", return_value=None):
            self.assertEqual(self.looks(1, held=False)[1], 1, "nobody can tell whether one is at work")

    def test_a_command_with_no_record_yet_changes_nothing(self):
        self.begin(None)
        with ops.pool_lock(self.directory, POOL):
            view = self.monitor()
        self.assertEqual((view["action"], [view.get(f"{work}_in_progress") for work in WORKS]), ("none", [None] * 5))

    def test_monitor_does_not_wait_with_its_repair_for_a_command_that_has_no_record(self):
        """reprotect by hand can take hours. Until it has ended, no other health check would run: no alert, and no word of a drive that drops out."""
        for arrays, journal, action in (({1: BUILT}, None, "alert_only"), ({1: GONE}, {"zone_idx": 1, "phase": "clear"}, "command_in_progress"),
                                        ({1: GONE, 2: BUILT}, {"zone_idx": 1, "phase": "clear"}, "alert_only")):
            with self.subTest(action=action, journal=journal):
                state = self.begin(None)
                ops.save_state(self.directory, POOL, {**state, **({"pending_reprotect": journal} if journal else {})})
                self.arrays = arrays
                with ops.pool_lock(self.directory, POOL):
                    view = self.monitor()
                self.assertEqual((view["action"], view["auto_reprotect_error"]),
                                 (action, "Another command is at work on the pool. The repair can start when it has ended"))
                self.assertEqual(self.monitor()["auto_reprotect_error"], "Pool still has degraded or missing zones after reprotection", "it repairs when none is")

    def test_a_pool_that_a_command_is_about_to_mount_is_no_alert(self):
        """assemble starts the arrays first, one after the other. A pool that is not mounted is one when no command is at work."""
        self.is_mounted.return_value = False
        for work, arrays in ((None, {}), (None, {1: GONE, 2: GONE}), (None, {1: BUILT}), ("add", {1: GONE, 2: GONE})):
            self.arrays = arrays
            self.begin(work)
            with self.subTest(work=work, arrays=len(arrays)):
                with ops.pool_lock(self.directory, POOL):
                    self.assertEqual(self.monitor()["action"], "command_in_progress")
                self.assertEqual(self.monitor()["action"], "alert_only")
                with patch.object(ops, "_pool_operation_active", return_value=None):
                    self.assertEqual(self.monitor()["action"], "alert_only", "nobody can tell")

    def test_a_command_that_ended_before_the_look_at_the_mount_counts_as_at_work(self):
        self.is_mounted.return_value = False
        self.begin(None)
        with patch.object(ops, "_pool_operation_active", side_effect=[True, False]):
            self.assertEqual(self.monitor()["action"], "command_in_progress")


class TextTests(RunningCase):
    def test_the_status_line_says_how_far_the_command_is(self):
        for work, lead in (("add", "The add of /dev/loop9 (as d4) has finished 1 of 3 zone steps."),
                           ("replace", "The replace of d3 by /dev/loop9 (as d4) has finished 1 of 3 zone steps."),
                           ("relayout", "The split of zone 1 into zones 3, 4 is in phase planned, with 0 of 2 pieces finished."),
                           ("removal", "Removal of d3 is pending."), ("conversion", "Conversion to ddr: 0 of 3 zones have the new redundancy.")):
            with self.subTest(work=work):
                self.begin(work)
                with ops.pool_lock(self.directory, POOL):
                    self.assertIn(f"  {lead} {HOLDS}\n", self.run_cli("status")[1])
                self.assertNotIn(HOLDS, self.run_cli("status")[1])


if __name__ == "__main__":
    unittest.main()
