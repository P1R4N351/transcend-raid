"""Regression tests for target validation and the installed service command lines."""
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
import unittest
from unittest import mock

import transcend_sys as storage
from transcendraid import _build_parser

MIB = 1024 * 1024
BLANK, NOISE = bytes(MIB), bytes(range(256)) * 4096


class TargetValidationTests(unittest.TestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.dev = "/dev/testdisk"
        self.disk = {"path": self.dev, "type": "disk", "size": 8192}
        self.part = {"path": self.dev + "1", "type": "part"}
        self.disk["children"] = [self.part]
        self.mounts = set()
        self.probe = storage._probe_lsblk
        patches.enter_context(mock.patch.object(storage, "_probe_lsblk", return_value=self.disk))
        patches.enter_context(mock.patch.object(storage, "_read_mounts", return_value=self.mounts))
        patches.enter_context(mock.patch("os.stat", return_value=mock.Mock(st_mode=stat.S_IFBLK)))
        self.claim = patches.enter_context(mock.patch("os.open", return_value=73))
        self.close = patches.enter_context(mock.patch("os.close"))
        self.on_disk, self.in_table, self.ends, self.looked_at = {}, {}, {}, []
        patches.enter_context(mock.patch.object(storage, "run_cmd", self.read))
        patches.enter_context(mock.patch.object(storage, "_ends", self.at_the_ends))

    def read(self, argv, check=True):
        """What wipefs and sfdisk read from the disk itself."""
        if argv[:-1] == ["sfdisk", "--json"]:
            self.assertFalse(check); rows = self.in_table.get(argv[-1])
            return mock.Mock(returncode=1, stdout="") if rows is None else mock.Mock(returncode=0, stdout=json.dumps({"partitiontable": {"partitions": rows}}))
        self.assertEqual(argv[:-1], ["wipefs", "--no-act", "--json", "--output", "TYPE,USAGE"])
        self.looked_at.append(argv[-1])
        found = self.on_disk.get(argv[-1], [])
        if isinstance(found, Exception):
            raise found
        return mock.Mock(stdout=json.dumps({"signatures": [{"type": kind, "usage": usage} for kind, usage in found]}))

    def at_the_ends(self, path):
        self.looked_at.append(f"the ends of {path}")
        return self.ends.get(path, (BLANK, BLANK))

    def refused(self, path, found):
        """Without consent, and nothing has touched the disk. With it, the disk is taken, and nobody looks at what is on it."""
        self.claim.reset_mock()
        with self.assertRaisesRegex(storage.TranscendSysError, f"^{path} carries signature '{found}'; pass --force-wipe if intended$"):
            self.validate(False)
        self.claim.assert_not_called()
        self.looked_at.clear()
        self.assertEqual(self.validate(), (self.dev, 8192, "testdisk"))
        self.assertEqual(self.looked_at, [])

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

    def test_contents_that_udev_does_not_name_require_force(self):
        """udev names nothing when it finds two kinds, or when the disk did not answer it. Then lsblk shows a disk full of files like an empty one."""
        for path in (self.dev, self.part["path"]):
            with self.subTest(path=path):
                self.on_disk = {path: [("zfs_member", "filesystem"), ("ext4", "filesystem"), ("zfs_member", "filesystem")]}
                self.claim.reset_mock()
                with self.assertRaisesRegex(storage.TranscendSysError, f"^{path} carries signature 'ext4, zfs_member'; pass --force-wipe if intended$"):
                    self.validate(False)
                self.claim.assert_not_called()
                self.looked_at.clear()
                self.assertEqual(self.validate(), (self.dev, 8192, "testdisk"))
                self.assertEqual(self.looked_at, [])

    def test_a_partition_table_alone_needs_no_force(self):
        """Neither one without partitions, nor one whose partitions Linux shows: each of these is looked at itself."""
        self.on_disk = {self.dev: [("gpt", "partition-table"), ("PMBR", "partition-table")], self.part["path"]: [("dos", "partition-table")]}
        self.in_table = {self.part["path"]: []}
        self.assertEqual(self.validate(False), (self.dev, 8192, "testdisk"))
        self.assertEqual(self.looked_at, [f"the ends of {self.dev}", self.dev, f"the ends of {self.part['path']}", self.part["path"]], "wipefs comes after Linux has forgotten the disk")

    def test_an_empty_disk_needs_no_force(self):
        """sfdisk ends with an error on a disk without a partition table. So it is not asked."""
        self.disk["children"] = []
        self.assertEqual(self.validate(False), (self.dev, 8192, "testdisk"))

    def test_partitions_that_linux_does_not_show_require_force(self):
        """A disk that was used in a USB case with sectors of 4096 bytes: with sectors of 512 bytes Linux finds no partition on it, and wipefs only the table's guard."""
        self.disk["children"] = []; self.on_disk = {self.dev: [("PMBR", "partition-table")]}; self.in_table = {self.dev: [{"node": self.part["path"], "type": "ee"}]}
        with self.assertRaisesRegex(storage.TranscendSysError, f"^{self.dev} carries signature 'partitions that Linux does not show'; pass --force-wipe if intended$"):
            self.validate(False)
        self.claim.assert_not_called()
        self.assertEqual(self.validate(), (self.dev, 8192, "testdisk"))

    def test_a_partition_table_that_cannot_be_read_requires_force(self):
        """Only the first sector was overwritten: both copies of the GPT and all files are still there, but neither Linux nor sfdisk goes by them."""
        self.disk["children"] = []; self.on_disk = {self.dev: [("gpt", "partition-table"), ("gpt", "partition-table")]}
        with self.assertRaisesRegex(storage.TranscendSysError, f"^{self.dev} carries signature 'a partition table that sfdisk cannot read'; pass --force-wipe if intended$"):
            self.validate(False)
        self.claim.assert_not_called()
        self.assertEqual(self.validate(), (self.dev, 8192, "testdisk"))

    def test_a_partition_that_holds_a_disk_of_its_own_requires_force(self):
        """A virtual machine can use a partition as its disk. Then the partition has a partition table."""
        self.on_disk = {self.part["path"]: [("gpt", "partition-table")]}; self.in_table = {self.part["path"]: [{"node": self.part["path"] + "p1"}]}
        with self.assertRaisesRegex(storage.TranscendSysError, f"^{self.part['path']} carries signature 'partitions that Linux does not show'"):
            self.validate(False)

    def test_data_without_any_sign_requires_force(self):
        """An encrypted disk without a header: neither udev nor wipefs names anything on it. One sector at either end is enough."""
        for children, path in (([], self.dev), ([self.part], self.part["path"])):
            self.disk["children"] = children; self.on_disk = {self.dev: [("gpt", "partition-table")]} if children else {}
            for ends in ((NOISE, BLANK), (BLANK, NOISE), (BLANK[512:] + NOISE[:512], BLANK), (BLANK, NOISE[:512] + BLANK[512:])):
                with self.subTest(path=path, start=ends[0] != BLANK, much=ends.count(NOISE)):
                    self.ends = {path: ends}
                    self.refused(path, "data of an unknown kind")

    def test_a_disk_that_was_erased_with_another_byte_is_empty(self):
        """It need not be zero, nor the same in every sector."""
        self.disk["children"] = []; self.ends = {self.dev: (b"0" * MIB, BLANK[512:] + b"\xff" * 512)}
        self.assertEqual(self.validate(False), (self.dev, 8192, "testdisk"))

    def test_a_partition_table_is_no_data(self):
        """It takes up to 24 KiB at the start of a disk and 20 KiB at the end. Without its signs, as `wipefs --all` leaves it, nobody can tell what these bytes are."""
        self.disk["children"] = []; self.on_disk = {self.dev: [("gpt", "partition-table")]}; self.in_table = {self.dev: []}
        start, end = NOISE[:24 * 1024], NOISE[:20 * 1024]; self.ends = {self.dev: (start + BLANK[len(start):], BLANK[len(end):] + end)}
        self.assertEqual(self.validate(False), (self.dev, 8192, "testdisk"))
        self.on_disk = {}; self.refused(self.dev, "data of an unknown kind"); self.on_disk = {self.dev: [("gpt", "partition-table")]}
        for more in ((start + NOISE[:512] + BLANK[len(start) + 512:], BLANK), (BLANK, BLANK[len(end) + 512:] + NOISE[:512] + end)):
            with self.subTest(start=more[0] != BLANK):
                self.ends = {self.dev: more}; self.refused(self.dev, "data of an unknown kind")

    def test_what_a_pool_has_left_in_a_slice_is_no_data(self):
        """A disk that remove has given back keeps its partitions, and old data in them. Only the superblocks of the arrays are gone: mdadm writes zeros there."""
        path = self.part["path"]; self.on_disk = {self.dev: [("gpt", "partition-table")]}; given_back = NOISE[:4096] + BLANK[:512] + NOISE[4608:]; self.ends = {path: (given_back, NOISE)}
        for label in ("tank_d3_p1", "my-pool_2_d12_p30"):
            with self.subTest(label=label):
                self.part["partlabel"] = label
                self.assertEqual(self.validate(False), (self.dev, 8192, "testdisk"))
        for label in ("photos", "tank_d3_p1 copy", "", None):
            with self.subTest(label=label):
                self.part["partlabel"] = label; self.refused(path, "data of an unknown kind")
        self.part["partlabel"] = "tank_d3_p1"; self.on_disk[path] = [("linux_raid_member", "raid")]; self.refused(path, "linux_raid_member")
        del self.on_disk[path]
        for start in (NOISE, given_back[:4096] + b"x" + given_back[4097:], given_back[:4607] + b"x" + given_back[4608:]):  # the partition was used since, or its superblock is only damaged
            with self.subTest(whole=start == NOISE, first=start[4096:4097]):
                self.ends = {path: (start, NOISE)}
                self.refused(path, "data of an unknown kind")

    def test_lsblk_is_asked_for_the_name_of_a_partition(self):
        reply = mock.Mock(returncode=0, stdout=json.dumps({"blockdevices": [self.disk]}))
        with mock.patch.object(storage, "run_cmd", return_value=reply) as run:
            self.assertEqual(self.probe(self.dev), self.disk)
        self.assertIn("PARTLABEL", run.call_args.args[0][4].split(","))

    def test_a_disk_that_cannot_be_read_is_not_taken_for_empty(self):
        self.on_disk = {self.part["path"]: storage.TranscendSysError("wipefs: Input/output error")}
        with self.assertRaisesRegex(storage.TranscendSysError, "Input/output error"):
            self.validate(False)
        self.claim.assert_not_called()


class EndsOfADiskTests(unittest.TestCase):
    """A file stands in for the disk."""

    def setUp(self):
        self.disk = tempfile.NamedTemporaryFile(); self.addCleanup(self.disk.close)
        stack = ExitStack(); self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(os, "POSIX_FADV_DONTNEED", 4, create=True))
        self.forget = stack.enter_context(mock.patch.object(os, "posix_fadvise", create=True))

    def test_linux_forgets_what_it_knows_of_the_disk_before_the_first_read(self):
        """Another program keeps the disk open, and an array has written to the disk past what Linux remembers."""
        self.disk.write(BLANK + NOISE[:700] + BLANK); self.disk.flush()
        self.forget.side_effect = lambda *_: [os.pwrite(self.disk.fileno(), b"new", at) for at in (0, 2 * MIB + 697)]
        first, last = storage._ends(self.disk.name)
        self.assertEqual((first[:3], last[-3:], len(first), len(last)), (b"new", b"new", MIB, MIB))
        self.assertFalse(any(first[3:] + last[:-3]))
        self.forget.assert_called_once_with(mock.ANY, 0, 0, 4)

    def test_a_short_disk_is_read_as_a_whole(self):
        self.disk.write(NOISE[:1536]); self.disk.flush()
        self.assertEqual(storage._ends(self.disk.name), (NOISE[:1536], NOISE[:1536]))

    def test_a_disk_that_cannot_be_read_is_an_error(self):
        self.forget.side_effect = OSError(errno.EIO, "Input/output error")
        with self.assertRaisesRegex(storage.TranscendSysError, f"^cannot read {self.disk.name}: .*Input/output error"):
            storage._ends(self.disk.name)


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
