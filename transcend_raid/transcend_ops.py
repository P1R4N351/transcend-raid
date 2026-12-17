#!/usr/bin/env python3
"""Operational state machine for TranscendRAID pools (init/status/reprotect/add/remove/etc.)."""
from __future__ import annotations

import fcntl
import json
import os
import time
import tempfile
from contextlib import contextmanager
from uuid import uuid4
from dataclasses import replace
from typing import Any, Iterator

BTRFS_MKFS_MIN_DEV_BYTES = 114_294_784

from transcend_math import (
    DEFAULT_MIN_ZONE_BYTES,
    DEFAULT_REBUILD_MARGIN,
    GPT_HEAD_BYTES,
    DriveSpec,
    LossAnalysis,
    PoolPlan,
    align_down,
    can_auto_reprotect,
    compute_zone_usable,
    min_drives_for_mode,
    plan_zones,
    select_zone_geometry,
    usable_span,
)
from transcend_ops_ext import _find_drive_record, available_tail_bands, band_slices, cmd_replace_impl, promote_upper_bands, verify_add_zones_healthy
import transcend_remove_resume as removal
import transcend_reclaim as reclaim
import transcend_retired as retired
import transcend_rebuild_alias as rebuild_alias
from transcend_rebind import refresh_device_paths
from transcend_assemble import assemble_owned_zone, scan_and_mount_pool as _scan_and_mount_pool
from transcend_remove import verify_remove_zone
from transcend_sys import (
    TranscendSysError,
    append_gpt_partition,
    btrfs_devid,
    btrfs_device_count,
    btrfs_scrub_summary,
    btrfs_usage,
    create_md_zone,
    delete_gpt_partition,
    md_dev_path,
    partlabel_path,
    read_md_state,
    run_cmd,
    stop_md_zone,
    validate_pool_name,
    validate_target_device,
    wait_md_idle,
    evacuate_btrfs_device,
    operation_timeout_seconds,
    write_gpt_partitions,
)

DEFAULT_STATE_DIR = "/var/lib/transcendraid"
STATE_SCHEMA = "transcendraid.pool/v1"
MAX_ZONES = 256


@contextmanager
def pool_lock(state_dir: str, pool: str) -> Iterator[None]:
    """Acquire exclusive flock guard for a pool state transition."""
    assert state_dir and pool, "state_dir and pool must be non-empty"
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, f"{pool}.lock")
    with open(lock_path, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def state_file_path(state_dir: str, pool: str) -> str:
    """Return canonical state JSON path for pool."""
    assert state_dir and pool, "state_dir and pool must be non-empty"
    return os.path.join(state_dir, f"{pool}.json")


def load_state(state_dir: str, pool: str) -> dict[str, Any]:
    """Load and validate pool state JSON."""
    path = state_file_path(state_dir, pool)
    if not os.path.exists(path):
        raise TranscendSysError(f"pool state not found: {path}")
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("schema") != STATE_SCHEMA or data.get("pool") != pool:
        raise TranscendSysError(f"invalid state schema or pool mismatch in {path}")
    assert isinstance(data.get("drives"), list) and isinstance(data.get("zones"), list), "corrupt state arrays"
    return data


def _load_operational_state(state_dir: str, pool: str, loop_only: bool, *, allow_removal: bool = False,
                            allow_reclaim: bool = False) -> dict[str, Any]:
    """Load pool state and refresh partition/member paths from current GPT labels."""
    state = load_state(state_dir, pool)
    if state.get("pending_reclaim") and not allow_reclaim:
        raise TranscendSysError("pending released-slice recovery; run reprotect first")
    if state.get("pending_remove") and not allow_removal:
        raise TranscendSysError(f"pending drive removal {state['pending_remove']}; resolve it before modifying {pool}")
    if not state.get("pending_remove"):
        removal.account_free_partitions(state)
    refresh_device_paths(state, loop_only, strict_unlabeled=False)
    return state


def save_state(state_dir: str, pool: str, state: dict[str, Any]) -> None:
    """Atomically persist pool state JSON via temp file + fsync + os.replace."""
    assert state.get("schema") == STATE_SCHEMA, "refusing to persist invalid state schema"
    os.makedirs(state_dir, exist_ok=True)
    dest = state_file_path(state_dir, pool)
    encoded = json.dumps(state, indent=2, sort_keys=True) + "\n"
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=state_dir, prefix=f".{pool}-", delete=False
    ) as tmp:
        tmp_path = tmp.name
        try:
            tmp.write(encoded)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            os.unlink(tmp_path)
            raise
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, dest)
    directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _format_plan_dict(plan: PoolPlan) -> dict[str, Any]:
    """Serialize PoolPlan into machine-readable dictionary."""
    assert plan.min_drives in (2, 3), f"unexpected min_drives={plan.min_drives}"
    return {
        "redundancy": plan.redundancy,
        "min_drives": plan.min_drives,
        "raw_bytes": plan.raw_bytes,
        "protected_usable_bytes": plan.protected_usable_bytes,
        "unprotected_tail_bytes": plan.unprotected_tail_bytes,
        "plain_md_usable_bytes": plan.plain_md_usable_bytes,
        "btrfs_raid1_usable_bytes": plan.btrfs_raid1_usable_bytes,
        "zone_count": len(plan.zones),
        "zones": [
            {
                "zone_idx": z.zone_idx,
                "start_byte": z.start_byte,
                "span_bytes": z.span_bytes,
                "member_ids": list(z.member_ids),
                "raid_level": z.raid_level,
                "raid_devices": z.raid_devices,
                "usable_bytes": z.usable_bytes,
            }
            for z in plan.zones
        ],
        "unprotected_slices": [
            {"drive_id": t.drive_id, "start_byte": t.start_byte, "span_bytes": t.span_bytes}
            for t in plan.unprotected_slices
        ],
        "single_loss": [
            {
                "dropped_ids": list(l.dropped_ids),
                "survives_degraded": l.survives_degraded,
                "post_reprotect_usable_bytes": l.post_reprotect_usable_bytes,
                "safe_reprotect_ceiling_bytes": l.safe_reprotect_ceiling_bytes,
                "lost_tail_bytes": l.lost_tail_bytes,
            }
            for l in plan.single_loss
        ],
    }


def cmd_plan(sizes_bytes: list[int], redundancy: str, min_zone_bytes: int) -> dict[str, Any]:
    """Offline planner entrypoint: compute TranscendRAID geometry vs legacy RAID."""
    assert sizes_bytes, "at least one drive size is required"
    drives = [
        DriveSpec(drive_id=f"d{idx}", path=f"/dev/sd{chr(97 + idx)}", size_bytes=sz)
        for idx, sz in enumerate(sizes_bytes)
    ]
    return _format_plan_dict(plan_zones(drives, redundancy, min_zone_bytes))


def _partition_init_drives(
    pool: str, drives: list[DriveSpec], plan: PoolPlan
) -> tuple[dict[str, list[str]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Lay down GPT zone + tail partitions cleanly across initial drives."""
    assert len(drives) >= 2, "initialization requires at least 2 drives"
    per_drive_slices: dict[str, list[tuple[int, int, int | None]]] = {d.drive_id: [] for d in drives}
    for z in plan.zones:
        for did in z.member_ids:
            per_drive_slices[did].append((z.start_byte, z.span_bytes, z.zone_idx))
    for t in plan.unprotected_slices:
        per_drive_slices[t.drive_id].append((t.start_byte, t.span_bytes, None))
    part_map: dict[str, list[str]] = {}
    drive_recs: list[dict[str, Any]] = []
    unprot_recs: list[dict[str, Any]] = []
    for d in drives:
        slices = [(sb, sp) for sb, sp, _ in per_drive_slices[d.drive_id]]
        partuuids = [str(uuid4()) for _ in slices]
        paths = write_gpt_partitions(d.path, slices, label_prefix=f"{pool}_{d.drive_id}", partuuids=partuuids)
        part_map[d.drive_id] = paths
        part_recs = []
        for idx, (sb, sp, zidx) in enumerate(per_drive_slices[d.drive_id], start=1):
            p_path = paths[idx - 1]
            part_recs.append(
                {"part_num": idx, "part_path": p_path, "partuuid": partuuids[idx - 1],
                 "start_byte": sb, "span_bytes": sp, "zone_idx": zidx}
            )
            if zidx is None:
                unprot_recs.append(
                    {"drive_id": d.drive_id, "start_byte": sb, "span_bytes": sp, "part_path": p_path, "part_num": idx}
                )
        drive_recs.append(
            {
                "drive_id": d.drive_id, "path": d.path, "size_bytes": d.size_bytes,
                "serial": d.serial, "status": "online", "partitions": part_recs,
            }
        )
    return part_map, drive_recs, {"unprotected_tails": unprot_recs}


def _part_for_zone(drive_recs: list[dict[str, Any]], drive_id: str, zone_idx: int) -> tuple[str, int]:
    """Lookup (part_path, part_num) assigned to drive_id for zone_idx."""
    assert drive_id and zone_idx >= 0, "valid drive_id and non-negative zone_idx required"
    for d in drive_recs:
        if d["drive_id"] == drive_id:
            for p in d["partitions"]:
                if p["zone_idx"] == zone_idx:
                    return p["part_path"], int(p["part_num"])
    raise TranscendSysError(f"missing partition record for {drive_id} zone {zone_idx}")


def _validate_init_layout(specs: list[DriveSpec], redundancy: str, min_zone_bytes: int) -> PoolPlan:
    """Compute initial zone plan and reject unformattable <109 MiB btrfs zones pre-write."""
    assert len(specs) >= 2 and min_zone_bytes > 0, "specs and positive min_zone_bytes required"
    plan = plan_zones(specs, redundancy, min_zone_bytes)
    if not plan.zones:
        raise TranscendSysError("devices are too small to form any protected zone")
    small = [z for z in plan.zones if z.usable_bytes < BTRFS_MKFS_MIN_DEV_BYTES]
    if small:
        raise TranscendSysError(
            f"zone z{small[0].zone_idx} usable {small[0].usable_bytes} B < mkfs.btrfs min "
            f"{BTRFS_MKFS_MIN_DEV_BYTES} B; raise --min-zone-mib or disk sizes"
        )
    return plan


def cmd_init(
    *,
    pool: str,
    mountpoint: str,
    devices: list[str],
    redundancy: str,
    min_zone_bytes: int,
    state_dir: str,
    loop_only: bool,
    force_wipe: bool,
) -> dict[str, Any]:
    """Initialize a new TranscendRAID mixed-drive pool on Linux software RAID."""
    validate_pool_name(pool, loop_only)
    min_req = min_drives_for_mode(redundancy)
    if len(devices) < min_req:
        raise TranscendSysError(f"{redundancy.upper()} pool requires >= {min_req} devices (got {len(devices)})")
    if os.path.exists(state_file_path(state_dir, pool)):
        raise TranscendSysError(f"pool state already exists for {pool}")
    specs: list[DriveSpec] = []
    seen_real: set[str] = set()
    for idx, dev in enumerate(devices):
        real, size_b, serial = validate_target_device(dev, loop_only=loop_only, allow_wipe_signatures=force_wipe)
        if real in seen_real:
            raise TranscendSysError(f"duplicate target device: {real}")
        seen_real.add(real)
        specs.append(DriveSpec(drive_id=f"d{idx}", path=real, size_bytes=size_b, serial=serial))
    plan = _validate_init_layout(specs, redundancy, min_zone_bytes)
    with pool_lock(state_dir, pool):
        _, drive_recs, extra = _partition_init_drives(pool, specs, plan)
        zone_recs: list[dict[str, Any]] = []
        btrfs_devs: list[str] = []
        for z in plan.zones:
            members: list[dict[str, Any]] = []
            parts: list[str] = []
            for did in z.member_ids:
                p_path, p_num = _part_for_zone(drive_recs, did, z.zone_idx)
                members.append({"drive_id": did, "part_path": p_path, "part_num": p_num})
                parts.append(p_path)
            md_path = md_dev_path(pool, z.zone_idx)
            real_md = create_md_zone(md_path, z.raid_level, parts, use_bitmap=(z.span_bytes >= 32 * 1024 * 1024))
            btrfs_devs.append(real_md)
            zone_recs.append(
                {
                    "zone_idx": z.zone_idx, "md_path": md_path, "real_dev": real_md,
                    "start_byte": z.start_byte, "span_bytes": z.span_bytes,
                    "raid_level": z.raid_level, "raid_devices": z.raid_devices,
                    "usable_bytes": z.usable_bytes, "members": members,
                }
            )
        run_cmd(["mkfs.btrfs", "-f", "-L", pool, "-d", "single", "-m", "dup", *btrfs_devs])
        os.makedirs(mountpoint, exist_ok=True)
        run_cmd(["mount", f"LABEL={pool}", mountpoint])
        state = {
            "schema": STATE_SCHEMA, "pool": pool, "mountpoint": mountpoint,
            "redundancy": redundancy, "min_zone_bytes": min_zone_bytes,
            "next_zone_idx": len(zone_recs), "drives": drive_recs,
            "zones": zone_recs, "unprotected_tails": extra["unprotected_tails"],
        }
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def _is_mounted(mountpoint: str) -> bool:
    """Return True if mountpoint is currently mounted."""
    assert mountpoint, "mountpoint must be non-empty"
    target = os.path.realpath(mountpoint)
    with open("/proc/mounts", "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) >= 2 and os.path.realpath(parts[1]) == target:
                return True
    return False


def _active_md_members(real_md: str, *, strict: bool = False) -> set[str]:
    """Return canonical paths of non-faulty active member partitions in an md array."""
    assert real_md, "real_md path required"
    proc = run_cmd(["mdadm", "--detail", real_md], check=False)
    if proc.returncode != 0:
        if strict:
            raise TranscendSysError(f"mdadm --detail failed for {real_md}: {proc.stderr.strip()}")
        return set()
    active: set[str] = set()
    for line in proc.stdout.splitlines():
        toks = line.strip().split()
        if len(toks) >= 7 and toks[0].isdigit() and "/dev/" in toks[-1]:
            state_tokens = " ".join(toks[4:-1]).lower()
            if (
                "faulty" not in state_tokens
                and "removed" not in state_tokens
                and any(tok in state_tokens for tok in ("active", "sync", "spare", "rebuilding", "clean", "writemostly"))
            ):
                active.add(os.path.realpath(toks[-1]))
    return active


def _drive_present(dev_path: str) -> bool:
    """Check whether a backing drive block node is present and non-zero sized."""
    assert dev_path, "dev_path required"
    if not os.path.exists(dev_path):
        return False
    proc = run_cmd(["blockdev", "--getsize64", dev_path], check=False)
    return proc.returncode == 0 and int(proc.stdout.strip() or "0") > 0


def _collect_zone_views(zones: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Inspect live mdadm health across zones and return views + degraded/missing counts."""
    assert isinstance(zones, list), "zones must be a list"
    zone_views: list[dict[str, Any]] = []
    degraded_count = 0
    missing_zones = 0
    for z in zones:
        st = read_md_state(z["md_path"])
        if not st["present"]:
            missing_zones += 1
        elif st["degraded"] > 0:
            degraded_count += 1
        zone_views.append(
            {
                "zone_idx": z["zone_idx"], "md_path": z["md_path"], "real_dev": st["real_dev"],
                "raid_level": z["raid_level"], "raid_devices": z["raid_devices"],
                "usable_bytes": z["usable_bytes"], "degraded": st["degraded"],
                "sync_action": st.get("sync_action", "missing"), "members": [m["drive_id"] for m in z["members"]],
            }
        )
    return zone_views, degraded_count, missing_zones


def _collect_drive_views(drives: list[dict[str, Any]]) -> tuple[list[DriveSpec], list[dict[str, Any]]]:
    """Inspect physical drive presence while preserving removed/replaced/failed state."""
    assert isinstance(drives, list), "drives must be a list"
    online_drives: list[DriveSpec] = []
    drive_views: list[dict[str, Any]] = []
    for d in drives:
        stored_st = d.get("status", "online")
        retired = stored_st in ("removed", "replaced", "failed")
        present = _drive_present(d["path"]) and not retired
        if present:
            online_drives.append(DriveSpec(d["drive_id"], d["path"], d["size_bytes"], d.get("serial", "")))
            view_status = "online"
        elif stored_st in ("removed", "replaced", "failed"):
            view_status = stored_st
        else:
            view_status = "missing"
        drive_views.append(
            {
                "drive_id": d["drive_id"], "path": d["path"], "size_bytes": d["size_bytes"],
                "present": present, "status": view_status,
            }
        )
    return online_drives, drive_views


def _quarantined_slices(state):
    return [dict(drive_id=d["drive_id"], **{key: p[key] for key in ("part_num", "part_path", "start_byte", "span_bytes")})
            for d in state["drives"] if d.get("status") not in ("removed", "replaced")
            for p in d["partitions"] if p.get("reclaim_failed")]


def _quarantine_bound(state, surviving_ids, loss, blocked):
    """Count only usable recorded members when failed media invalidates the whole-drive projection."""
    if not blocked:
        return loss
    sizes = []
    for zone in state["zones"]:
        width = sum(m["drive_id"] in surviving_ids and (m["drive_id"], m["part_num"]) not in blocked
                    for m in zone["members"])
        geometry = select_zone_geometry(width, state["redundancy"])
        if geometry:
            sizes.append(compute_zone_usable(zone["span_bytes"], *geometry))
    total = sum(sizes)
    largest = max(sizes, default=0)
    return replace(loss, post_reprotect_usable_bytes=min(loss.post_reprotect_usable_bytes, total),
                   max_post_zone_bytes=largest, safe_reprotect_ceiling_bytes=min(loss.safe_reprotect_ceiling_bytes,
                                                                                  total - largest))


def cmd_status(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Inspect live TranscendRAID capacity, zone health, and survivability."""
    validate_pool_name(pool, loop_only)
    state = _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True)
    mounted = _is_mounted(state["mountpoint"])
    usage = btrfs_usage(state["mountpoint"]) if mounted else {"device_size_bytes": 0, "used_bytes": 0, "free_est_bytes": 0}
    zone_views, degraded_count, missing_zones = _collect_zone_views(state["zones"])
    online_drives, drive_views = _collect_drive_views(state["drives"])
    pool_state = "CRITICAL" if missing_zones > 0 else ("DEGRADED" if degraded_count > 0 else "PROTECTED")
    if state.get("pending_reclaim") and pool_state == "PROTECTED":
        pool_state = "RECOVERING"
    quarantined = _quarantined_slices(state)
    blocked = {(p["drive_id"], p["part_num"]) for p in quarantined}
    present = {d.drive_id for d in online_drives}
    reprotect_check: list[dict[str, Any]] = []
    if len(online_drives) >= min_drives_for_mode(state["redundancy"]):
        hyp = plan_zones(online_drives, state["redundancy"], state["min_zone_bytes"])
        reprotect_check = [
            {
                "if_lost": list(l.dropped_ids), "survives_degraded": l.survives_degraded,
                "can_auto_reprotect": can_auto_reprotect(usage["used_bytes"], l),
                "post_reprotect_usable_bytes": l.post_reprotect_usable_bytes,
            }
            for original in hyp.single_loss
            for l in [_quarantine_bound(state, present.difference(original.dropped_ids), original, blocked)]
        ]
    return {
        "pool": pool, "state": pool_state, "pending_remove": state.get("pending_remove"), "redundancy": state["redundancy"],
        "pending_reclaim": state.get("pending_reclaim"), "mountpoint": state["mountpoint"], "mounted": mounted,
        "raw_bytes": sum(d["size_bytes"] for d in state["drives"] if d.get("status") not in ("removed", "replaced")),
        "protected_usable_bytes": sum(z["usable_bytes"] for z in state["zones"]),
        "btrfs_device_size_bytes": usage["device_size_bytes"], "used_bytes": usage["used_bytes"],
        "free_est_bytes": usage["free_est_bytes"],
        "unprotected_tail_bytes": sum(t["span_bytes"] for t in state["unprotected_tails"]),
        "degraded_zones": degraded_count, "missing_zones": missing_zones,
        "drives": drive_views, "zones": zone_views,
        "unprotected_tails": state["unprotected_tails"], "survivability": reprotect_check,
        "quarantined_slices": quarantined, "quarantined_bytes": sum(p["span_bytes"] for p in quarantined),
    }


def _reprotect_one_zone(
    *,
    z: dict[str, Any],
    state: dict[str, Any],
    mountpoint: str,
    surviving_ids: set[str],
    drive_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Evacuate one degraded zone via btrfs device remove and rebuild cleanly on survivors."""
    if btrfs_device_count(mountpoint) < 2:
        raise TranscendSysError(f"cannot evacuate zone z{z['zone_idx']}: btrfs pool has < 2 devices")
    real_md = os.path.realpath(z["md_path"])
    run_cmd(["mdadm", "--manage", real_md, "--remove", "detached"], check=False)
    surv_members = [m for m in z["members"] if m["drive_id"] in surviving_ids and not m.get("quarantined_slot")]
    surv_parts = [m["part_path"] for m in surv_members]
    evacuate_btrfs_device(real_md, mountpoint)
    stop_md_zone(z["md_path"])
    for part in surv_parts:
        run_cmd(["mdadm", "--zero-superblock", "--force", part], check=False)
    geom = select_zone_geometry(len(surv_parts), state["redundancy"])
    if geom is None:
        for m in surv_members:
            for p_rec in drive_by_id[m["drive_id"]]["partitions"]:
                if p_rec["part_num"] == m["part_num"]:
                    p_rec["zone_idx"] = None
            state["unprotected_tails"].append(
                {
                    "drive_id": m["drive_id"], "start_byte": z["start_byte"],
                    "span_bytes": z["span_bytes"], "part_path": m["part_path"], "part_num": m["part_num"],
                }
            )
        return None
    new_level, new_width = geom
    new_real = create_md_zone(z["md_path"], new_level, surv_parts, use_bitmap=(z["span_bytes"] >= 32 * 1024 * 1024))
    run_cmd(["wipefs", "-a", new_real])
    run_cmd(["btrfs", "device", "add", "-f", new_real, mountpoint])
    return {
        "zone_idx": z["zone_idx"], "md_path": z["md_path"], "real_dev": new_real,
        "start_byte": z["start_byte"], "span_bytes": z["span_bytes"],
        "raid_level": new_level, "raid_devices": new_width,
        "usable_bytes": compute_zone_usable(z["span_bytes"], new_level, new_width),
        "members": surv_members,
    }


def _check_shrink_headroom(
    *, pool: str, state: dict[str, Any], surviving_ids: set[str], mountpoint: str, margin: float
) -> None:
    """Verify surviving drives meet min_drives and rolling evacuation headroom."""
    assert mountpoint and margin > 0.0, "mountpoint and positive margin required"
    min_req = min_drives_for_mode(state["redundancy"])
    if len(surviving_ids) < min_req:
        raise TranscendSysError(
            f"cannot shrink/reprotect {pool}: only {len(surviving_ids)} surviving drives (< {min_req})"
        )
    surv_specs = [
        DriveSpec(d["drive_id"], d["path"], d["size_bytes"], d.get("serial", ""))
        for d in state["drives"]
        if d["drive_id"] in surviving_ids
    ]
    target_plan = plan_zones(surv_specs, state["redundancy"], state["min_zone_bytes"])
    max_z = max((z.usable_bytes for z in target_plan.zones), default=0)
    loss_view = LossAnalysis(
        dropped_ids=("missing",), survives_degraded=True,
        post_reprotect_usable_bytes=target_plan.protected_usable_bytes,
        max_post_zone_bytes=max_z,
        safe_reprotect_ceiling_bytes=max(0, target_plan.protected_usable_bytes - max_z),
        lost_tail_bytes=target_plan.unprotected_tail_bytes,
    )
    blocked = {(p["drive_id"], p["part_num"]) for p in _quarantined_slices(state)}
    loss_view = _quarantine_bound(state, surviving_ids, loss_view, blocked)
    used = btrfs_usage(mountpoint)["used_bytes"]
    if not can_auto_reprotect(used, loss_view, margin=margin):
        raise TranscendSysError(
            f"insufficient evacuation headroom in {pool}: used={used} ceiling={loss_view.safe_reprotect_ceiling_bytes}"
        )


def _surviving_ids_and_degraded(state: dict[str, Any]) -> tuple[set[str], set[int]]:
    """Identify healthy surviving drive IDs (excluding missing/faulty) and affected zone indices."""
    assert isinstance(state.get("drives"), list) and isinstance(state.get("zones"), list), "corrupt pool state"
    present_ids: set[str] = set()
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    for d in state["drives"]:
        if d.get("status") in ("removed", "replaced"):
            continue
        if _drive_present(d["path"]):
            present_ids.add(d["drive_id"])
        else:
            d["status"] = "removed"
    zone_active: dict[int, tuple[bool, int, set[str]]] = {}
    for z in state["zones"]:
        st = read_md_state(z["md_path"])
        act = _active_md_members(z["md_path"]) if st["present"] else set()
        zone_active[z["zone_idx"]] = (st["present"], st["degraded"], act)
    # Exclude physically attached drives whose partitions were all kicked faulty from active md zones
    surviving_ids: set[str] = set(present_ids)
    for did in list(present_ids):
        dzs = [z for z in state["zones"] if any(m["drive_id"] == did for m in z["members"])]
        if dzs and all(
            zone_active[z["zone_idx"]][0]
            and os.path.realpath(next(m["part_path"] for m in z["members"] if m["drive_id"] == did))
            not in zone_active[z["zone_idx"]][2]
            for z in dzs
        ):
            surviving_ids.discard(did)
            drive_by_id[did]["status"] = "failed"
    degraded_idxs = {
        z["zone_idx"]
        for z in state["zones"]
        if (not zone_active[z["zone_idx"]][0])
        or zone_active[z["zone_idx"]][1] > 0
        or any((m["drive_id"] not in surviving_ids) or (os.path.realpath(m["part_path"]) not in zone_active[z["zone_idx"]][2]) for m in z["members"])
    }
    state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] in surviving_ids]
    return surviving_ids, degraded_idxs


def _apply_reprotect_zones(
    *, state: dict[str, Any], surviving_ids: set[str], target_idxs: set[int], mountpoint: str
) -> None:
    """Reprotect target_idxs highest-index-first onto surviving_ids."""
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    new_zones: list[dict[str, Any]] = []
    for z in sorted(state["zones"], key=lambda item: item["zone_idx"], reverse=True):
        if z["zone_idx"] not in target_idxs:
            new_zones.append(z)
            continue
        updated = _reprotect_one_zone(
            z=z, state=state, mountpoint=mountpoint, surviving_ids=surviving_ids, drive_by_id=drive_by_id
        )
        if updated is not None:
            new_zones.append(updated)
    state["zones"] = sorted(new_zones, key=lambda item: item["zone_idx"])


def cmd_reprotect(
    *,
    pool: str,
    state_dir: str,
    loop_only: bool,
    margin: float = DEFAULT_REBUILD_MARGIN,
) -> dict[str, Any]:
    """Automatically re-protect a degraded TranscendRAID pool onto surviving drives."""
    validate_pool_name(pool, loop_only)
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to reprotect")
        def save():
            save_state(state_dir, pool, state)
        def headroom():
            survivors, _ = _surviving_ids_and_degraded(state)
            _check_shrink_headroom(pool=pool, state=state, surviving_ids=survivors, mountpoint=mountpoint, margin=margin)
        if state.get("pending_reclaim"):
            reclaim.finish(state, _active_md_members, save, headroom)
        if state.get("pending_remove"):
            removal.reconcile_degraded_pending_remove(
                state, _drive_present, _active_md_members, lambda: save_state(state_dir, pool, state)
            )
        surviving_ids, degraded_idxs = _surviving_ids_and_degraded(state)
        if not degraded_idxs:
            return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
        for zone in state["zones"]:
            if zone["zone_idx"] in degraded_idxs and reclaim.prepare(state, zone, surviving_ids, _active_md_members, save):
                reclaim.finish(state, _active_md_members, save, headroom)
        surviving_ids, degraded_idxs = _surviving_ids_and_degraded(state)
        if degraded_idxs:
            _check_shrink_headroom(pool=pool, state=state, surviving_ids=surviving_ids, mountpoint=mountpoint, margin=margin)
            _apply_reprotect_zones(state=state, surviving_ids=surviving_ids, target_idxs=degraded_idxs, mountpoint=mountpoint)
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def cmd_remove(
    *,
    pool: str,
    target: str,
    state_dir: str,
    loop_only: bool,
    margin: float = DEFAULT_REBUILD_MARGIN,
) -> dict[str, Any]:
    """Evacuate intact zones before taking their member offline."""
    validate_pool_name(pool, loop_only)
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only, allow_removal=True)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to remove drive")
        rem_drive = _find_drive_record(state, target)
        rem_id = rem_drive["drive_id"]
        pending = state.get("pending_remove")
        if pending and pending["drive_id"] != rem_id:
            raise TranscendSysError(f"another removal is pending: {pending}")
        surviving_ids = {
            d["drive_id"]
            for d in state["drives"]
            if d["drive_id"] != rem_id and d.get("status") not in ("removed", "replaced", "failed") and _drive_present(d["path"])
        }
        _check_shrink_headroom(pool=pool, state=state, surviving_ids=surviving_ids, mountpoint=mountpoint, margin=margin)
        _remove_from_intact_zones(pool, state_dir, state, rem_id, surviving_ids)
        rem_drive["status"] = "removed"
        state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] != rem_id]
        state.pop("pending_remove", None)
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def _remove_from_intact_zones(pool, state_dir, state, rem_id, surviving_ids):
    """Check every healthy zone before starting; reconcile the interrupted zone separately."""
    mountpoint = state["mountpoint"]
    pending = state.get("pending_remove") or {}
    interrupted = pending.get("zone_idx")
    originals = {z["zone_idx"]: verify_remove_zone(z, mountpoint, _active_md_members)
                 for z in state["zones"] if z["zone_idx"] != interrupted}
    affected = [z for z in state["zones"] if any(m["drive_id"] == rem_id for m in z["members"])]
    if interrupted is not None and not any(z["zone_idx"] == interrupted for z in affected):
        raise TranscendSysError("pending removal zone is absent from saved state")
    # Complete the interrupted transaction before considering a different zone.
    ordered = sorted(affected, key=lambda z: (z["zone_idx"] == interrupted, z["zone_idx"]), reverse=True)
    def save():
        save_state(state_dir, pool, state)
    for zone in ordered:
        idx = zone["zone_idx"]
        if idx != interrupted:
            original = verify_remove_zone(zone, mountpoint, _active_md_members)
            if originals[idx] != original:
                raise TranscendSysError(f"array identity changed during removal: {zone['md_path']}")
        else:
            original = pending["uuid"]
        if idx != interrupted or "phase" not in pending:
            state["pending_remove"] = removal.begin(state, zone, rem_id, original)
            state["btrfs_uuid"] = state["pending_remove"]["fsid"]
            save()
        updated = removal.process_zone(state, zone, _active_md_members, save)
        removal.remember_released_slice(state, zone, state["pending_remove"])
        state["zones"] = [z for z in state["zones"] if z["zone_idx"] != idx]
        if updated is not None:
            state["zones"].append(updated)
            state["zones"].sort(key=lambda z: z["zone_idx"])
        state["pending_remove"] = {"drive_id": rem_id, "zone_idx": None}
        save()


def _next_drive_id(drives: list[dict[str, Any]]) -> str:
    """Allocate a fresh unique d<N> identifier."""
    used = {d["drive_id"] for d in drives}
    for n in range(len(drives) + 64):
        cand = f"d{n}"
        if cand not in used:
            return cand
    raise TranscendSysError("exhausted drive_id allocation")


def _subdivide_span(start: int, span: int, min_zone_bytes: int) -> list[tuple[int, int]]:
    """Split a newly partnered upper capacity span into bounded sub-zones."""
    if span < 2 * min_zone_bytes:
        return [(start, span)]
    splits = min(8, span // min_zone_bytes)
    sub = align_down(span // splits)
    if sub < min_zone_bytes:
        return [(start, span)]
    out: list[tuple[int, int]] = []
    cur = start
    for i in range(splits):
        sz = (start + span - cur) if i == splits - 1 else sub
        if sz > 0:
            out.append((cur, sz))
            cur += sz
    return out


def _plan_tail_unlocks(
    state: dict[str, Any],
    new_drive_id: str,
    new_limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute newly partnered upper zones reusing unattached GPT slices when aligned."""
    min_req = min_drives_for_mode(state["redundancy"])
    online = [d for d in state["drives"] if d.get("status") not in ("removed", "replaced", "failed") and _drive_present(d["path"])]
    drive_by_id = {d["drive_id"]: d for d in online}
    max_existing = max((z["start_byte"] + z["span_bytes"] for z in state["zones"]), default=GPT_HEAD_BYTES)
    all_specs = [(d["drive_id"], GPT_HEAD_BYTES + usable_span(d["size_bytes"])) for d in online] + [(new_drive_id, new_limit)]
    new_zones: list[dict[str, Any]] = []
    new_tails: list[dict[str, Any]] = []
    next_idx = int(state.get("next_zone_idx", len(state["zones"])))
    for prev, b, partners in available_tail_bands(all_specs, drive_by_id, max_existing):
        step = b - prev
        if len(partners) >= min_req:
            existing_partners = [did for did in partners if did in drive_by_id]
            slices = (
                band_slices(existing_partners, drive_by_id, prev, b, state["min_zone_bytes"], _subdivide_span)
                if existing_partners
                else _subdivide_span(prev, step, state["min_zone_bytes"])
            )
            for sub_start, sub_span in slices:
                new_zones.append({"zone_idx": next_idx, "start_byte": sub_start, "span_bytes": sub_span, "member_ids": partners})
                next_idx += 1
        else:
            for did in partners:
                new_tails.append({"drive_id": did, "start_byte": prev, "span_bytes": step, "part_path": None, "part_num": None})
    state["next_zone_idx"] = next_idx
    return new_zones, new_tails


def _widen_existing_zone(
    *,
    z: dict[str, Any],
    new_drive_id: str,
    new_part_path: str,
    new_part_num: int,
    redundancy: str,
    mountpoint: str,
    state_dir: str,
    pool: str,
) -> None:
    """Widen one existing zone from m to m+1 drives (evacuate-rebuild or online grow)."""
    bak = os.path.join(state_dir, f"{pool}-grow-z{z['zone_idx']}.bak")
    if os.path.lexists(bak):
        raise TranscendSysError(f"existing reshape backup {bak}; verify and recover the prior reshape before retrying")
    real_md = os.path.realpath(z["md_path"])
    new_members = list(z["members"]) + [{"drive_id": new_drive_id, "part_path": new_part_path, "part_num": new_part_num}]
    new_parts = [m["part_path"] for m in new_members]
    geom = select_zone_geometry(len(new_parts), redundancy)
    assert geom is not None
    new_level, new_width = geom
    usage = btrfs_usage(mountpoint)
    headroom_ok = usage["used_bytes"] <= int((usage["device_size_bytes"] - z["usable_bytes"]) * 0.90)
    if headroom_ok and btrfs_device_count(mountpoint) >= 2:
        evacuate_btrfs_device(real_md, mountpoint)
        stop_md_zone(z["md_path"])
        real_new = create_md_zone(z["md_path"], new_level, new_parts, use_bitmap=(z["span_bytes"] >= 32 * 1024 * 1024))
        run_cmd(["wipefs", "-a", real_new])
        run_cmd(["btrfs", "device", "add", "-f", real_new, mountpoint])
        z["real_dev"] = real_new
    else:
        if z["raid_level"] == "raid1" and new_level in ("raid5", "raid6"):
            run_cmd(["mdadm", "--grow", real_md, "--level=5"], timeout=operation_timeout_seconds())
            wait_md_idle(real_md)
        run_cmd(["mdadm", "--add", real_md, new_part_path])
        lvl_flag = ["--level=6"] if (z["raid_level"] == "raid1" and new_level == "raid6") else []
        try:
            run_cmd(
                ["mdadm", "--grow", real_md, *lvl_flag, f"--raid-devices={new_width}", f"--backup-file={bak}"],
                timeout=operation_timeout_seconds(),
            )
            wait_md_idle(real_md)
        except TranscendSysError as exc:
            raise TranscendSysError(f"{exc}; preserve any reshape backup at {bak} for recovery") from exc
        if os.path.exists(bak):
            os.unlink(bak)
        devid = btrfs_devid(mountpoint, real_md)
        resize_target = f"{devid}:max" if devid is not None else "max"
        run_cmd(["btrfs", "filesystem", "resize", resize_target, mountpoint])
    z["members"] = new_members
    z["raid_level"] = new_level
    z["raid_devices"] = new_width
    z["usable_bytes"] = compute_zone_usable(z["span_bytes"], new_level, new_width)


def _ensure_tail_partition(
    drive_rec: dict[str, Any],
    start_byte: int,
    span_bytes: int,
    pool: str,
) -> tuple[str, int]:
    """Reuse exact tail partition if present, clearing any unattached overlapping GPT tail slice."""
    assert start_byte >= GPT_HEAD_BYTES and span_bytes > 0, "invalid tail slice"
    end_byte = start_byte + span_bytes
    for part in drive_rec["partitions"]:
        if (part.get("reclaim_failed") and part["start_byte"] < end_byte
                and start_byte < part["start_byte"] + part["span_bytes"]):
            raise TranscendSysError("requested tail overlaps a failed released-slice recovery member")
    for p in list(drive_rec["partitions"]):
        if p["start_byte"] == start_byte and p["span_bytes"] == span_bytes:
            return p["part_path"], int(p["part_num"])
    kept: list[dict[str, Any]] = []
    for p in drive_rec["partitions"]:
        p_end = p["start_byte"] + p["span_bytes"]
        if p["start_byte"] < end_byte and p_end > start_byte:
            assert p.get("zone_idx") is None, f"tail slice overlaps active zone z{p.get('zone_idx')}"
            delete_gpt_partition(drive_rec["path"], int(p["part_num"]))
        else:
            kept.append(p)
    drive_rec["partitions"] = kept
    used_nums = {int(p["part_num"]) for p in drive_rec["partitions"]}
    next_p = next(n for n in range(1, 129) if n not in used_nums)
    partuuid = str(uuid4())
    p_path = append_gpt_partition(
        drive_rec["path"], next_p, start_byte, span_bytes, part_name=f"{pool}_{drive_rec['drive_id']}_p{next_p}", partuuid=partuuid
    )
    drive_rec["partitions"].append(
        {"part_num": next_p, "part_path": p_path, "partuuid": partuuid, "start_byte": start_byte, "span_bytes": span_bytes, "zone_idx": None}
    )
    return p_path, next_p


def cmd_add(
    *,
    pool: str,
    device: str,
    state_dir: str,
    loop_only: bool,
    force_wipe: bool,
) -> dict[str, Any]:
    """Add a new mixed-size drive online, unlock dormant tails, and widen covered zones."""
    validate_pool_name(pool, loop_only)
    real, size_bytes, serial = validate_target_device(
        device, loop_only=loop_only, allow_wipe_signatures=force_wipe
    )
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to add drive")
        for d in state["drives"]:
            same_hw = bool(serial and serial != os.path.basename(real) and d.get("serial") == serial)
            if (d["path"] == real or same_hw) and d.get("status") not in ("removed", "replaced"):
                raise TranscendSysError(f"device {real} is already in pool {pool}")
        verify_add_zones_healthy(pool, state, read_md_state, _active_md_members)
        new_id = _next_drive_id(state["drives"])
        new_limit = GPT_HEAD_BYTES + usable_span(size_bytes)
        covered = [z for z in state["zones"] if z["start_byte"] + z["span_bytes"] <= new_limit]
        unlock_zones, new_tails = _plan_tail_unlocks(state, new_id, new_limit)
        new_slices = [(z["start_byte"], z["span_bytes"]) for z in covered] + [
            (uz["start_byte"], uz["span_bytes"]) for uz in unlock_zones
        ]
        if not new_slices:
            raise TranscendSysError(f"device {real} ({size_bytes} B) cannot cover any zone")
        partuuids = [str(uuid4()) for _ in new_slices]
        new_parts = write_gpt_partitions(real, new_slices, label_prefix=f"{pool}_{new_id}", partuuids=partuuids)
        new_part_recs = [
            {"part_num": idx, "part_path": new_parts[idx - 1], "partuuid": partuuids[idx - 1],
             "start_byte": sb, "span_bytes": sp, "zone_idx": None}
            for idx, (sb, sp) in enumerate(new_slices, start=1)
        ]
        new_drive_rec = {
            "drive_id": new_id, "path": real, "size_bytes": size_bytes,
            "serial": serial, "status": "online", "partitions": new_part_recs,
        }
        drive_by_id = {d["drive_id"]: d for d in state["drives"]}
        drive_by_id[new_id] = new_drive_rec
        state["drives"].append(new_drive_rec)
        for offset_idx, uz in enumerate(unlock_zones):
            part_pos = len(covered) + offset_idx
            new_part_recs[part_pos]["zone_idx"] = uz["zone_idx"]
            members: list[dict[str, Any]] = []
            parts: list[str] = []
            for did in uz["member_ids"]:
                if did == new_id:
                    p_path, p_num = new_parts[part_pos], part_pos + 1
                else:
                    p_path, p_num = _ensure_tail_partition(drive_by_id[did], uz["start_byte"], uz["span_bytes"], pool)
                members.append({"drive_id": did, "part_path": p_path, "part_num": p_num})
                parts.append(p_path)
            geom = select_zone_geometry(len(parts), state["redundancy"])
            assert geom is not None
            lvl, width = geom
            md_path = md_dev_path(pool, uz["zone_idx"])
            real_md = create_md_zone(md_path, lvl, parts, use_bitmap=(uz["span_bytes"] >= 32 * 1024 * 1024))
            run_cmd(["wipefs", "-a", real_md])
            run_cmd(["btrfs", "device", "add", "-f", real_md, mountpoint])
            state["zones"].append(
                {
                    "zone_idx": uz["zone_idx"], "md_path": md_path, "real_dev": real_md,
                    "start_byte": uz["start_byte"], "span_bytes": uz["span_bytes"],
                    "raid_level": lvl, "raid_devices": width,
                    "usable_bytes": compute_zone_usable(uz["span_bytes"], lvl, width), "members": members,
                }
            )
        for c_idx, z in enumerate(covered):
            new_part_recs[c_idx]["zone_idx"] = z["zone_idx"]
            _widen_existing_zone(
                z=z, new_drive_id=new_id, new_part_path=new_parts[c_idx], new_part_num=c_idx + 1,
                redundancy=state["redundancy"], mountpoint=mountpoint, state_dir=state_dir, pool=pool,
            )
        state["unprotected_tails"] = new_tails
        state["zones"] = sorted(state["zones"], key=lambda item: item["zone_idx"])
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def _resolve_zone_parts(pool: str, z: dict[str, Any]) -> list[str]:
    """Resolve members by GPT label or a matching md superblock on a stored path."""
    assert pool and isinstance(z.get("members"), list), "zone members required"
    parts: list[str] = []
    for m in z["members"]:
        if m.get("quarantined_slot"):
            continue
        by_lbl = partlabel_path(f"{pool}_{m['drive_id']}_p{m['part_num']}")
        if by_lbl and os.path.exists(by_lbl):
            m["part_path"] = by_lbl
            parts.append(by_lbl)
            continue
        path = m["part_path"]
        if not os.path.exists(path):
            continue
        # A historical /dev name may now refer to a member of another pool.
        probe = run_cmd(["mdadm", "--examine", "--export", path], check=False)
        names = [line.removeprefix("MD_NAME=").rsplit(":", 1)[-1]
                 for line in probe.stdout.splitlines() if line.startswith("MD_NAME=")]
        if probe.returncode == 0 and names == [f"{pool}_z{z['zone_idx']}"]:
            parts.append(path)
    return parts


def _locate_rebuilt_alias(state, zone, loop_only, warnings):
    try:
        return rebuild_alias.locate(state, zone, _active_md_members, loop_only)
    except rebuild_alias.LoopOnlyError:
        raise
    except (OSError, TranscendSysError) as error:
        warnings.append(f"zone {zone['zone_idx']} name binding deferred: {error}")
        return None


def cmd_assemble(*, pool: str, mountpoint: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Assemble pool mdadm zones strictly by pool identity and mount TranscendRAID pool."""
    validate_pool_name(pool, loop_only)
    with pool_lock(state_dir, pool):
        state = load_state(state_dir, pool)
        pending = state.get("pending_remove") or {}
        run_cmd(["udevadm", "settle", "--timeout=10"])
        # Older saved states can still identify a member by its md superblock.
        # Retain those candidates before rebinding writable maintenance paths.
        parts = [_resolve_zone_parts(pool, zone) for zone in state["zones"]]
        refresh_device_paths(state, loop_only, strict_unlabeled=False)
        devices = []
        renamed = {}
        alias_warnings = []
        for zone, candidates in zip(state["zones"], parts):
            binding = _locate_rebuilt_alias(state, zone, loop_only, alias_warnings)
            if binding:
                renamed[zone["zone_idx"]] = binding
                owned = binding[0] if binding[3] else None
            elif pending.get("zone_idx") == zone["zone_idx"]:
                owned = removal.pending_boot_device(state, zone, candidates, _active_md_members, loop_only)
            elif (state.get("pending_reclaim") or {}).get("zone_idx") == zone["zone_idx"]:
                if state["pending_reclaim"].get("fallback"):
                    owned = reclaim.fallback_boot_device(state, zone, _active_md_members, loop_only)
                else:
                    owned = assemble_owned_zone(pool, zone, reclaim.boot_parts(state, zone), _active_md_members, loop_only)
            else:
                reclaim.replay_quarantine(state, zone, _active_md_members)
                owned = assemble_owned_zone(pool, zone, candidates, _active_md_members, loop_only)
                if owned:
                    reclaim.replay_quarantine(state, zone, _active_md_members)
            if owned:
                devices.append(owned)
        state["btrfs_uuid"] = _scan_and_mount_pool(pool, mountpoint, devices, state.get("btrfs_uuid"))
        state["mountpoint"] = mountpoint
        alias_warnings.extend(rebuild_alias.restore(state, renamed, _active_md_members))
        retired.replay_retired(state)
        save_state(state_dir, pool, state)
    status = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    if alias_warnings:
        status["alias_warnings"] = alias_warnings
    return status


def cmd_scrub(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Run synchronous btrfs scrub across all mounted zones of the pool."""
    validate_pool_name(pool, loop_only)
    state = load_state(state_dir, pool)
    if state.get("pending_reclaim"):
        raise TranscendSysError("pending released-slice recovery; run reprotect first")
    mountpoint = state["mountpoint"]
    if not _is_mounted(mountpoint):
        raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to scrub")
    run_cmd(["btrfs", "scrub", "start", "-B", mountpoint], timeout=21600)
    res = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    res["scrub_status"] = btrfs_scrub_summary(mountpoint)
    return res


def cmd_monitor(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Check pool health and automatically reprotect if degraded and headroom allows."""
    st = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    pending_zone = (st.get("pending_remove") or {}).get("zone_idx") is not None
    receipt = st.get("pending_reclaim") or {}
    fallback_missing = receipt.get("fallback") and any(z["zone_idx"] == receipt["zone_idx"] and
                                                       z["sync_action"] == "missing" for z in st["zones"])
    missing_ok = (not st["missing_zones"]) or (st["missing_zones"] == 1 and (pending_zone or fallback_missing))
    if (st["degraded_zones"] or st.get("pending_reclaim")) and missing_ok and st["mounted"]:
        try:
            # Reprotect returns a fresh cmd_status reading after the repair.
            st = cmd_reprotect(pool=pool, state_dir=state_dir, loop_only=loop_only)
        except removal.PlannedRemovalSync as exc:
            st["action"] = "removal_syncing"
            st["removal_status"] = str(exc)
            return st
        except TranscendSysError as exc:
            st["action"] = "alert_only"
            st["auto_reprotect_error"] = str(exc)
            return st
        if not st["degraded_zones"] and not st["missing_zones"]:
            st["action"] = "auto_reprotected"
            return st
        st["auto_reprotect_error"] = "Pool still has degraded or missing zones after reprotection"
    if st["missing_zones"]:
        st["action"] = "alert_only"
        st["critical_missing_zones"] = st["missing_zones"]
    elif st["degraded_zones"] or st.get("pending_reclaim"):
        st["action"] = "alert_only"
        if not st["mounted"]:
            st["auto_reprotect_error"] = "The degraded pool must be mounted for reprotection"
    else:
        st["action"] = "none"
    return st


def _convert_zones_redundancy(
    *,
    pool: str,
    state: dict[str, Any],
    online: list[DriveSpec],
    target_redundancy: str,
) -> None:
    """Convert existing zones highest-index-first and promote unlocked upper bands."""
    mountpoint = state["mountpoint"]
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    surv_ids = {d.drive_id for d in online}
    new_zones: list[dict[str, Any]] = []
    state["redundancy"] = target_redundancy
    state["unprotected_tails"] = []
    for z in sorted(state["zones"], key=lambda item: item["zone_idx"], reverse=True):
        updated = _reprotect_one_zone(
            z=z, state=state, mountpoint=mountpoint, surviving_ids=surv_ids, drive_by_id=drive_by_id
        )
        if updated is not None:
            new_zones.append(updated)
    state["zones"] = sorted(new_zones, key=lambda item: item["zone_idx"])
    state["unprotected_tails"] = []
    promote_upper_bands(
        pool=pool, state=state, online_drives=online,
        subdivide_span_fn=_subdivide_span, ensure_tail_partition_fn=_ensure_tail_partition,
    )
    state["zones"] = sorted(state["zones"], key=lambda item: item["zone_idx"])


def cmd_set_redundancy(
    *,
    pool: str,
    target_redundancy: str,
    state_dir: str,
    loop_only: bool,
    margin: float = DEFAULT_REBUILD_MARGIN,
) -> dict[str, Any]:
    """Convert pool zones online between SDR and DDR when drives & headroom permit."""
    validate_pool_name(pool, loop_only)
    min_req = min_drives_for_mode(target_redundancy)
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only)
        if state["redundancy"] == target_redundancy:
            return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted to convert redundancy")
        if btrfs_device_count(mountpoint) < 2:
            raise TranscendSysError(f"cannot convert {pool} online: requires >= 2 btrfs zone devices")
        online, _ = _collect_drive_views(state["drives"])
        if len(online) < min_req:
            raise TranscendSysError(f"need >= {min_req} online drives for {target_redundancy}")
        hyp = plan_zones(online, target_redundancy, state["min_zone_bytes"])
        max_z = max((z.usable_bytes for z in hyp.zones), default=0)
        used = btrfs_usage(mountpoint)["used_bytes"]
        if used > int((hyp.protected_usable_bytes - max_z) * margin):
            raise TranscendSysError(f"insufficient headroom for {target_redundancy} conversion")
        _convert_zones_redundancy(pool=pool, state=state, online=online, target_redundancy=target_redundancy)
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def cmd_replace(
    *,
    pool: str,
    old_target: str,
    new_device: str,
    state_dir: str,
    loop_only: bool,
    force_wipe: bool,
) -> dict[str, Any]:
    """Replace an online or failed drive in-place with a >= sized replacement drive."""
    helpers = {
        "pool_lock": pool_lock, "save_state": save_state,
        "load_state": lambda sd, p: _load_operational_state(sd, p, loop_only, allow_removal=True, allow_reclaim=True),
        "reconcile_pending_remove": removal.reconcile_degraded_pending_remove,
        "is_mounted": _is_mounted, "drive_present": _drive_present, "next_drive_id": _next_drive_id,
        "plan_tail_unlocks": _plan_tail_unlocks, "active_md_members": _active_md_members, "read_md_state": read_md_state,
        "widen_existing_zone": _widen_existing_zone, "ensure_tail_partition": _ensure_tail_partition,
        "cmd_status": cmd_status,
    }
    return cmd_replace_impl(
        pool=pool, old_target=old_target, new_device=new_device,
        state_dir=state_dir, loop_only=loop_only, force_wipe=force_wipe, helpers=helpers,
    )
