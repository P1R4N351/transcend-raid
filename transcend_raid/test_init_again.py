"""init under the name of an earlier pool while a disk of that pool is still attached.

No saved pool knows such a disk any more. Its partitions still have labels such as tank_d0_p1, and udev may have put them into arrays with
the names of the earlier pool's zones. A new pool with the same drive IDs would be refused by every later command, and mdadm creates nothing
under a name that another array has. An old array that is not assembled can take a name at the next start."""
import json
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock, patch

import transcend_drive_ids as drive_ids
import transcend_ops as ops
import transcend_quarantine as quarantine
import transcend_rebind as rebind
import transcend_rebuild_alias as rebuild_alias
from transcend_sys import TranscendSysError
from transcend_sys import md_dev_path as real_md_dev_path

POOL, MIB, FSID = "trtest_again", 1 << 20, "11111111-2222-3333-4444-555555555555"
NEW = {"/dev/loop10": 256 * MIB, "/dev/loop11": 512 * MIB, "/dev/loop12": 512 * MIB}


def rows(disk, *labels):
    """What lsblk shows of a disk whose partitions have these labels."""
    return [{"path": disk, "pkname": None, "type": "loop", "partlabel": None},
            *({"path": f"{disk}p{num}", "pkname": disk, "type": "part", "partlabel": label} for num, label in enumerate(labels, 1))]


def members(disk, *names, fstype="linux_raid_member"):
    """What lsblk shows of a disk whose slices are members of arrays with these names."""
    return [{"path": disk, "pkname": None, "fstype": None, "label": None},
            *({"path": f"{disk}p{num}", "pkname": disk, "fstype": fstype, "label": name} for num, name in enumerate(names, 1))]


class IdTests(TestCase):
    def test_an_id_on_a_label_of_this_pool_elsewhere_is_skipped(self):
        for labels, expected in (((), ["d0", "d1"]), (("tank_d0_p1", "tank_d0_p2"), ["d1", "d2"]), (("tank_d1_p7",), ["d0", "d2"]),
                                 (("tank_d0_p1", "tank_d1_p1", "tank_d3_p1"), ["d2", "d4"]), (("tank_d9_p1",), ["d0", "d1"]),
                                 (("tank2_d0_p1", "my_tank_d0_p1", "tank_d0", None), ["d0", "d1"])):
            with self.subTest(labels=labels):
                self.assertEqual(drive_ids.for_new_pool("tank", ["/dev/loop1", "/dev/loop2"], rows("/dev/loop9", *labels)), expected)

    def test_the_labels_on_the_given_disks_do_not_count(self):
        attached = rows("/dev/loop1", "tank_d0_p1") + rows("/dev/loop2", "tank_d1_p1") + rows("/dev/loop9", "tank_d2_p1")
        self.assertEqual(drive_ids.for_new_pool("tank", ["/dev/loop1", "/dev/loop2"], attached), ["d0", "d1"])
        self.assertEqual(drive_ids.for_new_pool("tank", ["/dev/loop1", "/dev/loop9"], attached), ["d0", "d2"])


class InitTests(TestCase):
    """Three new disks, two zones. The attached disks are what lsblk shows; /dev/md, mdadm's map and sysfs are in a directory."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.attached = Path(tmp.name), [row for disk in NEW for row in rows(disk)]
        for name in ("md", "sys"):
            (self.root / name).mkdir()
        self.superblocks = [row for disk in NEW for row in members(disk)]
        self.written, arrays = [], iter(f"/dev/md{number}" for number in range(100, 110))
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, name, fake in (
                (ops, "validate_target_device", {"side_effect": lambda dev, **_: (dev, NEW[dev], "SN-" + dev)}),
                (ops, "write_gpt_partitions", {"side_effect": self.partition}), (ops, "_shared_fsid", {"return_value": FSID}),
                (ops, "create_md_zone", {"side_effect": lambda *_a, **_k: next(arrays)}), (ops, "cmd_status", {"return_value": {}}),
                (ops, "md_dev_path", {"side_effect": self.name}), (ops, "run_cmd", {"return_value": Mock(returncode=0, stdout="", stderr="")}),
                (ops, "stop_unused_arrays", {}), (ops.old_arrays, "release", {}), (rebind, "_partition_inventory", {"side_effect": lambda: list(self.attached)}),
                (rebuild_alias, "MDADM_MAP", {"new": self.root / "map"}), (quarantine, "MD_SYSFS", {"new": self.root / "sys"})):
            setattr(self, name.strip("_"), stack.enter_context(patch.object(target, name, **fake)))
        stack.enter_context(patch.object(rebuild_alias, "run_cmd", self.lsblk))

    def lsblk(self, argv):
        self.assertEqual(argv, ["lsblk", "--json", "--list", "--paths", "--output", "PATH,PKNAME,FSTYPE,LABEL"])
        return Mock(stdout=json.dumps({"blockdevices": self.superblocks}))

    def name(self, pool, idx):
        return str(self.root / "md" / f"{pool}_z{idx}")

    def partition(self, disk, slices, *, label_prefix, seen, partuuids):
        self.assertEqual(seen, (NEW[disk], "SN-" + disk), "as it was checked")
        self.written.append(label_prefix)
        self.assertEqual(len(partuuids), len(slices))
        self.attached = [row for row in self.attached if disk not in (row["path"], row["pkname"])]
        self.attached += rows(disk, *(f"{label_prefix}_p{num}" for num in range(1, len(slices) + 1)))
        return [f"{disk}p{num}" for num in range(1, len(slices) + 1)]

    def init(self, force_wipe=False, pool=POOL):
        ops.cmd_init(pool=pool, mountpoint=str(self.root / "mnt"), devices=list(NEW), redundancy="sdr", min_zone_bytes=256 * MIB,
                     state_dir=str(self.root), loop_only=True, force_wipe=force_wipe)
        return json.loads(Path(ops.state_file_path(str(self.root), pool)).read_text())

    def array(self, md, idx, *slices, link=False, gone=False):
        """An array with the name of a zone: mdadm's map reserves it, and only an array that runs has the link."""
        if not gone:
            for entry in slices:
                (self.root / "sys" / md / "slaves" / entry).mkdir(parents=True)
        if link:
            os.symlink("/dev/" + md, self.name(POOL, idx))
        else:
            with open(self.root / "map", "a", encoding="utf-8") as table:
                table.write(f"{md} 1.2 11111111:22222222:33333333:44444444 {self.name(POOL, idx)}\n")

    def refused(self, message):
        with self.assertRaisesRegex(TranscendSysError, message):
            self.init()
        self.assertEqual(self.written, [], "no disk was partitioned")
        self.assertFalse(os.path.exists(ops.state_file_path(str(self.root), POOL)))

    def test_every_later_command_finds_the_new_drives_beside_a_disk_of_the_earlier_pool(self):
        self.attached += rows("/dev/loop20", f"{POOL}_d0_p1", f"{POOL}_d0_p2") + rows("/dev/loop21", f"{POOL}_d2_p1")
        state = self.init()
        self.assertEqual(self.written, [f"{POOL}_d1", f"{POOL}_d3", f"{POOL}_d4"])
        self.assertEqual({d["drive_id"]: d["path"] for d in state["drives"]}, dict(zip(("d1", "d3", "d4"), NEW)))
        self.assertEqual([[m["drive_id"] for m in z["members"]] for z in state["zones"]], [["d1", "d3", "d4"], ["d3", "d4"]])
        before = json.dumps(state)
        rebind.refresh_device_paths(state, True)
        self.assertEqual(json.dumps(state), before)

    def test_a_name_that_partitions_and_arrays_cannot_hold_is_refused_before_anything_is_written(self):
        longest = "trtest_".ljust(24, "n")
        with self.assertRaisesRegex(TranscendSysError, "the name trtest_n{18} is too long: with more than 24 characters"):
            self.init(pool=longest + "n")
        self.assertEqual(self.written, [], "no disk was partitioned")
        self.assertEqual(self.init(pool=longest)["pool"], longest)
        self.assertEqual(self.written, [f"{longest}_d{n}" for n in range(3)])
        self.assertLessEqual(len(f"{longest}_d99999_p{ops.MAX_PARTITIONS}"), 36, "the label of a partition in a GPT")
        self.assertLessEqual(len(os.path.basename(real_md_dev_path(longest, 99999))), 31, "what mdadm keeps of an array's name")

    def test_without_such_a_disk_the_drives_are_numbered_from_zero(self):
        self.attached += rows("/dev/loop20", "trtest_other_d0_p1")
        state = self.init()
        self.assertEqual(([d["drive_id"] for d in state["drives"]], state["next_drive_num"]), (["d0", "d1", "d2"], 3))

    def test_an_id_that_was_skipped_is_not_given_out_when_the_old_disk_is_away(self):
        old = rows("/dev/loop20", f"{POOL}_d0_p1")
        self.attached += old
        state = self.init()
        self.assertEqual(state["next_drive_num"], 4)
        self.assertEqual(drive_ids.allocate(state, [row for row in self.attached if row not in old]), "d4")

    def test_the_labels_that_the_given_disks_still_have_do_not_count(self):
        self.attached = [row for disk, did in zip(NEW, ("d2", "d0", "d1")) for row in rows(disk, f"{POOL}_{did}_p1")]
        self.assertEqual([d["drive_id"] for d in self.init(force_wipe=True)["drives"]], ["d0", "d1", "d2"])

    def test_a_name_that_another_array_has_is_refused_before_anything_is_written(self):
        for link in (False, True):
            for idx in (0, 1):
                with self.subTest(runs=link, zone=idx):
                    self.setUp()
                    self.array("md126", idx, "loop20p2", "loop20p1", link=link)
                    self.refused(rf"{POOL}_z{idx} is already the name of another array \(/dev/loop20p1, /dev/loop20p2, /dev/md126\)\. Nothing was written")

    def test_a_name_in_a_superblock_on_another_disk_is_refused_too(self):
        for prefix in ("any:", "tnbtest:", ""):
            for idx in (0, 1):
                with self.subTest(host=prefix, zone=idx):
                    self.setUp()
                    self.superblocks += members("/dev/loop20", f"{prefix}{POOL}_z7", f"{prefix}{POOL}_z{idx}") + members("/dev/loop21", f"{prefix}{POOL}_z{idx}")
                    self.refused(rf"{POOL}_z{idx} is already the name of another array \(/dev/loop20p2, /dev/loop21p1\)\. Nothing was written")

    def test_a_member_that_is_a_whole_disk_is_found(self):
        self.superblocks.append({"path": "/dev/loop20", "pkname": None, "fstype": "linux_raid_member", "label": f"any:{POOL}_z0"})
        self.refused(rf"another array \(/dev/loop20\)")

    def test_the_superblocks_on_the_given_disks_do_not_count(self):
        self.superblocks = [row for disk in NEW for row in members(disk, f"any:{POOL}_z0", f"any:{POOL}_z1")]
        self.superblocks[0] = {"path": "/dev/loop10", "pkname": None, "fstype": "linux_raid_member", "label": f"any:{POOL}_z0"}
        self.assertEqual(len(self.init(force_wipe=True)["zones"]), 2)

    def test_other_names_and_other_labels_elsewhere_do_not_count(self):
        self.superblocks += members("/dev/loop20", f"any:{POOL}_z2", f"any:x{POOL}_z0", "any:data", f"{POOL}_z0:data", None)
        self.superblocks += members("/dev/loop21", f"{POOL}_z0", fstype="ext4")
        self.assertEqual(len(self.init()["zones"]), 2)

    def test_a_name_that_no_zone_of_the_new_pool_gets_does_not_matter(self):
        self.array("md126", 2, "loop20p1")
        self.assertEqual(len(self.init()["zones"]), 2)

    def test_the_name_of_an_array_that_is_gone_is_free(self):
        self.array("md126", 0, gone=True)
        self.array("md127", 1, gone=True, link=True)
        self.assertEqual(len(self.init()["zones"]), 2)

    def test_the_arrays_on_the_given_disks_are_stopped_before_their_names_are_checked(self):
        self.array("md126", 0, "loop10p1")

        def stop(devices, *, loop_only, state_dir):
            self.assertEqual((devices, loop_only, state_dir), (list(NEW), True, str(self.root)))
            (self.root / "map").unlink()
        self.release.side_effect = stop
        self.assertEqual(len(self.init(force_wipe=True)["zones"]), 2)
        self.release.assert_called_once()

    def test_the_new_filesystem_is_mounted_by_its_uuid_because_an_old_one_can_have_the_same_label(self):
        self.init()
        mounts = [call.args[0] for call in self.run_cmd.call_args_list if call.args[0][0] == "mount"]
        self.assertEqual(mounts, [["mount", "UUID=" + FSID, str(self.root / "mnt")]])

    def test_a_failed_init_leaves_no_array_running(self):
        """No saved pool knows the arrays. The next init on these disks would be refused as long as they run."""
        def fails(word):
            def run(argv, **_):
                if argv[0] == word:
                    raise TranscendSysError(f"{word} failed")
                return Mock(returncode=0, stdout="", stderr="")
            return run
        slices = [f"{disk}p{num}" for disk, count in zip(NEW, (1, 2, 2)) for num in range(1, count + 1)]
        for what in ("md", "mkfs.btrfs", "mount", "nothing"):
            with self.subTest(fails=what):
                self.setUp()
                self.run_cmd.side_effect = fails(what)
                if what == "md":
                    self.create_md_zone.side_effect = ["/dev/md100", TranscendSysError("md failed")]
                if what == "nothing":
                    self.assertEqual(len(self.init()["zones"]), 2)
                    self.stop_unused_arrays.assert_not_called()
                    continue
                with self.assertRaisesRegex(TranscendSysError, f"^{what} failed$"):
                    self.init()
                self.assertEqual([sorted(call.args[0]) for call in self.stop_unused_arrays.call_args_list], [slices])
                self.assertFalse(os.path.exists(ops.state_file_path(str(self.root), POOL)))

    def test_no_array_is_built_on_a_disk_that_has_got_the_name_of_another_one(self):
        """That can happen while the tables of the other disks are written, or while md builds the zones before."""
        def swap(disk):
            self.attached = [row for row in self.attached if disk not in (row["path"], row["pkname"])] + rows(disk, "other_d7_p1", "other_d7_p2")
        for built in (0, 1):
            for disk in list(NEW)[built:]:  # the first disk has no slice in the last zone
                with self.subTest(built=built, disk=disk):
                    self.setUp()
                    if built:
                        self.create_md_zone.side_effect = lambda *_a, **_k: swap(disk) or "/dev/md100"  # pylint: disable=cell-var-from-loop
                    else:
                        self.write_gpt_partitions.side_effect = lambda *a, **k: (self.partition(*a, **k), swap(disk))[0]  # pylint: disable=cell-var-from-loop
                        if disk != list(NEW)[-1]:  # the last table is written after the exchange
                            self.write_gpt_partitions.side_effect = lambda *a, **k: (self.partition(*a, **k), swap(disk) if a[0] == list(NEW)[-1] else None)[0]  # pylint: disable=cell-var-from-loop
                    with self.assertRaisesRegex(TranscendSysError, f"^{disk}p1 is another partition now than when the command began: "):
                        self.init()
                    self.assertEqual(self.create_md_zone.call_count, built)
                    self.assertFalse(os.path.exists(ops.state_file_path(str(self.root), POOL)))

    def test_a_disk_is_given_once(self):
        with patch.dict(NEW, {"/dev/loop13": 256 * MIB}):
            self.validate_target_device.side_effect = lambda dev, **_: ("/dev/loop10" if dev == "/dev/loop13" else dev, NEW[dev], "SN")
            self.refused("duplicate target device: /dev/loop10")


class AmbiguousLabelTests(TestCase):
    """A disk of the earlier pool that is attached after the init can still have a label of the new pool."""
    DRIVES = [{"drive_id": "d0", "path": "/dev/loop10", "partitions": [{"part_num": 1}]}]

    def locate(self, attached):
        with patch.object(rebind, "_partition_inventory", return_value=attached):
            return rebind._locate_partitions({"pool": POOL, "drives": self.DRIVES}, True)

    def test_the_refusal_names_both_partitions(self):
        own, old = rows("/dev/loop10", f"{POOL}_d0_p1"), rows("/dev/loop20", f"{POOL}_d0_p1")
        self.assertEqual(self.locate(own), {("d0", 1): ("/dev/loop10", "/dev/loop10p1")})
        with self.assertRaisesRegex(TranscendSysError, rf"/dev/loop10p1 and /dev/loop20p1 have the same label {POOL}_d0_p1; detach the disk"):
            self.locate(own + old)

    def test_a_label_on_a_partition_with_another_number_is_refused(self):
        with self.assertRaisesRegex(TranscendSysError, "/dev/loop10p2 has the label of partition 1"):
            self.locate(rows("/dev/loop10", None, f"{POOL}_d0_p1"))


if __name__ == "__main__":
    main()
