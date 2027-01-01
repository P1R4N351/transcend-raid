"""Hand a still-registered, one-slot degraded reclaim array to ordinary drive replacement."""
from copy import deepcopy
import os

import transcend_quarantine as quarantine
import transcend_reclaim as reclaim
import transcend_remove_resume as removal
from transcend_rebind import _detached, refresh_device_paths
from transcend_sys import TranscendSysError, read_md_state


def _missing_slot(state, receipt, zone):
    """Identify the displaced drive from the receipt or a unique older saved zone assignment. The receipt is enough: a drive that another zone still lists is not saved as failed."""
    slot = receipt.get("displaced")
    candidates = []
    for drive in state["drives"]:
        did = drive["drive_id"]
        if did in receipt["parts"] or slot is None and drive.get("status") not in ("removed", "failed"):
            continue
        for part in drive["partitions"]:
            if (part.get("zone_idx") == zone["zone_idx"] and part["start_byte"] == zone["start_byte"]
                    and part["span_bytes"] == zone["span_bytes"]
                    and (slot is None or slot == {"drive_id": did, "part_num": part["part_num"]})):
                candidates.append((drive, part))
    if len(candidates) != 1:
        raise TranscendSysError("cannot identify exactly one displaced reclaim member")
    return candidates[0]


def _rebind_displaced(state, old_id, target, active_fn, loop_only):
    """A labeled former drive may remain present, provided none of its partitions are active."""
    drive = next(d for d in state["drives"] if d["drive_id"] == old_id)
    drive["status"] = "failed"
    refresh_device_paths(state, loop_only, strict_unlabeled=False)
    matches_path = (target.startswith("/dev/") and "#detached-" not in drive["path"]
                    and os.path.realpath(target) == os.path.realpath(drive["path"]))
    if target != old_id and not matches_path:
        raise TranscendSysError(f"replace {old_id} first: an unfinished repair was filling its place")
    candidates = {os.path.realpath(p["part_path"]) for p in drive["partitions"]
                  if "#detached-" not in p["part_path"]}
    if candidates and any(candidates & active_fn(z["md_path"], strict=True) for z in state["zones"]):
        raise TranscendSysError("original displaced drive has active MD members; refusing handoff")


def _quarantined_slot(state, zone, receipt):
    """Locate an enrolled secondary slot already omitted by an earlier fallback journal."""
    enrolled = set(receipt["parts"])
    saved = {m["drive_id"] for m in zone["members"]}
    if receipt["drive_id"] not in saved:
        enrolled.discard(receipt["drive_id"])
    if saved == enrolled:
        return None
    missing = enrolled - saved
    if (state["redundancy"] != "ddr" or len(missing) != 1 or saved - enrolled
            or len(receipt["parts"]) != zone["raid_devices"]):
        raise TranscendSysError("cannot identify one previously quarantined DDR slot")
    did = missing.pop()
    part = quarantine._omitted(state, zone, receipt).get(did)
    if not part:
        raise TranscendSysError("no quarantine evidence for omitted DDR slot")
    return {"drive_id": did, "part_num": part["part_num"], "part_path": part["part_path"]}


def _signed_survivors(state, zone, receipt, reserved):
    """Bind the saved roster and every present survivor to the original MD signature."""
    members = zone["members"]
    width = zone["raid_devices"]
    guids = receipt["parts"]
    enrolled = set(guids)
    claimant = receipt["drive_id"]
    if claimant not in enrolled or set(guids.values()) & {None, ""} or len(set(guids.values())) != width:
        raise TranscendSysError("incomplete or ambiguous release identities for replacement")
    if claimant not in {m["drive_id"] for m in members}:
        enrolled.remove(claimant)
    if reserved:
        enrolled.remove(reserved["drive_id"])
    present = [m for m in members if not reclaim._detached(m)]
    expected = {os.path.realpath(m["part_path"]) for m in present}
    signs = reclaim._verified_signatures(state, members, receipt, {receipt["md_uuid"]})
    if (len(guids) != width or {m["drive_id"] for m in members} != enrolled
            or len(enrolled) != len(members) or len(present) != len(expected) or set(signs) != expected
            or any(sig != receipt["md_uuid"] for sig in signs.values())):
        raise TranscendSysError("cannot verify original reclaim members for replacement")
    return expected


def _inactive_secondaries(state, zone, receipt, expected, reserved, live, active_fn):
    """Only a previously owned, independently proved inactive component may account for a second slot."""
    active = active_fn(live["real_dev"], strict=True)
    inactive = expected - active
    if reserved and not reclaim._detached(reserved):
        quarantine._guid(state, reserved, receipt)
        path = os.path.realpath(reserved["part_path"])
        if path in active or removal._member_md(path) not in (None, receipt["md_uuid"]):
            raise TranscendSysError("quarantined secondary slot is active or has changed identity")
        inactive.add(path)
    if inactive and (state["redundancy"] != "ddr" or len(inactive) != 1 or
                     not quarantine._can_defer_probe(zone, receipt, next(iter(inactive)), active_fn, require_failed_slot=True)):
        raise TranscendSysError("cannot prove secondary reclaim component is inactive")
    return expected & active


def _registered_survivors(state, zone, receipt, active_fn, clean, reserved):
    """Prove the original device is registered and independently readable before relinquishing its journal."""
    fallback = receipt["fallback"]
    removal._verify_recovery_fs_idle(state, fallback)
    if (not removal._membership(state, zone, fallback) or reclaim._registered_id(state, zone) != receipt["devid"]
            or fallback["uuid"] != receipt["md_uuid"] or fallback["fsid"] != state["btrfs_uuid"]
            or fallback["parts"] != receipt["parts"]):
        raise TranscendSysError("original reclaim device is no longer registered for replacement")
    expected = _signed_survivors(state, zone, receipt, reserved)
    live = read_md_state(zone["md_path"])
    if (not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != receipt["md_uuid"]
            or (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"])):
        raise TranscendSysError("original reclaim array identity or geometry changed during replacement")
    width = zone["raid_devices"]
    expected = _inactive_secondaries(state, zone, receipt, expected, reserved, live, active_fn)
    claimant_stayed = any(m["drive_id"] == receipt["drive_id"] for m in zone["members"])
    if claimant_stayed and (not reserved or len(expected) != width - 1):
        raise TranscendSysError("reclaimed slot did not remain a verified source after the second failure")
    if claimant_stayed or len(expected) < width - 1:
        minimum = {"raid1": 1, "raid6": width - 2}.get(zone["raid_level"], width)
        if (state["redundancy"] != "ddr" or len(expected) < minimum
                or len(quarantine._sync_slots(live["real_dev"], expected, width)) != len(expected)):
            raise TranscendSysError("insufficient verified in-sync survivors for replacement")
    omitted = reclaim.quarantine_members(state, zone, receipt, active_fn, clean=clean)
    live = read_md_state(zone["md_path"])
    active = active_fn(live["real_dev"], strict=True)
    if clean:
        omitted = set()
    if (active - omitted != expected or live["sync_action"] != "idle"
            or live["degraded"] != width - len(active)):
        raise TranscendSysError("original reclaim array is not ready for replacement")


def restore_for_replace(state, old_target, active_fn, loop_only, *, expected=None):
    """Return a prospective or reverified original layout; write nothing in preflight mode."""
    verified = deepcopy(state)
    receipt = verified["pending_reclaim"]
    fallback = receipt.get("fallback") or {}
    if fallback.get("phase") != "evacuate" or fallback.get("recovery_uuid") or verified.get("pending_remove"):
        raise TranscendSysError(reclaim.refusal(state))
    zone = next(z for z in verified["zones"] if z["zone_idx"] == receipt["zone_idx"])
    drive, part = _missing_slot(verified, receipt, zone)
    old_id = drive["drive_id"]
    if verified["redundancy"] == "ddr":
        enrolled = set(receipt["parts"]) - {receipt["drive_id"]}
        for other in verified["drives"]:
            if other["drive_id"] in enrolled and other.get("status") == "removed":
                other["status"] = "failed"  # Refresh its GPT identity, including media returning after a reboot.
    _rebind_displaced(verified, old_id, old_target, active_fn, loop_only)
    reserved = _quarantined_slot(verified, zone, receipt)
    restored = deepcopy(verified)
    target = next(z for z in restored["zones"] if z["zone_idx"] == receipt["zone_idx"])
    target["members"].append({"drive_id": old_id, "part_num": part["part_num"], "part_path": part["part_path"]})
    if reserved:
        did = reserved["drive_id"]
        if any(m["drive_id"] == receipt["drive_id"] for m in zone["members"]):
            # The synced claimant kept its slot; d2 fills the second loss and restores the original width.
            reclaim._part(restored, reserved)["replacement_tail_zone_idx"] = zone["zone_idx"]
        else:
            target["members"].append(dict(reserved, part_path=_detached(reserved["part_path"], did), quarantined_slot=True))
    del restored["pending_reclaim"]
    if expected is not None and restored != expected:
        raise TranscendSysError("reclaim replacement layout changed during preflight")
    _registered_survivors(verified, zone, receipt, active_fn, expected is not None, reserved)
    # Cleanup may record a deferred clear when this exact partition is absent or unwritable.
    for before, after in zip(verified["drives"], restored["drives"]):
        for original, rebound in zip(before["partitions"], after["partitions"]):
            if "quarantine_cleanup" in original:
                rebound["quarantine_cleanup"] = deepcopy(original["quarantine_cleanup"])
            else:
                rebound.pop("quarantine_cleanup", None)
    return restored
