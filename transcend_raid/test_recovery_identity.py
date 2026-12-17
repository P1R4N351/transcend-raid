"""Exercise saved-state recovery across a Linux device-name change."""
import subprocess
import unittest
from unittest.mock import patch

from transcend_ops import _resolve_zone_parts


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
            self.assertEqual(argv[:3], ["mdadm", "--examine", "--export"])
            rc, output = probes[argv[3]]
            return subprocess.CompletedProcess(argv, rc, stdout=output)

        with patch("transcend_ops.partlabel_path", return_value=None), \
             patch("transcend_ops.os.path.exists", return_value=True), \
             patch("transcend_ops.run_cmd", side_effect=examine):
            self.assertEqual(_resolve_zone_parts("alpha", zone), ["/dev/loop12p1"])

    def test_expected_gpt_label_follows_the_drive_to_its_new_path(self):
        member = {"drive_id": "d3", "part_num": 2, "part_path": "/dev/loop7p2"}
        zone = {"zone_idx": 0, "members": [member]}
        with patch("transcend_ops.partlabel_path", return_value="/dev/loop9p2") as label, \
             patch("transcend_ops.os.path.exists", return_value=True), \
             patch("transcend_ops.run_cmd") as command:
            self.assertEqual(_resolve_zone_parts("alpha", zone), ["/dev/loop9p2"])
            self.assertEqual(member["part_path"], "/dev/loop9p2")
            label.assert_called_once_with("alpha_d3_p2")
            command.assert_not_called()
