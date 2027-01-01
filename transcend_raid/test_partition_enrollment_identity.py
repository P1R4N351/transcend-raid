"""Verify the identity recorded at enrollment is the UUID actually sent to sfdisk."""
from contextlib import ExitStack
from types import SimpleNamespace
from uuid import UUID
from unittest import TestCase
from unittest.mock import patch

import transcend_ops as ops
import transcend_ops_ext as ext
import transcend_rebind as rebind
import transcend_sys as tsys

MIB = 1024 * 1024


class EnrollmentIdentityTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.syscalls = self.stack.enter_context(patch.object(tsys, "run_cmd"))
        self.stack.enter_context(patch.object(tsys.os.path, "exists", return_value=True))
        self.disk = self.stack.enter_context(patch.object(tsys, "_probe_lsblk", return_value={"size": 256 * MIB, "serial": "SN-1"}))
        self.state = {"pool": "trtest", "redundancy": "sdr", "mountpoint": "/test",
                      "drives": [{"drive_id": "d0", "path": "/dev/loop0", "partitions": []}],
                      "zones": [{"zone_idx": 0, "start_byte": 4 * MIB, "span_bytes": 64 * MIB, "raid_level": "raid1", "raid_devices": 2,
                                 "md_path": "/dev/md/trtest_z0", "members": [{"drive_id": "d0", "part_path": "/dev/loop0p1", "part_num": 1}]}], "unprotected_tails": []}

    def assert_written_identity(self, drives):
        writes = [c for c in self.syscalls.call_args_list if c.args[0][0] == "sfdisk"]
        self.assertEqual(len(writes), len(drives))
        all_guids = set()
        for drive, write in zip(drives, writes):
            self.assertEqual(write.args[0][-1], drive["path"])
            lines = [line for line in write.kwargs["input_text"].splitlines() if "name=" in line]
            self.assertEqual(len(lines), len(drive["partitions"]))
            for pos, (part, line) in enumerate(zip(drive["partitions"], lines), 1):
                guid = str(UUID(part["partuuid"]))
                fields = {k.strip(): v.strip().strip('"') for k, v in (f.split("=", 1) for f in line.split(","))}
                self.assertEqual(fields["name"], f"trtest_{drive['drive_id']}_p{pos}")
                self.assertEqual(fields["uuid"], guid)
                self.assertEqual(int(fields["start"]) * 512, part["start_byte"])
                self.assertNotIn(guid, all_guids)
                all_guids.add(guid)

    def test_init_persists_each_generated_uuid_from_the_gpt_write(self):
        drives = [SimpleNamespace(drive_id=f"d{i}", path=f"/dev/loop{i}", serial="SN-1", size_bytes=256*MIB)
                  for i in range(2)]
        zones = [SimpleNamespace(member_ids=["d0", "d1"], zone_idx=i, start_byte=(4 + i*64)*MIB, span_bytes=64*MIB)
                 for i in range(2)]
        _, records, _ = ops._partition_init_drives("trtest", drives, SimpleNamespace(zones=zones, unprotected_slices=[]))
        self.assert_written_identity(records)

    def test_add_persists_the_same_uuid_written_before_widen(self):
        for name, result in (("validate_target_device", ("/dev/loop5", 256*MIB, "SN-1")), ("_is_mounted", True),
                             ("_load_operational_state", self.state), ("pool_lock", ExitStack()),
                             ("_plan_tail_unlocks", ([], [])), ("verify_add_zones_healthy", None), ("_active_md_members", {"/dev/loop0p1"}), ("cmd_status", {})):
            self.stack.enter_context(patch.object(ops, name, return_value=result))
        self.stack.enter_context(patch.object(ops, "_widen_existing_zone", side_effect=lambda *, z, new_drive_id, new_part_path, new_part_num, **_:
                                              z["members"].append(dict(drive_id=new_drive_id, part_path=new_part_path, part_num=new_part_num)) or True))
        save = self.stack.enter_context(patch.object(ops, "save_state"))
        self.stack.enter_context(patch.object(ext, "run_cmd"))
        self.stack.enter_context(patch.object(ext, "md_member_role", return_value="in_sync"))
        self.stack.enter_context(patch.object(rebind, "_partition_inventory", return_value=[]))
        ops.cmd_add(pool="trtest", device="/dev/loop5", state_dir="/tmp", loop_only=True, force_wipe=False)
        # The journal is saved before the table and again after it; the last save commits the add.
        self.assertGreaterEqual(save.call_count, 2)
        self.assertNotIn("pending_add", save.call_args.args[2])
        self.assert_written_identity([save.call_args.args[2]["drives"][-1]])

    def test_replacement_persists_the_same_uuid_written_to_each_partition(self):
        result = ext._setup_new_drive_for_replace(pool="trtest", state=self.state, old_id="d0", new_id="d5",
                  real_new="/dev/loop5", size_bytes=256*MIB, serial="SN-1", plan_tail_unlocks_fn=lambda *_: ([], []))
        self.assert_written_identity([result[4]])

    def test_no_table_is_written_to_a_disk_that_has_got_the_name_since_the_check(self):
        for seen, now in (((256 * MIB, "SN-1"), {"size": 256 * MIB, "serial": "SN-2"}), ((256 * MIB, "SN-1"), {"size": 512 * MIB, "serial": "SN-1"}),
                          ((256 * MIB, "SN-1"), {"size": 256 * MIB, "serial": None}), ((256 * MIB, "loop5"), {"size": 256 * MIB, "serial": "SN-1"}),
                          ((256 * MIB, "SN-1"), {"size": 256 * MIB, "serial": "SN-1"}), ((256 * MIB, "loop5"), {"size": 256 * MIB, "serial": None})):
            self.disk.return_value, same = now, (now["size"], now["serial"] or "loop5") == seen
            self.syscalls.reset_mock()
            with self.subTest(seen=seen, now=now):
                if same:  # a disk without a serial number is told by its size
                    self.assertEqual(tsys.write_gpt_partitions("/dev/loop5", [(4 * MIB, 64 * MIB)], label_prefix="trtest_d5", seen=seen), ["/dev/loop5p1"])
                    self.syscalls.assert_called()
                    continue
                with self.assertRaisesRegex(tsys.TranscendSysError, "^/dev/loop5 is another disk now than when the command began: .* Run the command again[.]"):
                    tsys.write_gpt_partitions("/dev/loop5", [(4 * MIB, 64 * MIB)], label_prefix="trtest_d5", seen=seen)
                self.syscalls.assert_not_called()

    def test_appended_tail_saves_its_uuid_and_reuses_existing_identity(self):
        drive = self.state["drives"][0]
        with patch.object(ops, "gpt_partuuids", return_value={}):  # nothing on the disk, and nothing on record
            ops._ensure_tail_partition(drive, 4*MIB, 64*MIB, "trtest")
        self.assert_written_identity([drive])
        before = dict(drive["partitions"][0])
        self.syscalls.reset_mock()
        ops._ensure_tail_partition(drive, 4*MIB, 64*MIB, "trtest")
        self.syscalls.assert_not_called()
        self.assertEqual(drive["partitions"], [before])
