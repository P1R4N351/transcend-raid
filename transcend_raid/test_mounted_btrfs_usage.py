"""Mounted Btrfs space accounting used by removal, status and conversion."""
import struct
from contextlib import ExitStack
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import transcend_sys as storage


class MountedBtrfsUsageTests(TestCase):
    def setUp(self):
        self.fd = 7
        self.rows = [(1, 451936256, 434110464), (34, 8388608, 16384),
                     (36, 33554432, 589824), (1 << 49, 5767168, 0)]
        self.final_count = None
        self.stat = SimpleNamespace(f_blocks=147456, f_frsize=4096)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(storage.os, "open", return_value=self.fd))
        self.close = stack.enter_context(patch.object(storage.os, "close"))
        self.statvfs = stack.enter_context(patch.object(storage.os, "fstatvfs", return_value=self.stat))
        self.io = stack.enter_context(patch.object(storage.fcntl, "ioctl", side_effect=self.space_ioctl))
        self.cli = stack.enter_context(patch.object(storage, "run_cmd", side_effect=AssertionError("unexpected external usage")))

    def space_ioctl(self, fd, request, buffer):
        self.assertEqual((fd, request), (self.fd, 0xc0109414))
        slots = struct.unpack_from("=Q", buffer)[0]
        count = len(self.rows) if self.final_count is None or not slots else self.final_count
        struct.pack_into("=Q", buffer, 8, count)
        if slots:
            self.assertEqual(slots, len(self.rows))
            for i, row in enumerate(self.rows):
                struct.pack_into("=QQQ", buffer, 16 + i * 24, *row)
        return 0

    def test_measured_raw_usage_matches_btrfs_progs_after_filling_seventy_two_percent(self):
        self.assertEqual(storage.btrfs_usage("/pool"),
                         {"device_size_bytes": 603979776, "used_bytes": 435322880, "free_est_bytes": 85983232})
        self.close.assert_called_once_with(self.fd)
        self.cli.assert_not_called()

    def test_estimate_excludes_a_small_unallocatable_remainder(self):
        mib = 1 << 20
        self.rows = [(1, 32 * mib, 27 * mib), (2, 2 * mib, mib), (36, 2 * mib, mib)]
        for extra in (15, 16):
            with self.subTest(extra=extra):
                self.stat.f_blocks = (38 + extra) * mib // self.stat.f_frsize
                expected = (5 + (extra if extra == 16 else 0)) * mib
                self.assertEqual(storage.btrfs_usage("/pool")["free_est_bytes"], expected)

    def test_failed_or_changing_accounting_does_not_supply_headroom(self):
        with patch.object(self, "final_count", 1), self.assertRaisesRegex(storage.TranscendSysError, "changed"):
            storage.btrfs_usage("/pool")
        self.statvfs.side_effect = [self.stat, SimpleNamespace(f_blocks=1, f_frsize=4096)]
        with self.assertRaisesRegex(storage.TranscendSysError, "capacity changed"):
            storage.btrfs_usage("/pool")
        self.statvfs.side_effect = None
        self.io.side_effect = OSError("unavailable")
        with self.assertRaisesRegex(storage.TranscendSysError, "cannot obtain"):
            storage.btrfs_usage("/pool")
        self.cli.assert_not_called()

    def test_inconsistent_rows_refuse_before_the_external_formatter(self):
        for rows in ([], [(1, 10, 11)], [(1, 32, 5), (1, 32, 4)], [(1 << 49, 1024, 0)],
                     [(1, 700 << 20, 0)], [(1, 0, 0)] * 129):
            with self.subTest(rows=len(rows)), self.assertRaises(storage.TranscendSysError):
                self.rows = rows
                storage.btrfs_usage("/pool")
        self.cli.assert_not_called()

    def test_custom_btrfs_data_profile_retains_upstream_accounting(self):
        self.rows[0] = (17, 128 << 20, 64 << 20)
        self.cli.side_effect = None
        self.cli.return_value = CompletedProcess([], 0,
            "Overall:\n  Device size: 314572800\n  Used: 134217728\n  Free (estimated): 16777216 (min: 16777216)\n", "")
        self.assertEqual(storage.btrfs_usage("/pool"),
                         {"device_size_bytes": 314572800, "used_bytes": 134217728, "free_est_bytes": 16777216})
        self.cli.assert_called_once_with(["btrfs", "filesystem", "usage", "-b", "/pool"])
