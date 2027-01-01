#!/usr/bin/env python3
"""Extended TranscendRAID pool operations: online replace & tail-band promotion."""
from __future__ import annotations

from uuid import uuid4

import copy
import os
import sys
from collections.abc import Collection
from typing import Any

import transcend_old_arrays as old_arrays
import transcend_rebind as rebind
import transcend_replace_journal as replacing
from transcend_reclaim_replace import restore_for_replace
from transcend_remove import array_uuid
from transcend_remove_resume import NotRebuilt
import transcend_recovery_names as recovery_names
from transcend_math import (
    GPT_HEAD_BYTES,
    GPT_TAIL_BYTES,
    MAX_PARTITIONS,
    compute_zone_usable,
    min_drives_for_mode,
    select_zone_geometry,
    split_span,
    usable_span,
    zone_redundancy,
)
from transcend_sys import (
    FAILURE,
    OTHER_NAMES,
    TranscendSysError,
    btrfs_device_list,
    create_md_zone,
    guids_on_record,
    has_failed,
    is_strange,
    md_dev_path,
    md_member_role,
    members_in_service,
    needs_member,
    operation_timeout_seconds,
    own_label,
    part_path,
    partlabel_path,
    read_md_state,
    run_cmd,
    stop_leftovers, stop_md_zone,
    validate_enrolled_target,
    validate_pool_name,
    validate_target_device,
    wait_md_idle,
    write_gpt_partitions,
)


def _find_drive_record(state: dict[str, Any], target: str) -> dict[str, Any]:
    """Locate active/missing/failed drive record by drive_id or canonical device path."""
    assert target, "old target must be non-empty"
    assert isinstance(state.get("drives"), list), "state drives missing"
    real_target = os.path.realpath(target) if target.startswith("/") else target
    for d in state["drives"]:
        matches = d["drive_id"] == target or os.path.realpath(d["path"]) == real_target
        if d.get("status") in ("removed", "replaced"):
            if matches and d.get("status") == "removed":
                raise TranscendSysError(
                    f"drive {target!r} was already removed by reprotect/remove; use 'add --device <new>' instead"
                )
            continue
        if matches:
            return d
    raise TranscendSysError(f"drive {target!r} not found among active/missing drives")


def _other_live_parts(state: dict[str, Any], old_id: str, new_id: str = "") -> set[str]:
    """Return partition realpaths currently attributed to all other pool drives/zones."""
    assert isinstance(state.get("drives"), list) and isinstance(state.get("zones"), list), "state malformed"
    assert old_id, "old_id must be non-empty"
    excluded = {old_id, new_id} if new_id else {old_id}
    return {
        os.path.realpath(p["part_path"])
        for d in state["drives"]
        if d["drive_id"] not in excluded and d.get("status") not in ("removed", "replaced")
        for p in d.get("partitions", [])
    } | {
        os.path.realpath(m["part_path"])
        for z in state["zones"]
        for m in z["members"]
        if m["drive_id"] not in excluded
    }


def verify_zone_healthy(
    z: dict[str, Any],
    read_md_state_fn: Any,
    active_md_members_fn: Any,
    action: str,
) -> None:
    """Fail closed unless zone md array is present, non-degraded, idle, and all members are active."""
    assert callable(read_md_state_fn) and callable(active_md_members_fn), "zone probes required"
    live = read_md_state_fn(z["md_path"])
    if not live["present"] or live["degraded"] != 0 or live["sync_action"] != "idle":
        raise TranscendSysError(f"cannot {action}: zone {z['md_path']} is missing, degraded or syncing")
    if any("#detached-" in m["part_path"] for m in z["members"]):
        raise TranscendSysError(f"cannot {action}: zone {z['md_path']} has detached member")
    z_active = active_md_members_fn(os.path.realpath(z["md_path"]), strict=True)
    expected = {os.path.realpath(m["part_path"]) for m in z["members"]}
    if len(expected) != z["raid_devices"] or z_active != expected:
        raise TranscendSysError(f"cannot {action}: zone {z['md_path']} has inactive members")


def verify_add_zones_healthy(
    pool: str,
    state: dict[str, Any],
    read_md_state_fn: Any,
    active_md_members_fn: Any,
) -> None:
    """Fail closed before partitioning if any zone is degraded, syncing, missing, or detached."""
    assert pool and isinstance(state.get("zones"), list), "pool and zones required"
    assert state["zones"], f"pool {pool} has no zones"
    for z in state["zones"]:
        verify_zone_healthy(z, read_md_state_fn, active_md_members_fn, f"add drive to {pool}")
    import transcend_rebuild_alias as rebuild_alias
    rebuild_alias.require_own_names(state, state["zones"])


def _has_a_place(z: dict[str, Any], read_md_state_fn: Any, active_md_members_fn: Any) -> bool:
    """Whether a zone that the new disk is to widen is idle and only lacks slices. The new disk takes the place of one then, instead of a further one. Without
    that, neither of two drives could be replaced when each is missing in a zone that the other one's new disk has to widen."""
    live = read_md_state_fn(z["md_path"])
    if not live["present"] or live["sync_action"] != "idle" or any(m.get("quarantined_slot") for m in z["members"]):
        return False
    return active_md_members_fn(os.path.realpath(z["md_path"]), strict=True) < {os.path.realpath(m["part_path"]) for m in z["members"]}


def _preflight_replace_zones(
    *,
    pool: str,
    state: dict[str, Any],
    old_id: str,
    old_online: bool,
    real_new: str,
    size_bytes: int,
    other_live_parts: set[str],
    read_md_state_fn: Any,
    active_md_members_fn: Any,
) -> None:
    """Validate replace capacity and fail before GPT writes if a live source sits on a degraded/syncing zone. When the source is dead, a zone that is to be
    widened may lack a slice."""
    assert callable(read_md_state_fn) and callable(active_md_members_fn), "zone probes required"
    new_limit = GPT_HEAD_BYTES + usable_span(size_bytes)
    old_zones = [z for z in state["zones"] if any(m["drive_id"] == old_id for m in z["members"])]
    old_max_end = max((z["start_byte"] + z["span_bytes"] for z in old_zones), default=GPT_HEAD_BYTES)
    if new_limit < old_max_end:
        raise TranscendSysError(f"replacement {real_new} ({new_limit} B) smaller than replaced span ({old_max_end} B)")
    widen_zones = [
        z for z in state["zones"]
        if all(m["drive_id"] != old_id for m in z["members"]) and (z["start_byte"] + z["span_bytes"] <= new_limit)
    ]
    all_slots_live = bool(old_zones)
    for z in old_zones:
        live = read_md_state_fn(z["md_path"])
        if not live["present"]:
            raise TranscendSysError(f"cannot replace member in missing zone {z['md_path']}")
        old_p = next(m["part_path"] for m in z["members"] if m["drive_id"] == old_id)
        z_active = active_md_members_fn(os.path.realpath(z["md_path"]), strict=True)
        slot_live = (
            old_online and ("#detached-" not in old_p)
            and (os.path.realpath(old_p) not in other_live_parts) and (os.path.realpath(old_p) in z_active)
        )
        if slot_live:
            if live["degraded"] != 0 or live["sync_action"] != "idle":
                raise TranscendSysError(f"cannot replace live member {old_id}: zone {z['md_path']} is degraded or syncing")
            if any("#detached-" in m["part_path"] for m in z["members"]) or z_active != {os.path.realpath(m["part_path"]) for m in z["members"]}:
                raise TranscendSysError(f"cannot replace live member {old_id}: zone {z['md_path']} has inactive members")
        else:
            all_slots_live = False
    if all_slots_live or not old_zones:
        old_idxs = {z["zone_idx"] for z in old_zones}
        extra_zones = [z for z in state["zones"] if z["zone_idx"] not in old_idxs]
    else:
        extra_zones = [z for z in widen_zones if not _has_a_place(z, read_md_state_fn, active_md_members_fn)]
    for z in extra_zones:
        verify_zone_healthy(z, read_md_state_fn, active_md_members_fn, f"replace or widen in {pool}")
    import transcend_rebuild_alias as rebuild_alias
    rebuild_alias.require_own_names(state, widen_zones)


def _can_be(state: dict[str, Any], drive: dict[str, Any], part: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether the partition in this row of lsblk can be the one that the pool has on record. That of another disk can be without a label, but not without a PARTUUID.
    What is not reported proves nothing, and a PARTUUID that an unfinished command has planned is one of the pool's as well."""
    found, saved = ((guid or "").lower() for guid in (row.get("partuuid"), part.get("partuuid")))
    return (row.get("partlabel") in (None, "", f"{state['pool']}_{drive['drive_id']}_p{part['part_num']}")
            and (found == saved or not saved or not is_strange(found, guids_on_record(state))))


def require_names(state: dict[str, Any], cleared: Collection[str] = ()) -> None:
    """md and Btrfs work for hours in one step. Disks that were away for a moment meanwhile can have got each other's names. So before a command clears a slice by
    force, it looks whether each name still leads to the slice that it was read for. cleared are the slices that it clears next: those count also when the pool goes on
    without their drive."""
    rows = {row["path"]: row for row in rebind._partition_inventory()}
    for drive in state["drives"]:
        left = drive.get("status") in ("removed", "replaced")
        for part in (part for part in drive["partitions"] if not left or part["part_path"] in cleared):
            if not _can_be(state, drive, part, rows.get(part["part_path"], {})):
                raise TranscendSysError(f"{part['part_path']} is another partition now than when the command began: {OTHER_NAMES}")


def _replace_zone_slot(
    *,
    state: dict[str, Any],
    z: dict[str, Any],
    old_id: str,
    new_id: str,
    new_part: str,
    new_part_num: int,
    old_online: bool,
    active_md_members_fn: Any,
    other_live_parts: set[str] | None = None,
) -> None:
    """Replace one member slot in an existing mdadm zone online."""
    assert old_id != new_id, "old_id and new_id must differ"
    real_md = os.path.realpath(z["md_path"])
    old_m = next(m for m in z["members"] if m["drive_id"] == old_id)
    old_part = old_m["part_path"]
    real_old_part = os.path.realpath(old_part)
    # A quarantined slot has no former block device available for retirement here.
    shared = real_old_part in (other_live_parts or set()) or old_m.get("quarantined_slot", False)
    active = active_md_members_fn(real_md, strict=True)
    slot_live = old_online and (not shared) and ("#detached-" not in old_part) and (real_old_part in active)
    if slot_live:
        _exchange(state, z, old_part, new_part)
        run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
    else:
        if not shared and real_old_part not in active:
            run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)
            run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
        _add_slice(state, real_md, new_part)
        _wait_filled(real_md, new_part)
    if old_online and not shared and os.path.exists(old_part):
        _clear_former(state, real_md, old_part)
    z["members"] = [
        {"drive_id": new_id, "part_path": new_part, "part_num": new_part_num} if m["drive_id"] == old_id else m
        for m in z["members"]
    ]


def _clear_former(state: dict[str, Any], real_md: str, part: str) -> None:
    """Clear the md superblock of a slice that has left the zone, so that md does not use it again. mdadm does that by force also under an array that has the
    slice in service (measured). A last drive can drop out meanwhile, and md keeps the slice then."""
    if md_member_role(real_md, part) not in (None, "faulty"):
        raise TranscendSysError(f"{part} is still in service in {real_md}. Other members may have dropped out: check /proc/mdstat")
    _clear_slice(state, part)


def _clear_slice(state: dict[str, Any], part: str) -> None:
    """Clear a slice that is not used, by force. Its name is looked up right before that, and not once for several slices: mdadm and udev can have needed a while,
    and another disk can have got the name."""
    require_names(state, [part])
    run_cmd(["mdadm", "--zero-superblock", "--force", part], check=False)


def _add_slice(state: dict[str, Any], real_md: str, part: str, *names: str, check: bool = True) -> Any:
    """Add a slice of the new disk to an array that does not have it. It can have been there before: a cable was loose, or the machine started without the disk.
    mdadm would copy only what the log of the others names then, as if nothing else could have changed the slice. So it is cleared, and md writes all of it. Not
    when the array has failed meanwhile: then the slice can be needed to start the zone again."""
    _require_enough(real_md)
    _clear_former(state, real_md, part)
    return run_cmd(["mdadm", "--manage", real_md, "--add", part, *names], check=check)


def _require_enough(real_md: str) -> None:
    """Refuse to go on with an array that has failed, and say how the pool gets it back."""
    if has_failed(real_md):
        raise TranscendSysError(f"{real_md} has failed: {FAILURE}")


def _wait_filled(real_md: str, part: str) -> None:
    """Wait until md has filled this slice, and check that it has. A new disk can fail meanwhile. Then the slice that it was to follow stays in service, and the
    zone goes on listing that one. md also ends the filling when the drives with the data drop out. Then the new disk is not to blame."""
    wait_md_idle(real_md)
    if md_member_role(real_md, part) != "in_sync":
        _require_enough(real_md)
        raise TranscendSysError(f"md did not fill {part} in {real_md}. Its disk may have failed: see the kernel log, and run the command again, with another disk if it has")


def _do_without(state: dict[str, Any], z: dict[str, Any], part: str) -> None:
    """The zone is to go on without this slice. Its array can need it when other drives have dropped out since the command began. One of them can be attached again: a
    cable was loose. md does not take such a slice back by itself. It gets it here, cleared, and writes all of it."""
    real_md = os.path.realpath(z["md_path"])
    there = {row["path"] for row in rebind._partition_inventory()} if needs_member(real_md, part) else set()
    for own in (member["part_path"] for member in z["members"]):
        if own in there and needs_member(real_md, part) and _role_afresh(real_md, own) is None:
            _add_slice(state, real_md, own, check=False)
            wait_md_idle(real_md)
    if needs_member(real_md, part):
        raise TranscendSysError(f"{part} cannot leave zone {z['zone_idx']}, which would fail without it: too many other drives have dropped out of the zone. Attach those "
                                "that still work, and run the command again. The files can still be read")


def _exchange(state: dict[str, Any], z: dict[str, Any], old_part: str, new_part: str) -> None:
    """Let md fill the new slice while the old one stays in service. When another drive has been lost since the command began, the zone lacks a member, and md
    would use a slice that is added for that place. So one command adds it and names the slice that it takes over from: mdadm lets md begin when it is done."""
    real_md, names = os.path.realpath(z["md_path"]), ["--replace", old_part, "--with", new_part]
    wait_md_idle(real_md)
    done = _add_slice(state, real_md, new_part, *names, check=False)
    if done.returncode == 0:
        return _wait_filled(real_md, new_part)
    if md_member_role(real_md, new_part) in (None, "faulty"):
        raise TranscendSysError(f"mdadm could not give {new_part} the place of {old_part} in {real_md}: {done.stderr.strip()}")
    # It was added, but md was at work: a check can begin at any time. A zone that lacks a member fills that place with it now. In a complete one it is a spare.
    # The old slice stays in service until the new one is filled.
    wait_md_idle(real_md)
    if md_member_role(real_md, new_part) == "spare":
        run_cmd(["mdadm", "--manage", real_md, *names])
    _wait_filled(real_md, new_part)
    if md_member_role(real_md, old_part) == "in_sync":
        _do_without(state, z, old_part)
        run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)


def _replacement_tail_zones(state, old_id, widen_zones):
    """Preserve replacement capacity when a synced claimant already took the failed drive's extent."""
    drive = next(d for d in state["drives"] if d["drive_id"] == old_id)
    marked = {(p["replacement_tail_zone_idx"], p["start_byte"], p["span_bytes"])
              for p in drive["partitions"] if p.get("reclaim_failed") and "replacement_tail_zone_idx" in p}
    return [z for z in widen_zones if (z["zone_idx"], z["start_byte"], z["span_bytes"]) in marked]


def _plan_replace(*, state: dict[str, Any], old_id: str, new_id: str, real_new: str, size_bytes: int,
                  plan_tail_unlocks_fn: Any) -> dict[str, Any]:
    """Zones the replacement takes over, widens and opens, and the slices of its partition table."""
    new_limit = GPT_HEAD_BYTES + usable_span(size_bytes)
    old_zones = [z for z in state["zones"] if any(m["drive_id"] == old_id for m in z["members"])]
    old_max_end = max((z["start_byte"] + z["span_bytes"] for z in old_zones), default=GPT_HEAD_BYTES)
    if new_limit < old_max_end:
        raise TranscendSysError(f"replacement {real_new} ({new_limit} B) smaller than replaced span ({old_max_end} B)")
    widen_zones = [
        z for z in state["zones"]
        if all(m["drive_id"] != old_id for m in z["members"]) and (z["start_byte"] + z["span_bytes"] <= new_limit)
    ]
    tail_zones = _replacement_tail_zones(state, old_id, widen_zones)
    widen_zones = [z for z in widen_zones if z not in tail_zones]
    covered = sorted(old_zones + widen_zones, key=lambda item: item["zone_idx"])
    unlock_zones, new_tails = plan_tail_unlocks_fn(state, new_id, new_limit)
    slices = [(z["start_byte"], z["span_bytes"]) for z in covered] + [
        (uz["start_byte"], uz["span_bytes"]) for uz in unlock_zones
    ]
    slices.extend((z["start_byte"], z["span_bytes"]) for z in tail_zones)
    assert len(slices) > 0, "replacement drive covers zero zones"
    return {"old_zones": old_zones, "widen_zones": widen_zones, "covered": covered, "unlock_zones": unlock_zones,
            "new_tails": new_tails, "slices": slices}


def _replacement_record(*, new_id: str, real_new: str, size_bytes: int, serial: str, slices: list,
                        parts: list[str], partuuids: list[str]) -> dict[str, Any]:
    """The new drive's record; its partitions join zones as the steps finish."""
    part_recs = [
        {"part_num": i, "part_path": parts[i - 1], "partuuid": partuuids[i - 1],
         "start_byte": sb, "span_bytes": sp, "zone_idx": None}
        for i, (sb, sp) in enumerate(slices, start=1)
    ]
    return {"drive_id": new_id, "path": real_new, "size_bytes": size_bytes,
            "serial": serial, "status": "online", "partitions": part_recs}


def _setup_new_drive_for_replace(
    *,
    pool: str,
    state: dict[str, Any],
    old_id: str,
    new_id: str,
    real_new: str,
    size_bytes: int,
    serial: str,
    plan_tail_unlocks_fn: Any,
    reserve: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any], list[dict[str, Any]]]:
    """Partition replacement drive and plan affected/widened/unlocked zones. `reserve(plan, partuuids)` runs between
    the plan and the partition table, so that the replace is saved before any disk carries the new ID."""
    plan = _plan_replace(state=state, old_id=old_id, new_id=new_id, real_new=real_new, size_bytes=size_bytes,
                         plan_tail_unlocks_fn=plan_tail_unlocks_fn)
    import transcend_rebuild_alias as rebuild_alias
    rebuild_alias.require_unused_names(pool, plan["unlock_zones"])
    partuuids = [str(uuid4()) for _ in plan["slices"]]
    if reserve is not None:
        reserve(plan, partuuids)
    parts = write_gpt_partitions(real_new, plan["slices"], label_prefix=f"{pool}_{new_id}", seen=(size_bytes, serial), partuuids=partuuids)
    drive_rec = _replacement_record(new_id=new_id, real_new=real_new, size_bytes=size_bytes, serial=serial,
                                    slices=plan["slices"], parts=parts, partuuids=partuuids)
    new_tails = list(plan["new_tails"])
    for part in drive_rec["partitions"][len(plan["covered"]) + len(plan["unlock_zones"]):]:
        new_tails.append({key: part[key] for key in ("part_num", "part_path", "start_byte", "span_bytes")})
        new_tails[-1]["drive_id"] = new_id
    return plan["old_zones"], plan["widen_zones"], plan["unlock_zones"], parts, drive_rec, new_tails


def _journal_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The zone steps in the order the replace runs them: the old drive's places, then the steps of an add."""
    old_idxs = {z["zone_idx"] for z in plan["old_zones"]}
    slots = [{"kind": "slot", "zone_idx": z["zone_idx"], "part_num": n} for n, z in enumerate(plan["covered"], start=1) if z["zone_idx"] in old_idxs]
    return slots + [step for step in _add_steps(plan["covered"], plan["unlock_zones"]) if step["zone_idx"] not in old_idxs]


def _add_steps(covered: list[dict[str, Any]], unlock_zones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The zone steps of an add, in the order add runs them: opened zones, then widenings, which can need the room that these give."""
    base = len(covered)
    steps = [{"kind": "unlock", "zone_idx": uz["zone_idx"], "part_num": base + n, "start_byte": uz["start_byte"],
              "span_bytes": uz["span_bytes"], "member_ids": list(uz["member_ids"])}
             for n, uz in enumerate(unlock_zones, start=1)]
    steps.extend({"kind": "widen", "zone_idx": z["zone_idx"], "part_num": n} for n, z in enumerate(covered, start=1))
    return steps


def _journal_tails(plan: dict[str, Any], new_id: str) -> list[dict[str, Any]]:
    """The tails once the replace is complete; the new disk's tail partitions get their paths at the end."""
    first = len(plan["covered"]) + len(plan["unlock_zones"])
    tails = [dict(t) for t in plan["new_tails"]]
    tails.extend({"drive_id": new_id, "part_num": n, "part_path": None, "start_byte": sb, "span_bytes": sp}
                 for n, (sb, sp) in enumerate(plan["slices"][first:], start=first + 1))
    return tails


def record_phase(progress: dict[str, Any], phase: str, save: Any) -> None:
    """Record a finished sub-step of a widening or a zone opening and make it durable before the next one starts."""
    progress["phase"] = phase
    save()


def fresh_md_uuid() -> str:
    """An md UUID in mdadm's notation, chosen before the array exists so that a rerun can recognise the array."""
    raw = uuid4().hex
    return ":".join(raw[i:i + 8] for i in range(0, 32, 8))


def registered(mountpoint: str, device: str) -> bool:
    """Whether the mounted filesystem uses `device`. Btrfs must account for every device it has, so a missing device
    is an error rather than an answer."""
    real = os.path.realpath(device)
    return any(path == real for _, path in btrfs_device_list(mountpoint, strict=True))


def nameless(state: dict[str, Any]) -> list[str]:
    """The arrays that the pool's filesystem uses, but to which no zone's name leads. After a restart, an old half of a mirror can have the name of a zone, and
    the zone's own array runs under another one. An unfinished replace or add goes by the names, and would take such a zone for one that it has emptied."""
    steps = (replacing.pending(state) or {}).get("steps", [])
    names = [zone["md_path"] for zone in state["zones"]] + [md_dev_path(state["pool"], step["zone_idx"]) for step in steps]
    return sorted({path for _, path in btrfs_device_list(state["mountpoint"], strict=True)} - {os.path.realpath(name) for name in names})


def array_at(md_path: str, parts: list[str], md_uuid: str, mountpoint: str, active_members: Any) -> str | None:
    """What an interruption left at a zone's name: "registered" once Btrfs uses the array (only the planned one may
    be), "planned" for the planned array that Btrfs does not use yet, None when there is no array worth keeping.

    mdadm makes a RAID5 with its last member empty, and md fills that one from the others, for hours. Until then the array is lost with any one of its drives.
    When the command was cut off meanwhile, md goes on with it. So a planned array is one that md has built, and this waits for that."""
    live = read_md_state(md_path)
    if not live["present"]:
        return None
    device = live["real_dev"]
    uuid = array_uuid("--detail", device)
    if registered(mountpoint, device):
        if uuid != md_uuid:
            raise TranscendSysError(f"Btrfs uses {device} at {md_path}, which is not the array this operation planned")
        return "registered"
    planned = {os.path.realpath(p) for p in parts}
    if uuid != md_uuid or active_members(device, strict=True) != planned:
        return None
    wait_md_idle(device)
    return "planned" if all(md_member_role(device, part) == "in_sync" for part in planned) else None


def plan_tail(drive: dict[str, Any], start_byte: int, span_bytes: int) -> dict[str, Any]:
    """The tail partition that a zone needs on `drive`: an exact one it already has, else the lowest free number with a
    new GUID once the unattached partitions it overlaps are deleted. Nothing on disk changes here."""
    end_byte = start_byte + span_bytes
    for part in drive["partitions"]:
        if (part.get("reclaim_failed") and part["start_byte"] < end_byte
                and start_byte < part["start_byte"] + part["span_bytes"]):
            raise TranscendSysError("requested tail overlaps a failed released-slice recovery member")
    for p in drive["partitions"]:
        if p["start_byte"] == start_byte and p["span_bytes"] == span_bytes:
            return {"part_num": int(p["part_num"]), "partuuid": p.get("partuuid"), "delete": []}
    overlap = [p for p in drive["partitions"]
               if p["start_byte"] < end_byte and start_byte < p["start_byte"] + p["span_bytes"]]
    for p in overlap:
        assert p.get("zone_idx") is None, f"tail slice overlaps active zone z{p.get('zone_idx')}"
    gone = {int(p["part_num"]) for p in overlap}
    used = {int(p["part_num"]) for p in drive["partitions"]} - gone
    num = next((n for n in range(1, MAX_PARTITIONS + 1) if n not in used), None)
    if num is None:
        raise TranscendSysError(f"no free GPT partition number on {drive['drive_id']}: {MAX_PARTITIONS} are in use")
    return {"part_num": num, "partuuid": str(uuid4()), "delete": [[int(p["part_num"]), p.get("partuuid")] for p in overlap]}


def plan_slots(scratch: dict[str, dict[str, Any]], member_ids: list[str], start: int, span: int, zone_idx: int) -> dict[str, Any]:
    """The partition that each drive gets for a new zone, by drive. `scratch` is a copy of the drive records, by drive. It
    is changed as the partition tables will be, so that the plan for the next zone starts from there."""
    slots = {}
    for did in member_ids:
        slot = plan_tail(scratch[did], start, span)
        gone = {int(num) for num, _guid in slot["delete"]} | {int(slot["part_num"])}
        scratch[did]["partitions"] = [p for p in scratch[did]["partitions"] if int(p["part_num"]) not in gone]
        scratch[did]["partitions"].append({"part_num": slot["part_num"], "partuuid": slot["partuuid"], "start_byte": start,
                                           "span_bytes": span, "zone_idx": zone_idx})
        slots[did] = slot
    return slots


def taken_apart(state: dict[str, Any], journal: dict[str, Any], read_md: Any) -> set[int]:
    """Zones without an array because a half-done widening stopped or has not yet rebuilt it. Only these may be
    passed over by a probe of every array; any other missing array is still an error."""
    begun = {s["zone_idx"] for s in journal["steps"][:replacing.MAX_STEPS]
             if (s.get("widen") or {}).get("phase") and s["zone_idx"] not in journal["done"]}
    return {z["zone_idx"] for z in state["zones"] if z["zone_idx"] in begun and not read_md(z["md_path"])["present"]}


def _occupants_online(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any]) -> dict[str, bool]:
    """Whether each drive this replace takes slots from is attached with a partition active in some array, one that it was opening among them."""
    givers = {journal["old_id"], *journal["previous_ids"]} - {None}
    if not givers:
        return {}
    active: set[str] = set()
    apart = taken_apart(state, journal, helpers.get("read_md_state", read_md_state))
    for z in state["zones"]:
        if z["zone_idx"] not in apart:
            active |= helpers["active_md_members"](os.path.realpath(z["md_path"]), strict=True)
    for step in journal["steps"][:replacing.MAX_STEPS]:
        if (step.get("open") or {}).get("phase") == "wiped":
            active |= helpers["active_md_members"](os.path.realpath(md_dev_path(state["pool"], step["zone_idx"])))
    return {
        d["drive_id"]: helpers["drive_present"](d["path"])
        and any(os.path.realpath(p["part_path"]) in active for p in d.get("partitions", []))
        for d in state["drives"] if d["drive_id"] in givers
    }


def _finish_slot(*, state: dict[str, Any], z: dict[str, Any], giver: str, new_id: str, new_part: str, part_num: int, online: bool, other_live: set[str]) -> None:
    """The new slice is already in the array: let its rebuild or exchange finish, then retire the old slice. As long as it was a spare, md can have used
    it for the place of another drive that dropped out. Then the zone has both, and it lacks that drive when the old slice has left, as before."""
    real_md = os.path.realpath(z["md_path"])
    old_m = next(m for m in z["members"] if m["drive_id"] == giver)
    old_part = old_m["part_path"]
    shared = os.path.realpath(old_part) in other_live or old_m.get("quarantined_slot", False)
    wait_md_idle(real_md)
    if online and not shared and md_member_role(real_md, new_part) == "spare" and md_member_role(real_md, old_part) == "in_sync":
        run_cmd(["mdadm", "--manage", real_md, "--replace", old_part, "--with", new_part])
    _wait_filled(real_md, new_part)
    old_role = None if shared else md_member_role(real_md, old_part)
    if old_role == "in_sync":
        _do_without(state, z, old_part)
    if old_role is not None:
        run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)
        run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
    if online and not shared and os.path.exists(old_part):
        _clear_former(state, real_md, old_part)
    z["members"] = [
        {"drive_id": new_id, "part_path": new_part, "part_num": part_num} if m["drive_id"] == giver else m
        for m in z["members"]
    ]


def _drop_unrecorded(state: dict[str, Any], z: dict[str, Any], journal: dict[str, Any], part_num: int, new_part: str) -> None:
    """An earlier disk of this replace can be in the zone's array without being recorded there. Take its slice out
    first, so that the slice the zone records is the one that fills the place. md can have filled it when the command
    was gone: then the replaced drive has left the array, and others can have dropped out since. So the new slice gets
    the data before the earlier one goes. The zone keeps at least the redundancy it had when this command began.
    With several earlier disks, md can still be copying from one to another. The one without the data goes first."""
    real_md = os.path.realpath(z["md_path"])
    earlier = set(journal["previous_ids"]) - {m["drive_id"] for m in z["members"]}
    parts = [p["part_path"] for d in state["drives"] if d["drive_id"] in earlier for p in d["partitions"] if p["part_num"] == part_num]
    for part in sorted(parts, key=lambda part: md_member_role(real_md, part) == "in_sync"):
        if md_member_role(real_md, part) == "in_sync":
            _fill_first(state, real_md, part, new_part)
        if md_member_role(real_md, part) is not None:
            _take_slice_out(state, z, part)


def _role_afresh(real_md: str, part: str) -> str | None:
    """The role of a slice in an array. One that md has put out is taken out of it first, so that it can be added again."""
    role = md_member_role(real_md, part)
    if role == "faulty":
        run_cmd(["mdadm", "--manage", real_md, "--remove", part], check=False)
        role = md_member_role(real_md, part)
    return role


def _fill_first(state: dict[str, Any], real_md: str, part: str, new_part: str) -> None:
    """Let md fill the new slice while this one is still in the array: in an empty place if there is one, else in exchange for this one."""
    if _role_afresh(real_md, new_part) is None:
        _add_slice(state, real_md, new_part)
    wait_md_idle(real_md)
    if md_member_role(real_md, new_part) == "spare":
        run_cmd(["mdadm", "--manage", real_md, "--replace", part, "--with", new_part])
    _wait_filled(real_md, new_part)


def _take_slice_out(state: dict[str, Any], z: dict[str, Any], part: str) -> None:
    """Fail and remove an abandoned disk's slice from an array, and check that it has left. md can have given it the place of a member that has
    dropped out since."""
    real_md = os.path.realpath(z["md_path"])
    _do_without(state, z, part)
    run_cmd(["mdadm", "--manage", real_md, "--fail", part], check=False)
    run_cmd(["mdadm", "--manage", real_md, "--remove", part], check=False)
    if md_member_role(real_md, part) is not None:
        raise TranscendSysError(f"cannot take {part} of an abandoned disk out of {real_md}")


def _slot_step(*, state: dict[str, Any], z: dict[str, Any], giver: str, new_id: str, new_part: str, part_num: int,
               online: bool, helpers: dict[str, Any]) -> None:
    """Take over one slot from the replaced drive or an earlier disk, continuing from where a run stopped."""
    other_live = _other_live_parts(state, giver, new_id)
    if _role_afresh(os.path.realpath(z["md_path"]), new_part) is None:
        _replace_zone_slot(
            state=state, z=z, old_id=giver, new_id=new_id, new_part=new_part, new_part_num=part_num, old_online=online,
            active_md_members_fn=helpers["active_md_members"], other_live_parts=other_live,
        )
        return
    _finish_slot(state=state, z=z, giver=giver, new_id=new_id, new_part=new_part, part_num=part_num, online=online, other_live=other_live)


def dropped_out(state: dict[str, Any], active_members: Any, present: Any, emptied: int | None = None) -> set[str]:
    """The drives that a new array must not get: those that are away, and those that md uses in none of their zones any more. Such a drive has failed, or it
    lacks what was written since. One with a bad slice in one zone is still good for the others. An array that does not run says nothing. Nor does one of a zone
    that this command has emptied: after a restart it can be made of those old slices that were not cleared yet, or lack a drive that came late. `emptied` is
    such a zone when the caller knows it better than the journal."""
    journal = replacing.pending(state)
    apart = taken_apart(state, journal, read_md_state) | {replacing.emptied_zone(state), emptied} if journal else set()
    listed, used = set(), set()
    for zone in state["zones"]:
        active = set() if zone["zone_idx"] in apart else active_members(os.path.realpath(zone["md_path"]), strict=True)
        if active:
            listed |= {m["drive_id"] for m in zone["members"]}
            used |= {m["drive_id"] for m in zone["members"] if os.path.realpath(m["part_path"]) in active}
    away = {d["drive_id"] for d in state["drives"] if d.get("status", "online") != "online" or not present(d["path"])}
    return away | listed - used


def leave_zone(state: dict[str, Any], zone_idx: int, member: dict[str, Any], present: Any) -> None:
    """A zone goes on without this slice, because its drive was lost, and no longer lists it. When the drive is back, assemble knows its old array by the number
    of the zone. A drive that is in no zone any more is no part of the pool."""
    drive = next(d for d in state["drives"] if d["drive_id"] == member["drive_id"])
    there = present(drive["path"])
    for part in drive["partitions"]:
        if part["part_num"] == member["part_num"]:
            part.update(zone_idx=None, left_zone=zone_idx)
            if there:
                part["reclaim_failed"] = True  # md has put it out, so it is not used again
    if all(m["drive_id"] != drive["drive_id"] for zone in state["zones"] for m in zone["members"]):
        drive["status"] = "failed" if there else "removed"


def _lost_member(state: dict[str, Any], z: dict[str, Any], step: dict[str, Any], active_members: Any) -> dict[str, Any] | None:
    """A member that this zone has lost, as long as its array is the old one: Btrfs still uses it, and no reshape has begun."""
    import transcend_remove_resume as removal
    widen, real_md = step.get("widen") or {}, os.path.realpath(z["md_path"])
    if widen.get("path") == "recreate" and (widen["phase"] != "decided" or not read_md_state(real_md)["present"]):
        return None
    if widen.get("path") == "grow" and read_md_state(real_md)["raid_disks"] == widen["width"]:
        return None
    active = active_members(real_md, strict=True)
    lost = next((m for m in z["members"] if os.path.realpath(m["part_path"]) not in active), None)
    if lost and widen.get("path") == "recreate":
        # An interrupted run can have moved the zone's data already, or Btrfs can still be at it.
        removal._verify_recovery_fs_idle(state, {})
        return lost if registered(state["mountpoint"], real_md) else None
    return lost


def _fill_lost_place(state: dict[str, Any], z: dict[str, Any], lost: dict[str, Any], step: dict[str, Any], journal: dict[str, Any], new_part: str,
                     helpers: dict[str, Any]) -> bool:
    """Another drive was lost since the command began. In this zone the new disk takes its place, instead of a further one, and the zone has its redundancy
    again. It gets the further place when the lost drive is replaced."""
    real_md = os.path.realpath(z["md_path"])
    receipts = recovery_names.begin_replace(state, z, {"drive_id": journal["new_id"], "part_path": new_part, "part_num": step["part_num"]})
    _take_over(state=state, z=z, giver=lost["drive_id"], step=step, journal=journal, new_part=new_part, online=False, receipts=receipts, helpers=helpers)
    if z["raid_level"] == "raid1" and read_md_state(real_md)["level"] != "raid1":
        run_cmd(["mdadm", "--grow", real_md, "--level=1"])  # it was made a raid5 of two, which can take a third member
        wait_md_idle(real_md)
    leave_zone(state, z["zone_idx"], lost, helpers["drive_present"])
    journal["new_tails"] = []  # planned for the end, with what the lost drive has. The saved tails are right as they are.
    return True


def left_beside(state: dict[str, Any], zone_idx: int) -> list[str]:
    """What an unfinished array of this zone can hold beside the slices of the zone: those of every disk that this command or an earlier one was run with, and
    those of drives that the zone has lost. After a restart, udev can have put them all into one array that did not start."""
    journal = replacing.pending(state) or {}
    nums = {step["part_num"] for step in journal.get("steps", []) if step["zone_idx"] == zone_idx}
    own = {journal.get("new_id"), *journal.get("previous_ids", [])}
    found = [partlabel_path(*own_label(state, drive["drive_id"], part["part_num"])) for drive in state["drives"] for part in drive["partitions"]
             if part.get("left_zone") == zone_idx or drive.get("status") == "replaced" or drive["drive_id"] in own and part["part_num"] in nums]
    return [path for path in found if path]


def stop_zone_arrays(state: dict[str, Any], zone_idx: int, md_path: str, parts: list[str]) -> None:
    """Stop every array that holds one of these slices of a zone that is to be built, and what has the zone's name. None of them has data. After a restart, udev
    can have made several arrays of what an interrupted run has left, and of the old slices of a drive that was lost: some wait for other members, and only one of them
    has the zone's name."""
    from transcend_rebuild_alias import free_names
    beside = left_beside(state, zone_idx)
    stop_leftovers(parts, beside)
    stop_md_zone(md_path)
    stop_leftovers(parts, beside, running=True)
    free_names(state, [md_path])


def give_up_zone(state: dict[str, Any], step: dict[str, Any], parts: list[str]) -> None:
    """Too few drives are left for a zone that was to be built. No data is in it: its slices are free again."""
    md_path, taken = md_dev_path(state["pool"], step["zone_idx"]), {os.path.realpath(part) for part in parts}
    require_names(state)
    stop_zone_arrays(state, step["zone_idx"], md_path, parts)
    for part in parts:
        _clear_slice(state, part)
    for record in (p for d in state["drives"] for p in d["partitions"] if os.path.realpath(p["part_path"]) in taken):
        record["zone_idx"] = None
    state["zones"] = [z for z in state["zones"] if z["zone_idx"] != step["zone_idx"]]


def plan_another_array(state: dict[str, Any], progress: dict[str, Any], phase: str) -> None:
    """An array that is made again with other disks gets another UUID. A slice that it goes without can keep the one before, and mdadm would take the two for
    the same array when the machine starts."""
    progress.update(new_uuid=fresh_md_uuid(), phase=phase, **replacing.made_again(state))
    if progress["transition"]:
        progress["transition"]["new_uuid"] = progress["new_uuid"]


def slice_of(state: dict[str, Any], drive_id: str, part_num: int) -> str:
    """The partition node of one drive's slice, as the state records it."""
    for drive in state["drives"]:
        found = [p["part_path"] for p in drive["partitions"] if p["part_num"] == part_num]
        if drive["drive_id"] == drive_id and len(found) == 1:
            return found[0]
    raise TranscendSysError(f"the state records no single partition {part_num} of drive {drive_id}")


def _widen_step(*, state: dict[str, Any], z: dict[str, Any], step: dict[str, Any], journal: dict[str, Any],
                new_part: str, state_dir: str, pool: str, helpers: dict[str, Any]) -> bool:
    """Widen a zone onto the new disk, one recorded sub-step at a time (step["widen"]). False when too few drives are left for it.

    When an earlier disk of this operation began the widening, its slice is taken out if it holds no pool data yet.
    Otherwise the widening finishes with that slice, and the zone has it when this returns."""
    progress = step.setdefault("widen", {})
    new_id = journal["new_id"]

    def save() -> None:
        helpers["save_state"](state_dir, pool, state)
    owner, own = progress.get("new_id", new_id), {"drive_id": new_id, "part_path": new_part, "part_num": step["part_num"]}
    if owner != new_id and not _earlier_slice_in_use(state, z, progress):
        _release_earlier_slice(state, z, progress, slice_of(state, owner, step["part_num"]))
        recovery_names.change_widen_disk(state, z, progress.get("transition"), owner, own)
        if progress["path"] == "recreate":
            plan_another_array(state, progress, "decided" if progress["phase"] == "decided" else "evacuated")
        progress["new_id"] = owner = new_id
        save()
    part = new_part if owner == new_id else slice_of(state, owner, step["part_num"])
    built = helpers["widen_existing_zone"](
        state=state, z=z, new_drive_id=owner, new_part_path=part, new_part_num=step["part_num"],
        redundancy=zone_redundancy(z["raid_level"], z["raid_devices"]), mountpoint=state["mountpoint"], state_dir=state_dir, pool=pool,
        progress=progress, save=save,
    )
    if not built:
        give_up_zone(state, step, [new_part, *(m["part_path"] for m in z["members"])])
        return False
    return True


def _earlier_slice_in_use(state: dict[str, Any], z: dict[str, Any], progress: dict[str, Any]) -> bool:
    """Whether the slice an earlier disk gave a half-done widening holds pool data: Btrfs uses the recreated array
    that contains it, or the array has begun to reshape onto it."""
    real_md = os.path.realpath(z["md_path"])
    if progress["path"] == "recreate":
        return progress["phase"] == "wiped" and registered(state["mountpoint"], real_md)
    if progress["phase"] == "grown":
        return True
    return progress["phase"] == "added" and read_md_state(real_md)["raid_disks"] == progress["width"]


def _release_earlier_slice(state: dict[str, Any], z: dict[str, Any], progress: dict[str, Any], part: str) -> None:
    """Take an earlier disk's slice out of a half-done widening where it holds no pool data. A spare that the grow
    added leaves the array, and the widening adds its own. A recreated array that Btrfs does not use is built again by the widening itself."""
    if progress["path"] != "grow":
        return
    if md_member_role(os.path.realpath(z["md_path"]), part) is not None:
        _take_slice_out(state, z, part)


def _open_without_lost(state: dict[str, Any], step: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any], save: Any) -> None:
    """A drive can be lost before the zone that its tail is for is opened. The zone is opened without it then. As long as Btrfs does not use the array, there is
    no data in it, and it is built again."""
    progress, own = step.get("open") or {}, {journal["new_id"], *journal["previous_ids"]}
    if progress.get("phase") == "wiped" and registered(state["mountpoint"], md_dev_path(state["pool"], step["zone_idx"])):
        return
    lost = (set(step["member_ids"]) - own) & dropped_out(state, helpers["active_md_members"], helpers["drive_present"])
    if not lost:
        return
    step["member_ids"] = [did for did in step["member_ids"] if did not in lost]
    journal["new_tails"] = []  # planned for the end, with this zone as it was to be. The saved tails are right as they are.
    if progress:
        _forget_deleted(state, {(did, int(num), guid) for did in lost if did in progress["tails"] for num, guid in progress["tails"][did]["delete"]})
        if progress["phase"] != "planned":
            _leave_unused(state, step, journal, lost, helpers["drive_present"])
        progress.update(md_uuid=fresh_md_uuid(), tails={did: plan for did, plan in progress["tails"].items() if did not in lost},
                        phase="planned" if progress["phase"] == "planned" else "partitioned")
        save()


def _forget_deleted(state: dict[str, Any], planned: set[tuple[str, int, Any]]) -> None:
    """These partitions of lost drives were to be deleted, and an interrupted run can have done it without a record. When such a drive is back, its table has to
    fit the record. So their space stays free, but without a partition."""
    gone = set()
    for drive in state["drives"]:
        named = [p for p in drive["partitions"] if (drive["drive_id"], int(p["part_num"]), p.get("partuuid")) in planned]
        gone |= {(drive["drive_id"], p["part_num"]) for p in named}
        drive["partitions"] = [p for p in drive["partitions"] if p not in named]
    for tail in state["unprotected_tails"]:
        if (tail["drive_id"], tail.get("part_num")) in gone:
            tail.update(part_num=None, part_path=None)


def _leave_unused(state: dict[str, Any], step: dict[str, Any], journal: dict[str, Any], lost: set[str], present: Any) -> None:
    """The array that was built with slices of lost drives holds no data and is not used. md must not start it from them beside the zone. When a drive that is
    away now is back, assemble knows the array by the number of the zone."""
    planned = {(did, int(tail["part_num"])) for did, tail in step["open"]["tails"].items()}
    planned |= {(did, step["part_num"]) for did in (journal["new_id"], *journal["previous_ids"])}
    slices = [(drive, part) for drive in state["drives"] for part in drive["partitions"] if (drive["drive_id"], part["part_num"]) in planned]
    stop_zone_arrays(state, step["zone_idx"], md_dev_path(state["pool"], step["zone_idx"]), [part["part_path"] for _, part in slices])
    for drive, part in slices:
        if drive["drive_id"] in lost:
            part["left_zone"] = step["zone_idx"]
        if drive["drive_id"] in lost | set(journal["previous_ids"]) and present(drive["path"]):
            _clear_slice(state, part["part_path"])


def _unlock_step(*, state: dict[str, Any], step: dict[str, Any], journal: dict[str, Any], new_part: str,
                 state_dir: str, pool: str, helpers: dict[str, Any]) -> bool:
    """Open a zone from tails and the new disk, one recorded sub-step at a time (step["open"]). It has the slice of an earlier disk of this operation when that
    disk had opened it already. False when too few drives are left for it.

    The tail partitions (number and GUID) and the array's UUID are saved before any partition table on another drive
    changes. A rerun adopts a partition that carries its planned GUID instead of appending it twice, and treats the
    array as a widening does: once Btrfs uses it, it is final; before that it holds no pool data. The part of a
    drive's tails that the zone takes is pruned in the save that records the drive's new table: a tail partition the
    opening deleted must not stay named by a saved tail, or the saved state cannot be loaded again."""
    def save() -> None:
        helpers["save_state"](state_dir, pool, state)
    _open_without_lost(state, step, journal, helpers, save)
    enough = select_zone_geometry(len(step["member_ids"]), state["redundancy"]) is not None
    progress = step.setdefault("open", {})
    new_id = journal["new_id"]
    uncertain = bool(progress.get("phase"))
    if not uncertain and enough:
        _plan_opening(state, step, new_id, progress)
        record_phase(progress, "planned", save)
    if progress.get("phase") == "planned":
        drives = {d["drive_id"]: d for d in state["drives"]}
        for did in [d for d in step["member_ids"] if d in progress["tails"]]:
            _drop_claimed_tails(state, dict(step, member_ids=[did]))
            helpers["ensure_tail_partition"](drives[did], step["start_byte"], step["span_bytes"], pool,
                                             plan=progress["tails"][did], adopt=uncertain)
            save()
        record_phase(progress, "partitioned", save)
        uncertain = False
    if not enough:
        give_up_zone(state, step, [new_part, *(slice_of(state, did, tail["part_num"]) for did, tail in progress.get("tails", {}).items())])
        return False
    owner = _opening_owner(state, step, progress, new_id, save)
    zone = opened_zone(state, step, progress, owner, new_part)
    zone["real_dev"] = _open_array(state, zone, progress, save, uncertain, helpers["active_md_members"])
    state["zones"].append(zone)
    _drop_claimed_tails(state, step)
    return True


def _plan_opening(state: dict[str, Any], step: dict[str, Any], new_id: str, progress: dict[str, Any]) -> None:
    """Fix each tail partition's number and GUID, and the array's UUID, before anything on disk changes."""
    drives = {d["drive_id"]: d for d in state["drives"]}
    tails = {did: plan_tail(drives[did], step["start_byte"], step["span_bytes"])
             for did in step["member_ids"] if did != new_id}
    progress.update(new_id=new_id, md_uuid=fresh_md_uuid(), tails=tails)


def _opening_owner(state: dict[str, Any], step: dict[str, Any], progress: dict[str, Any], new_id: str,
                   save: Any) -> str:
    """The drive whose slice the opened zone takes. An earlier disk of this operation keeps it only when Btrfs already
    uses the array; otherwise the array holds no pool data and is built again with the new disk."""
    owner = progress["new_id"]
    md_path = md_dev_path(state["pool"], step["zone_idx"])
    if owner != new_id and not (progress["phase"] == "wiped" and registered(state["mountpoint"], md_path)):
        owner = new_id
        progress.update(new_id=new_id, md_uuid=fresh_md_uuid(), phase="partitioned", **replacing.made_again(state))  # another UUID, as in plan_another_array
        save()
    return owner


def opened_zone(state: dict[str, Any], step: dict[str, Any], progress: dict[str, Any], owner: str,
                 new_part: str) -> dict[str, Any]:
    """The record of the zone being opened: the planned tail partitions, and the slice of the drive that holds the
    new disk's place."""
    members = []
    for did in step["member_ids"]:
        if did in progress["tails"]:
            num = progress["tails"][did]["part_num"]
            members.append({"drive_id": did, "part_path": slice_of(state, did, num), "part_num": num})
        else:
            part = new_part if owner == did else slice_of(state, owner, step["part_num"])
            members.append({"drive_id": owner, "part_path": part, "part_num": step["part_num"]})
    geom = select_zone_geometry(len(members), state["redundancy"])
    assert geom is not None, "an opened zone has enough members for its redundancy"
    level, width = geom
    return {"zone_idx": step["zone_idx"], "md_path": md_dev_path(state["pool"], step["zone_idx"]), "real_dev": None,
            "start_byte": step["start_byte"], "span_bytes": step["span_bytes"], "raid_level": level,
            "raid_devices": width, "usable_bytes": compute_zone_usable(step["span_bytes"], level, width),
            "members": members}


def _open_array(state: dict[str, Any], zone: dict[str, Any], progress: dict[str, Any], save: Any, uncertain: bool,
                active_members: Any) -> str:
    """Create the zone's array under the planned UUID, wipe it and add it to Btrfs. After an interruption the live
    array decides: a registered one is final, an unregistered one is kept if it is the planned array, else rebuilt."""
    md_path, mountpoint = zone["md_path"], state["mountpoint"]
    parts = [m["part_path"] for m in zone["members"]]
    found = array_at(md_path, parts, progress["md_uuid"], mountpoint, active_members) if uncertain else None
    if found == "registered":
        return os.path.realpath(md_path)
    real_md = os.path.realpath(md_path)
    if found is None and (uncertain or progress["phase"] == "partitioned"):
        if uncertain:
            stop_zone_arrays(state, zone["zone_idx"], md_path, parts)
        require_names(state)  # udev has just worked on the new partitions, and now the slices are cleared
        real_md = create_md_zone(md_path, zone["raid_level"], parts, use_bitmap=(zone["span_bytes"] >= 32 * 1024 * 1024),
                                 md_uuid=progress["md_uuid"])
        record_phase(progress, "created", save)
    if uncertain or progress["phase"] == "created":
        run_cmd(["wipefs", "-a", real_md])
        record_phase(progress, "wiped", save)
    run_cmd(["btrfs", "device", "add", "-f", real_md, mountpoint], timeout=operation_timeout_seconds())
    return real_md


def _drop_claimed_tails(state: dict[str, Any], step: dict[str, Any]) -> None:
    """Subtract just the bytes enrolled in this zone from its members' saved tails."""
    lo, hi = step["start_byte"], step["start_byte"] + step["span_bytes"]
    tails = []
    for tail in state["unprotected_tails"]:
        did = tail["drive_id"]
        start, end = tail["start_byte"], tail["start_byte"] + tail["span_bytes"]
        if did not in step["member_ids"] or end <= lo or hi <= start:
            tails.append(tail)
            continue
        # A partially overlapped GPT partition was replaced when the zone opened.
        for first, last in ((start, lo), (hi, end)):
            if first < last:
                tails.append(replacing.unpartitioned_tail(did, first, last))
    state["unprotected_tails"] = tails


def _bind_slot_receipts(state: dict[str, Any], journal: dict[str, Any], parts: list[str]) -> dict[int, Any]:
    """Bind each pending slot's historical recovery receipts to its new partition before any MD changes."""
    assert journal["new_id"], "pending replace names no new disk"
    assert all(1 <= s["part_num"] <= len(parts) for s in journal["steps"]), "journal step outside the new partition table"
    zones = {z["zone_idx"]: z for z in state["zones"]}
    bound: dict[int, Any] = {}
    for step in journal["steps"][:replacing.MAX_STEPS]:
        zone = zones.get(step["zone_idx"])
        if step["kind"] == "slot" and step["zone_idx"] not in journal["done"] and zone is not None:
            member = {"drive_id": journal["new_id"], "part_path": parts[step["part_num"] - 1],
                      "part_num": step["part_num"]}
            bound[step["zone_idx"]] = recovery_names.begin_replace(state, zone, member)
    return bound


def _widen_or_open(state: dict[str, Any], zone: dict[str, Any] | None, step: dict[str, Any], journal: dict[str, Any], new_part: str, state_dir: str, pool: str,
                   helpers: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Widen or open the step's zone. Returns the zone and the drive whose slice it has in the new disk's place. That can be an earlier disk of this operation, and
    then the zone is saved as it is, so that the new disk takes the place over from there also when this is cut off. No zone when too few drives are left for it."""
    common = dict(state=state, step=step, journal=journal, new_part=new_part, state_dir=state_dir, pool=pool, helpers=helpers)
    if zone is not None and step["kind"] == "widen":
        lost = _lost_member(state, zone, step, helpers["active_md_members"])
        used = _fill_lost_place(state, zone, lost, step, journal, new_part, helpers) if lost else _widen_step(z=zone, **common)
    elif zone is None and step["kind"] == "unlock":
        used = _unlock_step(**common)
    else:
        raise TranscendSysError(f"zone {step['zone_idx']} no longer holds the place this replace is to fill")
    if not used:
        return None, None
    zone = next(z for z in state["zones"] if z["zone_idx"] == step["zone_idx"])
    giver = replacing.occupant(zone, journal, step["kind"])
    assert giver, "a zone that was widened or opened has a slice in the new disk's place"
    if giver != journal["new_id"]:
        earlier = next(d for d in state["drives"] if d["drive_id"] == giver)
        next(p for p in earlier["partitions"] if p["part_num"] == step["part_num"])["zone_idx"] = step["zone_idx"]
        helpers["save_state"](state_dir, pool, state)
    return zone, giver


def _take_over(*, state: dict[str, Any], z: dict[str, Any], giver: str, step: dict[str, Any], journal: dict[str, Any], new_part: str, online: bool, receipts: Any,
               helpers: dict[str, Any]) -> None:
    """The new disk takes its place in the zone over: from the replaced drive, from an earlier disk of this operation, or from a drive that the zone has lost."""
    _drop_unrecorded(state, z, journal, step["part_num"], new_part)
    _slot_step(state=state, z=z, giver=giver, new_id=journal["new_id"], new_part=new_part, part_num=step["part_num"], online=online, helpers=helpers)
    recovery_names.finish_replace(state, z, receipts)


def _tell_md(real_md: str) -> None:
    """md counts a disk that was pulled until it writes to it, or until udev tells it, which takes some seconds."""
    run_cmd(["mdadm", "--manage", real_md, "--fail", "detached", "--remove", "detached"], check=False)


def _give_back(state: dict[str, Any], new_id: str, tried: set[int]) -> None:
    """The new disk can have been away for a moment: a cable was loose, or the machine started without it. The zones that have it already run without it since then.
    They get it back before the next one is emptied, because that data can move there. md gets one try in each. If it cannot fill the slice, the command says so
    and goes on, because the pool takes no other command until it has ended. At its end it names the zones that lack the disk."""
    for zone in state["zones"]:
        real_md = os.path.realpath(zone["md_path"])
        part = next((m["part_path"] for m in zone["members"] if m["drive_id"] == new_id), None)
        if part is None or zone["zone_idx"] in tried or md_member_role(real_md, part) == "in_sync":
            continue
        tried.add(zone["zone_idx"])
        _tell_md(real_md)
        wait_md_idle(real_md)
        if _role_afresh(real_md, part) is None:
            _add_slice(state, real_md, part, check=False)
        wait_md_idle(real_md)
        if md_member_role(real_md, part) != "in_sync":
            print(f"zone {zone['zone_idx']} goes on without the new disk: md could not fill {part} again. See the kernel log", file=sys.stderr, flush=True)


def _apply_replace_zones(
    *,
    pool: str,
    state: dict[str, Any],
    journal: dict[str, Any],
    parts: list[str],
    drive_rec: dict[str, Any],
    state_dir: str,
    helpers: dict[str, Any],
) -> None:
    """Run the journal's zone steps in order, skipping finished ones and saving the state after each. A widening or a
    zone opening that an interruption left half done continues from its recorded sub-steps."""
    online = _occupants_online(state, journal, helpers)
    records = {p["part_num"]: p for p in drive_rec["partitions"]}
    new_id = journal["new_id"]
    slot_receipts, tried = _bind_slot_receipts(state, journal, parts), set()
    for step in journal["steps"][:replacing.MAX_STEPS]:
        if step["zone_idx"] in journal["done"]:
            continue
        _give_back(state, new_id, tried)
        require_names(state)
        new_part = parts[step["part_num"] - 1]
        zone = next((z for z in state["zones"] if z["zone_idx"] == step["zone_idx"]), None)
        giver = None
        if zone is not None:
            _tell_md(os.path.realpath(zone["md_path"]))
            giver = replacing.occupant(zone, journal, step["kind"])
        if giver is None:
            zone, giver = _widen_or_open(state, zone, step, journal, new_part, state_dir, pool, helpers)
        if zone is not None and giver != new_id:
            receipts = slot_receipts[step["zone_idx"]] if step["kind"] == "slot" else recovery_names.begin_replace(
                state, zone, {"drive_id": new_id, "part_path": new_part, "part_num": step["part_num"]})
            _take_over(state=state, z=zone, giver=giver, step=step, journal=journal, new_part=new_part, online=online.get(giver, False), receipts=receipts, helpers=helpers)
        records[step["part_num"]]["zone_idx"] = step["zone_idx"] if zone is not None else None
        if zone is None and step["kind"] == "widen":
            journal["steps"].remove(step)  # the zone was given up, and another disk that goes on with this cannot widen it either
        else:
            journal["done"].append(step["zone_idx"])
        helpers["save_state"](state_dir, pool, state)
    _give_back(state, new_id, tried)


def finish(state: dict[str, Any], journal: dict[str, Any], drive_rec: dict[str, Any]) -> None:
    """The end of a replace or an add. The slices of a zone that was given up are free now, and status counts them by the pool's file."""
    import transcend_remove_resume as removal
    replacing.commit(state, journal, drive_rec)
    removal.account_free_partitions(state)


def require_new_disk(state: dict[str, Any], drive_rec: dict[str, Any], command: str) -> None:
    """The command is complete and saved. Its new disk can have failed since md filled the last slice, or while it reshaped a zone, and then the pool does not have the
    redundancy that was asked for. An array that does not run says nothing about the disk."""
    out = []
    for zone in state["zones"]:
        in_service = members_in_service(zone["md_path"])
        slices = {os.path.basename(os.path.realpath(m["part_path"])) for m in zone["members"] if m["drive_id"] == drive_rec["drive_id"]}
        if in_service is not None and not slices <= in_service:
            out.append(str(zone["zone_idx"]))
    if out:
        raise TranscendSysError(f"the {command} is complete, but {drive_rec['path']} (as {drive_rec['drive_id']}) has dropped out of zone {', '.join(out)} since: see the "
                                f"kernel log. To put another disk in its place, run `replace --old {drive_rec['drive_id']} --new <disk>`")


def available_tail_bands(limits, drives, start):
    """Split upper capacity at drive ends and at both edges of a quarantined GPT partition."""
    excluded = {did: [(p["start_byte"], p["start_byte"] + p["span_bytes"])
                      for p in drives.get(did, {}).get("partitions", []) if p.get("reclaim_failed")]
                for did, _ in limits}
    bounds = {limit for _, limit in limits}
    for spans in excluded.values():
        for lo, hi in spans:
            bounds.update((lo, hi))
    for end in sorted(value for value in bounds if value > start):
        partners = [did for did, limit in limits if limit >= end
                    and not any(lo < end and start < hi for lo, hi in excluded[did])]
        yield start, end, partners
        start = end


def band_room(bands: list[tuple[int, int, list[str]]], index: int, free: dict[str, int], min_req: int) -> int:
    """Zones the band at `index` may be cut into. Each of its drives shares its free partitions evenly with the later
    bands it could also open, so one band cannot take the partitions another needs to be protected at all."""
    assert 0 <= index < len(bands) and min_req >= 1, "a band of the list and a positive minimum"
    partners = bands[index][2]
    later = {did: sum(1 for _, _, others in bands[index + 1:] if did in others and len(others) >= min_req)
             for did in partners}
    room = min((free[did] // (1 + later[did]) for did in partners), default=0)
    assert room <= MAX_PARTITIONS, "no drive has more free partitions than its GPT holds"
    return room


def band_slices(
    partners: list[str],
    drive_by_id: dict[str, dict[str, Any]],
    prev: int,
    bound: int,
    min_zone_bytes: int,
    subdivide_span_fn: Any,
) -> list[tuple[int, int]]:
    """Reuse the unattached GPT slices that fill the band on its partners when none is wider than a fresh
    subdivision's widest piece, else subdivide. One slice left over a whole unprotected tail is therefore cut like
    any new band, where standard drive sizes end, instead of becoming one zone."""
    assert bound > prev, "band bound must exceed prev"
    assert partners, "partners must be non-empty"
    layouts: list[frozenset[tuple[int, int]]] = []
    for did in partners:
        free_slices = frozenset(
            (p["start_byte"], p["span_bytes"])
            for p in drive_by_id[did]["partitions"]
            if not p.get("reclaim_failed") and p.get("zone_idx") is None and p["start_byte"] >= prev and (p["start_byte"] + p["span_bytes"]) <= bound
        )
        if free_slices and sum(sp for _, sp in free_slices) == (bound - prev):
            layouts.append(free_slices)
    fresh = subdivide_span_fn(prev, bound - prev, min_zone_bytes)
    if len(set(layouts)) == 1 and max(span for _, span in layouts[0]) <= max(span for _, span in fresh):
        return sorted(layouts[0])
    return fresh


def plan_upper_bands(state: dict[str, Any], online_drives: list[Any], subdivide_span_fn: Any) -> list[dict[str, Any]]:
    """New zones in the bands above the highest zone that enough drives reach now (after DDR -> SDR, two of them). Each is
    planned like the piece of a split: its number, its array's UUID and every drive's partition. A band is cut into no more
    zones than its drives have free partitions, and stays unprotected when one of them has none. Nothing changes here."""
    min_req = min_drives_for_mode(state["redundancy"])
    drive_by_id = {d["drive_id"]: copy.deepcopy(d) for d in state["drives"]}
    max_existing = max((z["start_byte"] + z["span_bytes"] for z in state["zones"]), default=GPT_HEAD_BYTES)
    lims = [(d.drive_id, GPT_HEAD_BYTES + usable_span(d.size_bytes)) for d in online_drives]
    first = max([int(state.get("next_zone_idx", 0)), *(z["zone_idx"] + 1 for z in state["zones"])])
    pieces: list[dict[str, Any]] = []
    bands = list(available_tail_bands(lims, drive_by_id, max_existing))
    for index, (prev, b, partners) in enumerate(bands):
        step = b - prev
        free = {did: MAX_PARTITIONS - len(drive_by_id[did]["partitions"]) for did in partners}
        room = band_room(bands, index, free, min_req)
        if len(partners) < min_req or room < 1:
            continue
        slices = band_slices(partners, drive_by_id, prev, b, state["min_zone_bytes"], subdivide_span_fn)
        if len(slices) > room:
            count = max(1, min(8, room, step // state["min_zone_bytes"]))
            slices = split_span(prev, step, state["min_zone_bytes"], count, max_pieces=room)
        for start, span in slices:
            idx = first + len(pieces)
            pieces.append({"zone_idx": idx, "start_byte": start, "span_bytes": span, "member_ids": list(partners),
                           "md_uuid": fresh_md_uuid(), "slots": plan_slots(drive_by_id, partners, start, span, idx)})
    return pieces


def _drive_is_bound_to_target(d: dict[str, Any], real_new: str) -> bool:
    """Return True when non-detached drive record resolves to real_new."""
    path = str(d.get("path", ""))
    return "#detached-" not in path and (path == real_new or os.path.realpath(path) == real_new)


def _reconcile_recycled_target(
    state: dict[str, Any],
    old_drive: dict[str, Any],
    real_new: str,
    serial: str,
    pool: str,
    active_md_members_fn: Any,
    force_wipe: bool = False,
) -> set[str]:
    """Collect active md members fail-closed and block live or label-bound targets. The replaced drive's own disk is taken with the consent
    to wipe it, when no array of the pool has a slice of it: the drive was away while the pool was used."""
    active_parts: set[str] = set()
    journal = replacing.pending(state)
    apart = taken_apart(state, journal, read_md_state) if journal else set()
    for z in state["zones"]:
        if z["zone_idx"] not in apart:
            active_parts |= active_md_members_fn(os.path.realpath(z["md_path"]), strict=True)
    old_id = old_drive["drive_id"]
    # The disk of a missing drive can come back with nothing of the pool on it, wiped or from another pool. Then it is like any other disk.
    attached = "#detached-" not in old_drive["path"]
    old_same_hw = attached and _same_serial(old_drive, real_new, serial)
    old_active = any(
        "#detached-" not in p["part_path"] and os.path.realpath(p["part_path"]) in active_parts
        for p in old_drive.get("partitions", [])
    )
    own_disk = _drive_is_bound_to_target(old_drive, real_new)
    if old_active if own_disk else old_same_hw:
        raise TranscendSysError(f"refusing to replace live active drive {old_id} with itself ({real_new})")
    if own_disk and not force_wipe:
        raise TranscendSysError(f"{real_new} is the disk of {old_id}, which no zone uses now; pass --force-wipe to wipe it and write everything to it again")
    _refuse_disk_of_another_drive(state, old_drive, real_new, serial, pool)
    return active_parts


def _same_serial(drive: dict[str, Any], real: str, serial: str) -> bool:
    """Whether the disk shows the serial number of this drive. A disk that shows none is given its kernel name instead."""
    return bool(serial and serial != os.path.basename(real) and drive.get("serial") == serial)


def _refuse_disk_of_another_drive(state: dict[str, Any], old_drive: dict[str, Any], real_new: str, serial: str, pool: str) -> None:
    """The new disk may be that of the replaced drive, but not that of another one. Some USB bridges give all their disks the same serial number. Then a
    partition that the pool has on record as the replaced drive's proves the disk."""
    others = [d for d in state["drives"] if d["drive_id"] != old_drive["drive_id"] and d.get("status") not in ("removed", "replaced")]
    known = {str(p["partuuid"]).lower() for p in old_drive.get("partitions", []) if p.get("partuuid")}
    if any(_drive_is_bound_to_target(d, real_new) for d in others) or (
            any(_same_serial(d, real_new, serial) for d in others) and known.isdisjoint(replacing.disk_partuuids(real_new).values())):
        raise TranscendSysError(f"replacement device {real_new} is already active in {pool}")


def _given_up(state: dict[str, Any], old_target: str | None) -> old_arrays.GivenUp | None:
    """The drive that is replaced. Its own disk can be the new one, and still have its slices."""
    wanted = os.path.realpath(old_target) if old_target and old_target.startswith("/") else old_target
    found = [d["drive_id"] for d in state["drives"] if wanted in (d["drive_id"], d["path"]) and d.get("status") not in ("removed", "replaced")]
    return old_arrays.GivenUp(state, found[0]) if found else None


def _look_at_target(state: dict[str, Any], old_target: str | None, new_device: str, *, state_dir: str, loop_only: bool, force_wipe: bool) -> tuple[str, int, str]:
    """Check the new disk. Returns its path, size and serial number. Old arrays can hold a disk that may be wiped. They are only judged here:
    _free_target stops them when all other checks have passed, and then sees whether the disk is free."""
    if force_wipe:
        judged = old_arrays.check([new_device], loop_only=loop_only, state_dir=state_dir, given_up=_given_up(state, old_target))
        if judged.old or judged.going_on:
            return validate_enrolled_target(new_device, loop_only=loop_only)
    return validate_target_device(new_device, loop_only=loop_only, allow_wipe_signatures=force_wipe)


def _free_target(state: dict[str, Any], old_target: str | None, real_new: str, *, state_dir: str, loop_only: bool, force_wipe: bool) -> None:
    """Stop the old arrays that hold the new disk. After that nothing may hold it."""
    if force_wipe:
        old_arrays.release([real_new], loop_only=loop_only, state_dir=state_dir, given_up=_given_up(state, old_target))
        validate_target_device(real_new, loop_only=loop_only, allow_wipe_signatures=True)


def _leave_own_disk(state: dict[str, Any], old_drive: dict[str, Any], real_new: str) -> None:
    """Once it is certain that the replaced drive's own disk is taken, the drive counts as away."""
    if _drive_is_bound_to_target(old_drive, real_new):
        rebind.detach(state, old_drive["drive_id"])


def _reconcile_replace_pending_remove(
    *,
    pool: str,
    state_dir: str,
    state: dict[str, Any],
    old_target: str,
    real_new: str,
    serial: str,
    helpers: dict[str, Any],
) -> None:
    """Reject live targets first, then reconcile an interrupted removal if the pool degraded."""
    pending = state.get("pending_remove")
    if not pending:
        return
    _refuse_disk_of_another_drive(state, _find_drive_record(state, old_target), real_new, serial, pool)
    reconciler = helpers.get("reconcile_pending_remove")
    if not callable(reconciler):
        raise TranscendSysError(f"pending drive removal {pending}; resolve it before modifying {pool}")
    try:
        reconciler(state, helpers["drive_present"], helpers["active_md_members"], lambda: helpers["save_state"](state_dir, pool, state))
    except NotRebuilt as error:
        raise TranscendSysError(f"zone {pending['zone_idx']}, which a removal has emptied, could not be built again: {error}. Run reprotect, which leaves out a "
                                "drive that fails") from error


def _record_partitioned(state: dict[str, Any], drive_rec: dict[str, Any], state_dir: str, pool: str,
                        helpers: dict[str, Any]) -> None:
    """The partition table is written: save the new drive's record with the journal."""
    state["drives"].append(drive_rec)
    journal = replacing.pending(state)
    journal["partitioned"] = True
    replacing.account_unpartitioned_ends(state, journal)
    helpers["save_state"](state_dir, pool, state)


def _reserve_replace(*, state: dict[str, Any], old_drive: dict[str, Any], previous_status: str, new_id: str,
                     target: dict[str, Any], state_dir: str, pool: str, helpers: dict[str, Any]) -> Any:
    """The hook that saves the journal after the plan and before the partition table."""
    def reserve(plan: dict[str, Any], partuuids: list[str]) -> None:
        # The replaced drive keeps its status until every zone step is done.
        old_drive["status"] = previous_status
        replacing.begin(state, old_id=old_drive["drive_id"], new_id=new_id, target=target, slices=plan["slices"],
                        partuuids=partuuids, steps=_journal_steps(plan), new_tails=_journal_tails(plan, new_id))
        helpers["save_state"](state_dir, pool, state)
    return reserve


def _start_replace(*, pool: str, state: dict[str, Any], old_target: str, new_device: str, state_dir: str,
                   loop_only: bool, force_wipe: bool, helpers: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """A new replace: check the target and the zones, free the target, save the journal, then write the partition table."""
    asked = {"state_dir": state_dir, "loop_only": loop_only, "force_wipe": force_wipe}
    real_new, size_bytes, serial = _look_at_target(state, old_target, new_device, **asked)
    _reconcile_replace_pending_remove(
        pool=pool, state_dir=state_dir, state=state, old_target=old_target,
        real_new=real_new, serial=serial, helpers=helpers,
    )
    original = state if state.get("pending_reclaim") else None
    if original:
        state = restore_for_replace(original, old_target, helpers["active_md_members"], loop_only)
    old_drive = _find_drive_record(state, old_target)
    active_parts = _reconcile_recycled_target(state, old_drive, real_new, serial, pool, helpers["active_md_members"], force_wipe)
    old_online = helpers["drive_present"](old_drive["path"]) and any(
        os.path.realpath(p["part_path"]) in active_parts for p in old_drive.get("partitions", []))
    old_id = old_drive["drive_id"]
    _preflight_replace_zones(
        pool=pool, state=state, old_id=old_id, old_online=old_online,
        real_new=real_new, size_bytes=size_bytes, other_live_parts=_other_live_parts(state, old_id),
        read_md_state_fn=helpers.get("read_md_state", read_md_state), active_md_members_fn=helpers["active_md_members"],
    )
    _free_target(state, old_target, real_new, **asked)
    if original:
        state = restore_for_replace(original, old_target, helpers["active_md_members"], loop_only, expected=state)
        helpers["save_state"](state_dir, pool, state)
        old_drive = _find_drive_record(state, old_target)
    _leave_own_disk(state, old_drive, real_new)
    previous_status = old_drive.get("status", "online")
    old_drive["status"] = "replaced"
    new_id = helpers["next_drive_id"](state)
    target = {"path": real_new, "serial": serial, "size_bytes": size_bytes}
    reserve = _reserve_replace(state=state, old_drive=old_drive, previous_status=previous_status, new_id=new_id,
                               target=target, state_dir=state_dir, pool=pool, helpers=helpers)
    _, _, _, parts, drive_rec, _ = _setup_new_drive_for_replace(
        pool=pool, state=state, old_id=old_id, new_id=new_id, real_new=real_new, size_bytes=size_bytes,
        serial=serial, plan_tail_unlocks_fn=helpers["plan_tail_unlocks"], reserve=reserve,
    )
    _record_partitioned(state, drive_rec, state_dir, pool, helpers)
    return state, parts, drive_rec


def _refuse_enrolled_target(state: dict[str, Any], real_new: str, serial: str, pool: str) -> None:
    """A disk that a live drive record of the pool is bound to cannot take over a pending add."""
    for d in state["drives"]:
        same_hw = bool(serial and serial != os.path.basename(real_new) and d.get("serial") == serial)
        if d.get("status") not in ("removed", "replaced") and (_drive_is_bound_to_target(d, real_new) or same_hw):
            raise TranscendSysError(f"device {real_new} is already in pool {pool}")


def _move_replace(*, pool: str, state: dict[str, Any], journal: dict[str, Any], new_device: str, state_dir: str,
                  loop_only: bool, force_wipe: bool, helpers: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Another blank disk takes over the pending replace or add under a new drive ID."""
    asked = {"state_dir": state_dir, "loop_only": loop_only, "force_wipe": force_wipe}
    real_new, size_bytes, serial = _look_at_target(state, journal["old_id"], new_device, **asked)
    if journal["old_id"] is None:
        _refuse_enrolled_target(state, real_new, serial, pool)
    else:
        old_drive = next(d for d in state["drives"] if d["drive_id"] == journal["old_id"])
        _reconcile_recycled_target(state, old_drive, real_new, serial, pool, helpers["active_md_members"], force_wipe)
    end = max(start + span for start, span in journal["slices"])
    if GPT_HEAD_BYTES + usable_span(size_bytes) < end:
        needed = -(-(end + GPT_TAIL_BYTES) // 1024 ** 2)
        raise TranscendSysError(f"{real_new} is too small to go on with the unfinished {'replace' if journal['old_id'] else 'add'}: the partitions that are planned for the new disk need "
                                f"a disk of at least {needed} MiB")
    _free_target(state, journal["old_id"], real_new, **asked)
    if journal["old_id"] is not None:
        _leave_own_disk(state, old_drive, real_new)
    new_id = helpers["next_drive_id"](state)
    partuuids = [str(uuid4()) for _ in journal["slices"]]
    replacing.retarget(journal, new_id=new_id, partuuids=partuuids,
                       target={"path": real_new, "serial": serial, "size_bytes": size_bytes})
    replacing.account_unpartitioned_ends(state, journal)
    helpers["save_state"](state_dir, pool, state)
    slices = [(start, span) for start, span in journal["slices"]]
    parts = write_gpt_partitions(real_new, slices, label_prefix=f"{pool}_{new_id}", seen=(size_bytes, serial), partuuids=partuuids)
    drive_rec = _replacement_record(new_id=new_id, real_new=real_new, size_bytes=size_bytes, serial=serial,
                                    slices=slices, parts=parts, partuuids=partuuids)
    _record_partitioned(state, drive_rec, state_dir, pool, helpers)
    return parts, drive_rec


def _resume_replace(*, pool: str, state: dict[str, Any], old_target: str | None, new_device: str, state_dir: str,
                    loop_only: bool, force_wipe: bool, helpers: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Continue a pending replace or add on the disk it partitioned, or move it to another blank disk."""
    journal = replacing.pending(state)
    assert journal is not None and (old_target is None) == (journal["old_id"] is None), "journal and command differ"
    if old_target is not None and _find_drive_record(state, old_target)["drive_id"] != journal["old_id"]:
        raise TranscendSysError(replacing.refusal(state))
    real, size_bytes, serial = validate_enrolled_target(new_device, loop_only=loop_only)
    if not replacing.carries_journal(journal, real, replacing.disk_partuuids(real)):
        return _move_replace(pool=pool, state=state, journal=journal, new_device=new_device, state_dir=state_dir,
                             loop_only=loop_only, force_wipe=force_wipe, helpers=helpers)
    if not journal["partitioned"]:
        slices = [(start, span) for start, span in journal["slices"]]
        found = [part_path(real, n) for n in range(1, len(slices) + 1)]
        _record_partitioned(state, _replacement_record(
            new_id=journal["new_id"], real_new=real, size_bytes=size_bytes, serial=serial, slices=slices,
            parts=found, partuuids=journal["partuuids"]), state_dir, pool, helpers)
    drive_rec = next(d for d in state["drives"] if d["drive_id"] == journal["new_id"])
    parts = [p["part_path"] for p in sorted(drive_rec["partitions"], key=lambda p: p["part_num"])]
    return parts, drive_rec


def cmd_replace_impl(
    *,
    pool: str,
    old_target: str,
    new_device: str,
    state_dir: str,
    loop_only: bool,
    force_wipe: bool,
    helpers: dict[str, Any],
) -> dict[str, Any]:
    """Replace an online, missing, or failed member drive in-place with a >= sized drive. Running it again after an
    interruption finishes the pending replace on the same disk, or moves it to another blank disk."""
    validate_pool_name(pool, loop_only)
    with helpers["pool_lock"](state_dir, pool):
        state = helpers["load_state"](state_dir, pool)
        if not helpers["is_mounted"](state["mountpoint"]):
            raise TranscendSysError(f"pool {pool} must be mounted to replace drive")
        resumed = bool(state.get(replacing.KEY))
        if resumed:
            parts, drive_rec = _resume_replace(
                pool=pool, state=state, old_target=old_target, new_device=new_device, state_dir=state_dir,
                loop_only=loop_only, force_wipe=force_wipe, helpers=helpers,
            )
        else:
            state, parts, drive_rec = _start_replace(
                pool=pool, state=state, old_target=old_target, new_device=new_device, state_dir=state_dir,
                loop_only=loop_only, force_wipe=force_wipe, helpers=helpers,
            )
        journal = state[replacing.KEY]
        _apply_replace_zones(pool=pool, state=state, journal=journal, parts=parts, drive_rec=drive_rec,
                             state_dir=state_dir, helpers=helpers)
        finish(state, journal, drive_rec)
        helpers["save_state"](state_dir, pool, state)
        require_new_disk(state, drive_rec, "replace")
    return helpers["cmd_status"](pool=pool, state_dir=state_dir, loop_only=loop_only)
