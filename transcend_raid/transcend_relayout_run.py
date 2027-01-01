"""Relayout execution: split one zone into the pieces that transcend_relayout planned.

A split moves the zone's data to the pool's other zones (btrfs device remove), stops the zone's array and clears its
members' md superblocks, replaces each member's slice by one partition per piece, gives a drive that ends inside the
zone a partition in every piece it reaches, and then builds each piece as a zone of its own and adds it to Btrfs.

What a rerun needs is saved before the step that needs it (transcend_relayout_journal):
- Until Btrfs has let the zone go, the split can be dropped and the pool is as it was. It is dropped when the pool is
  no longer healthy, or when Btrfs runs out of space while the data moves.
- After that the zone holds no pool data. An array that Btrfs does not use may be stopped and built again; one that
  Btrfs uses is final.
- A piece is built from those of its planned drives that are present and carry its partition. With too few of them for
  the pool's redundancy, their partitions become unprotected tails.

Pieces get zone numbers that were never used, so no record of the old zone can be mistaken for a record of a piece.
The system is reached only through `helpers`, which transcend_ops supplies.
"""
from __future__ import annotations

import copy
import os
from typing import Any

import transcend_ops_ext as ext
import transcend_relayout as planner
import transcend_relayout_journal as journaling
from transcend_math import compute_zone_usable, select_zone_geometry
from transcend_rebind import left_slices
from transcend_sys import NAMES_ADVICE, TranscendSysError, md_dev_path, takes_no_write

KEY = journaling.KEY
RETIRED = ("removed", "replaced", "failed")
ENOSPC = ": no space left on device"


def _drives(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {d["drive_id"]: d for d in state["drives"]}


def _present(drive: dict[str, Any], helpers: dict[str, Any]) -> bool:
    """A drive that is enrolled, attached and answers."""
    return (drive.get("status") not in RETIRED and "#detached-" not in drive["path"]
            and helpers["drive_present"](drive["path"]))


def _roster(state: dict[str, Any], helpers: dict[str, Any]) -> dict[str, int]:
    """The Btrfs device ID of every device of the mounted pool, by device node. A missing device is an error."""
    rows = helpers["btrfs_device_list"](state["mountpoint"], strict=True)
    roster = {os.path.realpath(path): devid for devid, path in rows}
    assert len(roster) == len(rows), "Btrfs lists each device once"
    return roster


def check_headroom(state: dict[str, Any], zone: dict[str, Any], usage: dict[str, int], margin: float) -> None:
    """The zone's data must fit on the pool's other zones as they are now, with the usual margin to spare. A fresh
    plan of the drives is no measure here: it counts capacity that the split has not made yet."""
    assert 0.0 < margin <= 1.0, "margin is a share of the remaining capacity"
    remaining = sum(z["usable_bytes"] for z in state["zones"] if z["zone_idx"] != zone["zone_idx"])
    if usage["used_bytes"] > int(remaining * margin) or usage["free_est_bytes"] < zone["usable_bytes"]:
        raise TranscendSysError(
            f"insufficient headroom to split zone {zone['zone_idx']} of {state['pool']}: used={usage['used_bytes']} "
            f"free={usage['free_est_bytes']} zone={zone['usable_bytes']} other zones={remaining}")


def _plan_pieces(state: dict[str, Any], zone: dict[str, Any], plan: dict[str, Any], parts: dict[str, str],
                 first: int) -> list[dict[str, Any]]:
    """Each piece's zone number, array UUID and partitions. Partition numbers and GUIDs are fixed here, on a copy of
    the drive records in which the zone's slices are already unattached, as they will be when the tables change."""
    assert len(plan["pieces"]) >= 2, "a split makes at least two pieces"
    scratch = copy.deepcopy(_drives(state))
    for member in zone["members"]:
        for part in scratch[member["drive_id"]]["partitions"]:
            if int(part["part_num"]) == int(member["part_num"]):
                part.update(zone_idx=None, partuuid=parts[member["drive_id"]])
    pieces = []
    for n, piece in enumerate(plan["pieces"]):
        slots = ext.plan_slots(scratch, piece["member_ids"], piece["start_byte"], piece["span_bytes"], first + n)
        pieces.append({"zone_idx": first + n, "start_byte": piece["start_byte"], "span_bytes": piece["span_bytes"],
                       "member_ids": list(piece["member_ids"]), "md_uuid": ext.fresh_md_uuid(), "slots": slots})
    assert sum(p["span_bytes"] for p in pieces) == zone["span_bytes"], "the pieces tile the zone"
    return pieces


def begin(state: dict[str, Any], zone: dict[str, Any], plan: dict[str, Any], helpers: dict[str, Any]) -> dict[str, Any]:
    """Record the split in the state: the zone as it is and, for each piece, its zone number, its array's UUID and
    every drive's partition there. Nothing on disk changes; the caller saves the state before anything does."""
    assert state.get(KEY) is None and plan["blocked"] is None, "one unblocked split at a time"
    assert plan["zone_idx"] == zone["zone_idx"], "the plan splits this zone"
    pool, real = state["pool"], os.path.realpath(zone["md_path"])
    others = {str(z["zone_idx"]): os.path.realpath(z["md_path"]) for z in state["zones"] if z is not zone}
    roster = _roster(state, helpers)
    if set(roster) != {*others.values(), real} or len(roster) != len(state["zones"]):
        raise TranscendSysError(f"the Btrfs devices of {pool} are not exactly its zones; nothing was changed")
    fsid = helpers["mounted_fsid"](state["mountpoint"])
    if not fsid or state.get("btrfs_uuid") not in (None, fsid):
        raise TranscendSysError(f"{state['mountpoint']} is not the filesystem of {pool}; nothing was changed")
    uuid = helpers["array_uuid"]("--detail", real)
    parts = {m["drive_id"]: helpers["partition_id"](pool, m) for m in zone["members"]}
    if len(set(parts.values())) != len(parts) or any(helpers["member_md"](m["part_path"]) != uuid for m in zone["members"]):
        raise TranscendSysError(f"cannot identify every member of zone {zone['zone_idx']}; nothing was changed")
    first = max(int(state.get("next_zone_idx", 0)), max(z["zone_idx"] for z in state["zones"]) + 1)
    pieces = _plan_pieces(state, zone, plan, parts, first)
    helpers["require_unused_names"](pool, pieces)
    # The zone numbers are taken for good here, so a dropped split never leaves one to be given out twice.
    state["next_zone_idx"] = first + len(pieces)
    state["btrfs_uuid"] = fsid
    state[KEY] = {"zone_idx": zone["zone_idx"], "uuid": uuid, "fsid": fsid, "parts": parts,
                  "remaining": {idx: roster[path] for idx, path in others.items()}, "old": copy.deepcopy(zone),
                  "phase": "planned", "pieces": pieces, "done": []}
    return state[KEY]


def open_zones(state: dict[str, Any], pieces: list[dict[str, Any]]) -> None:
    """Record new zones (ext.plan_upper_bands) as the pieces of a split whose old zone is gone already: what is left to do
    for them is the same. Nothing on disk changes; the caller saves the state before anything does."""
    assert state.get(KEY) is None, "one unfinished layout change at a time"
    if pieces:
        state["next_zone_idx"] = pieces[-1]["zone_idx"] + 1
        state[KEY] = {"zone_idx": None, "phase": "cleared", "pieces": pieces, "done": []}


def _saved_zone(state: dict[str, Any], journal: dict[str, Any]) -> dict[str, Any]:
    found = [z for z in state["zones"] if z["zone_idx"] == journal["zone_idx"]]
    if len(found) != 1:
        raise TranscendSysError(f"zone {journal['zone_idx']} of the pending split is not in the saved state")
    return found[0]


def zone_registered(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any]) -> bool:
    """Whether Btrfs still uses the zone being split. The pool's other zones must be the devices the journal recorded,
    by Btrfs device ID, and nothing else may be registered but this zone's array."""
    assert journal["phase"] == "planned", "only a zone that is still saved can be registered"
    mountpoint, idx = state["mountpoint"], journal["zone_idx"]
    if helpers["mounted_fsid"](mountpoint) != journal["fsid"]:
        raise TranscendSysError(f"{mountpoint} is not the filesystem this split began on")
    own = os.path.realpath(_saved_zone(state, journal)["md_path"])
    others = {str(z["zone_idx"]): os.path.realpath(z["md_path"]) for z in state["zones"] if z["zone_idx"] != idx}
    by_id = {devid: path for path, devid in _roster(state, helpers).items()}
    remaining = journal["remaining"]
    if set(others) != set(remaining) or any(by_id.get(devid) != others[i] for i, devid in remaining.items()):
        raise TranscendSysError(f"the other zones of {state['pool']} are not the Btrfs devices this split recorded. {NAMES_ADVICE}")
    extra = sorted(path for devid, path in by_id.items() if devid not in remaining.values())
    if extra not in ([], [own]):
        raise TranscendSysError(f"unidentified Btrfs device during the split of zone {idx}: {extra}. {NAMES_ADVICE}")
    return bool(extra)


def _unhealthy(state: dict[str, Any], helpers: dict[str, Any]) -> str | None:
    """Why the pool is not fit for an evacuation, or None: a zone that is missing, degraded or syncing, or has a
    detached or inactive member."""
    for zone in state["zones"]:
        try:
            ext.verify_zone_healthy(zone, helpers["read_md_state"], helpers["active_md_members"], "relayout")
        except TranscendSysError as error:
            return str(error)
    return None


def cancel(state: dict[str, Any], save: Any) -> None:
    """Drop a split whose zone still holds its data. The zone numbers it took are not given out again."""
    journal = state.pop(KEY)
    assert journal["phase"] == "planned", "only a split that has not let its zone go can be dropped"
    save()


def _evacuate(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any], save: Any) -> None:
    """Move the zone's data to the pool's other zones; an evacuation that an earlier run finished is not repeated.
    The split is dropped, with the pool as it was, when the pool is no longer healthy or Btrfs runs out of space."""
    zone = _saved_zone(state, journal)
    if not zone_registered(state, journal, helpers):
        return
    trouble = _unhealthy(state, helpers)
    if trouble:
        cancel(state, save)
        raise TranscendSysError(f"relayout of zone {zone['zone_idx']} dropped, the pool is unchanged: {trouble}. Run "
                                f"relayout again once the pool is healthy, or reprotect --pool {state['pool']} if a "
                                "drive has failed.")
    real = os.path.realpath(zone["md_path"])
    if helpers["array_uuid"]("--detail", real) != journal["uuid"]:
        raise TranscendSysError(f"{zone['md_path']} is not the array this split planned to evacuate")
    try:
        helpers["evacuate"](real, state["mountpoint"])
    except TranscendSysError as error:
        last = (str(error).splitlines() or [""])[-1].strip().casefold()
        if not last.endswith(ENOSPC) or not zone_registered(state, journal, helpers):
            raise
        cancel(state, save)
        raise TranscendSysError(f"relayout of zone {zone['zone_idx']} dropped, the pool is unchanged: Btrfs ran out "
                                "of space while moving the zone's data") from error


def _leave(state: dict[str, Any], journal: dict[str, Any]) -> None:
    """The evacuated zone leaves the saved zones and its slices become unattached, in the save that records the
    evacuation. From then on the saved zones are again exactly the devices Btrfs uses."""
    assert journal["phase"] == "planned", "a zone leaves the saved zones once, when its evacuation is recorded"
    zone = _saved_zone(state, journal)
    journal["old"] = copy.deepcopy(zone)
    state["zones"] = [z for z in state["zones"] if z is not zone]
    drives = _drives(state)
    for member in zone["members"]:
        for part in drives[member["drive_id"]]["partitions"]:
            if int(part["part_num"]) == int(member["part_num"]):
                part["zone_idx"] = None
    assert all(z["zone_idx"] != journal["zone_idx"] for z in state["zones"]), "the zone has left the saved zones"


def _old_slices(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The evacuated zone's slices on the drives that are present, by drive, at the paths the state records now."""
    drives = _drives(state)
    return {m["drive_id"]: dict(m, part_path=ext.slice_of(state, m["drive_id"], m["part_num"]))
            for m in journal["old"]["members"] if _present(drives[m["drive_id"]], helpers)}


def _slice_signature(state: dict[str, Any], journal: dict[str, Any], member: dict[str, Any],
                     helpers: dict[str, Any]) -> str | None:
    """The md UUID on one slice of the evacuated zone, or None once it is cleared. The partition must still be the
    one the journal recorded, and may carry this zone's superblock or none."""
    did, path = member["drive_id"], member["part_path"]
    if helpers["partition_id"](state["pool"], member) != journal["parts"][did]:
        raise TranscendSysError(f"{path} is no longer the partition zone {journal['zone_idx']} had on {did}")
    found = helpers["member_md"](path)
    if found not in (None, journal["uuid"]):
        raise TranscendSysError(f"{path} carries md UUID {found}, not that of the evacuated zone {journal['zone_idx']}")
    return found


def _last_node(path: str) -> str:
    """The kernel name a partition had when it was last seen: its saved path without the mark of a detached drive."""
    return os.path.basename(path.split("#detached-")[0])


def _zone_array(state: dict[str, Any], journal: dict[str, Any], holder: str, names: set[str],
                helpers: dict[str, Any]) -> bool:
    """Whether an md device that holds a present slice of the evacuated zone is that zone's array and nothing more.
    An array made of the present slices alone is. md keeps the slice of a member that has failed or left until the
    array is stopped: an array that still lists such slices is the zone's only if every further slice is where a
    member that is gone had its partition, and the array carries the UUID the journal recorded. An array that waits
    can also have the old slice of a drive that was replaced and is attached again. To stop it writes nothing."""
    assert names, "an array is examined because it holds a present slice"
    extra = set(helpers["slaves"](holder)) - names
    if not extra:
        return True
    drives = _drives(state)
    gone = set()
    for member in journal["old"]["members"]:
        drive = drives[member["drive_id"]]
        if not _present(drive, helpers):
            gone.add(_last_node(member["part_path"]))
            gone.update(_last_node(p["part_path"]) for p in drive["partitions"]
                        if int(p["part_num"]) == int(member["part_num"]))
    if not extra <= gone:
        return helpers["waits"]("/dev/" + holder) and extra - gone <= {os.path.basename(path) for path in left_slices(state)}
    try:
        return helpers["array_uuid"]("--detail", "/dev/" + holder) == journal["uuid"]
    except TranscendSysError:
        # An array that cannot be identified is not taken for the zone's array.
        return False


def _clear(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any]) -> None:
    """Stop the evacuated array and clear the md superblocks of its present members. Before anything is stopped or
    cleared, every present slice is identified, and whatever holds one must be that zone's array (_zone_array), with
    nothing built on it, and no Btrfs device. Each slice is identified again right before it is cleared: another disk
    can have got its name. The slice of a member that has failed or left is not written."""
    slices = _old_slices(state, journal, helpers)
    for member in slices.values():
        _slice_signature(state, journal, member, helpers)
    names = {os.path.basename(os.path.realpath(m["part_path"])) for m in slices.values()}
    used = set(_roster(state, helpers))
    holders = sorted({h for m in slices.values() for h in helpers["holders"](os.path.realpath(m["part_path"]))})
    for holder in holders:
        if (not holder.startswith("md") or "/dev/" + holder in used or helpers["holders"]("/dev/" + holder)
                or not _zone_array(state, journal, holder, names, helpers)):
            raise TranscendSysError(f"/dev/{holder} holds a slice of the evacuated zone {journal['zone_idx']} and is "
                                    "not that zone's array; nothing was cleared")
    link = journal["old"]["md_path"]
    for holder in holders:
        helpers["stop_md_zone"](link if os.path.realpath(link) == "/dev/" + holder else "/dev/" + holder)
    for _, member in sorted(slices.items()):
        if _slice_signature(state, journal, member, helpers) is not None:
            try:
                helpers["run_cmd"](["mdadm", "--zero-superblock", member["part_path"]])
            except TranscendSysError as error:
                raise takes_no_write(error, "run relayout again: it splits the zone without that drive") from error
            if _slice_signature(state, journal, member, helpers) is not None:
                raise TranscendSysError(f"an md superblock remains on {member['part_path']}")


def _repartition(state: dict[str, Any], journal: dict[str, Any], helpers: dict[str, Any], save: Any) -> None:
    """Give every present drive of the split its planned partitions, one partition at a time, saving after each.
    The on-disk table is read first, so a deletion or an addition that an earlier run made is recognised by its GUID
    and is not made twice. A partition that is saved is not looked at again: a later piece of the same drive may by
    then hold a number that it planned to delete. The part of a drive's tails that a piece takes is pruned in the
    same save."""
    assert journal["phase"] == "cleared", "the tables change only once the old array is stopped and cleared"
    drives = _drives(state)
    for did in sorted({did for piece in journal["pieces"] for did in piece["slots"]}):
        if not _present(drives[did], helpers):
            continue
        for piece in journal["pieces"]:
            if did in piece["slots"]:
                helpers["ensure_tail_partition"](drives[did], piece["start_byte"], piece["span_bytes"], state["pool"],
                                                 plan=piece["slots"][did], adopt=True)
                ext._drop_claimed_tails(state, dict(piece, member_ids=[did]))
                save()
        assert all(did not in piece["slots"] or did in _ready(state, piece, helpers) for piece in journal["pieces"]), \
            f"{did} carries every partition the split planned for it"


def _ready(state: dict[str, Any], piece: dict[str, Any], helpers: dict[str, Any]) -> list[str]:
    """The piece's planned drives that are present and carry its partition, in the planned order."""
    drives = _drives(state)
    extent = (piece["start_byte"], piece["span_bytes"])
    return [did for did in piece["member_ids"] if _present(drives[did], helpers) and any(
        int(p["part_num"]) == int(piece["slots"][did]["part_num"]) and (p["start_byte"], p["span_bytes"]) == extent
        for p in drives[did]["partitions"])]


def piece_zone(state: dict[str, Any], piece: dict[str, Any]) -> dict[str, Any]:
    """The zone record of a piece as it is built: its planned partitions on the drives it is built from."""
    ids = piece["build_ids"]
    assert ids == [did for did in piece["member_ids"] if did in ids], "built from planned drives, in the planned order"
    geometry = select_zone_geometry(len(ids), state["redundancy"])
    assert geometry is not None, "a piece is built only from enough drives for the pool's redundancy"
    level, width = geometry
    members = [{"drive_id": did, "part_path": ext.slice_of(state, did, piece["slots"][did]["part_num"]),
                "part_num": piece["slots"][did]["part_num"]} for did in ids]
    return {"zone_idx": piece["zone_idx"], "md_path": md_dev_path(state["pool"], piece["zone_idx"]), "real_dev": None,
            "start_byte": piece["start_byte"], "span_bytes": piece["span_bytes"], "raid_level": level,
            "raid_devices": width, "usable_bytes": compute_zone_usable(piece["span_bytes"], level, width),
            "members": members}


def _in_use(state: dict[str, Any], piece: dict[str, Any], helpers: dict[str, Any]) -> bool:
    """Whether Btrfs already uses the array this piece was last built as."""
    zone = piece_zone(state, piece)
    found = ext.array_at(zone["md_path"], [m["part_path"] for m in zone["members"]], piece["md_uuid"],
                         state["mountpoint"], helpers["active_md_members"])
    return found == "registered"


def _drop_piece(state: dict[str, Any], journal: dict[str, Any], piece: dict[str, Any], ids: list[str],
                helpers: dict[str, Any]) -> None:
    """Too few of the piece's drives are present for the pool's redundancy: its partitions on the drives that are
    present become unprotected tails. An array of an earlier attempt, which Btrfs does not use, is stopped first."""
    assert select_zone_geometry(len(ids), state["redundancy"]) is None, "only a piece with too few drives is dropped"
    assert piece["zone_idx"] not in journal["done"], "a piece is finished once"
    md_path = md_dev_path(state["pool"], piece["zone_idx"])
    if piece.get("phase") and helpers["read_md_state"](md_path)["present"]:
        helpers["stop_md_zone"](md_path)
    for did in ids:
        num = piece["slots"][did]["part_num"]
        path = ext.slice_of(state, did, num)
        ext.require_names(state, [path])
        # Not checked: mdadm exits non-zero for a partition that carries no superblock, which is the usual case here.
        helpers["run_cmd"](["mdadm", "--zero-superblock", "--force", path], check=False)
        state["unprotected_tails"].append({"drive_id": did, "start_byte": piece["start_byte"],
                                           "span_bytes": piece["span_bytes"], "part_path": path, "part_num": num})
    journal["done"].append(piece["zone_idx"])


def _record_piece(state: dict[str, Any], journal: dict[str, Any], zone: dict[str, Any]) -> None:
    """The built piece becomes a saved zone, its partitions are marked as that zone's, and the journal counts it."""
    assert zone["real_dev"], "a piece is recorded once its array is a Btrfs device"
    state["zones"].append(zone)
    drives = _drives(state)
    for member in zone["members"]:
        for part in drives[member["drive_id"]]["partitions"]:
            if int(part["part_num"]) == int(member["part_num"]):
                part["zone_idx"] = zone["zone_idx"]
    journal["done"].append(zone["zone_idx"])


def _build_piece(state: dict[str, Any], journal: dict[str, Any], piece: dict[str, Any], helpers: dict[str, Any],
                 save: Any) -> None:
    """Build one piece as a zone and add it to Btrfs, or leave its partitions as tails when too few of its drives are
    present. The drives it is built from are saved before its array exists. An array that Btrfs already uses is final;
    any other is built from the planned drives that are present now, under a new UUID if they have changed."""
    assert piece["zone_idx"] not in journal["done"], "a piece is finished once"
    uncertain = bool(piece.get("phase"))
    if not (uncertain and _in_use(state, piece, helpers)):
        ids = _ready(state, piece, helpers)
        if select_zone_geometry(len(ids), state["redundancy"]) is None:
            _drop_piece(state, journal, piece, ids, helpers)
            save()
            return
        if ids != piece.get("build_ids"):
            piece.update(build_ids=ids, phase="partitioned")
            if uncertain:
                piece["md_uuid"] = ext.fresh_md_uuid()
            save()
    zone = piece_zone(state, piece)
    zone["real_dev"] = ext._open_array(state, zone, piece, save, uncertain, helpers["active_md_members"])
    _record_piece(state, journal, zone)
    assert piece["zone_idx"] in journal["done"], "the built piece is counted"
    save()


def _commit(state: dict[str, Any]) -> None:
    """Every piece is a zone or dropped: the journal goes."""
    journal = state.pop(KEY)
    assert not journaling.unbuilt(journal), "a split ends when every piece is finished"
    numbers = [z["zone_idx"] for z in state["zones"]]
    assert numbers == sorted(set(numbers)), "pieces take numbers past every zone, so the saved zones stay in order"


def run(state: dict[str, Any], helpers: dict[str, Any], save: Any) -> None:
    """Carry the pending split from its saved phase to the end, saving each phase before the next one starts."""
    journal = state[KEY]
    assert journal["phase"] in journaling.PHASES, f"unknown relayout phase {journal['phase']!r}"
    if journal["phase"] == "planned":
        _evacuate(state, journal, helpers, save)
        _leave(state, journal)
        ext.record_phase(journal, "evacuated", save)
    if journal["phase"] == "evacuated":
        _clear(state, journal, helpers)
        ext.record_phase(journal, "cleared", save)
    if journal["phase"] == "cleared":
        _repartition(state, journal, helpers, save)
        ext.record_phase(journal, "partitioned", save)
    for piece in journaling.unbuilt(journal):
        _build_piece(state, journal, piece, helpers, save)
    _commit(state)
    assert KEY not in state, "a finished split leaves no journal"
    save()


def settle(state: dict[str, Any], helpers: dict[str, Any], save: Any) -> None:
    """Before a reprotect: a split whose zone still holds its data is dropped, and any other is finished with the
    drives that are present. Reprotect then finds only ordinary zones."""
    journal = state.get(KEY)
    if journal is None:
        return
    if journal["phase"] == "planned" and zone_registered(state, journal, helpers):
        cancel(state, save)
        return
    run(state, helpers, save)


def start(state: dict[str, Any], helpers: dict[str, Any], margin: float) -> dict[str, Any] | None:
    """Choose the split that gains the most and record it; None when no split is planned. Nothing on disk changes."""
    assert state.get(KEY) is None, "no split is pending"
    if planner.relayout_view(state) is None:
        raise TranscendSysError(f"the saved state of {state['pool']} does not record zone offsets and drive sizes")
    plan = planner.next_split(state)
    if plan is None:
        return None
    for zone in state["zones"]:
        ext.verify_zone_healthy(zone, helpers["read_md_state"], helpers["active_md_members"],
                                f"relayout {state['pool']}")
    zone = next(z for z in state["zones"] if z["zone_idx"] == plan["zone_idx"])
    check_headroom(state, zone, helpers["btrfs_usage"](state["mountpoint"]), margin)
    return begin(state, zone, plan, helpers)


def relayout(state: dict[str, Any], helpers: dict[str, Any], save: Any, margin: float) -> dict[str, Any] | None:
    """Finish the pending split, or make the split that gains the most. Returns the zone that was split and the zone
    numbers of its pieces, or None when there was nothing to split."""
    journal = state.get(KEY)
    if journal is None:
        journal = start(state, helpers, margin)
        if journal is None:
            return None
        save()
    done = {"zone_idx": journal["zone_idx"], "pieces": [piece["zone_idx"] for piece in journal["pieces"]]}
    assert done["zone_idx"] not in done["pieces"], "the pieces take zone numbers of their own"
    run(state, helpers, save)
    assert all(z["zone_idx"] != done["zone_idx"] for z in state["zones"]), "the split zone is gone"
    return done
