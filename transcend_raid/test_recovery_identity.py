"""Exercise saved-state recovery across a Linux device-name change."""
import subprocess
import unittest
from unittest.mock import patch

import transcend_assemble as assemble
from transcend_ops import _resolve_zone_parts
from transcend_sys import TranscendSysError, same_name

LONG = "p" * 28  # a pool of an earlier version: the name of its zone 10 has 32 characters, and mdadm keeps 31 of them


class SavedMemberIdentityTest(unittest.TestCase):
    def test_recycled_paths_require_positive_zone_identity(self):
        probes = {
            "/dev/loop10p1": (0, "MD_NAME=host:alpha2_z0\n"),
            "/dev/loop11p1": (1, "MD_NAME=host:alpha_z0\n"),
            "/dev/loop12p1": (0, "MD_UUID=abcd\nMD_NAME=host:alpha_z0\n"),
            "/dev/loop13p1": (0, "MD_NAME=alpha_z1\n"),
            "/dev/loop14p1": (0, "MD_UUID=abcd\n"),
        }
        zone = {"zone_idx": 0, "members": [
            {"drive_id": f"d{i}", "part_num": 1, "part_path": path}
            for i, path in enumerate(probes)
        ]}

        def examine(argv, *, check):
            self.assertFalse(check)
            if argv[0] == "lsblk":
                return subprocess.CompletedProcess(argv, 0, stdout="\n")
            self.assertEqual(argv[:3], ["mdadm", "--examine", "--export"])
            rc, output = probes[argv[3]]
            return subprocess.CompletedProcess(argv, rc, stdout=output)

        with patch("transcend_ops.partlabel_path", return_value=None), \
             patch("transcend_ops.os.path.exists", return_value=True), \
             patch("transcend_ops.run_cmd", side_effect=examine):
            self.assertEqual(_resolve_zone_parts({"pool": "alpha", "drives": []}, zone), ["/dev/loop12p1"])

    def test_a_zone_with_a_name_that_mdadm_has_cut_finds_its_slices(self):
        shown = {"/dev/loop10p1": f"{LONG}_z1", "/dev/loop11p1": f"{LONG}_z10", "/dev/loop12p1": f"{LONG}_z2", "/dev/loop13p1": f"{LONG}_z"}
        zone = {"zone_idx": 10, "members": [{"drive_id": f"d{i}", "part_num": 11, "part_path": path} for i, path in enumerate(shown)]}

        def answer(argv, *, check):
            self.assertFalse(check)
            return subprocess.CompletedProcess(argv, 0, stdout="\n" if argv[0] == "lsblk" else f"MD_NAME={shown[argv[3]]}\n")

        with patch("transcend_ops.partlabel_path", return_value=None), patch("transcend_ops.os.path.exists", return_value=True), \
             patch("transcend_ops.run_cmd", side_effect=answer):
            self.assertEqual(_resolve_zone_parts({"pool": LONG, "drives": []}, zone), ["/dev/loop10p1", "/dev/loop11p1"])

    def test_assemble_knows_an_array_by_a_name_that_mdadm_has_cut(self):
        for shown, known in ((f"{LONG}_z1", True), (f"{LONG}_z10", True), (f"{LONG}_z2", False)):
            with self.subTest(shown), patch.object(assemble, "run_cmd", return_value=subprocess.CompletedProcess([], 0, stdout=f"MD_NAME={shown}\nMD_UUID=u\n")):
                if known:
                    self.assertEqual(assemble._md_identity("--examine", "/dev/loop10p1", f"{LONG}_z10"), "u")
                    continue
                with self.assertRaisesRegex(TranscendSysError, "wrong or missing md identity"):
                    assemble._md_identity("--examine", "/dev/loop10p1", f"{LONG}_z10")

    def test_only_a_name_that_is_too_long_may_be_cut(self):
        for shown, name, same in (("tank_z1", "tank_z1", True), ("any:tank_z1", "tank_z1", True), ("tank_z1", "tank_z10", False), ("tank_z10", "tank_z1", False),
                                  (f"{LONG}_z1", f"{LONG}_z10", True), (f"{LONG}_z10", f"{LONG}_z10", True), (f"{LONG}_z10", f"{LONG}_z1", False),
                                  (f"{LONG}_z", f"{LONG}_z10", False), ("", "tank_z1", False)):
            with self.subTest(shown=shown, name=name):
                self.assertIs(same_name(shown, name), same)

    def test_expected_gpt_label_follows_the_drive_to_its_new_path(self):
        member = {"drive_id": "d3", "part_num": 2, "part_path": "/dev/loop7p2"}
        zone = {"zone_idx": 0, "members": [member]}
        with patch("transcend_ops.partlabel_path", return_value="/dev/loop9p2") as label, \
             patch("transcend_ops.os.path.exists", return_value=True), \
             patch("transcend_ops.run_cmd") as command:
            self.assertEqual(_resolve_zone_parts({"pool": "alpha", "drives": []}, zone), ["/dev/loop9p2"])
            self.assertEqual(member["part_path"], "/dev/loop9p2")
            label.assert_called_once_with("alpha_d3_p2", None)
            command.assert_not_called()
