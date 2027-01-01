"""A drive that is missing when the host boots (transcend_late_drives, transcend_sys.stop_unfinished_arrays).

udev puts every slice into its array as the disks appear. An array whose drive was in service and is missing now stays
inactive and keeps its slices, and mdadm refuses slices that another array holds ("is busy - skipping"). Seen on Debian 13
on 2026-12-17: a pool whose disk had died while the host was off did not mount."""
from contextlib import nullcontext
import io
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import transcend_assemble as assemble
import transcend_late_drives as late
import transcend_ops as ops
import transcend_rebuild_alias as alias
import transcend_sys as system
import transcendraid as cli
from transcend_sys import TranscendSysError

UUID, OTHER = "11111111:22222222:33333333:44444444", "aaaaaaaa:bbbbbbbb:cccccccc:dddddddd"
NAME = "trtestboot_z3"


class HeldSlicesTests(unittest.TestCase):
    """The arrays that udev left behind, in a sysfs tree on disk; mdadm is played."""

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.sysfs, self.calls = Path(scratch.name), []
        self.headers = {f"/dev/sd{n}1": (NAME, UUID) for n in "abcd"}
        for where, name, value in ((system, "MD_SYSFS", self.sysfs), (assemble, "run_cmd", self.mdadm), (system, "run_cmd", self.mdadm)):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def array(self, node, state, *members):
        (self.sysfs / node / "md").mkdir(parents=True)
        (self.sysfs / node / "slaves").mkdir()
        (self.sysfs / node / "md" / "array_state").write_text(state + "\n")
        for member in members:
            (self.sysfs / node / "slaves" / member).touch()

    def held(self):
        """Every slice that an array holds, by array."""
        return {node.name: sorted(os.listdir(node / "slaves")) for node in sorted(self.sysfs.iterdir())}

    def mdadm(self, argv, check=True, **_):
        self.calls.append(" ".join(argv))
        if argv[:3] == ["mdadm", "--examine", "--export"]:
            name, uuid = self.headers.get(argv[3], (None, None))
            return CompletedProcess(argv, 0 if name else 1, f"MD_NAME=host:{name}\nMD_UUID={uuid}\n" if name else "", "")
        if argv[:2] == ["mdadm", "--detail"]:
            return CompletedProcess(argv, 0, f"MD_NAME=host:{NAME}\nMD_UUID={UUID}\n", "")
        if argv[:2] == ["mdadm", "--stop"]:
            node = self.sysfs / os.path.basename(argv[2])
            for path in [*(node / "slaves").iterdir(), node / "md" / "array_state"]:
                path.unlink()
            (node / "slaves").rmdir(), (node / "md").rmdir(), node.rmdir()
        if argv[:2] == ["mdadm", "--assemble"]:
            wanted = {os.path.basename(path) for path in argv if path.startswith("/dev/sd")}
            if any(wanted & set(slices) for slices in self.held().values()):
                return CompletedProcess(argv, 2, "", "mdadm: /dev/sda1 is busy - skipping")
            self.array("md3", "clean", *sorted(wanted))
        return CompletedProcess(argv, 0, "", "")

    def assemble(self, *slices):
        zone = {"zone_idx": 3, "md_path": "/dev/md/" + NAME, "members": []}
        live = lambda path: {"present": (self.sysfs / node(path)).exists(), "real_dev": "/dev/" + node(path)}
        node = lambda path: "md3" if path == zone["md_path"] else os.path.basename(path)
        active = lambda device, **_: {f"/dev/{name}" for name in os.listdir(self.sysfs / node(device) / "slaves")}
        with mock.patch.object(assemble, "read_md_state", side_effect=live), mock.patch.object(system.os.path, "exists", side_effect=self.exists):
            return assemble.assemble_owned_zone("trtestboot", zone, list(slices), active, False)

    @staticmethod
    def exists(path, real=os.path.exists):
        return str(path).startswith("/dev/md") or real(path)

    def test_the_array_that_waits_for_the_missing_drive_is_stopped_and_started_without_it(self):
        self.array("md127", "inactive", "sda1", "sdb1", "sdd1")
        self.assertEqual(self.assemble("/dev/sda1", "/dev/sdb1", "/dev/sdd1"), "/dev/md3")
        self.assertEqual(self.held(), {"md3": ["sda1", "sdb1", "sdd1"]})
        commands = [call for call in self.calls if call.startswith(("mdadm --stop", "mdadm --assemble"))]
        self.assertEqual(commands, ["mdadm --stop /dev/md127",
                                    f"mdadm --assemble --run --uuid={UUID} /dev/md/{NAME} /dev/sda1 /dev/sdb1 /dev/sdd1"])

    def test_a_slice_of_the_same_array_that_the_zone_no_longer_lists_does_not_keep_it(self):
        self.array("md127", "inactive", "sda1", "sdb1", "sdc1")
        self.assertEqual(self.assemble("/dev/sda1", "/dev/sdb1"), "/dev/md3")
        self.assertEqual(self.held(), {"md3": ["sda1", "sdb1"]})

    def test_a_disk_that_was_unplugged_since_does_not_keep_it(self):
        """md still lists its slice, but nobody can read that one."""
        self.array("md127", "inactive", "sda1", "sdb1")
        (self.sysfs / "md127" / "slaves" / "sdx1").symlink_to("../../../gone/sdx1")
        self.assertEqual(self.assemble("/dev/sda1", "/dev/sdb1"), "/dev/md3")
        self.assertEqual(self.held(), {"md3": ["sda1", "sdb1"]})

    def test_an_array_that_holds_anything_else_is_left_alone(self):
        for header in ((NAME, OTHER), ("another_z3", UUID), None):
            with self.subTest(header=header):
                self.headers["/dev/sdx1"] = header or (None, None)
                self.array("md127", "inactive", "sda1", "sdb1", "sdx1")
                self.assertIsNone(self.assemble("/dev/sda1", "/dev/sdb1"))
                self.assertEqual(self.held(), {"md127": ["sda1", "sdb1", "sdx1"]})
                self.mdadm(["mdadm", "--stop", "/dev/md127"])

    def test_an_array_that_runs_or_holds_other_slices_is_not_stopped(self):
        self.array("md126", "inactive", "sdc1", "sdd1")
        self.array("md127", "clean", "sda1", "sdb1")
        with mock.patch.object(alias, "take_name", return_value=None) as take:
            self.assertEqual(self.assemble("/dev/sda1", "/dev/sdb1"), "/dev/md127", "it is the zone's, under another name")
        self.assertEqual((take.call_count, take.call_args.args[1]), (1, "/dev/md127"))
        self.assertEqual(self.held(), {"md126": ["sdc1", "sdd1"], "md127": ["sda1", "sdb1"]})

    def test_an_array_that_goes_away_meanwhile_is_no_error(self):
        with mock.patch.object(system, "inactive_arrays_holding", return_value=["/dev/md9"]):
            system.stop_unfinished_arrays(["/dev/sda1"], lambda _: True)
        self.assertEqual(self.calls, [])

    def test_an_array_without_members_is_not_one_of_ours(self):
        self.array("md127", "inactive")
        with mock.patch.object(system, "inactive_arrays_holding", return_value=["/dev/md127"]):
            system.stop_unfinished_arrays(["/dev/sda1"], lambda _: True)
        self.assertEqual(self.calls, [])


class LateDriveTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.labels, self.slept, self.arrives = Path(scratch.name), 0, {}
        for where, name, value in ((late, "LABELS", self.labels), (late.time, "sleep", self.sleep)):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.state = {"pool": "trtestboot", "mountpoint": "/m", "drives": [
            {"drive_id": "d0", "status": "online", "partitions": [{"part_num": 1}, {"part_num": 2}]},
            {"drive_id": "d1", "status": "online", "partitions": [{"part_num": 1}]},
            {"drive_id": "d2", "status": "failed", "partitions": [{"part_num": 1}]},
            {"drive_id": "d3", "status": "removed", "partitions": [{"part_num": 1}]},
            {"drive_id": "d4", "status": "replaced", "partitions": [{"part_num": 1}]},
            {"drive_id": "d5", "status": "online", "partitions": []}]}

    def sleep(self, seconds):
        self.slept += seconds
        for label in [name for name, at in self.arrives.items() if at == self.slept]:
            (self.labels / label).touch()

    def wait(self, seconds):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as said:
            late.wait(self.state, seconds)
        return said.getvalue()

    def test_only_a_drive_in_service_is_waited_for(self):
        (self.labels / "trtestboot_d0_p2").touch()
        self.assertEqual(late.absent(self.state), ["d1"])
        (self.labels / "trtestboot_d1_p1").touch()
        self.assertEqual((late.absent(self.state), self.wait(30), self.slept), ([], "", 0))

    def test_a_label_of_another_pool_does_not_count(self):
        (self.labels / "other_d0_p1").touch()
        self.assertEqual(late.absent(self.state), ["d0", "d1"])

    def test_it_goes_on_as_soon_as_the_last_drive_is_there(self):
        self.arrives = {"trtestboot_d1_p1": 3, "trtestboot_d0_p1": 7}
        self.assertEqual((self.wait(30), self.slept), ("waiting up to 30 s for d0 and d1 to appear\n", 7))

    def test_it_gives_up_after_the_limit(self):
        self.arrives = {"trtestboot_d0_p1": 2}
        self.wait(30)
        self.assertEqual((self.slept, late.absent(self.state)), (30, ["d1"]))

    def test_without_a_limit_to_wait_nothing_is_said(self):
        self.assertEqual((self.wait(0), self.slept), ("", 0))

    def test_the_setting(self):
        for raw, expected in ((None, 30), ("0", 0), ("3600", 3600)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"TRANSCENDRAID_DISK_WAIT_SEC": raw} if raw else {}):
                if raw is None:
                    os.environ.pop("TRANSCENDRAID_DISK_WAIT_SEC", None)
                self.assertEqual(late.wait_seconds(), expected)
        for raw in ("", "-1", "3601", "1.5", "soon", "٣"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"TRANSCENDRAID_DISK_WAIT_SEC": raw}), \
                    self.assertRaisesRegex(TranscendSysError, "TRANSCENDRAID_DISK_WAIT_SEC must be a whole number from 0 to 3600"):
                late.wait_seconds()

    def test_assemble_waits_before_it_takes_the_lock_and_only_for_a_pool_that_is_not_mounted(self):
        for mounted, seconds, expected in ((False, 30, ["wait 30", "lock"]), (True, 30, ["lock"]), (False, 0, ["lock"])):
            order = []

            def lock(*_):
                order.append("lock")
                raise TranscendSysError("stop here")
            with self.subTest(mounted=mounted, seconds=seconds), mock.patch.object(ops, "pool_lock", side_effect=lock), \
                    mock.patch.object(ops, "load_state", return_value=self.state), mock.patch.object(ops, "_is_mounted", return_value=mounted), \
                    mock.patch.object(late, "wait", side_effect=lambda state, limit: order.append(f"wait {limit}")), \
                    self.assertRaisesRegex(TranscendSysError, "stop here"):
                ops.cmd_assemble(pool="trtestboot", mountpoint="/m", state_dir="/s", loop_only=True, disk_wait=seconds)
            self.assertEqual(order, expected)

    def test_the_command_line_waits_and_the_function_alone_does_not(self):
        with mock.patch.dict(os.environ, {"TRANSCENDRAID_DISK_WAIT_SEC": "45"}), mock.patch.object(cli, "cmd_assemble", return_value={}) as run, \
                mock.patch.object(cli, "start_pool_timers", return_value={}), mock.patch.object(cli, "_print_status"):
            for said, expected in (([], 45), (["--without-missing"], 0)):  # whoever says that the drive is gone need not wait for it
                cli.main(["assemble", "--pool", "trtestboot", "--mountpoint", "/m", *said])
                self.assertEqual(run.call_args.kwargs["disk_wait"], expected)
        with mock.patch.object(late, "wait") as wait, mock.patch.object(ops, "pool_lock", return_value=nullcontext()), \
                mock.patch.object(ops, "load_state", side_effect=TranscendSysError("no state")), self.assertRaisesRegex(TranscendSysError, "no state"):
            ops.cmd_assemble(pool="trtestboot", mountpoint="/m", state_dir="/s", loop_only=True)
        wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
