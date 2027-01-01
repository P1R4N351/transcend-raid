"""The disk of a missing drive comes back. replace refused to replace a "live active" drive "with itself", and add said that the disk is in the pool. A
pool that cannot repair itself without the drive, like one of two drives, could never have this disk again.

Either nothing of the pool is on the disk: it was wiped elsewhere, or has the partitions of another pool. Its serial number is still that of the drive.
Or everything is as it was when the drive left, but the pool was used since then: md takes none of its slices."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shutil
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest import mock

import test_replace_journal as simulated
import transcend_old_arrays as old_arrays
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_replace_journal as replacing
import transcend_sys as storage
import transcendraid as cli
from transcend_sys import TranscendSysError, part_path

GIB = 1024 ** 3
DISK, NODE = "/dev/loop8", "/dev/loop2"  # where the disk is now, and where the drive was
AWAY = "#detached-d1"


def pool(away=True, **drive):
    """Two drives; d1 is away unless said otherwise. Its saved record can be changed."""
    mark = AWAY if away else ""
    drives = [{"drive_id": "d0", "path": "/dev/loop1", "serial": "s0", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1"}]},
              {"drive_id": "d1", "path": NODE + mark, "serial": "s1", "status": "missing", "partitions": [{"part_num": 1, "part_path": f"{NODE}p1{mark}"}], **drive}]
    return {"pool": "tank", "drives": drives, "zones": [{"zone_idx": 0, "md_path": "/dev/md/tank_z0", "start_byte": 4194304, "span_bytes": GIB}]}


class ReplaceTests(unittest.TestCase):
    def reconcile(self, state, node=DISK, serial="s1", active=("/dev/loop1p1",), force_wipe=False):
        return ext._reconcile_recycled_target(state, state["drives"][1], node, serial, "tank", lambda *_, **__: set(active), force_wipe)

    def test_the_disk_of_a_missing_drive_is_taken_at_any_node(self):
        for node in (DISK, NODE):
            with self.subTest(node):
                self.assertEqual(self.reconcile(pool(), node), {"/dev/loop1p1"})

    def test_a_drive_that_the_pool_uses_is_not_replaced_by_itself(self):
        used = ("/dev/loop1p1", NODE + "p1")
        for name, state, node, serial, active in (("its node", pool(away=False), NODE, "s1", used), ("no serial number", pool(away=False, serial=""), NODE, "", used),
                                                  ("another node of the disk", pool(away=False), DISK, "s1", used),
                                                  ("another disk with its serial number", pool(away=False), DISK, "s1", used[:1])):
            for force_wipe in (False, True):
                with self.subTest(name, force_wipe=force_wipe), self.assertRaisesRegex(TranscendSysError, "live active drive d1 with itself"):
                    self.reconcile(state, node, serial, active, force_wipe)

    def test_a_drive_that_no_zone_uses_can_have_its_disk_when_that_may_be_wiped(self):
        for state, serial in ((pool(away=False), "s1"), (pool(away=False, status="failed"), "s1"), (pool(away=False, status="online", serial=""), "")):
            with self.subTest(status=state["drives"][1]["status"]):
                self.assertEqual(self.reconcile(state, NODE, serial, force_wipe=True), {"/dev/loop1p1"})
                with self.assertRaisesRegex(TranscendSysError, "^/dev/loop2 is the disk of d1, which no zone uses now; pass --force-wipe to wipe it and write everything to it again$"):
                    self.reconcile(state, NODE, serial)

    def test_the_disk_of_another_drive_is_refused(self):
        state = pool()
        with mock.patch.object(replacing, "disk_partuuids", return_value={}), self.assertRaisesRegex(TranscendSysError, "replacement device /dev/loop9 is already active in tank"):
            self.reconcile(state, "/dev/loop9", "s0")

    def test_disks_that_show_the_same_serial_number(self):
        """Some USB bridges give every disk the same one. A partition that is on record as the drive's proves its disk."""
        state = pool(serial="USB", partitions=[{"part_num": 1, "part_path": NODE + "p1" + AWAY, "partuuid": "AB-1"}, {"part_num": 2, "part_path": NODE + "p2" + AWAY, "partuuid": None}])
        state["drives"][0].update(serial="USB", partitions=[{"part_num": 1, "part_path": "/dev/loop1p1", "partuuid": "AB-0"}])
        for found, taken in (({"p1": "ab-1", "p2": "else"}, True), ({"p2": "ab-1"}, True), ({}, False), ({"p1": "ab-0"}, False), ({"p1": "", "p2": "none"}, False)):
            with self.subTest(found=found), mock.patch.object(replacing, "disk_partuuids", return_value=found) as look:
                if taken:
                    self.assertEqual(self.reconcile(state, serial="USB"), {"/dev/loop1p1"})
                else:
                    with self.assertRaisesRegex(TranscendSysError, "replacement device /dev/loop8 is already active in tank"):
                        self.reconcile(state, serial="USB")
                look.assert_called_once_with(DISK)
        state["drives"][0]["path"] = DISK
        with mock.patch.object(replacing, "disk_partuuids", return_value={"p1": "ab-1"}), self.assertRaisesRegex(TranscendSysError, "already active in tank"):
            self.reconcile(state, serial="USB")

    def test_a_pending_removal_asks_the_same_of_the_disk(self):
        for number, known in ((0, True), (1, False)):
            state = {**pool(), "pending_remove": {"drive_id": "d1"}}
            state["drives"][0]["serial"] = "s1"
            with self.subTest(known=known), mock.patch.object(ext, "_refuse_disk_of_another_drive", side_effect=TranscendSysError("asked")) as asked, \
                    self.assertRaisesRegex(TranscendSysError, "asked"):
                ext._reconcile_replace_pending_remove(pool="tank", state_dir="/tmp", state=state, old_target=f"d{number}", real_new=DISK, serial="s1", helpers={})
            asked.assert_called_once_with(state, state["drives"][number], DISK, "s1", "tank")


class Returned(simulated.World):
    """d2 was away while the pool was used. Now it is attached again with its old slices, and no array has taken one of them. A load finds each drive by its
    partitions, as the real one does. `stop_at`: the power fails after so many writes, and `failed` says after which. The arrays are also shown in a
    directory like sysfs, so that the real check of the old arrays runs."""

    def __init__(self, test, status="online"):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.sysfs, self.state_dir = Path(tmp.name) / "block", os.path.join(tmp.name, "state")
        self.sysfs.mkdir(), os.mkdir(self.state_dir)
        self.serial, self.gone = "", set()  # what every disk shows, and the members whose disk is gone while md still lists them
        state = simulated.pool_state()
        for zone in state["zones"]:
            zone["md_path"] = f"/dev/md_{simulated.POOL}_z{zone['zone_idx']}"  # a name of its own in sysfs
        for drive in state["drives"][2:]:
            tail = {"part_num": 4, "part_path": f"{simulated.DISKS[drive['drive_id']]}p4", "start_byte": 380 * simulated.MIB, "span_bytes": 2 * simulated.MIB}
            drive["partitions"].append({**tail, "zone_idx": None})
            state["unprotected_tails"].append({**tail, "drive_id": drive["drive_id"]})
        ids = {f"{part['part_num']:08d}-0000-4000-8000-0000000000{drive['drive_id']}": (drive["drive_id"], part) for drive in state["drives"] for part in drive["partitions"]}
        for guid, (_, part) in ids.items():
            part["partuuid"] = guid
        for ref in (ref for drive in state["drives"] for ref in (drive, *drive["partitions"], *(m for zone in state["zones"] for m in zone["members"]))):
            for name in {"path", "part_path"} & set(ref):
                ref[name] = ref[name].removesuffix("#detached-d2")
        state["drives"][2]["status"] = status
        super().__init__(state)
        self.attached.add(simulated.DISKS["d2"])
        for members in self.arrays.values():
            for part in [part for part in members if part.startswith(simulated.DISKS["d2"])]:
                del members[part]
        for guid, (did, part) in ids.items():
            self.tables.setdefault(simulated.DISKS[did], {})[part_path(simulated.DISKS[did], part["part_num"])] = guid
            self.labels[simulated.DISKS[did]] = f"{simulated.POOL}_{did}"
        self.writes, self.stop_at, self.failed = 0, None, None
        self.keep()

    def keep(self):
        """Write the pool's file."""
        Path(self.state_dir, simulated.POOL + ".json").write_text(json.dumps(self.saved))

    def has_failed(self, md):
        width = next(zone["raid_devices"] for zone in self.saved["zones"] if zone["md_path"] == md)
        return len(self.active(md) - self.gone) < width - 1

    def show(self):
        """The disks with their partitions, and the arrays with their members, as sysfs has them now."""
        shutil.rmtree(self.sysfs)
        rows = [(os.path.basename(disk), path) for disk, table in self.tables.items() if disk in self.attached for path in table]
        files = {self.sysfs / disk / os.path.basename(path) / "partition": "1" for disk, path in rows}
        for md, members in self.arrays.items():
            array = self.sysfs / os.path.basename(md)
            files |= {array / "md" / "array_state": "broken" if self.has_failed(md) and not self.gone else "clean", array / "md" / "metadata_version": "1.2"}
            for part, word in members.items():
                name = os.path.basename(part)
                files |= {array / "slaves" / name / "size": "1", array / "md" / f"dev-{name}" / "state": word}
                if part not in self.gone:
                    files[array / "md" / f"dev-{name}" / "block" / "dev"] = "7:1"
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + "\n")

    def whole(self, dev, _loop_only):
        """lsblk's record of a disk."""
        above = lambda part: [{"path": md, "type": "raid5"} for md, members in self.arrays.items() if part in members]
        parts = [{"path": part, "type": "part", "fstype": "linux_raid_member", "children": above(part)} for part in self.tables.get(dev, {})]
        return dev, {"path": dev, "type": "loop", "size": 384 * simulated.MIB, "serial": self.serial, "children": parts}

    def validate(self, dev, *, loop_only, allow_wipe_signatures=False):
        self.show()
        storage._check_target_tree(self.whole(dev, loop_only)[1], set(self.arrays), allow_wipe_signatures)
        return self.enrolled(dev, loop_only=loop_only)

    def enrolled(self, dev, *, loop_only):
        return storage._target_identity(*self.whole(dev, loop_only))

    def guid(self, path):
        return next((guid for table in self.tables.values() for part, guid in table.items() if part == path), None)

    def _manage(self, real_md, verb, rest):
        if verb == "--add" and self.has_failed(real_md):
            return 1  # "has failed so using --add cannot work and might destroy data"
        return max(super(Returned, self)._manage(real_md, verb, [part]) for part in rest) if verb == "--remove" else super()._manage(real_md, verb, rest)

    def inventory(self):
        return [{"partlabel": f"{self.labels[disk]}_p{number}", "partuuid": guid, "type": "part", "path": path, "pkname": disk, "serial": "of " + disk}
                for disk, table in self.tables.items() for number, (path, guid) in enumerate(table.items(), start=1)]

    def load(self, *where):
        state = super().load(*where)
        with mock.patch.object(rebind, "_partition_inventory", self.inventory):
            rebind.refresh_device_paths(state, False)
        return state

    def settle(self, real_md):
        super().settle(real_md)
        self.show()

    def wrote(self, what):
        self.writes += 1
        if self.writes == self.stop_at:
            self.failed = what
            raise simulated.Killed(what)

    def save(self, *state):
        super().save(*state)
        self.keep()
        self.wrote("the pool's file")

    def write_table(self, dev, slices, **more):
        parts = super().write_table(dev, slices, **more)
        self.wrote("the partition table")
        return parts

    def run(self, argv, *args, **more):
        if argv[0] == "udevadm":
            self.show()
            return CompletedProcess(argv, 0, "", "")
        if argv[0] == "wipefs":  # of a whole disk: what is on its partitions, lsblk names
            return CompletedProcess(argv, 0, '{"signatures": [{"type": "gpt", "usage": "partition-table"}]}', "")
        if argv[:2] == ["sfdisk", "--json"]:  # of a disk on which Linux shows no partition
            return CompletedProcess(argv, 0, '{"partitiontable": {}}', "")
        reply = super().run(argv, *args, **more)
        self.show()
        self.wrote(argv[3] if argv[1] == "--manage" else argv[1])
        return reply

    def bring_back(self, disk="d2", **more):
        """replace d2 by this disk, or another drive with old=."""
        with contextlib.ExitStack() as stack:
            for name, stand_in in (("MD_SYSFS", self.sysfs), ("run_cmd", self.run), ("_whole_target", self.whole), ("_ends", lambda path: (b"", b"")), ("_read_mounts", lambda: set(self.arrays))):
                stack.enter_context(mock.patch.object(storage, name, stand_in))
            stack.enter_context(mock.patch.object(old_arrays, "_partuuid", self.guid))
            return self.replace(simulated.DISKS.get(disk, disk), force_wipe=more.pop("force_wipe", True), **more)


class ReturnTests(unittest.TestCase):
    def finished(self, world, new_id="d4"):
        """The disk is a drive of the pool under a new ID, and has all slices that d2 had."""
        self.assertNotIn(replacing.KEY, world.saved)
        drives = {d["drive_id"]: d for d in world.saved["drives"]}
        self.assertEqual({did: d["status"] for did, d in drives.items()}, {"d0": "online", "d1": "online", "d2": "replaced", "d3": "online", new_id: "online"})
        self.assertEqual((drives[new_id]["path"], drives["d2"]["path"]), ("/dev/loop3", "/dev/loop3#detached-d2"))
        self.assertEqual([sorted(m["drive_id"] for m in zone["members"]) for zone in world.saved["zones"]],
                         [["d0", "d1", "d3", new_id], ["d0", "d1", "d3", new_id], ["d1", "d3", new_id]])
        world.recorded_matches_kernel(self)
        self.assertEqual({part: role for members in world.arrays.values() for part, role in members.items() if role != "in_sync"}, {})

    def test_the_disk_is_built_again(self):
        for status in ("online", "missing", "failed"):
            for old in ("d2", "/dev/loop3"):
                with self.subTest(status=status, old=old):
                    world = Returned(self, status)
                    world.bring_back(old=old)
                    self.finished(world)
                    self.assertEqual([command for command in world.commands if command[3] in ("--fail", "--replace") and "detached" not in command and "#detached-d2" not in command[4]], [])

    def put_out(self, did="d2", word="faulty", world=None):
        """md has put all slices of a drive out after errors, or still lists them while the disk is gone."""
        world = world or Returned(self)
        for zone in world.saved["zones"]:
            for member in zone["members"]:
                if member["drive_id"] == did:
                    world.arrays[zone["md_path"]][member["part_path"]] = word
                    world.gone |= {member["part_path"]} if word != "faulty" else set()
        return world

    def test_the_disk_of_a_drive_that_md_has_put_out(self):
        world = self.put_out()
        world.bring_back()
        self.finished(world)
        self.assertEqual([command[2:] for command in world.commands[:3]], [[f"/dev/md_{simulated.POOL}_z{n}", "--remove", f"/dev/loop3p{n + 1}"] for n in (0, 1, 2)])

    def unchanged(self, world, message, *args, **more):
        before = copy.deepcopy((world.saved, world.arrays, world.tables, world.commands, world.writes))
        with self.assertRaisesRegex(TranscendSysError, message):
            world.bring_back(*args, **more)
        self.assertEqual((world.saved, world.arrays, world.tables, world.commands, world.writes), before)

    def test_the_disk_is_not_wiped_while_a_zone_may_need_it(self):
        """A second drive has dropped out, so the zones have failed. The slices of the one that left last can bring them back."""
        for name, make in (("the other drive is out", lambda: self.put_out("d1")), ("its disk is gone", lambda: self.put_out("d1", "in_sync")),
                           ("both were put out", lambda: self.put_out("d1", world=self.put_out()))):
            with self.subTest(name):
                self.unchanged(make(), f"^refusing target: /dev/loop3p1 belongs to d2 of pool {simulated.POOL}, and zone 0 may need it, .*Do not wipe this disk before the others are back$")
        self.unchanged(self.put_out("d1"), "^refusing target: /dev/loop2p1 belongs to d1 of .*zone 0 may need it", "d1", old="d1")

    def test_nor_by_a_replace_that_was_begun_with_another_disk(self):
        world = Returned(self)
        world.stop_at = 2
        with self.assertRaises(simulated.Killed):
            world.bring_back("/dev/loop5")
        self.assertEqual((world.failed, world.saved[replacing.KEY]["new_id"]), ("the partition table", "d4"))
        self.unchanged(self.put_out("d1", world=world), "^refusing target: /dev/loop3p1 belongs to d2 of .*zone 0 may need it")

    def test_a_replace_that_was_begun_with_another_disk_asks_for_consent_as_well(self):
        """Also when nothing is on the drive's own disk any more."""
        for wiped, message in ((False, "carries signature .*; pass --force-wipe if intended$"), (True, "^/dev/loop3 is the disk of d2, which no zone uses now; pass --force-wipe")):
            world = Returned(self)
            world.stop_at = 2
            with self.assertRaises(simulated.Killed):
                world.bring_back("/dev/loop5")
            if wiped:
                world.load = lambda *_, world=world: copy.deepcopy(world.saved)  # the drive is still found
                world.tables["/dev/loop3"] = {}
            with self.subTest(wiped=wiped):
                self.unchanged(world, message, force_wipe=False)

    def test_nothing_is_taken_out_of_an_array_before_every_check_has_passed(self):
        world = self.put_out()
        world.serial = "USB"
        for drive in world.saved["drives"]:
            drive["serial"] = "USB"
        world.tables["/dev/loop5"] = {}
        self.unchanged(world, "live active drive d2 with itself ./dev/loop5.$", "/dev/loop5")
        with mock.patch.object(ext, "_preflight_replace_zones", side_effect=TranscendSysError("a zone is being rebuilt")):
            self.unchanged(world, "a zone is being rebuilt")
        world.bring_back()
        self.finished(world)

    def test_the_drive_counts_as_away_from_the_moment_its_disk_is_taken(self):
        world = Returned(self)
        world.bring_back()
        for saved in world.saves:
            d2 = saved["drives"][2]
            refs = [*d2["partitions"], *(m for zone in saved["zones"] for m in zone["members"] if m["drive_id"] == "d2"), *(t for t in saved["unprotected_tails"] if t["drive_id"] == "d2")]
            self.assertEqual({ref["part_path"].partition("#")[2] for ref in refs}, {"detached-d2"})
            self.assertEqual(d2["path"], "/dev/loop3#detached-d2")
            others = [*(p for drive in saved["drives"] if drive is not d2 for p in drive["partitions"]), *(t for t in saved["unprotected_tails"] if t["drive_id"] == "d3" and t["part_num"])]
            self.assertFalse([ref["part_path"] for ref in others if "#" in ref["part_path"]])

    def test_after_a_power_failure_the_same_command_finishes_it(self):
        for make in (lambda: Returned(self), self.put_out):
            reference = make()
            reference.bring_back()
            hit = set()
            for stop_at in range(1, reference.writes + 1):
                world = make()
                world.stop_at = stop_at
                with self.assertRaises(simulated.Killed):
                    world.bring_back()
                hit.add(world.failed)
                # Until the new table is written the disk still has d2's slices, and it is given yet another ID.
                begun = replacing.KEY in world.saved
                new_id = "d5" if begun and world.labels["/dev/loop3"].endswith("_d2") else "d4"
                with self.subTest(after=world.failed, write=stop_at, put_out=len(world.arrays)):
                    for members in world.arrays.values():
                        self.assertFalse([part for part in members if part.startswith("/dev/loop3p") and new_id == "d5"])
                    if begun or world.saved["drives"][-1]["drive_id"] == "d3":
                        world.bring_back()
                    self.finished(world, new_id)
            self.assertEqual(hit, {"the pool's file", "the partition table", "--zero-superblock", "--add", "--fail", "--remove"})

    def test_a_disk_that_the_pool_uses_or_that_may_not_be_wiped_stays_as_it_is(self):
        world = Returned(self)
        self.unchanged(world, "pass --force-wipe if intended", force_wipe=False)
        self.unchanged(world, f"/dev/loop4p1 belongs to d3 of pool {simulated.POOL}, and zone 0 may need it, ", "d3", old="d3")
        self.unchanged(world, f"/dev/loop4p1 is still in use by d3 of pool {simulated.POOL}; remove the drive from that pool, ", "d3")

    def test_a_drive_that_serves_some_zones_has_to_leave_them_first(self):
        """Its cable was loose for a moment, and two of three zones went on without it. Then the computer was started once without the drive, and the pool was used."""
        world = Returned(self)
        zone = world.saved["zones"][2]
        part = next(member["part_path"] for member in zone["members"] if member["drive_id"] == "d2")
        world.arrays[zone["md_path"]][part] = "in_sync"
        self.unchanged(world, f"^refusing target: {part} is still in use by d2 of pool {simulated.POOL}[.] If other zones run without this drive, the health check repairs them, ")
        del world.arrays[zone["md_path"]][part]
        world.bring_back()
        self.finished(world)

    def test_another_replace_gives_up_only_the_drive_it_replaces(self):
        state = Returned(self).saved
        for old, given_up in (("d1", (state, "d1")), ("/dev/loop2", (state, "d1")), ("d9", None), (None, None)):
            with self.subTest(old=old):
                self.assertEqual(ext._given_up(state, old), given_up)
        self.assertIsNone(ext._given_up(Returned(self, "removed").saved, "d2"))


class AddTests(unittest.TestCase):
    """add would open a second place for the disk beside the missing drive's."""

    def add(self, state, node=DISK, serial="s1", device="/dev/disk/by-id/x", force_wipe=False):
        saved = copy.deepcopy(state)
        with mock.patch.object(ops, "validate_target_device", return_value=(node, 2 * GIB, serial)) as self.validate, mock.patch.object(ops.old_arrays, "release") as self.release, \
             mock.patch.object(ops, "verify_add_zones_healthy", side_effect=InterruptedError), self.assertRaises((TranscendSysError, InterruptedError)) as caught:
            ops._start_add(pool="tank", state=state, device=device, state_dir="/tmp", loop_only=False, force_wipe=force_wipe, helpers={})
        self.assertEqual(state, saved)
        return str(caught.exception) if isinstance(caught.exception, TranscendSysError) else "taken"

    def test_add_points_to_replace_for_the_disk_of_a_missing_drive(self):
        """Its status is still missing, or failed after the pool has repaired itself while the wiped disk was attached."""
        for state in (pool(), pool(status="failed")):
            self.assertEqual(self.add(state), "device /dev/loop8 is already in pool tank as d1, whose partitions are gone: use replace --old d1 --new /dev/loop8")

    BUILD = "; if no zone uses it any more, replace --old d1 --new /dev/loop2 --force-wipe wipes it and writes everything to it again"

    def test_add_says_that_an_attached_drive_is_in_the_pool(self):
        for node, serial, way in ((NODE, "s1", self.BUILD), (DISK, "s1", ""), (NODE, "", self.BUILD)):
            with self.subTest(node=node, serial=serial):
                self.assertEqual(self.add(pool(away=False), node, serial), f"device {node} is already in pool tank as d1{way}")

    def test_the_commands_that_it_names_have_a_name_that_lasts(self):
        for state, way in ((pool(), "use replace --old d1 --new /dev/disk/by-id/ata-X"), (pool(away=False, path=DISK), "replace --old d1 --new /dev/disk/by-id/ata-X --force-wipe")):
            with mock.patch.object(ops, "lasting_name", return_value="/dev/disk/by-id/ata-X") as name:
                self.assertIn(way, self.add(state))
                name.assert_called_with(DISK)

    def test_add_says_so_before_it_looks_at_what_is_on_the_disk(self):
        """Its signatures and the pool that still lists its slices say something else: pass --force-wipe, or remove the drive from that pool first."""
        for force_wipe in (False, True):
            with self.subTest(force_wipe=force_wipe):
                self.assertEqual(self.add(pool(away=False), NODE, device=NODE, force_wipe=force_wipe), f"device {NODE} is already in pool tank as d1{self.BUILD}")
                self.release.assert_not_called()
                self.validate.assert_not_called()

    def test_add_takes_the_disk_of_a_drive_that_has_left_the_pool(self):
        for status in ("removed", "replaced"):
            with self.subTest(status):
                self.assertEqual(self.add(pool(status=status)), "taken")
        self.assertEqual(self.add(pool(), serial="s8"), "taken")


class StatusTests(unittest.TestCase):
    """status says when a pool runs without a drive that is attached."""
    OUT = "The pool runs without this drive, although it is attached: it was away while the pool was used, or md has put it out after errors. "
    NOTE = OUT + ("If the disk is sound, replace --old d1 --new /dev/disk/by-id/ata-X --force-wipe wipes it and writes everything to it again. "
                  "What was written only to this disk is lost then.")

    def note(self, state=None, view="online", degraded=(1, 1), active=(["/dev/loop1p1"], ["/dev/loop1p2"]), mounted=True, present=True, needed=""):
        """What is said of d0 and d1, which have a slice each in both zones."""
        state = state or self.state()
        self.looked = []

        def members(device):
            self.looked.append(device)
            return set(active[int(device[-1])])
        views = [{"drive_id": "d0", "status": "online"}, {"drive_id": "d1", "status": view}]
        with mock.patch.object(ops, "_active_md_members", members), mock.patch.object(ops, "_drive_present", return_value=present), \
             mock.patch.object(rebind, "name_look_alikes") as look_alikes, mock.patch.object(ops.old_arrays, "why_needed", return_value=needed) as why, \
             mock.patch.object(ops, "lasting_name", side_effect={NODE: "/dev/disk/by-id/ata-X"}.get):
            ops._note_drives(state, [{"zone_idx": n, "real_dev": f"/dev/md{n}", "degraded": lacks} for n, lacks in enumerate(degraded)], views, mounted)
        look_alikes.assert_called_once_with(state, views)
        self.assertIsNone(views[0]["left_out"])
        self.assertEqual(why.call_args_list, [mock.call(state, "d1")] if views[1]["left_out"] else [])
        return views[1]["left_out"]

    @staticmethod
    def state(**more):
        return {"drives": pool(away=False)["drives"], "zones": [{"zone_idx": n, "members": [{"drive_id": f"d{i}", "part_path": f"/dev/loop{i + 1}p{n + 1}"} for i in (0, 1)]}
                                                                for n in (0, 1)], **more}

    def test_a_drive_of_which_no_array_has_a_slice(self):
        self.assertEqual(self.note(), self.NOTE)
        self.assertEqual(self.looked, ["/dev/md0", "/dev/md1"])

    def test_a_drive_that_a_zone_may_need_is_not_to_be_wiped(self):
        """Another drive is out as well, and one of the two brings the zones back."""
        self.assertEqual(self.note(needed="zone 0 may need it, because so"), self.OUT + "Do not wipe its disk: zone 0 may need it, because so.")

    def test_a_drive_that_a_repair_has_left_out(self):
        state = self.state()
        for zone in state["zones"]:
            del zone["members"][1]
        self.assertEqual(self.note(state, "failed", degraded=(0, 0)), self.NOTE)
        self.assertEqual(self.looked, [])
        self.assertIsNone(self.note(state, "failed", degraded=(0, 0), present=False), "it is gone")

    def test_nothing_is_said_of_any_other(self):
        empty = self.state()
        for zone in empty["zones"]:
            del zone["members"][1]
        for name, more in (("one array has its slice", {"active": (["/dev/loop1p1"], ["/dev/loop1p2", "/dev/loop2p2"])}),
                           ("one array lacks nothing", {"degraded": (1, 0)}), ("one array is missing", {"degraded": (1, -1)}), ("it is missing itself", {"view": "missing"}),
                           ("one array could not be asked", {"active": (["/dev/loop1p1"], [])}),
                           ("it has left", {"view": "removed"}), ("the pool is not mounted", {"mounted": False}), ("it has no slice in any zone", {"state": empty}),
                           ("an operation is unfinished", {"state": self.state(pending_reprotect={"zone_idx": 1})})):
            with self.subTest(name):
                self.assertIsNone(self.note(**more))
        self.assertEqual(self.note(self.state(pending_reprotect=None)), self.NOTE)

    def test_the_command_line_shows_it_under_the_drive(self):
        data = {"pool": "p", "mountpoint": "/m", "state": "DEGRADED", "redundancy": "sdr", "raw_bytes": 0, "protected_usable_bytes": 0, "used_bytes": 0,
                "free_est_bytes": 0, "unprotected_tail_bytes": 0, "zones": [],
                "drives": [{"drive_id": f"d{n}", "path": f"/dev/loop{n + 1}", "size_bytes": 0, "status": "online", "left_out": note} for n, note in enumerate((None, "It is out."))]}
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            cli._print_status(data)
        self.assertEqual(shown.getvalue().splitlines()[-3:], ["  drive d0 /dev/loop1 size=0.0 MiB online", "  drive d1 /dev/loop2 size=0.0 MiB online", "    It is out."])


class NameTests(unittest.TestCase):
    """A command that status names may be run after a restart. By then /dev/sdb can be another disk."""

    def test_the_name_leads_to_the_whole_disk(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(storage, "DISK_NAMES", Path(folder)):
            for name, node in (("wwn-0x5", "/dev/loop2"), ("ata-X", "/dev/loop2"), ("ata-X-part1", "/dev/loop2p1"), ("ata-W", "/dev/loop20")):
                os.symlink(node, os.path.join(folder, name))
            self.assertEqual(storage.lasting_name("/dev/loop2"), os.path.join(folder, "ata-X"))
            self.assertEqual(storage.lasting_name("/dev/loop3"), "/dev/loop3")
        self.assertEqual(storage.lasting_name("/dev/loop2"), "/dev/loop2", "without such names")
