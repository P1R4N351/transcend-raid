"""A drive's GPT holds 128 partitions, so no plan, add, replace or promotion may ask a drive for more.

sfdisk writes a 128-entry GPT. Given more partitions it writes the first 128, prints "All partitions used." and exits 0,
so the tool has to stay inside the limit itself. Zone boundaries follow a grid of standard drive capacities, and with
drives of 100 TB and more that grid alone can ask for more zones than a drive has partitions: sdr 12 + 61.44 + 122.88 +
122.88 TB once planned 142. A fresh plan therefore thins the grid until every drive holds at most
PLAN_PARTITION_BUDGET slices. A later add, replace or promotion cuts a newly opened band into no more zones than its
drives have free partitions, and leaves the band unprotected when one of them has none.
"""
import random
import unittest
from types import SimpleNamespace
from unittest import mock

import transcend_math as tm
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_sys as tsys
from test_zone_grid import TB, Pool, exact_gb

MIB = 1024 * 1024
GIANT_GB = (480, 2000, 4000, 6400, 12000, 16000, 26000, 36000, 44000, 61440, 102400, 122880)
WORST = ((12000, 61440, 122880, 122880), "sdr")
SEEDED = 120
FAR = 1 << 50


def specs(sizes_gb):
    return [tm.DriveSpec(f"d{i}", f"/dev/x{i}", exact_gb(gb)) for i, gb in enumerate(sizes_gb)]


def core(sizes_gb, mode):
    return tm._plan_core(specs(sizes_gb), mode, tm.DEFAULT_MIN_ZONE_BYTES)


def busiest(plan):
    """Slices a fresh plan puts on its busiest drive: one per zone it is in and one per unprotected tail."""
    counts = {}
    for zone in plan.zones:
        for did in zone.member_ids:
            counts[did] = counts.get(did, 0) + 1
    for tail in plan.unprotected_slices:
        counts[tail.drive_id] = counts.get(tail.drive_id, 0) + 1
    return max(counts.values(), default=0)


def giant_pools(seed):
    rng = random.Random(seed)
    pools = [WORST]
    for _ in range(SEEDED):
        mode = rng.choice(("sdr", "ddr"))
        pools.append((tuple(rng.choice(GIANT_GB) for _ in range(rng.randint(tm.min_drives_for_mode(mode), 10))), mode))
    return pools


def pad(drive, count):
    """Give a drive `count` partitions far above every zone: slices it already holds."""
    drive["partitions"] = [{"part_num": n + 1, "part_path": f"{drive['path']}p{n + 1}", "start_byte": FAR + n * MIB,
                            "span_bytes": MIB, "zone_idx": None} for n in range(count)]


def top_of(state):
    return max(z["start_byte"] + z["span_bytes"] for z in state["zones"])


def unlock(pool, size_gb):
    """What adding a drive of `size_gb` would open: (zones, tails, the drive's limit)."""
    limit = tm.GPT_HEAD_BYTES + tm.usable_span(exact_gb(size_gb))
    with mock.patch.object(ops, "_drive_present", return_value=True):
        zones, tails = ops._plan_tail_unlocks(pool.state, "new", limit)
    return zones, tails, limit


class Tracked(Pool):
    """A Pool that also keeps each drive's partition records, the way init and add leave them."""

    def __init__(self, sizes, mode):
        super().__init__(sizes, mode)
        plan = tm._plan_core([tm.DriveSpec(d["drive_id"], d["path"], d["size_bytes"]) for d in self.state["drives"]],
                             mode, tm.DEFAULT_MIN_ZONE_BYTES)
        for drive in self.state["drives"]:
            held = [(z.start_byte, z.span_bytes, z.zone_idx) for z in plan.zones if drive["drive_id"] in z.member_ids]
            held += [(t.start_byte, t.span_bytes, None) for t in plan.unprotected_slices if t.drive_id == drive["drive_id"]]
            drive["partitions"] = [{"start_byte": a, "span_bytes": s, "zone_idx": i} for a, s, i in held]

    def add(self, size):
        drive = self._new(size)
        limit = tm.GPT_HEAD_BYTES + tm.usable_span(size)
        assert limit > tm.GPT_HEAD_BYTES, "a drive reaches past the GPT head"
        with mock.patch.object(ops, "_drive_present", return_value=True):
            opened, _tails = ops._plan_tail_unlocks(self.state, drive["drive_id"], limit)
        covered = [z for z in self.state["zones"] if z["start_byte"] + z["span_bytes"] <= limit]
        for zone in covered:
            zone["members"].append({"drive_id": drive["drive_id"]})
        self._open(opened)
        drive["partitions"] = [{"start_byte": z["start_byte"], "span_bytes": z["span_bytes"], "zone_idx": z["zone_idx"]}
                               for z in covered + opened]
        self._settle(opened, drive["drive_id"])
        assert len(drive["partitions"]) == len(covered) + len(opened), "the new drive holds one slice per zone it joined"
        self.state["drives"].append(drive)

    def _settle(self, opened, new_id):
        """Give every existing partner of the opened zones its slice, as _ensure_tail_partition would."""
        by_id = {d["drive_id"]: d for d in self.state["drives"]}
        for zone in opened:
            lo, hi = zone["start_byte"], zone["start_byte"] + zone["span_bytes"]
            for did in zone["member_ids"]:
                if did in by_id and did != new_id:
                    kept = [p for p in by_id[did]["partitions"]
                            if p["zone_idx"] is not None or not (p["start_byte"] < hi and lo < p["start_byte"] + p["span_bytes"])]
                    by_id[did]["partitions"] = kept + [{"start_byte": lo, "span_bytes": hi - lo, "zone_idx": zone["zone_idx"]}]

    def replace(self, old_id, size):
        drive = self._new(size)
        old = next(d for d in self.state["drives"] if d["drive_id"] == old_id)
        assert size >= old["size_bytes"], "a replacement is at least as large"
        old["status"] = "replaced"
        write = mock.patch.object(ext, "write_gpt_partitions",
                                  side_effect=lambda dev, slices, **_: [f"{dev}p{i}" for i in range(1, len(slices) + 1)])
        with write, mock.patch.object(ops, "_drive_present", return_value=True):
            old_zones, widen, opened, _parts, record, _tails = ext._setup_new_drive_for_replace(
                pool="trtest", state=self.state, old_id=old_id, new_id=drive["drive_id"], real_new=drive["path"],
                size_bytes=size, serial="s", plan_tail_unlocks_fn=ops._plan_tail_unlocks)
        for zone in old_zones:
            zone["members"] = [{"drive_id": drive["drive_id"]} if m["drive_id"] == old_id else m for m in zone["members"]]
        for zone in widen:
            zone["members"].append({"drive_id": drive["drive_id"]})
        self._open(opened)
        drive["partitions"] = [{"start_byte": p["start_byte"], "span_bytes": p["span_bytes"], "zone_idx": -1}
                               for p in record["partitions"]]
        self._settle(opened, drive["drive_id"])
        self.state["drives"].append(drive)
        assert not any(m["drive_id"] == old_id for z in self.state["zones"] for m in z["members"]), "old drive left no slot"


class FreshPlanBudgetTests(unittest.TestCase):
    def test_no_fresh_plan_puts_more_slices_on_a_drive_than_the_budget(self):
        self.assertLess(tm.PLAN_PARTITION_BUDGET, tm.MAX_PARTITIONS)
        for sizes, mode in giant_pools(20261214):
            with self.subTest(sizes=sizes, mode=mode):
                self.assertLessEqual(busiest(core(sizes, mode)), tm.PLAN_PARTITION_BUDGET)

    def test_a_thinned_plan_still_protects_the_optimum(self):
        for sizes, mode in giant_pools(20261215)[:30]:
            pool = Pool([exact_gb(gb) for gb in sizes], mode)
            with self.subTest(sizes=sizes, mode=mode):
                self.assertEqual(pool.reached(), pool.optimum())

    def test_a_plan_inside_the_budget_keeps_every_grid_cut(self):
        rng = random.Random(20261216)
        sizes = tuple(gb for gb in GIANT_GB if gb <= 61440)
        pools = [((44000, 44000), "sdr"), ((61440, 61440, 61440), "ddr")]
        for _ in range(60):
            mode = rng.choice(("sdr", "ddr"))
            pools.append((tuple(rng.choice(sizes) for _ in range(rng.randint(tm.min_drives_for_mode(mode), 10))), mode))
        for picks, mode in pools:
            budgeted = core(picks, mode)
            with mock.patch.object(tm, "PLAN_PARTITION_BUDGET", 10 ** 6):
                unlimited = core(picks, mode)
            with self.subTest(picks=picks, mode=mode):
                self.assertLessEqual(busiest(budgeted), tm.PLAN_PARTITION_BUDGET)
                self.assertEqual(budgeted.zones, unlimited.zones)

    def test_an_over_budget_plan_takes_the_finest_grid_that_fits(self):
        sizes, mode = WORST
        plan = core(sizes, mode)
        spans = sorted(((d, tm.usable_span(d.size_bytes)) for d in specs(sizes)), key=lambda item: (item[1], item[0].drive_id))
        tiers, tails = tm._build_raw_tiers(spans, tm.min_drives_for_mode(mode))
        budget = tm.PLAN_PARTITION_BUDGET - max(sum(1 for t in tails if t.drive_id == d.drive_id) for d, _ in spans)
        counts = [len(tm._subdivide_with(tiers, tm.DEFAULT_MIN_ZONE_BYTES, cuts)) for cuts in tm.GRID_THINNING]
        chosen = next(i for i, count in enumerate(counts) if count <= budget)
        self.assertEqual(list(tm.GRID_THINNING), sorted(tm.GRID_THINNING, reverse=True))
        self.assertGreater(counts[0], tm.MAX_PARTITIONS)
        self.assertGreater(chosen, 0)
        self.assertEqual(len(plan.zones), counts[chosen])

    def test_tail_slices_count_against_the_budget(self):
        sizes, mode = (4000, 4000, 16000), "sdr"
        zones = len(core(sizes, mode).zones)
        self.assertEqual(busiest(core(sizes, mode)), zones + 1)
        with mock.patch.object(tm, "PLAN_PARTITION_BUDGET", zones):
            self.assertLessEqual(busiest(core(sizes, mode)), zones)


class SplitSpanLimitTests(unittest.TestCase):
    def test_max_pieces_bounds_the_pieces(self):
        start = tm.GPT_HEAD_BYTES
        for span_tb, limit in ((7.6, 1), (7.6, 2), (7.6, 3), (40, 8), (40, 33), (0.3, 4)):
            span = tm.align_down(int(span_tb * TB))
            pieces = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, 8, max_pieces=limit)
            with self.subTest(span_tb=span_tb, limit=limit):
                self.assertLessEqual(len(pieces), limit)
                self.assertEqual(sum(w for _, w in pieces), span)
                self.assertEqual([a for a, _ in pieces], [start] + [a + w for a, w in pieces[:-1]])

    def test_a_cut_limit_thins_to_grid_points(self):
        start, span = tm.GPT_HEAD_BYTES, tm.align_down(60 * TB)
        grid = set(tm.grid_cut_points(start, start + span))
        for cuts in (0, 1, 8, 24):
            inner = {a for a, _ in tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, 1, max_cuts=cuts)[1:]}
            with self.subTest(cuts=cuts):
                self.assertLessEqual(len(inner), cuts)
                self.assertEqual(bool(inner), cuts > 0)
                self.assertLessEqual(inner, grid)


class AddSlotTests(unittest.TestCase):
    def test_an_add_cuts_a_band_into_no_more_zones_than_a_partner_has_free_partitions(self):
        for held, most in ((0, None), (120, 8), (127, 1)):
            pool = Pool([exact_gb(4000), exact_gb(40000)], "sdr")
            pad(pool.state["drives"][1], held)
            zones, tails, limit = unlock(pool, 40000)
            with self.subTest(held=held):
                if most is None:
                    self.assertGreater(len(zones), 8)
                else:
                    self.assertLessEqual(len(zones), most)
                self.assertEqual(sum(z["span_bytes"] for z in zones), limit - top_of(pool.state))
                self.assertEqual(tails, [])

    def test_a_band_stays_unprotected_when_a_partner_has_no_free_partition(self):
        pool = Pool([exact_gb(4000), exact_gb(40000)], "sdr")
        pad(pool.state["drives"][1], tm.MAX_PARTITIONS)
        zones, tails, limit = unlock(pool, 40000)
        top = top_of(pool.state)
        self.assertEqual(zones, [])
        self.assertEqual(sorted((t["drive_id"], t["start_byte"], t["span_bytes"]) for t in tails),
                         [("d1", top, limit - top), ("new", top, limit - top)])

    def test_the_new_drive_counts_the_zones_it_already_covers(self):
        pool = Pool([exact_gb(gb) for gb in (36000, 36000, 61440, 61440, 122880)], "sdr")
        covered = len(pool.state["zones"])
        zones, _tails, limit = unlock(pool, 122880)
        top = top_of(pool.state)
        unlimited = ops._subdivide_span(top, limit - top, pool.state["min_zone_bytes"])
        self.assertGreater(covered + len(unlimited), tm.MAX_PARTITIONS)
        self.assertGreaterEqual(len(zones), 1)
        self.assertLessEqual(covered + len(zones), tm.MAX_PARTITIONS)
        self.assertEqual(sum(z["span_bytes"] for z in zones), limit - top)

    def test_a_quarantined_slice_splits_a_tail_and_both_bands_share_the_free_partitions(self):
        pool = Pool([exact_gb(4000), exact_gb(40000)], "sdr")
        d1 = pool.state["drives"][1]
        pad(d1, 118)
        bad = (tm.align_down(20 * TB), 1024 * MIB)
        d1["partitions"].append({"part_num": 119, "part_path": "/dev/x1p119", "start_byte": bad[0], "span_bytes": bad[1],
                                 "zone_idx": None, "reclaim_failed": True})
        free = tm.MAX_PARTITIONS - len(d1["partitions"])
        zones, _tails, _limit = unlock(pool, 40000)
        below = [z for z in zones if z["start_byte"] + z["span_bytes"] <= bad[0]]
        above = [z for z in zones if z["start_byte"] >= bad[0] + bad[1]]
        self.assertEqual(len(below) + len(above), len(zones))
        self.assertTrue(below and above)
        self.assertLessEqual(len(zones), free)

    def test_adds_up_to_122_tb_never_ask_a_drive_for_more_partitions_than_its_gpt_holds(self):
        pool = Tracked([exact_gb(4000), exact_gb(122880)], "sdr")
        for gb in (16000, 36000, 61440, 102400, 122880, 122880):
            pool.add(exact_gb(gb))
            with self.subTest(added=gb):
                self.assertLessEqual(max(len(d["partitions"]) for d in pool.state["drives"]), tm.MAX_PARTITIONS)
                self.assertEqual(pool.reached(), pool.optimum())

    def test_ensure_tail_partition_refuses_when_every_partition_number_is_taken(self):
        drive = {"drive_id": "d0", "path": "/dev/x0", "partitions": []}
        pad(drive, tm.MAX_PARTITIONS)
        with mock.patch.object(ops, "append_gpt_partition") as append, mock.patch.object(ops, "delete_gpt_partition") as delete:
            with self.assertRaisesRegex(ops.TranscendSysError, "no free GPT partition number on d0"):
                ops._ensure_tail_partition(drive, 4 * MIB, 64 * MIB, "trtest")
        append.assert_not_called()
        delete.assert_not_called()
        drive["partitions"].pop(76)
        with mock.patch.object(ops, "append_gpt_partition", return_value="/dev/x0p77") as append:
            self.assertEqual(ops._ensure_tail_partition(drive, 4 * MIB, 64 * MIB, "trtest"), ("/dev/x0p77", 77))
        append.assert_called_once()

    def test_write_gpt_partitions_refuses_more_partitions_than_a_gpt_holds(self):
        slices = [(4 * MIB + n * MIB, MIB) for n in range(tm.MAX_PARTITIONS + 1)]
        with mock.patch.object(tsys, "run_cmd") as run:
            with self.assertRaisesRegex(tsys.TranscendSysError, "would need 129 partitions"):
                tsys.write_gpt_partitions("/dev/x0", slices, label_prefix="trtest_d0")
        run.assert_not_called()
        with mock.patch.object(tsys, "run_cmd") as run, mock.patch.object(tsys.os.path, "exists", return_value=True):
            paths = tsys.write_gpt_partitions("/dev/x0", slices[:-1], label_prefix="trtest_d0")
        self.assertEqual(len(paths), tm.MAX_PARTITIONS)
        run.assert_called()


class PromotionSlotTests(unittest.TestCase):
    def promote(self, held):
        assert 0 <= held <= tm.MAX_PARTITIONS, "a drive holds at most a GPT's worth of partitions"
        state = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/mnt/test", "unprotected_tails": [],
                 "min_zone_bytes": tm.DEFAULT_MIN_ZONE_BYTES, "zones": [],
                 "drives": [{"drive_id": did, "path": f"/dev/{did}", "partitions": []} for did in ("d0", "d1")]}
        pad(state["drives"][0], held)
        drives = [SimpleNamespace(drive_id=did, size_bytes=exact_gb(40000)) for did in ("d0", "d1")]

        def ensure(drive, start, span, _pool):
            number = len(drive["partitions"]) + 1
            drive["partitions"].append({"part_num": number, "part_path": f"{drive['path']}p{number}", "start_byte": start,
                                        "span_bytes": span, "zone_idx": None})
            return f"{drive['path']}p{number}", number

        with mock.patch.object(ext, "create_md_zone", return_value="/dev/md/new"), mock.patch.object(ext, "run_cmd"):
            ext.promote_upper_bands(pool="trtest", state=state, online_drives=drives,
                                    subdivide_span_fn=ops._subdivide_span, ensure_tail_partition_fn=ensure)
        assert all(z["raid_level"] == "raid1" and z["raid_devices"] == 2 for z in state["zones"]), "two drives make mirrors"
        return state

    def test_a_promotion_cuts_a_band_into_no_more_zones_than_its_drives_have_free_partitions(self):
        band = tm.usable_span(exact_gb(40000))
        for held, most in ((0, None), (120, 8)):
            state = self.promote(held)
            with self.subTest(held=held):
                if most is None:
                    self.assertGreater(len(state["zones"]), 8)
                else:
                    self.assertLessEqual(len(state["zones"]), most)
                self.assertEqual(sum(z["span_bytes"] for z in state["zones"]), band)
                self.assertLessEqual(len(state["drives"][0]["partitions"]), tm.MAX_PARTITIONS)
                self.assertEqual(state["unprotected_tails"], [])

    def test_a_promotion_leaves_a_band_unprotected_without_a_free_partition(self):
        state = self.promote(tm.MAX_PARTITIONS)
        band = tm.usable_span(exact_gb(40000))
        self.assertEqual(state["zones"], [])
        self.assertEqual(sorted((t["drive_id"], t["start_byte"], t["span_bytes"]) for t in state["unprotected_tails"]),
                         [("d0", tm.GPT_HEAD_BYTES, band), ("d1", tm.GPT_HEAD_BYTES, band)])


if __name__ == "__main__":
    unittest.main()
