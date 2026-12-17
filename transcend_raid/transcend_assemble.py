"""Identity checks for assembling a saved TranscendRAID pool on a shared host."""
import os
from pathlib import Path
import re
import time
from uuid import UUID

import transcend_dirty_start as dirty
from transcend_sys import (SETTLE_UDEV, TranscendSysError, operation_timeout_seconds, read_md_state, run_cmd,
                           stop_unfinished_arrays)


class MountFailed(TranscendSysError):
    """The kernel did not mount the pool. Any other refusal comes before that and changes nothing."""


def _fields(output):
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _md_identity(probe, device, name):
    result = run_cmd(["mdadm", probe, "--export", device], check=False)
    if result.returncode:
        return None
    fields = _fields(result.stdout)
    if fields.get("MD_NAME", "").rsplit(":", 1)[-1] != name or not fields.get("MD_UUID"):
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


def assemble_owned_zone(pool, zone, parts, active_members, loop_only, backup=None, start=None):
    """Accept an md device only when live membership agrees with its member superblocks. `backup` is the backup file
    of a reshape that an interruption may have stopped in its critical section. `start` says what to do about an array
    that was being written to when the power failed and that lacks a drive (transcend_dirty_start)."""
    name = f"{pool}_z{zone['zone_idx']}"
    path = zone["md_path"]
    if path != f"/dev/md/{name}":
        raise TranscendSysError(f"invalid saved zone path {path}")
    verified = _slices_of(parts, name, loop_only)
    identities = set(verified.values())
    if len(identities) > 1:
        raise TranscendSysError(f"conflicting md UUIDs for {name}")
    live = read_md_state(path)
    if not identities:
        if live["present"]:
            raise TranscendSysError(f"cannot verify active zone {name} against any saved member")
        return None
    uuid = identities.pop()
    if not live["present"]:
        stop_unfinished_arrays(list(verified), lambda part: _is_slice_of(part, name, uuid))
        restore = [f"--backup-file={backup}"] if backup else []
        # With a reshape to continue, mdadm forks its monitor: it runs detached so that it outlives this process.
        log = os.path.splitext(backup)[0] + ".log" if backup else None
        run_cmd(["mdadm", "--assemble", "--run", f"--uuid={uuid}", *restore, path, *verified], check=False, log_path=log)
        run_cmd(SETTLE_UDEV)
        live = read_md_state(path)
        if not live["present"] and start and dirty.start(zone, path, uuid, verified, start):
            live = read_md_state(path)
        if not live["present"]:
            return None
    device = live["real_dev"]
    if _md_identity("--detail", device, name) != uuid:
        raise TranscendSysError(f"{device} has the name {name}, but is another array or unreadable. Stop that array, then run assemble again")
    members = active_members(device, strict=True)
    if not members or not members.issubset(verified):
        raise TranscendSysError(f"unverified active members in {name}")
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
        run_cmd(["btrfs", "device", "scan", *devices])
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
