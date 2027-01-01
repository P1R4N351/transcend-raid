"""The disk of an earlier pool with the same name, attached after the new pool was made.

Its arrays have the names of the pool's zones. At a start udev gives a name to the array that comes first, so the pool's own arrays can run
under other names. On Debian 13 (2026-12-24) assemble then could not start the pool, and destroy stopped halfway. A name is what mdadm's map
reserves for an array and, for one that runs, a link in /dev/md."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest import mock

import test_old_arrays as old_disks  # as a module, so that its own tests are not collected here again
import transcend_assemble as assemble
import transcend_destroy as destroyer
import transcend_dirty_start as dirty
import transcend_old_arrays as old_arrays
import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebuild_alias as alias
import transcend_relayout_run as relayout_run
import transcend_replace_journal as replacing
import transcend_sys as storage
import transcendraid as cli
from transcend_sys import DoubtfulDisksError, TranscendSysError

OWN, OTHER = "11111111:22222222:33333333:44444444", "aaaaaaaa:bbbbbbbb:cccccccc:dddddddd"
BY_UUID, ZONE = "/dev/disk/by-id/md-uuid-", 64 * 1024 * 1024


def md(name):
    return "/dev/md/" + name


class Host(old_disks.Machine):
    """Pool tank on sda and sdb, with a slice of each in zone 0 and in zone 1. sdx and sdy are the disks of an earlier pool."""

    def __init__(self, test):
        super().__init__(test)
        self.links, self.map = {}, self.sysfs.parent / "map"
        real, there, self.real_link = os.path.realpath, os.path.lexists, os.symlink
        mine = lambda path: str(path).startswith(("/dev/md", "/dev/disk/"))  # never a name on the machine that runs the tests
        for where, name, value in ((alias.quarantine, "MD_SYSFS", self.sysfs), (alias, "MDADM_MAP", self.map), (os, "symlink", self.link),
                                   (os, "makedirs", lambda path, **_: None),
                                   (os.path, "realpath", lambda path, **more: self.follow(path) if mine(path) else real(path, **more)),
                                   (os.path, "lexists", lambda path: path in self.links if mine(path) else there(path))):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        for disk in ("sda", "sdb", "sdx", "sdy"):
            self.disk(disk, 3)
        self.zones = [{"zone_idx": n, "md_path": md(f"tank_z{n}"), "raid_level": "raid1", "raid_devices": 2, "usable_bytes": ZONE, "span_bytes": ZONE,
                       "start_byte": n * ZONE, "members": [{"drive_id": f"d{i}", "part_num": n + 1, "part_path": f"/dev/{disk}{n + 1}"}
                                                          for i, disk in enumerate(("sda", "sdb"))]} for n in range(2)]
        self.pool("tank", {"d0": ("online", ["sda1", "sda2"]), "d1": ("online", ["sdb1", "sdb2"])}, [("d0", 1), ("d1", 1), ("d0", 2), ("d1", 2)])

    def follow(self, path):
        for _ in range(3):  # /dev/md/<name>, /dev/disk/by-id/md-uuid-<UUID>, /dev/mdN
            path = self.links.get(path, path)
        return path

    def link(self, device, path, *more):
        if not str(path).startswith("/dev/"):
            return self.real_link(device, path, *more)
        self.links[path] = device

    def named(self, device, name, members, state="clean", **more):
        """An array that has this name."""
        self.array(device, members, state, **more)
        with self.map.open("a", encoding="utf-8") as rows:
            rows.write(f"{device} 1.2 {OTHER} {md(name)}\n")
        if state != "inactive":
            self.links[md(name)] = "/dev/" + device

    def own(self, *names):
        """The arrays of zones 0 and 1 run under these names, as md100 and md101."""
        for n, name in enumerate(names):
            self.named(f"md10{n}", name, [f"sda{n + 1}", f"sdb{n + 1}"])

    def stop(self, dev):
        device = os.path.realpath(dev)
        if not (self.sysfs / os.path.basename(device)).exists():
            return  # like the real one: the name leads nowhere
        super().stop(device)
        self.links = {path: target for path, target in self.links.items() if target != device}
        if self.map.exists():
            self.map.write_text("".join(row for row in self.map.read_text().splitlines(True) if row.split()[0] != os.path.basename(device)))

    def stopped(self):
        return [entry for entry in self.log if entry != "settle"]

    def held(self, device):
        """The members of an array, as md itself reports them."""
        return {"/dev/" + name for name in os.listdir(self.sysfs / os.path.basename(device) / "slaves")}

    def live(self, path):
        device = os.path.realpath(path)
        there = (self.sysfs / os.path.basename(device)).exists()
        return {"present": there, "real_dev": device, "degraded": 0 if there else -1, "raid_disks": 2, "level": "raid1", "sync_action": "idle" if there else "missing"}


class HostCase(unittest.TestCase):
    def setUp(self):
        self.host = Host(self)


class FreeNamesTests(HostCase):
    """What assemble stops before it starts the pool's arrays."""

    def free(self):
        return old_arrays.free_names("tank", self.host.state_dir)

    def test_old_arrays_with_the_names_of_zones_are_stopped_with_their_timers(self):
        self.host.named("md120", "tank_z0", ["sdx1", "sdy1"], "inactive")
        self.host.named("md121", "tank_z7", ["sdx2"], "inactive")  # the pool can get such a zone
        self.host.named("md122", "tank_z0", ["sdx3"], "inactive")  # of a third pool with this name
        self.assertEqual(self.free(), [
            "stopped old arrays that never started and had names of this pool's zones, on /dev/sdx1, /dev/sdy1, /dev/sdx2, /dev/sdx3. Nothing on "
            "these partitions was changed: until their disks are wiped or detached, the names can be taken again at every start"])
        self.assertEqual(self.host.stopped(), ["/dev/md120", "/dev/md121", "/dev/md122"])
        self.host.fire()
        self.assertEqual(self.host.failed, set(), "a timer of udev's finds its array gone and fails")
        self.assertEqual(self.free(), [])

    def test_every_other_array_is_left_alone(self):
        self.host.pool("vault", {"d0": ("removed", ["sdy1"])})
        cases = {"it runs": ("tank_z0", ["sdx1"], "clean"), "udev's timer has started it": ("tank_z0", ["sdx1"], "read-auto"),
                 "it has another name": ("tank_z0_0", ["sdx1"], "inactive"), "it has the name of something else": ("tank_zoo", ["sdx1"], "inactive"),
                 "it is of another pool": ("think_z0", ["sdx1"], "inactive"), "it is the zone's own": ("tank_z0", ["sda1"], "inactive"),
                 "it has one slice of this pool": ("tank_z0", ["sdx1", "sdb1"], "inactive"), "another saved pool knows it": ("tank_z0", ["sdy1"], "inactive"),
                 "it has no members yet": ("tank_z0", [], "inactive")}
        for number, (why, (name, members, state)) in enumerate(cases.items()):
            with self.subTest(why=why):
                self.host.named(f"md{130 + number}", name, members, state)
                self.assertEqual((self.free(), self.host.stopped()), ([], []))
        self.host.named("md140", "tank_z1", ["sdx2"], "inactive", metadata="external:imsm")
        self.assertEqual((self.free(), self.host.stopped()), ([], []), "a firmware RAID container")

    def test_a_pool_file_that_cannot_be_read_matters_only_beside_an_old_array(self):
        Path(self.host.state_dir, "vault.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.free(), [])
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.assertRegex("|".join(self.free()), r"^old arrays may keep names of this pool's zones: [^|]*vault\.json[^|]*$")
        self.assertEqual(self.host.stopped(), [])

    def test_a_stop_that_fails_is_told_after_what_was_stopped(self):
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.host.named("md121", "tank_z1", ["sdx2"], "inactive")

        def fail(device):
            if device == "/dev/md121":
                self.assertEqual(self.host.late, set(), "all timers are stopped before the first array is")
                raise TranscendSysError("mdadm: Cannot get exclusive access")
        self.host.before_stop = fail
        done, trouble = self.free()
        self.assertRegex(done, r"^stopped old arrays .*, on /dev/sdx1\. Nothing")
        self.assertEqual(trouble, "old arrays may keep names of this pool's zones: mdadm: Cannot get exclusive access")

    def test_an_array_that_changes_meanwhile_is_left_alone(self):
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        with mock.patch.object(storage, "cancel_late_start", side_effect=lambda _: self.host.join("md120", "sdy1")):
            self.assertEqual((self.free(), self.host.stopped()), ([], []))


class StartCase(HostCase):
    """assemble looks for the array of zone 0. mdadm is played."""

    def setUp(self):
        super().setUp()
        self.started, self.uuid = [], OWN
        self.start = dirty.Start(False, {}, None, [])
        self.enterContext(mock.patch.object(assemble, "run_cmd", self.mdadm))
        self.enterContext(mock.patch.object(assemble, "read_md_state", self.host.live))

    def mdadm(self, argv, **_):
        if argv[1] == "--assemble":
            self.started.append(argv)
            self.host.named("md103", "tank_z0", ["sda1", "sdb1"])
        if argv[1] not in ("--examine", "--detail"):
            return CompletedProcess(argv, 0, "", "")
        slices = {argv[3]} if argv[1] == "--examine" else self.host.held(argv[3])
        return CompletedProcess(argv, 0, f"MD_NAME=any:tank_z0\nMD_UUID={OTHER if min(slices) >= '/dev/sdx' else self.uuid if argv[1] == '--detail' else OWN}\n", "")

    def assemble(self, start=True, *more):
        return assemble.assemble_owned_zone("tank", self.host.zones[0], ["/dev/sda1", "/dev/sdb1", *more], lambda device, strict: self.host.held(device), False,
                                            start=self.start if start else None)

    def found(self, link, *notes, start=True):
        """The zone's array is found and not started a second time; where its name leads then, and what the user is told."""
        self.assertEqual(self.assemble(start), "/dev/md100")
        self.assertEqual((self.host.links.get(md("tank_z0")), self.started, self.host.stopped()), (link, [], []))
        self.assertEqual(len(self.start.notes), len(notes), self.start.notes)
        for told, expected in zip(self.start.notes, notes):
            self.assertRegex(told, expected)


class StartedEarlyTests(StartCase):
    """udev has started the array of zone 0 with one slice, because the other one appeared later."""

    def setUp(self):
        super().setUp()
        self.early = self.enterContext(mock.patch.object(assemble, "started_early", side_effect=lambda device, _slices: device == "/dev/md100"))
        self.enterContext(mock.patch.object(assemble, "stop_md_zone", side_effect=storage.stop_md_zone))
        self.places, self.read, self.told = [3, 9], [], []
        for where, name, does in ((dirty, "noted", self.noted), (assemble, "running_members", lambda device: sorted(self.host.held(device))),
                                  (assemble, "compare_again", lambda *told: self.told.append((*told, len(self.started))) or ["said"])):
            self.enterContext(mock.patch.object(where, name, side_effect=does))

    def noted(self, slices):
        """Where the array was being written to, by the bitmaps of these slices."""
        self.read.append([*slices])
        if isinstance(self.places, Exception):
            raise self.places
        return self.places

    def check(self, name="tank_z0", again=True, **how):
        """Whether it was started again, with both slices."""
        self.host.named("md100", name, ["sda1"], "read-auto")
        self.assertEqual(self.assemble(**how), "/dev/md103" if again else "/dev/md100")
        self.assertEqual((self.host.stopped(), [argv[-2:] for argv in self.started]), (["/dev/md100"], [["/dev/sda1", "/dev/sdb1"]]) if again else ([], []))
        self.assertEqual((self.told, "said" in self.start.notes), ([("/dev/md103", self.places, 1)], True) if again and self.places else ([], False), "once it runs")

    def test_it_is_started_again_with_all_of_them(self):
        self.check()
        self.early.assert_called_once_with("/dev/md100", ["/dev/sda1", "/dev/sdb1"])
        self.assertEqual(self.read, [["/dev/sdb1"]], "md has cleared the bitmap of the slice that it started a mirror from")

    def test_without_such_places_md_compares_nothing(self):
        self.places = []
        self.check()

    def test_a_slice_whose_bitmap_cannot_be_read_stays_out(self):
        self.places = TranscendSysError("md's bitmap on /dev/sdb1 cannot be read")
        self.check(again=False)

    def test_so_does_md_when_the_array_was_stopped_before(self):
        """Another slice was in its way (transcend_given_up), and the notes were read then. They count once, and only for slices that are in the array."""
        self.start.late = {"/dev/sdb1": [9, 3], "/dev/sdz9": [1]}
        self.assertEqual((self.assemble(), self.read, self.told), ("/dev/md103", [], [("/dev/md103", [3, 9], 1)]))
        self.assertEqual((self.assemble(), len(self.told), self.start.late), ("/dev/md103", 1, {"/dev/sdz9": [1]}))

    def test_so_is_one_that_has_another_name(self):
        self.check("tank_z0_0")

    def test_one_that_is_in_use_goes_on(self):
        self.host.before_stop = mock.Mock(side_effect=TranscendSysError("mdadm: Cannot get exclusive access"))
        self.check(again=False)

    def test_so_does_one_whose_name_another_array_has(self):
        """It could not be started again with that name."""
        self.host.named("md120", "tank_z0", ["sdx1"])
        self.check("tank_z0_0", again=False)

    def test_only_a_start_does_that(self):
        self.check(again=False, start=False)
        self.early.assert_not_called()

    def test_an_outdated_slice_is_not_missing(self):
        self.start.old, self.early.side_effect = {"/dev/sdb1"}, lambda _device, slices: slices != ["/dev/sda1"]
        self.check(again=False)


class OneSliceTests(StartCase):
    """No array of zone 0 runs. When only one slice is there, its notes are remembered before md starts a mirror from it."""

    def check(self, *remembered, parts=("/dev/sda1",), start=True):
        with mock.patch.object(self.start, "with_one", side_effect=lambda part: self.started.append(part)):
            assemble.assemble_owned_zone("tank", self.host.zones[0], [*parts], lambda device, strict: self.host.held(device) & {*parts}, False,
                                         start=self.start if start else None)
        self.assertEqual([row if isinstance(row, str) else row[-1] for row in self.started], [*remembered, parts[-1] if not self.start.old else "/dev/sda1"])

    def test_one_slice(self):
        self.check("/dev/sda1")

    def test_two_slices(self):
        self.check(parts=("/dev/sda1", "/dev/sdb1"))

    def test_one_and_an_outdated_one(self):
        self.start.old = {"/dev/sdb1"}
        self.check("/dev/sda1", parts=("/dev/sda1", "/dev/sdb1"))

    def test_only_at_a_start(self):
        self.check(start=False)


class OldHalfAtAStartTests(StartCase):
    """The old half of zone 0 runs and has the zone's name: sdx has left the zone, but it still serves others. The zone's own array does not run. A start has stopped
    it because of an outdated slice, for example."""

    def setUp(self):
        super().setUp()
        self.start.state, self.left = {"pool": "tank"}, {"/dev/sdx1"}
        for where, name, answer in ((alias.rebind, "_partition_inventory", lambda: []), (alias.rebind, "own_slices", lambda _state, _rows: []), (alias, "stop_md_zone", storage.stop_md_zone),
                                    (alias.rebind, "left_slices", lambda state, _rows: self.left if state is self.start.state else set()), (assemble, "stop_md_zone", storage.stop_md_zone)):
            self.enterContext(mock.patch.object(where, name, side_effect=answer))
        self.host.named("md120", "tank_z0", ["sdx1"], "read-auto")

    def refused(self, start=True):
        with self.assertRaisesRegex(TranscendSysError, "^/dev/md120 has the name tank_z0, but is another array or unreadable[.] Stop that array, then run assemble again$"):
            self.assemble(start)
        self.assertEqual((self.host.stopped(), self.started), ([], []))

    def test_it_is_stopped_and_the_zone_is_started(self):
        self.assertEqual((self.assemble(), self.host.stopped(), len(self.started), self.start.notes), ("/dev/md103", ["/dev/md120"], 1, []))

    def test_so_it_is_when_the_zones_own_array_has_failed(self):
        self.host.named("md100", "tank_z0_0", ["sda1"])
        with mock.patch.object(assemble, "has_failed", side_effect=lambda device: device == "/dev/md100"):
            self.assertEqual((self.assemble(), self.host.stopped(), len(self.started)), ("/dev/md103", ["/dev/md100", "/dev/md120"], 1))

    def test_one_that_is_in_use_goes_on(self):
        self.host.before_stop = mock.Mock(side_effect=TranscendSysError("mdadm: Cannot get exclusive access"))
        self.refused()

    def test_so_does_one_with_anything_else(self):
        self.host.join("md120", "sdy1")
        self.refused()

    def test_only_a_start_stops_it(self):
        self.refused(start=False)

    def test_the_zones_own_array_goes_on(self):
        """An unfinished replace has built it on slices that the zone does not list yet."""
        self.host.stop("/dev/md120")
        self.host.log.clear()
        self.host.named("md100", "tank_z0", ["sda1", "sdb1"])
        self.left = {"/dev/sda1", "/dev/sdb1"}
        self.found("/dev/md100")


class StartTests(StartCase):
    def test_an_array_under_another_name_gets_the_name_of_its_zone(self):
        self.host.own("tank_z0_0")
        self.found("/dev/md100")

    def test_the_name_follows_its_array_to_another_number(self):
        """Someone stops the arrays by hand and starts them again, and number 100 goes to an old array."""
        self.host.own("tank_z0_0")
        self.host.links[BY_UUID + OWN] = "/dev/md100"
        self.found(BY_UUID + OWN)
        self.host.stop("/dev/md100")
        self.assertEqual(self.host.links, {md("tank_z0"): BY_UUID + OWN})
        self.host.named("md100", "tank_z7", ["sdx1"])
        self.host.named("md101", "tank_z0_0", ["sda1", "sdb1"])
        self.host.links[BY_UUID + OWN] = "/dev/md101"
        zone = self.host.zones[0]
        self.assertEqual((os.path.realpath(zone["md_path"]), alias.name_error({"drives": [], "zones": [zone]}, zone)), ("/dev/md101", None))

    def test_a_link_for_the_uuid_that_leads_elsewhere_is_not_used(self):
        self.host.own("tank_z0_0")
        self.host.links[BY_UUID + OWN] = "/dev/md120"
        self.found("/dev/md100")

    def test_an_array_under_its_own_name_is_left_as_it_is(self):
        self.host.own("tank_z0")
        self.host.named("md120", "tank_z1", ["sdx2"])
        with mock.patch.object(alias, "take_name") as take:
            self.found("/dev/md100")
        take.assert_not_called()

    def test_a_zone_that_does_not_run_is_started(self):
        self.assertEqual((self.assemble(), len(self.started), self.start.notes), ("/dev/md103", 1, []))

    def test_an_array_that_was_stopped_meanwhile_is_started(self):
        with mock.patch.object(assemble, "running_arrays_holding", return_value=["/dev/md100"]):
            self.assertEqual((self.assemble(), len(self.started), self.start.notes), ("/dev/md103", 1, []))

    def test_an_array_for_which_the_name_is_reserved_gets_the_link(self):
        """An old array came first and got the link, and then somebody stopped it."""
        self.host.own("tank_z0")
        del self.host.links[md("tank_z0")]
        self.found("/dev/md100")

    def test_an_old_array_that_runs_keeps_the_name_and_the_pool_starts(self):
        self.host.own("tank_z0_0")
        self.host.named("md120", "tank_z0", ["sdx1"])
        self.found("/dev/md120", r"^zone 0: /dev/md/tank_z0 leads to /dev/md120, which holds none of the zone's partitions \(/dev/sdx1\)\. If nothing needs that "
                   r"array, stop it with `mdadm --stop /dev/md120`, otherwise detach its disks; then run assemble$")

    def test_an_old_array_of_this_pool_that_only_waits_is_stopped(self):
        """It has the old slice of a drive that was replaced before. The user need not know of it."""
        self.host.own("tank_z0_0")
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.start.state = {"pool": "tank"}
        with mock.patch.object(alias.rebind, "own_slices", side_effect=lambda state, _rows: ["/dev/sdx1"] if state is self.start.state else []), \
                mock.patch.object(alias.rebind, "left_slices", return_value=set()), mock.patch.object(alias.rebind, "_partition_inventory", return_value=[]), \
                mock.patch.object(alias, "stop_md_zone", side_effect=storage.stop_md_zone):
            self.assertEqual((self.assemble(), self.start.notes, self.host.stopped()), ("/dev/md100", [], ["/dev/md120"]))

    def test_a_name_that_stays_reserved_is_told(self):
        self.host.own("tank_z0_0")
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.host.named("md121", "tank_z0", ["sdy1"], "inactive")
        self.found("/dev/md100", r"^zone 0: /dev/md/tank_z0 is still reserved for /dev/md120 and /dev/md121; stop that array or detach its disks, then run assemble "
                   "again: until then mdadm can refuse to build the zone again$")

    def test_a_link_that_cannot_be_made_is_told(self):
        self.host.own("tank_z0_0")
        with mock.patch.object(os, "symlink", side_effect=PermissionError("not permitted")):
            self.found(None, "^zone 0: /dev/md/tank_z0 does not lead to /dev/md100, the zone's array: not permitted$")

    def test_a_caller_that_takes_no_notes_gets_the_array_as_well(self):
        self.host.own("tank_z0_0")
        self.host.named("md120", "tank_z0", ["sdx1"])
        self.found("/dev/md120", start=False)

    def test_what_is_not_the_zones_array_is_refused(self):
        self.host.array("md100", ["sda1"], "clean")
        self.host.array("md101", ["sdb1"], "clean")
        with self.assertRaisesRegex(DoubtfulDisksError, r"^the slices of tank_z0 run in several arrays \(/dev/md100, /dev/md101\)\. If a copy of a drive is attached, "
                                                        r"detach it\. Stop the arrays that are not needed, then run assemble again$"):
            self.assemble()
        self.host.stop("/dev/md101")
        self.uuid = OTHER
        with self.assertRaisesRegex(TranscendSysError, "^/dev/md100 has the name tank_z0, but is another array or unreadable"), mock.patch.object(alias, "free_names"):
            self.assemble()
        self.uuid = OWN
        self.host.join("md100", "sdx1")
        with self.assertRaisesRegex(TranscendSysError, "^unverified active members in tank_z0: /dev/sdx1$"):
            self.assemble()
        self.assertEqual((self.host.links, self.started), ({}, []))


    def test_a_slice_of_another_array_is_told_apart(self):
        """An old copy has the slice that the zone had before it was built again."""
        with self.assertRaisesRegex(DoubtfulDisksError, r"^conflicting md UUIDs for tank_z0: its slices are those of different arrays \(/dev/sda1 and /dev/sdb1; /dev/sdx1\)\. "
                                                        "If an old copy of a drive or a disk of an earlier pool is attached, detach it, then run assemble again$"):
            self.assemble(True, "/dev/sdx1")
        self.assertEqual(self.started, [])


class StoppedByHandTests(HostCase):
    """The tool has set the names of zone 0 and of a zone that is gone. Someone has stopped the arrays, and udev has removed its links to them."""

    def setUp(self):
        super().setUp()
        self.host.links.update({md("tank_z0"): BY_UUID + OWN, md("tank_z7"): BY_UUID + OTHER})
        self.name = md("tank_z0")

    def test_nobody_has_the_name(self):
        self.assertEqual((alias._rebuild_name_holder(self.name), alias.name_holders(self.name)), ((None, None), set()))
        self.assertEqual(alias._other_holder(self.name, "/dev/md100"), (None, None))
        self.assertEqual(dirty._name_for({"pool": "tank", "drives": [], "zones": self.host.zones}, self.host.zones[0], self.name), self.name)
        alias.require_unused_names("tank", [{"zone_idx": 7}])

    def test_a_new_zone_whose_name_is_too_long_is_refused(self):
        """Earlier versions took names for a pool that leave no room for the number of a zone."""
        alias.require_unused_names("p" * 28, [{"zone_idx": 10}, {"zone_idx": 99}])
        with self.assertRaisesRegex(TranscendSysError, r"^/dev/md/p{28}_z100, which a new zone needs, is too long a name for an array\. Nothing was changed\."):
            alias.require_unused_names("p" * 28, [{"zone_idx": 99}, {"zone_idx": 100}])

    def test_an_old_array_that_mdadm_knows_by_it_has_it(self):
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.assertEqual((alias._rebuild_name_holder(self.name), alias.name_holders(self.name)), (("/dev/md120", OTHER), {"/dev/md120"}))
        self.assertEqual(alias._other_holder(self.name, "/dev/md100"), ("/dev/md120", OTHER))

    def test_the_array_that_runs_again_has_it(self):
        self.host.own("tank_z0_0")
        self.host.links[BY_UUID + OWN] = "/dev/md100"
        self.assertEqual((alias._rebuild_name_holder(self.name), alias.name_holders(self.name)), (("/dev/md100", None), {"/dev/md100"}))


class RebuiltZoneTests(HostCase):
    def test_the_name_of_a_rebuilt_zone_follows_its_array_as_well(self):
        self.host.own("tank_z0_0")
        self.host.links[BY_UUID + OWN] = "/dev/md100"
        zone = self.host.zones[0]
        with mock.patch.object(alias, "_verify_members", return_value=OWN), mock.patch.object(alias, "_registered_id"):
            refused = alias._restore_name({"pool": "tank", "drives": [], "zones": [zone]}, zone, ("/dev/md100", OWN, [], True), {1: ("/dev/md100", OWN)},
                                          mock.Mock(), {0: "/dev/md100"})
        self.assertEqual((refused, self.host.links[md("tank_z0")]), (None, BY_UUID + OWN))


class CommandCase(HostCase):
    """The commands that load the saved state."""

    def setUp(self):
        super().setUp()
        self.state = {"schema": ops.STATE_SCHEMA, "pool": "tank", "mountpoint": "/mnt/tank", "redundancy": "sdr", "min_zone_bytes": ZONE, "unprotected_tails": [],
                      "zones": self.host.zones, "drives": [{"drive_id": f"d{n}", "path": f"/dev/{disk}", "size_bytes": 4 * ZONE, "status": "online", "partitions": []}
                                                           for n, disk in enumerate(("sda", "sdb"))]}
        for name, value in (("load_state", lambda *_: self.state), ("refresh_device_paths", lambda *_, **__: {}), ("read_md_state", self.host.live),
                            ("_is_mounted", lambda _: True), ("_drive_present", lambda _: True), ("_relayout_report", lambda *_: {}),
                            ("btrfs_usage", lambda _: {"device_size_bytes": 2 * ZONE, "used_bytes": 0, "free_est_bytes": 2 * ZONE}),
                            ("_active_md_members", self.members)):
            self.enterContext(mock.patch.object(ops, name, value))

    def members(self, device, strict=False):
        return self.host.held(os.path.realpath(device))

    def status(self):
        """The pool's state, and by zone what is said about its name."""
        view = ops.cmd_status(pool="tank", state_dir=self.host.state_dir, loop_only=False)
        self.assertEqual([z["sync_action"] for z in view["zones"]], ["missing" if z["degraded"] < 0 else "idle" for z in view["zones"]])
        return view["state"], [z.get("identity_error") for z in view["zones"]]


class StatusTests(CommandCase):
    def test_a_pool_whose_names_lead_to_its_arrays_is_protected(self):
        self.host.own("tank_z0", "tank_z1")
        self.assertEqual(self.status(), ("PROTECTED", [None, None]))

    def test_an_old_array_under_a_name_is_not_taken_for_the_zone(self):
        self.host.own("tank_z0", "tank_z1_0")
        self.host.named("md120", "tank_z1", ["sdx1", "sdy1"])
        state, (first, second) = self.status()
        self.assertEqual((state, first), ("CRITICAL", None))
        self.assertRegex(second, r"^/dev/md/tank_z1 leads to /dev/md120, which holds none of the zone's partitions \(/dev/sdx1, /dev/sdy1\)")

    def test_an_array_under_another_name_is_named(self):
        self.host.own("tank_z0_0", "tank_z1")
        text = "the zone's array runs as /dev/md100, not under the name /dev/md/tank_z0; run assemble, which gives it its name"
        self.assertEqual(self.status(), ("CRITICAL", [text, None]))
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")
        self.assertEqual(self.status(), ("CRITICAL", [text, None]), "also while an old array has only reserved the name")
        shown = StringIO()
        with redirect_stdout(shown):
            cli.main(["--state-dir", self.host.state_dir, "status", "--pool", "tank"])
        self.assertIn(f"    {text}\n", shown.getvalue())

    def test_what_an_unfinished_command_has_emptied_needs_no_name(self):
        """It is stopped and built again, whatever name it has, so assemble need not give it one either. An array of another pool is named all the same."""
        self.host.own("tank_z0_0", "tank_z1")
        replacing.begin(self.state, old_id=None, new_id="d2", target={"path": "/dev/sdc"}, slices=[(0, ZONE)], partuuids=["guid"], new_tails=[], which="add",
                        steps=[{"kind": "widen", "zone_idx": 0, "part_num": 1, "widen": {"path": "recreate", "phase": "evacuated"}}])
        self.assertEqual(self.status(), ("PROTECTED", [None, None]))
        with mock.patch.object(alias.retired, "_mounted_members", return_value={1: ("/dev/md101", OWN)}), mock.patch.object(alias, "_restore_name", return_value="given") as given:
            self.assertEqual(alias.restore(self.state, {0: "none", 1: "none"}, self.members), ["zone 1: given"])
            self.assertEqual(given.call_args[0][1]["zone_idx"], 1)
        self.host.named("md120", "tank_z0", ["sdx1", "sdy1"])
        self.assertRegex(self.status()[1][0], "^/dev/md/tank_z0 leads to /dev/md120, which holds none of the zone's partitions")

    def test_a_member_of_another_disk_counts_by_its_real_node(self):
        self.host.own("tank_z0", "tank_z1")
        for member in self.host.zones[0]["members"]:
            by_label = f"/dev/disk/by-partlabel/tank_{member['drive_id']}_p1"
            self.host.links[by_label], member["part_path"] = member["part_path"], by_label
        self.assertEqual(self.status(), ("PROTECTED", [None, None]))

    def test_an_unfinished_repair_may_have_built_a_zone_on_other_partitions(self):
        """Both drives of zone 1 died after its data had left it: the repair built it on two others and was then interrupted."""
        self.host.own("tank_z0")
        self.host.named("md101", "tank_z1", ["sda3", "sdb3"])
        self.assertRegex(self.status()[1][1], "^/dev/md/tank_z1 leads to /dev/md101, which holds none of the zone's partitions")
        self.state["pending_reprotect"] = {"zone_idx": 1, "phase": "add", "roster": []}
        self.enterContext(mock.patch.object(ops, "_registered", return_value=False))
        self.enterContext(mock.patch.object(ops, "nameless", return_value=[]))
        self.assertEqual(self.status(), ("RECOVERING", [None, None]))
        self.assertIs(ops._load_operational_state(self.host.state_dir, "tank", False, allow_reprotect=True), self.state)
        self.state["pending_reprotect"]["zone_idx"] = 0
        with self.assertRaisesRegex(TranscendSysError, "^zone 1: /dev/md/tank_z1 leads to /dev/md101"):
            ops._load_operational_state(self.host.state_dir, "tank", False, allow_reprotect=True)

    def test_the_drives_are_not_judged_by_an_old_array(self):
        self.host.own("tank_z0", "tank_z1_0")
        self.host.named("md120", "tank_z1", ["sdx1", "sdy1"])
        present, degraded = ops._surviving_ids_and_degraded(self.state)
        self.assertEqual((present, 1 in degraded, 0 in degraded), ({"d0", "d1"}, True, False))


class RefusalTests(CommandCase):
    def test_a_command_that_changes_the_pool_refuses_while_an_old_array_has_a_name(self):
        self.host.own("tank_z0", "tank_z1_0")
        self.host.named("md120", "tank_z1", ["sdx1"])
        with self.assertRaisesRegex(TranscendSysError, "^zone 1: /dev/md/tank_z1 leads to /dev/md120, which holds none"):
            ops._load_operational_state(self.host.state_dir, "tank", False)
        self.assertIs(ops._load_operational_state(self.host.state_dir, "tank", False, read_only=True), self.state)
        self.host.stop("/dev/md120")
        self.assertIs(ops._load_operational_state(self.host.state_dir, "tank", False), self.state)

    def test_so_it_does_in_a_pool_with_a_name_on_record(self):
        """That is checked first, and it only finds that something is wrong."""
        self.host.own("tank_z0", "tank_z1_0")
        self.host.named("md120", "tank_z1", ["sdx1"])
        self.state["drives"][0]["partitions"] = [{"recovery_name": {"zone_idx": 1}}]
        with mock.patch.object(ops.recovery_names, "completed_identity_error", side_effect=lambda _state, zone, _live: "it is another one" if zone["zone_idx"] else None):
            for told in ("/dev/md/tank_z1 leads to /dev/md120, which holds none", "it is another one$"):
                with self.subTest(told), self.assertRaisesRegex(TranscendSysError, "^zone 1: " + told):
                    ops._load_operational_state(self.host.state_dir, "tank", False)
                self.host.stop("/dev/md120")
        self.host.named("md121", "tank_z1", ["sdn2"])
        with mock.patch.object(ops.recovery_names, "completed_identity_error", side_effect=lambda _state, zone, _live: "it is another one" if zone["zone_idx"] else None), \
                mock.patch.object(ops.replacing, "with_joining", side_effect=lambda _state, zone: dict(zone, members=[*zone["members"], {"drive_id": "d9", "part_path": "/dev/sdn2"}])), \
                self.assertRaisesRegex(TranscendSysError, "^zone 1: it is another one$"):
            ops._load_operational_state(self.host.state_dir, "tank", False)

    OPENED = [{"zone_idx": 2, "start_byte": 2 * ZONE, "span_bytes": ZONE, "member_ids": ["d0", "d2"]}]
    REFUSED = (r"^/dev/md/tank_z2, which a new zone needs, is already the name of /dev/md120\. Nothing was changed\. Run assemble, which stops an old array that "
               r"never started; stop one that runs with `mdadm --stop`, or detach its disks$")

    def refused(self, open_zones, *before):
        """The zone that the command would open has the name of an old array: nothing is saved or written, whether the array runs or not."""
        for state in ("clean", "inactive"):
            with self.subTest(state=state):
                self.host.named("md120", "tank_z2", ["sdx3"], state)
                with self.assertRaisesRegex(TranscendSysError, self.REFUSED):
                    open_zones()
                self.host.stop("/dev/md120")
        with self.subTest("the tool has set the name, and mdadm knows the array by another one"):
            self.host.named("md120", "tank_z2_0", ["sdx3"])
            self.host.links[md("tank_z2")] = "/dev/md120"
            with self.assertRaisesRegex(TranscendSysError, self.REFUSED):
                open_zones()
        for step in before:
            step.assert_not_called()

    def test_add_refuses_before_it_saves_or_writes(self):
        with mock.patch.object(ops, "validate_target_device", return_value=("/dev/sdy", 8 * ZONE, "SN")), mock.patch.object(ops, "verify_add_zones_healthy"), \
                mock.patch.object(ops, "_plan_tail_unlocks", return_value=(self.OPENED, [])), mock.patch.object(ops, "write_gpt_partitions") as write, \
                mock.patch.object(ops, "save_state") as save:
            self.refused(lambda: ops._start_add(pool="tank", state=self.state, device="/dev/sdy", state_dir=self.host.state_dir, loop_only=False, force_wipe=False,
                                                helpers={}), write, save)

    def test_replace_refuses_before_it_saves_or_writes(self):
        reserve = mock.Mock()
        with mock.patch.object(ext, "write_gpt_partitions") as write:
            self.refused(lambda: ext._setup_new_drive_for_replace(
                pool="tank", state=self.state, old_id="d1", new_id="d2", real_new="/dev/sdy", size_bytes=8 * ZONE, serial="SN",
                plan_tail_unlocks_fn=lambda *_: (self.OPENED, []), reserve=reserve), write, reserve)

    def test_relayout_uses_the_same_check(self):
        self.assertIs(ops._relayout_helpers()["require_unused_names"], alias.require_unused_names)


class DesertedArrayTests(CommandCase):
    """An old array waited for its other members, and then the disk of those that it had was unplugged. md keeps such an array, and mdadm its name."""

    def setUp(self):
        super().setUp()
        self.host.own("tank_z0", "tank_z1")
        self.enterContext(mock.patch.object(alias, "stop_md_zone", side_effect=storage.stop_md_zone))

    def deserted(self, device, name, there=(), gone=("sdx3",), state="inactive"):
        self.host.named(device, name, list(there), state)
        for part in gone:
            (self.host.sysfs / device / "slaves" / part).symlink_to("../../../gone/" + part)

    def test_a_command_that_changes_the_pool_stops_it_first(self):
        """Also one with the name of a zone that the pool can get. `status` changes nothing."""
        self.deserted("md120", "tank_z1")
        self.deserted("md121", "tank_z7", gone=["sdx2", "sdy2"])
        ops._load_operational_state(self.host.state_dir, "tank", False, read_only=True)
        self.assertEqual(self.status(), ("PROTECTED", [None, None]))
        self.assertEqual(self.host.stopped(), [])
        self.assertIs(ops._load_operational_state(self.host.state_dir, "tank", False), self.state)
        self.assertEqual(self.host.stopped(), ["/dev/md120", "/dev/md121"])
        alias.require_own_names(self.state, self.host.zones)

    def test_so_does_one_whose_disk_goes_while_it_works(self):
        for work in (lambda: alias.require_own_names(self.state, self.host.zones), lambda: alias.free_names(self.state, [md("tank_z1")])):
            self.deserted("md120", "tank_z1")
            work()
            self.assertEqual(self.host.stopped().pop(), "/dev/md120")
            self.assertFalse((self.host.sysfs / "md120").exists())

    def test_and_so_does_assemble_which_has_nothing_to_say_about_it(self):
        self.deserted("md120", "tank_z1")
        self.assertEqual(old_arrays.free_names("tank", self.host.state_dir), [])
        self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def test_assemble_goes_by_the_members_that_are_there(self):
        self.deserted("md120", "tank_z1", there=["sdx1"], gone=["sdz1"])
        self.assertRegex(old_arrays.free_names("tank", self.host.state_dir)[0], "^stopped old arrays that never started and had names of this pool's zones, on /dev/sdx1[.]")
        self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def test_every_other_array_is_left_alone(self):
        for number, (why, more) in enumerate({"it still has a member": {"there": ["sdy3"]}, "it is about to get its first member": {"gone": []}, "it is of another pool": {"name": "think_z1"},
                                              "it has another name": {"name": "tank_z1_0"}, "it runs and still has a member": {"there": ["sdy2"], "state": "clean"}}.items()):
            with self.subTest(why):
                self.deserted(f"md{130 + number}", **{"name": "tank_z1", **more})
                alias.stop_deserted("tank")
                self.assertEqual(self.host.stopped(), [])
        (self.host.sysfs / "md132" / "md" / "array_state").unlink()
        self.assertFalse(alias._deserted("/dev/md132"), "one that is being stopped")

    def test_so_is_an_old_half_that_runs_without_its_disk(self):
        """md never takes the last member out of a mirror. Every command said of a zone whose name leads there that it has failed. One that is in use is left alone."""
        self.deserted("md120", "tank_z1", state="clean")
        self.host.before_stop = self.busy
        alias.stop_deserted("tank")
        self.assertEqual((self.host.stopped(), (self.host.sysfs / "md120").exists()), ([], True))
        self.host.before_stop = lambda dev: None
        self.assertIs(ops._load_operational_state(self.host.state_dir, "tank", False), self.state)
        self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def busy(self, dev):
        raise TranscendSysError(f"mdadm: Cannot get exclusive access to {dev}")


class NoNameTests(CommandCase):
    """Btrfs uses an array to which no zone's name leads. A command that was cut off cannot go on then, and assemble gives the name back."""

    def test_a_remove_and_a_split_that_go_on_say_what_to_do(self):
        self.host.own("tank_z0", "tank_z1_0")
        advice = "[.] Run assemble: it gives an array its name, or says what is in the way$"
        devices = {1: "/dev/md100", 2: "/dev/md101"}
        self.enterContext(mock.patch.multiple(ops.removal, _mounted_fsid=lambda _: "fsid", btrfs_device_list=lambda *_, **__: list(devices.items())))
        self.enterContext(mock.patch.object(relayout_run, "_roster", return_value={path: devid for devid, path in devices.items()}))
        for own, remaining, removal, split in ((0, {"1": 2}, "remaining Btrfs device 2 changed at zone 1", "the other zones of tank are not the Btrfs devices this split recorded"),
                                               (1, {"0": 1}, r"unidentified Btrfs device during removal: \['/dev/md101'\]", r"unidentified Btrfs device during the split of zone 1: \['/dev/md101'\]")):
            journal = {"fsid": "fsid", "remaining": remaining, "zone_idx": own, "phase": "planned"}
            with self.subTest(own), self.assertRaisesRegex(TranscendSysError, "^" + removal + advice):
                ops.removal._membership(self.state, self.host.zones[own], journal)
            with self.subTest(own), self.assertRaisesRegex(TranscendSysError, "^" + split + advice):
                relayout_run.zone_registered(self.state, journal, {"mounted_fsid": lambda _: "fsid"})


class OldHalfTests(CommandCase):
    """A remove or a repair was cut off when its zone had no array. After a restart the old half of a mirror runs under the name of that zone: its drive was replaced
    before, and is attached again."""

    def setUp(self):
        super().setUp()
        self.host.own("tank_z0")
        self.enterContext(mock.patch.object(alias, "stop_md_zone", side_effect=storage.stop_md_zone))
        guid = "22222222-0000-4000-8000-000000000000"
        self.state["drives"].append({"drive_id": "d2", "path": "/dev/sdx", "size_bytes": 4 * ZONE, "status": "replaced",
                                     "partitions": [{"part_num": 2, "part_path": "/dev/sdx2", "partuuid": guid, "start_byte": ZONE, "span_bytes": ZONE, "zone_idx": None}]})
        self.enterContext(mock.patch.object(alias.rebind, "_partition_inventory", lambda: [{"path": "/dev/sdx2", "partlabel": "tank_d2_p2", "partuuid": guid}]))
        self.enterContext(mock.patch.object(ops.given_up, "keep_out", return_value=[]))  # has its own tests

    def load(self, **how):
        return ops._load_operational_state(self.host.state_dir, "tank", False, allow_removal=True, allow_reprotect=True, allow_reclaim=True, **how)

    def test_the_name_is_free_when_the_command_goes_on(self):
        for journal in ({"pending_remove": {"zone_idx": 1}}, {"pending_reprotect": {"zone_idx": 1}}, {"pending_reclaim": {"zone_idx": 1, "fallback": {"phase": "rebuild"}}}):
            with self.subTest(journal), mock.patch.dict(self.state, journal):
                self.host.named("md120", "tank_z1", ["sdx2"])
                self.load(read_only=True)
                self.assertEqual(self.host.stopped(), [], "status changes nothing")
                self.load()
                self.assertEqual(self.host.stopped(), ["/dev/md120"])
                self.host.log.clear()

    def restore(self, trouble=None):
        """assemble gives the name back to the array of zone 1, which runs under another one."""
        with mock.patch.object(alias.retired, "_mounted_members", return_value={2: ("/dev/md101", OWN)}), \
                mock.patch.object(alias, "_restore_name", side_effect=lambda *_: trouble and self.fail_with(trouble)):
            return alias.restore(self.state, {1: ("/dev/md101", OWN, [], True)}, None)

    def fail_with(self, trouble):
        raise TranscendSysError(trouble)

    def test_assemble_stops_one_that_only_waits(self):
        """The name is that of a zone in service. An array that runs may be needed by somebody: the user decides, and is told the command."""
        self.host.named("md101", "tank_z1_0", ["sda2", "sdb2"])
        self.host.named("md120", "tank_z1", ["sdx2"], "inactive")
        self.assertEqual((self.restore(), self.host.stopped()), ([], ["/dev/md120"]))
        self.host.named("md121", "tank_z1", ["sdx2", "sdy2"], "inactive")
        self.assertEqual(self.restore("it is no member of the pool"), ["zone 1 name binding deferred: it is no member of the pool"])
        self.host.named("md122", "tank_z1", ["sdx2"])
        (told,) = self.restore("it is no member of the pool")
        self.assertRegex(told, "^zone 1: /dev/md/tank_z1 leads to /dev/md122, which holds none of the zone's partitions .*stop it with `mdadm --stop /dev/md122`, otherwise")
        self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def test_an_old_array_that_cannot_be_stopped_does_not_end_assemble(self):
        with mock.patch.object(alias, "free_names", side_effect=TranscendSysError("it is busy")):
            self.assertEqual(self.restore(), ["zone 1 name binding deferred: it is busy"])

    def test_what_the_zone_only_lists_until_its_repair_has_ended_keeps_no_name(self):
        """The power fails between `btrfs device add` and the save, and the lost drive is back: its old half of a mirror runs under the name of the zone."""
        self.host.named("md101", "tank_z1_0", ["sda2"])
        self.enterContext(mock.patch.object(alias.rebind, "_partition_inventory", lambda: [{"path": f"/dev/{disk}2", "partlabel": f"tank_{did}_p2", "partuuid": None}
                                                                                         for did, disk in (("d0", "sda"), ("d1", "sdb"))]))
        self.state["drives"][:2] = [dict(drive, partitions=[{"part_num": 2, "part_path": drive["path"] + "2", "start_byte": ZONE, "span_bytes": ZONE, "zone_idx": 1}])
                                    for drive in self.state["drives"][:2]]
        repair = {"zone_idx": 1, "recovery_uuid": OWN, "recovery_member_ids": ["d0"]}
        for number, (journal, stopped) in enumerate((({}, False), ({"pending_remove": {"zone_idx": 1}}, False), ({"pending_remove": {**repair, "zone_idx": 0}}, False),
                                                     ({"pending_remove": repair}, True), ({"pending_reclaim": {"zone_idx": 1, "fallback": repair}}, True))):
            with self.subTest(journal), mock.patch.dict(self.state, journal):
                self.host.named(f"md{120 + number}", "tank_z1", ["sdb2"])
                alias.free_names(self.state, [md("tank_z1")])
                self.assertEqual(self.host.stopped(), [f"/dev/md{120 + number}"] if stopped else [])
                self.host.map.write_text("", encoding="utf-8")
                self.host.log.clear()

    def test_what_is_left_of_a_zone_that_is_being_cleared_is_let_go(self):
        """The power failed between two clears. udev has put the other slice into an array that waits, alone or with the old slice of a drive that was replaced."""
        rows = [("d1", {"drive_id": "d1", "part_num": 2, "part_path": "/dev/sdb2"}, "old")]
        for number, (members, state, stopped) in enumerate(((["sdb2"], "inactive", True), (["sdb2", "sdx2"], "inactive", True), (["sdb2", "sdy2"], "inactive", False),
                                                            (["sdb2"], "clean", False), ([], "inactive", False))):
            device, signs, done = f"md{130 + number}", ["old", None], []
            with self.subTest(members=members, state=state):
                self.host.array(device, members, state)
                with mock.patch.multiple(ops.removal, _evacuated_components=lambda *_: rows, _member_md=lambda _: signs.pop(0),
                                         run_cmd=lambda argv: done.append((argv[1:], self.host.stopped()))):
                    ops.removal._clear_evacuated_members(self.state, self.host.zones[1], {}, {"old"}, None)
                self.assertEqual(done, [(["--zero-superblock", "/dev/sdb2"], [f"/dev/{device}"] if stopped else [])])
                if not stopped:
                    self.host.stop("/dev/" + device)
                self.host.log.clear()

    def test_so_it_does_when_the_zone_has_no_name_on_record(self):
        self.host.named("md101", "tank_z1_0", ["sda2", "sdb2"])
        for old, state, told in (("md120", self.state, "None"), ("md121", None, "/dev/md/tank_z1 is still reserved for /dev/md121; stop that array")):
            self.host.named(old, "tank_z1", ["sdx2"], "inactive")
            with self.subTest(old):
                said = alias.take_name(self.host.zones[1], "/dev/md101", OWN, state)
                self.assertRegex(str(said), "^" + told)
                self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def test_one_that_runs_stays_when_the_zones_array_gets_the_name(self):
        """Somebody may need it, so the user is told the command."""
        self.host.named("md101", "tank_z1_0", ["sda2", "sdb2"])
        self.host.named("md120", "tank_z1", ["sdx2"])
        self.assertRegex(alias.take_name(self.host.zones[1], "/dev/md101", OWN, self.state),
                         "^/dev/md/tank_z1 leads to /dev/md120, which holds none of the zone's partitions .*stop it with `mdadm --stop /dev/md120`, otherwise")
        self.assertEqual(self.host.stopped(), [])

    def test_and_so_does_a_repair_with_one_that_runs(self):
        self.host.named("md120", "tank_z1", ["sdx2"])
        self.host.links[md("tank_z1")] = "/dev/md101"
        ops.rezone._check_name(self.state, self.host.zones[1], "/dev/md101")
        self.assertEqual(self.host.stopped(), ["/dev/md120"])

    def test_one_under_the_name_of_a_zone_in_service_is_left_to_the_user(self):
        self.host.named("md120", "tank_z1", ["sdx2"])
        for journal in ({}, {"pending_remove": {"zone_idx": 0}}, {"pending_remove": {"zone_idx": None}}):
            with self.subTest(journal), mock.patch.dict(self.state, journal), self.assertRaisesRegex(TranscendSysError, "^zone 1: .* holds none of the zone's partitions"):
                self.load()
            self.assertEqual(self.host.stopped(), [])


class AssembleTests(CommandCase):
    """The whole command. The steps after the start of the arrays are left out."""

    def test_old_arrays_are_stopped_before_the_pools_arrays_start_and_the_user_is_told(self):
        self.host.named("md120", "tank_z0", ["sdx1"], "inactive")

        def boot(_state, _parts, _old, _dir, _loop_only, start, _notes):
            self.assertEqual(self.host.stopped(), ["/dev/md120"])
            start.notes.append("zone 1: a note of its start")
            return ["/dev/md100"], {}
        for where, name, value in ((ops, "_boot_devices", boot), (ops, "_zone_candidates", lambda *_: []), (ops, "run_cmd", lambda _: None), (ops, "save_state", lambda *_: None),
                                   (ops, "wake_array", lambda _: None), (ops, "cmd_status", lambda **_: {}), (ops.half_removed, "mount", lambda *_: "fsid"),
                                   (ops.rebuild_alias, "restore", lambda *_: ["zone 1: its name"]), (ops.retired, "replay_retired", lambda _: None),
                                   (ops.recovery_names, "renew", lambda state, members, said: [*said, "zone 1: a record"] if (state, members) == (self.state, ops._active_md_members) else [])):
            self.enterContext(mock.patch.object(where, name, value))
        first, second, *more = ops.cmd_assemble(pool="tank", mountpoint="/mnt/tank", state_dir=self.host.state_dir, loop_only=False)["alias_warnings"]
        self.assertEqual(more, ["zone 1: its name", "zone 1: a record"])
        self.assertRegex(first, "^stopped old arrays that never started and had names of this pool's zones, on /dev/sdx1\\. ")
        self.assertEqual(second, "zone 1: a note of its start")


class DestroyTests(HostCase):
    """destroy unmounts, stops the pool's arrays, wipes its partitions and deletes them."""

    def setUp(self):
        super().setUp()
        self.state = {"pool": "tank", "mountpoint": "/mnt/tank", "zones": self.host.zones, "drives": [
            {"drive_id": f"d{n}", "path": f"/dev/{disk}", "status": "online", "partitions": [{"part_num": i, "partuuid": f"Guid-{disk}{i}"} for i in (1, 2)]}
            for n, disk in enumerate(("sda", "sdb"))]}
        self.deleted, self.wiped = [], []
        for name, value in (("run_cmd", self.wipe), ("stop_md_zone", self.host.stop), ("delete_gpt_partition", self.delete),
                            ("gpt_partuuids", lambda disk: {f"{disk}{n}": f"Guid-{os.path.basename(disk)}{n}" for n in (1, 2)})):
            self.enterContext(mock.patch.object(destroyer, name, value))
        real = os.path.exists
        self.enterContext(mock.patch.object(os.path, "exists", lambda path: str(path).startswith("/dev/sd") or real(path)))

    def wipe(self, argv, **_):
        if argv[0] == "wipefs":
            self.assertEqual(self.host.arrays(os.path.basename(argv[-1])), [], "a partition is wiped only when no array holds it")
            self.wiped.append(argv[-1])

    def delete(self, disk, number):
        self.assertEqual(self.host.arrays(f"{os.path.basename(disk)}{number}"), [])
        self.deleted.append(f"{disk}{number}")

    def destroy(self):
        helpers = {"pool_lock": lambda *_: nullcontext(), "load_state": lambda *_: self.state, "refresh_device_paths": lambda _: None,
                   "is_mounted": lambda _: True, "drive_present": lambda _: True}
        return destroyer.destroy_pool(pool="tank", state_dir=self.host.state_dir, confirm=True, helpers=helpers)

    ALL = ["/dev/sda1", "/dev/sda2", "/dev/sdb1", "/dev/sdb2"]

    def test_the_pools_arrays_are_stopped_by_its_partitions_and_the_old_ones_are_not(self):
        self.host.own("tank_z0_0")
        for device, name, half in (("md101", "tank_z1", "sda2"), ("md126", "tank_z1_0", "sdb2")):  # the two halves of zone 1 run apart
            self.host.named(device, name, [half])
        self.host.named("md120", "tank_z0", ["sdx1"])
        self.host.named("md121", "tank_z7", ["sdx2"], "inactive")
        self.host.array("md125", ["sda3", "sdy3"], "clean")
        self.assertEqual(self.destroy()["released_drives"], ["d0", "d1"])
        self.assertEqual(self.host.stopped(), ["/dev/md101", "/dev/md100", "/dev/md126"])
        self.assertEqual((sorted(self.wiped), sorted(self.deleted)), (self.ALL, self.ALL))

    def test_nothing_is_wiped_when_an_array_cannot_be_stopped(self):
        self.host.own("tank_z0_0", "tank_z1_0")

        def busy(device):
            if device == "/dev/md101":
                raise TranscendSysError("mdadm: Cannot get exclusive access to /dev/md101")
        self.host.before_stop = busy
        with self.assertRaisesRegex(TranscendSysError, "exclusive access"):
            self.destroy()
        self.assertEqual((self.wiped, self.deleted), ([], []))


class RosterTests(HostCase):
    def test_the_members_of_an_array_are_those_whose_disks_are_there(self):
        self.host.array("md100", ["sda1", "sdb1"], "clean")
        (self.host.sysfs / "md100" / "slaves" / "sdz1").symlink_to("../../../gone/sdz1")
        self.assertEqual(storage.running_members("/dev/md100"), ["/dev/sda1", "/dev/sdb1"])
        self.assertEqual((storage.running_arrays_holding(["/dev/sdb1"]), storage.inactive_arrays_holding(["/dev/sdb1"])), (["/dev/md100"], []))
        self.assertEqual(storage.running_arrays_holding(["/dev/sdz1"]), [])

    def test_an_array_that_does_not_run_has_none_that_count(self):
        self.host.array("md100", ["sda1"])
        self.assertEqual((storage.running_members("/dev/md100"), storage.running_members("/dev/md199"), storage.running_members(md("tank_z0"))), ([], [], []))
        self.assertEqual((storage.running_arrays_holding(["/dev/sda1"]), storage.inactive_arrays_holding(["/dev/sda1"])), ([], ["/dev/md100"]))


if __name__ == "__main__":
    unittest.main()
