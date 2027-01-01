#!/usr/bin/env python3
"""Unit tests for ownership-verified pool teardown (`transcend_destroy`)."""
import os
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import transcend_destroy as destroyer
from transcend_sys import TranscendSysError


def _sample_state(mountpoint="/mnt/trtest_d"):
    return {
        "schema": "transcendraid.pool/v1",
        "pool": "trtest_d",
        "mountpoint": mountpoint,
        "drives": [
            {"drive_id": "d0", "path": "/dev/loop0", "status": "online",
             "partitions": [{"part_num": 1, "partuuid": "uuid-d0-p1"}]},
            {"drive_id": "d1", "path": "/dev/loop1", "status": "replaced",
             "partitions": [{"part_num": 1, "partuuid": "uuid-d1-p1"}]},
            {"drive_id": "d2", "path": "/dev/loop2#detached-d2", "status": "missing",
             "partitions": [{"part_num": 1, "partuuid": "uuid-d2-p1"}]},
        ],
        "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_d_z0",
                   "members": [{"drive_id": f"d{n}", "part_num": 1, "part_path": f"/dev/loop{n}p1"} for n in range(3)]}],
    }


def _helpers(state, mounted=True, present=None):
    present = present if present is not None else {"/dev/loop0"}
    return {
        "pool_lock": lambda *_: nullcontext(),
        "load_state": lambda *_: state,
        "refresh_device_paths": lambda *_: None,
        "is_mounted": lambda *_: mounted,
        "drive_present": lambda p: p in present,
    }


class DestroyPoolTests(unittest.TestCase):
    def test_refuses_without_confirm(self):
        with self.assertRaisesRegex(TranscendSysError, "--yes"):
            destroyer.destroy_pool(pool="trtest_d", state_dir="/tmp", confirm=False, helpers={})

    def test_busy_umount_aborts_before_stopping_md_or_touching_disks(self):
        state = _sample_state()
        with patch.object(destroyer, "run_cmd", side_effect=TranscendSysError("busy")),              patch.object(destroyer, "stop_md_zone") as stop_md,              patch.object(destroyer, "delete_gpt_partition") as del_part:
            with self.assertRaisesRegex(TranscendSysError, "busy"):
                destroyer.destroy_pool(pool="trtest_d", state_dir="/tmp", confirm=True, helpers=_helpers(state))
        stop_md.assert_not_called()
        del_part.assert_not_called()

    def test_skips_foreign_partuuid_and_retired_or_missing_drives(self):
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "trtest_d.json")
            bak = os.path.join(td, "trtest_d-grow-z0.bak")
            note = os.path.join(td, "trtest_d.out-of-service")
            other = os.path.join(td, "other.json")
            for p in (sf, bak, note, other):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            state = _sample_state()
            with patch.object(destroyer, "run_cmd"),                  patch.object(destroyer, "stop_md_zone") as stop_md,                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids", return_value={"/dev/loop0p1": "foreign-uuid"}),                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p in ("/dev/loop0p1", sf, bak, note, other)),                  patch.object(destroyer, "delete_gpt_partition") as del_part:
                res = destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=_helpers(state))
            stop_md.assert_called_once_with("/dev/md/trtest_d_z0")
            del_part.assert_not_called()
            self.assertEqual(res["released_drives"], ["d0"])
            self.assertEqual(res["skipped_drives"], ["d2"])
            self.assertFalse(os.path.exists(sf))
            self.assertFalse(os.path.exists(bak))
            self.assertFalse(os.path.exists(note), "what the health check noted while a command was at work")
            self.assertTrue(os.path.exists(other))

    def test_wipes_and_deletes_matching_owned_partition(self):
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "trtest_d.json")
            with open(sf, "w", encoding="utf-8") as fh:
                fh.write("{}")
            state = _sample_state()
            with patch.object(destroyer, "run_cmd") as run,                  patch.object(destroyer, "stop_md_zone"),                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids", return_value={"/dev/loop0p1": "uuid-d0-p1"}),                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p in ("/dev/loop0p1", sf)),                  patch.object(destroyer, "delete_gpt_partition") as del_part:
                destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=_helpers(state))
            del_part.assert_called_once_with("/dev/loop0", 1)
            self.assertTrue(any(c.args[0] == ["wipefs", "-a", "/dev/loop0p1"] for c in run.call_args_list))


    def test_skips_drive_that_autoclears_when_arrays_stop(self):
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "trtest_d.json")
            with open(sf, "w", encoding="utf-8") as fh:
                fh.write("{}")
            state = _sample_state()
            stopped = {"zones": 0}
            def _stop_md(_path):
                stopped["zones"] += 1
            helpers = _helpers(state)
            helpers["drive_present"] = lambda path: path == "/dev/loop0" and stopped["zones"] == 0
            with patch.object(destroyer, "run_cmd"),                  patch.object(destroyer, "stop_md_zone", side_effect=_stop_md),                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids") as guids,                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p == sf),                  patch.object(destroyer, "delete_gpt_partition") as del_part:
                res = destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=helpers)
            guids.assert_not_called()
            del_part.assert_not_called()
            self.assertEqual(res["released_drives"], [])
            self.assertEqual(res["skipped_drives"], ["d0", "d2"])

    def test_retries_transient_udev_ebusy_on_delete_gpt_partition(self):
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "trtest_d.json")
            with open(sf, "w", encoding="utf-8") as fh:
                fh.write("{}")
            state = _sample_state()
            ebusy = TranscendSysError("/dev/loop0p1 is in use (Device or resource busy); its partition is not deleted")
            with patch.object(destroyer, "run_cmd") as run,                  patch.object(destroyer, "stop_md_zone"),                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids", return_value={"/dev/loop0p1": "uuid-d0-p1"}),                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p in ("/dev/loop0p1", sf)),                  patch.object(destroyer.time, "sleep") as sleep,                  patch.object(destroyer, "delete_gpt_partition", side_effect=[ebusy, None]) as del_part:
                res = destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=_helpers(state))
            self.assertEqual(del_part.call_count, 2)
            sleep.assert_called_once_with(destroyer.DELETE_PAUSE_S)
            self.assertTrue(any(c.args[0] == ["mdadm", "--zero-superblock", "--force", "/dev/loop0p1"] for c in run.call_args_list))
            self.assertEqual(res["released_drives"], ["d0"])

    def test_wipes_all_partitions_before_first_gpt_delete(self):
        with tempfile.TemporaryDirectory() as td:
            sf = os.path.join(td, "trtest_d.json")
            with open(sf, "w", encoding="utf-8") as fh:
                fh.write("{}")
            state = _sample_state()
            state["drives"][0]["partitions"] = [
                {"part_num": 1, "partuuid": "uuid-d0-p1"},
                {"part_num": 2, "partuuid": "uuid-d0-p2"},
            ]
            events = []
            def _run(argv, **kwargs):
                if argv[0] == "wipefs":
                    events.append(("wipefs", argv[-1]))
            def _del(dev, num):
                events.append(("delete", f"{dev}p{num}"))
            with patch.object(destroyer, "run_cmd", side_effect=_run),                  patch.object(destroyer, "stop_md_zone"),                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids", return_value={"/dev/loop0p1": "uuid-d0-p1", "/dev/loop0p2": "uuid-d0-p2"}),                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p in ("/dev/loop0p1", "/dev/loop0p2", sf)),                  patch.object(destroyer, "delete_gpt_partition", side_effect=_del):
                destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=_helpers(state))
            wipe_idxs = [i for i, (k, _) in enumerate(events) if k == "wipefs"]
            del_idxs = [i for i, (k, _) in enumerate(events) if k == "delete"]
            self.assertEqual(len(wipe_idxs), 2)
            self.assertEqual(len(del_idxs), 2)
            self.assertLess(max(wipe_idxs), min(del_idxs))


class AnotherDiskTests(unittest.TestCase):
    """d0 is unplugged while destroy works, and another disk gets its name: nothing is written to that disk. d1 is there to the end."""
    OTHERS = {"a disk with the same partitions": {"/dev/loop0p1": "x1", "/dev/loop0p2": "x2"}, "a disk without a partition table": None}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.steps, self.at, self.other, self.written = tmp.name, 0, None, None, []
        self.tables = {f"/dev/loop{n}": {f"/dev/loop{n}p{num}": f"u{n}{num}" for num in (1, 2)} for n in (0, 1)}
        with open(os.path.join(self.dir, "trtest_d.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        for name, fake in (("run_cmd", self.run_cmd), ("gpt_partuuids", self.table), ("delete_gpt_partition", self.delete), ("stop_md_zone", self.step), ("stop_leftovers", self.step),
                           ("running_arrays_holding", lambda _: [])):
            patcher = patch.object(destroyer, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(destroyer.os.path, "exists", side_effect=lambda path, real=os.path.exists: str(path).startswith("/dev/loop") or real(path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def step(self, *_):
        """The exchange comes right before this look, or before something that does not write to d0."""
        self.steps += 1
        if self.steps == self.at:
            self.tables["/dev/loop0"] = self.other

    def table(self, disk):
        self.step()
        if self.tables[disk] is None:
            raise TranscendSysError(f"sfdisk: {disk}: does not contain a recognized partition table")
        return dict(self.tables[disk])

    def write(self, what, path):
        self.assertTrue(self.at is None or self.steps < self.at or not path.startswith("/dev/loop0"), f"{what} on the other disk")
        self.written.append((what, path))

    def run_cmd(self, argv, **_):
        self.step() if argv[0] == "udevadm" else self.write(argv[0], argv[-1])

    def delete(self, disk, num):
        self.write("delete", f"{disk}p{num}")
        del self.tables[disk][f"{disk}p{num}"]

    def destroy(self):
        state = _sample_state()
        state["drives"] = [{"drive_id": f"d{n}", "path": f"/dev/loop{n}", "status": "online", "partitions": [{"part_num": num, "partuuid": f"U{n}{num}"} for num in (1, 2)]} for n in (0, 1)]
        found = destroyer.destroy_pool(pool="trtest_d", state_dir=self.dir, confirm=True, helpers=_helpers(state, mounted=False, present={"/dev/loop0", "/dev/loop1"}))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "trtest_d.json")))
        return found["released_drives"], found["skipped_drives"]

    def test_nothing_is_written_to_it(self):
        self.assertEqual(self.destroy(), (["d0", "d1"], []))
        everything, steps = self.written, self.steps
        self.assertEqual(len(everything), 12, "both signatures are cleared on each partition, and it is deleted")
        for kind, other in self.OTHERS.items():
            for at in range(4, steps + 1):  # after the zone's array was stopped and each drive's partitions were looked up
                self.setUp()
                self.at, self.other = at, other and dict(other)
                with self.subTest(kind=kind, at=at):
                    released = self.destroy()
                    self.assertEqual([row for row in self.written if "loop1" in row[1]], [row for row in everything if "loop1" in row[1]], "d1 is released all the same")
                    whole = ("delete", "/dev/loop0p1") in self.written
                    self.assertEqual(released, (["d0", "d1"], []) if whole else (["d1"], ["d0"]))
                    self.assertEqual(self.tables["/dev/loop0"], other)

    def test_it_looks_again_before_each_try(self):
        """udev can hold a partition for a moment. The disks can be exchanged until it lets go."""
        busy = TranscendSysError("/dev/loop0p2 is in use (Device or resource busy); its partition is not deleted")
        for gone in (False, True):
            self.setUp()

            def delete(disk, num, first=[busy], gone=gone):  # pylint: disable=dangerous-default-value
                if first and disk == "/dev/loop0":
                    if gone:
                        self.at, self.other = self.steps + 1, dict(self.OTHERS["a disk with the same partitions"])
                    raise first.pop()
                self.delete(disk, num)
            with self.subTest(gone=gone), patch.object(destroyer, "delete_gpt_partition", side_effect=delete), patch.object(destroyer.time, "sleep") as sleep:
                self.assertEqual(self.destroy(), (["d1"], ["d0"]) if gone else (["d0", "d1"], []))
                sleep.assert_called_once_with(destroyer.DELETE_PAUSE_S)


if __name__ == "__main__":
    unittest.main()
