"""Reconcile a planned zone evacuation against durable identities after interruption."""
import json
import os
from uuid import uuid4

import transcend_member_faults as faults
import transcend_recovery_identity as recovery

from transcend_assemble import _mounted_fsid, _shared_fsid, assemble_owned_zone
from transcend_math import compute_zone_usable, select_zone_geometry
from transcend_rebind import _partition_inventory, left_slices
from transcend_remove import array_uuid, verify_remove_zone
from transcend_sys import MD_SYSFS, NAMES_ADVICE, OTHER_NAMES, SETTLE_UDEV, md_dev_path, operation_timeout_seconds
from transcend_sys import (TranscendSysError, btrfs_device_list, create_md_zone, own_label, partlabel_path,
                           read_md_state, run_cmd, stop_md_zone, stop_unfinished_arrays, stop_unused_arrays, takes_no_write, wait_md_idle, wake_array, evacuate_btrfs_device)



def _partition_id(pool, member):
    label = f"{pool}_{member['drive_id']}_p{member['part_num']}"
    path = member["part_path"]
    identifier = run_cmd(["lsblk", "--nodeps", "--raw", "--noheadings", "--output", "PARTUUID", path], check=False).stdout.strip()
    if not identifier or len(identifier.split()) != 1:
        raise TranscendSysError(f"ambiguous or absent PARTUUID at {path}")
    if partlabel_path(label, {identifier.lower()}) != os.path.realpath(path):
        raise TranscendSysError(f"cannot identify removal partition {label} at {path}")
    return identifier


def _last_look(pending, members):
    """mdadm --create writes to every slice that it is given, whatever is on it. The slices are looked at and cleared one after another, so by then the look at the
    first one is dozens of program calls old, and another disk can have got its name. So one listing shows them all again, right before."""
    now = {row["path"]: row.get("partuuid") for row in _partition_inventory()}
    for member in members:
        path, saved = os.path.realpath(member["part_path"]), (pending.get("parts") or {}).get(member["drive_id"])
        if saved and now.get(path) != saved:
            raise TranscendSysError(f"{path} is another partition now than when the command began: {OTHER_NAMES}")


def _member_md(path):
    """Distinguish an already-cleared partition from an unreadable or foreign signature."""
    raw = run_cmd(["wipefs", "--no-act", "--json", "--output", "TYPE", path]).stdout
    types = {entry["type"] for entry in (json.loads(raw)["signatures"] or [])}
    if not types:
        return None
    if types != {"linux_raid_member"}:
        raise TranscendSysError(f"unexpected partition signatures at {path}: {types}")
    return array_uuid("--examine", path)


def _membership(state, zone, pending):
    """Verify the remaining mounted devices by stable Btrfs devid and rebased md path."""
    mountpoint = state["mountpoint"]
    expected = pending["fsid"]
    if _mounted_fsid(mountpoint) != expected:
        raise TranscendSysError(f"removal destination is not filesystem {expected}")
    others = {str(z["zone_idx"]): os.path.realpath(z["md_path"]) for z in state["zones"] if z != zone}
    all_devices = dict(btrfs_device_list(mountpoint, strict=True))
    if set(others) != set(pending["remaining"]):
        raise TranscendSysError("unexpected saved zones during removal")
    for idx, devid in pending["remaining"].items():
        if all_devices.get(devid) != others.get(idx):
            raise TranscendSysError(f"remaining Btrfs device {devid} changed at zone {idx}. {NAMES_ADVICE}")
    additional = [path for devid, path in all_devices.items() if devid not in pending["remaining"].values()]
    if additional and additional != [os.path.realpath(zone["md_path"])]:
        raise TranscendSysError(f"unidentified Btrfs device during removal: {additional}. {NAMES_ADVICE}")
    return bool(additional)


def begin(state, zone, drive_id, old_uuid):
    """Persist this receipt before evacuation; also upgrade an old UUID-only checkpoint."""
    others = {str(z["zone_idx"]): os.path.realpath(z["md_path"]) for z in state["zones"] if z != zone}
    fsid = _shared_fsid(state["pool"], list(others.values()), state.get("btrfs_uuid"))
    registered = {path: devid for devid, path in btrfs_device_list(state["mountpoint"], strict=True)}
    if not others or any(path not in registered for path in others.values()):
        raise TranscendSysError("cannot establish surviving Btrfs devices for interrupted removal")
    ids = {}
    for member in zone["members"]:
        ids[member["drive_id"]] = _partition_id(state["pool"], member)
        if _member_md(member["part_path"]) != old_uuid:
            raise TranscendSysError("original md metadata no longer proves membership; preserve images and inspect the original UUID before recovering")
    if len(set(ids.values())) != len(ids):
        raise TranscendSysError("duplicated GPT identity among removal components")
    random = uuid4().hex
    pending = {"drive_id": drive_id, "zone_idx": zone["zone_idx"], "uuid": old_uuid,
               "new_uuid": ":".join(random[n:n+8] for n in range(0, 32, 8)), "phase": "evacuate",
               "fsid": fsid, "parts": ids, "remaining": {i: registered[path] for i, path in others.items()}}
    _membership(state, zone, pending)
    return pending


def _rebuilt_for_members(state, zone, member_ids, geometry=None):
    """Build target zone for an explicit survivor subset using refreshed member paths. geometry is the level and the width
    that a journal recorded with the array; without them the pool's redundancy decides."""
    allowed = set(member_ids)
    survivors = [m for m in zone["members"] if m["drive_id"] in allowed]
    geom = geometry or select_zone_geometry(len(survivors), state["redundancy"])
    if not geom or len(survivors) != len(allowed):
        return None
    level, width = geom
    return dict(zone, members=survivors, raid_level=level, raid_devices=width,
                usable_bytes=compute_zone_usable(zone["span_bytes"], level, width))


def rebuilt_zone(state, zone, drive_id):
    survivors = [m for m in zone["members"] if m["drive_id"] != drive_id]
    geom = select_zone_geometry(len(survivors), state["redundancy"])
    if not geom:
        return None
    level, width = geom
    return dict(zone, members=survivors, raid_level=level, raid_devices=width,
                usable_bytes=compute_zone_usable(zone["span_bytes"], level, width))


def _checked_members(state, zone, pending):
    result = {}
    for member in zone["members"]:
        did = member["drive_id"]
        if member["part_path"].endswith("#detached-" + did):
            raise TranscendSysError(f"{did} is not attached, so the removal cannot go on. Attach it and run remove again, or run reprotect: it gives the removal up and "
                                    f"builds zone {zone['zone_idx']} from the drives that are attached")
        if _partition_id(state["pool"], member) != pending["parts"][did]:
            raise TranscendSysError(f"partition identity changed for {did}; refusing writes")
        result[did] = _member_md(member["part_path"])
    return result


def lacks_a_disk(md_path):
    """The error for the array of a zone that holds no data, when md has put a disk out of it. A disk that comes back does not get into it again."""
    return TranscendSysError(f"{md_path} lacks one of its disks. That disk may have failed: see the kernel log. Run reprotect: "
                             "it builds the zone again from the drives that still work, and gives the removal up")


def _require_own_name(zone):
    """An array of another pool can have the zone's name, on disks that were attached later. The zone's new array cannot get it then."""
    from transcend_rebuild_alias import strange_array  # it imports this module
    if strange := strange_array(zone):
        raise TranscendSysError(strange)


def _clear_slice(path):
    try:
        run_cmd(["mdadm", "--zero-superblock", path])
    except TranscendSysError as error:
        raise takes_no_write(error, "run reprotect: it builds the zone from the drives that are attached, and gives the removal up") from error


def _clear_old_zone(state, zone, pending, active_members):
    import transcend_partial_clear
    if _membership(state, zone, pending):
        raise TranscendSysError("original zone is still registered; refusing to clear it")
    transcend_partial_clear.release(state, zone, pending, active_members)
    live = read_md_state(zone["md_path"])
    if live["present"]:
        expected, active = {os.path.realpath(m["part_path"]) for m in zone["members"]}, active_members(live["real_dev"], strict=True)
        if array_uuid("--detail", live["real_dev"]) != pending["uuid"] or active - expected:
            raise TranscendSysError("original md identity changed before stop")
        if active != expected:
            raise lacks_a_disk(zone["md_path"])
        stop_md_zone(zone["md_path"])
        if read_md_state(zone["md_path"])["present"]:
            raise TranscendSysError("original md array is still active")
    signatures = _checked_members(state, zone, pending)
    if any(value not in (None, pending["uuid"]) for value in signatures.values()):
        raise TranscendSysError("unexpected md UUID during removal")
    stop_unused_arrays([member["part_path"] for member in zone["members"]])  # after a restart it can run, or wait, without the zone's name
    for member in zone["members"]:
        did = member["drive_id"]
        if signatures[did] is not None:
            if _partition_id(state["pool"], member) != pending["parts"][did] or _member_md(member["part_path"]) != pending["uuid"]:
                raise TranscendSysError(f"original md partition changed at {member['part_path']}")
            _clear_slice(member["part_path"])
    if any(_checked_members(state, zone, pending).values()):
        raise TranscendSysError("old md signatures remain after clear")


def _restart_partial(state, old, target, pending, active_members, signatures, live, registered):
    """Clear only this transaction's incomplete, unregistered new array."""
    expected = pending["new_uuid"]
    paths = [m["part_path"] for m in target["members"]]
    if registered or pending["phase"] != "rebuild":
        raise TranscendSysError("partial replacement has uncertain Btrfs membership; refusing to clear it")
    if live["present"]:
        active = active_members(live["real_dev"], strict=True)
        if array_uuid("--detail", live["real_dev"]) != expected or not active or not active.issubset(paths):
            raise TranscendSysError("cannot identify partial replacement array")
        stop_md_zone(target["md_path"])
        live = read_md_state(target["md_path"])
        if live["present"]:
            raise TranscendSysError("partial replacement is still active")
    stop_unused_arrays(paths)  # when the machine starts, udev makes an inactive array of what is there. One in use stays, and then mdadm clears nothing
    for m in target["members"]:
        did = m["drive_id"]
        if signatures[did] == expected:
            if _membership(state, old, pending) or _partition_id(state["pool"], m) != pending["parts"][did]:
                raise TranscendSysError("partial replacement partition identity or membership changed")
            if _member_md(m["part_path"]) != expected:
                raise TranscendSysError("partial replacement md UUID changed")
            _clear_slice(m["part_path"])
    signatures = _checked_members(state, old, pending)
    if any(signatures.values()):
        raise TranscendSysError("partial replacement metadata remains")
    return signatures, live


def _prepare_blank_rebuild(state, old, pending, signatures=None, registered=False):
    """A parked inactive MD may have a name reservation before a live array exists: one of a slice with a record, or of any other that no zone lists."""
    if registered or (signatures and any(signatures.values())):
        return
    from transcend_rebuild_alias import free_names, release_parked_rebuild_name
    try:
        release_parked_rebuild_name(state, old, pending)
        free_names(state, [old["md_path"]])
    except OSError as error:
        raise TranscendSysError(f"cannot verify the reserved rebuild name: {error}") from error


def _verify_build(target, active_members):
    """The array that md has built for this zone, before Btrfs gets it. A disk that md put out of it meanwhile is not in it when the command is run again either."""
    live = read_md_state(target["md_path"])
    if (live["level"], live["raid_disks"], live["sync_action"]) != (target["raid_level"], target["raid_devices"], "idle"):
        raise TranscendSysError("replacement array geometry does not match the journal")
    if live["degraded"] or active_members(live["real_dev"], strict=True) != {m["part_path"] for m in target["members"]}:
        raise lacks_a_disk(target["md_path"])


def _started_again(state, target, paths, pending, registered):
    """Start the array that was made before. It cannot run when another drive failed while md filled its last member: then two are missing. It holds nothing until
    the phase "add", so before that such an array is made anew."""
    stop_unused_arrays(paths)  # udev has started it under another name, or could not start it. One in use stays, and then mdadm says so
    run_cmd(["mdadm", "--assemble", "--run", f"--uuid={pending['new_uuid']}", target["md_path"], *paths], check=registered or pending["phase"] != "rebuild")
    run_cmd(SETTLE_UDEV)
    return read_md_state(target["md_path"])


def _rebuild(state, old, target, pending, active_members, save):
    expected = pending["new_uuid"]
    paths = [m["part_path"] for m in target["members"]]
    signatures = _checked_members(state, old, pending)
    if signatures.pop(pending["drive_id"]) is not None or any(v not in (None, expected) for v in signatures.values()):
        raise TranscendSysError("foreign or old md metadata in replacement zone")
    registered = _membership(state, old, pending)
    _prepare_blank_rebuild(state, old, pending, signatures, registered)
    live = read_md_state(target["md_path"])
    if not live["present"] and None not in signatures.values():
        live = _started_again(state, target, paths, pending, registered)
    if expected in signatures.values() and (None in signatures.values() or not live["present"]):
        signatures, live = _restart_partial(state, old, target, pending, active_members, signatures, live, registered)
        _prepare_blank_rebuild(state, old, pending, signatures, registered)
    if not live["present"]:
        if any(signatures.values()) or registered:
            raise TranscendSysError("incomplete replacement md identity; preserve components")
        _last_look(pending, target["members"])
        create_md_zone(target["md_path"], target["raid_level"], paths, md_uuid=expected,
                       use_bitmap=(target["span_bytes"] >= 32 * 1024 * 1024), members_cleared=True)
    live = read_md_state(target["md_path"])
    if not live["present"] or array_uuid("--detail", live["real_dev"]) != expected:
        raise TranscendSysError("replacement md identity not verified")
    real = live["real_dev"]
    wait_md_idle(real)
    _verify_build(target, active_members)
    if pending["phase"] != "add":
        pending["phase"] = "add"
        save()
    if not registered and not _membership(state, old, pending):
        run_cmd(["wipefs", "-a", real])
        run_cmd(["btrfs", "device", "add", "-f", "--nodiscard", real, state["mountpoint"]], timeout=operation_timeout_seconds())
    if not _membership(state, old, pending) or verify_remove_zone(target, state["mountpoint"], active_members) != expected:
        raise TranscendSysError("replacement Btrfs registration readback failed")
    target["real_dev"] = real


def _empty(state, zone):
    """Move the zone's data to the other zones. Too full a pool loses nothing by it, but it takes no other change until the removal has ended, so the user is told the way on."""
    try:
        evacuate_btrfs_device(os.path.realpath(zone["md_path"]), state["mountpoint"])
    except TranscendSysError as error:
        if not str(error).rstrip().casefold().endswith(": no space left on device"):
            raise
        raise TranscendSysError(f"{error}; the pool is too full to empty zone {zone['zone_idx']}. Delete files or move them away, then run remove again. Until it has ended, "
                                "the pool takes no other change") from error


def process_zone(state, zone, active_members, save):
    """Repeatable phases reconcile command effects even when the next state write was lost."""
    pending = state["pending_remove"]
    if pending.get("recovery_uuid") or pending.get("recovery_member_ids"):
        raise TranscendSysError("drive failure recovery is journaled; run reprotect to resume it")
    _require_own_name(zone)
    if pending["phase"] == "evacuate":
        if _membership(state, zone, pending):
            if verify_remove_zone(zone, state["mountpoint"], active_members) != pending["uuid"]:
                raise TranscendSysError("original md UUID changed before evacuation")
            _empty(state, zone)
        if _membership(state, zone, pending):
            raise TranscendSysError("Btrfs still registers the old zone after evacuation")
        pending["phase"] = "clear"
        save()
    if pending["phase"] == "clear":
        _clear_old_zone(state, zone, pending, active_members)
        pending["phase"] = "rebuild"
        save()
    if pending["phase"] not in ("rebuild", "add"):
        raise TranscendSysError(f"unknown removal phase {pending['phase']}")
    target = rebuilt_zone(state, zone, pending["drive_id"])
    if target:
        _rebuild(state, zone, target, pending, active_members, save)
    else:
        for m in zone["members"]:
            if m["drive_id"] == pending["drive_id"]:
                continue
            drive = next(d for d in state["drives"] if d["drive_id"] == m["drive_id"])
            part = next(p for p in drive["partitions"] if p["part_num"] == m["part_num"])
            part["zone_idx"] = None
            state["unprotected_tails"].append(dict(m, start_byte=zone["start_byte"], span_bytes=zone["span_bytes"]))
    return target


def _pending_boot_target(state, zone, parts, pending):
    """Select (zone, candidate_parts, expected_md_uuid) for cold-boot assembly, or None."""
    if pending.get("recovery_uuid") and pending.get("recovery_member_ids"):
        target = _rebuilt_for_members(state, zone, pending["recovery_member_ids"], pending.get("recovery_geometry"))
        if target is None:
            return None
        if pending.get("attached_recovery_fault") and pending.get("phase") == "clear":
            from transcend_recovery_successor import inactive_clear_target
            if inactive_clear_target(state, zone, pending, target):
                return None
        return target, [m["part_path"] for m in target["members"]], pending["recovery_uuid"]
    phase = pending.get("phase", "evacuate")
    if phase == "clear":
        return None
    if phase in ("rebuild", "add"):
        target = rebuilt_zone(state, zone, pending["drive_id"])
        if phase == "rebuild" or target is None:
            return None
        return target, [m["part_path"] for m in target["members"]], pending["new_uuid"]
    if phase == "evacuate":
        return zone, parts, pending["uuid"]
    raise TranscendSysError(f"unknown pending removal phase {phase}")


def pending_boot_device(state, zone, parts, active_members, loop_only, start=None):
    """An evacuated or blank replacement array is never a Btrfs mount candidate."""
    pending = state["pending_remove"]
    chosen = _pending_boot_target(state, zone, parts, pending)
    if chosen is None:
        return None
    zone, parts, expected = chosen
    owned = [p for p in parts if os.path.exists(p) and _member_md(p) == expected]
    if not owned:
        return None
    device = assemble_owned_zone(state["pool"], zone, owned, active_members, loop_only, start=start)
    if not device:
        return None
    if array_uuid("--detail", device) != expected:
        raise TranscendSysError("wrong md UUID on pending boot device")
    fs = run_cmd(["blkid", "-p", "-o", "export", device], check=False)
    fields = dict(line.split("=", 1) for line in fs.stdout.splitlines() if "=" in line)
    if fs.returncode == 2 and not fields.get("TYPE"):
        return None
    if fs.returncode or fields.get("TYPE") != "btrfs" or fields.get("LABEL") != state["pool"]:
        raise TranscendSysError(f"unexpected filesystem on pending device {device}")
    if pending.get("fsid") and fields.get("UUID") != pending["fsid"]:
        raise TranscendSysError("foreign Btrfs filesystem on pending boot device")
    return device


def _other_zone_has_all_members(zone, active_members):
    """MD maintenance on an intact array does not establish a drive failure."""
    live = read_md_state(zone["md_path"])
    expected = {os.path.realpath(m["part_path"]) for m in zone["members"]}
    return (
        live["present"] and live["degraded"] == 0
        and expected.issubset(active_members(live["real_dev"], strict=True))
    )


class PlannedRemovalSync(TranscendSysError):
    """The journaled new array has all its intended slots and is still building."""


class NotRebuilt(TranscendSysError):
    """The zone of an interrupted removal could not be brought back into the filesystem. It holds no data unless it is there already."""


def _assigned_build_slots(real_dev, paths, width):
    root = MD_SYSFS / os.path.basename(real_dev) / "md"
    slots = set()
    for path in paths:
        member = root / ("dev-" + os.path.basename(path))
        try:
            slot = (member / "slot").read_text().strip()
            flags = set((member / "state").read_text().strip().split(","))
        except OSError as exc:
            raise TranscendSysError(f"cannot verify initial MD build slot at {member}: {exc}") from exc
        if not slot.isdecimal() or "faulty" in flags or not flags.intersection({"in_sync", "spare"}):
            raise TranscendSysError(f"unproven initial MD build slot at {member}; retry removal")
        slots.add(int(slot))
    if slots != set(range(width)):
        raise TranscendSysError("initial MD build does not occupy every planned slot; retry removal")


def _is_planned_sync(state, zone, live, active_members):
    pending = state["pending_remove"]
    if pending.get("phase") != "rebuild" or live["sync_action"] not in ("resync", "recover"):
        return False
    target = rebuilt_zone(state, zone, pending["drive_id"])
    uuid = pending.get("new_uuid")
    if (not target or not uuid or array_uuid("--detail", live["real_dev"]) != uuid or
            (live["level"], live["raid_disks"]) != (target["raid_level"], target["raid_devices"])):
        raise TranscendSysError("cannot verify the planned MD build geometry or identity; retry removal")
    expected = {os.path.realpath(m["part_path"]) for m in target["members"]}
    active = active_members(live["real_dev"], strict=True)
    if not active or not active.issubset(expected):
        raise TranscendSysError("unexpected components in the planned MD build; retry removal")
    if active != expected:
        return False
    for member in target["members"]:
        guid = pending.get("parts", {}).get(member["drive_id"])
        if (not guid or _partition_id(state["pool"], member) != guid
                or _member_md(member["part_path"]) != uuid):
            raise TranscendSysError("cannot verify a planned MD build component; retry removal")
    _assigned_build_slots(live["real_dev"], active, target["raid_devices"])
    return True


def _pool_degraded_during_remove(state, drive_present_fn, active_members):
    """Return a verified additional fault, or False when planned removal can continue."""
    import transcend_partial_clear
    pending = state["pending_remove"]
    zidx = pending.get("zone_idx")
    for drv in state["drives"]:
        if drv.get("status") in ("removed", "replaced"):
            continue
        if drv.get("status") == "failed" or not drive_present_fn(drv["path"]):
            return True
    syncing = False
    other_zone_failed = False
    for zone in state["zones"]:
        if zone["zone_idx"] == zidx:
            planned, holder = transcend_partial_clear.inspect(state, zone, pending, active_members)
            if planned:
                continue
            if isinstance(holder, transcend_partial_clear.KickedMemberFault):
                return holder
            live = read_md_state(zone["md_path"])
            if live["present"] and live["degraded"] > 0 and array_uuid("--detail", live["real_dev"]) == pending.get("new_uuid"):
                wake_array(live["real_dev"])  # after a restart md holds the build of the new array back, and that looked like a drive that has failed
                live = read_md_state(zone["md_path"])
            if live["present"] and live["degraded"] > 0:
                if not _is_planned_sync(state, zone, live, active_members):
                    return True
                syncing = True
        elif not _other_zone_has_all_members(zone, active_members):
            other_zone_failed = True
    if other_zone_failed:
        return True
    if syncing:
        raise PlannedRemovalSync("planned removal array is syncing; retry the planned removal after sync completes")
    return False


def _normalize_pending_metadata(state, zone, pending, save):
    """Backfill fsid and remaining devid map on legacy UUID-only checkpoints."""
    if pending.get("fsid") and "remaining" in pending:
        return pending
    others = {str(z["zone_idx"]): os.path.realpath(z["md_path"]) for z in state["zones"] if z != zone}
    fsid = pending.get("fsid") or _shared_fsid(state["pool"], list(others.values()), state.get("btrfs_uuid"))
    registered = {path: devid for devid, path in btrfs_device_list(state["mountpoint"], strict=True)}
    if not others or any(path not in registered for path in others.values()):
        raise TranscendSysError("cannot establish surviving Btrfs devices during degraded checkpoint recovery")
    pending["fsid"] = fsid
    pending["remaining"] = {idx: registered[path] for idx, path in others.items()}
    save()
    return pending


def _surviving_zone_members(state, zone, drive_present_fn, active_members):
    """Keep present members whose drives did not fail in other active zones."""
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    other_active = {}
    for other in state["zones"]:
        if other["zone_idx"] == zone["zone_idx"]:
            continue
        st = read_md_state(other["md_path"])
        if st["present"]:
            other_active[other["zone_idx"]] = active_members(st["real_dev"], strict=True)
    blocked = faults.excluded(state)
    survivors = []
    for member in zone["members"]:
        did = member["drive_id"]
        drv = drive_by_id.get(did)
        if (did, member["part_num"]) in blocked:
            continue  # md failed this slice, or it is quarantined
        if not drv or drv.get("status") in ("removed", "replaced", "failed") or not drive_present_fn(drv["path"]):
            continue
        by_lbl = partlabel_path(*own_label(state, did, member["part_num"]))
        if not by_lbl or not os.path.exists(by_lbl):
            continue
        dzs = [
            (other["zone_idx"], m["part_path"]) for other in state["zones"]
            if other["zone_idx"] in other_active for m in other["members"] if m["drive_id"] == did
        ]
        if dzs and all(os.path.realpath(p) not in other_active[idx] for idx, p in dzs):
            continue
        survivors.append(dict(member, part_path=by_lbl))
    return survivors


def _reconcile_registered_zone(state, zone, pending, drive_present_fn, active_members):
    """Admit an already-registered pending zone (old, planned rebuild, or recovery)."""
    live = read_md_state(zone["md_path"])
    if not live["present"] or live["sync_action"] != "idle":
        raise TranscendSysError(f"registered Btrfs zone {zone['md_path']} is missing or syncing")
    live_uuid = array_uuid("--detail", live["real_dev"])
    if pending.get("recovery_uuid") or pending.get("recovery_member_ids"):
        target = recovery.target_for_receipt(state, zone, pending)
        if live_uuid != pending["recovery_uuid"]:
            raise TranscendSysError("registered array differs from the committed recovery UUID")
    elif live_uuid == pending.get("uuid"):
        target = zone
    elif live_uuid and live_uuid == pending.get("new_uuid"):
        target = rebuilt_zone(state, zone, pending["drive_id"])
    else:
        target = None
    if target is not None:
        recovery.verify_device(state, target, pending, live["real_dev"], live_uuid, active_members, registered=True)
        return dict(target, real_dev=live["real_dev"])
    raise TranscendSysError(f"unrecognized md UUID {live_uuid} on registered pending zone {zone['md_path']}")


def _stop_evacuated_array(zone, allowed_uuids, active_members):
    """Verify identity and stop an already-evacuated pending md array if still active."""
    live = read_md_state(zone["md_path"])
    if not live["present"]:
        return
    expected = {os.path.realpath(m["part_path"]) for m in zone["members"]}
    live_uuid = array_uuid("--detail", live["real_dev"])
    active = active_members(live["real_dev"], strict=True)
    if live_uuid not in allowed_uuids or not active.issubset(expected):
        raise TranscendSysError(f"evacuated zone md identity mismatch on {zone['md_path']}")
    stop_md_zone(zone["md_path"])
    if read_md_state(zone["md_path"])["present"]:
        raise TranscendSysError(f"evacuated md array {zone['md_path']} is still active")


def _evacuated_components(state, zone, pending, allowed_uuids, drive_present_fn):
    """Verify PARTUUID + md UUID on all present zone members before clearing superblocks."""
    drive_by_id = {d["drive_id"]: d for d in state["drives"]}
    parts_map = pending.get("parts") or {}
    ids = [m["drive_id"] for m in zone["members"]]
    if "parts" in pending and (not all(parts_map.get(d) for d in ids) or len({parts_map[d] for d in ids}) != len(ids)):
        raise TranscendSysError("incomplete or ambiguous partition identities in the evacuation journal")
    to_clear = []
    for member in zone["members"]:
        did = member["drive_id"]
        by_lbl = partlabel_path(*own_label(state, did, member["part_num"]))
        if not by_lbl or not os.path.exists(by_lbl):
            if did in drive_by_id and drive_present_fn(drive_by_id[did]["path"]):
                raise TranscendSysError(f"present drive {did} lost GPT label during degraded checkpoint recovery")
            continue
        m_lbl = dict(member, part_path=by_lbl)
        if did in parts_map and _partition_id(state["pool"], m_lbl) != parts_map[did]:
            raise TranscendSysError(f"partition identity changed for {did}; refusing recovery writes")
        sig = _member_md(by_lbl)
        if sig not in allowed_uuids and sig is not None:
            raise TranscendSysError(f"unexpected md UUID {sig} during degraded checkpoint recovery")
        if sig is not None:
            to_clear.append((did, m_lbl, sig))
    return to_clear


def _clear_evacuated_members(state, zone, pending, allowed_uuids, drive_present_fn):
    parts_map = pending.get("parts") or {}
    to_clear = _evacuated_components(state, zone, pending, allowed_uuids, drive_present_fn)
    own = {os.path.realpath(member["part_path"]) for _, member, _ in to_clear}
    # When the power fails between two of these clears, udev makes an array of what is left at the start. It waits, and mdadm clears no slice that an array holds.
    stop_unfinished_arrays(sorted(own), lambda part: part in own or part in left_slices(state))
    for did, m_lbl, expected_sig in to_clear:
        if (did in parts_map and _partition_id(state["pool"], m_lbl) != parts_map[did]) or _member_md(m_lbl["part_path"]) != expected_sig:
            raise TranscendSysError(f"partition changed before superblock wipe at {m_lbl['part_path']}")
        run_cmd(["mdadm", "--zero-superblock", m_lbl["part_path"]])
        if _member_md(m_lbl["part_path"]) is not None:
            raise TranscendSysError(f"old md signature remains at {m_lbl['part_path']}")


def _save_survivor_checkpoint(pending, surv_members, save):
    """Persist the UUID and enrolled members before any new array can be created."""
    surv_ids = [m["drive_id"] for m in surv_members]
    if pending.get("recovery_uuid"):
        if pending.get("recovery_member_ids") != surv_ids:
            raise TranscendSysError("survivors differ from the committed recovery roster")
        return
    rnd = uuid4().hex
    pending["recovery_uuid"] = ":".join(rnd[n:n+8] for n in range(0, 32, 8))
    pending["recovery_member_ids"] = surv_ids
    save()



def _release_linked_retired_zone(state, zone, pending, drive_present_fn, active_members, save):
    """A linked inactive holder has no readable MD geometry; prove and release it first."""
    from transcend_rebuild_alias import linked_retired_claim, release_parked_rebuild_name
    if not linked_retired_claim(state, zone):
        return
    members = _surviving_zone_members(state, zone, drive_present_fn, active_members)
    if not select_zone_geometry(len(members), state["redundancy"]):
        raise TranscendSysError("too few survivors to verify the parked recovery name")
    draft = dict(pending)
    if not draft.get("recovery_uuid"):
        _save_survivor_checkpoint(draft, members, lambda: None)
    if pending is state.get("pending_remove"):
        proof_state = dict(state, pending_remove=draft)
    elif pending is (state.get("pending_reclaim") or {}).get("fallback"):
        proof_state = dict(state, pending_reclaim=dict(state["pending_reclaim"], fallback=draft))
    else:
        raise TranscendSysError("cannot identify the linked zone's owner checkpoint")

    def persist():
        pending.update(draft)
        save()

    release_parked_rebuild_name(proof_state, zone, draft, before_stop=persist)


def _release_unprotected_tails(state, zone, members):
    for member in members:
        state["unprotected_tails"].append(dict(member, start_byte=zone["start_byte"], span_bytes=zone["span_bytes"]))


def _prepare_committed_zone(state, zone, pending, allowed, drive_present_fn, active_members, save):
    from transcend_recovery_successor import prepare
    committed = recovery.target_for_receipt(state, zone, pending)
    available = _surviving_zone_members(state, zone, drive_present_fn, active_members)
    available_ids = {m["drive_id"] for m in available}
    if set(pending["recovery_member_ids"]).issubset(available_ids):
        recovery.retry_attached_fault(state, zone, pending, drive_present_fn, active_members, save)
    if not pending.get("superseded_recoveries") and set(pending["recovery_member_ids"]).issubset(available_ids):
        _evacuated_components(state, zone, pending, allowed, drive_present_fn)
        return committed, allowed
    if not prepare(state, zone, pending, available, drive_present_fn, active_members, save):
        retained = [m for m in available if m["drive_id"] in pending["recovery_member_ids"]]
        _release_unprotected_tails(state, zone, retained)
        return None, set()
    return recovery.target_for_receipt(state, zone, pending), {pending["recovery_uuid"]}


def _reconcile_evacuated_zone(state, zone, pending, drive_present_fn, active_members, save, partial_released=False):
    """Rebuild an already-evacuated pending zone onto surviving members and add to Btrfs."""
    allowed = {pending[k] for k in ("uuid", "new_uuid", "recovery_uuid") if pending.get(k)}
    committed = None
    if pending.get("recovery_uuid") or pending.get("recovery_member_ids"):
        committed, allowed = _prepare_committed_zone(state, zone, pending, allowed, drive_present_fn, active_members, save)
        if committed is None:
            return None
    else:
        _evacuated_components(state, zone, pending, allowed, drive_present_fn)
    if partial_released:
        import transcend_partial_clear
        if (read_md_state(zone["md_path"])["present"] or
                transcend_partial_clear.inspect(state, zone, pending, active_members) != (True, None)):
            raise TranscendSysError("evacuated partial-clear array was reclaimed before clearing")
    else:
        _release_linked_retired_zone(state, zone, pending, drive_present_fn, active_members, save)
        if committed is not None:
            real = recovery.existing_device(state, zone, committed, pending)
            if real:
                return _register_recovery(state, zone, committed, pending, active_members, real)
        _stop_evacuated_array(zone, allowed, active_members)
    surv_members = _surviving_zone_members(state, zone, drive_present_fn, active_members)
    if committed is not None:
        surv_members = recovery.committed_survivors(surv_members, pending)
    _clear_evacuated_members(state, committed or zone, pending, allowed, drive_present_fn)
    geom = select_zone_geometry(len(surv_members), state["redundancy"])
    if geom is None:
        _release_unprotected_tails(state, zone, surv_members)
        return None
    return _create_evacuated_recovery(state, zone, pending, geom, surv_members, drive_present_fn, active_members, save)


def _create_evacuated_recovery(state, zone, pending, geom, surv_members, drive_present_fn, active_members, save):
    from transcend_recovery_successor import verify_blank_successor
    level, width = geom
    _save_survivor_checkpoint(pending, surv_members, save)
    _prepare_blank_rebuild(state, zone, pending)
    if pending.get("superseded_recoveries") or pending.get("attached_recovery_fault"):
        verify_blank_successor(state, zone, pending, drive_present_fn, active_members)
    md_uuid = pending["recovery_uuid"]
    md_path = zone.get("md_path") or md_dev_path(state["pool"], zone["zone_idx"])
    paths = [m["part_path"] for m in surv_members]
    _last_look(pending, surv_members)
    real = create_md_zone(md_path, level, paths, md_uuid=md_uuid,
                          use_bitmap=(zone["span_bytes"] >= 32 * 1024 * 1024), members_cleared=True)
    updated = dict(zone, md_path=md_path, members=surv_members, raid_level=level,
                   raid_devices=width, usable_bytes=compute_zone_usable(zone["span_bytes"], level, width))
    return _register_recovery(state, zone, updated, pending, active_members, real)


def _register_recovery(state, zone, target, pending, active_members, real):
    md_uuid = pending["recovery_uuid"]
    wait_md_idle(real)
    for command in (["wipefs", "-a", real], ["btrfs", "device", "add", "-f", "--nodiscard", real, state["mountpoint"]]):
        if _membership(state, zone, pending):
            raise TranscendSysError("recovery target was registered before the pending Btrfs operation")
        recovery.verify_device(state, target, pending, real, md_uuid, active_members, registered=False)
        if command[0] == "btrfs":
            run_cmd(command, timeout=operation_timeout_seconds())
        else:
            run_cmd(command)
    updated = dict(target, real_dev=real)
    if not _membership(state, zone, pending) or verify_remove_zone(updated, state["mountpoint"], active_members) != md_uuid:
        raise TranscendSysError("recovered Btrfs zone readback verification failed")
    return updated


def remember_released_slice(state, zone, pending):
    """Keep the removal receipt for the partition that is no longer in the rebuilt zone."""
    did = pending["drive_id"]
    guid = (pending.get("parts") or {}).get(did)
    if not guid or zone is None:
        return
    drive = next(d for d in state["drives"] if d["drive_id"] == did)
    for part in drive["partitions"]:
        if (part["start_byte"], part["span_bytes"]) == (zone["start_byte"], zone["span_bytes"]):
            # A recovery rebuilt from surviving drives never cleared the excluded member.
            if pending.get("recovery_uuid") and did not in pending["recovery_member_ids"]:
                _retire_excluded_slice(part)
                return
            part["released_partuuid"] = guid
            if pending.get("new_uuid"):
                part["released_md_uuid"] = pending["new_uuid"]
            return


def _retire_excluded_slice(part):
    part.pop("released_partuuid", None)
    part.pop("released_md_uuid", None)
    part["reclaim_failed"] = True


def _legacy_excluded_release(state, drive, part, zones):
    """Recognize the stale planned release left alongside the recovered zone's exclusion."""
    did = drive["drive_id"]
    receipt = part.get("recovery_name") or {}
    zone = zones.get(receipt.get("zone_idx"))
    guid = part.get("released_partuuid")
    if (not guid or not part.get("released_md_uuid") or not zone or part.get("zone_idx") is not None
            or drive.get("status") not in ("failed", "removed", "replaced")):
        return False
    source = receipt.get("md_uuid")
    recovered = receipt.get("recovery_uuid")
    return (bool(source and recovered and receipt.get("fsid"))
            and recovered not in (source, part["released_md_uuid"])
            and (receipt["fsid"], receipt.get("part_num")) == (state.get("btrfs_uuid"), part["part_num"])
            and (receipt.get("parts") or {}).get(did) == guid == part.get("partuuid", guid)
            and (part.get("start_byte"), part.get("span_bytes")) == (zone["start_byte"], zone["span_bytes"])
            and all(m["drive_id"] != did for m in zone["members"]))


def _excluded_partitions(state):
    zones = {z["zone_idx"]: z for z in state["zones"]}
    excluded = set()
    for drive in state["drives"]:
        for part in drive["partitions"]:
            if _legacy_excluded_release(state, drive, part, zones):
                _retire_excluded_slice(part)
            if part.get("reclaim_failed"):
                excluded.add((drive["drive_id"], part["part_num"]))
    return excluded


def account_free_partitions(state):
    """Expose orphaned GPT slices from cancelled removals, including older saved pools."""
    if state.get("pending_relayout"):
        # The slices a pending split has evacuated, and the partitions of pieces it has not built yet, are not free.
        return
    tails = state["unprotected_tails"]
    retired = {d["drive_id"] for d in state["drives"] if d.get("status") in ("removed", "failed", "replaced")}
    excluded = _excluded_partitions(state)
    active = {(m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]}
    # An older interrupted add could save an enrolled partition in both inventories.
    enrolled = {(m["drive_id"], m["part_num"], z["start_byte"], z["span_bytes"])
                for z in state["zones"] if "start_byte" in z and "span_bytes" in z for m in z["members"]}
    tails[:] = [t for t in tails if t["drive_id"] not in retired and (t["drive_id"], t.get("part_num")) not in excluded
                and (t["drive_id"], t.get("part_num"), t.get("start_byte"), t.get("span_bytes")) not in enrolled]
    for drv in state["drives"]:
        did = drv["drive_id"]
        if did in retired:
            continue
        for part in drv["partitions"]:
            if (part.get("reclaim_failed") or "zone_idx" not in part or part["zone_idx"] is not None or
                    not {"start_byte", "span_bytes"}.issubset(part) or (did, part["part_num"]) in active):
                continue
            lo, size = part["start_byte"], part["span_bytes"]
            if any(t["drive_id"] == did and t["start_byte"] < lo + size
                   and lo < t["start_byte"] + t["span_bytes"] for t in tails):
                continue
            tails.append({"drive_id": did, "part_path": part["part_path"], "part_num": part["part_num"],
                          "start_byte": lo, "span_bytes": size})


def check_released_slice(pool, member, expected_guid):
    """Only reuse the same, blank, unclaimed partition released by the removal transaction."""
    path = member["part_path"]
    if _partition_id(pool, member) != expected_guid or _member_md(path) is not None:
        raise TranscendSysError(f"released partition identity or signature changed at {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_EXCL)
    except OSError as exc:
        raise TranscendSysError(f"cannot claim released partition {path}: {exc}") from exc
    os.close(fd)


def released_slices_for_zone(state, zone, surviving_ids):
    """Find receipts for matching extents on surviving drives outside the current member set."""
    existing = {m["drive_id"] for m in zone["members"]}
    reclaimed = []
    for drv in state["drives"]:
        did = drv["drive_id"]
        if did not in surviving_ids or did in existing:
            continue
        for part in drv["partitions"]:
            if (not part.get("reclaim_failed") and part.get("released_md_uuid") and part.get("released_partuuid")
                    and part.get("zone_idx") is None and
                    (part["start_byte"], part["span_bytes"]) == (zone["start_byte"], zone["span_bytes"])):
                member = {"drive_id": did, "part_path": part["part_path"], "part_num": part["part_num"]}
                check_released_slice(state["pool"], member, part["released_partuuid"])
                reclaimed.append((member, part))
    return reclaimed


def _sync_orphan_partitions(state, rem_id, drive_present_fn):
    """Clear zone_idx on detached partitions and retire pending drive only if truly gone."""
    pending = state["pending_remove"]
    zone = next((z for z in state["zones"] if z["zone_idx"] == pending.get("zone_idx")), None)
    if zone and all(m["drive_id"] != rem_id for m in zone["members"]):
        remember_released_slice(state, zone, pending)
    live_pairs = {(m["drive_id"], z["zone_idx"]) for z in state["zones"] for m in z["members"]}
    for drv in state["drives"]:
        for part in drv.get("partitions", []):
            if part.get("zone_idx") is not None and (drv["drive_id"], part["zone_idx"]) not in live_pairs:
                part["zone_idx"] = None
    account_free_partitions(state)
    rem_drv = next((d for d in state["drives"] if d["drive_id"] == rem_id), None)
    still_member = any(m["drive_id"] == rem_id for z in state["zones"] for m in z["members"])
    if rem_drv and not still_member and not drive_present_fn(rem_drv["path"]):
        rem_drv["status"] = "removed"
        state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] != rem_id]


def _verify_recovery_fs_idle(state, pending):
    """Confirm mounted FSID matches the pool/checkpoint and no exclusive op is active."""
    fsid = pending.get("fsid") or state.get("btrfs_uuid")
    if fsid and _mounted_fsid(state["mountpoint"]) != fsid:
        raise TranscendSysError(f"removal destination is not filesystem {fsid}")
    op_path = f"/sys/fs/btrfs/{fsid}/exclusive_operation" if fsid else ""
    if op_path and os.path.exists(op_path):
        with open(op_path, "r", encoding="utf-8") as fh:
            op = fh.read().strip()
        if op != "none":
            raise TranscendSysError(f"filesystem operation in progress ({op}); retry after it finishes")


def _reconcile_zone(state, zone, pending, fault, drive_present_fn, active_members, save):
    """The zone as it is in the filesystem again, or None when the drives that are left are too few for it."""
    import transcend_partial_clear
    import transcend_returning_alias as returning
    returning.restore_mounted(state, zone, pending, active_members)
    registered = _membership(state, zone, pending)
    partial_released = isinstance(fault, transcend_partial_clear.KickedMemberFault)
    if partial_released:
        if registered:
            raise TranscendSysError("partially cleared zone became registered during recovery")
        faults.save_kicked(state, zone, fault, pending.get("uuid"), save)  # before release stops it
        transcend_partial_clear.release(state, zone, pending, active_members, fault=fault)
    if registered:
        return _reconcile_registered_zone(state, zone, pending, drive_present_fn, active_members)
    return _reconcile_evacuated_zone(state, zone, pending, drive_present_fn, active_members, save, partial_released)


def _commit_reconciled_zone(state, zone, updated, pending):
    import transcend_recovery_names as recovery_names
    import transcend_returning_alias as returning
    recovery_names.follow_repair(state, zone, updated)
    returning.remember(state, zone, updated, pending)
    state["zones"] = [z for z in state["zones"] if z["zone_idx"] != zone["zone_idx"]]
    if updated is not None:
        state["zones"].append(updated)
        state["zones"].sort(key=lambda item: item["zone_idx"])
    state["btrfs_uuid"] = pending["fsid"]


def reconcile_degraded_pending_remove(state, drive_present_fn, active_members, save):
    """Reconcile pending_remove only after confirming a drive/zone failed; refuse when healthy."""
    pending = state.get("pending_remove")
    if not pending:
        return
    committed = bool(pending.get("recovery_uuid") or pending.get("recovery_member_ids"))
    if committed and pending.get("zone_idx") is None:
        raise TranscendSysError("recovery checkpoint does not identify a zone")
    for zone in state["zones"]:
        if zone["zone_idx"] == pending.get("zone_idx"):
            _require_own_name(zone)
    fault = committed or _pool_degraded_during_remove(state, drive_present_fn, active_members)
    if not fault:
        raise TranscendSysError(
            f"pending drive removal {pending.get('drive_id')} in {state['pool']}: "
            "no additional failed member identified for reprotection; "
            "retry the planned removal after any MD maintenance finishes"
        )
    _verify_recovery_fs_idle(state, pending)
    zidx = pending.get("zone_idx")
    if zidx is not None:
        zone = next((z for z in state["zones"] if z["zone_idx"] == zidx), None)
        if zone is None:
            raise TranscendSysError("pending removal zone is absent from saved state")
        pending = _normalize_pending_metadata(state, zone, pending, save)
        try:
            updated = _reconcile_zone(state, zone, pending, fault, drive_present_fn, active_members, save)
        except TranscendSysError as error:
            raise NotRebuilt(str(error)) from error
        _commit_reconciled_zone(state, zone, updated, pending)
    faults.finalize(state)
    _sync_orphan_partitions(state, pending["drive_id"], drive_present_fn)
    state.pop("pending_remove", None)
    save()
