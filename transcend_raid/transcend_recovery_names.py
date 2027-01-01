"""Use udev's MD-UUID links for recovery aliases which must survive md number reuse."""
import os
import re
from uuid import uuid4

import transcend_replace_journal as replacing
from transcend_sys import TranscendSysError, read_md_state

MD_DEVICE = re.compile(r"/dev/md[0-9]+")
MD_UUID = re.compile(r"[0-9a-fA-F]{8}(?::[0-9a-fA-F]{8}){3}")


def _stable_link(uuid):
    if not MD_UUID.fullmatch(uuid):
        raise TranscendSysError("invalid recovery MD UUID for udev binding")
    return "/dev/disk/by-id/md-uuid-" + uuid


def manual(path):
    if not os.path.islink(path):
        return False
    target = os.readlink(path)
    return bool(MD_DEVICE.fullmatch(target) or target.startswith("/dev/disk/by-id/md-uuid-"))


def claim(path, device, uuid):
    import transcend_rebuild_alias as alias
    if manual(path) and os.path.realpath(path) == device and os.readlink(path) == _stable_link(uuid):
        mapped = alias._mapped_name_holder(path)
        if mapped[0]:
            return mapped
    return alias._rebuild_name_holder(path)


def discard_reused_number(state, zone, device, roster, actual):
    import transcend_rebuild_alias as alias
    path = zone["md_path"]
    if not os.path.islink(path):
        return
    target = os.readlink(path)
    if not MD_DEVICE.fullmatch(target) or target == device:
        return
    mounted = {p: uid for p, uid in roster.values()}
    siblings = [z for z in state["zones"] if z["zone_idx"] != zone["zone_idx"]
                and actual.get(z["zone_idx"], os.path.realpath(z["md_path"])) == target]
    if len(siblings) != 1 or target not in mounted:
        return
    recorded = alias.zone_link_snapshot(path, target)
    sibling = os.path.basename(siblings[0]["md_path"])
    if alias._md_identity("--detail", target, sibling) != mounted[target]:
        raise TranscendSysError("cannot prove which sibling owns a reused kernel MD number")
    links = alias.run_cmd(["udevadm", "info", "--query=symlink", "--name", target]).stdout.split()
    if path.removeprefix("/dev/") in links:
        raise TranscendSysError("udev owns the conflicting recovery link")
    alias.remove_stopped_zone_link(path, recorded)


def bind(path, device, uuid):
    import transcend_rebuild_alias as alias
    stable = _stable_link(uuid)
    if not os.path.islink(stable) or os.path.realpath(stable) != device:
        raise TranscendSysError("udev has not confirmed the recovered MD's UUID link")
    current, mapped = claim(path, device, uuid)
    if current not in (None, device) or not alias._map_matches_component(mapped, uuid):
        raise TranscendSysError("canonical recovery name is still reserved by another array")
    if os.path.islink(path) and os.readlink(path) == device:
        alias.remove_stopped_zone_link(path, alias.zone_link_snapshot(path, device))
    if not os.path.lexists(path):
        os.symlink(stable, path)
    current, mapped = claim(path, device, uuid)
    if os.path.realpath(path) != device or current != device or not alias._map_matches_component(mapped, uuid):
        raise TranscendSysError("cannot confirm the restored recovery name")


def _half_widened(state, idx):
    """Whether an unfinished replace or add has begun to widen this zone. Its array can be the widened one by now, and the pool's file gets that only at the
    end of the step. The command checks the array itself when it goes on."""
    journal = replacing.pending(state) or {"steps": [], "done": []}
    return idx not in journal["done"] and any(step["zone_idx"] == idx and step.get("widen") for step in journal["steps"])


def completed_identity_error(state, zone, live):
    import transcend_rebuild_alias as alias
    if not live["present"]:
        return None
    idx = zone["zone_idx"]
    if alias._owner_journal(state, zone) or _half_widened(state, idx):
        return None
    receipts = [p["recovery_name"] for d in state.get("drives", []) for p in d.get("partitions", [])
                if (p.get("recovery_name") or {}).get("zone_idx") == idx and p.get("zone_idx") is None]
    if not receipts:
        return None
    if (live.get("level"), live.get("raid_disks")) != (zone["raid_level"], zone["raid_devices"]):
        return "live MD geometry differs from the saved zone; run assemble to restore its name"
    try:
        found = alias._md_identity("--detail", live["real_dev"], os.path.basename(zone["md_path"]))
    except (OSError, TranscendSysError):
        found = None
    if not found or any(rec["recovery_uuid"] != found for rec in receipts):
        return "canonical name does not identify the saved recovery array; run assemble to restore it"
    return None


def _receipt_parts(state, zone):
    return [p for drive in state.get("drives", []) for p in drive.get("partitions", [])
            if (p.get("recovery_name") or {}).get("zone_idx") == zone["zone_idx"]]


def begin_rebuild(state, zone, device):
    """Bind an ordinary rebuild of a previously recovered zone to its registered source."""
    import transcend_returning_alias as returning
    parts = _receipt_parts(state, zone)
    if not parts:
        return None
    uuid, devid = returning._registered_identity(state, zone, device)
    fsid = state["btrfs_uuid"]
    for part in parts:
        receipt = part["recovery_name"]
        if (receipt.get("recovery_uuid"), receipt.get("devid"), receipt.get("fsid")) != (uuid, devid, fsid):
            raise TranscendSysError("registered source differs from the saved zone recovery identity")
    raw = uuid4().hex
    return {"uuid": uuid, "fsid": fsid, "new_uuid": ":".join(raw[i:i+8] for i in range(0, 32, 8))}


def advance_removal(state, original, updated, journal):
    """Carry name evidence forward only across this journal's verified replacement."""
    device = os.path.realpath(updated["md_path"]) if updated is not None else None
    finish_rebuild(state, original, device, journal)


def finish_rebuild(state, original, device, journal):
    """Bind historical member receipts to the successor Btrfs actually registered."""
    import transcend_returning_alias as returning
    parts = _receipt_parts(state, original)
    if not parts:
        return
    if any(p["recovery_name"].get("recovery_uuid") != journal.get("uuid") for p in parts):
        raise TranscendSysError("recovery-name receipt no longer identifies the original removal array")
    if device is None:
        for part in parts:
            del part["recovery_name"]
        return
    uuid, devid = returning._registered_identity(state, original, device)
    if journal.get("retained_devid") is not None and devid != journal["retained_devid"]:
        raise TranscendSysError("online widening changed the registered Btrfs device ID")
    if uuid != journal.get("new_uuid") or state["btrfs_uuid"] != journal["fsid"]:
        raise TranscendSysError("registered removal target differs from the journaled name transition")
    for part in parts:
        part["recovery_name"].update(recovery_uuid=uuid, devid=devid)


def follow_repair(state, zone, updated):
    """The repair of an unfinished removal has put another array in the place of this zone's, or given the zone up. What was put on record at an earlier repair, about
    slices that were left behind then, has to name the array that Btrfs uses now: every later command compares it."""
    import transcend_returning_alias as returning
    parts = _receipt_parts(state, zone)
    if not parts:
        return
    if updated is None:
        for part in parts:
            del part["recovery_name"]
        return
    uuid, devid = returning._registered_identity(state, updated, os.path.realpath(updated["md_path"]))
    for part in parts:
        part["recovery_name"].update(recovery_uuid=uuid, devid=devid)


def renew(state, active_members, warnings):
    """assemble puts right what is on record of earlier losses. Up to version 0.2.0-beta.3 the repair of an unfinished removal left the UUID of the array before in it, and from then on
    every command refused. The zone's name leads to an array of nothing but the zone's partitions, and Btrfs uses it: that is the one. Returns the warnings of this start, with
    what cannot be put right, and without what the old record was the reason for."""
    for zone in state["zones"]:
        live = read_md_state(zone["md_path"]) if _receipt_parts(state, zone) else {"present": False}
        if not completed_identity_error(state, zone, live) or (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"]):
            continue
        try:
            active = active_members(live["real_dev"], strict=True)
            if active and active <= {os.path.realpath(member["part_path"]) for member in zone["members"]}:
                follow_repair(state, zone, zone)
                warnings = [text for text in warnings if not text.startswith(f"zone {zone['zone_idx']} name binding deferred: ")]
        except (OSError, TranscendSysError) as error:
            warnings = [*warnings, f"zone {zone['zone_idx']}: what is on record of an earlier loss does not name its array, and could not be put right: {error}"]
    return warnings


def begin_widen(state, zone, members, device, active_members, recreate):
    """Bind the source, historical records and expanded GPT roster before changing an MD."""
    import transcend_remove_resume as removal
    records = _receipt_parts(state, zone) if state else []
    if not records:
        return None
    if zone["md_path"] != f"/dev/md/{state['pool']}_z{zone['zone_idx']}":
        raise TranscendSysError("cannot widen a recovered zone through a noncanonical name")
    transition = begin_rebuild(state, zone, device)
    parts = {m["drive_id"]: removal._partition_id(state["pool"], m) for m in members}
    if len(parts) != len(members) or len(set(parts.values())) != len(members):
        raise TranscendSysError("duplicate enrolled drive or partition identity for widened recovery array")
    drives = {d["drive_id"]: d for d in state["drives"]}
    for m in members:
        saved = [p for p in drives[m["drive_id"]]["partitions"] if p["part_num"] == m["part_num"]]
        if len(saved) != 1 or (saved[0].get("partuuid") and saved[0]["partuuid"] != parts[m["drive_id"]]):
            raise TranscendSysError("widened recovery member differs from its enrolled GPT identity")
    for p in records:
        old = p["recovery_name"]["parts"]
        if any((did in old and old[did] != guid) or (did not in old and guid in old.values()) for did, guid in parts.items()):
            raise TranscendSysError("widened member conflicts with historical recovery partition identity")
    transition["parts"] = parts
    transition["source_devid"] = records[0]["recovery_name"]["devid"]
    if not recreate:
        transition["new_uuid"] = transition["uuid"]
        transition["retained_devid"] = transition["source_devid"]
    verify_widen(state, zone, device, transition, transition["uuid"], active_members, registered=True)
    return transition


def verify_widen(state, zone, device, transition, uuid, active_members, *, registered):
    """Check canonical path, exact geometry, MD superblocks and all member GUIDs. An array that Btrfs uses can have lost a drive since the widening began, and is
    still the zone's own. One that it does not use yet has all of its members."""
    import transcend_recovery_identity as recovery
    import transcend_remove_resume as removal
    if os.path.realpath(zone["md_path"]) != device or removal._mounted_fsid(state["mountpoint"]) != transition["fsid"]:
        raise TranscendSysError("widened array is not the expected canonical device on the mounted pool")
    recovery.verify_device(state, zone, transition, device, uuid, active_members, registered=registered)
    if not registered and any(path == device for _, path in removal.btrfs_device_list(state["mountpoint"], strict=True)):
        raise TranscendSysError("widened recovery array is already registered; refusing to erase or add it")


def retain_widen_source(state, zone, device, transition, active_members):
    """An ENOSPC evacuation may switch to online grow only while the old member is still authoritative."""
    import transcend_remove_resume as removal
    import transcend_returning_alias as returning
    removal._verify_recovery_fs_idle(state, transition)
    if returning._registered_identity(state, zone, device) != (transition["uuid"], transition["source_devid"]):
        raise TranscendSysError("evacuation failed and the original registered source changed before online grow")
    verify_widen(state, zone, device, transition, transition["uuid"], active_members, registered=True)
    transition.update(new_uuid=transition["uuid"], retained_devid=transition["source_devid"])


def online_widen_devid(state, zone, device, transition, active_members):
    import transcend_returning_alias as returning
    verify_widen(state, zone, device, transition, transition["uuid"], active_members, registered=True)
    uuid, devid = returning._registered_identity(state, zone, device)
    if (uuid, devid) != (transition["uuid"], transition["retained_devid"]):
        raise TranscendSysError("online grow lost the registered source before resize")
    return devid


def finish_widen(state, zone, device, transition, active_members):
    """After registration carry every historical claimant forward to the same proved cohort."""
    verify_widen(state, zone, device, transition, transition["new_uuid"], active_members, registered=True)
    finish_rebuild(state, zone, device, transition)
    for part in _receipt_parts(state, zone):
        part["recovery_name"]["parts"].update(transition["parts"])


def begin_replace(state, zone, member):
    """Bind the partition taking over a recovered zone's slot to every historical claimant before its MD changes."""
    import transcend_remove_resume as removal
    records = _receipt_parts(state, zone) if state else []
    if not records:
        return None
    did = member["drive_id"]
    assert any(d["drive_id"] == did for d in state["drives"]), "replacement drive must be enrolled before its slot is bound"
    guid = removal._partition_id(state["pool"], member)
    for entry in records:
        old = entry["recovery_name"]["parts"]
        if (did in old and old[did] != guid) or (did not in old and guid in old.values()):
            raise TranscendSysError("replacement member conflicts with historical recovery partition identity")
    return {"member": dict(member), "parts": {did: guid}}


def change_widen_disk(state, zone, transition, gone, member):
    """The widening goes on with another disk, whose partition takes the place of the planned one."""
    bound = begin_replace(state, zone, member)
    if bound and transition:
        transition["parts"] = {did: guid for did, guid in transition["parts"].items() if did != gone} | bound["parts"]


def finish_replace(state, zone, transition):
    """After the slot replace carry every historical claimant forward to the partition that took the slot."""
    import transcend_remove_resume as removal
    if transition is None:
        return
    member = transition["member"]
    did = member["drive_id"]
    if [m for m in zone["members"] if m["drive_id"] == did] != [member]:
        raise TranscendSysError("replaced slot is not the partition bound before its MD changed")
    if removal._partition_id(state["pool"], member) != transition["parts"][did]:
        raise TranscendSysError("replacement partition identity changed during the slot replace")
    for claimant in _receipt_parts(state, zone):
        claimant["recovery_name"]["parts"].update(transition["parts"])
