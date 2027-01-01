"""Stop the old arrays that hold a disk which init, add or replace may wipe (--force-wipe).

A drive that comes back after its pool was repaired without it still carries its old slices, and udev puts each of them into its old
array. Most of these arrays lack members and never start. A mirror's half starts by itself 30 to 90 seconds after its drive was plugged in
(mdadm's last-resort timer). Nothing uses them, but an array holds its members whether or not it was started, and a disk that is held
cannot be partitioned.

A slice is proven old when exactly one saved pool has it on record and no longer uses it: its drive has left the pool, or, for a slice on
a disk that was not given to the command, neither a zone nor an unfinished operation lists it. An array is stopped when all its slices are
proven old. In an array that was never started, slices on the disks given to the command need no proof: these disks are about to be wiped.

Every other array stays, and the command refuses the disk. A disk with a slice that a saved pool still uses is refused in any case, also when
no array holds it, as after that pool was stopped. The one exception is replace with the replaced drive's own disk (given_up): after the drive was
away while the pool was used, no array takes its slices, although the pool still lists them. If md has put them out after errors, they are taken out
of their arrays, which go on without them. But every zone must be able to do without the drive (why_needed). When a second drive is out as well, an
array has failed, and a slice that lacks only the last writes can be what brings it back.

Nothing is changed before every disk has passed the checks that do not depend on these arrays.

assemble needs no such consent for the arrays of an earlier pool with the same name (free_names): it stops those that have the names of this
pool's zones, were never started and hold no slice that a saved pool has on record.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterator, NamedTuple

import transcend_sys as storage
from transcend_rebuild_alias import RETIRED_STATUSES, _partuuid, reserved_for, stop_deserted
from transcend_sys import TranscendSysError


LOOKS = 3  # how often release looks at the arrays of a disk while they change


class SavedSlice(NamedTuple):
    """What a saved pool says about one of its partitions."""
    user: str         # the drive that has the slice (user), or the unfinished operation that names it
    in_service: bool  # its drive has not left the pool, or it is listed
    listed: bool      # a zone or an unfinished operation lists the slice


class Array(NamedTuple):
    """An md array: whether it runs, and the kernel names of its members. It also holds those that it has put out after errors."""
    runs: bool
    members: frozenset[str]
    failed: frozenset[str]


class GivenUp(NamedTuple):
    """The drive that replace takes out of its pool. Its own disk can be the new one, and still have its slices."""
    state: dict[str, Any]  # of its pool, with the devices as they are now
    drive_id: str


class Verdict(NamedTuple):
    """What is to be done with the arrays that hold the disks."""
    nodes: set[str]           # the kernel names of the disks and their partitions
    arrays: dict[str, Array]  # as they were when they were judged
    old: set[str]             # those that are to be stopped
    going_on: set[str]        # those that go on without the slices that they have put out


# A drive can be missing in some zones and serve the others, for example after its cable was loose for a moment. Its own disk cannot take its place then.
SERVES = ("If other zones run without this drive, the health check repairs them, and so does reprotect. If that reports insufficient headroom, start the computer once "
          "without this drive and use the pool. Then no zone uses the drive any more, and this command gives it its place back")


def user(pool: str, drive_id: str) -> str:
    """How a refusal names a drive, and how replace names the one whose place it gives away."""
    return f"{drive_id} of pool {pool}"


def _nodes(disks: list[str]) -> tuple[set[str], set[str]]:
    """The kernel names of these disks, and those of their partitions."""
    names = {os.path.basename(os.path.realpath(disk)) for disk in disks}
    return names, {entry.parent.name for name in names for entry in (storage.MD_SYSFS / name).glob("*/partition")}


def why_needed(state: dict[str, Any], drive_id: str) -> str:
    """Why the disk of this drive must not be wiped: a zone that lists the drive cannot do without it. '' when all can."""
    for zone in state["zones"]:
        others = {os.path.basename(os.path.realpath(m["part_path"])) for m in zone["members"] if m["drive_id"] != drive_id}
        there = others & (storage.members_in_service(zone["md_path"]) or set())
        if len(others) < len(zone["members"]) and len(there) < storage.members_needed(zone["raid_level"], zone["raid_devices"]):
            return f"zone {zone['zone_idx']} may need it, because too few of its other members are in service"
    return ""


def _array(device: str) -> Array | None:
    """An md array as sysfs shows it, or None for one that is gone, and with it the hold on its members. A member whose disk was unplugged is still listed while the array
    waits for others, but its link leads nowhere: it does not count."""
    md = storage.MD_SYSFS / os.path.basename(device)
    try:
        members = frozenset(link.name for link in (md / "slaves").iterdir() if link.exists())
        state = (md / "md" / "array_state").read_text().strip()
        metadata = (md / "md" / "metadata_version").read_text().strip()
    except OSError:
        return None
    # The container of a firmware RAID reads inactive also while its volumes run.
    failed = frozenset(name for name in members if "faulty" in storage.member_words(md / "md" / f"dev-{name}"))
    return Array(state != "inactive" or metadata.startswith("external:"), members, failed)


def _arrays_on(nodes: set[str]) -> dict[str, Array]:
    """Every md array that has one of these nodes as a member, by its device."""
    found = {"/dev/" + md.name: _array(md.name) for md in sorted(storage.MD_SYSFS.glob("md*"))}
    return {device: array for device, array in found.items() if array and array.members & nodes}


def _slices_of(state: dict[str, Any]) -> Iterator[tuple[str, SavedSlice]]:
    """Every partition that a saved pool or one of its unfinished operations names, with the key that recognises it: its PARTUUID, or, where
    the first version of the tool saved none, the node that its label leads to."""
    pool = state["pool"]
    zones = {(m["drive_id"], m["part_num"]) for zone in state["zones"] for m in zone["members"]}
    for drive, part in ((d, p) for d in state["drives"] for p in d["partitions"]):
        did, num = drive["drive_id"], part["part_num"]
        listed = (did, num) in zones
        key = part.get("partuuid") or storage.partlabel_path(f"{pool}_{did}_p{num}")
        if key:
            yield key.lower(), SavedSlice(user(pool, did), listed or drive.get("status") not in RETIRED_STATUSES, listed)
    for name, journal in state.items():
        if name.startswith("pending_") and isinstance(journal, dict):
            for guid in (*(journal.get("partuuids") or ()), *(journal.get("parts") or {}).values()):
                yield guid.lower(), SavedSlice(f"the unfinished {name.removeprefix('pending_')} of pool {pool}", True, True)


def _saved_slices(state_dir: str) -> dict[str, list[SavedSlice]]:
    """The partitions of all pools saved in this directory, by the key of _slices_of."""
    found: dict[str, list[SavedSlice]] = {}
    for path in sorted(Path(state_dir).glob("*.json")):
        try:
            for key, row in _slices_of(json.loads(path.read_text(encoding="utf-8"))):
                found.setdefault(key, []).append(row)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise TranscendSysError(f"cannot tell whether a saved pool uses this disk: {path} is not readable as a pool ({exc!r})") from exc
    return found


def _records(node: str, saved: dict[str, list[SavedSlice]]) -> list[SavedSlice]:
    """What the saved pools say about a partition. lsblk has its PARTUUID from udev, which knows none when the disk did not answer it. Then it comes from the disk itself."""
    guid = _partuuid(node) or storage.run_cmd(["blkid", "-p", "-s", "PART_ENTRY_UUID", "-o", "value", node], check=False).stdout.strip()
    return saved.get(guid.lower(), []) + saved.get(node, [])


def _refuse_used(slices: set[str], saved: dict[str, list[SavedSlice]], arrays: dict[str, Array], given_up: str, needed: str) -> None:
    """Refuse the disks when a saved pool still uses one of their partitions. A slice of the drive that is given up counts only while a zone may need it
    (needed: see why_needed), or while a zone lists it and it is in service in an array that runs. In an array that runs, one that no zone lists is a left-over
    of a zone that was built again without the drive: mdadm's timer starts the old half of a mirror by itself."""
    running = {name for array in arrays.values() if array.runs for name in array.members - array.failed}
    for node in sorted("/dev/" + name for name in slices):
        for row in _records(node, saved):
            if row.in_service and row.user != given_up:
                raise TranscendSysError(f"refusing target: {node} is still in use by {row.user}; remove the drive from that pool, finish the "
                                        "operation, or destroy the pool first")
            if row.in_service and needed:
                raise TranscendSysError(f"refusing target: {node} belongs to {row.user}, and {needed}. Do not wipe this disk before the others are back")
            if row.listed and os.path.basename(node) in running:
                raise TranscendSysError(f"refusing target: {node} is still in use by {row.user}. {SERVES}")


def _is_old(device: str, array: Array, nodes: set[str], saved: dict[str, list[SavedSlice]]) -> bool:
    """Whether the array may be stopped. An array that runs and may not is left for the check of the disk, which refuses every array that is
    still there; any other reason against the disk is raised here."""
    records = {node: _records(node, saved) for node in sorted("/dev/" + name for name in array.members)}
    chosen = {"/dev/" + name for name in nodes}
    unproven = [node for node, rows in records.items() if len(rows) != 1 or rows[0].listed]
    if array.runs:
        return not unproven
    others = [node for node in unproven if node not in chosen]
    if others:
        raise TranscendSysError(f"refusing target: {device}, an array that was never started, also holds {', '.join(others)}, which is on another "
                                f"disk and may still be needed; if nothing needs that array, stop it with `mdadm --stop {device}` and try again")
    return True


def _has_put_out(array: Array, nodes: set[str], saved: dict[str, list[SavedSlice]], given_up: str) -> bool:
    """Whether an array that runs has nothing on these disks but slices of the drive that is given up, and has put all of them out."""
    here = array.members & nodes
    return array.runs and here <= array.failed and all({row.user for row in _records("/dev/" + name, saved)} == {given_up} for name in here)


def check(disks: list[str], *, loop_only: bool, state_dir: str, given_up: GivenUp | None = None) -> Verdict:
    """Judge the arrays that hold these disks, and refuse the disks when one of them has to stay. Changes nothing. given_up: the drive that is
    replaced."""
    storage.run_cmd(storage.SETTLE_UDEV, check=False)  # a disk that was just plugged in may not be in its old arrays yet
    whole, slices = _nodes(disks)
    nodes = whole | slices
    arrays = _arrays_on(nodes)
    if not (arrays or slices):
        return Verdict(nodes, {}, set(), set())  # empty disks: no saved pool has to say anything about them
    saved = _saved_slices(state_dir)
    own, needed = (user(given_up.state["pool"], given_up.drive_id), why_needed(*given_up)) if given_up else ("", "")
    _refuse_used(slices, saved, arrays, own, needed)
    old = {device for device, array in arrays.items() if _is_old(device, array, nodes, saved)}
    going_on = {device for device, array in arrays.items() if _has_put_out(array, nodes, saved, own)}
    mounted = storage._read_mounts()
    for disk in disks:
        _, info = storage._whole_target(disk, loop_only)
        storage._check_target_tree(info, mounted, True, released=old, left=going_on)
    return Verdict(nodes, arrays, old, going_on)


def _stop_old(judged: Verdict) -> str | None:
    """Stop the old arrays, and take the slices that the others have put out. Returns the first one that is no longer what was judged: it and the ones
    after it have not been changed."""
    for device in sorted(judged.old):
        storage.cancel_late_start(device)  # all of them first: stopping the others takes a while
    for device in sorted(judged.old | judged.going_on):
        now = _arrays_on(judged.nodes).get(device)
        if now is None:
            continue
        if now != judged.arrays[device]:
            return device
        if device in judged.going_on:
            storage.run_cmd(["mdadm", "--manage", device, "--remove", *sorted("/dev/" + name for name in now.members & judged.nodes)])
        else:
            storage.stop_md_zone(device)
    return None


def release(disks: list[str], *, loop_only: bool, state_dir: str, given_up: GivenUp | None = None) -> None:
    """Free the disks from their old arrays. The caller has the user's consent to wipe them (--force-wipe). An array can change while it is
    looked at, for example when udev's timer starts it: then everything that is left is judged again."""
    changed = None
    for _ in range(LOOKS):
        changed = _stop_old(check(disks, loop_only=loop_only, state_dir=state_dir, given_up=given_up))
        if not changed:
            return
    raise TranscendSysError(f"{changed} changed while the disk was being checked; run the command again")


def _stop_idle(pool: str, state_dir: str, stopped: list[str]) -> None:
    """Stop the arrays that have the name of a zone that this pool has or can get, were never started and hold no slice on record in a saved
    pool. Their members are added to `stopped`."""
    named = {device: _array(device) for device in reserved_for(rf"/dev/md/{re.escape(pool)}_z[0-9]+")}
    idle = {device: array for device, array in named.items() if array and array.members and not array.runs}
    if not idle:
        return
    saved = _saved_slices(state_dir)
    old = {device: array for device, array in idle.items() if not any(_records("/dev/" + name, saved) for name in array.members)}
    for device in old:
        storage.cancel_late_start(device)  # all of them first, as in release
    for device, array in old.items():
        if _array(device) == array:
            storage.stop_md_zone(device)
            stopped.extend("/dev/" + name for name in sorted(array.members))


def free_names(pool: str, state_dir: str) -> list[str]:
    """Free the names of this pool's zones, before its arrays are started. A disk of an earlier pool with the same name brings arrays with the
    same names. udev gives a name to the array that comes first; mdadm then starts the pool's own array under another one. Returns what the
    user should know. Nothing that goes wrong here keeps the pool from starting."""
    stopped, trouble = [], []
    try:
        stop_deserted(pool)
        _stop_idle(pool, state_dir, stopped)
    except TranscendSysError as error:
        trouble = [f"old arrays may keep names of this pool's zones: {error}"]
    return ([f"stopped old arrays that never started and had names of this pool's zones, on {', '.join(stopped)}. Nothing on these partitions "
             "was changed: until their disks are wiped or detached, the names can be taken again at every start"] if stopped else []) + trouble
