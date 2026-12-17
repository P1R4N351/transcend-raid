"""Release a parked array only after proving every excluded member belongs to its generation."""
import os
import re
from pathlib import Path

import transcend_quarantine as quarantine
import transcend_retired as retired
from transcend_sys import TranscendSysError, _read_mounts


def claimants(records, device):
    kernel = os.path.basename(device)
    return [(m, r) for m, r in records if os.path.exists(m["part_path"]) and kernel in quarantine._holders(m["part_path"])]


def needs_generation_proof(entries, claim, name):
    """A missing optional map UUID cannot decide a signed component's generation."""
    import transcend_rebuild_alias as alias
    if len(entries) != 1:
        return len(entries) > 1
    member, record = entries[0]
    if not record.get("generations"):
        return False
    mapped = claim[1]
    if mapped:
        return not alias._map_matches_component(mapped, record["md_uuid"])
    return alias._md_identity("--examine", member["part_path"], name) != record["md_uuid"]


def _examined(path, *names):
    """The named fields of a slice's superblock; '' for a field that is missing or given more than once."""
    out = retired.run_cmd(["mdadm", "--examine", path]).stdout
    found = [re.findall(r"^[ \t]*" + name + r"[ \t]*:[ \t]*([^\r\n]+)$", out, re.M) for name in names]
    return [vals[0].strip() if len(vals) == 1 else "" for vals in found]


def layout(path):
    """The level and width that a slice's superblock names, or None."""
    level, width = _examined(path, "Raid Level", "Raid Devices")
    return [level, int(width)] if level and width.isdigit() else None


def _role(path, layout):
    place, level, width = _examined(path, "Device Role", "Raid Level", "Raid Devices")
    role = re.fullmatch(r"Active device (\d+)", place)
    if not role or level != layout[0] or width != str(layout[1]) or int(role[1]) >= layout[1]:
        raise TranscendSysError("excluded array member has an unproved generation geometry or role")
    return int(role[1])


def _cohort(state, zone, entries, claim, roster):
    import transcend_rebuild_alias as alias
    device, mapped = claim
    kernel = os.path.basename(device)
    root = retired.MD_SYSFS / kernel
    paths = {os.path.realpath(m["part_path"]) for m, _ in entries}
    mounts = _read_mounts()
    if (not entries or not re.fullmatch(r"md[0-9]+", kernel) or len(entries) != len(paths)
            or {p.name for p in (root / "slaves").iterdir()} != {os.path.basename(p) for p in paths}
            or (root / "md" / "array_state").read_text().strip() != "inactive"
            or device in mounts or paths.intersection(mounts) or quarantine._holders(device)
            or any(quarantine.contested(state, m) for m, _ in entries)):
        raise TranscendSysError("returning recovery-name holder is not the exact inactive excluded array")
    observed = []
    for member, record in entries:
        path = member["part_path"]
        signed = alias._md_identity("--examine", path, os.path.basename(zone["md_path"]))
        layout = record.get("generations", {}).get(signed)
        if (not layout or quarantine._holders(path) != {kernel} or not alias._map_matches_component(mapped, signed)
                or any(p == device or u == signed for p, u in roster.values())):
            raise TranscendSysError("returning member is foreign, registered or not enrolled in this generation")
        quarantine._guid(state, member, record)
        observed.append((signed, tuple(layout), _role(path, layout), record["parts"][member["drive_id"]]))
    if (len({(uid, geom) for uid, geom, _, _ in observed}) != 1
            or len({slot for _, _, slot, _ in observed}) != len(paths)
            or len({guid for _, _, _, guid in observed}) != len(paths)):
        raise TranscendSysError("returning recovery-name members do not prove one distinct enrolled cohort")
    return observed


def release(state, zone, entries, claim, roster, recheck):
    evidence = _cohort(state, zone, entries, claim, roster)
    recheck()
    if _cohort(state, zone, entries, claim, roster) != evidence:
        raise TranscendSysError("returning-component evidence changed before stop")
    if retired.run_cmd(["mdadm", "--stop", claim[0]], check=False).returncode:
        raise TranscendSysError("kernel refused to release the inactive returning array")
    if any(quarantine._holders(m["part_path"]) for m, _ in entries):
        raise TranscendSysError("excluded returning members remained held after stop")
