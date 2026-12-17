"""One inactive obsolete array that holds several retired slices is released once, and only when every
slice it holds is a recorded retired slice of that array."""
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_btrfs_missing_devices import FSID, mounted_kernel
import test_recovery_subset_name as subset
import transcend_assemble as assemble
import transcend_rebuild_alias as alias
import transcend_retired as retired
import transcend_sys as storage
from transcend_sys import TranscendSysError


class SharedHolderFixture(TestCase):
    """Zone 1 was rebuilt on d2 and d3; d0's and d1's slices kept the old array, and both are parked in md127."""

    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.root = Path(os.path.realpath(self.mocks.enter_context(TemporaryDirectory())))
        self.paths = {did: str(self.root / f"loop{did[1]}p2") for did in ("d0", "d1")}
        for path in self.paths.values():
            Path(path).touch()
        guids = {"d0": "g-d0", "d1": "g-d1", "d2": "g-d2", "d3": "g-d3"}
        self.records = {did: {"zone_idx": 1, "part_num": 2, "md_uuid": "old", "parts": dict(guids)}
                        for did in self.paths}
        self.parts = {did: {"part_num": 2, "part_path": self.paths[did], "zone_idx": None, "reclaim_failed": True,
                            "quarantine_cleanup": self.records[did]} for did in self.paths}
        self.zone = {"zone_idx": 1, "md_path": "/dev/md100", "members": [{"drive_id": "d2", "part_num": 2},
                                                                         {"drive_id": "d3", "part_num": 2}]}
        self.state = {"mountpoint": "/mnt/test", "pool": "trtest", "btrfs_uuid": FSID, "zones": [self.zone],
                      "drives": [{"drive_id": did, "partitions": [self.parts[did]]} for did in self.paths]}
        self.ids = {self.paths[did]: guids[did] for did in self.paths}
        self.signed = {path: "old" for path in self.paths.values()}
        self.holders = {path: {"md127"} for path in self.paths.values()}
        self.holders["/dev/md127"] = set()
        self.disk = self.root / "md127"
        (self.disk / "slaves").mkdir(parents=True)
        for path in self.paths.values():
            (self.disk / "slaves" / os.path.basename(path)).touch()
        (self.disk / "md").mkdir()
        (self.disk / "md/array_state").write_text("inactive")
        self.stops = []
        self.mock(retired, "MD_SYSFS", new=self.root)
        self.mock(retired.quarantine, "_holders", side_effect=lambda path: self.holders.get(path, set()))
        self.mock(retired.removal, "_partition_id", side_effect=lambda pool, member: self.ids[member["part_path"]])
        self.mock(retired.removal, "_member_md", side_effect=lambda path: self.signed.get(path))
        self.mock(retired, "run_cmd", side_effect=self.stop)

    def mock(self, obj, attr, **kwargs):
        return self.mocks.enter_context(patch.object(obj, attr, **kwargs))

    def stop(self, args, **_kwargs):
        self.assertEqual(args, ["mdadm", "--stop", "/dev/md127"])
        self.stops.append(args[-1])
        for path in self.paths.values():
            self.holders[path].discard("md127")
        return Mock(returncode=0)

    def member(self, did):
        return dict(self.parts[did], drive_id=did)

    def covered(self):
        return retired.covering(self.state, [(self.member(did), self.records[did]) for did in self.paths])

    def record_twice(self, did, **change):
        dup = dict(self.parts[did], quarantine_cleanup=dict(self.records[did], md_uuid="older"), **change)
        self.state["drives"][list(self.paths).index(did)]["partitions"].append(dup)

    def release(self, did="d0", registered=frozenset(), covered=True):
        return retired._release_orphan(self.state, self.member(did), self.records[did], set(registered),
                                       covered=self.covered() if covered else None)


class ReleaseOrphanTests(SharedHolderFixture):
    def test_holder_of_two_recorded_retired_slices_is_stopped_once(self):
        self.assertTrue(self.release())
        self.assertEqual(self.stops, ["/dev/md127"])
        self.assertTrue(self.release("d1"))
        self.assertEqual(self.stops, ["/dev/md127"])

    def test_without_the_other_records_only_a_sole_slice_can_be_released(self):
        self.assertFalse(self.release(covered=False))
        self.assertEqual(self.stops, [])

    def test_an_unrecorded_slave_keeps_the_holder(self):
        (self.disk / "slaves/loop9p2").touch()
        self.assertFalse(self.release())
        self.assertEqual(self.stops, [])

    def test_slices_recorded_for_another_array_keep_the_holder(self):
        self.records["d1"]["md_uuid"] = "older"
        self.assertFalse(self.release())
        self.assertEqual(self.stops, [])

    def test_a_changed_partition_identity_on_the_other_slice_refuses(self):
        self.ids[self.paths["d1"]] = "g-foreign"
        with self.assertRaises(TranscendSysError):
            self.release()
        self.assertEqual(self.stops, [])

    def test_the_other_slice_must_still_carry_the_old_array(self):
        for signature in (None, "older"):
            with self.subTest(signature=signature):
                self.signed[self.paths["d1"]] = signature
                self.assertFalse(self.release())
        self.assertEqual(self.stops, [])

    def test_an_active_enrolled_or_stacked_holder_is_never_stopped(self):
        (self.disk / "md/array_state").write_text("clean")
        self.assertFalse(self.release())
        (self.disk / "md/array_state").write_text("inactive")
        self.assertFalse(self.release(registered={"/dev/md127"}))
        self.holders["/dev/md127"] = {"dm-3"}
        self.assertFalse(self.release())
        self.assertEqual(self.stops, [])

    def test_a_holder_that_does_not_list_this_slice_is_refused(self):
        (self.disk / "slaves" / os.path.basename(self.paths["d0"])).unlink()
        self.assertFalse(self.release())
        self.assertEqual(self.stops, [])

    def test_an_initiating_slice_recorded_twice_keeps_the_holder(self):
        self.record_twice("d0")
        covered = self.covered()
        for did in ("d0", "d1"):
            with self.subTest(initiator=did):
                self.assertFalse(retired._release_orphan(self.state, self.member(did), self.records[did], set(),
                                                         covered=covered))
        self.assertEqual(self.stops, [])

    def test_a_slice_claimed_by_two_records_covers_nothing(self):
        self.record_twice("d1", reclaim_failed=False)
        covered = self.covered()
        self.assertEqual(sorted(covered), [os.path.basename(self.paths["d0"])])
        self.assertFalse(retired._release_orphan(self.state, self.member("d0"), self.records["d0"], set(), covered=covered))
        self.assertEqual(self.stops, [])


class ReplayRetiredTests(SharedHolderFixture):
    def setUp(self):
        super().setUp()
        self.mock(retired.removal, "_mounted_fsid", return_value=FSID)
        self.mock(retired.removal, "_verify_recovery_fs_idle")
        mounted_kernel(self, FSID, [(9, "/dev/md100")])
        self.mock(storage, "BTRFS_SYSFS", new=self.root)
        self.mock(retired.removal, "btrfs_device_list", return_value=[(9, "/dev/md100")])
        self.mock(retired.removal, "array_uuid", return_value="new")
        self.writable = {path: True for path in self.paths.values()}
        self.clear = self.mock(retired.quarantine, "_clear", side_effect=self.clear_slice)

    def clear_slice(self, state, member, record):
        self.assertEqual(self.holders[member["part_path"]], set())
        return self.writable[member["part_path"]]

    def records_left(self):
        return sorted(did for did, part in self.parts.items() if "quarantine_cleanup" in part)

    def test_both_slices_are_cleared_after_one_stop(self):
        retired.replay_retired(self.state)
        self.assertEqual(self.stops, ["/dev/md127"])
        self.assertEqual(self.clear.call_count, 2)
        self.assertEqual(self.records_left(), [])

    def test_a_read_only_slice_keeps_its_record_until_it_can_be_written(self):
        self.writable[self.paths["d1"]] = False
        retired.replay_retired(self.state)
        self.assertEqual((self.stops, self.records_left()), (["/dev/md127"], ["d1"]))
        self.writable[self.paths["d1"]] = True
        retired.replay_retired(self.state)
        self.assertEqual((self.stops, self.records_left()), (["/dev/md127"], []))

    def test_a_slice_replay_cannot_clear_keeps_the_shared_holder(self):
        for change in ({"reclaim_failed": False}, {"zone_idx": 1}, {"part_num": 3}):
            with self.subTest(change=change), patch.dict(self.parts["d1"], change):
                retired.replay_retired(self.state)
                self.assertEqual((self.stops, self.clear.call_count), ([], 0))
        self.assertEqual(self.records_left(), ["d0", "d1"])

    def test_a_slice_still_enrolled_in_a_zone_keeps_the_shared_holder(self):
        self.zone["members"].append({"drive_id": "d1", "part_num": 2})
        retired.replay_retired(self.state)
        self.assertEqual((self.stops, self.clear.call_count), ([], 0))

    def test_a_slice_recorded_twice_keeps_the_shared_holder_whichever_record_starts(self):
        for did in ("d0", "d1"):
            for first in (True, False):
                for ready in (True, False):
                    with self.subTest(duplicated=did, duplicate_first=first, duplicate_ready=ready):
                        self.setUp()
                        dup = dict(self.parts[did], quarantine_cleanup=dict(self.records[did], md_uuid="older"))
                        if not ready:
                            dup["part_num"] = 3
                        partitions = self.state["drives"][list(self.paths).index(did)]["partitions"]
                        partitions.insert(0 if first else len(partitions), dup)
                        retired.replay_retired(self.state)
                        self.assertEqual((self.stops, self.clear.call_count), ([], 0))

    def test_a_detached_slice_cannot_vouch_for_the_holder(self):
        self.parts["d1"]["part_path"] = self.paths["d1"] + "#detached-d1"
        retired.replay_retired(self.state)
        self.assertEqual((self.stops, self.clear.call_count), ([], 0))


class RestoreNameTests(SharedHolderFixture):
    """The parked holder took the zone's name at boot, and the rebuilt array runs under another one."""

    def setUp(self):
        super().setUp()
        self.link = self.root / "dev-md" / "trtest_z1"
        self.link.parent.mkdir()
        self.link.symlink_to("/dev/md127")
        self.zone["md_path"] = str(self.link)
        self.binding = ("/dev/md122", "new", [(self.member(did), self.records[did]) for did in self.paths], True)
        self.mock(alias, "_verify_members", return_value="new")
        self.mock(alias, "_registered_id")
        self.mock(alias, "run_cmd", return_value=Mock(returncode=0))

    def stop(self, args, **kwargs):
        result = super().stop(args, **kwargs)
        self.link.unlink()
        return result

    def restore(self):
        alias._restore_name(self.state, self.zone, self.binding, {9: ("/dev/md122", "new")}, Mock(), {1: "/dev/md122"})

    def test_the_shared_holder_is_released_once_and_the_name_bound(self):
        self.restore()
        self.assertEqual(self.stops, ["/dev/md127"])
        self.assertEqual(os.readlink(self.link), "/dev/md122")

    def test_an_unrecorded_slave_leaves_the_name_occupied(self):
        (self.disk / "slaves/loop9p2").touch()
        with self.assertRaisesRegex(TranscendSysError, "canonical MD name is occupied"):
            self.restore()
        self.assertEqual((self.stops, os.readlink(self.link)), ([], "/dev/md127"))


class ParkedRebuildNameTests(TestCase):
    """A pending rebuild whose name is held by one parked array of two retired slices (d0 and d4)."""

    def setUp(self):
        self.f = f = subset.RecoverySubsetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.checkpoint()
        path = str(f.root / "d4p1")
        Path(path).touch()
        f.paths["d4"] = path
        f.guids[path] = "guid-d4"
        f.signatures[path] = "parked"
        f.uuids[path] = "parked"
        f.labels["trtest_d4_p1"] = path
        f.records["parts"]["d4"] = "guid-d4"
        self.record = dict(f.records, parts=dict(f.records["parts"]))
        f.state["drives"].append({"drive_id": "d4", "path": str(f.root / "disk-d4"), "partitions": [
            {"part_num": 1, "part_path": path, "zone_idx": None, "reclaim_failed": True, "quarantine_cleanup": self.record}]})
        (f.root / "disk-d4").touch()
        (f.root / "md114/slaves/d4p1").touch()
        f.holders[path] = {"md114"}
        f.after_stop = lambda: f.holders[path].clear()
        self.names = {f.paths["d0"]: "trtest_z3", path: "trtest_z3"}
        f.mock(assemble, "run_cmd", side_effect=self.md_export)

    def md_export(self, args, **_kwargs):
        f = self.f
        self.assertEqual(args[:3], ["mdadm", "--examine", "--export"])
        return SimpleNamespace(returncode=0, stdout=f"MD_NAME=host:{self.names[args[-1]]}\nMD_UUID={f.uuids[args[-1]]}\n",
                               stderr="")

    def test_both_slices_hold_the_name_and_it_is_released_once(self):
        self.f.release()
        self.assertEqual(self.f.writes, ["stop"])

    def test_slices_of_another_array_under_the_name_are_refused_before_any_write(self):
        self.record["md_uuid"] = "other-parked"
        self.f.assert_refusal_before_writes()

    def test_an_unrecorded_slave_of_the_claimant_is_refused_before_any_write(self):
        (self.f.root / "md114/slaves/d9p1").touch()
        self.f.mock(alias, "_partuuid", return_value="guid-of-no-saved-partition")
        self.f.assert_refusal_before_writes()

    def test_a_slice_recorded_twice_is_refused_before_any_write(self):
        partitions = self.f.state["drives"][-1]["partitions"]
        for eligible in (True, False):
            with self.subTest(eligible=eligible):
                partitions[1:] = [dict(partitions[0], reclaim_failed=eligible)]
                self.f.assert_refusal_before_writes()

    def test_each_slice_must_carry_the_claimant_array_under_the_zone_name(self):
        f = self.f
        for change in ({"uuids": "other"}, {"names": "trtest_z9"}):
            with self.subTest(change=change):
                saved = (f.uuids[f.paths["d4"]], self.names[f.paths["d4"]])
                if "uuids" in change:
                    f.uuids[f.paths["d4"]] = change["uuids"]
                else:
                    self.names[f.paths["d4"]] = change["names"]
                f.assert_refusal_before_writes()
                f.uuids[f.paths["d4"]], self.names[f.paths["d4"]] = saved
