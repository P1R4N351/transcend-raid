"""A returned drive's old array while an add, a replace or a zone split is pending.

Each of these steps empties a zone before it builds the zone anew. For a while the zone's slices still carry its old array,
which Btrfs has already let go. The lookup that gives a zone its name back runs first in assemble. It must not offer such an
array to the mount: the pending step's own code decides about the zone."""
import unittest
from unittest.mock import patch

import test_stale_zone_name as stale
import transcend_ops as ops
from transcend_sys import TranscendSysError


class PendingStepTests(unittest.TestCase):
    STEP = {"kind": "widen", "zone_idx": 4, "widen": {"phase": "decided", "path": "recreate", "new_id": "d9"}}
    PENDING = {"add": {"pending_add": {"kind": "add", "new_id": "d9", "done": [], "steps": [STEP]}},
               "replace": {"pending_replace": {"kind": "replace", "new_id": "d9", "old_id": "d5", "done": [], "steps": [STEP]}},
               "split": {"pending_relayout": {"zone_idx": 4, "phase": "planned", "done": [], "pieces": []}}}

    def setUp(self):
        case = stale.StaleZoneNameTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.f = case.f
        self.enterContext(patch.object(ops, "_active_md_members", side_effect=self.f.active))

    def looked_up(self):
        warnings = []
        return ops._locate_rebuilt_alias(self.f.state, self.f.zone, False, warnings), warnings

    def test_an_array_that_still_carries_the_pool_gets_its_name_back(self):
        for step, journal in self.PENDING.items():
            with self.subTest(step=step), patch.dict(self.f.state, journal):
                binding, warnings = self.looked_up()
                self.assertEqual((binding[0], binding[3], warnings), (self.f.device, True, []))

    def test_an_array_that_the_pending_step_has_emptied_is_not_offered_to_the_mount(self):
        for fields in ({}, {"TYPE": "btrfs", "LABEL": "other", "UUID": self.f.state["btrfs_uuid"]}):
            for step, journal in self.PENDING.items():
                with self.subTest(step=step, fields=fields), patch.dict(self.f.state, journal), \
                        patch.object(self.f, "filesystem", fields):
                    binding, warnings = self.looked_up()
                    self.assertIsNone(binding)
                    self.assertRegex(warnings[0], "^zone 4 name binding deferred: wrong filesystem on verified zone /dev/md122$")

    def test_a_resumed_widening_leaves_a_zone_alone_whose_name_is_reserved(self):
        # add and replace check every zone's name before they begin. An old drive can be plugged in before the retry.
        zone = {"zone_idx": 4, "md_path": "/dev/md/trtest_z4", "members": []}
        widen = lambda uncertain: ops._widen_recreate({}, zone, zone, "/mnt", {"phase": "decided", "path": "recreate"}, lambda: None, uncertain, "sdr")
        with patch.object(ops.rebuild_alias, "_mapped_name_holder", return_value=("/dev/md126", None)) as holder, \
                patch.object(ops, "_widen_evacuate", return_value=False) as evacuate:
            for uncertain in (False, True):
                with self.subTest(uncertain=uncertain), self.assertRaisesRegex(TranscendSysError, "reserves the name for /dev/md126"):
                    widen(uncertain)
            evacuate.assert_not_called()
            holder.return_value = (None, None)
            self.assertIsNone(widen(True))
            evacuate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
