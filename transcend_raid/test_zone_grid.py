"""Zone boundaries fall where standard drive sizes end, so add and replace converge on the fresh plan's layout.

BeyondRAID reaches the optimum after a drive change by relaying zones out across free regions. TranscendRAID widens every
existing zone the new drive reaches and opens new zones above the old top. That reaches the same optimum only when the
new drive ends on a zone boundary. Zones are cut where drives of standard capacities end: every whole number of decimal
terabytes, 0.25 and 0.5 TB, and the enterprise SSD sizes doubling from 0.48 TB and from 0.4 TB. A drive of another size
(0.32, 1.2 or 2.5 TB, say) can still end inside a zone; that zone cannot take it, and the part of the drive below its end
inside that zone stays unused until zones can be split.
Removal shrinks each zone the way a fresh plan of the remaining drives would, so it loses nothing.

Pool drives the real planning code: plan_zones, ops._plan_tail_unlocks, ext._setup_new_drive_for_replace (disk writes
mocked) and removal.rebuilt_zone. It mirrors two short command rules: cmd_add widens every zone ending at or below the
new drive's limit, and _apply_replace_zones swaps the old drive's slots and widens the zones the replacement reaches.
"""
import random
import unittest
from unittest import mock

import transcend_math as tm
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_remove_resume as removal

TB = 10 ** 12
MIB = 1024 * 1024
PARITY = {"sdr": 1, "ddr": 2}
SIZES_TB = (1, 2, 3, 4, 6, 8, 10, 12, 16)
SEQUENCES = 30
MAX_STEPS = 4
FIXED = (((16, 2, 12, 12), (("add", 6), ("add", 4), ("add", 1)), "sdr"),
         ((12, 12, 12, 2), (("add", 3), ("add", 10), ("add", 1)), "ddr"),
         ((4, 4), (("add", 3),), "sdr"))
# Standard capacities in decimal GB: HDDs, 0.25/0.5 TB drives and enterprise SSDs (doubling from 0.48 and 0.4 TB).
STANDARD_GB = (250, 480, 500, 960, 1000, 1600, 1920, 2000, 3000, 3200, 3840, 4000, 6000, 6400, 7680, 8000, 10000,
               12000, 12800, 14000, 15360, 16000, 18000, 20000, 22000, 24000, 26000, 28000, 30000, 30720, 32000, 36000)
# Five standard-size cases, and a 24 TB tier holding more than 32 cut points.
FIXED_STANDARD = (((2000, 2000), (("add", 500),), "sdr"), ((4000, 4000), (("add", 3840),), "sdr"),
                  ((8000, 8000, 8000), (("add", 7680),), "ddr"), ((2000, 4000, 4000), (("replace", 3840),), "sdr"),
                  ((4000, 8000, 8000, 8000), (("replace", 7680),), "ddr"),
                  ((24000, 24000), (("add", 14000), ("add", 3840), ("add", 1920)), "sdr"))


def idema(tb):
    """IDEMA LBA1-03 capacity in bytes of a drive sold as `tb` decimal terabytes."""
    return 512 * (97_696_368 + 1_953_504 * (tb * 1000 - 50))


def exact(tb):
    return tb * TB


def idema_gb(gb):
    """IDEMA LBA1-03 capacity in bytes of a drive sold as `gb` decimal gigabytes."""
    return 512 * (97_696_368 + 1_953_504 * (gb - 50))


def exact_gb(gb):
    return gb * 10 ** 9


class Pool:
    """A pool's zones and drives, changed only through the real planning code."""

    def __init__(self, sizes, mode):
        assert mode in PARITY and len(sizes) >= tm.min_drives_for_mode(mode), "a valid starting pool"
        drives = [tm.DriveSpec(f"d{i}", f"/dev/x{i}", s) for i, s in enumerate(sizes)]
        plan = tm.plan_zones(drives, mode)
        self.mode, self.serial = mode, len(sizes)
        self.state = {"redundancy": mode, "min_zone_bytes": tm.DEFAULT_MIN_ZONE_BYTES, "next_zone_idx": len(plan.zones),
                      "unprotected_tails": [],
                      "zones": [{"zone_idx": z.zone_idx, "start_byte": z.start_byte, "span_bytes": z.span_bytes,
                                 "members": [{"drive_id": d} for d in z.member_ids]} for z in plan.zones],
                      "drives": [{"drive_id": d.drive_id, "path": d.path, "size_bytes": d.size_bytes,
                                  "status": "online", "partitions": []} for d in drives]}
        assert self.reached() == self.optimum(), "a fresh plan starts at the optimum"

    def active(self):
        return [d for d in self.state["drives"] if d["status"] == "online"]

    def _new(self, size):
        self.serial += 1
        return {"drive_id": f"n{self.serial}", "path": f"/dev/y{self.serial}", "size_bytes": size, "status": "online",
                "partitions": []}

    def _open(self, unlock):
        self.state["zones"] += [{"zone_idx": u["zone_idx"], "start_byte": u["start_byte"], "span_bytes": u["span_bytes"],
                                 "members": [{"drive_id": d} for d in u["member_ids"]]} for u in unlock]

    def add(self, size):
        drive = self._new(size)
        limit = tm.GPT_HEAD_BYTES + tm.usable_span(size)
        with mock.patch.object(ops, "_drive_present", return_value=True):
            unlock, _tails = ops._plan_tail_unlocks(self.state, drive["drive_id"], limit)
        for zone in self.state["zones"]:
            if zone["start_byte"] + zone["span_bytes"] <= limit:
                zone["members"].append({"drive_id": drive["drive_id"]})
        self._open(unlock)
        self.state["drives"].append(drive)

    def replace(self, old_id, size):
        drive = self._new(size)
        old = next(d for d in self.state["drives"] if d["drive_id"] == old_id)
        assert size >= old["size_bytes"], "a replacement is at least as large"
        old["status"] = "replaced"
        write = mock.patch.object(ext, "write_gpt_partitions",
                                  side_effect=lambda dev, slices, **_: [f"{dev}p{i}" for i in range(1, len(slices) + 1)])
        with write, mock.patch.object(ops, "_drive_present", return_value=True):
            old_zones, widen, unlock, _parts, _rec, _tails = ext._setup_new_drive_for_replace(
                pool="trtest", state=self.state, old_id=old_id, new_id=drive["drive_id"], real_new=drive["path"],
                size_bytes=size, serial="s", plan_tail_unlocks_fn=ops._plan_tail_unlocks)
        for zone in old_zones:
            zone["members"] = [{"drive_id": drive["drive_id"]} if m["drive_id"] == old_id else m for m in zone["members"]]
        for zone in widen:
            zone["members"].append({"drive_id": drive["drive_id"]})
        self._open(unlock)
        self.state["drives"].append(drive)
        assert not any(m["drive_id"] == old_id for z in self.state["zones"] for m in z["members"]), "old drive left no slot"

    def remove(self, drive_id):
        kept = []
        for zone in self.state["zones"]:
            if any(m["drive_id"] == drive_id for m in zone["members"]):
                target = removal.rebuilt_zone(self.state, zone, drive_id)
                kept += [target] if target is not None else []
            else:
                kept.append(zone)
        self.state["zones"] = kept
        next(d for d in self.state["drives"] if d["drive_id"] == drive_id)["status"] = "removed"

    def optimum(self):
        spans = sorted(tm.usable_span(d["size_bytes"]) for d in self.active())
        k = PARITY[self.mode]
        return sum(spans[:-k]) if len(spans) > k else 0

    def reached(self):
        k = PARITY[self.mode]
        return sum((len(z["members"]) - k) * z["span_bytes"] for z in self.state["zones"]
                   if len(z["members"]) >= tm.min_drives_for_mode(self.mode))


def walk(size_of, kinds, seed, sizes=SIZES_TB, fixed=FIXED):
    """Yield (label, pool, step) after every step of fixed and seeded sequences limited to `kinds`."""
    assert kinds and set(kinds) <= {"add", "replace", "remove"}, "known change kinds"
    assert SEQUENCES > 0 and MAX_STEPS > 0, "a non-empty walk"
    rng = random.Random(seed)
    plans = [(start, steps, mode) for start, steps, mode in fixed if all(k in kinds for k, _ in steps)]
    for _ in range(SEQUENCES):
        mode = rng.choice(("sdr", "ddr"))
        plans.append((tuple(rng.choice(sizes) for _ in range(rng.randint(tm.min_drives_for_mode(mode), 5))),
                      tuple((rng.choice(kinds), rng.choice(sizes)) for _ in range(rng.randint(1, MAX_STEPS))), mode))
    for start, steps, mode in plans:
        pool = Pool([size_of(t) for t in start], mode)
        for kind, tb in steps:
            active = pool.active()
            if kind == "remove" and len(active) <= tm.min_drives_for_mode(mode):
                continue
            if kind == "add":
                pool.add(size_of(tb))
            elif kind == "replace":
                old = active[tb % len(active)]
                pool.replace(old["drive_id"], max(size_of(tb), old["size_bytes"]))
            else:
                pool.remove(active[tb % len(active)]["drive_id"])
            yield f"{mode} {start} {steps}", pool, kind


class ZoneGridTests(unittest.TestCase):
    def test_pieces_tile_the_span_and_reach_the_target(self):
        start, span = tm.GPT_HEAD_BYTES, 7 * TB + 123 * MIB
        for target in (1, 3, 8, 17):
            pieces = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, target)
            with self.subTest(target=target):
                self.assertEqual(sum(w for _, w in pieces), span)
                self.assertEqual([a for a, _ in pieces], [start] + [a + w for a, w in pieces[:-1]])
                self.assertGreaterEqual(len(pieces), target)
                self.assertTrue(all(w >= tm.DEFAULT_MIN_ZONE_BYTES for _, w in pieces))

    def test_every_piece_is_at_least_the_minimum_zone(self):
        # Two grid points 1 TB apart under a 1 TiB minimum zone once made two 1 TB pieces.
        rng = random.Random(20261210)
        cases = [(tm.GPT_HEAD_BYTES, 6 * TB, 1024 ** 4, 4)]
        for _ in range(300):
            min_zone = rng.choice((tm.DEFAULT_MIN_ZONE_BYTES, 9 * TB // 10, 1024 ** 4, 3 * TB // 2, 5 * TB // 2))
            span = tm.align_down(rng.randint(min_zone + tm.ALIGN_BYTES, 60 * TB))
            cases.append((tm.align_down(rng.randint(tm.GPT_HEAD_BYTES, 20 * TB)), span, min_zone, rng.randint(1, 8)))
        for start, span, min_zone, target in cases:
            pieces = tm.split_span(start, span, min_zone, target)
            with self.subTest(start=start, span=span, min_zone=min_zone, target=target):
                self.assertEqual(sum(w for _, w in pieces), span)
                self.assertGreaterEqual(min(w for _, w in pieces), min_zone)

    def test_no_piece_is_wider_than_an_even_split_would_leave(self):
        for start_tb, span_tb, target in ((0, 2.5, 3), (0.3, 7.6, 8), (1.2, 3.9, 5), (0, 12.2, 2)):
            start = tm.GPT_HEAD_BYTES + int(start_tb * TB)
            span = int(span_tb * TB) // tm.ALIGN_BYTES * tm.ALIGN_BYTES
            grid = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, target)
            even = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, target, grid=False)
            with self.subTest(start_tb=start_tb, span_tb=span_tb, target=target):
                self.assertLessEqual(max(w for _, w in grid), max(w for _, w in even))
                self.assertTrue(set(tm.grid_cut_points(start, start + span)) <= {a for a, _ in grid})

    def test_every_interior_grid_point_is_a_boundary(self):
        start, span = tm.GPT_HEAD_BYTES, tm.usable_span(idema(8))
        cuts = {a for a, _ in tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, 8)}
        for size in [k * TB for k in range(1, 8)] + [cap for cap in tm.LADDER_BYTES if cap < 8 * TB]:
            with self.subTest(drive_bytes=size):
                self.assertIn(tm.GPT_HEAD_BYTES + tm.usable_span(size), cuts)

    def test_no_sliver_beside_a_drive_that_ends_just_past_a_grid_point(self):
        start, span = tm.GPT_HEAD_BYTES, tm.usable_span(idema(4))
        pieces = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, 1)
        self.assertNotIn(tm.GPT_HEAD_BYTES + tm.usable_span(4 * TB), {a for a, _ in pieces})
        self.assertGreater(min(w for _, w in pieces), tm.GRID_SLIVER_BYTES)

    def test_grid_points_past_the_cut_limit_are_thinned_to_grid_points(self):
        start, span = tm.GPT_HEAD_BYTES, 100 * TB
        points = tm.grid_cut_points(start, start + span)
        pieces = tm.split_span(start, span, tm.DEFAULT_MIN_ZONE_BYTES, 1)
        self.assertGreater(len(points), tm.GRID_MAX_CUTS)
        self.assertLessEqual(len(pieces), tm.GRID_MAX_CUTS + 1)
        self.assertTrue(all(a in points for a, _ in pieces[1:]))

    def test_adding_whole_terabyte_drives_reaches_the_fresh_optimum(self):
        for label, pool, _kind in walk(exact, ("add",), 20261206):
            with self.subTest(sequence=label):
                self.assertEqual(pool.optimum() - pool.reached(), 0)

    def test_replacing_with_whole_terabyte_drives_reaches_the_fresh_optimum(self):
        for label, pool, _kind in walk(exact, ("replace",), 20261207):
            with self.subTest(sequence=label):
                self.assertEqual(pool.optimum() - pool.reached(), 0)

    def test_adding_and_replacing_standard_drives_reaches_the_fresh_optimum(self):
        for label, pool, _kind in walk(exact_gb, ("add", "replace"), 20261211, STANDARD_GB, FIXED_STANDARD):
            with self.subTest(sequence=label):
                self.assertEqual(pool.optimum() - pool.reached(), 0)

    def test_mixed_changes_with_idema_standard_drives_stay_within_a_sliver_of_the_optimum(self):
        for label, pool, _kind in walk(idema_gb, ("add", "replace", "remove"), 20261212, STANDARD_GB, FIXED_STANDARD):
            with self.subTest(sequence=label):
                gap = pool.optimum() - pool.reached()
                self.assertGreaterEqual(gap, 0)
                self.assertLessEqual(gap, pool.optimum() // 2000)

    def test_removing_a_drive_never_loses_capacity(self):
        for label, pool, _kind in walk(idema, ("remove",), 20261208):
            with self.subTest(sequence=label):
                self.assertEqual(pool.optimum() - pool.reached(), 0)

    def test_mixed_changes_with_idema_whole_terabyte_drives_stay_within_a_sliver_of_the_optimum(self):
        # IDEMA drives end ~0.08% past their nominal whole-terabyte size. Measured worst single change: 0.01%.
        for label, pool, _kind in walk(idema, ("add", "replace", "remove"), 20261209):
            with self.subTest(sequence=label):
                gap = pool.optimum() - pool.reached()
                self.assertGreaterEqual(gap, 0)
                self.assertLessEqual(gap, pool.optimum() // 2000)


if __name__ == "__main__":
    unittest.main()
