"""The on-disk partition table and the kernel's view of it.

Measured in a virtual machine (kernel 7.0.2-6-pve) on 2026-12-03, with another partition of the loop disk held open:
`sfdisk --delete N` leaves the kernel showing N (lsblk then reports no PARTUUID for it); `partx -u` keeps N; `partx -d
--nr N` removes it and exits 0, also when the kernel no longer had it.

Measured there again on 2026-12-07: asked right after `sfdisk --delete`, the kernel can still show N, because udev has
the partition open while it reads the rewritten disk. The removal therefore waits for udev before each try and is
tried several times."""
import errno
import json
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

import transcend_sys as tsys
from transcend_sys import TranscendSysError


class KernelViewTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.shown = {"/dev/loop3p1", "/dev/loop3p6"}
        self.busy = set()
        self.busy_tries = 0
        self.held = set()
        self.opened = []
        self.table = {"partitiontable": {"label": "gpt", "partitions": [
            {"node": "/dev/loop3p1", "start": 8192, "size": 163840, "uuid": "4F2A9C0E-1B11-4C2B-9D3E-0123456789AB"},
            {"node": "/dev/loop3p6", "start": 778240, "size": 131072, "uuid": "fd36da49-abf9-4886-bae6-cc97a4e62d41"}]}}

    def run_cmd(self, argv, check=True, **_kwargs):
        assert argv and all(isinstance(arg, str) for arg in argv), "a command is a non-empty list of strings"
        assert self.busy_tries >= 0, "udev cannot hold the node a negative number of tries"
        self.commands.append(list(argv))
        if argv[:2] == ["partx", "-d"]:
            node = tsys.part_path(argv[-1], int(argv[3]))
            if self.busy_tries > 0:
                self.busy_tries -= 1
            elif node not in self.busy:
                self.shown.discard(node)
        if argv[:2] == ["sfdisk", "--json"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.table), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def open_node(self, path, flags):
        assert isinstance(path, str) and isinstance(flags, int), "a path and open flags"
        self.opened.append((path, flags))
        if path in self.held:
            raise OSError(errno.EBUSY, "Device or resource busy")
        return 99

    def call(self, fn, *args):
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(tsys, "run_cmd", self.run_cmd))
            stack.enter_context(mock.patch.object(tsys.os, "open", self.open_node))
            stack.enter_context(mock.patch.object(tsys.os, "close", lambda _fd: None))
            stack.enter_context(mock.patch.object(tsys.os.path, "exists", lambda p: p in self.shown))
            stack.enter_context(mock.patch.object(tsys.time, "sleep", lambda _seconds: None))
            return fn(*args)

    def test_a_deletion_leaves_the_table_and_then_the_kernel(self):
        self.call(tsys.delete_gpt_partition, "/dev/loop3", 6)
        self.assertEqual(self.commands, [["sfdisk", "--delete", "/dev/loop3", "6"],
                                         ["udevadm", "settle", "--timeout=10"],
                                         ["partx", "-d", "--nr", "6", "/dev/loop3"],
                                         ["udevadm", "settle", "--timeout=10"]])
        self.assertEqual(self.shown, {"/dev/loop3p1"})
        self.assertEqual(self.opened, [("/dev/loop3p6", os.O_RDONLY | os.O_EXCL)])

    def test_a_partition_that_something_holds_is_refused_before_the_table_changes(self):
        self.held.add("/dev/loop3p6")
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop3p6 is in use"):
            self.call(tsys.delete_gpt_partition, "/dev/loop3", 6)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.shown, {"/dev/loop3p1", "/dev/loop3p6"})

    def test_a_kernel_that_keeps_the_number_stops_the_run(self):
        self.busy.add("/dev/loop3p6")
        with self.assertRaisesRegex(TranscendSysError, "still shows /dev/loop3p6"):
            self.call(tsys.delete_gpt_partition, "/dev/loop3", 6)
        self.assertEqual(self.commands.count(["partx", "-d", "--nr", "6", "/dev/loop3"]), tsys.KERNEL_DROP_TRIES)

    def test_a_number_that_udev_holds_for_a_moment_is_dropped_on_a_later_try(self):
        self.busy_tries = 2
        self.call(tsys.delete_gpt_partition, "/dev/loop3", 6)
        self.assertEqual(self.commands.count(["partx", "-d", "--nr", "6", "/dev/loop3"]), 3)
        self.assertEqual(self.shown, {"/dev/loop3p1"})

    def test_removing_a_number_the_kernel_no_longer_shows_is_not_an_error(self):
        self.shown.discard("/dev/loop3p6")
        self.call(tsys.remove_kernel_partition, "/dev/loop3", 6)
        self.assertEqual(self.commands, [["udevadm", "settle", "--timeout=10"],
                                         ["partx", "-d", "--nr", "6", "/dev/loop3"],
                                         ["udevadm", "settle", "--timeout=10"]])

    def test_the_table_is_read_from_the_disk_with_guids_in_lower_case(self):
        self.assertEqual(self.call(tsys.gpt_partuuids, "/dev/loop3"), {
            "/dev/loop3p1": "4f2a9c0e-1b11-4c2b-9d3e-0123456789ab",
            "/dev/loop3p6": "fd36da49-abf9-4886-bae6-cc97a4e62d41"})
        self.assertEqual(self.commands, [["sfdisk", "--json", "/dev/loop3"]])
        self.table = {"partitiontable": {"label": "gpt"}}
        self.assertEqual(self.call(tsys.gpt_partuuids, "/dev/loop3"), {})

    def test_a_table_row_without_a_node_is_refused(self):
        del self.table["partitiontable"]["partitions"][1]["node"]
        with self.assertRaisesRegex(TranscendSysError, "without a node"):
            self.call(tsys.gpt_partuuids, "/dev/loop3")


if __name__ == "__main__":
    unittest.main()
