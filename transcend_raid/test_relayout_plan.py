"""Relayout planning closes the capacity a drive strands when it ends inside a zone it cannot join.

A drive of a size the zone grid does not anticipate (0.32, 2.5 or 9.6 TB, say) ends inside a zone. Splitting that zone
at the drive's end lets the drive join the piece below, which a fresh plan of the same drives would also do. These
tests drive simulated pools through the real planning code (test_zone_grid.Pool) and apply each planned split to the
simulated state the way an executed split would leave it.
"""
import unittest
from unittest import mock

import transcend_math as tm
import transcend_ops as ops
import transcend_relayout as relayout
from test_zone_grid import FIXED_STANDARD, STANDARD_GB, Pool, exact_gb, idema_gb, walk

MIB = 1024 * 1024
GIB = 1024 * MIB
# Sizes in decimal GB that no ladder anticipates: old HDDs, 10K SAS drives and odd sizes.
ODD_GB = (160, 320, 640, 1200, 1800, 2400, 2500, 4500, 9600)
FIXED_ODD = (((2000, 2000), (("add", 320),), "sdr"), ((4000, 4000, 4000), (("add", 2500),), "ddr"),
             ((2000, 4000, 4000), (("replace", 2400),), "sdr"))


def apply(pool, plan):
    """Replace the planned zone by its pieces in the simulated pool, as an executed split leaves it."""
    zone = next(z for z in pool.state["zones"] if z["zone_idx"] == plan["zone_idx"])
    first = pool.state["next_zone_idx"]
    pool.state["zones"].remove(zone)
    for i, piece in enumerate(plan["pieces"]):
        pool.state["zones"].append({"zone_idx": zone["zone_idx"] if i == 0 else first + i - 1,
                                    "start_byte": piece["start_byte"], "span_bytes": piece["span_bytes"],
                                    "members": [{"drive_id": d} for d in piece["member_ids"]]})
    pool.state["next_zone_idx"] = first + len(plan["pieces"]) - 1


def settle(pool):
    """Apply the best split until none is worth making; return how many were applied."""
    for count in range(tm.MAX_ZONES):
        plan = relayout.next_split(pool.state)
        if plan is None:
            return count
        apply(pool, plan)
    raise AssertionError("relayout did not settle")


def zone(idx, start, span, members):
    return {"zone_idx": idx, "start_byte": start, "span_bytes": span, "members": [{"drive_id": d} for d in members]}


def drive(did, size, partitions=0):
    """A drive record holding `partitions` unattached slices far above any zone the tests build."""
    far = 1 << 50
    return {"drive_id": did, "path": f"/dev/{did}", "size_bytes": size, "status": "online",
            "partitions": [{"part_num": n + 1, "start_byte": far + n * MIB, "span_bytes": MIB, "zone_idx": None}
                           for n in range(partitions)]}


def end_size(end):
    """A drive size whose usable area ends exactly at the aligned offset `end`."""
    assert end % tm.ALIGN_BYTES == 0, "an aligned end"
    return end + tm.GPT_TAIL_BYTES


def two_zones(members_and_sizes, extra, min_zone=tm.DEFAULT_MIN_ZONE_BYTES, span=GIB):
    """A pool whose zone 0 is [GPT head, + span) and zone 1 the span above it, both on `members_and_sizes`, plus
    `extra` drives. A pool needs a second zone to split one: btrfs cannot remove its only device."""
    drives = [drive(d, size) for d, size in members_and_sizes] + list(extra)
    names = [d for d, _ in members_and_sizes]
    zones = [zone(0, tm.GPT_HEAD_BYTES, span, names), zone(1, tm.GPT_HEAD_BYTES + span, span, names)]
    return {"redundancy": "sdr", "min_zone_bytes": min_zone, "zones": zones, "drives": drives}


class RelayoutPlanTests(unittest.TestCase):
    def test_a_drive_ending_inside_a_zone_splits_it_at_its_end(self):
        pool = Pool([exact_gb(2000), exact_gb(2000)], "sdr")
        pool.add(exact_gb(320))
        new_id = pool.state["drives"][-1]["drive_id"]
        end = tm.GPT_HEAD_BYTES + tm.usable_span(exact_gb(320))
        self.assertGreater(pool.optimum() - pool.reached(), 0)
        plan = relayout.next_split(pool.state)
        self.assertIsNotNone(plan)
        low = next(p for p in plan["pieces"] if p["start_byte"] + p["span_bytes"] == end)
        self.assertIn(new_id, low["member_ids"])
        apply(pool, plan)
        self.assertEqual(pool.optimum() - pool.reached(), 0)
        self.assertIsNone(relayout.next_split(pool.state))

    def test_relayout_after_off_ladder_changes_leaves_only_slivers(self):
        # Without relayout these sizes strand up to 8.75% (planner simulator, 400 sequences). Measured worst after
        # relayout on this walk: 0.00009% (60 steps, 10 splits).
        for label, pool, _kind in walk(exact_gb, ("add", "replace"), 20261213, ODD_GB, FIXED_ODD):
            settle(pool)
            with self.subTest(sequence=label):
                gap = pool.optimum() - pool.reached()
                self.assertGreaterEqual(gap, 0)
                self.assertLessEqual(gap, pool.optimum() // 10000)

    def test_a_drive_ending_just_below_a_zone_top_is_cut_one_minimum_zone_lower(self):
        min_zone, start = 64 * MIB, tm.GPT_HEAD_BYTES
        end = start + GIB - 16 * MIB
        state = two_zones((("a", 4 * GIB), ("b", 4 * GIB)), [drive("c", end_size(end))], min_zone)
        plan = relayout.next_split(state)
        self.assertIsNotNone(plan)
        cut = tm.align_down(start + GIB - min_zone)
        self.assertEqual([p["start_byte"] for p in plan["pieces"]], [start, cut])
        self.assertEqual(plan["pieces"][0]["member_ids"], ["a", "b", "c"])
        self.assertLess(end - cut, min_zone + tm.ALIGN_BYTES)

    def test_no_piece_is_narrower_than_the_minimum_zone(self):
        min_zone, start = 64 * MIB, tm.GPT_HEAD_BYTES
        extra = [drive("c", end_size(start + 32 * MIB)), drive("d", end_size(start + 512 * MIB))]
        plan = relayout.next_split(two_zones((("a", 4 * GIB), ("b", 4 * GIB)), extra, min_zone))
        self.assertIsNotNone(plan)
        self.assertEqual([p["start_byte"] for p in plan["pieces"]], [start, start + 512 * MIB])
        self.assertTrue(all(p["span_bytes"] >= min_zone for p in plan["pieces"]))

    def test_a_sliver_past_a_boundary_is_not_worth_a_split(self):
        start = tm.GPT_HEAD_BYTES
        state = two_zones((("a", 4000 * GIB), ("b", 4000 * GIB)), [drive("c", end_size(start + 4 * GIB))],
                          span=1000 * GIB)
        self.assertIsNotNone(relayout.plan_split(state, state["zones"][0]))
        self.assertEqual(relayout.relayout_plan(state), [])

    def test_a_drive_that_only_overruns_a_boundary_is_on_it(self):
        # An IDEMA 12.8 TB drive ends 2.50 GB past the 12.8 TB grid point, 1.25% into the 200 GB zone above it.
        pool = Pool([exact_gb(2000), exact_gb(15360), exact_gb(30000)], "sdr")
        pool.add(idema_gb(12800))
        self.assertEqual(relayout.relayout_plan(pool.state), [])
        self.assertLessEqual(pool.optimum() - pool.reached(), pool.optimum() // 2000)

    def test_standard_drives_need_no_split(self):
        for size_of in (exact_gb, idema_gb):
            for label, pool, _kind in walk(size_of, ("add", "replace", "remove"), 20261214, STANDARD_GB,
                                           FIXED_STANDARD):
                with self.subTest(sizes=size_of.__name__, sequence=label):
                    self.assertEqual(relayout.relayout_plan(pool.state), [])

    def test_a_split_never_takes_a_drive_past_128_partitions(self):
        start = tm.GPT_HEAD_BYTES
        for held, blocked in ((127, None), (128, "partition limit on a")):
            members = (("a", 4 * GIB), ("b", 4 * GIB))
            state = two_zones(members, [drive("c", end_size(start + 512 * MIB))])
            state["drives"][0] = drive("a", 4 * GIB, held)
            with self.subTest(partitions_held=held):
                self.assertEqual([p["blocked"] for p in relayout.relayout_plan(state)], [blocked])

    def test_a_split_never_takes_the_pool_past_max_zones(self):
        start = tm.GPT_HEAD_BYTES
        for zones, blocked in ((tm.MAX_ZONES - 1, None), (tm.MAX_ZONES, "zone limit")):
            members = (("a", 1024 * GIB), ("b", 1024 * GIB))
            state = two_zones(members, [drive("c", end_size(start + 512 * MIB))])
            state["zones"] += [zone(i, start + i * GIB, GIB, ("a", "b")) for i in range(2, zones)]
            with self.subTest(zones=zones):
                self.assertEqual([p["blocked"] for p in relayout.relayout_plan(state)], [blocked])

    def test_a_single_zone_pool_cannot_split(self):
        # Btrfs refuses to remove a filesystem's only writable device.
        state = two_zones((("a", 4 * GIB), ("b", 4 * GIB)), [drive("c", end_size(tm.GPT_HEAD_BYTES + 512 * MIB))])
        del state["zones"][1]
        self.assertEqual([p["blocked"] for p in relayout.relayout_plan(state)], ["single zone"])

    def test_a_drive_holding_a_slice_in_the_zone_stays_out_of_the_split(self):
        # A drive whose slice of the zone is quarantined, released for a reclaim, or assigned to
        # another zone neither joins a piece nor sets a cut.
        start, members = tm.GPT_HEAD_BYTES, (("a", 4 * GIB), ("b", 4 * GIB))
        held = {"reclaim_failed": {"reclaim_failed": True}, "md_failure": {"md_failure": {"zone_idx": 0}},
                "released": {"released_md_uuid": "f00d:f00d:f00d:f00d"}, "assigned": {"zone_idx": 7}}
        for kind, marks in held.items():
            slice_ = dict({"part_num": 1, "start_byte": start, "span_bytes": GIB, "zone_idx": None}, **marks)
            failed_out = dict(drive("d", 4 * GIB), partitions=[slice_])
            with self.subTest(kind=kind, case="joiner"):
                plan = relayout.next_split(two_zones(members, [drive("c", end_size(start + 256 * MIB)), failed_out]))
                self.assertIsNotNone(plan)
                self.assertTrue(all("d" not in p["member_ids"] for p in plan["pieces"]))
            own_end = dict(drive("e", end_size(start + 512 * MIB)), partitions=[dict(slice_, span_bytes=512 * MIB)])
            with self.subTest(kind=kind, case="its own end"):
                self.assertEqual(relayout.relayout_plan(two_zones(members, [own_end])), [])

    def test_a_replaced_unattached_slice_is_counted_net(self):
        # A joining drive's unattached slice under its new piece is replaced, and a part of that
        # slice outside the piece comes back as a slice of its own.
        start = tm.GPT_HEAD_BYTES
        top = start + GIB + 512 * MIB
        cases = ((start + GIB, 128, None), (start + GIB - 256 * MIB, 128, "partition limit on c"),
                 (start + GIB - 256 * MIB, 127, None))
        for slice_start, held, blocked in cases:
            c = drive("c", end_size(top), held - 1)
            c["partitions"].append({"part_num": held, "start_byte": slice_start, "span_bytes": top - slice_start,
                                    "zone_idx": None})
            state = two_zones((("a", 4 * GIB), ("b", 4 * GIB)), [c])
            with self.subTest(slice_start=slice_start, held=held):
                self.assertEqual(len(c["partitions"]), held)
                self.assertEqual([p["blocked"] for p in relayout.relayout_plan(state)], [blocked])

    def test_a_state_without_zone_offsets_has_no_relayout_view(self):
        state = two_zones((("a", 4 * GIB), ("b", 4 * GIB)), [drive("c", end_size(tm.GPT_HEAD_BYTES + 512 * MIB))])
        self.assertIsNotNone(relayout.relayout_view(state))
        del state["zones"][0]["start_byte"]
        self.assertIsNone(relayout.relayout_view(state))

    def test_status_reports_the_relayout_only_for_a_protected_pool(self):
        pool = Pool([exact_gb(2000), exact_gb(2000)], "sdr")
        pool.add(exact_gb(320))
        state = dict(pool.state, pool="trtest_relayout", mountpoint="/mnt/trtest_relayout")
        for z in state["zones"]:
            level, width = tm.select_zone_geometry(len(z["members"]), "sdr")
            z.update(raid_level=level, raid_devices=width, usable_bytes=tm.compute_zone_usable(z["span_bytes"], level,
                                                                                                  width),
                     members=[dict(m, part_num=z["zone_idx"] + 1) for m in z["members"]])
        usage = {"used_bytes": 1 << 30, "device_size_bytes": 1 << 40, "free_est_bytes": 1 << 39}
        for degraded, expected in ((0, relayout.relayout_view(state)), (1, None)):
            with (mock.patch.object(ops, "_load_operational_state", return_value=state),
                  mock.patch.object(ops, "_drive_present", return_value=True),
                  mock.patch.object(ops, "_collect_zone_views", return_value=([], degraded, 0)),
                  mock.patch.object(ops, "_is_mounted", return_value=True),
                  mock.patch.object(ops, "btrfs_usage", return_value=usage)):
                result = ops.cmd_status(pool=state["pool"], state_dir="/tmp", loop_only=True)
            with self.subTest(degraded_zones=degraded):
                self.assertEqual(result["relayout"], expected)
                if expected is not None:
                    self.assertGreater(expected["gain_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
