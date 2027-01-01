"""Journal the rebuild of one degraded zone so that an interrupted reprotect can continue.

state["pending_reprotect"] is saved before the first destructive step of a zone and removed by the save
that commits the zone's new record. It names the array (uuid), the surviving slices by GPT PARTUUID
(parts, roster), the mounted filesystem (fsid) and the Btrfs devid of every other zone (remaining).

Phases:
  evacuate  the original array is, or may still be, a device of the filesystem.
  clear     the evacuation is proven. The journal's arrays are stopped, its slices cleared and a recovery
            array is built under a recorded identity (recovery_uuid, recovery_member_ids).
  add       the recovery array is complete and may be registered in the filesystem.

redundancy and slices are there when the journal belongs to a conversion (transcend_convert). On that many slices, all that
it had at the start, the zone is built for that redundancy. Once it has lost one, the pool's redundancy decides, as in
every repair. Until the zone has been emptied an interrupted run leaves it as it is: whoever runs next decides again what it
needs. recovery_geometry is the level and the width that go with recovery_uuid.

retiring maps the zone's lost members to the status this run derived for their drives (removed, failed).
Saves of the journal keep the statuses the state file had; the commit of the zone that was a drive's last
writes its retirement, so that a killed run cannot lose it and a refused zone cannot make it durable.

excluded maps a roster drive to the reason its slice is left out of the zone for good: md marked it faulty in the
original array or in a recovery array, a write to it failed, or it is not the journaled partition any more. What md
says of the original array is taken over when the journal starts and again before the array is stopped, which erases it
(transcend_member_faults). The run that finds one of the other reasons
saves it and stops; the next run builds on the slices that remain. A probe that merely failed to answer, and a
drive that was not attached, are counted per drive in suspected when another slice of the zone passed the same
step in that run, and leave the slice out on their second count before the array is built. When no slice passed
that step, a fault of the host is the likelier cause and nothing is counted. away counts the runs in a row in which
no remaining slice of the zone was attached at all (every one of them absent at the attach step); on the
AWAY_RUNS-th they are left out, because the zone holds no data and its journal holds up the repair of every other
zone. A zone that no array can be built on any more is dropped without waiting for probes at all.
superseded lists the UUIDs of recovery arrays that were given up for one with other members or of another level. joined maps a roster
drive to the recovery array this journal last built on its slice: a slice that is left out and cannot be read at
the commit is recorded with the metadata it may still carry.

names lists the name receipts (recovery_name, see transcend_recovery_names) for slices that the zone leaves behind on
drives that already have one. They are taken while the original array still proves them and are written by the commit,
in the same save as the zone's new record. Until then the receipts the zone already has go on naming the original array.

A slice is held open from its identity check until its write is read back, and its node must still lead to the
held device right before mdadm or the write probe writes to it: the kernel gives a held device's number to no
other disk. Before slices are identified for a write, udev must have finished its queued events; when it does not
finish in time, nothing is written in that run.

Only roster slices are read or written. A slice of a lost or failed drive and a replace-handoff
placeholder are left alone.

A journal can also begin in phase clear, with a zone that a removal has emptied and could not build again (take_over).
"""
import errno
import os
import re
import sys
from contextlib import contextmanager

import transcend_member_faults as faults
import transcend_quarantine as quarantine
import transcend_rebuild_alias as rebuild_alias
import transcend_recovery_names as recovery_names
import transcend_remove_resume as removal
import transcend_retired as retired
import transcend_returning_alias as returning
from transcend_assemble import assemble_owned_zone
from transcend_math import select_zone_geometry
from transcend_sys import (MD_SYSFS, SETTLE_S, SETTLE_UDEV, TranscendSysError, _probe_lsblk, _read_mounts, create_md_zone,
                           operation_timeout_seconds, own_label, partlabel_path, read_md_state, run_cmd, stop_md_zone, wait_md_idle)

KEY = "pending_reprotect"
REFUSAL = "pending zone reprotection; run reprotect first"
PROC = "/proc"
SYS_BLOCK = "/sys/class/block"
PHASES = ("evacuate", "clear", "add")
# A finding that is evidence leaves the slice out at once. A probe that failed to answer may be a passing fault.
HARD = {"kicked": "md marked it faulty in the zone's array, or it is quarantined",
        "dropped": "md marked it faulty in the recovery array", "unwritable": "a write to it failed",
        "foreign": "it is another partition now, carries another array's metadata, or is in use by something else"}
SOFT = {"unreadable": "its metadata could not be read", "unidentified": "its partition identity could not be read",
        "unlabelled": "its label did not lead to it while its drive is attached",
        "busy": "it was in use, could not be opened for writing, or did not answer in time",
        "absent": "its drive was not attached"}
AWAY_RUNS = 3
# From 4 KiB on. Measured with mdadm v4.4 on zones of 64 MiB and 1 GiB members: md 1.2 keeps the superblock at
# 4 KiB (sector 8), the internal bitmap at 8 KiB (8 sectors behind the superblock) and the bad-block log at 12 KiB
# (sector 24); the data starts at 2 MiB. The bitmap therefore has at most 4 KiB before the bad-block log; with 64 MiB
# per bit the two measured sizes needed 1 and 16 bits. Larger members were not measured.
PROBE_BYTES = 256 * 1024


class _Finding(TranscendSysError):
    """What a probe of one slice found. reason is a key of HARD (evidence) or SOFT (no answer). step names the probe
    that failed, so that a probe that did not answer is weighed only against slices that ran that same probe."""

    def __init__(self, reason, message, step=None):
        super().__init__(message)
        self.reason, self.step = reason, step


def _allowed(journal):
    """md UUIDs this journal may stop or clear: the original array and every recovery array it recorded."""
    return {journal[key] for key in ("uuid", "recovery_uuid") if journal.get(key)} | set(journal.get("superseded") or [])


def _roster(zone, journal):
    """Members reprotect may read or write: the journaled drives, never a replace-handoff placeholder."""
    return [m for m in zone["members"] if m["drive_id"] in journal["roster"] and not m.get("quarantined_slot")]


def _label(state, member):
    """Current node behind the member's GPT label, or None while the slice is not attached."""
    path = partlabel_path(*own_label(state, member["drive_id"], member["part_num"]))
    return path if path and os.path.exists(path) else None


def _present(state, did, drive_present_fn):
    """Whether the drive's node is there and is still this drive. A load that found none of the drive's labels
    appends #detached-<id> to the saved node; that spelling says nothing about the node itself, so the node as saved
    is asked. Another disk can be given the node of a drive that left: a drive saved with its serial must show it."""
    drive = next((d for d in state["drives"] if d["drive_id"] == did), None)
    if not drive:
        return False
    node = drive["path"].split("#detached-", 1)[0]
    return drive_present_fn(node) and _same_disk(drive, node)


# A serial that create saved in place of a missing one: the name of the drive's node (transcend_sys).
NODE_NAME = re.compile(r"(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme[0-9]+n[0-9]+|mmcblk[0-9]+|loop[0-9]+|dm-[0-9]+)")


def _same_disk(drive, node):
    """Whether the disk at node is the drive. Only a serial the drive was saved with decides: a drive saved without
    one (its node's name stands in), and a disk whose serial cannot be read or is not reported, are taken at the
    node's word."""
    saved = (drive.get("serial") or "").strip()
    if not saved or NODE_NAME.fullmatch(saved):
        return True
    try:
        serial = _disk_serial(node)
    except TranscendSysError:
        return True
    return not serial or serial == saved


def _disk_serial(node):
    """The serial lsblk reports for the disk at node, '' when it reports none. An lsblk that cannot run or answers
    with something that is not JSON is a failure of the tool, like an lsblk that fails."""
    try:
        return str(_probe_lsblk(node).get("serial") or "").strip()
    except (OSError, ValueError) as error:
        raise TranscendSysError(f"cannot read the serial of {node}: {error}") from error


def attached(state, drive, drive_present_fn):
    """Whether a drive is attached: its node as saved is there, or a label of one of its partitions leads to a node.
    Every command that judges presence asks this, so that a load that could not place the drive, or a node that
    moved, does not make an attached drive lost for the rest of the command."""
    if _present(state, drive["drive_id"], drive_present_fn):
        return True
    return any(_label(state, {"drive_id": drive["drive_id"], "part_num": part["part_num"]})
               for part in drive["partitions"])


def _holder_device(name):
    return "/dev/" + name


def _array_state(device):
    try:
        return (MD_SYSFS / os.path.basename(device) / "md" / "array_state").read_text().strip()
    except OSError as error:
        raise TranscendSysError(f"cannot inspect {device}: {error}") from error


def _exclusive_operation(fsid):
    """The filesystem's running exclusive operation, or None when the kernel does not report it (older kernels)."""
    try:
        with open(f"/sys/fs/btrfs/{fsid}/exclusive_operation", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


PAUSED = ("a balance of the pool is paused; resume it with btrfs balance resume or end it with btrfs balance cancel, "
          "then run reprotect again")


def _balance_paused(state, journal):
    """Whether a balance of the filesystem is paused. The kernel's report decides where it exists. Without it,
    `btrfs balance status` asks the kernel's balance progress, which older kernels have; btrfs-progs answers a paused
    balance with rc=1 and "Balance on '<path>' is paused" (per its source; not measured here)."""
    running = _exclusive_operation(journal["fsid"])
    if running is not None:
        return running == "balance paused"
    probe = run_cmd(["btrfs", "balance", "status", state["mountpoint"]], check=False)
    return probe.returncode == 1 and "is paused" in probe.stdout


def _parked(md_path):
    """Whether an inactive array holds the zone's name: by a link, or only in mdadm's map, as one that a boot made of
    old metadata does (the stale-add device log: a map entry, no link)."""
    try:
        holder = rebuild_alias._rebuild_name_holder(md_path)[0]
        return bool(holder) and _array_state(holder) == "inactive"
    except TranscendSysError:
        return False


def _displaced(md_path):
    """What to do about an inactive array that holds a zone's name. assemble tells an old one from the zone's own; here
    the tool does not, so it names both."""
    return (f"an inactive array holds the name {md_path} (see /run/mdadm/map). Run assemble: it stops an old array and gives "
            "its name to the zone's own; then run this command again. If an inactive array holds the name even then, inspect "
            "it. The zone's own array lacks members: do not clear them; bring its drives back and run assemble. An array of "
            "something else: stop it with mdadm --stop, or detach its disks, and run assemble")


def _devinfo(fsid):
    """Whether the kernel reports each device of the filesystem, a missing one included; older kernels do not."""
    return os.path.isdir(f"/sys/fs/btrfs/{fsid}/devinfo")


def _device_total(mountpoint):
    """How many devices the mounted filesystem consists of. A missing device is counted. btrfs-progs v6.14 on
    Linux 7.0 also lists it, without a path; a kernel without the per-device report is expected to leave it out
    of the listing, which was not measured."""
    output = run_cmd(["btrfs", "filesystem", "show", mountpoint]).stdout
    totals = re.findall(r"^\s*Total devices\s+(\d+)\b", output, re.MULTILINE)
    if len(totals) != 1:
        raise TranscendSysError(f"cannot count the devices of the filesystem at {mountpoint}")
    return int(totals[0])


def _slaves(device):
    try:
        return set(os.listdir(MD_SYSFS / os.path.basename(device) / "slaves"))
    except OSError as error:
        raise TranscendSysError(f"cannot inspect {device}: {error}") from error


def _note_faults(state, zone, device, uuid):
    """Record what md says about the members of the zone's original array, while it can still be asked, and return the
    drives whose slice of this zone a repair leaves out: failed by md now or earlier, or quarantined."""
    if device:
        faults.record_failures(state, zone, faults.faulty_members(zone, device), "md_faulty", uuid)
    left_out = faults.excluded(state)
    return {m["drive_id"] for m in zone["members"] if (m["drive_id"], m["part_num"]) in left_out}


def _left_out_guid(state, member, created):
    """The GPT identity of a slice that is left out, or None. Its drive may answer no read any more, and that must not
    hold up the repair: then the identity that was saved when the pool made the partition stands in for it."""
    try:
        found = removal._partition_id(state["pool"], member)
    except TranscendSysError:
        return created.lower() if created else None
    return found if not created or created.lower() == found.lower() else None


def _identify(state, zone, uuid, surviving_ids, kicked=frozenset()):
    """Bind every surviving slice to its GPT identity and to the array's own metadata before anything changes. A slice
    that is left out (kicked) is bound by its GPT identity alone, so that it can be cleared and quarantined. One without
    an identity is left alone, like the slice of a lost drive."""
    recorded = {(d["drive_id"], p["part_num"]): p.get("partuuid") for d in state["drives"] for p in d["partitions"]}
    parts, paths = {}, set()
    for member in zone["members"]:
        did = member["drive_id"]
        if did not in surviving_ids or member.get("quarantined_slot"):
            continue
        created = recorded.get((did, member["part_num"]))
        if did in kicked:
            guid = _left_out_guid(state, member, created)
            parts.update({did: guid} if guid else {})
            paths.add(os.path.realpath(member["part_path"]))  # md may have taken it back into the array
            continue
        path = _label(state, member)
        if not path or path != os.path.realpath(member["part_path"]):
            raise TranscendSysError(f"surviving drive {did} has no labelled slice for zone {zone['zone_idx']}")
        parts[did] = removal._partition_id(state["pool"], member)
        if created and created.lower() != parts[did].lower():
            raise TranscendSysError(f"slice of {did} in zone {zone['zone_idx']} is not the partition this pool created")
        if removal._member_md(path) not in (None, uuid):
            raise TranscendSysError(f"foreign md signature on {path}; refusing to rebuild the zone")
        paths.add(path)
    if not set(parts) - set(kicked) or len(set(parts.values())) != len(parts):
        raise TranscendSysError(f"cannot identify the surviving slices of zone {zone['zone_idx']}")
    return parts, paths


def begin(state, zone, surviving_ids, active_fn, save, redundancy=None):
    """Persist the identities of a zone that is built again: a degraded one or, with redundancy, one that a conversion
    builds for that. Every refusal here leaves the pool as it was."""
    if any(state.get(key) for key in (KEY, "pending_remove", "pending_reclaim", "pending_relayout", "pending_add", "pending_replace")):
        raise TranscendSysError("another zone transaction is pending; run reprotect to finish it first")
    if _parked(zone["md_path"]):
        raise TranscendSysError(_displaced(zone["md_path"]))
    live = read_md_state(zone["md_path"])
    if not live["present"]:
        raise TranscendSysError(f"zone {zone['md_path']} has no array and no reprotect journal; inspect its slices before repairing")
    uuid = removal.array_uuid("--detail", live["real_dev"])
    if (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"]):
        raise TranscendSysError(f"live geometry of {zone['md_path']} ({live['level']}, {live['raid_disks']} devices) differs from "
                                f"its saved record ({zone['raid_level']}, {zone['raid_devices']} devices)")
    _check_name(state, zone, live["real_dev"])
    kicked = _note_faults(state, zone, live["real_dev"], uuid)
    parts, paths = _identify(state, zone, uuid, surviving_ids, kicked)
    active = active_fn(live["real_dev"], strict=True)
    if not active:
        raise TranscendSysError(f"{zone['md_path']} has no member in service; inspect the array before repairing its zone")
    if not active.issubset(paths):
        others = " ".join(sorted(active - paths))
        raise TranscendSysError(f"active members of {zone['md_path']} are not its surviving slices ({others}); remove the "
                                "others from the array with mdadm --manage --fail and --remove, or detach their drives, "
                                "then run reprotect again")
    status = loaded_statuses(state)
    retiring = {m["drive_id"]: status[m["drive_id"]] for m in zone["members"] if m["drive_id"] not in parts
                and not m.get("quarantined_slot") and status.get(m["drive_id"]) in ("removed", "failed")}
    journal = {"zone_idx": zone["zone_idx"], "uuid": uuid, "phase": "evacuate", "parts": parts, "roster": sorted(parts),
               "retiring": retiring, **({"redundancy": redundancy, "slices": len(set(parts) - set(kicked))} if redundancy else {})}
    _leave_out(journal, kicked)
    removal._normalize_pending_metadata(state, zone, journal, lambda: None)
    if _balance_paused(state, journal):
        raise TranscendSysError(PAUSED)
    removal._verify_recovery_fs_idle(state, journal)
    if not removal._membership(state, zone, journal):
        raise TranscendSysError(f"zone {zone['md_path']} is not registered in the filesystem")
    state["btrfs_uuid"] = journal["fsid"]
    _take_names(state, zone, journal, live["real_dev"])
    state[KEY] = journal
    save()


def _taken_over(state, zone, pending, surviving_ids):
    """The journal for a zone that a removal has emptied, or None when the removal did not note the identity of each slice that is left. It knows every array that the
    removal can have made of these slices. The last one can be whole, or show which slice md has put out."""
    known = pending.get("parts") or {}
    parts = {m["drive_id"]: known.get(m["drive_id"]) for m in zone["members"] if m["drive_id"] in surviving_ids and not m.get("quarantined_slot")}
    if not parts or not all(parts.values()):
        return None
    earlier = [pending.get("new_uuid"), *(made["recovery_uuid"] for made in pending.get("superseded_recoveries") or [])]
    journal = {"zone_idx": zone["zone_idx"], "uuid": pending["uuid"], "phase": "clear", "parts": parts, "roster": sorted(parts), "fsid": pending["fsid"],
               "remaining": dict(pending["remaining"]), "superseded": [uuid for uuid in earlier if uuid]}
    last, ids = pending.get("recovery_uuid"), pending.get("recovery_member_ids") or []
    if last:
        journal.update(recovery_uuid=last, recovery_member_ids=list(ids), joined={did: last for did in ids if did in parts})
    _leave_out(journal, _note_faults(state, zone, None, pending["uuid"]))
    return journal


def take_over(state, surviving_ids, drive_present_fn, save, error):
    """Go on with a zone that a removal has emptied, when the removal's own repair could not build it (error). That one always builds on the same attached drives, also when
    md puts the slice of one of them out every time. The removal is given up, as in every repair. A zone that is still in the filesystem is left to the removal's journal."""
    pending = state["pending_remove"]
    zone = next(z for z in state["zones"] if z["zone_idx"] == pending["zone_idx"])
    journal = _taken_over(state, zone, pending, surviving_ids)
    if journal is None or removal._membership(state, zone, journal):
        raise error
    state["btrfs_uuid"] = journal["fsid"]
    _prove_evacuated(state, zone, journal)
    print(f"zone {zone['zone_idx']}: the removal is given up. The repair begins again, and leaves out a drive that fails. The first try ended with: {error}", file=sys.stderr, flush=True)
    removal._sync_orphan_partitions(state, pending["drive_id"], drive_present_fn)
    state["zones"] = [dict(zone, members=_roster(zone, journal)) if z is zone else z for z in state["zones"]]
    del state["pending_remove"]
    state[KEY] = journal
    save()


def _check_name(state, zone, device):
    """The name may also be reserved for an old array of this pool, which is stopped here or by the rebuild. Any other array that has it
    is refused before the first step."""
    rebuild_alias.free_names(state, [zone["md_path"]])
    for other in sorted(rebuild_alias.name_holders(zone["md_path"]) - {device}):
        if _array_state(other) != "inactive" or not _pool_leftover(state, zone, {}, other):
            raise TranscendSysError(f"{zone['md_path']} leads to {device}, but mdadm reserves the name for {other}, which is not "
                                    "an old array of this pool; stop it or detach its drives, then run reprotect again")


def _take_names(state, zone, journal, device):
    """Check the zone's name receipts against its registered array and take those of the slices it leaves behind. Both
    are refusals before the first step: a receipt that names another array must not be found out at the commit."""
    recovery_names.begin_rebuild(state, zone, device)
    drives = {d["drive_id"]: d for d in state["drives"]}
    for member, record in returning.sibling_sources(state, zone, set(journal["parts"]), drives, device):
        part = next(p for p in drives[member["drive_id"]]["partitions"] if p["part_num"] == member["part_num"])
        if part.get("zone_idx") not in (zone["zone_idx"], None):
            raise TranscendSysError(f"the slice of {member['drive_id']} in zone {zone['zone_idx']} is recorded for another zone")
        journal.setdefault("names", []).append({"member": dict(member), "record": record})


def _settle_names(state, zone, journal, rebuilt):
    """With the commit: the zone's receipts name the array that is registered now, and the slices taken at the start get
    theirs. A dropped zone has no array to name, so its receipts go."""
    device = rebuilt["real_dev"] if rebuilt else None
    recovery_names.finish_rebuild(state, zone, device, {"uuid": journal["uuid"], "fsid": journal["fsid"],
                                                        "new_uuid": journal.get("recovery_uuid")})
    if rebuilt:
        returning.remember_siblings(state, zone, device, [(n["member"], n["record"]) for n in journal.get("names") or []],
                                    {d["drive_id"]: d for d in state["drives"]})


def _remove_process():
    """The pid of a `btrfs device remove` that runs on this host, read from the process table, or None. The kernel
    removes a device inside the caller's ioctl, so a removal that a killed run left behind runs exactly as long as
    its process. btrfs accepts any unambiguous prefix of a command word (`btrfs dev del`, `btrfs d d`), so the
    match is two neighbouring words, a prefix of `device` and a prefix of `remove` or `delete`, whatever the
    filesystem. A removal elsewhere, or a command that only looks like one, keeps the journal until it ends."""
    for entry in os.listdir(PROC):
        if not entry.isdigit():
            continue
        try:
            with open(f"{PROC}/{entry}/comm", "rb") as handle:
                if not handle.read().startswith(b"btrfs"):
                    continue  # the command line is read only for btrfs processes
            with open(f"{PROC}/{entry}/cmdline", "rb") as handle:
                words = [word for word in handle.read().split(b"\0")[1:] if word]
        except OSError:
            continue
        if any(b"device".startswith(group) and (b"remove".startswith(command) or b"delete".startswith(command))
               for group, command in zip(words, words[1:])):
            return entry
    return None


def _removal_running(journal, error):
    """Why a removal may still be running, or None. The kernel's report decides where it exists. Without it,
    either sign counts: the kernel refused this run's own removal because another operation is in progress, or
    a removal's process exists."""
    running = _exclusive_operation(journal["fsid"])
    if running is not None:
        return None if running == "none" else f"the kernel reports a running {running}"
    if "in progress" in str(error):
        return "the kernel refused the removal because another operation is in progress"
    pid = _remove_process()
    return f"a btrfs device removal runs on this host (pid {pid})" if pid else None


def _withdraw(state, zone, journal, save, error):
    """A failed evacuation that provably changed nothing leaves no journal, so add and replace stay available.

    The proof is positive: nothing is running on the filesystem and the original array is still registered.
    A removal that an earlier, killed run left behind keeps the journal until it has ended. Returns why the
    journal was kept, or None when it was withdrawn.
    """
    try:
        reason = _removal_running(journal, error)
        if reason is None:
            live = read_md_state(zone["md_path"])
            if not (removal._membership(state, zone, journal) and live["present"]
                    and removal.array_uuid("--detail", live["real_dev"]) == journal["uuid"]):
                reason = "the zone's array is not registered as it was"
    except (OSError, TranscendSysError):
        reason = "the zone's state could not be read"
    if reason is None:
        del state[KEY]
        save()
    return reason


def _prove_evacuated(state, zone, journal):
    """Absence from the device list is not enough: every other device must be listed and none may be missing."""
    if removal._membership(state, zone, journal):
        raise TranscendSysError("zone is still registered after evacuation")
    if not _devinfo(journal["fsid"]):
        # An older kernel: the membership check has matched every listed device to another zone, and the
        # filesystem's own device count shows whether one more exists that is not listed.
        complete = _device_total(state["mountpoint"]) == len(journal["remaining"])
    else:
        try:
            complete = retired._mounted_members(state, {})
        except OSError as error:
            raise TranscendSysError(f"cannot prove the evacuation of zone {zone['zone_idx']}: {error}") from error
    if not complete:
        raise TranscendSysError(f"cannot prove the evacuation of zone {zone['zone_idx']}: a filesystem device is missing")


def _leave_out(journal, kicked):
    """Keep the kicked roster slices out of everything this journal builds. They stay in the roster: they are cleared
    with the others, so that none can be assembled under the zone's name at the next boot, and quarantined at the commit."""
    out = {did: "kicked" for did in sorted(kicked) if did in journal["parts"] and did not in journal.get("excluded", {})}
    if out:
        journal.setdefault("excluded", {}).update(out)


def _late_faults(state, zone, journal):
    """A member that md marked faulty while the zone was evacuated is left out as well. The array is asked before the
    next phase is saved and stops it. A verdict that a reboot has erased since then is not seen: the slice looks like one
    whose drive was away, it is built on again, and md has to fail it anew."""
    live = read_md_state(zone["md_path"])
    ours = live["present"] and removal.array_uuid("--detail", live["real_dev"]) == journal["uuid"]
    _leave_out(journal, _note_faults(state, zone, live["real_dev"] if ours else None, journal["uuid"]))


def _whole_again(zone, journal, live, active_fn):
    """The original array is complete again with every recorded member in service, as after md took back a drive
    that returned. Nothing has been moved yet, so nothing needs to be rebuilt. A slice that md had failed is not taken
    back, also when md shows it in service again."""
    paths = {os.path.realpath(m["part_path"]) for m in zone["members"]}
    return (not journal.get("excluded") and not any(m.get("quarantined_slot") for m in zone["members"]) and live["degraded"] == 0
            and live["sync_action"] == "idle" and live["raid_disks"] == len(paths)
            and active_fn(live["real_dev"], strict=True) == paths)


def _spared(zone, journal, live, active_fn, resumed):
    """Whether the zone can keep the array that the filesystem still uses. A degraded zone can once it is whole again. One
    that a conversion was about to empty can when that run was interrupted: the caller decides again, with the drives that
    are there now and with the redundancy that is wanted now."""
    return resumed if journal.get("redundancy") else _whole_again(zone, journal, live, active_fn)


def _journaled(zone, journal):
    """The registered original array, read at the zone's name; refuses anything else."""
    live = read_md_state(zone["md_path"])
    if not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != journal["uuid"]:
        raise TranscendSysError("the registered array of the pending reprotect zone is not the journaled one")
    return live


def _evacuate(state, zone, journal, save, check_headroom, active_fn, resumed):
    """Phase evacuate: move the data off the original array, prove it, then narrow the record to the roster.
    Returns the narrowed zone, or None when the journal was withdrawn because the zone keeps its array."""
    if _registered(state, zone, journal):
        live = _journaled(zone, journal)
        if _spared(zone, journal, live, active_fn, resumed) and _removal_running(journal, "") is None:
            # Read again once nothing runs: a removal that ended in between has taken the array out.
            if _registered(state, zone, journal) and _spared(zone, journal, _journaled(zone, journal), active_fn, resumed):
                del state[KEY]
                save()
                return None
    if _registered(state, zone, journal):
        live = _journaled(zone, journal)
        try:
            check_headroom()
            removal.evacuate_btrfs_device(live["real_dev"], state["mountpoint"])
        except TranscendSysError as error:
            kept = _withdraw(state, zone, journal, save, error)
            if kept:
                raise TranscendSysError(f"{error}; the reprotect journal was kept ({kept}); run reprotect again") from error
            raise
        # Slots of detached drives carry no data; a failure to drop them does not affect the rebuild.
        run_cmd(["mdadm", "--manage", live["real_dev"], "--remove", "detached"], check=False)
    _prove_evacuated(state, zone, journal)
    _late_faults(state, zone, journal)
    narrowed = dict(zone, members=_roster(zone, journal))
    state["zones"] = [narrowed if z is zone else z for z in state["zones"]]
    journal["phase"] = "clear"
    save()
    return narrowed


def _exclude(zone, journal, found, save, passed=frozenset()):
    """Leave failing roster slices out of this zone, save that, and report it once.

    found maps a drive to (reason, step). Evidence counts at once. A probe that failed to answer, and a drive that
    was not attached, count per drive until the zone's array is built, and the second count leaves the slice out.
    Such a finding counts only when another slice of the zone passed the same step in this run (passed): when none
    did, a fault they share is the likelier cause, such as an mdadm, lsblk or udev that fails on this host, and
    nothing is counted however often it comes back. The one exception is a zone none of whose remaining slices is
    attached at all, every one of them absent at the attach step: after AWAY_RUNS such runs in a row (away) they are
    left out, since their drives are gone or keep going, the zone holds no data, and its journal holds up the
    repair of every other zone. A drive that went away during a later step of a run in which other slices attached
    is no such run.
    """
    counts = dict(journal.get("suspected") or {})
    soft = sorted(did for did, (why, _) in found.items() if why in SOFT)
    counted = [did for did in soft if found[did][1] in passed]
    stalled = bool(soft) and not counted and all(why in SOFT for why, _ in found.values())
    # Only the attach step finds a drive absent there, and stalled means no slice passed it: none is attached.
    away = stalled and all(finding == ("absent", "attach") for finding in found.values())
    runs = journal.get("away", 0) + 1 if away else 0
    timed_out = runs >= AWAY_RUNS
    for did in counted:
        counts[did] = counts.get(did, 0) + 1
    out = {did: why for did, (why, _) in found.items()
           if why in HARD or (did in counted and counts[did] >= 2) or (timed_out and did in soft)}
    if runs and not timed_out:
        journal["away"] = runs
    else:
        journal.pop("away", None)
    journal["suspected"] = {did: count for did, count in counts.items() if did not in out}
    journal.setdefault("excluded", {}).update(out)
    save()
    left = AWAY_RUNS - runs if away and not timed_out else 0
    raise TranscendSysError(_exclusion_report(zone, found, out, counted, left, stalled and not away))


def _exclusion_report(zone, found, out, counted, left, host):
    """What such a run says: the slices it leaves out, the ones it counted and the ones it could not check; when it
    counted none, how many more runs a zone that is away waits (left), or that the host is to check (host)."""
    soft = sorted(did for did, (why, _) in found.items() if why in SOFT)
    parts = [f"it is rebuilt without the slice of {did} ({(HARD | SOFT)[why]})" for did, why in sorted(out.items())]
    parts += [f"the slice of {did} is left out if that goes on ({SOFT[found[did][0]]})" for did in counted if did not in out]
    parts += [f"the slice of {did} could not be checked ({SOFT[found[did][0]]})" for did in soft
              if did not in counted and did not in out]
    hint = ""
    if left:
        hint = (f"; no slice of the zone is attached, so none is counted. The zone's data has been moved off it; if its "
                f"drives are still away for {left} more run{'s' if left > 1 else ''}, their slices are left out and the "
                "zone is dropped. Other degraded zones wait for this one")
    elif host:
        hint = ("; no other slice of the zone passed that step, so none is counted: check the host. The zone's data has "
                "been moved off it, and other degraded zones wait for this one")
    return f"zone {zone['zone_idx']}: " + "; ".join(parts) + hint + "; run reprotect again"


def _identity(state, journal, member):
    """'same' for the journaled partition, 'other' when its PARTUUID was read and differs, None when the
    identity could not be read."""
    try:
        found = removal._partition_id(state["pool"], member)
    except TranscendSysError:
        return None
    return "same" if found == journal["parts"].get(member["drive_id"]) else "other"


def _is_md(name):
    return os.path.isdir(f"{SYS_BLOCK}/{name}/md")


def _attached(state, zone, journal, drive_present_fn):
    """Roster slices the zone can use: attached at their label paths, each proven by its journaled PARTUUID,
    held by nothing but md, and not left out earlier. Returns them with what was found about the others and the
    steps that some slice passed. A slice whose drive is not attached is a finding too, counted like a probe that
    did not answer: a disk that re-enumerates looks the same for a moment, and a zone built narrower without it
    would stay narrower for good."""
    usable, found, passed = [], {}, set()
    for member in _roster(zone, journal):
        did = member["drive_id"]
        if did in (journal.get("excluded") or {}):
            continue
        path = _label(state, member)
        if not path:
            found[did] = ("unlabelled" if _present(state, did, drive_present_fn) else "absent", "attach")
            continue
        passed.add("attach")
        current = dict(member, part_path=path)
        identity = _identity(state, journal, current)
        if identity is None:
            found[did] = ("unidentified", "identity")
            continue
        passed.add("identity")
        if identity == "other" or not all(_is_md(name) for name in quarantine._holders(path)):
            found[did] = ("foreign", "identity")
            continue
        usable.append(current)
    return usable, found, passed


def _read_sign(path, passed=None):
    """md UUID on a slice, None for a blank one. Another signature is evidence; a read that fails is not. The
    steps that answered go into passed: wipefs for every slice, mdadm --examine for a signed one."""
    try:
        sign = removal._member_md(path)
    except TranscendSysError as error:
        text = str(error)
        if text.startswith("unexpected partition signatures"):
            raise _Finding("foreign", text, "wipefs") from error
        step = "wipefs" if "wipefs" in text else "examine"
        if passed is not None and step == "examine":
            passed.add("wipefs")
        raise _Finding("unreadable", text, step) from error
    if passed is not None:
        passed.update({"wipefs"} if sign is None else {"wipefs", "examine"})
    return sign


def _signatures(journal, members):
    """md UUID on each usable slice, None for a blank one, with what was found and the steps some slice passed. A
    slice that carries anything this journal does not know is left out and never written; one that cannot be read
    is suspected."""
    signs, found, passed = {}, {}, set()
    for member in members:
        did = member["drive_id"]
        try:
            signs[did] = _read_sign(member["part_path"], passed)
        except _Finding as finding:
            found[did] = (finding.reason, finding.step)
            continue
        if signs[did] not in _allowed(journal) | {None}:
            found[did] = ("foreign", "examine")
    return signs, found, passed


def _claimants(zone, members):
    """md devices that hold a usable slice or have the zone's name, such as a container parked by a boot, or by an old
    drive that was plugged in again while the name leads to the zone's array."""
    names = set()
    for member in members:
        names.update(quarantine._holders(member["part_path"]))
    devices = {_holder_device(name) for name in names}
    devices.update(named for named in rebuild_alias.name_holders(zone["md_path"]) if os.path.exists(named))
    return sorted(devices)


def _pool_leftover(state, zone, journal, device):
    """Whether an array consists only of this pool's partitions that no zone uses: old metadata on slices that
    left their zone, or that this journal left out, parked by a boot. Stopping such an inactive array writes
    nothing."""
    out = set(journal.get("excluded") or {})
    enrolled = {(m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]
                if not (z["zone_idx"] == zone["zone_idx"] and m["drive_id"] in out)}
    free = set()
    for drive in state["drives"]:
        for part in drive["partitions"]:
            if (drive["drive_id"], part["part_num"]) not in enrolled:
                path = partlabel_path(*own_label(state, drive["drive_id"], part["part_num"]))
                free.update([os.path.basename(path)] if path else [])
    slaves = _slaves(device)
    return bool(slaves) and slaves <= free


def _release(state, zone, journal, members, *, inactive_only):
    """Stop this journal's arrays: the evacuated original, an unregistered recovery array, a parked container.

    Each is identified by its own UUID and must be unregistered, unmounted and unheld. An inactive array of the
    pool's old metadata that only reserves the zone's name is stopped as well, even one whose metadata can no
    longer be read. Nothing is written to a slice.
    """
    devices = _claimants(zone, members)
    if not devices:
        return
    registered = {path for _, path in removal.btrfs_device_list(state["mountpoint"], strict=True)}
    mounted = _read_mounts()
    canonical = os.path.realpath(zone["md_path"])
    for device in devices:
        inactive = _array_state(device) == "inactive"
        if inactive_only and not inactive:
            continue
        try:
            ours = removal.array_uuid("--detail", device) in _allowed(journal)
        except TranscendSysError:
            ours = False
        if (device in registered or device in mounted or quarantine._holders(device)
                or not (ours or (inactive and _pool_leftover(state, zone, journal, device)))):
            raise TranscendSysError(
                f"{device} claims the pending reprotect zone {zone['zone_idx']} and cannot be released; inspect it. Stop it "
                f"if it belongs to this pool. If another array took the name {zone['md_path']}, stop or rename that "
                "array; if only a stale link points at it, remove the link. Then run reprotect again")
        stop_md_zone(zone["md_path"] if device == canonical else device)
    if not inactive_only and any(quarantine._holders(member["part_path"]) for member in members):
        raise TranscendSysError("slices of the pending reprotect zone are still held after the stop")


def _open_exclusive(path):
    """Open a free slice exclusively for writing. A refusal is no evidence: a slice in use and a host that does
    not let this process write look alike here. A drive that takes no write shows it on the write itself."""
    try:
        return os.open(path, os.O_RDWR | os.O_EXCL)
    except OSError as error:
        reason = "busy" if error.errno in (errno.EBUSY, errno.EROFS, errno.EACCES, errno.EPERM) else "unreadable"
        raise _Finding(reason, f"cannot open {path} for writing: {error}", "open") from error


def _rdev(path):
    """The device number behind a node, or None when the node is gone."""
    try:
        return os.stat(path).st_rdev
    except OSError:
        return None


def _gone(handle, path):
    """Whether the node no longer refers to the device that handle opened: the drive went away meanwhile."""
    try:
        return os.fstat(handle).st_rdev != _rdev(path)
    except OSError:
        return True


@contextmanager
def _held(path):
    """Hold a slice open for reading while it is identified, read and written, and yield its device number. The
    kernel gives a held device's number to no other disk, so while the node leads to that number it is the same
    device. A node that is gone is a drive that went away."""
    try:
        handle = os.open(path, os.O_RDONLY)
    except OSError as error:
        gone = error.errno in (errno.ENOENT, errno.ENXIO, errno.ENODEV)
        raise _Finding("absent" if gone else "unreadable", f"cannot hold {path}: {error}", "pin") from error
    try:
        try:
            device = os.fstat(handle).st_rdev
        except OSError as error:
            raise _Finding("unreadable", f"cannot inspect {path}: {error}", "pin") from error
        yield device
    finally:
        os.close(handle)


def _still(path, device, step):
    """Right before a write: the node must still lead to the device held for it."""
    if _rdev(path) != device:
        raise _Finding("absent", f"{path} does not lead to the device held for it any more", step)


def _probe_write(path, passed=None, device=None):
    """Write the metadata area of a blank slice back as it was read. A blank slice shows a failing or
    write-protected drive only on a write, and md's own first write would be too late to tell which member it
    was. A read that fails is no evidence, and neither is a write that fails because the drive went away. With
    device, the slice opened for the write must be the device held for it since its identity was read."""
    handle = _open_exclusive(path)
    try:
        if device is not None and os.fstat(handle).st_rdev != device:
            raise _Finding("absent", f"{path} does not lead to the device held for it any more", "open")
        try:
            block = os.pread(handle, PROBE_BYTES, 4096)
        except OSError as error:
            raise _Finding("unreadable", f"cannot read {path}: {error}", "read") from error
        if len(block) < 4096:
            raise _Finding("unreadable", f"cannot read {path}: short read", "read")
        try:
            written = os.pwrite(handle, block, 4096)
            os.fsync(handle)
        except OSError as error:
            reason = "absent" if _gone(handle, path) else "unwritable"
            raise _Finding(reason, f"cannot write to {path}: {error}", "write") from error
        if written != len(block):
            raise _Finding("unwritable", f"cannot write to {path}: short write", "write")
    finally:
        os.close(handle)
    if passed is not None:
        passed.update({"open", "read", "write"})


def _zero_failure(message):
    """What a failed `mdadm --zero-superblock` says about the slice, and at which step. Measured with mdadm v4.4: a
    slice that another process holds gives rc=2 "Couldn't open ... for write - not zeroing", a write-protected one
    rc=1 "Could not zero superblock". Only the second is a write that failed. The first is mdadm's exclusive open
    for writing, the step that the write probe of a blank slice passes too."""
    if "Could not zero superblock" in message:
        return "unwritable", "zero"
    if "Couldn't open" in message:
        return "busy", "open"
    return ("busy" if message.startswith("timed out") else "unreadable"), "zero"


def _zero(state, journal, member, *, probe, passed=None):
    """Make one free slice of this journal blank, and prove that a blank one takes a write. The slice is held from
    before its identity is read until its write is read back, and right before anything is written its node must
    still lead to the held device. Every failure says what it is and at which step: a read or an identity that did
    not answer, a slice that changed, a write that failed. A write that failed while the node stopped referring to
    the device it had is a drive that went away. A clear that worked shows that mdadm could open the slice for
    writing, as the write probe does for a blank one."""
    passed = set() if passed is None else passed
    path = member["part_path"]
    with _held(path) as device:
        passed.add("pin")
        identity = _identity(state, journal, member)
        if identity is None:
            raise _Finding("unidentified", f"cannot identify {path} before it is written", "identity")
        if identity == "other":
            raise _Finding("foreign", f"slice {path} is another partition now", "identity")
        passed.add("identity")
        sign = _read_sign(path, passed)
        if sign is None:
            if probe:
                _probe_write(path, passed, device)
            return
        if sign not in _allowed(journal):
            raise _Finding("foreign", f"slice {path} changed before its md metadata was cleared", "examine")
        if quarantine._holders(path):
            # Something took the slice after the arrays were stopped, for example udev parking it again. The next
            # run releases an array of this journal; anything else is found when the slices are examined.
            raise _Finding("busy", f"slice {path} is held again before its md metadata was cleared", "holders")
        passed.add("holders")
        _still(path, device, "zero")
        try:
            run_cmd(["mdadm", "--zero-superblock", path])
        except TranscendSysError as error:
            reason, step = _zero_failure(str(error))
            if reason == "unwritable" and _rdev(path) != device:
                reason = "absent"
            raise _Finding(reason, str(error), step) from error
        if _read_sign(path) is not None:
            raise _Finding("unwritable", f"old md signature remains at {path}", "zero")
        passed.update({"open", "zero"})


def _settle():
    """Let udev finish its queued events, so that the labels and identities read next describe the devices as they
    are. When it does not finish in time they may not, and nothing is written."""
    if run_cmd(SETTLE_UDEV, check=False).returncode:
        raise TranscendSysError(f"udev did not finish its queued device events within {SETTLE_S} seconds, so the slices' labels "
                                "and identities may be out of date and none was written; run reprotect again once "
                                "`udevadm settle` returns")


def _clear(state, journal, members):
    """Remove this journal's md metadata from the usable slices and prove that each takes a write. Returns what was
    found and the steps that some slice passed. udev is let catch up first, so that the identity read right before
    each write reflects the devices as they are."""
    _settle()
    found, passed = {}, set()
    for member in members:
        try:
            _zero(state, journal, member, probe=True, passed=passed)
        except _Finding as finding:
            found[member["drive_id"]] = (finding.reason, finding.step)
        except TranscendSysError:
            found[member["drive_id"]] = ("unreadable", None)
    return found, passed


def _sweep(state, zone, journal, kept):
    """Remove this journal's old metadata from roster slices the zone does not use, where that is possible, so
    that it cannot claim the zone's name at a later boot. A slice that was left out, or that came back after the
    array was built without it, is released from an array of this journal that is inactive or not in the
    filesystem, and cleared; the slice is identified again before it is written. Nothing here stops the run.
    Returns (failed, residue). failed maps a drive to the evidence against its slice: it took no write, or it is
    another partition now. residue maps a drive whose slice may still carry this journal's metadata to that UUID,
    or to '' when the slice could not be read or reached. A slice that could not be cleared for a passing reason
    keeps its metadata, as a lost drive's slice does, until its space is used again."""
    failed, residue = {}, {}
    try:
        busy = {path for _, path in removal.btrfs_device_list(state["mountpoint"], strict=True)} | _read_mounts()
    except (OSError, TranscendSysError):
        busy = None  # then only an inactive array is stopped: it serves no filesystem
    for member in _roster(zone, journal):
        did = member["drive_id"]
        if did in kept:
            continue
        evidence, left = _sweep_slice(state, journal, member, busy)
        if evidence:
            failed[did] = evidence
        if left is not None:
            residue[did] = left
    return failed, residue


def _sweep_slice(state, journal, member, busy):
    """Release one roster slice from an array of this journal that nothing uses, and clear it. Returns the evidence
    found against it (or None) and the journal UUID it may still carry ('' when that cannot be told, None for none)."""
    path = None
    try:
        path = _label(state, member)
        if not path:
            return None, ""
        current = dict(member, part_path=path)
        for device in (_holder_device(name) for name in quarantine._holders(path) if _is_md(name)):
            free = _array_state(device) == "inactive" or (busy is not None and device not in busy)
            if (free and not quarantine._holders(device)
                    and removal.array_uuid("--detail", device) in _allowed(journal)):
                stop_md_zone(device)
        _zero(state, journal, current, probe=False)
    except _Finding as finding:
        evidence = finding.reason if finding.reason in HARD else None
        # Another partition now: nothing of this journal to clear on it, and it is not read again.
        return evidence, None if finding.reason == "foreign" else _residue(journal, path)
    except (OSError, TranscendSysError):
        return None, _residue(journal, path)
    return None, None


def _residue(journal, path):
    """This journal's UUID that a slice still carries, '' when that cannot be told, None when it carries none."""
    if not path:
        return ""
    try:
        sign = removal._member_md(path)
    except TranscendSysError:
        return ""
    return sign if sign in _allowed(journal) else None


def _geometry(state, journal, count):
    """The level and the width for the zone on count slices, or None. A conversion builds for the redundancy that it names
    on all the slices that it began with. Once one is lost, the pool's redundancy decides. That is single redundancy then,
    which has the same room on one slice fewer, and no zone is given up while the pool can still use it. The conversion
    comes back to such a zone."""
    whole = count == journal.get("slices")
    return select_zone_geometry(count, journal["redundancy"] if whole else state["redundancy"])


def _outdated(state, journal, target):
    """Whether the zone would be built with another level or width now than the recorded array has: the conversion that
    it was built for has turned round since."""
    return (target["raid_level"], target["raid_devices"]) != _geometry(state, journal, len(target["members"]))


def _checkpoint(state, zone, journal):
    """The recorded recovery array as a zone record, or None before the checkpoint exists. Member paths are read
    from the labels where they resolve: a drive that a load could not place, and that is back, has its node again."""
    ids = journal.get("recovery_member_ids") or []
    if not journal.get("recovery_uuid") or not ids or len(set(ids)) != len(ids):
        return None
    target = removal._rebuilt_for_members(state, zone, ids, journal.get("recovery_geometry"))
    if target is None:
        return None
    return dict(target, members=[dict(m, part_path=_label(state, m) or m["part_path"]) for m in target["members"]])


def _complete(journal, target, live, active_fn):
    """The array is the recorded one, fully built, with exactly its recorded members in service."""
    if not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != journal["recovery_uuid"]:
        return False
    paths = {os.path.realpath(m["part_path"]) for m in target["members"]}
    return ((live["level"], live["raid_disks"]) == (target["raid_level"], target["raid_devices"])
            and live["degraded"] == 0 and live["sync_action"] == "idle"
            and active_fn(live["real_dev"], strict=True) == paths)


def _resume_build(state, zone, journal, signs, active_fn, save):
    """Continue with a recovery array created before an interruption; False when it must be built anew.

    Every recorded member must be usable and carry the recovery array's metadata, or md is not asked at all. A
    member that md has already failed is left out before the wait, since the build cannot end with it.
    """
    target = _checkpoint(state, zone, journal)
    if (target is None or _outdated(state, journal, target)
            or any(signs.get(m["drive_id"]) != journal["recovery_uuid"] for m in target["members"])):
        return False
    live = read_md_state(zone["md_path"])
    if not live["present"]:
        paths = [m["part_path"] for m in target["members"]]
        run_cmd(["mdadm", "--assemble", "--run", f"--uuid={journal['recovery_uuid']}", zone["md_path"], *paths], check=False)
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
        live = read_md_state(zone["md_path"])
    if not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != journal["recovery_uuid"]:
        return False
    _blame(zone, journal, target, save)
    try:
        wait_md_idle(live["real_dev"])
    except TranscendSysError:
        _blame(zone, journal, target, save)
        raise
    if _complete(journal, target, read_md_state(zone["md_path"]), active_fn):
        return True
    _blame(zone, journal, target, save)
    return False


def _member_flags(device, path):
    """md's own state flags of one member, or an empty set if md does not list it."""
    try:
        node = MD_SYSFS / os.path.basename(device) / "md" / ("dev-" + os.path.basename(path)) / "state"
        return set(node.read_text().strip().split(","))
    except OSError:
        return set()


def _dropped(journal, target, live):
    """Members that md marked faulty in the recovery array while their slice is still attached. A member that
    is only not in sync, such as the spare of a recovery that another member's failure cut short, is not one;
    nor is a member whose drive went away, which the next run skips as absent."""
    if not live["present"] or removal.array_uuid("--detail", live["real_dev"]) != journal["recovery_uuid"]:
        return {}
    paths = {m["drive_id"]: os.path.realpath(m["part_path"]) for m in target["members"]}
    return {did: ("dropped", "md") for did, path in paths.items()
            if os.path.exists(path) and "faulty" in _member_flags(live["real_dev"], path)}


def _blame(zone, journal, target, save):
    """Leave out the members that md itself marked faulty in the recovery array, if it names any. An array that
    cannot even be read names nobody."""
    try:
        found = _dropped(journal, target, read_md_state(zone["md_path"]))
    except TranscendSysError:
        return
    if found:
        _exclude(zone, journal, found, save)


def _confirm(state, zone, journal, members, save, held):
    """Right before md writes to them: every member is still the journaled partition, at a node that still leads
    to the device held for it. udev is let catch up first, so that the identity read reflects the devices as they
    are; when it does not catch up, nothing is built."""
    _settle()
    found, passed = {}, set()
    for member in members:
        did, path = member["drive_id"], member["part_path"]
        identity = _identity(state, journal, member)
        if identity != "same":
            found[did] = ("unidentified" if identity is None else "foreign", "identity")
            continue
        passed.add("identity")
        if _rdev(path) != held[path]:
            found[did] = ("absent", "pin")
            continue
        passed.add("pin")
    if found:
        _exclude(zone, journal, found, save, passed)


@contextmanager
def _pinned(members):
    """Hold every member open from its last identity check until md has written to it, so that the kernel cannot
    give a member's device number to another disk meanwhile (the number is released on the last close). Yields the
    device number held for each node. A member whose node is gone stops the run; the next one looks at the slices
    again."""
    handles, held = [], {}
    try:
        for member in members:
            path = member["part_path"]
            try:
                handles.append(os.open(path, os.O_RDONLY))
                held[path] = os.fstat(handles[-1]).st_rdev
            except OSError as error:
                raise TranscendSysError(f"cannot hold {path} before the build: {error}; run reprotect again") from error
        yield held
    finally:
        for handle in handles:
            os.close(handle)


def _create(state, zone, journal, members, geometry, active_fn, save):
    """Record the recovery array's identity, build it on blank slices and require a complete result."""
    planned = [[m["drive_id"] for m in members], list(geometry)]
    if journal.get("recovery_uuid") and [journal.get("recovery_member_ids"), journal.get("recovery_geometry", planned[1])] != planned:
        # Other members or another level get another UUID: a slice that kept the earlier one must never match the new array.
        journal.setdefault("superseded", []).append(journal.pop("recovery_uuid"))
    journal["recovery_geometry"] = planned[1]

    def checkpoint():
        # Saved with the UUID, before md writes it on them: a member left out later may still carry it.
        journal.setdefault("joined", {}).update({m["drive_id"]: journal["recovery_uuid"] for m in members})
        save()

    removal._save_survivor_checkpoint(journal, members, checkpoint)
    removal._prepare_blank_rebuild(state, zone, journal)
    target = _checkpoint(state, zone, journal)
    with _pinned(members) as held:
        _confirm(state, zone, journal, members, save, held)
        try:
            create_md_zone(zone["md_path"], geometry[0], [m["part_path"] for m in members],
                           md_uuid=journal["recovery_uuid"], use_bitmap=(zone["span_bytes"] >= 32 * 1024 * 1024),
                           members_cleared=True)
        except TranscendSysError:
            if target is not None:
                _blame(zone, journal, target, save)
            raise
    if target is not None and _complete(journal, target, read_md_state(zone["md_path"]), active_fn):
        return
    if target is not None:
        _blame(zone, journal, target, save)
    raise TranscendSysError(f"recovery array of zone {zone['zone_idx']} is incomplete after its build; run reprotect again")


def _unbuildable(state, zone, journal):
    """Whether no array can be built on the roster slices that are not left out, whatever the probes find."""
    left = [m for m in _roster(zone, journal) if m["drive_id"] not in (journal.get("excluded") or {})]
    return _geometry(state, journal, len(left)) is None


def _drop(state, zone, journal, drive_present_fn, save):
    """The zone, which holds no data, is dropped because no array can be built on its slices. A probe that did not
    answer cannot change that, so nothing that only failed to answer stops this run. An inactive array of this
    journal, or of the pool's old metadata that holds the zone's name, is stopped as before a build, so that no
    leftover keeps the name of a zone that is gone. Old metadata is cleared where that works; a slice with evidence
    against it is left out, and the other attached slices become free space."""
    members, found, _ = _attached(state, zone, journal, drive_present_fn)
    hard = {did: why for did, (why, _) in found.items() if why in HARD}
    _release(state, zone, journal, members, inactive_only=True)
    failed, _ = _sweep(state, zone, journal, set())
    hard.update(failed)
    if hard:
        journal.setdefault("excluded", {}).update(hard)
        save()
    return [m for m in members if m["drive_id"] not in hard]


def _rebuild(state, zone, journal, active_fn, save, drive_present_fn):
    """Phase clear: end with a complete, unregistered recovery array, or return the slices no array can use."""
    if _registered(state, zone, journal):
        raise TranscendSysError("pending reprotect zone is registered before its recovery array was verified")
    if _unbuildable(state, zone, journal):
        return _drop(state, zone, journal, drive_present_fn, save)
    members, found, passed = _attached(state, zone, journal, drive_present_fn)
    if found:
        _exclude(zone, journal, found, save, passed)
    signs, found, passed = _signatures(journal, members)
    if found:
        _exclude(zone, journal, found, save, passed)
    _release(state, zone, journal, members, inactive_only=True)
    if not _resume_build(state, zone, journal, signs, active_fn, save):
        _release(state, zone, journal, members, inactive_only=False)
        found, passed = _clear(state, journal, members)
        if found:
            _exclude(zone, journal, found, save, passed)
        # Old metadata of this journal on roster slices the zone will not use can take its name at a boot.
        _sweep(state, zone, journal, {m["drive_id"] for m in members})
        geometry = _geometry(state, journal, len(members))
        # _unbuildable passed on these slices, and every one of them answered, or the run stopped above.
        assert geometry is not None, f"zone {zone['zone_idx']}: no geometry for {len(members)} usable slices"
        _create(state, zone, journal, members, geometry, active_fn, save)
    journal.pop("suspected", None)  # the array is built: an earlier failed probe was a passing one
    journal.pop("away", None)
    journal["phase"] = "add"
    save()
    return []


def _ready(state, zone, journal, active_fn):
    """Phase add without registration: the recovery array must still be the complete one that was verified. A
    check, repair or resync that md runs on it meanwhile is waited for, and so is one that md owes it: an array
    that a boot left read-only says idle and begins at its first write, which would be the registration. A read
    that fails stops the run for the next one to ask again: only an array that changed is built anew."""
    target = _checkpoint(state, zone, journal)
    if target is None or _outdated(state, journal, target) or _parked(zone["md_path"]):
        return False
    live = read_md_state(zone["md_path"])
    if live["present"] and removal.array_uuid("--detail", live["real_dev"]) == journal["recovery_uuid"]:
        wait_md_idle(live["real_dev"])  # it wakes the array first; no boot does that for an array outside the filesystem
        live = read_md_state(zone["md_path"])
    return _complete(journal, target, live, active_fn)


def _registered(state, zone, journal):
    """Whether the zone's array is a device of the filesystem. An unknown device next to an inactive array that
    holds the zone's name is explained: the zone's array then runs under another name."""
    try:
        return removal._membership(state, zone, journal)
    except TranscendSysError as error:
        if not str(error).startswith("unidentified Btrfs device") or not _parked(zone["md_path"]):
            raise
        raise TranscendSysError(f"{error}; {_displaced(zone['md_path'])}") from error


def _register(state, zone, journal, active_fn):
    """Phase add: register the verified recovery array, or adopt it when the commit was lost after the add."""
    target = _checkpoint(state, zone, journal)
    live = read_md_state(zone["md_path"])
    if target is None or not live["present"]:
        raise TranscendSysError("recovery array of the pending reprotect zone is unavailable; run assemble to start "
                                "it, then run reprotect again")
    real = live["real_dev"]
    if removal._membership(state, zone, journal):
        paths = {os.path.realpath(m["part_path"]) for m in target["members"]}
        active = active_fn(real, strict=True)
        if (removal.array_uuid("--detail", real) != journal["recovery_uuid"] or not active or not active.issubset(paths)
                or (live["level"], live["raid_disks"]) != (target["raid_level"], target["raid_devices"])):
            raise TranscendSysError("the registered array of the pending reprotect zone is not its recovery array")
        if not _pool_filesystem(state, journal, real):
            # The filesystem can list an array whose add never reached the disk (seen once, after an add that
            # failed with an I/O error; that log was not kept). The superblock on the array decides.
            raise TranscendSysError("the mounted filesystem lists the pending reprotect zone, but its array does not carry "
                                    "the filesystem; unmount the pool, run assemble, then run reprotect again")
        return dict(target, real_dev=real)
    if not _complete(journal, target, live, active_fn):
        raise TranscendSysError("recovery array of the pending reprotect zone changed before its registration")
    run_cmd(["wipefs", "-a", real])
    run_cmd(["btrfs", "device", "add", "-f", "--nodiscard", real, state["mountpoint"]], timeout=operation_timeout_seconds())
    try:
        verified = (removal._membership(state, zone, journal)
                    and removal.verify_remove_zone(target, state["mountpoint"], active_fn) == journal["recovery_uuid"])
    except TranscendSysError as error:
        reason = str(error).removeprefix("cannot remove a drive: ")
        raise TranscendSysError(f"recovered Btrfs zone readback verification failed: {reason}") from error
    if not verified:
        raise TranscendSysError("recovered Btrfs zone readback verification failed")
    return dict(target, real_dev=real)


def _leaving(state, zone, journal, rebuilt, drive_present_fn):
    """Roster drives that the committed zone does not use, each with the status it gets if no zone lists it
    any more: removed for an absent drive, failed for a slice that was left out, None for a healthy slice that
    no array could use or that came back too late. A drive whose saved node or label is there is present."""
    kept = {m["drive_id"] for m in (rebuilt or {}).get("members", [])}
    leaving = {}
    for member in _roster(zone, journal):
        did = member["drive_id"]
        if did in kept:
            continue
        absent = not _present(state, did, drive_present_fn) and not _label(state, member)
        leaving[did] = "removed" if absent else "failed" if did in (journal.get("excluded") or {}) else None
    return leaving


def _commit(state, zone, rebuilt, freed, failed, residue, save, drive_present_fn):
    """Replace the zone record, or drop it and free its slices, and remove the journal in the same save. The
    partitions the committed record does not list give up their claims (_give_up_claims). A freed slice that was
    not left out is free space, and the old metadata it may still carry is cleared when its space is used again."""
    journal, idx = state[KEY], zone["zone_idx"]
    leaving = _leaving(state, zone, journal, rebuilt, drive_present_fn)
    kept = {(m["drive_id"], m["part_num"]) for m in (rebuilt or {}).get("members", [])}
    zones = [z for z in state["zones"] if z["zone_idx"] != idx] + ([rebuilt] if rebuilt else [])
    state["zones"] = sorted(zones, key=lambda item: item["zone_idx"])
    listed = {m["drive_id"] for z in state["zones"] for m in z["members"]}
    retiring = dict(journal.get("retiring") or {}, **{did: status for did, status in leaving.items() if status})
    gone = {did: status for did, status in retiring.items() if did not in listed}
    quarantined = dict(journal.get("excluded") or {}, **failed)
    _settle_names(state, zone, journal, rebuilt)
    _give_up_claims(state, zone, journal, kept, quarantined, residue)
    for member in freed:
        if member["drive_id"] in quarantined:
            continue
        state["unprotected_tails"].append({"drive_id": member["drive_id"], "start_byte": zone["start_byte"],
                                           "span_bytes": zone["span_bytes"], "part_path": member["part_path"],
                                           "part_num": member["part_num"]})
    for drive in state["drives"]:
        if drive["drive_id"] in gone:
            drive["status"] = gone[drive["drive_id"]]
    state["unprotected_tails"] = [t for t in state["unprotected_tails"] if t["drive_id"] not in gone]
    save.settle(gone)
    del state[KEY]
    save()


def _give_up_claims(state, zone, journal, kept, quarantined, residue):
    """Every partition that claims the zone, or that is a roster member's slice, and that the committed record does
    not list gives up the claim. The member's slice is found by its part_num: add and replace build zones whose
    existing partitions never record the zone. One that was left out, or that took no write when it was cleared,
    is no free space. If it may still carry this journal's metadata, it gets the record that assemble and the
    cleanup after mount use for retired slices (quarantine_cleanup), so that a boot that gives it the zone's name
    can be undone and the clear is retried. A slice that could not be read at the commit is recorded with the UUID
    it was last given: the recovery array this journal last built on it (joined), else the original. The slice of a
    drive that was lost before the journal is neither read nor cleared. It keeps the number of the zone it left
    (left_zone), by which assemble recognises it when the drive is back and its old array takes the zone's name."""
    idx = zone["zone_idx"]
    numbers = {m["drive_id"]: m["part_num"] for m in _roster(zone, journal)}
    for drive in state["drives"]:
        did = drive["drive_id"]
        for part in drive["partitions"]:
            member = numbers.get(did) == part["part_num"] and part.get("zone_idx") in (idx, None)
            if (did, part["part_num"]) in kept or not (member or part.get("zone_idx") == idx):
                continue
            part["zone_idx"] = None  # the partition no longer claims a zone that does not list it
            part.pop("left_zone", None)  # a number from before this zone used the slice
            if not member:
                part["left_zone"] = idx
            if member and did in quarantined:
                part["reclaim_failed"] = True
                if did in residue:
                    last = (journal.get("joined") or {}).get(did) or journal["uuid"]
                    part["quarantine_cleanup"] = {"md_uuid": residue[did] or last,
                                                  "parts": dict(journal["parts"]), "zone_idx": idx,
                                                  "part_num": part["part_num"]}


def finish(state, drive_present_fn, active_fn, save, check_headroom, resumed=False):
    """Carry the journaled zone through evacuation, rebuild and registration, then commit it. resumed: an earlier run was
    interrupted. A conversion's zone that still holds its data is then let go, and its journal withdrawn."""
    journal = state[KEY]
    zone = next((z for z in state["zones"] if z["zone_idx"] == journal.get("zone_idx")), None)
    if zone is None or journal.get("phase") not in PHASES:
        raise TranscendSysError("pending reprotect journal does not match the saved pool state")
    if _balance_paused(state, journal):
        raise TranscendSysError(PAUSED)
    removal._verify_recovery_fs_idle(state, journal)
    if journal["phase"] == "evacuate":
        zone = _evacuate(state, zone, journal, save, check_headroom, active_fn, resumed)
        if zone is None:
            return
    if (journal["phase"] == "add" and not _registered(state, zone, journal)
            and not _ready(state, zone, journal, active_fn)):
        # The verified array changed before it was registered: nothing holds data, build it again.
        journal["phase"] = "clear"
        save()
    freed = []
    if journal["phase"] == "clear":
        freed = _rebuild(state, zone, journal, active_fn, save, drive_present_fn)
    rebuilt = _register(state, zone, journal, active_fn) if journal["phase"] == "add" else None
    failed, residue = _sweep(state, zone, journal, {m["drive_id"] for m in freed + (rebuilt or {}).get("members", [])})
    _commit(state, zone, rebuilt, freed, failed, residue, save, drive_present_fn)


def _pool_filesystem(state, journal, device):
    """Whether the assembled array carries this pool's filesystem. A blank array, or one whose first blocks
    only look like something else, holds no data of the pool: it is no mount candidate and no reason to stop
    the boot. If the filesystem does need it, the mount says so."""
    probe = run_cmd(["blkid", "-p", "-o", "export", device], check=False)
    fields = dict(line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line)
    return (probe.returncode == 0 and fields.get("TYPE") == "btrfs" and fields.get("LABEL") == state["pool"]
            and fields.get("UUID") == journal["fsid"])


def _signature(path):
    """md UUID of a boot candidate; an unreadable or foreign slice is no candidate and does not stop the boot."""
    try:
        return removal._member_md(path)
    except TranscendSysError:
        return None


def boot_device(state, zone, parts, active_fn, loop_only, start=None):
    """Cold boot: offer the original array before its evacuation is proven and the recovery array once it may
    be registered. Between the two the zone holds no data and is not assembled."""
    journal = state[KEY]
    phase = journal.get("phase")
    if phase == "clear":
        return None
    if phase == "evacuate":
        target, expected, candidates = zone, journal["uuid"], parts
    elif phase == "add":
        target, expected = _checkpoint(state, zone, journal), journal.get("recovery_uuid")
        if target is None:
            raise TranscendSysError("pending reprotect journal lacks its recovery checkpoint")
        candidates = [m["part_path"] for m in target["members"]]
    else:
        raise TranscendSysError(f"unknown pending reprotect phase {phase}")
    owned = [path for path in candidates if os.path.exists(path) and _signature(path) == expected]
    device = assemble_owned_zone(state["pool"], target, owned, active_fn, loop_only, start=start) if owned else None
    if not device:
        return None
    if removal.array_uuid("--detail", device) != expected:
        raise TranscendSysError("wrong md UUID on pending boot device")
    return device if _pool_filesystem(state, journal, device) else None


def holds_no_data(state, mounted):
    """Whether the journaled zone is provably outside the filesystem: after its proven evacuation, and, with the
    pool mounted, whenever the filesystem consists of the other zones only, as after a removal whose end was not
    saved yet, or before the recovery array's registration."""
    journal = state.get(KEY) or {}
    if journal.get("phase") == "clear":
        return True
    if not journal or not mounted:
        return False
    try:
        return _device_total(state["mountpoint"]) == len(journal.get("remaining") or {})
    except TranscendSysError:
        return False


def missing_without_data(state, zone_views, mounted):
    """How many of the zones that status finds missing hold no data: the journaled zone, after its proven
    evacuation and before its registration, array or not."""
    if not holds_no_data(state, mounted):
        return 0
    owner = (state.get(KEY) or {}).get("zone_idx")
    return sum(view["zone_idx"] == owner and view["sync_action"] == "missing" for view in zone_views)


RETIRED = ("removed", "failed", "replaced")


def loaded_statuses(state):
    return {drive["drive_id"]: drive.get("status") for drive in state["drives"]}


def _set_statuses(state, statuses):
    for drive in state["drives"]:
        if statuses.get(drive["drive_id"]) is None:
            drive.pop("status", None)
        else:
            drive["status"] = statuses[drive["drive_id"]]


def _listed(state):
    return {m["drive_id"] for z in state["zones"] for m in z["members"]}


def journal_saver(state, save):
    """Saves made for the journal keep the drive statuses the state file had when it was loaded. A status that
    this run only derived from what is attached now (a drive found absent or failed) becomes durable when no
    zone lists the drive any more: with the commit of its last zone (settle), with a save of another step that
    finished it (plain), or with the command's final save. A zone that is refused or withdrawn cannot make a
    passing absence durable, and it cannot lose the tails of such a drive either.

    observe(derive) runs the function that derives statuses and remembers which drives it changed.
    plain() is the save for steps that set statuses on purpose, such as a finished planned removal.
    """
    durable = loaded_statuses(state)
    tails = [dict(tail) for tail in state["unprotected_tails"]]
    derived = set()

    def persist():
        current, shown = loaded_statuses(state), state["unprotected_tails"]
        used = {(m["drive_id"], m["part_num"]) for z in state["zones"] for m in z["members"]}
        hidden = [t for t in tails if t["drive_id"] in derived and durable.get(t["drive_id"]) not in RETIRED
                  and t not in shown and (t["drive_id"], t.get("part_num")) not in used]
        _set_statuses(state, durable)
        state["unprotected_tails"] = shown + hidden
        try:
            save()
        finally:
            _set_statuses(state, current)
            state["unprotected_tails"] = shown
        return shown + hidden

    def observe(derive):
        # Every call judges presence afresh: a status that an earlier call only derived is set back first, so that
        # a drive found absent for a moment is a survivor again once it is back.
        _set_statuses(state, dict(loaded_statuses(state), **{did: durable.get(did) for did in derived}))
        before = loaded_statuses(state)
        result = derive(state)
        derived.update(did for did, status in loaded_statuses(state).items() if status != before.get(did))
        return result

    def plain():
        listed = _listed(state)
        durable.update({did: status for did, status in loaded_statuses(state).items()
                        if did not in derived or did not in listed})
        tails[:] = [dict(tail) for tail in persist()]  # what a step saved on purpose is the new baseline

    def gone():
        """Whether a drive that no zone lists any more was found lost, and the file does not have it yet."""
        return any(status != durable.get(did) for did, status in loaded_statuses(state).items() if did in derived - _listed(state))

    persist.settle, persist.observe, persist.plain, persist.gone = durable.update, observe, plain, gone
    return persist
