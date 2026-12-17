"""Bind a rebuilt, enrolled live MD when udev gives its canonical name to a retired component."""
import json
import os
import re
from pathlib import Path

import transcend_quarantine as quarantine
import transcend_retired as retired
import transcend_remove_resume as removal
from transcend_assemble import _md_identity, _shared_fsid
from transcend_sys import TranscendSysError, part_path, read_md_state, remove_stopped_zone_link, run_cmd, zone_link_snapshot


MDADM_MAP = Path("/run/mdadm/map")


class LoopOnlyError(TranscendSysError):
    """A physical device cannot participate in loop-only assembly."""


def _records(state, zone):
    """Collect only deferred retired components of this exact saved zone."""
    assert isinstance(zone, dict) and "zone_idx" in zone, "zone dict required"
    result = []
    for drive in state.get("drives", []):
        for part in drive["partitions"]:
            record = part.get("quarantine_cleanup") or {}
            if (record.get("zone_idx") == zone["zone_idx"] and record.get("part_num") == part["part_num"]
                    and part.get("reclaim_failed") and part.get("zone_idx") is None):
                result.append((dict(part, drive_id=drive["drive_id"]), record))
    return result


def _verify_excluded_records(state, members, uu, records):
    """Verify the candidate array excludes retired slices and matches recorded survivor GUIDs."""
    guids = {m["drive_id"]: removal._partition_id(state["pool"], m) for m in members}
    if len(guids) != len(members) or len(set(guids.values())) != len(members):
        raise TranscendSysError("duplicate recovered member identities")
    for excluded, record in records:
        proof = record.get("evacuated")
        if (uu == record["md_uuid"] or excluded["drive_id"] in guids
                or (proof and proof["fsid"] != state["btrfs_uuid"])):
            raise TranscendSysError("recovered MD does not match the evacuation receipt")
        old = record["parts"]
        if not old.get(excluded["drive_id"]) or len(set(old.values())) != len(old):
            raise TranscendSysError("ambiguous retired partition identities")
        if not proof and guids.keys().isdisjoint(old):
            # Replacement handoff can leave an old signature without an evacuation receipt.
            quarantine._guid(state, excluded, record)
            if removal._member_md(excluded["part_path"]) != record["md_uuid"]:
                raise TranscendSysError("cannot identify the retired signature after all members were replaced")
        for did, guid in guids.items():
            if (did in old and guid != old[did]) or (did not in old and guid in old.values()):
                raise TranscendSysError("recovered partition identity conflicts with retirement record")
    return guids


def _owner_journal(state, zone):
    """Select the transaction checkpoint that owns this saved zone."""
    idx = zone["zone_idx"]
    pending = state.get("pending_remove") or {}
    if pending.get("zone_idx") == idx:
        return pending
    receipt = state.get("pending_reclaim") or {}
    return (receipt.get("fallback") or {}) if receipt.get("zone_idx") == idx else {}


def _journal_matches_state(state, zone, journal):
    """Require the exact remaining zones and the transaction's original partition identities."""
    others = {str(z["zone_idx"]) for z in state["zones"] if z["zone_idx"] != zone["zone_idx"]}
    parts = journal.get("parts") or {}
    ids = {m["drive_id"] for m in zone["members"]}
    if (not others or set(journal.get("remaining") or {}) != others or journal.get("fsid") != state["btrfs_uuid"]
            or not parts or not all(parts.values()) or len(set(parts.values())) != len(parts)
            or not journal.get("uuid") or journal.get("zone_idx") != zone["zone_idx"]):
        return False
    receipt = state.get("pending_reclaim")
    if receipt:
        return (not state.get("pending_remove") and receipt.get("fallback") == journal
                and receipt.get("md_uuid") == journal["uuid"] and receipt.get("parts") == parts
                and receipt.get("drive_id") in parts and ids.issubset(parts))
    return journal.get("drive_id") in parts and set(parts) == ids


def _journal_target(state, zone):
    """Reuse the removal journal's boot geometry and committed MD identity."""
    journal = _owner_journal(state, zone)
    if not journal:
        reclaim = state.get("pending_reclaim") or {}
        return (None, None) if reclaim.get("zone_idx") == zone["zone_idx"] else (zone, None)
    if not _journal_matches_state(state, zone, journal):
        return None, None
    phase = journal.get("phase")
    recovery = journal.get("recovery_member_ids") or []
    if (phase not in ("evacuate", "clear", "rebuild", "add") or bool(recovery) != bool(journal.get("recovery_uuid"))
            or len(set(recovery)) != len(recovery)):
        return None, None
    if recovery:
        if journal["recovery_uuid"] == journal["uuid"]:
            return None, None
    elif phase == "clear":
        return zone, journal["uuid"]
    elif phase in ("rebuild", "add"):
        if state.get("pending_reclaim") or not journal.get("new_uuid") or journal["new_uuid"] == journal["uuid"]:
            return None, None
        if phase == "rebuild":
            return removal.rebuilt_zone(state, zone, journal["drive_id"]), journal["new_uuid"]
    chosen = removal._pending_boot_target(state, zone, [], journal)
    return (chosen[0], chosen[2]) if chosen else (None, None)


def _rebuild_name_holder(path):
    """Resolve the canonical name, including a parked array known only to mdadm's map."""
    link = os.path.realpath(path) if os.path.lexists(path) else None
    try:
        rows = [line.split() for line in MDADM_MAP.read_text().splitlines()]
    except FileNotFoundError:
        rows = []
    named = [row for row in rows if row and row[-1] == path]
    if not named:
        if link and not re.fullmatch(r"/dev/md[0-9]+", link):
            raise TranscendSysError("unexpected canonical rebuild-name holder")
        return link, None
    if len(named) != 1 or len(named[0]) != 4 or not re.fullmatch(r"md[0-9]+", named[0][0]):
        raise TranscendSysError("ambiguous mdadm rebuild-name reservation")
    device = "/dev/" + named[0][0]
    if link and link != device:
        raise TranscendSysError("canonical name differs from mdadm's reservation")
    return device, named[0][2]


def linked_retired_claim(state, zone):
    """Identify a canonical symlink to a recorded retired member's kernel holder."""
    path = zone["md_path"]
    records = _records(state, zone)
    if not records or not os.path.islink(path):
        return False
    device, _ = _rebuild_name_holder(path)
    return bool(device) and any(os.path.exists(part["part_path"])
                                and quarantine._holders(part["part_path"]) == {os.path.basename(device)}
                                for part, _ in records)


def _map_matches_component(mapped, component):
    """mdadm may print each map UUID word in the opposite byte order to --examine."""
    if mapped is None or mapped == component:
        return True
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?::[0-9a-fA-F]{8}){3}", component):
        return False
    swapped = ":".join(bytes.fromhex(word)[::-1].hex() for word in component.split(":"))
    return mapped.lower() == swapped or mapped.lower() == component.lower()


def _blank_rebuild_evidence(state, zone, pending):
    """Prove the exact blank destination set for planned or degraded journal recovery."""
    if pending != _owner_journal(state, zone) or not _journal_matches_state(state, zone, pending):
        raise TranscendSysError("cannot identify the owner of the evacuated zone")
    recovery = pending.get("recovery_uuid")
    ids = pending.get("recovery_member_ids") or []
    if not recovery and not ids:
        if (state.get("pending_reclaim") or pending.get("phase") not in ("rebuild", "add")
                or not pending.get("new_uuid") or pending["new_uuid"] == pending["uuid"]
                or any(removal._checked_members(state, zone, pending).values())):
            raise TranscendSysError("cannot prove blank planned rebuild members")
        return zone["members"], pending["new_uuid"]
    target = removal._rebuilt_for_members(state, zone, ids)
    if (not target or len(set(ids)) != len(ids) or not recovery
            or pending.get("new_uuid") == pending["uuid"] or recovery in (pending["uuid"], pending.get("new_uuid"))
            or pending.get("phase") not in ("evacuate", "clear", "rebuild", "add")):
        raise TranscendSysError("cannot prove degraded rebuild checkpoint geometry")
    for member in target["members"]:
        path = member["part_path"]
        if (removal._partition_id(state["pool"], member) != pending["parts"].get(member["drive_id"])
                or quarantine._holders(path)):
            raise TranscendSysError("degraded rebuild member identity or holders changed")
        _require_blank_inventory(path)
    return target["members"], recovery


def release_parked_rebuild_name(state, zone, pending, *, before_stop=None):
    """Free only the old, inactive claimant of the blank replacement array's exact name."""
    records = _records(state, zone)
    if not records:
        return
    name = f"{state['pool']}_z{zone['zone_idx']}"
    if zone["md_path"] != "/dev/md/" + name:
        raise TranscendSysError("unexpected canonical path for journaled rebuild")
    claim = _rebuild_name_holder(zone["md_path"])
    if not claim[0]:
        return
    held = [(p, r) for p, r in records if os.path.exists(p["part_path"])
            and quarantine._holders(p["part_path"]) == {os.path.basename(claim[0])}]
    if len(held) != 1:
        raise TranscendSysError("cannot identify the retired rebuild-name claimant")
    evidence = _blank_rebuild_evidence(state, zone, pending)
    checkpoint_uuids = {pending[k] for k in ("uuid", "new_uuid", "recovery_uuid") if pending.get(k)}
    roster = retired._mounted_members(state, {})
    if not roster or not retired._matches_journal_roster(state, {}, [(i, path) for i, (path, _) in roster.items()]):
        raise TranscendSysError("cannot prove the mounted remainder before releasing the rebuild name")
    part, record = held[0]
    uu = record["md_uuid"]
    uuids = {uuid for _, uuid in roster.values()}
    enrolled = {(m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]}
    if ((part["drive_id"], part["part_num"]) in enrolled or uu in checkpoint_uuids
            or uuids.intersection(checkpoint_uuids | {uu}) or not _map_matches_component(claim[1], uu)
            or _md_identity("--examine", part["part_path"], name) != uu):
        raise TranscendSysError("retired rebuild-name claimant conflicts with enrolled devices")
    _verify_excluded_records(state, evidence[0], evidence[1], held)
    quarantine._guid(state, part, record)
    snapshot = zone_link_snapshot(zone["md_path"], claim[0])
    if (_rebuild_name_holder(zone["md_path"]) != claim
            or not retired._release_orphan(state, part, record, {path for path, _ in roster.values()}, expected_device=claim[0], before_stop=before_stop)):
        raise TranscendSysError("cannot release the inactive retired rebuild-name claimant")
    run_cmd(["udevadm", "settle", "--timeout=10"])
    remove_stopped_zone_link(zone["md_path"], snapshot)
    if (_rebuild_name_holder(zone["md_path"])[0] or removal._membership(state, zone, pending)
            or _blank_rebuild_evidence(state, zone, pending) != evidence):
        raise TranscendSysError("rebuild source changed while releasing a parked array")


def _verify_journal_members(state, zone, expected, uuid, guids):
    """Match every present member of the selected target to the checkpoint."""
    if expected:
        journal = _owner_journal(state, zone)
        if uuid != expected or any(journal["parts"].get(did) != guid for did, guid in guids.items()):
            raise TranscendSysError("displaced source conflicts with its removal journal")


def _verify_recovery_slots(device, paths, width, live):
    """During MD recovery, distinguish enrolled rebuild targets from readable in-sync slots."""
    root = quarantine.MD_SYSFS / os.path.basename(device) / "md"
    slots = set()
    readable = 0
    for path in paths:
        directory = root / ("dev-" + os.path.basename(path))
        number = (directory / "slot").read_text().strip()
        flags = set((directory / "state").read_text().strip().split(","))
        if (not number.isdecimal() or int(number) >= width or int(number) in slots
                or flags & {"faulty", "blocked", "write_error", "replacement"}
                or not flags.intersection({"in_sync", "spare"})):
            raise TranscendSysError("cannot prove the assigned recovery slots")
        slots.add(int(number))
        readable += "in_sync" in flags
    minimum = {"raid1": 1, "raid5": width - 1, "raid6": width - 2}.get(live["level"], width)
    if not (minimum <= readable < len(paths) and readable == width - live["degraded"]):
        raise TranscendSysError("recovering members disagree with the degraded count")


def _verify_failed_slots(root, active, failed, width):
    """A retained member may only occupy a distinctly failed, unreadable slot."""
    occupied = set()
    for path in sorted(active | failed):
        member = root / ("dev-" + os.path.basename(path))
        number = (member / "slot").read_text().strip()
        if path in failed:
            flags = set((member / "state").read_text().strip().split(","))
            if "faulty" not in flags or not flags.issubset({"faulty", "blocked", "write_error", "writemostly"}):
                raise TranscendSysError("excluded MD component is still held without a proven faulty state")
            if number in ("none", "-1"):
                continue
        if not number.isdecimal() or int(number) >= width or int(number) in occupied:
            raise TranscendSysError("faulted array has conflicting or invalid slot assignments")
        occupied.add(int(number))
    return occupied


def _assigned_paths(device, paths, active_fn, width):
    """Distinguish readable members from parked faults and unassigned, signed partitions."""
    name = os.path.basename(device)
    active = active_fn(device, strict=True)
    if not active or not active.issubset(paths):
        raise TranscendSysError("displaced MD has empty or unenrolled active membership")
    held = set()
    for path in paths:
        holders = quarantine._holders(path)
        if holders == {name}:
            held.add(path)
        elif holders or path in active:
            raise TranscendSysError("enrolled component holders disagree with active MD membership")
    if active != paths:
        root = quarantine.MD_SYSFS / name
        disk_names = {os.path.basename(path) for path in held}
        slots = {entry.name for entry in (root / "md").iterdir() if entry.name.startswith("dev-")}
        if ({entry.name for entry in (root / "slaves").iterdir()} != disk_names
                or slots != {"dev-" + disk for disk in disk_names}):
            raise TranscendSysError("kernel slots or slaves differ from verified MD component holders")
        if held != active:
            _verify_failed_slots(root / "md", active, held - active, width)
    return active


def _matches_drive_extent(drive, part, zone):
    """Use the kernel partition under the enrolled disk, with its exact saved extent."""
    if not drive.get("path") or not all(isinstance(part.get(k), int) for k in ("start_byte", "span_bytes")):
        return False
    path = os.path.realpath(part["part_path"])
    parent = os.path.realpath(drive["path"])
    if (path != part_path(parent, part["part_num"]) or part.get("zone_idx") != zone["zone_idx"]
            or any(part.get(key) != zone.get(key) for key in ("start_byte", "span_bytes"))):
        return False
    node = quarantine.MD_SYSFS / os.path.basename(parent) / os.path.basename(path)
    try:
        return (int((node / "start").read_text()) * 512 == part["start_byte"]
                and int((node / "size").read_text()) * 512 == part["span_bytes"])
    except (OSError, ValueError) as exc:
        raise TranscendSysError(f"cannot read enrolled partition geometry for {path}") from exc


def _signed_sibling(state, sibling, zone, active_fn, roster):
    """A synchronized peer partition must identify an enrolled MD of the same filesystem."""
    path = os.path.realpath(sibling["part_path"])
    holders = quarantine._holders(path)
    if len(holders) != 1 or not re.fullmatch(r"md[0-9]+", next(iter(holders))):
        return False
    device = "/dev/" + next(iter(holders))
    name = f"{state['pool']}_z{zone['zone_idx']}"
    uuid = _md_identity("--examine", path, name)
    if (not uuid or _md_identity("--detail", device, name) != uuid
            or (roster is not None and (device, uuid) not in roster.values())
            or path not in active_fn(device, strict=True)
            or not quarantine._sync_slots(device, {path}, zone["raid_devices"])):
        return False
    return _shared_fsid(state["pool"], [device], state["btrfs_uuid"]) == state["btrfs_uuid"]


def _legacy_blank_on_enrolled_drive(state, drive, part, zone, guid, active_fn, roster):
    """An old state has no saved GUID; identify the physical parent via a separate live zone."""
    if not _matches_drive_extent(drive, part, zone):
        return False
    siblings = {p["part_num"]: p for p in drive["partitions"] if p["part_num"] != part["part_num"]}
    for other in state["zones"]:
        if other["zone_idx"] == zone["zone_idx"]:
            continue
        for member in other["members"]:
            if member["drive_id"] != drive["drive_id"] or member.get("quarantined_slot"):
                continue
            peer = siblings.get(member["part_num"])
            if not peer or peer["part_path"] != member["part_path"]:
                continue
            try:
                if not _matches_drive_extent(drive, peer, other):
                    continue
                ident = removal._partition_id(state["pool"], member)
            except (OSError, TranscendSysError):
                continue
            if ident == guid or ("partuuid" in peer and peer["partuuid"] != ident):
                raise TranscendSysError("conflicting identities on the enrolled GPT drive")
            try:
                if _signed_sibling(state, member, other, active_fn, roster):
                    return True
            except (OSError, TranscendSysError):
                continue
    return False


def _recorded_partition_paths(state, zone, records, present, guids, blanks, active_fn, roster):
    """Recognize a holderless partition independently of its current pool label."""
    receipts = [record for _, record in records] + [_owner_journal(state, zone)]
    drives = {d["drive_id"]: d for d in state.get("drives", []) if d.get("status") not in ("replaced", "removed")}
    accepted = set()
    for m in present:
        did = m["drive_id"]
        path = os.path.realpath(m["part_path"])
        known = any(r.get("parts", {}).get(did) == guids[did] for r in receipts)
        drive = drives.get(did)
        parts = [p for p in (drive or {}).get("partitions", []) if p["part_num"] == m["part_num"]]
        if len(parts) > 1:
            raise TranscendSysError("ambiguous enrolled partition record")
        part = parts[0] if parts else {}
        if "partuuid" in part:
            if part["partuuid"] != guids[did] or part["part_path"] != m["part_path"]:
                raise TranscendSysError("partition identity differs from its enrolled GPT identity")
            known = True
        if (known or (path in blanks and part and part["part_path"] == m["part_path"]
                      and _legacy_blank_on_enrolled_drive(state, drive, part, zone, guids[did], active_fn, roster))):
            accepted.add(path)
    return accepted


def _verify_component_signatures(paths, active, name, uuid):
    """Assigned components must match the running MD. An unassigned enrolled slice may be blank."""
    blanks = set()
    for path in paths:
        identity = _md_identity("--examine", path, name)
        if identity == uuid:
            continue
        if identity or path in active or quarantine._holders(path):
            raise TranscendSysError("displaced-name recovery MD has unexpected enrolled components")
        _require_blank_inventory(path)
        blanks.add(path)
    return blanks


def _require_blank_inventory(path):
    """Require the read-only signature inventory to return an explicit empty list."""
    reply = run_cmd(["wipefs", "--no-act", "--json", "--output", "TYPE", path])
    try:
        inventory = json.loads(reply.stdout)
    except ValueError as exc:
        raise TranscendSysError(f"cannot read excluded partition {path} signature inventory") from exc
    if not isinstance(inventory, dict) or inventory.get("signatures") != []:
        raise TranscendSysError(f"excluded partition {path} does not have an empty signature inventory")


def _verify_members(state, zone, device, records, active_fn, roster=None):
    """Verify geometry, synchronized active slots, MD superblocks, and receipt exclusion."""
    zone, expected = _journal_target(state, zone)
    if zone is None:
        raise TranscendSysError("cannot prove the displaced array belongs to the pending transaction")
    name = f"{state['pool']}_z{zone['zone_idx']}"
    if zone["md_path"] != "/dev/md/" + name or not state.get("btrfs_uuid"):
        raise TranscendSysError("cannot establish the canonical recovered-zone identity")
    live = read_md_state(device)
    width = zone["raid_devices"]
    if (not live["present"] or live["sync_action"] not in ("idle", "check", "repair", "resync", "recover")
            or (live["level"], live["raid_disks"]) != (zone["raid_level"], width)):
        raise TranscendSysError("the displaced-name recovery MD has unexpected geometry or maintenance state")
    uu = _md_identity("--detail", device, name)
    if not uu:
        raise TranscendSysError("missing recovered MD UUID")
    members = zone["members"]
    present = [m for m in members if os.path.exists(m["part_path"])]
    if len(members) != width or len({m["drive_id"] for m in members}) != width or not present:
        raise TranscendSysError("present components do not match the saved RAID roster")
    guids = _verify_excluded_records(state, present, uu, records)
    _verify_journal_members(state, zone, expected, uu, guids)
    paths = {os.path.realpath(m["part_path"]) for m in present}
    if len(paths) != len(present):
        raise TranscendSysError("displaced-name recovery MD has duplicate enrolled component paths")
    active = _assigned_paths(device, paths, active_fn, width)
    blanks = _verify_component_signatures(paths, active, name, uu)
    recorded = _recorded_partition_paths(state, zone, records, present, guids, blanks, active_fn, roster)
    if not blanks.issubset(recorded):
        raise TranscendSysError("cannot identify an unassigned blank partition of the recovered zone")
    if live["sync_action"] == "recover":
        _verify_recovery_slots(device, active, width, live)
    else:
        minimum = {"raid1": 1, "raid5": width - 1, "raid6": width - 2}.get(live["level"], width)
        if len(active) < minimum or live["degraded"] != width - len(active):
            raise TranscendSysError("enrolled active membership disagrees with the MD degraded count")
        if len(quarantine._sync_slots(device, active, width)) != len(active):
            raise TranscendSysError("displaced-name recovery MD has unsynchronized or ambiguous slots")
    return uu


def _scan_candidate(state, zone, device):
    """A blank evacuation source or a clear checkpoint must stay out of Btrfs scans."""
    owner = _owner_journal(state, zone)
    if owner:
        probe = run_cmd(["blkid", "-p", "-o", "export", device], check=False)
        if probe.returncode == 2 and not probe.stdout.strip() and not probe.stderr.strip():
            return False
    _shared_fsid(state["pool"], [device], state["btrfs_uuid"])
    return owner.get("phase") not in ("clear", "rebuild") or bool(owner.get("recovery_uuid"))


def locate(state, zone, active_fn, loop_only=False):
    """Find the running MD through enrolled component holders, independent of udev's suffix."""
    target, _ = _journal_target(state, zone)
    if target is None:
        return None
    records = _records(state, zone)
    if not records or not target["members"] or any(m.get("quarantined_slot") for m in target["members"]):
        return None
    holders = None
    for member in target["members"]:
        path = os.path.realpath(member["part_path"])
        if not os.path.exists(path):
            continue
        if loop_only and not re.fullmatch(r"/dev/loop[0-9]+p[0-9]+", path):
            raise LoopOnlyError(f"loop-only assembly refuses {path}")
        current = quarantine._holders(path)
        if not current:
            continue
        if len(current) != 1 or (holders is not None and holders != current):
            return None
        holders = current
    if not holders:
        return None
    name = next(iter(holders))
    if not re.fullmatch(r"md[0-9]+", name):
        return None
    device = "/dev/" + name
    if device == os.path.realpath(zone["md_path"]):
        return None
    uuid = _verify_members(state, zone, device, records, active_fn)
    return device, uuid, records, _scan_candidate(state, zone, device)


def _registered_id(state, zone, device, uuid, roster, actual):
    """Compare the device's Btrfs superblock with the mounted FS's own devid/MD-UUID mapping."""
    output = run_cmd(["btrfs", "inspect-internal", "dump-super", device]).stdout
    fsids = re.findall(r"^fsid\s+([0-9a-fA-F-]+)\s*$", output, re.M)
    ids = re.findall(r"^dev_item\.devid\s+([0-9]+)\s*$", output, re.M)
    if fsids != [state["btrfs_uuid"]] or len(ids) != 1 or roster.get(int(ids[0])) != (device, uuid):
        raise TranscendSysError("mounted Btrfs device differs from the enrolled recovered MD")
    for journal in retired.zone_journals(state):
        if journal.get("zone_idx") == zone["zone_idx"]:
            others = [(devid, p) for devid, (p, _) in roster.items() if p != device]
            siblings = {idx: p for idx, p in actual.items() if idx != zone["zone_idx"]}
            if not retired._matches_journal_roster(state, siblings, others):
                raise TranscendSysError("other mounted devices differ from the removal journal")
            continue
        remaining = journal.get("remaining")
        if journal.get("fsid", state["btrfs_uuid"]) != state["btrfs_uuid"] or (
                remaining is not None and remaining.get(str(zone["zone_idx"])) != int(ids[0])):
            raise TranscendSysError("recovered MD differs from the journal's remaining device")


def _verify_unregistered(state, zone, device, uuid, roster, actual):
    """Only the complete, mounted journal remainder can authorize naming an evacuated source."""
    devices = [(devid, path) for devid, (path, _) in roster.items()]
    owner = _owner_journal(state, zone)
    if (not owner or _scan_candidate(state, zone, device) or quarantine._holders(device)
            or any(path == device or identity == uuid for path, identity in roster.values())
            or not retired._matches_journal_roster(state, actual, devices)):
        raise TranscendSysError("cannot prove the evacuated source is unregistered")


def _restore_name(state, zone, binding, roster, active_fn, actual):
    """Release any parked orphan holder and bind canonical /dev/md/<pool>_z<idx> to device."""
    device, uuid, records, scan = binding
    if _verify_members(state, zone, device, records, active_fn, roster) != uuid:
        raise TranscendSysError("recovered MD changed during mount")
    if scan:
        _registered_id(state, zone, device, uuid, roster, actual)
    else:
        _verify_unregistered(state, zone, device, uuid, roster, actual)
    registered = {dev for dev, _ in roster.values()}
    for member, record in records:
        if os.path.exists(member["part_path"]) and quarantine._holders(member["part_path"]):
            quarantine._guid(state, member, record)
            if retired._release_orphan(state, member, record, registered):
                run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    path = zone["md_path"]
    if os.path.realpath(path) == device:
        return
    if os.path.lexists(path):
        raise TranscendSysError(f"canonical MD name is occupied at {path}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.symlink(device, path)
    except FileExistsError:
        pass
    if os.path.realpath(path) != device:
        raise TranscendSysError(f"canonical MD name {path} could not be bound to {device}")


def restore(state, bindings, active_fn):
    """Restore canonical /dev/md/<pool>_z<idx> symlinks after proving full mounted Btrfs roster."""
    if not bindings:
        return []
    actual = {idx: binding[0] for idx, binding in bindings.items() if binding[3]}
    try:
        roster = retired._mounted_members(state, actual)
    except (OSError, TranscendSysError) as error:
        return [f"recovered MD names deferred: {error}"]
    if not roster:
        return ["recovered MD names deferred: cannot prove the entire mounted device roster"]
    warnings = []
    for zone in state["zones"]:
        idx = zone["zone_idx"]
        if idx in bindings:
            try:
                _restore_name(state, zone, bindings[idx], roster, active_fn, actual)
            except (OSError, TranscendSysError) as error:
                warnings.append(f"zone {idx} name binding deferred: {error}")
    return warnings
