#!/usr/bin/env python3
"""init and assemble start a pool's timers, destroy stops them, and destroy's text output names the outcome."""
import ast
import contextlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import transcend_timers as timers
import transcendraid as cli
from transcend_ops import DEFAULT_STATE_DIR
from transcend_sys import TranscendSysError

TIMERS = ["transcendraid-monitor@tank.timer", "transcendraid-scrub@tank.timer"]
SERVICES = "transcendraid-*@tank.service"
STOP_STEPS = [
    ["systemctl", "disable", "--now", *TIMERS],
    ["systemctl", "stop", SERVICES],
    ["systemctl", "reset-failed", SERVICES],
]
STARTED = {"action": "started", "units": TIMERS}
STOPPED = {"action": "stopped", "units": TIMERS}


class FakeSystemctl:
    """Record each systemctl argv; answer with the given exit codes in turn, or raise."""

    def __init__(self, codes=(), raises=None):
        self.calls = []
        self.codes = list(codes)
        self.raises = raises

    def __call__(self, argv, *, check=True, timeout=None):
        assert check is False and timeout, "systemctl runs unchecked and with a deadline"
        self.calls.append(list(argv))
        if self.raises is not None:
            raise self.raises
        code = self.codes.pop(0) if self.codes else 0
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="Unit not found.\nSee system logs for details.\n" if code else "")


class TimerTestBase(unittest.TestCase):
    """A state directory that the timers use, and a running systemd."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.state_dir = os.path.join(self.root, "state")
        self.run_dir = os.path.join(self.root, "run-systemd")
        os.makedirs(self.state_dir)
        os.makedirs(self.run_dir)
        for patcher in (patch.dict(os.environ, {timers.TIMER_STATE_DIR_ENV: self.state_dir}),
                        patch.object(timers, "SYSTEMD_RUN_DIR", self.run_dir)):
            patcher.start()
            self.addCleanup(patcher.stop)


class TimerActionTests(TimerTestBase):
    def test_start_starts_both_timers_without_blocking(self):
        run = FakeSystemctl()
        res = timers.start_pool_timers("tank", self.state_dir, False, run=run)
        self.assertEqual(run.calls, [["systemctl", "start", "--no-block", *TIMERS]])
        self.assertEqual(res, STARTED)

    def test_stop_disables_the_timers_then_ends_and_clears_their_services(self):
        run = FakeSystemctl()
        res = timers.stop_pool_timers("tank", self.state_dir, False, run=run)
        self.assertEqual(run.calls, STOP_STEPS)
        self.assertEqual(res, STOPPED)

    def test_the_first_failing_step_ends_the_sequence_and_is_reported(self):
        for codes in ([1], [0, 1], [0, 0, 5]):
            with self.subTest(codes=codes):
                run = FakeSystemctl(codes)
                res = timers.stop_pool_timers("tank", self.state_dir, False, run=run)
                self.assertEqual(run.calls, STOP_STEPS[:len(codes)])
                self.assertEqual(res["action"], "failed")
                want = f"{' '.join(STOP_STEPS[len(codes) - 1])} exited {codes[-1]}: Unit not found."
                self.assertEqual(res["error"], want)

    def test_a_failed_start_is_reported(self):
        res = timers.start_pool_timers("tank", self.state_dir, False, run=FakeSystemctl([5]))
        self.assertEqual(res["action"], "failed")
        self.assertTrue(res["error"].endswith("exited 5: Unit not found."), res["error"])

    def test_a_systemctl_that_cannot_run_is_reported_not_raised(self):
        for exc in (TranscendSysError("timed out after 120s"), FileNotFoundError(2, "No such file", "systemctl")):
            for action in (timers.start_pool_timers, timers.stop_pool_timers):
                with self.subTest(exc=type(exc).__name__, action=action.__name__):
                    res = action("tank", self.state_dir, False, run=FakeSystemctl(raises=exc))
                    self.assertEqual(res["action"], "failed")
                    self.assertIn(str(exc), res["error"])


class TimerSkipTests(TimerTestBase):
    def assert_left_alone(self, state_dir, loop_only, reason):
        for action in (timers.start_pool_timers, timers.stop_pool_timers):
            run = FakeSystemctl()
            res = action("tank", state_dir, loop_only, run=run)
            self.assertEqual(run.calls, [])
            self.assertEqual(res["action"], "skipped")
            self.assertIn(reason, res["reason"])

    def test_loop_only_pools_are_left_alone(self):
        self.assert_left_alone(self.state_dir, True, "loop-only test pool")

    def test_nothing_is_done_when_systemd_is_not_running(self):
        os.rmdir(self.run_dir)
        self.assert_left_alone(self.state_dir, False, "systemd is not running")

    def test_a_pool_in_another_directory_leaves_the_timers_alone(self):
        other = os.path.join(self.root, "other")
        os.makedirs(other)
        self.assert_left_alone(other, False, f"the timers check the pools in {self.state_dir}")

    def test_the_same_directory_through_a_link_counts(self):
        link = os.path.join(self.root, "link")
        os.symlink(self.state_dir, link)
        self.assertEqual(timers.start_pool_timers("tank", link, False, run=FakeSystemctl()), STARTED)

    def test_without_the_variable_the_timers_use_the_default_directory(self):
        with patch.dict(os.environ):
            del os.environ[timers.TIMER_STATE_DIR_ENV]
            self.assertEqual(timers.timers_state_dir(), DEFAULT_STATE_DIR)
            self.assertIsNone(timers.skip_reason(DEFAULT_STATE_DIR, False))
            self.assertIn(DEFAULT_STATE_DIR, timers.skip_reason(self.state_dir, False))


class CommandLineTests(unittest.TestCase):
    DESTROYED = {"pool": "tank", "destroyed": True, "mountpoint": "/mnt/tank",
                 "released_drives": ["d0", "d1"], "skipped_drives": ["d2"]}

    def run_cli(self, argv, command, **command_kw):
        """Run main() with the command and both timer actions replaced; return code, stdout, stderr, the actions."""
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, command, **command_kw), \
                patch.object(cli, "start_pool_timers", return_value=STARTED) as start, \
                patch.object(cli, "stop_pool_timers", return_value=STOPPED) as stop, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), start, stop

    def test_init_and_assemble_start_the_timers_and_destroy_stops_them(self):
        cases = (
            (["init", "--pool", "tank", "--mountpoint", "/mnt/tank", "--redundancy", "sdr", "--devices", "/dev/x",
              "/dev/y"], "cmd_init", True),
            (["assemble", "--pool", "tank", "--mountpoint", "/mnt/tank", "--without-missing"], "cmd_assemble", True),
            (["destroy", "--pool", "tank", "--yes"], "cmd_destroy", False),
        )
        for args, command, starts in cases:
            with self.subTest(command=command):
                code, out, _err, start, stop = self.run_cli(["--json", "--state-dir", "/srv/state", *args], command,
                                                            return_value={"pool": "tank"})
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["timers"], STARTED if starts else STOPPED)
                (start if starts else stop).assert_called_once_with("tank", "/srv/state", False)
                (stop if starts else start).assert_not_called()

    def test_other_commands_and_failed_commands_leave_the_timers_alone(self):
        code, out, _err, start, stop = self.run_cli(["--json", "status", "--pool", "tank"], "cmd_status",
                                                    return_value={"pool": "tank"})
        self.assertEqual((code, "timers" in json.loads(out)), (0, False))
        code, _out, err, start2, stop2 = self.run_cli(["destroy", "--pool", "tank", "--yes"], "cmd_destroy",
                                                      side_effect=TranscendSysError("umount: target is busy"))
        self.assertEqual(code, 2)
        self.assertIn("transcendraid error: umount: target is busy", err)
        for action in (start, stop, start2, stop2):
            action.assert_not_called()

    def test_text_destroy_names_the_outcome_and_warns_when_the_timers_were_not_stopped(self):
        failed = {"action": "failed", "units": TIMERS,
                  "error": "systemctl disable --now x exited 1: Unit file x does not exist."}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, "cmd_destroy", return_value=dict(self.DESTROYED)), \
                patch.object(cli, "stop_pool_timers", return_value=failed), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--state-dir", "/srv/state", "destroy", "--pool", "tank", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "TranscendRAID tank destroyed (was mounted at /mnt/tank)\n"
                                         "  Released: d0, d1\n  Not attached, partitions kept: d2\n")
        self.assertEqual(err.getvalue(), f"warning: {failed['error']}\n")

    def test_text_names_the_timers_or_why_they_were_left_alone(self):
        skipped = {"action": "skipped", "reason": "loop-only test pool", "units": TIMERS}
        for outcome, line in ((STOPPED, f"  Timers stopped: {', '.join(TIMERS)}\n"),
                              (skipped, "  Timers left alone: loop-only test pool\n")):
            out = io.StringIO()
            with self.subTest(action=outcome["action"]), contextlib.redirect_stdout(out):
                cli._print_timers({"timers": outcome})
            self.assertEqual(out.getvalue(), line)



def unguarded_tests(folder):
    """(file, test) for each test that gives main() one of these commands in a literal and replaces no timer action."""
    hits = []
    for path in sorted(folder.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        nodes = ast.walk(ast.parse(text)) if "main(" in text else ()
        for test in (node for node in nodes if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")):
            words = {leaf.value for call in ast.walk(test) if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "main"
                     for leaf in ast.walk(call) if isinstance(leaf, ast.Constant)}
            if words & {"init", "assemble", "destroy"} and "--loop-only" not in words:
                if "_pool_timers" not in ast.get_source_segment(text, test):
                    hits.append((path.name, test.name))
    return hits


class HostTests(unittest.TestCase):
    """Without a replacement, main(["assemble", ...]) in a test asks the systemd of the host that runs the tests."""

    def test_no_test_reaches_the_systemctl_of_the_host(self):
        self.assertEqual(unguarded_tests(pathlib.Path(__file__).resolve().parent), [])

    def test_the_search_finds_a_test_that_would(self):
        body = 'class T:\n    def test_it(self):\n        {}cli.main(["assemble", "--pool", "p"])\n'
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "test_bare.py").write_text(body.format(""), encoding="utf-8")
            pathlib.Path(tmp, "test_safe.py").write_text(body.format('patch.object(cli, "start_pool_timers"); '), encoding="utf-8")
            self.assertEqual(unguarded_tests(pathlib.Path(tmp)), [("test_bare.py", "test_it")])


if __name__ == "__main__":
    unittest.main()
