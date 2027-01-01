"""A new array is found through its members and its UUID, not through the /dev/md name udev makes."""
import os
import stat
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID

import transcend_sys as tsys
from transcend_sys import TranscendSysError

MEMBERS = ("loop10p1", "loop11p1", "loop12p1")
PARTS = [f"/dev/{name}" for name in MEMBERS]
GIVEN_UUID = "0123abcd:4567ef01:23456789:abcdef01"
REAL_SYMLINK = os.symlink  # udev's own link creation in these tests, unaffected by patching os.symlink


def made_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


class Kernel:
    """A fake sysfs tree, device numbers and mdadm, with a clock that sleeps instantly."""

    def __init__(self, root: Path):
        self.root, self.nodes, self.commands = root, {}, []
        self.now, self.sleeps, self.at_sleep = 0.0, 0, {}
        self.created_uuid, self.detail_uuid, self.detail_stdout = None, None, None
        self.detail_failures, self.failed_detail_names_the_uuid, self.details = 0, False, 0
        self.on_create = self.array
        self.md_path = str(root / "dev" / "md" / "trtest_z4")

    def array(self, md="md127", holders=None, slaves=MEMBERS, rdev=(9, 127), sync="idle"):
        for name in MEMBERS:
            (made_dir(self.root / "class" / name / "holders") / (holders or {}).get(name, md)).touch()
        disk = made_dir(self.root / "block" / md)
        for name in slaves:
            (made_dir(disk / "slaves") / name).touch()
        (disk / "dev").write_text(f"{rdev[0]}:{rdev[1]}\n")
        (made_dir(disk / "md") / "sync_action").write_text(sync + "\n")
        for name, value in (("reshape_position", "none"), ("resync_start", "none"), ("degraded", "0")):
            (disk / "md" / name).write_text(value + "\n")
        (disk / "md" / "array_state").write_text("clean\n")
        for name in slaves:
            member = made_dir(disk / "md" / f"dev-{name}")
            (member / "state").write_text("in_sync\n")
            (member / "slot").write_text("0\n")
            (made_dir(member / "block") / "dev").touch()
        self.nodes["/dev/" + md] = os.makedev(*rdev)

    def detail(self):
        self.details += 1
        if self.detail_failures:
            self.detail_failures -= 1
            told = f"MD_UUID={self.created_uuid}\n" if self.failed_detail_names_the_uuid else ""
            return SimpleNamespace(returncode=1, stdout=told, stderr="not ready")
        uuid = self.detail_uuid or self.created_uuid
        stdout = f"MD_LEVEL=raid5\nMD_UUID={uuid}\n" if self.detail_stdout is None else self.detail_stdout
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def run(self, argv, check=True, **_kwargs):
        self.commands.append(list(argv))
        if argv[:2] == ["mdadm", "--create"]:
            self.created_uuid = next(a.split("=", 1)[1] for a in argv if a.startswith("--uuid="))
            self.on_create()
        if argv[:3] == ["mdadm", "--detail", "--export"]:
            return self.detail()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def block_rdev(self, path):
        """os.stat's device number. A link at the zone's name is followed; a file there stands for a device node when
        nodes lists it, and is otherwise not a block device."""
        if path == self.md_path and os.path.islink(path):
            path = os.readlink(path)
        if path in self.nodes:
            return self.nodes[path]
        if path == self.md_path:
            return None
        raise FileNotFoundError(2, "No such file or directory", path)

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps += 1
        hook = self.at_sleep.pop(self.sleeps, None)
        if hook:
            hook()

    def patches(self, stack):
        for name, value in (("CLASS_SYSFS", self.root / "class"), ("MD_SYSFS", self.root / "block"),
                            ("run_cmd", self.run), ("_block_rdev", self.block_rdev),
                            ("operation_timeout_seconds", lambda: 3600)):
            stack.enter_context(mock.patch.object(tsys, name, value))
        stack.enter_context(mock.patch.object(tsys.time, "sleep", self.sleep))
        stack.enter_context(mock.patch.object(tsys.time, "monotonic", lambda: self.now))


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="test48-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.k = Kernel(self.tmp)

    def create(self, parts=PARTS, level="raid5", **kwargs):
        with ExitStack() as stack:
            self.k.patches(stack)
            return tsys.create_md_zone(self.k.md_path, level, parts, **kwargs)

    def udev_link(self, target="/dev/md127"):
        made_dir(Path(self.k.md_path).parent)
        REAL_SYMLINK(target, self.k.md_path)

    def create_command(self):
        [create] = [c for c in self.k.commands if c[:2] == ["mdadm", "--create"]]
        return create


class CreateTests(Fixture):
    def test_the_array_is_found_through_its_members_when_udev_never_makes_the_name(self):
        self.assertEqual(self.create(), "/dev/md127")
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md127", "the tool made the missing name")
        create = self.create_command()
        self.assertRegex(create[create.index("--homehost=any") + 1], r"^--uuid=[0-9a-f]{8}(:[0-9a-f]{8}){3}$")

    def test_a_name_udev_makes_late_is_used_as_it_is(self):
        self.k.at_sleep[5] = self.udev_link
        with mock.patch.object(tsys.os, "symlink") as made:
            self.assertEqual(self.create(), "/dev/md127")
        made.assert_not_called()

    def test_holders_that_appear_late_are_waited_for(self):
        self.k.on_create = lambda: None
        self.k.at_sleep[3] = self.k.array
        self.assertEqual(self.create(), "/dev/md127")

    def test_a_kernel_node_that_appears_late_is_waited_for_within_the_bound(self):
        self.k.on_create = lambda: (self.k.array(), self.k.nodes.pop("/dev/md127"))
        self.k.at_sleep[3] = lambda: self.k.nodes.update({"/dev/md127": os.makedev(9, 127)})
        self.assertEqual(self.create(), "/dev/md127")
        self.setUp()
        self.k.on_create = lambda: (self.k.array(), self.k.nodes.pop("/dev/md127"))
        with self.assertRaisesRegex(TranscendSysError, r"did not appear within 10s \(40 looks\): .*/dev/md127"):
            self.create()

    def test_members_split_between_arrays_or_an_extra_slave_are_never_taken(self):
        for change in ({"holders": {"loop12p1": "md126"}}, {"slaves": MEMBERS + ("loop13p1",)}):
            with self.subTest(change=change):
                self.setUp()
                self.k.on_create = lambda change=change: self.k.array(**change)
                with self.assertRaisesRegex(TranscendSysError, "did not appear within 10s"):
                    self.create()
                self.assertFalse(os.path.lexists(self.k.md_path), "no name was made")

    def test_a_member_with_a_second_holder_is_never_taken(self):
        def second_holder():
            self.k.array()
            (self.tmp / "class" / "loop10p1" / "holders" / "dm-0").touch()
        self.k.on_create = second_holder
        with self.assertRaisesRegex(TranscendSysError, "did not appear within 10s"):
            self.create()

    def test_a_holder_that_is_not_an_md_array_is_never_taken(self):
        self.k.on_create = lambda: self.k.array(md="dm-3", rdev=(253, 3))
        with self.assertRaisesRegex(TranscendSysError, "did not appear within 10s"):
            self.create()
        self.assertFalse(os.path.lexists(self.k.md_path), "no name was made")

    def test_an_array_with_another_uuid_or_another_device_number_is_refused(self):
        self.k.detail_uuid = "0" * 32
        with self.assertRaisesRegex(TranscendSysError, "carries MD UUID"):
            self.create()
        self.setUp()
        self.k.on_create = lambda: (self.k.array(), self.k.nodes.update({"/dev/md127": os.makedev(9, 1)}))
        with self.assertRaisesRegex(TranscendSysError, "is not the kernel's md127"):
            self.create()

    def test_creation_returns_only_once_the_new_array_is_idle(self):
        self.udev_link()
        sync = self.tmp / "block" / "md127" / "md" / "sync_action"
        self.k.on_create = lambda: self.k.array(sync="resync")
        self.k.at_sleep[2] = lambda: sync.write_text("idle\n")
        self.assertEqual(self.create(), "/dev/md127")
        self.assertEqual(self.k.sleeps, 2, "two polls of a resyncing array, then idle")


    def test_a_disk_that_takes_no_write_is_told_with_what_to_do(self):
        """mdadm names the partition. Every other error of mdadm is passed on as it is."""
        for said, more in (("mdadm: Failed to write metadata to /dev/c1", "[.] A disk may have failed: .* unplug that drive first[.] Do not unplug it if .*: copy the files "), ("mdadm: Array name /dev/md/x is in use already.", "$")):
            self.k.on_create = mock.Mock(side_effect=tsys.TranscendSysError("command failed (rc=1): mdadm --create /dev/md/x\nstderr: " + said))
            with self.subTest(said), self.assertRaisesRegex(tsys.TranscendSysError, "(?s)^command failed .*" + said.replace(".", "[.]") + more):
                self.create()


class DetailTests(Fixture):
    """What mdadm --detail --export says about the array that holds the members."""

    def test_mdadm_detail_that_is_not_ready_yet_is_retried(self):
        self.k.detail_failures = 3
        self.assertEqual(self.create(), "/dev/md127")
        self.assertEqual(self.k.details, 4)

    def test_output_of_a_failed_detail_is_never_taken_as_identity(self):
        self.k.detail_failures, self.k.failed_detail_names_the_uuid = 2, True
        self.assertEqual(self.create(), "/dev/md127")
        self.assertEqual(self.k.details, 3, "both failed replies named the right UUID and were not believed")

    def test_a_reply_without_exactly_one_uuid_is_refused(self):
        for stdout in ("MD_LEVEL=raid5\n", f"MD_UUID={GIVEN_UUID}\nMD_UUID={GIVEN_UUID}\n"):
            with self.subTest(stdout=stdout):
                self.setUp()
                self.k.detail_stdout = stdout
                with self.assertRaisesRegex(TranscendSysError, "no single MD UUID"):
                    self.create(md_uuid=GIVEN_UUID)

    def test_a_malformed_uuid_in_a_reply_is_refused(self):
        self.k.detail_stdout = "MD_LEVEL=raid5\nMD_UUID=1234\n"
        with self.assertRaisesRegex(TranscendSysError, "invalid MD UUID '1234'"):
            self.create()


class UuidTests(Fixture):
    """The UUID every new array is created with, and the members it is created on."""

    def test_a_given_uuid_is_passed_and_checked(self):
        self.assertEqual(self.create(md_uuid=GIVEN_UUID), "/dev/md127")
        self.assertIn(f"--uuid={GIVEN_UUID}", self.create_command())

    def test_spellings_of_one_uuid_match_and_a_malformed_one_is_refused_before_any_command(self):
        self.k.detail_uuid = GIVEN_UUID
        self.assertEqual(self.create(md_uuid="0123ABCD-4567EF01-23456789-ABCDEF01"), "/dev/md127")
        self.setUp()
        with self.assertRaisesRegex(TranscendSysError, "invalid MD UUID"):
            self.create(md_uuid="0123abcd:4567ef01")
        self.assertEqual(self.k.commands, [])

    def test_each_creation_gets_its_own_new_uuid(self):
        used = []
        with mock.patch.object(tsys, "uuid4", side_effect=[UUID(int=1), UUID(int=2)]):
            for _ in range(2):
                self.setUp()
                self.create()
                used.append(self.k.created_uuid)
        self.assertEqual(used, ["00000000:00000000:00000000:00000001", "00000000:00000000:00000000:00000002"])

    def test_duplicate_members_are_refused_before_any_command(self):
        with self.assertRaisesRegex(TranscendSysError, "duplicate md members"):
            self.create(parts=PARTS[:2] + PARTS[:1])
        self.assertEqual(self.k.commands, [])

    def test_two_names_for_one_partition_are_refused_before_any_command(self):
        target = self.tmp / "loop10p1"
        target.touch()
        aliases = [self.tmp / "by-partuuid-a", self.tmp / "by-partlabel-a"]
        for alias in aliases:
            REAL_SYMLINK(str(target), str(alias))
        with self.assertRaisesRegex(TranscendSysError, "duplicate md members"):
            self.create(parts=[str(alias) for alias in aliases] + PARTS[2:])
        self.assertEqual(self.k.commands, [])

    def test_the_create_command_for_each_level_with_and_without_a_bitmap(self):
        for level, chunk in (("raid1", []), ("raid5", ["--chunk=512"]), ("raid6", ["--chunk=512"])):
            for bitmap in (True, False):
                with self.subTest(level=level, bitmap=bitmap):
                    self.setUp()
                    self.create(level=level, use_bitmap=bitmap, md_uuid=GIVEN_UUID)
                    self.assertEqual(self.create_command(), [
                        "mdadm", "--create", self.k.md_path, "--run", "--quiet", f"--level={level[-1]}",
                        "--raid-devices=3", "--metadata=1.2", "--homehost=any", f"--uuid={GIVEN_UUID}", *chunk,
                        *(["--bitmap=internal"] if bitmap else []), *PARTS])


class NameTests(Fixture):
    """What /dev/md/<name> already is when the array has been found."""

    def test_a_name_for_another_device_is_not_replaced(self):
        self.k.nodes["/dev/md126"] = os.makedev(9, 126)
        self.udev_link("/dev/md126")
        with self.assertRaisesRegex(TranscendSysError, "exists and is not a link to /dev/md127"):
            self.create()
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md126")

    def test_a_file_at_the_name_is_not_replaced(self):
        made_dir(Path(self.k.md_path).parent)
        Path(self.k.md_path).write_text("not a link\n")
        with self.assertRaisesRegex(TranscendSysError, "exists and is not a link to /dev/md127"):
            self.create()
        self.assertEqual(Path(self.k.md_path).read_text(), "not a link\n")

    def test_a_device_node_of_the_array_at_the_name_is_not_taken_for_its_link(self):
        """The tool finds a zone's kernel device by resolving its name, so only a link is a name."""
        made_dir(Path(self.k.md_path).parent)
        Path(self.k.md_path).touch()
        self.k.nodes[self.k.md_path] = os.makedev(9, 127)
        with self.assertRaisesRegex(TranscendSysError, "exists and is not a link to /dev/md127"):
            self.create()
        self.assertFalse(os.path.islink(self.k.md_path))

    def test_a_dangling_name_is_not_replaced(self):
        self.udev_link("/dev/md99")
        with self.assertRaisesRegex(TranscendSysError, "dangling link"):
            self.create()
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md99")

    def test_a_dangling_name_udev_repairs_during_the_last_wait_is_used(self):
        self.udev_link("/dev/md99")

        def repair():
            os.unlink(self.k.md_path)
            self.udev_link()
        self.k.at_sleep[tsys.MD_LINK_POLLS] = repair
        with mock.patch.object(tsys.os, "symlink") as made:
            self.assertEqual(self.create(), "/dev/md127")
        made.assert_not_called()
        self.assertEqual(self.k.sleeps, tsys.MD_LINK_POLLS)

    def test_udev_making_the_name_while_the_tool_makes_it_is_accepted(self):
        def udev_first(target, path):
            REAL_SYMLINK(target, path)
            raise FileExistsError(17, "File exists", path)
        with mock.patch.object(tsys.os, "symlink", side_effect=udev_first):
            self.assertEqual(self.create(), "/dev/md127")
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md127")

    def test_a_link_replaced_by_a_foreign_one_right_after_the_tool_made_it_is_refused(self):
        self.k.nodes["/dev/md126"] = os.makedev(9, 126)

        def replaced(target, path):
            REAL_SYMLINK(target, path)
            os.unlink(path)
            REAL_SYMLINK("/dev/md126", path)
        with mock.patch.object(tsys.os, "symlink", side_effect=replaced):
            with self.assertRaisesRegex(TranscendSysError, "could not be bound to /dev/md127"):
                self.create()
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md126")

    def test_a_foreign_link_made_while_the_tool_makes_the_name_is_refused(self):
        self.k.nodes["/dev/md126"] = os.makedev(9, 126)

        def foreign_first(_target, path):
            REAL_SYMLINK("/dev/md126", path)
            raise FileExistsError(17, "File exists", path)
        with mock.patch.object(tsys.os, "symlink", side_effect=foreign_first):
            with self.assertRaisesRegex(TranscendSysError, "could not be bound to /dev/md127"):
                self.create()
        self.assertEqual(os.readlink(self.k.md_path), "/dev/md126")


class RealFilesTests(unittest.TestCase):
    """_block_rdev and _name_state on real files, without the fake kernel."""

    def test_what_a_name_is_on_real_files(self):
        with tempfile.TemporaryDirectory(prefix="test48-") as name:
            tmp = Path(name)
            (tmp / "file").write_text("x\n")
            REAL_SYMLINK(str(tmp / "file"), str(tmp / "to-file"))
            REAL_SYMLINK(str(tmp / "gone"), str(tmp / "dangling"))
            for path, expected in (("absent", "missing"), ("file", "conflict"), ("to-file", "conflict"),
                                   ("dangling", "stale")):
                with self.subTest(path=path):
                    self.assertEqual(tsys._name_state(str(tmp / path), "/dev/md127"), expected)

    def test_only_a_block_device_has_a_device_number(self):
        for mode, expected in ((stat.S_IFBLK | 0o660, os.makedev(9, 127)), (stat.S_IFCHR | 0o666, None),
                               (stat.S_IFREG | 0o644, None)):
            with self.subTest(mode=oct(mode)):
                info = SimpleNamespace(st_mode=mode, st_rdev=os.makedev(9, 127))
                with mock.patch.object(tsys.os, "stat", return_value=info):
                    self.assertEqual(tsys._block_rdev("/dev/md/trtest_z4"), expected)


class WaitTests(Fixture):
    """wait_md_idle on a kernel that has not made the array's md directory yet."""

    def wait(self, max_polls=None):
        with ExitStack() as stack:
            self.k.patches(stack)
            tsys.wait_md_idle("/dev/md127", max_polls)

    def test_a_missing_sysfs_node_is_waited_for_briefly(self):
        self.k.at_sleep[4] = self.k.array
        self.wait()
        self.assertLess(self.k.now, tsys.MD_SYSFS_GRACE_S)

    def test_a_node_still_missing_after_the_grace_fails_then_and_not_at_the_operation_timeout(self):
        with self.assertRaisesRegex(TranscendSysError, "cannot verify md127 recovery state"):
            self.wait()
        self.assertGreaterEqual(self.k.now, tsys.MD_SYSFS_GRACE_S)
        self.assertLess(self.k.now, tsys.MD_SYSFS_GRACE_S + 1)

    def test_the_grace_does_not_restart_when_the_node_comes_and_goes(self):
        self.k.at_sleep[2] = lambda: self.k.array(sync="recover")
        self.k.at_sleep[3] = lambda: (self.tmp / "block" / "md127" / "md" / "sync_action").unlink()
        with self.assertRaisesRegex(TranscendSysError, "cannot verify md127 recovery state"):
            self.wait()
        self.assertLess(self.k.now, tsys.MD_SYSFS_GRACE_S + 1)

    def test_another_read_error_fails_at_once(self):
        self.k.array()
        with mock.patch.object(tsys.Path, "read_text", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaisesRegex(TranscendSysError, "Permission denied"):
                self.wait()
        self.assertEqual(self.k.sleeps, 0)

    def test_an_idle_array_with_a_pending_reshape_is_not_finished(self):
        self.k.array()
        position = self.tmp / "block" / "md127" / "md" / "reshape_position"
        position.write_text("1024\n")
        with self.assertRaisesRegex(TranscendSysError, r"within 1s \(last state: idle with reshape_position=1024\)"):
            self.wait(max_polls=2)
        self.setUp()
        self.k.array()
        position = self.tmp / "block" / "md127" / "md" / "reshape_position"
        position.write_text("1024\n")
        self.k.at_sleep[2] = lambda: position.write_text("none\n")
        self.wait()
        self.assertEqual(self.k.sleeps, 2)

    def test_an_array_that_fails_in_the_middle_of_a_reshape_is_not_waited_for(self):
        """Both old drives drop out. md goes on with the reshape when the array is assembled again, and a command may wait for days. Until then md says that it
        reshapes the array, although it does nothing. An array that has failed without a reshape is no matter of this function."""
        for says in ("reshape", "idle", "frozen"):
            with self.subTest(says=says):
                self.setUp()
                self.k.array(sync="reshape")
                md = self.tmp / "block" / "md127" / "md"

                def put(**files):
                    for name, value in files.items():
                        (md / name).write_text(value + "\n")
                put(reshape_position="1024", level="raid5", raid_disks="3 (2)")
                self.k.at_sleep[2] = lambda: put(sync_action=says, array_state="broken")
                with self.assertRaisesRegex(TranscendSysError, "^/dev/md127 has failed: too many of its members have dropped out, .* Restart the machine with all drives attached"):
                    self.wait()
                self.assertEqual(self.k.sleeps, 2)
        put(sync_action="idle", reshape_position="none")
        self.wait()

    def test_a_short_wait_reads_a_node_that_appears_by_its_deadline(self):
        self.k.at_sleep[4] = self.k.array
        self.wait(max_polls=2)
        self.assertEqual(self.k.now, 1.0)

    def test_a_short_wait_on_a_missing_node_ends_at_its_deadline_and_not_before(self):
        with self.assertRaisesRegex(TranscendSysError, r"within 1s \(last state: .*sync_action is missing\)"):
            self.wait(max_polls=2)
        self.assertEqual(self.k.now, 1.0)


if __name__ == "__main__":
    unittest.main()
