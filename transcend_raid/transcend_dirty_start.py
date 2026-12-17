"""Start an array that was being written to when the power failed and that lacks a drive.

md writes the parity of a stripe along with its data. When the power fails in between, the two disagree until md has computed
the parity again from all the data. An array that lacks a member cannot do that, so neither mdadm nor the kernel starts it,
and the pool does not mount. At stake is what the missing member holds in the stripes that were being written: it can only be
computed from parity that may be stale, and it can be old data of any file. Btrfs finds such blocks by their checksums. It
repairs its metadata from the second copy, and reports data.

The headers of the members that are left say whether anything better can be had. Each carries the slots that were in service
when it was last written. A drive that was out of service by then cannot help, so the array is started from the members that
are left. With a drive that was still in service the array starts whole and nothing is lost, so it is waited for: without it
the array is started only when the user says so (assemble --without-missing)."""
import os
import re

from transcend_sys import (TranscendSysError, _created_array, _md_uuid_hex, _member_names, bind_md_name, run_cmd,
                           stop_leftovers)

SPARE = {"raid5": 1, "raid6": 2}  # members that the array can do without; a mirror starts by itself
FIELDS = ("Array UUID", "Raid Level", "Raid Devices", "State", "Events", "Device Role", "Array State")
RESHAPE = re.compile(r"^[ \t]*(?:Reshape pos'n|Delta Devices|New Level|New Layout|New Chunksize)[ \t]*:", re.M)


def _zones(numbers):
    """'zone 3', or 'zones 0, 1 and 3'"""
    words = [str(number) for number in sorted(numbers)]
    return f"zone {words[0]}" if len(words) == 1 else f"zones {', '.join(words[:-1])} and {words[-1]}"


class Start:
    """What assemble may do about such arrays, and what it did: by what they lack, the zones it started (started) and those
    that wait for a drive (waiting, with whether the array would be whole again); by reason, those that it could not use
    (failed); and the zones without an array that the mount can use (idle). The array of a zone in renamed runs under
    another name, because an old array has the zone's. mark saves that a zone needs a scrub."""

    def __init__(self, without_missing, state, mark):
        self.without_missing, self.state, self.mark = without_missing, state, mark
        self.started, self.waiting, self.failed, self.idle, self.renamed = {}, {}, {}, set(), set()

    def warnings(self):
        return [f"{_written(zones)}, and started without {lacked}. Blocks that were being written then may be damaged: run "
                "scrub, which finds them, also in older files" for lacked, zones in sorted(self.started.items())]

    def refusal(self, error, notes):
        """The error of a mount that failed, behind what kept zones from being used and what else there is to say."""
        held = [f"{_written(zones)}. {_advice(lacked, whole)} If that is not possible, run assemble with --without-missing: blocks "
                "that were being written may then be damaged, and scrub finds them"
                for (lacked, whole), zones in sorted(self.waiting.items())]
        held += [f"{_written(zones)} while a member was missing, and cannot be used: {reason}"
                 for reason, zones in sorted(self.failed.items())]
        other = self.idle - {idx for zones in [*self.waiting.values(), *self.failed.values()] for idx in zones}
        held += [f"{_zones(other)} {'has' if len(other) == 1 else 'have'} no usable array"] if other else []
        held += [*self.warnings(), *notes]
        return TranscendSysError("; ".join([*held, str(error)])) if held else error


def _written(zones):
    return f"{_zones(zones)} {'was' if len(zones) == 1 else 'were'} being written to when the power failed"


def _advice(lacked, whole):
    """What to do about the drives that are not there and of which at least one was in service at the power cut. Only an
    array that gets all its members back can compute its parity again."""
    if whole:
        return (f"{lacked} had been in service until then and cannot be found or read now: attach what is missing and run assemble "
                "again, and nothing is lost.")
    return f"Of {lacked}, at least one had been in service until then: attach what you have and run assemble again."


def header(path):
    """What a slice's md header says about its array, or None for a slice that cannot be read or has no slot in it."""
    reply = run_cmd(["mdadm", "--examine", path], check=False)
    if reply.returncode:
        return None
    found = {name: re.findall(r"^[ \t]*" + name + r"[ \t]*:[ \t]*([^\r\n]*)$", reply.stdout, re.M) for name in FIELDS}
    if any(len(values) != 1 for values in found.values()):
        return None
    uuid, level, width, state, events, place, slots = (found[name][0].strip() for name in FIELDS)
    role, slots = re.fullmatch(r"Active device (\d+)", place), re.match(r"[A.R]+(?= |$)", slots)
    if not role or not slots or not width.isdigit() or not events.isdigit():
        return None
    return {"uuid": uuid, "level": level, "width": int(width), "dirty": state.startswith("active"), "events": int(events),
            "role": int(role[1]), "slots": slots[0], "rebuilding": "Recovery Offset" in reply.stdout,
            "reshaping": bool(RESHAPE.search(reply.stdout))}


def survivors(headers):
    """From the headers of an array that md did not start, by slice: the slices to start it from, and of the slots that none
    of them has, whether any was in service at the last write and whether all were. None when md had another reason, the
    headers do not agree, or too many members are missing."""
    newest = max(row["events"] for row in headers.values())
    last = [row for row in headers.values() if row["events"] == newest]
    if len({row["slots"] for row in last}) != 1 or not any(row["dirty"] for row in last):
        return None
    slots = last[0]["slots"]
    # Like md, take a member whose header is one event behind, because the last update did not reach it any more. A
    # member that failed right then is one behind too: the newest headers no longer have it in service.
    fresh = {path: row for path, row in headers.items() if row["events"] >= newest - 1 and slots[row["role"]:row["role"] + 1] == "A"}
    roles, shapes = {row["role"] for row in fresh.values()}, {(row["level"], row["width"]) for row in fresh.values()}
    if len(shapes) != 1 or len(roles) != len(fresh):
        return None
    level, width = shapes.pop()
    if level not in SPARE or len(slots) != width or "R" in slots or any(row["reshaping"] for row in fresh.values()):
        return None
    # A member that md was still rebuilding is attached, but it cannot stand in for a missing one.
    complete = sum(not row["rebuilding"] for row in fresh.values())
    if not 1 <= width - complete <= SPARE[level]:
        return None
    in_service = [slots[slot] == "A" for slot in sorted(set(range(width)) - roles)]
    return sorted(fresh), any(in_service), all(in_service)


def _name_for(state, zone, path):
    """The zone's name, or the name that udev gives an array whose own name is taken. An old array of the zone has it when
    a drive that was lost earlier came up first. assemble then finds the zone's array through its members and settles the
    names. It does not do that beside any other array, so there nothing is started."""
    import transcend_rebuild_alias as rebuild_alias  # it imports transcend_assemble, which imports this module
    taken = sorted(device for device in rebuild_alias.name_holders(path) if os.path.exists(device))
    if taken and rebuild_alias.lookup(state, zone) is None:
        raise TranscendSysError(f"{' and '.join(taken)} has its name and is no old array of this zone. Stop that array, then "
                                "run assemble again")
    return f"{path}_0" if taken else path


def _force(name, uuid, members):
    """Start the array from these slices and return its node. It is found through them: udev can be slow to make its name."""
    reply = run_cmd(["mdadm", "--assemble", "--force", "--run", f"--uuid={uuid}", name, *members], check=False)
    if reply.returncode:
        raise TranscendSysError(reply.stderr.strip() or "mdadm does not start it")
    return _created_array(_member_names(members), _md_uuid_hex(uuid))


def start(zone, path, uuid, parts, policy):
    """Start the zone's array from the slices in parts, which carry its name and UUID, when their headers say that it was
    being written to while it lacked a member. True when it runs under the zone's name."""
    headers = {part: row for part, row in ((part, header(part)) for part in parts) if row and row["uuid"] == uuid}
    found = survivors(headers) if headers else None
    if found is None:
        return False
    (members, in_service, whole), idx = found, zone["zone_idx"]
    away = sorted(m["drive_id"] for m in zone["members"] if os.path.realpath(m["part_path"]) not in members)
    lacked = " and ".join(away) or "the member that md was rebuilding"
    if in_service and not policy.without_missing:
        policy.waiting.setdefault((lacked, whole), []).append(idx)
        return False
    try:
        stop_leftovers(list(parts))  # udev leaves such slices in an inactive array
        name = _name_for(policy.state, zone, path)
        policy.mark(idx)  # before the start: after it the array counts as clean, and nothing would tell any more
        node = _force(name, uuid, members)
        if name == path:
            bind_md_name(path, node)
    except TranscendSysError as error:
        policy.failed.setdefault(str(error), []).append(idx)
        return False
    policy.started.setdefault(lacked, []).append(idx)
    if name != path:
        policy.renamed.add(idx)
    return name == path
