"""Remember which drives each zone runs without.

A drive that drops out keeps what it had, and its superblocks go on showing all members in service. Those of the others say that it is gone. But when only
the old drive is attached at the next start, nothing tells any more that the pool went on without it. A mirror can start with it alone, and a raid6 of four
with two drives that had dropped out together. The pool would then come up with an old state, and what was written since would be gone without a word.

So the pool's file says which drives each zone runs without, and since when. assemble saves that at its end, and the health check whenever it has changed.
A replace can take days, and meanwhile only that command may change the pool's file. The health check then writes to a file of its own beside it, until the
command has ended. The new disk of a replace or an add that has not ended counts as a drive of its zones, too: md goes on when the command was killed. A
start only asks because of all this. Which slices are current is still decided by md's superblocks: a drive that was given back in the meantime can still be
on record here."""
from __future__ import annotations

import json
import os
from typing import Any, Callable

import transcend_replace_journal as replacing
import transcend_sys as storage

KEY, BASE = "out_of_service", "instead_of"


def beside(state_dir: str, pool: str) -> str:
    """The file for what the health check notes while a command is at work."""
    return os.path.join(state_dir, f"{pool}.out-of-service")


def note(saved: dict[str, Any], parts: dict[str, Any]) -> str:
    """The content of that file, with this record, and the one that the pool's file has (saved), which it is to take the place of. It counts only for this
    filesystem: a pool of the same name can have been made since."""
    return json.dumps({"filesystem": saved.get("btrfs_uuid"), KEY: parts.get(KEY, {}), BASE: saved.get(KEY, {})}, indent=2, sort_keys=True) + "\n"


def add_note(state: dict[str, Any], path: str) -> None:
    """Take the record from this file, if it is there. When the pool's file has got another one since that was written, a start has saved it: then a drive that is
    on one of them counts, and one that is on both keeps the time that the pool's file has."""
    try:
        with open(path, encoding="utf-8") as file:
            noted = json.load(file)
        if noted["filesystem"] != state.get("btrfs_uuid"):
            return
        zones, base = noted[KEY], noted[BASE]
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise storage.TranscendSysError(f"{path} cannot be read, which says what drives the pool ran without: {error!r}. If all drives are attached, "
                                        "delete this file and run the command again") from error
    known = state.get(KEY, {})
    if known != base:
        zones = {idx: {**zones.get(idx, {}), **known.get(idx, {})} for idx in sorted({*zones, *known})}
    if zones != known:
        state[KEY] = zones


def on_record(state: dict[str, Any], zone: dict[str, Any]) -> dict[str, int]:
    """The drives of this zone that it ran without when the pool ran last, and when that was first noticed."""
    return {did: since for did, since in state.get(KEY, {}).get(str(zone["zone_idx"]), {}).items()
            if any(member["drive_id"] == did for member in replacing.with_joining(state, zone)["members"])}


def runs_without(state: dict[str, Any], idx: int, out: list[str], now: int) -> dict[str, Any]:
    """The part of the pool's state that says that this zone runs without these drives and with all others. One that is on record keeps its time."""
    known = state.get(KEY, {})
    before = known.get(str(idx), {})
    zones = {**known, str(idx): {did: before.get(did, now) for did in out}}
    return {KEY: {key: drives for key, drives in zones.items() if drives}}


def record(state: dict[str, Any], views: list[dict[str, Any]], members_of: Callable[[str], set[str]], now: int) -> dict[str, Any]:
    """The part of the pool's state that says which drives each zone runs without. None when there are none, and none were on record. views is what status
    says of the zones, and members_of names the members of an array that are not faulty. A zone that has failed or is missing takes no data. So what is on
    record of it stays, and the drives that it lost last are not among them. Of a zone that a command has emptied nothing is on record: it gets a new array.

    An array that has all its members can still run without one that the zone lists: a drive that is being replaced leaves it as soon as md has filled the new
    disk. A new disk that md has never filled is not on record. It cannot start anything."""
    from transcend_dirty_start import filled  # it imports this module
    found = {}
    for zone, view in zip(state["zones"], views):
        before, listed, members = on_record(state, zone), zone["members"], replacing.with_joining(state, zone)["members"]
        if zone["zone_idx"] == replacing.emptied_zone(state):
            continue
        if view["degraded"] < 0 or "failure" in view:
            out = before
        elif view["degraded"] == 0 and len(members) == len(listed):
            out = {}
        else:
            active = members_of(view["real_dev"])
            gone = [member for member in members if os.path.realpath(member["part_path"]) not in active]
            out = {member["drive_id"]: before.get(member["drive_id"], now) for member in gone
                   if member in listed or filled(member["part_path"]) is not False} if active else before
        if out:
            found[str(zone["zone_idx"])] = out
    return {KEY: found} if found or KEY in state else {}

