"""Drive IDs are never handed out twice.

An ID is counted in the saved state before any partition label carries it. An ID that a recorded drive or a pending
replace holds, or whose `<pool>_<id>_p<n>` labels are already on an attached disk, is skipped. A disk left labelled
by an interrupted `add` or `replace`, or by an earlier pool of the same name, therefore never shares labels with the
next drive.
"""
from __future__ import annotations

import re
from typing import Any

from transcend_sys import TranscendSysError

MAX_DRIVE_IDS = 4096
MAX_INVENTORY_ROWS = 65536


def labelled_ids(pool: str, rows: list[dict[str, Any]]) -> set[str]:
    """Drive IDs named by this pool's partition labels on the attached disks."""
    assert pool, "pool name required"
    pattern = re.compile(re.escape(pool) + r"_(d[0-9]{1,6})_p[0-9]{1,3}")
    found: set[str] = set()
    for row in rows[:MAX_INVENTORY_ROWS]:
        match = pattern.fullmatch(row.get("partlabel") or "")
        if match:
            found.add(match.group(1))
    return found


def for_new_pool(pool: str, disks: list[str], rows: list[dict[str, Any]]) -> list[str]:
    """IDs for the disks of a new pool, lowest first. An ID on a partition label elsewhere is skipped: a disk of an earlier pool with this
    name may still be attached. The labels on the given disks do not count, because these disks are about to be partitioned again."""
    taken = labelled_ids(pool, [row for row in rows if row.get("pkname") not in disks])
    free = [f"d{number}" for number in range(len(taken) + len(disks)) if f"d{number}" not in taken]
    return free[:len(disks)]


def held_ids(state: dict[str, Any]) -> set[str]:
    """Drive IDs that the saved state uses, including those a pending replace or add has given out."""
    held = {d["drive_id"] for d in state["drives"]}
    journal = state.get("pending_replace") or state.get("pending_add") or {}
    held.update(journal.get("previous_ids", []))
    if journal.get("new_id"):
        held.add(journal["new_id"])
    return held


def allocate(state: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """Return a fresh d<N> and advance the saved counter. Save the state before writing a label with the ID."""
    taken = held_ids(state) | labelled_ids(state["pool"], rows)
    first = int(state.get("next_drive_num", 0))
    assert first >= 0, "the drive ID counter must not be negative"
    for number in range(first, first + MAX_DRIVE_IDS):
        candidate = f"d{number}"
        if candidate not in taken:
            state["next_drive_num"] = number + 1
            return candidate
    raise TranscendSysError("exhausted drive_id allocation")
