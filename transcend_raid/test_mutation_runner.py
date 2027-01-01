"""The mutation runner must not take a slow host for a caught mutant, nor a mutant that no test notices."""
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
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

    def test_a_clean_suite_that_takes_too_long_has_not_failed(self):
        for code, words in ((124, "takes too long on this host"), (1, "failed")):
            with self.subTest(code=code), patch.object(runner, "_run_suite", return_value=code), patch.object(runner, "_run_one_mutant") as mutant, \
                    redirect_stderr(io.StringIO()) as told:
                self.assertEqual(runner.main(), 3)
                self.assertEqual(told.getvalue(), f"SETUP-ERROR: pristine test suite {words}\n")
                mutant.assert_not_called()

    def test_a_suite_that_outlasts_its_limit_is_told_apart(self):
        with patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("python3", 5)) as run:
            self.assertEqual(runner._run_suite(5), 124)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)


class VerdictTests(unittest.TestCase):
    """A real run over a small folder: a source with two functions, a test for the first one, and the checks of the sources' text."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(runner, "HERE", str(self.root)))
        self.enterContext(patch.dict(os.environ)).pop("PYTHONDONTWRITEBYTECODE", None)
        (self.root / "source.py").write_text("def one():\n    return 1\n\n\ndef two():\n    return 2\n")
        (self.root / "test_source.py").write_text("import unittest\nimport source\n\n\nclass Tests(unittest.TestCase):\n    def test_one(self):\n"
                                                  "        self.assertEqual(source.one(), 1)\n")
        shutil.copy(Path(runner.__file__).with_name("test_code_hygiene.py"), self.root)
        self.table("return 1", "return 2")

    def table(self, *needles, planted="return 3"):
        rows = [("arm", "source.py", needle, planted, True) for needle in needles]
        (self.root / "mutate_transcendraid.py").write_text(f"MUTATIONS = {rows!r}\n")

    def test_a_mutant_that_no_test_notices_is_told_from_one_that_is_caught(self):
        self.assertEqual(runner._run_suite(60), 0)
        for needle, code in (("return 1", 1), ("return 2", 0), ("return 1", 1)):
            with self.subTest(needle=needle):
                self.assertEqual(runner._run_one_mutant("arm", "source.py", needle, "return 3", 60), code)
        self.assertFalse((self.root / "__pycache__").exists(), "bytecode would hide a mutant that has the size and the second of the original")

    def test_the_slowest_files_come_last_and_the_first_failure_ends_the_run(self):
        """A mutant that a quick test notices costs seconds then, and not the minutes of the others."""
        write = "import unittest\n\n\nclass Tests(unittest.TestCase):\n    def test_it(self):\n        open('ran', 'a').write({0!r})\n        self.assertNotEqual({0!r}, {1!r})\n"
        for fails, ran in (("", "abz"), ("a", "a"), ("b", "ab")):
            with self.subTest(fails=fails), patch.object(runner, "SLOWEST", ("test_0.py",)):
                for name, letter in (("test_0", "z"), ("test_a", "a"), ("test_b", "b")):
                    (self.root / f"{name}.py").write_text(write.format(letter, fails))
                (self.root / "ran").write_text("")
                self.assertEqual(runner._run_suite(60, "arm"), int(bool(fails)))
                self.assertEqual((self.root / "ran").read_text(), ran)
        folder = Path(__file__).parent
        self.assertEqual([name for name in runner.SLOWEST if not (folder / name).is_file()], [], "they are there")

    def test_a_table_that_does_not_fit_the_sources_fails_the_run_without_a_mutant(self):
        self.table("return 1", "return 4")
        self.assertEqual(runner._run_suite(60), 1)

    def test_nor_does_one_whose_mutant_changes_nothing(self):
        """No test could notice it, also when only a comment is new."""
        for planted, code in (("return 1", 1), ("return 1  # one", 1), ("return (1)", 1), ("return 3", 0)):
            with self.subTest(planted=planted):
                self.table("return 1", planted=planted)
                self.assertEqual(runner._run_suite(60), code)

    def test_neither_does_one_whose_mutant_is_noticed_only_by_an_unknown_name(self):
        """Any test that gets to the changed line fails then, whatever it looks at."""
        self.table("return 1", planted="return nothing")
        self.assertEqual(runner._run_suite(60), 1)


if __name__ == "__main__":
    unittest.main()
