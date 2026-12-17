"""Capacity left outside an opened zone or a resumed add's original partition table."""
import copy
import unittest
from unittest import mock

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_replace_journal as replacing

MIB = 1024 * 1024


def tail(drive, start, end, number=None):
    path = f"/dev/{drive}p{number}" if number else None
    return {"drive_id": drive, "start_byte": start * MIB, "span_bytes": (end - start) * MIB,
            "part_num": number, "part_path": path}


def drive(did, size=640, end=508):
    return {"drive_id": did, "status": "online", "size_bytes": size * MIB,
            "partitions": [{"part_num": 1, "part_path": f"/dev/{did}p1", "zone_idx": 0,
                            "start_byte": 4 * MIB, "span_bytes": (end - 4) * MIB}]}


class TailInventoryTests(unittest.TestCase):
    def test_an_opening_retires_only_its_own_bytes_and_old_partition_identity(self):
        untouched = [tail("d4", 16, 32, 1), tail("d7", 380, 636, 8)]
        state = {"unprotected_tails": [tail("d4", 380, 636, 6), *untouched]}
        step = {"start_byte": 444 * MIB, "span_bytes": 64 * MIB, "member_ids": ["d4", "d5"]}
        for _ in range(2):
            ext._drop_claimed_tails(state, step)
            self.assertEqual(state["unprotected_tails"], [tail("d4", 380, 444), tail("d4", 508, 636), *untouched])

    def test_a_larger_handover_target_reports_its_unpartitioned_end_at_commit(self):
        journal = {"kind": "add", "new_id": "d6", "old_id": None, "previous_ids": ["d5"],
                   "new_tails": [tail("d4", 508, 636)]}
        state = {"zones": [], "drives": [drive("d4"), drive("d5", 512), drive("d6")],
                 "pending_add": journal, "unprotected_tails": []}
        replacing.commit(state, journal, state["drives"][-1])
        self.assertNotIn("pending_add", state)
        self.assertEqual(state["drives"][1]["status"], "replaced")
        self.assertEqual(state["unprotected_tails"], [tail("d4", 508, 636), tail("d6", 508, 636)])

    def test_partitioned_target_exposes_only_bytes_beyond_every_reserved_slice(self):
        journal = {"kind": "add", "new_id": "d6", "previous_ids": ["d5"], "partitioned": False,
                   "slices": [[4 * MIB, 504 * MIB]]}
        state = {"drives": [drive("d4"), drive("d5")], "pending_add": journal,
                 "unprotected_tails": [tail("d4", 508, 636), tail("d5", 508, 636)]}
        new_drive = drive("d6")
        new_drive["partitions"][0]["zone_idx"] = None
        saves = []
        ext._record_partitioned(state, new_drive, "/unused", "trtest", {
            "save_state": lambda *args: saves.append(copy.deepcopy(args[-1]))})
        self.assertTrue(saves[0]["pending_add"]["partitioned"])
        self.assertEqual(saves[0]["unprotected_tails"], [tail("d4", 508, 636), tail("d6", 508, 636)])

    def test_a_partial_drive_record_does_not_expose_bytes_reserved_in_the_journal(self):
        target = drive("d6", end=380)
        state = {"drives": [target], "unprotected_tails": []}
        journal = {"new_id": "d6", "partitioned": True, "previous_ids": [],
                   "slices": [[4 * MIB, 376 * MIB], [380 * MIB, 128 * MIB]]}
        for _ in range(2):
            replacing.account_unpartitioned_ends(state, journal)
            self.assertEqual(state["unprotected_tails"], [tail("d6", 508, 636)])

    def test_reading_an_older_add_omits_its_registered_partition_from_free_bytes(self):
        member = tail("d4", 380, 636, 6)
        d4 = drive("d4")
        d4["partitions"] = [dict(member, zone_idx=5)]
        state = {"drives": [d4], "zones": [{"zone_idx": 5, "start_byte": 380 * MIB,
                 "span_bytes": 256 * MIB, "members": [{"drive_id": "d4", "part_num": 6}]}],
                 "unprotected_tails": [member]}
        with mock.patch.object(ops, "load_state", return_value=state), mock.patch.object(ops, "refresh_device_paths"):
            result = ops._load_operational_state("/unused", "trtest", True, read_only=True)
        self.assertEqual(result["unprotected_tails"], [])

    def test_reading_old_checkpoints_restores_free_ends_and_respects_pending_targets(self):
        for pending in (True, False):
            with self.subTest(pending=pending):
                state = {"zones": [], "drives": [drive("d4"), drive("d5"), drive("d6")],
                         "unprotected_tails": [] if pending else [tail("d4", 508, 636)]}
                if pending:
                    state["pending_add"] = {"kind": "add", "new_id": "d6", "previous_ids": ["d5"]}
                else:
                    state["drives"][1]["status"] = "replaced"
                with mock.patch.object(ops, "load_state", return_value=copy.deepcopy(state)), \
                     mock.patch.object(ops, "refresh_device_paths"), mock.patch.object(ops, "save_state") as save:
                    result = ops._load_operational_state("/unused", "trtest", True, read_only=True, allow_add=True)
                expected = [tail("d4", 508, 636)] if pending else [tail("d4", 508, 636), tail("d6", 508, 636)]
                self.assertEqual(result["unprotected_tails"], expected)
                save.assert_not_called()
