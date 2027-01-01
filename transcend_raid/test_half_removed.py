"""A pool mounts again when a power cut hit Btrfs between the two ends of taking an array out (transcend_half_removed).

The order of the commands is the one that the device runs of 2026-12-17 needed: the kernel had wiped the superblock of the
emptied array, and every other superblock still counted it."""
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

import transcend_assemble as assemble
import transcend_half_removed as half
import transcend_ops as ops
from transcend_assemble import MountFailed
from transcend_sys import TranscendSysError

DEVICES = ["/dev/md120", "/dev/md121"]
MOVING = {"btrfs_uuid": "fs", "pending_reprotect": {"zone_idx": 4, "phase": "evacuate"}}


class Kernel(ExitStack):
    """The mounts of one pool. `needs_degraded`: it counts a device that is not there; `refuses`: also with degraded."""

    def __init__(self, needs_degraded=True, refuses=False, lost=("5",), stubborn=False, busy=False, mounted=None, degraded=False):
        super().__init__()
        self.degraded = degraded
        self.needs_degraded, self.refuses, self.stubborn, self.busy = needs_degraded, refuses, stubborn, busy
        self.lost, self.mounted, self.calls = list(lost), mounted, []
        for module in (half, assemble):
            self.enter_context(mock.patch.object(module, "run_cmd", side_effect=self.command))
        self.enter_context(mock.patch.object(half, "_mounted_fsid", side_effect=lambda _: self.mounted))
        self.enter_context(mock.patch.object(half, "_lost", side_effect=lambda _: len(self.lost)))
        self.enter_context(mock.patch.object(half, "_mounted_degraded", side_effect=lambda _: self.degraded))

    def command(self, argv, check=True, timeout=None):
        self.calls.append(" ".join(argv))
        failed = False
        if argv[0] == "mount":
            assert argv[1:5] == ["-t", "btrfs", "-o", "degraded"], argv
            failed = self.refuses
            self.mounted = None if failed else "fs"
        elif argv[:4] == ["btrfs", "device", "remove", "missing"] and not self.stubborn:
            self.lost, self.needs_degraded = self.lost[1:], False
        elif argv[0] == "umount":
            failed = self.busy
            self.mounted = self.mounted if failed else None
        if failed and check:
            raise TranscendSysError(f"command failed (rc=32): {argv[0]}")
        return CompletedProcess(argv, int(failed), "", "")

    def plain(self):
        self.calls.append("plain")
        if not self.mounted and self.needs_degraded:
            raise MountFailed("could not mount verified zones")
        self.mounted = "fs"
        return "fs"


class MountTests(unittest.TestCase):
    def mount(self, kernel, state=MOVING, idle=frozenset({4}), steps=None, devices=DEVICES):
        self.notes = []
        return half.mount(kernel.plain, state, "/m", list(devices), set(idle), steps or {}, self.notes)

    def test_the_lost_device_is_taken_out_and_the_pool_is_mounted_as_always(self):
        with Kernel() as kernel:
            self.assertEqual(self.mount(kernel), "fs")
        self.assertEqual(kernel.calls, ["plain", "btrfs device scan /dev/md120 /dev/md121", "mount -t btrfs -o degraded /dev/md120 /m",
                                        "btrfs device remove missing /m", "umount /m", "plain"])
        self.assertEqual(self.notes, [half.NOTE])

    def test_a_pool_that_mounts_is_mounted_once_and_nothing_else_happens(self):
        for state, idle in ((MOVING, {4}), ({"btrfs_uuid": "fs"}, set())):
            with self.subTest(state=state), Kernel(needs_degraded=False, lost=()) as kernel:
                self.assertEqual((self.mount(kernel, state, idle), kernel.calls, self.notes), ("fs", ["plain"], []))

    def test_nothing_is_tried_unless_only_an_array_in_transit_can_be_lost(self):
        cases = {"no pending command": dict(state={"btrfs_uuid": "fs"}, idle=set()), "another zone lacks its array": dict(idle={3, 4}),
                 "no array at all": dict(devices=[]), "an unknown filesystem": dict(state=dict(MOVING, btrfs_uuid=None))}
        for name, case in cases.items():
            with self.subTest(case=name), Kernel() as kernel:
                with self.assertRaisesRegex(MountFailed, "could not mount"):
                    self.mount(kernel, **case)
                self.assertEqual((kernel.calls, self.notes), (["plain"], []))

    def test_when_the_kernel_still_needs_what_is_lost_the_first_error_stands(self):
        with Kernel(refuses=True) as kernel, self.assertRaisesRegex(MountFailed, "could not mount"):
            self.mount(kernel)
        self.assertEqual(kernel.calls[-1], "mount -t btrfs -o degraded /dev/md120 /m")
        self.assertIsNone(kernel.mounted)

    def test_exactly_one_device_may_be_lost(self):
        for busy, after in ((False, None), (True, "fs")):
            with Kernel(lost=("5", "6"), busy=busy) as kernel, self.assertRaisesRegex(TranscendSysError, "/m counts 2 device.s. that are not there"):
                self.mount(kernel)
            self.assertEqual((kernel.calls[-1], kernel.mounted, self.notes), ("umount /m", after, []))
            self.assertNotIn("btrfs device remove missing /m", kernel.calls)
        with Kernel(lost=("5", "6"), mounted="fs", degraded=True) as kernel, self.assertRaisesRegex(TranscendSysError, "that are not there"):
            self.mount(kernel)  # and the next run says it again, as long as it stays mounted like that

    def test_without_a_lost_device_the_ordinary_mount_has_the_last_word(self):
        with Kernel(lost=()) as kernel, self.assertRaisesRegex(MountFailed, "could not mount"):
            self.mount(kernel)
        self.assertEqual((kernel.calls[-2:], kernel.mounted, self.notes), (["umount /m", "plain"], None, []))

    def test_a_removal_that_fails_leaves_no_degraded_mount_behind(self):
        with Kernel() as kernel, mock.patch.object(half, "operation_timeout_seconds", side_effect=[60, TranscendSysError("read-only file system"), 60]), \
                self.assertRaisesRegex(TranscendSysError, "read-only file system"):
            self.mount(kernel)
        self.assertEqual((kernel.calls[-1], kernel.mounted, self.notes), ("umount /m", None, []))

    def test_a_pool_that_is_in_use_already_stays_mounted_without_the_lost_device(self):
        with Kernel(busy=True) as kernel:
            self.assertEqual(self.mount(kernel), "fs")
        self.assertEqual((kernel.calls[-2:], kernel.mounted, kernel.lost), (["umount /m", "plain"], "fs", []))

    def test_a_device_that_stays_lost_is_an_error(self):
        with Kernel(stubborn=True) as kernel, self.assertRaisesRegex(TranscendSysError, "counts 1 device.s. that are not there"):
            self.mount(kernel)

    def test_a_run_that_was_killed_after_the_degraded_mount_is_finished(self):
        with Kernel(mounted="fs", degraded=True) as kernel:
            self.assertEqual(self.mount(kernel), "fs")
        self.assertEqual((kernel.calls, self.notes, kernel.mounted),
                         (["plain", "btrfs device remove missing /m", "umount /m", "plain"], [half.NOTE], "fs"))
        with Kernel(mounted="fs", degraded=True, lost=(), needs_degraded=False) as kernel:
            self.assertEqual((self.mount(kernel), kernel.calls, self.notes), ("fs", ["plain", "umount /m", "plain"], []), "killed after the removal")
        with Kernel(mounted="fs", degraded=True) as kernel:
            self.assertEqual((self.mount(kernel, idle={3, 4}), kernel.calls), ("fs", ["plain"]), "another zone lacks its array")
        with Kernel(mounted="fs", degraded=False) as kernel:
            self.assertEqual((self.mount(kernel), kernel.calls), ("fs", ["plain"]), "mounted as always, nothing is asked")

    def test_a_refusal_before_the_mount_is_left_alone(self):
        with Kernel() as kernel, self.assertRaisesRegex(TranscendSysError, "another filesystem mounted"):
            half.mount(mock.Mock(side_effect=TranscendSysError("destination /m has another filesystem mounted")), MOVING, "/m", DEVICES, {4}, {}, [])
        self.assertEqual(kernel.calls, [])

    def test_every_command_that_moves_arrays_is_known(self):
        journals = {"pending_remove": 1, "pending_reprotect": 2, "pending_relayout": 3}
        for key, idx in journals.items():
            self.assertEqual(half.in_transit({key: {"zone_idx": idx}}, {}), {idx})
        self.assertEqual(half.in_transit({"pending_reclaim": {"zone_idx": 5, "fallback": {"zone_idx": 5}}}, {}), {5})
        self.assertEqual(half.in_transit({"pending_reclaim": {"zone_idx": 5}}, {}), set(), "md alone takes the slices back")
        steps = {6: {"widen": {"path": "recreate"}}, 7: {"widen": {"path": "grow"}}, 8: {"open": {"phase": "wiped"}}}
        self.assertEqual(half.in_transit({}, steps), {6, 8}, "an array that grows in place stays in the filesystem")


HEAD = "Label: 'p'  uuid: 6f1f9a2e-0000-4000-8000-000000000001\n\tTotal devices {} FS bytes used 1.00GiB\n"
HERE = "\tdevid    1 size 2.00GiB used 1.00GiB path /dev/md120\n\tdevid    2 size 2.00GiB used 1.00GiB path /dev/md121\n"


class KernelListTests(unittest.TestCase):
    def test_lost_devices_are_those_that_btrfs_counts_and_does_not_show(self):
        cases = {HEAD.format(2) + HERE: 0, HEAD.format(3) + HERE + "\tdevid    5 size 0 used 0 path <missing disk> MISSING\n": 1,
                 HEAD.format(3) + HERE + "\tdevid    5 size 0 used 0 path  MISSING  \n": 1,
                 HEAD.format(3) + HERE + "\tdevid    5 size 0 used 0 path /dev/md5 MISSING\n": 1, HEAD.format(3) + HERE + "\t*** Some devices missing\n": 1,
                 HEAD.format(4) + HERE: 2}
        for listing, lost in cases.items():
            with self.subTest(listing=listing), mock.patch.object(half, "run_cmd", return_value=CompletedProcess([], 0, listing, "")) as run:
                self.assertEqual(half._lost("/m"), lost)
                self.assertEqual(run.call_args.args[0], ["btrfs", "filesystem", "show", "/m"])
        with mock.patch.object(half, "run_cmd", return_value=CompletedProcess([], 0, HERE, "")), \
                self.assertRaisesRegex(TranscendSysError, "cannot count the devices of the filesystem at /m"):
            half._lost("/m")

    def test_the_option_is_read_from_the_mount_at_exactly_this_place(self):
        line = "36 25 0:31 / {} rw,relatime shared:1 - {} /dev/md9 {}\n"
        cases = {line.format("/srv/pool", "btrfs", "rw,degraded,space_cache=v2"): True, line.format("/srv/pool", "btrfs", "rw,space_cache=v2"): False,
                 line.format("/srv/other", "btrfs", "rw,degraded"): False, line.format("/srv/pool", "ext4", "rw,degraded"): False, "": False}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(half, "MOUNTS", Path(folder) / "mountinfo"):
            for text, expected in cases.items():
                half.MOUNTS.write_text(line.format("/", "ext4", "rw") + text)
                self.assertIs(half._mounted_degraded("/srv/pool"), expected, text)
            half.MOUNTS.write_text(line.format("/srv/my\\040pool", "btrfs", "rw,degraded"))
            self.assertIs(half._mounted_degraded("/srv/my pool"), True, "mountinfo writes a blank as an octal code")

    def test_only_a_mount_of_this_pool_counts(self):
        for found, expected in (("fs", True), ("other", False), (None, False)):
            with mock.patch.object(half, "run_cmd"), mock.patch.object(half, "show_to_btrfs"), mock.patch.object(half, "_mounted_fsid", return_value=found):
                self.assertIs(half._mount_degraded(MOVING, "/m", DEVICES), expected)


class AssembleTests(unittest.TestCase):
    def test_only_a_failed_mount_is_a_failed_mount(self):
        answers = {"blkid": "TYPE=btrfs\nLABEL=p\nUUID=6f1f9a2e-0000-4000-8000-000000000001\n"}
        run = lambda argv, **_: CompletedProcess(argv, 32 if argv[0] == "mount" else 0, answers.get(argv[0], ""), "can't read superblock")
        with mock.patch.object(assemble, "run_cmd", side_effect=run), mock.patch.object(assemble.os, "makedirs"), \
                mock.patch.object(assemble.time, "sleep"), mock.patch.object(assemble, "_mounted_fsid", return_value=None), \
                self.assertRaisesRegex(MountFailed, "could not mount verified zones for p: can't read superblock"):
            assemble.scan_and_mount_pool("p", "/m", ["/dev/md9"], None)
        with mock.patch.object(assemble, "run_cmd", side_effect=run), mock.patch.object(assemble.os, "makedirs"), \
                mock.patch.object(assemble, "_mounted_fsid", return_value="another"), self.assertRaises(TranscendSysError) as caught:
            assemble.scan_and_mount_pool("p", "/m", ["/dev/md9"], None)
        self.assertNotIsInstance(caught.exception, MountFailed)

    def test_assemble_hands_over_what_it_found(self):
        state = dict(MOVING, pool="trtesthalf", zones=[], drives=[], mountpoint="/old")
        seen = {}

        def mount(plain, *args):
            seen["fsid"], seen["args"] = plain(), args
            args[-1].append("a note")
            return "fs"

        def boot(_state, _parts, _old, _dir, _loop, start, _warnings):
            start.idle.add(4)
            return list(DEVICES), {}
        with ExitStack() as stack:
            put = lambda where, name, **kw: stack.enter_context(mock.patch.object(where, name, **kw))
            for name, value in (("pool_lock", nullcontext()), ("run_cmd", None), ("refresh_device_paths", None), ("_zone_candidates", []),
                                ("load_state", state), ("save_state", None), ("cmd_status", {}), ("_half_done_steps", {7: {"open": {}}})):
                put(ops, name, return_value=value)
            scan = put(ops, "_scan_and_mount_pool", return_value="fs")
            put(ops, "_boot_devices", side_effect=boot)
            put(ops.rebuild_alias, "restore", return_value=[])
            put(ops.retired, "replay_retired")
            put(half, "mount", side_effect=mount)
            result = ops.cmd_assemble(pool="trtesthalf", mountpoint="/new", state_dir="/s", loop_only=True)
        self.assertEqual(scan.call_args.args, ("trtesthalf", "/new", DEVICES, "fs"))
        self.assertEqual((seen["fsid"], seen["args"][0]["pool"], seen["args"][1:5]), ("fs", "trtesthalf", ("/new", DEVICES, {4}, {7: {"open": {}}})))
        self.assertEqual(result["alias_warnings"], ["a note"])


if __name__ == "__main__":
    unittest.main()
