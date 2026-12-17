"""Cold and hot replay for a faulted returning partition with a live MD signature."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import transcend_quarantine as q
import transcend_reclaim as reclaim
import transcend_remove_resume as removal
from test_removed_slice_capacity import ReleasedPartitionFixture


class DirectHeaderTests(TestCase):
    def test_only_a_complete_blank_read_after_flush_clears_the_header(self):
        for magic, count, blank in ((bytes(4), 4096, True), (b"MD12", 4096, False), (bytes(4), 3, False)):
            with self.subTest(magic=magic, count=count):
                calls = []
                def read(fd, pages, offset):
                    calls.append(("read", fd, offset))
                    pages[0][:4] = magic
                    return count
                with (patch.object(q.os, "fsync", side_effect=lambda fd: calls.append(("sync", fd))),
                      patch.object(q.fcntl, "ioctl", side_effect=lambda fd, op: calls.append(("flush", fd, op))),
                      patch.object(q.os, "preadv", side_effect=read)):
                    self.assertEqual(q._read_md12_header(8), blank)
                self.assertEqual(calls, [("sync", 8), ("flush", 8, 0x1261), ("read", 8, 4096)])


class QuarantineTests(ReleasedPartitionFixture):
    def setUp(self):
        super().setUp()
        self._release()
        self.assertTrue(self._prepare())
        self.bad = "/dev/loop1p2"
        self.good = "/dev/loop3p2"
        self.sigs[self.bad] = "same-md"
        remaining = self.state["zones"][0]["md_path"]
        self.devices.return_value = [(7, remaining), (19, self.zone["md_path"])]
        self.receipt = self.state["pending_reclaim"]
        reclaim._start_fallback(self.state, self.zone, self.receipt, self.active, self.sigs, self.save)
        # Reproduce udev assembling the original RAID1 with both members again.
        self.active.add(self.bad)
        self.live["degraded"] = 0
        self.holders = {"md126"}
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.object(q, "read_md_state", return_value=self.live))
        mocks.enter_context(patch.object(q, "_holders", side_effect=lambda _: self.holders.copy()))
        self.direct = mocks.enter_context(patch.object(q, "_media_header_cleared",
                                                        side_effect=lambda s, m, r, path: not self.sigs.get(path)))
        self.slots = mocks.enter_context(patch.object(q, "_sync_slots", return_value={0}))
        self.io = mocks.enter_context(patch.object(q, "run_cmd", side_effect=self.command))
        self.log = []

    def command(self, args, **kwargs):
        self.assertEqual(args[-1], self.bad)
        self.log.append(args[1:-1])
        if "--fail" in args:
            self.active.remove(self.bad)
        elif "--remove" in args:
            self.holders.clear()
        elif "--zero-superblock" in args:
            self.assertFalse(self.holders)
            self.sigs[self.bad] = None
        else:
            self.fail(f"unexpected write {args}")
        return Mock(returncode=0)

    def clean(self):
        return q.quarantine_members(self.state, self.zone, self.receipt, self.active_fn, clean=True)

    def test_cold_reordered_legacy_fallback_evicts_only_recorded_faulty_partition(self):
        del self.receipt["fallback"]["quarantined"]
        rebound = "/dev/loop42p2"
        self.active.remove(self.bad)
        self.sigs[rebound] = self.sigs.pop(self.bad)
        self.part["part_path"] = self.bad = rebound
        self.active.add(rebound)
        boot = Mock(return_value="/dev/md126")
        with patch.object(removal, "pending_boot_device", boot):
            self.assertEqual(reclaim.fallback_boot_device(self.state, self.zone, self.active_fn, True), "/dev/md126")
        self.assertEqual(self.log, [["--manage", "/dev/md126", "--fail"],
                                    ["--manage", "/dev/md126", "--remove"], ["--zero-superblock"]])
        self.assertEqual(boot.call_args.args[2], [self.good])
        self.assertEqual(self.active, {self.good})
        self.clean()
        self.assertEqual(len(self.log), 3)

    def test_inspection_is_read_only_and_refuses_unknown_active_or_foreign_media(self):
        self.assertEqual(q.quarantine_members(self.state, self.zone, self.receipt, self.active_fn), {self.bad})
        for path in (self.good, self.bad):
            self.sigs[path] = "foreign"
            with self.assertRaises(q.TranscendSysError):
                self.clean()
            self.sigs[path] = "same-md"
        self.guids["d1"] = "foreign-guid"
        with self.assertRaisesRegex(q.TranscendSysError, "identity changed"):
            self.clean()
        self.guids["d1"] = "guid-d1"
        self.active.add("/dev/foreign")
        with self.assertRaises(q.TranscendSysError):
            self.clean()
        self.io.assert_not_called()

    def test_never_evict_when_only_readable_data_is_on_quarantined_member(self):
        self.slots.return_value = set()
        with self.assertRaisesRegex(q.TranscendSysError, "in-sync"):
            self.clean()
        self.io.assert_not_called()

    def test_foreign_holder_and_wrong_geometry_refuse_before_writes(self):
        self.holders.add("md999")
        with self.assertRaisesRegex(q.TranscendSysError, "holder"):
            self.clean()
        self.holders.remove("md999")
        self.live["raid_disks"] = 3
        with self.assertRaises(q.TranscendSysError):
            self.clean()
        self.io.assert_not_called()

    def test_wrong_registered_devid_refuses_before_writes(self):
        self.devices.return_value[-1] = (892, self.zone["md_path"])
        with self.assertRaisesRegex(q.TranscendSysError, "device changed"):
            reclaim.finish(self.state, self.active_fn, self.save, Mock())
        self.io.assert_not_called()

    def test_crash_after_member_removed_but_before_superblock_clear_replays(self):
        def interrupt(args, **kw):
            result = self.command(args, **kw)
            if "--remove" in args:
                raise KeyboardInterrupt
            return result
        self.io.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.clean()
        self.assertEqual(self.active, {self.good})
        self.assertEqual(self.sigs[self.bad], "same-md")
        self.io.side_effect = self.command
        self.clean()
        self.assertIsNone(self.sigs[self.bad])
        self.assertEqual(len(self.log), 3)

    def test_absent_quarantine_survives_replacement_and_changed_kernel_path(self):
        self.active.remove(self.bad)
        self.part["part_path"] = self.bad + "#detached-d1"
        self.clean()
        self.assertEqual(self.part["quarantine_cleanup"]["parts"]["d1"], "guid-d1")
        del self.state["pending_reclaim"]
        self.zone["members"].append(dict(self.zone["members"][0], drive_id="d4", part_path="/dev/loop4p2"))
        self.guids["d4"] = "guid-d4"
        self.sigs["/dev/loop4p2"] = "same-md"
        self.active.add("/dev/loop4p2")
        self.sigs["/dev/loop8p2"] = self.sigs.pop(self.bad)
        self.part["part_path"] = self.bad = "/dev/loop8p2"
        self.active.add(self.bad)
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.assertNotIn("quarantine_cleanup", self.part)
        self.assertEqual(self.active, {self.good, "/dev/loop4p2"})
        self.assertIsNone(self.sigs[self.bad])

    def test_write_failed_medium_retried_after_handoff(self):
        def read_only(args, **kw):
            if "--zero-superblock" in args:
                return Mock(returncode=1, stderr="Read-only file system")
            return self.command(args, **kw)
        self.io.side_effect = read_only
        self.clean()
        self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
        self.assertEqual(self.active, {self.good})
        del self.state["pending_reclaim"]
        self.io.side_effect = self.command
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.assertNotIn("quarantine_cleanup", self.part)
        self.assertIsNone(self.sigs[self.bad])

    def test_independent_survivor_lost_after_eviction_refuses_signature_clear(self):
        self.slots.side_effect = [{0}, set()]
        with self.assertRaisesRegex(q.TranscendSysError, "in-sync survivors"):
            self.clean()
        self.assertEqual(self.sigs[self.bad], "same-md")
        self.assertNotIn(["--zero-superblock"], self.log)

    def test_unreadable_unheld_component_keeps_receipt_but_held_one_stops(self):
        def probe(path):
            if path == self.bad:
                raise q.TranscendSysError("wipefs: Input/output error")
            return self.sigs.get(path)
        with patch.object(removal, "_member_md", side_effect=probe):
            with self.assertRaisesRegex(q.TranscendSysError, "Input/output error"):
                self.clean()
            self.holders.clear()
            self.active.remove(self.bad)
            self.clean()
        self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
        self.io.assert_not_called()

    def test_read_only_mdadm_open_error_defers_until_device_is_writable(self):
        def readonly(args, **kw):
            if args[:2] == ["blockdev", "--getro"]:
                self.assertEqual(args[-1], self.bad)
                return Mock(returncode=0, stdout="1\n")
            if "--zero-superblock" in args:
                return Mock(returncode=1, stderr=f"mdadm: Couldn't open {self.bad} for write - not zeroing\n")
            return self.command(args, **kw)
        self.io.side_effect = readonly
        self.clean()
        self.assertEqual(self.sigs[self.bad], "same-md")
        self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
        self.io.side_effect = self.command
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.assertIsNone(self.sigs[self.bad])
        self.assertNotIn("quarantine_cleanup", self.part)

    def test_mdadm_44_write_failure_requires_exact_partition_and_persists_on_writable_media(self):
        self.active.remove(self.bad)
        self.holders.clear()
        for reported_path, readonly, deferred in ((self.bad, "1", True), (self.good, "1", False),
                                                   (self.bad, "0", True)):
            with self.subTest(reported_path=reported_path, readonly=readonly):
                def reply(args, **kw):
                    self.assertEqual(args[-1], self.bad)
                    if args[:2] == ["blockdev", "--getro"]:
                        return Mock(returncode=0, stdout=readonly)
                    self.assertEqual(args[:2], ["mdadm", "--zero-superblock"])
                    return Mock(returncode=1, stderr=f"mdadm: Could not zero superblock on {reported_path}\n")
                self.io.side_effect = reply
                if deferred:
                    self.clean()
                else:
                    with self.assertRaisesRegex(q.TranscendSysError, "cleanup failed"):
                        self.clean()
                self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
                self.assertEqual(self.sigs[self.bad], "same-md")

    def test_failed_writeback_after_success_and_cached_blank_preserves_marker_until_direct_read_passes(self):
        self.direct.side_effect = None
        self.direct.return_value = False
        self.clean()
        self.assertEqual(self.sigs[self.bad], None)
        self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
        del self.state["pending_reclaim"]
        self.io.reset_mock()
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.assertIn("quarantine_cleanup", self.part)
        self.io.assert_not_called()
        self.direct.return_value = True
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.assertNotIn("quarantine_cleanup", self.part)

    def test_unreadable_signature_on_durable_readback_retains_receipt(self):
        def lost_readback(*args):
            removal._member_md.side_effect = q.TranscendSysError("signature readback: No data available")
            return False
        self.direct.side_effect = lost_readback
        self.clean()
        self.assertIn("quarantine_cleanup", self.part)

    def test_foreign_signature_after_write_readback_raises(self):
        def foreign_after_flush(*args):
            self.sigs[self.bad] = "foreign"
            return False
        self.direct.side_effect = foreign_after_flush
        with self.assertRaisesRegex(q.TranscendSysError, "foreign signature during quarantine readback"):
            self.clean()
        self.assertIn("quarantine_cleanup", self.part)

    def test_unexplained_mdadm_open_failure_stays_fatal(self):
        self.active.remove(self.bad)
        self.holders.clear()
        def busy(args, **kw):
            if args[:2] == ["blockdev", "--getro"]:
                return Mock(returncode=0, stdout="0\n")
            return Mock(returncode=1, stderr=f"mdadm: Couldn't open {self.bad} for write - not zeroing\n")
        self.io.side_effect = busy
        with self.assertRaisesRegex(q.TranscendSysError, "cleanup failed"):
            self.clean()
        self.assertEqual(self.sigs[self.bad], "same-md")

    def test_detached_from_md_and_all_original_survivors_replaced_defers_without_write(self):
        self.active.remove(self.bad)
        self.holders.clear()
        self.part["part_path"] += "#detached-d1"
        self.clean()
        del self.state["pending_reclaim"]
        self.part["part_path"] = self.bad
        new = dict(self.zone["members"][0], drive_id="d4", part_path="/dev/loop4p2")
        self.zone["members"] = [new]
        self.active = {new["part_path"]}
        self.guids["d4"] = "guid-d4"
        self.sigs[new["part_path"]] = "same-md"
        self.slots.side_effect = lambda dev, paths, width: {0} if self.good in paths else set()
        q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.io.assert_not_called()
        self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
        self.sigs[new["part_path"]] = "foreign"
        with self.assertRaisesRegex(q.TranscendSysError, "foreign survivor"):
            q.replay_quarantine(self.state, self.zone, self.active_fn)
        self.io.assert_not_called()

    def test_probe_eio_on_kernel_faulty_component_can_defer_without_eviction(self):
        self.active.remove(self.bad)
        def unreadable(path):
            if path == self.bad:
                raise q.TranscendSysError("wipefs: Input/output error")
            return self.sigs.get(path)
        expected = q.MD_SYSFS / "md126/md/dev-loop1p2/state"
        flags = ["faulty"]
        def kernel_state(path):
            self.assertEqual(path, expected)
            return flags[0]
        with patch.object(Path, "read_text", autospec=True, side_effect=kernel_state):
            with patch.object(removal, "_member_md", side_effect=unreadable):
                self.clean()
                self.assertEqual(self.part["quarantine_cleanup"]["md_uuid"], "same-md")
                for unsafe_state in ("in_sync", "in_sync,faulty", "spare"):
                    flags[0] = unsafe_state
                    with self.assertRaises(q.TranscendSysError):
                        self.clean()
                flags[0] = "faulty"
                self.holders = {"md777"}
                with self.assertRaisesRegex(q.TranscendSysError, "holder"):
                    self.clean()
        self.io.assert_not_called()


class SlotProofTests(TestCase):
    def test_direct_md_header_enodata_defers_after_open_but_busy_is_not_a_media_result(self):
        with TemporaryDirectory() as tmp, patch.object(q.fcntl, "ioctl", return_value=0):
            path = Path(tmp) / "media"
            path.touch()
            with path.open("rb") as part:
                for code in (q.errno.ENODATA, q.errno.EBUSY):
                    with patch.object(q.os, "preadv", side_effect=OSError(code, q.os.strerror(code))):
                        if code == q.errno.ENODATA:
                            self.assertFalse(q._read_md12_header(part.fileno()))
                        else:
                            with self.assertRaises(OSError) as caught:
                                q._read_md12_header(part.fileno())
                            self.assertEqual(caught.exception.errno, q.errno.EBUSY)

    def test_md12_readback_flushes_and_reads_at_4096_and_rejects_short_read(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "partition"
            for header, expected in ((bytes(4096), True), (b"MD!!" + bytes(4092), False), (b"", False)):
                path.write_bytes(b"x" * 4096 + header)
                with path.open("rb") as part, patch.object(q.fcntl, "ioctl") as flush:
                    self.assertEqual(q._read_md12_header(part.fileno()), expected)
                    flush.assert_called_once_with(part.fileno(), 0x1261)

    def test_only_distinct_full_in_sync_data_roles_count(self):
        with TemporaryDirectory() as tmp, patch.object(q, "MD_SYSFS", Path(tmp)):
            states = [("0", "in_sync"), ("0", "in_sync"), ("1", "spare"), ("2", "in_sync,faulty")]
            paths = []
            for i, (slot, state) in enumerate(states):
                path = Path(tmp) / "md126" / "md" / f"dev-loop{i}p5"
                path.mkdir(parents=True)
                (path / "slot").write_text(slot)
                (path / "state").write_text(state)
                paths.append(f"/dev/loop{i}p5")
            self.assertEqual(q._sync_slots("/dev/md126", paths, 3), {0})
