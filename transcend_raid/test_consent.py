"""--without-missing accepts a loss. It counts only for what the attempt before has named.

A user was told that zone 0 lacks what d1 has, and accepted that. Before the next attempt d2 dropped out as well. The option meant yes to everything then, and
the pool started with a state that was days old. Nobody had been asked about that."""
import unittest
from unittest import mock

import transcend_dirty_start as dirty
import transcend_ops as ops
import transcend_service_record as service
from test_dirty_start import policy_of
from test_undone_start import AssembleCase, block
from transcend_sys import AmbiguousLabelError, DoubtfulDisksError, TranscendSysError


class AskingTests(unittest.TestCase):
    """state is the pool's state. saved is what was saved of it on the way."""

    def setUp(self):
        self.state, self.saved = {}, []

    def attempt(self, *questions, option=False, error=TranscendSysError, says="refused"):
        """One start that has these questions, each a zone and what is lost there. It goes on only when all of them are accepted: then it returns None."""
        self.saved.clear()
        policy = policy_of(option, self.state, lambda parts: self.saved.append(parts) or self.state.update(parts))
        try:
            with policy.asking():
                if all([policy.agreed(idx, what) for idx, what in questions]):
                    return None
                raise error(says)
        except error as caught:
            self.assertIs(type(caught), error)
            return str(caught)

    def test_a_refusal_saves_what_the_user_would_have_to_accept(self):
        self.assertEqual(self.attempt((0, "a is lost"), (2, "b is lost"), (0, "c is lost"), (0, "a is lost")), "refused")
        self.assertEqual(self.saved, [{"asked": {"0": ["a is lost", "c is lost"], "2": ["b is lost"]}}])

    def test_then_the_option_means_yes_to_that(self):
        self.attempt((0, "a is lost"), (2, "b is lost"))
        self.assertIsNone(self.attempt((0, "a is lost"), (2, "b is lost"), option=True))
        self.assertEqual(self.saved, [])
        self.assertIsNone(self.attempt((2, "b is lost"), option=True), "less is lost than was named")

    def test_without_the_option_it_is_no_yes(self):
        for _ in range(3):
            self.assertEqual(self.attempt((0, "a is lost")), "refused")
        self.assertEqual(self.saved, [], "nothing has changed")

    def test_without_an_attempt_before_the_option_accepts_nothing(self):
        self.assertEqual(self.attempt((0, "a is lost"), option=True), f"refused. {dirty.NEW_REASON}")
        self.assertIsNone(self.attempt((0, "a is lost"), option=True))

    def test_nor_what_is_lost_in_addition(self):
        self.attempt((0, "a is lost"))
        for more in ((0, "c is lost"), (1, "a is lost")):
            with self.subTest(more=more):
                self.assertEqual(self.attempt((0, "a is lost"), more, option=True), f"refused. {dirty.NEW_REASON}")
                self.assertIsNone(self.attempt((0, "a is lost"), more, option=True))
                self.attempt((0, "a is lost"))

    def test_only_the_last_attempt_counts(self):
        self.attempt((0, "a is lost"))
        self.attempt((1, "b is lost"))
        self.assertEqual(self.state["asked"], {"1": ["b is lost"]})
        self.assertEqual(self.attempt((0, "a is lost"), option=True), f"refused. {dirty.NEW_REASON}")

    def test_after_an_attempt_without_a_question_nothing_is_accepted(self):
        self.attempt((0, "a is lost"))
        self.state.setdefault("asked", {})
        policy = policy_of(False, self.state, self.state.update)
        with self.assertRaisesRegex(TranscendSysError, "^no such disk$"), policy.asking():
            raise TranscendSysError("no such disk")
        self.assertEqual(self.state["asked"], {})

    def test_an_error_without_a_question_is_no_new_reason(self):
        self.attempt((0, "a is lost"), (1, "b is lost"))
        policy = policy_of(True, self.state, self.state.update)
        with self.assertRaisesRegex(TranscendSysError, "^could not mount$"), policy.asking():
            self.assertTrue(policy.agreed(0, "a is lost"))
            raise TranscendSysError("could not mount")
        self.assertEqual(self.state["asked"], {"0": ["a is lost"]}, "nothing is lost in zone 1 any more")

    def test_the_kind_of_the_error_stays(self):
        """After some of them the arrays are stopped, so that a disk can be detached."""
        for error in (DoubtfulDisksError, AmbiguousLabelError):
            self.assertEqual(self.attempt((0, error.__name__), option=True, error=error), f"refused. {dirty.NEW_REASON}")

    def test_when_it_cannot_be_saved_the_message_says_so(self):
        """Otherwise the user would give the option again and again."""
        policy = policy_of(False, self.state, mock.Mock(side_effect=TranscendSysError("the disk is full")))
        with self.assertRaisesRegex(DoubtfulDisksError, "^refused[.] But that has no effect as long as this cannot be saved: the disk is full$"), policy.asking():
            policy.agreed(0, "a is lost")
            raise DoubtfulDisksError("refused")

    def test_a_fault_of_the_program_is_no_refusal(self):
        policy = policy_of(False, self.state, self.saved.append)
        with self.assertRaises(ValueError), policy.asking():
            policy.agreed(0, "a is lost")
            raise ValueError("a fault")
        self.assertEqual(self.saved, [])


class DecidedTests(unittest.TestCase):
    """Which of the slices that the pool ran without are set aside, although they are enough to start their zone. That is the user's choice."""

    ASIDE, SAID = [["d0", 600]], "zone 0 can start in two states"

    def start(self, state, option=False, which=ASIDE):
        policy = policy_of(option, state, state.update)
        return policy, policy.decided(0, which, self.SAID)

    def test_it_needs_the_option_once(self):
        state = {}
        self.assertFalse(self.start(state)[1])
        self.assertFalse(self.start(state, option=True)[1], "nobody had named it")
        state["asked"] = {"0": [self.SAID]}
        policy, agreed = self.start(state, option=True)
        self.assertTrue(agreed)
        policy.remember()
        self.assertEqual(state, {"chosen": {"0": self.ASIDE}})
        for _ in range(3):
            policy, agreed = self.start(state)
            self.assertEqual((agreed, policy.named), (True, {}), "the pool runs without them since")
            policy.remember()
        self.assertEqual(state, {"chosen": {"0": self.ASIDE}})

    def test_when_md_has_written_to_them_since_it_is_asked_again(self):
        state = {"chosen": {"0": self.ASIDE}}
        for which in ([["d0", 660]], [["d0", 600], ["d1", 600]], [["d1", 600]]):
            self.assertFalse(self.start(state, which=which)[1], which)
        state["chosen"] = {"1": self.ASIDE}
        self.assertFalse(self.start(state)[1], "that was another zone")

    def test_it_ends_when_there_is_nothing_to_choose_any_more(self):
        state = {"chosen": {"0": self.ASIDE}}
        policy_of(state=state).remember()
        self.assertEqual(state, {})


class OnlyWithOldTests(unittest.TestCase):
    """The arrays of zones 0 and 1 run only with d1, and the pool was used without it."""

    def boot(self, *told, option=False, arrays=(0, 1)):
        """Start both zones. Those in told have named the loss themselves. What is refused, or the warnings of the start."""
        state = {"zones": [{"zone_idx": idx, "members": []} for idx in (0, 1)], "drives": [], "asked": self.asked}
        start = policy_of(option, state, lambda parts: self.fail(f"nothing is saved here: {parts}"))
        start.told.update(told)
        for name, does in (("_locate_rebuilt_alias", lambda *_: None), ("_zone_boot_device", lambda _state, zone, *_: f"/dev/md{zone['zone_idx']}" if zone["zone_idx"] in arrays else None),
                           ("stop_arrays_with", None), ("require_left_out", None), ("old_zones", lambda *_: {}),
                           ("only_with_old", lambda _state, found: {("d1", "d0", "noon"): [int(path[-1]) for path in found.values()]} if found else {})):
            patched = mock.patch.object(ops, name, side_effect=does)
            patched.start()
            self.addCleanup(patched.stop)
        try:
            ops._boot_devices(state, [[], []], [], "/state", False, start, [])
        except DoubtfulDisksError as error:
            self.asked = start.named
            return str(error)
        return start.warnings()

    def setUp(self):
        self.asked = {}

    def test_the_user_is_asked_before_the_pool_is_mounted(self):
        said = "zones 0 and 1 run only with d1, and the pool was used without it. What was written there after noon is on d0"
        self.assertEqual(self.boot(), f"{said}. Attach what is missing and run assemble again. If that is not possible, run assemble with --without-missing. "
                                      "What was written there since is lost then")
        self.assertEqual(self.boot(option=True), [f"{said}, and is not in use"])

    def test_a_zone_that_has_named_it_is_not_asked_about_twice(self):
        self.assertRegex(self.boot(0), "^zone 1 runs only with d1, ")
        self.assertEqual(self.boot(0, 1), [])

    def test_only_the_arrays_that_run_are_looked_at(self):
        self.assertRegex(self.boot(arrays=(0,)), "^zone 0 runs only with d1, ")


class CommandTests(AssembleCase):
    """The same with the assemble command and a state file. The check for old slices has the question."""

    questions = ["zone 2 lacks what d1 has"]

    def setUp(self):
        super().setUp()
        self.put(0, block(0, events=7))
        self.enterContext(mock.patch.object(ops, "refuse_old_slices", side_effect=self.check))

    def check(self, _zones, _candidates, _disks, agreed):
        if not all([agreed(2, what) for what in self.questions]):
            raise DoubtfulDisksError("; ".join(self.questions))
        return set()

    def attempt(self, option=False):
        """The error's text, or None when the pool was started."""
        try:
            ops.cmd_assemble(pool="trtest", mountpoint="/m", state_dir=self.directory, loop_only=True, without_missing=option)
        except TranscendSysError as error:
            return str(error)
        return None

    def test_the_pools_file_has_the_question_until_the_pool_runs(self):
        self.assertEqual(self.attempt(), "zone 2 lacks what d1 has")
        self.assertEqual(self.file["asked"], {"2": ["zone 2 lacks what d1 has"]})
        self.assertIsNone(self.attempt(True))
        self.assertNotIn("asked", self.file)
        self.assertEqual(self.attempt(True), f"zone 2 lacks what d1 has. {dirty.NEW_REASON}")

    def test_what_the_health_check_noted_during_a_command_counts(self):
        """The power failed before the command had ended."""
        path = service.beside(self.directory, "trtest")
        with open(path, "w", encoding="utf-8") as file:
            file.write(service.note(self.file, {"out_of_service": {"0": {"d1": 7}}}))
        with mock.patch.object(ops, "set_aside", side_effect=lambda state, *_: self.fail("the record is missing") if state["out_of_service"] != {"0": {"d1": 7}} else set()):
            self.assertEqual(self.attempt(), "zone 2 lacks what d1 has")
        with open(path, "w", encoding="utf-8") as file:
            file.write("half a ")
        self.assertRegex(self.attempt(), f"^{path} cannot be read, ")

    def test_another_question_is_a_new_one(self):
        self.attempt()
        self.questions = [*self.questions, "zone 2 runs only with d2"]
        self.assertRegex(self.attempt(True), f" d2[.] {dirty.NEW_REASON}$")
        self.assertIsNone(self.attempt(True))


if __name__ == "__main__":
    unittest.main()
