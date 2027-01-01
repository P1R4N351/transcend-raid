"""Retry clearing excluded partitions after fully evacuating their MD zone."""
import os
import re

import transcend_quarantine as quarantine
import transcend_remove_resume as removal
import transcend_sys as storage
from transcend_sys import MD_SYSFS, TranscendSysError, run_cmd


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
    """The remove, fallback and reprotect journals all record the surviving Btrfs device IDs."""
    return [j for j in (state.get("pending_remove"), (state.get("pending_reclaim") or {}).get("fallback"),
                        state.get("pending_reprotect")) if j]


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


def _mounted_members(state, recovered=None, started=()):
    """A complete Btrfs roster excludes even missing devices before trusting a legacy retirement. `started` are the arrays in which assemble has found the pool's
    data. While a replace or an add is unfinished, those are not the arrays of the saved zones: it can have emptied one, or opened another."""
    fsid = state.get("btrfs_uuid")
    if not fsid or removal._mounted_fsid(state["mountpoint"]) != fsid:
        return None
    removal._verify_recovery_fs_idle(state, {"fsid": fsid})
    devices = removal.btrfs_device_list(state["mountpoint"], strict=True)
    actual = recovered or {}
    expected = {actual.get(z["zone_idx"], os.path.realpath(z["md_path"])) for z in state["zones"]}
    paths = {path for _, path in devices}
    complete = len(paths) == len(devices) and (paths == set(started) or len(expected) == len(state["zones"]) and paths == expected)
    if not devices or not (complete or (recovered is not None and _matches_journal_roster(state, actual, devices))):
        return None
    if len({devid for devid, _ in devices}) != len(devices):
        return None
    try:
        storage.verify_btrfs_kernel_roster(state["mountpoint"], fsid, devices)
    except TranscendSysError:
        return None
    roster = {devid: (path, removal.array_uuid("--detail", path)) for devid, path in devices}
    return roster if len({uuid for path, uuid in roster.values()}) == len(devices) else None


def covering(state, entries):
    """Kernel slice name -> (member, record) for retired slices whose holder may be released together. A slice that
    two saved records claim is ambiguous and covers nothing, also when only one of them is among the entries."""
    return {os.path.basename(os.path.realpath(member["part_path"])): (member, record) for member, record in entries
            if not quarantine.contested(state, member)}


def _other_slaves_retired(state, slaves, own, record, covered):
    """Each other slave of the holder is a recorded retired slice of the same obsolete array: its saved PARTUUID
    matches and it still carries that array's signature. One slave without such a record keeps the holder."""
    others = slaves - {own}
    if not others:
        return True
    if not covered or not others.issubset(covered):
        return False
    for name in sorted(others):
        member, other = covered[name]
        if other["md_uuid"] != record["md_uuid"]:
            return False
        quarantine._guid(state, member, other)
        if removal._member_md(os.path.realpath(member["part_path"])) != record["md_uuid"]:
            return False
    return True


def _release_orphan(state, member, record, registered, *, expected_device=None, before_stop=None, covered=None, returned=frozenset()):
    """Release a proven component's inactive holder of the obsolete array. Besides this slice, the holder may hold other
    retired slices of the same array that have a record (`covered`, see covering), and slices that the caller proved to
    have come back with a drive that left the pool (`returned`). Any other slice keeps the holder; it is stopped
    once. The kernel refuses a busy stop. A slice that two saved records claim is never ready for clearing, with or
    without a holder."""
    path = os.path.realpath(member["part_path"])
    if quarantine.contested(state, member):
        return False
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
    slaves = {p.name for p in (disk / "slaves").iterdir()}
    own, back = os.path.basename(path), {os.path.basename(p) for p in returned}
    if dev in registered or quarantine._holders(dev) or own not in slaves or not back.issubset(slaves):
        return False
    if any(removal._member_md(p) != record["md_uuid"] for p in (path, *sorted(returned))):
        return False
    if not _other_slaves_retired(state, slaves - back, own, record, covered):
        return False
    # Only a parked incremental container can be released. An active or mounted array is never stopped.
    if (disk / "md" / "array_state").read_text().strip() != "inactive":
        return False
    quarantine._guid(state, member, record)
    if before_stop is not None:
        before_stop()
    # The proofs took time, and before_stop can save the state: a slice that joined meanwhile has not been judged.
    if not (disk / "slaves").is_dir() or {p.name for p in (disk / "slaves").iterdir()} != slaves:
        return False
    if run_cmd(["mdadm", "--stop", dev], check=False).returncode:
        return False
    return not any(quarantine._holders(p) for p in (path, *sorted(returned)))


def _retirable(state, did, part, record, roster):
    """The record names this unenrolled slice of an array the mounted pool no longer uses, with consistent proof."""
    uuids = {uuid for path, uuid in roster.values()}
    if (record["md_uuid"] in uuids or record.get("part_num") != part["part_num"] or
            not record.get("parts", {}).get(did) or part.get("zone_idx") is not None or not part.get("reclaim_failed")):
        return False
    if any(m["drive_id"] == did and m["part_num"] == part["part_num"] for z in state["zones"] for m in z["members"]):
        return False
    proof = record.get("evacuated")
    if proof:
        if proof["fsid"] != state["btrfs_uuid"]:
            return False
        reused = roster.get(proof["devid"])
        if reused:
            new_zone = next((z for z in state["zones"] if z["zone_idx"] == record["zone_idx"]), None)
            # A dropped zone's number can be reassigned to another enrolled MD in the same reprotect.
            if new_zone and (os.path.realpath(new_zone["md_path"]), proof.get("recovery_uuid")) != reused:
                return False
    return True


def _clear_retired(state, member, part, record, roster, covered):
    disks = {path for path, uuid in roster.values()}
    quarantine._guid(state, member, record)
    if _release_orphan(state, member, record, disks, covered=covered) and quarantine._clear(state, member, record):
        del part["quarantine_cleanup"]


def replay_retired(state):
    """Post-mount maintenance. Unpresentable evidence defers cleanup while the mounted pool remains available."""
    if any(state.get(key) for key in ("pending_reclaim", "pending_remove", "pending_reprotect", "pending_relayout")):
        return
    try:
        located = [(d["drive_id"], p, quarantine.current_path(state, d, p)) for d in state["drives"] for p in d["partitions"]
                   if p.get("quarantine_cleanup")]
    except (OSError, TranscendSysError):
        return
    candidates = [(dict(p, drive_id=did, part_path=path), p, p["quarantine_cleanup"]) for did, p, path in located
                  if not path.endswith("#detached-" + did)]
    if not candidates:
        return
    try:
        roster = _mounted_members(state)
    except (OSError, TranscendSysError):
        return
    if roster:
        # Only slices this replay may clear can share the release of one inactive holder.
        ready = [(member, part, record) for member, part, record in candidates
                 if _retirable(state, member["drive_id"], part, record, roster)]
        covered = covering(state, [(member, record) for member, part, record in ready])
        for member, part, record in ready:
            try:
                _clear_retired(state, member, part, record, roster, covered)
            except (OSError, TranscendSysError):
                # An unavailable or conflicting identity leaves the record untouched for later inspection/retry.
                continue
