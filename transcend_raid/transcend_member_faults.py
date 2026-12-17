"""Slices that md marked faulty are left out of the zone a repair builds, and are then quarantined.

md's verdict on a member is recorded on that member's partition as md_failure = {zone_idx, md_uuid, reason} before
any command that would erase it: evacuating and stopping the old array, or releasing a partially cleared leftover.
Every repair leaves a recorded slice out of the new array, and the record outlives a failed or interrupted repair.
Once the slice is no longer a member of its zone it is quarantined the way the tool already quarantines slices:
reclaim_failed=True and zone_idx=None. Nothing here takes a slice back."""
import itertools
import os

from transcend_sys import MD_SYSFS, TranscendSysError

MAX_ROSTER = 64  # md members read from one array's sysfs roster; a zone has one member per drive


def _partition(state, did, part_num):
    drive = next((d for d in state["drives"] if d["drive_id"] == did), None)
    part = next((p for p in drive["partitions"] if p["part_num"] == part_num), None) if drive else None
    if part is None:
        raise TranscendSysError(f"no partition record for the failed member {did} partition {part_num}")
    return part


def faulty_members(zone, device):
    """(drive_id, part_num) of the zone's members that md marks faulty in device's roster. An array without an md
    directory gives no verdict, as read_md_state counts it absent; a roster that exists but cannot be read stops the
    repair instead of passing for a healthy one."""
    root = MD_SYSFS / os.path.basename(os.path.realpath(device)) / "md"
    names = {os.path.basename(os.path.realpath(m["part_path"])): (m["drive_id"], m["part_num"]) for m in zone["members"]}
    faulty = set()
    try:
        if not root.is_dir():
            return faulty
        entries = sorted(itertools.islice(root.glob("dev-*"), MAX_ROSTER + 1))
        if len(entries) > MAX_ROSTER:
            raise TranscendSysError(f"cannot read the member roster of {device}: {len(entries)} entries")
        for entry in entries:
            flags = set((entry / "state").read_text().strip().split(","))
            key = names.get(entry.name[len("dev-"):])
            if key is not None and "faulty" in flags:
                faulty.add(key)
    except OSError as error:
        raise TranscendSysError(f"cannot read the member states of {device}: {error}") from error
    return faulty


def record_failures(state, zone, keys, reason, md_uuid):
    """Record md_failure on each member's partition; an earlier record stays as it is. True when anything is new."""
    members = {(m["drive_id"], m["part_num"]) for m in zone["members"]}
    changed = False
    for did, part_num in sorted(keys):
        if (did, part_num) not in members:
            raise TranscendSysError(f"failed slice {did} partition {part_num} is not a member of zone {zone['zone_idx']}")
        part = _partition(state, did, part_num)
        if not part.get("md_failure"):
            part["md_failure"] = {"zone_idx": zone["zone_idx"], "md_uuid": md_uuid, "reason": reason}
            changed = True
    return changed


def record_kicked(state, zone, fault, md_uuid):
    """Record the slices a partial-clear fault names: md_faulty when the leftover still holds them, md_unheld when it
    no longer does. True when anything is new."""
    by_path = {os.path.realpath(m["part_path"]): (m["drive_id"], m["part_num"]) for m in zone["members"]}
    unknown = set(fault.faulty_paths) - set(by_path)
    if unknown:
        raise TranscendSysError(f"a failed component of zone {zone['zone_idx']} is not one of its members: "
                                f"{sorted(unknown)}")
    if not fault.unheld_paths <= fault.faulty_paths:
        raise TranscendSysError(f"an unheld component of zone {zone['zone_idx']} is not one of its failed members")
    held = {by_path[path] for path in fault.faulty_paths - fault.unheld_paths}
    unheld = {by_path[path] for path in fault.unheld_paths}
    changed = record_failures(state, zone, held, "md_faulty", md_uuid)
    return record_failures(state, zone, unheld, "md_unheld", md_uuid) or changed


def save_kicked(state, zone, fault, md_uuid, save):
    """Record a partial-clear fault's slices, and save them before the release stops the leftover."""
    if record_kicked(state, zone, fault, md_uuid):
        save()


def copy_verdicts(source, target):
    """Copy each md_failure record of source onto the same partition of target, which keeps an earlier one. True
    when target changed."""
    parts = {(d["drive_id"], p["part_num"]): p for d in target["drives"] for p in d["partitions"]}
    changed = False
    for drive in source["drives"]:
        for part in drive["partitions"]:
            record = part.get("md_failure")
            if not record:
                continue
            dest = parts.get((drive["drive_id"], part["part_num"]))
            if dest is None:
                raise TranscendSysError(f"no saved partition record for the failed member {drive['drive_id']} "
                                        f"partition {part['part_num']}")
            if not dest.get("md_failure"):
                dest["md_failure"] = dict(record)
                changed = True
    return changed


def excluded(state):
    """(drive_id, part_num) of every slice a repair leaves out: quarantined, or recorded as failed by md."""
    return {(d["drive_id"], p["part_num"]) for d in state["drives"] for p in d["partitions"]
            if p.get("reclaim_failed") or p.get("md_failure")}


def _unfinalized(state):
    for drive in state["drives"]:
        for part in drive["partitions"]:
            if part.get("md_failure") and not part.get("reclaim_failed"):
                yield drive["drive_id"], part


def pending_zones(state):
    """Zones that still list a member md failed: a repair must rebuild them without it."""
    members = {(z["zone_idx"], m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]}
    return {part["md_failure"]["zone_idx"] for did, part in _unfinalized(state)
            if (part["md_failure"]["zone_idx"], did, part["part_num"]) in members}


def finalize(state):
    """Quarantine each recorded slice that its zone no longer lists. Returns their (drive_id, part_num)."""
    members = {(z["zone_idx"], m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]}
    done = set()
    for did, part in list(_unfinalized(state)):
        if (part["md_failure"]["zone_idx"], did, part["part_num"]) not in members:
            part["reclaim_failed"] = True
            if part.get("zone_idx") is not None:
                part["left_zone"] = part["zone_idx"]  # assemble recognises its old array by this number
            part["zone_idx"] = None
            done.add((did, part["part_num"]))
    state["unprotected_tails"] = [t for t in state["unprotected_tails"] if (t["drive_id"], t.get("part_num")) not in done]
    return done


def report(state):
    """The recorded slices that a repair has not yet left out, for status."""
    return [{"drive_id": did, "part_num": part["part_num"], "zone_idx": part["md_failure"]["zone_idx"],
             "reason": part["md_failure"]["reason"]} for did, part in _unfinalized(state)]
