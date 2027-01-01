"""An array that a boot left read-only until the first write (transcend_sys.wake_array).

Debian's mdadm package sets start_ro=1 for md (/etc/modprobe.d/mdadm.conf). An assembled array then waits for the first write
(array_state read-auto), sync_action says idle, and neither a resync nor the rebuild of a member begins. Seen on Debian 13 on
2026-12-17: a replace that a power cut had stopped in the middle of an exchange could not be continued after the boot, because
the exchange stood still and looked finished ("did not become an active member of zone 0").

md also says idle for a moment before it begins with a slice that it was given (transcend_sys.wait_md_idle). Seen on 2026-12-26: a replace took that for
the end, and tried to begin the exchange that md had just begun ("is active and cannot be a replacement")."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_half_removed as half
import transcend_ops as ops
import transcend_sys as system
from transcend_sys import TranscendSysError


class Md9(unittest.TestCase):
    """md9 in a sysfs tree on disk. md begins `late` polls after it was woken, and works for three more."""

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.md, self.calls, self.slept, self.late, self.woken = Path(scratch.name) / "md9" / "md", [], 0, 2, None
        self.md.mkdir(parents=True)
        self.put(array_state="read-auto", sync_action="idle", resync_start="none", reshape_position="none", degraded="0")
        for name, slot, state in (("sda1", "0", "in_sync"), ("sdb1", "1", "in_sync"), ("sdc1", "0", "spare,replacement")):
            self.member(name, slot, state)
        for where, name, value in ((system, "MD_SYSFS", Path(scratch.name)), (system, "run_cmd", self.command), (system.time, "sleep", self.sleep),
                                   (system.time, "monotonic", lambda: float(self.slept))):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, **values):
        for name, value in values.items():
            (self.md / name).write_text(value + "\n")

    def member(self, name, slot, state):
        (self.md / f"dev-{name}").mkdir(exist_ok=True)
        (self.md / f"dev-{name}" / "slot").write_text(slot + "\n")
        (self.md / f"dev-{name}" / "state").write_text(state + "\n")

    def command(self, argv, check=True, **_):
        self.calls.append((" ".join(argv), check))
        self.put(array_state="clean")
        self.woken = self.slept

    def sleep(self, _seconds):
        self.slept += 1
        self.assertLess(self.slept, 500, "it waits for ever")
        if self.woken is None or self.late is None:
            return
        at = self.slept - self.woken
        if at == self.late:
            self.put(sync_action="recover")
        elif at == self.late + 3:
            self.put(sync_action="idle", resync_start="none")
            self.member("sdc1", "0", "in_sync")


class KeptArrayTests(Md9):
    def test_the_wait_wakes_the_array_and_ends_when_the_member_is_built(self):
        for late in (0, 1, 5):
            with self.subTest(late=late):
                self.setUp()
                self.late = late
                if not late:
                    self.late, self.slept = 1, 0
                    self.put(sync_action="recover")
                system.wait_md_idle("/dev/md9")
                self.assertEqual(self.calls, [("mdadm --readwrite /dev/md9", False)])
                self.assertEqual((self.md / "dev-sdc1" / "state").read_text().strip(), "in_sync")

    def test_it_returns_as_soon_as_md_has_begun(self):
        system.wake_array("/dev/md9")
        self.assertEqual((self.slept, (self.md / "sync_action").read_text().strip()), (2, "recover"))

    def test_a_resync_that_waits_is_work_too(self):
        self.member("sdc1", "none", "spare")
        self.put(resync_start="4096")
        system.wait_md_idle("/dev/md9")
        self.assertEqual(((self.md / "resync_start").read_text().strip(), self.slept >= 5), ("none", True))

    def test_without_work_it_does_not_wait(self):
        for slot, state in (("none", "spare"), ("0", "faulty"), ("2", "in_sync")):
            with self.subTest(state=state):
                self.setUp()
                self.member("sdc1", slot, state)
                system.wake_array("/dev/md9")
                self.assertEqual((len(self.calls), self.slept), (1, 0))

    def test_an_array_that_is_in_use_is_left_alone(self):
        for state in ("clean", "active", "active-idle", "inactive", "readonly", "broken"):
            with self.subTest(state=state):
                self.put(array_state=state)
                system.wake_array("/dev/md9")
                self.assertEqual((self.calls, self.slept), ([], 0))

    def test_it_gives_md_ten_seconds_to_begin(self):
        self.late = None
        system.wake_array("/dev/md9")
        self.assertEqual((self.slept, system.MD_WAKE_POLLS * system.MD_POLL_S), (40, 10.0))

    def test_an_array_that_is_not_there_is_no_error(self):
        system.wake_array("/dev/md8")
        (self.md / "dev-sdc1" / "state").unlink()
        system.wake_array("/dev/md9")
        self.assertEqual(len(self.calls), 1)


class BeginTests(Md9):
    """The array was in use all the time. A slice was added to it, and md begins with that `late` polls later."""

    def setUp(self):
        super().setUp()
        self.put(array_state="active")
        self.member("sdc1", "none", "spare")
        self.woken = 0

    def filled(self):
        return (self.md / "dev-sdc1" / "state").read_text().strip() == "in_sync"

    def test_md_begins_a_moment_later(self):
        for name, slot, state, values in (("a member is missing", "none", "faulty", {"degraded": "1"}), ("a member is to be replaced", "1", "in_sync,want_replacement", {}),
                                          ("parity to compute", "1", "in_sync", {"resync_start": "0"})):
            for late in (1, 3, 9):
                with self.subTest(name, late=late):
                    self.setUp()
                    self.late = late
                    self.member("sdb1", slot, state)
                    self.put(**values)
                    system.wait_md_idle("/dev/md9")
                    self.assertEqual((self.filled(), self.calls), (True, []))
                    self.assertGreaterEqual(self.slept, late + 3)

    def test_md_has_nothing_to_do(self):
        for name, state, spare in (("whole, with a spare", "in_sync", ("none", "spare")), ("to be replaced, without a spare", "in_sync,want_replacement", ("none", "faulty")),
                                   ("it has been replaced", "faulty,want_replacement", ("none", "spare"))):
            with self.subTest(name):
                self.setUp()
                self.member("sdb1", "1", state)
                self.member("sdc1", *spare)
                system.wait_md_idle("/dev/md9")
                self.assertEqual(self.slept, 0)

    def test_a_member_is_missing_and_there_is_no_spare(self):
        self.put(degraded="1")
        self.member("sdc1", "none", "faulty")
        system.wait_md_idle("/dev/md9")
        self.assertEqual(self.slept, 0)

    def test_md_leaves_the_spare_alone(self):
        """It does so when it could not fill it once. The wait ends after ten seconds, and the caller finds the slice without its data."""
        self.late = None
        self.put(degraded="1")
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            self.slept += seconds
            self.assertLess(len(waits), 500, "it waits for ever")
        with mock.patch.object(system.time, "sleep", sleep):
            system.wait_md_idle("/dev/md9")
        self.assertEqual((self.slept, len(waits), self.filled()), (10.0, 40, False))

    def test_md_gets_its_time_again_for_the_next_slice(self):
        """Two members are missing, and md fills one spare after the other. It takes a moment before each."""
        self.late = None
        self.put(degraded="2")
        self.member("sdd1", "none", "spare")
        plan = {8: [("put", {"sync_action": "recover"})], 11: [("member", ("sdc1", "0", "in_sync")), ("put", {"sync_action": "idle", "degraded": "1"})],
                16: [("put", {"sync_action": "recover"})], 19: [("member", ("sdd1", "2", "in_sync")), ("put", {"sync_action": "idle", "degraded": "0"})]}

        def sleep(seconds):
            self.sleep(seconds)
            for how, values in plan.pop(self.slept, ()):
                self.put(**values) if how == "put" else self.member(*values)
        with mock.patch.object(system.time, "sleep", sleep):
            system.wait_md_idle("/dev/md9")
        self.assertEqual((plan, self.slept), ({}, 19))

    def test_a_member_leaves_just_then(self):
        real, reads = Path.read_text, []

        def read(path, *args, **kw):
            if path.name == "state" and not reads:
                reads.append(path)
                raise OSError(19, "No such device")
            return real(path, *args, **kw)
        with mock.patch.object(Path, "read_text", read):
            system.wait_md_idle("/dev/md9")
        self.assertEqual((len(reads), self.slept), (1, 1))


class AssembleTests(unittest.TestCase):
    """assemble wakes the arrays of a pool that it has mounted, so that a resync begins now and not at the next write."""

    def assemble(self, mounted):
        state, woken = {"pool": "trtestwake", "zones": [], "drives": [], "mountpoint": "/old"}, []
        with mock.patch.object(ops, "pool_lock", return_value=nullcontext()), mock.patch.object(ops, "run_cmd"), \
                mock.patch.object(ops, "refresh_device_paths"), mock.patch.object(ops, "_zone_candidates", return_value=[]), \
                mock.patch.object(ops, "load_state", return_value=state), mock.patch.object(ops, "cmd_status", return_value={}), \
                mock.patch.object(ops, "save_state", side_effect=lambda *_: woken.append("saved")), \
                mock.patch.object(ops, "_boot_devices", return_value=(["/dev/md7", "/dev/md8"], {})), \
                mock.patch.object(ops.rebuild_alias, "restore", return_value=[]), mock.patch.object(ops.retired, "replay_retired"), \
                mock.patch.object(half, "mount", side_effect=None if mounted else TranscendSysError("no mount"), return_value="fs"), \
                mock.patch.object(ops, "wake_array", side_effect=woken.append):
            try:
                ops.cmd_assemble(pool="trtestwake", mountpoint="/new", state_dir="/s", loop_only=True)
            except TranscendSysError as error:
                woken.append(str(error))
        return woken

    def test_every_array_of_the_mounted_pool_is_woken(self):
        self.assertEqual(self.assemble(True), ["/dev/md7", "/dev/md8", "saved"], "the saved state counts on it that md has written to all members")

    def test_nothing_is_woken_when_the_pool_is_not_mounted(self):
        self.assertEqual(self.assemble(False), ["no mount"])


if __name__ == "__main__":
    unittest.main()
