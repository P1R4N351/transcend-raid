"""Retry clearing excluded partitions after fully evacuating their MD zone."""
import os
import re
from pathlib import Path

import transcend_quarantine as quarantine
import transcend_remove_resume as removal
from transcend_sys import MD_SYSFS, TranscendSysError, run_cmd

BTRFS_SYSFS = Path("/sys/fs/btrfs")


def remember_evacuated(state, zone, receipt):
    """The completed evacuation and its FSID/devid are committed with the revised zone roster."""
    for drive in state["drives"]:
        for part in drive["partitions"]:
            record = part.get("quarantine_cleanup") or {}
            if (record.get("md_uuid") == receipt["md_uuid"] and record.get("parts") == receipt["parts"]
                    and record.get("zone_idx") == zone["zone_idx"] and record.get("part_num") == part["part_num"]):
                record["evacuated"] = {"fsid": receipt["fallback"]["fsid"], "devid": receipt["devid"],
                                       "recovery_uuid": receipt["fallback"].get("recovery_uuid")}


def zone_journals(state):
    """The remove and fallback journals both record the surviving Btrfs device IDs."""
    return [j for j in (state.get("pending_remove"), (state.get("pending_reclaim") or {}).get("fallback")) if j]


def _matches_journal_roster(state, actual, devices):
    """During evacuation the journal's own zone may already be unregistered."""
    journals = zone_journals(state)
    if len(journals) != 1:
        return False
    journal = journals[0]
    owner = journal.get("zone_idx")
    remaining = journal.get("remaining") or {}
    zones = {z["zone_idx"]: z for z in state["zones"]}
    if (journal.get("fsid") != state["btrfs_uuid"] or owner not in zones or owner in actual
            or set(remaining) != {str(i) for i in zones if i != owner}):
        return False
    expected = {(remaining[str(i)], actual.get(i, os.path.realpath(z["md_path"]))) for i, z in zones.items() if i != owner}
    return len(expected) == len(remaining) == len(devices) and set(devices) == expected


def _mounted_members(state, recovered=None):
    """A complete Btrfs roster excludes even missing devices before trusting a legacy retirement."""
    fsid = state.get("btrfs_uuid")
    if not fsid or removal._mounted_fsid(state["mountpoint"]) != fsid:
        return None
    removal._verify_recovery_fs_idle(state, {"fsid": fsid})
    devices = removal.btrfs_device_list(state["mountpoint"], strict=True)
    actual = recovered or {}
    expected = {actual.get(z["zone_idx"], os.path.realpath(z["md_path"])) for z in state["zones"]}
    complete = len(expected) == len(state["zones"]) == len(devices) and {path for _, path in devices} == expected
    if not devices or not (complete or (recovered is not None and _matches_journal_roster(state, actual, devices))):
        return None
    ids = {str(devid) for devid, _ in devices}
    info = BTRFS_SYSFS / fsid / "devinfo"
    if len(ids) != len(devices) or {p.name for p in info.iterdir()} != ids:
        return None
    if any((info / devid / "missing").read_text().strip() != "0" for devid in ids):
        return None
    roster = {devid: (path, removal.array_uuid("--detail", path)) for devid, path in devices}
    return roster if len({uuid for path, uuid in roster.values()}) == len(devices) else None


def _release_orphan(state, member, record, registered, *, expected_device=None, before_stop=None):
    """Release a sole proven component of the obsolete array. The kernel refuses a busy stop."""
    path = os.path.realpath(member["part_path"])
    holders = quarantine._holders(path)
    if not holders:
        return expected_device is None
    if len(holders) != 1 or not re.fullmatch(r"md[0-9]+", next(iter(holders))):
        return False
    name = next(iter(holders))
    dev = "/dev/" + name
    if expected_device is not None and dev != expected_device:
        return False
    disk = MD_SYSFS / name
    if dev in registered or quarantine._holders(dev) or {p.name for p in (disk / "slaves").iterdir()} != {os.path.basename(path)}:
        return False
    if removal._member_md(path) != record["md_uuid"]:
        return False
    # Only a parked incremental container can be released. An active or mounted array is never stopped.
    if (disk / "md" / "array_state").read_text().strip() != "inactive":
        return False
    quarantine._guid(state, member, record)
    if before_stop is not None:
        before_stop()
    if run_cmd(["mdadm", "--stop", dev], check=False).returncode:
        return False
    return not quarantine._holders(path)


def _clear_retired(state, did, part, record, roster):
    disks = {path for path, uuid in roster.values()}
    uuids = {uuid for path, uuid in roster.values()}
    if (record["md_uuid"] in uuids or record.get("part_num") != part["part_num"] or
            not record.get("parts", {}).get(did) or part.get("zone_idx") is not None or not part.get("reclaim_failed")):
        return
    if any(m["drive_id"] == did and m["part_num"] == part["part_num"] for z in state["zones"] for m in z["members"]):
        return
    proof = record.get("evacuated")
    if proof:
        if proof["fsid"] != state["btrfs_uuid"]:
            return
        reused = roster.get(proof["devid"])
        if reused:
            new_zone = next((z for z in state["zones"] if z["zone_idx"] == record["zone_idx"]), None)
            # A dropped zone's number can be reassigned to another enrolled MD in the same reprotect.
            if new_zone and (os.path.realpath(new_zone["md_path"]), proof.get("recovery_uuid")) != reused:
                return
    member = dict(part, drive_id=did)
    quarantine._guid(state, member, record)
    if _release_orphan(state, member, record, disks) and quarantine._clear(state, member, record):
        del part["quarantine_cleanup"]


def replay_retired(state):
    """Post-mount maintenance. Unpresentable evidence defers cleanup while the mounted pool remains available."""
    if state.get("pending_reclaim") or state.get("pending_remove"):
        return
    candidates = [(d["drive_id"], p, p["quarantine_cleanup"]) for d in state["drives"] for p in d["partitions"]
                  if p.get("quarantine_cleanup") and not p["part_path"].endswith("#detached-" + d["drive_id"])]
    if not candidates:
        return
    try:
        roster = _mounted_members(state)
    except (OSError, TranscendSysError):
        return
    if roster:
        for did, part, record in candidates:
            try:
                _clear_retired(state, did, part, record, roster)
            except (OSError, TranscendSysError):
                # An unavailable or conflicting identity leaves the record untouched for later inspection/retry.
                continue
