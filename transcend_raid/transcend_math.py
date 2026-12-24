#!/usr/bin/env python3
"""Pure zone-slicing planner and capacity/survivability math for TranscendRAID (skills/transcend-raid).

Clean-room implementation of BeyondRAID-style mixed-drive parity pooling on top
of Linux mdadm (RAID1/RAID5/RAID6) + btrfs (-d single -m dup). No I/O is
performed in this module.
"""
from __future__ import annotations

from dataclasses import dataclass

ALIGN_BYTES = 4 * 1024 * 1024
GPT_HEAD_BYTES = 4 * 1024 * 1024
GPT_TAIL_BYTES = 4 * 1024 * 1024
MD_SUPER_RESERVE_BYTES = 4 * 1024 * 1024
DEFAULT_MIN_ZONE_BYTES = 32 * 1024 * 1024
TARGET_MIN_ZONES = 8
TARGET_MAX_ZONES = 32
DEFAULT_REBUILD_MARGIN = 0.92
MAX_DRIVES = 64
MAX_ZONES = 256
# The GPT that write_gpt_partitions creates holds this many partitions, so no drive can hold more zone and tail slices.
MAX_PARTITIONS = 128
# A fresh plan puts at most this many slices on a drive. The rest are left for zones that later changes open.
PLAN_PARTITION_BUDGET = 96
GRID_BYTES = 10 ** 12
GRID_SLIVER_BYTES = GRID_BYTES // 100
# Standard capacities that are not whole decimal terabytes: enterprise SSDs (doubling from 0.48 TB and from 0.4 TB)
# and 0.25/0.5 TB drives. Zone boundaries fall where these drives end too.
LADDER_BYTES = tuple(sorted({480 * 10 ** 9 << n for n in range(9)} | {400 * 10 ** 9 << n for n in range(9)}
                            | {250 * 10 ** 9, 500 * 10 ** 9}))
GRID_MAX_CUTS = 64
# Grid cuts allowed per tier, tried in this order until a fresh plan fits its budget. 0 leaves no grid cut.
GRID_THINNING = (GRID_MAX_CUTS, 48, 32, 24, 16, 12, 8, 6, 4, 3, 2, 1, 0)


@dataclass(frozen=True)
class DriveSpec:
    """Physical or loop member drive descriptor."""

    drive_id: str
    path: str
    size_bytes: int
    serial: str = ""


@dataclass(frozen=True)
class ZoneSpec:
    """Single aligned capacity band spanning m drives with uniform mdadm geometry."""

    zone_idx: int
    start_byte: int
    span_bytes: int
    member_ids: tuple[str, ...]
    raid_level: str
    raid_devices: int
    usable_bytes: int


@dataclass(frozen=True)
class UnprotectedSlice:
    """Unpartnered upper capacity tail on a drive (cannot form redundant zone)."""

    drive_id: str
    start_byte: int
    span_bytes: int


@dataclass(frozen=True)
class LossAnalysis:
    """Post-failure survivability and zero-spare re-protection metrics."""

    dropped_ids: tuple[str, ...]
    survives_degraded: bool
    post_reprotect_usable_bytes: int
    max_post_zone_bytes: int
    safe_reprotect_ceiling_bytes: int
    lost_tail_bytes: int


@dataclass(frozen=True)
class PoolPlan:
    """Complete deterministic layout, capacity, and loss-survivability plan."""

    redundancy: str
    min_drives: int
    drives: tuple[DriveSpec, ...]
    zones: tuple[ZoneSpec, ...]
    unprotected_slices: tuple[UnprotectedSlice, ...]
    raw_bytes: int
    protected_usable_bytes: int
    unprotected_tail_bytes: int
    plain_md_usable_bytes: int
    btrfs_raid1_usable_bytes: int
    single_loss: tuple[LossAnalysis, ...]
    double_loss: tuple[LossAnalysis, ...]


def align_down(val: int, align: int = ALIGN_BYTES) -> int:
    """Round byte offset down to alignment boundary."""
    assert align > 0, "align must be positive"
    if val <= 0:
        return 0
    return (val // align) * align


def align_up(val: int, align: int = ALIGN_BYTES) -> int:
    """Round byte offset up to alignment boundary."""
    assert align > 0, "align must be positive"
    if val <= 0:
        return 0
    return ((val + align - 1) // align) * align


def usable_span(size_bytes: int) -> int:
    """Return usable aligned partition span on a drive after GPT head/tail reserve."""
    if size_bytes <= GPT_HEAD_BYTES + GPT_TAIL_BYTES:
        return 0
    end_aligned = align_down(size_bytes - GPT_TAIL_BYTES)
    if end_aligned <= GPT_HEAD_BYTES:
        return 0
    return end_aligned - GPT_HEAD_BYTES


def min_drives_for_mode(redundancy: str) -> int:
    """Return minimum member drives required for any protected zone."""
    if redundancy == "sdr":
        return 2
    if redundancy == "ddr":
        return 3
    raise ValueError(f"unsupported redundancy mode: {redundancy}")


def select_zone_geometry(member_count: int, redundancy: str) -> tuple[str, int] | None:
    """Choose mdadm level and device count for m drives under SDR or DDR."""
    if redundancy == "sdr":
        if member_count >= 3:
            return ("raid5", member_count)
        if member_count == 2:
            return ("raid1", 2)
        return None
    if redundancy == "ddr":
        if member_count >= 4:
            return ("raid6", member_count)
        if member_count == 3:
            return ("raid1", 3)
        return None
    raise ValueError(f"unsupported redundancy mode: {redundancy}")


def zone_redundancy(raid_level: str, raid_devices: int) -> str:
    """The redundancy mode that an array of this level and width belongs to. No array has the geometry of both."""
    assert raid_devices >= 2, "an array of a zone has two members at least"
    return "ddr" if select_zone_geometry(raid_devices, "ddr") == (raid_level, raid_devices) else "sdr"


def compute_zone_usable(span_bytes: int, raid_level: str, raid_devices: int) -> int:
    """Estimate usable payload bytes for one mdadm zone after metadata reserve."""
    if span_bytes <= MD_SUPER_RESERVE_BYTES:
        return 0
    eff = span_bytes - MD_SUPER_RESERVE_BYTES
    if raid_level == "raid1":
        return eff
    if raid_level == "raid5":
        assert raid_devices >= 2
        return (raid_devices - 1) * eff
    if raid_level == "raid6":
        assert raid_devices >= 4
        return (raid_devices - 2) * eff
    raise ValueError(f"unsupported raid_level: {raid_level}")


def ideal_sdr_usable(sizes: list[int]) -> int:
    """Exact theoretical SDR usable capacity: sum(d) - max(d)."""
    if len(sizes) < 2:
        return 0
    return sum(sizes) - max(sizes)


def ideal_ddr_usable(sizes: list[int]) -> int:
    """Exact theoretical DDR usable capacity: sum(d) - d_max1 - d_max2."""
    if len(sizes) < 3:
        return 0
    ordered = sorted(sizes)
    return sum(ordered[:-2])


def ideal_btrfs_raid1_usable(sizes: list[int]) -> int:
    """Theoretical btrfs RAID1 usable capacity: min(sum(d)/2, sum(d)-max(d))."""
    if len(sizes) < 2:
        return 0
    total = sum(sizes)
    return min(total // 2, total - max(sizes))


def ideal_plain_md_usable(sizes: list[int], redundancy: str) -> int:
    """Traditional homogeneous mdadm RAID5/RAID6 capped by smallest drive."""
    n = len(sizes)
    if redundancy == "sdr":
        if n < 2:
            return 0
        if n == 2:
            return min(sizes)
        return (n - 1) * min(sizes)
    if redundancy == "ddr":
        if n < 3:
            return 0
        if n == 3:
            return min(sizes)
        return (n - 2) * min(sizes)
    raise ValueError(f"unsupported redundancy mode: {redundancy}")


def grid_cut_points(lo: int, hi: int) -> list[int]:
    """Offsets in (lo, hi) where a drive of a standard capacity ends, after its GPT tail: every whole number of decimal
    terabytes, and each of LADDER_BYTES.

    A zone boundary there lets a later drive of that size join every zone below its end, so an add reaches the layout a
    fresh plan would choose. A point within GRID_SLIVER_BYTES of lo or hi is skipped: the edge is already a boundary.
    """
    assert 0 <= lo <= hi, "grid range must be ordered"
    points: list[int] = []
    k = max(1, lo // GRID_BYTES)
    for _ in range(MAX_ZONES):
        point = align_down(k * GRID_BYTES - GPT_TAIL_BYTES)
        if point >= hi - GRID_SLIVER_BYTES:
            break
        if point > lo + GRID_SLIVER_BYTES:
            points.append(point)
        k += 1
    ladder = (align_down(cap - GPT_TAIL_BYTES) for cap in LADDER_BYTES)
    points = sorted(set(points) | {p for p in ladder if lo + GRID_SLIVER_BYTES < p < hi - GRID_SLIVER_BYTES})
    assert all(lo < p < hi for p in points), "grid points must lie inside the range"
    return points


def _widest_piece(width: int, count: int) -> int:
    """Width of the last, widest piece when `width` is cut into `count` aligned pieces."""
    assert width > 0 and count >= 1, "positive width and count"
    widest = width - align_down(width // count) * (count - 1)
    assert widest >= width // count, "the last piece takes the remainder"
    return widest


def split_span(start: int, span: int, min_zone_bytes: int, target: int, *, grid: bool = True,
               max_cuts: int = GRID_MAX_CUTS, max_pieces: int | None = None) -> list[tuple[int, int]]:
    """Tile [start, start + span) with sub-zones: cut at grid points (thinned past max_cuts), skipping any closer
    than min_zone_bytes to the previous cut or to the end, then split cells into equal pieces, one more at a time for
    the cell whose piece is widest, until there are at least `target` pieces and none is wider than an even split into
    `target` would leave, so evacuation headroom never shrinks. No piece is narrower than min_zone_bytes unless span is.
    With max_pieces there are never more pieces than that, even where it leaves a piece wider than the even split."""
    assert span > 0 and min_zone_bytes > 0 and target >= 1, "positive span, minimum zone and target"
    assert max_cuts >= 0 and (max_pieces is None or max_pieces >= 1), "a cut limit of zero or more, a piece limit of one or more"
    if max_pieces is not None:
        target, max_cuts = min(target, max_pieces), min(max_cuts, max_pieces - 1)
    points = grid_cut_points(start, start + span) if grid and max_cuts > 0 else []
    points = [p for p in points if p - start >= min_zone_bytes and start + span - p >= min_zone_bytes]
    every = -(-len(points) // max_cuts) if len(points) > max_cuts else 1
    cuts = [start]
    for point in points[every - 1::every]:
        if point - cuts[-1] >= min_zone_bytes:
            cuts.append(point)
    cuts.append(start + span)
    cells = [(a, b - a) for a, b in zip(cuts, cuts[1:])]
    even = _widest_piece(span, target)
    counts = [1] * len(cells)
    for _ in range(2 * TARGET_MAX_ZONES):
        widest = max(range(len(cells)), key=lambda i: _widest_piece(cells[i][1], counts[i]))
        if sum(counts) >= target and _widest_piece(cells[widest][1], counts[widest]) <= even:
            break
        if max_pieces is not None and sum(counts) >= max_pieces:
            break
        if align_down(cells[widest][1] // (counts[widest] + 1)) < min_zone_bytes:
            break
        counts[widest] += 1
    pieces: list[tuple[int, int]] = []
    for (cell_start, width), count in zip(cells, counts):
        sub = align_down(width // count)
        for idx in range(count):
            pieces.append((cell_start + sub * idx, width - sub * (count - 1) if idx == count - 1 else sub))
    assert sum(width for _, width in pieces) == span, "sub-zones must tile the span"
    return pieces


def _build_raw_tiers(
    sorted_drives: list[tuple[DriveSpec, int]],
    min_drives: int,
) -> tuple[list[tuple[int, int, tuple[str, ...]]], list[UnprotectedSlice]]:
    """Slice sorted (drive, span) pairs into contiguous capacity tiers."""
    boundaries = sorted({span for _, span in sorted_drives if span > 0})
    tiers: list[tuple[int, int, tuple[str, ...]]] = []
    tails: list[UnprotectedSlice] = []
    prev = 0
    for b in boundaries[:MAX_DRIVES]:
        step = b - prev
        if step <= 0:
            continue
        members = tuple(d.drive_id for d, span in sorted_drives if span >= b)
        start = GPT_HEAD_BYTES + prev
        if len(members) >= min_drives:
            tiers.append((start, step, members))
        else:
            for did in members:
                tails.append(UnprotectedSlice(did, start, step))
        prev = b
    return tiers, tails


def _split_tier_count(span: int, total_span: int, min_zone_bytes: int) -> int:
    """Compute bounded sub-zone split count for one capacity tier."""
    if span < 2 * min_zone_bytes or total_span <= 0:
        return 1
    max_fit = span // min_zone_bytes
    ideal = round((span / total_span) * TARGET_MIN_ZONES)
    count = max(1, min(max_fit, ideal, TARGET_MAX_ZONES))
    return int(count)


def _subdivide_with(
    tiers: list[tuple[int, int, tuple[str, ...]]],
    min_zone_bytes: int,
    max_cuts: int,
) -> list[tuple[int, int, tuple[str, ...]]]:
    """Subdivide every tier into aligned sub-zones, with at most max_cuts grid cuts in a tier."""
    assert tiers and max_cuts >= 0, "tiers to subdivide and a cut limit of zero or more"
    total_span = sum(step for _, step, _ in tiers)
    out: list[tuple[int, int, tuple[str, ...]]] = []
    for start, step, members in tiers:
        splits = _split_tier_count(step, total_span, min_zone_bytes)
        room = max(1, MAX_ZONES - len(out))
        pieces = split_span(start, step, min_zone_bytes, min(splits, room), max_cuts=max_cuts)
        if len(pieces) > room:
            pieces = split_span(start, step, min_zone_bytes, min(splits, room), grid=False)
        out.extend((piece_start, piece_span, members) for piece_start, piece_span in pieces)
    return out


def _subdivide_tiers(
    tiers: list[tuple[int, int, tuple[str, ...]]],
    min_zone_bytes: int,
    budget: int,
) -> list[tuple[int, int, tuple[str, ...]]]:
    """Subdivide large tiers into aligned sub-zones for rolling evacuation, with the finest grid that leaves at most
    `budget` zones. Every zone of a fresh plan holds the largest drive, so the zone count is that drive's slice count."""
    if not tiers:
        return []
    assert budget >= 1, "room for at least one zone"
    out: list[tuple[int, int, tuple[str, ...]]] = []
    for max_cuts in GRID_THINNING:
        out = _subdivide_with(tiers, min_zone_bytes, max_cuts)
        if len(out) <= budget:
            break
    return out


def _build_zones(
    tiers: list[tuple[int, int, tuple[str, ...]]],
    redundancy: str,
) -> tuple[ZoneSpec, ...]:
    """Instantiate ZoneSpec objects from aligned tiers."""
    zones: list[ZoneSpec] = []
    for idx, (start, step, members) in enumerate(tiers):
        geom = select_zone_geometry(len(members), redundancy)
        assert geom is not None, f"tier {idx} lacks minimum drives"
        level, width = geom
        usable = compute_zone_usable(step, level, width)
        zones.append(ZoneSpec(idx, start, step, members, level, width, usable))
    return tuple(zones)


def _analyze_loss(
    drives: tuple[DriveSpec, ...],
    dropped_ids: tuple[str, ...],
    redundancy: str,
    min_zone_bytes: int,
) -> LossAnalysis:
    """Compute survivability and post-reprotect capacity after losing drive(s)."""
    max_tolerable = 1 if redundancy == "sdr" else 2
    surviving = [d for d in drives if d.drive_id not in dropped_ids]
    survives_degraded = (
        len(dropped_ids) <= max_tolerable
        and len(surviving) >= min_drives_for_mode(redundancy)
    )
    if not survives_degraded:
        return LossAnalysis(dropped_ids, False, 0, 0, 0, 0)
    sub_plan = _plan_core(surviving, redundancy, min_zone_bytes)
    max_z = max((z.usable_bytes for z in sub_plan.zones), default=0)
    ceiling = max(0, sub_plan.protected_usable_bytes - max_z)
    return LossAnalysis(
        dropped_ids=dropped_ids,
        survives_degraded=True,
        post_reprotect_usable_bytes=sub_plan.protected_usable_bytes,
        max_post_zone_bytes=max_z,
        safe_reprotect_ceiling_bytes=ceiling,
        lost_tail_bytes=sub_plan.unprotected_tail_bytes,
    )


def _plan_core(
    drives: list[DriveSpec],
    redundancy: str,
    min_zone_bytes: int,
) -> PoolPlan:
    """Compute core PoolPlan without recursive loss analysis."""
    min_drives = min_drives_for_mode(redundancy)
    assert 0 < len(drives) <= MAX_DRIVES, "drive count out of bounds"
    assert min_zone_bytes >= 8 * 1024 * 1024, "min_zone_bytes must be >= 8 MiB"
    with_spans = sorted(
        ((d, usable_span(d.size_bytes)) for d in drives),
        key=lambda item: (item[1], item[0].drive_id),
    )
    raw_tiers, tails = _build_raw_tiers(with_spans, min_drives)
    tail_slices = max((sum(1 for t in tails if t.drive_id == d.drive_id) for d in drives), default=0)
    sub_tiers = _subdivide_tiers(raw_tiers, min_zone_bytes, PLAN_PARTITION_BUDGET - tail_slices)
    zones = _build_zones(sub_tiers, redundancy)
    sizes = [usable_span(d.size_bytes) for d in drives]
    return PoolPlan(
        redundancy=redundancy,
        min_drives=min_drives,
        drives=tuple(d for d, _ in with_spans),
        zones=zones,
        unprotected_slices=tuple(tails),
        raw_bytes=sum(d.size_bytes for d in drives),
        protected_usable_bytes=sum(z.usable_bytes for z in zones),
        unprotected_tail_bytes=sum(t.span_bytes for t in tails),
        plain_md_usable_bytes=ideal_plain_md_usable(sizes, redundancy),
        btrfs_raid1_usable_bytes=ideal_btrfs_raid1_usable(sizes),
        single_loss=(),
        double_loss=(),
    )


def plan_zones(
    drives: list[DriveSpec],
    redundancy: str = "sdr",
    min_zone_bytes: int = DEFAULT_MIN_ZONE_BYTES,
) -> PoolPlan:
    """Plan mixed-size zone layout and compute all single/double loss analyses."""
    base = _plan_core(drives, redundancy, min_zone_bytes)
    single: list[LossAnalysis] = []
    for d in base.drives:
        single.append(_analyze_loss(base.drives, (d.drive_id,), redundancy, min_zone_bytes))
    double: list[LossAnalysis] = []
    if redundancy == "ddr":
        n = len(base.drives)
        for i in range(n):
            for j in range(i + 1, n):
                pair = (base.drives[i].drive_id, base.drives[j].drive_id)
                double.append(_analyze_loss(base.drives, pair, redundancy, min_zone_bytes))
    return PoolPlan(
        redundancy=base.redundancy,
        min_drives=base.min_drives,
        drives=base.drives,
        zones=base.zones,
        unprotected_slices=base.unprotected_slices,
        raw_bytes=base.raw_bytes,
        protected_usable_bytes=base.protected_usable_bytes,
        unprotected_tail_bytes=base.unprotected_tail_bytes,
        plain_md_usable_bytes=base.plain_md_usable_bytes,
        btrfs_raid1_usable_bytes=base.btrfs_raid1_usable_bytes,
        single_loss=tuple(single),
        double_loss=tuple(double),
    )


def can_auto_reprotect(
    used_bytes: int,
    loss: LossAnalysis,
    margin: float = DEFAULT_REBUILD_MARGIN,
) -> bool:
    """Return True iff surviving drives can evacuate and re-protect used_bytes."""
    assert 0.0 < margin <= 1.0, "margin must be in (0, 1]"
    if not loss.survives_degraded:
        return False
    return used_bytes <= int(loss.safe_reprotect_ceiling_bytes * margin)
