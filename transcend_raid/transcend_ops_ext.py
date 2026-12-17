#!/usr/bin/env python3
"""Extended TranscendRAID pool operations: online replace & tail-band promotion."""
from __future__ import annotations

from uuid import uuid4

import os
from typing import Any

import transcend_replace_journal as replacing
from transcend_reclaim_replace import restore_for_replace
from transcend_remove import array_uuid
import transcend_recovery_names as recovery_names
from transcend_math import (
    GPT_HEAD_BYTES,
    MAX_PARTITIONS,
    compute_zone_usable,
    min_drives_for_mode,
    select_zone_geometry,
    split_span,
    usable_span,
)
from transcend_sys import (
    TranscendSysError,
    btrfs_device_list,
    create_md_zone,
    md_dev_path,
    md_member_role,
    operation_timeout_seconds,
    part_path,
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
    rebuild_alias.require_own_names(state["zones"])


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
    """Validate replace capacity and fail before GPT writes if a live source sits on a degraded/syncing zone."""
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
    old_idxs = {z["zone_idx"] for z in old_zones}
    extra_zones = [z for z in state["zones"] if z["zone_idx"] not in old_idxs] if (all_slots_live or not old_zones) else widen_zones
    for z in extra_zones:
        verify_zone_healthy(z, read_md_state_fn, active_md_members_fn, f"replace or widen in {pool}")
    import transcend_rebuild_alias as rebuild_alias
    rebuild_alias.require_own_names(widen_zones)


def _replace_zone_slot(
    *,
    z: dict[str, Any],
    old_id: str,
    new_id: str,
    new_part: str,
    new_part_num: int,
    old_online: bool,
    active_md_members_fn: Any,
    other_live_parts: set[str] | None = None,
    read_md_state_fn: Any = read_md_state,
) -> None:
    """Replace one member slot in an existing mdadm zone online."""
    assert old_id != new_id, "old_id and new_id must differ"
    assert callable(read_md_state_fn), "read_md_state_fn required"
    real_md = os.path.realpath(z["md_path"])
    old_m = next(m for m in z["members"] if m["drive_id"] == old_id)
    old_part = old_m["part_path"]
    real_old_part = os.path.realpath(old_part)
    # A quarantined slot has no former block device available for retirement here.
    shared = real_old_part in (other_live_parts or set()) or old_m.get("quarantined_slot", False)
    active = active_md_members_fn(real_md, strict=True)
    slot_live = old_online and (not shared) and ("#detached-" not in old_part) and (real_old_part in active)
    run_cmd(["mdadm", "--manage", real_md, "--remove", "detached"], check=False)
    if slot_live:
        live_pre = read_md_state_fn(z["md_path"])
        if (not live_pre["present"]) or live_pre["degraded"] != 0 or live_pre["sync_action"] != "idle":
            raise TranscendSysError(f"refusing live slot replace on degraded/syncing zone {z['md_path']}")
        run_cmd(["mdadm", "--manage", real_md, "--add", new_part])
        rep = run_cmd(["mdadm", "--manage", real_md, "--replace", old_part, "--with", new_part], check=False)
        if rep.returncode != 0:
            live_fb = read_md_state_fn(z["md_path"])
            if (not live_fb["present"]) or live_fb["degraded"] != 0:
                run_cmd(["mdadm", "--manage", real_md, "--remove", new_part], check=False)
                raise TranscendSysError(f"mdadm --replace failed on non-redundant zone {z['md_path']}")
            run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)
            run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
        wait_md_idle(real_md)
        run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
    else:
        if not shared and real_old_part not in active:
            run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)
            run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
        run_cmd(["mdadm", "--manage", real_md, "--add", new_part])
        wait_md_idle(real_md)
    if old_online and not shared and os.path.exists(old_part):
        run_cmd(["mdadm", "--zero-superblock", "--force", old_part], check=False)
    z["members"] = [
        {"drive_id": new_id, "part_path": new_part, "part_num": new_part_num} if m["drive_id"] == old_id else m
        for m in z["members"]
    ]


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
    partuuids = [str(uuid4()) for _ in plan["slices"]]
    if reserve is not None:
        reserve(plan, partuuids)
    parts = write_gpt_partitions(real_new, plan["slices"], label_prefix=f"{pool}_{new_id}", partuuids=partuuids)
    drive_rec = _replacement_record(new_id=new_id, real_new=real_new, size_bytes=size_bytes, serial=serial,
                                    slices=plan["slices"], parts=parts, partuuids=partuuids)
    new_tails = list(plan["new_tails"])
    for part in drive_rec["partitions"][len(plan["covered"]) + len(plan["unlock_zones"]):]:
        new_tails.append({key: part[key] for key in ("part_num", "part_path", "start_byte", "span_bytes")})
        new_tails[-1]["drive_id"] = new_id
    return plan["old_zones"], plan["widen_zones"], plan["unlock_zones"], parts, drive_rec, new_tails


def _journal_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The zone steps in the order the replace runs them: slots and widenings by zone, then opened zones."""
    old_idxs = {z["zone_idx"] for z in plan["old_zones"]}
    steps = [{"kind": "slot" if z["zone_idx"] in old_idxs else "widen", "zone_idx": z["zone_idx"], "part_num": n}
             for n, z in enumerate(plan["covered"], start=1)]
    base = len(steps)
    steps.extend({"kind": "unlock", "zone_idx": uz["zone_idx"], "part_num": base + n, "start_byte": uz["start_byte"],
                  "span_bytes": uz["span_bytes"], "member_ids": list(uz["member_ids"])}
                 for n, uz in enumerate(plan["unlock_zones"], start=1))
    return steps


def _add_steps(covered: list[dict[str, Any]], unlock_zones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The zone steps of an add, in the order add runs them: opened zones, then widenings."""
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


def array_at(md_path: str, parts: list[str], md_uuid: str, mountpoint: str, active_members: Any) -> str | None:
    """What an interruption left at a zone's name: "registered" once Btrfs uses the array (only the planned one may
    be), "planned" for the planned array that Btrfs does not use yet, None when there is no array worth keeping."""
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
    return "planned" if uuid == md_uuid and active_members(device, strict=True) == planned else None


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


def taken_apart(state: dict[str, Any], journal: dict[str, Any], read_md: Any) -> set[int]:
    """Zones without an array because a half-done widening stopped or has not yet rebuilt it. Only these may be
    passed over by a probe of every array; any other missing array is still an error."""
    begun = {s["zone_idx"] for s in journal["steps"][:replacing.MAX_STEPS]
             if (s.get("widen") or {}).get("phase") and s["zone_idx"] not in journal["done"]}
    return {z["zone_idx"] for z in state["zones"] if z["zone_idx"] in begun and not read_md(z["md_path"])["present"]}


def _occupants_online(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any]) -> dict[str, bool]:
    """Whether each drive this replace takes slots from is attached with a partition active in some array."""
    givers = {journal["old_id"], *journal["previous_ids"]} - {None}
    if not givers:
        return {}
    active: set[str] = set()
    apart = taken_apart(state, journal, helpers.get("read_md_state", read_md_state))
    for z in state["zones"]:
        if z["zone_idx"] not in apart:
            active |= helpers["active_md_members"](os.path.realpath(z["md_path"]), strict=True)
    return {
        d["drive_id"]: helpers["drive_present"](d["path"])
        and any(os.path.realpath(p["part_path"]) in active for p in d.get("partitions", []))
        for d in state["drives"] if d["drive_id"] in givers
    }


def _finish_slot(*, z: dict[str, Any], giver: str, new_id: str, new_part: str, part_num: int, role: str,
                 online: bool, other_live: set[str], read_md_fn: Any) -> None:
    """The new slice is already in the array: let its rebuild or exchange finish, then retire the old slice."""
    real_md = os.path.realpath(z["md_path"])
    old_m = next(m for m in z["members"] if m["drive_id"] == giver)
    old_part = old_m["part_path"]
    shared = os.path.realpath(old_part) in other_live or old_m.get("quarantined_slot", False)
    if role == "spare" and online and not shared and md_member_role(real_md, old_part) == "in_sync":
        live = read_md_fn(z["md_path"])
        if (not live["present"]) or live["degraded"] != 0 or live["sync_action"] != "idle":
            raise TranscendSysError(f"refusing live slot replace on degraded/syncing zone {z['md_path']}")
        run_cmd(["mdadm", "--manage", real_md, "--replace", old_part, "--with", new_part])
    wait_md_idle(real_md)
    if md_member_role(real_md, new_part) != "in_sync":
        raise TranscendSysError(f"{new_part} did not become an active member of zone {z['zone_idx']}; check /proc/mdstat")
    old_role = None if shared else md_member_role(real_md, old_part)
    if old_role == "in_sync":
        raise TranscendSysError(f"{old_part} and {new_part} are both active in zone {z['zone_idx']}")
    if old_role is not None:
        run_cmd(["mdadm", "--manage", real_md, "--fail", old_part], check=False)
        run_cmd(["mdadm", "--manage", real_md, "--remove", old_part], check=False)
    if online and not shared and os.path.exists(old_part):
        run_cmd(["mdadm", "--zero-superblock", "--force", old_part], check=False)
    z["members"] = [
        {"drive_id": new_id, "part_path": new_part, "part_num": part_num} if m["drive_id"] == giver else m
        for m in z["members"]
    ]


def _drop_unrecorded(state: dict[str, Any], z: dict[str, Any], journal: dict[str, Any], part_num: int) -> None:
    """An earlier disk of this replace can be in the zone's array without being recorded there. Take its slice out
    first, so that the slice the zone records is the one that fills the place. The zone keeps at least the
    redundancy it had before the replace began."""
    real_md = os.path.realpath(z["md_path"])
    recorded = {m["drive_id"] for m in z["members"]}
    for drive in state["drives"]:
        if drive["drive_id"] not in journal["previous_ids"] or drive["drive_id"] in recorded:
            continue
        part = next((p["part_path"] for p in drive["partitions"] if p["part_num"] == part_num), None)
        if part is None or md_member_role(real_md, part) is None:
            continue
        _take_slice_out(real_md, part)


def _take_slice_out(real_md: str, part: str) -> None:
    """Fail and remove an abandoned disk's slice from an array, and check that it has left."""
    run_cmd(["mdadm", "--manage", real_md, "--fail", part], check=False)
    run_cmd(["mdadm", "--manage", real_md, "--remove", part], check=False)
    if md_member_role(real_md, part) is not None:
        raise TranscendSysError(f"cannot take {part} of an abandoned disk out of {real_md}")


def _slot_step(*, state: dict[str, Any], z: dict[str, Any], giver: str, new_id: str, new_part: str, part_num: int,
               online: bool, helpers: dict[str, Any]) -> None:
    """Take over one slot from the replaced drive or an earlier disk, continuing from where a run stopped."""
    read_md_fn = helpers.get("read_md_state", read_md_state)
    real_md = os.path.realpath(z["md_path"])
    other_live = _other_live_parts(state, giver, new_id)
    role = md_member_role(real_md, new_part)
    if role == "faulty":
        run_cmd(["mdadm", "--manage", real_md, "--remove", new_part], check=False)
        role = md_member_role(real_md, new_part)
    if role is None:
        _replace_zone_slot(
            z=z, old_id=giver, new_id=new_id, new_part=new_part, new_part_num=part_num, old_online=online,
            active_md_members_fn=helpers["active_md_members"], other_live_parts=other_live, read_md_state_fn=read_md_fn,
        )
        return
    _finish_slot(z=z, giver=giver, new_id=new_id, new_part=new_part, part_num=part_num, role=role,
                 online=online, other_live=other_live, read_md_fn=read_md_fn)


def slice_of(state: dict[str, Any], drive_id: str, part_num: int) -> str:
    """The partition node of one drive's slice, as the state records it."""
    for drive in state["drives"]:
        found = [p["part_path"] for p in drive["partitions"] if p["part_num"] == part_num]
        if drive["drive_id"] == drive_id and len(found) == 1:
            return found[0]
    raise TranscendSysError(f"the state records no single partition {part_num} of drive {drive_id}")


def _widen_step(*, state: dict[str, Any], z: dict[str, Any], step: dict[str, Any], journal: dict[str, Any],
                new_part: str, state_dir: str, pool: str, helpers: dict[str, Any], online: dict[str, bool]) -> None:
    """Widen a zone onto the new disk, one recorded sub-step at a time (step["widen"]).

    When an earlier disk of this operation began the widening, its slice is taken out if it holds no pool data yet.
    Otherwise the widening finishes with that slice, and the new disk then takes its place over like a slot."""
    progress = step.setdefault("widen", {})
    new_id = journal["new_id"]

    def save() -> None:
        helpers["save_state"](state_dir, pool, state)
    owner = progress.get("new_id", new_id)
    if owner != new_id and not _earlier_slice_in_use(state, z, progress):
        _release_earlier_slice(z, progress, slice_of(state, owner, step["part_num"]))
        progress["new_id"] = owner = new_id
        save()
    part = new_part if owner == new_id else slice_of(state, owner, step["part_num"])
    helpers["widen_existing_zone"](
        state=state, z=z, new_drive_id=owner, new_part_path=part, new_part_num=step["part_num"],
        redundancy=state["redundancy"], mountpoint=state["mountpoint"], state_dir=state_dir, pool=pool,
        progress=progress, save=save,
    )
    if owner != new_id:
        _slot_step(state=state, z=z, giver=owner, new_id=new_id, new_part=new_part, part_num=step["part_num"],
                   online=online.get(owner, False), helpers=helpers)


def _earlier_slice_in_use(state: dict[str, Any], z: dict[str, Any], progress: dict[str, Any]) -> bool:
    """Whether the slice an earlier disk gave a half-done widening holds pool data: Btrfs uses the recreated array
    that contains it, or the array has begun to reshape onto it."""
    real_md = os.path.realpath(z["md_path"])
    if progress["path"] == "recreate":
        return progress["phase"] == "wiped" and registered(state["mountpoint"], real_md)
    if progress["phase"] == "grown":
        return True
    return progress["phase"] == "added" and read_md_state(real_md)["raid_disks"] == progress["width"]


def _release_earlier_slice(z: dict[str, Any], progress: dict[str, Any], part: str) -> None:
    """Take an earlier disk's slice out of a half-done widening where it holds no pool data. A spare that the grow
    added leaves the array; a recreated array that Btrfs does not use is built again by the widening itself."""
    if progress["path"] != "grow":
        return
    real_md = os.path.realpath(z["md_path"])
    if md_member_role(real_md, part) is not None:
        _take_slice_out(real_md, part)
    if progress["phase"] == "added":
        progress["phase"] = "converted"


def _unlock_step(*, state: dict[str, Any], step: dict[str, Any], journal: dict[str, Any], new_part: str,
                 state_dir: str, pool: str, helpers: dict[str, Any], online: dict[str, bool]) -> None:
    """Open a zone from tails and the new disk, one recorded sub-step at a time (step["open"]).

    The tail partitions (number and GUID) and the array's UUID are saved before any partition table on another drive
    changes. A rerun adopts a partition that carries its planned GUID instead of appending it twice, and treats the
    array as a widening does: once Btrfs uses it, it is final; before that it holds no pool data. The part of a
    drive's tails that the zone takes is pruned in the save that records the drive's new table: a tail partition the
    opening deleted must not stay named by a saved tail, or the saved state cannot be loaded again."""
    progress = step.setdefault("open", {})
    new_id = journal["new_id"]

    def save() -> None:
        helpers["save_state"](state_dir, pool, state)
    uncertain = bool(progress.get("phase"))
    if not uncertain:
        _plan_opening(state, step, new_id, progress)
        record_phase(progress, "planned", save)
    if progress["phase"] == "planned":
        drives = {d["drive_id"]: d for d in state["drives"]}
        for did in [d for d in step["member_ids"] if d in progress["tails"]]:
            _drop_claimed_tails(state, dict(step, member_ids=[did]))
            helpers["ensure_tail_partition"](drives[did], step["start_byte"], step["span_bytes"], pool,
                                             plan=progress["tails"][did], adopt=uncertain)
            save()
        record_phase(progress, "partitioned", save)
        uncertain = False
    owner = _opening_owner(state, step, progress, new_id, save)
    zone = opened_zone(state, step, progress, owner, new_part)
    zone["real_dev"] = _open_array(state, zone, progress, save, uncertain, helpers["active_md_members"])
    state["zones"].append(zone)
    _drop_claimed_tails(state, step)
    if owner != new_id:
        _slot_step(state=state, z=zone, giver=owner, new_id=new_id, new_part=new_part, part_num=step["part_num"],
                   online=online.get(owner, False), helpers=helpers)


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
        progress["new_id"] = owner = new_id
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
            stop_leftovers(parts)
            stop_md_zone(md_path)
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
    slot_receipts = _bind_slot_receipts(state, journal, parts)
    for step in journal["steps"][:replacing.MAX_STEPS]:
        if step["zone_idx"] in journal["done"]:
            continue
        new_part = parts[step["part_num"] - 1]
        zone = next((z for z in state["zones"] if z["zone_idx"] == step["zone_idx"]), None)
        giver = replacing.occupant(zone, journal, step["kind"]) if zone else None
        common = dict(state=state, step=step, journal=journal, new_part=new_part, state_dir=state_dir, pool=pool,
                      helpers=helpers, online=online)
        if giver is not None and giver != new_id:
            _drop_unrecorded(state, zone, journal, step["part_num"])
            _slot_step(state=state, z=zone, giver=giver, new_id=new_id, new_part=new_part,
                       part_num=step["part_num"], online=online.get(giver, False), helpers=helpers)
        elif giver is None and zone is not None and step["kind"] == "widen":
            _widen_step(z=zone, **common)
        elif giver is None and zone is None and step["kind"] == "unlock":
            _unlock_step(**common)
        elif giver is None:
            raise TranscendSysError(f"zone {step['zone_idx']} no longer holds the place this replace is to fill")
        if step["kind"] == "slot":
            recovery_names.finish_replace(state, zone, slot_receipts.get(step["zone_idx"]))
        records[step["part_num"]]["zone_idx"] = step["zone_idx"]
        journal["done"].append(step["zone_idx"])
        helpers["save_state"](state_dir, pool, state)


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


def promote_upper_bands(
    *,
    pool: str,
    state: dict[str, Any],
    online_drives: list[Any],
    subdivide_span_fn: Any,
    ensure_tail_partition_fn: Any,
) -> None:
    """Promote dormant upper bands that now meet min_drives (e.g. DDR -> SDR). A band is cut into no more zones than
    its drives have free partitions, and stays unprotected when one of them has none."""
    min_req = min_drives_for_mode(state["redundancy"])
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    max_existing = max((z["start_byte"] + z["span_bytes"] for z in state["zones"]), default=GPT_HEAD_BYTES)
    lims = [(d.drive_id, GPT_HEAD_BYTES + usable_span(d.size_bytes)) for d in online_drives]
    next_idx = int(state.get("next_zone_idx", len(state["zones"])))
    bands = list(available_tail_bands(lims, drive_by_id, max_existing))
    for index, (prev, b, partners) in enumerate(bands):
        step = b - prev
        free = {did: MAX_PARTITIONS - len(drive_by_id[did]["partitions"]) for did in partners}
        room = band_room(bands, index, free, min_req)
        if len(partners) < min_req or room < 1:
            for did in partners:
                state["unprotected_tails"].append(
                    {"drive_id": did, "start_byte": prev, "span_bytes": step, "part_path": None, "part_num": None}
                )
            continue
        slices = band_slices(partners, drive_by_id, prev, b, state["min_zone_bytes"], subdivide_span_fn)
        if len(slices) > room:
            pieces = max(1, min(8, room, step // state["min_zone_bytes"]))
            slices = split_span(prev, step, state["min_zone_bytes"], pieces, max_pieces=room)
        for sub_s, sub_sp in slices:
            members: list[dict[str, Any]] = []
            z_parts: list[str] = []
            for did in partners:
                p_path, p_num = ensure_tail_partition_fn(drive_by_id[did], sub_s, sub_sp, pool)
                for p_rec in drive_by_id[did]["partitions"]:
                    if p_rec["part_num"] == p_num:
                        p_rec["zone_idx"] = next_idx
                members.append({"drive_id": did, "part_path": p_path, "part_num": p_num})
                z_parts.append(p_path)
            geom = select_zone_geometry(len(z_parts), state["redundancy"])
            assert geom is not None
            lvl, width = geom
            md_path = md_dev_path(pool, next_idx)
            real_md = create_md_zone(md_path, lvl, z_parts, use_bitmap=(sub_sp >= 32 * 1024 * 1024))
            run_cmd(["wipefs", "-a", real_md])
            run_cmd(["btrfs", "device", "add", "-f", real_md, state["mountpoint"]], timeout=operation_timeout_seconds())
            state["zones"].append(
                {
                    "zone_idx": next_idx, "md_path": md_path, "real_dev": real_md,
                    "start_byte": sub_s, "span_bytes": sub_sp, "raid_level": lvl, "raid_devices": width,
                    "usable_bytes": compute_zone_usable(sub_sp, lvl, width), "members": members,
                }
            )
            next_idx += 1
    state["next_zone_idx"] = next_idx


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
) -> set[str]:
    """Collect active md members fail-closed and block live or label-bound targets."""
    active_parts: set[str] = set()
    journal = replacing.pending(state)
    apart = taken_apart(state, journal, read_md_state) if journal else set()
    for z in state["zones"]:
        if z["zone_idx"] not in apart:
            active_parts |= active_md_members_fn(os.path.realpath(z["md_path"]), strict=True)
    old_id = old_drive["drive_id"]
    old_same_hw = bool(serial and serial != os.path.basename(real_new) and old_drive.get("serial") == serial)
    old_active = any(
        "#detached-" not in p["part_path"] and os.path.realpath(p["part_path"]) in active_parts
        for p in old_drive.get("partitions", [])
    )
    if _drive_is_bound_to_target(old_drive, real_new) or old_same_hw or (old_drive["path"] == real_new and old_active):
        raise TranscendSysError(f"refusing to replace live active drive {old_id} with itself ({real_new})")
    for d in state["drives"]:
        if d["drive_id"] != old_id and d.get("status") not in ("removed", "replaced"):
            sib_bound = _drive_is_bound_to_target(d, real_new)
            has_active = d["path"] == real_new and any(
                "#detached-" not in p["part_path"] and os.path.realpath(p["part_path"]) in active_parts
                for p in d.get("partitions", [])
            )
            same_hw = bool(serial and serial != os.path.basename(real_new) and d.get("serial") == serial)
            if sib_bound or has_active or same_hw:
                raise TranscendSysError(f"replacement device {real_new} is already active in {pool}")
    return active_parts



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
    for d in state["drives"]:
        if d.get("status") not in ("removed", "replaced"):
            same_hw = bool(serial and serial != os.path.basename(real_new) and d.get("serial") == serial)
            if _drive_is_bound_to_target(d, real_new) or same_hw:
                raise TranscendSysError(f"replacement device {real_new} is already active in {pool}")
    _find_drive_record(state, old_target)
    reconciler = helpers.get("reconcile_pending_remove")
    if not callable(reconciler):
        raise TranscendSysError(f"pending drive removal {pending}; resolve it before modifying {pool}")
    reconciler(state, helpers["drive_present"], helpers["active_md_members"], lambda: helpers["save_state"](state_dir, pool, state))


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
    """A new replace: check the target and the zones, save the journal, then write the partition table."""
    real_new, size_bytes, serial = validate_target_device(new_device, loop_only=loop_only, allow_wipe_signatures=force_wipe)
    _reconcile_replace_pending_remove(
        pool=pool, state_dir=state_dir, state=state, old_target=old_target,
        real_new=real_new, serial=serial, helpers=helpers,
    )
    original = state if state.get("pending_reclaim") else None
    if original:
        state = restore_for_replace(original, old_target, helpers["active_md_members"], loop_only)
    old_drive = _find_drive_record(state, old_target)
    active_parts = _reconcile_recycled_target(
        state, old_drive, real_new, serial, pool, helpers["active_md_members"]
    )
    old_online = helpers["drive_present"](old_drive["path"]) and any(
        os.path.realpath(p["part_path"]) in active_parts for p in old_drive.get("partitions", []))
    old_id = old_drive["drive_id"]
    _preflight_replace_zones(
        pool=pool, state=state, old_id=old_id, old_online=old_online,
        real_new=real_new, size_bytes=size_bytes, other_live_parts=_other_live_parts(state, old_id),
        read_md_state_fn=helpers.get("read_md_state", read_md_state), active_md_members_fn=helpers["active_md_members"],
    )
    if original:
        state = restore_for_replace(original, old_target, helpers["active_md_members"], loop_only, expected=state)
        helpers["save_state"](state_dir, pool, state)
        old_drive = _find_drive_record(state, old_target)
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
    real_new, size_bytes, serial = validate_target_device(
        new_device, loop_only=loop_only, allow_wipe_signatures=force_wipe
    )
    if journal["old_id"] is None:
        _refuse_enrolled_target(state, real_new, serial, pool)
    else:
        old_drive = next(d for d in state["drives"] if d["drive_id"] == journal["old_id"])
        _reconcile_recycled_target(state, old_drive, real_new, serial, pool, helpers["active_md_members"])
    end = max(start + span for start, span in journal["slices"])
    if GPT_HEAD_BYTES + usable_span(size_bytes) < end:
        raise TranscendSysError(f"replacement {real_new} is smaller than the pending replace's partition table")
    new_id = helpers["next_drive_id"](state)
    partuuids = [str(uuid4()) for _ in journal["slices"]]
    replacing.retarget(journal, new_id=new_id, partuuids=partuuids,
                       target={"path": real_new, "serial": serial, "size_bytes": size_bytes})
    replacing.account_unpartitioned_ends(state, journal)
    helpers["save_state"](state_dir, pool, state)
    slices = [(start, span) for start, span in journal["slices"]]
    parts = write_gpt_partitions(real_new, slices, label_prefix=f"{pool}_{new_id}", partuuids=partuuids)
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
        replacing.commit(state, journal, drive_rec)
        helpers["save_state"](state_dir, pool, state)
    return helpers["cmd_status"](pool=pool, state_dir=state_dir, loop_only=loop_only)
