"""Fault arms for test_mutation_runner.py: mutate_transcendraid.py has to tell a mutant that no test notices from one that is caught, and from one that a test
notices only because the changed code uses a name that does not exist."""

RUNNER, TEXT = "mutate_transcendraid.py", "test_code_hygiene.py"

RUNNER_MUTATIONS = [
    ("runner_says_that_a_mutant_is_in_place", RUNNER, "        rc = _run_suite(limit, name)\n", "        rc = _run_suite(limit)\n", True),
    ("runner_tells_the_tests", RUNNER, '"TRANSCENDRAID_MUTANT": mutant, ', "", True),
    ("runner_a_failure_ends_the_run", RUNNER, '"--failfast", ', "", True),
    ("runner_the_slowest_files_come_last", RUNNER, "key=lambda name: (name in SLOWEST, name))", "key=str)", True),
    ("runner_a_run_that_takes_too_long_has_not_failed", RUNNER, '"takes too long on this host" if clean == 124 else "failed"', '"failed"', True),
    ("runner_does_not_run_old_bytecode", RUNNER, ', "PYTHONDONTWRITEBYTECODE": "1"}', "}", True),
    ("runner_text_checks_do_not_judge_a_mutant", TEXT, '@unittest.skipIf(os.environ.get("TRANSCENDRAID_MUTANT"), ', "@unittest.skipIf(False, ", True),
    ("runner_text_checks_judge_the_sources", TEXT, '@unittest.skipIf(os.environ.get("TRANSCENDRAID_MUTANT"), ', "@unittest.skipIf(True, ", True),
    ("names_that_do_not_exist_fail_the_run", TEXT, " else sorted(modules[rel_file].unknown(old, new))\n", " else []\n", True),
    ("runner_a_mutant_has_to_change_the_code", TEXT, """["changes nothing"] if modules[rel_file].same(old, new) else sorted(""", "sorted(", True),
    ("runner_a_comment_is_no_code", TEXT, "ast.dump(ast.parse(source)) == ast.dump(ast.parse(changed))", "source == changed", True),
    ("names_of_another_function_are_unknown", TEXT, "and (symbols is top or symbol.is_global())}", "and symbols is top}", True),
    ("names_of_the_function_itself_are_not", TEXT, "if symbol.is_referenced() and (symbols is top or symbol.is_global())}", "if symbol.is_referenced()}", True),
    ("names_at_the_top_level_count_too", TEXT, "and (symbols is top or symbol.is_global())}", "and symbols is not top and symbol.is_global()}", True),
    ("names_that_a_function_sets_for_the_module", TEXT, "if symbol.is_declared_global() and symbol.is_assigned()}", "if False}", True),
    ("names_that_the_change_takes_away", TEXT, "    source, around = (piece, self.names) if old in piece else (self.text, self.known)\n", "    source, around = piece or self.text, self.names\n", True),
    ("names_that_the_change_adds", TEXT, "return _names_read(changed) - _names_set(changed) - around", "return _names_read(changed) - around", True),
]
