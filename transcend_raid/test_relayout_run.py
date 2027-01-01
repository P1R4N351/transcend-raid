#!/usr/bin/env python3
"""The zone-split executor: `relayout` splits the zone its planner chose, a run killed after any command finishes on a
rerun or after a power cycle, and nothing that holds pool data is ever stopped, wiped or built over.

The pool has three drives. Zone 0 is on all of them; zone 1 is on d0 and d1 only, because d2 ends inside it. The split
cuts zone 1 where d2 ends, and d2 joins the piece below the cut. The fake kernel (test_resumable_steps.Kernel plus md
superblocks, holders, partition GUIDs and stable Btrfs device IDs) refuses the operations that would lose pool data,
and the saved state is checked against the Btrfs devices at every save.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from subprocess import CompletedProcess
from unittest import mock

import test_resumable_steps as rs
import transcend_math as tm
import transcend_ops as ops
import transcend_rebind as rebind
import transcend_relayout as planner
import transcend_relayout_journal as journaling
import transcend_relayout_run as run
from transcend_sys import TranscendSysError, part_path

MIB = 1024 * 1024
POOL = "trtest80"
MNT = "/tmp/mnt80"
FSID = "11111111-2222-3333-4444-555555555555"
DISK = {"d0": "/dev/loop1", "d1": "/dev/loop2", "d2": "/dev/loop3"}
Z0 = (4 * MIB, 64 * MIB)
Z1 = (68 * MIB, 128 * MIB)
TOP = Z1[0] + Z1[1]
KEY = journaling.KEY
Killed = rs.Killed


def md(idx):
    return f"/dev/md/{POOL}_z{idx}"


def part(did, num, extent, zone_idx):
    return {"part_num": num, "part_path": part_path(DISK[did], num), "partuuid": f"guid-{did}-{num}",
            "start_byte": extent[0], "span_bytes": extent[1], "zone_idx": zone_idx}


def pool_state(tail="unpartitioned", d2_end=132 * MIB):
    """d0 and d1 reach the top of zone 1; d2 ends at `d2_end`, inside it. d2's space above zone 0 is an unpartitioned
    tail (as `add` leaves it) or one partition (as `init` leaves it)."""
    drives = [{"drive_id": did, "path": DISK[did], "size_bytes": end + tm.GPT_TAIL_BYTES, "serial": f"s-{did}",
               "status": "online", "partitions": [part(did, 1, Z0, 0)]}
              for did, end in (("d0", TOP), ("d1", TOP), ("d2", d2_end))]
    for drive in drives[:2]:
        drive["partitions"].append(part(drive["drive_id"], 2, Z1, 1))
    tail_extent = (Z1[0], d2_end - Z1[0])
    tails = [{"drive_id": "d2", "start_byte": tail_extent[0], "span_bytes": tail_extent[1], "part_num": None, "part_path": None}]
    if tail == "partitioned":
        drives[2]["partitions"].append(part("d2", 2, tail_extent, None))
        tails[0].update(part_num=2, part_path=part_path(DISK["d2"], 2))
    zones = [
        {"zone_idx": 0, "md_path": md(0), "real_dev": md(0), "start_byte": Z0[0], "span_bytes": Z0[1], "raid_level": "raid5",
         "raid_devices": 3, "usable_bytes": tm.compute_zone_usable(Z0[1], "raid5", 3),
         "members": [{"drive_id": d, "part_path": part_path(DISK[d], 1), "part_num": 1} for d in ("d0", "d1", "d2")]},
        {"zone_idx": 1, "md_path": md(1), "real_dev": md(1), "start_byte": Z1[0], "span_bytes": Z1[1], "raid_level": "raid1",
         "raid_devices": 2, "usable_bytes": tm.compute_zone_usable(Z1[1], "raid1", 2),
         "members": [{"drive_id": d, "part_path": part_path(DISK[d], 2), "part_num": 2} for d in ("d0", "d1")]}]
    return {"schema": ops.STATE_SCHEMA, "pool": POOL, "mountpoint": MNT, "redundancy": "sdr", "min_zone_bytes": 32 * MIB,
            "next_zone_idx": 2, "btrfs_uuid": FSID, "unprotected_tails": tails, "zones": zones, "drives": drives}


class World(rs.Kernel):
    """The kernel, the disks and the saved state file of one pool."""

    def __init__(self, state, tmp):
        super().__init__(zone0=False)
        self.tmp = tmp
        self.arrays, self.signed, self.born = {}, {}, {}
        for zone in state["zones"]:
            self._born(zone["md_path"], f"uuid-z{zone['zone_idx']}", zone["raid_level"], [m["part_path"] for m in zone["members"]])
        self.used = set(self.arrays)
        self.devids = {name: n for n, name in enumerate(sorted(self.used), start=1)}
        self.tables = {d["path"]: {p["part_path"]: p["partuuid"] for p in d["partitions"]} for d in state["drives"]}
        self.attached = set(DISK.values())
        self.usage = {"used_bytes": 16 * MIB, "device_size_bytes": 300 * MIB, "free_est_bytes": 280 * MIB}
        self.fsid, self.sticky = FSID, set()
        self.saves, self.taken = [], set()
        assert set(self.tables) == set(DISK.values()) and len(self.devids) == len(self.used), "the fake pool is whole"
        assert all(self.partition_id(POOL, m) for z in state["zones"] for m in z["members"]), "every member is on its disk"
        ops.save_state(tmp, POOL, state)

    def _born(self, name, uuid, level, parts):
        self.arrays[name] = self.array(uuid, level, parts)
        self.born[uuid] = (name, level, list(parts))
        self.signed.update({p: uuid for p in parts})

    # The kernel and the tools.
    def create(self, name, level, parts, *, use_bitmap=True, members_cleared=False, md_uuid=None):
        assert not any(self.holders(p) for p in parts), f"created {name} from a partition another array holds"
        assert name not in self.arrays, f"created {name} while an array holds the name"
        assert all(p.rsplit("p", 1)[0] in self.attached for p in parts), f"created {name} from a partition of an absent disk"
        # The superblocks are on the members as soon as the array exists, also when the run is killed right then.
        self.born[md_uuid] = (name, level, list(parts))
        self.signed.update({p: md_uuid for p in parts})
        super().create(name, level, parts, use_bitmap=use_bitmap, members_cleared=members_cleared, md_uuid=md_uuid)
        return name

    def run(self, argv, check=True, **kw):
        argv = list(argv)
        assert argv and all(isinstance(word, str) for word in argv), "a command is a list of words"
        if argv[:2] == ["mdadm", "--zero-superblock"]:
            target = argv[-1]
            if self.holders(target):
                if check and "--force" not in argv:
                    raise TranscendSysError(f"mdadm: Couldn't open {target} for write - not zeroing")
            elif target not in self.sticky:
                self.signed.pop(target, None)
            self.ran(argv)
            return CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["btrfs", "device", "add"] and argv[-2] in self.arrays:
            self.devids[argv[-2]] = max(self.devids.values(), default=0) + 1
        return super().run(argv, check=check, **kw)

    def md_state(self, name):
        state = super().md_state(name)
        if state["present"]:
            state["degraded"] = self.arrays[name]["raid_disks"] - len(self.active(name))
        return state

    def devices(self, mountpoint, strict=False):
        return sorted((self.devids[name], name) for name in self.used)

    def append(self, disk, num, start, span, *, part_name, partuuid):
        if disk not in self.attached:
            raise TranscendSysError(f"sfdisk: cannot open {disk}: No such file or directory")
        return super().append(disk, num, start, span, part_name=part_name, partuuid=partuuid)

    def delete(self, disk, num):
        if disk not in self.attached:
            raise TranscendSysError(f"sfdisk: cannot open {disk}: No such file or directory")
        super().delete(disk, num)

    def lose(self, did):
        """The drive disappears: its disk is gone, and md drops its partitions from every array."""
        self.attached.discard(DISK[did])
        for array in self.arrays.values():
            array["members"] = {p: r for p, r in array["members"].items() if not p.startswith(DISK[did] + "p")}

    def holders(self, path):
        return {name.removeprefix("/dev/") for name, array in self.arrays.items() if path in array["members"]}

    def slaves(self, holder):
        return {os.path.basename(p) for p in self.arrays["/dev/" + holder]["members"]}

    def partition_id(self, pool, member):
        node = member["part_path"]
        disk = node.rsplit("p", 1)[0]
        if disk not in self.attached or node not in self.view(disk) or node not in self.tables.get(disk, {}):
            raise TranscendSysError(f"cannot identify partition {pool}_{member['drive_id']}_p{member['part_num']} at {node}")
        return self.tables[disk][node]

    def power_cycle(self, auto=True):
        """Boot. The arrays that hold pool data are assembled. With `auto`, udev also assembles every other array whose
        members all still carry its superblock, and parks the members of a half-cleared one in an inactive array."""
        assert self.kill is None, "a boot happens between runs"
        super().power_cycle()
        assert self.used <= set(self.arrays), "boot assembles every array that holds pool data"
        for uuid, (name, level, parts) in sorted(self.born.items()):
            signed = [p for p in parts if self.signed.get(p) == uuid]
            if not auto or name in self.arrays or not signed:
                continue
            if len(signed) == len(parts):
                self.arrays[name] = self.array(uuid, level, parts)
            else:
                self.arrays["/dev/md127"] = dict(self.array(uuid, level, signed), inactive=True)

    def inventory(self):
        rows = []
        for did, disk in DISK.items():
            if disk in self.attached:
                rows.append({"path": disk, "pkname": None, "type": "loop", "partlabel": None})
                rows.extend({"path": node, "pkname": disk, "type": "part",
                             "partlabel": f"{POOL}_{did}_p{node.rsplit('p', 1)[1]}"} for node in sorted(self.view(disk)))
        return rows

    def helpers(self):
        return {"read_md_state": self.md_state, "active_md_members": self.active,
                "drive_present": lambda path: path in self.attached, "btrfs_usage": lambda mnt: dict(self.usage),
                "btrfs_device_list": self.devices, "mounted_fsid": lambda mnt: self.fsid,
                "array_uuid": lambda op, name: self.arrays[name]["uuid"], "partition_id": self.partition_id,
                "member_md": self.signed.get, "holders": self.holders, "slaves": self.slaves, "evacuate": self.evacuate,
                "waits": lambda device: self.arrays[device].get("inactive", False),
                "stop_md_zone": self.stop, "run_cmd": self.run, "ensure_tail_partition": ops._ensure_tail_partition,
                "require_unused_names": self.unused}

    def unused(self, pool, pieces):
        """The check for names that other arrays have: self.taken holds the numbers of the zones that would get one."""
        found = self.taken & {piece["zone_idx"] for piece in pieces}
        if pool != POOL or found:
            raise TranscendSysError(f"{pool}: the names of zones {sorted(found)} are taken")

    # The saved state.
    def load(self):
        with open(os.path.join(self.tmp, f"{POOL}.json"), encoding="utf-8") as handle:
            return json.load(handle)

    def save(self, state_dir, pool, state):
        self.real_save(state_dir, pool, state)
        self.saves.append((copy.deepcopy(state), set(self.used), len(self.commands)))
        problem = self.misaligned(state)
        assert problem is None, problem

    def misaligned(self, state):
        """Why the saved zones and the Btrfs devices disagree beyond what the journal allows, or None. A split that is
        evacuating may have let its zone go; one that is building may have added the one piece it has wiped."""
        saved = {z["md_path"] for z in state["zones"]}
        journal = state.get(KEY)
        assert len(saved) == len(state["zones"]), "each saved zone has a name of its own"
        assert journal is None or journal["phase"] in journaling.PHASES, "a known phase"
        extra, missing = self.used - saved, saved - self.used
        if journal is None:
            allowed_extra, allowed_missing = set(), set()
        elif journal["phase"] == "planned":
            allowed_extra, allowed_missing = set(), {md(journal["zone_idx"])}
        else:
            allowed_extra = {md(p["zone_idx"]) for p in journaling.wiped_pieces(state)}
            allowed_missing = set()
        if not extra <= allowed_extra or not missing <= allowed_missing or len(extra) > 1:
            return f"saved zones {sorted(saved)} against Btrfs devices {sorted(self.used)} in phase {(journal or {}).get('phase')}"
        return None

    def patches(self, stack):
        super().patches(stack)
        self.real_save = ops.save_state
        for target, name, fake in (
                (rs.system, "MD_SYSFS", rs.system.Path("/dev/null")),  # never the arrays of the machine that runs the tests
                (rebind, "_partition_inventory", self.inventory), (ops, "_relayout_helpers", self.helpers),
                (ops, "_is_mounted", lambda mnt: True), (ops, "_drive_present", lambda path: path in self.attached),
                (ops, "btrfs_usage", lambda mnt: dict(self.usage)), (ops, "save_state", self.save),
                (ops, "cmd_status", lambda **kw: {"state": "PROTECTED"})):
            stack.enter_context(mock.patch.object(target, name, fake))

    def commands_without(self, did):
        """The commands of a whole split of a pool like this one that has lost `did` right after the evacuation."""
        other = World(pool_state(), tempfile.mkdtemp(dir=os.path.dirname(self.tmp)))
        assert other.killed(2), "the fake split stops after its evacuation"
        other.lose(did)
        other.relayout()
        return other.commands

    def relayout(self):
        with ExitStack() as stack:
            self.patches(stack)
            return ops.cmd_relayout(pool=POOL, state_dir=self.tmp, loop_only=True)

    def killed(self, nth):
        """Run relayout and kill it after its nth command; False when the run ended before that."""
        self.kill_after(len(self.commands) + nth)
        try:
            self.relayout()
            return False
        except Killed:
            return True
        finally:
            self.kill = None


def shape(state):
    """What a finished split leaves in the saved state, without the random identifiers."""
    return {
        "zones": [(z["zone_idx"], z["start_byte"], z["span_bytes"], z["raid_level"], z["raid_devices"], z["usable_bytes"],
                   [(m["drive_id"], m["part_num"]) for m in z["members"]]) for z in state["zones"]],
        "partitions": {d["drive_id"]: sorted((p["part_num"], p["start_byte"], p["span_bytes"], p["zone_idx"])
                                              for p in d["partitions"]) for d in state["drives"]},
        "tails": sorted((t["drive_id"], t["start_byte"], t["span_bytes"], t.get("part_num")) for t in state["unprotected_tails"]),
        "next": state["next_zone_idx"], "pending": state.get(KEY),
    }


class SplitCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="transcend-relayout-")
        self.addCleanup(self.dir.cleanup)

    def world(self, **kw):
        return World(pool_state(**kw), tempfile.mkdtemp(dir=self.dir.name))

    def assert_consistent(self, world):
        """The saved state, the arrays, the Btrfs devices, the partition tables and the md superblocks agree."""
        state = world.load()
        self.assertIsNone(state.get(KEY))
        self.assertEqual(world.used, {z["md_path"] for z in state["zones"]})
        for zone in state["zones"]:
            array = world.arrays[zone["md_path"]]
            self.assertEqual(set(array["members"]), {m["part_path"] for m in zone["members"]})
            self.assertEqual({world.signed.get(m["part_path"]) for m in zone["members"]}, {array["uuid"]})
        self.assertEqual(set(world.arrays), world.used, "no array is left that Btrfs does not use")
        members = {m["part_path"] for z in state["zones"] for m in z["members"]}
        self.assertEqual(set(world.signed), members, "only zone members carry an md superblock")
        for drive in state["drives"]:
            table = world.tables[drive["path"]]
            self.assertEqual(table, {p["part_path"]: p["partuuid"] for p in drive["partitions"]})
            self.assertEqual(world.view(drive["path"]), table, "the kernel shows the table")
        return state


class UninterruptedSplitTests(SplitCase):
    def test_the_split_leaves_two_zones_and_the_short_drive_in_the_lower_one(self):
        world = self.world()
        done = world.relayout()["relayout_done"]
        state = self.assert_consistent(world)
        self.assertEqual(done, {"zone_idx": 1, "pieces": [2, 3]})
        self.assertEqual(shape(state)["zones"], [
            (0, Z0[0], Z0[1], "raid5", 3, tm.compute_zone_usable(Z0[1], "raid5", 3), [("d0", 1), ("d1", 1), ("d2", 1)]),
            (2, 68 * MIB, 64 * MIB, "raid5", 3, tm.compute_zone_usable(64 * MIB, "raid5", 3), [("d0", 2), ("d1", 2), ("d2", 2)]),
            (3, 132 * MIB, 64 * MIB, "raid1", 2, tm.compute_zone_usable(64 * MIB, "raid1", 2), [("d0", 3), ("d1", 3)])])
        self.assertEqual(state["unprotected_tails"], [], "the tail d2 had in the zone is now its slice of the lower piece")
        self.assertEqual(state["next_zone_idx"], 4)
        member = [(1, Z0[0], Z0[1], 0), (2, 68 * MIB, 64 * MIB, 2), (3, 132 * MIB, 64 * MIB, 3)]
        self.assertEqual(shape(state)["partitions"], {"d0": member, "d1": member, "d2": member[:2]})
        gained = sum(z["usable_bytes"] for z in state["zones"]) - sum(z["usable_bytes"] for z in pool_state()["zones"])
        self.assertEqual(gained, planner.next_split(pool_state())["gain_bytes"])
        self.assertGreater(gained, 0)

    def test_the_model_gives_the_split_exactly_what_the_program_gives_it(self):
        self.assertEqual(self.world().helpers().keys(), ops._relayout_helpers().keys())

    def test_the_steps_run_in_order_and_each_phase_is_saved_before_the_next_step(self):
        world = self.world()
        world.relayout()
        kinds = [" ".join(c[:3] if c[0] in ("btrfs", "mdadm") else c[:2]) for c in world.commands
                 if c[:2] not in (["udevadm", "settle"], ["partx", "-u"])]
        member = ["sfdisk --delete", "partx -d", "sfdisk --append", "partx -d", "sfdisk --append"]
        self.assertEqual(kinds, [
            "btrfs device remove", f"mdadm --stop {md(1)}",
            "mdadm --zero-superblock /dev/loop1p2", "mdadm --zero-superblock /dev/loop2p2",
            *member, *member, "partx -d", "sfdisk --append",
            f"mdadm --create {md(2)}", "wipefs -a", "btrfs device add",
            f"mdadm --create {md(3)}", "wipefs -a", "btrfs device add"])
        first = {}
        for state, _used, count in world.saves:
            journal = state.get(KEY) or {}
            first.setdefault(journal.get("phase"), count)
            for piece in journal.get("pieces", []):
                first.setdefault((piece["zone_idx"], piece.get("phase")), count)
        at = {" ".join(c[:4]): n for n, c in reversed(list(enumerate(world.commands)))}
        self.assertEqual(list(first)[:1], ["planned"])
        self.assertEqual(first["planned"], 0, "the journal is saved before the first command")
        self.assertEqual(first["evacuated"], at[f"mdadm --stop {md(1)}"], "saved once Btrfs let the zone go, before the stop")
        self.assertEqual(first["cleared"], at["partx -u /dev/loop1"], "saved before the first table changes")
        self.assertEqual(first["partitioned"], at[f"mdadm --create {md(2)} /dev/loop1p2"])
        for idx in (2, 3):
            create = at[f"mdadm --create {md(idx)} /dev/loop1p{idx}"]
            self.assertEqual([first[idx, phase] for phase in ("partitioned", "created", "wiped")], [create, create + 1, create + 2],
                             "a piece's drives are saved before its array exists, and each sub-step before the next")
        self.assertEqual(first[None], len(world.commands))
        seen = [((s.get(KEY) or {}).get("phase"), [p.get("phase") for p in (s.get(KEY) or {}).get("pieces", [])])
                for s, _used, _count in world.saves]
        self.assertIn(("partitioned", [None, None]), seen, "the finished tables are saved before any piece is decided")

    def test_everything_a_rerun_needs_is_saved_before_the_first_command(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        self.assertEqual(world.commands, [["btrfs", "device", "remove", md(1)]])
        state = world.load()
        journal = state[KEY]
        self.assertEqual((journal["phase"], journal["uuid"], journal["fsid"]), ("planned", "uuid-z1", FSID))
        self.assertEqual(journal["parts"], {"d0": "guid-d0-2", "d1": "guid-d1-2"})
        self.assertEqual(journal["remaining"], {"0": world.devids[md(0)]})
        self.assertEqual(state["next_zone_idx"], 4, "the pieces' zone numbers are taken before anything changes")
        self.assertEqual([(p["zone_idx"], p["start_byte"], p["span_bytes"], p["member_ids"]) for p in journal["pieces"]],
                         [(2, 68 * MIB, 64 * MIB, ["d0", "d1", "d2"]), (3, 132 * MIB, 64 * MIB, ["d0", "d1"])])
        low, high = journal["pieces"]
        self.assertEqual({d: (s["part_num"], s["delete"]) for d, s in low["slots"].items()},
                         {"d0": (2, [[2, "guid-d0-2"]]), "d1": (2, [[2, "guid-d1-2"]]), "d2": (2, [])})
        self.assertEqual({d: (s["part_num"], s["delete"]) for d, s in high["slots"].items()}, {"d0": (3, []), "d1": (3, [])})
        guids = [s["partuuid"] for p in journal["pieces"] for s in p["slots"].values()]
        self.assertEqual(len(set(guids)), 5, "every new partition has a GUID of its own")
        self.assertEqual(len({p["md_uuid"] for p in journal["pieces"]} | {"uuid-z1"}), 3)

    def test_the_pieces_never_take_a_zone_number_that_exists_or_was_given_out(self):
        for label, change, pieces in (("no counter in the state", lambda s: s.pop("next_zone_idx"), [2, 3]),
                                      ("a counter behind the zones", lambda s: s.update(next_zone_idx=1), [2, 3]),
                                      ("numbers given out and retired", lambda s: s.update(next_zone_idx=7), [7, 8])):
            with self.subTest(label):
                world = self.world()
                state = world.load()
                change(state)
                ops.save_state(world.tmp, POOL, state)
                self.assertEqual(world.relayout()["relayout_done"], {"zone_idx": 1, "pieces": pieces})
                self.assertEqual([z["zone_idx"] for z in self.assert_consistent(world)["zones"]], [0, *pieces])

    def test_a_slice_recorded_without_its_guid_is_planned_for_deletion_by_the_guid_on_disk(self):
        world = self.world()
        state = world.load()
        del state["drives"][0]["partitions"][1]["partuuid"]
        ops.save_state(world.tmp, POOL, state)
        self.assertTrue(world.killed(1))
        self.assertEqual(world.load()[KEY]["pieces"][0]["slots"]["d0"]["delete"], [[2, "guid-d0-2"]])

    def test_an_unmounted_pool_is_not_split(self):
        world = self.world()
        with ExitStack() as stack:
            world.patches(stack)
            stack.enter_context(mock.patch.object(ops, "_is_mounted", lambda mnt: False))
            with self.assertRaisesRegex(TranscendSysError, "must be mounted at /tmp/mnt80 to relayout"):
                ops.cmd_relayout(pool=POOL, state_dir=world.tmp, loop_only=True)
        self.assertEqual((world.commands, world.saves), ([], []))

    def test_nothing_to_split_changes_nothing(self):
        world = self.world(d2_end=TOP)
        before = world.load()
        self.assertIsNone(world.relayout()["relayout_done"])
        self.assertEqual((world.commands, world.saves, world.load()), ([], [], before))

    def test_a_partitioned_tail_that_fills_the_piece_is_kept_and_one_that_overhangs_is_replaced(self):
        for d2_end, slot, cut, tails in ((132 * MIB, (2, []), 132 * MIB, []),
                                         (180 * MIB, (2, [[2, "guid-d2-2"]]), 164 * MIB, [("d2", 164 * MIB, 16 * MIB, None)])):
            with self.subTest(d2_end=d2_end // MIB):
                world = self.world(tail="partitioned", d2_end=d2_end)
                self.assertTrue(world.killed(1))
                low = world.load()[KEY]["pieces"][0]
                self.assertEqual((low["slots"]["d2"]["part_num"], low["slots"]["d2"]["delete"]), slot)
                world.relayout()
                state = self.assert_consistent(world)
                self.assertEqual([(z[1], z[2]) for z in shape(state)["zones"][1:]],
                                 [(68 * MIB, cut - 68 * MIB), (cut, TOP - cut)])
                self.assertEqual(shape(state)["tails"], tails, "what the drive has above the cut stays an unprotected tail")
                self.assertIn(("d2", 2), shape(state)["zones"][1][6])


class InterruptedSplitTests(SplitCase):
    """The run is killed after each command it issues, and run again: at once, after a power cycle in which udev
    assembles what it can, and after one in which it assembles only the arrays that hold pool data."""

    def sweep(self, **kw):
        whole = self.world(**kw)
        whole.relayout()
        expected, total = shape(self.assert_consistent(whole)), len(whole.commands)
        self.assertGreater(total, 15)
        for boot in (None, "auto", "data-only"):
            for nth in range(1, total + 1):
                with self.subTest(boot=boot, killed_after=nth, **kw):
                    world = self.world(**kw)
                    self.assertTrue(world.killed(nth))
                    if boot:
                        world.power_cycle(auto=(boot == "auto"))
                    world.relayout()
                    self.assertEqual(shape(self.assert_consistent(world)), expected)
                    for name, count in (("--create", 2), ("device add", 2)):
                        ran = [c for c in world.commands if name in " ".join(c)]
                        self.assertGreaterEqual(len(ran), count)
                    adds = [c[-2] for c in world.commands if c[:3] == ["btrfs", "device", "add"]]
                    self.assertEqual(sorted(adds), [md(2), md(3)], "each piece is added to Btrfs once")
                    for verb in ("--delete", "--append"):
                        ran = sorted(c[2:] for c in world.commands if c[:2] == ["sfdisk", verb])
                        self.assertEqual(ran, sorted(c[2:] for c in whole.commands if c[:2] == ["sfdisk", verb]),
                                         f"each sfdisk {verb} of the plan ran once")
        return total

    def test_a_split_killed_after_any_command_finishes_on_a_rerun(self):
        self.sweep()

    def test_so_does_one_that_replaces_a_partitioned_tail(self):
        self.sweep(tail="partitioned", d2_end=180 * MIB)

    def test_a_second_kill_during_the_rerun_is_survived_too(self):
        total = len(self.world_commands())
        for first in range(1, total, 3):
            for second in (1, 2, 5):
                with self.subTest(first=first, second=second):
                    world = self.world()
                    self.assertTrue(world.killed(first))
                    world.power_cycle(auto=True)
                    world.killed(second)
                    world.relayout()
                    self.assert_consistent(world)

    def world_commands(self):
        world = self.world()
        world.relayout()
        return world.commands

    def test_the_evacuation_is_not_repeated_once_btrfs_has_let_the_zone_go(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        self.assertEqual(world.load()[KEY]["phase"], "planned", "killed before the evacuation was saved")
        world.relayout()
        removes = [c for c in world.commands if c[:3] == ["btrfs", "device", "remove"]]
        self.assertEqual(len(removes), 1)

    def test_a_rerun_keeps_the_array_btrfs_already_uses_and_rebuilds_one_it_does_not(self):
        world = self.world()
        whole = self.world_commands()
        added = next(n for n, c in enumerate(whole, start=1) if c[:3] == ["btrfs", "device", "add"])
        self.assertTrue(world.killed(added))
        self.assertIn(md(2), world.used)
        self.assertNotIn(2, [z["zone_idx"] for z in world.load()["zones"]], "killed before the piece was saved as a zone")
        uuid = world.arrays[md(2)]["uuid"]
        world.relayout()
        self.assertEqual(world.arrays[md(2)]["uuid"], uuid)
        self.assertEqual(len([c for c in world.commands if c[:3] == ["mdadm", "--create", md(2)]]), 1)
        self.assert_consistent(world)


class StartGuardTests(SplitCase):
    """What must hold before a split is recorded. A refusal leaves no journal and runs no command."""

    def assert_refused(self, world, message):
        before = world.load()
        with self.assertRaisesRegex(TranscendSysError, message):
            world.relayout()
        self.assertEqual((world.commands, world.saves, world.load()), ([], [], before))

    def test_a_member_that_cannot_be_identified_stops_the_start(self):
        for label, spoil in (("another array's superblock", lambda w: w.signed.update({"/dev/loop2p2": "uuid-foreign"})),
                             ("no superblock", lambda w: w.signed.pop("/dev/loop1p2")),
                             ("one GUID on two members", lambda w: w.tables["/dev/loop2"].update({"/dev/loop2p2": "guid-d0-2"}))):
            with self.subTest(label):
                world = self.world()
                spoil(world)
                self.assert_refused(world, "cannot identify every member of zone 1")

    def test_another_filesystem_at_the_mountpoint_stops_the_start(self):
        for fsid in ("99999999-2222-3333-4444-555555555555", None):
            with self.subTest(fsid=fsid):
                world = self.world()
                world.fsid = fsid
                self.assert_refused(world, "is not the filesystem of trtest80")

    def test_a_name_that_another_array_has_stops_the_start(self):
        done = self.world()
        done.relayout()
        pieces = {z["zone_idx"] for z in done.load()["zones"]} - {z["zone_idx"] for z in self.world().load()["zones"]}
        self.assertEqual(len(pieces), 2)
        for idx in sorted(pieces):
            with self.subTest(idx=idx):
                world = self.world()
                world.taken = {idx}
                self.assert_refused(world, rf"^{POOL}: the names of zones \[{idx}\] are taken$")

    def test_a_state_without_zone_offsets_stops_the_start(self):
        world = self.world()
        state = world.load()
        del state["min_zone_bytes"]
        ops.save_state(world.tmp, POOL, state)
        self.assert_refused(world, "does not record zone offsets and drive sizes")


class EvacuationGuardTests(SplitCase):
    """A rerun finds the journal in phase "planned" and must decide whether Btrfs still uses the zone."""

    def planned(self, registered=True):
        world = self.world()
        self.assertTrue(world.killed(1))
        if registered:
            world.used.add(md(1))
        return world

    def assert_stopped(self, world, message):
        ran = len(world.commands)
        with self.assertRaisesRegex(TranscendSysError, message):
            world.relayout()
        self.assertEqual(len(world.commands), ran, "nothing more was run")
        self.assertEqual(world.load()[KEY]["phase"], "planned")

    def test_another_filesystem_at_the_mountpoint_stops_the_rerun(self):
        world = self.planned()
        world.fsid = "99999999-2222-3333-4444-555555555555"
        self.assert_stopped(world, "is not the filesystem this split began on")

    def test_another_zone_under_a_different_btrfs_device_id_stops_the_rerun(self):
        world = self.planned()
        world.devids[md(0)] = 7
        self.assert_stopped(world, "the other zones of trtest80 are not the Btrfs devices this split recorded")

    def test_a_btrfs_device_that_is_no_zone_stops_the_rerun(self):
        for registered in (True, False):
            with self.subTest(registered=registered):
                world = self.planned(registered)
                world.arrays["/dev/md/stray"] = world.array("uuid-stray", "raid1", ["/dev/x1", "/dev/x2"])
                world.used.add("/dev/md/stray")
                world.devids["/dev/md/stray"] = 9
                self.assert_stopped(world, "unidentified Btrfs device during the split of zone 1")

    def test_an_array_with_another_uuid_at_the_zones_name_is_not_evacuated(self):
        world = self.planned()
        world.arrays[md(1)]["uuid"] = "uuid-other"
        self.assert_stopped(world, "is not the array this split planned to evacuate")

    def test_the_evacuated_zone_leaves_the_saved_zones_and_its_slices_become_unattached(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        state = world.load()
        self.assertEqual((state[KEY]["phase"], [z["zone_idx"] for z in state["zones"]]), ("evacuated", [0]))
        self.assertEqual(state[KEY]["old"]["md_path"], md(1))
        for drive in state["drives"][:2]:
            self.assertEqual([(p["part_num"], p["zone_idx"]) for p in drive["partitions"]], [(1, 0), (2, None)])


class DroppedSplitTests(SplitCase):
    def test_a_split_that_runs_out_of_space_is_dropped_and_the_pool_is_as_it_was(self):
        world = self.world()
        before = world.load()
        world.enospc = "kept"
        with self.assertRaisesRegex(TranscendSysError, "dropped, the pool is unchanged: Btrfs ran out of space"):
            world.relayout()
        after = world.load()
        self.assertEqual(after.pop("next_zone_idx"), 4, "the zone numbers the split took are not given out again")
        before.pop("next_zone_idx")
        self.assertEqual(after, before)
        self.assertEqual(world.commands, [["btrfs", "device", "remove", md(1)]])
        self.assertIn(md(1), world.used)
        world.enospc = None
        self.assertEqual(world.relayout()["relayout_done"], {"zone_idx": 1, "pieces": [4, 5]})
        self.assert_consistent(world)

    def test_a_space_failure_after_which_btrfs_no_longer_lists_the_zone_keeps_the_journal(self):
        world = self.world()
        world.enospc = "lost"
        with self.assertRaisesRegex(TranscendSysError, "No space left on device"):
            world.relayout()
        self.assertEqual(world.load()[KEY]["phase"], "planned")

    def test_a_pending_split_is_dropped_when_a_zone_has_degraded_before_the_evacuation(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        world.used.add(md(1))
        world.arrays[md(0)]["members"]["/dev/loop3p1"] = "faulty"
        with self.assertRaisesRegex(TranscendSysError, r"dropped, the pool is unchanged: .*degraded.*or reprotect --pool trtest80 if a drive has failed"):
            world.relayout()
        self.assertIsNone(world.load().get(KEY))
        self.assertEqual(len([c for c in world.commands if c[:3] == ["btrfs", "device", "remove"]]), 1)

    def test_a_split_does_not_start_without_room_for_the_zone_on_the_others(self):
        zone_bytes = pool_state()["zones"][1]["usable_bytes"]
        other = pool_state()["zones"][0]["usable_bytes"]
        for usage, ok in (({"used_bytes": int(other * 0.92), "free_est_bytes": zone_bytes}, True),
                          ({"used_bytes": int(other * 0.92) + 1, "free_est_bytes": 10 * zone_bytes}, False),
                          ({"used_bytes": 0, "free_est_bytes": zone_bytes - 1}, False)):
            with self.subTest(**usage):
                world = self.world()
                world.usage = dict(usage, device_size_bytes=300 * MIB)
                if ok:
                    world.relayout()
                    continue
                with self.assertRaisesRegex(TranscendSysError, "insufficient headroom to split zone 1"):
                    world.relayout()
                self.assertEqual((world.commands, world.saves), ([], []))

    def test_a_split_does_not_start_on_a_pool_that_is_not_healthy_or_not_wholly_registered(self):
        for label, spoil, message in (
                ("degraded", lambda w: w.arrays[md(0)]["members"].update({"/dev/loop3p1": "faulty"}), "degraded"),
                ("syncing", lambda w: w.arrays[md(1)].update(sync="resync"), "syncing"),
                ("unregistered", lambda w: w.used.discard(md(0)), "not exactly its zones")):
            with self.subTest(label):
                world = self.world()
                spoil(world)
                with self.assertRaisesRegex(TranscendSysError, message):
                    world.relayout()
                self.assertEqual((world.commands, world.saves), ([], []))


class ClearGuardTests(SplitCase):
    """After the evacuation the old array is stopped and its superblocks are cleared. Anything unexpected stops the run
    before either happens."""

    def evacuated(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        return world

    def assert_untouched(self, world, message):
        with self.assertRaisesRegex(TranscendSysError, message):
            world.relayout()
        ran = [c[:2] for c in world.commands[1:]]
        self.assertNotIn(["mdadm", "--stop"], ran)
        self.assertNotIn(["mdadm", "--zero-superblock"], ran)
        self.assertEqual(world.load()[KEY]["phase"], "evacuated")

    def test_a_slice_whose_partition_guid_changed_stops_the_clear(self):
        world = self.evacuated()
        world.tables["/dev/loop1"]["/dev/loop1p2"] = "someone-else"
        self.assert_untouched(world, "no longer the partition zone 1 had on d0")

    def test_a_slice_with_another_arrays_superblock_stops_the_clear(self):
        world = self.evacuated()
        world.signed["/dev/loop2p2"] = "uuid-foreign"
        self.assert_untouched(world, "carries md UUID uuid-foreign")

    def test_an_array_holding_a_slice_together_with_something_else_stops_the_clear(self):
        world = self.evacuated()
        world.arrays[md(1)]["members"]["/dev/loop9p1"] = "in_sync"
        self.assert_untouched(world, "holds a slice of the evacuated zone 1 and is not that zone's array")

    def test_a_holder_that_is_no_md_array_stops_the_clear(self):
        world = self.evacuated()
        world.arrays["/dev/dm-0"] = world.array("uuid-dm", "raid1", ["/dev/loop1p2"])
        self.assert_untouched(world, "/dev/dm-0 holds a slice of the evacuated zone 1 and is not that zone's array")

    def test_an_array_that_btrfs_uses_is_never_stopped(self):
        world = self.evacuated()
        state = world.load()
        state[KEY]["phase"] = "evacuated"
        state["zones"] = [z for z in state["zones"] if z["zone_idx"] != 1]
        with ExitStack() as stack:
            world.patches(stack)
            world.real_save(world.tmp, POOL, state)
        world.used.add(md(1))
        world.devids[md(1)] = 9
        self.assert_untouched(world, "holds a slice of the evacuated zone 1 and is not that zone's array")
        self.assertIn(md(1), world.arrays)

    def test_a_superblock_that_does_not_clear_stops_the_run(self):
        world = self.evacuated()
        world.sticky.add("/dev/loop1p2")
        with self.assertRaisesRegex(TranscendSysError, "an md superblock remains on /dev/loop1p2"):
            world.relayout()
        self.assertEqual(world.load()[KEY]["phase"], "evacuated")
        self.assertNotIn(["sfdisk", "--delete", "/dev/loop1", "2"], world.commands)

    def test_a_drive_that_takes_no_write_is_told(self):
        """Unplugged, it is a drive like any other that is lost in the middle: the split goes on without it."""
        world = self.evacuated()
        clears = world.run

        def fails(argv, **how):
            if argv == ["mdadm", "--zero-superblock", "/dev/loop1p2"]:
                raise TranscendSysError("command failed (rc=1): mdadm: Could not zero superblock on /dev/loop1p2")
            return clears(argv, **how)
        with mock.patch.object(world, "run", side_effect=fails), self.assertRaisesRegex(
                TranscendSysError, "^command failed .* Could not zero superblock on /dev/loop1p2[.] Its drive may have failed: .* unplug that drive and run relayout again: .* without that drive[.] Do not unplug it if "):
            world.relayout()
        self.assertEqual(world.load()[KEY]["phase"], "evacuated")
        world.relayout()
        self.assert_consistent(world)

    def test_a_half_cleared_zone_parked_by_udev_is_stopped_and_cleared(self):
        world = self.evacuated()
        whole = World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        whole.relayout()
        first_zero = next(n for n, c in enumerate(whole.commands, start=1) if c[:2] == ["mdadm", "--zero-superblock"])
        self.assertTrue(world.killed(first_zero - 1))
        world.power_cycle(auto=True)
        self.assertEqual(set(world.arrays["/dev/md127"]["members"]), {"/dev/loop2p2"})
        world.relayout()
        self.assertIn(["mdadm", "--stop", "/dev/md127"], world.commands)
        self.assert_consistent(world)

    def test_an_old_slice_of_a_drive_that_was_replaced_can_wait_with_what_is_left(self):
        """The drive is attached again, and its slice still has the array's UUID. An array that runs has put such a slice out, and one that holds anything else is not touched."""
        for waits, slices, refused in ((True, {"/dev/loop9p1"}, False), (False, {"/dev/loop9p1"}, True), (True, set(), True)):
            with self.subTest(waits=waits, slices=slices), mock.patch.object(run, "left_slices", return_value=slices):
                world = self.evacuated()
                world.signed.pop("/dev/loop1p2")
                world.power_cycle(auto=True)
                world.arrays["/dev/md127"].update(inactive=waits)
                world.arrays["/dev/md127"]["members"]["/dev/loop9p1"] = "in_sync"
                if refused:
                    self.assert_untouched(world, "holds a slice of the evacuated zone 1 and is not that zone's array")
                    continue
                world.relayout()
                self.assertIn(["mdadm", "--stop", "/dev/md127"], world.commands)
                self.assert_consistent(world)


class TableTests(SplitCase):
    def test_each_drives_new_partitions_are_saved_before_the_next_drives_table_changes(self):
        world = self.world()
        whole = World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        whole.relayout()
        second = next(n for n, c in enumerate(whole.commands, start=1) if c[:3] == ["sfdisk", "--delete", "/dev/loop2"])
        self.assertTrue(world.killed(second))
        state = world.load()
        slots = {p["zone_idx"]: p["slots"] for p in state[KEY]["pieces"]}
        d0, d1 = state["drives"][:2]
        self.assertEqual([(p["part_num"], p["start_byte"], p["span_bytes"], p["partuuid"]) for p in d0["partitions"][1:]],
                         [(2, 68 * MIB, 64 * MIB, slots[2]["d0"]["partuuid"]), (3, 132 * MIB, 64 * MIB, slots[3]["d0"]["partuuid"])])
        self.assertEqual([(p["part_num"], p["span_bytes"], p["partuuid"]) for p in d1["partitions"][1:]],
                         [(2, 128 * MIB, "guid-d1-2")], "d1's record is the old one until its own table is done")
        self.assertEqual(state[KEY]["phase"], "cleared")

    def test_a_drive_that_is_absent_gets_no_table_change(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        world.lose("d2")
        world.relayout()
        self.assertEqual([c for c in world.commands if "/dev/loop3" in c], [])


class LostDriveTests(SplitCase):
    """A drive that disappears after the zone was evacuated: the pieces are built from the drives that are left."""

    def test_a_piece_is_built_from_the_planned_drives_that_are_present(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        world.lose("d2")
        world.relayout()
        state = world.load()
        self.assertIsNone(state.get(KEY))
        self.assertEqual([(z["zone_idx"], z["raid_level"], [m["drive_id"] for m in z["members"]]) for z in state["zones"][1:]],
                         [(2, "raid1", ["d0", "d1"]), (3, "raid1", ["d0", "d1"])])
        self.assertEqual(world.used, {md(0), md(2), md(3)})

    def test_a_drive_that_was_absent_while_the_tables_were_rewritten_is_not_built_onto(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        world.lose("d2")
        created = next(n for n, c in enumerate(world.commands_without("d2"), start=1) if c[:2] == ["mdadm", "--create"])
        self.assertTrue(world.killed(created - 2))
        self.assertEqual((world.load()[KEY]["phase"], world.tables["/dev/loop3"]), ("partitioned", {"/dev/loop3p1": "guid-d2-1"}))
        world.attached.add(DISK["d2"])
        world.arrays[md(0)]["members"]["/dev/loop3p1"] = "in_sync"
        world.relayout()
        state = world.load()
        self.assertIsNone(state.get(KEY))
        self.assertEqual([[m["drive_id"] for m in z["members"]] for z in state["zones"][1:]], [["d0", "d1"], ["d0", "d1"]])
        self.assertEqual(world.tables["/dev/loop3"], {"/dev/loop3p1": "guid-d2-1"})

    def test_a_piece_with_too_few_drives_left_becomes_unprotected_tails(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        world.lose("d1")
        world.relayout()
        state = world.load()
        self.assertIsNone(state.get(KEY))
        self.assertEqual([(z["zone_idx"], z["raid_level"], [m["drive_id"] for m in z["members"]]) for z in state["zones"][1:]],
                         [(2, "raid1", ["d0", "d2"])])
        self.assertIn(("d0", 132 * MIB, 64 * MIB, 3), shape(state)["tails"])
        self.assertNotIn(md(3), world.arrays)

    def test_an_unregistered_array_built_before_the_loss_is_built_again_under_a_new_uuid(self):
        world = self.world()
        created = next(n for n, c in enumerate(InterruptedSplitTests.world_commands(self), start=1) if c[:2] == ["mdadm", "--create"])
        self.assertTrue(world.killed(created))
        first = world.arrays[md(2)]["uuid"]
        world.lose("d2")
        world.relayout()
        self.assertNotEqual(world.arrays[md(2)]["uuid"], first)
        self.assertEqual(set(world.arrays[md(2)]["members"]), {"/dev/loop1p2", "/dev/loop2p2"})
        self.assertEqual(world.load()["zones"][1]["raid_level"], "raid1")

    def test_a_piece_btrfs_already_uses_keeps_the_drives_it_was_built_from(self):
        world = self.world()
        added = next(n for n, c in enumerate(InterruptedSplitTests.world_commands(self), start=1) if c[:3] == ["btrfs", "device", "add"])
        self.assertTrue(world.killed(added))
        world.lose("d2")
        world.relayout()
        state = world.load()
        self.assertIsNone(state.get(KEY))
        low = state["zones"][1]
        self.assertEqual((low["zone_idx"], low["raid_level"], [m["drive_id"] for m in low["members"]]), (2, "raid5", ["d0", "d1", "d2"]))
        self.assertEqual([c for c in world.commands if c[:3] == ["mdadm", "--stop", md(2)]], [], "a Btrfs device is not stopped")
        self.assertEqual(len([c for c in world.commands if c[:3] == ["mdadm", "--create", md(2)]]), 1)

    def test_a_dropped_piece_releases_the_array_of_an_earlier_attempt(self):
        world = self.world()
        created = [n for n, c in enumerate(InterruptedSplitTests.world_commands(self), start=1) if c[:2] == ["mdadm", "--create"]][1]
        self.assertTrue(world.killed(created))
        self.assertIn(md(3), world.arrays)
        world.lose("d1")
        world.relayout()
        state = world.load()
        self.assertIsNone(state.get(KEY))
        self.assertNotIn(md(3), world.arrays)
        self.assertNotIn("/dev/loop1p3", world.signed, "the tail carries no md superblock")
        self.assertIn(("d0", 132 * MIB, 64 * MIB, 3), shape(state)["tails"])
        self.assertEqual([z["zone_idx"] for z in state["zones"]], [0, 2])

    def test_reprotect_drops_a_split_that_still_holds_its_data_and_finishes_any_other(self):
        for nth, pending in ((1, False), (2, False)):
            with self.subTest(killed_after=nth):
                world = self.world()
                self.assertTrue(world.killed(nth))
                if nth == 1:
                    world.used.add(md(1))
                state = world.load()
                saves = []
                with ExitStack() as stack:
                    world.patches(stack)
                    run.settle(state, world.helpers(), lambda: saves.append(copy.deepcopy(state)))
                self.assertEqual(KEY in state, pending)
                self.assertEqual({z["zone_idx"] for z in state["zones"]}, {0, 1} if nth == 1 else {0, 2, 3})
                self.assertEqual(world.used, {z["md_path"] for z in state["zones"]})

    def test_reprotect_settles_a_pending_split_first_and_not_onto_a_drive_md_has_put_out(self):
        world = self.world()
        self.assertTrue(world.killed(2))
        world.arrays[md(0)]["members"]["/dev/loop3p1"] = "faulty"
        seen = []

        class Stop(Exception):
            pass

        def settle(state, helpers, save):
            seen.append((state[KEY]["phase"], {d["drive_id"]: d["status"] for d in state["drives"]}))
            run_settle(state, helpers, save)
            seen.append([(z["zone_idx"], [m["drive_id"] for m in z["members"]]) for z in state["zones"]])
            raise Stop

        run_settle = run.settle
        with ExitStack() as stack:
            world.patches(stack)
            stack.enter_context(mock.patch.object(run, "settle", settle))
            with self.assertRaises(Stop):
                ops.cmd_reprotect(pool=POOL, state_dir=world.tmp, loop_only=True)
        self.assertEqual(seen[0], ("evacuated", {"d0": "online", "d1": "online", "d2": "failed"}))
        self.assertEqual(seen[1], [(0, ["d0", "d1", "d2"]), (2, ["d0", "d1"]), (3, ["d0", "d1"])])

    def test_reprotect_leaves_a_pool_without_a_pending_split_alone(self):
        world = self.world()
        with ExitStack() as stack:
            world.patches(stack)
            settle = stack.enter_context(mock.patch.object(run, "settle"))
            survivors = stack.enter_context(mock.patch.object(ops, "_surviving_ids_and_degraded", return_value=(set(), set())))
            ops.cmd_reprotect(pool=POOL, state_dir=world.tmp, loop_only=True)
        settle.assert_not_called()
        self.assertEqual(survivors.call_count, 1, "only reprotect's own look at the zones")


class SwappedWorld(World):
    """While the command runs, a drive of the pool is unplugged, and a disk that is not the pool's gets its name. `written` lists what is changed on that disk."""

    # The numbers of its partitions, and whether it has free space where the split makes one. None: it has no partition table.
    KINDS = {"full": (range(1, 9), False), "one partition": ((1,), True), "other numbers": ((7,), True), "empty table": ((), True), "no table": ((), None)}

    def __init__(self, state, tmp):
        super().__init__(state, tmp)
        self.other, self.when, self.written = None, None, []

    def swap_after(self, nth, did, kind):
        self.when = (nth, did, kind)

    def ran(self, argv):
        super().ran(argv)
        if self.when and self.other is None and len(self.commands) == self.when[0]:
            _, did, kind = self.when
            self.lose(did)
            self.other, (numbers, self.free) = DISK[did], self.KINDS[kind]
            self.kept = (self.tables[self.other], {p: self.signed.pop(p) for p in list(self.signed) if self.foreign(p)})
            self.tables[self.other] = {part_path(self.other, n): f"foreign-{n}" for n in numbers}
            self.lag.pop(self.other, None)
            self.attached.add(self.other)

    def foreign(self, node):
        return self.other is not None and node.startswith(self.other + "p")

    def swap_back(self, attached):
        """The other disk is unplugged, and the drive is attached again, or stays away."""
        disk, did = self.other, self.when[1]
        self.tables[disk], signed = self.kept
        self.signed.update(signed)
        self.when = self.other = None
        self.attached.discard(disk)
        if attached:
            self.attached.add(disk)
            self.arrays[md(0)]["members"][part_path(DISK[did], 1)] = "in_sync"

    def inventory(self):
        rows = super().inventory()
        for row in rows:
            if self.foreign(row["path"]):
                row.update(partlabel=None, partuuid=self.tables[self.other][row["path"]])
        return rows

    def run(self, argv, check=True, **kw):
        if argv[:2] == ["mdadm", "--zero-superblock"] and argv[-1] in self.tables.get(self.other, {}):
            self.written.append(f"cleared {argv[-1]}")
        return super().run(argv, check=check, **kw)

    def create(self, name, level, parts, **kw):
        found = [p for p in parts if self.foreign(p)]
        if any(p not in self.tables[self.other] for p in found):
            raise TranscendSysError(f"mdadm: cannot open {found[0]}: No such file or directory")
        self.written += [f"an array on {p}" for p in found]
        return super().create(name, level, parts, **kw)

    def gpt(self, disk):
        if disk == self.other and self.free is None:
            raise TranscendSysError(f"sfdisk: {disk}: does not contain a recognized partition table")
        return super().gpt(disk)

    def append(self, disk, num, start, span, **kw):
        if disk == self.other:
            if not self.free:
                raise TranscendSysError("sfdisk: Failed to add partition: Numerical result out of range")
            self.written.append(f"a new partition on {disk}")
        return super().append(disk, num, start, span, **kw)

    def delete(self, disk, num):
        if disk == self.other:
            if part_path(disk, num) not in self.tables[disk]:
                raise TranscendSysError(f"sfdisk: {disk}: partition {num} doesn't exist")
            self.written.append(f"partition {num} of {disk} deleted")
        super().delete(disk, num)


class AnotherDiskTests(SplitCase):
    """md and Btrfs work for hours on a split. Meanwhile Linux can give the name of a drive that was unplugged to another disk."""

    def ends(self, nth, did, kind, lost=None):
        world = SwappedWorld(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        if lost:
            self.assertTrue(world.killed(2))
            world.lose(lost)
        world.swap_after(len(world.commands) + nth, did, kind)
        try:
            world.relayout()
            return world, None
        except TranscendSysError as error:
            return world, str(error)

    def test_nothing_is_written_to_it_at_any_moment(self):
        """Also not when too few drives are left for a piece, so that their partitions become tails."""
        said = set()
        for did, kind, lost in [(did, kind, None) for did in DISK for kind in SwappedWorld.KINDS] + [("d0", "full", "d1"), ("d2", "full", "d1")]:
            for nth in range(1, 33):
                world, error = self.ends(nth, did, kind, lost)
                with self.subTest(did=did, kind=kind, lost=lost, nth=nth):
                    self.assertEqual(world.written, [])
                    said.add((error or "it ended").split(" now than when the command began: ")[0].replace(DISK[did], "DISK"))
        self.assertLessEqual({"it ended", "DISK is another disk", "DISKp1 is another partition", "DISKp2 is no longer the partition zone 1 had on " + "d0"}, said)

    def test_each_slice_is_looked_at_right_before_it_is_cleared(self):
        """Two drives are too few for a zone of a pool with double redundancy. So the slices of both become tails."""
        done, state = mock.Mock(), {"pool": POOL, "redundancy": "ddr", "unprotected_tails": []}
        piece = {"zone_idx": 3, "start_byte": 0, "span_bytes": MIB, "slots": {"d0": {"part_num": 3}, "d1": {"part_num": 2}}}
        with mock.patch.multiple(run.ext, require_names=done.look, slice_of=lambda _state, did, num: part_path(DISK[did], num)):
            run._drop_piece(state, {"done": []}, piece, ["d0", "d1"], {"run_cmd": done.run})
        self.assertEqual(done.mock_calls, [call for path in ("/dev/loop1p3", "/dev/loop2p2") for call in (mock.call.look(state, [path]),
                                                                                                          mock.call.run(["mdadm", "--zero-superblock", "--force", path], check=False))])

    def test_the_command_ends_the_split_when_it_is_run_again(self):
        for did in DISK:
            for nth in (1, 2, 4, 7):  # the zone is empty, stopped, cleared, and the first table has changed
                for attached in (True, False):
                    with self.subTest(did=did, nth=nth, attached=attached):
                        world, error = self.ends(nth, did, "one partition")
                        self.assertIsNotNone(error)
                        world.swap_back(attached)
                        world.relayout()
                        state = world.load()
                        self.assertIsNone(state.get(KEY))
                        self.assertEqual(state["zones"][1]["raid_level"], "raid5" if attached else "raid1")
                        self.assertEqual(world.used, {z["md_path"] for z in state["zones"]})

    def test_a_disk_is_the_drive_when_it_has_one_of_the_partitions_on_record(self):
        for saved, there, fits in ((["g1", "g2"], ["g1", "g2"], True), (["g1", "G2"], ["g2", "x"], True), (["g1"], ["x"], False), (["g1"], [], False),
                                   ([], [], True), ([], ["x"], False), (["g1", None], ["x"], True)):
            drive = {"path": "/dev/loop1", "partitions": [{"part_num": n, "partuuid": guid} for n, guid in enumerate(saved, start=1)]}
            with self.subTest(saved=saved, there=there), mock.patch.object(ops, "gpt_partuuids", return_value={f"/dev/loop1p{n}": guid for n, guid in enumerate(there)}):
                try:
                    ops._require_drive(drive)
                    self.assertTrue(fits)
                except TranscendSysError as error:
                    self.assertFalse(fits, str(error))
                    self.assertRegex(str(error), "^/dev/loop1 is another disk now than when the command began: .* Run the command again")

    def test_what_is_not_on_record_proves_nothing(self):
        """A pool of an old version can lack GUIDs. And a drive that was in this zone only has an empty table for a moment."""
        world = self.world()
        state = world.load()
        del state["drives"][0]["partitions"][0]["partuuid"]
        ops.save_state(world.tmp, POOL, state)
        world.relayout()
        self.assertIsNone(world.load().get(KEY))
        drive = {"drive_id": "d0", "path": "/dev/loop9", "partitions": [dict(part("d0", 2, Z1, None), part_path="/dev/loop9p2", partuuid="GUID-D0-2")]}
        world.tables["/dev/loop9"] = {"/dev/loop9p2": "guid-d0-2"}
        world.attached.add("/dev/loop9")
        with ExitStack() as stack:
            world.patches(stack)
            ops._ensure_tail_partition(drive, Z1[0], 64 * MIB, POOL, plan={"part_num": 1, "partuuid": "NEW", "delete": [(2, "GUID-D0-2")]})
        self.assertEqual(world.tables["/dev/loop9"], {"/dev/loop9p1": "new"})


class GateTests(SplitCase):
    def pending(self, kill=4):
        world = self.world()
        self.assertTrue(world.killed(kill))
        return world

    def test_other_commands_wait_for_the_split(self):
        world = self.pending()
        flags = {"add": {"allow_add": True}, "remove": {"allow_removal": True}, "set-redundancy": {},
                 "replace": {"allow_removal": True, "allow_reclaim": True, "allow_replace": True}}
        with ExitStack() as stack:
            world.patches(stack)
            for command, allowed in flags.items():
                with self.subTest(command), self.assertRaisesRegex(
                        TranscendSysError, r"pending split of zone 1 into zones 2, 3; finish it with `relayout --pool trtest80`"):
                    ops._load_operational_state(world.tmp, POOL, True, **allowed)
            with self.assertRaisesRegex(TranscendSysError, "pending split of zone 1"):
                ops.cmd_scrub(pool=POOL, state_dir=world.tmp, loop_only=True)
            state = ops._load_operational_state(world.tmp, POOL, True, allow_relayout=True)
        self.assertEqual(state[KEY]["zone_idx"], 1)

    def test_a_split_does_not_start_while_another_operation_is_pending(self):
        for key, value, why in (("pending_remove", {"drive_id": "d2", "zone_idx": None}, "^pending drive removal"), ("pending_reclaim", {"zone_idx": 0}, "^a repair of zone 0 is unfinished: run reprotect first")):
            with self.subTest(key):
                world = self.world()
                state = dict(world.load(), **{key: value})
                with ExitStack() as stack:
                    world.patches(stack)
                    world.real_save(world.tmp, POOL, state)
                    with self.assertRaisesRegex(TranscendSysError, why):
                        ops.cmd_relayout(pool=POOL, state_dir=world.tmp, loop_only=True)
                self.assertEqual(world.commands, [])

    def test_free_partitions_and_table_ends_are_not_accounted_while_a_split_is_pending(self):
        world = self.pending()
        with ExitStack() as stack:
            world.patches(stack)
            state = ops._load_operational_state(world.tmp, POOL, True, allow_relayout=True)
        self.assertEqual(state[KEY]["phase"], "evacuated")
        self.assertEqual(shape(state)["tails"], [("d2", 68 * MIB, 64 * MIB, None)], "the old slices are not listed as tails")

    def test_status_reports_the_pending_split_and_plans_no_other(self):
        world = self.pending()
        with ExitStack() as stack:
            world.patches(stack)
            state = ops._load_operational_state(world.tmp, POOL, True, allow_relayout=True)
            report = ops._relayout_report(state, "PROTECTED")
            healthy = ops._relayout_report(pool_state(), "PROTECTED")
        self.assertIsNone(report["relayout"])
        self.assertEqual(report[KEY]["zone_idx"], 1)
        self.assertEqual(report["relayout_status"], "The split of zone 1 into zones 2, 3 stopped in phase evacuated, with 0 of 2 "
                                                    "pieces finished. Run `relayout --pool trtest80` to finish it.")
        self.assertEqual((healthy[KEY], healthy["relayout_status"], len(healthy["relayout"]["splits"])), (None, None, 1))
        self.assertIsNone(ops._relayout_report(pool_state(), "DEGRADED")["relayout"])

    def test_monitor_only_alerts_while_a_split_is_pending(self):
        status = {"pending_relayout": {"zone_idx": 1}, "degraded_zones": 1, "missing_zones": 0, "mounted": True}
        with mock.patch.object(ops, "cmd_status", return_value=dict(status)), \
                mock.patch.object(ops, "cmd_reprotect", side_effect=AssertionError("monitor must not reprotect")):
            self.assertEqual(ops.cmd_monitor(pool=POOL, state_dir="/nonexistent", loop_only=True)["action"], "alert_only")

    def test_the_tables_may_lack_a_planned_deletion_only_while_they_are_rewritten(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        self.assertEqual(journaling.planned_deletions(world.load()), set())
        whole = World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        whole.relayout()
        deleted = next(n for n, c in enumerate(whole.commands, start=1) if c[:2] == ["sfdisk", "--delete"])
        self.assertTrue(world.killed(deleted))
        self.assertEqual(world.commands[-1][:2], ["partx", "-d"], "killed once the kernel had dropped the slice")
        state = world.load()
        self.assertEqual(state[KEY]["phase"], "cleared")
        self.assertEqual(journaling.planned_deletions(state), {("d0", 2), ("d1", 2)})
        self.assertNotIn("/dev/loop1p2", world.tables["/dev/loop1"], "the slice is gone from the disk and still in the saved record")
        self.assertIn(2, [p["part_num"] for p in state["drives"][0]["partitions"]])
        with ExitStack() as stack:
            world.patches(stack)
            ops._load_operational_state(world.tmp, POOL, True, allow_relayout=True)
            with mock.patch.object(journaling, "planned_deletions", return_value=set()), \
                    self.assertRaisesRegex(TranscendSysError, "incomplete or conflicting partition identities for d0"):
                ops._load_operational_state(world.tmp, POOL, True, allow_relayout=True)
        world.relayout()
        self.assertEqual(journaling.planned_deletions(world.load()), set())


class BootTests(SplitCase):
    """Cold boot with a split pending: what `assemble` offers to mount."""

    def test_assemble_takes_the_zone_being_split_and_a_wiped_piece_through_their_own_boot_paths(self):
        world = self.world()
        self.assertTrue(world.killed(1))
        state = world.load()
        with ExitStack() as stack:
            for name, value in (("pool_lock", ExitStack()), ("load_state", state), ("refresh_device_paths", None),
                                ("_locate_rebuilt_alias", None), ("save_state", None), ("cmd_status", {}), ("run_cmd", None),
                                ("_zone_candidates", [["a"], ["b"]]), ("_owned_boot_device", "/dev/md120")):
                stack.enter_context(mock.patch.object(ops, name, return_value=value))
            evacuating = stack.enter_context(mock.patch.object(ops, "_evacuating_boot_device", return_value=None))
            stack.enter_context(mock.patch.object(ops, "_relayout_boot_devices", return_value=["/dev/md126"]))
            mount = stack.enter_context(mock.patch.object(ops, "_scan_and_mount_pool", return_value=FSID))
            stack.enter_context(mock.patch.object(ops.rebuild_alias, "restore", return_value=[]))
            stack.enter_context(mock.patch.object(ops.retired, "replay_retired"))
            ops.cmd_assemble(pool=POOL, mountpoint=MNT, state_dir="/tmp", loop_only=True)
        self.assertEqual((evacuating.call_count, evacuating.call_args.args[1]["zone_idx"], evacuating.call_args.args[2]), (1, 1, ["b"]))
        self.assertEqual(mount.call_args.args[2], ["/dev/md120", "/dev/md126"], "zone 0, and the piece; not the evacuated zone")

    def test_retired_slices_are_not_replayed_while_a_split_is_pending(self):
        state = pool_state()
        state["drives"][2]["partitions"].append(dict(part("d2", 5, (1 << 40, MIB), None), quarantine_cleanup={"zone_idx": 0}))
        with mock.patch.object(ops.retired, "_mounted_members", return_value=None) as roster:
            ops.retired.replay_retired(state)
            self.assertEqual(roster.call_count, 1)
            ops.retired.replay_retired(dict(state, pending_relayout={"zone_idx": 1}))
            self.assertEqual(roster.call_count, 1)

    def test_the_zone_being_evacuated_is_mounted_only_while_it_carries_the_filesystem(self):
        zone = pool_state()["zones"][1]
        for carries, expected in ((True, "/dev/md9"), (False, None)):
            with self.subTest(carries=carries), mock.patch.object(ops, "assemble_owned_zone", return_value="/dev/md9"), \
                    mock.patch.object(ops, "_carries_pool_fs", return_value=carries):
                self.assertEqual(ops._evacuating_boot_device(pool_state(), zone, [], True), expected)
        with mock.patch.object(ops, "assemble_owned_zone", return_value=None), \
                mock.patch.object(ops, "_carries_pool_fs", side_effect=AssertionError("nothing to probe")):
            self.assertIsNone(ops._evacuating_boot_device(pool_state(), zone, [], True))

    def test_a_wiped_piece_is_mounted_only_as_the_planned_array_with_the_filesystem(self):
        world = self.world()
        whole = World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        whole.relayout()
        wiped = next(n for n, c in enumerate(whole.commands, start=1) if c[:2] == ["wipefs", "-a"])
        created = World(pool_state(), tempfile.mkdtemp(dir=self.dir.name))
        self.assertTrue(created.killed(wiped))
        self.assertEqual([p.get("phase") for p in created.load()[KEY]["pieces"]], ["created", None])
        self.assertEqual(journaling.wiped_pieces(created.load()), [], "an array that was not wiped yet cannot be a Btrfs device")
        self.assertTrue(world.killed(wiped + 1))
        self.assertEqual(world.commands[-1][:3], ["btrfs", "device", "add"], "killed before the piece was saved as a zone")
        state = world.load()
        [piece] = journaling.wiped_pieces(state)
        self.assertEqual((piece["zone_idx"], piece["phase"], piece["build_ids"]), (2, "wiped", ["d0", "d1", "d2"]))
        for uuid, carries, expected in ((piece["md_uuid"], True, ["/dev/md9"]), (piece["md_uuid"], False, []), ("other", True, [])):
            with self.subTest(uuid=uuid == piece["md_uuid"], carries=carries), \
                    mock.patch.object(ops, "assemble_owned_zone", return_value="/dev/md9") as assemble, \
                    mock.patch.object(ops, "partlabel_path", return_value=None), \
                    mock.patch.object(ops.removal, "array_uuid", return_value=uuid), \
                    mock.patch.object(ops, "_carries_pool_fs", return_value=carries):
                self.assertEqual(ops._relayout_boot_devices(state, True), expected)
                self.assertEqual(assemble.call_args.args[2], ["/dev/loop1p2", "/dev/loop2p2", "/dev/loop3p2"])
        self.assertEqual(ops._relayout_boot_devices(pool_state(), True), [])


class CommandLineTests(SplitCase):
    def test_the_relayout_command_runs_the_split_and_reports_it(self):
        import contextlib
        import io
        import transcendraid as cli
        world = self.world()
        out = io.StringIO()
        with ExitStack() as stack:
            world.patches(stack)
            stack.enter_context(contextlib.redirect_stdout(out))
            code = cli.main(["--state-dir", world.tmp, "--loop-only", "--json", "relayout", "--pool", POOL])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["relayout_done"], {"zone_idx": 1, "pieces": [2, 3]})
        self.assert_consistent(world)

    def test_the_margin_reaches_the_headroom_check_and_status_text_shows_a_pending_split(self):
        import contextlib
        import io
        import transcendraid as cli
        world = self.world()
        other = pool_state()["zones"][0]["usable_bytes"]
        world.usage = {"used_bytes": int(other * 0.5) + 1, "device_size_bytes": 300 * MIB, "free_est_bytes": 280 * MIB}
        err = io.StringIO()
        with ExitStack() as stack:
            world.patches(stack)
            stack.enter_context(contextlib.redirect_stderr(err))
            code = cli.main(["--state-dir", world.tmp, "--loop-only", "relayout", "--pool", POOL, "--margin", "0.5"])
        self.assertEqual(code, 2)
        self.assertIn("insufficient headroom to split zone 1", err.getvalue())
        out = io.StringIO()
        status = {"pool": POOL, "mountpoint": MNT, "state": "PROTECTED", "redundancy": "sdr", "raw_bytes": 0, "protected_usable_bytes": 0,
                  "used_bytes": 0, "free_est_bytes": 0, "unprotected_tail_bytes": 0, "drives": [], "zones": [],
                  "relayout_status": "The split of zone 1 into zones 2, 3 stopped in phase cleared."}
        with contextlib.redirect_stdout(out):
            cli._print_status(status)
        self.assertIn("  The split of zone 1 into zones 2, 3 stopped in phase cleared.", out.getvalue().splitlines())


class RecordBlockTests(unittest.TestCase):
    """The executor does not carry recovery records over to the pieces, so the planner blocks such a zone."""

    def test_a_zone_named_by_a_recovery_record_is_not_split(self):
        cases = {"recovery receipt": lambda s: s["drives"][2]["partitions"].append(
                     dict(part("d2", 5, (1 << 40, MIB), None), recovery_name={"zone_idx": 1})),
                 "quarantine cleanup": lambda s: s["drives"][2]["partitions"].append(
                     dict(part("d2", 5, (1 << 40, MIB), None), quarantine_cleanup={"zone_idx": 1})),
                 "quarantined slot": lambda s: s["zones"][1]["members"][0].update(quarantined_slot=True)}
        for label, mark in cases.items():
            with self.subTest(label):
                state = pool_state()
                self.assertIsNone(planner.relayout_plan(state)[0]["blocked"])
                mark(state)
                self.assertEqual([p["blocked"] for p in planner.relayout_plan(state)], ["recovery records"])
                self.assertIsNone(planner.next_split(state))
                self.assertEqual(planner.relayout_view(state)["gain_bytes"], 0)

    def test_a_record_that_names_another_zone_does_not_block(self):
        state = pool_state()
        state["drives"][2]["partitions"].append(dict(part("d2", 5, (1 << 40, MIB), None), recovery_name={"zone_idx": 0}))
        self.assertIsNone(planner.relayout_plan(state)[0]["blocked"])


if __name__ == "__main__":
    unittest.main()
