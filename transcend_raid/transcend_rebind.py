"""Resolve saved pool records against uniquely identified, current GPT partitions."""
from __future__ import annotations

import json
import os
import re
from typing import Any

import transcend_relayout_journal as relaying
import transcend_replace_journal as replacing
from transcend_sys import TranscendSysError, part_path, run_cmd


def _partition_inventory() -> list[dict[str, Any]]:
    """Read partition labels and their kernel parents in one lsblk snapshot."""
    reply = run_cmd(["lsblk", "--json", "--list", "--paths", "--output", "PATH,PKNAME,TYPE,PARTLABEL"])
    return json.loads(reply.stdout)["blockdevices"]


def _detached(path: str, drive_id: str) -> str:
    """Use the same non-device spelling as replacement of a recycled device node."""
    suffix = f"#detached-{drive_id}"
    return path if path.endswith(suffix) else path + suffix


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
            raise TranscendSysError(f"incomplete or conflicting partition identities for {did}")
        parent = parents.pop()
        for part in records:
            number = part["part_num"]
            if (did, number) not in resolved and (did, number) not in vacated and (
                    (did, number) not in allowed_missing or part_path(parent, number) in occupied):
                raise TranscendSysError(f"incomplete or conflicting partition identities for {did}")
        if parent in owners:
            raise TranscendSysError(f"drive IDs {did} and {owners[parent]} resolve to {parent}")
        owners[parent] = did


def _locate_partitions(pool: str, drives: list, loop_only: bool, strict_unlabeled: bool = True,
                       allowed_missing: set | None = None, vacated: set = frozenset()) -> dict:
    """Require a unique matching partition label, slot and parent for every present drive."""
    wanted = {
        f"{pool}_{d['drive_id']}_p{p['part_num']}": (d["drive_id"], p["part_num"])
        for d in drives if d.get("status") not in ("removed", "replaced")
        for p in d["partitions"]
    }
    if not wanted:
        return {}
    resolved = {}
    rows = _partition_inventory()
    for row in rows:
        key = wanted.get(row.get("partlabel"))
        if key is None:
            continue
        parent, path = row.get("pkname"), row.get("path")
        if not parent or not path or row["type"] != "part" or not parent.startswith("/dev/"):
            raise TranscendSysError(f"invalid partition identity for {key}")
        if key in resolved or part_path(parent, key[1]) != path:
            raise TranscendSysError(f"ambiguous partition identity for {key}")
        if loop_only and not re.fullmatch(r"/dev/loop[0-9]+", parent):
            raise TranscendSysError(f"loop-only recovery refuses {parent}")
        resolved[key] = (parent, path)
    labeled_parents = {row["pkname"] for row in rows if row.get("partlabel") and row.get("pkname")}
    occupied = {row.get("path") for row in rows}
    _validate_drive_owners(drives, resolved, labeled_parents, strict_unlabeled, allowed_missing or set(), occupied,
                           vacated)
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
    resolved = _locate_partitions(state["pool"], state["drives"], loop_only,
                                  strict_unlabeled=strict_unlabeled, allowed_missing=allowed,
                                  vacated=_planned_deletions(state))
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
