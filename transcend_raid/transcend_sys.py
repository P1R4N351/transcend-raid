#!/usr/bin/env python3
"""Low-level Linux storage and safety-gate helpers for TranscendRAID.

All write/destructive operations enforce explicit device validation:
- Never touch protected system/production disks (/dev/sd*, /dev/nvme*, /dev/zd*,
  /dev/vd*, /dev/md0, /dev/dm-* when mounted or holding non-pool signatures).
- In --loop-only test mode, accept ONLY /dev/loop[0-9]+ backed by files under
  /var/tmp/transcend- or /tmp/transcend-, and pool names prefixed with trtest.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Any

PROTECTED_DEV_RE = re.compile(
    r"^/dev/(nvme\d+n\d+|zd\d+|vd[a-z]+|md0|dm-\d+)(p?\d+)?$"
)
LOOP_DEV_RE = re.compile(r"^/dev/loop\d+$")
POOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ALLOWED_LOOP_BACKING_PREFIXES = ("/var/tmp/transcend-", "/tmp/transcend-")
CMD_TIMEOUT_SEC = 120
DEFAULT_OPERATION_TIMEOUT_SEC = 7 * 24 * 60 * 60
# subprocess pipe polling on Linux accepts a signed 32-bit millisecond timeout.
MAX_OPERATION_TIMEOUT_SEC = (2**31 - 1) // 1000
MD_SYSFS = Path("/sys/block")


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
) -> subprocess.CompletedProcess[str]:
    """Run a command with explicit argument list (no shell) and bounded timeout."""
    assert isinstance(argv, list) and len(argv) > 0, "argv must be non-empty"
    try:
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


def evacuate_btrfs_device(device: str, mountpoint: str) -> None:
    """Run synchronous data evacuation under the configured disk-operation deadline."""
    run_cmd(["btrfs", "device", "remove", device, mountpoint], timeout=operation_timeout_seconds())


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


def _loop_backing_file(dev_path: str) -> str:
    """Return backing file path for a loop device via losetup --output BACK-FILE."""
    proc = run_cmd(["losetup", "--output", "BACK-FILE", "--noheadings", dev_path], check=False)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _probe_lsblk(dev_path: str) -> dict[str, Any]:
    """Query lsblk JSON metadata for a single block device."""
    proc = run_cmd(
        ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,SERIAL", dev_path],
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise TranscendSysError(f"lsblk failed for {dev_path}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    devs = data.get("blockdevices", [])
    if not devs:
        raise TranscendSysError(f"lsblk returned no blockdevice for {dev_path}")
    return devs[0]


def _check_target_tree(info: dict[str, Any], mounted: set[str], allow_wipe_signatures: bool) -> None:
    """Allow offline signatures with force, but reject any mounted node or active holder."""
    stack = [info]
    for _ in range(256):
        node = stack.pop()
        path = os.path.realpath(node["path"])
        if path in mounted or node.get("mountpoint"):
            raise TranscendSysError(f"refusing mounted target or descendant: {path}")
        if node is not info and node.get("type") != "part":
            raise TranscendSysError(f"refusing target with active holder: {path}")
        if node.get("fstype") and not allow_wipe_signatures:
            raise TranscendSysError(f"{path} carries signature {node['fstype']!r}; pass --force-wipe if intended")
        stack.extend(node.get("children") or [])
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
    model = str(info.get("model") or "")
    if "HUS724040ALA640" in model:
        raise TranscendSysError(f"refusing caan-array member model {model!r} at {real}")
    _check_target_tree(info, _read_mounts(), allow_wipe_signatures)
    # The kernel can see claimants absent from this mount namespace or lsblk snapshot.
    try:
        fd = os.open(real, os.O_RDONLY | os.O_EXCL)
    except OSError as exc:
        raise TranscendSysError(f"cannot claim {real} exclusively for validation: {exc}") from exc
    os.close(fd)
    size_bytes = int(info.get("size") or 0)
    assert size_bytes > 0, f"zero-size block device: {real}"
    serial = str(info.get("serial") or os.path.basename(real))
    return real, size_bytes, serial


def part_path(dev_path: str, part_num: int) -> str:
    """Return kernel partition node path for whole disk or loop device."""
    assert part_num >= 1, "partition number must be >= 1"
    base = os.path.basename(dev_path)
    if base[-1].isdigit():
        return f"{dev_path}p{part_num}"
    return f"{dev_path}{part_num}"


def write_gpt_partitions(
    dev_path: str,
    slices: list[tuple[int, int]],
    *,
    label_prefix: str,
    partuuids: list[str] | None = None,
) -> list[str]:
    """Write fresh GPT partition table from (start_byte, span_byte) list via sfdisk."""
    assert len(slices) > 0, "at least one partition slice required"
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
    """Append a single GPT partition into unallocated tail space without touching active parts."""
    assert start_byte % 512 == 0 and span_byte % 512 == 0, "sector alignment required"
    start_s = start_byte // 512
    size_s = span_byte // 512
    guid = f", uuid={partuuid}" if partuuid is not None else ""
    line = f"start={start_s}, size={size_s}, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name=\"{part_name}\"{guid}\n"
    run_cmd(["sfdisk", "--append", "--no-reread", dev_path], input_text=line)
    run_cmd(["partx", "-u", dev_path], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    p = part_path(dev_path, part_num)
    if not os.path.exists(p):
        raise TranscendSysError(f"appended partition node missing: {p}")
    return p


def delete_gpt_partition(dev_path: str, part_num: int) -> None:
    """Delete an unmounted, inactive GPT partition cleanly without touching sibling partitions."""
    assert dev_path and int(part_num) >= 1, "valid dev_path and part_num required"
    run_cmd(["sfdisk", "--delete", dev_path, str(int(part_num))])
    run_cmd(["partx", "-u", dev_path], check=False)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)


def md_dev_path(pool: str, zone_idx: int) -> str:
    """Return canonical /dev/md/<pool>_z<idx> path."""
    return f"/dev/md/{pool}_z{zone_idx}"


def create_md_zone(
    md_path: str,
    level: str,
    parts: list[str],
    *,
    use_bitmap: bool = True,
    members_cleared: bool = False,
    md_uuid: str | None = None,
) -> str:
    """Create a clean mdadm zone array and return resolved /dev/mdX kernel device."""
    assert level in ("raid1", "raid5", "raid6"), f"unsupported level {level}"
    assert len(parts) >= 2, "mdadm zone requires >= 2 member partitions"
    if not members_cleared:
        for p in parts:
            run_cmd(["mdadm", "--zero-superblock", "--force", p], check=False)
    lvl_num = {"raid1": "1", "raid5": "5", "raid6": "6"}[level]
    argv = [
        "mdadm", "--create", md_path,
        "--run", "--quiet",
        f"--level={lvl_num}",
        f"--raid-devices={len(parts)}",
        "--metadata=1.2",
        "--homehost=any",
    ]
    if md_uuid is not None:
        argv.append(f"--uuid={md_uuid}")
    if level in ("raid5", "raid6"):
        argv.append("--chunk=512")
    if use_bitmap:
        argv.append("--bitmap=internal")
    argv.extend(parts)
    run_cmd(argv)
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    real_md = os.path.realpath(md_path)
    wait_md_idle(real_md)
    return real_md


def wait_md_idle(real_md: str, max_polls: int | None = None) -> None:
    """Wait for an idle array with no pending reshape; retain explicit short poll limits for callers."""
    md_name = os.path.basename(os.path.realpath(real_md))
    md = MD_SYSFS / md_name / "md"
    timeout = operation_timeout_seconds() if max_polls is None else max_polls * 0.5
    deadline = time.monotonic() + timeout
    interval = 0.5
    last = "unknown"
    for _ in range(int(timeout / 0.5) + 1):
        try:
            last = (md / "sync_action").read_text().strip()
            if last == "idle":
                position = (md / "reshape_position").read_text().strip()
                if position == "none":
                    return
                last = f"idle with reshape_position={position}"
        except OSError as exc:
            raise TranscendSysError(f"cannot verify {md_name} recovery state: {exc}") from exc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        if max_polls is None:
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


def stop_md_zone(md_path: str) -> None:
    """Stop an mdadm array cleanly and wait for udev settle."""
    real_md = os.path.realpath(md_path)
    snapshot = zone_link_snapshot(md_path, real_md)
    if os.path.exists(real_md):
        run_cmd(["mdadm", "--stop", real_md])
    run_cmd(["udevadm", "settle", "--timeout=10"], check=False)
    remove_stopped_zone_link(md_path, snapshot)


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
            raid_disks = int(fh.read().strip())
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


def btrfs_usage(mountpoint: str) -> dict[str, int]:
    """Parse btrfs filesystem usage -b into used, free_est, and device_size."""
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


def partlabel_path(label: str) -> str | None:
    """Resolve current kernel device node for a GPT PARTLABEL if present."""
    assert label and "/" not in label, "PARTLABEL must be non-empty single component"
    by_label = f"/dev/disk/by-partlabel/{label}"
    if os.path.exists(by_label):
        return os.path.realpath(by_label)
    proc = run_cmd(["blkid", "-t", f"PARTLABEL={label}", "-o", "device"], check=False)
    dev = proc.stdout.strip().splitlines()[0].strip() if proc.returncode == 0 and proc.stdout.strip() else ""
    return os.path.realpath(dev) if dev and os.path.exists(dev) else None


def btrfs_device_list(mountpoint: str, *, strict: bool = False) -> list[tuple[int, str]]:
    """Return list of (devid, real_device_path) attached to a mounted btrfs filesystem."""
    assert mountpoint, "mountpoint must be non-empty"
    proc = run_cmd(["btrfs", "filesystem", "show", mountpoint], check=strict)
    if proc.returncode != 0:
        return []
    out: list[tuple[int, str]] = []
    for line in proc.stdout.splitlines():
        m = re.search(r"devid\s+(\d+)\s+.*\spath\s+(\S+)", line.strip())
        if m:
            out.append((int(m.group(1)), os.path.realpath(m.group(2))))
    if strict and not out:
        raise TranscendSysError(f"no devices reported for {mountpoint}")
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
