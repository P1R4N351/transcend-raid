"""Retire an unregistered recovery generation after another enrolled drive is lost."""
import os
import re
from uuid import uuid4

import transcend_quarantine as quarantine
import transcend_rebuild_alias as alias
import transcend_remove_resume as removal
import transcend_retired as retired
from transcend_assemble import _fields
from transcend_sys import MD_SYSFS, TranscendSysError, _read_mounts, own_label, remove_stopped_zone_link, same_name, zone_link_snapshot


def _layouts(state, zone, pending):
    members = {m["drive_id"] for m in zone["members"]}
    parts = pending.get("parts") or {}
    if not members.issubset(parts) or not alias._journal_matches_state(state, zone, pending):
        raise TranscendSysError("cannot supersede recovery without the complete original PARTUUID roster")
    layouts = {pending["uuid"]: zone}
    if pending.get("new_uuid"):
        layouts[pending["new_uuid"]] = removal.rebuilt_zone(state, zone, pending["drive_id"])
    previous = None
    history = pending.get("superseded_recoveries", [])
    if not isinstance(history, list) or len(history) >= len(members):
        raise TranscendSysError("invalid recovery generation history")
    for record in [*history, pending]:
        if not isinstance(record, dict) or not isinstance(record.get("recovery_uuid"), str):
            raise TranscendSysError("invalid recovery generation")
        target = removal.recovery.target_for_receipt(state, zone, record)
        uuid = record["recovery_uuid"]
        ids = set(record["recovery_member_ids"])
        if uuid in layouts or (previous is not None and not ids < previous):
            raise TranscendSysError("recovery generations repeat a UUID or do not shrink the enrolled roster")
        layouts[uuid] = target
        previous = ids
    return layouts


def _component(state, zone, pending, layouts, member, drive_present):
    did = member["drive_id"]
    label, own = own_label(state, did, member["part_num"])
    path = removal.partlabel_path(label, own)
    if not path or not os.path.exists(path):
        drive = next(d for d in state["drives"] if d["drive_id"] == did)
        if drive_present(drive["path"]):
            raise TranscendSysError(f"enrolled drive lost its expected partition {label}")
        return None
    path = os.path.realpath(path)
    if removal._partition_id(state["pool"], dict(member, part_path=path)) != pending["parts"][did]:
        raise TranscendSysError("recovery component PARTUUID changed")
    sig = removal._member_md(path)
    if sig is None:
        alias._require_blank_inventory(path)
    holders = quarantine._holders(path)
    if path in _read_mounts() or len(holders) > 1 or (not sig and holders):
        raise TranscendSysError("unexpected mount or holder on an evacuated recovery component")
    if sig:
        target = layouts.get(sig)
        if not target or did not in {m["drive_id"] for m in target["members"]}:
            raise TranscendSysError("component UUID is not enrolled in its recovery generation")
        info = _fields(removal.run_cmd(["mdadm", "--examine", "--export", path]).stdout)
        if (info.get("MD_UUID") != sig or not same_name(info.get("MD_NAME", ""), os.path.basename(zone["md_path"]))
                or info.get("MD_LEVEL") != target["raid_level"] or info.get("MD_DEVICES") != str(target["raid_devices"])):
            raise TranscendSysError("recovery component name, UUID or recorded geometry changed")
    return path, sig, next(iter(holders), None)


def inactive_clear_target(state, zone, pending, target):
    """An inactive collection of partially cleared recovery members is never a boot device."""
    mark = pending["attached_recovery_fault"]
    uuid = pending["recovery_uuid"]
    if (not isinstance(mark, dict) or mark.get("uuid") != uuid
            or mark.get("drive_id") not in pending["recovery_member_ids"]):
        raise TranscendSysError("attached fault does not match the committed recovery generation")
    members = target["members"]
    if os.path.lexists(zone["md_path"]) or not all(os.path.exists(m["part_path"]) for m in members):
        return False
    holders = set().union(*(quarantine._holders(os.path.realpath(m["part_path"])) for m in members))
    if len(holders) != 1:
        return False
    name = next(iter(holders))
    if not re.fullmatch(r"md[0-9]+", name):
        return False
    try:
        root = MD_SYSFS / name
        if (root / "md" / "array_state").read_text().strip() != "inactive":
            return False
        layouts = _layouts(state, zone, pending)
        rows = [_component(state, zone, pending, layouts, m, os.path.exists) for m in members]
        if not all(row and row[0] == os.path.realpath(m["part_path"]) for m, row in zip(members, rows)):
            raise TranscendSysError("inactive clear target differs from the enrolled recovery partitions")
        return _inactive_clear_rows(name, uuid, rows)
    except OSError as exc:
        raise TranscendSysError(f"cannot verify inactive recovery members: {exc}") from exc


def _inactive_clear_rows(name, uuid, rows):
    from transcend_partial_clear import _unheld_slot
    held = {path for path, signature, holder in rows if signature == uuid and holder == name}
    blank = {path for path, signature, holder in rows if signature is None and holder is None}
    if not blank:
        return False
    if not held or len(held | blank) != len(rows):
        raise TranscendSysError("inactive clear target contains unexpected recovery members")
    slots = {_unheld_slot(path) for path in held}
    device = "/dev/" + name
    if len(slots) != len(held) or max(slots) >= len(rows) or _holder_state(device, held) != "inactive":
        raise TranscendSysError("inactive clear target has ambiguous member slots or changed state")
    return True


def _holder_state(device, held):
    disk = MD_SYSFS / os.path.basename(device)
    if (not re.fullmatch(r"/dev/md[0-9]+", device) or quarantine._holders(device) or device in _read_mounts()
            or {p.name for p in (disk / "slaves").iterdir()} != {os.path.basename(p) for p in held}):
        raise TranscendSysError("recovery array is mounted, held, or has unexpected kernel slaves")
    return (disk / "md" / "array_state").read_text().strip()


def _verify_holder(device, held, target, signature, active_members, fault_uuid=None, detached_path=None):
    disk = MD_SYSFS / os.path.basename(device)
    state = _holder_state(device, held)
    if state == "inactive":
        return state
    live = removal.read_md_state(device)
    width = target["raid_devices"]
    if (not live["present"] or live["real_dev"] != device or live["level"] != target["raid_level"]
            or live["raid_disks"] != width or removal.array_uuid("--detail", device) != signature):
        raise TranscendSysError("unregistered recovery holder UUID or geometry differs from the journal")
    active = active_members(device, strict=True)
    may_retry = (fault_uuid == signature and live["degraded"] == 1
                 and state in ("clean", "active", "active-idle", "read-auto", "readonly"))
    if may_retry and len(held) == width and active < held and len(held - active) == 1:
        from transcend_partial_clear import _verified_slots
        _verified_slots(disk, held, active, width, live)
        return "faulty:" + next(iter(held - active))
    if may_retry and detached_path is not None and active == held and len(held) == width - 1:
        from transcend_partial_clear import _unheld_slot, _verified_slots
        occupied = _verified_slots(disk, held, active, width, live)
        slot = _unheld_slot(detached_path)
        if slot >= width or slot in occupied:
            raise TranscendSysError("detached recovery component does not identify the vacant MD slot")
        return "faulty:" + detached_path
    if (live["degraded"] != width - len(held) or active != held
            or len(quarantine._sync_slots(device, held, width)) != len(held)
            or live["sync_action"] not in ("idle", "resync", "recover")):
        raise TranscendSysError("active unregistered recovery holder disagrees with the committed array")
    return state


def _verify_sibling_losses(state, zone, did, active_members):
    """Distinguish an attached drive rejected by all its other mounted arrays from an isolated slot failure."""
    seen = False
    for sibling in state["zones"]:
        if sibling["zone_idx"] == zone["zone_idx"]:
            continue
        for member in sibling["members"]:
            if member["drive_id"] != did:
                continue
            path = os.path.realpath(member["part_path"])
            live = removal.read_md_state(sibling["md_path"])
            if (removal.partlabel_path(*own_label(state, did, member["part_num"])) != path or not live["present"] or live.get("degraded", -1) < 1
                    or live.get("sync_action") != "idle" or (live.get("level"), live.get("raid_disks")) !=
                    (sibling["raid_level"], sibling["raid_devices"])):
                raise TranscendSysError("could not establish a stable failed sibling on the attached drive")
            real = live["real_dev"]
            root = MD_SYSFS / os.path.basename(real)
            active = active_members(real, strict=True)
            expected_uuid = removal.array_uuid("--detail", real)
            if not expected_uuid or path in active or removal._member_md(path) != expected_uuid:
                raise TranscendSysError("attached drive still participates in a sibling or its identity changed")
            holders = quarantine._holders(path)
            slot = root / "md" / ("dev-" + os.path.basename(path))
            slave = root / "slaves" / os.path.basename(path)
            if holders == {os.path.basename(real)} and slave.exists():
                alias._verify_failed_slots(root / "md", active, {path}, live["raid_disks"])
            elif holders or slot.exists() or slave.exists():
                raise TranscendSysError("attached sibling partition has contradictory kernel holders or slots")
            seen = True
    if not seen:
        raise TranscendSysError("no registered sibling can establish loss of this attached drive")


def _holder_kind(device, paths, layout, signature, active_members, pending, rows, fault_uuid, retained):
    """A held faulty predecessor can be retired only if its single failed slot is outside the new cohort."""
    permit_fault = fault_uuid
    if retained is not None and signature not in (pending["uuid"], pending.get("new_uuid")):
        permit_fault = signature
    unheld = [path for path, sig, holder in rows.values() if sig == signature and holder is None]
    detached = unheld[0] if fault_uuid == signature and len(unheld) == 1 else None
    kind = _verify_holder(device, paths, layout, signature, active_members, permit_fault, detached)
    if retained is not None and kind.startswith("faulty:"):
        failed = [did for did, row in rows.items() if row[0] == kind[len("faulty:"):]]
        if len(failed) != 1 or failed[0] in retained:
            raise TranscendSysError("faulted predecessor slot does not identify an excluded recovery member")
    return kind


def _evidence(state, zone, pending, drive_present, active_members, fault_uuid=None, retained=None):
    name = zone["md_path"]
    if name != f"/dev/md/{state['pool']}_z{zone['zone_idx']}" or pending.get("fsid") != state.get("btrfs_uuid"):
        raise TranscendSysError("invalid recovery zone path or filesystem identity")
    layouts = _layouts(state, zone, pending)
    roster = retired._mounted_members(state, {})
    registered = {u for _, u in roster.values()} if roster else set()
    if not registered or not all(registered) or removal._membership(state, zone, pending) or registered.intersection(layouts):
        raise TranscendSysError("cannot prove all recovery generations are absent from mounted Btrfs")
    rows, held = {}, {}
    for m in zone["members"]:
        row = _component(state, zone, pending, layouts, m, drive_present)
        if row:
            if fault_uuid and row[0] != os.path.realpath(m["part_path"]):
                raise TranscendSysError("recovery partition differs from its enrolled block device")
            rows[m["drive_id"]] = row
            if row[2]:
                held.setdefault("/dev/" + row[2], []).append(row)
    if len({r[0] for r in rows.values()}) != len(rows):
        raise TranscendSysError("recovery components resolve to duplicate paths")
    groups = {}
    for device, parts in held.items():
        sig = parts[0][1]
        if any(r[1] != sig for r in parts) or device in {p for p, _ in roster.values()}:
            raise TranscendSysError("foreign or registered holder on recovery components")
        paths = {r[0] for r in parts}
        if sig in {identity for identity, _ in groups.values()}:
            raise TranscendSysError("several kernel holders claim one recovery generation")
        groups[device] = (sig, _holder_kind(device, paths, layouts[sig], sig, active_members, pending, rows, fault_uuid, retained))
    claim, claim_uuid = alias._rebuild_name_holder(name)
    if claim and (claim not in groups or (claim_uuid and not alias._map_matches_component(claim_uuid, groups[claim][0]))):
        raise TranscendSysError("recovery name is reserved by an unrelated holder")
    return rows, groups, claim


def _selected_rows(rows, ids, allowed):
    if not set(ids).issubset(rows):
        raise TranscendSysError("selected recovery member disappeared; retry reprotection with the saved checkpoint")
    if any(rows[did][1] not in allowed for did in ids):
        raise TranscendSysError("selected recovery component has a signature outside its committed generations")


def _settle(state, zone, pending, drive_present, active_members, selected, current, fault_uuid=None):
    """Stop verified predecessors and zero only their selected, still-enrolled signatures."""
    prior = {r["recovery_uuid"] for r in pending.get("superseded_recoveries", [])}
    if current is None:
        prior.add(pending["recovery_uuid"])
    def inspect():
        retiring = None if fault_uuid else selected
        snapshot = _evidence(state, zone, pending, drive_present, active_members, fault_uuid, retiring)
        _selected_rows(snapshot[0], selected, prior | {None, current})
        return snapshot
    rows, groups, claim = inspect()
    for device, (identity, kind) in groups.items():
        needed = any(did in selected and row[2] == os.path.basename(device) for did, row in rows.items())
        if (identity == current and kind != "inactive") or (not needed and device != claim):
            continue
        if fault_uuid and identity == fault_uuid:
            faulty_path = rows[pending["attached_recovery_fault"]["drive_id"]][0]
            if kind not in ("inactive", "faulty:" + faulty_path):
                raise TranscendSysError("the saved faulty recovery slot changed before stop")
        if identity in (pending["uuid"], pending.get("new_uuid")) and kind != "inactive":
            raise TranscendSysError("original returning component holds an active array")
        fresh = inspect()
        if fresh[1].get(device) != (identity, kind) or fresh[0] != rows or fresh[2] != claim:
            raise TranscendSysError("recovery predecessor changed before stop")
        link = zone_link_snapshot(zone["md_path"], device) if claim == device else None
        removal.stop_md_zone(device)
        if link is not None:
            remove_stopped_zone_link(zone["md_path"], link)
        rows, _, claim = inspect()
        if any(r[2] == os.path.basename(device) for r in rows.values()):
            raise TranscendSysError("superseded recovery holder did not stop")
    for did in selected:
        rows, _, _ = inspect()
        path, sig, holder = rows[did]
        if sig in prior and not holder:
            removal._last_look(pending, [{"drive_id": did, "part_path": path}])  # inspect() has looked at the others since
            removal.run_cmd(["mdadm", "--zero-superblock", path])
            if removal._member_md(path) is not None:
                raise TranscendSysError("superseded recovery signature survived clearing")
        elif sig not in (None, current):
            raise TranscendSysError("selected recovery component is occupied")


def prepare(state, zone, pending, available, drive_present, active_members, save):
    """Assign a new UUID to a strict subset only after proving the previous target unregistered."""
    ids = pending["recovery_member_ids"]
    present = {m["drive_id"] for m in available}
    retained = [did for did in ids if did in present]
    try:
        if retained != ids:
            rows, groups, _ = _evidence(state, zone, pending, drive_present, active_members, None, retained)
            for signature, kind in groups.values():
                if signature == pending["recovery_uuid"] and kind.startswith("faulty:"):
                    did = next(d for d, row in rows.items() if row[0] == kind[len("faulty:"):])
                    _verify_sibling_losses(state, zone, did, active_members)
            eligible = {r["recovery_uuid"] for r in pending.get("superseded_recoveries", [])}
            _selected_rows(rows, retained, eligible | {pending["recovery_uuid"], None})
            if removal._rebuilt_for_members(state, zone, retained) is None:
                # The original receipt owns teardown until the caller commits the free tails.
                _settle(state, zone, pending, drive_present, active_members, retained, None)
                return False
            receipt = {"recovery_uuid": pending["recovery_uuid"], "recovery_member_ids": list(ids)}
            uid = uuid4().hex
            pending["superseded_recoveries"] = [*pending.get("superseded_recoveries", []), receipt]
            pending["recovery_uuid"] = ":".join(uid[i:i+8] for i in range(0, 32, 8))
            pending["recovery_member_ids"] = retained
            pending.pop("attached_recovery_fault", None)
            save()
        _settle(state, zone, pending, drive_present, active_members, retained, pending["recovery_uuid"])
        return True
    except OSError as exc:
        raise TranscendSysError(f"cannot verify superseded recovery media: {exc}") from exc

def verify_blank_successor(state, zone, pending, drive_present, active_members):
    """Recheck mounted absence and all enrolled blank targets immediately before create."""
    try:
        rows, groups, claim = _evidence(state, zone, pending, drive_present, active_members)
        _selected_rows(rows, pending["recovery_member_ids"], {None})
        if claim or any(identity == pending["recovery_uuid"] for identity, _ in groups.values()):
            raise TranscendSysError("another recovery array appeared before create")
    except OSError as exc:
        raise TranscendSysError(f"cannot verify blank successor before create: {exc}") from exc
