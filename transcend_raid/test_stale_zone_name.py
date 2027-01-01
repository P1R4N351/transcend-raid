"""After an ordinary reprotect, a returned drive's old MD metadata holds a zone's name at boot."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_assemble as assemble
import transcend_ops as ops
import transcend_ops_ext as ops_ext
import transcend_rebuild_alias as rebuild_alias
import transcend_recovery_identity as recovery
import transcend_remove as md_remove
import transcend_remove_resume as removal
import transcend_retired as retired
from transcend_sys import TranscendSysError
# A module import, so that unittest does not collect the fixture's own tests a second time here.
import test_rebuild_alias_and_reprotect_slot as alias_tests

MIB = 1024 * 1024


class StaleZoneNameTests(TestCase):
    """Zone 4 runs as md122 on d3 and d4. d1 was lost and the zone was rebuilt without it by an ordinary reprotect,
    which leaves no record. d1 came back, and udev parked d1's old array of zone 4 as md126 under the zone's name."""

    def setUp(self):
        self.f = f = alias_tests.RebuildAliasTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.zone.update(start_byte=64 * MIB, span_bytes=32 * MIB)
        self.stale = str(f.parts[2])
        # The saved node is from before the loss and no longer exists; the slice is found again by its label.
        self.saved = str(f.tmp / "gone" / "loop9p5")
        self.part = {"part_num": 5, "part_path": self.saved, "zone_idx": 4, "partuuid": "g-d1",
                     "start_byte": 64 * MIB, "span_bytes": 32 * MIB}
        self.drive = {"drive_id": "d1", "status": "removed", "path": str(f.tmp / "gone" / "loop9"),
                      "partitions": [self.part]}
        f.state["drives"] = [self.drive]
        f.md_uuids[self.stale] = "old-uu"
        self.names = {}
        self.unsigned = set()
        f.excluded = self.stale
        f.signatures = {self.stale: ["linux_raid_member"]}
        f.excluded_uuid = "old-uu"
        f.mocks.enter_context(patch.object(rebuild_alias, "partlabel_path", side_effect=lambda label, _own=None: f.labels.get(label)))
        f.mocks.enter_context(patch.object(rebuild_alias.group, "layout", return_value=["raid5", 3]))
        self.reserved = f.mocks.enter_context(patch.object(rebuild_alias, "_mapped_name_holder", return_value=(None, None)))
        f.mocks.enter_context(patch.object(removal, "run_cmd", side_effect=f.disk_probe))
        f.mocks.enter_context(patch.object(md_remove, "run_cmd", side_effect=f.retired_md_export))
        f.mocks.enter_context(patch.object(assemble, "run_cmd", side_effect=self.md_export))

    def md_export(self, args, **kwargs):
        """The fixture's export, plus a slice signed for another name, and mdadm failing on a node with no MD
        metadata or no node at all."""
        if args[0] == "mdadm" and (args[-1] in self.unsigned or args[-1] not in self.f.md_uuids):
            return SimpleNamespace(returncode=1, stdout="", stderr="no md superblock")
        if args[0] == "mdadm" and args[-1] in self.names:
            return SimpleNamespace(returncode=0, stdout=f"MD_NAME=host:{self.names[args[-1]]}\nMD_UUID=x\n", stderr="")
        return self.f.md_export(args, **kwargs)

    def claims(self):
        return rebuild_alias._stale_claims(self.f.state, self.f.zone)

    def test_the_live_array_takes_the_zone_name_and_the_parked_array_is_released(self):
        f = self.f
        self.assertEqual(f.attempt_binding(), [])
        f.release.assert_called_once()
        _state, member, record, registered = f.release.call_args.args
        self.assertEqual((member["drive_id"], member["part_num"], member["part_path"]), ("d1", 5, self.stale))
        self.assertEqual(record, {"zone_idx": 4, "part_num": 5, "md_uuid": "old-uu", "parts": {"d1": "g-d1"},
                                  "generations": {"old-uu": ["raid5", 3]}})
        self.assertEqual(registered, {f.device})
        self.assertEqual(self.part["part_path"], self.saved, "the saved partition record is left unchanged")

    def test_locate_hands_the_live_array_to_the_mount(self):
        device, uuid, records, scan = self.f.locate()
        self.assertEqual((device, uuid, scan), (self.f.device, "new-uu", True))
        self.assertEqual([(m["drive_id"], r["md_uuid"]) for m, r in records], [("d1", "old-uu")])

    def returned(self, did, number, **part):
        """Another drive that left the pool; what the pool saved about its slice of zone 4 is given."""
        self.f.state["drives"].append({"drive_id": did, "status": "removed", "path": "/gone/" + did, "partitions": [
            dict({"part_num": number, "part_path": f"/gone/{did}p{number}", "zone_idx": None, "partuuid": "g-" + did}, **part)]})

    def receipt(self, number):
        return {"zone_idx": 4, "part_num": number, "md_uuid": "older-uu", "recovery_uuid": "new-uu", "parts": {}}

    def found(self):
        return [(m["drive_id"], r["md_uuid"]) for m, r in rebuild_alias._displaced(self.f.state, self.f.zone)]

    def test_a_record_about_one_drive_does_not_hide_the_slice_of_another(self):
        # d2 left in a removal that wrote a receipt; d5 left a cleanup that still waits. d1's array can hold the name.
        self.returned("d2", 5, recovery_name=self.receipt(5))
        self.assertEqual(self.found(), [("d2", "older-uu"), ("d1", "old-uu")])
        self.returned("d5", 6, reclaim_failed=True, quarantine_cleanup={"zone_idx": 4, "part_num": 6, "md_uuid": "left-uu", "parts": {}})
        self.assertEqual(self.found(), [("d5", "left-uu"), ("d2", "older-uu"), ("d1", "old-uu")])
        # A journal's own list and the cleanups describe the same slices. There the cleanups decide.
        with patch.dict(self.f.state, {"pending_remove": {"zone_idx": 4, "drive_id": "d3"}}), patch.object(
                rebuild_alias.returning, "records", return_value=[({"drive_id": "d9", "part_num": 1}, {"md_uuid": "journal"})]):
            self.assertEqual(self.found(), [("d5", "left-uu")])

    def test_a_slice_that_a_record_knows_is_listed_once(self):
        # d1's own slice waits for a cleanup too and still names its zone.
        self.part.update(reclaim_failed=True)
        with patch.object(rebuild_alias, "_records", return_value=[(dict(self.part, drive_id="d1"), {"md_uuid": "left-uu"})]):
            self.assertEqual(self.found(), [("d1", "left-uu")])

    def bound(self, link=None):
        """restore() on a pool whose zone name is free, or is a link to `link`: its warnings, and the links afterwards."""
        f = self.f
        links = {f.md_path: link} if link else {}
        binding = f.locate()
        with patch.object(rebuild_alias.os, "makedirs"), patch.object(rebuild_alias.os.path, "lexists", side_effect=lambda p: p in links), \
                patch.object(rebuild_alias.os, "symlink", side_effect=lambda to, at: links.update({at: to})), \
                patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: links.get(p, p)), \
                patch.object(rebuild_alias, "zone_link_snapshot", side_effect=lambda path, real: (path, real)), \
                patch.object(rebuild_alias, "remove_stopped_zone_link",
                             side_effect=lambda path, taken: links.get(path) == taken[1] and links.pop(path)):
            return rebuild_alias.restore(f.state, {4: binding}, f.active), links

    def test_an_old_array_of_two_slices_that_reserves_the_name_is_stopped(self):
        f = self.f
        self.reserved.return_value = ("/dev/md126", None)
        second = ({"drive_id": "d2", "part_num": 5, "part_path": "/dev/loop2p5"}, {"md_uuid": "old-uu"})

        def release(state, zone, entries, claim, roster, recheck):
            self.assertEqual(([m["drive_id"] for m, _ in entries], claim), (["d1", "d2"], ("/dev/md126", None)))
            recheck()
            for holder, taken in ((("/dev/md127", None), ["d1", "d2"]), (("/dev/md126", None), ["d1"])):
                held.return_value = [e for e in both if e[0]["drive_id"] in taken]
                self.reserved.return_value = holder
                with self.assertRaisesRegex(TranscendSysError, "changed before its release"):
                    recheck()
            held.return_value, self.reserved.return_value = [], (None, None)
        both = rebuild_alias._stale_claims(f.state, f.zone) + [second]
        with patch.object(rebuild_alias.group, "claimants", return_value=list(both)) as held, \
                patch.object(rebuild_alias.group, "release", side_effect=release) as stop:
            self.assertEqual(self.bound(), ([], {f.md_path: f.device}))
        stop.assert_called_once()

    def test_an_old_array_of_two_slices_that_holds_the_link_is_stopped(self):
        # mdadm makes the link itself where udev does not run. Its map can have a row for the array, for another, or none.
        f = self.f
        for mapped, uuid in (((None, None), None), (("/dev/md126", "old-uu"), "old-uu"), (("/dev/md127", "x"), None)):
            with self.subTest(mapped=mapped), patch.object(rebuild_alias.group, "release") as stop:
                self.reserved.return_value = mapped
                stop.side_effect = lambda *_a: setattr(self.reserved, "return_value", (None, None))
                self.assertEqual(self.bound("/dev/md126"), ([], {f.md_path: f.device}))
                self.assertEqual(stop.call_args.args[3], ("/dev/md126", uuid))

    def test_a_link_that_an_old_array_keeps_defers_the_name(self):
        with patch.object(rebuild_alias.group, "release", side_effect=TranscendSysError("not the exact inactive array")):
            (warning,), links = self.bound("/dev/md126")
        self.assertEqual(links, {self.f.md_path: "/dev/md126"})
        self.assertRegex(warning, r"^zone 4 name binding deferred: .* the old array /dev/md126 \(not the exact inactive array\); detach")

    def test_a_map_that_cannot_be_read_is_reported_and_the_name_is_bound(self):
        binding = self.f.locate()
        self.reserved.side_effect = TranscendSysError("ambiguous mdadm rebuild-name reservation")
        with patch.object(self.f, "locate", return_value=binding):
            (warning,), links = self.bound()
        self.assertEqual(links, {self.f.md_path: self.f.device})
        self.assertRegex(warning, r"^zone 4: .* still reserved for another array \(ambiguous mdadm rebuild-name reservation\); detach")

    def test_an_old_array_that_cannot_be_stopped_is_reported_and_the_name_is_bound(self):
        self.reserved.return_value = ("/dev/md126", None)
        with patch.object(rebuild_alias.group, "release", side_effect=TranscendSysError("not the exact inactive array")):
            (warning,), links = self.bound()
        self.assertEqual(links, {self.f.md_path: self.f.device})
        self.assertRegex(warning, r"^zone 4: .* still reserved for the old array /dev/md126 \(not the exact inactive array\); detach")

    def test_a_name_that_is_reserved_for_the_live_array_or_for_none_needs_no_release(self):
        with patch.object(rebuild_alias.group, "release") as stop:
            for holder in ((None, None), (self.f.device, "new-uu")):
                self.reserved.return_value = holder
                self.assertEqual(self.bound(), ([], {self.f.md_path: self.f.device}))
        stop.assert_not_called()

    def test_a_bound_name_is_looked_at_again_only_while_it_is_reserved_for_another_array(self):
        f = self.f
        with patch.object(rebuild_alias.os.path, "realpath", side_effect=lambda p: f.device if p == f.md_path else p):
            for holder, again in (((None, None), False), ((f.device, None), False), (("/dev/md126", None), True)):
                with self.subTest(holder=holder):
                    self.reserved.return_value = holder
                    self.assertEqual(bool(f.locate()), again)

    def test_a_failed_drive_counts_like_a_removed_one(self):
        self.drive["status"] = "failed"
        self.assertEqual(self.f.attempt_binding(), [])
        self.f.release.assert_called_once()

    def test_the_parked_array_is_stopped_by_the_real_release(self):
        f = self.f
        disk = f.tmp / "md126"
        (disk / "slaves").mkdir(parents=True)
        (disk / "slaves" / "loop1p5").touch()
        (disk / "md").mkdir()
        (disk / "md" / "array_state").write_text("inactive")
        stops = []

        def stop(args, **_kwargs):
            stops.append(args)
            f.holders[self.stale] = set()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        f.release.side_effect = f.release_orphan
        with patch.object(retired, "MD_SYSFS", f.tmp), patch.object(retired, "run_cmd", side_effect=stop):
            self.assertEqual(f.attempt_binding(), [])
        self.assertEqual(stops, [["mdadm", "--stop", "/dev/md126"]])

    def test_a_slice_that_carries_the_live_array_is_not_stale(self):
        self.f.md_uuids[self.stale] = "new-uu"
        self.assertEqual(self.claims(), [])
        self.assertIsNone(self.f.locate())

    def test_a_drive_the_pool_still_counts_is_not_stale(self):
        for status in ("online", None):
            with self.subTest(status=status), patch.dict(self.drive, {"status": status}):
                self.assertEqual(self.claims(), [])
                self.assertIsNone(self.f.locate())
        self.f.release.assert_not_called()

    def test_a_drive_the_zone_still_lists_is_never_stale(self):
        # Even when its listed node is gone and its slice, found again by label, carries an older array.
        self.f.zone["members"].append({"drive_id": "d1", "part_num": 5, "part_path": self.saved})
        self.assertEqual(self.claims(), [])

    def test_a_slice_outside_the_saved_identity_or_band_is_not_stale(self):
        for change in ({"partuuid": None}, {"zone_idx": 3}, {"zone_idx": None}, {"start_byte": 96 * MIB},
                       {"span_bytes": 16 * MIB}):
            with self.subTest(change=change), patch.dict(self.part, change):
                self.assertEqual(self.claims(), [])
        with patch.dict(self.f.ids, {self.stale: "g-other"}):
            self.assertEqual(self.claims(), [])
            self.assertIsNone(self.f.locate())
        # A legacy record without a saved PARTUUID is not a claimant, and does not stop the assembly.
        del self.part["partuuid"]
        self.assertEqual(self.claims(), [])
        self.assertIsNone(self.f.locate())
        self.f.release.assert_not_called()

    def test_an_absent_returned_drive_costs_no_md_probe(self):
        del self.f.labels["trtest_d1_p5"]
        with patch.object(rebuild_alias, "_md_identity", wraps=rebuild_alias._md_identity) as probe:
            self.assertEqual(self.claims(), [])
            self.assertIsNone(self.f.locate())
        probe.assert_not_called()

    def test_a_slice_with_another_name_or_no_md_metadata_is_not_stale(self):
        with patch.dict(self.names, {self.stale: "trtest_z3"}):
            self.assertEqual(self.claims(), [])
            self.assertIsNone(self.f.locate())
        self.unsigned.add(self.stale)
        self.assertEqual(self.claims(), [])
        self.assertIsNone(self.f.locate())

    def test_the_live_uuid_needs_agreeing_members(self):
        f = self.f
        blank = str(f.parts[1])
        self.unsigned.add(blank)
        self.assertEqual(len(self.claims()), 1, "a blank member does not hide the zone's array")
        self.unsigned.clear()
        with patch.dict(f.md_uuids, {blank: "other-uu"}):
            self.assertEqual(self.claims(), [])
        with patch.dict(self.names, {blank: "trtest_z3"}):
            self.assertEqual(self.claims(), [])
        self.unsigned.update(str(p) for p in f.parts[:2])
        self.assertEqual(self.claims(), [])

    def test_a_journal_or_reclaim_of_the_zone_keeps_its_own_receipts(self):
        f = self.f
        with patch.dict(f.state, {"pending_remove": {"zone_idx": 4, "drive_id": "d3"}}):
            self.assertEqual(self.claims(), [])
        with patch.dict(f.state, {"pending_reclaim": {"zone_idx": 4, "drive_id": "d3"}}):
            self.assertEqual(self.claims(), [])
        with patch.dict(f.state, {"pending_remove": {"zone_idx": 7, "drive_id": "d3"}}):
            self.assertEqual(len(self.claims()), 1, "another zone's journal does not hide this zone's claimant")


class ReceiptWhileSyncingTests(TestCase):
    """Zone 4 runs as md122 on d3 and d4, and d1, which left it, holds a name receipt. After a power cut md resyncs an
    array that was being written to. The zone gets its name back meanwhile, as it does when a cleanup names it."""

    def setUp(self):
        self.f = f = alias_tests.RebuildAliasTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        part = f.state["drives"][0]["partitions"][0]
        del part["quarantine_cleanup"], part["reclaim_failed"]
        self.receipt = part["recovery_name"] = {
            "zone_idx": 4, "part_num": 5, "md_uuid": "old-uu", "recovery_uuid": "new-uu", "devid": 9,
            "fsid": f.state["btrfs_uuid"], "parts": {"d1": "g-d1", "d3": "g-d3", "d4": "g-d4"}}
        names = rebuild_alias.returning.names
        for target, name, value in (
                (removal, "read_md_state", lambda _path: dict(f.md_state, real_dev=f.device)),
                (removal, "array_uuid", lambda _mode, path: f.md_uuids[path]), (removal, "_member_md", f.md_uuids.get),
                (names, "claim", lambda *_a: (None, None)), (names, "discard_reused_number", lambda *_a: None)):
            f.mocks.enter_context(patch.object(target, name, side_effect=value))
        self.bind = f.mocks.enter_context(patch.object(names, "bind"))
        self.member = f.tmp / "md122/md/dev-loop4p5/state"

    def restored(self):
        self.bind.reset_mock()
        return rebuild_alias.restore(self.f.state, {4: self.f.locate()}, self.f.active), self.bind.call_count

    def verify(self, **how):
        return recovery.verify_device(self.f.state, dict(self.f.zone, md_path=self.f.device), self.receipt, self.f.device,
                                      "new-uu", self.f.active, **how)

    def test_the_name_is_bound_while_md_is_at_work_on_the_array(self):
        for action in ("idle", "resync", "check", "repair"):
            with self.subTest(action=action), patch.dict(self.f.md_state, sync_action=action):
                self.assertEqual(self.restored(), ([], 1))
        self.member.write_text("spare")
        with patch.dict(self.f.md_state, sync_action="recover", degraded=1):
            self.assertEqual(self.restored(), ([], 1))

    def test_names_are_given_back_while_a_step_of_an_add_is_unfinished(self):
        """The add has emptied zone 5, or Btrfs has the array of a zone that is being opened and that the pool's file does not list yet. assemble knows which arrays it
        has started with the pool's data. Without that, no zone got its name back while the lost drive was attached (measured on a machine)."""
        f, other = self.f, "/dev/md77"
        f.state["zones"].append({"zone_idx": 5, "md_path": "/dev/md/trtest_z5"})
        f.md_uuids[other] = "another-uu"
        retired = rebuild_alias.retired
        f.roster.side_effect = f.read_roster
        for mounted, started, given in (([f.device], [f.device], True), ([f.device, other], [f.device, other], True), ([f.device], [], False),
                                        ([f.device], [f.device, other], False), ([f.device, other], [f.device], False), ([f.device, f.device], [f.device], False)):
            with self.subTest(mounted=mounted, started=started), patch.multiple(
                    removal, _mounted_fsid=lambda _path: f.state["btrfs_uuid"], _verify_recovery_fs_idle=lambda *_: None,
                    btrfs_device_list=lambda *_, **__: [(9 + n, path) for n, path in enumerate(mounted)]), \
                    patch.object(retired.storage, "verify_btrfs_kernel_roster") as kernel:
                self.bind.reset_mock()
                warnings = rebuild_alias.restore(f.state, {4: f.locate()}, f.active, started)
                self.assertEqual((warnings, self.bind.call_count), ([], 1) if given else (["recovered MD names deferred: cannot prove the entire mounted device roster"], 0))
                self.assertEqual(kernel.called, given)

    def test_only_members_that_the_receipt_knows_are_accepted_meanwhile(self):
        del self.receipt["parts"]["d4"]
        for action in ("idle", "resync"):
            with self.subTest(action=action), patch.dict(self.f.md_state, sync_action=action):
                (warning,), bound = self.restored()
                self.assertIn("partition identity changed", warning)
                self.assertEqual(bound, 0)

    def test_the_slots_of_a_rebuilding_array_are_proved(self):
        self.member.write_text("spare")
        with patch.dict(self.f.md_state, sync_action="recover", degraded=1):
            self.verify(registered=True, syncing=True)
            for flags in ("in_sync", "faulty,spare", "unknown"):
                self.member.write_text(flags)
                with self.subTest(flags=flags), self.assertRaisesRegex(TranscendSysError, "recover"):
                    self.verify(registered=True, syncing=True)

    def test_every_other_check_still_waits_until_md_is_done(self):
        for action in ("resync", "recover", "check", "repair", "reshape", "frozen"):
            with self.subTest(action=action), patch.dict(self.f.md_state, sync_action=action):
                for how in ({"registered": True}, {"registered": False, "syncing": True}):
                    with self.assertRaisesRegex(TranscendSysError, "identity or geometry differs"):
                        self.verify(**how)
        for action in ("reshape", "frozen"):
            with self.subTest(action=action), patch.dict(self.f.md_state, sync_action=action):
                with self.assertRaisesRegex(TranscendSysError, "identity or geometry differs"):
                    self.verify(registered=True, syncing=True)


class ReservedNameTests(TestCase):
    """mdadm's map reserves a zone's name for the array in its row. A command that builds the zone again would take it
    apart and then fail to create the new array, so it refuses first."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.map = self.tmp / "map"
        for target, name, value in ((rebuild_alias, "MDADM_MAP", self.map), (rebuild_alias.quarantine, "MD_SYSFS", self.tmp),
                                    (rebuild_alias.rebind, "_partition_inventory", lambda: [])):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.zones = []
        for idx, md in enumerate(("md120", "md121")):
            (self.tmp / md).mkdir()
            path = self.tmp / f"trtest_z{idx}"
            path.symlink_to("/dev/" + md)
            self.zones.append({"zone_idx": idx, "md_path": str(path), "members": [{"drive_id": "d1", "part_num": idx + 1}],
                               "start_byte": (4 + 64 * idx) * MIB, "span_bytes": 64 * MIB})
        (self.tmp / "md126").mkdir()
        self.state = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/mnt/trtest", "min_zone_bytes": 64 * MIB,
                      "zones": self.zones, "drives": []}

    def reserve(self, md, idx=1):
        self.map.write_text(f"md120 1.2 aaaaaaaa:bbbbbbbb:cccccccc:dddddddd {self.zones[0]['md_path']}\n"
                            f"{md} 1.2 11111111:22222222:33333333:44444444 {self.zones[idx]['md_path']}\n" if idx else
                            f"{md} 1.2 11111111:22222222:33333333:44444444 {self.zones[0]['md_path']}\n")

    def refused(self):
        return self.assertRaisesRegex(TranscendSysError, "leads to /dev/md12[01], but mdadm reserves the name for /dev/md126, so the zone cannot be built again")

    def test_only_an_array_that_exists_reserves_a_name(self):
        path = self.zones[1]["md_path"]
        self.assertEqual(rebuild_alias._mapped_name_holder(path), (None, None), "no map at all")
        for md, expected in (("md126", "/dev/md126"), ("md99", None)):
            with self.subTest(md=md):
                self.reserve(md)
                self.assertEqual(rebuild_alias._mapped_name_holder(path)[0], expected)
                self.assertEqual(rebuild_alias._rebuild_name_holder(str(self.tmp / "no-link" / Path(path).name))[0], None)

    def test_a_row_whose_array_is_gone_does_not_make_the_live_one_ambiguous(self):
        path = self.zones[1]["md_path"]
        gone, live = (f"{md} 1.2 11111111:22222222:33333333:44444444 {path}\n" for md in ("md99", "md121"))
        for rows in (gone + live, live + gone, gone):
            with self.subTest(rows=rows.count("\n")):
                self.map.write_text(rows)
                rebuild_alias.require_own_names(self.state, self.zones)
                self.assertEqual(rebuild_alias._rebuild_name_holder(path)[0], "/dev/md121", "the link, or the row that agrees with it")
        self.map.write_text(live + live.replace("md121", "md126"))
        with self.assertRaisesRegex(TranscendSysError, "ambiguous"):
            rebuild_alias.require_own_names(self.state, self.zones)

    def test_a_zone_may_be_rebuilt_under_a_name_that_is_free_or_its_own(self):
        rebuild_alias.require_own_names(self.state, self.zones)
        for md in ("md121", "md99"):
            self.reserve(md)
            rebuild_alias.require_own_names(self.state, self.zones)
        self.reserve("md126")
        with self.refused():
            rebuild_alias.require_own_names(self.state, self.zones)

    def test_an_old_array_of_a_drive_that_has_left_gives_the_name_back(self):
        """The drive is attached again, and udev has made an array of its old slices, which waits for other members. mdadm would make no other array with its name. An array
        that holds anything else is left alone: a slice that a zone lists, another pool's, or one that cannot be read. Nor is one that nobody can look into any of ours."""
        own, strange = ("%s-0000-4000-8000-000000000000" % part for part in ("11111111", "99999999"))
        self.state["drives"] = [{"drive_id": did, "path": f"/dev/{disk}", "partitions": [{"part_num": n, "part_path": f"/dev/{disk}p{n}", "partuuid": own} for n in (1, 2)]}
                                for did, disk in (("d1", "loop1"), ("d4", "loop4"))]
        for held, guid, freed in ((["loop4p2"], own, True), (["loop4p1", "loop4p2"], own, True), (["loop4p2"], None, True), (["loop4p2"], strange, False),
                                  (["loop1p2"], own, False), (["loop1p2", "loop4p2"], own, False), (["loop4p2", "sdz1"], own, False), ([], own, False),
                                  (["loop4p2", "gone"], own, True)):
            slaves = self.tmp / "md126" / "slaves"
            slaves.mkdir(parents=True)
            for name in held:
                (slaves / name).symlink_to("nowhere") if name == "gone" else (slaves / name).touch()
            self.reserve("md126")
            rows = [{"path": f"/dev/{disk}p{n}", "partlabel": f"trtest_{did}_p{n}", "partuuid": guid} for did, disk in (("d1", "loop1"), ("d4", "loop4")) for n in (1, 2)]
            with self.subTest(held=held, guid=guid), patch.object(rebuild_alias.rebind, "_partition_inventory", return_value=[*rows, {"path": "/dev/sdz1"}]) as listed, \
                    patch.object(rebuild_alias, "stop_md_zone", side_effect=lambda device: self.reserve("md121")) as stop:
                if freed:
                    rebuild_alias.require_own_names(self.state, self.zones)
                    stop.assert_called_once_with("/dev/md126")
                else:
                    with self.refused():
                        rebuild_alias.require_own_names(self.state, self.zones)
                    stop.assert_not_called()
                listed.assert_called_once()
            for name in held:
                (slaves / name).unlink()
            slaves.rmdir()
            (self.tmp / "md126").rmdir()

    def test_so_does_what_is_left_of_the_zone_itself(self):
        """The zone was emptied, and the command was cut off before it had saved that. Since then so many drives have gone that md cannot start the array any more, and udev has
        made one of the others again. It waits. One that runs can be in use, and one that waits with a slice of another pool may be needed there."""
        guid = "11111111-0000-4000-8000-000000000000"
        self.state["drives"] = [{"drive_id": f"d{n}", "path": f"/dev/loop{n}", "partitions": [{"part_num": 2, "part_path": f"/dev/loop{n}p2", "partuuid": guid}]} for n in (1, 4)]
        rows = [{"path": f"/dev/loop{n}p2", "partlabel": f"trtest_d{n}_p2", "partuuid": guid} for n in (1, 4)]
        for number, (state, held, freed) in enumerate((("inactive", ["loop1p2"], True), ("inactive", ["loop1p2", "loop4p2"], True), ("inactive", ["loop1p2", "sdz1"], False),
                                                       ("clean", ["loop1p2"], False), ("clean", ["loop4p2"], True))):
            md = self.tmp / f"md13{number}"
            (md / "slaves").mkdir(parents=True)
            (md / "md").mkdir()
            (md / "md" / "array_state").write_text(state)
            for name in held:
                (md / "slaves" / name).touch()
            for waiting in (False, True):
                self.reserve(md.name)
                with self.subTest(state=state, held=held, waiting=waiting), patch.object(rebuild_alias.rebind, "_partition_inventory", return_value=[*rows, {"path": "/dev/sdz1"}]), \
                        patch.object(rebuild_alias, "stop_md_zone") as stop:
                    rebuild_alias.free_names(self.state, [self.zones[1]["md_path"]], waiting=waiting)
                    self.assertEqual([call.args for call in stop.call_args_list], [(f"/dev/{md.name}",)] * (freed and not (waiting and state == "clean")))

    def test_nobody_looks_for_old_slices_when_no_name_is_reserved(self):
        with patch.object(rebuild_alias.rebind, "_partition_inventory") as listed:
            rebuild_alias.free_names(self.state, [zone["md_path"] for zone in self.zones])
            listed.assert_not_called()

    def test_add_refuses_before_it_partitions_the_new_drive(self):
        healthy = {"present": True, "degraded": 0, "sync_action": "idle"}
        with patch.object(ops_ext, "verify_zone_healthy"):
            ops_ext.verify_add_zones_healthy("trtest", self.state, lambda _path: healthy, lambda *_a, **_kw: set())
            self.reserve("md126")
            with self.refused():
                ops_ext.verify_add_zones_healthy("trtest", self.state, lambda _path: healthy, lambda *_a, **_kw: set())

    def test_a_replace_that_widens_zones_refuses_before_it_partitions_the_new_drive(self):
        def preflight(size_bytes):
            ops_ext._preflight_replace_zones(
                pool="trtest", state=self.state, old_id="d9", old_online=False, real_new="/dev/loop9", size_bytes=size_bytes,
                other_live_parts=set(), read_md_state_fn=Mock(), active_md_members_fn=Mock())
        self.reserve("md126")
        with patch.object(ops_ext, "verify_zone_healthy"), patch.object(ops_ext, "_has_a_place", return_value=False):
            preflight(96 * MIB)  # reaches zone 0 only, whose name is its own
            with self.refused():
                preflight(1 << 30)

    def test_remove_refuses_before_it_records_a_zone_and_a_resumed_zone_is_left_to_its_journal(self):
        class Began(Exception):
            pass
        with patch.object(ops, "verify_remove_zone", return_value="uu"), patch.object(ops.removal, "begin", side_effect=Began) as begin, \
                patch.object(ops.removal, "process_zone", side_effect=Began) as process:
            self.reserve("md126")
            with self.refused():
                ops._remove_from_intact_zones("trtest", "/nowhere", self.state, "d1", {"d2", "d3"})
            begin.assert_not_called()
            self.state["pending_remove"] = {"drive_id": "d1", "zone_idx": 1, "uuid": "uu", "phase": "evacuate"}
            with self.refused():
                ops._remove_from_intact_zones("trtest", "/nowhere", self.state, "d1", {"d2", "d3"})
            process.assert_not_called()
            self.state["pending_remove"]["phase"] = "clear"
            with self.assertRaises(Began):
                ops._remove_from_intact_zones("trtest", "/nowhere", self.state, "d1", {"d2", "d3"})
            process.assert_called_once()
            self.reserve("md126", 0)
            with self.refused():
                ops._remove_from_intact_zones("trtest", "/nowhere", self.state, "d1", {"d2", "d3"})


class InitRecordsTheFilesystemTests(TestCase):
    """The binding above needs the filesystem UUID before the pool is mounted. `init` saves it from the start;
    earlier versions left a pool without one until its first `assemble`."""

    def test_init_saves_the_uuid_read_back_from_every_array(self):
        devices = [(f"/dev/loop{n}", 640 * MIB, f"s{n}") for n in (10, 11, 12)]
        arrays = iter(f"/dev/md{n}" for n in range(120, 128))
        with TemporaryDirectory() as tmp, \
             patch.object(ops, "validate_target_device", side_effect=devices), \
             patch.object(ops, "write_gpt_partitions",
                          side_effect=lambda dev, slices, **_kw: [f"{dev}p{i}" for i in range(1, len(slices) + 1)]), \
             patch.object(ops, "create_md_zone", side_effect=lambda *_a, **_kw: next(arrays)), \
             patch.object(ops, "run_cmd", return_value=Mock(returncode=0, stdout="", stderr="")) as cmd, \
             patch.object(ops, "_shared_fsid", return_value="11111111-2222-3333-4444-555555555555") as fsid, \
             patch.object(ops.rebind, "_partition_inventory", return_value=[]), patch.object(ops, "cmd_status", return_value={}):
            ops.cmd_init(pool="trtest_init59", mountpoint=os.path.join(tmp, "mnt"),
                         devices=[d[0] for d in devices], redundancy="sdr", min_zone_bytes=64 * MIB,
                         state_dir=tmp, loop_only=True, force_wipe=False)
            saved = json.loads(Path(ops.state_file_path(tmp, "trtest_init59")).read_text())
        mkfs = next(c.args[0] for c in cmd.call_args_list if c.args[0][0] == "mkfs.btrfs")
        fsid.assert_called_once_with("trtest_init59", mkfs[mkfs.index("dup") + 1:], None)
        self.assertEqual(saved["btrfs_uuid"], "11111111-2222-3333-4444-555555555555")
