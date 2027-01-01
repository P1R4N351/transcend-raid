"""The journal of a zone split, saved in the pool state as `pending_relayout` before the split changes anything.

It records the zone as it was: its array's UUID, its members' partition GUIDs, and the Btrfs device IDs of the pool's
other zones. For every piece it records the zone number and array UUID the piece will have and, for each of its
drives, the partition the drive gets there: its number, its GUID and the partitions it replaces. `relayout` finishes
a pending split from the last saved sub-step, and `reprotect` settles one before it repairs the pool. Every other
command that changes the pool waits. This module only reads the journal.

A journal without a zone number (zone_idx None) opens new zones above the highest one, which set-redundancy does once the
pool has its new redundancy. It starts at the phase in which a split has only its pieces left to build.
"""
from __future__ import annotations

from typing import Any

from transcend_sys import LOCK_NOTES

KEY = "pending_relayout"
# Saved in this order. The pieces are built after "partitioned", each with sub-steps of its own.
PHASES = ("planned", "evacuated", "cleared", "partitioned")


def command(state: dict[str, Any]) -> str:
    """The command that finishes a pending split."""
    return f"relayout --pool {state['pool']}"


def opens_only(state: dict[str, Any]) -> bool:
    """Whether the pending journal only opens new zones, and has no zone to take apart."""
    return state[KEY]["zone_idx"] is None


def describe(journal: dict[str, Any]) -> str:
    pieces = ", ".join(str(piece["zone_idx"]) for piece in journal["pieces"])
    if journal["zone_idx"] is None:
        return f"opening of new zones {pieces}"
    return f"split of zone {journal['zone_idx']} into zones {pieces}"


def refusal(state: dict[str, Any]) -> str:
    """Why another pool command must wait, and how to finish the pending split."""
    journal = state.get(KEY)
    assert journal, "no pending relayout"
    return f"pending {describe(journal)}; finish it with `{command(state)}`"


def unbuilt(journal: dict[str, Any]) -> list[dict[str, Any]]:
    """The pieces that are neither saved zones nor dropped yet, in order."""
    assert set(journal["done"]) <= {piece["zone_idx"] for piece in journal["pieces"]}, "done names only this split's pieces"
    return [piece for piece in journal["pieces"] if piece["zone_idx"] not in journal["done"]]


def advice(state: dict[str, Any], running: bool | None = False) -> str | None:
    """The status line for a pending split. `running` says whether a command holds the pool's lock, None if that cannot be
    told."""
    journal = state.get(KEY)
    if not journal:
        return None
    verb, way_on = ("stopped", f"Run `{command(state)}` to finish it.") if running is False else ("is", LOCK_NOTES[running])
    return (f"The {describe(journal)} {verb} in phase {journal['phase']}, with {len(journal['done'])} of "
            f"{len(journal['pieces'])} pieces finished. {way_on}")


def report(state: dict[str, Any], running: bool | None = False) -> dict[str, Any]:
    """The status fields for a pending split. relayout_in_progress is None when there is none."""
    return {KEY: state.get(KEY), "relayout_status": advice(state, running), "relayout_in_progress": running if state.get(KEY) else None}


def planned_deletions(state: dict[str, Any]) -> set[tuple[str, int]]:
    """Partitions, as (drive, number), that the pending split deletes while it rewrites the partition tables. A
    deletion happens before the state is saved again, so after an interruption the saved record can outlive the
    partition. Tables change only in phase "cleared"."""
    journal = state.get(KEY)
    if not journal or journal["phase"] != "cleared":
        return set()
    return {(did, int(num)) for piece in journal["pieces"] for did, slot in piece["slots"].items()
            for num, _guid in slot["delete"]}


def wiped_pieces(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Unfinished pieces whose array may already be a Btrfs device: the run stopped after it wiped the array and
    before it saved the piece as a zone."""
    journal = state.get(KEY)
    return [piece for piece in unbuilt(journal) if piece.get("phase") == "wiped"] if journal else []
