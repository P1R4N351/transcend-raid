#!/usr/bin/env python3
"""Safe, ownership-verified teardown for TranscendRAID pools (`destroy --pool <name> --yes`)."""
from __future__ import annotations

import os
import time
from typing import Any

import transcend_service_record as service
from transcend_math import MAX_PARTITIONS
from transcend_rebuild_alias import strange_array
from transcend_sys import (
    operation_timeout_seconds,
    TranscendSysError,
    delete_gpt_partition,
    gpt_partuuids,
    part_path,
    partlabel_path,
    run_cmd,
    running_arrays_holding,
    stop_leftovers,
    stop_md_zone,
)

DELETE_TRIES = 5
DELETE_PAUSE_S = 0.2


def _is_owned_partition(pool: str, drive_id: str, part: dict[str, Any], pdev: str, live_guids: dict[str, str]) -> bool:
    """Confirm pdev carries this pool partition's saved PARTUUID, or unique PARTLABEL when PARTUUID is absent."""
    assert pool and drive_id and pdev, "pool, drive_id, and pdev required"
    pnum = int(part["part_num"])
    saved_uuid = (part.get("partuuid") or "").strip().lower()
    if saved_uuid:
        return (live_guids.get(pdev) or "").strip().lower() == saved_uuid
    label_node = partlabel_path(f"{pool}_{drive_id}_p{pnum}")
    return bool(label_node and os.path.exists(label_node) and os.path.realpath(label_node) == os.path.realpath(pdev))


def _owned_drive_partitions(pool: str, drive: dict[str, Any]) -> list[tuple[int, str]]:
    """Return verified owned (part_num, pdev) pairs sorted descending for one attached drive."""
    assert pool and isinstance(drive, dict), "pool and drive dict required"
    dev_path = drive.get("path") or ""
    live_guids = gpt_partuuids(dev_path)
    parts = sorted(drive.get("partitions") or [], key=lambda rec: int(rec["part_num"]), reverse=True)
    if len(parts) > MAX_PARTITIONS:
        raise TranscendSysError(f"drive {drive.get('drive_id')} records more than {MAX_PARTITIONS} partitions")
    owned: list[tuple[int, str]] = []
    for part in parts:
        pnum = int(part["part_num"])
        pdev = part_path(dev_path, pnum)
        if not os.path.exists(pdev):
            continue
        if not _is_owned_partition(pool, str(drive["drive_id"]), part, pdev, live_guids):
            continue
        owned.append((pnum, pdev))
    return owned


def _still_owned(pool: str, drive: dict[str, Any], pnum: int) -> bool:
    """Whether the drive's name still leads to this partition of the pool. Stopping the arrays and working through the partitions before it takes a while, and another
    disk can have got the name since."""
    try:
        return pnum in dict(_owned_drive_partitions(pool, drive))
    except TranscendSysError:
        return False  # the drive is gone, or the disk that has its name now has no partition table


def _wipe_owned_signatures(pool: str, targets: list[tuple[dict[str, Any], list[tuple[int, str]]]]) -> None:
    """Stop what holds the owned partitions and clear all their signatures before any GPT write triggers udev."""
    all_pdevs = [pdev for _, pairs in targets for _, pdev in pairs]
    if not all_pdevs:
        return
    for device in running_arrays_holding(all_pdevs):
        stop_md_zone(device)  # a zone's array that runs under another name, or an old one on a slice that has left its zone
    stop_leftovers(all_pdevs)
    for drive, pairs in targets:
        for pnum, pdev in pairs:
            if _still_owned(pool, drive, pnum):
                run_cmd(["mdadm", "--zero-superblock", "--force", pdev], check=False)
                run_cmd(["wipefs", "-a", pdev], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    stop_leftovers(all_pdevs)


def _delete_partition_with_retry(pool: str, drive: dict[str, Any], pnum: int) -> bool:
    """Delete one owned GPT partition, retrying transient udev EBUSY holds. False when the drive's name does not lead to it any more: nothing is deleted then."""
    assert pnum >= 1, "valid partition target required"
    for attempt in range(DELETE_TRIES):
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
        if not _still_owned(pool, drive, pnum):
            break
        try:
            delete_gpt_partition(drive["path"], pnum)
            return True
        except TranscendSysError as exc:
            if "is in use (" not in str(exc) or attempt + 1 >= DELETE_TRIES:
                raise
            time.sleep(DELETE_PAUSE_S)
    return False


def _delete_owned_partitions(
    pool: str,
    targets: list[tuple[dict[str, Any], list[tuple[int, str]]]],
    drive_present: Any,
) -> tuple[list[str], list[str]]:
    """Delete verified owned GPT partitions across targets still present on the host. A drive whose name leads to another disk by now counts as detached."""
    released: list[str] = []
    detached: list[str] = []
    for drive, pairs in targets:
        done = drive_present(drive.get("path") or "") and all(_delete_partition_with_retry(pool, drive, pnum) for pnum, _pdev in pairs)
        (released if done else detached).append(str(drive["drive_id"]))
    return released, detached


def _remove_state_files(state_dir: str, pool: str) -> None:
    """Delete <pool>.json, the health check's note beside it, and bounded <pool>-grow-*.bak backup files from state_dir."""
    assert state_dir and pool, "state_dir and pool required"
    for state_file in (os.path.join(state_dir, f"{pool}.json"), service.beside(state_dir, pool)):
        if os.path.exists(state_file):
            os.unlink(state_file)
    if not os.path.isdir(state_dir):
        return
    entries = sorted(os.listdir(state_dir))[:4096]
    prefix = f"{pool}-grow-"
    for name in entries:
        if name.startswith(prefix) and name.endswith(".bak"):
            target = os.path.join(state_dir, name)
            if os.path.isfile(target):
                os.unlink(target)


def _partition_drives(state: dict[str, Any], drive_present: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Split active pool drives into currently present records and skipped drive IDs."""
    active = [d for d in state.get("drives") or [] if d.get("status") not in ("removed", "replaced")]
    present = [d for d in active if drive_present(d.get("path") or "")]
    present_ids = {str(d["drive_id"]) for d in present}
    skipped = [str(d["drive_id"]) for d in active if str(d["drive_id"]) not in present_ids]
    return present, skipped


def destroy_pool(
    *,
    pool: str,
    state_dir: str,
    confirm: bool,
    helpers: dict[str, Any],
) -> dict[str, Any]:
    """Unmount a pool, stop its zone arrays, release verified partitions, and delete its saved state."""
    if not confirm:
        raise TranscendSysError("destroy requires --yes to confirm permanent removal of the pool")
    assert pool and state_dir and isinstance(helpers, dict), "pool, state_dir, and helpers required"
    with helpers["pool_lock"](state_dir, pool):
        state = helpers["load_state"](state_dir, pool)
        helpers["refresh_device_paths"](state)
        mountpoint = state["mountpoint"]
        if helpers["is_mounted"](mountpoint):
            run_cmd(["umount", mountpoint], timeout=operation_timeout_seconds())
        for zone in state.get("zones") or []:
            if not strange_array(zone):
                stop_md_zone(zone["md_path"])
        attached, skipped = _partition_drives(state, helpers["drive_present"])
        targets = [(drive, _owned_drive_partitions(pool, drive)) for drive in attached]
        _wipe_owned_signatures(pool, targets)
        released, detached = _delete_owned_partitions(pool, targets, helpers["drive_present"])
        skipped = sorted(set(skipped) | set(detached))
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
        _remove_state_files(state_dir, pool)
    return {
        "pool": pool,
        "destroyed": True,
        "mountpoint": mountpoint,
        "released_drives": released,
        "skipped_drives": skipped,
    }
