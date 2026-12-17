"""Strict reconciliation must see every mounted Btrfs device, including on older tools."""
from contextlib import ExitStack
import errno
import builtins
import io
import os
from pathlib import Path
import stat
import struct
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import transcend_sys as storage

FSID = "0942e93d-63ed-4491-ae44-fbab93f7057e"
HEADER = f"Label: 'trtest_s2'  uuid: {FSID}\n\tTotal devices 2 FS bytes used 144.00KiB\n"
FIRST = "\tdevid    1 size 256.00MiB used 104.00MiB path /dev/md101\n"
SECOND = "\tdevid    4 size 256.00MiB used 104.00MiB path /dev/md104\n"


class BtrfsDeviceRosterTests(TestCase):
    def setUp(self):
        self.kernel = BtrfsIoctlRosterTests()
        self.kernel.setUp()
        self.addCleanup(self.kernel.doCleanups)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(storage, "BTRFS_SYSFS", self.root))
        self.cmd = patches.enter_context(patch.object(storage, "run_cmd"))
        self.cmd.side_effect = lambda args, *, check: (
            self.kernel.blkid(args, check=check) if args[0] == "blkid" else self.cmd.return_value)
        for devid in ("1", "4"):
            target = self.root / FSID / "devinfo" / devid
            target.mkdir(parents=True)
            (target / "missing").write_text("0\n")

    def listed(self, text, *, strict=True, stderr=""):
        self.cmd.return_value = CompletedProcess([], 0, text, stderr)
        return storage.btrfs_device_list("/mnt/test", strict=strict)

    def test_pending_clear_stops_before_writes_if_an_older_listing_omits_the_owner(self):
        import transcend_partial_clear as partial
        import transcend_remove_resume as removal
        from unittest.mock import Mock

        zone = {"zone_idx": 1, "md_path": "/dev/md104"}
        other = {"zone_idx": 0, "md_path": "/dev/md101"}
        pending = {"zone_idx": 1, "phase": "clear", "fsid": FSID, "remaining": {"0": 1}}
        state = {"zones": [other, zone], "pending_remove": pending, "mountpoint": "/mnt/test"}
        self.cmd.return_value = CompletedProcess([], 0, HEADER + FIRST, "")
        save = Mock()
        with patch.object(removal, "_mounted_fsid", return_value=FSID), patch.object(partial, "release") as release:
            with self.assertRaisesRegex(storage.TranscendSysError, "count|roster"):
                removal.process_zone(state, zone, Mock(), save)
            release.assert_not_called()
        save.assert_not_called()
        self.assertEqual(pending["phase"], "clear")

    def test_complete_with_nonconsecutive_device_ids(self):
        self.assertEqual(self.listed(HEADER + FIRST + SECOND), [(1, "/dev/md101"), (4, "/dev/md104")])
        self.cmd.assert_any_call(["btrfs", "filesystem", "show", "/mnt/test"], check=True)
        self.assertEqual(self.kernel.info_calls, 2)

    def test_real_older_summary_and_newer_missing_row(self):
        for ending in ("\t*** Some devices missing\n", "\tdevid    4 size 0 used 0 path  MISSING\n"):
            with self.subTest(ending=ending):
                with self.assertRaises(storage.TranscendSysError):
                    self.listed(HEADER + FIRST + ending)
                self.assertEqual(self.listed(HEADER + FIRST + ending, strict=False), [(1, "/dev/md101")])

    def test_truncation_count_and_duplicate_rows(self):
        for text in (HEADER + FIRST, FIRST + SECOND, HEADER + HEADER + FIRST + SECOND,
                     HEADER + FIRST + FIRST, HEADER + FIRST + SECOND.replace("md104", "md101"),
                     HEADER + FIRST + SECOND.replace("/dev/md104", "unknown"), HEADER + FIRST + SECOND + "devid ?"):
            with self.subTest(text=text), self.assertRaises(storage.TranscendSysError):
                self.listed(text)

    def test_self_consistent_display_requires_exact_kernel_ids(self):
        with self.assertRaises(storage.TranscendSysError):
            self.listed(HEADER.replace("devices 2", "devices 1") + FIRST)
        with self.assertRaisesRegex(storage.TranscendSysError, "registered device IDs"):
            self.listed(HEADER + FIRST + SECOND.replace("devid    4", "devid    5"))

    def test_no_per_devid_attribute_is_opened_even_when_missing_or_unreadable(self):
        devinfo = self.root / FSID / "devinfo"
        attribute = devinfo / "4/missing"
        attempted = []
        def guard(opener):
            def checked(path, *args, **kwargs):
                if not isinstance(path, int) and Path(path).is_relative_to(devinfo):
                    attempted.append(path)
                    raise AssertionError(f"strict roster opened a per-device attribute: {path}")
                return opener(path, *args, **kwargs)
            return checked
        for value in ("1", "invalid", None):
            if value is None:
                attribute.unlink()
            else:
                attribute.write_text(value)
            with (self.subTest(value=value), patch.object(io, "open", guard(io.open)),
                  patch.object(builtins, "open", guard(builtins.open)),
                  patch.object(storage.os, "open", guard(storage.os.open))):
                self.assertEqual(self.listed(HEADER + FIRST + SECOND), self.kernel.devices)
        self.assertEqual(attempted, [])
        self.assertEqual(self.kernel.info_calls, 6)

    def test_missing_warning_even_if_paths_and_counts_appear_complete(self):
        with self.assertRaisesRegex(storage.TranscendSysError, "missing registered"):
            self.listed(HEADER + FIRST + SECOND, stderr="*** Some devices missing\n")

    def test_masked_directories_still_require_mounted_ioctl_and_unreadable_ones_refuse(self):
        listing = HEADER + FIRST + SECOND
        with patch.object(Path, "iterdir", side_effect=FileNotFoundError(errno.ENOENT, "absent")):
            self.assertEqual(self.listed(listing), self.kernel.devices)
            self.assertEqual(self.kernel.info_calls, 2)
            self.kernel.first = (4, 3, UUID(FSID).bytes)
            with self.assertRaisesRegex(storage.TranscendSysError, "registered filesystem"):
                self.listed(listing)
        for error in (PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "I/O error")):
            with patch.object(Path, "iterdir", side_effect=error), self.assertRaises(storage.TranscendSysError):
                self.listed(listing)
        with patch.object(Path, "iterdir", return_value=iter(())), self.assertRaises(storage.TranscendSysError):
            self.listed(listing)


class BtrfsIoctlRosterTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.set_roster(FSID, [(1, "/dev/md101"), (4, "/dev/md104")])
        self.missing = set()
        self.last = None
        self.info_calls = 0
        self.os = stack.enter_context(patch.object(storage, "os", wraps=os))
        self.os.open.return_value = 8
        self.os.close.return_value = None
        self.os.path = os.path
        self.os.fsdecode = os.fsdecode
        self.os.stat.side_effect = self.block_stat
        stack.enter_context(patch.object(storage.fcntl, "ioctl", side_effect=self.ioctl))
        stack.enter_context(patch.object(storage, "run_cmd", side_effect=self.blkid))

    def set_roster(self, fsid, devices):
        self.devices = list(devices)
        self.first = (max((i for i, _ in devices), default=0), len(devices), UUID(fsid).bytes)
        self.rows = {i: (i, UUID(int=i).bytes, path) for i, path in devices}
        self.nodes = {path: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=i) for i, path in devices}
        self.uuids = {path: str(UUID(int=i)) for i, path in devices}

    def block_stat(self, path):
        if path not in self.nodes:
            raise FileNotFoundError(errno.ENOENT, "unregistered fixture block device", path)
        return self.nodes[path]

    def ioctl(self, fd, request, data):
        self.assertEqual(fd, 8)
        if request == 0x8400941F:
            info = self.last if self.info_calls and self.last else self.first
            struct.pack_into("=QQ16s", data, 0, *info)
            self.info_calls += 1
            return 0
        self.assertEqual(request, 0xD000941E)
        devid = struct.unpack_from("=Q", data)[0]
        if devid not in self.rows:
            raise OSError(errno.ENODEV, "unregistered fixture devid")
        got, uuid, path = self.rows[devid]
        if devid in self.missing:
            path = ""
        struct.pack_into("=Q16s", data, 0, got, uuid)
        data[3072:3072+len(path)] = path.encode()
        return 0

    def blkid(self, args, *, check):
        self.assertTrue(check)
        self.assertEqual(args[:-1], ["blkid", "-p", "-s", "UUID_SUB", "-o", "value"])
        return CompletedProcess(args, 0, self.uuids[args[-1]] + "\n", "")

    def verify(self):
        storage._btrfs_ioctl_roster("/mnt/test", FSID, self.devices)

    def test_nonconsecutive_devids_and_alternate_names_for_same_node(self):
        self.rows[4] = (4, UUID(int=4).bytes, "/dev/md/alias")
        self.nodes["/dev/md/alias"] = self.nodes["/dev/md104"]
        self.verify()
        self.os.close.assert_called_once_with(8)

    def test_hidden_devid_or_mismatching_fsid(self):
        for info in ((4, 3, UUID(FSID).bytes), (5, 2, UUID(FSID).bytes), (4, 2, bytes(16))):
            with self.subTest(info=info), self.assertRaisesRegex(storage.TranscendSysError, "registered filesystem"):
                self.first = info
                self.verify()

    def test_missing_or_different_devid_and_block_nodes(self):
        for row in ((4, UUID(int=4).bytes, ""), (3, UUID(int=4).bytes, "/dev/md104"),
                    (4, UUID(int=4).bytes, "/dev/md101"), (4, bytes(16), "/dev/md104")):
            with self.subTest(row=row), self.assertRaises(storage.TranscendSysError):
                self.rows[4] = row
                self.verify()

    def test_stale_or_duplicate_on_disk_device_identity(self):
        self.uuids["/dev/md104"] = str(UUID(int=1))
        with self.assertRaisesRegex(storage.TranscendSysError, "on-disk device UUID"):
            self.verify()
        self.rows[4] = (4, UUID(int=1).bytes, "/dev/md104")
        with self.assertRaisesRegex(storage.TranscendSysError, "repeats"):
            self.verify()

    def test_lingering_missing_sysfs_id_requires_kernel_disowning_it(self):
        with TemporaryDirectory() as tmp, patch.object(storage, "BTRFS_SYSFS", Path(tmp)):
            for devid, flag in ((1, "0"), (4, "0"), (7, "1")):
                entry = Path(tmp, FSID, "devinfo", str(devid))
                entry.mkdir(parents=True)
                (entry / "missing").write_text(flag)
            checked = []
            def ioctl(fd, request, data):
                if request == storage.BTRFS_IOC_DEV_INFO and struct.unpack_from("=Q", data)[0] == 7:
                    checked.append(7)
                    if code:
                        raise OSError(code, "device probe")
                    return 0
                return self.ioctl(fd, request, data)
            with patch.object(storage.fcntl, "ioctl", side_effect=ioctl):
                code = errno.ENODEV
                storage.verify_btrfs_kernel_roster("/mnt/test", FSID, self.devices)
                self.assertEqual(checked, [7])
                code = 0
                with self.assertRaisesRegex(storage.TranscendSysError, "still registered"):
                    storage.verify_btrfs_kernel_roster("/mnt/test", FSID, self.devices)
                code = errno.EIO
                with self.assertRaisesRegex(storage.TranscendSysError, "cannot verify"):
                    storage.verify_btrfs_kernel_roster("/mnt/test", FSID, self.devices)
                code = errno.ENODEV
                self.first = (7, 3, UUID(FSID).bytes)
                with self.assertRaisesRegex(storage.TranscendSysError, "registered filesystem"):
                    storage.verify_btrfs_kernel_roster("/mnt/test", FSID, self.devices)

    def test_ioctl_roster_must_stay_stable(self):
        self.last = (5, 3, UUID(FSID).bytes)
        with self.assertRaisesRegex(storage.TranscendSysError, "changed during"):
            self.verify()

    def test_failed_device_ioctl_cannot_verify_an_absent_directory(self):
        self.os.open.return_value = 8
        def fail_device(fd, request, data):
            if request == storage.BTRFS_IOC_DEV_INFO:
                raise OSError(errno.ENODEV, "registered device disappeared")
            return self.ioctl(fd, request, data)
        with patch.object(Path, "iterdir", side_effect=FileNotFoundError(errno.ENOENT, "absent")):
            with patch.object(storage.fcntl, "ioctl", side_effect=fail_device):
                with self.assertRaisesRegex(storage.TranscendSysError, "cannot verify"):
                    storage.verify_btrfs_kernel_roster("/mnt/test", FSID, self.devices)
        self.os.close.assert_called_once_with(8)


def mounted_kernel(test, fsid, devices):
    """Give a storage scenario a mounted kernel roster independent of its displayed rows."""
    fixture = BtrfsIoctlRosterTests()
    fixture.setUp()
    test.addCleanup(fixture.doCleanups)
    fixture.set_roster(fsid, devices)
    return fixture
