"""A removed Btrfs devid can be assigned again while its old sysfs flag persists."""
import errno
import os
import stat
import struct
from contextlib import ExitStack
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import test_btrfs_missing_devices as fixture
import transcend_sys as storage


class ReusedBtrfsDevidTests(TestCase):
    def setUp(self):
        self.io = fixture.BtrfsIoctlRosterTests()
        self.io.setUp()
        self.addCleanup(self.io.doCleanups)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.sysfs = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.object(storage, "BTRFS_SYSFS", self.sysfs))
        self.fs = self.sysfs / fixture.FSID
        self.linked = self.fs / "devices"
        self.linked.mkdir(parents=True)
        self.display = fixture.HEADER + fixture.FIRST + fixture.SECOND
        self.stack.enter_context(patch.object(storage, "run_cmd", side_effect=self.command))
        for devid, path in self.io.devices:
            self.set_flag(devid, "1" if devid == 4 else "0")
            name = Path(path).name
            node = self.sysfs / "block" / name
            node.mkdir(parents=True)
            (node / "dev").write_text(f"9:{name[2:]}\n")
            (self.linked / name).symlink_to(node)
            self.io.nodes[path].st_rdev = os.makedev(9, int(name[2:]))
        self.new_uuid = UUID("e80c9453-cf4c-4fef-9d16-2a7095ee7cea")
        self.io.rows[4] = (4, self.new_uuid.bytes, "/dev/md104")
        self.io.uuids["/dev/md104"] = str(self.new_uuid)

    def set_flag(self, devid, flag):
        directory = self.fs / "devinfo" / str(devid)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "missing").write_text(flag + "\n")

    def command(self, args, *, check):
        if args == ["btrfs", "filesystem", "show", "/mnt/test"]:
            return CompletedProcess(args, 0, self.display, "")
        return self.io.blkid(args, check=check)

    def listed(self):
        return storage.btrfs_device_list("/mnt/test", strict=True)

    def test_reused_devid_with_new_present_device_and_stale_flag(self):
        self.assertEqual(self.listed(), self.io.devices)
        self.assertEqual(self.io.info_calls, 2)

    def test_live_link_rejects_non_block_path_before_querying_mounted_devices(self):
        self.io.nodes["/dev/md104"].st_mode = stat.S_IFREG | 0o600
        with self.assertRaisesRegex(storage.TranscendSysError, "missing registered block device"):
            self.listed()
        self.assertEqual(self.io.info_calls, 0)

    def test_live_links_reject_two_names_for_one_block_number_before_ioctl(self):
        self.io.nodes["/dev/md104"].st_rdev = self.io.nodes["/dev/md101"].st_rdev
        (self.linked / "md104" / "dev").write_text("9:101\n")
        with self.assertRaisesRegex(storage.TranscendSysError, "inconsistent live block links"):
            self.listed()
        self.assertEqual(self.io.info_calls, 0)

    def test_genuinely_missing_registered_member_cannot_look_reused(self):
        for path in ("", "/dev/md101"):
            with (self.subTest(path=path), patch.dict(self.io.rows, {4: (4, self.new_uuid.bytes, path)}),
                  self.assertRaises(storage.TranscendSysError)):
                self.listed()
        real_ioctl = self.io.ioctl
        def missing(fd, request, data):
            if request == storage.BTRFS_IOC_DEV_INFO and struct.unpack_from("=Q", data)[0] == 4:
                raise OSError(errno.ENODEV, "registered member absent")
            return real_ioctl(fd, request, data)
        with patch.object(storage.fcntl, "ioctl", side_effect=missing), self.assertRaises(storage.TranscendSysError):
            self.listed()

    def test_every_registered_member_requires_its_own_on_disk_subuuid(self):
        for disk_uuid in ("", str(UUID(int=4)), self.io.uuids["/dev/md101"]):
            with (self.subTest(disk_uuid=disk_uuid), patch.dict(self.io.uuids, {"/dev/md104": disk_uuid}),
                  self.assertRaises(storage.TranscendSysError)):
                self.listed()
        first_uuid = self.io.rows[1][1]
        with (patch.dict(self.io.rows, {4: (4, first_uuid, "/dev/md104")}),
              patch.dict(self.io.uuids, {"/dev/md104": str(UUID(bytes=first_uuid))}),
              self.assertRaises(storage.TranscendSysError)):
            self.listed()

    def test_count_fsid_or_registration_change_refuses_stale_flag_override(self):
        for info in ((4, 3, UUID(fixture.FSID).bytes), (4, 2, UUID(int=8).bytes)):
            with self.subTest(info=info), patch.object(self.io, "first", info), self.assertRaises(storage.TranscendSysError):
                self.listed()
        self.io.last = (5, 2, UUID(fixture.FSID).bytes)
        with self.assertRaises(storage.TranscendSysError):
            self.listed()

    def test_flags_do_not_authorize_a_registered_hidden_device(self):
        self.set_flag(7, "0")
        self.io.rows[7] = (7, UUID(int=7).bytes, "")
        for value in ("0", "1", "", "?"):
            self.set_flag(7, value)
            with self.subTest(flag=value), self.assertRaisesRegex(storage.TranscendSysError, "still registered"):
                self.listed()

    def test_noncanonical_devinfo_ids_refuse_before_use(self):
        for token in ("0", "01", "-1", "x", "+4"):
            entry = self.fs / "devinfo" / token
            entry.mkdir()
            try:
                with self.subTest(name=token), self.assertRaises(storage.TranscendSysError):
                    self.listed()
            finally:
                entry.rmdir()

    def test_live_directory_appearing_or_disappearing_during_ioctl_refuses(self):
        parked = self.fs / "masked-devices"
        for initially_present in (True, False):
            if not initially_present:
                self.linked.rename(parked)
            self.io.info_calls = 0
            def change_presence(fd, request, data):
                result = self.io.ioctl(fd, request, data)
                if request == storage.BTRFS_IOC_FS_INFO and self.io.info_calls == 2:
                    if initially_present:
                        self.linked.rename(parked)
                    else:
                        parked.rename(self.linked)
                return result
            try:
                with (self.subTest(initially_present=initially_present),
                      patch.object(storage.fcntl, "ioctl", side_effect=change_presence),
                      self.assertRaises(storage.TranscendSysError)):
                    self.listed()
                self.assertEqual(self.io.info_calls, 2)
            finally:
                if parked.exists():
                    parked.rename(self.linked)

    def test_hidden_devinfo_does_not_bypass_present_live_block_evidence(self):
        (self.fs / "devinfo").rename(self.fs / "masked-devinfo")
        self.assertEqual(self.listed(), self.io.devices)
        (self.linked / "md101").unlink()
        with self.assertRaises(storage.TranscendSysError):
            self.listed()

    def test_broken_live_device_link_is_not_a_masked_directory(self):
        (self.sysfs / "block" / "md104" / "dev").unlink()
        with self.assertRaises(storage.TranscendSysError):
            self.listed()

    def test_present_paths_require_exact_live_kernel_device_numbers(self):
        first = self.sysfs / "block" / "md101" / "dev"
        second = self.sysfs / "block" / "md104" / "dev"
        for number in ("9:111", "9:101", "", "9", "9:x", "9:104:1", "9:104\n9:104"):
            second.write_text(number + "\n")
            with self.subTest(number=number), self.assertRaises(storage.TranscendSysError):
                self.listed()
        second.write_text("9:104\n")
        first.unlink()
        with self.assertRaises(storage.TranscendSysError):
            self.listed()

    def test_omitted_or_extra_live_device_cannot_stand_in_for_a_reused_id(self):
        for name in ("md101", "md104"):
            member = self.linked / name
            target = member.readlink()
            member.unlink()
            with self.subTest(missing=name), self.assertRaises(storage.TranscendSysError):
                self.listed()
            member.symlink_to(target)
        for number in ("9:105", "9:104"):
            with self.subTest(number=number), TemporaryDirectory() as tmp:
                (Path(tmp) / "dev").write_text(number)
                extra = self.linked / "extra"
                extra.symlink_to(tmp)
                try:
                    with self.assertRaises(storage.TranscendSysError):
                        self.listed()
                finally:
                    extra.unlink()

    def test_live_device_set_cannot_change_during_the_kernel_ioctl(self):
        def remove_after_probe(fd, request, data):
            result = self.io.ioctl(fd, request, data)
            if request == storage.BTRFS_IOC_FS_INFO and self.io.info_calls == 2:
                (self.linked / "md104").unlink()
            return result
        with patch.object(storage.fcntl, "ioctl", side_effect=remove_after_probe), self.assertRaises(storage.TranscendSysError):
            self.listed()
        self.assertEqual(self.io.info_calls, 2)

    def test_individually_complete_device_sets_must_identify_the_same_nodes_across_ioctl(self):
        def renumber_after_probe(fd, request, data):
            result = self.io.ioctl(fd, request, data)
            if request == storage.BTRFS_IOC_FS_INFO and self.io.info_calls == 2:
                self.io.nodes["/dev/md104"].st_rdev = os.makedev(9, 118)
                (self.linked / "md104" / "dev").write_text("9:118\n")
            return result
        with patch.object(storage.fcntl, "ioctl", side_effect=renumber_after_probe):
            with self.assertRaisesRegex(storage.TranscendSysError, "changed during"):
                self.listed()
        self.assertEqual(self.io.info_calls, 2)

    def test_reuse_and_removed_id_can_coexist_only_after_mounted_ioctl_disowns_the_extra(self):
        self.set_flag(7, "1")
        def removed_member(fd, request, data):
            if request == storage.BTRFS_IOC_DEV_INFO and struct.unpack_from("=Q", data)[0] == 7:
                observed.append(7)
                if error is not None:
                    raise OSError(error, "probe extra device")
                return 0
            return self.io.ioctl(fd, request, data)
        for error in (errno.ENODEV, None, errno.EIO):
            observed = []
            with self.subTest(error=error), patch.object(storage.fcntl, "ioctl", side_effect=removed_member):
                if error == errno.ENODEV:
                    self.assertEqual(self.listed(), self.io.devices)
                else:
                    with self.assertRaises(storage.TranscendSysError):
                        self.listed()
                self.assertEqual(observed, [7])
