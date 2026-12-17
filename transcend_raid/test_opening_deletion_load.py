"""A zone opening deletes an unattached tail partition before it saves the state again. After a kill between the
two, the saved record outlives the partition; loading the state must accept exactly that partition as missing."""
import unittest
from unittest import mock

import transcend_rebind as rebind
from transcend_sys import TranscendSysError

POOL = "trtest"


def row(disk, num):
    return {"path": f"{disk}p{num}", "pkname": disk, "type": "part", "partlabel": f"{POOL}_d3_p{num}"}


class OpeningDeletionLoadTests(unittest.TestCase):
    def setUp(self):
        self.disk = "/dev/loop3"
        parts = [{"part_num": n, "part_path": f"{self.disk}p{n}", "zone_idx": n - 1 if n < 6 else None,
                  "start_byte": n * 64, "span_bytes": 64} for n in range(1, 7)]
        self.state = {
            "pool": POOL,
            "drives": [{"drive_id": "d3", "path": self.disk, "status": "online", "partitions": parts}],
            "zones": [{"zone_idx": 0, "members": [{"drive_id": "d3", "part_num": 1, "part_path": f"{self.disk}p1"}]}],
            "unprotected_tails": [{"drive_id": "d3", "part_num": 6, "part_path": f"{self.disk}p6",
                                   "start_byte": 384, "span_bytes": 64}],
            "pending_add": {"new_id": "d4", "done": [], "steps": [
                {"kind": "unlock", "zone_idx": 5,
                 "open": {"phase": "planned", "tails": {"d3": {"part_num": 6, "partuuid": "new", "delete": [[6, "old"]]}}}},
            ]},
        }
        self.rows = [row(self.disk, n) for n in range(1, 6)]

    def load(self):
        with mock.patch.object(rebind, "_partition_inventory", return_value=self.rows):
            rebind.refresh_device_paths(self.state, True)

    def test_a_planned_deletion_already_done_does_not_stop_the_load(self):
        self.load()
        tail_part = self.state["drives"][0]["partitions"][5]
        self.assertEqual(tail_part["part_path"], f"{self.disk}p6#detached-d3")
        self.assertEqual(self.state["drives"][0]["path"], self.disk)

    def test_a_kernel_still_showing_the_deleted_partition_does_not_stop_the_load(self):
        self.rows.append({"path": f"{self.disk}p6", "pkname": self.disk, "type": "part", "partlabel": None})
        self.load()
        self.assertTrue(self.state["drives"][0]["partitions"][5]["part_path"].endswith("#detached-d3"))
        self.state["pending_add"]["done"].append(5)
        with self.assertRaisesRegex(TranscendSysError, "incomplete or conflicting partition identities for d3"):
            self.load()

    def test_the_same_partition_with_the_planned_guid_back_on_disk_loads_as_before(self):
        self.rows.append(row(self.disk, 6))
        self.load()
        self.assertEqual(self.state["drives"][0]["partitions"][5]["part_path"], f"{self.disk}p6")

    def test_a_missing_partition_that_no_unfinished_opening_planned_to_delete_stops_the_load(self):
        cases = {
            "opening done": lambda s: s["pending_add"]["done"].append(5),
            "another partition planned": lambda s: s["pending_add"]["steps"][0]["open"]["tails"]["d3"].update(delete=[[5, "x"]]),
            "no opening": lambda s: s["pending_add"]["steps"][0].pop("open"),
            "no journal": lambda s: s.pop("pending_add"),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                self.setUp()
                change(self.state)
                with self.assertRaisesRegex(TranscendSysError, "incomplete or conflicting partition identities for d3"):
                    self.load()

    def test_a_pending_replace_is_read_the_same_way(self):
        self.state["pending_replace"] = self.state.pop("pending_add")
        self.load()
        self.assertTrue(self.state["drives"][0]["partitions"][5]["part_path"].endswith("#detached-d3"))


if __name__ == "__main__":
    unittest.main()
