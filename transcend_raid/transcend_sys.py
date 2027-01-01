#!/usr/bin/env python3
"""Low-level Linux storage and safety-gate helpers for TranscendRAID.

All write/destructive operations enforce explicit device validation:
- Never touch zvols (/dev/zd*), md arrays (/dev/md*) or device-mapper nodes
  (/dev/dm-*), nor any disk that is mounted, holds a filesystem or RAID
  signature (unless --force-wipe), or is held open exclusively elsewhere.
- In --loop-only test mode, accept ONLY /dev/loop[0-9]+ backed by files under
  /var/tmp/transcend- or /tmp/transcend-, and pool names prefixed with trtest.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import time
from typing import Any, Callable, Collection
from uuid import UUID, uuid4

from transcend_math import MAX_PARTITIONS

PROTECTED_DEV_RE = re.compile(
    r"^/dev/(zd\d+|md\d+|dm-\d+)(p?\d+)?$"
)
LOOP_DEV_RE = re.compile(r"^/dev/loop\d+$")
POOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
LONGEST_NEW_NAME = 24  # <pool>_d99999_p128 has to fit into the label of a partition (36 characters), and <pool>_z99999 into what mdadm keeps of an array's name (31)
SLICE_LABEL = re.compile(r"[a-z][a-z0-9_-]{1,31}_d[0-9]{1,6}_p[0-9]{1,3}")  # what this program calls a partition
ALLOWED_LOOP_BACKING_PREFIXES = ("/var/tmp/transcend-", "/tmp/transcend-")
CMD_TIMEOUT_SEC = 120
DEFAULT_OPERATION_TIMEOUT_SEC = 7 * 24 * 60 * 60
# subprocess pipe polling on Linux accepts a signed 32-bit millisecond timeout.
MAX_OPERATION_TIMEOUT_SEC = (2**31 - 1) // 1000
MD_SYSFS = Path("/sys/block")
DISK_NAMES = Path("/dev/disk/by-id")
CLASS_SYSFS = Path("/sys/class/block")
MD_KERNEL_NAME = re.compile(r"md[0-9]+")
# A new array is found through its members, not through the /dev/md name udev makes. Each bound is fixed.
MD_POLL_S = 0.25
MD_FIND_POLLS = 40  # 10 s for the kernel to show the array that holds the members
MD_LINK_POLLS = 40  # 10 s for udev to make /dev/md/<name> before the tool makes it
MD_WAKE_POLLS = 40  # 10 s for md to begin the work that it held back
MD_BEGIN_S = 10.0  # the same for work that md has just been given
MD_SYSFS_GRACE_S = 10.0  # a missing md sysfs node counts as "not yet" for this long, once
BTRFS_SYSFS = Path("/sys/fs/btrfs")
# A busy udev can spend tens of seconds on one md event, and a large pool queues many of them at boot. The wait ends
# as soon as the queue is empty.
SETTLE_S = 90
SETTLE_UDEV = ["udevadm", "settle", f"--timeout={SETTLE_S}"]
# Present only while systemd is the init system (sd_booted(3)); absent in a chroot or a build container.
SYSTEMD_RUN_DIR = "/run/systemd/system"
NAMES_ADVICE = "Run assemble: it gives an array its name, or says what is in the way"
# What status says under a zone whose array has failed, and every command that would change the pool.
FAILURE = ("too many of its members have dropped out, and md takes no more data for it. Restart the machine with all drives attached, and run assemble if the "
           "pool is not started by then. Do not wipe any of these drives before that")

# What status says of an unfinished operation while a command holds the pool's lock, and (None) when the lock cannot be read.
LOCK_NOTES = {True: "A pool operation holds the lock. Check status when it finishes.",
              None: "Cannot read the pool lock. Check for an active operation before you go on."}


class TranscendSysError(RuntimeError):
    """Raised when a system command or device safety check fails."""


def operation_timeout_seconds() -> int:
    """Read the per-operation deadline for disk-speed evacuations and MD rebuilds."""
    raw = os.environ.get("TRANSCENDRAID_OPERATION_TIMEOUT_SEC", str(DEFAULT_OPERATION_TIMEOUT_SEC))
    try:
        seconds = int(raw)
    except ValueError as exc:
        raise TranscendSysError("TRANSCENDRAID_OPERATION_TIMEOUT_SEC must be an integer") from exc
    if not 1 <= seconds <= MAX_OPERATION_TIMEOUT_SEC:
        raise TranscendSysError(f"TRANSCENDRAID_OPERATION_TIMEOUT_SEC must be 1..{MAX_OPERATION_TIMEOUT_SEC}")
    return seconds


def run_cmd(
    argv: list[str],
    *,
    input_text: str | None = None,
    timeout: int = CMD_TIMEOUT_SEC,
    check: bool = True,
    log_path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command with explicit argument list (no shell) and bounded timeout. With `log_path` the command runs in
    its own session with its output in that file, so that a helper it forks (mdadm's reshape monitor) does not die
    with this process: a monitor that dies mid-reshape leaves part of the array suspended."""
    assert isinstance(argv, list) and len(argv) > 0, "argv must be non-empty"
    try:
        if log_path is not None:
            proc = _run_detached(argv, log_path, timeout)
        else:
            proc = subprocess.run(
                argv,
                input=input_text,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise TranscendSysError(
            f"timed out after {timeout}s: {' '.join(argv)}; inspect live storage state before retrying"
        ) from exc
    if check and proc.returncode != 0:
        raise TranscendSysError(
            f"command failed (rc={proc.returncode}): {' '.join(argv)}\n"
            f"stderr: {proc.stderr.strip()}"
        )
    return proc


def _run_detached(argv: list[str], log_path: str, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run argv in a new session with stdin closed and stdout and stderr in log_path; return its exit status and the
    end of its output."""
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, text=True,
                              timeout=timeout, check=False, start_new_session=True)
    with open(log_path, "r", encoding="utf-8", errors="replace") as log:
        output = log.read()[-4000:]
    return subprocess.CompletedProcess(argv, proc.returncode, output, output)


def block_size_bytes(device: str) -> int:
    """The size of a block device in bytes, from sysfs."""
    path = MD_SYSFS / os.path.basename(os.path.realpath(device)) / "size"
    try:
        return int(path.read_text()) * 512
    except (OSError, ValueError) as exc:
        raise TranscendSysError(f"cannot read the size of {device}: {exc}") from exc


def _roster(md: Path, inactive: bool) -> set[str]:
    """The kernel names of an array's members when it is inactive, or with inactive=False when it runs; else none. A member whose disk is
    gone leaves a link that leads nowhere."""
    try:
        if ((md / "md" / "array_state").read_text().strip() == "inactive") != inactive:
            return set()
        return {link.name for link in (md / "slaves").iterdir() if link.exists()}
    except OSError:
        return set()


def _arrays_holding(parts: list[str], inactive: bool) -> list[str]:
    wanted = {os.path.basename(os.path.realpath(p)) for p in parts}
    return ["/dev/" + md.name for md in sorted(MD_SYSFS.glob("md*")) if _roster(md, inactive) & wanted]


def inactive_arrays_holding(parts: list[str]) -> list[str]:
    """md devices that are assembled but inactive with one of these partitions as a member. udev leaves an array it
    cannot start (one in the middle of a reshape) that way, without its /dev/md name, so it is found by its members."""
    return _arrays_holding(parts, inactive=True)


def running_arrays_holding(parts: list[str]) -> list[str]:
    """md devices that run with one of these partitions as a member. When an array of an earlier pool has a zone's name,
    udev gives the zone's own array another one, so it too is found by its members."""
    return _arrays_holding(parts, inactive=False)


def running_members(device: str) -> list[str]:
    """The members of an md array that runs. None for one that does not, and for a path that leads to no array."""
    return sorted("/dev/" + name for name in _roster(MD_SYSFS / os.path.basename(os.path.realpath(device)), inactive=False))


def stop_leftovers(parts: list[str], beside: Collection[str] = (), running: bool = False) -> None:
    """Stop the inactive arrays that hold these partitions, before an array is created on them. A power cut while a
    zone's slices were being cleared can leave too few of them to start the old array. udev then keeps it assembled but
    inactive, without its /dev/md name, and nothing can be created on what it holds. An array that holds any other
    partition as well, except those named by `beside`, is not this zone's leftover, and the command stops. A disk that is
    gone can still be listed there: it does not count. With `running`, those that run are stopped as well."""
    wanted = {os.path.basename(os.path.realpath(p)) for p in (*parts, *beside)}
    for device in [*inactive_arrays_holding(parts), *(running_arrays_holding(parts) if running else ())]:
        held = os.listdir(MD_SYSFS / os.path.basename(device) / "slaves")
        others = {name for name in held if os.path.exists(f"/dev/{name}")} - wanted
        if others:
            raise TranscendSysError(f"the array {device} holds partitions of this zone and also "
                                    f"{', '.join(sorted(others))}; inspect and stop it before retrying")
        stop_md_zone(device)


def stop_unused_arrays(parts: list[str]) -> list[str]:
    """Stop the arrays that hold these partitions, whether or not they run. mdadm does not stop one that is in use; those are returned."""
    kept = []
    for device in [*inactive_arrays_holding(parts), *running_arrays_holding(parts)]:
        try:
            stop_md_zone(device)
        except TranscendSysError:
            kept.append(device)
    return kept


def stop_unfinished_arrays(parts: list[str], belongs: Callable[[str], bool]) -> None:
    """Stop the inactive arrays that hold these partitions, if belongs() says so of every partition in them. At boot udev
    puts each slice into its array and waits for those that are missing. An array whose drive died while the host was off
    stays inactive, and mdadm cannot use the slices it holds. Stopping it writes nothing. A disk that was unplugged since
    leaves a link that leads nowhere, and does not count."""
    for device in inactive_arrays_holding(parts):
        try:
            members = sorted(link.name for link in (MD_SYSFS / os.path.basename(device) / "slaves").iterdir() if link.exists())
        except FileNotFoundError:
            continue  # it is gone, and with it the hold
        if members and all(belongs(f"/dev/{name}") for name in members):
            stop_md_zone(device)


def takes_no_write(error: TranscendSysError, way_on: str) -> TranscendSysError:
    """The error for a slice that could not be cleared. Its drive can still be read, so the command ends there each time, and md knows nothing of it, because no array has the slice."""
    return TranscendSysError(f"{error}. Its drive may have failed: see the kernel log. If this happens again, unplug that drive and {way_on}. {NOT_TOO_MANY}")


def compare_again(real_md: str, places: list[int]) -> list[str]:
    """Have md make the members of this array equal in these places of its bitmap. It begins with the next write to the array. What to tell the user when that
    does not work."""
    runs: list[list[int]] = []
    for place in places:
        if runs and place == runs[-1][1] + 1:
            runs[-1][1] = place
        else:
            runs.append([place, place])
    md = MD_SYSFS / os.path.basename(real_md) / "md"
    try:
        for at in range(0, len(runs), 100):  # the kernel takes a page of text at a time
            (md / "bitmap_set_bits").write_text(" ".join(f"{first}-{last}" for first, last in runs[at:at + 100]), encoding="utf-8")
    except OSError as error:
        return [f"the members of {real_md} can differ since the last power failure, and md could not be told where ({error.strerror}). Have it make them equal "
                f"everywhere: echo repair > {md}/sync_action"]
    return []


def release_stale_suspend(real_md: str) -> bool:
    """Clear a suspended window that outlived its reshape. mdadm's reshape monitor suspends I/O to the critical section
    and clears that when it ends; if the monitor died first, I/O there waits forever. Once the reshape has finished, no
    region needs it, so the window is cleared the way mdadm clears it. True when something was cleared."""
    md = MD_SYSFS / os.path.basename(os.path.realpath(real_md)) / "md"
    if not md.is_dir():
        return False
    try:
        low, high = int((md / "suspend_lo").read_text()), int((md / "suspend_hi").read_text())
        finished = ((md / "reshape_position").read_text().strip() == "none"
                    and (md / "sync_action").read_text().strip() == "idle")
        if high <= low or not finished:
            return False
        for name, value in (("suspend_lo", str(2**63 - 1)), ("suspend_hi", "0"), ("suspend_lo", "0")):
            (md / name).write_text(value)
        cleared = int((md / "suspend_hi").read_text()) <= int((md / "suspend_lo").read_text())
    except (OSError, ValueError) as exc:
        raise TranscendSysError(f"cannot release the suspended window of {real_md}: {exc}") from exc
    if not cleared:
        raise TranscendSysError(f"{real_md} still has a suspended window after the reshape")
    return True


def with_damage_hint(argv: list[str], sign: str, timeout: int) -> None:
    """Run a command that reads the pool's data. When its error has the sign of a block that Btrfs cannot read and has no
    second copy of, say how to find and settle the damage."""
    try:
        run_cmd(argv, timeout=timeout)
    except TranscendSysError as error:
        if sign not in str(error):
            raise
        raise TranscendSysError(f"{error}; Btrfs found damaged data that it has no second copy of. Run scrub: the kernel log then "
                                "names damaged files (dmesg, lines with 'checksum error' and a path). Restore or delete them and run "
                                "scrub again until it finds nothing, because the log can leave files out") from error


def evacuate_btrfs_device(device: str, mountpoint: str) -> None:
    """Run synchronous data evacuation under the configured disk-operation deadline."""
    with_damage_hint(["btrfs", "device", "remove", device, mountpoint], "Input/output error", operation_timeout_seconds())


def validate_pool_name(pool: str, loop_only: bool) -> str:
    """Validate pool identifier and enforce trtest prefix under --loop-only."""
    if not POOL_NAME_RE.fullmatch(pool):
        raise TranscendSysError(f"invalid pool name: {pool!r}")
    if loop_only and not pool.startswith("trtest"):
        raise TranscendSysError(
            f"--loop-only requires pool name starting with 'trtest', got {pool!r}"
        )
    return pool


def _read_mounts() -> set[str]:
    """Return canonical realpaths of all currently mounted block sources."""
    mounted: set[str] = set()
    with open("/proc/mounts", "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if parts and parts[0].startswith("/dev/"):
                mounted.add(os.path.realpath(parts[0]))
    return mounted


def mounted_at(path: str) -> str | None:
    """What is mounted at this path: the device, or the name that the filesystem has instead of one. None when nothing is."""
    target, found = os.path.realpath(path), None
    with open("/proc/mounts", "r", encoding="utf-8", errors="surrogateescape") as table:
        for line in table:
            # The kernel shows a space in a name as a backslash and 040.
            source, place = (re.sub(r"\\([0-7]{3})", lambda code: chr(int(code[1], 8)), field) for field in line.split()[:2])
            if os.path.realpath(place) == target:
                found = os.path.realpath(source) if source.startswith("/") else source  # the last one hides those before it
    return found


def _loop_backing_file(dev_path: str) -> str:
    """Return backing file path for a loop device via losetup --output BACK-FILE."""
    proc = run_cmd(["losetup", "--output", "BACK-FILE", "--noheadings", dev_path], check=False)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _probe_lsblk(dev_path: str) -> dict[str, Any]:
    """Query lsblk JSON metadata for a single block device."""
    proc = run_cmd(
        ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,PARTLABEL", dev_path],
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise TranscendSysError(f"lsblk failed for {dev_path}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    devs = data.get("blockdevices", [])
    if not devs:
        raise TranscendSysError(f"lsblk returned no blockdevice for {dev_path}")
    return devs[0]


def _contents(path: str, node: dict[str, Any]) -> str | None:
    """What is on a disk or a partition. lsblk has it from udev. But udev names nothing when it has found two kinds, such as a file system on a partition that
    was in a ZFS pool once, or when the disk did not answer it. So wipefs reads the disk itself. A partition table alone counts as nothing, as each
    partition is looked at itself."""
    if node.get("fstype"):
        return str(node["fstype"])
    ends = _ends(path)  # first of all: after that, wipefs reads from the disk as well
    rows = json.loads(run_cmd(["wipefs", "--no-act", "--json", "--output", "TYPE,USAGE", path]).stdout)["signatures"] or []
    found = ", ".join(sorted({row["type"] for row in rows if row["usage"] != "partition-table"}))
    if found or rows and node.get("children"):
        return found or None
    return (_hidden_partitions(path) if rows else None) or _nameless(node, ends, bool(rows))


def _ends(path: str) -> tuple[bytes, bytes]:
    """The first and the last MiB of a disk or a partition, read from the disk: while a program keeps it open, Linux can go on showing what was there before."""
    try:
        with open(path, "rb") as disk:
            os.posix_fadvise(disk.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            first = disk.read(1024 * 1024)
            disk.seek(max(0, disk.seek(0, os.SEEK_END) - 1024 * 1024))
            return first, disk.read(1024 * 1024)
    except OSError as error:
        raise TranscendSysError(f"cannot read {path}: {error}") from error


def _nameless(node: dict[str, Any], ends: tuple[bytes, bytes], table: bool) -> str | None:
    """Data that wipefs knows no name for, such as an encrypted disk without a header. Where nothing is, each sector has the same byte all over. What a pool has
    left in a slice that it gave back is no data. There mdadm has filled the sector of the superblock, 4 KiB from the start, with zeros."""
    if SLICE_LABEL.fullmatch(node.get("partlabel") or "") and not any(ends[0][4096:4608]):
        return None
    first, last = (ends[0][24 * 1024:], ends[1][:-20 * 1024]) if table else ends  # a GPT takes up to 24 KiB at the start, and 20 at the end
    sectors = [data[at:at + 512] for data in (first, last) for at in range(0, len(data), 512)]
    return None if all(sector.count(sector[0]) == len(sector) for sector in sectors) else "data of an unknown kind"


def _hidden_partitions(path: str) -> str | None:
    """There is a partition table, but Linux shows no partition. Does the table list any? A disk from a USB case can have been used with sectors of another size,
    and a disk of which only the first sector was overwritten still has its files."""
    table = run_cmd(["sfdisk", "--json", path], check=False)
    if table.returncode != 0:
        return "a partition table that sfdisk cannot read"
    return "partitions that Linux does not show" if (json.loads(table.stdout).get("partitiontable") or {}).get("partitions") else None


def _check_target_tree(info: dict[str, Any], mounted: set[str], allow_wipe_signatures: bool,
                       released: Collection[str] = (), left: Collection[str] = ()) -> None:
    """Allow offline signatures with force, but reject any mounted node or active holder. `released` names arrays that
    transcend_old_arrays is about to stop; they are no holders, but a mount or a holder of theirs still counts. `left` names
    arrays that go on without this disk: what is on them does not matter."""
    stack = [info]
    for _ in range(256):
        node = stack.pop()
        path = os.path.realpath(node["path"])
        if path in mounted or node.get("mountpoint"):
            raise TranscendSysError(f"refusing mounted target or descendant: {path}")
        if node is not info and node.get("type") != "part" and path not in released:
            hint = f"; if nothing needs that array, stop it with `mdadm --stop {path}` and try again"
            raise TranscendSysError(f"refusing target with active holder: {path}" + (hint if path.startswith("/dev/md") else ""))
        found = None if allow_wipe_signatures else _contents(path, node)
        if found:
            raise TranscendSysError(f"{path} carries signature {found!r}; pass --force-wipe if intended")
        stack.extend(child for child in node.get("children") or [] if os.path.realpath(child["path"]) not in left)
        if not stack:
            return
    raise TranscendSysError("device hierarchy exceeded 256 nodes")


def validate_target_device(
    dev_path: str,
    *,
    loop_only: bool,
    allow_wipe_signatures: bool = False,
) -> tuple[str, int, str]:
    """Validate target block device and return (realpath, size_bytes, serial)."""
    real, info = _whole_target(dev_path, loop_only)
    _check_target_tree(info, _read_mounts(), allow_wipe_signatures)
    # The kernel can see claimants absent from this mount namespace or lsblk snapshot.
    try:
        fd = os.open(real, os.O_RDONLY | os.O_EXCL)
    except OSError as exc:
        raise TranscendSysError(f"cannot claim {real} exclusively for validation: {exc}") from exc
    os.close(fd)
    return _target_identity(real, info)


def lasting_name(disk: str) -> str:
    """A name that still leads to this disk after a restart, for a command that is run later: /dev/sdb can be another disk by then. The node itself when udev
    has given it no such name."""
    return min((str(link) for link in DISK_NAMES.glob("*") if os.path.realpath(link) == disk), default=disk)


def validate_enrolled_target(dev_path: str, *, loop_only: bool) -> tuple[str, int, str]:
    """Device checks for a disk that already carries this pool's partitions, whose members may be active in its
    arrays. The caller proves the disk is the one it partitioned before using it."""
    real, info = _whole_target(dev_path, loop_only)
    return _target_identity(real, info)


def _target_identity(real: str, info: dict[str, Any]) -> tuple[str, int, str]:
    size_bytes = int(info.get("size") or 0)
    assert size_bytes > 0, f"zero-size block device: {real}"
    serial = str(info.get("serial") or os.path.basename(real))
    return real, size_bytes, serial


def _whole_target(dev_path: str, loop_only: bool) -> tuple[str, dict[str, Any]]:
    """A whole disk or loop device that is not a protected system device. Returns (realpath, lsblk record)."""
    real = os.path.realpath(dev_path)
    if not os.path.exists(real):
        raise TranscendSysError(f"device does not exist: {real}")
    st = os.stat(real)
    if not stat.S_ISBLK(st.st_mode):
        raise TranscendSysError(f"not a block device: {real}")
    if PROTECTED_DEV_RE.match(real):
        raise TranscendSysError(f"refusing protected system device: {real}")
    if loop_only:
        if not LOOP_DEV_RE.fullmatch(real):
            raise TranscendSysError(f"--loop-only refuses non-loop device: {real}")
        backing = _loop_backing_file(real)
        if not any(backing.startswith(pfx) for pfx in ALLOWED_LOOP_BACKING_PREFIXES):
            raise TranscendSysError(
                f"--loop-only refuses loop backing outside {ALLOWED_LOOP_BACKING_PREFIXES}: {backing!r}"
            )
    info = _probe_lsblk(real)
    if str(info.get("type") or "") not in ("disk", "loop"):
        raise TranscendSysError(f"device must be whole disk or loop, got {info.get('type')!r}: {real}")
    return real, info


def part_path(dev_path: str, part_num: int) -> str:
    """Return kernel partition node path for whole disk or loop device."""
    assert part_num >= 1, "partition number must be >= 1"
    base = os.path.basename(dev_path)
    if base[-1].isdigit():
        return f"{dev_path}p{part_num}"
    return f"{dev_path}{part_num}"


OTHER_NAMES = "disks were unplugged meanwhile, and have got other names. Run the command again. If it names a new disk, use the name that the disk has now"


def write_gpt_partitions(
    dev_path: str,
    slices: list[tuple[int, int]],
    *,
    label_prefix: str,
    seen: tuple[int, str],
    partuuids: list[str] | None = None,
) -> list[str]:
    """Write fresh GPT partition table from (start_byte, span_byte) list via sfdisk. seen is the size and the serial number that the disk had when it was checked:
    another disk can have got its name since."""
    assert len(slices) > 0, "at least one partition slice required"
    if len(slices) > MAX_PARTITIONS:
        # sfdisk would write the first MAX_PARTITIONS, print "All partitions used." and exit 0.
        raise TranscendSysError(f"{dev_path} would need {len(slices)} partitions; its GPT holds {MAX_PARTITIONS}")
    if partuuids is not None and len(partuuids) != len(slices):
        raise ValueError("partition identity count differs from requested GPT layout")
    lines = ["label: gpt", "unit: sectors"]
    paths: list[str] = []
    for idx, (start_b, span_b) in enumerate(slices, start=1):
        assert start_b % 512 == 0 and span_b % 512 == 0, "sector alignment required"
        start_s = start_b // 512
        size_s = span_b // 512
        guid = f", uuid={partuuids[idx - 1]}" if partuuids is not None else ""
        lines.append(
            f"start={start_s}, size={size_s}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name=\"{label_prefix}_p{idx}\"{guid}"
        )
        paths.append(part_path(dev_path, idx))
    script = "\n".join(lines) + "\n"
    if _target_identity(dev_path, _probe_lsblk(dev_path))[1:] != seen:
        raise TranscendSysError(f"{dev_path} is another disk now than when the command began: {OTHER_NAMES}")
    run_cmd(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", dev_path], input_text=script)
    run_cmd(["partprobe", dev_path], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    for p in paths:
        if not os.path.exists(p):
            raise TranscendSysError(f"expected partition node missing after sfdisk: {p}")
    return paths


def append_gpt_partition(
    dev_path: str,
    part_num: int,
    start_byte: int,
    span_byte: int,
    *,
    part_name: str,
    partuuid: str | None = None,
) -> str:
    """Append a single GPT partition into unallocated tail space without touching active parts. An old slice may have begun
    at the same place. Its md superblock is wiped before the partition exists: udev would put the partition into the old array,
    and an array that holds it keeps it from the new one."""
    assert start_byte % 512 == 0 and span_byte % 512 == 0, "sector alignment required"
    start_s = start_byte // 512
    size_s = span_byte // 512
    guid = f", uuid={partuuid}" if partuuid is not None else ""
    line = f"start={start_s}, size={size_s}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name=\"{part_name}\"{guid}\n"
    run_cmd(["sfdisk", "--append", "--no-reread", "--wipe-partitions", "always", dev_path], input_text=line)
    run_cmd(["partx", "-u", dev_path], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    p = part_path(dev_path, part_num)
    if not os.path.exists(p):
        raise TranscendSysError(f"appended partition node missing: {p}")
    return p


def gpt_partuuids(dev_path: str) -> dict[str, str]:
    """Partition GUIDs by partition node, read from the on-disk table itself. While another partition of the disk
    is open, sfdisk cannot make the kernel reread the table, so a run stopped right after sfdisk can leave the kernel
    (and lsblk, which reads it) showing the previous table."""
    assert dev_path, "dev_path required"
    table = json.loads(run_cmd(["sfdisk", "--json", dev_path]).stdout).get("partitiontable") or {}
    rows = table.get("partitions") or []
    if any(not row.get("node") for row in rows):
        raise TranscendSysError(f"partition table of {dev_path} lists a partition without a node")
    return {row["node"]: str(row.get("uuid") or "").lower() for row in rows}


# The kernel will not drop a partition that is open, and udev opens every partition of a disk whose table was just
# written. So udev is left to finish before each try, and the removal is tried this many times.
KERNEL_DROP_TRIES = 5
KERNEL_DROP_PAUSE_S = 0.2


def remove_kernel_partition(dev_path: str, part_num: int) -> None:
    """Make the kernel drop a partition number that the on-disk table no longer has. `partx -u` adds or updates the
    numbers the table has but keeps one it lost, so the number is removed on its own. `partx -d` exits 0 whether or
    not the kernel still had it; the node's absence afterwards is what is checked. A partition that udev still holds
    open is not dropped, so each try waits for udev first and a later try follows a short pause."""
    assert dev_path and int(part_num) >= 1, "valid dev_path and part_num required"
    node = part_path(dev_path, int(part_num))
    for attempt in range(KERNEL_DROP_TRIES):
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
        run_cmd(["partx", "-d", "--nr", str(int(part_num)), dev_path], check=False)
        run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
        if not os.path.exists(node):
            break
        time.sleep(KERNEL_DROP_PAUSE_S * (attempt + 1))
    if os.path.exists(node):
        raise TranscendSysError(f"the kernel still shows {node}, which the partition table no longer has")


def delete_gpt_partition(dev_path: str, part_num: int) -> None:
    """Delete an unmounted, inactive GPT partition cleanly without touching sibling partitions, from the on-disk
    table and then from the kernel's view. A partition that an array or a mount holds is refused before the table
    changes."""
    assert dev_path and int(part_num) >= 1, "valid dev_path and part_num required"
    node = part_path(dev_path, int(part_num))
    if os.path.exists(node):
        try:
            os.close(os.open(node, os.O_RDONLY | os.O_EXCL))
        except OSError as exc:
            raise TranscendSysError(f"{node} is in use ({exc.strerror}); its partition is not deleted") from exc
    run_cmd(["sfdisk", "--delete", dev_path, str(int(part_num))])
    remove_kernel_partition(dev_path, part_num)


def md_dev_path(pool: str, zone_idx: int) -> str:
    """Return canonical /dev/md/<pool>_z<idx> path."""
    return f"/dev/md/{pool}_z{zone_idx}"


def same_name(shown: str, name: str) -> bool:
    """Whether an array for which mdadm shows this MD_NAME has this name. In front of a colon is the name of a host. mdadm 4.4 keeps only 31 characters of a
    name. The pools of earlier versions could have longer ones, and they have to start all the same."""
    return shown.rsplit(":", 1)[-1] in (name, name[:31])


def new_md_uuid() -> str:
    """A fresh MD UUID in mdadm's own spelling, four groups of eight hex digits."""
    raw = uuid4().hex
    return ":".join(raw[i:i + 8] for i in range(0, 32, 8))


def _md_uuid_hex(value: str) -> str:
    """The 32 hex digits of an MD UUID, whatever separators mdadm or a caller used."""
    digits = re.sub(r"[^0-9a-f]", "", (value or "").lower())
    if len(digits) != 32:
        raise TranscendSysError(f"invalid MD UUID {value!r}")
    return digits


def _member_names(parts: list[str]) -> set[str]:
    """The kernel names of the member partitions, which must be distinct."""
    names = [os.path.basename(os.path.realpath(part)) for part in parts]
    if len(set(names)) != len(names):
        raise TranscendSysError(f"duplicate md members: {parts}")
    return set(names)


def _holder_of(members: set[str]) -> str | None:
    """The one md device that holds every member and whose slaves are exactly the members, else None."""
    holders: set[str] = set()
    for name in sorted(members):
        found = {entry.name for entry in (CLASS_SYSFS / name / "holders").iterdir()}
        if len(found) != 1:
            return None
        holders |= found
    md = holders.pop() if len(holders) == 1 else ""
    if not MD_KERNEL_NAME.fullmatch(md):
        return None
    return md if {entry.name for entry in (MD_SYSFS / md / "slaves").iterdir()} == members else None


def _block_rdev(path: str) -> int | None:
    """The device number of a block node, or None when the path is not one."""
    info = os.stat(path)
    return info.st_rdev if stat.S_ISBLK(info.st_mode) else None


def _checked_node(md: str) -> str:
    """/dev/<md>, which must be the block device the kernel names <md>."""
    node = "/dev/" + md
    major, minor = (MD_SYSFS / md / "dev").read_text().strip().split(":")
    if _block_rdev(node) != os.makedev(int(major), int(minor)):
        raise TranscendSysError(f"{node} is not the kernel's {md}")
    return node


def _detail_uuid(node: str) -> str | None:
    """The MD UUID mdadm reports for a running array, or None while it cannot report one yet."""
    reply = run_cmd(["mdadm", "--detail", "--export", node], check=False)
    if reply.returncode:
        return None  # not ready yet: the caller polls within a fixed bound and never takes this as identity
    found = [line[len("MD_UUID="):] for line in reply.stdout.splitlines() if line.startswith("MD_UUID=")]
    if len(found) != 1:
        raise TranscendSysError(f"mdadm reported no single MD UUID for {node}")
    return _md_uuid_hex(found[0])


def _created_array(members: set[str], uuid_hex: str) -> str:
    """The node of the array that holds exactly the members and carries the UUID it was created with. A sysfs or
    device entry the kernel has not made yet is "not yet"; the poll is bounded."""
    started = time.monotonic()
    last = "no array holds the members"
    for _ in range(MD_FIND_POLLS):
        try:
            md = _holder_of(members)
            if md:
                node = _checked_node(md)
                found = _detail_uuid(node)
                if found == uuid_hex:
                    return node
                if found:
                    raise TranscendSysError(f"{node} holds the new members but carries MD UUID {found}")
                last = f"{node} does not report its UUID yet"
        except FileNotFoundError as error:
            last = str(error)
        time.sleep(MD_POLL_S)
    raise TranscendSysError(f"the array created on {sorted(members)} did not appear within "
                            f"{time.monotonic() - started:.0f}s ({MD_FIND_POLLS} looks): {last}")


def _name_state(md_path: str, node: str) -> str:
    """What md_path is now: missing; ours (a link that resolves to node); stale (a dangling link); or a conflict
    (anything else). Only a link counts: the tool finds a zone's kernel device by resolving its name."""
    try:
        info = os.lstat(md_path)
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISLNK(info.st_mode):
        return "conflict"
    try:
        target = _block_rdev(md_path)
    except FileNotFoundError:
        return "stale"
    return "ours" if target is not None and target == _block_rdev(node) else "conflict"


def bind_md_name(md_path: str, node: str) -> None:
    """Make md_path resolve to node. udev normally makes the link; when it has not within a fixed bound, the tool
    makes it. Nothing that exists is replaced: a dangling link or a name for another device stops the command.
    Every decision is taken on the name as it is after the last wait."""
    state = _name_state(md_path, node)
    for _ in range(MD_LINK_POLLS):
        if state not in ("missing", "stale"):
            break
        time.sleep(MD_POLL_S)
        state = _name_state(md_path, node)
    if state == "ours":
        return
    if state == "conflict":
        raise TranscendSysError(f"{md_path} exists and is not a link to {node}; it is not replaced")
    if state == "stale":
        raise TranscendSysError(f"{md_path} is a dangling link that udev did not replace; it is not replaced")
    os.makedirs(os.path.dirname(md_path), exist_ok=True)
    try:
        os.symlink(node, md_path)
    except FileExistsError:
        pass  # udev made it meanwhile; what it made is checked below
    if _name_state(md_path, node) != "ours":
        raise TranscendSysError(f"{md_path} could not be bound to {node}")


def _create_argv(md_path: str, level: str, parts: list[str], use_bitmap: bool, md_uuid: str) -> list[str]:
    """The mdadm --create command for a zone array."""
    lvl_num = {"raid1": "1", "raid5": "5", "raid6": "6"}[level]
    argv = ["mdadm", "--create", md_path, "--run", "--quiet", f"--level={lvl_num}", f"--raid-devices={len(parts)}",
            "--metadata=1.2", "--homehost=any", f"--uuid={md_uuid}"]
    if level in ("raid5", "raid6"):
        argv.append("--chunk=512")
    if use_bitmap:
        argv.append("--bitmap=internal")
    return argv + list(parts)


NOT_TOO_MANY = "Do not unplug it if more drives would be out then than the pool can lose (see status): copy the files to another place instead"
A_DISK_FAILED = ("A disk may have failed: see the kernel log. Run the command again, with another disk if it is the new one. If it is a drive that the pool has already, and this "
                 "happens again, unplug that drive first. " + NOT_TOO_MANY)


def create_md_zone(
    md_path: str,
    level: str,
    parts: list[str],
    *,
    use_bitmap: bool = True,
    members_cleared: bool = False,
    md_uuid: str | None = None,
) -> str:
    """Create a clean mdadm zone array and return its /dev/mdN kernel device. The array is found through its members
    and the UUID it was created with, and only then is its /dev/md name checked or made: a busy udev can make the
    name late, and the name is not the array's identity. Building it takes hours, and a disk can fail meanwhile. An
    array that lacks one does not have the redundancy that it was made for, so it is not used."""
    assert level in ("raid1", "raid5", "raid6"), f"unsupported level {level}"
    assert len(parts) >= 2, "mdadm zone requires >= 2 member partitions"
    members = _member_names(parts)
    md_uuid = md_uuid or new_md_uuid()
    uuid_hex = _md_uuid_hex(md_uuid)
    if held := running_arrays_holding(parts):
        # mdadm refuses then, but only after --zero-superblock --force has cleared the slices under that array (measured).
        raise TranscendSysError(f"cannot create {md_path}: {', '.join(held)} runs with one of {', '.join(parts)}")
    if not members_cleared:
        for p in parts:
            run_cmd(["mdadm", "--zero-superblock", "--force", p], check=False)
    try:
        run_cmd(_create_argv(md_path, level, parts, use_bitmap, md_uuid))
    except TranscendSysError as error:
        if "Failed to write metadata" not in str(error):
            raise
        raise TranscendSysError(f"{error}. {A_DISK_FAILED}") from error
    # Best effort only: the array is found through its members below, whether or not udev has caught up.
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    real_md = _created_array(members, uuid_hex)
    bind_md_name(md_path, real_md)
    wait_md_idle(real_md)
    there = members_in_service(real_md) or set()
    if lacking := [part for part in parts if os.path.basename(os.path.realpath(part)) not in there]:
        done = f"md built {real_md} without {', '.join(lacking)}" if there else f"md could not build {real_md}"
        raise TranscendSysError(f"{done}. {A_DISK_FAILED}")
    return real_md


def _md_work_left(md: Path) -> bool:
    """Whether md has something to do in an array: parity to compute, a member to build, that is one with a slot that is neither in sync nor faulty, or a spare that
    has a place to go to. It takes the place of a member that is missing, and by itself also that of one that is to be replaced."""
    if (md / "resync_start").read_text().strip() != "none":
        return True
    spares, places = 0, int((md / "degraded").read_text())
    for member in sorted(md.glob("dev-*")):
        flags, slot = set((member / "state").read_text().strip().split(",")), (member / "slot").read_text().strip()
        if not flags & {"in_sync", "faulty"} and slot != "none":
            return True
        spares += slot == "none" and "spare" in flags
        places += {"in_sync", "want_replacement"} <= flags
    return bool(spares and places)


def _rests(md: Path) -> bool:
    """Whether an array that says "idle" has nothing to do either. md also says that for a moment before it begins with a slice that it was given: a replace tried to
    begin the exchange that md had just begun by itself (seen on a machine)."""
    try:
        return not _md_work_left(md)
    except OSError:
        return False  # a member has just left the array


def wake_array(device: str) -> None:
    """Let md begin the work that it holds back. Debian sets start_ro=1 for md: an assembled array stays read-only until the
    first write (array_state read-auto), and no resync or rebuild begins before. A zone may not be written to for days."""
    device = os.path.realpath(device)
    md = MD_SYSFS / os.path.basename(device) / "md"
    try:
        if (md / "array_state").read_text().strip() != "read-auto":
            return
        run_cmd(["mdadm", "--readwrite", device], check=False)
        for _ in range(MD_WAKE_POLLS):
            if (md / "sync_action").read_text().strip() != "idle" or not _md_work_left(md):
                return
            time.sleep(MD_POLL_S)
    except OSError:
        return  # it is gone, or its sysfs node is not complete yet: whoever uses the array finds out


def wait_md_idle(real_md: str, max_polls: int | None = None) -> None:
    """Wait for an idle array with no pending reshape; retain explicit short poll limits for callers. A sysfs node the kernel has not made yet counts as "not
    yet" for MD_SYSFS_GRACE_S from the first time it is missing, never longer. An array that has something to do gets MD_BEGIN_S to begin with it. md can leave
    a spare alone when it could not fill it. An array that fails in the middle of a reshape goes on with it only when it is assembled again, so nothing is left
    to wait for. md goes on saying "reshape" then (seen on Debian 13 with Linux 6.12)."""
    md_name = os.path.basename(os.path.realpath(real_md))
    md = MD_SYSFS / md_name / "md"
    wake_array(real_md)
    timeout = operation_timeout_seconds() if max_polls is None else max_polls * 0.5
    deadline = time.monotonic() + timeout
    interval, last = 0.5, "unknown"
    missing_until = begins_until = 0.0
    # Bounded by the shortest sleep, so that the elapsed-time deadline, not the count, ends the wait.
    for _ in range(int(timeout / MD_POLL_S) + 1):
        soon = False
        try:
            last = (md / "sync_action").read_text().strip()
            position = (md / "reshape_position").read_text().strip() if last in ("idle", "reshape", "frozen") else "none"
            if position != "none" and has_failed(real_md):
                raise TranscendSysError(f"{real_md} has failed: {FAILURE}")
            if last != "idle":
                begins_until = 0.0
            elif position != "none":
                last = f"idle with reshape_position={position}"
            else:
                soon, begins_until = True, begins_until or time.monotonic() + MD_BEGIN_S
                if _rests(md) or time.monotonic() >= begins_until:
                    return
        except FileNotFoundError as exc:
            soon, missing_until = True, missing_until or time.monotonic() + MD_SYSFS_GRACE_S
            if time.monotonic() >= missing_until:
                raise TranscendSysError(f"cannot verify {md_name} recovery state: {exc}") from exc
            last = f"{exc.filename} is missing"
        except OSError as exc:
            raise TranscendSysError(f"cannot verify {md_name} recovery state: {exc}") from exc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(MD_POLL_S if soon else interval, remaining))
        if max_polls is None and not soon:
            interval = min(30, interval * 2)
    raise TranscendSysError(f"{md_name} did not finish recovery within {timeout:g}s (last state: {last})")


def zone_link_snapshot(md_path: str, real_md: str):
    """Identify the current symlink and whether this tool created its absolute target."""
    try:
        before = os.lstat(md_path)
        manual = stat.S_ISLNK(before.st_mode) and os.readlink(md_path) == real_md
        return before, manual
    except FileNotFoundError:
        return None, False


def remove_stopped_zone_link(md_path: str, snapshot) -> None:
    """Remove the original manual or dangling link while preserving a replacement link."""
    before, manual = snapshot
    try:
        after = os.lstat(md_path)
        same_link = before and os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
        if stat.S_ISLNK(after.st_mode) and same_link and (manual or not os.path.exists(md_path)):
            os.unlink(md_path)
    except FileNotFoundError:
        pass


def cancel_late_start(device: str) -> None:
    """When a disk is plugged in, udev gives each old array that lacks members, but has enough of them to run, a timer that
    starts it half a minute later or more. If the array has been stopped by then, that start fails and leaves a failed unit. So
    the timer of an array that was never started is stopped before the array is."""
    name = os.path.basename(os.path.realpath(device))
    try:
        never_started = (MD_SYSFS / name / "md" / "array_state").read_text().strip() == "inactive"
    except OSError:
        return  # there is no such array
    if never_started and os.path.isdir(SYSTEMD_RUN_DIR):
        # Not checked: most arrays have no such timer.
        run_cmd(["systemctl", "stop", f"mdadm-last-resort@{name}.timer"], check=False)


def stop_md_zone(md_path: str) -> None:
    """Stop an mdadm array cleanly and wait for udev settle."""
    real_md = os.path.realpath(md_path)
    snapshot = zone_link_snapshot(md_path, real_md)
    if os.path.exists(real_md):
        cancel_late_start(real_md)
        run_cmd(["mdadm", "--stop", real_md])
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    remove_stopped_zone_link(md_path, snapshot)


def md_member_role(real_md: str, part: str) -> str | None:
    """The role of a partition in an md array from sysfs: in_sync, spare (also while rebuilding), replacement or
    faulty. None when the array does not list the partition."""
    kname = os.path.basename(os.path.realpath(part))
    path = f"/sys/block/{os.path.basename(real_md)}/md/dev-{kname}/state"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            flags = set(fh.readline().strip().split(","))  # one read: with a second one, the end of a longer new state can follow the old one
    except FileNotFoundError:
        return None
    if "faulty" in flags:
        return "faulty"
    if "in_sync" in flags:
        return "in_sync"
    return "replacement" if "replacement" in flags else "spare"


def member_words(member: Path) -> set[str]:
    """What md says of a member of an array, from the member's directory in sysfs. Nothing when it is gone."""
    try:
        with open(member / "state", "r", encoding="utf-8") as fh:
            return set(fh.readline().strip().split(","))  # one read, as in md_member_role
    except OSError:
        return set()


def members_in_service(device: str) -> set[str] | None:
    """The kernel names of the members that have the data of an array. None when the array does not run."""
    md = MD_SYSFS / os.path.basename(os.path.realpath(device)) / "md"
    try:
        state = (md / "array_state").read_text().strip()
    except OSError:
        return None
    if state in ("clear", "inactive"):
        return None
    if state == "broken":  # more members are gone than the array can do without. md never puts out the last one of a mirror
        return set()
    # md goes on listing a disk that is gone until it has to write to it.
    return {member.name.removeprefix("dev-") for member in md.glob("dev-*")
            if member_words(member) & {"in_sync", "faulty"} == {"in_sync"} and (member / "block" / "dev").exists()}


def members_needed(level: str, width: int) -> int:
    """How many members an array needs to have all its data."""
    return {"raid1": 1, "raid5": width - 1, "raid6": width - 2}.get(level, width)


def _too_few(device: str, there: set[str]) -> bool:
    """Whether these members are too few for an array that runs. No when it is gone, or the kernel has not made all its nodes yet."""
    md = MD_SYSFS / os.path.basename(os.path.realpath(device)) / "md"
    try:
        level, width = (md / "level").read_text().strip(), int((md / "raid_disks").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return False
    return len(there) < members_needed(level, width)


def has_failed(device: str) -> bool:
    """Whether an array that runs has lost more members than it can do without. md takes no more data for it then."""
    there = members_in_service(device)
    return there is not None and _too_few(device, there)


def needs_member(device: str, part: str) -> bool:
    """Whether an array that runs would have too few members without this one."""
    there, name = members_in_service(device) or set(), os.path.basename(os.path.realpath(part))
    return name in there and _too_few(device, there - {name})


def lives_without(device: str, losses: list[set[str]]) -> list[bool]:
    """For each of these sets of partitions, by their kernel names: whether an array keeps all its data when they are lost. An array that does not run has none now."""
    there = members_in_service(device)
    return [there is not None and not _too_few(device, there - lost) for lost in losses]


def read_md_state(md_path: str) -> dict[str, Any]:
    """Read live state of an md device from sysfs and mdadm --detail."""
    real_md = os.path.realpath(md_path)
    md_name = os.path.basename(real_md)
    sys_dir = f"/sys/block/{md_name}/md"
    if not os.path.exists(sys_dir):
        return {"present": False, "real_dev": real_md, "degraded": -1, "raid_disks": 0, "level": ""}
    try:
        with open(f"{sys_dir}/degraded", "r", encoding="utf-8") as fh:
            degraded = int(fh.read().strip())
        with open(f"{sys_dir}/raid_disks", "r", encoding="utf-8") as fh:
            # While a reshape runs md reports "<new> (<old>)"; the array is being reshaped to the new count.
            words = fh.read().split()
        raid_disks = int(words[0]) if words else 0
        with open(f"{sys_dir}/level", "r", encoding="utf-8") as fh:
            level = fh.read().strip()
        with open(f"{sys_dir}/sync_action", "r", encoding="utf-8") as fh:
            sync_action = fh.read().strip()
    except FileNotFoundError as error:
        raise TranscendSysError(f"MD state for {md_path} is incomplete or changed during inspection; retry") from error
    return {
        "present": True,
        "real_dev": real_md,
        "degraded": degraded,
        "raid_disks": raid_disks,
        "level": level,
        "sync_action": sync_action,
    }


# BTRFS_IOC_SPACE_INFO returns one 24-byte record per block-group type/profile, plus reserve.
BTRFS_IOC_SPACE_INFO = 0xC0109414
BTRFS_GROUP_DATA, BTRFS_GROUP_SYSTEM, BTRFS_GROUP_METADATA = 1, 2, 4
BTRFS_GROUP_DUP, BTRFS_GLOBAL_RESERVE = 1 << 5, 1 << 49


def _btrfs_space_rows(fd: int) -> list[tuple[int, int, int]]:
    header = bytearray(16)
    fcntl.ioctl(fd, BTRFS_IOC_SPACE_INFO, header)
    count = struct.unpack_from("=Q", header, 8)[0]
    if not 0 < count <= 128:
        raise TranscendSysError("invalid Btrfs space-info record count")
    buf = bytearray(16 + count * 24)
    struct.pack_into("=Q", buf, 0, count)
    fcntl.ioctl(fd, BTRFS_IOC_SPACE_INFO, buf)
    if struct.unpack_from("=Q", buf, 8)[0] != count:
        raise TranscendSysError("Btrfs space profiles changed during accounting; retry")
    return list(struct.iter_unpack("=QQQ", memoryview(buf)[16:]))


def _single_data_usage(rows: list[tuple[int, int, int]], size: int) -> dict[str, int] | None:
    """Calculate raw usage for the single-data filesystem created on the pool's MD zones."""
    data_free = allocated = used = 0
    seen = set()
    for flags, total, occupied in rows:
        if occupied > total or flags in seen:
            raise TranscendSysError("invalid or repeated Btrfs space accounting record")
        seen.add(flags)
        if flags == BTRFS_GLOBAL_RESERVE:
            continue
        kind = flags & ~BTRFS_GROUP_DUP
        if flags == BTRFS_GROUP_DATA:
            data_free += total - occupied
        elif kind not in (BTRFS_GROUP_METADATA, BTRFS_GROUP_SYSTEM):
            return None
        copies = 2 if flags & BTRFS_GROUP_DUP else 1
        allocated += copies * total
        used += copies * occupied
    if size <= 0 or allocated > size or not seen.difference({BTRFS_GLOBAL_RESERVE}):
        raise TranscendSysError("Btrfs allocation disagrees with the mounted filesystem capacity")
    unallocated = size - allocated
    # btrfs-progs excludes unallocated space below 16 MiB from its estimate.
    estimated = data_free + (unallocated if unallocated >= 16 << 20 else 0)
    return {"used_bytes": used, "free_est_bytes": estimated, "device_size_bytes": size}


def btrfs_usage(mountpoint: str) -> dict[str, int]:
    """Measure managed pools through the mount; retain upstream accounting for custom profiles."""
    try:
        fd = os.open(mountpoint, os.O_RDONLY | os.O_DIRECTORY)
        try:
            before = os.fstatvfs(fd)
            rows = _btrfs_space_rows(fd)
            after = os.fstatvfs(fd)
            size = after.f_blocks * after.f_frsize
            if size != before.f_blocks * before.f_frsize:
                raise TranscendSysError("mounted Btrfs capacity changed during accounting; retry")
            usage = _single_data_usage(rows, size)
        finally:
            os.close(fd)
    except OSError as exc:
        raise TranscendSysError("cannot obtain mounted Btrfs space usage") from exc
    if usage is not None:
        return usage
    proc = run_cmd(["btrfs", "filesystem", "usage", "-b", mountpoint])
    used = 0
    free_est = 0
    dev_size = 0
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s.startswith("Used:"):
            used = int(s.split()[1])
        elif s.startswith("Free (estimated):"):
            free_est = int(s.split()[2])
        elif s.startswith("Device size:"):
            dev_size = int(s.split()[2])
    return {"device_size_bytes": dev_size, "used_bytes": used, "free_est_bytes": free_est}


class DoubtfulDisksError(TranscendSysError):
    """Two disks claim the same place in a pool, or one of its disks lacks what was written to the others: a person has to detach one. Or disks have changed their
    names while the pool was started. The pool's arrays are stopped then."""


class AmbiguousLabelError(DoubtfulDisksError):
    """More than one partition carries a label that has to name one."""


PARTUUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def guids_on_record(state: dict[str, Any]) -> frozenset[str]:
    """Every PARTUUID in a pool's saved state, in lower case: those of its partitions, and those that an unfinished operation has planned. Such
    an operation may have made a partition again under its old number and label, and then only the plan has its new PARTUUID."""
    return frozenset(PARTUUID.findall(json.dumps(state, default=str).lower()))


def own_label(state: dict[str, Any], drive_id: str, part_num: int) -> tuple[str, frozenset[str] | None]:
    """What partlabel_path needs to find one of the pool's own partitions: its label, and the PARTUUIDs on record. None in place of these for a
    partition that was saved without one, as the first version of the tool did: then the label has to do."""
    saved = [part for drive in state["drives"] if drive["drive_id"] == drive_id
             for part in drive.get("partitions", []) if part.get("part_num") == part_num]
    known = all(part.get("partuuid") for part in saved)
    return f"{state['pool']}_{drive_id}_p{part_num}", (guids_on_record(state) or None) if known else None


def is_strange(found: str | None, own: Collection[str] | None) -> bool:
    """Whether a partition that has the label of one of the pool's own, and this PARTUUID, is another pool's. The drives of every pool are
    counted from d0, so a disk of an earlier pool with the same name has the same labels, and so has one of such a pool on another
    machine. A PARTUUID that is not reported proves nothing."""
    return bool(found and own is not None and found.lower() not in own)


def partlabel_path(label: str, own: Collection[str] | None = None) -> str | None:
    """Resolve the kernel device node of the one partition that carries this GPT PARTLABEL; None when none does. With the PARTUUIDs that
    the pool has on record (own, from own_label), a partition with another one is passed over. A copied disk carries the labels and
    the PARTUUIDs of its original, and udev's link names whichever came last. So two partitions that are left are an error, and so is an
    inventory that cannot be read: neither means absent, and a caller that leaves absent members out must not leave these out."""
    assert label and "/" not in label, "PARTLABEL must be non-empty single component"
    by_label = f"/dev/disk/by-partlabel/{label}"
    if os.path.exists(by_label):
        found = {os.path.realpath(by_label)}
    else:
        proc = run_cmd(["blkid", "-t", f"PARTLABEL={label}", "-o", "device"], check=False)
        found = {os.path.realpath(dev.strip()) for dev in proc.stdout.splitlines() if proc.returncode == 0 and os.path.exists(dev.strip())}
    if found:
        listing = run_cmd(["lsblk", "--json", "--list", "--paths", "--output", "PATH,PARTLABEL,PARTUUID"]).stdout
        try:
            guids = {os.path.realpath(row["path"]): row.get("partuuid") for row in json.loads(listing)["blockdevices"] if row.get("partlabel") == label}
        except (KeyError, TypeError, ValueError) as error:
            raise TranscendSysError(f"cannot check that only one partition is labeled {label}: {error!r}") from error
        found = {path for path in found.union(guids) if not is_strange(guids.get(path), own)}
    if len(found) > 1:
        raise AmbiguousLabelError(f"{len(found)} partitions are labeled {label}: {', '.join(sorted(found))}; detach the copy")
    return found.pop() if found else None


# Linux UAPI linux/btrfs.h: FS_INFO is 1 KiB, DEV_INFO is 4 KiB with a final 1 KiB path.
BTRFS_IOC_FS_INFO = 0x8400941F
BTRFS_IOC_DEV_INFO = 0xD000941E


def _btrfs_ioctl_member(fd: int, devid: int, path: str) -> bytes:
    """Match a mounted devid to a present block node and its on-disk Btrfs device UUID."""
    data = bytearray(4096)
    struct.pack_into("=Q", data, 0, devid)
    fcntl.ioctl(fd, BTRFS_IOC_DEV_INFO, data)
    kernel_name = os.fsdecode(bytes(data[3072:]).split(b"\0", 1)[0])
    member_uuid = bytes(data[8:24])
    if struct.unpack_from("=Q", data)[0] != devid or not os.path.isabs(kernel_name) or not any(member_uuid):
        raise TranscendSysError("Btrfs device roster contains a missing or unidentified registered device")
    expected, reported = os.stat(kernel_name), os.stat(path)
    if not stat.S_ISBLK(expected.st_mode) or not stat.S_ISBLK(reported.st_mode) or expected.st_rdev != reported.st_rdev:
        raise TranscendSysError("Btrfs device roster disagrees with the kernel's registered block device")
    result = run_cmd(["blkid", "-p", "-s", "UUID_SUB", "-o", "value", path], check=True)
    if result.stdout.strip().lower() != str(UUID(bytes=member_uuid)):
        raise TranscendSysError("Btrfs device roster disagrees with the on-disk device UUID")
    return member_uuid


def _confirm_removed_btrfs_ids(fd: int, ids: set[int]) -> None:
    """A missing sysfs entry may linger after device removal; the mounted filesystem must disown it."""
    for devid in ids:
        data = bytearray(4096)
        struct.pack_into("=Q", data, 0, devid)
        try:
            fcntl.ioctl(fd, BTRFS_IOC_DEV_INFO, data)
        except OSError as exc:
            if exc.errno == errno.ENODEV:
                continue
            raise
        raise TranscendSysError("Btrfs device is still registered despite the incomplete displayed roster")


def _btrfs_ioctl_roster(mountpoint: str, fsid: str, devices: list[tuple[int, str]], removed: set[int] | None = None) -> None:
    """Verify complete membership with the mounted kernel and each displayed block device."""
    fd = os.open(mountpoint, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = bytearray(1024)
        fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, info)
        max_id, count = struct.unpack_from("=QQ", info)
        if bytes(info[16:32]) != UUID(fsid).bytes or count != len(devices) or max_id != max(i for i, _ in devices):
            raise TranscendSysError("Btrfs device roster differs from the kernel's registered filesystem or devices")
        members = {_btrfs_ioctl_member(fd, devid, path) for devid, path in devices}
        if len(members) != len(devices):
            raise TranscendSysError("Btrfs device roster repeats an on-disk device UUID")
        if removed:
            _confirm_removed_btrfs_ids(fd, removed)
        current = bytearray(1024)
        fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, current)
        if current[:32] != info[:32]:
            raise TranscendSysError("Btrfs device roster changed during verification")
    finally:
        os.close(fd)


def _complete_btrfs_roster(mountpoint: str, output: str, devices: list[tuple[int, str]]) -> None:
    """Compare the display's declared count and IDs with the mounted kernel filesystem."""
    totals = re.findall(r"^\s*Total devices (\d+) FS bytes used\b", output, re.MULTILINE)
    fsids = re.findall(r"^Label:.*\buuid:\s*([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\s*$",
                       output, re.MULTILINE)
    if len(fsids) != 1 or len(totals) != 1 or int(totals[0]) != len(devices):
        raise TranscendSysError("incomplete or ambiguous Btrfs device roster")
    verify_btrfs_kernel_roster(mountpoint, fsids[0], devices)


def _attached_btrfs_nodes(root: Path, devices: list[tuple[int, str]]) -> tuple[str, ...] | None:
    """Match each displayed block device to the live filesystem links when sysfs exposes them."""
    try:
        nodes = list((root / "devices").iterdir())
    except FileNotFoundError:
        return None
    try:
        links = [(node / "dev").read_text().strip() for node in nodes]
        expected = []
        for _, path in devices:
            node = os.stat(path)
            if not stat.S_ISBLK(node.st_mode):
                raise TranscendSysError("Btrfs filesystem has a missing registered block device")
            expected.append(f"{os.major(node.st_rdev)}:{os.minor(node.st_rdev)}")
    except OSError as exc:
        raise TranscendSysError("Btrfs filesystem has a missing registered device or unverifiable live links") from exc
    if len(set(expected)) != len(devices) or len(links) != len(devices) or set(links) != set(expected):
        raise TranscendSysError("Btrfs filesystem has a missing registered device or inconsistent live block links")
    return tuple(expected)


def _undisplayed_btrfs_devids(root: Path, displayed: set[int]) -> set[int]:
    """Only enumerate entry names. An individual devinfo object can outlive the device."""
    try:
        names = [entry.name for entry in (root / "devinfo").iterdir()]
    except FileNotFoundError:
        return set()
    if any(not re.fullmatch(r"[1-9][0-9]{0,19}", name) for name in names):
        raise TranscendSysError("Btrfs sysfs contains an unidentified device ID")
    known = {int(name) for name in names}
    if not displayed.issubset(known) or any(number >= 1 << 64 for number in known):
        raise TranscendSysError("Btrfs device roster differs from the kernel's registered device IDs")
    return known - displayed


def verify_btrfs_kernel_roster(mountpoint: str, fsid: str, devices: list[tuple[int, str]]) -> None:
    """Prove each registered member against the mounted filesystem and its actual block device."""
    ids = {devid for devid, _ in devices}
    if not ids or len(ids) != len(devices) or len({path for _, path in devices}) != len(devices):
        raise TranscendSysError("empty or ambiguous Btrfs device roster")
    root = BTRFS_SYSFS / fsid.lower()
    try:
        extra = _undisplayed_btrfs_devids(root, ids)
        before = _attached_btrfs_nodes(root, devices)
        _btrfs_ioctl_roster(mountpoint, fsid, devices, extra)
        if _attached_btrfs_nodes(root, devices) != before:
            raise TranscendSysError("Btrfs live block devices changed during registration verification")
    except OSError as exc:
        raise TranscendSysError("cannot verify the kernel's registered Btrfs devices") from exc


def btrfs_device_list(mountpoint: str, *, strict: bool = False) -> list[tuple[int, str]]:
    """List visible devices; strict callers require proof that every registered device is present."""
    assert mountpoint, "mountpoint must be non-empty"
    proc = run_cmd(["btrfs", "filesystem", "show", mountpoint], check=strict)
    if proc.returncode != 0:
        return []
    out: list[tuple[int, str]] = []
    for line in proc.stdout.splitlines():
        row = line.strip()
        if re.match(r"^devid\b", row):
            m = re.fullmatch(r"devid\s+([1-9][0-9]*)\s+size\s+\S+\s+used\s+\S+\s+path\s+(/.+)", row)
            if m:
                out.append((int(m.group(1)), os.path.realpath(m.group(2))))
            elif strict:
                raise TranscendSysError("missing or unrecognized Btrfs device entry")
    if strict:
        if re.search(r"^\s*\*+\s*Some devices missing\s*$", proc.stdout + "\n" + (proc.stderr or ""), re.MULTILINE | re.IGNORECASE):
            raise TranscendSysError("Btrfs filesystem reports missing registered devices")
        _complete_btrfs_roster(mountpoint, proc.stdout, out)
    return out


def btrfs_devid(mountpoint: str, dev_path: str) -> int | None:
    """Return btrfs devid matching dev_path, or None if not found."""
    assert dev_path, "dev_path must be non-empty"
    target = os.path.realpath(dev_path)
    for devid, real_p in btrfs_device_list(mountpoint):
        if real_p == target or os.path.basename(real_p) == os.path.basename(target):
            return devid
    return None


def btrfs_device_count(mountpoint: str) -> int:
    """Return number of devices belonging to mounted btrfs filesystem."""
    assert mountpoint, "mountpoint must be non-empty"
    return len(btrfs_device_list(mountpoint))


def btrfs_scrub_summary(mountpoint: str) -> dict[str, Any]:
    """Read structured counters from btrfs scrub status -R."""
    assert mountpoint, "mountpoint must be non-empty"
    proc = run_cmd(["btrfs", "scrub", "status", "-R", mountpoint], check=False)
    stats: dict[str, Any] = {"raw_rc": proc.returncode, "lines": [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]}
    for ln in stats["lines"]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            key = re.sub(r"[^a-z0-9]+", "_", k.strip().lower()).strip("_")
            tok = v.strip().split()[0] if v.strip() else ""
            if tok.isdigit():
                stats[key] = int(tok)
    return stats
