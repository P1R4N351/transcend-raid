#!/usr/bin/env python3
"""Operational state machine for TranscendRAID pools (init/status/reprotect/add/remove/etc.)."""
from __future__ import annotations

import fcntl
import json
import os
import time
import tempfile
from contextlib import contextmanager, suppress
from uuid import uuid4
from dataclasses import replace
from typing import Any, Callable, Iterator

BTRFS_MKFS_MIN_DEV_BYTES = 114_294_784
# Btrfs refuses to resize a device to less than this (EINVAL). A grown array still below it keeps the size Btrfs
# already uses until a later widening takes it past the floor.
BTRFS_RESIZE_MIN_BYTES = 256 * 1024 * 1024

from transcend_math import (
    DEFAULT_MIN_ZONE_BYTES,
    DEFAULT_REBUILD_MARGIN,
    GPT_HEAD_BYTES,
    MAX_PARTITIONS,
    DriveSpec,
    LossAnalysis,
    PoolPlan,
    can_auto_reprotect,
    compute_zone_usable,
    min_drives_for_mode,
    plan_zones,
    select_zone_geometry,
    split_span,
    usable_span,
)
from transcend_ops_ext import (
    _find_drive_record, available_tail_bands, band_room, band_slices, cmd_replace_impl, plan_upper_bands,
    verify_add_zones_healthy,
)
from transcend_ops_ext import _add_steps, _apply_replace_zones, _record_partitioned, _replacement_record, _resume_replace, dropped_out, leave_zone
from transcend_ops_ext import (array_at, fresh_md_uuid, left_beside, nameless, opened_zone, plan_another_array, plan_tail, record_phase as _phase,
                               registered as _registered)
from transcend_ops_ext import finish, require_names, require_new_disk, slice_of, stop_zone_arrays
import transcend_convert as convert
import transcend_dirty_start as dirty
import transcend_destroy as destroyer
import transcend_given_up as given_up
import transcend_half_removed as half_removed
import transcend_late_drives as late_drives
from transcend_last_write import old_zones, only_with_old, refuse_old_slices, require_left_out, set_aside, stop_arrays_with
import transcend_member_faults as faults
import transcend_old_arrays as old_arrays
import transcend_remove_resume as removal
import transcend_reclaim as reclaim
import transcend_retired as retired
import transcend_service_record as service
import transcend_rebuild_alias as rebuild_alias
import transcend_zone_rebuild as rezone
import transcend_recovery_names as recovery_names
import transcend_drive_ids as drive_ids
import transcend_replace_journal as replacing
import transcend_rebind as rebind
from transcend_rebind import refresh_device_paths
from transcend_relayout import relayout_view
import transcend_relayout_journal as relayout_journal
import transcend_relayout_run as relayout_run
import transcend_quarantine as quarantine
from transcend_assemble import _mounted_fsid, _shared_fsid, assemble_owned_zone, scan_and_mount_pool as _scan_and_mount_pool
from transcend_remove import array_uuid, verify_remove_zone
from transcend_sys import (
    FAILURE,
    LOCK_NOTES,
    LONGEST_NEW_NAME,
    NAMES_ADVICE,
    OTHER_NAMES,
    SETTLE_UDEV,
    DoubtfulDisksError,
    TranscendSysError,
    with_damage_hint,
    append_gpt_partition,
    block_size_bytes,
    btrfs_device_list,
    btrfs_devid,
    btrfs_device_count,
    btrfs_scrub_summary,
    btrfs_usage,
    create_md_zone,
    delete_gpt_partition,
    gpt_partuuids,
    has_failed,
    inactive_arrays_holding,
    is_strange,
    lasting_name,
    lives_without,
    md_dev_path,
    md_member_role,
    mounted_at,
    own_label,
    part_path,
    partlabel_path,
    read_md_state,
    release_stale_suspend,
    remove_kernel_partition,
    run_cmd,
    running_arrays_holding,
    same_name,
    stop_md_zone,
    stop_unused_arrays,
    validate_pool_name,
    validate_target_device,
    wait_md_idle,
    wake_array,
    evacuate_btrfs_device,
    operation_timeout_seconds,
    write_gpt_partitions,
)

DEFAULT_STATE_DIR = "/var/lib/transcendraid"
STATE_SCHEMA = "transcendraid.pool/v1"
MAX_ZONES = 256
STATUS_LOOKS = 10  # how often status looks, a second apart, at a pool whose saved state a command is changing


@contextmanager
def pool_lock(state_dir: str, pool: str, wait: bool = True) -> Iterator[bool]:
    """Acquire exclusive flock guard for a pool state transition. Without wait it is False when another command has the guard."""
    assert state_dir and pool, "state_dir and pool must be non-empty"
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, f"{pool}.lock")
    with open(lock_path, "w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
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
                            allow_reclaim: bool = False, allow_reprotect: bool = False,
                            read_only: bool = False, allow_replace: bool = False, allow_add: bool = False,
                            allow_relayout: bool = False, allow_conversion: bool = False, converting: bool = False) -> dict[str, Any]:
    """Load pool state and refresh partition/member paths from current GPT labels. `converting` is set-redundancy itself:
    it goes on with a pending conversion, with the zone rebuild that belongs to it, and with zones it was opening."""
    state = load_state(state_dir, pool)
    if state.get(convert.KEY) and not (allow_conversion or converting):
        raise TranscendSysError(convert.refusal(state))
    if state.get(rezone.KEY) and not (allow_reprotect or (converting and state.get(convert.KEY))):
        raise TranscendSysError(rezone.REFUSAL)
    journal = replacing.pending(state)
    if journal and not {"replace": allow_replace, "add": allow_add}[replacing.kind(journal)]:
        raise TranscendSysError(replacing.refusal(state))
    if state.get(relayout_journal.KEY) and not (allow_relayout or (converting and relayout_journal.opens_only(state))):
        raise TranscendSysError(relayout_journal.refusal(state))
    if state.get("pending_reclaim") and not allow_reclaim:
        raise TranscendSysError(reclaim.refusal(state))
    if state.get("pending_remove") and not allow_removal:
        raise TranscendSysError(f"pending drive removal {state['pending_remove']}; resolve it before modifying {pool}")
    # A pending replace's partitions join zones step by step; until it ends they are not free tails.
    if not state.get("pending_remove") and journal is None:
        removal.account_free_partitions(state)
    if not state.get("pending_remove") and not state.get("pending_reclaim"):
        replacing.account_unpartitioned_ends(state, journal)
    if not read_only and any(p.get("recovery_name") for d in state.get("drives", []) for p in d.get("partitions", [])):
        for zone in state["zones"]:
            error = recovery_names.completed_identity_error(state, zone, read_md_state(zone["md_path"]))
            if error:
                raise TranscendSysError(f"zone {zone['zone_idx']}: {rebuild_alias.strange_array(replacing.with_joining(state, zone)) or error}")
    refresh_device_paths(state, loop_only, strict_unlabeled=False)
    if not read_only:
        rebuild_alias.stop_deserted(pool)
        # A zone whose remove or repair was cut off can be without an array of its own, and after a restart the old half of a mirror can run under its name.
        rebuild_alias.free_names(state, [zone["md_path"] for zone in state["zones"] if rebuild_alias._owner_journal(state, zone)])
        given_up.keep_out(state, loop_only)
    for zone in [] if read_only else state["zones"]:
        if why := _array_trouble(state, zone):
            raise TranscendSysError(f"zone {zone['zone_idx']}{why}")
    if journal and not read_only and _is_mounted(state["mountpoint"]) and (others := nameless(state)):
        raise TranscendSysError(f"Btrfs uses {' and '.join(others)}, but no zone's name leads there. {NAMES_ADVICE}")
    return state


def _array_trouble(state: dict[str, Any], zone: dict[str, Any]) -> str | None:
    """Why no command may change the pool because of this zone's array: it has failed, or the zone's name leads to one that is not the pool's. What a zone has that
    a pending command has emptied is stopped and built again. After a restart that can be an array of nothing but slices of drives which it has lost."""
    strange, failed = rebuild_alias.strange_array(replacing.with_joining(state, zone)), has_failed(zone["md_path"])
    if (strange or failed) and _emptied(state, zone):
        failed, beside = False, [{"part_path": path} for path in left_beside(state, zone["zone_idx"])]
        strange = strange and rebuild_alias.strange_array(dict(zone, members=beside))
    if strange and not rebuild_alias._owner_journal(state, zone):
        return f": {strange}"
    return f" has failed: {FAILURE}" if failed else None


def _emptied(state: dict[str, Any], zone: dict[str, Any]) -> bool:
    """Whether a pending command has emptied this zone, and Btrfs does not use its new array yet. In the middle of a replace or an add the journal says so. Of their first
    step and their last one, and of a remove or a repair, only Btrfs can tell. When it lacks a device, it cannot: that can be this zone."""
    idx, mountpoint = zone["zone_idx"], state["mountpoint"]
    if idx == replacing.emptied_zone(state):
        return True
    at_work = idx in replacing.rebuilt_zones(state, "decided", "wiped") or rebuild_alias._owner_journal(state, zone)
    try:
        return bool(at_work) and _is_mounted(mountpoint) and not _registered(mountpoint, zone["md_path"]) and not nameless(state)
    except TranscendSysError:
        return False


def save_state(state_dir: str, pool: str, state: dict[str, Any]) -> None:
    """Atomically persist pool state JSON via temp file + fsync + os.replace."""
    assert state.get("schema") == STATE_SCHEMA, "refusing to persist invalid state schema"
    _save_file(state_dir, pool, state_file_path(state_dir, pool), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _save_file(state_dir: str, pool: str, dest: str, encoded: str) -> None:
    """Save a file of the pool, so that a power failure leaves the old content or the new one."""
    os.makedirs(state_dir, exist_ok=True)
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
        paths = write_gpt_partitions(d.path, slices, label_prefix=f"{pool}_{d.drive_id}", seen=(d.size_bytes, d.serial), partuuids=partuuids)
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


def _init_drives(pool: str, devices: list[str], *, state_dir: str, loop_only: bool, force_wipe: bool) -> list[DriveSpec]:
    """Free the disks for a new pool from their old arrays, check them, and give each an ID."""
    if force_wipe:
        old_arrays.release(devices, loop_only=loop_only, state_dir=state_dir)
    disks: dict[str, tuple[int, str]] = {}
    for dev in devices:
        real, size_b, serial = validate_target_device(dev, loop_only=loop_only, allow_wipe_signatures=force_wipe)
        if real in disks:
            raise TranscendSysError(f"duplicate target device: {real}")
        disks[real] = (size_b, serial)
    ids = drive_ids.for_new_pool(pool, list(disks), rebind._partition_inventory())
    return [DriveSpec(drive_id=did, path=real, size_bytes=size_b, serial=serial) for did, (real, (size_b, serial)) in zip(ids, disks.items())]


def _create_zones(pool: str, plan: Any, drive_recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the arrays of a new pool, and return the records of its zones."""
    zone_recs: list[dict[str, Any]] = []
    for z in plan.zones:
        members: list[dict[str, Any]] = []
        for did in z.member_ids:
            p_path, p_num = _part_for_zone(drive_recs, did, z.zone_idx)
            members.append({"drive_id": did, "part_path": p_path, "part_num": p_num})
        md_path, parts = md_dev_path(pool, z.zone_idx), [m["part_path"] for m in members]
        require_names({"pool": pool, "drives": drive_recs})
        zone_recs.append(
            {
                "zone_idx": z.zone_idx, "md_path": md_path,
                "real_dev": create_md_zone(md_path, z.raid_level, parts, use_bitmap=(z.span_bytes >= 32 * 1024 * 1024)),
                "start_byte": z.start_byte, "span_bytes": z.span_bytes,
                "raid_level": z.raid_level, "raid_devices": z.raid_devices,
                "usable_bytes": z.usable_bytes, "members": members,
            }
        )
    return zone_recs


def _create_filesystem(pool: str, mountpoint: str, btrfs_devs: list[str]) -> str:
    """One Btrfs filesystem on the arrays of a new pool, mounted. Returns its UUID."""
    run_cmd(["mkfs.btrfs", "-f", "-L", pool, "-d", "single", "-m", "dup", *btrfs_devs], timeout=operation_timeout_seconds())
    # The new filesystem's UUID, read back from every array it spans. Recovery at the next boot compares
    # displaced arrays with it before the pool is mounted, so it is saved from the start.
    fsid = _shared_fsid(pool, btrfs_devs, None)
    os.makedirs(mountpoint, exist_ok=True)
    run_cmd(["mount", f"UUID={fsid}", mountpoint], timeout=operation_timeout_seconds())  # another filesystem may have the same label
    return fsid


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
    if len(pool) > LONGEST_NEW_NAME:
        raise TranscendSysError(f"the name {pool} is too long: with more than {LONGEST_NEW_NAME} characters, the names of the pool's partitions and arrays would not fit")
    min_req = min_drives_for_mode(redundancy)
    if len(devices) < min_req:
        raise TranscendSysError(f"{redundancy.upper()} pool requires >= {min_req} devices (got {len(devices)})")
    if os.path.exists(state_file_path(state_dir, pool)):
        raise TranscendSysError(f"pool state already exists for {pool}")
    specs = _init_drives(pool, devices, state_dir=state_dir, loop_only=loop_only, force_wipe=force_wipe)
    plan = _validate_init_layout(specs, redundancy, min_zone_bytes)
    rebuild_alias.require_free_names([md_dev_path(pool, z.zone_idx) for z in plan.zones], [spec.path for spec in specs])
    with pool_lock(state_dir, pool):
        _, drive_recs, extra = _partition_init_drives(pool, specs, plan)
        try:
            zone_recs = _create_zones(pool, plan, drive_recs)
            fsid = _create_filesystem(pool, mountpoint, [z["real_dev"] for z in zone_recs])
        except BaseException:
            # No saved pool knows these arrays: the next init on these disks would be refused as long as they run.
            stop_unused_arrays([part["part_path"] for drive in drive_recs for part in drive["partitions"]])
            raise
        state = {
            "schema": STATE_SCHEMA, "pool": pool, "mountpoint": mountpoint,
            "redundancy": redundancy, "min_zone_bytes": min_zone_bytes,
            "next_zone_idx": len(zone_recs), "next_drive_num": int(specs[-1].drive_id[1:]) + 1, "drives": drive_recs,
            "zones": zone_recs, "unprotected_tails": extra["unprotected_tails"], "btrfs_uuid": fsid,
        }
        save_state(state_dir, pool, state)
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def _is_mounted(mountpoint: str) -> bool:
    """Return True if mountpoint is currently mounted."""
    assert mountpoint, "mountpoint must be non-empty"
    return mounted_at(mountpoint) is not None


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


def _zone_md_state(zone: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """An inactive array under the zone's name, such as one a boot made of old metadata, serves no data: the zone
    counts as missing rather than as unreadable, so that status and monitor still report and repair the pool. It is missing
    as well while its name leads to an array of something else, or its array runs under another name; identity_error says so."""
    error = rebuild_alias.name_error(state, zone)
    if error or rezone._parked(zone["md_path"]):
        return {"present": False, "real_dev": os.path.realpath(zone["md_path"]), "degraded": -1, "raid_disks": 0, "level": "",
                "sync_action": "missing", **({"identity_error": error} if error else {})}
    return read_md_state(zone["md_path"])


def _collect_zone_views(zones: list[dict[str, Any]], state=None) -> tuple[list[dict[str, Any]], int, int]:
    """Inspect live mdadm health across zones and return views + degraded/missing counts."""
    assert isinstance(zones, list), "zones must be a list"
    zone_views: list[dict[str, Any]] = []
    degraded_count = 0
    missing_zones = 0
    for z in zones:
        st = _zone_md_state(z, state or {})
        error = st.get("identity_error") or (recovery_names.completed_identity_error(state, z, st) if state else None)
        if error:
            st = dict(st, present=False, degraded=-1, sync_action="missing")
        if not st["present"]:
            missing_zones += 1
        elif st["degraded"] > 0:
            degraded_count += 1
        zone_views.append(
            {
                **({"identity_error": error} if error else {"failure": FAILURE} if st["present"] and has_failed(st["real_dev"]) else {}),
                "zone_idx": z["zone_idx"], "md_path": z["md_path"], "real_dev": st["real_dev"],
                "raid_level": z["raid_level"], "raid_devices": z["raid_devices"],
                "usable_bytes": z["usable_bytes"], "degraded": st["degraded"],
                "sync_action": st.get("sync_action", "missing"), "members": [m["drive_id"] for m in z["members"]],
            }
        )
    return zone_views, degraded_count, missing_zones


def _zones_for_status(state: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    """_collect_zone_views, but a zone that a command has emptied has not failed with its new array: it holds nothing, and the command or a repair builds it again."""
    found = _collect_zone_views(state["zones"], state)
    for zone, view in zip(state["zones"], found[0]):
        if "failure" in view and _emptied(state, zone):
            del view["failure"]
    return found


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


def _note_drives(state: dict[str, Any], zone_views: list[dict[str, Any]], drive_views: list[dict[str, Any]], mounted: bool) -> None:
    """Say under a drive what its status alone does not tell: which disk only looks like it (look_alike), and that the mounted pool runs without a
    drive that is attached (left_out). An unfinished operation has to be finished first: until then left_out stays empty. An array of which mdadm
    names no member could not be asked."""
    rebind.name_look_alikes(state, drive_views)
    asked = mounted and not any(name.startswith("pending_") and value for name, value in state.items())
    active = {view["zone_idx"]: _active_md_members(view["real_dev"]) for view in zone_views if asked and view["degraded"] > 0}
    for drive, view in zip(state["drives"], drive_views):
        did, path = drive["drive_id"], drive["path"]
        slices = {zone["zone_idx"]: m for zone in state["zones"] for m in zone["members"] if m["drive_id"] == did}
        idle = all(active.get(idx) and os.path.realpath(m["part_path"]) not in active[idx] for idx, m in slices.items())
        out = view["status"] == "online" and slices or view["status"] == "failed" and _drive_present(path)
        view["left_out"] = _left_out(state, did, path) if asked and idle and out else None


def _left_out(state: dict[str, Any], did: str, path: str) -> str:
    """What status says under a drive that the pool runs without, although it is attached."""
    needed = old_arrays.why_needed(state, did)
    way = f"Do not wipe its disk: {needed}" if needed else (
        f"If the disk is sound, replace --old {did} --new {lasting_name(path)} --force-wipe wipes it and writes everything to it again. "
        "What was written only to this disk is lost then")
    return f"The pool runs without this drive, although it is attached: it was away while the pool was used, or md has put it out after errors. {way}."


def _quarantined_slices(state):
    return [dict(drive_id=d["drive_id"], **{key: p[key] for key in ("part_num", "part_path", "start_byte", "span_bytes")},
                 **({"reason": p["md_failure"]["reason"]} if p.get("md_failure") else {}))
            for d in state["drives"] if d.get("status") not in ("removed", "replaced")
            for p in d["partitions"] if p.get("reclaim_failed")]


def _bound_by_zones(state, surviving_ids, loss, blocked, emptied):
    """The projection plans new zones on these drives. The pool goes on with the zones that it has, and they can hold less: drives can have free ends that no zone uses. Zones that lose a
    member, and those in `emptied`, are built again one after the other, those that have too few drives left are given up at the end, and the others have to hold all data meanwhile."""
    total, rows = 0, []
    for zone in state["zones"]:
        width, size = sum(m["drive_id"] in surviving_ids and (m["drive_id"], m["part_num"]) not in blocked for m in zone["members"]), zone["usable_bytes"]
        if width < len(zone["members"]) or zone["zone_idx"] in emptied:
            geometry = select_zone_geometry(width, state["redundancy"])
            size = compute_zone_usable(zone["span_bytes"], *geometry) if geometry else 0
            rows.append((zone, size))
        total += size
    rows.sort(key=lambda row: (not row[1], -row[0]["zone_idx"]))
    room = convert.room(state, rows) if rows else total
    return replace(loss, post_reprotect_usable_bytes=min(loss.post_reprotect_usable_bytes, total), safe_reprotect_ceiling_bytes=min(loss.safe_reprotect_ceiling_bytes, room))


def _kept_without(state: dict[str, Any], zone_views: list[dict[str, Any]], ids: list[str], mounted: bool) -> dict[str, bool]:
    """For each drive, whether the pool keeps all its data when it loses the drive now. That is for md to say: each zone that holds data has to keep enough of the
    members that are in service."""
    parts = {d["drive_id"]: {os.path.basename(os.path.realpath(p["part_path"])) for p in d["partitions"]} for d in state["drives"]}
    empty = state[rezone.KEY]["zone_idx"] if rezone.holds_no_data(state, mounted) else None
    kept = dict.fromkeys(ids, True)
    for zone, view in zip(state["zones"], zone_views):
        if zone["zone_idx"] == empty or _emptied(state, zone):
            continue
        found = lives_without(view["real_dev"], [parts[did] for did in ids]) if view["degraded"] >= 0 else [False] * len(ids)
        kept = {did: kept[did] and lives for did, lives in zip(ids, found)}
    return kept


def _if_lost(state: dict[str, Any], views: list[dict[str, Any]], kept: dict[str, bool], drives: list[DriveSpec], used_bytes: int) -> list[dict[str, Any]]:
    """For each attached drive, what its loss would mean for the pool as it is now, and whether the other drives have the room to protect all data again then."""
    blocked = {(p["drive_id"], p["part_num"]) for p in _quarantined_slices(state)} | faults.excluded(state)
    plans, degraded = {}, {view["zone_idx"] for view in views if view["degraded"]}
    for loss in plan_zones(drives, state["redundancy"], state["min_zone_bytes"]).single_loss if drives else ():
        plans[loss.dropped_ids[0]] = _bound_by_zones(state, set(kept).difference(loss.dropped_ids), loss, blocked, degraded)
    rows = []
    for did, lives in kept.items():
        plan = plans.get(did) if lives else None
        rows.append({"if_lost": [did], "survives_degraded": lives, "can_auto_reprotect": bool(plan and can_auto_reprotect(used_bytes, plan)),
                     "post_reprotect_usable_bytes": plan.post_reprotect_usable_bytes if plan else 0})
    return rows


def _pool_operation_active(state_dir: str, pool: str) -> bool | None:
    """Observe the existing writer lock without creating a lock file or waiting."""
    try:
        with open(os.path.join(state_dir, f"{pool}.lock"), "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


def _partial_clear_advice(state, pending):
    """Identify a failed slot even when the evacuated array has only a numeric MD name."""
    import transcend_partial_clear

    if pending.get("phase") != "clear" or not pending.get("uuid"):
        return ""
    zone = next((z for z in state["zones"] if z["zone_idx"] == pending["zone_idx"]), None)
    if zone is None:
        return "Inspect the missing zone in the saved removal journal before resuming."
    try:
        _, holder = transcend_partial_clear.inspect(state, zone, pending, _active_md_members)
    except (OSError, TranscendSysError) as exc:
        return f"Cannot verify the pending removal zone ({exc}). Inspect its members before resuming."
    if not isinstance(holder, transcend_partial_clear.KickedMemberFault):
        return ""
    failed = [m["drive_id"] for m in zone["members"] if os.path.realpath(m["part_path"]) in holder.faulty_paths]
    return f"MD reports a failed slot on {', '.join(failed)}. Run reprotect --pool {state['pool']} to finish recovery."


def _evacuation_advice(state, pending):
    """Disambiguate a removed Btrfs owner from a registered device that is missing."""
    if pending.get("phase") != "evacuate" or not pending.get("fsid") or "remaining" not in pending:
        return ""
    zone = next((z for z in state["zones"] if z["zone_idx"] == pending["zone_idx"]), None)
    if zone is None:
        return "Inspect the missing zone in the saved removal journal before resuming."
    try:
        registered = removal._membership(state, zone, pending)
    except (OSError, TranscendSysError) as exc:
        return f"Cannot verify the mounted Btrfs device roster ({exc}). Restore or identify the missing device before resuming."
    if registered:
        return "The unavailable zone is still registered in the mounted Btrfs filesystem. Restore that array before resuming."
    return ""


def _removal_advice(state, zones, drives, mounted):
    pending = state["pending_remove"]
    stopped = {z["zone_idx"] for z in zones if z["sync_action"] == "missing"}
    if stopped - {pending.get("zone_idx")}:
        return "Inspect the other missing arrays before resuming this removal."
    if mounted and stopped:
        advice = _evacuation_advice(state, pending)
        if advice:
            return advice
    lost = [d["drive_id"] for d in drives if d["status"] in ("failed", "missing")]
    message = "" if mounted else "Assemble and mount the pool first. "
    if lost:
        message += f"Unavailable drives: {', '.join(lost)}. "
    if lost or pending.get("recovery_uuid"):
        return message + f"Run reprotect --pool {state['pool']} to finish recovery."
    if mounted and stopped:
        advice = _partial_clear_advice(state, pending)
        if advice:
            return advice
    return message + f"Resume with remove --pool {state['pool']} --device {pending['drive_id']}."


def _removal_report(running, state, zones, drives, mounted):
    """Explain an outstanding checkpoint using the same snapshot as status."""
    pending = state.get("pending_remove")
    if not pending:
        return {}
    way_on = _removal_advice(state, zones, drives, mounted) if running is False else LOCK_NOTES[running]
    return {"removal_status": f"Removal of {pending['drive_id']} is pending. {way_on}", "removal_in_progress": running}


def _emptied_zones(state):
    """The zones that a remove, a replace or an add has emptied and not given back to Btrfs yet, by its journal. They hold no pool
    data, so nothing is lost while such an array is gone or is being built. The recovery of a removal that lost a drive leaves the
    phase as it was, also once its own array is in use, so then the phase proves nothing."""
    removed = state.get("pending_remove") or {}
    emptied = removed.get("phase") in ("clear", "rebuild") and not removed.get("recovery_uuid")
    return {removed["zone_idx"] if emptied else None, replacing.emptied_zone(state)} - {None}


def _pool_state(state, zones, degraded, missing, mounted):
    """CRITICAL while a zone that holds data is missing or has failed; one that a command has emptied and is building again holds none."""
    emptied = [z for z in zones if z["zone_idx"] in _emptied_zones(state)]
    missing -= sum(z["sync_action"] == "missing" for z in emptied)
    degraded -= sum(z["degraded"] > 0 for z in emptied)
    if missing > rezone.missing_without_data(state, zones, mounted) or any("failure" in z for z in zones if z not in emptied):
        return "CRITICAL"
    if degraded > 0:
        return "DEGRADED"
    return "RECOVERING" if state.get("pending_reclaim") or state.get(rezone.KEY) else "PROTECTED"


def _relayout_report(state: dict[str, Any], pool_state: str, running: bool | None = False) -> dict[str, Any]:
    """The splits planned for a protected pool with no split or conversion pending, and the status of a pending split."""
    pending = state.get(relayout_journal.KEY) or state.get(convert.KEY)
    view = relayout_view(state) if pool_state == "PROTECTED" and not pending else None
    return {"relayout": view, **relayout_journal.report(state, running)}


def _state_for_status(state_dir: str, pool: str, loop_only: bool) -> tuple[bool | None, dict[str, Any]]:
    """Whether a command works on the pool, and the saved state. The lock comes first: a command that ended between the two reads would
    otherwise seem to have stopped halfway. While a command changes a partition table, the table and the saved state differ for a moment:
    then look again."""
    for look in range(1, STATUS_LOOKS + 1):
        running = _pool_operation_active(state_dir, pool)
        try:
            return running, _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True, allow_reprotect=True,
                                                    read_only=True, allow_replace=True, allow_add=True, allow_relayout=True, allow_conversion=True)
        except TranscendSysError:
            if look == STATUS_LOOKS or True not in (running, _pool_operation_active(state_dir, pool)):
                raise
        time.sleep(1)
    raise AssertionError("the last look returns or raises")


def cmd_status(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Inspect live TranscendRAID capacity, zone health, and survivability."""
    validate_pool_name(pool, loop_only)
    running, state = _state_for_status(state_dir, pool, loop_only)
    mounted = _is_mounted(state["mountpoint"])
    usage = btrfs_usage(state["mountpoint"]) if mounted else {"device_size_bytes": 0, "used_bytes": 0, "free_est_bytes": 0}
    zone_views, degraded_count, missing_zones = _zones_for_status(state)
    online_drives, drive_views = _collect_drive_views(state["drives"])
    _note_drives(state, zone_views, drive_views, mounted)
    pool_state = _pool_state(state, zone_views, degraded_count, missing_zones, mounted)
    quarantined = _quarantined_slices(state)
    return {
        "pool": pool, "state": pool_state, "pending_remove": state.get("pending_remove"), "redundancy": state["redundancy"],
        **_removal_report(running, state, zone_views, drive_views, mounted), **replacing.report(state, running),
        "pending_reclaim": state.get("pending_reclaim"), "pending_reprotect": state.get(rezone.KEY),
        "mountpoint": state["mountpoint"], "mounted": mounted,
        "raw_bytes": sum(d["size_bytes"] for d in state["drives"] if d.get("status") not in ("removed", "replaced")),
        "protected_usable_bytes": sum(z["usable_bytes"] for z in state["zones"]),
        "btrfs_device_size_bytes": usage["device_size_bytes"], "used_bytes": usage["used_bytes"],
        "free_est_bytes": usage["free_est_bytes"],
        "unprotected_tail_bytes": sum(t["span_bytes"] for t in state["unprotected_tails"]),
        "degraded_zones": degraded_count, "missing_zones": missing_zones, "failed_zones": sum("failure" in z for z in zone_views),
        "drives": drive_views, "zones": zone_views, "unprotected_tails": state["unprotected_tails"],
        "survivability": _if_lost(state, zone_views, _kept_without(state, zone_views, [d.drive_id for d in online_drives], mounted), online_drives, usage["used_bytes"]),
        "quarantined_slices": quarantined, "quarantined_bytes": sum(p["span_bytes"] for p in quarantined),
        "md_failed_slices": faults.report(state), "scrub_due": state.get("scrub_due") or [],
        **_relayout_report(state, pool_state, running), **convert.report(state, running),
    }


def _array_uuid_or_none(device: str) -> str | None:
    """The array's MD UUID for a failure record; a record without it is still kept."""
    try:
        return array_uuid("--detail", device)
    except TranscendSysError:
        return None


def _record_member_faults(state, zones, save) -> None:
    """Record md's verdict on the members of these zones before a repair can erase it, and save it. A roster
    that cannot be read stops the repair: going on could take back a slice md failed."""
    changed = False
    for z in zones:
        live = read_md_state(z["md_path"])
        if live["present"]:
            keys = faults.faulty_members(z, live["real_dev"])
            if keys:
                uuid = _array_uuid_or_none(live["real_dev"])
                changed = faults.record_failures(state, z, keys, "md_faulty", uuid) or changed
    if changed:
        save()


def _check_shrink_headroom(
    *, pool: str, state: dict[str, Any], surviving_ids: set[str], mountpoint: str, margin: float, emptied: Any = ()
) -> None:
    """Verify surviving drives meet min_drives and rolling evacuation headroom. Zones that lose a drive are emptied, and so are those in `emptied`."""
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
    blocked = faults.excluded(state)
    loss_view = _bound_by_zones(state, surviving_ids, loss_view, blocked, emptied)
    used = btrfs_usage(mountpoint)["used_bytes"]
    if not can_auto_reprotect(used, loss_view, margin=margin):
        raise TranscendSysError(
            f"insufficient evacuation headroom in {pool}: used={used} ceiling={int(loss_view.safe_reprotect_ceiling_bytes * margin)}"
        )


def _surviving_ids_and_degraded(state: dict[str, Any], emptied: int | None = None) -> tuple[set[str], set[int]]:
    """Identify healthy surviving drive IDs (excluding missing/faulty) and affected zone indices. The zone that a command has emptied says nothing about its drives."""
    assert isinstance(state.get("drives"), list) and isinstance(state.get("zones"), list), "corrupt pool state"
    present_ids: set[str] = set()
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    for d in state["drives"]:
        if d.get("status") in ("removed", "replaced"):
            continue
        if rezone.attached(state, d, _drive_present):
            present_ids.add(d["drive_id"])
        else:
            d["status"] = "removed"
    zone_active: dict[int, tuple[bool, int, set[str]]] = {}
    for z in state["zones"]:
        st = _zone_md_state(z, state)
        act = _active_md_members(z["md_path"]) if st["present"] else set()
        zone_active[z["zone_idx"]] = (st["present"], st["degraded"], act)
    # Exclude physically attached drives whose partitions were all kicked faulty from active md zones
    surviving_ids: set[str] = set(present_ids)
    for did in list(present_ids):
        dzs = [z for z in state["zones"] if z["zone_idx"] != emptied and any(m["drive_id"] == did for m in z["members"])]
        if not dzs and drive_by_id[did].get("status") == "failed":
            surviving_ids.discard(did)
            continue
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
    } | faults.pending_zones(state)
    state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] in surviving_ids]
    return surviving_ids, degraded_idxs


def _zone_drops_out(state: dict[str, Any], idx: int, surviving_ids: set[str]) -> bool:
    """True when fewer surviving members remain than the pool redundancy requires."""
    zone = next((z for z in state["zones"] if z["zone_idx"] == idx), None)
    if zone is None:
        return False
    usable = sum(1 for m in zone["members"] if m["drive_id"] in surviving_ids)
    return select_zone_geometry(usable, state["redundancy"]) is None


def _apply_reprotect_zones(
    *, state: dict[str, Any], surviving_ids: set[str], target_idxs: set[int], mountpoint: str, save, check_headroom
) -> None:
    """Reprotect target_idxs onto surviving_ids, rebuilding zones before dropping-out zones and highest-index-first."""
    refused = []
    for idx in sorted(target_idxs, key=lambda z_idx: (_zone_drops_out(state, z_idx, surviving_ids), -z_idx)):
        zone = next((z for z in state["zones"] if z["zone_idx"] == idx), None)
        if zone is None:
            continue
        try:
            if btrfs_device_count(mountpoint) < 2:
                raise TranscendSysError(f"cannot evacuate zone z{idx}: btrfs pool has < 2 devices")
            rezone.begin(state, zone, surviving_ids, _active_md_members, save)
        except TranscendSysError as error:
            # Nothing of this zone has changed and no journal exists: the other zones can still be repaired.
            refused.append(f"z{idx}: {error}")
            continue
        try:
            rezone.finish(state, _drive_present, _active_md_members, save, check_headroom)
        except TranscendSysError as error:
            if not refused:
                raise
            raise TranscendSysError(f"{error}; zones left degraded: " + "; ".join(refused)) from error
    if refused:
        raise TranscendSysError("zones left degraded: " + "; ".join(refused))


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
        state = _load_operational_state(state_dir, pool, loop_only, allow_removal=True, allow_reclaim=True,
                                        allow_reprotect=True, allow_relayout=True, allow_conversion=True)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to reprotect")
        # Every save of this command goes through the journal saver: a status that was only derived from what
        # is attached now stays out of the file until no zone lists the drive any more.
        save_zone = rezone.journal_saver(state, lambda: save_state(state_dir, pool, state))
        save = save_zone.plain
        def survivors():
            return save_zone.observe(_surviving_ids_and_degraded)
        def headroom():
            ids, idxs = survivors()
            _check_shrink_headroom(pool=pool, state=state, surviving_ids=ids, mountpoint=mountpoint, margin=margin, emptied=idxs)
        if state.get(rezone.KEY):
            rezone.finish(state, _drive_present, _active_md_members, save_zone, headroom, resumed=True)
        if state.get(relayout_journal.KEY):
            # Drives that are gone, or that md has put out of every zone, are marked first: a split is not finished
            # onto them.
            survivors()
            relayout_run.settle(state, _relayout_helpers(), save)
        if state.get("pending_reclaim"):
            reclaim.finish(state, _active_md_members, save, headroom)
        if state.get("pending_remove"):
            try:
                removal.reconcile_degraded_pending_remove(state, _drive_present, _active_md_members, save)
            except removal.NotRebuilt as error:
                left = save_zone.observe(lambda state: _surviving_ids_and_degraded(state, state["pending_remove"]["zone_idx"]))[0]
                rezone.take_over(state, left, _drive_present, save, error)
                rezone.finish(state, _drive_present, _active_md_members, save_zone, headroom, resumed=True)
        surviving_ids, degraded_idxs = survivors()
        degraded = [z for z in state["zones"] if z["zone_idx"] in degraded_idxs]
        # md's verdict on each member is saved before reclaim or a rebuild can erase it.
        _record_member_faults(state, degraded, save_zone)
        for zone in degraded:
            if reclaim.prepare(state, zone, surviving_ids, _active_md_members, save):
                reclaim.finish(state, _active_md_members, save, headroom)
        if degraded:
            surviving_ids, degraded_idxs = survivors()
        if degraded_idxs:
            _check_shrink_headroom(pool=pool, state=state, surviving_ids=surviving_ids, mountpoint=mountpoint, margin=margin, emptied=degraded_idxs)
            _apply_reprotect_zones(state=state, surviving_ids=surviving_ids, target_idxs=degraded_idxs,
                                   mountpoint=mountpoint, save=save_zone, check_headroom=headroom)
        if faults.finalize(state) or degraded or save_zone.gone():
            # A status derived during this run becomes durable only for a drive that no zone lists any more.
            save()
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
    # The interrupted zone still has its array under its name until the evacuation has ended.
    rebuild_alias.require_own_names(state, [z for z in affected if z["zone_idx"] != interrupted or pending.get("phase") == "evacuate"])
    # Complete the interrupted transaction before considering a different zone. A zone that goes on without the drive is emptied into the others and built again, so it comes
    # before those that have too few drives then and are given up: they can be all that the pool has besides.
    ordered = sorted(affected, key=lambda z: (z["zone_idx"] != interrupted, _zone_drops_out(state, z["zone_idx"], surviving_ids), -z["zone_idx"]))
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
        recovery_names.advance_removal(state, zone, updated, state["pending_remove"])
        removal.remember_released_slice(state, zone, state["pending_remove"])
        state["zones"] = [z for z in state["zones"] if z["zone_idx"] != idx]
        if updated is not None:
            state["zones"].append(updated)
            state["zones"].sort(key=lambda z: z["zone_idx"])
        state["pending_remove"] = {"drive_id": rem_id, "zone_idx": None}
        save()


def _next_drive_id(state: dict[str, Any]) -> str:
    """Allocate a fresh d<N> that no drive, pending replace or attached partition label uses. The caller saves the
    state before any label carries it."""
    return drive_ids.allocate(state, rebind._partition_inventory())


def _subdivide_span(start: int, span: int, min_zone_bytes: int, max_pieces: int | None = None) -> list[tuple[int, int]]:
    """Split a newly partnered upper capacity span into bounded sub-zones, cut where standard drive sizes end. With
    max_pieces, into no more sub-zones than that: the partitions its drives have left."""
    if span < 2 * min_zone_bytes:
        return [(start, span)]
    return split_span(start, span, min_zone_bytes, min(8, span // min_zone_bytes), max_pieces=max_pieces)


def _plan_tail_unlocks(
    state: dict[str, Any],
    new_drive_id: str,
    new_limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute newly partnered upper zones reusing unattached GPT slices when aligned. A band is cut into no more
    zones than its drives have free partitions, and stays unprotected when one of them has none. So does a band that the new
    drive does not reach: it could only get a partition behind its own end there. While a conversion is pending no band is
    opened: that is done at its end."""
    min_req = min_drives_for_mode(state["redundancy"])
    converting = bool(state.get(convert.KEY))
    online = [d for d in state["drives"] if d.get("status") not in ("removed", "replaced", "failed") and _drive_present(d["path"])]
    drive_by_id = {d["drive_id"]: d for d in online}
    max_existing = max((z["start_byte"] + z["span_bytes"] for z in state["zones"]), default=GPT_HEAD_BYTES)
    all_specs = [(d["drive_id"], GPT_HEAD_BYTES + usable_span(d["size_bytes"])) for d in online] + [(new_drive_id, new_limit)]
    free = {did: MAX_PARTITIONS - len(d["partitions"]) for did, d in drive_by_id.items()}
    free[new_drive_id] = MAX_PARTITIONS - sum(1 for z in state["zones"] if z["start_byte"] + z["span_bytes"] <= new_limit)
    new_zones: list[dict[str, Any]] = []
    new_tails: list[dict[str, Any]] = []
    next_idx = int(state.get("next_zone_idx", len(state["zones"])))
    bands = list(available_tail_bands(all_specs, drive_by_id, max_existing))
    for index, (prev, b, partners) in enumerate(bands):
        step = b - prev
        room = band_room(bands, index, free, min_req)
        if new_drive_id in partners and len(partners) >= min_req and room >= 1 and not converting:
            existing_partners = [did for did in partners if did in drive_by_id]
            slices = (
                band_slices(existing_partners, drive_by_id, prev, b, state["min_zone_bytes"], _subdivide_span)
                if existing_partners
                else _subdivide_span(prev, step, state["min_zone_bytes"])
            )
            if len(slices) > room:
                slices = _subdivide_span(prev, step, state["min_zone_bytes"], room)
            for did in partners:
                free[did] -= len(slices)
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
    state: dict[str, Any] | None = None,
    z: dict[str, Any],
    new_drive_id: str,
    new_part_path: str,
    new_part_num: int,
    redundancy: str,
    mountpoint: str,
    state_dir: str,
    pool: str,
    progress: dict[str, Any] | None = None,
    save: Any = None,
) -> bool:
    """Widen one existing zone from m to m+1 drives (evacuate-rebuild or online grow). False when too few drives are left for it.

    The path, the geometry and the new array's UUID are chosen once and kept in `progress`, and `save` makes each
    finished sub-step durable. When `progress` already holds a phase, the sub-step after it may have run before an
    interruption, so it is checked against the live array and filesystem before it runs again."""
    progress = {} if progress is None else progress
    save = save if save is not None else (lambda: None)
    if progress.get("phase") == "decided" and progress["path"] == "grow" and not _grows_in_place(z):
        progress.clear()  # an earlier version planned what mdadm refuses, so nothing has been done yet
    uncertain = bool(progress.get("phase"))
    new_members = list(z["members"]) + [{"drive_id": new_drive_id, "part_path": new_part_path, "part_num": new_part_num}]
    bak = os.path.join(state_dir, f"{pool}-grow-z{z['zone_idx']}.bak")
    if not uncertain:
        _decide_widen(state, z, new_members, redundancy, mountpoint, bak, progress)
        save()
    target = dict(z, members=new_members, raid_level=progress["level"], raid_devices=progress["width"])
    actual = None
    if progress["path"] == "recreate":
        actual = _widen_recreate(state, z, target, mountpoint, progress, save, uncertain, redundancy)
        uncertain = False
        if progress["level"] is None:
            if progress["transition"]:
                recovery_names.finish_rebuild(state, z, None, progress["transition"])
            return False
    if actual is None:
        actual = _widen_grow(state, z, target, new_part_path, mountpoint, bak, progress, save, uncertain)
    transition = progress["transition"]
    target["real_dev"] = actual
    target["usable_bytes"] = compute_zone_usable(z["span_bytes"], progress["level"], progress["width"])
    if transition:
        recovery_names.finish_widen(state, target, actual, transition, _active_md_members)
    z.update(target)
    return True


def _grows_in_place(z) -> bool:
    """mdadm turns a mirror of two into a RAID5, which then takes more members. It turns a mirror of three into nothing else."""
    return z["raid_level"] != "raid1" or z["raid_devices"] == 2


def _bytes_to_free(z, mountpoint, share) -> int:
    """So much has to be deleted before Btrfs can be expected to empty the zone: the other zones are to be full to this share at most then."""
    usage = btrfs_usage(mountpoint)
    most = int((usage["device_size_bytes"] - z["usable_bytes"]) * share)
    return max(0, usage["used_bytes"] - most, z["usable_bytes"] - usage.get("free_est_bytes", 0))


def _too_full(state, z, missing) -> TranscendSysError:
    journal = replacing.pending(state)
    again = f"run {replacing.kind(journal)} again. Until it has ended, the pool takes no other change" if journal else "run add again"
    return TranscendSysError(
        f"zone {z['zone_idx']} has to be emptied before it can take a fourth drive, because mdadm cannot turn a mirror of three into a RAID6. The pool is too full for "
        f"that. Delete files or move them away until {-(-missing // 1024 ** 2)} MiB more are free, then {again}")


def _require_room(state, z) -> None:
    """A zone that cannot grow in place has to be emptied. There is no other way, and nothing is lost when Btrfs runs out of space, so it is tried with little room
    to spare as well."""
    if _grows_in_place(z):
        return
    mountpoint = state["mountpoint"]
    if btrfs_device_count(mountpoint) < 2:
        raise TranscendSysError(f"zone {z['zone_idx']} cannot take a fourth drive: mdadm cannot turn a mirror of three into a RAID6, and the pool has no other zone "
                                "that could take its data")
    # What was deleted a moment ago still counts before that. On a busy pool it takes minutes.
    run_cmd(["btrfs", "filesystem", "sync", mountpoint], timeout=operation_timeout_seconds())
    missing = _bytes_to_free(z, mountpoint, 0.97)
    if missing:
        raise _too_full(state, z, missing)


def _decide_widen(state, z, new_members, redundancy, mountpoint, bak, progress):
    """Choose the path, the geometry and the new array's UUID. A rerun follows this record instead of a new estimate,
    which the half-done widening itself would change."""
    if os.path.lexists(bak):
        raise TranscendSysError(f"existing reshape backup {bak}; verify and recover the prior reshape before retrying")
    _require_room(state, z)
    real_md = os.path.realpath(z["md_path"])
    geom = select_zone_geometry(len(new_members), redundancy)
    assert geom is not None
    recreate = not _grows_in_place(z) or not _bytes_to_free(z, mountpoint, 0.90) and btrfs_device_count(mountpoint) >= 2
    transition = recovery_names.begin_widen(state, z, new_members, real_md, _active_md_members, recreate)
    progress.update(path="recreate" if recreate else "grow", level=geom[0], width=geom[1], transition=transition,
                    new_uuid=transition["new_uuid"] if transition else fresh_md_uuid(),
                    new_id=new_members[-1]["drive_id"], phase="decided")


def _put_out(part, device):
    """Whether md has put this slice out of the array that runs at the zone's name, or it cannot be read. After a restart, that array can lack a slice for another
    reason: an interrupted run has cleared it or used it for a later array, or its disk came when md had started the array without it."""
    role = md_member_role(device, part)
    if role is None:
        try:
            removal._member_md(part)
        except TranscendSysError:
            return True
    return role == "faulty"


def _leave_out_lost(state, z, target, progress, redundancy, save):
    """A drive can be lost while its zone is emptied, which takes hours. The zone has no data now, so its new array is built without that drive, or without a
    slice that md has put out of this zone's array. No level is planned any more when too few are left. Whether something was left out."""
    out, real_md = dropped_out(state, _active_md_members, _drive_present, z["zone_idx"]), os.path.realpath(z["md_path"])
    lost = [m for m in z["members"] if m["drive_id"] in out or _put_out(m["part_path"], real_md)]
    if not lost:
        return False
    z["members"] = [m for m in z["members"] if m not in lost]
    for member in lost:
        leave_zone(state, z["zone_idx"], member, _drive_present)
    members = [m for m in target["members"] if m not in lost]
    level, width = select_zone_geometry(len(members), redundancy) or (None, 0)
    progress.update(level=level, width=width)
    plan_another_array(state, progress, "evacuated")  # one that was created already is not used
    target.update(members=members, raid_level=level, raid_devices=width)
    save()
    return True


def _widen_recreate(state, z, target, mountpoint, progress, save, uncertain, redundancy):
    """Evacuate the array, create the widened one under the planned UUID, wipe it and add it to Btrfs.

    Registration in Btrfs is the point of no return: a registered array is never wiped, and an unregistered one holds
    no pool data, so a rerun may build it again. Returns None when a recovered pool ran out of space and the widening
    switched to growing the array in place, and when too few drives are left (no level is planned any more then)."""
    again = uncertain
    if progress["phase"] == "decided":
        # The first run checked every name, but an old drive can be plugged in before the retry.
        rebuild_alias.require_own_names(state, [z])
        if not _widen_evacuate(state, z, mountpoint, progress, uncertain):
            progress["path"] = "grow"
            save()
            return None
        _phase(progress, "evacuated", save)
        uncertain = False
    parts = [m["part_path"] for m in target["members"]]
    found = array_at(z["md_path"], parts, progress["new_uuid"], mountpoint, _active_md_members) if uncertain else None
    if found == "registered":
        return os.path.realpath(z["md_path"])
    real_new = os.path.realpath(z["md_path"])
    if found is None and (uncertain or progress["phase"] == "evacuated"):
        again = _leave_out_lost(state, z, target, progress, redundancy, save) or again  # then the old array has more slices than are listed
        if progress["level"] is None:
            return None
        real_new = _create_widened(state, z, target, progress, again)
        _phase(progress, "created", save)
    transition = progress["transition"]
    if uncertain or progress["phase"] == "created":
        run_cmd(["wipefs", "-a", real_new])
        if transition:
            recovery_names.verify_widen(state, target, real_new, transition, transition["new_uuid"], _active_md_members, registered=False)
        _phase(progress, "wiped", save)
    run_cmd(["btrfs", "device", "add", "-f", real_new, mountpoint], timeout=operation_timeout_seconds())
    return real_new


def _widen_evacuate(state, z, mountpoint, progress, uncertain):
    """Move the zone's data off its array. False when a recovered pool runs out of space; the widening then grows the
    array in place. After an interruption an array that Btrfs no longer uses has been evacuated already."""
    real_md = os.path.realpath(z["md_path"])
    if uncertain and not _registered(mountpoint, real_md):
        return True
    if progress["new_id"] in dropped_out(state, _active_md_members, _drive_present):
        raise TranscendSysError(f"the new disk has dropped out, so zone {z['zone_idx']} was not emptied for it. See the kernel log, and run the command again, with another disk "
                                "if it has failed")
    return _evacuate_for_widen(state, z, real_md, mountpoint, progress["transition"])


def _evacuate_for_widen(state, zone, device, mountpoint, transition):
    """Evacuate the zone's array; False when Btrfs ran out of space and the widening grows the array in place instead.
    The free-space estimate can be wrong, and a recorded rebuild that can never evacuate could never finish. A zone that cannot grow in place keeps
    its plan, and a rerun tries again."""
    try:
        evacuate_btrfs_device(device, mountpoint)
    except TranscendSysError as error:
        diagnostic = str(error).splitlines()
        if not diagnostic or not diagnostic[-1].strip().casefold().endswith(": no space left on device"):
            raise
        if not _grows_in_place(zone):
            raise _too_full(state, zone, max(_bytes_to_free(zone, mountpoint, 0.90), zone["usable_bytes"] // 10)) from error
        if transition:
            recovery_names.retain_widen_source(state, zone, device, transition, _active_md_members)
        else:
            _retain_after_enospc(state, device, mountpoint)
        return False
    return True


def _retain_after_enospc(state, device, mountpoint):
    """A failed evacuation leaves the array a Btrfs device; growing it in place needs that, and an idle filesystem."""
    if state:
        removal._verify_recovery_fs_idle(state, {})
    if not _registered(mountpoint, device):
        raise TranscendSysError(f"the evacuation of {device} ran out of space and Btrfs no longer lists it; "
                                "check `btrfs filesystem show` before retrying")


def _create_widened(state, z, target, progress, uncertain):
    """Stop the array at the zone's name, which Btrfs no longer uses, and create the widened array under the planned
    UUID."""
    transition = progress["transition"]
    real_md = os.path.realpath(z["md_path"])
    require_names(state)
    state.get(service.KEY, {}).pop(str(z["zone_idx"]), None)  # the pool never ran with the new array
    if transition and not uncertain:
        recovery_names.verify_widen(state, z, real_md, transition, transition["uuid"], _active_md_members, registered=False)
    stop_zone_arrays(state, z["zone_idx"], z["md_path"], [m["part_path"] for m in target["members"]])
    require_names(state)  # once more: mdadm and udev can have needed a while, and now the slices are cleared
    real_new = create_md_zone(z["md_path"], progress["level"], [m["part_path"] for m in target["members"]],
                              use_bitmap=(z["span_bytes"] >= 32 * 1024 * 1024), md_uuid=progress["new_uuid"])
    if transition:
        recovery_names.verify_widen(state, target, real_new, transition, transition["new_uuid"], _active_md_members, registered=False)
    return real_new


def _widen_grow(state, z, target, new_part, mountpoint, bak, progress, save, uncertain):
    """Convert the level, add the member, reshape onto it, then resize the Btrfs device. On a rerun the sub-step after
    the recorded phase is checked against the live array before it runs, and the level also when it is on record."""
    real_md = os.path.realpath(z["md_path"])
    if progress["phase"] == "decided" or uncertain and progress["phase"] != "grown":
        _grow_convert(z, real_md, progress["level"], uncertain)  # if the disks were gone in that moment, only md's memory had the new level
    if progress["phase"] == "decided":
        _phase(progress, "converted", save)
        uncertain = False
    if progress["phase"] == "converted":
        _grow_add(state, real_md, new_part, uncertain)
        _phase(progress, "added", save)
        uncertain = False
    if progress["phase"] == "added":
        if not uncertain or read_md_state(real_md)["raid_disks"] != progress["width"]:
            if uncertain:
                _grow_add(state, real_md, new_part, uncertain)  # the disk can have been away for a moment, and md does not take its spare again by itself
            _require_slices(z, real_md, new_part)
        _grow_reshape(z, real_md, progress, bak, uncertain)
        _phase(progress, "grown", save)
    transition = progress["transition"]
    if transition:
        devid = recovery_names.online_widen_devid(state, target, real_md, transition, _active_md_members)
    else:
        devid = btrfs_devid(mountpoint, real_md)
    resize_target = f"{devid}:max" if devid is not None else "max"
    if block_size_bytes(real_md) >= BTRFS_RESIZE_MIN_BYTES:
        run_cmd(["btrfs", "filesystem", "resize", resize_target, mountpoint], timeout=operation_timeout_seconds())
    return real_md


def _grow_convert(z, real_md, new_level, uncertain):
    """A two-way mirror becomes RAID5 before it can take a third member."""
    if z["raid_level"] != "raid1" or new_level not in ("raid5", "raid6"):
        return
    if uncertain and read_md_state(real_md)["level"] != "raid1":
        return
    run_cmd(["mdadm", "--grow", real_md, "--level=5"], timeout=operation_timeout_seconds())
    wait_md_idle(real_md)


def _grow_add(state, real_md, new_part, uncertain):
    """Add the new slice; after an interruption, only when the array does not hold it already."""
    role = md_member_role(real_md, new_part) if uncertain else None
    if role == "faulty":
        run_cmd(["mdadm", "--manage", real_md, "--remove", new_part], check=False)
        role = md_member_role(real_md, new_part)
    if role is None:
        require_names(state)
        if uncertain:
            run_cmd(["mdadm", "--zero-superblock", "--force", new_part], check=False)  # it can have been there before
        run_cmd(["mdadm", "--add", real_md, new_part])


def _require_slices(z, real_md, new_part):
    """Look at the array once more before it is reshaped. When a drive has dropped out since the command began, md gives its place to the new slice. Reshaped then, the zone would need the new
    disk as well as all the others, with nothing to spare. As it is, the new slice becomes the copy that the zone lacks."""
    active = _active_md_members(real_md, strict=True)
    lost = next((m["drive_id"] for m in z["members"] if os.path.realpath(m["part_path"]) not in active), None)
    if lost or md_member_role(real_md, new_part) in (None, "faulty"):
        then = f". If {lost} stays away, the new disk takes its place in this zone" if lost else ", with another disk if it has failed"
        raise TranscendSysError(f"{lost or 'the new disk'} has dropped out, so zone {z['zone_idx']} was not widened. See the kernel log, and run the command again{then}")


def _grow_reshape(z, real_md, progress, bak, uncertain):
    """Reshape onto the added member with a backup file, or let a reshape that an interruption left finish. mdadm runs
    detached (its log beside the backup), so that its reshape monitor outlives this process."""
    new_level, new_width = progress["level"], progress["width"]
    started = uncertain and read_md_state(real_md)["raid_disks"] == new_width
    log = bak.removesuffix(".bak") + ".log"
    try:
        if started:
            _continue_reshape(real_md, bak, log)
        else:
            if os.path.lexists(bak):
                raise TranscendSysError(f"existing reshape backup {bak}, but the array never started that reshape")
            lvl_flag = ["--level=6"] if (z["raid_level"] == "raid1" and new_level == "raid6") else []
            run_cmd(
                ["mdadm", "--grow", real_md, *lvl_flag, f"--raid-devices={new_width}", f"--backup-file={bak}"],
                timeout=operation_timeout_seconds(), log_path=log,
            )
            wait_md_idle(real_md)
        release_stale_suspend(real_md)
    except TranscendSysError as exc:
        raise TranscendSysError(f"{exc}; preserve any reshape backup at {bak} for recovery") from exc
    for leftover in (bak, log):
        if os.path.exists(leftover):
            os.unlink(leftover)


def _continue_reshape(real_md, bak, log):
    """md continues an interrupted reshape when the array is assembled; one that waits frozen is restarted from its
    backup file."""
    if read_md_state(real_md).get("sync_action") == "frozen":
        backup = [f"--backup-file={bak}"] if os.path.exists(bak) else []
        run_cmd(["mdadm", "--grow", "--continue", real_md, *backup], timeout=operation_timeout_seconds(), log_path=log)
    wait_md_idle(real_md)


def _ensure_tail_partition(
    drive_rec: dict[str, Any],
    start_byte: int,
    span_bytes: int,
    pool: str,
    plan: dict[str, Any] | None = None,
    adopt: bool = False,
) -> tuple[str, int]:
    """Reuse the exact tail partition if present, else delete the unattached GPT slices it overlaps and append it.

    `plan` (from plan_tail, saved by a journal before any table changes) fixes the partition's number and GUID. With
    `adopt` the on-disk table is read first (_align_kernel_table): a deletion that already happened is not repeated,
    and a partition that carries the planned GUID is recorded instead of appended a second time."""
    assert start_byte >= GPT_HEAD_BYTES and span_bytes > 0, "invalid tail slice"
    plan = plan or plan_tail(drive_rec, start_byte, span_bytes)
    num = int(plan["part_num"])
    for p in drive_rec["partitions"]:
        if int(p["part_num"]) == num and (p["start_byte"], p["span_bytes"]) == (start_byte, span_bytes):
            return p["part_path"], num
    on_disk = _align_kernel_table(drive_rec["path"], plan) if adopt else {}
    deleted = _delete_overlapped(drive_rec, plan, on_disk, adopt)
    p_path = part_path(drive_rec["path"], num)
    # A number deleted by this call no longer holds what the table showed before the deletion.
    found = None if num in deleted else on_disk.get(p_path)
    if found != plan["partuuid"].lower():
        if found is not None:
            raise TranscendSysError(f"{p_path} exists but is not the tail partition this zone opening planned")
        _require_drive(drive_rec)
        p_path = append_gpt_partition(
            drive_rec["path"], num, start_byte, span_bytes, part_name=f"{pool}_{drive_rec['drive_id']}_p{num}",
            partuuid=plan["partuuid"],
        )
    drive_rec["partitions"].append(
        {"part_num": num, "part_path": p_path, "partuuid": plan["partuuid"], "start_byte": start_byte, "span_bytes": span_bytes, "zone_idx": None}
    )
    return p_path, num


def _require_drive(drive_rec: dict[str, Any]) -> None:
    """Before sfdisk changes a partition table: another disk can have got the drive's name while the command worked. It has none of the partitions that the pool
    has on record for the drive. When all of these are deleted, the drive's own table is empty. A record without GUIDs proves nothing."""
    saved = [str(part.get("partuuid") or "").lower() for part in drive_rec["partitions"]]
    if not all(saved):
        return
    found = set(gpt_partuuids(drive_rec["path"]).values())
    if (saved or found) and found.isdisjoint(saved):
        raise TranscendSysError(f"{drive_rec['path']} is another disk now than when the command began: {OTHER_NAMES}")


def _align_kernel_table(dev: str, plan: dict[str, Any]) -> dict[str, str]:
    """The on-disk table, with the kernel made to show it for the numbers this opening deletes or appends. While
    another partition of the disk is open, sfdisk cannot make the kernel reread the table, so a run stopped right
    after sfdisk leaves the kernel showing the previous one. `partx -u` adds or updates the numbers the table has but
    keeps a number the table lost, so such a number is removed from the kernel first (both measured in a virtual machine,
    2026-12-03)."""
    table = gpt_partuuids(dev)
    for num in sorted({int(n) for n, _guid in plan["delete"]} | {int(plan["part_num"])}):
        if part_path(dev, num) not in table:
            remove_kernel_partition(dev, num)
    # partx -u also reports each number the table lacks; its exit status is not a verdict, the node checks are.
    run_cmd(["partx", "-u", dev], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    return table


def _delete_overlapped(drive_rec: dict[str, Any], plan: dict[str, Any], on_disk: dict[str, str], adopt: bool) -> set[int]:
    """Delete the unattached partitions that a planned tail overlaps, and return the numbers this call deleted. With
    `adopt`, `on_disk` is the on-disk table: a number it no longer carries, or that already holds the planned
    partition, was deleted before; any other partition there must be the one that was planned for deletion."""
    gone = set()
    deleted = set()
    for num, guid in plan["delete"]:
        found = on_disk.get(part_path(drive_rec["path"], num))
        if adopt and (found is None or found == plan["partuuid"].lower()):
            gone.add(num)
            continue
        if adopt and guid and found != guid.lower():
            raise TranscendSysError(f"partition {num} of {drive_rec['path']} is not the one planned for deletion")
        _require_drive(drive_rec)
        delete_gpt_partition(drive_rec["path"], num)
        gone.add(num)
        deleted.add(num)
    drive_rec["partitions"] = [p for p in drive_rec["partitions"] if int(p["part_num"]) not in gone]
    return deleted


def _add_helpers() -> dict[str, Any]:
    """The pool primitives that the shared zone-step runner uses for an add."""
    return {
        "save_state": save_state, "active_md_members": _active_md_members, "drive_present": _drive_present,
        "read_md_state": read_md_state, "widen_existing_zone": _widen_existing_zone,
        "ensure_tail_partition": _ensure_tail_partition, "next_drive_id": _next_drive_id,
    }


def _refuse_disk_of_pool(state: dict[str, Any], real: str, serial: str, pool: str) -> None:
    """add would give the disk of one of the pool's drives a second place. Say what brings the drive back instead."""
    for d in state["drives"]:
        same_hw = bool(serial and serial != os.path.basename(real) and d.get("serial") == serial)
        if (d["path"] == real or same_hw) and d.get("status") not in ("removed", "replaced"):
            way = ""
            if "#detached-" in d["path"]:
                way = f", whose partitions are gone: use replace --old {d['drive_id']} --new {lasting_name(real)}"
            elif d["path"] == real:
                way = f"; if no zone uses it any more, replace --old {d['drive_id']} --new {lasting_name(real)} --force-wipe wipes it and writes everything to it again"
            raise TranscendSysError(f"device {real} is already in pool {pool} as {d['drive_id']}{way}")


def _start_add(*, pool: str, state: dict[str, Any], device: str, state_dir: str, loop_only: bool, force_wipe: bool,
               helpers: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """A new add: check the disk and the zones, save the journal, then write the partition table."""
    _refuse_disk_of_pool(state, os.path.realpath(device), "", pool)
    if force_wipe:
        old_arrays.release([device], loop_only=loop_only, state_dir=state_dir)
    real, size_bytes, serial = validate_target_device(device, loop_only=loop_only, allow_wipe_signatures=force_wipe)
    _refuse_disk_of_pool(state, real, serial, pool)
    verify_add_zones_healthy(pool, state, read_md_state, _active_md_members)
    new_id = _next_drive_id(state)
    new_limit = GPT_HEAD_BYTES + usable_span(size_bytes)
    covered = [z for z in state["zones"] if z["start_byte"] + z["span_bytes"] <= new_limit]
    unlock_zones, new_tails = _plan_tail_unlocks(state, new_id, new_limit)
    rebuild_alias.require_unused_names(pool, unlock_zones)
    new_slices = [(z["start_byte"], z["span_bytes"]) for z in covered] + [
        (uz["start_byte"], uz["span_bytes"]) for uz in unlock_zones
    ]
    if not new_slices:
        raise TranscendSysError(f"device {real} ({size_bytes} B) cannot cover any zone")
    if not unlock_zones:  # an opened zone gives room
        _require_room(state, covered[0])
    partuuids = [str(uuid4()) for _ in new_slices]
    replacing.begin(state, old_id=None, new_id=new_id, target={"path": real, "serial": serial, "size_bytes": size_bytes},
                    slices=new_slices, partuuids=partuuids, steps=_add_steps(covered, unlock_zones),
                    new_tails=new_tails, which="add")
    # The ID and the GUIDs are saved before any partition carries them.
    save_state(state_dir, pool, state)
    new_parts = write_gpt_partitions(real, new_slices, label_prefix=f"{pool}_{new_id}", seen=(size_bytes, serial), partuuids=partuuids)
    drive_rec = _replacement_record(new_id=new_id, real_new=real, size_bytes=size_bytes, serial=serial,
                                    slices=new_slices, parts=new_parts, partuuids=partuuids)
    _record_partitioned(state, drive_rec, state_dir, pool, helpers)
    return new_parts, drive_rec


def cmd_add(
    *,
    pool: str,
    device: str,
    state_dir: str,
    loop_only: bool,
    force_wipe: bool,
) -> dict[str, Any]:
    """Add a new mixed-size drive online, unlock dormant tails, and widen covered zones. Running it again after an
    interruption finishes the pending add on the same disk, or moves it to another blank disk."""
    validate_pool_name(pool, loop_only)
    helpers = _add_helpers()
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only, allow_add=True)
        mountpoint = state["mountpoint"]
        if not _is_mounted(mountpoint):
            raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to add drive")
        resumed = bool(state.get(replacing.ADD_KEY))
        if resumed:
            parts, drive_rec = _resume_replace(pool=pool, state=state, old_target=None, new_device=device,
                                               state_dir=state_dir, loop_only=loop_only, force_wipe=force_wipe,
                                               helpers=helpers)
        else:
            parts, drive_rec = _start_add(pool=pool, state=state, device=device, state_dir=state_dir,
                                          loop_only=loop_only, force_wipe=force_wipe, helpers=helpers)
        journal = state[replacing.ADD_KEY]
        _apply_replace_zones(pool=pool, state=state, journal=journal, parts=parts, drive_rec=drive_rec,
                             state_dir=state_dir, helpers=helpers)
        finish(state, journal, drive_rec)
        save_state(state_dir, pool, state)
        require_new_disk(state, drive_rec, "add")
    return cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)


def _zone_candidates(pool: str, state: dict[str, Any]) -> list[list[str]]:
    """Each zone's member partitions, plus the slices of a pending replace that its array can already hold. Assembly
    verifies the md identity of every candidate."""
    joining = replacing.boot_parts(state, partlabel_path, _partuuid_of)
    found = [_resolve_zone_parts(state, zone) for zone in state["zones"]]
    return [parts + [p for p in joining.get(z["zone_idx"], []) if p not in parts]
            for parts, z in zip(found, state["zones"])]


def _partuuid_of(path: str) -> str:
    """The GPT partition GUID of a partition node, or an empty string."""
    reply = run_cmd(["lsblk", "--nodeps", "--noheadings", "--output", "PARTUUID", path], check=False)
    return reply.stdout.strip() if reply.returncode == 0 else ""


def _resolve_zone_parts(state: dict[str, Any], z: dict[str, Any]) -> list[str]:
    """Resolve members by GPT label or a matching md superblock on a stored path. A partition that is not the pool's own is no member, whatever
    its label and its superblock say: both are the same on a disk of an earlier pool with this name."""
    pool = state["pool"]
    assert pool and isinstance(z.get("members"), list), "zone members required"
    parts: list[str] = []
    for m in z["members"]:
        if m.get("quarantined_slot"):
            continue
        label, own = own_label(state, m["drive_id"], m["part_num"])
        by_lbl = partlabel_path(label, own)
        if by_lbl and os.path.exists(by_lbl):
            m["part_path"] = by_lbl
            parts.append(by_lbl)
            continue
        path = m["part_path"]
        # A historical /dev name may now refer to a member of another pool, or to the slice of another drive of this one.
        if not os.path.exists(path) or is_strange(_partuuid_of(path), own) or rebind.is_another(state, path, label):
            continue
        probe = run_cmd(["mdadm", "--examine", "--export", path], check=False)
        names = [line.removeprefix("MD_NAME=") for line in probe.stdout.splitlines() if line.startswith("MD_NAME=")]
        if probe.returncode == 0 and len(names) == 1 and same_name(names[0], f"{pool}_z{z['zone_idx']}"):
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


def _owned_boot_device(state: dict[str, Any], zone: dict[str, Any], candidates: list[str], loop_only: bool,
                       start: dirty.Start | None = None) -> str | None:
    """A zone with no pending widening or removal: a released-slice recovery's own members, or the recorded ones."""
    pool = state["pool"]
    if (state.get("pending_reclaim") or {}).get("zone_idx") == zone["zone_idx"]:
        if state["pending_reclaim"].get("fallback"):
            return reclaim.fallback_boot_device(state, zone, _active_md_members, loop_only, start=start)
        return assemble_owned_zone(pool, zone, reclaim.boot_parts(state, zone), _active_md_members, loop_only, start=start)
    reclaim.replay_quarantine(state, zone, _active_md_members)
    owned = assemble_owned_zone(pool, zone, candidates, _active_md_members, loop_only, start=start)
    if owned:
        reclaim.replay_quarantine(state, zone, _active_md_members)
    return owned


def _half_done_steps(state: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """The widening or zone opening of a pending replace or add that an interruption may have left half done, by zone:
    a step not yet done whose sub-steps began, and whose zone does not yet record the drive it widens onto or exist."""
    journal = replacing.pending(state)
    if not journal:
        return {}
    zones = {z["zone_idx"]: z for z in state["zones"]}
    found = {}
    for step in journal["steps"][:replacing.MAX_STEPS]:
        progress = step.get("widen") or step.get("open") or {}
        zone = zones.get(step["zone_idx"])
        if step["zone_idx"] in journal["done"] or not progress.get("phase"):
            continue
        if step["kind"] == "widen" and zone and all(m["drive_id"] != progress["new_id"] for m in zone["members"]):
            found[step["zone_idx"]] = step
        elif step["kind"] == "unlock" and zone is None:
            found[step["zone_idx"]] = step
    return found


def _carries_pool_fs(state: dict[str, Any], device: str) -> bool:
    """Whether an array carries this pool's Btrfs. A blank array does not; any other filesystem is an error."""
    probe = run_cmd(["blkid", "-p", "-o", "export", device], check=False)
    fields = dict(line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line)
    if probe.returncode == 2 and not fields.get("TYPE"):
        return False
    if probe.returncode or fields.get("TYPE") != "btrfs" or fields.get("LABEL") != state["pool"]:
        raise TranscendSysError(f"unexpected filesystem on {device} in the middle of a pending step")
    if state.get("btrfs_uuid") and fields.get("UUID", "").lower() != state["btrfs_uuid"].lower():
        raise TranscendSysError(f"foreign Btrfs filesystem on {device} in the middle of a pending step")
    return True


def _widen_boot_device(state: dict[str, Any], zone: dict[str, Any], candidates: list[str], progress: dict[str, Any],
                       state_dir: str, loop_only: bool, start: dirty.Start | None = None) -> str | None:
    """A zone in the middle of a widening. Its array is a mount candidate only while it may hold pool data: before
    the evacuation finished, while growing (with the reshape's backup file), and once the recreated array may have
    been added to Btrfs. An array that Btrfs does not use is left out; the rerun builds or adds it."""
    if progress["path"] == "recreate" and progress["phase"] in ("evacuated", "created"):
        return None
    bak = os.path.join(state_dir, f"{state['pool']}-grow-z{zone['zone_idx']}.bak")
    backup = bak if progress["path"] == "grow" and os.path.exists(bak) else None
    if progress["path"] == "grow":
        # udev cannot start an array in the middle of a reshape and leaves it inactive; it is assembled again with the
        # reshape's backup.
        for inactive in inactive_arrays_holding(candidates):
            stop_md_zone(inactive)
    device = assemble_owned_zone(state["pool"], zone, candidates, _active_md_members, loop_only, backup=backup, start=start)
    return device if device and _carries_pool_fs(state, device) else None


def _planned_parts(state: dict[str, Any], zone: dict[str, Any]) -> list[str]:
    """Where the partitions are that an unfinished operation has planned for a zone."""
    return [partlabel_path(*own_label(state, m["drive_id"], m["part_num"])) or m["part_path"] for m in zone["members"]]


def _opening_boot_devices(state: dict[str, Any], half_done: dict[int, dict[str, Any]], loop_only: bool,
                          start: dirty.Start | None = None) -> list[str]:
    """The array of a zone opening that stopped after its addition to Btrfs may have happened. It is assembled from
    its planned partitions under its planned UUID, and mounted only when it carries the pool's filesystem."""
    devices = []
    for step in half_done.values():
        progress = step.get("open") or {}
        if step["kind"] != "unlock" or progress.get("phase") != "wiped":
            continue
        owner = progress["new_id"]
        zone = opened_zone(state, step, progress, owner, slice_of(state, owner, step["part_num"]))
        parts = _planned_parts(state, zone)
        device = assemble_owned_zone(state["pool"], zone, parts, _active_md_members, loop_only, start=start)
        if device and removal.array_uuid("--detail", device) == progress["md_uuid"] and _carries_pool_fs(state, device):
            devices.append(device)
    return devices


def _evacuating_boot_device(state: dict[str, Any], zone: dict[str, Any], candidates: list[str],
                            loop_only: bool, start: dirty.Start | None = None) -> str | None:
    """The zone that a pending split is evacuating. Its array is a mount candidate only while it still carries the
    pool's filesystem: once the evacuation has finished it does not, whether or not that was saved."""
    device = assemble_owned_zone(state["pool"], zone, candidates, _active_md_members, loop_only, start=start)
    if device is None or not _carries_pool_fs(state, device):
        return None
    return device


def _relayout_boot_devices(state: dict[str, Any], loop_only: bool, start: dirty.Start | None = None) -> list[str]:
    """The array of a split piece that stopped after its addition to Btrfs may have happened. It is assembled from
    its planned partitions under its planned UUID, and mounted only when it carries the pool's filesystem."""
    devices = []
    for piece in relayout_journal.wiped_pieces(state):
        assert piece.get("build_ids") and piece.get("md_uuid"), "a wiped piece records its drives and its UUID"
        zone = relayout_run.piece_zone(state, piece)
        parts = _planned_parts(state, zone)
        device = assemble_owned_zone(state["pool"], zone, parts, _active_md_members, loop_only, start=start)
        if device and removal.array_uuid("--detail", device) == piece["md_uuid"] and _carries_pool_fs(state, device):
            devices.append(device)
    assert len(devices) <= 1, "a split builds one piece at a time"
    return devices


def _zone_boot_device(state: dict[str, Any], zone: dict[str, Any], candidates: list[str], half_done: dict[int, dict[str, Any]],
                      state_dir: str, loop_only: bool, start: dirty.Start) -> str | None:
    """Start the array of one saved zone, unless the journal that owns the zone says that it holds no pool data."""
    idx = zone["zone_idx"]
    if (state.get("pending_remove") or {}).get("zone_idx") == idx:
        return removal.pending_boot_device(state, zone, candidates, _active_md_members, loop_only, start=start)
    if (state.get(rezone.KEY) or {}).get("zone_idx") == idx:
        return rezone.boot_device(state, zone, candidates, _active_md_members, loop_only, start=start)
    if idx in half_done:
        return _widen_boot_device(state, zone, candidates, half_done[idx]["widen"], state_dir, loop_only, start=start)
    if (state.get(relayout_journal.KEY) or {}).get("zone_idx") == idx:
        return _evacuating_boot_device(state, zone, candidates, loop_only, start=start)
    return _owned_boot_device(state, zone, candidates, loop_only, start=start)


def _boot_devices(state: dict[str, Any], parts: list[list[str]], old: list[str], state_dir: str, loop_only: bool, start: dirty.Start,
                  warnings: list[str]) -> tuple[list[str], dict[int, Any]]:
    """Start the array of every zone that may hold pool data, without the old slices: the devices to mount, and the arrays that run
    without their /dev/md name, by zone."""
    found, renamed, half_done = {}, {}, _half_done_steps(state)
    stop_arrays_with(old)
    start.old = {os.path.realpath(path) for path in old}
    for zone, candidates in zip(state["zones"], parts):
        idx, told = zone["zone_idx"], len(warnings)
        binding = _locate_rebuilt_alias(state, zone, loop_only, warnings)
        owned = None if binding else _zone_boot_device(state, zone, candidates, half_done, state_dir, loop_only, start)
        if idx in start.renamed:
            # It was started just now, beside an old array that has the zone's name: look again, as after a boot.
            del warnings[told:]
            binding = _locate_rebuilt_alias(state, zone, loop_only, warnings)
        if binding:
            renamed[idx] = binding
            owned = binding[0] if binding[3] else None
        if owned:
            found[idx] = owned
        elif not binding:
            start.idle.add(idx)
    devices = [*found.values()]
    devices.extend(_opening_boot_devices(state, half_done, loop_only, start=start))
    devices.extend(_relayout_boot_devices(state, loop_only, start=start))
    start.same(start.old)  # or an array can have got one of them under another name
    require_left_out(sorted(start.old - start.by_force()))
    start.accept(old_zones(state, found, start.serials), only_with_old(state, {idx: found[idx] for idx in found.keys() - start.told}))
    return devices, renamed


def _still_running(pool: str, state_dir: str) -> str:
    """Stop the pool's arrays, unless it is mounted. What to say when some of them run on."""
    try:
        state = load_state(state_dir, pool)
        slices = rebind.own_slices(state, rebind._partition_inventory())
        if mounted_at(state["mountpoint"]) in running_arrays_holding(slices):
            return ""
        kept = stop_unused_arrays(slices)
        return f"These arrays could not be stopped: {', '.join(kept)}." if kept else ""
    except (TranscendSysError, OSError, ValueError) as error:
        return f"The pool's arrays could not be stopped: {error}."


@contextmanager
def _doubtful_disks_rest(pool: str, state_dir: str) -> Iterator[None]:
    """Stop the pool's arrays, which udev has started, when the pool is not started because one of its disks has to be detached first. As long as they
    run, a write by md, such as mdadm's monthly check makes, can give all their members the same number and time. Then nothing would tell any more
    which disk is the old one."""
    try:
        yield
    except DoubtfulDisksError as error:
        trouble = _still_running(pool, state_dir)
        if trouble:
            raise DoubtfulDisksError(f"{error}. {trouble} Stop them by hand with `mdadm --stop`: once md has written to them, nothing shows any more "
                                     "which disk is the old one") from error
        raise


def _save_parts(state_dir: str, pool: str, state: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """What assemble saves with before the pool is mounted: these parts of the state, and nothing else that has changed."""
    def save(parts: dict[str, Any]) -> None:
        state.update(parts)
        try:
            save_state(state_dir, pool, dict(load_state(state_dir, pool), **parts))
        except OSError as error:
            raise TranscendSysError(f"the pool's file cannot be saved: {error}") from error
    return save


def _look_alikes_at_a_start(state: dict[str, Any]) -> list[str]:
    """What to say of disks that can be taken for a missing drive. An error here must not hide the one that ends the start."""
    try:
        return [note.rstrip(".") for note in rebind.look_alikes(state, rebind.absent_drives(state)).values()]
    except (TranscendSysError, OSError, ValueError) as error:
        return [f"the disks could not be compared with the missing drives: {error}"]


def _start_and_mount(state: dict[str, Any], mountpoint: str, state_dir: str, loop_only: bool, start: dirty.Start,
                     warnings: list[str]) -> tuple[list[str], dict[int, Any]]:
    """Start the pool's arrays and mount it: the arrays, and those of them that run without their /dev/md name, by zone."""
    pool = state["pool"]
    start.finish_earlier({mountpoint, state["mountpoint"]})
    run_cmd(SETTLE_UDEV)
    rebind.adopt_copies(state, rows := rebind._partition_inventory())
    # Older saved states can still identify a member by its md superblock.
    # Retain those candidates before rebinding writable maintenance paths.
    parts = _zone_candidates(pool, state)
    refresh_device_paths(state, loop_only, strict_unlabeled=False)
    warnings.extend(old_arrays.free_names(pool, state_dir))
    warnings.extend(given_up.keep_out(state, loop_only, rows, start=start))
    try:
        with start.attempt():
            found = rebind.with_old_copies(state, rows, parts)
            start.look_up(found)
            require_names(state)  # the same names still lead to the drives for which they were found
            start.aside = set_aside(state, found, start.decided)
            old = refuse_old_slices(state["zones"], [[path for path in paths if os.path.realpath(path) not in start.aside] for paths in found],
                                    {row["path"]: row.get("pkname") for row in rows}, start.agreed)
            devices, renamed = _boot_devices(state, parts, [*old, *start.aside], state_dir, loop_only, start, warnings)
            state["btrfs_uuid"] = half_removed.mount(
                lambda: _scan_and_mount_pool(pool, mountpoint, devices, state.get("btrfs_uuid")), state, mountpoint, devices,
                start.idle, _half_done_steps(state), warnings)
    except TranscendSysError as error:
        raise start.refusal(error, [*warnings, *_look_alikes_at_a_start(state)]) from error
    return devices, renamed


def _note_use(st: dict[str, Any], pool: str, state_dir: str, loop_only: bool, used: bool = True) -> None:
    """Save for the next start which drives the zones of the mounted pool run without, and unless it was started right now also that it was used since an
    earlier start by force. While another command is at work, only the first of these is saved, beside the pool's file. When that fails, the command can be
    changing the zones, and the next health check does it. Otherwise st says that it cannot be saved."""
    free, path = True, service.beside(state_dir, pool)
    try:
        with pool_lock(state_dir, pool, wait=False) as free:
            saved, state = (load_state(state_dir, pool) for _ in range(2))
            service.add_note(state, path)
            refresh_device_paths(state, loop_only, strict_unlabeled=False)
            views = _collect_zone_views(state["zones"], state)[0]
            if mounted_at(state["mountpoint"]) not in {view["real_dev"] for view in views}:
                return  # what is mounted there is not the pool
            parts = dirty.used(state) if used else {}
            parts.update(service.record({**state, **parts}, views, _active_md_members, int(time.time())))
            if not free:
                if parts:
                    _save_file(state_dir, pool, path, service.note(saved, parts))
                return
            if any(saved.get(key) != value for key, value in parts.items()):
                save_state(state_dir, pool, dict(saved, **parts))
            with suppress(FileNotFoundError):
                os.unlink(path)
    except (TranscendSysError, OSError) as error:
        if free:
            st["record_error"] = f"it cannot be saved which drives the pool runs without: {error}"


def cmd_assemble(*, pool: str, mountpoint: str, state_dir: str, loop_only: bool, without_missing: bool = False,
                 disk_wait: int = 0) -> dict[str, Any]:
    """Assemble pool mdadm zones strictly by pool identity and mount TranscendRAID pool. A drive that was in service has
    disk_wait seconds to appear; then the pool is started without it."""
    validate_pool_name(pool, loop_only)
    if disk_wait and not _is_mounted(mountpoint):
        late_drives.wait(load_state(state_dir, pool), disk_wait)
    alias_warnings: list[str] = []
    with pool_lock(state_dir, pool), _doubtful_disks_rest(pool, state_dir):
        state = load_state(state_dir, pool)
        service.add_note(state, service.beside(state_dir, pool))
        start = dirty.Start(without_missing, state, _save_parts(state_dir, pool, state), alias_warnings)
        with start.asking():
            devices, renamed = _start_and_mount(state, mountpoint, state_dir, loop_only, start, alias_warnings)
        for device in devices:
            wake_array(device)  # a resync begins now, not at the next write to that zone
        state["mountpoint"] = mountpoint
        start.remember()
        alias_warnings.extend(rebuild_alias.restore(state, renamed, _active_md_members, devices))
        alias_warnings = recovery_names.renew(state, _active_md_members, alias_warnings)
        retired.replay_retired(state)
        save_state(state_dir, pool, state)
    status = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    _note_use(status, pool, state_dir, loop_only, used=False)
    if start.warnings():
        status["power_cut_warnings"] = start.warnings()
    if alias_warnings:
        status["alias_warnings"] = alias_warnings
    return status


def cmd_scrub(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Run synchronous btrfs scrub across all mounted zones of the pool."""
    validate_pool_name(pool, loop_only)
    state = load_state(state_dir, pool)
    if state.get("pending_reclaim"):
        raise TranscendSysError(reclaim.refusal(state))
    if state.get(rezone.KEY):
        raise TranscendSysError(rezone.REFUSAL)
    if state.get(relayout_journal.KEY):
        raise TranscendSysError(relayout_journal.refusal(state))
    mountpoint = state["mountpoint"]
    if not _is_mounted(mountpoint):
        raise TranscendSysError(f"pool {pool} must be mounted at {mountpoint} to scrub")
    with_damage_hint(["btrfs", "scrub", "start", "-B", mountpoint], "uncorrectable errors", operation_timeout_seconds())
    if state.get("scrub_due"):
        with pool_lock(state_dir, pool):
            saved = load_state(state_dir, pool)
            saved.pop("scrub_due", None)
            save_state(state_dir, pool, saved)
    res = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    res["scrub_status"] = btrfs_scrub_summary(mountpoint)
    return res


def _repairable(st):
    """Whether reprotect can act on what status found. A missing zone must be the one that a pending journal works on. A zone that has failed cannot
    be repaired, only started again. An unfinished removal cannot go on without a drive of the zone that it has emptied, even if no other zone lists that drive."""
    receipt, journal = st.get("pending_reclaim") or {}, st.get(rezone.KEY) or {}
    allowed = {(st.get("pending_remove") or {}).get("zone_idx"), receipt.get("zone_idx") if receipt.get("fallback") else None,
               journal.get("zone_idx")} - {None}
    missing = {z["zone_idx"] for z in st.get("zones", []) if z["sync_action"] == "missing"}
    explained = not st["missing_zones"] or (st["missing_zones"] == 1 and len(missing) == 1 and missing <= allowed)
    emptied = (st.get("pending_remove") or {}).get("zone_idx")
    needed = {did for zone in st.get("zones", []) if zone["zone_idx"] == emptied for did in zone.get("members", ())}
    lost = any(drive["status"] == "missing" and drive["drive_id"] in needed for drive in st.get("drives", []))
    return bool((st["degraded_zones"] or receipt or journal or lost) and explained and st["mounted"] and not st.get("failed_zones"))


def _work_in_progress(st: dict[str, Any]) -> str | None:
    """What the command that holds the pool's lock is doing, as monitor's action. None when no command is at work."""
    return next((key for key in (f"{work}_in_progress" for work in ("removal", "replace", "add", "conversion", "relayout")) if st.get(key)), None)


def _lacks_redundancy(st: dict[str, Any]) -> bool:
    """While a command is at work: whether a drive is gone, or a zone with data lacks a member. The zone that the command has
    emptied is no such zone: its array is gone or is being built."""
    journal = st.get(rezone.KEY) or {}
    emptied = _emptied_zones(st) | ({journal.get("zone_idx")} if journal.get("phase") in ("clear", "add") else set())
    return (any(d["status"] == "missing" for d in st["drives"])
            or any((z["degraded"] or "failure" in z) and z["zone_idx"] not in emptied for z in st["zones"]))


def _keep_out_given_up(pool: str, state_dir: str, loop_only: bool) -> None:
    """Before a disk that was given up can get into an array at the next start, or as soon as it has (transcend_given_up). Not while another command is at work."""
    if not os.path.exists(state_file_path(state_dir, pool)):
        return  # and leave no lock file for a pool that does not exist
    with suppress(TranscendSysError, OSError), pool_lock(state_dir, pool, wait=False) as free:
        state = load_state(state_dir, pool)
        if free and _is_mounted(state["mountpoint"]):
            given_up.keep_out(state, loop_only)


def cmd_monitor(*, pool: str, state_dir: str, loop_only: bool) -> dict[str, Any]:
    """Check pool health and automatically reprotect if degraded and headroom allows."""
    busy = _pool_operation_active(state_dir, pool)
    if not busy:
        _keep_out_given_up(pool, state_dir, loop_only)
    st = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    if busy and not st["mounted"]:
        # assemble is starting the arrays and is about to mount the pool, or destroy takes it apart.
        st["action"] = "command_in_progress"
        return st
    if _work_in_progress(st) and _lacks_redundancy(st):
        # The command goes on between the read of the state and that of the arrays: only a second look counts.
        st = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    if st["mounted"]:
        _note_use(st, pool, state_dir, loop_only)
    working = _work_in_progress(st)
    if not working and _repairable(st) and _pool_operation_active(state_dir, pool):  # reprotect by hand has no record, others have none yet
        working, st["auto_reprotect_error"] = "command_in_progress", "Another command is at work on the pool. The repair can start when it has ended"
    if working:
        # The command holds the pool's lock: a repair would only wait for it.
        st["action"] = "alert_only" if _lacks_redundancy(st) else working
        return st
    if st.get("pending_replace") or st.get("pending_add") or st.get(relayout_journal.KEY):
        # Only the replace or add itself may change the zones it is moving; reprotect would refuse anyway. A pending
        # split is finished or dropped by a person: `relayout`, or `reprotect` when a drive has failed.
        st["action"] = "alert_only"
        return st
    if _repairable(st):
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
        if not (st["degraded_zones"] or st["missing_zones"] or st.get("failed_zones") or st.get("scrub_due") or st.get("pending_remove") or st.get(convert.KEY)):
            st["action"] = "auto_reprotected"
            return st
        if st["degraded_zones"] or st["missing_zones"]:
            st["auto_reprotect_error"] = "Pool still has degraded or missing zones after reprotection"
    return _classify_monitor_alert(st)


def _classify_monitor_alert(st: dict[str, Any]) -> dict[str, Any]:
    """Assign monitor action for pools that did not complete auto-reprotection."""
    if st["missing_zones"]:
        st["action"] = "alert_only"
        st["critical_missing_zones"] = st["missing_zones"]
    elif st.get("failed_zones"):
        st["action"] = "alert_only"  # md can still call such an array whole, until it has to write to a disk that is gone
    elif st["degraded_zones"] or st.get("pending_reclaim") or st.get(rezone.KEY):
        st["action"] = "alert_only"
        if not st["mounted"]:
            st["auto_reprotect_error"] = "The degraded pool must be mounted for reprotection"
    elif st.get("pending_remove"):
        st["action"] = "removal_in_progress" if st.get("removal_in_progress") else "alert_only"
    elif st.get(convert.KEY):
        st["action"] = "alert_only"  # only a person goes on with a conversion, or goes back
    elif st.get("scrub_due"):
        st["action"] = "alert_only"  # a dirty-degraded start marked zones for checksum scrub
    elif st.get("record_error"):
        st["action"] = "alert_only"  # the next start may not know that a drive is old
    elif not st["mounted"]:
        st["action"] = "alert_only"  # its arrays can be whole although it could not be started
    else:
        st["action"] = "none"
    return st


def _md_slaves(holder: str) -> set[str]:
    """The kernel names of the components of an md device."""
    assert holder and "/" not in holder, "a kernel device name"
    try:
        return set(os.listdir(f"/sys/block/{holder}/slaves"))
    except OSError as exc:
        raise TranscendSysError(f"cannot read the components of /dev/{holder}: {exc}") from exc


def _relayout_helpers() -> dict[str, Any]:
    """The pool primitives that the relayout executor uses."""
    return {
        "read_md_state": read_md_state, "active_md_members": _active_md_members, "drive_present": _drive_present,
        "btrfs_usage": btrfs_usage, "btrfs_device_list": btrfs_device_list, "mounted_fsid": _mounted_fsid,
        "array_uuid": removal.array_uuid, "partition_id": removal._partition_id, "member_md": removal._member_md,
        "holders": quarantine._holders, "slaves": _md_slaves, "waits": rebuild_alias.waits, "evacuate": evacuate_btrfs_device,
        "stop_md_zone": stop_md_zone, "run_cmd": run_cmd, "ensure_tail_partition": _ensure_tail_partition,
        "require_unused_names": rebuild_alias.require_unused_names,
    }


def cmd_relayout(*, pool: str, state_dir: str, loop_only: bool, margin: float = DEFAULT_REBUILD_MARGIN) -> dict[str, Any]:
    """Split the zone whose split adds the most protected capacity, or finish the split an interruption left.
    `relayout_done` in the result names the zone that was split and its pieces, or is None."""
    validate_pool_name(pool, loop_only)
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only, allow_relayout=True)
        if not _is_mounted(state["mountpoint"]):
            raise TranscendSysError(f"pool {pool} must be mounted at {state['mountpoint']} to relayout")
        done = relayout_run.relayout(state, _relayout_helpers(), lambda: save_state(state_dir, pool, state), margin)
        assert relayout_journal.KEY not in state, "a finished relayout leaves no journal"
    status = cmd_status(pool=pool, state_dir=state_dir, loop_only=loop_only)
    status["relayout_done"] = done
    return status


def _usable_slices(state: dict[str, Any], surviving_ids: set[str]) -> dict[int, int]:
    """How many of its slices each zone can be built on: those on drives that are there and that are neither quarantined
    nor failed by md."""
    blocked = faults.excluded(state)
    return {z["zone_idx"]: sum(m["drive_id"] in surviving_ids and (m["drive_id"], m["part_num"]) not in blocked
                               and not m.get("quarantined_slot") for m in z["members"]) for z in state["zones"]}


def _conversion_steps(*, pool: str, state: dict[str, Any], target: str, surviving_ids: set[str], degraded: set[int],
                      margin: float) -> list[int]:
    """The zones to build again for the target redundancy, in order. Refuses when the drives or the room do not suffice,
    for the pool as it will be and at every step on the way."""
    need = min_drives_for_mode(target)
    if len(surviving_ids) < need:
        raise TranscendSysError(f"cannot convert {pool} to {target}: it needs {need} drives and has {len(surviving_ids)}")
    rows = convert.plan(state, target, _usable_slices(state, surviving_ids), degraded)
    if not rows:
        return []
    mountpoint = state["mountpoint"]
    if btrfs_device_count(mountpoint) < 2:
        raise TranscendSysError(f"cannot convert {pool} online: requires >= 2 btrfs zone devices")
    try:
        _check_shrink_headroom(pool=pool, state=dict(state, redundancy=target), surviving_ids=surviving_ids,
                               mountpoint=mountpoint, margin=margin)
    except TranscendSysError as error:
        raise TranscendSysError(f"cannot convert {pool} to {target}: {error}") from error
    used, room = btrfs_usage(mountpoint)["used_bytes"], int(convert.room(state, rows) * margin)
    if used > room:
        raise TranscendSysError(f"cannot convert {pool} to {target}: insufficient room on the way: used={used} room={room}")
    return [zone["zone_idx"] for zone, _ in rows]


def _conversion_stopped(state: dict[str, Any], save: Any, error: TranscendSysError) -> TranscendSysError:
    """What to report when a conversion stops. One that has converted nothing is dropped."""
    if not state.get(convert.KEY):
        return error  # refused before it was recorded
    said = str(error).removesuffix("; run reprotect again")  # this command goes on just as well
    if convert.withdraw(state):
        save()
        return TranscendSysError(f"{said}; nothing was converted, and the pool stays at {state['redundancy']}")
    return TranscendSysError(f"{said}; the conversion is pending, {convert.progress(state)}: {convert.ways_on(state)}")


def _convert_zones(*, pool: str, state: dict[str, Any], target: str, margin: float, save: Any) -> set[str]:
    """Start, continue or turn round the conversion, and build every zone that is left again for the target, one journaled
    and saved zone at a time, until all are whole and have its redundancy. Returns the drives that are there."""
    def steps() -> tuple[set[str], list[int]]:
        """The drives and the arrays as they are now. What md has failed is saved at once: a reboot would lose it."""
        surviving_ids, degraded = save.observe(_surviving_ids_and_degraded)
        _record_member_faults(state, [z for z in state["zones"] if z["zone_idx"] in degraded], save)
        return surviving_ids, _conversion_steps(pool=pool, state=state, target=target, surviving_ids=surviving_ids,
                                                degraded=degraded, margin=margin)

    def repair_headroom() -> None:
        surviving_ids, degraded = save.observe(_surviving_ids_and_degraded)
        _check_shrink_headroom(pool=pool, state=state, surviving_ids=surviving_ids, mountpoint=state["mountpoint"], margin=margin, emptied=degraded)

    pending = state.get(convert.KEY)
    if pending and pending["target"] != target:
        convert.begin(state, target)
        save()
    if state.get(rezone.KEY):
        rezone.finish(state, _drive_present, _active_md_members, save, repair_headroom, resumed=True)
    # One pass builds every zone. Another follows when a zone has lost a slice on the way: that one is built again, or, with
    # too few slices left for the target, leaves the pool. No zone can lose more slices than the pool has drives.
    for passes in range(len(state["drives"]) + 2):
        surviving_ids, todo = steps()
        if not passes:  # also after an interruption: disks can have been attached since
            rebuild_alias.require_own_names(state, state["zones"])
            rebuild_alias.require_unused_names(pool, _upper_zones(dict(state, redundancy=target), surviving_ids))
        if not state.get(convert.KEY):
            convert.begin(state, target)
            save()
        if not todo:
            return surviving_ids
        for idx in todo:
            zone = next(z for z in state["zones"] if z["zone_idx"] == idx)
            rezone.begin(state, zone, surviving_ids, _active_md_members, save, target)
            rezone.finish(state, _drive_present, _active_md_members, save, steps)
    raise TranscendSysError(f"the zones of {pool} keep losing members; inspect its drives")


def _upper_zones(state: dict[str, Any], surviving_ids: set[str]) -> list[dict[str, Any]]:
    """New zones above the highest one where the pool's redundancy can protect them now."""
    online = [DriveSpec(d["drive_id"], d["path"], d["size_bytes"], d.get("serial", "")) for d in state["drives"]
              if d["drive_id"] in surviving_ids]
    return plan_upper_bands(state, online, _subdivide_span)


def _plan_upper_zones(state: dict[str, Any], surviving_ids: set[str]) -> None:
    """Record these new zones."""
    relayout_run.open_zones(state, _upper_zones(state, surviving_ids))


def _open_upper_zones(state: dict[str, Any], save: Any) -> None:
    """Build the recorded new zones, if there are any. Drives that are gone, or that md has put out of every zone, are
    marked first: no zone is opened on them."""
    if state.get(relayout_journal.KEY):
        save.observe(_surviving_ids_and_degraded)
        relayout_run.run(state, _relayout_helpers(), save.plain)


def cmd_set_redundancy(
    *,
    pool: str,
    target_redundancy: str,
    state_dir: str,
    loop_only: bool,
    margin: float = DEFAULT_REBUILD_MARGIN,
) -> dict[str, Any]:
    """Convert pool zones online between SDR and DDR when drives & headroom permit. Running it again after an interruption
    goes on where it stopped; running it with the other redundancy goes back."""
    validate_pool_name(pool, loop_only)
    with pool_lock(state_dir, pool):
        state = _load_operational_state(state_dir, pool, loop_only, converting=True)
        wanted = bool(state.get(convert.KEY)) or state["redundancy"] != target_redundancy
        if (wanted or state.get(relayout_journal.KEY)) and not _is_mounted(state["mountpoint"]):
            raise TranscendSysError(f"pool {pool} must be mounted to convert redundancy")
        save = rezone.journal_saver(state, lambda: save_state(state_dir, pool, state))
        _open_upper_zones(state, save)  # those that an interrupted run has left
        if wanted:
            try:
                surviving_ids = _convert_zones(pool=pool, state=state, target=target_redundancy, margin=margin, save=save)
            except TranscendSysError as error:
                raise _conversion_stopped(state, save, error) from error
            faults.finalize(state)
            convert.commit(state, target_redundancy)
            _plan_upper_zones(state, surviving_ids)
            save.plain()
            _open_upper_zones(state, save)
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
        "load_state": lambda sd, p: _load_operational_state(sd, p, loop_only, allow_removal=True, allow_reclaim=True,
                                                             allow_replace=True, allow_conversion=True),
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


def cmd_destroy(*, pool: str, state_dir: str, loop_only: bool, confirm: bool) -> dict[str, Any]:
    """Unmount a pool, stop its zone arrays, release verified owned partitions, and remove its state."""
    validate_pool_name(pool, loop_only)
    helpers = {
        "pool_lock": pool_lock,
        "load_state": load_state,
        "refresh_device_paths": lambda st: refresh_device_paths(st, loop_only),
        "is_mounted": _is_mounted,
        "drive_present": _drive_present,
    }
    return destroyer.destroy_pool(pool=pool, state_dir=state_dir, confirm=confirm, helpers=helpers)
