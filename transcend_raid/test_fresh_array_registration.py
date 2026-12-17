"""Verify that callers register a newly created MD only after clearing old signatures."""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_remove_resume as removal

MIB = 1024 * 1024


class AtRegistration(Exception):
    """Stop at the simulated Btrfs call, before changing pool membership."""


class FreshArrayRegistrationTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.zone = {"zone_idx": 0, "md_path": "/dev/md/trtest_z0", "start_byte": 4 * MIB,
                     "span_bytes": 128 * MIB, "raid_level": "raid1", "raid_devices": 2,
                     "usable_bytes": 124 * MIB,
                     "members": [{"drive_id": "d0", "part_num": 1, "part_path": "/dev/member0"},
                                 {"drive_id": "d1", "part_num": 1, "part_path": "/dev/member1"}]}
        self.state = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/mnt/test",
                      "unprotected_tails": [], "min_zone_bytes": 32 * MIB, "zones": [],
                      "drives": [{"drive_id": "d0", "path": "/dev/first", "partitions": []}]}

    def stub(self, module, name, value=None):
        return self.stack.enter_context(patch.object(module, name, return_value=value))

    def witness(self, module, operation):
        created = self.stub(module, "create_md_zone", "/dev/new-array")
        sequence = []
        def syscall(argv, **kwargs):
            if argv[:3] == ["btrfs", "device", "add"]:
                self.assertEqual(argv[-2:], ["/dev/new-array", "/mnt/test"])
                self.assertEqual(sequence, [["wipefs", "-a", "/dev/new-array"]])
                raise AtRegistration
            created.assert_called_once()
            sequence.append(argv)
        self.stack.enter_context(patch.object(module, "run_cmd", side_effect=syscall))
        with self.assertRaises(AtRegistration):
            operation()
        created.assert_called_once()

    def test_widen_evacuated_zone(self):
        self.stub(ops, "btrfs_usage", {"used_bytes": 0, "device_size_bytes": 1024 * MIB, "free_est_bytes": 1024 * MIB})
        self.stub(ops, "btrfs_device_count", 2)
        self.stub(ops, "evacuate_btrfs_device")
        self.stub(ops, "stop_md_zone")
        self.witness(ops, lambda: ops._widen_existing_zone(z=self.zone, new_drive_id="d2",
                     new_part_path="/dev/member2", new_part_num=1, redundancy="sdr",
                     mountpoint="/mnt/test", state_dir="/tmp", pool="trtest"))

    def test_add_new_tail_zone(self):
        self.stub(ops, "validate_target_device", ("/dev/second", 256 * MIB, "new"))
        self.stack.enter_context(patch.object(ops, "pool_lock"))
        self.stub(ops, "_load_operational_state", self.state)
        self.stub(ops, "_is_mounted", True)
        self.stub(ops, "verify_add_zones_healthy")
        self.stub(ops, "_plan_tail_unlocks", ([dict(self.zone, member_ids=["d0", "d1"])], []))
        self.stub(ops, "write_gpt_partitions", ["/dev/second1"])

        def tail(drive, start, span, pool, **_plan):
            drive["partitions"].append({"part_num": 1, "part_path": "/dev/member0", "start_byte": start, "span_bytes": span})
            return "/dev/member0", 1
        self.stack.enter_context(patch.object(ops, "_ensure_tail_partition", side_effect=tail))
        self.stub(rebind, "_partition_inventory", [])
        self.stub(ops, "save_state")
        # The add's zone opening runs through the shared zone steps of transcend_ops_ext.
        self.witness(ext, lambda: ops.cmd_add(pool="trtest", device="/dev/second", state_dir="/tmp",
                     loop_only=False, force_wipe=False))

    def test_replacement_unlocks_zone(self):
        # A replace opens a zone through the same array step as an add.
        progress = {"phase": "partitioned", "md_uuid": "00000000:00000000:00000000:00000001"}
        self.witness(ext, lambda: ext._open_array(self.state, dict(self.zone), progress, lambda: None, False,
                                                  lambda *args, **kwargs: set()))

    def test_redundancy_change_promotes_upper_band(self):
        self.state["drives"].append({"drive_id": "d1", "partitions": []})
        drives = [SimpleNamespace(drive_id=did, size_bytes=256*MIB) for did in ("d0", "d1")]
        self.witness(ext, lambda: ext.promote_upper_bands(pool="trtest", state=self.state, online_drives=drives,
                     subdivide_span_fn=lambda start, size, minimum: [(start, size)],
                     ensure_tail_partition_fn=lambda d, *args: ("/dev/" + d["drive_id"], 1)))

    def test_rebuild_journaled_evacuated_zone(self):
        self.stub(removal, "_stop_evacuated_array")
        self.stub(removal, "_evacuated_components")
        self.stub(removal, "_clear_evacuated_members")
        self.stub(removal, "_membership", False)
        self.stub(removal.recovery, "verify_device")
        self.stub(removal, "_surviving_zone_members", self.zone["members"])
        self.stub(removal, "wait_md_idle")
        self.witness(removal, lambda: removal._reconcile_evacuated_zone(self.state, self.zone, {"uuid": "old"},
                     lambda p: True, lambda p: set(), lambda: None))

    def test_loop_only_violation_stops_assembly(self):
        with patch.object(ops.rebuild_alias, "locate", side_effect=ops.rebuild_alias.LoopOnlyError("physical disk")):
            with self.assertRaises(ops.rebuild_alias.LoopOnlyError):
                ops._locate_rebuilt_alias(self.state, self.zone, True, [])


    def test_resuming_registration_rechecks_membership_before_removing_signatures(self):
        md = "/dev/new-array"
        live = dict(present=True, level="raid1", raid_disks=2, real_dev=md, sync_action="idle", degraded=0)
        ids = {"d0": "new", "d1": "new", "d2": None}
        paths = {m["part_path"] for m in self.zone["members"]}
        journal = {"drive_id": "d2", "new_uuid": "new", "phase": "add"}
        self.stack.enter_context(patch.object(removal, "_checked_members", side_effect=lambda *args: ids.copy()))
        self.stub(removal, "read_md_state", live)
        self.stub(removal, "array_uuid", "new")
        self.stub(removal, "wait_md_idle")
        self.stub(removal, "verify_remove_zone", "new")
        for membership, should_register in [([False, False, True], True), ([False, True, True], False),
                                             ([True, True], False)]:
            with self.subTest(membership=membership), patch.object(removal, "_membership", side_effect=membership), \
                 patch.object(removal, "run_cmd") as run:
                removal._rebuild(self.state, self.zone, self.zone, journal, lambda *args, **kwargs: paths, lambda: None)
                calls = [c.args[0] for c in run.call_args_list]
                expected = [["wipefs", "-a", md], ["btrfs", "device", "add", "-f", "--nodiscard", md, "/mnt/test"]]
                self.assertEqual(calls, expected if should_register else [])



class RebuildLinkLifetimeTests(TestCase):
    def test_stopped_manual_link_is_removed_even_if_the_md_number_is_reused(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import transcend_sys as tsys
        with TemporaryDirectory() as directory:
            target = Path(directory) / "md122"
            target.touch()
            alias = Path(directory) / "zone"
            alias.symlink_to(target)
            with patch.object(tsys, "run_cmd") as run:
                tsys.stop_md_zone(str(alias))
            self.assertEqual(run.call_args_list[0].args[0], ["mdadm", "--stop", str(target)])
            self.assertFalse(alias.is_symlink())
            self.assertTrue(target.exists())

    def test_new_udev_link_is_preserved(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import transcend_sys as tsys
        with TemporaryDirectory() as directory:
            target = Path(directory) / "md122"
            target.touch()
            alias = Path(directory) / "zone"
            alias.symlink_to(target)
            replacement = Path(directory) / "md123"
            replacement.touch()
            def settle(argv, **kwargs):
                if argv[0] == "udevadm":
                    alias.unlink()
                    alias.symlink_to(replacement)
            with patch.object(tsys, "run_cmd", side_effect=settle):
                tsys.stop_md_zone(str(alias))
            self.assertEqual(alias.resolve(), replacement)

