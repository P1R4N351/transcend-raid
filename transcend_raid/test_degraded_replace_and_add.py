#!/usr/bin/env python3
"""Regression tests for degraded-geometry healthy replace, cmd_add preflight, and missing-drive replace."""
from __future__ import annotations

import copy
import os
import unittest
from subprocess import CompletedProcess
from unittest import mock

import transcend_ops as ops
import transcend_ops_ext as ext
from transcend_sys import TranscendSysError

MIB = 1024 * 1024


def _degraded_pool_state() -> dict:
    return {
        "schema": ops.STATE_SCHEMA, "pool": "trtest_deg", "mountpoint": "/tmp/mnt",
        "redundancy": "sdr", "min_zone_bytes": 64 * MIB, "next_zone_idx": 1, "unprotected_tails": [],
        "zones": [{"zone_idx": 0, "md_path": "/dev/md/trtest_deg_z0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "raid_level": "raid5", "raid_devices": 4, "usable_bytes": 384 * MIB, "members": [
            {"drive_id": "d0", "part_path": "/dev/loop0p1#detached-d0", "part_num": 1},
            {"drive_id": "d1", "part_path": "/dev/loop1p1", "part_num": 1},
            {"drive_id": "d2", "part_path": "/dev/loop2p1", "part_num": 1},
            {"drive_id": "d3", "part_path": "/dev/loop3p1", "part_num": 1},
        ]}],
        "drives": [
            {"drive_id": "d0", "path": "/dev/loop0#detached-d0", "size_bytes": 256 * MIB, "serial": "s0", "status": "failed", "partitions": [{"part_num": 1, "part_path": "/dev/loop0p1#detached-d0", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d1", "path": "/dev/loop1", "size_bytes": 384 * MIB, "serial": "s1", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop1p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d2", "path": "/dev/loop2", "size_bytes": 384 * MIB, "serial": "s2", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop2p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
            {"drive_id": "d3", "path": "/dev/loop3", "size_bytes": 640 * MIB, "serial": "s3", "status": "online", "partitions": [{"part_num": 1, "part_path": "/dev/loop3p1", "start_byte": 4 * MIB, "span_bytes": 128 * MIB, "zone_idx": 0}]},
        ],
    }


def _replace_helpers(st: dict, active: set[str], md_state: dict) -> dict:
    return {
        "pool_lock": mock.MagicMock(), "load_state": mock.MagicMock(return_value=st),
        "save_state": mock.MagicMock(), "is_mounted": mock.MagicMock(return_value=True),
        "drive_present": lambda p: "#detached-" not in p, "next_drive_id": mock.MagicMock(return_value="d4"),
        "plan_tail_unlocks": mock.MagicMock(return_value=([], [])),
        "active_md_members": mock.MagicMock(return_value=set(active)),
        "read_md_state": mock.MagicMock(return_value=dict(md_state)),
        "widen_existing_zone": mock.MagicMock(), "ensure_tail_partition": mock.MagicMock(),
        "cmd_status": mock.MagicMock(return_value={"pool": "trtest_deg"}),
    }


class DegradedReplaceAndAddTests(unittest.TestCase):
    def test_replace_refuses_live_source_when_zone_degraded_or_syncing(self) -> None:
        """Replacing healthy d1 while d0 is missing fails closed before GPT writes."""
        for target_dev, md_st in (
            ("/dev/loop4", {"present": True, "degraded": 1, "sync_action": "idle"}),
            ("/dev/loop0", {"present": True, "degraded": 1, "sync_action": "idle"}),
            ("/dev/loop4", {"present": True, "degraded": 0, "sync_action": "recover"}),
        ):
            st = copy.deepcopy(_degraded_pool_state())
            snap = copy.deepcopy(st)
            helpers = _replace_helpers(st, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, md_st)
            with self.subTest(target_dev=target_dev, md_st=md_st), \
                 mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
                 mock.patch("transcend_ops_ext.validate_target_device", return_value=(target_dev, 384 * MIB, "s4")), \
                 mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup:
                with self.assertRaisesRegex(TranscendSysError, "degraded or syncing"):
                    ext.cmd_replace_impl(
                        pool="trtest_deg", old_target="d1", new_device=target_dev,
                        state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers,
                    )
                m_setup.assert_not_called()
                self.assertEqual(st, snap)

    def test_replace_allows_missing_drive_on_degraded_pool_and_gates_degraded_widen(self) -> None:
        """Replacing dead d0 on degraded pool succeeds; oversize replace blocks only if widen_zone is degraded."""
        st = copy.deepcopy(_degraded_pool_state())
        helpers = _replace_helpers(st, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, {"present": True, "degraded": 1, "sync_action": "idle"})
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop4", 384 * MIB, "s4")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace", side_effect=KeyboardInterrupt) as m_setup, \
             mock.patch("transcend_ops_ext._apply_replace_zones"):
            with self.assertRaises(KeyboardInterrupt):
                ext.cmd_replace_impl(pool="trtest_deg", old_target="d0", new_device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers)
            self.assertEqual(m_setup.call_count, 1)

        st2 = copy.deepcopy(_degraded_pool_state())
        st2["zones"].append({
            "zone_idx": 1, "md_path": "/dev/md/trtest_deg_z1", "start_byte": 260 * MIB, "span_bytes": 128 * MIB,
            "raid_level": "raid5", "raid_devices": 3, "usable_bytes": 256 * MIB,
            "members": [{"drive_id": "d1", "part_path": "/dev/loop1p2", "part_num": 2}, {"drive_id": "d2", "part_path": "/dev/loop2p2", "part_num": 2}, {"drive_id": "d3", "part_path": "/dev/loop3p2", "part_num": 2}],
        })
        def md_widen(path: str) -> dict:
            if path.endswith("_z0"):
                return {"present": True, "degraded": 1, "sync_action": "idle"}
            return {"present": True, "degraded": 1, "sync_action": "idle"}
        helpers2 = _replace_helpers(st2, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1", "/dev/loop2p2", "/dev/loop3p2"}, {"present": True, "degraded": 1, "sync_action": "idle"})
        helpers2["read_md_state"] = mock.MagicMock(side_effect=md_widen)
        with mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
             mock.patch("transcend_ops_ext.validate_target_device", return_value=("/dev/loop4", 512 * MIB, "s4")), \
             mock.patch("transcend_ops_ext._setup_new_drive_for_replace") as m_setup2:
            with self.assertRaisesRegex(TranscendSysError, "degraded or syncing"):
                ext.cmd_replace_impl(pool="trtest_deg", old_target="d0", new_device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=False, helpers=helpers2)
            m_setup2.assert_not_called()

    def exchange(self, *roles, old="faulty", needed=False, refused=1):
        """What the array says of the new slice, each time that it is asked, and of the old one in the end; whether it would fail without the old one; and how often
        mdadm refuses the exchange."""
        z = copy.deepcopy(_degraded_pool_state()["zones"][0])
        cmds: list[list[str]] = []
        refusals = iter([1] * refused)

        def fake_cmd(argv, check=True):
            cmds.append(argv)
            code = next(refusals, 0) if "--replace" in argv else 0
            if code and check:
                raise TranscendSysError(f"command failed (rc=1): {argv}")
            return CompletedProcess(argv, code, "", "mdadm: no")
        asked = iter((None, *roles))
        with mock.patch.multiple(ext, run_cmd=fake_cmd, wait_md_idle=mock.DEFAULT, md_member_role=lambda md, part: next(asked) if part == "/dev/loop4p1" else old,
                                 needs_member=lambda md, part: needed, require_names=mock.DEFAULT), \
                mock.patch.object(ext.rebind, "_partition_inventory", return_value=[]):
            try:
                ext._replace_zone_slot(
                    state={}, z=z, old_id="d1", new_id="d4", new_part="/dev/loop4p1", new_part_num=1, old_online=True, other_live_parts=set(),
                    active_md_members_fn=lambda md, strict=True: {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"})
            finally:
                self.failed, self.named = [c[4] for c in cmds if c[3] == "--fail"], [c[3:] for c in cmds if "--replace" in c]
        return [m["drive_id"] for m in z["members"]]

    def test_one_command_adds_the_new_slice_and_names_the_one_that_it_takes_over_from(self) -> None:
        """With a command for each, md would use the new slice for the place of a member that the zone lacks (measured)."""
        cmds: list[list[str]] = []
        roles = iter((None, "in_sync"))
        with mock.patch.object(ext, "run_cmd", side_effect=lambda argv, **_: cmds.append(argv) or CompletedProcess(argv, 0, "", "")), \
             mock.patch.object(ext, "wait_md_idle", side_effect=lambda md: cmds.append(["wait"])), \
             mock.patch.object(ext, "require_names", side_effect=lambda state, cleared=(): cmds.append([state, "names", *cleared])), \
             mock.patch.object(ext, "md_member_role", side_effect=lambda md, part: cmds.append(["look", md, part]) or next(roles)):
            ext._exchange("state", {"md_path": "/dev/md9"}, "/dev/loop1p1", "/dev/loop4p1")
        self.assertEqual(cmds, [["wait"], ["look", "/dev/md9", "/dev/loop4p1"], ["state", "names", "/dev/loop4p1"], ["mdadm", "--zero-superblock", "--force", "/dev/loop4p1"],
                                ["mdadm", "--manage", "/dev/md9", "--add", "/dev/loop4p1", "--replace", "/dev/loop1p1", "--with", "/dev/loop4p1"],
                                ["wait"], ["look", "/dev/md9", "/dev/loop4p1"]])

    def test_a_slice_that_was_in_the_array_before_is_cleared_before_it_is_added(self) -> None:
        """mdadm would copy to it only what the log of the others names. It is cleared neither under an array that has it in service, nor when the array has failed."""
        for role, failed, error in ((None, False, None), ("in_sync", False, "still in service"), (None, True, "^/dev/md9 has failed: .*Do not wipe any of these drives before that")):
            with self.subTest(role=role, failed=failed), mock.patch.multiple(ext, run_cmd=mock.DEFAULT, md_member_role=lambda md, part: role, has_failed=lambda md: failed,
                                                                             require_names=mock.DEFAULT) as done:
                if error is None:
                    ext._add_slice({}, "/dev/md9", "/dev/loop4p1")
                    self.assertEqual([call.args[0][1:3] for call in done["run_cmd"].call_args_list], [["--zero-superblock", "--force"], ["--manage", "/dev/md9"]])
                    continue
                with self.assertRaisesRegex(TranscendSysError, error):
                    ext._add_slice({}, "/dev/md9", "/dev/loop4p1")
                done["run_cmd"].assert_not_called()

    def test_when_a_check_has_just_begun_the_old_slice_stays_in_service_too(self) -> None:
        """md refuses then, and the new slice is a spare (measured). When the check has ended, it takes over."""
        exchange = ["--replace", "/dev/loop1p1", "--with", "/dev/loop4p1"]
        self.assertEqual(self.exchange("spare", "spare", "in_sync")[1], "d4")
        self.assertEqual((self.failed, self.named), ([], [["--add", "/dev/loop4p1", *exchange], exchange]))
        for roles, refused, error in ((["spare", "spare"], 2, "command failed"), (["spare", None, None], 1, "md did not fill"), (["spare", "spare", "faulty"], 1, "md did not fill")):
            with self.subTest(roles=roles), self.assertRaisesRegex(TranscendSysError, error):
                self.exchange(*roles, refused=refused)
            self.assertEqual(self.failed, [], "a healthy slice does not leave before the new one is filled")

    def test_a_slice_is_only_taken_out_when_its_zone_does_not_need_it(self) -> None:
        """md can have filled the place of a missing member with the new slice meanwhile."""
        with self.assertRaisesRegex(TranscendSysError, "^/dev/loop1p1 cannot leave zone 0, which would fail without it: .* Attach those that still work, and run the command again"):
            self.exchange("spare", "in_sync", "in_sync", old="in_sync", needed=True)
        self.assertEqual(self.failed, [])
        for roles in (["spare", "in_sync", "in_sync"], ["in_sync"] * 3):
            self.assertEqual(self.exchange(*roles, old="in_sync")[1], "d4")
            self.assertEqual((self.failed, len(self.named)), (["/dev/loop1p1"], 1))

    def test_a_new_slice_that_did_not_get_into_the_array_changes_nothing(self) -> None:
        for role in (None, "faulty"):
            with self.assertRaisesRegex(TranscendSysError, "could not give /dev/loop4p1 the place of /dev/loop1p1 in .*: mdadm: no"):
                self.exchange(role)
            self.assertEqual(self.failed, [])

    def test_a_former_slice_is_cleared_when_it_is_out_of_service(self) -> None:
        for role, cleared in ((None, True), ("faulty", True), ("in_sync", False), ("replacement", False), ("spare", False)):
            with self.subTest(role=role), mock.patch.multiple(ext, run_cmd=mock.DEFAULT, md_member_role=lambda md, part: role, require_names=mock.DEFAULT) as done:
                if cleared:
                    ext._clear_former({}, "/dev/md9", "/dev/loop1p1")
                    done["run_cmd"].assert_called_once_with(["mdadm", "--zero-superblock", "--force", "/dev/loop1p1"], check=False)
                    continue
                with self.assertRaisesRegex(TranscendSysError, "^/dev/loop1p1 is still in service in /dev/md9. "):
                    ext._clear_former({}, "/dev/md9", "/dev/loop1p1")
                done["run_cmd"].assert_not_called()

    def test_names_are_looked_up_directly_before_a_slice_is_cleared_or_added(self) -> None:
        """md can have worked for hours since the last look, and disks can have got other names meanwhile."""
        for name, looks, call in (
                ("cleared", ("state", ["/dev/loop1p1"]), lambda: ext._clear_former("state", "/dev/md9", "/dev/loop1p1")),
                ("added", ("state", ["/dev/loop1p1"]), lambda: ext._add_slice("state", "/dev/md9", "/dev/loop1p1")),
                ("grown", ("state",), lambda: ops._grow_add("state", "/dev/md9", "/dev/loop1p1", False)),
                ("grown again", ("state",), lambda: ops._grow_add("state", "/dev/md9", "/dev/loop1p1", True))):
            look = mock.Mock(side_effect=TranscendSysError("other names"))
            with self.subTest(name), mock.patch.multiple(ext, md_member_role=lambda md, part: None, has_failed=lambda md: False, run_cmd=mock.DEFAULT, require_names=look) as done, \
                    mock.patch.multiple(ops, md_member_role=lambda md, part: None, run_cmd=mock.DEFAULT, require_names=look) as grown, self.assertRaisesRegex(TranscendSysError, "other names"):
                call()
            look.assert_called_once_with(*looks)
            done["run_cmd"].assert_not_called()
            grown["run_cmd"].assert_not_called()

    def test_the_zone_lists_a_new_slice_only_when_md_has_filled_it(self) -> None:
        """When the new disk dies meanwhile, md is idle too, and the old slice is still in service (measured): the superblock on it stays."""
        zone = _degraded_pool_state()["zones"][0]
        for role in (None, "faulty", "spare", "replacement"):
            for refused, roles, live in ((False, [role], True), (True, ["spare", "in_sync", role], True), (False, [role], False)):
                with self.subTest(role=role, refused=refused, live=live):
                    z, cleared = copy.deepcopy(zone), []
                    asked = iter((None, *roles))
                    with mock.patch.multiple(ext, wait_md_idle=mock.DEFAULT, md_member_role=lambda md, part: next(asked), needs_member=lambda md, part: False,
                                             require_names=mock.DEFAULT), \
                            mock.patch.object(ext.os.path, "exists", return_value=True), \
                            mock.patch.object(ext, "run_cmd", side_effect=lambda argv, check=True: cleared.append(argv) if "--zero-superblock" in argv else
                                              CompletedProcess(argv, 1 if "--replace" in argv and refused else 0, "", "mdadm: no")), \
                            self.assertRaisesRegex(TranscendSysError, "^md did not fill /dev/loop4p1 in .*run the command again, with another disk if it has$"):
                        ext._replace_zone_slot(
                            state={}, z=z, old_id="d1", new_id="d4", new_part="/dev/loop4p1", new_part_num=1, old_online=True, other_live_parts=set(),
                            active_md_members_fn=lambda md, strict=True: {"/dev/loop1p1"} if live else set())
                    self.assertEqual((z, cleared), (zone, [["mdadm", "--zero-superblock", "--force", "/dev/loop4p1"]]))

    def test_the_new_disk_is_not_to_blame_when_the_drives_with_the_data_drop_out(self) -> None:
        """md ends the filling then (measured). Another new disk would not help."""
        for failed, said in ((True, "^/dev/md9 has failed: .*Restart the machine with all drives attached.* Do not wipe any of these drives before that$"),
                             (False, "^md did not fill /dev/loop4p1 in /dev/md9. Its disk may have failed: ")):
            with self.subTest(failed), mock.patch.multiple(ext, wait_md_idle=mock.DEFAULT, md_member_role=lambda md, part: "spare", has_failed=lambda md: failed), \
                    self.assertRaisesRegex(TranscendSysError, said):
                ext._wait_filled("/dev/md9", "/dev/loop4p1")

    def test_cmd_add_refuses_degraded_or_detached_zones_before_partitioning(self) -> None:
        """cmd_add refuses degraded, syncing, or detached zones before GPT partitioning while allowing post-reprotect add."""
        st_deg = copy.deepcopy(_degraded_pool_state())
        for md_st, active, pat in (
            ({"present": True, "degraded": 1, "sync_action": "idle"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "missing, degraded or syncing"),
            ({"present": True, "degraded": 0, "sync_action": "recover"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "missing, degraded or syncing"),
            ({"present": True, "degraded": 0, "sync_action": "idle"}, {"/dev/loop1p1", "/dev/loop2p1", "/dev/loop3p1"}, "detached member"),
        ):
            with self.subTest(pat=pat), \
                 mock.patch("transcend_sys.run_cmd", side_effect=AssertionError("unexpected subprocess")), \
                 mock.patch("transcend_ops.pool_lock"), \
                 mock.patch("transcend_ops._load_operational_state", return_value=copy.deepcopy(st_deg)), \
                 mock.patch("transcend_ops._is_mounted", return_value=True), \
                 mock.patch("transcend_ops.validate_target_device", return_value=("/dev/loop4", 512 * MIB, "s4")), \
                 mock.patch("transcend_ops.read_md_state", return_value=md_st), \
                 mock.patch("transcend_ops._active_md_members", return_value=active), \
                 mock.patch("transcend_ops.write_gpt_partitions") as m_gpt:
                with self.assertRaisesRegex(TranscendSysError, pat):
                    ops.cmd_add(pool="trtest_deg", device="/dev/loop4", state_dir="/tmp", loop_only=True, force_wipe=False)
                m_gpt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
