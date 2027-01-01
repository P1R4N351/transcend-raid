"""Identity checks for assembling a saved TranscendRAID pool on a shared host."""
from contextlib import suppress
import os
from pathlib import Path
import re
import time
from uuid import UUID

import transcend_dirty_start as dirty
from transcend_last_write import started_early
from transcend_sys import (SETTLE_UDEV, DoubtfulDisksError, TranscendSysError, compare_again, has_failed, operation_timeout_seconds, read_md_state,
                           run_cmd, running_arrays_holding, running_members, same_name, stop_md_zone, stop_unfinished_arrays)


class MountFailed(TranscendSysError):
    """The kernel did not mount the pool. Any other refusal comes before that."""


def _fields(output):
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _md_identity(probe, device, name):
    result = run_cmd(["mdadm", probe, "--export", device], check=False)
    if result.returncode:
        return None
    fields = _fields(result.stdout)
    if not same_name(fields.get("MD_NAME", ""), name) or not fields.get("MD_UUID"):
        raise TranscendSysError(f"wrong or missing md identity for {name} on {device}")
    return fields["MD_UUID"]


def _slices_of(parts, name, loop_only):
    """The md UUID of each of these partitions that has a slice of an array with this name, by device node."""
    verified = {}
    for part in parts:
        if loop_only and not re.fullmatch(r"/dev/loop[0-9]+p[0-9]+", os.path.realpath(part)):
            raise TranscendSysError(f"loop-only assembly refuses {part}")
        identity = _md_identity("--examine", part, name)
        if identity:
            verified[os.path.realpath(part)] = identity
    return verified


def _is_slice_of(part, name, uuid):
    """Whether this partition is a slice of the array with this name and UUID."""
    try:
        return _md_identity("--examine", part, name) == uuid
    except TranscendSysError:
        return False


def _uuid_of_all(name, verified):
    """The md UUID that these slices have in common. None when there are none."""
    identities = sorted(set(verified.values()))
    if len(identities) > 1:
        slices = "; ".join(" and ".join(sorted(part for part in verified if verified[part] == uuid)) for uuid in identities)
        raise DoubtfulDisksError(f"conflicting md UUIDs for {name}: its slices are those of different arrays ({slices}). If an old copy of a drive or a "
                                 "disk of an earlier pool is attached, detach it, then run assemble again")
    return identities[0] if identities else None


def _under_another_name(name, verified, named):
    """The array in which the zone's slices run, when that is not the one that has the zone's name; else None. udev gives a name to the array
    that comes first, which can be one of an earlier pool with the same name."""
    running = running_arrays_holding(list(verified))
    if not running or named in running:
        return None
    if len(running) > 1:
        raise DoubtfulDisksError(f"the slices of {name} run in several arrays ({', '.join(running)}). If a copy of a drive is attached, detach it. Stop "
                                 "the arrays that are not needed, then run assemble again")
    return running[0]


def _give_name(zone, device, uuid, start):
    """Make the zone's name lead to its array. What is in the way is for the user to know."""
    import transcend_rebuild_alias as rebuild_alias  # it imports this module
    trouble = rebuild_alias.take_name(zone, device, uuid, start and start.state)
    if trouble and start:
        start.notes.append(f"zone {zone['zone_idx']}: {trouble}")


def _stop_failed(zone, device, name, uuid):
    """Stop the zone's array when it has failed: it can only be started again from all its slices. Whether it was stopped."""
    if not has_failed(device) or _md_identity("--detail", device, name) != uuid:
        return False
    try:
        stop_md_zone(device)
    except TranscendSysError as error:
        raise TranscendSysError(f"zone {zone['zone_idx']} has failed, and {device} is still in use. Restart the machine with all drives attached, or unmount "
                                f"the pool, and run assemble again ({error})") from error
    return True


def _stop_early(path, device, verified, start):
    """Stop the zone's array when udev has started it before all its slices were there. Whether it was stopped. One that is in use goes on, and so does one beside
    which another array has the zone's name: with that name nothing could be started."""
    current = [part for part in verified if part not in start.old]
    if os.path.realpath(path) not in (device, path) or not started_early(device, current):
        return False
    with suppress(TranscendSysError):
        start.look_at(set(current) - set(running_members(device)))
        stop_md_zone(device)
        return True
    return False


def _free_name(zone, device, name, uuid, start):
    """Stop an old array of this pool that has the zone's name. Whether nothing has the name any more. udev also starts the old half of a mirror, on a drive that has
    left the zone, and nothing else can be started with that name then. The array must have nothing but slices that no zone lists. Nothing is written to it, and
    one that is in use goes on."""
    if _md_identity("--detail", device, name) == uuid:
        return False
    import transcend_rebuild_alias as rebuild_alias  # it imports this module
    with suppress(TranscendSysError):
        rebuild_alias.free_names(start.state, [zone["md_path"]])
    return not read_md_state(zone["md_path"])["present"]


def _put_together(zone, name, uuid, verified, backup, start):
    """Start the zone's array from its slices. Its state then, in which nothing is present when md does not start it."""
    path = zone["md_path"]
    stop_unfinished_arrays(list(verified), lambda part: _is_slice_of(part, name, uuid))
    restore = [f"--backup-file={backup}"] if backup else []
    # With a reshape to continue, mdadm forks its monitor: it runs detached so that it outlives this process.
    log = os.path.splitext(backup)[0] + ".log" if backup else None
    # Only the current slices. mdadm goes by the newest number, which a drive that had dropped out can have too (transcend_last_write). And an old slice
    # could be added to the array as soon as it runs.
    current = [part for part in verified if not start or part not in start.old] or list(verified)
    if start:
        start.same(current)
        if len(current) == 1:
            start.with_one(current[0])
    run_cmd(["mdadm", "--assemble", "--run", f"--uuid={uuid}", *restore, path, *current], check=False, log_path=log)
    run_cmd(SETTLE_UDEV)
    live = read_md_state(path)
    if not live["present"] and start and dirty.start(zone, path, uuid, verified, start, backup):
        live = read_md_state(path)
    return live


def assemble_owned_zone(pool, zone, parts, active_members, loop_only, backup=None, start=None):
    """Accept an md device only when live membership agrees with its member superblocks. `backup` is the backup file
    of a reshape that an interruption may have stopped in its critical section. `start` says what to do about an array
    that was being written to when the power failed and that lacks a drive, or that has failed (transcend_dirty_start)."""
    name = f"{pool}_z{zone['zone_idx']}"
    path = zone["md_path"]
    if path != f"/dev/md/{name}":
        raise TranscendSysError(f"invalid saved zone path {path}")
    verified = _slices_of(parts, name, loop_only)
    uuid = _uuid_of_all(name, verified)
    live = read_md_state(path)
    if not uuid:
        if live["present"]:
            raise TranscendSysError(f"cannot verify active zone {name} against any saved member")
        return None
    aside = _under_another_name(name, verified, live["real_dev"])
    if aside:
        live = read_md_state(aside)
    if start and live["present"] and (_stop_failed(zone, live["real_dev"], name, uuid) or _stop_early(path, live["real_dev"], verified, start)):
        aside, live = None, read_md_state(path) if aside else {"present": False}
    if start and live["present"] and not aside and _free_name(zone, live["real_dev"], name, uuid, start):
        live = {"present": False}
    if not live["present"]:
        live = _put_together(zone, name, uuid, verified, backup, start)
    if not live["present"]:
        return None
    device = live["real_dev"]
    if _md_identity("--detail", device, name) != uuid:
        raise TranscendSysError(f"{device} has the name {name}, but is another array or unreadable. Stop that array, then run assemble again")
    members = active_members(device, strict=True)
    if not members or not members.issubset(verified):
        raise DoubtfulDisksError(f"unverified active members in {name}: {', '.join(sorted(set(members or ()) - set(verified))) or 'none at all'}")
    if aside:
        _give_name(zone, device, uuid, start)
    if start and (places := sorted({place for part in members for place in start.late.pop(part, ())})):
        start.notes += compare_again(device, places)
    return device


def _uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError) as error:
        raise TranscendSysError(f"invalid Btrfs filesystem UUID: {value!r}") from error


def _shared_fsid(pool, devices, expected):
    if not devices:
        raise TranscendSysError(f"no verified md zones for {pool}")
    fsids = set()
    for device in devices:
        data = _fields(run_cmd(["blkid", "-p", "-o", "export", device]).stdout)
        if data.get("TYPE") != "btrfs" or data.get("LABEL") != pool:
            raise TranscendSysError(f"wrong filesystem on verified zone {device}")
        fsids.add(_uuid(data.get("UUID")))
    if len(fsids) != 1 or (expected and _uuid(expected) not in fsids):
        raise TranscendSysError(f"inconsistent Btrfs filesystem UUID for {pool}")
    return fsids.pop()


def _mounted_fsid(mountpoint):
    """Find an exact mount, including escaped paths; ask Btrfs for the mounted FSID."""
    target = os.path.realpath(mountpoint)
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        location, filesystem = line.split(" - ", 1)
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), location.split()[4])
        if mount != target:
            continue
        if filesystem.split()[0] != "btrfs":
            raise TranscendSysError(f"destination {mountpoint} has another filesystem mounted")
        output = run_cmd(["btrfs", "filesystem", "show", "--raw", mountpoint]).stdout
        matches = re.findall(r"^Label:.*\buuid:\s*([\da-fA-F-]+)\s*$", output, re.MULTILINE)
        if len(matches) != 1:
            raise TranscendSysError(f"cannot verify mounted Btrfs filesystem at {mountpoint}")
        return _uuid(matches[0])
    return None


def show_to_btrfs(devices):
    """Tell Btrfs which arrays hold the pool's filesystem, since it mounts the whole filesystem from any one of them. It also remembers arrays that have
    been stopped, and refuses an older state in the place of a newer one. So it does when the disks with the newer state were detached, because the pool
    is to go on without them. Then it has to forget all devices that are not mounted. Those of other filesystems are shown to it again."""
    if run_cmd(["btrfs", "device", "scan", *devices], check=False).returncode == 0:
        return
    run_cmd(["btrfs", "device", "scan", "--forget"])
    run_cmd(["btrfs", "device", "scan"], check=False)
    run_cmd(["btrfs", "device", "scan", *devices])


def scan_and_mount_pool(pool, mountpoint, devices, expected):
    """Mount one verified md zone and require the intended FSID before recording success."""
    fsid = _shared_fsid(pool, devices, expected)
    os.makedirs(mountpoint, exist_ok=True)
    for attempt in range(2):
        mounted = _mounted_fsid(mountpoint)
        if mounted == fsid:
            return fsid
        if mounted:
            raise TranscendSysError(f"destination {mountpoint} has a different Btrfs filesystem")
        show_to_btrfs(devices)
        run_cmd(SETTLE_UDEV)
        # Btrfs reads every block group when it mounts, which takes minutes on a large pool of hard disks.
        result = run_cmd(["mount", "-t", "btrfs", devices[0], mountpoint], check=False, timeout=operation_timeout_seconds())
        mounted = _mounted_fsid(mountpoint)
        if mounted == fsid:
            return fsid
        if mounted or result.returncode == 0:
            raise TranscendSysError(f"mounted filesystem at {mountpoint} has unexpected identity")
        if attempt == 0:
            time.sleep(1)
    raise MountFailed(f"could not mount verified zones for {pool}: {result.stderr.strip()}")
