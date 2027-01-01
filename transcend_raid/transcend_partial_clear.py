"""Identify an evacuated array reassembled from the uncleared members of a removal."""
import os
import re
from typing import NamedTuple

import transcend_quarantine as quarantine
import transcend_remove_resume as removal
from transcend_assemble import _md_identity
from transcend_rebind import left_slices
from transcend_rebuild_alias import _verify_failed_slots
from transcend_sys import MD_SYSFS, TranscendSysError, _read_mounts, remove_stopped_zone_link, zone_link_snapshot


class KickedMemberFault(NamedTuple):
    """An additional fault in the identified, already evacuated old array."""
    device: str
    faulty_paths: frozenset[str]
    unheld_paths: frozenset[str] = frozenset()


def _component_holder(paths, signatures, old):
    """Blank members must be free; signed members can be free or share one old holder."""
    by_member = {did: quarantine._holders(path) for did, path in paths.items()}
    holders = set().union(*by_member.values())
    if not holders:
        return None, set()
    if len(holders) != 1 or not re.fullmatch(r"md[0-9]+", next(iter(holders))):
        raise TranscendSysError("multiple or foreign holders on partially cleared removal members")
    if any(held and signatures[did] != old for did, held in by_member.items()):
        raise TranscendSysError("partial clear holder conflicts with journaled component signatures")
    return "/dev/" + next(iter(holders)), {paths[did] for did, held in by_member.items() if held}


def _unheld_slot(path):
    """Identify the old assigned slot on an enrolled, signed but unclaimed component."""
    detail = removal.run_cmd(["mdadm", "--examine", path]).stdout
    roles = re.findall(r"(?m)^[ \t]*Device Role[ \t]*:[ \t]*([^\r\n]+)", detail)
    role = re.fullmatch(r"Active device ([0-9]+)", roles[0].strip()) if len(roles) == 1 else None
    if not role:
        raise TranscendSysError("unassigned partial-clear component lacks an old active slot")
    return int(role.group(1))


def _verified_slots(disk, held, active, width, live):
    """Verify active and failed slot states against this identified array."""
    root = disk / "md"
    if (not active or not active.issubset(held) or live["sync_action"] != "idle"
            or live["degraded"] != width - len(active)
            or {p.name for p in root.glob("dev-*")} != {"dev-" + os.path.basename(p) for p in held}):
        raise TranscendSysError("cannot verify the slot roster on the partially cleared array")
    for path in active:
        flags = set((root / ("dev-" + os.path.basename(path)) / "state").read_text().strip().split(","))
        if "in_sync" not in flags or not flags.issubset({"in_sync", "writemostly"}):
            raise TranscendSysError("partial-clear active slot is not an in-sync survivor")
    return _verify_failed_slots(root, active, held - active, width)


def _kicked_members(disk, device, paths, held, active, width, live):
    """Prove the kernel lost more slots than the journaled clear accounts for."""
    if active == paths:
        raise TranscendSysError("partial-clear array has no separately failed signed component")
    occupied = _verified_slots(disk, held, active, width, live)
    unheld = paths - held
    for path in unheld:
        slot = _unheld_slot(path)
        if slot >= width or slot in occupied:
            raise TranscendSysError("unassigned partial-clear component conflicts with another slot")
        occupied.add(slot)
    return KickedMemberFault(device, frozenset(paths - active), frozenset(unheld))


def _faulted_array(state, zone, disk, array_state, device, paths, held, active, live):
    """Distinguish the last RAID1 slot from an independently failed signed component."""
    if array_state == "write-pending" and held != paths:
        raise TranscendSysError("write-pending partial-clear array lacks a complete held signed roster")
    width = zone["raid_devices"]
    if width != len(zone["members"]):
        raise TranscendSysError("faulted partial-clear array width differs from its enrolled member roster")
    if live["level"] == "raid1":
        if (state.get("redundancy"), width) not in (("sdr", 2), ("ddr", 3)) or len(active) != 1:
            raise TranscendSysError("faulted partial-clear mirror lacks a verified last slot")
        # MD keeps its last mirror member in_sync even after marking the array broken.
        if array_state == "broken" and active == held == paths:
            _verified_slots(disk, held, active, width, live)
            return None
    else:
        minimum = {"raid5": width - 1, "raid6": width - 2}.get(live["level"])
        if minimum is None or len(active) >= minimum:
            raise TranscendSysError("faulted partial-clear array still reports a readable member quorum")
    return _kicked_members(disk, device, paths, held, active, width, live)


def _verify_array(state, zone, pending, device, paths, held, active_members):
    """Return an additional fault only when the old array and every signed slot are proven."""
    disk = MD_SYSFS / os.path.basename(device)
    name = f"{state['pool']}_z{zone['zone_idx']}"
    canonical = zone["md_path"]
    mounted = _read_mounts()
    if (canonical != "/dev/md/" + name or (os.path.lexists(canonical) and os.path.realpath(canonical) != device)
            or device in mounted or paths.intersection(mounted) or quarantine._holders(device) or any(os.path.realpath(p) == device for _, p in
                removal.btrfs_device_list(state["mountpoint"], strict=True))):
        raise TranscendSysError("partial clear holder conflicts with a live or registered array")
    array_state, there = (disk / "md" / "array_state").read_text().strip(), {"/dev/" + p.name for p in (disk / "slaves").iterdir() if p.exists()}
    # A drive that was replaced and is attached again has an old slice with the same UUID. It can be in an array that waits, and to stop that writes nothing.
    beside = left_slices(state) if array_state == "inactive" and there != held else set()
    if any(_md_identity("--examine", path, name) != pending["uuid"] for path in paths) or not held <= there or not there <= held | beside:
        raise TranscendSysError("partial clear holder has unexpected components or MD identity")
    if array_state == "inactive":
        return None  # it can lack some: a drive that was unplugged and plugged in again has its slice in an array of its own
    live = removal.read_md_state(device)
    if (_md_identity("--detail", device, name) != pending["uuid"] or not live["present"]
            or (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"])
            or live["sync_action"] not in ("idle", "resync", "check", "repair")):
        raise TranscendSysError("cannot identify the running partially cleared array")
    active = active_members(device, strict=True)
    if array_state in ("broken", "write-pending"):
        return _faulted_array(state, zone, disk, array_state, device, paths, held, active, live)
    elif array_state not in ("clean", "active", "active-idle", "read-auto", "readonly"):
        raise TranscendSysError("partially cleared array is not in a stable running state")
    elif active == held == paths and live["degraded"] == zone["raid_devices"] - len(paths):
        return None
    return _kicked_members(disk, device, paths, held, active, zone["raid_devices"], live)


def inspect(state, zone, pending, active_members):
    """Distinguish ordinary partial clearing from a verified extra failure on its old MD."""
    if pending.get("phase") != "clear" or pending.get("recovery_uuid"):
        return False, None
    members = {m["drive_id"]: os.path.realpath(m["part_path"]) for m in zone["members"]}
    if (not pending.get("uuid") or not pending.get("parts") or not pending.get("fsid")
            or "remaining" not in pending or set(pending["parts"]) != set(members)):
        return False, None
    signs = removal._checked_members(state, zone, pending)
    old = pending["uuid"]
    kinds = set(signs.values())
    if kinds - {None, old}:
        raise TranscendSysError("foreign MD identity on a journaled partial-clear component")
    if kinds != {None, old}:
        return False, None
    if (len(set(members.values())) != len(zone["members"])
            or len(set(pending["parts"].values())) != len(members)
            or pending.get("fsid") != state.get("btrfs_uuid") or removal._membership(state, zone, pending)):
        raise TranscendSysError("cannot prove the partially cleared zone is evacuated")
    device, held = _component_holder(members, signs, old)
    if device:
        signed = {members[did] for did in members if signs[did] == old}
        try:
            fault = _verify_array(state, zone, pending, device, signed, held, active_members)
            if fault:
                return False, fault
        except OSError as error:
            raise TranscendSysError(f"cannot inspect the partially cleared array: {error}") from error
    return True, device


def release(state, zone, pending, active_members, *, fault=None):
    """Release exactly the verified partial old array before completing journaled clears."""
    evidence = inspect(state, zone, pending, active_members)
    if fault is not None:
        if evidence != (False, fault):
            raise TranscendSysError("partial-clear second fault changed before recovery")
        device = fault.device
    else:
        planned, device = evidence
        if isinstance(device, KickedMemberFault):
            raise removal.lacks_a_disk(zone["md_path"])
        if not planned or not device:
            return
    canonical = zone["md_path"]
    original_link = zone_link_snapshot(canonical, device)
    if inspect(state, zone, pending, active_members) != evidence:
        raise TranscendSysError("partially cleared array changed before stop")
    removal.stop_md_zone(device)
    remove_stopped_zone_link(canonical, original_link)
    if inspect(state, zone, pending, active_members) != (True, None):
        raise TranscendSysError("partially cleared array still has live holders")
