"""Resolve saved pool records against uniquely identified, current GPT partitions."""
from __future__ import annotations

import json
import os
import re
from typing import Any

import transcend_relayout_journal as relaying
import transcend_replace_journal as replacing
from transcend_last_write import last_write, shortly
from transcend_sys import DoubtfulDisksError, TranscendSysError, guids_on_record, is_strange, part_path, run_cmd

COPY_HINT = "; if a copy of a drive is attached, detach the copy"


def _partition_inventory() -> list[dict[str, Any]]:
    """Read partition labels, PARTUUIDs, kernel parents and the disks' serial numbers in one lsblk snapshot."""
    reply = run_cmd(["lsblk", "--json", "--list", "--paths", "--output", "PATH,PKNAME,TYPE,PARTLABEL,PARTUUID,SERIAL"])
    return json.loads(reply.stdout)["blockdevices"]


def shows_serial(rows: list[dict[str, Any]], part: str, serial: str | None) -> bool:
    """Whether the disk of this partition shows this serial number, and no other disk does. Some USB bridges give all their disks the same one."""
    disk = next((row.get("pkname") for row in rows if row["path"] == part), None)
    return bool(serial) and [row["path"] for row in rows if row.get("type") == "disk" and row.get("serial") == serial] == [disk]


def _detached(path: str, drive_id: str) -> str:
    """Use the same non-device spelling as replacement of a recycled device node."""
    suffix = f"#detached-{drive_id}"
    return path if path.endswith(suffix) else path + suffix


def detach(state: dict, drive_id: str) -> None:
    """Give the paths of an attached drive the spelling of one that is away. Its disk is about to be wiped: what is at these nodes then is
    another drive's."""
    drive = next(d for d in state["drives"] if d["drive_id"] == drive_id)
    slices = [ref for ref in (*(m for zone in state["zones"] for m in zone["members"]), *state["unprotected_tails"]) if ref["drive_id"] == drive_id]
    drive["path"] = _detached(drive["path"], drive_id)
    for ref in (*drive["partitions"], *slices):
        if ref.get("part_path"):
            ref["part_path"] = _detached(ref["part_path"], drive_id)


def _validate_drive_owners(
    drives: list, resolved: dict, labeled_parents: set[str], strict_unlabeled: bool, allowed_missing: set, occupied: set,
    vacated: set = frozenset(),
) -> None:
    """Verify each active drive maps cleanly to one physical parent disk. A `vacated` partition may be gone or still
    shown by a kernel that has not reread the table; the opening that planned its deletion checks the slot itself."""
    owners: dict[str, str] = {}
    for drive in drives:
        did = drive["drive_id"]
        if drive.get("status") in ("removed", "replaced"):
            continue
        records = drive["partitions"]
        parents = {resolved[did, p["part_num"]][0] for p in records if (did, p["part_num"]) in resolved}
        if not parents:
            if strict_unlabeled and os.path.exists(drive["path"]) and drive["path"] not in labeled_parents:
                raise TranscendSysError(f"cannot establish the identity of occupied slot for {did}")
            continue
        if len(parents) != 1:
            raise DoubtfulDisksError(f"incomplete or conflicting partition identities for {did}{COPY_HINT}")
        parent = parents.pop()
        for part in records:
            number = part["part_num"]
            if (did, number) not in resolved and (did, number) not in vacated and (
                    (did, number) not in allowed_missing or part_path(parent, number) in occupied):
                raise DoubtfulDisksError(f"incomplete or conflicting partition identities for {did}{COPY_HINT}")
        if parent in owners:
            raise DoubtfulDisksError(f"drive IDs {did} and {owners[parent]} resolve to {parent}{COPY_HINT}")
        owners[parent] = did


def _own_and_strange(state: dict, rows: list[dict[str, Any]]) -> tuple[dict[tuple, dict], dict[str, dict[tuple, dict]]]:
    """The pool's own partitions among these, and by disk the strange ones that have its labels."""
    labels = _labels(state, state["drives"])
    own: dict[tuple, dict] = {}
    strange: dict[str, dict[tuple, dict]] = {}
    for row in rows:
        key, known = labels.get(row.get("partlabel"), (None, None))
        if key and is_strange(row.get("partuuid"), known):
            strange.setdefault(row.get("pkname"), {})[key] = row
        elif key:
            own[key] = row
    return own, strange


def _copy_age(state: dict, slices: dict, own: dict) -> str | None:
    """None for a disk of which no slice is in an md array with one of the pool's own partitions. Any other is a copy of a drive: "old" when the pool
    was used for more than a few minutes since then, else "current". Whether a current one lacks something all the same is for refuse_old_slices to say:
    a power failure can leave a difference in one array."""
    age = None
    for zone in state.get("zones", []):
        members = [(m["drive_id"], m["part_num"]) for m in replacing.with_joining(state, zone)["members"]]
        copied = {last_write(slices[key]["path"]) for key in members if key in slices}
        beside = {last_write(own[key]["path"]) for key in members if key in own} if copied else set()
        for uuid, _, moment in copied:
            others = [when for array, _, when in beside if uuid and array == uuid]
            if any(shortly(moment, when) for when in others):
                return "current"
            age = "old" if others else age
    return age


def adopt_copies(state: dict, rows: list[dict[str, Any]]) -> None:
    """Take a copy of a drive for the drive. The disk to which a drive was copied can have got other PARTUUIDs. Its slices are in the pool's
    arrays all the same, which no slice of another pool is. The saved partitions then get the PARTUUIDs of the copy. A copy that lacks what the
    pool wrote since is not taken. Beside the drive, every copy is refused like one that has the same PARTUUIDs."""
    records = {(d["drive_id"], p["part_num"]): p for d in state["drives"] for p in d["partitions"]}
    own, strange = _own_and_strange(state, rows)
    there = dict(own)
    for slices in strange.values():
        age = _copy_age(state, slices, own)
        for key, row in slices.items() if age else ():
            if key in there:
                raise _ambiguous(key, there[key]["path"], row)
            there[key] = row
            if age == "current":
                records[key]["partuuid"] = row["partuuid"]


def own_slices(state: dict, rows: list[dict[str, Any]]) -> list[str]:
    """The pool's own partitions among these. A copy can have the same PARTUUIDs; then its partitions are here too."""
    labels = _labels(state, state["drives"])
    return [row["path"] for row in rows if row.get("partlabel") in labels and not is_strange(row.get("partuuid"), labels[row["partlabel"]][1])]


def is_another(state: dict, path: str, label: str) -> bool:
    """Whether the partition at this node has the label of one of the pool's own, but not this label. When a drive is missing, the disk of one that was replaced
    before can have its name."""
    others = _labels(state, state["drives"]).keys() - {label}
    return bool(others) and any(row["path"] == path and row.get("partlabel") in others for row in _partition_inventory())


def left_slices(state: dict, rows: list[dict[str, Any]] | None = None) -> set[str]:
    """The pool's own partitions that no zone lists: what a drive that was lost or replaced has kept, and free space that was partitioned before. When a repair has saved on
    which drives it builds an emptied zone again (recovery_member_ids), the slices of the others belong to them as well, although the zone lists them until it has ended."""
    journals = (state.get("pending_remove") or {}, (state.get("pending_reclaim") or {}).get("fallback") or {})
    built_on = {journal["zone_idx"]: journal["recovery_member_ids"] for journal in journals if journal.get("recovery_member_ids")}
    listed = {(member["drive_id"], member["part_num"]) for zone in state["zones"] for member in zone["members"]
              if member["drive_id"] in built_on.get(zone["zone_idx"], [member["drive_id"]])}
    kept = [dict(drive, partitions=[part for part in drive["partitions"] if (drive["drive_id"], part["part_num"]) not in listed]) for drive in state["drives"]]
    labels = _labels(state, kept)
    return {os.path.realpath(row["path"]) for row in (_partition_inventory() if rows is None else rows)
            if row.get("partlabel") in labels and not is_strange(row.get("partuuid"), labels[row["partlabel"]][1])}


def with_old_copies(state: dict, rows: list[dict[str, Any]], candidates: list[list[str]]) -> list[list[str]]:
    """Each zone's candidates, and beside them the slices of old copies, which adopt_copies has not taken: md can have put these into the zone's array."""
    own, strange = _own_and_strange(state, rows)
    copies = [slices for slices in strange.values() if _copy_age(state, slices, own)]
    zones = [replacing.with_joining(state, zone) for zone in state["zones"]]
    members = [[(m["drive_id"], m["part_num"]) for m in zone["members"]] if copies else [] for zone in zones]
    return [[*paths, *(slices[key]["path"] for slices in copies for key in keys if key in slices)] for paths, keys in zip(candidates, members)]


def _ambiguous(key: tuple[str, int], first: str, row: dict[str, Any]) -> TranscendSysError:
    """The refusal of a second partition with the same label."""
    return DoubtfulDisksError(f"ambiguous partition identity for {key}: {first} and {row['path']} have the same label {row['partlabel']}; "
                             "detach the disk that is not part of this pool")


def _labels(state: dict, drives: list) -> dict[str, tuple[tuple[str, int], frozenset[str] | None]]:
    """The labels of these drives' partitions: which one it is, and the PARTUUIDs by which the pool knows it, None for one saved without."""
    known = guids_on_record(state) or None
    return {f"{state['pool']}_{d['drive_id']}_p{p['part_num']}": ((d["drive_id"], p["part_num"]), known if p.get("partuuid") else None)
            for d in drives for p in d["partitions"]}


def absent_drives(state: dict) -> set[str]:
    """The drives in service that are not attached. The paths must be fresh."""
    return {d["drive_id"] for d in state["drives"] if d.get("status") not in ("removed", "replaced", "failed") and not os.path.exists(d["path"])}


def look_alikes(state: dict, away: set[str]) -> dict[str, str]:
    """For each of these missing drives: what to say of a disk that has partitions with its labels, but not the ones that this pool made. The
    pool does not use such a disk, and whoever looks for the drive may take it for that."""
    own, strange = _own_and_strange(state, _partition_inventory()) if away else ({}, {})
    found: dict[str, str] = {}
    for disk, slices in strange.items():
        for did in sorted({did for did, _ in slices} & away - set(found)):
            found[did] = (f"{disk} was {did} or is a copy of it, but the pool was used without it since then, so it lacks what was written. The pool "
                          "does not use it: detach it.") if _copy_age(state, slices, own) else (
                f"{disk} has partitions with the labels of {did}, but with other PARTUUIDs than the pool saved, and they are in no md array with the "
                "pool's drives: it is a disk of another pool with this name, or an old copy. The pool does not use it.")
    return found


def name_look_alikes(state: dict, views: list[dict[str, Any]]) -> None:
    """Add what look_alikes says to the status of the drives."""
    found = look_alikes(state, {view["drive_id"] for view in views if view["status"] == "missing"})
    for view in views:
        view["look_alike"] = found.get(view["drive_id"])


def _note_serials(drives: list[dict[str, Any]], resolved: dict, rows: list[dict[str, Any]]) -> None:
    """A copy can have taken the place of a drive. The drive's serial number is that of the disk which has its partitions now; a disk that shows
    none changes nothing."""
    parents = {did: parent for (did, _number), (parent, _path) in resolved.items()}
    serials = {row["path"]: row["serial"] for row in rows if row.get("serial")}
    for drive in drives:
        if parents.get(drive["drive_id"]) in serials:
            drive["serial"] = serials[parents[drive["drive_id"]]]


def _locate_partitions(state: dict, loop_only: bool, strict_unlabeled: bool = True,
                       allowed_missing: set | None = None, vacated: set = frozenset()) -> dict:
    """Require a unique matching partition label, slot and parent for every present drive. A partition that has the label but none of the
    PARTUUIDs that the pool has on record is not the pool's (is_strange) and is passed over, unless it is a copy (adopt_copies)."""
    drives = state["drives"]
    used = [d for d in drives if d.get("status") not in ("removed", "replaced")]
    if not any(d["partitions"] for d in used):
        return {}
    resolved = {}
    rows = _partition_inventory()
    adopt_copies(state, rows)
    wanted = _labels(state, used)
    for row in rows:
        key, own = wanted.get(row.get("partlabel"), (None, None))
        if key is None or is_strange(row.get("partuuid"), own):
            continue
        parent, path = row.get("pkname"), row.get("path")
        if not parent or not path or row["type"] != "part" or not parent.startswith("/dev/"):
            raise TranscendSysError(f"invalid partition identity for {key}")
        if key in resolved:
            raise _ambiguous(key, resolved[key][1], row)
        if part_path(parent, key[1]) != path:
            raise TranscendSysError(f"ambiguous partition identity for {key}: {path} has the label of partition {key[1]}")
        if loop_only and not re.fullmatch(r"/dev/loop[0-9]+", parent):
            raise TranscendSysError(f"loop-only recovery refuses {parent}")
        resolved[key] = (parent, path)
    labeled_parents = {row["pkname"] for row in rows if row.get("partlabel") and row.get("pkname")}
    occupied = {row.get("path") for row in rows}
    _validate_drive_owners(drives, resolved, labeled_parents, strict_unlabeled, allowed_missing or set(), occupied,
                           vacated)
    _note_serials(used, resolved, rows)
    return resolved


def _planned_deletions(state: dict) -> set:
    """Partitions that an unfinished zone opening of the pending replace or add planned to delete. The opening deletes
    them before it saves the state again, so after an interruption the saved record outlives the partition. A
    pending split deletes the slices of the zone it splits in the same way."""
    planned = set(relaying.planned_deletions(state))
    journal = replacing.pending(state)
    if not journal:
        return planned
    for step in journal["steps"][:replacing.MAX_STEPS]:
        if step["zone_idx"] in journal["done"]:
            continue
        for did, plan in ((step.get("open") or {}).get("tails") or {}).items():
            planned.update((did, int(num)) for num, _guid in plan.get("delete", []))
    return planned


def refresh_device_paths(state: dict, loop_only: bool, *, strict_unlabeled: bool = True) -> None:
    """Refresh all aliases together, including preassembled arrays and detached members."""
    if not state["drives"]:
        return
    allowed = {(d["drive_id"], p["part_num"]) for d in state["drives"] for p in d["partitions"]
               if p.get("reclaim_failed")}
    receipt = state.get("pending_reclaim") or {}
    for zone in state.get("zones", []):
        if zone["zone_idx"] == receipt.get("zone_idx"):
            allowed.update((m["drive_id"], m["part_num"]) for m in zone["members"] if m["drive_id"] in receipt["parts"])
    resolved = _locate_partitions(state, loop_only, strict_unlabeled=strict_unlabeled, allowed_missing=allowed, vacated=_planned_deletions(state))
    paths = {}
    for drive in state["drives"]:
        did = drive["drive_id"]
        parent = None
        for p in drive["partitions"]:
            key = (did, p["part_num"])
            if key in resolved:
                parent, p["part_path"] = resolved[key]
            else:
                p["part_path"] = _detached(p["part_path"], did)
            paths[key] = p["part_path"]
        drive["path"] = parent or _detached(drive["path"], did)
    refs = [member for zone in state["zones"] for member in zone["members"]]
    refs.extend(tail for tail in state["unprotected_tails"] if tail.get("part_num") is not None)
    for ref in refs:
        key = (ref["drive_id"], ref["part_num"])
        if key not in paths:
            raise TranscendSysError(f"partition {key} absent from saved drive records")
        ref["part_path"] = _detached(paths[key], key[0]) if ref.get("quarantined_slot") else paths[key]
