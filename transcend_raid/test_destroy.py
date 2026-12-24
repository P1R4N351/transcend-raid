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
        "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_d_z0"}],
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
            other = os.path.join(td, "other.json")
            for p in (sf, bak, other):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            state = _sample_state()
            with patch.object(destroyer, "run_cmd"),                  patch.object(destroyer, "stop_md_zone") as stop_md,                  patch.object(destroyer, "stop_leftovers"),                  patch.object(destroyer, "gpt_partuuids", return_value={"/dev/loop0p1": "foreign-uuid"}),                  patch.object(destroyer.os.path, "exists", side_effect=lambda p: p in ("/dev/loop0p1", sf, bak, other)),                  patch.object(destroyer, "delete_gpt_partition") as del_part:
                res = destroyer.destroy_pool(pool="trtest_d", state_dir=td, confirm=True, helpers=_helpers(state))
            stop_md.assert_called_once_with("/dev/md/trtest_d_z0")
            del_part.assert_not_called()
            self.assertEqual(res["released_drives"], ["d0"])
            self.assertEqual(res["skipped_drives"], ["d2"])
            self.assertFalse(os.path.exists(sf))
            self.assertFalse(os.path.exists(bak))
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

if __name__ == "__main__":
    unittest.main()
