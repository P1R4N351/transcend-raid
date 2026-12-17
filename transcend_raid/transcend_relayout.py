"""Relayout planning: split a zone where an online drive that is not one of its members ends inside it.

BeyondRAID relays a zone out whenever a better layout becomes available. TranscendRAID's zones are md arrays on fixed
partitions, so a drive that ends inside a zone cannot join it, and the part of the drive below its end in that zone
stays unused. Splitting the zone at the drive's end lets the drive join the piece below, which is the layout a fresh
plan of the same drives would choose there.

This module only plans; it reads the pool state and changes nothing. transcend_relayout_run executes a planned split.
"""
from __future__ import annotations

from typing import Any

from transcend_math import (
    GPT_HEAD_BYTES,
    MAX_PARTITIONS,
    MAX_ZONES,
    align_down,
    compute_zone_usable,
    select_zone_geometry,
    usable_span,
)

# A split may not take a drive past the partitions its GPT holds.
MAX_PARTITIONS_PER_DRIVE = MAX_PARTITIONS
# A split evacuates the whole zone, so it is planned only when it gains at least this share of the zone's protected
# bytes. A drive that ends a sliver past a boundary (real drives run ~0.02% past their nominal size) is not worth it.
MIN_GAIN_PERCENT = 1
# Real drives run up to ~0.02% past their nominal capacity (IDEMA LBA1-03), so a drive that ends less than this
# share of its own size past a zone's start is treated as ending at that start.
OVERRUN_PER_MILLE = 1
RETIRED = ("removed", "replaced", "failed")
# Partition markers that quarantine a slice: a failed reclaim, and a member fault where the tree records one.
QUARANTINE_MARKERS = ("reclaim_failed", "md_failure")
# Partition records that name a zone by its number: a recovery receipt and a deferred quarantine cleanup.
ZONE_RECORDS = ("recovery_name", "quarantine_cleanup")


def drive_ends(state: dict[str, Any]) -> dict[str, int]:
    """Offset at which each online drive's usable area ends."""
    ends = {d["drive_id"]: GPT_HEAD_BYTES + usable_span(d["size_bytes"])
            for d in state["drives"] if d.get("status") not in RETIRED}
    assert all(end >= GPT_HEAD_BYTES for end in ends.values()), "a usable area ends after the GPT head"
    return ends


def _overlaps(part: dict[str, Any], lo: int, hi: int) -> bool:
    return part["start_byte"] < hi and lo < part["start_byte"] + part["span_bytes"]


def _joinable(drive: dict[str, Any], lo: int, hi: int) -> bool:
    """A drive can take new slices in [lo, hi): none of its partitions there is quarantined, already assigned to a
    zone, or released and held for a pending reclaim."""
    return not any(_overlaps(p, lo, hi) and (any(p.get(k) for k in QUARANTINE_MARKERS)
                                             or p.get("zone_idx") is not None or p.get("released_md_uuid"))
                   for p in drive.get("partitions", []))


def _zone_usable(span: int, member_count: int, redundancy: str) -> int:
    geometry = select_zone_geometry(member_count, redundancy)
    return compute_zone_usable(span, geometry[0], geometry[1]) if geometry else 0


def _cuts(start: int, end: int, inside: list[int], min_zone_bytes: int) -> list[int]:
    """Cut offsets for drive ends inside (start, end): at each end, or one minimum zone below the zone's end when the
    drive ends closer to it than that. A cut that would leave a piece narrower than min_zone_bytes is skipped, so a
    drive strands less than two minimum zones plus one alignment unit."""
    assert start < end and min_zone_bytes > 0, "a non-empty zone and a positive minimum zone"
    top = align_down(end - min_zone_bytes)
    cuts: list[int] = []
    last = start
    for drive_end in sorted(set(inside)):
        cut = min(drive_end, top)
        if cut - last >= min_zone_bytes and end - cut >= min_zone_bytes:
            cuts.append(cut)
            last = cut
    assert all(start < c < end for c in cuts), "cuts lie inside the zone"
    return cuts


def plan_split(state: dict[str, Any], zone: dict[str, Any]) -> dict[str, Any] | None:
    """The pieces `zone` splits into at the ends of online drives that end inside it without being members, with the
    protected bytes gained and the zone's protected bytes, which a split must evacuate; None when no cut keeps every
    piece at least min_zone_bytes. A drive that only overruns the zone's start is not inside it, and a drive with a
    quarantined, assigned or released slice in the zone takes no part. A piece gains every other online drive that
    reaches its end."""
    start, span = zone["start_byte"], zone["span_bytes"]
    end = start + span
    members = {m["drive_id"] for m in zone["members"]}
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    others = {did: e for did, e in drive_ends(state).items()
              if did not in members and _joinable(drive_by_id[did], start, end)}
    sizes = {did: d["size_bytes"] for did, d in drive_by_id.items()}
    inside = [e for did, e in others.items() if start + sizes[did] * OVERRUN_PER_MILLE // 1000 < e < end]
    cuts = _cuts(start, end, inside, state["min_zone_bytes"])
    if not cuts:
        return None
    bounds = [start, *cuts, end]
    pieces = [{"start_byte": a, "span_bytes": b - a,
               "member_ids": sorted(members | {did for did, e in others.items() if e >= b})}
              for a, b in zip(bounds, bounds[1:])]
    assert sum(p["span_bytes"] for p in pieces) == span, "pieces tile the zone"
    assert all(members <= set(p["member_ids"]) for p in pieces), "every piece keeps the zone's members"
    before = _zone_usable(span, len(members), state["redundancy"])
    after = sum(_zone_usable(p["span_bytes"], len(p["member_ids"]), state["redundancy"]) for p in pieces)
    return {"zone_idx": zone["zone_idx"], "pieces": pieces, "gain_bytes": after - before, "evacuate_bytes": before}


def _worth_it(plan: dict[str, Any]) -> bool:
    """A split gains, and gains at least MIN_GAIN_PERCENT of the protected bytes it evacuates."""
    return plan["gain_bytes"] > 0 and plan["gain_bytes"] * 100 >= plan["evacuate_bytes"] * MIN_GAIN_PERCENT


def _added_partitions(state: dict[str, Any], zone: dict[str, Any], plan: dict[str, Any]) -> dict[str, int]:
    """Net partitions each drive gains. A member swaps its slice of the zone for one per piece. A joining drive adds
    one per piece it joins and replaces any unattached slice overlapping those pieces; the parts of that slice
    outside them come back as one slice per side."""
    assert plan["zone_idx"] == zone["zone_idx"], "the plan splits this zone"
    members = {m["drive_id"] for m in zone["members"]}
    added = {did: -1 for did in members}
    tops: dict[str, int] = {}
    for piece in plan["pieces"]:
        for did in piece["member_ids"]:
            added[did] = added.get(did, 0) + 1
            if did not in members:
                tops[did] = piece["start_byte"] + piece["span_bytes"]
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    for did, top in tops.items():
        for part in drive_by_id[did].get("partitions", []):
            if part.get("zone_idx") is None and _overlaps(part, zone["start_byte"], top):
                outside = (part["start_byte"] < zone["start_byte"]) + (part["start_byte"] + part["span_bytes"] > top)
                added[did] += outside - 1
    assert all(added[did] >= 1 for did in members), "every member keeps a slice in every piece"
    return added


def _has_records(state: dict[str, Any], zone: dict[str, Any]) -> bool:
    """A zone that a recovery receipt or a deferred quarantine cleanup names, or that has a quarantined slot. A split
    retires the zone's number, and the executor does not carry such records over to the pieces."""
    idx = zone["zone_idx"]
    named = any((part.get(key) or {}).get("zone_idx") == idx for drive in state["drives"]
                for part in drive.get("partitions", []) for key in ZONE_RECORDS)
    return named or any(member.get("quarantined_slot") for member in zone["members"])


def relayout_plan(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Every split worth making, largest gain first. Each is marked `blocked` when the pool has a single zone (btrfs
    cannot remove its only device), when a recovery record names the zone, or when, after the splits before it, it
    would take the pool past MAX_ZONES or a drive past MAX_PARTITIONS_PER_DRIVE."""
    assert isinstance(state.get("zones"), list) and isinstance(state.get("drives"), list), "a pool state"
    zone_by_idx = {z["zone_idx"]: z for z in state["zones"]}
    plans = [p for p in (plan_split(state, z) for z in state["zones"]) if p is not None and _worth_it(p)]
    plans.sort(key=lambda p: (-p["gain_bytes"], p["zone_idx"]))
    zones = len(state["zones"])
    parts = {d["drive_id"]: len(d.get("partitions", [])) for d in state["drives"]}
    for plan in plans:
        added = _added_partitions(state, zone_by_idx[plan["zone_idx"]], plan)
        over = sorted(did for did, n in added.items() if parts.get(did, 0) + n > MAX_PARTITIONS_PER_DRIVE)
        if len(state["zones"]) < 2:
            plan["blocked"] = "single zone"
        elif _has_records(state, zone_by_idx[plan["zone_idx"]]):
            plan["blocked"] = "recovery records"
        elif zones + len(plan["pieces"]) - 1 > MAX_ZONES:
            plan["blocked"] = "zone limit"
        elif over:
            plan["blocked"] = f"partition limit on {', '.join(over)}"
        else:
            plan["blocked"] = None
            zones += len(plan["pieces"]) - 1
            for did, n in added.items():
                parts[did] = parts.get(did, 0) + n
    assert all(a["gain_bytes"] >= b["gain_bytes"] for a, b in zip(plans, plans[1:])), "largest gain first"
    return plans


def next_split(state: dict[str, Any]) -> dict[str, Any] | None:
    """The unblocked split with the largest gain, or None."""
    return next((plan for plan in relayout_plan(state) if plan["blocked"] is None), None)


def _plannable(state: dict[str, Any]) -> bool:
    """The state records every zone's offsets, every drive's size and the minimum zone size."""
    return ("min_zone_bytes" in state and all("start_byte" in z and "span_bytes" in z for z in state["zones"])
            and all("size_bytes" in d for d in state["drives"]))


def relayout_view(state: dict[str, Any]) -> dict[str, Any] | None:
    """Status summary: the protected bytes the unblocked splits would add, and every planned split; None for a state
    that does not record zone offsets or drive sizes."""
    assert "zones" in state and "drives" in state, "a pool state"
    if not _plannable(state):
        return None
    plans = relayout_plan(state)
    view = {
        "gain_bytes": sum(p["gain_bytes"] for p in plans if p["blocked"] is None),
        "splits": [{"zone_idx": p["zone_idx"], "cuts": [piece["start_byte"] for piece in p["pieces"][1:]],
                    "gain_bytes": p["gain_bytes"], "evacuate_bytes": p["evacuate_bytes"], "blocked": p["blocked"]}
                   for p in plans],
    }
    assert view["gain_bytes"] >= 0, "planned splits only add capacity"
    return view
