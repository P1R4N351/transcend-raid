"""An array that a boot left read-only until the first write (transcend_sys.wake_array).

Debian's mdadm package sets start_ro=1 for md (/etc/modprobe.d/mdadm.conf). An assembled array then waits for the first write
(array_state read-auto), sync_action says idle, and neither a resync nor the rebuild of a member begins. Seen on Debian 13 on
2026-12-17: a replace that a power cut had stopped in the middle of an exchange could not be continued after the boot, because
the exchange stood still and looked finished ("did not become an active member of zone 0")."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_half_removed as half
import transcend_ops as ops
import transcend_sys as system
from transcend_sys import TranscendSysError


class KeptArrayTests(unittest.TestCase):
    """md9 in a sysfs tree on disk. md begins `late` polls after it was woken, and works for three more."""

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.md, self.calls, self.slept, self.late, self.woken = Path(scratch.name) / "md9" / "md", [], 0, 2, None
        self.md.mkdir(parents=True)
        self.put(array_state="read-auto", sync_action="idle", resync_start="none", reshape_position="none")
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
        if self.woken is None or self.late is None:
            return
        at = self.slept - self.woken
        if at == self.late:
            self.put(sync_action="recover")
        elif at == self.late + 3:
            self.put(sync_action="idle", resync_start="none")
            self.member("sdc1", "0", "in_sync")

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
        self.assertEqual(self.assemble(True), ["saved", "/dev/md7", "/dev/md8"])

    def test_nothing_is_woken_when_the_pool_is_not_mounted(self):
        self.assertEqual(self.assemble(False), ["no mount"])


if __name__ == "__main__":
    unittest.main()
