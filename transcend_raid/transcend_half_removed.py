"""Mount a pool whose filesystem was losing an array when the power failed.

`btrfs device remove` moves every block off the array first. At the end the kernel wipes the array's superblock, and only then
commits that the array is gone (measured on Linux 7.0). When the power fails in between, the filesystem still counts a device
that nobody can recognise any more, and it cannot be mounted. A power cut while an array is being added can leave the same
picture: some superblocks count the new array, and its own was not written yet.

Nothing is lost, because nothing lies on that array. The kernel proves it: with the option `degraded` it mounts a filesystem
for writing only when every chunk is complete on the devices that are there, and a pool keeps each chunk on one device. So the
pool is mounted that way once, the lost device is taken out of the filesystem, and the pool is mounted again as always. The
pending command then finds its array out of the filesystem, as after any interruption, and goes on."""
import os
from pathlib import Path
import re

from transcend_assemble import MountFailed, _mounted_fsid
from transcend_sys import TranscendSysError, operation_timeout_seconds, run_cmd

MOUNTS = Path("/proc/self/mountinfo")
NOTE = ("the power failed while an emptied array was leaving the filesystem or a new one was joining it. The filesystem still "
        "counted that array and has forgotten it now; nothing is lost. Run the interrupted command again")


def in_transit(state, steps):
    """The zones whose array a pending command may be taking out of the filesystem or putting into it. A conversion does that
    under the journal of a zone rebuild. One that opens new zones afterwards has no zone of its own in the saved state: it
    counts as None, so that every saved zone must have its array. `steps` are the half-done widenings and zone openings of a
    pending add or replace, by zone; a widening that grows its array in place leaves it in the filesystem."""
    journals = [state.get(key) or {} for key in ("pending_remove", "pending_reprotect", "pending_relayout")]
    journals.append((state.get("pending_reclaim") or {}).get("fallback") or {})
    return ({journal["zone_idx"] for journal in journals if "zone_idx" in journal}
            | {idx for idx, step in steps.items() if (step.get("widen") or {}).get("path") != "grow"})


def _lost(mountpoint):
    """How many devices the mounted filesystem counts that are not there. Btrfs is asked, because the kernel's list in sysfs
    keeps a lost device after its removal."""
    listing = run_cmd(["btrfs", "filesystem", "show", mountpoint]).stdout
    total = re.findall(r"^\s*Total devices\s+(\d+)\b", listing, re.MULTILINE)
    if len(total) != 1:
        raise TranscendSysError(f"cannot count the devices of the filesystem at {mountpoint}")
    rows = re.findall(r"^\s*devid\s.*$", listing, re.MULTILINE)  # a lost one has the path "<missing disk> MISSING", or no row
    return int(total[0]) - sum(not row.rstrip().endswith("MISSING") for row in rows)


def _mounted_degraded(mountpoint):
    """Whether the pool is mounted with the option `degraded`, as a run that was killed between the steps of mount leaves it."""
    target = os.path.realpath(mountpoint)
    for line in MOUNTS.read_text(encoding="utf-8").splitlines():
        place, filesystem = line.split(" - ", 1)
        where = re.sub(r"\\([0-7]{3})", lambda code: chr(int(code[1], 8)), place.split()[4])
        if where == target and filesystem.split()[0] == "btrfs":
            return "degraded" in filesystem.split()[-1].split(",")
    return False


def _mount_degraded(state, mountpoint, devices):
    """Whether the kernel mounts the pool for writing without the devices that are away."""
    run_cmd(["btrfs", "device", "scan", *devices])
    run_cmd(["mount", "-t", "btrfs", "-o", "degraded", devices[0], mountpoint], check=False, timeout=operation_timeout_seconds())
    return _mounted_fsid(mountpoint) == state["btrfs_uuid"]


def _take_out(mountpoint, notes):
    """Take the one lost device out of the filesystem, which is mounted with `degraded`, and unmount it."""
    try:
        if _lost(mountpoint) == 1:
            run_cmd(["btrfs", "device", "remove", "missing", mountpoint], timeout=operation_timeout_seconds())
            notes.append(NOTE)
        lost = _lost(mountpoint)
        if lost:
            raise TranscendSysError(f"the filesystem at {mountpoint} counts {lost} device(s) that are not there; an interrupted "
                                    "command leaves one at most")
    finally:
        # A pool that is in use already stays mounted.
        run_cmd(["umount", mountpoint], check=False, timeout=operation_timeout_seconds())


def mount(plain, state, mountpoint, devices, idle, steps, notes):
    """plain() mounts the pool as always and returns the filesystem's UUID. `idle` are the zones without a usable array."""
    # Every zone that no pending command is moving must have its array: then only an emptied one can be lost.
    moving = in_transit(state, steps)
    may_finish = bool(moving and idle <= moving and devices and state.get("btrfs_uuid"))
    try:
        fsid = plain()
        if not may_finish or not _mounted_degraded(mountpoint):
            return fsid
    except MountFailed:
        if not may_finish or not _mount_degraded(state, mountpoint, devices):
            raise
    # Mounted with `degraded`: just now, or by an earlier run that was killed in _take_out.
    _take_out(mountpoint, notes)
    return plain()
