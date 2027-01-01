"""Verify the durable member roster of a recovery array before using it."""
import os

import transcend_quarantine as quarantine
from transcend_sys import SETTLE_UDEV, TranscendSysError, _read_mounts, own_label


def target_for_receipt(state, zone, pending):
    import transcend_remove_resume as removal
    identity = pending.get("recovery_uuid")
    ids = pending.get("recovery_member_ids")
    if (not identity or identity in (pending.get("uuid"), pending.get("new_uuid"))
            or not isinstance(ids, list) or not ids or any(not isinstance(d, str) or not d for d in ids)
            or len(set(ids)) != len(ids)):
        raise TranscendSysError("invalid recovery UUID or original member roster")
    target = removal._rebuilt_for_members(state, zone, ids)
    if target is None or len(target["members"]) != len(ids):
        raise TranscendSysError("saved recovery roster does not identify an enrolled array")
    return target


def committed_survivors(available, pending):
    """An already-recorded UUID belongs to exactly the originally selected drives."""
    by_id = {m["drive_id"]: m for m in available}
    ids = pending["recovery_member_ids"]
    if any(d not in by_id for d in ids):
        raise TranscendSysError("a committed recovery member is unavailable; preserve the recovery checkpoint")
    return [by_id[d] for d in ids]


def verify_device(state, target, pending, real, md_uuid, active_members, *, registered, syncing=False):
    """Bind kernel device, UUID, geometry and data-bearing members to the journal. With `syncing`, md may still be at
    work on a registered array: after a power cut it resyncs the same array, which takes hours on large drives."""
    import transcend_rebuild_alias as alias
    import transcend_remove_resume as removal
    live = removal.read_md_state(target["md_path"])
    width = target["raid_devices"]
    working = syncing and registered and live.get("sync_action") in ("resync", "recover", "check", "repair")
    if (not live["present"] or live["real_dev"] != real or (live["sync_action"] != "idle" and not working)
            or (live["level"], live["raid_disks"]) != (target["raid_level"], width)
            or removal.array_uuid("--detail", real) != md_uuid):
        raise TranscendSysError("live recovery array identity or geometry differs from the journal")
    if not registered and (real in _read_mounts() or quarantine._holders(real)):
        raise TranscendSysError("unregistered recovery array is in use by another mount or holder")
    active = active_members(real, strict=True)
    members = {os.path.realpath(m["part_path"]): m for m in target["members"]}
    minimum = {"raid1": 1, "raid5": width - 1, "raid6": width - 2}.get(live["level"])
    # md counts a member that it is rebuilding as active and the array as degraded.
    rebuilding = live["sync_action"] == "recover"
    if (minimum is None or len(members) != width or not active.issubset(members)
            or len(active) < minimum or (live["degraded"] != width - len(active) and not rebuilding)
            or (not registered and len(active) != width)):
        raise TranscendSysError("live recovery array members or degraded state differ from the journal")
    if rebuilding:
        alias._verify_recovery_slots(real, active, width, live)
    elif live["degraded"] and len(quarantine._sync_slots(real, active, width)) != len(active):
        raise TranscendSysError("cannot verify in-sync data slots on the registered recovery array")
    parts = pending.get("parts")
    for path in active:
        m = members[path]
        if parts is not None and removal._partition_id(state["pool"], m) != parts.get(m["drive_id"]):
            raise TranscendSysError("recovery array partition identity changed")
        if removal._member_md(path) != md_uuid:
            raise TranscendSysError("recovery member UUID differs from the live array")


def release_returning_name(state, zone, pending):
    """Release a proven inactive name claimant held by excluded journal members."""
    import transcend_rebuild_alias as alias
    import transcend_remove_resume as removal
    import transcend_retired as retired
    import transcend_returning_alias as returning
    name = zone["md_path"]
    claim = alias._rebuild_name_holder(name)
    old = pending["uuid"]
    if not claim[0]:
        return
    entries = returning.group.claimants(list(returning._excluded(state, zone, pending)), claim[0])
    if not entries:
        return
    if name != f"/dev/md/{state['pool']}_z{zone['zone_idx']}":
        raise TranscendSysError("unexpected canonical name for returning recovery members")
    if returning.group.needs_generation_proof(entries, claim, os.path.basename(name)):
        returning.release_before_create(state, zone, pending, entries, claim)
        return
    m = entries[0][0]
    blank = alias._blank_rebuild_evidence(state, zone, pending)
    roster = retired._mounted_members(state, {})
    if (not roster or old in {u for _, u in roster.values()} or removal._membership(state, zone, pending)
            or alias._md_identity("--examine", m["part_path"], os.path.basename(name)) != old):
        raise TranscendSysError("cannot verify the excluded member reserving the recovery name")
    def recheck():
        if (alias._rebuild_name_holder(name) != claim or alias._blank_rebuild_evidence(state, zone, pending) != blank
                or retired._mounted_members(state, {}) != roster or claim[0] in _read_mounts()
                or os.path.realpath(m["part_path"]) in _read_mounts()):
            raise TranscendSysError("returning recovery-name claimant changed before release")
    link = alias.zone_link_snapshot(name, claim[0])
    if not retired._release_orphan(state, m, {"parts": pending["parts"], "md_uuid": old},
                                   {p for p, _ in roster.values()}, expected_device=claim[0], before_stop=recheck):
        raise TranscendSysError("cannot safely release the inactive returning recovery-name claimant")
    removal.run_cmd(SETTLE_UDEV)
    alias.remove_stopped_zone_link(name, link)
    if alias._rebuild_name_holder(name)[0] or alias._blank_rebuild_evidence(state, zone, pending) != blank:
        raise TranscendSysError("recovery name or blank targets changed after release")


def existing_device(state, zone, target, pending):
    """Locate the recorded creation after a retry or assemble its complete signed set."""
    import transcend_remove_resume as removal
    uuid = pending["recovery_uuid"]
    try:
        release_returning_name(state, zone, pending)
    except OSError as error:
        raise TranscendSysError(f"cannot inspect the returning recovery-name claimant: {error}") from error
    live = removal.read_md_state(zone["md_path"])
    if live["present"] and removal.array_uuid("--detail", live["real_dev"]) == uuid:
        return live["real_dev"]
    members = target["members"]
    if not all(removal._member_md(m["part_path"]) == uuid for m in members):
        return None
    if live["present"]:
        raise TranscendSysError("recorded recovery components conflict with the live array")
    for m in members:
        if "parts" in pending and removal._partition_id(state["pool"], m) != pending["parts"].get(m["drive_id"]):
            raise TranscendSysError("recovery component changed before assembly")
    removal.run_cmd(["mdadm", "--assemble", "--run", f"--uuid={uuid}", zone["md_path"], *[m["part_path"] for m in members]])
    removal.run_cmd(SETTLE_UDEV)
    live = removal.read_md_state(zone["md_path"])
    if not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != uuid:
        raise TranscendSysError("recorded recovery array is unavailable after assembly")
    return live["real_dev"]


def _has_working_sibling(state, zone, did, active_members):
    """Verify the failed component's drive still contributes data to a different zone."""
    import transcend_remove_resume as removal
    for sibling in state["zones"]:
        if sibling["zone_idx"] == zone["zone_idx"]:
            continue
        for member in sibling["members"]:
            if member["drive_id"] != did:
                continue
            path = os.path.realpath(member["part_path"])
            live = removal.read_md_state(sibling["md_path"])
            if (live["present"] and removal.partlabel_path(*own_label(state, did, member["part_num"])) == path
                    and quarantine._holders(path) == {os.path.basename(live["real_dev"])}
                    and path in active_members(live["real_dev"], strict=True)
                    and quarantine._sync_slots(live["real_dev"], {path}, live["raid_disks"])):
                return True
    return False


def retry_attached_fault(state, zone, pending, drive_present, active_members, save):
    """An existing unregistered target may be rebuilt on the same healthy drives after a proven slot fault."""
    import transcend_remove_resume as removal
    import transcend_recovery_successor as successor
    identity = pending["recovery_uuid"]
    mark = pending.get("attached_recovery_fault")
    if "attached_recovery_fault" in pending and (not isinstance(mark, dict) or mark.get("uuid") != identity
                                                or mark.get("drive_id") not in pending["recovery_member_ids"]):
        raise TranscendSysError("attached fault does not match the committed recovery generation")
    live = removal.read_md_state(zone["md_path"])
    if not mark and (not live["present"] or live.get("degraded") != 1 or live.get("sync_action") != "idle"
                     or removal.array_uuid("--detail", live["real_dev"]) != identity):
        return
    try:
        rows, groups, claim = successor._evidence(state, zone, pending, drive_present, active_members, identity)
        target = set(pending["recovery_member_ids"])
        successor._selected_rows(rows, target, {None, identity})
        if live["present"]:
            kind = groups.get(live["real_dev"])
            if kind and kind[0] == identity and kind[1].startswith("faulty:"):
                failed_path = kind[1][len("faulty:"):]
                failed = [did for did in target if rows[did][0] == failed_path]
                holder = os.path.basename(live["real_dev"])
                if (claim != live["real_dev"] or len(failed) != 1 or any(
                        sig != identity or (owner != holder and (path != failed_path or owner is not None))
                        for path, sig, owner in (rows[did] for did in target))):
                    raise TranscendSysError("attached fault does not identify a complete enrolled held roster")
                observed = {"uuid": identity, "drive_id": failed[0]}
                if (mark and mark != observed) or not _has_working_sibling(state, zone, failed[0], active_members):
                    raise TranscendSysError("cannot verify the enrolled drive behind the failed recovery slot")
                if not mark:
                    pending["attached_recovery_fault"] = observed
                    save()
            elif not (mark and kind and kind[1] == "inactive"):
                return  # A healthy fresh target must reach the ordinary pre-registration proof.
        if pending.get("attached_recovery_fault"):
            successor._settle(state, zone, pending, drive_present, active_members, pending["recovery_member_ids"], None, identity)
    except OSError as exc:
        raise TranscendSysError(f"cannot verify attached recovery fault: {exc}") from exc
