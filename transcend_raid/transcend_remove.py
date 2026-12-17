"""Read-back guards for evacuating an intact md array during planned drive removal."""
import os

from transcend_sys import TranscendSysError, btrfs_devid, read_md_state, run_cmd


def array_uuid(operation, path):
    """Read exactly one md metadata UUID. Failed or ambiguous probes cannot authorize a wipe."""
    reply = run_cmd(["mdadm", operation, "--export", path])
    uuids = [row[8:] for row in reply.stdout.splitlines() if row.startswith("MD_UUID=")]
    if len(uuids) != 1 or not uuids[0]:
        raise TranscendSysError(f"cannot verify md UUID at {path}")
    return uuids[0]


def verify_remove_zone(zone, mountpoint, active_members):
    """Check kernel geometry, in-service membership and registration in the mounted filesystem."""
    path = zone["md_path"]
    live = read_md_state(path)
    if not live["present"] or live["degraded"] != 0 or live["sync_action"] != "idle":
        raise TranscendSysError(f"cannot remove a drive: zone {path} is missing, degraded or syncing")
    minimum = {"raid1": 2, "raid5": 3, "raid6": 4}.get(live["level"])
    width = live["raid_disks"]
    if not minimum or width < minimum or live["level"] != zone["raid_level"] or width != zone["raid_devices"]:
        raise TranscendSysError(f"cannot remove a drive: live geometry differs for {path}")
    parts = {os.path.realpath(member["part_path"]) for member in zone["members"]}
    if len(parts) != width or active_members(path, strict=True) != parts:
        raise TranscendSysError(f"cannot remove a drive: live members differ for {path}")
    if btrfs_devid(mountpoint, live["real_dev"]) is None:
        raise TranscendSysError(f"cannot remove a drive: {path} is not registered at {mountpoint}")
    return array_uuid("--detail", live["real_dev"])
