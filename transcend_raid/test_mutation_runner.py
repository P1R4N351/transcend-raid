"""The mutation runner must not take a slow host for a caught mutant."""
import io
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import mutate_transcendraid as runner


class RunnerTests(unittest.TestCase):
    TABLE = [("neutral", "f", "a", "b", False), ("one", "f", "a", "c", True), ("two", "f", "a", "d", True)]

    def score(self, results, seconds):
        """main() over the table above: its exit code, its output, and the time limits it gave the mutants."""
        with patch.object(runner, "MUTATIONS", self.TABLE), patch.object(runner, "_run_suite", return_value=0), \
                patch.object(runner, "_run_one_mutant", side_effect=results) as mutant, \
                patch.object(runner.time, "monotonic", side_effect=[100.0, 100.0 + seconds]), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = runner.main()
        return code, out.getvalue(), {call.args[-1] for call in mutant.call_args_list}

    def test_the_limit_follows_the_unmutated_run(self):
        for seconds, limit in ((1.0, 60.0), (41.0, 410.0)):
            with self.subTest(seconds=seconds):
                code, out, limits = self.score([0, 1, 1], seconds)
                self.assertEqual((code, limits), (0, {limit}))
                self.assertIn("MUTATION_SCORE=2/2 neutral=1/1 restored=byte-identical\n", out)

    def test_a_mutant_without_a_result_is_neither_caught_nor_survived(self):
        for results in ([124], [0, 124]):
            with self.subTest(results=results):
                code, out, _limits = self.score(results, 1.0)
                self.assertEqual(code, 3)
                self.assertNotIn("CAUGHT", out)
                self.assertNotIn("MUTATION_SCORE", out)

    def test_a_suite_that_outlasts_its_limit_is_told_apart(self):
        with patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("python3", 5)) as run:
            self.assertEqual(runner._run_suite(5), 124)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)


if __name__ == "__main__":
    unittest.main()
