"""The conversion of a pool between single and double redundancy, as a journal that a kill or a power cut cannot lose.

state["pending_conversion"] = {"target": "sdr" or "ddr"} is saved before the first step and removed by the save that makes
the target the redundancy of the pool. Until then state["redundancy"] is "sdr", whichever way the conversion goes: some
zones have one redundancy and some the other, and single redundancy is all that the pool as a whole guarantees. reprotect
therefore repairs at single redundancy, which takes the least space and the fewest drives. A zone that the conversion has
emptied is finished by whoever runs next: for the target, or at single redundancy when it has lost a slice since.

Every zone is emptied and built again under the journal of a zone rebuild (transcend_zone_rebuild), and its new record is
saved before the next zone is touched. No list says which zones are done: an array for one redundancy never has the level
and the width of one for the other, so each zone's record tells. A later run therefore goes on where an earlier one
stopped, also after a repair in between, and a run with the other redundancy goes back by the same steps.

This module reads the state and decides. transcend_ops runs the steps."""
from __future__ import annotations

from typing import Any

from transcend_math import compute_zone_usable, select_zone_geometry, zone_redundancy

KEY = "pending_conversion"


def other(redundancy: str) -> str:
    return "ddr" if redundancy == "sdr" else "sdr"


def unconverted(state: dict[str, Any], target: str) -> list[dict[str, Any]]:
    """The zones whose array does not have the target's redundancy."""
    return [z for z in state["zones"] if zone_redundancy(z["raid_level"], z["raid_devices"]) != target]


def begin(state: dict[str, Any], target: str) -> None:
    """Record the conversion, or turn a pending one round. The caller saves the state before anything changes. A zone that
    was emptied for a conversion is built for the new target; one that a repair has emptied is the repair's."""
    state[KEY] = {"target": target}
    state["redundancy"] = "sdr"
    if (state.get("pending_reprotect") or {}).get("redundancy"):
        state["pending_reprotect"]["redundancy"] = target


def withdraw(state: dict[str, Any]) -> bool:
    """Drop a conversion that has converted nothing: the pool has the redundancy again that all its zones have. False when
    a zone has been converted or is being built."""
    before = other(state[KEY]["target"])
    if state.get("pending_reprotect") or unconverted(state, before):
        return False
    commit(state, before)
    return True


def commit(state: dict[str, Any], redundancy: str) -> None:
    """Every zone has this redundancy: it is the pool's, and nothing is pending any more."""
    assert not unconverted(state, redundancy), "a pool has the redundancy that all its zones have"
    state["redundancy"] = redundancy
    del state[KEY]


def plan(state: dict[str, Any], target: str, usable: dict[int, int], degraded: set[int]) -> list[tuple[dict[str, Any], int]]:
    """The zones to build again, in order, each with the protected bytes it has afterwards. `usable` is how many of its
    slices each zone can be built on. A degraded zone comes first, because it has the least redundancy left. A zone with
    too few drives for the target comes last: it leaves the pool, and until then it can take the data of the others."""
    rows = []
    for zone in state["zones"]:
        if zone["zone_idx"] in degraded or zone_redundancy(zone["raid_level"], zone["raid_devices"]) != target:
            geometry = select_zone_geometry(usable[zone["zone_idx"]], target)
            rows.append((zone, compute_zone_usable(zone["span_bytes"], *geometry) if geometry else 0))
    return sorted(rows, key=lambda row: (not row[1], row[0]["zone_idx"] not in degraded, -row[0]["zone_idx"]))


def room(state: dict[str, Any], rows: list[tuple[dict[str, Any], int]]) -> int:
    """The least protected space that the pool has on the way. While a zone is built again, the others hold everything."""
    space = {z["zone_idx"]: z["usable_bytes"] for z in state["zones"]}
    least = []
    for zone, after in rows:
        space[zone["zone_idx"]] = 0
        least.append(sum(space.values()))
        space[zone["zone_idx"]] = after
    return min(least)


def command(state: dict[str, Any], redundancy: str) -> str:
    return f"set-redundancy --pool {state['pool']} --redundancy {redundancy}"


def ways_on(state: dict[str, Any]) -> str:
    target = state[KEY]["target"]
    return f"finish it with `{command(state, target)}`, or go back with `{command(state, other(target))}`"


def refusal(state: dict[str, Any]) -> str:
    """Why another pool command must wait, and how to end the pending conversion."""
    return f"pending conversion to {state[KEY]['target']}; {ways_on(state)}"


def progress(state: dict[str, Any]) -> str:
    total = len(state["zones"])
    return f"{total - len(unconverted(state, state[KEY]['target']))} of {total} zones have the new redundancy"


def report(state: dict[str, Any], running: bool | None) -> dict[str, Any]:
    """The status fields for a pending conversion. `running` says whether a command holds the pool's lock, None if that
    cannot be told."""
    if not state.get(KEY):
        return {KEY: None, "conversion_status": None, "conversion_in_progress": None}
    lead = f"Conversion to {state[KEY]['target']}: {progress(state)}."
    end = {True: "A pool operation holds the lock. Check status when it finishes.",
           None: "Cannot read the pool lock. Check for an active operation before you go on."}.get(
        running, f"It was interrupted: {ways_on(state)}.")
    return {KEY: state[KEY], "conversion_status": f"{lead} {end}", "conversion_in_progress": running}
