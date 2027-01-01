"""The journal of a replace or an add, saved as `pending_replace` or `pending_add` before the new disk's partition
table is written.

It records the replaced drive (for a replace), the drive ID and disk being enrolled, the partition table to write, and
the ordered zone steps: a slot taken over from the replaced drive, a zone widened onto the new disk, or a zone opened
from tails. The state is saved after every finished step, and a widening or opening also saves its sub-steps. Running
the same command again finishes it on the same disk, recognised by the partition GUIDs the journal wrote. Naming another
blank disk moves the pending operation to that disk under a new drive ID; places that an earlier disk of the same
operation already took are then taken over from that disk. Only one journal exists at a time.
"""
from __future__ import annotations

import json
from typing import Any

from transcend_math import GPT_HEAD_BYTES, usable_span
from transcend_sys import LOCK_NOTES, TranscendSysError, own_label, part_path, run_cmd

KEY = "pending_replace"
ADD_KEY = "pending_add"
KEYS = {"replace": KEY, "add": ADD_KEY}
MAX_STEPS = 512


def pending(state: dict[str, Any]) -> dict[str, Any] | None:
    """The one pending replace or add journal, if any."""
    found = [state[key] for key in KEYS.values() if state.get(key)]
    if len(found) > 1:
        raise TranscendSysError("both a replace and an add are pending; keep the state file for repair")
    return found[0] if found else None


def kind(journal: dict[str, Any]) -> str:
    return journal.get("kind", "replace")


def describe(journal: dict[str, Any]) -> str:
    if kind(journal) == "add":
        return f"add of {journal['target']['path']} (as {journal['new_id']})"
    return f"replace of {journal['old_id']} by {journal['target']['path']} (as {journal['new_id']})"


def command(state: dict[str, Any], journal: dict[str, Any]) -> str:
    if kind(journal) == "add":
        return f"add --pool {state['pool']} --device {journal['target']['path']}"
    return f"replace --pool {state['pool']} --old {journal['old_id']} --new {journal['target']['path']}"


def _elsewhere(journal: dict[str, Any]) -> str:
    return f"give {'--device' if kind(journal) == 'add' else '--new'} another blank disk to finish it there"


def refusal(state: dict[str, Any]) -> str:
    """Why another pool command must wait, and how to finish the pending replace or add."""
    journal = pending(state)
    assert journal is not None, "no pending replace or add"
    return f"pending {describe(journal)}; finish it with `{command(state, journal)}`, or {_elsewhere(journal)}"


def advice(state: dict[str, Any], which: str = "replace", running: bool | None = False) -> str | None:
    """The status line for a pending replace (or, with which="add", a pending add). `running` says whether a command holds the
    pool's lock, None if that cannot be told."""
    journal = state.get(KEYS[which])
    if not journal:
        return None
    progress = f"{len(journal['done'])} of {len(journal['steps'])} zone steps"
    if running is False:
        return (f"The {describe(journal)} stopped after {progress}. "
                f"Run `{command(state, journal)}` to finish it, or {_elsewhere(journal)}.")
    return f"The {describe(journal)} has finished {progress}. {LOCK_NOTES[running]}"


def report(state: dict[str, Any], running: bool | None = False) -> dict[str, Any]:
    """The status fields for a pending replace or add. The two ..._in_progress are None when there is none."""
    found: dict[str, Any] = {}
    for which, key in KEYS.items():
        journal = state.get(key)
        found.update({key: journal, f"{which}_status": advice(state, which, running),
                      f"{which}_in_progress": running if journal else None})
    return found


def rebuilt_zones(state: dict[str, Any], *phases: str) -> list[int]:
    """The zones whose arrays the pending replace or add builds again, wider, as far as they are in one of these sub-steps. When another disk goes on
    with it, all steps are gone through once more, so that several zones can be in the last one."""
    journal = pending(state) or {}
    return [step["zone_idx"] for step in journal.get("steps", [])[:MAX_STEPS] if step["zone_idx"] not in journal["done"]
            and (step.get("widen") or {}).get("path") == "recreate" and step["widen"].get("phase") in phases]


def emptied_zone(state: dict[str, Any]) -> int | None:
    """The zone that the pending replace or add has emptied to build its array again, wider. Until the array is a Btrfs device
    again it holds no pool data, whether it is gone, being built or complete."""
    return next(iter(rebuilt_zones(state, "evacuated", "created")), None)


def begin(state: dict[str, Any], *, old_id: str | None, new_id: str, target: dict[str, Any],
          slices: list[tuple[int, int]], partuuids: list[str], steps: list[dict[str, Any]],
          new_tails: list[dict[str, Any]], which: str = "replace") -> dict[str, Any]:
    """Record the replace or add in the state. The caller saves it before writing the partition table."""
    assert pending(state) is None, "a replace or add is already pending"
    assert (old_id is None) == (which == "add"), "a replace names the replaced drive, an add does not"
    assert slices and len(slices) == len(partuuids), "one partition GUID per slice"
    assert len(steps) <= MAX_STEPS, "too many zone steps for one operation"
    journal = {
        "kind": which, "old_id": old_id, "new_id": new_id, "previous_ids": [], "target": dict(target),
        "slices": [list(s) for s in slices], "partuuids": list(partuuids),
        "steps": steps, "done": [], "partitioned": False, "new_tails": new_tails,
    }
    state[KEYS[which]] = journal
    return journal


def disk_partuuids(real: str) -> dict[str, str]:
    """Partition GUIDs on a disk, by partition node."""
    reply = run_cmd(["lsblk", "--json", "--list", "--paths", "--output", "PATH,TYPE,PARTUUID", real])
    rows = json.loads(reply.stdout)["blockdevices"]
    return {row["path"]: (row.get("partuuid") or "").lower() for row in rows if row.get("type") == "part"}


def carries_journal(journal: dict[str, Any], real: str, found: dict[str, str]) -> bool:
    """True when the disk holds exactly the partition table that this journal wrote."""
    want = {part_path(real, n): guid.lower() for n, guid in enumerate(journal["partuuids"], start=1)}
    return bool(want) and found == want


def retarget(journal: dict[str, Any], *, new_id: str, target: dict[str, Any], partuuids: list[str]) -> None:
    """Move the pending replace to another disk. The earlier disk's ID is never given out again."""
    prior = journal["new_id"]
    assert new_id != prior and len(partuuids) == len(journal["slices"]), "a new ID and one GUID per slice"
    journal["previous_ids"].append(prior)
    journal.update(new_id=new_id, target=dict(target), partuuids=list(partuuids), done=[], partitioned=False)
    for step in journal["steps"]:
        if "member_ids" in step:
            step["member_ids"] = [new_id if did == prior else did for did in step["member_ids"]]
    for tail in journal["new_tails"]:
        if tail.get("drive_id") == prior:
            tail["drive_id"] = new_id


def made_again(state: dict[str, Any]) -> dict[str, list[str]]:
    """For the sub-steps of a widening or an opening whose array is made again, with the new disk: no earlier disk has a slice of that array, whatever is on it."""
    return {"made_without": list((pending(state) or {}).get("previous_ids", []))}


def _have_slices(journal: dict[str, Any], step: dict[str, Any]) -> set[str]:
    """The disks of this replace or add that can have a slice in the array of the step's zone: the new one, and each earlier one unless the array was made again
    since then."""
    progress = step.get("widen") or step.get("open") or {}
    return {journal["new_id"], *journal.get("previous_ids", [])} - set(progress.get("made_without", ()))


def boot_parts(state: dict[str, Any], find_label: Any, read_partuuid: Any) -> dict[int, list[str]]:
    """Slices of this replace's disks that a zone's array can hold before the replace recorded them, by zone. A slice
    counts only when its label names the drive ID and its partition GUID is the one this replace wrote; assembly still
    verifies its md identity like any recorded member."""
    journal = pending(state)
    if not journal:
        return {}
    written = {(journal["new_id"], n): guid for n, guid in enumerate(journal["partuuids"], start=1)}
    for drive in state["drives"]:
        if drive["drive_id"] in journal["previous_ids"]:
            written.update(((drive["drive_id"], p["part_num"]), p["partuuid"])
                           for p in drive["partitions"] if p.get("partuuid"))
    found: dict[int, list[str]] = {}
    for step in journal["steps"][:MAX_STEPS]:
        for (did, num), guid in sorted(written.items()):
            path = find_label(*own_label(state, did, num)) if num == step["part_num"] and did in _have_slices(journal, step) else None
            if path and (read_partuuid(path) or "").lower() == guid.lower():
                found.setdefault(step["zone_idx"], []).append(path)
    return found


def _open_step(state: dict[str, Any], zone: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The journal of an unfinished replace or add, and its step that still has to give this zone a slice. None when there is none. A zone that it is opening gets
    all its slices at once. One that it has opened gets another one when it goes on with another disk."""
    there = any(saved["zone_idx"] == zone["zone_idx"] for saved in state.get("zones", []))
    for journal in filter(None, (state.get(key) for key in KEYS.values())):
        for step in journal["steps"][:MAX_STEPS]:
            if step["zone_idx"] == zone["zone_idx"] and step["zone_idx"] not in journal["done"] and (there or step["kind"] != "unlock"):
                return journal, step
    return None


def with_joining(state: dict[str, Any], zone: dict[str, Any]) -> dict[str, Any]:
    """The zone, with the slices that an unfinished replace or add has for it beside those that it lists.

    md gets the slice of the new disk first, and the zone lists it when md has filled it. That can take days. When the command is killed meanwhile, or the
    machine restarts, md goes on by itself: then the new disk is in service, and the replaced drive is not, until someone runs the command again. A step that
    is not done still finds its place by what the zone lists. So the list stays as it is, and whoever has to know the slices of the array asks here."""
    found = _open_step(state, zone)
    if not found:
        return zone
    journal, step = found
    new = _have_slices(journal, step) - {member["drive_id"] for member in zone["members"]}
    joining = [{"drive_id": drive["drive_id"], "part_path": part["part_path"], "part_num": part["part_num"]} for drive in state.get("drives", [])
               if drive["drive_id"] in new for part in drive["partitions"] if part["part_num"] == step["part_num"]]
    return dict(zone, members=[*zone["members"], *joining])


def rivals(state: dict[str, Any], zone: dict[str, Any]) -> list[dict[str, Any]]:
    """The slices that an unfinished replace or add has for one place in this zone's array, the last one first: that of the new disk, those of its earlier disks,
    and that of the replaced drive."""
    found = _open_step(state, zone)
    if not found:
        return []
    journal = found[0]
    order = [journal.get("new_id"), *reversed(journal.get("previous_ids", [])), journal.get("old_id")]
    members = {member["drive_id"]: member for member in with_joining(state, zone)["members"]}
    return [members[did] for did in order if did in members]


def occupant(zone: dict[str, Any], journal: dict[str, Any], step_kind: str) -> str | None:
    """The drive whose slice fills this step's place in the zone: this replace's disk, an earlier disk of the same
    replace, or (for a slot) the replaced drive. None when no such slice is recorded in the zone."""
    ids = {m["drive_id"] for m in zone["members"]}
    candidates = [journal["new_id"], *journal["previous_ids"]]
    if step_kind == "slot" and journal["old_id"] is not None:
        candidates.append(journal["old_id"])
    held = [did for did in candidates if did in ids]
    if len(held) > 1:
        raise TranscendSysError(f"zone {zone['zone_idx']} records {held} for a single place of the pending replace")
    return held[0] if held else None


def unpartitioned_tail(drive_id: str, start: int, end: int) -> dict[str, Any]:
    """Describe a free byte interval with no GPT partition identity."""
    assert start < end, "an unpartitioned tail must have a positive span"
    return {"drive_id": drive_id, "start_byte": start, "span_bytes": end - start,
            "part_num": None, "part_path": None}


def account_unpartitioned_ends(state: dict[str, Any], journal: dict[str, Any] | None = None) -> None:
    """Expose usable space beyond a saved partition table, including older partial opens and larger handovers."""
    tails = state.get("unprotected_tails")
    if tails is None:
        return
    leaving = set(journal.get("previous_ids", [])) if journal else set()
    if leaving:
        tails[:] = [tail for tail in tails if tail["drive_id"] not in leaving]
    for drive in state["drives"]:
        did = drive["drive_id"]
        if did in leaving or drive.get("status") in ("removed", "replaced", "failed"):
            continue
        parts = drive.get("partitions", [])
        if not drive.get("size_bytes") or not parts or not all("start_byte" in p and "span_bytes" in p for p in parts):
            continue
        table_end = max(p["start_byte"] + p["span_bytes"] for p in parts)
        if journal and did == journal["new_id"]:
            if not journal.get("partitioned"):
                continue
            # The journal reserves these slices even before they join their arrays.
            table_end = max(table_end, max((start + span for start, span in journal["slices"]), default=0))
        known = [tail for tail in tails if tail["drive_id"] == did]
        if any("start_byte" not in tail or "span_bytes" not in tail for tail in known):
            continue
        accounted_end = max((t["start_byte"] + t["span_bytes"] for t in known), default=0)
        start = max(table_end, accounted_end)
        end = GPT_HEAD_BYTES + usable_span(drive["size_bytes"])
        if start < end:
            tails.append(unpartitioned_tail(did, start, end))


def _zone_claimed_spans(state: dict[str, Any], drive_id: str) -> list[tuple[int, int]]:
    """Byte intervals on drive_id currently enrolled in any zone."""
    assert drive_id, "drive_id must be non-empty"
    return [(z["start_byte"], z["start_byte"] + z["span_bytes"]) for z in state["zones"]
            if any(m["drive_id"] == drive_id for m in z["members"])]


def _matching_free_part(drv: dict[str, Any], prev: dict[str, Any], claimed: list[tuple[int, int]]) -> dict[str, Any] | None:
    """Return drv partition matching prev if it lies outside every enrolled zone span."""
    if prev.get("part_num") is None:
        return None
    p_lo, p_hi = prev["start_byte"], prev["start_byte"] + prev["span_bytes"]
    if any(lo < p_hi and p_lo < hi for lo, hi in claimed):
        return None
    for part in drv.get("partitions", []):
        if (part.get("part_num") == prev["part_num"] and part.get("start_byte") == prev["start_byte"]
                and part.get("span_bytes") == prev["span_bytes"]):
            return part
    return None


def _keep_prev_tail(
    prev: dict[str, Any], merged: list[dict[str, Any]], drv: dict[str, Any], claimed: list[tuple[int, int]]
) -> None:
    """Preserve one surviving drive tail record or restore its untouched partition identity."""
    p_lo, p_hi = prev["start_byte"], prev["start_byte"] + prev["span_bytes"]
    free_part = _matching_free_part(drv, prev, claimed)
    exact = next((t for t in merged if t.get("drive_id") == prev.get("drive_id") and t.get("start_byte") == p_lo
                  and t.get("span_bytes") == prev["span_bytes"]), None)
    if exact is not None:
        if free_part is not None and exact.get("part_num") is None:
            exact["part_num"] = free_part["part_num"]
            exact["part_path"] = free_part.get("part_path")
        return
    overlaps_tail = any(t.get("drive_id") == prev.get("drive_id") and "start_byte" in t and "span_bytes" in t
                        and t["start_byte"] < p_hi and p_lo < t["start_byte"] + t["span_bytes"] for t in merged)
    if overlaps_tail or any(lo < p_hi and p_lo < hi for lo, hi in claimed):
        return
    kept = dict(prev)
    if kept.get("part_num") is not None and free_part is None:
        kept["part_num"], kept["part_path"] = None, None
    elif free_part is not None:
        kept["part_path"] = free_part.get("part_path")
    merged.append(kept)


def _merge_surviving_tails(
    state: dict[str, Any], retired: set[str], new_id: str, tails: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Carry surviving drives' unclaimed lower tails and untouched partitioned-tail identities across replace."""
    assert isinstance(tails, list), "tails must be a list"
    drives = {d["drive_id"]: d for d in state["drives"] if d.get("status") not in ("removed", "replaced", "failed")}
    merged = [dict(t) for t in tails]
    for prev in state.get("unprotected_tails") or []:
        did = prev.get("drive_id")
        if did in retired or did == new_id or did not in drives or "start_byte" not in prev or "span_bytes" not in prev:
            continue
        _keep_prev_tail(prev, merged, drives[did], _zone_claimed_spans(state, did))
    return merged


def commit(state: dict[str, Any], journal: dict[str, Any], drive_rec: dict[str, Any]) -> None:
    """Retire the replaced drive and any earlier disk, set the final tails and drop the journal."""
    retired = {journal["old_id"], *journal["previous_ids"]} - {None}
    for zone in state["zones"]:
        held = sorted(m["drive_id"] for m in zone["members"] if m["drive_id"] in retired)
        if held:
            raise TranscendSysError(f"zone {zone['zone_idx']} still records {held} at the end of the replace")
    for drive in state["drives"]:
        if drive["drive_id"] in retired:
            drive["status"] = "replaced"
    paths = {p["part_num"]: p["part_path"] for p in drive_rec["partitions"]}
    tails = []
    for tail in journal["new_tails"]:
        tail = dict(tail)
        if tail.get("drive_id") == journal["new_id"] and tail.get("part_num") is not None:
            tail["part_path"] = paths[tail["part_num"]]
        tails.append(tail)
    state["unprotected_tails"] = _merge_surviving_tails(state, retired, journal["new_id"], tails)
    state["zones"].sort(key=lambda z: z["zone_idx"])
    del state[KEYS[kind(journal)]]
    account_unpartitioned_ends(state)
