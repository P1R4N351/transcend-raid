"""Regression tests for target validation and the installed service command lines."""
from contextlib import ExitStack
import errno
from pathlib import Path
import shlex
import stat
import unittest
from unittest import mock

import transcend_sys as storage
from transcendraid import _build_parser


class TargetValidationTests(unittest.TestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.dev = "/dev/testdisk"
        self.disk = {"path": self.dev, "type": "disk", "size": 8192}
        self.part = {"path": self.dev + "1", "type": "part"}
        self.disk["children"] = [self.part]
        self.mounts = set()
        patches.enter_context(mock.patch.object(storage, "_probe_lsblk", return_value=self.disk))
        patches.enter_context(mock.patch.object(storage, "_read_mounts", return_value=self.mounts))
        patches.enter_context(mock.patch("os.stat", return_value=mock.Mock(st_mode=stat.S_IFBLK)))
        self.claim = patches.enter_context(mock.patch("os.open", return_value=73))
        self.close = patches.enter_context(mock.patch("os.close"))

    def validate(self, force=True):
        return storage.validate_target_device(self.dev, loop_only=False, allow_wipe_signatures=force)

    def test_mounts_block_even_after_a_forceable_disk_signature(self):
        self.disk["fstype"] = "old-format"
        for node in (self.disk, self.part):
            with self.subTest(path=node["path"]):
                self.mounts.add(node["path"])
                with self.assertRaisesRegex(storage.TranscendSysError, "mounted"):
                    self.validate()
                self.mounts.clear()
        self.part["mountpoint"] = "[SWAP]"
        with self.assertRaisesRegex(storage.TranscendSysError, "mounted"):
            self.validate()
        self.claim.assert_not_called()

    def test_active_unmounted_stacked_device_blocks_force(self):
        self.part["fstype"] = "linux_raid_member"
        self.part["children"] = [{"type": "raid1", "path": "/dev/md/test"}]
        with self.assertRaisesRegex(storage.TranscendSysError, "active holder"):
            self.validate()
        self.claim.assert_not_called()

    def test_kernel_busy_even_when_topology_appears_idle(self):
        self.claim.side_effect = OSError(errno.EBUSY, "Device busy")
        with self.assertRaisesRegex(storage.TranscendSysError, "exclusively"):
            self.validate()
        self.close.assert_not_called()

    def test_offline_signature_requires_force(self):
        self.part["fstype"] = "linux_raid_member"
        with self.assertRaisesRegex(storage.TranscendSysError, "force-wipe"):
            self.validate(False)
        self.assertEqual(self.validate(), (self.dev, 8192, "testdisk"))
        self.claim.assert_called_once_with(self.dev, storage.os.O_RDONLY | storage.os.O_EXCL)
        self.close.assert_called_once_with(73)


class ServiceArgumentsTests(unittest.TestCase):
    def test_unit_arguments_parse_via_cli(self):
        for cmd in ("monitor", "scrub"):
            with self.subTest(cmd=cmd):
                unit = Path(__file__).parent / "systemd" / f"transcendraid-{cmd}@.service"
                line = next(s for s in unit.read_text().splitlines() if s.startswith("ExecStart="))
                argv = shlex.split(line.removeprefix("ExecStart=").replace("%i", "trtestsvc"))
                parsed = _build_parser().parse_args(argv[2:])
                self.assertEqual((parsed.cmd, parsed.pool, parsed.json), (cmd, "trtestsvc", True))


if __name__ == "__main__":
    unittest.main()
