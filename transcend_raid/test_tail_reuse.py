"""A whole unprotected tail is cut like any new band when a drive comes to partner it.

init gives each unprotected tail one partition. band_slices reuses unattached slices that already fill a newly partnered
band, which is right for slices as fine as a fresh subdivision and wrong for that one partition: reused whole, a 36 TB
tail became one 36 TB zone, and a 20 TB drive added later ended inside it with 16 TB unused. These tests keep the
partition records init and add leave (Tracked), which the walks in test_zone_grid.py do not.
"""
import unittest
from types import SimpleNamespace
from unittest import mock

import test_zone_grid as zone_grid
import transcend_math as tm
import transcend_ops as ops
import transcend_ops_ext as ext
from test_partition_budget import Tracked, top_of
from test_zone_grid import FIXED_STANDARD, STANDARD_GB, TB, exact_gb, idema_gb


def widest(zones):
    return max(z["span_bytes"] for z in zones)


class TailReuseTests(unittest.TestCase):
    def test_a_drive_that_fills_a_whole_tail_opens_grid_zones_not_one(self):
        pool = Tracked([exact_gb(4000), exact_gb(40000)], "sdr")
        tail = [p for p in pool.state["drives"][1]["partitions"] if p["zone_idx"] is None]
        top = top_of(pool.state)
        self.assertEqual([(p["start_byte"], p["span_bytes"]) for p in tail], [(top, tm.usable_span(exact_gb(40000)) - top + tm.GPT_HEAD_BYTES)])
        pool.add(exact_gb(40000))
        opened = [z for z in pool.state["zones"] if z["start_byte"] >= top]
        self.assertEqual(sum(z["span_bytes"] for z in opened), tail[0]["span_bytes"])
        self.assertLessEqual(set(tm.grid_cut_points(top, top + tail[0]["span_bytes"])), {z["start_byte"] for z in opened})
        self.assertLessEqual(widest(opened), TB + tm.ALIGN_BYTES)
        pool.add(exact_gb(20000))
        self.assertEqual(pool.reached(), pool.optimum())

    def test_slices_no_wider_than_a_fresh_subdivision_are_reused(self):
        prev = tm.GPT_HEAD_BYTES
        bound = prev + tm.align_down(8 * TB)
        fresh = ops._subdivide_span(prev, bound - prev, tm.DEFAULT_MIN_ZONE_BYTES)
        finer = [piece for a, w in fresh for piece in ((a, tm.align_down(w // 2)), (a + tm.align_down(w // 2), w - tm.align_down(w // 2)))]
        for label, layout, expected in (("as fine", fresh, fresh), ("finer", finer, finer), ("one slice", [(prev, bound - prev)], fresh)):
            drive = {"drive_id": "d0", "partitions": [{"start_byte": a, "span_bytes": w, "zone_idx": None} for a, w in layout]}
            with self.subTest(layout=label):
                self.assertEqual(ext.band_slices(["d0"], {"d0": drive}, prev, bound, tm.DEFAULT_MIN_ZONE_BYTES, ops._subdivide_span),
                                 sorted(expected))

    def test_a_promotion_cuts_whole_tails_too(self):
        band = tm.usable_span(exact_gb(40000))
        state = {"pool": "trtest", "redundancy": "sdr", "min_zone_bytes": tm.DEFAULT_MIN_ZONE_BYTES, "zones": [],
                 "drives": [{"drive_id": did, "path": f"/dev/{did}", "partitions": [
                     {"part_num": 1, "part_path": f"/dev/{did}p1", "partuuid": f"guid-{did}", "start_byte": tm.GPT_HEAD_BYTES, "span_bytes": band,
                      "zone_idx": None}]} for did in ("d0", "d1")]}
        drives = [SimpleNamespace(drive_id=did, size_bytes=exact_gb(40000)) for did in ("d0", "d1")]
        pieces = ext.plan_upper_bands(state, drives, ops._subdivide_span)
        self.assertGreater(len(pieces), 8)
        self.assertEqual(sum(p["span_bytes"] for p in pieces), band)
        self.assertLessEqual(widest(pieces), TB + tm.ALIGN_BYTES)
        self.assertEqual([p["slots"]["d1"]["delete"] for p in pieces], [[[1, "guid-d1"]]] + [[]] * (len(pieces) - 1), "the one tail goes once")

    def test_standard_drives_reach_the_optimum_with_partition_records_kept(self):
        for size_of, seed in ((exact_gb, 20261217), (idema_gb, 20261218)):
            with mock.patch.object(zone_grid, "Pool", Tracked):
                for label, pool, _kind in zone_grid.walk(size_of, ("add", "replace"), seed, STANDARD_GB, FIXED_STANDARD):
                    gap = pool.optimum() - pool.reached()
                    with self.subTest(sizes=size_of.__name__, label=label):
                        self.assertGreaterEqual(gap, 0)
                        self.assertLessEqual(gap, pool.optimum() // 10000 if size_of is idema_gb else 0)


if __name__ == "__main__":
    unittest.main()
