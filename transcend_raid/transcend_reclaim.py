"""Resume replacement of one failed MD slot with an identified, previously released slice."""
import os
from subprocess import TimeoutExpired

import transcend_retired as retired
import transcend_quarantine as quarantine
from transcend_quarantine import quarantine_members, replay_quarantine
import transcend_remove_resume as removal
from transcend_sys import TranscendSysError, read_md_state, run_cmd, wait_md_idle


def refusal(state):
    """Why another command has to wait, and what to do when this repair has too few drives or too little room."""
    receipt = state["pending_reclaim"]
    lost, fallback = receipt.get("displaced"), receipt.get("fallback") or {}
    text = f"a repair of zone {receipt['zone_idx']} is unfinished: run reprotect first"
    if lost and fallback.get("phase", "evacuate") == "evacuate" and not (fallback.get("recovery_uuid") or state.get("pending_remove")):
        text += f". If that ends with an error, put a new disk in the place of {lost['drive_id']}: run `replace --old {lost['drive_id']} --new <disk>`"
    return text


def _registered_id(state, zone):
    fsid = state.get("btrfs_uuid")
    if not fsid or removal._mounted_fsid(state["mountpoint"]) != fsid:
        raise TranscendSysError("cannot verify original filesystem for released-slice recovery")
    devices = removal.btrfs_device_list(state["mountpoint"], strict=True)
    ids = [devid for devid, path in devices if os.path.realpath(path) == os.path.realpath(zone["md_path"])]
    if len(ids) != 1:
        raise TranscendSysError("cannot verify registered Btrfs device for released-slice recovery")
    return ids[0]


def _detached(member):
    """A refresh using the complete GPT inventory records this non-device spelling."""
    return member["part_path"].endswith("#detached-" + member["drive_id"])


def _verified_signatures(state, members, receipt, allowed):
    """Every enumerated component must still have its receipt GUID and a permitted signature."""
    signs = {}
    for member in members:
        did = member["drive_id"]
        if _detached(member):
            continue
        if removal._partition_id(state["pool"], member) != receipt["parts"][did]:
            raise TranscendSysError(f"released-slice recovery partition changed for {did}")
        path = os.path.realpath(member["part_path"])
        signed = removal._member_md(path)
        if signed not in allowed and not (signed is None and did == receipt["drive_id"]):
            raise TranscendSysError(f"unexpected released-slice recovery signature on {path}")
        signs[path] = signed
    return signs


def _check_array(state, zone, receipt, members, active_fn):
    """Bind every active member to the mounted FSID/devid, array UUID, geometry and GPT GUID."""
    live = read_md_state(zone["md_path"])
    if (_registered_id(state, zone) != receipt["devid"] or not live["present"] or
            live["level"] != zone["raid_level"] or live["raid_disks"] != zone["raid_devices"] or
            removal.array_uuid("--detail", live["real_dev"]) != receipt["md_uuid"]):
        raise TranscendSysError("released-slice recovery array identity or geometry changed")
    signs = _verified_signatures(state, members, receipt, {receipt["md_uuid"]})
    active = active_fn(live["real_dev"], strict=True)
    width = zone["raid_devices"]
    tolerance = {"raid1": width - 1, "raid5": 1, "raid6": 2}.get(live["level"], -1)
    if (len({m["drive_id"] for m in members}) != width or live["degraded"] > tolerance or
            len(active) < width - tolerance or any(signs.get(p) != receipt["md_uuid"] for p in active)):
        raise TranscendSysError("unexpected or insufficient active members in released-slice recovery")
    claimant = next(m for m in members if m["drive_id"] == receipt["drive_id"])
    return live, active, os.path.realpath(claimant["part_path"]), signs


def _retire_receipt(part):
    part.pop("released_partuuid", None)
    part.pop("released_md_uuid", None)


def _part(state, member):
    drive = next(d for d in state["drives"] if d["drive_id"] == member["drive_id"])
    return next(p for p in drive["partitions"] if p["part_num"] == member["part_num"])


def prepare(state, zone, survivors, active_fn, save):
    """Durably assign the released slice before asking the kernel to consume it."""
    lost = [m for m in zone["members"] if m["drive_id"] not in survivors]
    if len(lost) != 1:
        return False
    matches = removal.released_slices_for_zone(state, zone, survivors)
    if len(matches) != 1:
        return False
    member, part = matches[0]
    members = [member if m is lost[0] else m for m in zone["members"]]
    guids = {m["drive_id"]: removal._partition_id(state["pool"], m) for m in members}
    did = member["drive_id"]
    if guids[did] != part["released_partuuid"] or len(set(guids.values())) != len(members):
        raise TranscendSysError("ambiguous partitions for released-slice recovery")
    receipt = {"zone_idx": zone["zone_idx"], "drive_id": did, "parts": guids,
               "displaced": {key: lost[0][key] for key in ("drive_id", "part_num")},
               "devid": _registered_id(state, zone), "md_uuid": part["released_md_uuid"]}
    current_uuid = removal.array_uuid("--detail", zone["md_path"])
    live, active, path, signs = _check_array(state, zone, dict(receipt, md_uuid=current_uuid), members, active_fn)
    if live["degraded"] > 1:
        return False  # another slice has dropped out, too. One is not enough then, and the zone is built again
    if current_uuid != receipt["md_uuid"]:
        if active != set(signs) - {path}:
            raise TranscendSysError("cannot verify current members for stale released-slice receipt")
        _retire_receipt(part)
        save()
        return False
    if live["degraded"] != 1 or live["sync_action"] != "idle" or active != set(signs) - {path}:
        raise TranscendSysError("expected exactly one missing idle MD slot for released-slice recovery")
    zone["members"] = members
    part["zone_idx"] = zone["zone_idx"]
    state["unprotected_tails"] = [t for t in state["unprotected_tails"]
                                  if (t["drive_id"], t.get("part_num")) != (did, member["part_num"])]
    state["pending_reclaim"] = receipt
    save()
    return True


def _start_fallback(state, zone, receipt, active, signs, save, *, rejected_path=None):
    """Keep only the verified kernel members. No commands target the excluded partitions."""
    keep = []
    quarantined = {}
    for member in zone["members"]:
        part = _part(state, member)
        path = os.path.realpath(member["part_path"])
        if path in active:
            keep.append(member)
        else:
            did = member["drive_id"]
            available = False
            if did == receipt["drive_id"] and path in signs and signs[path] is None:
                removal.check_released_slice(state["pool"], member, receipt["parts"][did])
                available = path != rejected_path
            if not available:
                part["reclaim_failed"] = True
                quarantined[did] = member["part_num"]
            part["zone_idx"] = None
        _retire_receipt(part)
    zone["members"] = keep
    removal.account_free_partitions(state)
    fallback = {"uuid": receipt["md_uuid"], "zone_idx": zone["zone_idx"], "phase": "evacuate",
                "parts": receipt["parts"], "fsid": state["btrfs_uuid"], "quarantined": quarantined}
    receipt["fallback"] = fallback
    # The helper records all remaining registered device IDs, then commits the complete intent.
    removal._normalize_pending_metadata(state, zone, fallback, save)


def _evacuate_original(state, zone, receipt, live, active_fn, check_headroom):
    if _registered_id(state, zone) != receipt["devid"]:
        raise TranscendSysError("original Btrfs device changed before quarantine cleanup")
    quarantine_members(state, zone, receipt, active_fn, clean=True)
    signs = _verified_signatures(state, zone["members"], receipt, {receipt["md_uuid"]})
    active = active_fn(live["real_dev"], strict=True)
    if (_registered_id(state, zone) != receipt["devid"] or not active or not active.issubset(signs)
            or (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"])):
        raise TranscendSysError("cannot verify original array before fallback evacuation")
    if check_headroom is None:
        raise TranscendSysError("evacuation requires a verified headroom check")
    check_headroom()
    removal.evacuate_btrfs_device(live["real_dev"], state["mountpoint"])
    if removal._membership(state, zone, receipt["fallback"]):
        raise TranscendSysError("fallback source is still registered after evacuation")


def _registered_recovery(state, zone, receipt, live, current, active_fn):
    """Finalize the roster of an already registered rebuild, including an independently proven single loss."""
    fallback = receipt["fallback"]
    ids = fallback.get("recovery_member_ids") or []
    rebuilt = removal._rebuilt_for_members(state, zone, ids)
    if not rebuilt or len(set(ids)) != len(ids):
        raise TranscendSysError("invalid recorded recovery roster")
    if not live["degraded"]:
        if removal.verify_remove_zone(rebuilt, state["mountpoint"], active_fn) != current:
            raise TranscendSysError("cannot verify the registered fallback array")
        return rebuilt
    removal._verify_recovery_fs_idle(state, fallback)
    devid = _registered_id(state, zone)
    width = rebuilt["raid_devices"]
    if (fallback.get("zone_idx") != zone["zone_idx"] or fallback["fsid"] != state["btrfs_uuid"] or fallback["uuid"] != receipt["md_uuid"]
            or fallback["parts"] != receipt["parts"] or current == fallback["uuid"]
            or live["degraded"] != 1 or live["sync_action"] != "idle"
            or (live["level"], live["raid_disks"]) != (rebuilt["raid_level"], width)):
        raise TranscendSysError("registered recovery differs from its recorded identity or geometry")
    members = rebuilt["members"]
    guids = {receipt["parts"].get(did) for did in ids}
    if None in guids or "" in guids or len(guids) != width:
        raise TranscendSysError("ambiguous partition identities for registered recovery")
    signs = _verified_signatures(state, members, receipt, {current})
    expected = {os.path.realpath(m["part_path"]) for m in members}
    active = active_fn(live["real_dev"], strict=True)
    if (any(sig != current for sig in signs.values()) or len(expected) != width
            or not active.issubset(signs) or len(active) != width - 1
            or len(quarantine._sync_slots(live["real_dev"], active, width)) != len(active)):
        raise TranscendSysError("cannot verify surviving data slots on registered recovery")
    if any(quarantine._holders(p) - {os.path.basename(live["real_dev"])} for p in signs.keys() - active):
        raise TranscendSysError("foreign holder on inactive registered recovery component")
    if (not removal._membership(state, zone, fallback) or _registered_id(state, zone) != devid
            or removal.array_uuid("--detail", live["real_dev"]) != current):
        raise TranscendSysError("registered recovery changed during checkpoint verification")
    return dict(rebuilt, real_dev=live["real_dev"])


def _finish_fallback(state, zone, receipt, active_fn, save, check_headroom):
    """Replay evacuation, rebuild and registration across interruption using the degraded-zone journal."""
    fallback = receipt["fallback"]
    registered = removal._membership(state, zone, fallback)
    rebuilt = None
    if registered:
        live = read_md_state(zone["md_path"])
        if not live["present"]:
            raise TranscendSysError("registered fallback array is unavailable")
        current = removal.array_uuid("--detail", live["real_dev"])
        if current == receipt["md_uuid"]:
            _evacuate_original(state, zone, receipt, live, active_fn, check_headroom)
        elif current == fallback.get("recovery_uuid"):
            rebuilt = _registered_recovery(state, zone, receipt, live, current, active_fn)
        else:
            raise TranscendSysError("foreign registered fallback array")
    if not registered:
        quarantine_members(state, zone, receipt, active_fn, clean=True, evacuated=True)
    if rebuilt is None:
        rebuilt = removal._reconcile_evacuated_zone(state, zone, fallback, os.path.exists, active_fn, save)
    retired.remember_evacuated(state, zone, receipt)
    state["zones"] = [rebuilt if z is zone else z for z in state["zones"] if z is not zone or rebuilt]
    retained = {m["drive_id"] for m in rebuilt["members"]} if rebuilt else set()
    for member in zone["members"]:
        if member["drive_id"] not in retained:
            _part(state, member)["zone_idx"] = None
    del state["pending_reclaim"]
    save()
    return False


def _needs_fallback(members, active, path, signs):
    missing = {os.path.realpath(m["part_path"]) for m in members} - active
    return bool(missing and (missing != {path} or path not in signs or signs[path] is not None))


def _reconcile_add_error(state, zone, receipt, active_fn, save):
    """Identify the outcome of mdadm --add before changing the reservation."""
    members = zone["members"]
    live, active, path, signs = _check_array(state, zone, receipt, members, active_fn)
    expected = {os.path.realpath(m["part_path"]) for m in members}
    if set(signs) != expected or len(expected) != zone["raid_devices"]:
        raise TranscendSysError("incomplete partition inventory after rejected MD add")
    if active == expected:
        # mdadm failed after the kernel accepted the component. Normal completion verifies the rebuild.
        return
    if (active != expected - {path} or live["degraded"] != 1 or live["sync_action"] != "idle"
            or len(quarantine._sync_slots(live["real_dev"], active, zone["raid_devices"])) != len(active)):
        raise TranscendSysError("cannot verify independent surviving MD slots after rejected add")
    if signs[path] and quarantine._holders(path) - {os.path.basename(live["real_dev"])}:
        raise TranscendSysError("foreign holder on rejected MD component")
    _start_fallback(state, zone, receipt, active, signs, save, rejected_path=path)


def finish(state, active_fn, save, check_headroom=None):
    """Complete an in-place add, or evacuate an array whose recovery slot genuinely failed."""
    receipt = state["pending_reclaim"]
    zone = next(z for z in state["zones"] if z["zone_idx"] == receipt["zone_idx"])
    if receipt.get("fallback"):
        return _finish_fallback(state, zone, receipt, active_fn, save, check_headroom)
    members = zone["members"]
    claimant = next(m for m in members if m["drive_id"] == receipt["drive_id"])
    def without_another(live, active, path, signs):
        """Another slice is out as well. If md has filled the released one, this repair is done, and the zone has lost a drive like any other. Otherwise it is built again."""
        if path in active and quarantine._sync_slots(live["real_dev"], {path}, zone["raid_devices"]):
            return _complete(state, claimant, save)
        _start_fallback(state, zone, receipt, active, signs, save)
        return _finish_fallback(state, zone, receipt, active_fn, save, check_headroom)
    live, active, path, signs = _check_array(state, zone, receipt, members, active_fn)
    if _needs_fallback(members, active, path, signs):
        return without_another(live, active, path, signs)
    if path not in active:
        if live["degraded"] != 1 or live["sync_action"] != "idle":
            raise TranscendSysError("released-slice recovery slot is unavailable")
        removal.check_released_slice(state["pool"], claimant, receipt["parts"][claimant["drive_id"]])
        try:
            run_cmd(["mdadm", "--manage", live["real_dev"], "--add", path])
        except TranscendSysError as error:
            if isinstance(error.__cause__, TimeoutExpired):
                raise  # A timeout has no definitive mdadm exit status.
            _reconcile_add_error(state, zone, receipt, active_fn, save)
            if receipt.get("fallback"):
                return _finish_fallback(state, zone, receipt, active_fn, save, check_headroom)
    wait_md_idle(live["real_dev"])
    live, active, path, signs = _check_array(state, zone, receipt, members, active_fn)
    if _needs_fallback(members, active, path, signs):
        return without_another(live, active, path, signs)
    if live["degraded"] or live["sync_action"] != "idle" or path not in active:
        raise TranscendSysError("released-slice recovery did not finish with the expected MD members")
    return _complete(state, claimant, save)


def _complete(state, claimant, save):
    _retire_receipt(_part(state, claimant))
    del state["pending_reclaim"]
    save()
    return True


def boot_parts(state, zone):
    """A physically detached member contributes no candidate; every presented signature must match."""
    receipt = state["pending_reclaim"]
    signs = _verified_signatures(state, zone["members"], receipt, {receipt["md_uuid"]})
    parts = [path for path, signed in signs.items() if signed == receipt["md_uuid"]]
    if not parts:
        raise TranscendSysError("no verified released-slice boot members")
    return parts


def fallback_boot_device(state, zone, active_fn, loop_only, start=None):
    """Verify journaled components before assembling only the original or committed recovery MD."""
    receipt = state["pending_reclaim"]
    fallback = receipt["fallback"]
    quarantine_members(state, zone, receipt, active_fn, clean=True)
    allowed = {receipt["md_uuid"], fallback.get("recovery_uuid"), None}
    signs = _verified_signatures(state, zone["members"], receipt, allowed)
    return removal.pending_boot_device(dict(state, pending_remove=fallback), zone, list(signs), active_fn, loop_only, start=start)
