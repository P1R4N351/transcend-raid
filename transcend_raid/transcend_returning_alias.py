"""Bind a displaced journal recovery MD without erasing an excluded returning member."""
import os

import transcend_quarantine as quarantine
import transcend_retired as retired
import transcend_returning_group as group
import transcend_recovery_names as names
from transcend_sys import SETTLE_UDEV, TranscendSysError


def _excluded(state, zone, journal):
    import transcend_recovery_identity as recovery
    target = recovery.target_for_receipt(state, zone, journal)
    enrolled = {m["drive_id"] for m in target["members"]}
    parts = journal.get("parts") or {}
    history = journal.get("superseded_recoveries", [])
    import transcend_recovery_successor as successor
    layouts = successor._layouts(state, zone, journal)
    drives = {d["drive_id"]: d for d in state["drives"]}
    for m in zone["members"]:
        did = m["drive_id"]
        if did in enrolled or not parts.get(did):
            continue
        ancestors = [r["recovery_uuid"] for r in history
                     if did in r["recovery_member_ids"]]
        generations = {uid: [shape["raid_level"], shape["raid_devices"]] for uid, shape in layouts.items()
                       if shape and uid != journal["recovery_uuid"] and did in {x["drive_id"] for x in shape["members"]}
                       and (uid != journal.get("new_uuid") or journal.get("phase") in ("add", "rebuild"))}
        located = dict(m, part_path=quarantine.current_path(state, drives.get(did, {"drive_id": did}), m))
        yield located, {"generations": generations, "zone_idx": zone["zone_idx"], "part_num": m["part_num"], "md_uuid": journal["uuid"],
                  "parts": dict(parts), "recovery_uuid": journal["recovery_uuid"], "ancestors": ancestors,
                  "fsid": journal["fsid"]}


def _left_by_rebuild(state, zone, journal):
    """Phase add of a zone rebuild: the recovery array may be a device of the pool already, although the saved record and
    the receipts still name the original. The slices left behind are listed as the commit will record them: those of
    earlier receipts, and those that belonged to the zone and that the recovery array does not use. The latter carry the
    original array, or an earlier recovery array of this journal."""
    uuid, kept = journal.get("recovery_uuid"), journal.get("recovery_member_ids") or []
    if not uuid or not kept:
        return []
    moved = {"recovery_uuid": uuid, "fsid": journal["fsid"]}
    found = [(member, {key: value for key, value in dict(record, **moved).items() if key != "devid"})
             for member, record in _receipts(state, zone)]
    # The saved record lists only the journal's roster by now. A slice lost before it still names the zone.
    roster = {(m["drive_id"], m["part_num"]) for m in zone["members"]}
    left = [(drive, part) for drive in state["drives"] for part in drive["partitions"] if drive["drive_id"] not in kept
            and (part.get("zone_idx") == zone["zone_idx"] or (drive["drive_id"], part["part_num"]) in roster)]
    parts = dict({drive["drive_id"]: part["partuuid"] for drive, part in left if part.get("partuuid")}, **journal["parts"])
    for drive, part in left:
        if drive["drive_id"] in parts:
            path = quarantine.current_path(state, drive, part)
            found.append((dict(part, drive_id=drive["drive_id"], part_path=path), dict(
                moved, zone_idx=zone["zone_idx"], part_num=part["part_num"], md_uuid=journal["uuid"], parts=parts,
                ancestors=list(journal.get("superseded") or []),
                generations={journal["uuid"]: [zone["raid_level"], zone["raid_devices"]]})))
    return found


def records(state, zone):
    import transcend_rebuild_alias as alias
    journal = alias._owner_journal(state, zone)
    if journal and journal == state.get("pending_reprotect"):
        if journal.get("phase") == "add":
            return _left_by_rebuild(state, zone, journal)
        # Before the evacuation nothing of the zone has changed: its receipts still name its array.
        return _receipts(state, zone) if journal.get("phase") == "evacuate" else []
    if journal:
        if journal.get("recovery_uuid") and alias._journal_matches_state(state, zone, journal):
            return list(_excluded(state, zone, journal))
        return []
    return _receipts(state, zone)


def _receipts(state, zone):
    """The slices of drives that left this zone with a name receipt, each with its receipt."""
    found = []
    active = {m["drive_id"] for m in zone.get("members", [])}
    for drive in state.get("drives", []):
        for part in drive["partitions"]:
            rec = part.get("recovery_name") or {}
            if (rec.get("zone_idx") == zone["zone_idx"] and rec.get("part_num") == part["part_num"]
                    and part.get("zone_idx") is None and drive["drive_id"] not in active):
                found.append((dict(part, drive_id=drive["drive_id"], part_path=quarantine.current_path(state, drive, part)), rec))
    return found


def remember(state, zone, updated, journal):
    import transcend_rebuild_alias as alias
    import transcend_remove_resume as removal
    if not updated or not journal.get("recovery_uuid") or not alias._journal_matches_state(state, zone, journal):
        return
    excluded = list(_excluded(state, zone, journal))
    if not excluded:
        return
    canonical = os.path.realpath(updated["md_path"])
    devices = removal.btrfs_device_list(state["mountpoint"], strict=True)
    ids = [i for i, path in devices if path == canonical]
    if len(ids) != 1:
        raise TranscendSysError("cannot record the registered device ID for the recovered zone")
    for member, record in excluded:
        for drive in state["drives"]:
            if drive["drive_id"] == member["drive_id"]:
                for part in drive["partitions"]:
                    if part["part_num"] == member["part_num"] and part.get("zone_idx") == zone["zone_idx"]:
                        part["recovery_name"] = dict(record, devid=ids[0])


def _verify(state, zone, binding, roster, active_fn, actual):
    import transcend_rebuild_alias as alias
    device, uuid, records, scan = binding
    mounted = {path for path, _ in roster.values()}
    if retired._mounted_members(state, actual, mounted) != roster or alias._verify_members(state, zone, device, records, active_fn, roster) != uuid:
        raise TranscendSysError("mounted roster or recovery candidate changed during name restoration")
    if scan:
        alias._registered_id(state, zone, device, uuid, roster, actual)
    else:
        alias._verify_unregistered(state, zone, device, uuid, roster, actual)
    from transcend_recovery_identity import verify_device
    target, _ = alias._journal_target(state, zone)
    receipt = next(r for _, r in records if r.get("recovery_uuid"))
    verify_device(state, dict(target, md_path=device), receipt, device, uuid, active_fn, registered=scan, syncing=True)
    for _, rec in records:
        if rec.get("recovery_uuid") and (uuid != rec["recovery_uuid"] or state["btrfs_uuid"] != rec["fsid"]
                or ("devid" in rec and (not scan or roster.get(rec["devid"]) != (device, uuid)))):
            raise TranscendSysError("mounted recovery identity differs from the saved name receipt")


def _occupant(state, zone, records, claim, roster):
    import transcend_rebuild_alias as alias
    matches = [(m, r) for m, r in records if os.path.exists(m["part_path"])
               and quarantine._holders(m["part_path"]) == {os.path.basename(claim[0])}]
    if len(matches) != 1:
        raise TranscendSysError("the returning name claimant has no unique excluded member")
    m, r = matches[0]
    signed = alias._md_identity("--examine", m["part_path"], os.path.basename(zone["md_path"]))
    if (not signed or signed not in [r["md_uuid"], *r.get("ancestors", [])]
            or not alias._map_matches_component(claim[1], signed)
            or any(p == claim[0] or u == signed for p, u in roster.values())):
        raise TranscendSysError("cannot identify the excluded inactive array reserving the recovery name")
    quarantine._guid(state, m, r)
    return m, dict(r, md_uuid=signed)


def release_before_create(state, zone, journal, entries, claim):
    import transcend_rebuild_alias as alias
    import transcend_remove_resume as removal
    path = zone["md_path"]
    blank = alias._blank_rebuild_evidence(state, zone, journal)
    roster = retired._mounted_members(state, {})
    if not roster or removal._membership(state, zone, journal):
        raise TranscendSysError("cannot prove the mounted remainder before releasing the excluded array")
    def recheck():
        if (alias._rebuild_name_holder(path) != claim or alias._blank_rebuild_evidence(state, zone, journal) != blank
                or retired._mounted_members(state, {}) != roster or removal._membership(state, zone, journal)):
            raise TranscendSysError("returning name or mounted remainder changed before create")
    snap = alias.zone_link_snapshot(path, claim[0])
    group.release(state, zone, entries, claim, roster, recheck)
    alias.run_cmd(SETTLE_UDEV)
    alias.remove_stopped_zone_link(path, snap)
    if (alias._rebuild_name_holder(path)[0] or alias._blank_rebuild_evidence(state, zone, journal) != blank
            or retired._mounted_members(state, {}) != roster):
        raise TranscendSysError("recovery name, targets or membership changed before create")


def restore(state, zone, binding, roster, active_fn, actual):
    import transcend_rebuild_alias as alias
    from transcend_sys import _read_mounts
    path = zone["md_path"]
    device, uuid, records, _ = binding
    _verify(state, zone, binding, roster, active_fn, actual)
    names.discard_reused_number(state, zone, device, roster, actual)
    claim = names.claim(path, device, uuid)
    if claim[0] and claim[0] != device:
        entries = group.claimants(records, claim[0])
        def recheck():
            if (names.claim(path, device, uuid) != claim or claim[0] in _read_mounts()
                    or group.claimants(records, claim[0]) != entries):
                raise TranscendSysError("returning name claimant changed before release")
            _verify(state, zone, binding, roster, active_fn, actual)
        snap = alias.zone_link_snapshot(path, claim[0])
        if group.needs_generation_proof(entries, claim, os.path.basename(path)):
            group.release(state, zone, entries, claim, roster, recheck)
        else:
            m, record = _occupant(state, zone, records, claim, roster)
            def recheck_singleton():
                recheck()
                if _occupant(state, zone, records, claim, roster) != (m, record) or os.path.realpath(m["part_path"]) in _read_mounts():
                    raise TranscendSysError("excluded returning member changed before release")
            if not retired._release_orphan(state, m, record, {p for p, _ in roster.values()},
                                          expected_device=claim[0], before_stop=recheck_singleton):
                raise TranscendSysError("cannot safely release the inactive returning recovery-name claimant")
        alias.run_cmd(SETTLE_UDEV)
        alias.remove_stopped_zone_link(path, snap)
    _verify(state, zone, binding, roster, active_fn, actual)
    names.bind(path, device, uuid)


def restore_mounted(state, zone, journal, active_fn):
    import transcend_rebuild_alias as alias
    if not journal.get("recovery_uuid") or not alias._journal_matches_state(state, zone, journal):
        return
    binding = alias.locate(state, zone, active_fn)
    if binding:
        warnings = alias.restore(state, {zone["zone_idx"]: binding}, active_fn)
        if warnings:
            raise TranscendSysError(warnings[0])


def _registered_identity(state, zone, real):
    import transcend_rebuild_alias as alias
    import transcend_remove_resume as removal
    if removal._mounted_fsid(state["mountpoint"]) != state["btrfs_uuid"]:
        raise TranscendSysError("mount differs from the recorded filesystem during sibling reprotection")
    ids = [i for i, path in removal.btrfs_device_list(state["mountpoint"], strict=True) if path == real]
    uuid = alias._md_identity("--detail", real, os.path.basename(zone["md_path"]))
    if not uuid or len(ids) != 1:
        raise TranscendSysError("cannot identify the registered sibling recovery array")
    return uuid, ids[0]


def sibling_sources(state, zone, survivors, drives, real):
    """Preserve old identities when a drive already excluded by the journal loses other zones."""
    import transcend_remove_resume as removal
    by_member = {m["drive_id"]: m for m in zone["members"]}
    excluded = [d for d in by_member if d not in survivors
                and any(p.get("recovery_name") for p in drives[d]["partitions"])]
    if not excluded:
        return []
    uuid, _ = _registered_identity(state, zone, real)
    parts = {}
    for did, m in by_member.items():
        part = next(p for p in drives[did]["partitions"] if p["part_num"] == m["part_num"])
        saved = part.get("partuuid")
        if os.path.exists(m["part_path"]):
            measured = removal._partition_id(state["pool"], m)
            if saved and measured != saved:
                raise TranscendSysError("sibling partition differs from the saved GPT identity")
            saved = measured
        if not saved:
            return []
        parts[did] = saved
    if len(set(parts.values())) != len(parts):
        raise TranscendSysError("duplicated partition identity during sibling reprotection")
    return [(by_member[d], {"parts": parts, "md_uuid": uuid, "fsid": state["btrfs_uuid"],
                            "part_num": by_member[d]["part_num"], "zone_idx": zone["zone_idx"],
                            "generations": {uuid: [zone["raid_level"], zone["raid_devices"]]}}) for d in excluded]


def remember_siblings(state, zone, real, sources, drives):
    if not sources:
        return
    uuid, devid = _registered_identity(state, zone, real)
    for member, record in sources:
        part = next(p for p in drives[member["drive_id"]]["partitions"] if p["part_num"] == member["part_num"])
        if uuid == record["md_uuid"] or part.get("zone_idx") not in (zone["zone_idx"], None):
            raise TranscendSysError("sibling recovery identity changed before registration")
        part.update(zone_idx=None, recovery_name=dict(record, recovery_uuid=uuid, devid=devid))
