"""Exercise the published rescue commands without device privileges."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

from e2e_loopback_transcendraid import BARE_RECOVERY


OPENING = "sh -eu -s -- tank /mnt/recovery <<'RECOVER'"
RAW = (Path(__file__).parent.parent / "README.md").read_text()
PUBLISHED = RAW.split(OPENING, 1)[1].split("\nRECOVER\n", 1)[0].lstrip("\n") + "\n"
FIRST = "12345678:11111111:00000000:aaaaaaaa"
SECOND = "87654321:22222222:00000000:bbbbbbbb"
OWN = f"ARRAY /dev/md/alpha_z0 metadata=1.2 UUID={FIRST} name=rescue:alpha_z0"
OTHER = f"ARRAY /dev/md/alpha2_z0 metadata=1.2 UUID={SECOND} name=rescue:alpha2_z0"
ZONE1 = f"ARRAY /dev/md/127 metadata=1.2 UUID={SECOND} name=alpha_z1"

STUB = r"""#!/bin/sh
set -eu
cmd=${0##*/}
echo "$cmd $*" >> "$LOG"
case "$cmd:$1" in
    mdadm:--examine) cat "$INVENTORY"; [ "$SCENARIO" != examine ];;
    mdadm:--assemble)
        for arg do
            case "$arg" in --config=*) cat "${arg#--config=}" > "$LOG.config";; esac
        done
        [ "$SCENARIO" != assemble ];;
    blkid:-p)
        case "$3" in
            TYPE) echo btrfs;; LABEL) echo alpha;;
            UUID) if [ "$SCENARIO:$6" = mismatch:/dev/md/alpha_z1 ]; then echo fs2; else echo fs1; fi;;
            *) exit 2;;
        esac;;
    udevadm:settle) [ "$SCENARIO" != settle ];;
    btrfs:device)
        case "$2" in
            scan) [ "$SCENARIO" != scan ];;
            ready)
                if [ "$SCENARIO" = late ] && [ ! -e "$LOG.late" ]; then : > "$LOG.late"; exit 1; fi
                [ "$SCENARIO" != missing ];;
            *) exit 2;;
        esac;;
    mount:-t)
        if [ "$SCENARIO" = late_mount ] && [ ! -e "$LOG.retry" ]; then : > "$LOG.retry"; exit 1; fi
        [ "$SCENARIO" != mount ];;
    sleep:1) exit 0;;
    *) exit 2;;
esac
"""


class BareRecoveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for cmd in ("sh", "awk", "cat", "rm", "mkdir", "rmdir", "mktemp"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        stub = self.bin / "stub"
        stub.write_text(STUB)
        stub.chmod(0o755)
        for cmd in ("mdadm", "btrfs", "blkid", "udevadm", "mount", "sleep"):
            (self.bin / cmd).symlink_to(stub)

    def run_recipe(self, inventory, scenario="ok"):
        log = self.root / "commands"
        inventory_file = self.root / "inventory"
        inventory_file.write_text("\n".join(inventory) + "\n")
        command = OPENING.replace("tank /mnt/recovery", 'alpha "$DEST"')
        command += "\n" + PUBLISHED + "RECOVER\n"
        env = dict(os.environ, PATH=str(self.bin), TMPDIR=str(self.root), LOG=str(log),
                   INVENTORY=str(inventory_file), SCENARIO=scenario, DEST=str(self.root / "mounted pool"))
        result = subprocess.run(["/bin/sh", "-c", command], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(list(self.root.glob("transcend-recover.*")), [])
        return result, log.read_text().splitlines()

    def test_phase_g_executes_published_body(self):
        self.assertEqual(PUBLISHED, BARE_RECOVERY)

    def test_empty_or_foreign_only_cannot_assemble(self):
        for inventory in ([], [OTHER]):
            with self.subTest(inventory=inventory):
                result, commands = self.run_recipe(inventory)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(all(c.startswith("mdadm --examine") for c in commands))

    def test_ambiguous_or_bad_uuid_stops_before_assembly(self):
        for bad in (OWN.replace(FIRST, SECOND), OWN.replace(FIRST, "incomplete"), OWN.replace("rescue:alpha", "rescue:beta")):
            with self.subTest(line=bad):
                result, commands = self.run_recipe([OWN, bad])
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(all(c.startswith("mdadm --examine") for c in commands))

    def test_exact_zones_selected_and_only_those_registered(self):
        result, commands = self.run_recipe([OWN, OTHER, ZONE1])
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [f"ARRAY /dev/md/alpha_z0 UUID={FIRST}", f"ARRAY /dev/md/alpha_z1 UUID={SECOND}"]
        self.assertEqual((self.root / "commands.config").read_text().splitlines(), expected)
        self.assertTrue(next(c for c in commands if c.startswith("mdadm --assemble")).endswith("--run /dev/md/alpha_z0 /dev/md/alpha_z1"))
        self.assertIn("btrfs device scan /dev/md/alpha_z0 /dev/md/alpha_z1", commands)
        self.assertIn("btrfs device ready /dev/md/alpha_z0", commands)
        self.assertTrue(any(c.startswith("mount -t btrfs /dev/md/alpha_z0 ") for c in commands))

    def test_command_failures_stop_before_next_step(self):
        for scenario, forbidden in (("examine", "mdadm --assemble"), ("assemble", "udevadm"),
                                    ("settle", "blkid"), ("mismatch", "btrfs"), ("scan", "mount")):
            with self.subTest(scenario=scenario):
                result, commands = self.run_recipe([OWN, ZONE1], scenario)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(c.startswith(forbidden) for c in commands))
                (self.root / "commands").unlink()

    def test_late_registration_and_permanent_failure_are_bounded(self):
        for scenario, success, mounts in (("late", True, 1), ("late_mount", True, 2), ("missing", False, 0), ("mount", False, 2)):
            with self.subTest(scenario=scenario):
                result, commands = self.run_recipe([OWN], scenario)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual(commands.count("btrfs device scan /dev/md/alpha_z0"), 2)
                self.assertEqual(commands.count("sleep 1"), 1)
                self.assertEqual(sum(c.startswith("mount ") for c in commands), mounts)
                (self.root / "commands").unlink()


if __name__ == "__main__":
    unittest.main()
