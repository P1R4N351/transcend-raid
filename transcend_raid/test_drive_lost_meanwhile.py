#!/usr/bin/env python3
"""Another drive is lost while a replace or an add is unfinished: the command goes on when it is run again.

The commands run as they are, on a model of the disks, the arrays and Btrfs. Each is killed before and after every single thing that it does. Then a drive is lost,
or two, and the command is run again, which has to end it. After that the lost drives are replaced, and every zone is whole again. The model refuses what would
lose data."""
from __future__ import annotations

import collections
import contextlib
import copy
import io
import itertools
import json
import os
import random
import re
import unittest
from contextlib import ExitStack
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

import test_resumable_steps as rs
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_recovery_identity as identity
import transcend_remove_resume as removal
import transcend_replace_journal as replacing
import transcend_service_record as service
import transcend_sys as storage
from transcend_math import GPT_HEAD_BYTES, usable_span
from transcend_sys import TranscendSysError, members_needed, part_path

MIB = 1024 * 1024
POOL = "trtest_lost"
DISK = {f"d{n}": f"/dev/loop{n + 1}" for n in range(5)}
BLANK = NEW, OTHER, THIRD, *_ = [f"/dev/loop{n}" for n in range(6, 16)]
AGAIN = "/dev/loop16"  # the new disk, when it is there again under another name
CHAINS = 400
REQUIRE_NAMES = ext.require_names


def zone_path(idx):
    return f"/dev/md/{POOL}_z{idx}"


def pool_state(redundancy, bands, built=9, recovered=False):
    """Zone n lies in the n-th 64 MiB of its drives, on their partition n + 1. bands: how many zones each drive reaches. The part that too few drives reach is
    free, and so is what lies above the first `built` zones. recovered: a former drive has the receipts of zones that were once built again."""
    needed = 2 if redundancy == "sdr" else 3
    members = [[did for did, reach in bands.items() if reach > n] for n in range(max(bands.values()))]
    zones, tails, drives = [], [], []
    for n, ids in enumerate(members):
        if len(ids) >= needed and n < built:
            level, width = ops.select_zone_geometry(len(ids), redundancy)
            zones.append({"zone_idx": n, "md_path": zone_path(n), "start_byte": (4 + 64 * n) * MIB, "span_bytes": 64 * MIB, "raid_level": level, "raid_devices": width,
                          "usable_bytes": ops.compute_zone_usable(64 * MIB, level, width),
                          "members": [{"drive_id": did, "part_num": n + 1, "part_path": part_path(DISK[did], n + 1)} for did in ids]})
        else:
            tails += [{"drive_id": did, "part_num": n + 1, "part_path": part_path(DISK[did], n + 1), "start_byte": (4 + 64 * n) * MIB, "span_bytes": 64 * MIB} for did in ids]
    for did, reach in bands.items():
        drives.append({"drive_id": did, "path": DISK[did], "size_bytes": (8 + 64 * reach) * MIB, "serial": f"s-{did}", "status": "online", "partitions": [
            {"part_num": n + 1, "part_path": part_path(DISK[did], n + 1), "partuuid": f"{n + 1:08d}-0000-4000-8000-0000000000{did}", "start_byte": (4 + 64 * n) * MIB, "span_bytes": 64 * MIB,
             "zone_idx": n if len(members[n]) >= needed and n < built else None} for n in range(reach)]})
    if recovered:
        drives.append({"drive_id": "d99", "path": "/dev/loop99", "size_bytes": 200 * MIB, "serial": "s-d9", "status": "failed", "partitions": [
            {"part_num": z["zone_idx"] + 1, "part_path": f"/dev/loop99p{z['zone_idx'] + 1}", "partuuid": f"{z['zone_idx'] + 1:08d}-0000-4000-8000-0000000000d9",
             "start_byte": z["start_byte"], "span_bytes": z["span_bytes"], "zone_idx": None, "recovery_name": {
                 "zone_idx": z["zone_idx"], "part_num": z["zone_idx"] + 1, "md_uuid": "once", "recovery_uuid": f"old-{z['zone_idx']}", "devid": 50 + z["zone_idx"],
                 "fsid": "fs", "generations": {}, "parts": {m["drive_id"]: f"{m['part_num']:08d}-0000-4000-8000-0000000000{m['drive_id']}" for m in z["members"]}}}
            for z in zones]})
    return {"schema": ops.STATE_SCHEMA, "pool": POOL, "mountpoint": rs.MNT, "redundancy": redundancy, "min_zone_bytes": 32 * MIB, "btrfs_uuid": "fs",
            "next_zone_idx": len(zones), "unprotected_tails": tails, "zones": zones, "drives": drives}


class Machine(rs.Kernel):
    """Disks that can be lost, arrays that go on without them, and what md does with a slice that is added. A command can be stopped before and after every
    single thing that it does. With `late`, nothing else writes to the pool: md notices that a disk is gone only when a command makes it write, or tells it."""

    def __init__(self, state, full, late=False, size=200):
        super().__init__(zone0=False)
        self.saved, self.full, self.late = json.dumps(state), full, late
        self.at_first = {d["drive_id"]: {m["zone_idx"] for m in d["partitions"]} - {None} for d in state["drives"]}
        self.sizes, self.serials = dict.fromkeys((NEW, OTHER, THIRD), size * MIB), {}
        self.arrays = {z["md_path"]: self.array(f"old-{z['zone_idx']}", z["raid_level"], [m["part_path"] for m in z["members"]]) for z in state["zones"]}
        self.used = set(self.arrays)
        self.tables = {d["path"]: {p["part_path"]: p["partuuid"] for p in d["partitions"]} for d in state["drives"]}
        self.labels = {p["part_path"]: f"{POOL}_{d['drive_id']}_p{p['part_num']}" for d in state["drives"] for p in d["partitions"]}
        self.headers = {part: array["uuid"] for array in self.arrays.values() for part in array["members"]}  # the UUID in md's superblock on each slice
        self.known = {array["uuid"]: (md, array["level"], array["raid_disks"]) for md, array in self.arrays.items()}
        self.had = {part: {array["md"]} for part, array in ((p, {"md": md}) for md, a in self.arrays.items() for p in a["members"])}  # arrays it was ever in
        self.devids = {md: 50 + n for n, md in enumerate(sorted(self.arrays))}
        self.exchanges, self.pulled, self.built, self.points, self.stop_at, self.before = {}, set(), {}, 0, None, None
        self.last_look, self.looked = {}, False  # the members in service when a command asked whether an array needs one of them, and whether it did so just now
        self.dies = None  # or the point at which a disk is gone, and the disk, if the pool does without it. The command works on
        self.building = {}  # by the UUID of a new RAID5: the member that md fills from the others, which takes hours
        self.complete = set(self.known)  # the UUIDs of the arrays that md has built with all of their disks
        self.exchanged, self.check_begins = 0, None  # exchanges so far, and the one at which a check of the array has just begun
        self.wanted = {}  # by array: the members that are marked to be replaced, also when the slice that was to follow has left
        self.reserved = {}  # by an array that waits for its other members: the name that mdadm keeps for it, if it has one

    # what the commands run
    def point(self):
        self.points += 1
        if self.dies and self.points == self.dies[0]:
            if self.late and self.looked:  # Neither md nor mdadm knows it then, and a slice leaves that is needed now. This takes milliseconds, and no program can prevent it.
                self.dies = (self.points + 1, self.dies[1])
            elif self.survives(self.dies[1], *self.pulled):
                self.lose(self.dies[1])
        self.looked = False
        if self.stop_at in (self.points, self.points + 1):
            now = json.dumps([self.saved, self.arrays, sorted(self.used), self.tables, self.lag, self.labels, self.headers, self.building, sorted(self.marked())])
            if self.points == self.stop_at:
                self.nothing_new = now == self.before  # nothing has changed since the point before
                raise rs.Killed(self.commands[-1:])
            self.before = now

    def ran(self, argv):
        if argv[:2] == ["mdadm", "--create"] and self.arrays[argv[2]]["level"] == "raid5":
            self.arrays[argv[2]]["members"][argv[-1]] = "spare"
            self.building[self.arrays[argv[2]]["uuid"]] = argv[-1]
        super().ran(argv)
        self.point()

    def run(self, argv, check=True, **kw):
        self.now = argv = list(argv)
        self.point()
        self.notice(before=True)
        try:
            if argv[:2] == ["mdadm", "--zero-superblock"] or "--add" in argv:
                assert self.names_known, f"{argv} can change another partition: names can have changed since the last look"
            if argv[:2] == ["mdadm", "--zero-superblock"]:
                assert argv[-1] in self.names_known, f"the last look did not show whether {argv[-1]} still leads to the pool's slice"
                self.names_known &= {argv[-1]}  # another one that is cleared next has to be looked at again
                self.wipe(argv[-1])
            md = argv[2] if argv[:2] == ["wipefs", "-a"] else argv[-2] if argv[:3] == ["btrfs", "device", "add"] else None
            if md and self.failed(md):
                raise TranscendSysError(f"command failed (rc=1): {argv}: Input/output error")
            assert not md or argv[0] == "wipefs" or self.arrays[md]["uuid"] in self.complete, f"Btrfs gets {md}, which md has not built with all of its disks"
            reply = super().run(argv, check=check, **kw)
        except TranscendSysError as error:
            if check:
                raise
            return CompletedProcess(argv, 1, "", str(error))
        if argv[0] == "btrfs" or argv[:2] in (["mdadm", "--manage"], ["mdadm", "--grow"], ["mdadm", "--add"]) and "detached" not in argv:
            self.notice()
        self.whole()
        return reply

    def wipe(self, part):
        """mdadm does this by force also under an array that runs (measured). That one could not start with the slice again."""
        for md in self.used:
            assert self.arrays[md]["members"].get(part) not in ("in_sync", "replacement", "spare"), f"{part} was cleared, which is in service in {md}"
        self.headers.pop(part, None)

    def whole(self):
        for md in self.used:
            array = self.arrays[md]
            assert len(self.in_sync(md)) >= members_needed(array["level"], array["raid_disks"]), f"{md} has lost its data after {self.commands[-1]}"

    def in_sync(self, md):
        return {part for part, role in self.arrays[md]["members"].items() if role == "in_sync"}

    def marked(self, *arrays):
        """The members in service that md replaces by itself as soon as it has a spare. A new array, and one that was started again, has none."""
        return sorted(part for md in arrays or [*self.wanted] if md in self.arrays for part in self.wanted.get(md, ()) if part in self.in_sync(md))

    def failed(self, md):
        array = self.arrays.get(md)
        return bool(array) and len({part for part in self.in_sync(md) if self.disk(part) not in self.pulled}) < members_needed(array["level"], array["raid_disks"])

    def joins(self, md, part):
        self.reach(part)
        assert part not in self.arrays[md]["members"], self.now
        assert self.headers.get(part) != self.arrays[md]["uuid"], f"{part} was in {md} before: mdadm would only copy to it what the log of the others names"
        self.arrays[md]["members"][part] = "spare"
        self.headers[part] = self.arrays[md]["uuid"]
        self.had.setdefault(part, set()).add(md)

    def _manage(self, md, verb, part):
        if md not in self.arrays:
            raise TranscendSysError(f"mdadm: error opening {md}: No such file or directory")
        argv, members = self.now, self.arrays[md]["members"]
        if part == "detached":
            for gone in [p for p, role in members.items() if self.disk(p) in self.pulled and (verb == "--fail" or role != "in_sync")]:
                del members[gone]
        if verb == "--add":
            self.joins(md, part)
        if "--replace" in argv:
            old, new = argv[argv.index("--replace") + 1], argv[argv.index("--with") + 1]
            if members.get(old) != "in_sync":
                raise TranscendSysError(f"mdadm: Cannot find {old} in {md}")  # it dropped out just now. The new slice is a spare then.
            if new not in members:
                raise TranscendSysError(f"mdadm: Cannot find {new}: No such file or directory")  # its disk has died just now
            self.exchanged += 1
            if self.exchanged == self.check_begins:  # the new slice is a spare then, too (measured)
                raise TranscendSysError(f"mdadm: Failed to set {old} as replacement: Device or resource busy")
            assert members[new] == "spare", argv
            if "--add" not in argv and (len(self.in_sync(md)) < self.arrays[md]["raid_disks"] or self.marked(md)):  # one command has the array frozen (measured)
                raise TranscendSysError(f"mdadm: {new} is active and cannot be a replacement")  # md has begun by itself (seen on a machine)
            self.wanted.setdefault(md, set()).add(old)
            members[new] = "replacement"
            self.exchanges.setdefault(md, {})[old] = new
        if verb == "--fail" and part in members:
            if self.fails_without(part, self.in_sync(md), md) and self.last_look.get((md, part)) != self.in_sync(md):  # a disk has died since the command looked
                raise TranscendSysError(f"mdadm: Cannot remove {part} from {md}, array will be failed.")  # as mdadm 4.4 does (measured)
            assert members[part] != "in_sync" or self.disk(part) in self.pulled or "spare" not in members.values(), f"{part} leaves {md} before the new slice is filled"
            members[part] = "faulty"
        elif verb == "--remove" and members.get(part) in ("faulty", "spare"):
            del members[part]

    def _grow(self, argv):
        md = argv[3] if argv[2] == "--continue" else argv[2]
        array = self.arrays[md]
        wide = next((int(a.split("=")[1]) for a in argv if a.startswith("--raid-devices=")), None)
        if argv[1] == "--add":
            self.joins(md, argv[3])
            return self.fill(md)
        if "--level=1" in argv:
            assert array["level"] == "raid5" and array["raid_disks"] == 2 and set(array["members"]) == self.in_sync(md), argv
            array["level"] = "raid1"
            return None
        if wide and (array["level"] == "raid1" or len(array["members"]) < wide or len(self.in_sync(md)) < array["raid_disks"]):
            raise TranscendSysError("mdadm: Need 1 spare to avoid degraded array")
        if "--level=5" in argv and array["raid_disks"] != 2:
            raise TranscendSysError("mdadm: Can only convert a 2-device array to RAID5")
        return super()._grow(argv)

    # md at work
    def fill(self, md):
        array = self.arrays[md]
        if array["sync"] != "idle" or self.failed(md):
            return
        self.building.pop(array["uuid"], None)
        for part in [p for p, role in array["members"].items() if role != "in_sync" and self.disk(p) in self.pulled]:
            del array["members"][part]  # md writes to a slice that it fills, so it notices at once that the disk is gone
        for old, new in self.exchanges.pop(md, {}).items():
            if array["members"].get(old) == "in_sync" and new in array["members"]:
                array["members"].update({new: "in_sync", old: "faulty"})
        for part in sorted(p for p, role in array["members"].items() if role in ("spare", "replacement")):
            if len(self.in_sync(md)) < array["raid_disks"]:
                array["members"][part] = "in_sync"
            elif array["members"][part] == "spare" and self.marked(md):
                array["members"].update({part: "in_sync", self.marked(md)[0]: "faulty"})

    def wait(self, md, max_polls=None):
        self.notice(before=True)
        super().wait(md)
        self.fill(md)
        self.names_known = set()  # that took hours
        if len({part for part in self.in_sync(md) if self.disk(part) not in self.pulled}) == self.arrays[md]["raid_disks"]:
            self.complete.add(self.arrays[md]["uuid"])

    def evacuate(self, device, mountpoint):
        """The new disk can only die just now, when the command has looked at it."""
        journal = self.state.get("pending_add") or self.state["pending_replace"]
        gone = {disk for disk in self.pulled if disk in self.tables}  # the others are there again under another name
        assert not {d["path"] for d in self.state["drives"] if d["drive_id"] == journal["new_id"]} & gone, f"{device} is emptied for a disk that is gone"
        for zone, part_num in ((zone, m["part_num"]) for zone in self.state["zones"] for m in zone["members"] if m["drive_id"] == journal["new_id"]):
            assert self.labelled(f"{POOL}_{journal['new_id']}_p{part_num}") in self.in_sync(zone["md_path"]), f"{device} is emptied, but {zone['md_path']} lacks the new disk"
        self.point()
        self.notice()  # Btrfs writes to all of its devices
        super().evacuate(device, mountpoint)
        self.names_known = set()

    def create(self, md, level, parts, *, md_uuid=None, **kw):
        self.point()
        self.notice(before=True)
        assert self.names_known, f"{md} can get other partitions than {parts}: names can have changed since the last look"
        if taken := self.has_name(md):
            raise TranscendSysError(f"mdadm: Array name {md} is in use already: {taken}")
        if held := [name for name, array in self.arrays.items() if set(parts) & set(array["members"])]:
            raise TranscendSysError(f"cannot create {md}: {held} runs with one of {parts}")
        for part in parts:
            self.reach(part)
            self.headers.pop(part, None)
            self.point()
        assert md_uuid in self.saved, "the pool's file has the UUID before the array has it"
        assert self.built.setdefault(md_uuid, set(parts)) == set(parts), f"{md_uuid} was an array of {self.built[md_uuid]} before"
        self.known[md_uuid], self.devids[md] = (md, level, len(parts)), max(self.devids.values(), default=0) + 1
        for part in parts:  # mdadm writes one superblock after the other
            self.reach(part)
            self.headers[part] = md_uuid
            self.had.setdefault(part, set()).add(md)
            self.point()
        super().create(md, level, parts, md_uuid=md_uuid, **kw)
        self.wanted.pop(md, None)
        self.point()  # hours later
        self.wait(md)
        if md_uuid not in self.complete:
            raise TranscendSysError(f"md built {md} without one of its disks")
        return md

    def stop(self, md):
        self.point()
        super().stop(md)
        self.names_known = set()  # udev had to look at everything as well

    def reach(self, part):
        if self.disk(part) in self.pulled or part not in self.tables.get(self.disk(part), {}):
            raise TranscendSysError(f"mdadm: cannot open {part}: No such device or address")

    @staticmethod
    def disk(part):
        return part.rsplit("p", 1)[0]

    # drives
    def lose(self, disk):
        """The disk is gone. md notices it when it next writes to its arrays."""
        self.pulled.add(disk)
        self.unplugged.add(disk)

    def blink(self, disk):
        """The disk loses contact for a moment. md puts its slices out, and gives their places to spares."""
        self.lose(disk)
        self.notice()
        for md in self.arrays:
            self.fill(md)
        self.plug_in(disk)

    def plug_in(self, disk, name=None):
        """The disk is there again, and md does not take its slices again by itself. As long as it has not noticed that the disk was gone, the disk gets another name."""
        if name is None:
            self.notice()
            self.pulled.discard(disk)
            self.unplugged.discard(disk)
            return
        self.sizes[name], self.serials[name] = self.sizes[disk], self.serials.get(disk, f"s-{disk}")
        table = self.tables.pop(disk, {})
        renamed = {part: name + part.removeprefix(disk) for part in table}
        self.tables[name] = {renamed[part]: guid for part, guid in table.items()}
        for told in (self.labels, self.headers, self.had):
            told.update({renamed[part]: told.pop(part) for part in [*told] if part in renamed})
        self.built = {uuid: {renamed.get(part, part) for part in parts} for uuid, parts in self.built.items()}

    def rename(self, md, name):
        for told in (self.arrays, self.devids, self.exchanges, self.wanted):
            told.update({name: told.pop(md)} if md in told else {})
        self.used = {name if used == md else used for used in self.used}

    def take_name(self, md):
        """At the restart an old half of a mirror came first. It has the name of its zone, and the zone's own array runs under another one. False without such a half."""
        if md not in self.used or f"{md}_0" not in self.arrays:
            return False
        for one, name in ((md, "aside"), (f"{md}_0", md), ("aside", f"{md}_0")):
            self.rename(one, name)
        return True

    def survives(self, *disks):
        """Whether the pool has all of its data without these disks."""
        return all(len([part for part in self.in_sync(md) if self.disk(part) not in disks]) >= members_needed(self.arrays[md]["level"], self.arrays[md]["raid_disks"])
                   for md in self.used)

    def put_out(self, md, part):
        """md takes one slice out of service, because writes to it failed. The disk is there, and its other slices work."""
        if self.arrays.get(md, {"members": {}})["members"].get(part) == "in_sync" and not self.needs(md, part):
            self.arrays[md]["members"][part] = "faulty"
            return True
        return False

    def notice(self, before=False):
        """md puts out what is gone. It does so before a command only if the pool is in use meanwhile."""
        for array in self.arrays.values() if not (before and self.late) else ():
            for part in [p for p in array["members"] if self.disk(p) in self.pulled]:
                del array["members"][part]

    def restart(self, back, started=False, newest=False, behind=None):
        """The machine starts again. A lost disk can be there again then, but not in the arrays, which were used without it. udev also makes arrays of what
        Btrfs does not use, from all that is attached. They wait for their other drives. With `started` those that are complete run, with "late" also those that
        have enough of them, as after half a minute. The first one gets the name when several arrays were made for a zone, or with `newest` the last one. mdadm keeps
        that name for it also while it waits. assemble runs the array of each zone all the same, and binds the name to it, unless the journal says that the zone is empty.
        A zone of which too few slices are there goes without its array. When Btrfs does not use it, the pool starts all the same. udev can make an array of these slices again
        as soon as a disk with one of them gets another partition table.
        md goes on building an array. `behind` is a disk that comes when all arrays run already."""
        self.notice()
        if back:
            self.unplugged.clear()
            self.pulled.clear()
        running, state = {self.arrays[md]["uuid"] for md in self.used}, self.state
        needed = {z["md_path"] for z in state["zones"] if z["zone_idx"] != replacing.emptied_zone(state) and z["md_path"] in self.arrays}
        assembled = {self.arrays[md]["uuid"] for md in needed}
        self.parked, self.wanted, self.reserved = {}, {}, {}
        self.power_cycle()
        for uuid in sorted(set(self.headers.values()) - running, key=list(self.known).index, reverse=newest):
            slices, (md, level, width) = {part for part, had in self.headers.items() if had == uuid and self.disk(part) not in self.unplugged | {behind}}, self.known[uuid]
            empty = {self.building.get(uuid)} & slices
            if not slices:
                continue
            enough = len(slices) - len(empty) >= members_needed(level, width)
            if uuid in assembled and enough or started and (enough if started == "late" else len(slices) >= width):
                name = md if uuid in assembled or not self.has_name(md) else next(f"{md}_{n}" for n in range(9) if not self.has_name(f"{md}_{n}"))
                self.arrays[name] = dict(self.array(uuid, level, sorted(slices)), raid_disks=width)
                self.arrays[name]["members"].update(dict.fromkeys(empty, "spare"))
            else:
                waits = f"/dev/md{100 + len(self.parked)}"
                self.reserved[waits] = md if not self.has_name(md) else None
                self.parked[waits] = slices
        for md in self.used:
            self.fill(md)
        assert set(self.used) <= self.arrays.keys(), "Btrfs mounts the pool only with all of its arrays"

    def has_name(self, name):
        """The arrays for which mdadm keeps this name: the one that runs under it, or one that waits for its other members."""
        return [md for md in self.arrays if md == name] + [md for md in self.parked if self.reserved.get(md) == name]

    def reserved_for(self, pattern):
        """An array that waits is first here. assemble has bound the zone's name to the pool's own array then."""
        return [md for md in (*self.parked, *self.arrays) if re.fullmatch(pattern, self.reserved.get(md) or md)]

    def stop_any(self, md):
        if self.parked.pop(md, None) is None:
            self.stop(md)

    def deserted(self, md, waiting=True):
        """Whether the disks of all its members are unplugged."""
        held = self.parked.get(md) or (() if waiting or md not in self.arrays else self.arrays[md]["members"])
        return bool(held) and all(self.disk(part) in self.unplugged for part in held)

    def offers(self):
        """If the machine started now, with all disks: assemble offers mdadm for each zone the slices that it lists, and those that the unfinished command can have added to
        its array. It refuses the pool when they are not from one array."""
        state, where = self.state, {label: part for part, label in self.labels.items() if part in self.tables.get(self.disk(part), {})}
        joining = replacing.boot_parts(state, lambda label, _own: where.get(label), lambda part: self.tables[self.disk(part)][part])
        for one in state["zones"]:
            if one["zone_idx"] != replacing.emptied_zone(state):  # such an array is not started
                parts = {*(m["part_path"] for m in one["members"]), *joining.get(one["zone_idx"], [])}
                arrays = {part: self.headers[part] for part in parts if part in self.headers}
                assert len(set(arrays.values())) < 2, f"zone {one['zone_idx']} is offered slices of two arrays: {arrays}"

    def members(self, md):
        return sorted(part for part in self.arrays.get(md, {"members": ()})["members"] if self.disk(part) not in self.pulled)  # the link of a disk that is gone leads nowhere

    def labelled(self, label, _own=None):
        return next((part for part, had in self.labels.items() if had == label and self.disk(part) not in self.unplugged), None)

    def stop_leftovers(self, parts, beside=(), running=False):
        there = {**self.parked, **({md: set(array["members"]) for md, array in self.arrays.items()} if running else {})}
        for md, held in there.items():
            if held & set(parts):
                others = {part for part in held if self.disk(part) not in self.unplugged} - {*parts, *beside}
                if others:
                    raise TranscendSysError(f"the array {md} holds partitions of this zone and also {sorted(others)}")
                if self.parked.pop(md, None) is None:
                    self.stop(md)

    def active(self, md, strict=False):
        if md not in self.arrays:
            if strict:
                raise TranscendSysError(f"mdadm --detail failed for {md}")
            return set()
        return {part for part in super().active(md) if self.disk(part) not in self.pulled}  # mdadm --detail has no path for a disk that is gone

    def md_state(self, md):
        view = super().md_state(md)
        if view["present"]:
            view["degraded"] = view["raid_disks"] - len(self.in_sync(md))
        return view

    def needs(self, md, part):
        """The command sees whether a disk is there, also when md has not noticed that it is gone."""
        self.last_look[md, part], self.looked = self.in_sync(md), True
        return self.fails_without(part, {p for p in self.in_sync(md) if self.disk(p) not in self.pulled}, md)

    def fails_without(self, part, there, md):
        array = self.arrays[md]
        return part in there and len(there - {part}) < members_needed(array["level"], array["raid_disks"])

    def rows(self):
        return [{"path": node, "pkname": disk, "type": "part", "partlabel": self.labels.get(node), "partuuid": guid}
                for disk in sorted(self.tables) if disk not in self.unplugged for node, guid in sorted(self.view(disk).items())]

    # disks and the pool's file
    def table(self, real, slices, *, label_prefix, seen, partuuids):
        self.point()
        assert seen == (self.sizes.get(real, 200 * MIB), self.serials.get(real, f"s-{real}")), "as it was checked"
        assert all(start + span <= GPT_HEAD_BYTES + usable_span(self.sizes.get(real, 200 * MIB)) for start, span in slices), f"{real} ends before {slices[-1]}"
        parts = [part_path(real, n) for n in range(1, len(slices) + 1)]
        self.tables[real] = dict(zip(parts, partuuids))
        self.labels.update({part: f"{label_prefix}_p{n}" for n, part in enumerate(parts, start=1)})
        self.ran(["sfdisk", real])
        return parts

    def append(self, disk, num, start, span, *, part_name, partuuid):
        self.point()
        self.reach(part_path(disk, 1))
        self.labels[part_path(disk, num)] = part_name
        return super().append(disk, num, start, span, part_name=part_name, partuuid=partuuid)

    def delete(self, disk, num):
        self.point()
        self.headers.pop(part_path(disk, num), None)
        self.had.pop(part_path(disk, num), None)
        super().delete(disk, num)

    def target(self, dev, **_):
        if dev in self.unplugged or self.tables.get(dev):
            raise TranscendSysError(f"refusing {dev}")
        return dev, self.sizes.get(dev, 200 * MIB), self.serials.get(dev, f"s-{dev}")

    def save(self, _dir, _pool, state):
        for step in (state.get("pending_add") or state.get("pending_replace") or {"steps": []})["steps"]:
            for work, uuid in ((step.get("open") or {}, "md_uuid"), (step.get("widen") or {}, "new_uuid")):
                assert work.get("phase") not in ("created", "wiped") or work[uuid] in self.known, f"{step} has no such array yet"
        self.saved = json.dumps(state)

    def load(self, _dir, _pool):
        return json.loads(self.saved)

    @property
    def state(self):
        return json.loads(self.saved)

    def guid(self, _pool, member):
        self.reach(member["part_path"])
        return self.tables[self.disk(member["part_path"])][member["part_path"]]

    def usage(self, _mnt):
        return {"used_bytes": 10 ** 9 if self.full else 0, "device_size_bytes": 10 ** 9, "free_est_bytes": 0 if self.full else 10 ** 9}

    def look(self, state, cleared=()):
        REQUIRE_NAMES(state, cleared)
        self.names_known = {part["part_path"] for d in state["drives"] if d.get("status") not in ("removed", "replaced") for part in d["partitions"]}.union(cleared)

    def patches(self, stack):
        super().patches(stack)
        for module in (ops, ext):
            stack.enter_context(mock.patch.object(module, "require_names", self.look))
        for name, fake in (("pool_lock", mock.MagicMock()), ("_drive_present", lambda path: "#detached-" not in path and path not in self.unplugged),
                           ("_is_mounted", lambda _mnt: True), ("save_state", self.save), ("load_state", self.load), ("cmd_status", lambda **_: {}),
                           ("btrfs_usage", self.usage), ("has_failed", self.failed), ("validate_target_device", self.target), ("write_gpt_partitions", self.table)):
            stack.enter_context(mock.patch.object(ops, name, fake))
        for name, fake in (("validate_target_device", self.target), ("write_gpt_partitions", self.table), ("needs_member", self.needs), ("wait_md_idle", self.wait), ("has_failed", self.failed),
                           ("members_in_service", lambda md: {os.path.basename(part) for part in self.in_sync(md) if self.disk(part) not in self.pulled} if md in self.arrays else None),
                           ("partlabel_path", self.labelled),
                           ("validate_enrolled_target", lambda dev, loop_only: (dev, self.sizes.get(dev, 200 * MIB), self.serials.get(dev, f"s-{dev}")))):
            stack.enter_context(mock.patch.object(ext, name, fake))
        stack.enter_context(mock.patch.multiple(ops.rebuild_alias, running_members=self.members, reserved_for=self.reserved_for, stop_md_zone=self.stop_any,
                                                _mapped_name_holder=lambda path: (next(iter(self.reserved_for(re.escape(path))), None), None),
                                                _deserted=self.deserted, waits=lambda md: md in self.parked,
                                                members_of=lambda md: {part for part in self.parked.get(md) or self.arrays[md]["members"] if self.disk(part) not in self.unplugged}))
        stack.enter_context(mock.patch.object(rebind, "_partition_inventory", self.rows))
        for module, name, fake in ((removal, "_verify_recovery_fs_idle", lambda *_: None), (removal, "read_md_state", self.md_state), (removal, "_mounted_fsid", lambda _mnt: "fs"),
                                   (removal, "array_uuid", lambda _op, md: self.arrays[md]["uuid"]), (removal, "_partition_id", self.guid),
                                   (removal, "_member_md", self.headers.get), (removal, "btrfs_device_list", lambda *_, **__: [(self.devids[md], md) for md in sorted(self.used)]),
                                   (identity, "_read_mounts", set), (identity.quarantine, "_holders", lambda _md: set()),
                                   (identity.quarantine, "_sync_slots", lambda md, active, _width: self.in_sync(md) & active),
                                   (ops.rebuild_alias, "_md_identity", lambda _op, md, _name: self.arrays[md]["uuid"])):
            stack.enter_context(mock.patch.object(module, name, fake))

    def command(self, *words):
        """Run "add DISK" or "replace dN DISK" as the user would. When it is complete, it says that its new disk has died if that is so, and only then."""
        common = {"pool": POOL, "state_dir": "/nonexistent", "loop_only": True, "force_wipe": False}
        self.names_known = {part for table in self.tables.values() for part in table}  # each command begins with a look at all names
        with ExitStack() as stack:
            self.patches(stack)
            try:
                if words[0] == "add":
                    ops.cmd_add(device=words[1], **common)
                else:
                    ops.cmd_replace(old_target=words[1], new_device=words[2], **common)
            except TranscendSysError as error:
                if f"the {words[0]} is complete, but {words[-1]} " not in str(error):
                    raise
                assert words[-1] in self.pulled, error
            else:
                assert words[-1] not in self.pulled, f"{words[-1]} has died, and nobody says so"

    def stopped_at(self, point, *words):
        """Run the command, but kill it at this point. False when it ends before."""
        self.points, self.stop_at = 0, point
        try:
            self.command(*words)
            return False
        except rs.Killed:
            self.offers()
            return True
        finally:
            self.stop_at = None


def drives_on(state, disk):
    return [drive["drive_id"] for drive in state["drives"] if drive["path"].split("#")[0] == disk]


def lists(state, did):
    return any(member["drive_id"] == did for zone in state["zones"] for member in zone["members"])


class Histories:
    """d0 is the smallest drive, so it is in the lowest zone only, and the largest ones have a part that too few reach: a new disk makes zones of it. The pool
    "once ddr" had to survive two failures before, and has a part free that two drives reach. A command that was cut off goes on when it is run once more."""
    LAYOUTS = {"three": ("sdr", {"d0": 1, "d1": 2, "d2": 3}), "two": ("sdr", {"d0": 2, "d1": 2}), "once ddr": ("sdr", {"d0": 1, "d1": 1, "d2": 2, "d3": 2}, 1),
               "ddr of three": ("ddr", {"d0": 1, "d1": 2, "d2": 2}), "ddr of four": ("ddr", {"d0": 1, "d1": 2, "d2": 3, "d3": 3}),
               "recovered": ("sdr", {"d0": 1, "d1": 2, "d2": 3}, 9, True), "recovered ddr": ("ddr", {"d0": 1, "d1": 2, "d2": 2, "d3": 2}, 9, True),
               "odd size": ("sdr", {"d0": 1, "d1": 1, "d2": 2, "d3": 2}, 1)}
    NEW_SIZE = {"odd size": 112}  # in MiB. Such a disk ends within the second part of the others, whose free partition there makes room for a smaller one
    UNFIT = ()  # for a chain
    complete = {}  # the disks of each zone, by its start, when nothing is lost

    def how_full(self, rnd, level):
        return level == "sdr" and rnd.random() < .5

    def machine(self, layout, full, late=False):
        return Machine(pool_state(*self.LAYOUTS[layout]), full, late, self.NEW_SIZE.get(layout, 200))

    def zones_without_a_loss(self, layout, words, full):
        if (layout, words, full) not in self.complete:
            machine = self.machine(layout, full)
            machine.command(*words, NEW)
            self.assert_right(machine, [], (layout, words, full))
            self.complete[layout, words, full] = {zone["start_byte"]: {machine.disk(m["part_path"]) for m in zone["members"]} for zone in machine.state["zones"]}
        return self.complete[layout, words, full]

    def assert_zones(self, machine, expected, lost, what, bad=()):
        """Each zone is there that the command builds when nothing is lost, with all the disks that are left of it, if they are enough. `bad`: slices that md had
        put out, which are not used again. A new array can do without their disk as well, because no other array may have shown that it works."""
        now = {zone["start_byte"]: {machine.disk(m["part_path"]) for m in zone["members"] if m["drive_id"] not in lost} for zone in machine.state["zones"]}
        doubtful = {machine.disk(part) for part in bad}
        for start, disks in expected.items():
            left = disks - {DISK[did] for did in lost}
            if ops.select_zone_geometry(len(left), machine.state["redundancy"]):
                self.assertIn(start, now, what)
                self.assertEqual(now[start] | doubtful, left | doubtful, what)
        for md in machine.arrays:
            self.assertFalse(machine.in_sync(md) & set(bad), what)

    def assert_right(self, machine, lost, what, there=False, bad=(), before=()):
        """Btrfs has just the arrays of the zones, and nothing else is left of the work. In each zone all drives are in service that are listed and there, and md
        has no slice that is not listed. `there`: the lost drives were attached again when the command ran, None: at its last run only. `before`: drives that
        were lost and have a successor."""
        state = machine.state
        machine.notice()
        for md in machine.arrays:
            machine.fill(md)
        self.assertFalse(state.get("pending_add") or state.get("pending_replace"), what)
        self.assertEqual({zone["md_path"] for zone in state["zones"]}, machine.used, what)
        for md in set(machine.arrays) - machine.used:  # of lost and replaced drives that are back. No command uses its name again, and assemble knows it.
            left = {part["part_path"].split("#")[0] for drive in state["drives"] for part in drive["partitions"]
                    if md.startswith(zone_path(part.get("left_zone"))) or drive["status"] == "replaced"}
            self.assertLessEqual(set(machine.arrays[md]["members"]), left, what)
        for zone in state["zones"]:
            array, listed = machine.arrays[zone["md_path"]], {member["part_path"]: member["drive_id"] for member in zone["members"]}
            self.assertEqual((array["level"], array["raid_disks"], len(listed)), (zone["raid_level"], zone["raid_devices"], zone["raid_devices"]), what)
            self.assertLessEqual(set(array["members"]), set(listed), what)
            self.assertLessEqual({part for part, did in listed.items() if did not in lost and part not in bad}, machine.in_sync(zone["md_path"]), what)
        self.assert_receipts(machine, state, what)
        listed = {(member["drive_id"], member["part_num"]): zone["zone_idx"] for zone in state["zones"] for member in zone["members"]}
        saved = [dict(tail) for tail in state["unprotected_tails"]]
        removal.account_free_partitions(state)
        replacing.account_unpartitioned_ends(state)
        self.assertEqual(state["unprotected_tails"], saved, (*what, "the file has all free space on record"))
        for drive in state["drives"]:
            self.assert_slices(machine, drive, listed, (*what, drive["drive_id"]))
            self.assert_space(state, drive, (*what, drive["drive_id"]))
            if drive["drive_id"] in lost:
                self.assert_gone(machine, drive, lists(state, drive["drive_id"]), there, (*what, drive["drive_id"]))
            elif drive["status"] == "online":
                doubtful = {machine.disk(part) for part in bad}
                self.assertFalse([part for part in drive["partitions"] if "left_zone" in part and machine.disk(part["part_path"]) not in doubtful], what)
            else:
                self.assertTrue(drive["status"] == "replaced" or drive["drive_id"] in ("d99", *before), (*what, drive["drive_id"], drive["status"], "although it was not lost"))

    def assert_receipts(self, machine, state, what):
        """A former drive's receipts name the array that its zone has now, and all of its slices. They end with the zone."""
        zones = {zone["zone_idx"]: zone for zone in state["zones"]}
        for part in (p for drive in state["drives"] if drive["drive_id"] == "d99" for p in drive["partitions"]):
            zone, receipt = zones.get(part["part_num"] - 1), part.get("recovery_name")
            self.assertEqual(bool(zone), bool(receipt), what)
            if zone:
                array = machine.arrays[zone["md_path"]]
                self.assertEqual((receipt["recovery_uuid"], receipt["devid"]), (array["uuid"], machine.devids[zone["md_path"]]), what)
                self.assertLessEqual({(m["drive_id"], machine.tables[machine.disk(m["part_path"])][m["part_path"]]) for m in zone["members"] if "#" not in m["part_path"]},
                                     set(receipt["parts"].items()), what)

    def assert_slices(self, machine, drive, listed, what):
        """What the pool's file has of each slice fits the zones. A free slice has no md superblock, or the file has the zone whose array it is of."""
        for part in drive["partitions"]:
            zone, slice_path = listed.get((drive["drive_id"], part["part_num"])), part["part_path"].split("#")[0]
            if drive["status"] != "replaced":  # the record of a slice that was a tail before does not name its zone
                self.assertIn(part["zone_idx"], [zone] if part["part_num"] == 1 and drive["path"].split("#")[0] in DISK.values() else [None, zone], (*what, part))
            if "left_zone" in part and slice_path in machine.had:
                self.assertIn(zone_path(part["left_zone"]), machine.had[slice_path], (*what, part))
            elif drive["status"] == "online" and zone is None:
                self.assertNotIn(slice_path, machine.headers, (*what, part))

    def assert_gone(self, machine, drive, listed, there, what):
        """A lost drive that no zone lists is no part of the pool any more. A slice that md has put out is not used again, one that only an unused array had is clean."""
        left = [part for part in drive["partitions"] if "left_zone" in part]
        missed = listed or left or there is not None or machine.at_first[drive["drive_id"]] & {zone["zone_idx"] for zone in machine.state["zones"]}
        # Not missed: it was back in time, and its zones were given up because of the others.
        self.assertIn(drive["status"], ["online"] if listed or not missed else {True: ["failed"], False: ["removed"], None: ["failed", "removed"]}[there], what)
        if there is True:
            self.assertTrue(all(part.get("reclaim_failed") or part["part_path"] not in machine.headers for part in left), (*what, left))
        elif there is False:
            self.assertFalse(any(part.get("reclaim_failed") for part in left), (*what, left))

    def assert_space(self, state, drive, what):
        """All space of a drive that no zone has is free, once. A tail that is named after a partition has its extent. A place where a zone was given up is in no
        zone, and a new disk has no slice there."""
        did, parts = drive["drive_id"], {part["part_num"]: part for part in drive["partitions"]}
        tails = [tail for tail in state["unprotected_tails"] if tail["drive_id"] == did]
        for tail in (tail for tail in tails if tail.get("part_num") is not None):
            self.assertIn(tail["part_num"], parts, (*what, tail))
            self.assertEqual([tail[key] for key in ("start_byte", "span_bytes")], [parts[tail["part_num"]][key] for key in ("start_byte", "span_bytes")], (*what, tail))
        if drive["status"] != "online" or any(part.get("reclaim_failed") for part in drive["partitions"]):
            return
        zones = sorted((zone["start_byte"], zone["start_byte"] + zone["span_bytes"]) for zone in state["zones"])
        spans = [(zone["start_byte"], zone["start_byte"] + zone["span_bytes"]) for zone in state["zones"] if any(m["drive_id"] == did for m in zone["members"])]
        spans = sorted(spans + [(tail["start_byte"], tail["start_byte"] + tail["span_bytes"]) for tail in tails])
        given_up = {(end, start) for (_, end), (start, _) in zip([(0, GPT_HEAD_BYTES), *zones], zones) if end < start}
        ends = [GPT_HEAD_BYTES, *(end for _, end in spans)]
        gaps = {(end, start) for end, start in zip(ends, [*(start for start, _ in spans), GPT_HEAD_BYTES + usable_span(drive["size_bytes"])]) if end != start}
        self.assertLessEqual(gaps, given_up, what)

    def replace_all(self, machine, lost, what):
        """Each lost drive gets a successor, in an order that the tool takes: replace where a zone lists the drive, else add."""
        left, disks = list(lost), [disk for disk in BLANK[2:] if disk not in machine.tables]
        while left:
            refused = []
            for did in left:
                try:
                    machine.command(*(("replace", did) if lists(machine.state, did) else ("add",)), disks[0])
                except TranscendSysError as error:
                    self.assertFalse(machine.state.get("pending_add") or machine.state.get("pending_replace"), (*what, error))
                    refused.append(str(error))
                    continue
                break
            else:
                self.fail(f"{what}: no way to replace {left}: {refused}")
            left.remove(did)
            disks.pop(0)
        self.assert_right(machine, [], (*what, "with new drives"), before=lost)

    def goes_on(self, machine, layout, words, lost, what, *, full, start, disk):
        """The drives are lost already. Run the command until it ends, look at the pool, and replace the drives."""
        machine.command(*words, disk)
        self.assert_right(machine, lost, what, there={"with them": True, "with them then": None}.get(start, False))
        expected = {begin: {disk if path == NEW else path for path in disks} for begin, disks in self.zones_without_a_loss(layout, words, full).items()}
        self.assert_zones(machine, expected, lost, what)
        if start not in ("with them", "with them then"):
            machine.restart(back=True)
        self.replace_all(machine, lost, what)

    def history(self, layout, words, point, lost, *, full=False, start=None, disk=NEW, late=False):
        """Kill the command at this point, lose the drives, start the machine again if asked to, and go on. False when the command ends before that point."""
        machine = self.machine(layout, full, late)
        if not machine.stopped_at(point, *words, NEW):
            return False
        if machine.nothing_new:
            return True
        what = (layout, "full" if full else "room", *words, disk, "killed at", point, "after", machine.commands[-1:], "lost", lost, start, "late" if late else "")
        for did in lost:
            machine.lose(DISK[did])
        if disk != NEW and point % 8 < 4 and machine.survives(NEW, *map(DISK.get, lost)):
            machine.lose(NEW)  # that is why the command goes on with another one
        if start:
            machine.restart(back=start == "with them", started="late" if start == "late" else point % 4 < 2)
        with self.subTest(what):
            self.goes_on(machine, layout, words, lost, what, full=full, start=start, disk=disk)
        return True

    def killed_twice(self, layout, words, first, lost, *, full=False, start=None, disk=NEW):
        """The command that goes on without the lost drive is killed as well, at each of its points. Then it goes on, perhaps after a restart, or on another disk."""
        for second in range(1, 120):
            machine = self.machine(layout, full)
            self.assertTrue(machine.stopped_at(first, *words, NEW))
            machine.lose(DISK[lost])
            if not machine.stopped_at(second, *words, NEW):
                return self.assertGreater(second, 8, "it did several things")
            if machine.nothing_new:
                continue
            what = (layout, "full" if full else "room", *words, disk, "killed at", first, "and", second, "after", machine.commands[-1:], "lost", lost, start)
            if start:
                machine.restart(back=start == "with them then", started="late" if layout == "two" else second % 4 < 2)
            with self.subTest(what):
                self.goes_on(machine, layout, words, [lost], what, full=full, start=start, disk=disk)
        return self.fail("it never ended")

    def bad_slice(self, layout, words, did, idx, *, full=False):
        """md puts out one slice of a drive, whose others go on. The zone goes on without it, and the drive can be replaced as a whole."""
        for point in range(1, 120):
            machine = self.machine(layout, full)
            if not machine.stopped_at(point, *words, NEW):
                return self.assertGreater(point, 8, "it did several things")
            part = part_path(DISK[did], idx + 1)
            if machine.nothing_new or not machine.put_out(zone_path(idx), part):
                continue
            what = (layout, "full" if full else "room", *words, "killed at", point, "after", machine.commands[-1:], "bad", part)
            with self.subTest(what):
                machine.command(*words, NEW)
                self.assert_right(machine, [], what, bad={part})
                self.assert_zones(machine, self.zones_without_a_loss(layout, words, full), [], what, bad={part})
                self.assertEqual([drive["status"] for drive in machine.state["drives"] if drive["drive_id"] == did], ["online"], what)
                machine.command("replace", did, THIRD)
                self.assert_right(machine, [], (*what, "with a new drive"))
        return self.fail("it never ended")

    def dies_at(self, layout, words, point, did, *, full=False, late=False):
        """A disk dies at this point, and the command works on. It ends, or it says that it could not. Then it is run again, with another disk if the new one
        has died, and has to end. False when it ends before that point."""
        disk, machine, refused = DISK.get(did, NEW), self.machine(layout, full, late), ""
        machine.dies = (point, disk)
        try:
            machine.command(*words, NEW)
        except TranscendSysError as error:
            refused = str(error)
        if disk not in machine.pulled:
            return machine.points >= point
        machine.dies, what = None, (layout, "full" if full else "room", *words, did, "dies at", point, "late" if late else "", machine.commands[-2:], refused)
        lost = [did for did in drives_on(machine.state, disk) if did != words[-1]]
        with self.subTest(what):
            if refused and not (machine.state.get("pending_add") or machine.state.get("pending_replace")):
                return self.assertEqual({zone["md_path"] for zone in machine.state["zones"]}, machine.used) is None  # nothing was begun
            if refused:
                machine.command(*words, OTHER if disk == NEW else NEW)
                lost = [did for did in lost if disk != NEW]
            self.assert_right(machine, lost, what)
            machine.restart(back=True)
            self.replace_all(machine, lost, what)
        return True

    def away(self, layout, words, point, *, full=False, start=None):
        """The command is killed at this point. The new disk is away for a moment, or the machine starts without it. Then the command goes on with it. False when the
        command ends before that point. "soon": it is back, under another name, before md has noticed."""
        machine, disk = self.machine(layout, full, late=start == "soon"), NEW
        if not machine.stopped_at(point, *words, NEW):
            return False
        if machine.nothing_new or not machine.survives(NEW):
            return True
        what = (layout, "full" if full else "room", *words, "killed at", point, "after", machine.commands[-1:], "the new disk was away", start)
        machine.lose(NEW)
        if start == "soon":
            machine.plug_in(NEW, disk := AGAIN)
        elif start:
            machine.restart(back=False, started=start == "late" and "late")
        if disk == NEW:
            machine.plug_in(NEW)
        with self.subTest(what):
            machine.command(*words, disk)
            self.assert_right(machine, [], what)
            expected = self.zones_without_a_loss(layout, words, full).items()
            self.assert_zones(machine, {begin: {disk if path == NEW else path for path in disks} for begin, disks in expected}, [], what)
        return True

    def blinks(self, words, point, drives, disk, **pool):
        """A check of the array has begun when the new slice is added, so it is a spare. The command is killed at this point. Then drives of the pool lose contact for a moment, one after
        the other. md gives the place of the first one to the new slice, and the zone has that of the replaced drive as well. It needs it as soon as the next drive is out. All are
        attached when the command goes on. None when it ends before that point, else whether the zone needed that slice."""
        machine = self.machine(**pool)
        machine.check_begins = 1
        if not machine.stopped_at(point, *words, NEW):
            return None
        what = (*pool.values(), *words, disk, "killed at", point, "after", machine.commands[-1:], "without contact", drives)
        for did in drives:
            if machine.nothing_new or not machine.survives(DISK[did]):
                return False
            machine.blink(DISK[did])
        needed = machine.needs(zone_path(0), part_path(DISK[words[-1]], 1))
        with self.subTest(what):
            machine.command(*words, disk)
            self.assert_right(machine, drives, what, there=True)
            self.assertEqual(len(machine.in_sync(zone_path(0))), 3, (*what, "one of the two is back, which is what it takes"))
            machine.restart(back=True)
            self.replace_all(machine, drives, what)
        return needed

    def old_half(self, pool, words, disk, others, half, what, **right):
        """The command is killed at each of its points, and then the machine starts with a disk that has the old half of a mirror. When this one runs and has the name of a
        zone, the command changes nothing, whatever it has done so far, with this disk and with the others. "stopped": the user has stopped the old half, but not run
        assemble. Then the zone's own array gets its name back, and the command goes on. When the old half never started ("waits"), assemble has bound the name to the zone's
        array, and mdadm keeps it for the old half: the command goes on at once. Returns the zones, with the times that the old half of each had the name."""
        times = collections.Counter()
        for point in range(1, 120):
            machine = copy.deepcopy(pool)
            if not machine.stopped_at(point, *words, disk):
                return times
            machine.restart(back=True, started=half != "waits" and "late")
            taken = [md for md in sorted(machine.used) if machine.take_name(md)]
            for md in taken if half == "stopped" else ():
                del machine.arrays[md]
            times.update(md.split("_z")[1] for md in taken or filter(None, machine.reserved.values()))
            state = lambda: json.dumps([machine.saved, machine.arrays, sorted(machine.used), machine.tables, machine.headers])
            for new in (disk, *others) if taken else ():
                with self.subTest((*what, "killed at", point, "taken", taken, half, new)):
                    now = state()
                    with self.assertRaisesRegex(TranscendSysError, "holds none of the zone's partitions .* then run assemble$|^Btrfs uses .*_0, but no zone's name leads there. Run assemble"):
                        machine.command(*words, new)
                    self.assertEqual(state(), now, "nothing has changed")
            for md in taken:
                machine.arrays.pop(md, None)
                machine.rename(f"{md}_0", md)
            with self.subTest((*what, "killed at", point, "and goes on")):
                machine.command(*words, disk)
                self.assert_right(machine, [], what, **right)
        return self.fail("it never ended")

    def histories(self, layout, lost, commands=(("add",), ("replace", "d1")), **how):
        """The commands, killed at each point."""
        for words in commands:
            if words[-1] not in lost:
                points = next(n for n in range(1, 120) if not self.history(layout, words, n, lost, **how))
                self.assertGreater(points, 8, "it did several things")

    def drives_die(self, rnd, machine, replaced, lost, bands, cable=False):
        """None, one or two, as long as the pool has its data and can still be built. With `cable`, some of them only lose contact for a moment."""
        for did in rnd.sample(list(bands), rnd.choice([0, 1, 1, 2])):
            widest = max(len(zone["members"]) for zone in machine.state["zones"])
            if did in lost or not machine.survives(DISK[did], *machine.pulled) or did != replaced and not ops.select_zone_geometry(widest - 1, machine.state["redundancy"]):
                continue
            back = cable and rnd.random() < .5
            (machine.blink if back else machine.lose)(DISK[did])
            if did != replaced:
                lost.append(did)
            yield f"{did} loses contact" if back else f"{did} dies"

    def chain(self, seed, works_on=False, cable=False):
        """A pool and a command are drawn, and up to four times: a point at which it is killed, drives that die then, a restart, and another disk to go on with.
        Then it goes on once more, and has to end. All lost drives can be replaced afterwards. With `works_on`, disks can die before the command is killed, too.
        With `cable`, the command goes on with the same new disk half the times that it was gone, and drives of the pool lose contact for a moment."""
        rnd = random.Random(f"{seed}{' works on' * works_on}{' cable' * cable}" if works_on or cable else seed)
        layout, lost, what = rnd.choice([name for name in self.LAYOUTS if name not in self.UNFIT]), [], [seed]
        try:
            self.links(rnd, layout, lost, what, works_on, cable)
        except TranscendSysError as error:  # more drives are away than the pool is built for, and a zone needs the slice that is to leave
            self.assertRegex(str(error), "cannot leave zone .*, which would fail without it", what)
            self.assertGreater(len([did for did in lost if DISK.get(did) in self.last.unplugged]), {"sdr": 1, "ddr": 2}[self.LAYOUTS[layout][0]], what)

    def works_on(self, rnd, machine, words, disk, point, bands, lost, what):
        """The command is killed at this point, but a disk can die before that. Then it can end with an error. False when it ends without one."""
        path = rnd.choice([disk, *(DISK[did] for did in bands)])
        machine.dies, before = (rnd.randint(1, point), path), set(machine.pulled)
        try:
            unfinished = machine.stopped_at(point, *words, disk)
        except TranscendSysError as error:
            if machine.pulled == before:
                raise
            unfinished = str(error)
        if machine.pulled != before:
            what += [f"{path} dies at", *machine.dies[:1], unfinished]
            lost += [did for did in bands if DISK[did] == path and did != words[-1]]
            if not unfinished and path == disk:
                lost += drives_on(machine.state, disk)
        machine.dies = None
        return unfinished

    def next_disk(self, rnd, machine, disk, disks, lost, what, cable):
        """Another one, or the same one when only its cable was loose. The machine can have started without it, and then that disk is lost as well."""
        if disk not in machine.pulled or not cable or rnd.random() < .5:
            return disks.pop(0)
        if rnd.random() < .5:
            lost.append(disk)
            machine.restart(back=False, started=rnd.choice([False, True, "late"]))
            lost.pop()
        machine.plug_in(disk)
        what.append(f"{disk} is back")
        return disk

    def links(self, rnd, layout, lost, what, works_on=False, cable=False):
        words, (level, bands, *_) = rnd.choice([("add",), ("replace", "d0"), ("replace", "d1")]), self.LAYOUTS[layout]
        full = self.how_full(rnd, level)
        self.last = machine = self.machine(layout, full, rnd.random() < .3)
        disks = [NEW, OTHER, THIRD]
        disk = disks.pop(0)
        what += [layout, "full" if full else "room", *words]
        for _ in range(rnd.choice([1, 2, 2, 3, 3, 4])):
            point = rnd.randint(1, rnd.choice([12, 40, 80]))
            if works_on and disks and rnd.random() < .5:
                if not self.works_on(rnd, machine, words, disk, point, bands, lost, what):
                    break
                if disk in machine.pulled:
                    disk = self.next_disk(rnd, machine, disk, disks, lost, what, cable)
            elif not machine.stopped_at(point, *words, disk):
                break
            what += [disk, "killed at", point, "after", *(" ".join(argv[:5]) for argv in machine.commands[-1:])]
            if not (machine.state.get("pending_add") or machine.state.get("pending_replace")):
                if lost:  # nothing was begun, and now the lost drive has to be replaced first
                    machine.restart(back=True)
                    return self.replace_all(machine, lost, what)
                continue
            what += self.drives_die(rnd, machine, words[-1], lost, bands, cable)
            if rnd.random() < .3:
                how = {"back": rnd.random() < .5, "started": rnd.choice([False, True, "late"]), "newest": rnd.random() < .5}
                machine.restart(**how)
                what += ["restart", how]
            if disks and rnd.random() < .4:
                if rnd.random() < .5 and machine.survives(disk, *machine.pulled):
                    machine.lose(disk)
                    what.append("which dies")
                disk = self.next_disk(rnd, machine, disk, disks, lost, what, cable)
        else:
            machine.command(*words, disk)
        self.assert_right(machine, lost, what, there=None)
        machine.restart(back=True)
        return self.replace_all(machine, lost, what)


class LostMeanwhileTests(Histories, unittest.TestCase):
    def test_chains(self):
        for seed, works_on, cable in itertools.product(range(CHAINS), (False, True), (False, True)):
            with self.subTest(seed, works_on=works_on, cable=cable):
                self.chain(seed, works_on, cable)

    def test_a_disk_dies_while_the_command_works(self):
        """The new disk can be the one. While md fills it, the zone still has the drive that it is to follow, and lists that one."""
        for layout, full, words, did in (("two", False, ("replace", "d1"), "new"), ("two", False, ("replace", "d1"), "d0"), ("three", False, ("replace", "d0"), "new"),
                                         ("three", True, ("add",), "new"), ("three", False, ("add",), "d2"), ("ddr of four", False, ("replace", "d1"), "d1"),
                                         ("recovered", False, ("replace", "d1"), "new")):
            for late in (False, True):
                points = next(n for n in range(1, 160) if not self.dies_at(layout, words, n, did, full=full, late=late))
                self.assertGreater(points, 8, "it did several things")

    def test_an_old_half_of_a_mirror_has_the_name_of_a_zone(self):
        """That of a replaced drive whose zones got new arrays since, or that of an earlier disk of the command in a zone that is being opened."""
        for layout, did in (("two", "d0"), ("three", "d1")):
            machine = self.machine(layout, False)
            machine.lose(DISK[did])
            machine.command("replace", did, NEW)
            machine.command("add", OTHER)
            for half in ("runs", "stopped", "waits"):
                times = self.old_half(machine, ("add",), THIRD, [], half, (layout, did, "was replaced"), before=[did])
                self.assertLessEqual({0, 1} if layout == "two" else {1}, {int(idx) for idx in times}, half)
        opened = set()
        for point in range(1, 40):
            machine = self.machine("three", False)
            if not machine.stopped_at(point, "add", NEW):
                break
            ready = {step["zone_idx"] for step in machine.state["pending_add"]["steps"] if step.get("open", {}).get("phase") == "wiped"} - opened
            for half in ("runs", "stopped") if ready else ():
                self.assertEqual({int(idx) for idx in self.old_half(machine, ("add",), OTHER, [THIRD], half, ("three", "moved at", point))}, ready)
            opened |= ready
        self.assertEqual(opened, {2, 3})

    def test_the_new_disk_was_away_for_a_moment(self):
        """A cable was loose. Every zone that has the disk gets it back, and only then the next one is emptied."""
        for layout, full, start in (("three", False, None), ("three", True, None), ("three", False, "late"), ("two", False, None), ("once ddr", False, "at once"),
                                    ("ddr of three", False, None), ("ddr of four", False, "late"), ("recovered", False, None), ("recovered ddr", False, "at once"),
                                    ("odd size", False, None)):
            for words in (("add",), ("replace", "d1")):
                points = next(n for n in range(1, 160) if not self.away(layout, words, n, full=full, start=start))
                self.assertGreater(points, 8, "it did several things")

    def test_drives_lose_contact_for_a_moment_one_after_the_other(self):
        """In a pool that has one zone for all drives: the next one has two of them only, and goes on with the other."""
        for did, drives, disk in (("d1", ["d0", "d2"], NEW), ("d0", ["d1", "d3"], NEW), ("d1", ["d0", "d2"], OTHER), ("d0", ["d1", "d2"], OTHER)):
            times = [*iter(lambda points=itertools.count(1): self.blinks(("replace", did), next(points), drives, disk, layout="once ddr", full=False), None)]
            self.assertIn(True, times)

    def test_a_drive_has_dropped_out_of_one_zone_when_a_lost_one_is_replaced(self):
        """While the other zone is emptied, nothing shows that the drive works, so that zone is built again without it. That needs no second run."""
        machine = self.machine("recovered ddr", False)
        self.assertTrue(machine.put_out(zone_path(0), part_path(DISK["d3"], 1)))
        machine.lose(DISK["d0"])
        machine.command("replace", "d0", NEW)
        self.assertEqual([sorted(m["drive_id"] for m in zone["members"]) for zone in machine.state["zones"]], [["d1", "d2", "d3", "d4"], ["d1", "d2", "d4"]])
        self.assert_right(machine, ["d3"], "recovered ddr", there=True)

    def test_an_array_is_made_again_for_another_disk(self):
        """The first disk has a slice of an array that Btrfs never got. The second run can be cut off anywhere, and the machine starts with both disks attached (Machine.offers)."""
        def cut_off(point):
            machine = self.machine("three", False)
            machine.stopped_at(point, "add", NEW)
            return machine

        def is_built(machine, kind):
            return any((step.get(kind) or {}).get("phase") == "wiped" and zone_path(step["zone_idx"]) not in machine.used
                       for step in (machine.state.get("pending_add") or {"steps": []})["steps"])
        for kind in ("widen", "open"):
            first, second = next(point for point in range(1, 80) if is_built(cut_off(point), kind)), 1
            while (machine := cut_off(first)).stopped_at(second, "add", OTHER):
                second += 1
            with self.subTest(kind=kind):
                self.assertGreater(second, 20, "it did several things")
                self.assert_right(machine, [], (kind, first))

    def test_two_zones_are_about_to_join_the_filesystem(self):
        """The new array of the second zone is ready when the add is cut off. The new disk dies, and the next one takes its places as far as the first zone. Then
        another drive dies, and the array that Btrfs does not use yet has failed. It has no data. A third disk goes on, and can be cut off anywhere, too."""
        def cut_off(machine, disk, point):
            machine.stopped_at(point, "add", disk)
            return machine

        def at_the_second(machine):
            return replacing.rebuilt_zones(machine.state, "wiped") == [1] and zone_path(1) not in machine.used
        first = next(filter(at_the_second, (cut_off(self.machine("three", False), NEW, point) for point in range(1, 90))))
        first.lose(NEW)
        first = next(filter(at_the_second, (cut_off(copy.deepcopy(first), OTHER, point) for point in range(1, 90))))
        for did, start in itertools.product(("d1", "d2"), (None, "without it", "with it")):
            both = 0
            for point in range(1, 60):
                machine = copy.deepcopy(first)
                machine.lose(DISK[did])
                if not machine.stopped_at(point, "add", THIRD):
                    break
                both, what = both + (len(replacing.rebuilt_zones(machine.state, "wiped")) == 2), (did, "dies, killed at", point, "after", machine.commands[-1:], start)
                with self.subTest(what):
                    if start:
                        machine.restart(back=start == "with it")
                    machine.command("add", THIRD)
                    self.assert_right(machine, [did], what, there=None if start == "with it" else False)
            self.assertGreater(both, 4, "it was cut off at the first zone")

    def test_a_check_begins_when_a_slice_is_to_be_exchanged(self):
        """The zone has its redundancy all the time."""
        for layout, words in (("three", ("replace", "d1")), ("two", ("replace", "d0")), ("ddr of four", ("replace", "d2"))):
            for nth in itertools.count(1):
                machine = self.machine(layout, False)
                machine.check_begins = nth
                machine.command(*words, NEW)
                if machine.exchanged < nth:
                    break
                with self.subTest(layout=layout, nth=nth):
                    self.assert_right(machine, [], (layout, nth))
            self.assertGreater(nth, 1, "a slice was exchanged")

    def test_a_pool_of_three_drives(self):
        for did in ("d0", "d1", "d2"):
            for start in (None, "without them", "with them"):
                self.histories("three", [did], start=start)

    def test_a_full_pool_of_three_drives(self):
        for did in ("d0", "d2"):
            for start in (None, "with them"):
                self.histories("three", [did], start=start, full=True)

    def test_a_pool_of_two_drives(self):
        for full in (False, True):
            for did in ("d0", "d1"):
                self.histories("two", [did], full=full)

    def test_a_pool_that_survives_two_failures(self):
        for did in ("d0", "d2"):
            for start in (None, "with them"):
                self.histories("ddr of four", [did], start=start)
        self.histories("ddr of three", ["d2"])

    def test_a_zone_that_is_opened_can_do_without_one(self):
        for start in (None, "without them", "with them"):
            self.histories("once ddr", ["d2"], start=start)

    def test_zones_that_were_built_again_once(self):
        for full in (False, True):
            for did in ("d0", "d2"):
                self.histories("recovered", [did], full=full)
        self.histories("recovered", ["d0"], disk=OTHER)

    def test_the_command_goes_on_before_md_has_noticed_the_loss(self):
        for layout, did, full in (("three", "d0", False), ("two", "d0", True), ("ddr of four", "d3", False), ("recovered", "d2", False)):
            self.histories(layout, [did], full=full, late=True)

    def test_nothing_is_lost(self):
        """The command is killed all the same, and goes on with the same disk or another one."""
        for disk in (NEW, OTHER):
            for layout, full in (("recovered", False), ("recovered", True), ("once ddr", False)):
                self.histories(layout, [], full=full, disk=disk)
        for layout in ("three", "once ddr", "ddr of four"):  # after the restart there can be an array of those old slices that were not cleared yet, without a drive of this zone alone
            self.histories(layout, [], start="late")

    def test_another_disk_takes_over(self):
        for layout, did, start in (("three", "d0", None), ("three", "d2", None), ("ddr of four", "d3", None), ("once ddr", "d3", None),
                                   ("three", "d0", "without them"), ("ddr of four", "d1", "without them")):
            self.histories(layout, [did], disk=OTHER, start=start)

    def test_a_drive_that_comes_late_is_not_lost(self):
        """After a restart md can have started the new array without it. d0 is in this zone only."""
        for layout in ("three", "once ddr", "ddr of four"):
            looked = 0
            for point in range(1, 120):
                machine = self.machine(layout, False)
                if not machine.stopped_at(point, "add", NEW):
                    break
                if zone_path(0) in machine.used or machine.nothing_new:
                    continue
                looked, what = looked + 1, (layout, "killed at", point, "after", machine.commands[-1:])
                machine.restart(back=False, started="late", behind=DISK["d0"])
                with self.subTest(what):
                    machine.command("add", NEW)
                    self.assert_right(machine, [], what)
                    self.assert_zones(machine, self.zones_without_a_loss(layout, ("add",), False), [], what)
            self.assertGreater(looked, 4, "d0's zone was emptied")

    def test_the_next_disk_can_be_the_only_one_left_in_a_zone_that_was_opened(self):
        """The first disk opened the zone and died. The command goes on with another one and is killed, and md fills its slice. Then an old drive dies, too. The
        zone does not list the slice of the next disk yet, which has all of its data."""
        for layout, first in (("three", 17), ("three", 28), ("recovered", 17)):
            alone = 0
            for second in range(1, 60):
                machine = self.machine(layout, False)
                self.assertTrue(machine.stopped_at(first, "add", NEW))
                machine.lose(NEW)
                if not machine.stopped_at(second, "add", OTHER):
                    break
                for md in sorted(machine.used):
                    machine.wait(md)
                if machine.nothing_new or not machine.survives(NEW, DISK["d2"]):
                    continue
                machine.lose(DISK["d2"])
                alone, what = alone + 1, (layout, first, "and", second, "after", machine.commands[-1:])
                with self.subTest(what):
                    machine.command("add", OTHER)
                    self.assert_right(machine, ["d2"], what)
            self.assertGreater(alone, 2, "the next disk was the only one")

    def test_the_command_is_killed_again(self):
        for layout, words, first, lost, full in (("three", ("add",), 23, "d0", False), ("three", ("add",), 9, "d2", True), ("three", ("replace", "d1"), 2, "d2", False),
                                                 ("once ddr", ("add",), 12, "d2", False), ("two", ("add",), 7, "d0", False)):
            for start, disk in ((None, OTHER), ("without them", OTHER), ("with them then", NEW)):
                self.killed_twice(layout, words, first, lost, full=full, start=start, disk=disk)

    def test_one_slice_of_a_drive_is_bad(self):
        for words, did, idx, full in ((("add",), "d1", 0, False), (("add",), "d1", 1, True), (("replace", "d1"), "d2", 1, False)):
            self.bad_slice("three", words, did, idx, full=full)

    def test_two_drives_are_lost(self):
        for layout, lost in (("ddr of four", ["d0", "d2"]), ("ddr of four", ["d2", "d3"]), ("ddr of three", ["d1", "d2"])):
            for start in (None, "with them"):
                self.histories(layout, lost, start=start)


def drive(did, *parts, **more):
    """A drive on /dev/<did>, with a slice for each (number, zone) or (number, zone, further keys)."""
    return {"drive_id": did, "path": f"/dev/{did}", "status": "online", **more,
            "partitions": [{"part_num": num, "part_path": f"/dev/{did}p{num}", "partuuid": f"{did}-{num}", "zone_idx": zone, **(extra[0] if extra else {})}
                           for num, zone, *extra in parts]}


def zone(idx, *members, level="raid5"):
    """A zone with these slices, each given as "d0p1"."""
    return {"zone_idx": idx, "md_path": zone_path(idx), "raid_level": level, "raid_devices": len(members),
            "members": [{"drive_id": name.split("p")[0], "part_path": f"/dev/{name}", "part_num": int(name.split("p")[1])} for name in members]}


def pending(steps=(), **more):
    return {replacing.KEY: {"old_id": "d1", "new_id": "d8", "previous_ids": ["d7"], "steps": list(steps), "done": [], **more}}


class Changing(io.RawIOBase):
    """A file in sysfs with one content for each read, the last one for all that follow."""
    def __init__(self, texts):
        super().__init__()
        self.texts, self.place = list(texts), 0

    def readable(self):
        return True

    def readinto(self, buffer):
        text = (self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]).encode()[self.place:]
        buffer[:len(text)] = text
        self.place += len(text)
        return len(text)


class RuleTests(unittest.TestCase):
    def test_a_drive_is_lost_when_it_is_away_or_md_uses_it_nowhere(self):
        """One whose slice was put out of one array is still good. An array that does not run says nothing, nor does one that is being built again."""
        state = {"pool": POOL, "drives": [drive(f"d{n}", status="failed" if n == 3 else "online") for n in range(7)],
                 "zones": [zone(0, "d0p1", "d1p1", "d2p1"), zone(1, "d1p2", "d2p2"), zone(2, "d0p3", "d5p3"), zone(3, "d0p4", "d6p4")],
                 **pending([{"zone_idx": 3, "widen": {"phase": "evacuated"}}])}
        active = {zone_path(0): {"/dev/d0p1", "/dev/d2p9"}, zone_path(1): {"/dev/d1p2"}, zone_path(2): set()}
        with mock.patch.object(ext, "read_md_state", lambda md: {"present": md != zone_path(3)}):
            self.assertEqual(ext.dropped_out(state, lambda md, strict: active[md], lambda path: path != "/dev/d4"), {"d2", "d3", "d4"})

    def test_the_array_of_a_zone_that_was_emptied_says_nothing_about_its_drives(self):
        """After a restart it can be made of the old slices that were not cleared yet, or lack a drive that came late. Whoever builds it again knows that it holds
        no data, also when the command was cut off at the last step."""
        widen = {"path": "recreate"}
        state = {"pool": POOL, "drives": [drive("d0"), drive("d1")], "zones": [zone(0, "d0p1", "d1p1"), zone(1, "d1p2")], **pending([{"zone_idx": 0, "widen": widen}])}
        active = {zone_path(0): {"/dev/d1p1"}, zone_path(1): {"/dev/d1p2"}}
        for phase, known, lost in (("decided", None, {"d0"}), ("evacuated", None, set()), ("created", None, set()), ("wiped", None, {"d0"}), ("wiped", 0, set())):
            widen["phase"] = phase
            with self.subTest(phase=phase, known=known), mock.patch.object(ext, "read_md_state", return_value={"present": True}):
                self.assertEqual(ext.dropped_out(state, lambda md, strict: active[md], lambda path: True, known), lost)

    def test_a_lost_place_is_not_filled_while_btrfs_moves_the_zones_data(self):
        state, step = {"mountpoint": "/mnt"}, {"widen": {"path": "recreate", "phase": "decided"}}
        busy = TranscendSysError("Btrfs is at work")
        with mock.patch.object(ext, "read_md_state", return_value={"present": True}), mock.patch.object(ext, "registered", return_value=True), \
                mock.patch.object(removal, "_verify_recovery_fs_idle", side_effect=[None, busy]) as idle:
            look = lambda active: ext._lost_member(state, zone(0, "d0p1", "d1p1"), step, lambda md, strict: active)
            self.assertIsNone(look({"/dev/d0p1", "/dev/d1p1"}))
            idle.assert_not_called()
            self.assertEqual(look({"/dev/d0p1"})["drive_id"], "d1")
            with self.assertRaises(TranscendSysError):
                look({"/dev/d0p1"})

    def test_a_zone_whose_array_is_gone_has_lost_no_member(self):
        """It was emptied, and its array was stopped. Which of its drives md had in it cannot be told any more."""
        gone = mock.Mock(side_effect=TranscendSysError("no such array"))
        with mock.patch.object(ext, "read_md_state", return_value={"present": False}):
            self.assertIsNone(ext._lost_member({"mountpoint": "/mnt"}, zone(0, "d0p1", "d1p1"), {"widen": {"path": "recreate", "phase": "decided"}}, gone))

    def test_what_was_planned_for_the_end_is_dropped_with_a_lost_drive(self):
        """The planned tails have the lost drive's. The disk of this command, or an earlier one of it, does not count as lost: the command is about that one."""
        for lost, left in ({"d2"}, ["d0", "d7", "d8"]), ({"d7", "d8", "d2", "d0"}, ["d7", "d8"]), ({"d7", "d8"}, None):
            state, step = {"pool": POOL}, {"zone_idx": 6, "member_ids": ["d0", "d2", "d7", "d8"]}
            journal = pending(new_tails=["planned"])[replacing.KEY]
            with self.subTest(lost=lost), mock.patch.object(ext, "dropped_out", return_value=lost):
                ext._open_without_lost(state, step, journal, dict.fromkeys(("active_md_members", "drive_present")), None)
                self.assertEqual((step["member_ids"], journal["new_tails"]), (left, []) if left else (["d0", "d2", "d7", "d8"], ["planned"]))
        journal = pending(new_tails=["planned"])[replacing.KEY]
        with mock.patch.multiple(ext, _take_over=mock.DEFAULT, leave_zone=mock.DEFAULT, recovery_names=mock.DEFAULT) as done:
            self.assertTrue(ext._fill_lost_place({"pool": POOL}, zone(0, "d0p1", "d1p1", "d2p1"), {"drive_id": "d2"}, {"part_num": 1}, journal, "/dev/d8p1", {"drive_present": None}))
        self.assertEqual((done["_take_over"].call_count, done["leave_zone"].call_count, journal["new_tails"]), (1, 1, []))

    def test_only_the_partitions_that_were_to_be_deleted_are_forgotten(self):
        tail = lambda did, num: {"drive_id": did, "part_num": num, "part_path": f"/dev/{did}p{num}", "start_byte": 0, "span_bytes": 1}
        state = {"drives": [drive("d0", (1, 0), (2, None)), drive("d1", (2, None))], "unprotected_tails": [tail("d0", 2), tail("d1", 2), tail("d0", 1)]}
        ext._forget_deleted(state, {("d0", 2, "d0-2"), ("d1", 2, "another GUID")})
        self.assertEqual([[p["part_num"] for p in d["partitions"]] for d in state["drives"]], [[1], [2]])
        self.assertEqual(state["unprotected_tails"], [dict(tail("d0", 2), part_num=None, part_path=None), tail("d1", 2), tail("d0", 1)])

    def test_a_zone_that_was_given_up_is_not_widened_by_another_disk_either(self):
        """An opening that was given up can still be done with the next disk."""
        steps = [{"kind": kind, "zone_idx": idx, "part_num": idx + 1} for idx, kind in enumerate(("widen", "widen", "unlock"))]
        state = {"pool": POOL, "zones": [zone(0, "d0p1", "d1p1"), zone(1, "d0p2", "d1p2")]}
        journal, record, saved = pending(steps)[replacing.KEY], drive("d8", (1, None), (2, None), (3, None)), []
        with mock.patch.multiple(ext, _occupants_online=lambda *_: {}, _bind_slot_receipts=lambda *_: {}, run_cmd=mock.DEFAULT, require_names=mock.DEFAULT,
                                 _widen_or_open=lambda _state, it, step, *_: (it, "d8") if step["zone_idx"] == 0 else (None, None)):
            ext._apply_replace_zones(pool=POOL, state=state, journal=journal, parts=["a", "b", "c"], drive_rec=record, state_dir="/s",
                                     helpers={"save_state": lambda *_: saved.append(json.dumps(journal))})
        self.assertEqual((journal["steps"], journal["done"], len(saved)), ([steps[0], steps[2]], [0, 2], 3))
        self.assertEqual([part["zone_idx"] for part in record["partitions"]], [0, None, None])

    def test_md_can_change_a_state_while_it_is_read(self):
        """Python reads a file until nothing more comes. sysfs answers the second read with what is behind that place in the new state (measured)."""
        for texts, role in ((("spare,replacement\n", "in_sync,replacement\n"), "replacement"), (("in_sync\n", "faulty,blocked\n"), "in_sync"), (("faulty\n", "faulty,blocked\n"), "faulty")):
            with self.subTest(texts), mock.patch.object(storage, "open", create=True, side_effect=lambda *_, **__: io.TextIOWrapper(io.BufferedReader(Changing(texts)))):
                self.assertEqual(storage.md_member_role("/dev/md9", "/dev/d1p1"), role)
                self.assertEqual(storage.member_words(Path("/sys/block/md9/md/dev-d1p1")), set(texts[0].strip().split(",")))

    def test_a_new_disk_takes_the_place_of_a_slice_that_a_zone_lacks_only_when_nothing_else_is_wrong(self):
        idle, two = {"present": True, "sync_action": "idle"}, {"/dev/d0p1", "/dev/d1p1"}
        reserved = zone(0, "d0p1", "d1p1", "d2p1")
        reserved["members"][2]["quarantined_slot"] = True
        for live, active, where, right in ((idle, two, None, True), (idle, {"/dev/d0p1"}, None, True), (idle, two | {"/dev/d2p1"}, None, False),
                                           (idle, {"/dev/d0p1", "/dev/x1"}, None, False), (dict(idle, sync_action="recover"), two, None, False),
                                           (dict(idle, present=False), two, None, False), (idle, two, reserved, False)):
            with self.subTest(live=live, active=active, reserved=bool(where)):
                self.assertEqual(ext._has_a_place(where or zone(0, "d0p1", "d1p1", "d2p1"), lambda md: live, lambda md, strict: active), right)

    def test_either_of_two_lost_drives_can_be_replaced_first(self):
        """Each one is missing in a zone that the other one's new disk widens. A working drive is only replaced in a pool that lacks nothing."""
        zones = [dict(zone(idx, *members), start_byte=GPT_HEAD_BYTES + idx * 64 * MIB, span_bytes=64 * MIB)
                 for idx, members in enumerate((("d0p1", "d2p1", "d3p1"), ("d1p2", "d2p2", "d3p2")))]
        state = {"pool": POOL, "drives": [drive(f"d{n}") for n in range(4)], "zones": zones}
        active = {zone_path(0): {"/dev/d2p1", "/dev/d3p1"}, zone_path(1): {"/dev/d2p2", "/dev/d3p2"}}

        def check(old, online):
            ext._preflight_replace_zones(pool=POOL, state=state, old_id=old, old_online=online, real_new=NEW, size_bytes=1024 * MIB, other_live_parts=set(),
                                         read_md_state_fn=lambda md: {"present": True, "sync_action": "idle", "degraded": 1}, active_md_members_fn=lambda md, strict: active[md])
        for old in ("d0", "d1"):
            check(old, False)
        with self.assertRaisesRegex(TranscendSysError, "^cannot replace live member d2: "):
            check("d2", True)

    def test_a_slice_that_an_array_lacks_was_not_put_out(self):
        """One that is faulty was. One that no array has, and that cannot be read, cannot be used either."""
        unreadable = TranscendSysError("wipefs: error: /dev/b1: Input/output error")
        for role, found, right in (("faulty", "one", True), ("faulty", unreadable, True), (None, "one", False), (None, None, False), ("in_sync", unreadable, False), (None, unreadable, True)):
            with self.subTest(role=role, found=found), mock.patch.object(removal, "_member_md", side_effect=[found]), \
                    mock.patch.object(ops, "md_member_role", side_effect=lambda md, part: role if (md, part) == ("/dev/md7", "/dev/b1") else self.fail(md)):
                self.assertIs(ops._put_out("/dev/b1", "/dev/md7"), right)

    def test_a_planned_array_is_one_that_md_has_built(self):
        """md goes on with it when the command was cut off. Until the last member is filled, a RAID5 is lost with any one of the others."""
        parts = ["/dev/a1", "/dev/b1", "/dev/c1"]
        for uuid, used, active, then, answer in (("u", False, parts, "in_sync", "planned"), ("u", False, parts, "faulty", None), ("u", False, parts, "spare", None),
                                                 ("u", False, parts[:2], None, None), ("another", False, parts, None, None), ("u", True, parts, None, "registered")):
            roles = dict.fromkeys(parts, "in_sync") | {"/dev/c1": "spare"}
            wait = mock.Mock(side_effect=lambda md: roles.update({"/dev/c1": then}))
            with self.subTest(uuid=uuid, used=used, then=then), mock.patch.multiple(
                    ext, read_md_state=lambda md: {"present": True, "real_dev": "/dev/md7"}, array_uuid=lambda op, md: uuid, registered=lambda mnt, md: used,
                    wait_md_idle=wait, md_member_role=lambda md, part: roles[part]):
                self.assertEqual(ext.array_at("/dev/md/x", parts, "u", "/mnt", lambda md, strict: set(active)), answer)
            self.assertEqual(wait.mock_calls, [mock.call("/dev/md7")] if then else [], "there is nothing to wait for in any other array")

    def test_a_new_disk_that_dropped_out_is_told_at_the_end(self):
        """In zones that list it. An array that does not run says nothing about the disk."""
        state = {"pool": POOL, "zones": [zone(0, "d0p1", "d1p1", "d2p1"), zone(1, "d0p2", "d1p2"), zone(2, "d1p3", "d2p2")]}
        both = {"d0p1", "d1p1"}
        for first, last, out in ((both | {"d2p1"}, {"d1p3", "d2p2"}, None), (both | {"d2p1"}, {"d1p3"}, "2"), (both, set(), "0, 2"), (None, {"d2p2"}, None), (both, None, "0")):
            in_service = {zone_path(0): first, zone_path(1): {"d0p2"}, zone_path(2): last}
            with self.subTest(first=first, last=last), mock.patch.object(ext, "members_in_service", in_service.__getitem__):
                try:
                    self.assertIsNone(ext.require_new_disk(state, drive("d2"), "add"))
                    self.assertIsNone(out)
                except TranscendSysError as error:
                    self.assertEqual(str(error), f"the add is complete, but /dev/d2 (as d2) has dropped out of zone {out} since: see the kernel log. To put another disk in its "
                                                 "place, run `replace --old d2 --new <disk>`")

    def test_a_new_array_that_lacks_a_disk_is_not_used(self):
        """One can fail while md builds the array, which takes hours."""
        for there, lacking in (({"a1", "b1", "c1"}, None), ({"a1", "b1"}, "/dev/c1"), ({"c1"}, "/dev/a1, /dev/b1"), (set(), "all"), (None, "all")):
            done = mock.Mock(**{"look.return_value": there})
            with self.subTest(there=there), mock.patch.multiple(
                    storage, running_arrays_holding=lambda parts: [], run_cmd=mock.DEFAULT, _created_array=lambda *_: "/dev/md7", bind_md_name=mock.DEFAULT,
                    wait_md_idle=done.wait, members_in_service=done.look):
                try:
                    self.assertEqual((storage.create_md_zone("/dev/md/x", "raid5", ["/dev/a1", "/dev/b1", "/dev/c1"]), lacking), ("/dev/md7", None))
                except TranscendSysError as error:
                    self.assertRegex(str(error), "^md could not build /dev/md7\\. " if lacking == "all" else f"^md built /dev/md7 without {lacking}\\. ")
                    self.assertRegex(str(error), "with another disk if it is the new one. If it is a drive that the pool has already, .* unplug that drive first[.] Do not unplug it if .*: copy the files ")
            self.assertEqual(done.mock_calls, [mock.call.wait("/dev/md7"), mock.call.look("/dev/md7")])

    def test_a_zone_is_not_emptied_for_a_disk_that_has_failed(self):
        """It takes hours, and the data would be in zones that can lack that disk already. It does not matter when the zone is empty."""
        state = {"pool": POOL, "drives": [drive("d0"), drive("d1"), drive("d2")], "zones": [zone(0, "d0p1", "d1p1", "d2p1"), zone(1, "d0p2", "d1p2")],
                 **pending([{"zone_idx": 1, "widen": {"path": "recreate", "phase": "decided"}}])}
        both, all_three = {"/dev/d0p1", "/dev/d1p1"}, {"/dev/d0p1", "/dev/d1p1", "/dev/d2p1"}
        for present, active, uncertain, used, emptied in ((True, all_three, False, True, True), (False, all_three, False, True, False), (True, both, False, True, False),
                                                          (True, both, True, True, False), (False, both, True, False, None)):
            with self.subTest(present=present, active=active, used=used), mock.patch.multiple(
                    ops, _registered=lambda mnt, md: used, _drive_present=lambda path: present or path != "/dev/d2",
                    _active_md_members=lambda md, strict: active if md == zone_path(0) else {"/dev/d0p2", "/dev/d1p2"}, evacuate_btrfs_device=mock.DEFAULT) as done, \
                    mock.patch.object(ext, "read_md_state", return_value={"present": True}):
                try:
                    self.assertTrue(ops._widen_evacuate(state, state["zones"][1], "/mnt", {"new_id": "d2", "transition": None}, uncertain))
                except TranscendSysError as error:
                    self.assertRegex(str(error), "^the new disk has dropped out, so zone 1 was not emptied for it")
                    self.assertFalse(emptied is not False)
                self.assertEqual(done["evacuate_btrfs_device"].called, bool(emptied))

    def test_a_new_disk_that_is_out_of_service_gets_its_places_back(self):
        """In each zone that lists it, and md gets one try in each: with a bad slice the command would never end otherwise. One that md is filling is only waited for.
        The user hears at once when md could not fill it: then the next zones are emptied, for hours, into one that lacks the disk."""
        told, add = [["--manage", "--fail"], "wait"], ["names", ["--zero-superblock", "--force"], ["--manage", "--add"]]
        for role, done, filled in (("in_sync", [], True), (None, [*told, *add, "wait"], True), ("faulty", [*told, ["--manage", "--remove"], *add, "wait"], True),
                                   ("spare", [*told, "wait"], True), (None, [*told, *add, "wait"], False), ("spare", [*told, "wait"], False)):
            state, roles, seen, tried = {"zones": [zone(0, "d0p1", "d1p1"), zone(1, "d0p2", "d1p2", "d2p2")]}, {"/dev/d2p2": role}, [], set()

            def wait(md):
                seen.append("wait")
                if filled and seen.count("wait") == 2:
                    roles["/dev/d2p2"] = "in_sync"

            def run(argv, check=True):
                self.assertFalse(check, f"{argv} can end the command")
                seen.append([argv[1], argv[3] if argv[1] == "--manage" else argv[2]])
                if argv[3] == "--remove":
                    roles["/dev/d2p2"] = None
            with self.subTest(role=role, filled=filled), mock.patch.multiple(ext, run_cmd=run, wait_md_idle=wait, md_member_role=lambda md, part: roles[part],
                                                                             has_failed=lambda md: False, require_names=lambda _state, _cleared=(): seen.append("names")), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                for _ in range(2):
                    ext._give_back(state, "d2", tried)
                self.assertEqual((seen, tried), (done, {1} if done else set()))
                self.assertEqual(said.getvalue(), "" if filled else "zone 1 goes on without the new disk: md could not fill /dev/d2p2 again. See the kernel log\n")

    def test_what_is_left_of_a_zone_that_was_emptied_is_no_reason_to_refuse(self):
        """Its array has no data and is built again. When the command was cut off at the last step, only Btrfs can tell whether it has the new array already."""
        failed, other = f" has failed: {ops.FAILURE}", "leads to .*, which holds none of the zone's partitions"
        own, lost, foreign, elsewhere = ["/dev/d1p1"], ["/dev/d2p1"], ["/dev/x1"], "elsewhere"  # Btrfs uses an array that has no zone's name: perhaps this zone's own
        for phase, held, fails, mounted, used, trouble in (
                ("decided", lost, False, True, elsewhere, other), ("wiped", lost, False, True, elsewhere, other), ("evacuated", lost, False, True, elsewhere, None),
                ("decided", own, True, True, True, failed), ("decided", own, True, True, False, None), ("evacuated", own, True, True, False, None), ("created", own, True, True, False, None),
                ("wiped", own, True, True, False, None), ("wiped", own, True, True, True, failed), ("wiped", own, True, False, False, failed),
                ("evacuated", own, False, True, False, None), ("evacuated", lost, False, True, False, None), ("wiped", lost, True, True, False, None),
                ("evacuated", foreign, False, True, False, other), ("evacuated", foreign, True, True, False, other), ("decided", lost, False, True, True, other)):
            state = {"pool": POOL, "mountpoint": "/mnt", "zones": [zone(0, "d0p1", "d1p1")], "drives": [], **pending([
                {"zone_idx": 0, "kind": "widen", "part_num": 1, "widen": {"path": "recreate", "phase": phase}}])}
            with self.subTest(phase=phase, held=held, fails=fails, mounted=mounted, used=used), mock.patch.object(ops.rebuild_alias, "running_members", lambda md: held), \
                    mock.patch.multiple(ops, has_failed=lambda md: fails, _registered=lambda mnt, md: used is True, _is_mounted=lambda mnt: mounted,
                                        left_beside=lambda _state, idx: lost, nameless=lambda _state: ["/dev/md9"] if used == elsewhere else []):
                found = ops._array_trouble(state, state["zones"][0])
                self.assertRegex(found, trouble) if trouble else self.assertIsNone(found)
                if phase == "wiped" and not found:  # the zone before it can be in this sub-step again, when another disk goes on
                    state["pending_replace"]["steps"].insert(0, {"zone_idx": 1, "kind": "widen", "part_num": 2, "widen": {"path": "recreate", "phase": phase}})
                    self.assertIsNone(ops._array_trouble(state, state["zones"][0]))

    def test_nor_is_what_a_remove_or_a_repair_has_emptied(self):
        """Another drive dies while md builds the new array, which fails then. Btrfs can tell that it does not use the array. Where it cannot, the zone counts as failed."""
        failed, missing = f" has failed: {ops.FAILURE}", TranscendSysError("a device is missing")
        remove, repair, reclaim = {"pending_remove": {"zone_idx": 0}}, {"pending_reprotect": {"zone_idx": 0}}, {"pending_reclaim": {"zone_idx": 0, "fallback": {"zone_idx": 0}}}
        for journal, answer, others, mounted, trouble in (
                (remove, [False], [], True, None), (repair, [False], [], True, None), (reclaim, [False], [], True, None), (remove, [True], [], True, failed),
                (repair, [True], [], True, failed), (remove, [False], ["/dev/md9"], True, failed), (repair, missing, [], True, failed), (remove, [False], [], False, failed),
                ({}, [False], [], True, failed), ({"pending_remove": {"zone_idx": 1}}, [False], [], True, failed), ({"pending_reclaim": {"zone_idx": 0}}, [False], [], True, failed)):
            state = {"pool": POOL, "mountpoint": "/mnt", "zones": [zone(0, "d0p1", "d1p1")], "drives": [], **journal}
            with self.subTest(journal=journal, answer=answer, others=others, mounted=mounted), mock.patch.object(ops, "_registered", side_effect=answer), \
                    mock.patch.multiple(ops, has_failed=lambda md: True, _is_mounted=lambda mnt: mounted, left_beside=lambda _state, idx: [], nameless=lambda _state: others), \
                    mock.patch.object(ops.rebuild_alias, "running_members", lambda md: ["/dev/d1p1"]):
                self.assertEqual(ops._array_trouble(state, state["zones"][0]), trouble)

    def test_a_zone_that_is_given_up_is_looked_up_by_its_label_first(self):
        """And each slice once more when the zone's arrays are stopped, right before it is cleared."""
        done, state = mock.Mock(), {"pool": POOL, "zones": [], "drives": []}
        with mock.patch.multiple(ext, require_names=done.look, stop_zone_arrays=done.stop, run_cmd=done.run):
            ext.give_up_zone(state, {"zone_idx": 4}, ["/dev/d0p1", "/dev/d1p1"])
        self.assertEqual([call[0] for call in done.mock_calls], ["look", "stop", "look", "run", "look", "run"])
        self.assertEqual(done.look.call_args_list, [mock.call(state), mock.call(state, ["/dev/d0p1"]), mock.call(state, ["/dev/d1p1"])])
        self.assertEqual([call.args[0][-1] for call in done.run.call_args_list], ["/dev/d0p1", "/dev/d1p1"])

    def test_the_names_are_looked_up_until_the_new_array_of_a_zone_is_made(self):
        """A disk can go, and another one get its name, while the old arrays are stopped."""
        done, state = mock.Mock(), {"pool": POOL, "zones": [], "drives": []}
        with mock.patch.multiple(ops, require_names=done.look, stop_zone_arrays=done.stop, create_md_zone=done.create):
            ops._create_widened(state, dict(zone(0, "d0p1"), span_bytes=1), zone(0, "d0p1", "d1p1"), {"transition": None, "level": "raid1", "new_uuid": "u"}, True)
        self.assertEqual([call[0] for call in done.mock_calls], ["look", "stop", "look", "create"])

    def test_and_until_the_array_of_a_new_zone_is_made(self):
        state, progress = {"pool": POOL, "mountpoint": "/mnt", "zones": [], "drives": []}, {"phase": "partitioned", "md_uuid": "u"}
        for uncertain, expected in ((False, ["look", "create"]), (True, ["stop", "look", "create"])):
            done = mock.Mock()
            with self.subTest(uncertain=uncertain), mock.patch.multiple(ext, require_names=done.look, stop_zone_arrays=done.stop, create_md_zone=done.create, run_cmd=mock.DEFAULT, array_at=lambda *_: None):
                ext._open_array(state, dict(zone(4, "d0p5", "d1p5"), raid_level="raid1", span_bytes=1), dict(progress), lambda: None, uncertain, None)
                self.assertEqual([call[0] for call in done.mock_calls], expected)

    def test_and_before_each_step_begins(self):
        """The step before can have taken hours, and disks can have got other names. Then the next zone is not even emptied."""
        done, state = mock.Mock(), {"pool": POOL, "zones": [zone(0, "d0p1", "d1p1"), zone(1, "d0p2", "d2p2")], "drives": []}
        journal = pending([{"zone_idx": 0, "kind": "slot", "part_num": 1}, {"zone_idx": 1, "kind": "widen", "part_num": 2}])[replacing.KEY]
        done.look.side_effect = (None, TranscendSysError("other names"))
        with mock.patch.multiple(ext, _occupants_online=lambda *_: {}, _bind_slot_receipts=lambda *_: {0: None}, _give_back=done.give, require_names=done.look,
                                 _tell_md=done.tell, _take_over=done.fill, _widen_or_open=done.widen), self.assertRaisesRegex(TranscendSysError, "^other names$"):
            ext._apply_replace_zones(pool=POOL, state=state, journal=journal, parts=["/dev/d8p1", "/dev/d8p2"], drive_rec=drive("d8", (1, None), (2, None)),
                                     state_dir="/state", helpers={"save_state": done.save})
        self.assertEqual([call[0] for call in done.mock_calls], ["give", "look", "tell", "fill", "save", "give", "look"])

    def test_btrfs_uses_an_array_that_has_no_zones_name(self):
        """After a restart an old half of a mirror can have it. An array of the zone that is being opened has a name as well, although no zone lists it yet."""
        state = {"pool": POOL, "mountpoint": "/mnt", "zones": [zone(0, "d0p1"), zone(1, "d0p2")]}
        names = {zone_path(0): "/dev/md7", zone_path(1): "/dev/md8", zone_path(2): "/dev/md9"}
        for steps, used, others in (([], [7, 8], []), ([], [8], []), ([], [7, 8, 9], ["/dev/md9"]), ([{"zone_idx": 2}], [7, 8, 9], []), ([{"zone_idx": 2}], [6, 7, 5, 9], ["/dev/md5", "/dev/md6"])):
            with self.subTest(steps=steps, used=used), mock.patch.object(ext.os.path, "realpath", lambda path: names.get(path, path)), \
                    mock.patch.object(ext, "btrfs_device_list", return_value=[(n, f"/dev/md{n}") for n in used]) as look:
                self.assertEqual(ext.nameless({**state, **(pending(steps) if steps else {})}), others)
                look.assert_called_once_with("/mnt", strict=True)

    def test_a_name_has_to_lead_to_the_slice_that_it_was_read_for(self):
        """Disks that were unplugged for a moment can have got each other's names. What lsblk does not report, and drives that have left, prove nothing."""
        own, other = f"{POOL}_d0_p1", f"{POOL}_d1_p1"
        for status, labels, wrong in (("online", {"/dev/d0p1": own, "/dev/d1p1": other}, None), ("online", {"/dev/d0p1": other, "/dev/d1p1": own}, "/dev/d0p1"),
                                      ("failed", {"/dev/d0p1": other}, "/dev/d0p1"), ("online", {"/dev/d1p1": own}, "/dev/d1p1"), ("online", {"/dev/d0p1": "EFI"}, "/dev/d0p1"),
                                      ("online", {"/dev/d0p1": None, "/dev/d1p1": ""}, None), ("online", {}, None), ("removed", {"/dev/d0p1": "EFI"}, None),
                                      ("replaced", {"/dev/d0p1": other}, None)):
            state = {"pool": POOL, "drives": [drive("d0", (1, 0), status=status), drive("d1", (1, 0))]}
            rows = [{"path": path, "partlabel": label} for path, label in labels.items()]
            with self.subTest(status=status, labels=labels), mock.patch.object(rebind, "_partition_inventory", return_value=rows):
                try:
                    self.assertIsNone(ext.require_names(state))
                    self.assertIsNone(wrong)
                except TranscendSysError as error:
                    self.assertRegex(str(error), f"^{wrong} is another partition now .* Run the command again. If it names a new disk, use the name that the disk has now$")

    def test_a_slice_that_is_cleared_next_counts_whatever_has_become_of_its_drive(self):
        """The pool can go on without the drive already, and another disk have its name."""
        for status, cleared, label, wrong in (("removed", 1, "EFI", True), ("replaced", 1, "EFI", True), ("failed", 1, "EFI", True), ("removed", 1, f"{POOL}_d0_p1", False),
                                              ("replaced", 1, None, False), ("removed", 2, "EFI", False), ("replaced", 2, "EFI", False)):
            state = {"pool": POOL, "drives": [drive("d0", (1, None), (2, None), status=status), drive("d1", (1, 0))]}
            with self.subTest(status=status, cleared=cleared, label=label), mock.patch.object(rebind, "_partition_inventory", return_value=[{"path": "/dev/d0p1", "partlabel": label}]):
                if wrong:
                    self.assertRaisesRegex(TranscendSysError, "^/dev/d0p1 is another partition now", ext.require_names, state, [f"/dev/d0p{cleared}"])
                else:
                    self.assertIsNone(ext.require_names(state, [f"/dev/d0p{cleared}"]))

    def test_a_partition_without_a_label_is_known_by_its_partuuid(self):
        """Another disk need not have labels. A PARTUUID that an unfinished command has planned is one of the pool's."""
        own, planned, foreign = (f"{digit * 8}-0000-4000-8000-000000000000" for digit in "abc")
        for saved, found, plan, there in ((own, own.upper(), None, True), (own, None, None, True), (own, foreign, None, False), (own, "0badcafe-01", None, False), (None, foreign, None, True),
                                          (own, planned, None, False), (own, planned, planned, True)):
            state = {"pool": POOL, "drives": [drive("d0", (1, 0))], "plan": plan}
            state["drives"][0]["partitions"][0]["partuuid"] = saved
            with self.subTest(saved=saved, found=found, plan=plan), mock.patch.object(rebind, "_partition_inventory", return_value=[{"path": "/dev/d0p1", "partlabel": None, "partuuid": found}]):
                if there:
                    ext.require_names(state)
                else:
                    self.assertRaisesRegex(TranscendSysError, "^/dev/d0p1 is another partition now", ext.require_names, state)

    def test_the_pool_never_ran_without_a_drive_of_a_new_array(self):
        """What was noted of the zone before does not count for it. Nor does the health check note what an array of old slices lacks."""
        noted = {"0": {"d0": 5}, "1": {"d1": 5}}
        state = {"pool": POOL, "zones": [zone(0, "d0p1", "d1p1"), zone(1, "d0p2", "d1p2")], service.KEY: dict(noted),
                 **pending([{"zone_idx": 0, "kind": "widen", "part_num": 1, "widen": {"path": "recreate", "phase": "evacuated"}}])}
        views, active = [{"degraded": 1, "real_dev": f"/dev/md{n}"} for n in (0, 1)], {"/dev/md0": {"/dev/d1p1"}, "/dev/md1": {"/dev/d0p2"}}
        self.assertEqual(service.record(state, views, active.get, 7), {service.KEY: {"1": {"d1": 5}}})
        with mock.patch.multiple(ops, stop_zone_arrays=mock.DEFAULT, create_md_zone=mock.DEFAULT, require_names=mock.DEFAULT):
            ops._create_widened(state, dict(state["zones"][0], span_bytes=1), state["zones"][0], {"transition": None, "level": "raid5", "new_uuid": "u"}, True)
        self.assertEqual(state[service.KEY], {"1": {"d1": 5}})

    def test_what_can_be_in_an_unfinished_array_beside_the_zones_slices(self):
        state = {"pool": POOL, "zones": [], **pending([{"zone_idx": 2, "part_num": 3}, {"zone_idx": 4, "part_num": 5}]),
                 "drives": [drive("d0", (1, 0), (4, None, {"left_zone": 2}), (5, None, {"left_zone": 4}), (6, None)), drive("d1", (1, 0)),
                            drive("d5", (2, None), status="replaced"), drive("d7", (3, None), (5, None)), drive("d8", (3, None), (5, None)), drive("d9", (9, None, {"left_zone": 2}))]}
        with mock.patch.object(ext, "own_label", lambda state, did, num: (did, num)), \
                mock.patch.object(ext, "partlabel_path", lambda did, num: None if did == "d9" else f"{did}p{num}"):
            self.assertEqual(ext.left_beside(state, 2), ["d0p4", "d5p2", "d7p3", "d8p3"])
            self.assertEqual(ext.left_beside(state, 4), ["d0p5", "d5p2", "d7p5", "d8p5"])
            del state[replacing.KEY]
            self.assertEqual(ext.left_beside(state, 2), ["d0p4", "d5p2"])

    def test_all_arrays_that_hold_a_zones_slices_are_stopped(self):
        """First those that wait for members: if one of them holds anything else, nothing is stopped. Then what has the zone's name, then those with other names. The name
        can still be reserved after that, for the old array of a drive that left before."""
        done = mock.Mock()
        with mock.patch.multiple(ext, left_beside=lambda state, idx: [f"beside {idx}"], stop_leftovers=done.leftovers, stop_md_zone=done.zone), \
                mock.patch.object(ops.rebuild_alias, "free_names", done.names):
            ext.stop_zone_arrays({}, 6, "/dev/md/x", ["/dev/d0p4"])
        self.assertEqual(done.mock_calls, [mock.call.leftovers(["/dev/d0p4"], ["beside 6"]), mock.call.zone("/dev/md/x"),
                                           mock.call.leftovers(["/dev/d0p4"], ["beside 6"], running=True), mock.call.names({}, ["/dev/md/x"])])

    def test_nothing_is_cleared_under_an_array_that_runs(self):
        """mdadm --zero-superblock --force does that (measured), and only then mdadm --create refuses."""
        with mock.patch.object(storage, "running_arrays_holding", side_effect=lambda parts: ["/dev/md5"] if "/dev/d1p1" in parts else []) as look, \
                mock.patch.object(storage, "run_cmd", side_effect=ZeroDivisionError) as run:
            for cleared in (False, True):
                with self.assertRaisesRegex(TranscendSysError, "^cannot create /dev/md/x: /dev/md5 runs with one of /dev/d0p1, /dev/d1p1$"):
                    storage.create_md_zone("/dev/md/x", "raid1", ["/dev/d0p1", "/dev/d1p1"], members_cleared=cleared)
            run.assert_not_called()
            with self.assertRaises(ZeroDivisionError):
                storage.create_md_zone("/dev/md/x", "raid1", ["/dev/d0p1", "/dev/d2p1"])
        self.assertEqual(look.call_count, 3)

    def test_an_array_that_is_not_used_leaves_nothing_behind(self):
        """The slices of lost drives and of earlier disks are cleared where they are there. Those of the others get a new array."""
        state = {"pool": POOL, "drives": [drive("d0", (3, 0), (4, None)), drive("d2", (3, None)), drive("d3", (3, None)), drive("d7", (5, None), (3, None)), drive("d8", (5, None))]}
        step = {"zone_idx": 6, "part_num": 5, "open": {"tails": {"d0": {"part_num": 4}, "d2": {"part_num": 3}, "d3": {"part_num": 3}}}}
        done = mock.Mock()
        with mock.patch.multiple(ext, stop_zone_arrays=done.stop, require_names=done.look, run_cmd=done.run):
            ext._leave_unused(state, step, pending()[replacing.KEY], {"d2", "d3"}, lambda path: path != "/dev/d3")
        self.assertEqual(done.mock_calls, [
            mock.call.stop(state, 6, zone_path(6), ["/dev/d0p4", "/dev/d2p3", "/dev/d3p3", "/dev/d7p5", "/dev/d8p5"]),
            *(call for part in ("/dev/d2p3", "/dev/d7p5") for call in (mock.call.look(state, [part]), mock.call.run(["mdadm", "--zero-superblock", "--force", part], check=False)))])
        self.assertEqual([part["part_path"] for d in state["drives"] for part in d["partitions"] if part.get("left_zone") == 6], ["/dev/d2p3", "/dev/d3p3"])

    def test_nor_does_it_cost_another_disk_anything(self):
        """A disk can get the name of a lost drive, or of an earlier disk of this command, while the array is stopped."""
        step = {"zone_idx": 6, "part_num": 5, "open": {"tails": {"d2": {"part_num": 3}}}}
        for name in ("/dev/d2p3", "/dev/d7p5"):
            for status in ("online", "failed", "removed", "replaced"):
                state = {"pool": POOL, "drives": [drive("d2", (3, None), status=status), drive("d7", (5, None), status=status), drive("d8", (5, None))]}
                with self.subTest(name=name, status=status), mock.patch.multiple(ext, stop_zone_arrays=mock.DEFAULT, run_cmd=mock.DEFAULT) as done, \
                        mock.patch.object(rebind, "_partition_inventory", return_value=[{"path": name, "partlabel": "data", "partuuid": "0badcafe-05"}]):
                    self.assertRaisesRegex(TranscendSysError, f"^{name} is another partition now", ext._leave_unused, state, step, pending()[replacing.KEY], {"d2"}, lambda path: True)
                    done["stop_zone_arrays"].assert_called_once()
                    self.assertNotIn(name, [call.args[0][-1] for call in done["run_cmd"].call_args_list])

    def test_nothing_is_stopped_or_cut_for_a_zone_that_is_only_planned(self):
        """What has the zone's name then is not of this command. With too few drives nothing is planned at all."""
        for phase, used in ((None, 0), ("planned", 0), ("partitioned", 1), ("created", 1), ("wiped", 1)):
            for left in (["d0", "d3"], ["d0"], []):
                state = {"pool": POOL, "mountpoint": "/mnt", "redundancy": "sdr", "zones": [], "unprotected_tails": [], **pending(),
                         "drives": [drive(did, size_bytes=1, status="removed" if did == "d2" else "online") for did in ("d0", "d2", "d3", "d8")]}
                step = {"zone_idx": 6, "part_num": 5, "start_byte": 0, "span_bytes": 1, "member_ids": [*left, "d2", "d8"]}
                if phase:
                    step["open"] = {"phase": phase, "new_id": "d8", "md_uuid": "u", "tails": {did: {"part_num": 1, "partuuid": "x", "delete": []} for did in (*left, "d2")}}
                saved, cut = [], []
                helpers = {"save_state": lambda *_: saved.append(json.dumps(step)), "active_md_members": None, "drive_present": lambda path: True,
                           "ensure_tail_partition": lambda d, *_, **__: cut.append(d["drive_id"])}
                with self.subTest(phase=phase, left=left), mock.patch.multiple(ext, _leave_unused=mock.DEFAULT, give_up_zone=mock.DEFAULT, registered=lambda *_: False,
                                                                                slice_of=lambda _state, did, num: did, opened_zone=mock.DEFAULT, _open_array=mock.DEFAULT) as done:
                    built = ext._unlock_step(state=state, step=step, journal=state[replacing.KEY], new_part="new", state_dir="/s", pool=POOL, helpers=helpers)
                    self.assertEqual((built, done["_leave_unused"].call_count, step["member_ids"]), (bool(left), used, [*left, "d8"]))
                    self.assertEqual(cut, left if phase in (None, "planned") and left else [])
                    self.assertEqual(bool(step["open"].get("phase")), bool(phase or left))


if __name__ == "__main__":
    unittest.main()
