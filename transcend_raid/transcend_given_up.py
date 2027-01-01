"""Keep the slices that the pool goes on without out of its arrays.

The new disk of an add or a replace can drop out, and the command goes on with another one. The first disk keeps a slice that md had not finished: a spare, or
one that was to replace another slice. When this disk is attached again, md takes the slice back by itself (read in mdadm 4.4 and Linux 6.12):

- At a start mdadm counts it among the slices that were in service, however old it is. So the array can run before the last drive of the zone has appeared, and
  then it gets no other slice that was in service. That drive is left out, and the pool does not start, because an array has a slice that no zone lists.
- An array that runs without a drive takes it as a spare, and md fills it. The next replace then finds the place taken.

A drive that still serves other zones can have such a slice too. When it drops out during an add or a replace, the new disk takes its place in the zones that
come later. And in the middle of a replace the old drive has left the zones that are done. mdadm adds a slice that appears just when its array starts to the
running array. When the zone lacks another drive, md then takes it back, and copies only what it has noted since the slice left. Seen on Debian 13 (2026-12-31):
the next start refused the array, because no zone lists the slice, and before that a replace refused the disk, because the array had it.

What md has not finished is of no use to anybody, so it is cleared. A complete slice has the files of an earlier time and is never cleared. No array of the pool
may have one either: it is taken out, unless it has more than the pool's own slices. Then it is left for the user, and the start says what it has found."""
import os
import time
from contextlib import suppress

import transcend_dirty_start as dirty
import transcend_rebind as rebind
import transcend_rebuild_alias as rebuild_alias
import transcend_replace_journal as replacing
import transcend_sys as storage
from transcend_sys import TranscendSysError, run_cmd

REPLACING = 16  # the feature of a slice that is to replace another one
TRIES, PAUSE_S = 20, 0.5  # md does not let go of a slice before it has stopped filling it


def _given_up(state):
    """The drives that the pool goes on without, and the disks that an unfinished add or replace has tried before its present one."""
    tried = (replacing.pending(state) or {}).get("previous_ids", ())
    return {drive["drive_id"] for drive in state["drives"] if drive.get("status") in rebuild_alias.RETIRED_STATUSES}.union(tried)


def _attached(state, rows, wanted, held=False):
    """md's superblocks on those of the pool's partitions that are attached and wanted, by path. wanted has the drives' IDs and the partitions' numbers. With held,
    only on those that an array has: this shows without a disk having to read."""
    drives = [dict(drive, partitions=[part for part in drive["partitions"] if (drive["drive_id"], part["part_num"]) in wanted]) for drive in state["drives"]]
    paths = {os.path.realpath(path) for path in rebind.own_slices(dict(state, drives=drives), rows)}
    found = dirty._superblocks(path for path in paths if not held or storage.inactive_arrays_holding([path]) or storage.running_arrays_holding([path]))
    return {path: block for path, block in found.items() if block[dirty.MAGIC] == dirty.MD_MAGIC}


def _unfinished(block):
    """Whether md had not finished a slice with this superblock when it wrote to it last."""
    number, members = dirty._table(block)
    return number not in members or bool(block[dirty.FEATURES] & (dirty.FILLING | REPLACING))


def _others_have_it(block, own):
    """Whether those of the pool's own slices that are attached (own has their superblocks) have all that this one has. Before md lets data through that a member
    lacks, it saves that this member is out of service. So the ones that this superblock shows in service beside itself have had everything."""
    number, members = dirty._table(block)
    there = {dirty._table(other)[0] for other in own if other[dirty.ARRAY] == block[dirty.ARRAY] and not _unfinished(other)}
    level, width = (int.from_bytes(block[field], "little") for field in (dirty.LEVEL, dirty.WIDTH))
    return len(members & there - {number}) >= storage.members_needed(f"raid{level}", width)


def _stop_old_arrays(slices):
    """Stop the arrays that have nothing but such slices. One of them can have the name of a zone. Nothing is written, and one that is in use goes on."""
    for device in [*storage.inactive_arrays_holding(slices), *storage.running_arrays_holding(slices)]:
        if rebuild_alias.members_of(device) <= slices:
            with suppress(TranscendSysError):
                storage.stop_md_zone(device)


def _take_out(path, start, others):
    """Take a slice out of the array of its zone. At a start the array is stopped, which writes nothing: it is assembled again from the slices that belong to it
    (others). One that is in use goes on without this slice, unless it has too few others."""
    for device in storage.inactive_arrays_holding([path]):
        storage.stop_md_zone(device)
    for device in storage.running_arrays_holding([path]):
        if start:
            with suppress(TranscendSysError):
                start.look_at(others - set(storage.running_members(device)))
            with suppress(TranscendSysError):
                storage.stop_md_zone(device)
                continue
        if storage.needs_member(device, path):
            continue
        run_cmd(["mdadm", "--manage", device, "--fail", path], check=False)
        for _ in range(TRIES):
            run_cmd(["mdadm", "--manage", device, "--remove", path], check=False)
            if path not in storage.running_members(device):
                break
            time.sleep(PAUSE_S)


def _clear(path, before):
    """Clear a slice, if it is still there and not finished: while it was a member, md can have finished it, and another disk can have got its name since. mdadm
    refuses one that is in use."""
    now = dirty._superblocks([path]).get(path, b"")
    if now[dirty.SLICE] == before[dirty.SLICE] and _unfinished(now):
        run_cmd(["mdadm", "--zero-superblock", path])


def keep_out(state, loop_only, rows=None, start=None):
    """Do so for all disks that are attached. start is what assemble may do when the pool is about to be started. Otherwise only what an array has counts on the
    drives that the pool still uses. What cannot be done now is left as it is: the start or the command says what is in its way, and the next one tries again.
    Returns what the user should know."""
    used = {(member["drive_id"], member["part_num"]) for zone in state["zones"] for member in replacing.with_joining(state, zone)["members"]}
    unused = {(drive["drive_id"], part["part_num"]) for drive in state["drives"] for part in drive["partitions"]} - used
    if not unused:
        return []
    rows = [row for row in (rebind._partition_inventory() if rows is None else rows) if not loop_only or row["path"].startswith("/dev/loop")]
    drives = _given_up(state)
    gone = {(did, number) for did, number in unused if did in drives}
    left, others = _attached(state, rows, gone), _attached(state, rows, unused - gone, held=not start)
    own = _attached(state, rows, used) if left or others else {}
    arrays = {block[dirty.ARRAY] for block in own.values()}
    left.update({path: block for path, block in others.items() if block[dirty.ARRAY] in arrays})
    useless = {path for path, block in left.items() if block[dirty.ARRAY] not in arrays or _unfinished(block) or _others_have_it(block, own.values())}
    ours = sorted(path for path in useless if left[path][dirty.ARRAY] in arrays)
    joined = [path for path in ours if storage.running_arrays_holding([path])]
    if start:
        _stop_old_arrays(useless)
    for path in ours:
        with suppress(TranscendSysError):
            _take_out(path, start, {other for other, block in own.items() if block[dirty.ARRAY] == left[path][dirty.ARRAY]})
            _clear(path, left[path])
    return [f"md had put {', '.join(joined)} into the pool's arrays. The pool goes on without {'it' if len(joined) == 1 else 'them'}"] if joined else []
