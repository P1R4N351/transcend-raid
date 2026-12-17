#!/usr/bin/env python3
"""Extended TranscendRAID pool operations: online replace & tail-band promotion."""
from __future__ import annotations

from uuid import uuid4

import os
from typing import Any

from transcend_reclaim_replace import restore_for_replace
from transcend_math import (
    GPT_HEAD_BYTES,
    compute_zone_usable,
    min_drives_for_mode,
    select_zone_geometry,
    usable_span,
)
from transcend_sys import (
    TranscendSysError,
    create_md_zone,
    md_dev_path,
    read_md_state,
    run_cmd,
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
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any], list[dict[str, Any]]]:
    """Partition replacement drive and plan affected/widened/unlocked zones."""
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
    partuuids = [str(uuid4()) for _ in slices]
    parts = write_gpt_partitions(real_new, slices, label_prefix=f"{pool}_{new_id}", partuuids=partuuids)
    part_recs = [
        {"part_num": i, "part_path": parts[i - 1], "partuuid": partuuids[i - 1],
         "start_byte": sb, "span_bytes": sp, "zone_idx": None}
        for i, (sb, sp) in enumerate(slices, start=1)
    ]
    for part in part_recs[len(covered) + len(unlock_zones):]:
        new_tails.append({key: part[key] for key in ("part_num", "part_path", "start_byte", "span_bytes")})
        new_tails[-1]["drive_id"] = new_id
    drive_rec = {
        "drive_id": new_id, "path": real_new, "size_bytes": size_bytes,
        "serial": serial, "status": "online", "partitions": part_recs,
    }
    return old_zones, widen_zones, unlock_zones, parts, drive_rec, new_tails


def _apply_replace_zones(
    *,
    pool: str,
    state: dict[str, Any],
    old_id: str,
    old_online: bool,
    new_id: str,
    old_zones: list[dict[str, Any]],
    widen_zones: list[dict[str, Any]],
    unlock_zones: list[dict[str, Any]],
    parts: list[str],
    drive_rec: dict[str, Any],
    state_dir: str,
    helpers: dict[str, Any],
) -> None:
    """Execute slot replacement, widening, and tail unlock for cmd_replace."""
    covered = sorted(old_zones + widen_zones, key=lambda item: item["zone_idx"])
    old_idxs = {z["zone_idx"] for z in old_zones}
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    other_live_parts = _other_live_parts(state, old_id, new_id)
    read_md_fn = helpers.get("read_md_state", read_md_state)
    assert len(parts) >= len(covered), "partition list shorter than covered zones"
    for c_idx, z in enumerate(covered):
        drive_rec["partitions"][c_idx]["zone_idx"] = z["zone_idx"]
        if z["zone_idx"] in old_idxs:
            _replace_zone_slot(
                z=z, old_id=old_id, new_id=new_id, new_part=parts[c_idx],
                new_part_num=c_idx + 1, old_online=old_online,
                active_md_members_fn=helpers["active_md_members"],
                other_live_parts=other_live_parts, read_md_state_fn=read_md_fn,
            )
        else:
            helpers["widen_existing_zone"](
                z=z, new_drive_id=new_id, new_part_path=parts[c_idx], new_part_num=c_idx + 1,
                redundancy=state["redundancy"], mountpoint=state["mountpoint"],
                state_dir=state_dir, pool=pool,
            )
    _create_unlocked_zones(
        pool=pool, state=state, new_id=new_id, unlock_zones=unlock_zones,
        offset_base=len(covered), parts=parts, part_recs=drive_rec["partitions"],
        drive_by_id=drive_by_id, ensure_tail_partition_fn=helpers["ensure_tail_partition"],
    )


def _create_unlocked_zones(
    *,
    pool: str,
    state: dict[str, Any],
    new_id: str,
    unlock_zones: list[dict[str, Any]],
    offset_base: int,
    parts: list[str],
    part_recs: list[dict[str, Any]],
    drive_by_id: dict[str, dict[str, Any]],
    ensure_tail_partition_fn: Any,
) -> None:
    """Create newly partnered upper zones and add them to mounted btrfs pool."""
    assert len(parts) >= offset_base + len(unlock_zones), "partition list shorter than unlock_zones"
    mountpoint = state["mountpoint"]
    for idx, uz in enumerate(unlock_zones):
        pos = offset_base + idx
        part_recs[pos]["zone_idx"] = uz["zone_idx"]
        members: list[dict[str, Any]] = []
        z_parts: list[str] = []
        for did in uz["member_ids"]:
            if did == new_id:
                p_path, p_num = parts[pos], pos + 1
            else:
                p_path, p_num = ensure_tail_partition_fn(drive_by_id[did], uz["start_byte"], uz["span_bytes"], pool)
            members.append({"drive_id": did, "part_path": p_path, "part_num": p_num})
            z_parts.append(p_path)
        geom = select_zone_geometry(len(z_parts), state["redundancy"])
        assert geom is not None
        lvl, width = geom
        md_path = md_dev_path(pool, uz["zone_idx"])
        real_md = create_md_zone(md_path, lvl, z_parts, use_bitmap=(uz["span_bytes"] >= 32 * 1024 * 1024))
        run_cmd(["wipefs", "-a", real_md])
        run_cmd(["btrfs", "device", "add", "-f", real_md, mountpoint])
        state["zones"].append(
            {
                "zone_idx": uz["zone_idx"], "md_path": md_path, "real_dev": real_md,
                "start_byte": uz["start_byte"], "span_bytes": uz["span_bytes"],
                "raid_level": lvl, "raid_devices": width,
                "usable_bytes": compute_zone_usable(uz["span_bytes"], lvl, width),
                "members": members,
            }
        )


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


def band_slices(
    partners: list[str],
    drive_by_id: dict[str, dict[str, Any]],
    prev: int,
    bound: int,
    min_zone_bytes: int,
    subdivide_span_fn: Any,
) -> list[tuple[int, int]]:
    """Reuse matching unattached GPT tail slices across partners if present, else subdivide."""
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
    if len(set(layouts)) == 1:
        return sorted(layouts[0])
    return subdivide_span_fn(prev, bound - prev, min_zone_bytes)


def promote_upper_bands(
    *,
    pool: str,
    state: dict[str, Any],
    online_drives: list[Any],
    subdivide_span_fn: Any,
    ensure_tail_partition_fn: Any,
) -> None:
    """Promote dormant upper bands that now meet min_drives (e.g. DDR -> SDR)."""
    min_req = min_drives_for_mode(state["redundancy"])
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    max_existing = max((z["start_byte"] + z["span_bytes"] for z in state["zones"]), default=GPT_HEAD_BYTES)
    lims = [(d.drive_id, GPT_HEAD_BYTES + usable_span(d.size_bytes)) for d in online_drives]
    next_idx = int(state.get("next_zone_idx", len(state["zones"])))
    for prev, b, partners in available_tail_bands(lims, drive_by_id, max_existing):
        step = b - prev
        if len(partners) < min_req:
            for did in partners:
                state["unprotected_tails"].append(
                    {"drive_id": did, "start_byte": prev, "span_bytes": step, "part_path": None, "part_num": None}
                )
            continue
        for sub_s, sub_sp in band_slices(partners, drive_by_id, prev, b, state["min_zone_bytes"], subdivide_span_fn):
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
            run_cmd(["btrfs", "device", "add", "-f", real_md, state["mountpoint"]])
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
    for z in state["zones"]:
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
    """Replace an online, missing, or failed member drive in-place with a >= sized drive."""
    validate_pool_name(pool, loop_only)
    real_new, size_bytes, serial = validate_target_device(
        new_device, loop_only=loop_only, allow_wipe_signatures=force_wipe
    )
    with helpers["pool_lock"](state_dir, pool):
        state = helpers["load_state"](state_dir, pool)
        if not helpers["is_mounted"](state["mountpoint"]):
            raise TranscendSysError(f"pool {pool} must be mounted to replace drive")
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
            os.path.realpath(p["part_path"]) in active_parts for p in old_drive.get("partitions", [])
        )
        old_id = old_drive["drive_id"]
        read_md_fn = helpers.get("read_md_state", read_md_state)
        _preflight_replace_zones(
            pool=pool, state=state, old_id=old_id, old_online=old_online,
            real_new=real_new, size_bytes=size_bytes, other_live_parts=_other_live_parts(state, old_id),
            read_md_state_fn=read_md_fn, active_md_members_fn=helpers["active_md_members"],
        )
        if original:
            state = restore_for_replace(original, old_target, helpers["active_md_members"], loop_only, expected=state)
            helpers["save_state"](state_dir, pool, state)
            old_drive = _find_drive_record(state, old_target)
        old_drive["status"] = "replaced"
        new_id = helpers["next_drive_id"](state["drives"])
        old_zones, widen_zones, unlock_zones, parts, drive_rec, new_tails = _setup_new_drive_for_replace(
            pool=pool, state=state, old_id=old_id, new_id=new_id, real_new=real_new,
            size_bytes=size_bytes, serial=serial, plan_tail_unlocks_fn=helpers["plan_tail_unlocks"],
        )
        state["drives"].append(drive_rec)
        _apply_replace_zones(
            pool=pool, state=state, old_id=old_id, old_online=old_online, new_id=new_id,
            old_zones=old_zones, widen_zones=widen_zones, unlock_zones=unlock_zones,
            parts=parts, drive_rec=drive_rec, state_dir=state_dir, helpers=helpers,
        )
        state["unprotected_tails"] = new_tails
        state["zones"] = sorted(state["zones"], key=lambda item: item["zone_idx"])
        helpers["save_state"](state_dir, pool, state)
    return helpers["cmd_status"](pool=pool, state_dir=state_dir, loop_only=loop_only)
