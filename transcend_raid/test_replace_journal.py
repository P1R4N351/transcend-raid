#!/usr/bin/env python3
"""The replace journal. An interrupted replace is finished on the same disk or moved to another one, the
other pool commands wait for it, and a drive ID is never handed out twice."""
from __future__ import annotations

import copy
import os
import tempfile
import unittest
from contextlib import ExitStack
from subprocess import CompletedProcess
from unittest import mock

import transcend_drive_ids as drive_ids
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_replace_journal as replacing
from transcend_sys import TranscendSysError, part_path

MIB = 1024 * 1024
POOL = "trtest52"
WIDTH = {0: 4, 1: 4, 2: 3}
SPANS = {0: (4 * MIB, 124 * MIB), 1: (128 * MIB, 128 * MIB), 2: (256 * MIB, 124 * MIB)}
DISKS = {"d0": "/dev/loop1", "d1": "/dev/loop2", "d2": "/dev/loop3", "d3": "/dev/loop4"}


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the tool catches it."""


def _path(did, num):
    return part_path(DISKS[did], num) + ("#detached-d2" if did == "d2" else "")


def whole_state():
    """pool_state() before d2 failed."""
    state = pool_state()
    drive = next(d for d in state["drives"] if d["drive_id"] == "d2")
    drive.update(status="online", path=DISKS["d2"])
    for slot in [*drive["partitions"], *(m for z in state["zones"] for m in z["members"])]:
        slot["part_path"] = slot["part_path"].replace("#detached-d2", "")
    return state


def pool_state():
    """d0..d3. Zones 0 and 1 hold all four drives and zone 2 holds d1..d3; partition n of a drive is in zone n-1.
    d2 has failed and is detached."""
    zones = []
    for idx in (0, 1, 2):
        ids = ("d0", "d1", "d2", "d3") if idx < 2 else ("d1", "d2", "d3")
        start, span = SPANS[idx]
        zones.append({"zone_idx": idx, "md_path": f"/dev/md/{POOL}_z{idx}", "start_byte": start, "span_bytes": span,
                      "raid_level": "raid5", "raid_devices": WIDTH[idx], "usable_bytes": (WIDTH[idx] - 1) * span,
                      "members": [{"drive_id": did, "part_path": _path(did, idx + 1), "part_num": idx + 1} for did in ids]})
    drives = []
    for did, size in (("d0", 256), ("d1", 384), ("d2", 384), ("d3", 640)):
        nums = (1, 2) if did == "d0" else (1, 2, 3)
        drives.append({"drive_id": did, "path": DISKS[did] + ("#detached-d2" if did == "d2" else ""),
                       "size_bytes": size * MIB, "serial": f"s{did}", "status": "failed" if did == "d2" else "online",
                       "partitions": [{"part_num": n, "part_path": _path(did, n), "partuuid": f"{n:08d}-{did}",
                                       "start_byte": SPANS[n - 1][0], "span_bytes": SPANS[n - 1][1], "zone_idx": n - 1}
                                      for n in nums]})
    return {"schema": ops.STATE_SCHEMA, "pool": POOL, "mountpoint": "/tmp/mnt52", "redundancy": "sdr",
            "min_zone_bytes": 64 * MIB, "next_zone_idx": 3, "unprotected_tails": [], "zones": zones, "drives": drives}


class World:
    """The kernel's view of the arrays, the disks' partition tables and the saved state."""
    state_dir = "/tmp"

    def __init__(self, state=None):
        self.saved = copy.deepcopy(state or pool_state())
        self.saves = []
        self.commands = []
        self.kill = None
        self.tables = {}
        self.labels = {}
        self.exchanges = {}
        self.attached = {"/dev/loop1", "/dev/loop2", "/dev/loop4", "/dev/loop5", "/dev/loop6"} | {d["path"] for d in self.saved["drives"] if "#" not in d["path"]}
        self.arrays = {}
        for zone in self.saved["zones"]:
            self.arrays[zone["md_path"]] = {m["part_path"]: "in_sync" for m in zone["members"] if "#detached-" not in m["part_path"]}

    def save(self, _sd, _pool, state):
        self.saved = copy.deepcopy(state)
        self.saves.append(copy.deepcopy(state))

    def load(self, _sd, _pool):
        return copy.deepcopy(self.saved)

    def role(self, real_md, part):
        return self.arrays.get(real_md, {}).get(part)

    def active(self, real_md, strict=True):
        return {p for p, r in self.arrays.get(real_md, {}).items() if r == "in_sync"}

    def md_state(self, md_path):
        width = next(z["raid_devices"] for z in self.saved["zones"] if z["md_path"] == md_path)
        return {"present": True, "degraded": width - len(self.active(md_path)), "sync_action": "idle"}

    def settle(self, real_md):
        """What md does while the tool waits: exchanges finish, spares rebuild into missing places."""
        members = self.arrays[real_md]
        for old, new in self.exchanges.pop(real_md, []):
            if members.get(new) == "replacement":
                members[new], members[old] = "in_sync", "faulty"
        width = next(z["raid_devices"] for z in self.saved["zones"] if z["md_path"] == real_md)
        for part in sorted(p for p, r in members.items() if r == "spare"):
            if len(self.active(real_md)) < width:
                members[part] = "in_sync"

    def run(self, argv, check=True, **_kw):
        self.commands.append(list(argv))
        rc = 0
        if argv[:2] == ["mdadm", "--manage"]:
            rc = self._manage(argv[2], argv[3], argv[4:])
        if check and rc:
            raise TranscendSysError(f"{argv} failed")
        if self.kill and self.kill(argv):
            raise Killed(argv)
        return CompletedProcess(argv, rc, "", "")

    def needs(self, real_md, part):
        """Every zone is a raid5, which can do without one member."""
        there = self.active(real_md)
        return part in there and len(there) < next(z["raid_devices"] for z in self.saved["zones"] if z["md_path"] == real_md)

    def _manage(self, real_md, verb, rest):
        members = self.arrays[real_md]
        if verb == "--add" and "--replace" in rest:
            old, new = rest[rest.index("--replace") + 1], rest[0]
            assert members.get(old) == "in_sync" and new not in members, rest
            members[new] = "replacement"
            self.exchanges.setdefault(real_md, []).append((old, new))
        elif verb == "--add":
            members[rest[0]] = "spare"
        elif verb == "--fail" and rest[0] != "detached" and rest[0] in members:
            assert not self.needs(real_md, rest[0]), "the array fails without it"
            members[rest[0]] = "faulty"
        elif verb == "--remove" and rest[0] != "detached":
            if members.get(rest[0]) == "in_sync":
                return 1
            members.pop(rest[0], None)
        elif verb == "--replace":
            assert members.get(rest[0]) == "in_sync" and members.get(rest[2]) == "spare", rest
            members[rest[2]] = "replacement"
            self.exchanges.setdefault(real_md, []).append((rest[0], rest[2]))
        return 0

    def write_table(self, dev, slices, *, label_prefix, seen, partuuids):
        assert seen == self.validate(dev, loop_only=True, allow_wipe_signatures=True)[1:], "as it was checked"
        self.tables[dev] = {part_path(dev, n): guid for n, guid in enumerate(partuuids, start=1)}
        self.labels[dev] = label_prefix
        if self.kill and self.kill(["sfdisk", dev]):
            raise Killed(dev)
        return [part_path(dev, n) for n in range(1, len(slices) + 1)]

    def validate(self, dev, *, loop_only, allow_wipe_signatures=False):
        if self.tables.get(dev) and not allow_wipe_signatures:
            raise TranscendSysError(f"{dev}p1 carries signature 'linux_raid_member'; pass --force-wipe if intended")
        return self.enrolled(dev, loop_only=loop_only)

    def enrolled(self, dev, *, loop_only):
        return dev, 384 * MIB, os.path.basename(dev)

    def inventory(self):
        rows = [{"partlabel": f"{POOL}_{did}_p{n}", "type": "part", "path": part_path(path, n), "pkname": path}
                for did, path in DISKS.items() if path in self.attached for n in (1, 2, 3)]
        rows += [{"partlabel": f"{self.labels[dev]}_p{n}", "type": "part", "path": p, "pkname": dev}
                 for dev, table in self.tables.items() if dev in self.attached
                 for n, p in enumerate(table, start=1)]
        return rows

    def helpers(self, widen=None, ensure=None):
        return {
            "pool_lock": lambda sd, p: ExitStack(), "save_state": self.save, "load_state": self.load,
            "is_mounted": lambda mnt: True, "reconcile_pending_remove": None,
            "drive_present": lambda path: "#detached-" not in path and path in self.attached,
            "next_drive_id": lambda st: drive_ids.allocate(st, self.inventory()),
            "plan_tail_unlocks": lambda st, nid, limit: ([], []),
            "active_md_members": self.active, "read_md_state": self.md_state,
            "widen_existing_zone": widen or mock.MagicMock(side_effect=AssertionError("no widening planned")),
            "ensure_tail_partition": ensure or mock.MagicMock(side_effect=AssertionError("no zone to open")),
            "cmd_status": lambda **kw: {"pool": POOL},
        }

    def replace(self, new_device, old="d2", force_wipe=False, helpers=None):
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(ext, "run_cmd", self.run))
            stack.enter_context(mock.patch.object(ext.rebind, "_partition_inventory", return_value=[]))
            stack.enter_context(mock.patch.object(ext, "md_member_role", self.role))
            stack.enter_context(mock.patch.object(ext, "needs_member", self.needs))
            stack.enter_context(mock.patch.object(ext, "wait_md_idle", self.settle))
            stack.enter_context(mock.patch.object(ext, "write_gpt_partitions", self.write_table))
            stack.enter_context(mock.patch.object(ext, "validate_target_device", self.validate))
            stack.enter_context(mock.patch.object(ext, "validate_enrolled_target", self.enrolled))
            stack.enter_context(mock.patch.object(replacing, "disk_partuuids", lambda real: dict(self.tables.get(real, {}))))
            return ext.cmd_replace_impl(pool=POOL, old_target=old, new_device=new_device, state_dir=self.state_dir,
                                        loop_only=True, force_wipe=force_wipe, helpers=helpers or self.helpers())

    def kill_after(self, verb, nth=1):
        seen = []

        def hit(argv):
            if verb in argv:
                seen.append(argv)
            return len(seen) == nth and verb in argv
        self.kill = hit

    def recorded_matches_kernel(self, test):
        """Every zone's recorded members are exactly the array's active members."""
        for zone in self.saved["zones"]:
            want = {m["part_path"] for m in zone["members"]}
            test.assertEqual(self.active(zone["md_path"]), want, f"zone {zone['zone_idx']}")


def _adds(world):
    return [c for c in world.commands if c[:2] == ["mdadm", "--manage"] and c[3] == "--add"]


class DriveIdTests(unittest.TestCase):
    def test_skips_recorded_pending_and_labelled_ids_and_never_goes_back(self):
        state = {"pool": POOL, "drives": [{"drive_id": "d0"}, {"drive_id": "d1"}],
                 "pending_replace": {"new_id": "d3", "previous_ids": ["d2"]}}
        rows = [{"partlabel": f"{POOL}_d4_p1"}, {"partlabel": f"{POOL}x_d5_p1"}, {"partlabel": f"other_d5_p1"}]
        self.assertEqual(drive_ids.allocate(state, rows), "d5")
        self.assertEqual(state["next_drive_num"], 6)
        state.pop("pending_replace")
        self.assertEqual(drive_ids.allocate(state, []), "d6", "a lower free ID is not handed out again")

    def test_labelled_ids_match_only_this_pool(self):
        rows = [{"partlabel": f"{POOL}_d7_p12"}, {"partlabel": f"{POOL}_d8_px"}, {"partlabel": f"{POOL}_d9"},
                {"partlabel": None}, {"partlabel": f"a{POOL}_d10_p1"}]
        self.assertEqual(drive_ids.labelled_ids(POOL, rows), {"d7"})

    def test_exhaustion_is_an_error(self):
        state = {"pool": POOL, "drives": [{"drive_id": f"d{n}"} for n in range(drive_ids.MAX_DRIVE_IDS)]}
        with self.assertRaisesRegex(TranscendSysError, "exhausted"):
            drive_ids.allocate(state, [])


class JournalTests(unittest.TestCase):
    def _journal(self):
        state = {"pool": POOL}
        steps = [{"kind": "slot", "zone_idx": 0, "part_num": 1},
                 {"kind": "unlock", "zone_idx": 5, "part_num": 2, "start_byte": 0, "span_bytes": 1, "member_ids": ["d1", "d4"]}]
        tails = [{"drive_id": "d4", "part_num": 3, "part_path": None, "start_byte": 9, "span_bytes": 1},
                 {"drive_id": "d1", "part_num": None, "part_path": None, "start_byte": 9, "span_bytes": 1}]
        replacing.begin(state, old_id="d2", new_id="d4", target={"path": "/dev/loop5"}, slices=[(1, 1), (2, 1), (3, 1)],
                        partuuids=["A-1", "A-2", "A-3"], steps=steps, new_tails=tails)
        return state, state[replacing.KEY]

    def test_texts_name_the_drive_the_disk_and_the_command(self):
        state, journal = self._journal()
        for text in (replacing.refusal(state), replacing.advice(state)):
            self.assertIn("replace --pool trtest52 --old d2 --new /dev/loop5", text)
            self.assertIn("(as d4)", text)
        self.assertIn("0 of 2 zone steps", replacing.advice(state))
        self.assertIsNone(replacing.advice({"pool": POOL}))
        with self.assertRaises(AssertionError):
            replacing.begin(state, old_id="d2", new_id="d5", target={}, slices=[(1, 1)], partuuids=["x"], steps=[], new_tails=[])

    def test_a_disk_carries_the_journal_only_with_exactly_its_table(self):
        _, journal = self._journal()
        table = {"/dev/loop5p1": "a-1", "/dev/loop5p2": "a-2", "/dev/loop5p3": "a-3"}
        self.assertTrue(replacing.carries_journal(journal, "/dev/loop5", table))
        self.assertFalse(replacing.carries_journal(journal, "/dev/loop5", dict(table, **{"/dev/loop5p4": "x"})))
        self.assertFalse(replacing.carries_journal(journal, "/dev/loop5", dict(table, **{"/dev/loop5p2": "b-2"})))
        self.assertFalse(replacing.carries_journal(journal, "/dev/loop6", table))
        self.assertFalse(replacing.carries_journal(journal, "/dev/loop5", {}))

    def test_retarget_spends_the_old_id_and_carries_the_plan_over(self):
        _, journal = self._journal()
        journal["done"] = [0]
        journal["partitioned"] = True
        replacing.retarget(journal, new_id="d5", target={"path": "/dev/loop6"}, partuuids=["B-1", "B-2", "B-3"])
        self.assertEqual((journal["new_id"], journal["previous_ids"], journal["done"], journal["partitioned"]),
                         ("d5", ["d4"], [], False))
        self.assertEqual(journal["steps"][1]["member_ids"], ["d1", "d5"])
        self.assertEqual([t["drive_id"] for t in journal["new_tails"]], ["d5", "d1"])

    def test_boot_parts_offer_only_slices_this_replace_wrote(self):
        state = pool_state()
        replacing.begin(state, old_id="d2", new_id="d5", target={"path": "/dev/loop6"}, slices=[(1, 1), (2, 1)],
                        partuuids=["B-1", "B-2"], steps=[{"kind": "slot", "zone_idx": 0, "part_num": 1},
                                                         {"kind": "slot", "zone_idx": 1, "part_num": 2}], new_tails=[])
        state[replacing.KEY]["previous_ids"] = ["d4"]
        state["drives"].append({"drive_id": "d4", "partitions": [{"part_num": 1, "partuuid": "A-1"},
                                                                 {"part_num": 2, "partuuid": "A-2"}]})
        labels = {f"{POOL}_d4_p1": "/dev/loop5p1", f"{POOL}_d4_p2": "/dev/loop5p2",
                  f"{POOL}_d5_p1": "/dev/loop6p1", f"{POOL}_d5_p2": "/dev/loop6p2"}
        guids = {"/dev/loop5p1": "a-1", "/dev/loop5p2": "a-2", "/dev/loop6p1": "b-1", "/dev/loop6p2": "forged"}
        found = replacing.boot_parts(state, labels.get, guids.get)
        self.assertEqual(found, {0: ["/dev/loop5p1", "/dev/loop6p1"], 1: ["/dev/loop5p2"]})
        self.assertEqual(replacing.boot_parts({"pool": POOL, "drives": []}, labels.get, guids.get), {})

    def test_occupant_and_commit(self):
        state, journal = self._journal()
        journal["previous_ids"] = ["d3"]
        zone = {"zone_idx": 0, "members": [{"drive_id": "d1"}, {"drive_id": "d2"}]}
        self.assertEqual(replacing.occupant(zone, journal, "slot"), "d2")
        self.assertIsNone(replacing.occupant(zone, journal, "widen"))
        zone["members"].append({"drive_id": "d3"})
        with self.assertRaisesRegex(TranscendSysError, "single place"):
            replacing.occupant(zone, journal, "slot")
        state.update(zones=[{"zone_idx": 0, "members": [{"drive_id": "d3"}]}],
                     drives=[{"drive_id": d, "status": "online"} for d in ("d2", "d3", "d4")])
        record = {"partitions": [{"part_num": n, "part_path": f"/dev/loop5p{n}"} for n in (1, 2, 3)]}
        with self.assertRaisesRegex(TranscendSysError, "still records"):
            replacing.commit(state, journal, record)
        state["zones"][0]["members"] = [{"drive_id": "d4"}]
        replacing.commit(state, journal, record)
        self.assertEqual([d["status"] for d in state["drives"]], ["replaced", "replaced", "online"])
        self.assertEqual(state["unprotected_tails"][0]["part_path"], "/dev/loop5p3")
        self.assertNotIn(replacing.KEY, state)


class FlowCase(unittest.TestCase):
    def _finished(self, world, new_id, retired):
        self.assertNotIn(replacing.KEY, world.saved)
        statuses = {d["drive_id"]: d["status"] for d in world.saved["drives"]}
        for did in retired:
            self.assertEqual(statuses[did], "replaced")
        self.assertEqual(statuses[new_id], "online")
        for zone in world.saved["zones"]:
            self.assertIn(new_id, {m["drive_id"] for m in zone["members"]})
        record = next(d for d in world.saved["drives"] if d["drive_id"] == new_id)
        self.assertEqual([p["zone_idx"] for p in record["partitions"]], [0, 1, 2])
        world.recorded_matches_kernel(self)


class ReplaceFlowTests(FlowCase):
    def test_uninterrupted_replace_saves_the_journal_before_the_table_and_after_each_step(self):
        world = World()
        world.replace("/dev/loop5")
        first = world.saves[0]
        self.assertEqual((first[replacing.KEY]["new_id"], first[replacing.KEY]["partitioned"]), ("d4", False))
        self.assertNotIn("d4", {d["drive_id"] for d in first["drives"]})
        self.assertEqual(first["next_drive_num"], 5)
        self.assertEqual(world.saves[1][replacing.KEY]["partitioned"], True)
        self.assertEqual([s[replacing.KEY]["done"] for s in world.saves[2:5]], [[0], [0, 1], [0, 1, 2]])
        self.assertEqual(len(world.saves), 6)
        self.assertEqual(len(_adds(world)), 3)
        self._finished(world, "d4", ["d2"])

    def test_kill_while_writing_the_table_then_the_same_disk_finishes(self):
        world = World()
        world.kill = lambda argv: argv[0] == "sfdisk"
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        journal = world.saved[replacing.KEY]
        self.assertFalse(journal["partitioned"])
        self.assertNotIn("d4", {d["drive_id"] for d in world.saved["drives"]})
        world.kill = None
        world.replace("/dev/loop5")
        self._finished(world, "d4", ["d2"])

    def test_kill_after_the_first_add_then_the_same_disk_finishes_without_adding_twice(self):
        world = World()
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        self.assertEqual(world.saved[replacing.KEY]["done"], [])
        self.assertEqual(world.role(f"/dev/md/{POOL}_z0", "/dev/loop5p1"), "spare")
        world.kill = None
        world.commands.clear()
        world.replace("/dev/loop5")
        self.assertEqual([c[4] for c in _adds(world)], ["/dev/loop5p2", "/dev/loop5p3"])
        self._finished(world, "d4", ["d2"])

    def test_the_same_disk_runs_only_the_steps_left(self):
        world = World()
        world.kill_after("--add", nth=3)
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.kill = None
        world.commands.clear()
        first = len(world.saves)
        world.replace("/dev/loop5")
        self.assertEqual([c[4] for c in _adds(world)], [])
        self.assertEqual([s.get(replacing.KEY, {}).get("done") for s in world.saves[first:]], [[0, 1, 2], None])
        self._finished(world, "d4", ["d2"])

    def test_a_rebuild_that_finished_unrecorded_is_recorded(self):
        world = World()
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.settle(f"/dev/md/{POOL}_z0")
        world.kill = None
        world.commands.clear()
        world.replace("/dev/loop5")
        self.assertNotIn("/dev/loop5p1", [c[4] for c in _adds(world)])
        self._finished(world, "d4", ["d2"])

    def test_another_disk_takes_over_and_the_unrecorded_slice_leaves_the_array(self):
        world = World()
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.kill = None
        world.replace("/dev/loop6")
        self.assertIsNone(world.role(f"/dev/md/{POOL}_z0", "/dev/loop5p1"))
        self._finished(world, "d5", ["d2", "d4"])

    def test_another_disk_takes_over_finished_slots_from_the_first(self):
        world = World()
        world.kill_after("--add", nth=3)
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        self.assertEqual(world.saved[replacing.KEY]["done"], [0, 1])
        world.kill = None
        world.commands.clear()
        world.replace("/dev/loop6")
        self.assertEqual(["--replace" in c for c in _adds(world)], [True, True, False])
        self._finished(world, "d5", ["d2", "d4"])

    def test_the_id_of_a_detached_first_disk_stays_spent(self):
        world = World()
        world.kill = lambda argv: argv[0] == "sfdisk"
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.attached.discard("/dev/loop5")
        world.kill = None
        world.replace("/dev/loop6")
        self._finished(world, "d5", ["d2"])
        self.assertNotIn("d4", {d["drive_id"] for d in world.saved["drives"]})
        self.assertEqual(drive_ids.allocate(copy.deepcopy(world.saved), []), "d6")

    def test_a_hot_replace_interrupted_before_the_exchange_exchanges_on_resume(self):
        """Earlier versions added the slice with a command of its own. One that was stopped after it left a spare."""
        world = World(whole_state())
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        self.assertEqual(world.role(f"/dev/md/{POOL}_z0", "/dev/loop5p1"), "replacement")
        world.exchanges.clear()
        world.arrays[f"/dev/md/{POOL}_z0"]["/dev/loop5p1"] = "spare"
        world.kill = None
        world.commands.clear()
        world.replace("/dev/loop5")
        replaced = [c for c in world.commands if "--replace" in c]
        self.assertEqual(replaced[0][3:], ["--replace", "/dev/loop3p1", "--with", "/dev/loop5p1"])
        for zone in world.saved["zones"]:
            self.assertIsNone(world.role(zone["md_path"], part_path(DISKS["d2"], zone["zone_idx"] + 1)))
        self._finished(world, "d4", ["d2"])

    def test_a_different_old_drive_or_a_small_disk_is_refused_while_pending(self):
        world = World()
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.kill = None
        before = copy.deepcopy(world.saved)
        with self.assertRaisesRegex(TranscendSysError, "pending replace of d2"):
            world.replace("/dev/loop5", old="d1")
        needed = max(start + span for start, span in before["pending_replace"]["slices"]) // MIB + 4  # with the 4 MiB behind the last partition
        for size in (300 * MIB, needed * MIB - 1):
            small = mock.patch.object(World, "validate", lambda self, dev, **kw: (dev, size, "small"))
            with small, self.assertRaisesRegex(TranscendSysError, f"/dev/loop6 is too small to go on with the unfinished replace: .* at least {needed} MiB$"):
                world.replace("/dev/loop6")
        with self.assertRaisesRegex(TranscendSysError, "already active"):
            world.replace(DISKS["d1"])
        self.assertEqual(world.saved, before)
        with mock.patch.object(World, "validate", lambda self, dev, **kw: (dev, needed * MIB, "fits")):
            world.replace("/dev/loop6")
        self.assertNotIn("pending_replace", world.saved)

    def test_slot_finish_guards(self):
        zone = copy.deepcopy(pool_state()["zones"][0])
        md = zone["md_path"]
        with mock.patch.object(ext, "wait_md_idle"), mock.patch.object(ext, "run_cmd"), \
             mock.patch.object(ext, "md_member_role", side_effect=lambda real, part: "spare" if part.endswith("5p1") else None):
            with self.assertRaisesRegex(TranscendSysError, f"^md did not fill /dev/loop5p1 in {md}. Its disk may have failed: "):
                ext._finish_slot(state={}, z=copy.deepcopy(zone), giver="d2", new_id="d4", new_part="/dev/loop5p1", part_num=1,
                                 online=False, other_live=set())
        with mock.patch.object(ext, "wait_md_idle"), mock.patch.object(ext, "run_cmd") as run, \
             mock.patch.object(ext, "md_member_role", return_value="in_sync"), mock.patch.object(ext, "needs_member", return_value=True), \
             mock.patch.object(ext.rebind, "_partition_inventory", return_value=[{"path": m["part_path"]} for m in zone["members"]]):
            with self.assertRaisesRegex(TranscendSysError, "^/dev/loop2p1 cannot leave zone 0, which would fail without it"):
                ext._finish_slot(state={}, z=copy.deepcopy(zone), giver="d1", new_id="d4", new_part="/dev/loop5p1", part_num=1,
                                 online=True, other_live=set())
        run.assert_not_called()
        state = pool_state()
        state["drives"].append({"drive_id": "d4", "partitions": [{"part_num": 1, "part_path": "/dev/loop5p1"}]})
        journal = {"previous_ids": ["d4"]}
        with mock.patch.object(ext, "run_cmd") as run, mock.patch.object(ext, "md_member_role", return_value="in_sync"), mock.patch.object(ext, "wait_md_idle"):
            with self.assertRaisesRegex(TranscendSysError, "cannot take /dev/loop5p1"):
                ext._drop_unrecorded(state, state["zones"][0], journal, 1, "/dev/loop6p1")
        self.assertEqual([c.args[0][3] for c in run.call_args_list], ["--fail", "--remove"])
        self.assertEqual(md, zone["md_path"])

    def test_widening_and_opening_run_through_their_recorded_steps(self):
        world = World()
        zone = world.saved["zones"][2]
        journal = {"old_id": "d2", "new_id": "d4", "previous_ids": [], "done": [], "steps": []}
        widen = mock.MagicMock()
        step = {"kind": "widen", "zone_idx": 2, "part_num": 3}
        ext._widen_step(state=world.saved, z=zone, step=step, journal=journal, new_part="/dev/loop5p3",
                        state_dir="/tmp", pool=POOL, helpers=world.helpers(widen=widen))
        self.assertEqual(widen.call_args.kwargs["new_drive_id"], "d4")
        self.assertIs(widen.call_args.kwargs["progress"], step["widen"])
        order = []
        step = {"kind": "unlock", "zone_idx": 7, "part_num": 2, "start_byte": 380 * MIB, "span_bytes": 4 * MIB,
                "member_ids": ["d1", "d3", "d4"]}

        def ensure(drive, start, span, pool, plan, adopt):
            order.append(("ensure", drive["drive_id"], plan["part_num"], adopt))
            drive["partitions"].append({"part_num": plan["part_num"], "part_path": f"{drive['path']}p{plan['part_num']}",
                                        "start_byte": start, "span_bytes": span, "zone_idx": None})
        helpers = dict(world.helpers(ensure=mock.MagicMock(side_effect=ensure)),
                       save_state=lambda *a: order.append(("save", copy.deepcopy(step.get("open", {})).get("phase"))))
        with mock.patch.object(ext, "_open_array", return_value="/dev/md7") as array:
            ext._unlock_step(state=world.saved, step=step, journal=journal, new_part="/dev/loop5p2", state_dir="/tmp",
                             pool=POOL, helpers=helpers)
        # The plan is saved before the first tail partition, and each tail partition is saved at once.
        self.assertEqual(order, [("save", "planned"), ("ensure", "d1", 4, False), ("save", "planned"),
                                 ("ensure", "d3", 4, False), ("save", "planned"), ("save", "partitioned")])
        opened = array.call_args.args[1]
        self.assertEqual([m["part_path"] for m in opened["members"]], ["/dev/loop2p4", "/dev/loop4p4", "/dev/loop5p2"])
        self.assertEqual(world.saved["zones"][-1]["real_dev"], "/dev/md7")


class MovedTests(FlowCase):
    """The replace of d2 by /dev/loop5 was cut off, and md filled the slice in zone 0 by itself. Then the replace is moved to /dev/loop6. That slice can be the
    last good copy by then."""
    ZONE, FIRST, NEW = f"/dev/md/{POOL}_z0", "/dev/loop5p1", "/dev/loop6p1"

    def filled(self, *dropped):
        """So far. Members of the array can have dropped out since."""
        world = World()
        world.kill_after("--add")
        with self.assertRaises(Killed):
            world.replace("/dev/loop5")
        world.kill = None
        world.settle(self.ZONE)
        self.assertEqual(world.role(self.ZONE, self.FIRST), "in_sync")
        for part in dropped:
            del world.arrays[self.ZONE][part]
        world.commands.clear()
        return world

    def done(self, world):
        """What was done to the array of zone 0, in order."""
        return [command[3:] for command in world.commands if command[:3] == ["mdadm", "--manage", self.ZONE] and "detached" not in command]

    LEAVES = [["--fail", FIRST], ["--remove", FIRST]]

    def test_the_new_slice_is_filled_in_exchange_for_it(self):
        world = self.filled()
        world.replace("/dev/loop6")
        self.assertEqual(self.done(world), [["--add", self.NEW], ["--replace", self.FIRST, "--with", self.NEW], *self.LEAVES])
        self._finished(world, "d5", ["d2", "d4"])

    def test_or_in_the_place_of_a_member_that_has_dropped_out(self):
        """Without the slice of the first disk the array would fail."""
        world = self.filled("/dev/loop1p1")
        world.replace("/dev/loop6")
        self.assertEqual(self.done(world), [["--add", self.NEW], *self.LEAVES])
        self.assertEqual(world.active(self.ZONE), {"/dev/loop2p1", "/dev/loop4p1", self.NEW})

    def test_a_move_that_is_cut_off_as_well_goes_on(self):
        """After every command of the first zone, and with md's work done meanwhile or not."""
        for dropped in ((), ("/dev/loop1p1",)):
            for step in range(4 - len(dropped)):
                for goes_on in (False, True):
                    world, count = self.filled(*dropped), [0]

                    def kill(argv):
                        count[0] += argv[:3] == ["mdadm", "--manage", self.ZONE]
                        return count[0] == step + 1
                    world.kill = kill
                    with self.subTest(dropped=dropped, step=step, goes_on=goes_on):
                        with self.assertRaises(Killed):
                            world.replace("/dev/loop6")
                        world.kill = None
                        if goes_on:
                            world.settle(self.ZONE)
                        world.replace("/dev/loop6")
                        self.assertEqual(sum(command == ["--add", self.NEW] for command in self.done(world)), 1)
                        self.assertEqual(world.active(self.ZONE), {f"/dev/loop{n}p1" for n in (1, 2, 4, 6)} - set(dropped))
                        self.assertIsNone(world.role(self.ZONE, self.FIRST))

    def test_a_third_disk_does_not_wait_for_a_copy_to_the_second_one(self):
        world, third = self.filled(), "/dev/loop7p1"
        world.kill_after("--replace")
        with self.assertRaises(Killed):
            world.replace("/dev/loop6")
        world.kill = None
        world.commands.clear()
        world.replace("/dev/loop7")
        self.assertEqual(self.done(world), [["--fail", self.NEW], ["--remove", self.NEW], ["--add", third], ["--replace", self.FIRST, "--with", third], *self.LEAVES])
        self._finished(world, "d6", ["d2", "d4", "d5"])

    def test_when_md_puts_the_new_slice_out_the_first_one_stays(self):
        world = self.filled()

        def settle(real_md):
            world.exchanges.clear()
            world.arrays[real_md][self.NEW] = "faulty"
        with mock.patch.object(world, "settle", settle), self.assertRaisesRegex(
                TranscendSysError, f"^md did not fill {self.NEW} in {self.ZONE}. Its disk may have failed: see the kernel log, "
                                   "and run the command again, with another disk if it has$"):
            world.replace("/dev/loop6")
        self.assertEqual((world.role(self.ZONE, self.FIRST), self.done(world)), ("in_sync", [["--add", self.NEW]]))
        world.commands.clear()
        world.replace("/dev/loop6")
        self.assertEqual(self.done(world), [["--remove", self.NEW], ["--add", self.NEW], ["--replace", self.FIRST, "--with", self.NEW], *self.LEAVES])
        self._finished(world, "d5", ["d2", "d4"])

    def test_a_slice_that_the_array_needs_is_never_taken_out(self):
        """Also not by a widening, whose spare md can have given the place of a member that has failed. Only one that is attached can come back, and md can refuse it."""
        zone = pool_state()["zones"][0]
        out = [member["part_path"] for member in zone["members"]][:2]
        for there in ([], out):
            with self.subTest(there), mock.patch.object(ext, "needs_member", return_value=True) as needs, mock.patch.object(ext, "_add_slice") as add, \
                    mock.patch.object(ext, "run_cmd") as run, mock.patch.object(ext, "wait_md_idle") as wait, \
                    mock.patch.object(ext, "md_member_role", side_effect=lambda md, part: None if part in out else "in_sync"), \
                    mock.patch.object(ext.rebind, "_partition_inventory", return_value=[{"path": part} for part in there]), self.assertRaisesRegex(
                        TranscendSysError, f"^{self.FIRST} cannot leave zone 0, which would fail without it: too many other drives have dropped out of the zone. "):
                ext._release_earlier_slice("state", zone, {"path": "grow", "phase": "added"}, self.FIRST)
            run.assert_not_called()
            self.assertEqual(add.call_args_list, [mock.call("state", self.ZONE, part, check=False) for part in there])
            self.assertEqual(wait.call_count, len(there))
            self.assertEqual({call.args for call in needs.call_args_list}, {(self.ZONE, self.FIRST)})


class GateTests(unittest.TestCase):
    def _saved_with_journal(self, tmp):
        state = pool_state()
        replacing.begin(state, old_id="d2", new_id="d4", target={"path": "/dev/loop5"}, slices=[(1, 1)],
                        partuuids=["A-1"], steps=[{"kind": "slot", "zone_idx": 0, "part_num": 1}], new_tails=[])
        ops.save_state(tmp, POOL, state)

    def test_other_commands_wait_and_status_names_the_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._saved_with_journal(tmp)
            with mock.patch.object(ops, "refresh_device_paths"), \
                 mock.patch.object(ops.removal, "account_free_partitions") as free:
                with self.assertRaisesRegex(TranscendSysError, "--old d2 --new /dev/loop5"):
                    ops._load_operational_state(tmp, POOL, True, allow_removal=True, allow_reclaim=True)
                state = ops._load_operational_state(tmp, POOL, True, allow_removal=True, allow_reclaim=True,
                                                    read_only=True, allow_replace=True)
                free.assert_not_called()
            self.assertEqual(state[replacing.KEY]["new_id"], "d4")

    def test_status_reports_the_pending_replace(self):
        state = pool_state()
        replacing.begin(state, old_id="d2", new_id="d4", target={"path": "/dev/loop5"}, slices=[(1, 1)],
                        partuuids=["A-1"], steps=[{"kind": "slot", "zone_idx": 0, "part_num": 1}], new_tails=[])
        with mock.patch.object(ops, "_load_operational_state", return_value=state), \
             mock.patch.object(ops, "_is_mounted", return_value=False), \
             mock.patch.object(ops, "_collect_zone_views", return_value=([], 0, 0)), \
             mock.patch.object(ops, "_collect_drive_views", return_value=([], [])), \
             mock.patch.object(ops, "_removal_report", return_value={}):
            out = ops.cmd_status(pool=POOL, state_dir="/tmp", loop_only=True)
        self.assertEqual(out["pending_replace"]["new_id"], "d4")
        self.assertIn("--old d2 --new /dev/loop5", out["replace_status"])

    def test_assemble_offers_the_slices_a_pending_replace_may_have_added(self):
        state = pool_state()
        replacing.begin(state, old_id="d2", new_id="d4", target={"path": "/dev/loop5"}, slices=[(1, 1), (2, 1)],
                        partuuids=["A-1", "A-2"], steps=[{"kind": "slot", "zone_idx": 0, "part_num": 1},
                                                         {"kind": "slot", "zone_idx": 1, "part_num": 2}], new_tails=[])
        labels = {f"{POOL}_d4_p1": "/dev/loop5p1", f"{POOL}_d4_p2": "/dev/loop5p2"}
        guids = {"/dev/loop5p1": "a-1", "/dev/loop5p2": "not-written-here"}
        seen = {}

        def owned(pool, zone, parts, active, loop_only, start=None):
            seen[zone["zone_idx"]] = list(parts)
            return f"/dev/md{zone['zone_idx']}"
        recorded = lambda pool, zone: [m["part_path"] for m in zone["members"] if "#detached-" not in m["part_path"]]
        with ExitStack() as stack:
            for name, value in (("pool_lock", ExitStack()), ("load_state", state), ("refresh_device_paths", None),
                                ("_locate_rebuilt_alias", None), ("_scan_and_mount_pool", "fs"), ("save_state", None),
                                ("cmd_status", {}), ("run_cmd", None)):
                stack.enter_context(mock.patch.object(ops, name, return_value=value))
            stack.enter_context(mock.patch.object(ops, "_resolve_zone_parts", side_effect=recorded))
            stack.enter_context(mock.patch.object(ops, "partlabel_path", side_effect=lambda label, _own=None: labels.get(label)))
            stack.enter_context(mock.patch.object(ops, "_partuuid_of", side_effect=guids.get))
            stack.enter_context(mock.patch.object(ops, "assemble_owned_zone", side_effect=owned))
            stack.enter_context(mock.patch.object(ops.reclaim, "replay_quarantine"))
            stack.enter_context(mock.patch.object(ops.rebuild_alias, "restore", return_value=[]))
            stack.enter_context(mock.patch.object(ops.retired, "replay_retired"))
            ops.cmd_assemble(pool=POOL, mountpoint="/tmp/mnt52", state_dir="/tmp", loop_only=True)
        self.assertEqual(seen[0][-1], "/dev/loop5p1")
        self.assertNotIn("/dev/loop5p2", seen[1])
        self.assertNotIn("/dev/loop5p1", seen[2])

    def test_monitor_only_alerts_while_a_replace_is_pending(self):
        report = {"pending_replace": {"new_id": "d4"}, "degraded_zones": 3, "missing_zones": 0, "mounted": True}
        with mock.patch.object(ops, "cmd_status", return_value=dict(report)), \
             mock.patch.object(ops, "cmd_reprotect", side_effect=AssertionError("reprotect must not run")):
            out = ops.cmd_monitor(pool=POOL, state_dir="/tmp", loop_only=True)
        self.assertEqual(out["action"], "alert_only")

    def test_add_skips_ids_labelled_on_attached_disks(self):
        state = pool_state()
        for d in state["drives"]:
            d["status"] = "online"
        saves = []
        rows = [{"partlabel": f"{POOL}_d4_p1", "type": "part", "path": "/dev/loop9p1", "pkname": "/dev/loop9"}]
        with mock.patch.object(ops, "pool_lock", return_value=ExitStack()), \
             mock.patch.object(ops, "_load_operational_state", return_value=state), \
             mock.patch.object(ops, "_is_mounted", return_value=True), \
             mock.patch.object(ops, "validate_target_device", return_value=("/dev/loop6", 640 * MIB, "s6")), \
             mock.patch.object(ops, "verify_add_zones_healthy"), \
             mock.patch.object(ops, "_plan_tail_unlocks", return_value=([], [])), \
             mock.patch.object(rebind, "_partition_inventory", return_value=rows), \
             mock.patch.object(ops, "save_state", side_effect=lambda sd, p, st: saves.append(copy.deepcopy(st))), \
             mock.patch.object(ops, "write_gpt_partitions", side_effect=Killed) as table:
            with self.assertRaises(Killed):
                ops.cmd_add(pool=POOL, device="/dev/loop6", state_dir="/tmp", loop_only=True, force_wipe=False)
        self.assertEqual(table.call_args.kwargs["label_prefix"], f"{POOL}_d5")
        self.assertEqual(len(saves), 1, "the add journal is saved before the partition table")
        self.assertEqual((saves[0]["pending_add"]["new_id"], saves[0]["next_drive_num"]), ("d5", 6))


if __name__ == "__main__":
    unittest.main()
