"""TranscendRAID keeps BeyondRAID's capacity and survivability math.

BeyondRAID picks each zone's layout from the disks with free space, widest stripe first, then mirror. For mixed drive
sizes that yields the optimum a redundancy level allows: the sum of all drives minus the largest (one failure) or minus
the two largest (two failures), with the capacity no partner can cover left unprotected. These tests check the planner
reaches exactly that optimum, less mdadm's per-member superblock reserve, on fixed and seeded drive mixes.
"""
import itertools
import random
import unittest

import transcend_math as tm

TB = 10 ** 12
MIB = 1024 * 1024
PARITY = {"sdr": 1, "ddr": 2}
SIZES = (500 * 10 ** 9, 1 * TB, 2 * TB, 3 * TB, 4 * TB, 6 * TB, 8 * TB, 10 * TB, 12 * TB, 16 * TB, 20 * TB)
FIXED = (
    (4 * TB,) * 5,
    (2 * TB, 4 * TB, 4 * TB, 8 * TB, 8 * TB),
    (1 * TB, 1 * TB, 10 * TB),
    (2 * TB, 2 * TB),
    (3 * TB, 3 * TB, 3 * TB),
    (1 * TB, 2 * TB, 3 * TB, 4 * TB, 5 * TB, 6 * TB),
    (20 * TB, 20 * TB, 1 * TB, 1 * TB),
)
SEEDED = 40
MAX_DRIVES = 10


def optimum(spans, mode):
    """The most a pool can protect: all drives less the largest (sdr) or the two largest (ddr)."""
    ordered = sorted(spans)
    k = PARITY[mode]
    return sum(ordered[:-k]) if len(ordered) > k else 0


def unpartnered(spans, mode):
    """Capacity no partner can cover: on each of the k largest drives, the part above the (k+1)-th largest."""
    ordered = sorted(spans, reverse=True)
    k = PARITY[mode]
    return sum(ordered) if len(ordered) <= k else sum(d - ordered[k] for d in ordered[:k])


def widest(members, mode):
    """BeyondRAID's ladder: a parity stripe across every member when there are enough of them, else a mirror."""
    if mode == "sdr":
        return ("raid5", members) if members >= 3 else ("raid1", 2)
    return ("raid6", members) if members >= 4 else ("raid1", 3)


def md_reserve(plan, mode):
    """mdadm keeps MD_SUPER_RESERVE_BYTES on each member; data members carry that loss."""
    data = {"raid1": lambda z: 1, "raid5": lambda z: z.raid_devices - 1, "raid6": lambda z: z.raid_devices - 2}
    assert all(z.raid_level in data for z in plan.zones), "unknown raid level"
    return sum(data[z.raid_level](z) * tm.MD_SUPER_RESERVE_BYTES for z in plan.zones)


def drive_sets():
    rng = random.Random(20261206)
    sets = [list(sizes) for sizes in FIXED]
    for _ in range(SEEDED):
        count = rng.randint(2, MAX_DRIVES)
        sets.append([rng.choice(SIZES) + rng.randrange(0, 64 * MIB) for _ in range(count)])
    return sets


def plans():
    out = []
    for sizes in drive_sets():
        for mode in ("sdr", "ddr"):
            if len(sizes) >= tm.min_drives_for_mode(mode):
                drives = [tm.DriveSpec(f"d{i}", f"/dev/x{i}", size) for i, size in enumerate(sizes)]
                out.append((mode, sizes, drives, tm.plan_zones(drives, mode)))
    return out


class BeyondRaidMathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plans = plans()

    def test_the_sample_covers_both_modes_and_mixed_sizes(self):
        self.assertGreaterEqual(sum(1 for p in self.plans if p[0] == "ddr"), 40)
        self.assertGreaterEqual(sum(1 for p in self.plans if len(set(p[1])) > 2), 30)

    def test_protected_capacity_is_the_optimum_less_the_md_reserve(self):
        for mode, sizes, _drives, plan in self.plans:
            with self.subTest(mode=mode, sizes=sizes):
                best = optimum([tm.usable_span(s) for s in sizes], mode)
                self.assertLessEqual(plan.protected_usable_bytes, best)
                self.assertEqual(best - plan.protected_usable_bytes, md_reserve(plan, mode))

    def test_unprotected_tail_is_exactly_the_unpartnered_capacity(self):
        for mode, sizes, _drives, plan in self.plans:
            with self.subTest(mode=mode, sizes=sizes):
                self.assertEqual(plan.unprotected_tail_bytes, unpartnered([tm.usable_span(s) for s in sizes], mode))
                self.assertEqual(plan.unprotected_tail_bytes, sum(t.span_bytes for t in plan.unprotected_slices))

    def test_each_zone_takes_the_widest_layout_its_members_allow(self):
        for mode, sizes, _drives, plan in self.plans:
            for zone in plan.zones:
                with self.subTest(mode=mode, sizes=sizes, zone=zone.zone_idx):
                    self.assertEqual(len(set(zone.member_ids)), len(zone.member_ids))
                    self.assertEqual((zone.raid_level, zone.raid_devices), widest(len(zone.member_ids), mode))

    def test_every_zone_survives_any_loss_the_mode_promises(self):
        for mode, sizes, drives, plan in self.plans:
            ids = [d.drive_id for d in drives]
            for lost in itertools.combinations(ids, PARITY[mode]):
                with self.subTest(mode=mode, sizes=sizes, lost=lost):
                    self.assertTrue(all(len(set(lost) & set(z.member_ids)) <= PARITY[mode] for z in plan.zones))
                    self.assertTrue(all(len(z.member_ids) - len(set(lost) & set(z.member_ids)) >= 1
                                        for z in plan.zones))

    def test_self_healing_never_promises_more_than_the_survivors_allow(self):
        for mode, sizes, drives, plan in self.plans:
            for loss in plan.single_loss + plan.double_loss:
                survivors = [s for d, s in zip(drives, sizes) if d.drive_id not in loss.dropped_ids]
                with self.subTest(mode=mode, sizes=sizes, lost=loss.dropped_ids):
                    best = optimum([tm.usable_span(s) for s in survivors], mode)
                    self.assertLessEqual(loss.post_reprotect_usable_bytes, best)
                    self.assertLessEqual(loss.safe_reprotect_ceiling_bytes, loss.post_reprotect_usable_bytes)


if __name__ == "__main__":
    unittest.main()
