"""Retire signed components that the released-slice fallback durably excluded."""
import errno
import fcntl
import mmap
import os
from pathlib import Path

import transcend_remove_resume as removal
from transcend_sys import AmbiguousLabelError, MD_SYSFS, TranscendSysError, own_label, read_md_state, run_cmd


def _omitted(state, zone, receipt):
    """Resolve both new and legacy journal entries by drive, exact extent and saved PARTUUID."""
    kept = {m["drive_id"] for m in zone["members"] if not m.get("quarantined_slot")}
    roster = receipt["fallback"].get("quarantined")
    located = {}
    for drive in state["drives"]:
        did = drive["drive_id"]
        if did in kept or did not in receipt["parts"] or (receipt.get("post_handoff") and did not in roster):
            continue
        matches = [p for p in drive["partitions"] if p.get("reclaim_failed") and p.get("zone_idx") is None
                   and (p["start_byte"], p["span_bytes"]) == (zone["start_byte"], zone["span_bytes"])]
        if len(matches) > 1 or (roster is not None and [p["part_num"] for p in matches] !=
                                ([roster[did]] if did in roster else [])):
            raise TranscendSysError(f"inconsistent quarantined partition records for {did}")
        if matches:
            located[did] = matches[0]
    if roster is not None and located.keys() != roster.keys():
        raise TranscendSysError("missing recorded quarantine partition")
    return located


def _guid(state, member, receipt):
    if removal._partition_id(state["pool"], member) != receipt["parts"][member["drive_id"]]:
        raise TranscendSysError(f"quarantined partition identity changed at {member['part_path']}")


def current_path(state, drive, part):
    """Where a saved partition is now. The rebind at load looks only for the drives that are still enrolled, so the
    saved paths of a removed or replaced drive are whatever they were when it left: a detached mark, or a node that
    may since have gone to another disk. For such a drive the GPT label decides, and a partition whose label is not
    there, or is on a copy as well, is left alone as absent. _guid still proves the partition's GUID before anything is done with it."""
    if drive.get("status") not in ("removed", "replaced"):
        return part["part_path"]
    try:
        node = removal.partlabel_path(*own_label(state, drive["drive_id"], part["part_num"]))
    except AmbiguousLabelError:
        node = None
    mark = "#detached-" + drive["drive_id"]
    return node or (part["part_path"] if part["part_path"].endswith(mark) else part["part_path"] + mark)


def contested(state, member):
    """More than one saved partition record claims this member's slice: by drive and partition number, by node, or by
    saved GUID. Every record counts, whatever it is eligible for. Two records for one slice do not say which of them is
    right, so nothing may stop its array or clear its signature before they are corrected. Reads the saved state only."""
    path = os.path.realpath(member["part_path"])
    rows = [(drive["drive_id"], part) for drive in state.get("drives", []) for part in drive.get("partitions", [])]
    claims = [part for did, part in rows if (did, part.get("part_num")) == (member["drive_id"], member.get("part_num"))
              or os.path.realpath(part["part_path"]) == path]
    guids = {part.get("partuuid") for part in (member, *claims)} - {None}
    return len(claims) + sum(part.get("partuuid") in guids and not any(part is c for c in claims) for _, part in rows) > 1


def _holders(path):
    try:
        return {entry.name for entry in (Path("/sys/class/block") / os.path.basename(path) / "holders").iterdir()}
    except OSError as exc:
        raise TranscendSysError(f"cannot establish current holders of {path}: {exc}") from exc


def _sync_slots(device, paths, width):
    root = MD_SYSFS / os.path.basename(device) / "md"
    slots = set()
    for path in paths:
        member = root / ("dev-" + os.path.basename(path))
        try:
            flags = set((member / "state").read_text().strip().split(","))
            slot = (member / "slot").read_text().strip()
        except OSError as exc:
            raise TranscendSysError(f"cannot verify surviving slot on {device}: {exc}") from exc
        if "in_sync" in flags and flags.isdisjoint({"faulty", "blocked"}) and slot.isdecimal() and int(slot) < width:
            slots.add(int(slot))
    return slots


def _media_error(error):
    return any(msg in str(error).lower() for msg in ("input/output error", "read-only file system"))


def _can_defer_probe(zone, receipt, path, active_fn, *, require_failed_slot=False):
    """Leave an unreadable partition alone if detached, or already faulty on its original MD."""
    holders = _holders(path)
    if not holders:
        return True
    live = read_md_state(zone["md_path"])
    if (not live["present"] or holders != {os.path.basename(live["real_dev"])} or
            (live["level"], live["raid_disks"]) != (zone["raid_level"], zone["raid_devices"]) or
            removal.array_uuid("--detail", live["real_dev"]) != receipt["md_uuid"]):
        raise TranscendSysError(f"foreign holder on unreadable quarantined partition {path}")
    device = live["real_dev"]
    if path in active_fn(device, strict=True):
        return False
    flags = MD_SYSFS / os.path.basename(device) / "md" / ("dev-" + os.path.basename(path)) / "state"
    try:
        states = set(flags.read_text().strip().split(","))
        if require_failed_slot:
            return "faulty" in states and states.issubset({"faulty", "blocked", "write_error", "writemostly"})
        return "faulty" in states and "in_sync" not in states
    except OSError as exc:
        raise TranscendSysError(f"cannot verify faulty state of unreadable partition {path}: {exc}") from exc


def _signed_quarantine(state, zone, receipt, clean, active_fn):
    known = {}
    for did, part in _omitted(state, zone, receipt).items():
        member = dict(part, drive_id=did)
        if clean:
            # Preserve the evidence across a handoff when a platter is absent or unwritable.
            part["quarantine_cleanup"] = {"md_uuid": receipt["md_uuid"], "parts": dict(receipt["parts"]),
                                          "zone_idx": zone["zone_idx"], "part_num": part["part_num"]}
        if member["part_path"].endswith("#detached-" + did):
            continue
        _guid(state, member, receipt)
        path = os.path.realpath(member["part_path"])
        try:
            signed = removal._member_md(path)
        except TranscendSysError as error:
            if _media_error(error) and _can_defer_probe(zone, receipt, path, active_fn):
                continue
            raise
        if signed is not None and signed != receipt["md_uuid"]:
            raise TranscendSysError(f"foreign signature on quarantined partition {path}")
        if signed:
            known[path] = (member, part)
        elif clean and _durably_blank(state, member, receipt):
            part.pop("quarantine_cleanup", None)
    return known


def _verify_source(state, zone, receipt, live, active_fn, known, *, defer_detached=False):
    device = live["real_dev"]
    width = zone["raid_devices"]
    needed = {"raid1": 1, "raid5": width - 1, "raid6": width - 2}.get(zone["raid_level"], width + 1)
    if (zone["md_path"] != f"/dev/md/{state['pool']}_z{zone['zone_idx']}" or
            (live["level"], live["raid_disks"]) != (zone["raid_level"], width) or
            removal.array_uuid("--detail", device) != receipt["md_uuid"]):
        raise TranscendSysError("cannot verify original array before quarantined-member removal")
    active = active_fn(device, strict=True)
    survivors = set()
    owned = set()
    for member in zone["members"]:
        path = os.path.realpath(member["part_path"])
        if path in active:
            if member["drive_id"] in receipt["parts"]:
                _guid(state, member, receipt)
                survivors.add(path)
            elif not receipt.get("post_handoff") or not removal._partition_id(state["pool"], member):
                raise TranscendSysError(f"unregistered survivor at {path}")
            if removal._member_md(path) != receipt["md_uuid"]:
                raise TranscendSysError(f"foreign survivor of quarantined member at {path}")
            owned.add(path)
    if not active.issubset(owned | known.keys()):
        raise TranscendSysError("unidentified active members during quarantine cleanup")
    if not active or len(_sync_slots(device, survivors, width)) < needed:
        if defer_detached and active and active.issubset(owned):
            return None
        raise TranscendSysError("insufficient verified in-sync survivors to evict quarantined member")
    return active


def _read_md12_header(fd):
    """TranscendRAID creates MD 1.2 components; their magic is at byte 4096."""
    os.fsync(fd)
    try:
        fcntl.ioctl(fd, 0x1261)  # Linux BLKFLSBUF, discard the partition's buffered block cache.
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.ENOTTY, errno.ENOSYS):
            return False
        raise
    with mmap.mmap(-1, 4096) as page:
        try:
            nread = os.preadv(fd, [page], 4096)
        except OSError as exc:
            if exc.errno == errno.ENODATA:
                return False
            raise
        return nread == len(page) and page[:4] == bytes(4)


def _media_header_cleared(state, member, receipt, path):
    """Flush and direct-read the held-open partition. Inability to prove erasure retains the receipt."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW | os.O_DIRECT)
        try:
            _guid(state, member, receipt)
            if not os.path.samestat(os.stat(path), os.fstat(fd)) or _holders(path):
                raise TranscendSysError(f"quarantine partition changed or acquired a holder at {path}")
            return _read_md12_header(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno in (errno.EIO, errno.EREMOTEIO, errno.EROFS, errno.ENXIO, errno.ENODEV,
                         errno.EOPNOTSUPP, errno.EINVAL):
            return False
        raise TranscendSysError(f"cannot verify stable quarantine metadata at {path}: {exc}") from exc


def _durably_blank(state, member, receipt):
    path = os.path.realpath(member["part_path"])
    cleared = _media_header_cleared(state, member, receipt, path)
    _guid(state, member, receipt)
    if _holders(path):
        raise TranscendSysError(f"quarantined partition acquired a holder at {path}")
    try:
        signed = removal._member_md(path)
    except TranscendSysError as error:
        if _media_error(error) or str(error).lower().endswith(": no data available"):
            return False
        raise
    if signed not in (None, receipt["md_uuid"]):
        raise TranscendSysError(f"foreign signature during quarantine readback at {path}")
    return cleared and signed is None


def _defer_zero_failure(path, error):
    # A post-open write failure is actionable with either kernel RO flag; a generic open failure is ambiguous.
    message = error.strip().removeprefix("mdadm: ")
    if message == f"Could not zero superblock on {path}" or _media_error(error):
        return True
    if message != f"Couldn't open {path} for write - not zeroing":
        return False
    ro = run_cmd(["blockdev", "--getro", path], check=False)
    return ro.returncode == 0 and ro.stdout.strip() == "1"


def _clear(state, member, receipt):
    path = os.path.realpath(member["part_path"])
    if contested(state, member):
        return False
    _guid(state, member, receipt)
    if _holders(path):
        raise TranscendSysError(f"quarantined partition still held at {path}")
    signed = removal._member_md(path)
    if signed is not None:
        if signed != receipt["md_uuid"]:
            raise TranscendSysError(f"refusing foreign quarantine cleanup at {path}")
        result = run_cmd(["mdadm", "--zero-superblock", path], check=False)
        if result.returncode and not _defer_zero_failure(path, result.stderr):
            raise TranscendSysError(f"quarantine metadata cleanup failed at {path}: {result.stderr.strip()}")
    return _durably_blank(state, member, receipt)


def quarantine_members(state, zone, receipt, active_fn, *, clean=False, evacuated=False):
    """Recognize only journaled components. Remove them after proving independent data slots."""
    if not receipt.get("fallback"):
        return set()
    known = _signed_quarantine(state, zone, receipt, clean, active_fn)
    if not known:
        return set()
    live = read_md_state(zone["md_path"])
    current = removal.array_uuid("--detail", live["real_dev"]) if live["present"] else None
    original = current == receipt["md_uuid"]
    if current and not original and current != receipt["fallback"].get("recovery_uuid"):
        raise TranscendSysError("foreign live array during quarantine cleanup")
    for path, (member, part) in known.items():
        holders = _holders(path)
        if holders and (not original or holders != {os.path.basename(live["real_dev"])}):
            raise TranscendSysError(f"foreign holder on quarantined partition {path}")
        if original:
            defer = receipt.get("post_handoff") and not holders
            active = _verify_source(state, zone, receipt, live, active_fn, known, defer_detached=defer)
            if active is None:
                continue
            if path in active and not holders:
                raise TranscendSysError(f"inconsistent active holder on {path}")
            if clean and holders:
                if path in active:
                    run_cmd(["mdadm", "--manage", live["real_dev"], "--fail", path])
                run_cmd(["mdadm", "--manage", live["real_dev"], "--remove", path])
                active = _verify_source(state, zone, receipt, live, active_fn, known)
                if path in active:
                    raise TranscendSysError(f"quarantined partition still active at {path}")
        if clean and (original or evacuated) and _clear(state, member, receipt):
            part.pop("quarantine_cleanup", None)
    return set(known)


def replay_quarantine(state, zone, active_fn):
    """Reapply outstanding exclusions after an absent or read-only claimant returns."""
    records = [(d["drive_id"], p, p["quarantine_cleanup"]) for d in state["drives"] for p in d["partitions"]
               if p.get("quarantine_cleanup", {}).get("zone_idx") == zone["zone_idx"]]
    if not records or all(p["part_path"].endswith("#detached-" + did) for did, p, rec in records):
        return
    live = read_md_state(zone["md_path"])
    if not live["present"]:
        return
    current = removal.array_uuid("--detail", live["real_dev"])
    matches = [(did, p, rec) for did, p, rec in records if current == rec["md_uuid"]]
    if matches:
        parts = matches[0][2]["parts"]
        if any(rec["parts"] != parts or p["part_num"] != rec["part_num"] for did, p, rec in matches):
            raise TranscendSysError("conflicting original partition receipts after replacement")
        roster = {did: p["part_num"] for did, p, rec in matches}
        receipt = {"parts": parts, "md_uuid": current, "post_handoff": True, "fallback": {"quarantined": roster}}
        quarantine_members(state, zone, receipt, active_fn, clean=True)
