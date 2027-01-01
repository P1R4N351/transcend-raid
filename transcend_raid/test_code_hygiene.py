#!/usr/bin/env python3
"""Self-enforcing hygiene checks: function length, forbidden dynamic exec, uncleaned credits, needles and the names they use, and doc hash."""
import ast
import builtins
import hashlib
import importlib.util
import os
import pathlib
import re
import symtable
import unittest

HERE = pathlib.Path(__file__).resolve().parent
FUNC_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+([A-Za-z_][\w]*)\s*\(")
DYN_EXEC_RE = re.compile(r"(?<![.\w])(?:eval|exec)\s*\(")
# Built piecewise so this guard file never triggers export-sweep matches on itself.
PRIVATE_RE = re.compile(
    r"(?i)\b(?:" + "cp" + "cs" + "|" + "gp" + "cs" + "|" + "gpt" + "pcs" + r")-[0-9a-f]{6,}\b"
    r"|" + "pira" + "nesi" + r"@" + r"bajaj\.com"
    r"|" + "git" + "ea" + r"\." + "tail8d" + "99b6"
    r"|\b(?:" + "ct" + "1914" + "|" + "bran" + "ch-pri" + "me" + "|" + "code-" + "caul" + "dron" + "|" + "true" + "blue" + r")\b"
)


def _long_functions(path: pathlib.Path, max_lines: int = 40) -> list[tuple[str, int]]:
    """Mirror the line-length scanner rule: non-blank, non-comment body lines per Python function."""
    lines = path.read_text(encoding="utf-8").splitlines()
    hits = []
    n = len(lines)
    i = 0
    for _ in range(n + 1):
        if i >= n:
            break
        m = FUNC_RE.match(lines[i])
        if not m:
            i += 1
            continue
        indent_len, name, start, j = len(m.group(1)), m.group(2), i, i + 1
        for _ in range(n + 1):
            if j >= n:
                break
            raw = lines[j]
            stripped = raw.lstrip()
            if stripped and (len(raw) - len(stripped)) <= indent_len and not raw.startswith(" " * (indent_len + 1)):
                break
            j += 1
        code_body = [ln for ln in lines[start + 1:j] if ln.strip() and not ln.lstrip().startswith("#")]
        if len(code_body) > max_lines:
            hits.append((name, len(code_body)))
        i = max(j, start + 1)
    return hits


def _scopes(source):
    """The symbols of a piece of code, first those of its top level, then those of each function and class in it."""
    tables = [symtable.symtable(source, "source", "exec")]
    for table in tables:
        tables += table.get_children()
    return [table.get_symbols() for table in tables]


def _names_set(source):
    """The names that a module sets, also when one of its functions does it."""
    top, *inner = _scopes(source)
    found = {symbol.get_name() for symbol in top if symbol.is_assigned() or symbol.is_imported()}
    return found | {symbol.get_name() for symbols in inner for symbol in symbols if symbol.is_declared_global() and symbol.is_assigned()}


def _names_read(source):
    """The names that a piece of a module needs from outside of its functions."""
    top, *inner = _scopes(source)
    return {symbol.get_name() for symbols in (top, *inner) for symbol in symbols if symbol.is_referenced() and (symbols is top or symbol.is_global())}


def _hidden(source):
    """The functions and classes that a later one with the same name in the same place hides. Nothing runs a test in there, and nothing says so."""
    found = []
    for place in ast.walk(ast.parse(source)):
        if isinstance(place, (ast.Module, ast.ClassDef, ast.FunctionDef)):
            names = [node.name for node in place.body if isinstance(node, (ast.ClassDef, ast.FunctionDef))]
            found += sorted({name for name in names if names.count(name) > 1})
    return found


class _Module:
    """The text of a module, and the names that its functions can use. Only the function or class that a planted fault changes is looked at again."""

    def __init__(self, text):
        self.text, self.known = text, {*dir(builtins), "__file__"}
        self.names, self.lines = _names_set(text) | self.known, text.splitlines(keepends=True)
        self.parts = [(node.lineno, node.end_lineno) for node in ast.parse(text).body]  # a decorator is outside of its function

    def _change(self, old, new):
        """The function or class that this change is in, before and after it, and the names that exist around it."""
        first = self.text.count("\n", 0, self.text.index(old)) + 1
        part = next((slice(begin - 1, end) for begin, end in self.parts if begin <= first <= end), slice(0))
        piece = "".join(self.lines[part])
        source, around = (piece, self.names) if old in piece else (self.text, self.known)
        return source, source.replace(old, new, 1), around

    def unknown(self, old, new):
        """The names that the code uses after this change although nothing sets them. Every test that gets there notices that by the NameError, so such a fault
        does not tell whether any test looks at what the code does. A name that a function sets, but only later, is not found."""
        _, changed, around = self._change(old, new)
        return _names_read(changed) - _names_set(changed) - around

    def same(self, old, new):
        """Whether the code is the same after this change, apart from comments and layout. No test can notice such a fault."""
        source, changed, _ = self._change(old, new)
        return ast.dump(ast.parse(source)) == ast.dump(ast.parse(changed))


def _planted_faults():
    """The table of mutate_transcendraid.py, or None when that is not there."""
    path = HERE / "mutate_transcendraid.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("hygiene_mut", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.MUTATIONS


class NameTests(unittest.TestCase):
    """The search for planted faults that use a name which does not exist."""

    MODULE = ("import os\nLIMIT = 3\n\n\ndef first(rows):\n    leaving = [row for row in rows if row]\n    return leaving[:LIMIT]\n\n\n@staticmethod\n"
              "def second(rows):\n    global seen\n    seen = len(rows)\n    return lambda: os.sep.join(rows)\n\n\nclass Third:\n    size = LIMIT\n\n"
              "    def fourth(self):\n        return first(self.rows)\n")

    def test_a_name_that_nothing_sets_there_is_found(self):
        for old, new, wrong in (("os.sep.join(rows)", "os.sep.join(leaving)", {"leaving"}),
                                ("    leaving = [row for row in rows if row]\n", "", {"leaving"}),
                                ("LIMIT = 3\n\n\ndef first", "\n\ndef first", {"LIMIT"}),
                                ("@staticmethod\n", "@staticmethods\n", {"staticmethods"}),
                                ("size = LIMIT", "size = first and LEAST", {"LEAST"}),
                                ("return first(self.rows)", "return size", {"size"})):
            self.assertEqual(_Module(self.MODULE).unknown(old, new), wrong, new)

    def test_a_change_of_the_text_alone_is_found(self):
        module = _Module(self.MODULE)
        for old, new, same in (("LIMIT = 3", "LIMIT = 3", True), ("LIMIT = 3", "LIMIT = 3  # rows", True), ("    size = LIMIT\n", "    size = (LIMIT)\n", True),
                               ("LIMIT = 3", "LIMIT = 4", False), ("    size = LIMIT\n", "    size = 0\n", False), ("rows if row]", "rows]", False)):
            with self.subTest(old=old, new=new):
                self.assertEqual(module.same(old, new), same)

    def test_any_other_change_is_none(self):
        for old, new in (("os.sep.join(rows)", "os.sep.join(seen, Third, len, __file__)"), ("return leaving[:LIMIT]", "return [rows for rows in second(leaving)]"),
                         ("LIMIT = 3\n\n\ndef first", "LIMIT = 4\n\n\ndef first"), ("import os\n", "import os, sys\nsys.path\n")):
            self.assertEqual(_Module(self.MODULE).unknown(old, new), set(), new)


class HiddenTests(unittest.TestCase):
    """The search for definitions that another one hides."""

    def test_it_finds_them_in_the_same_place_only(self):
        first = "class First:\n    def test_one(self):\n        pass\n\n    def test_two(self):\n        pass\n\n\ndef helper():\n    def test_one():\n        pass\n"
        self.assertEqual(_hidden(first), [])
        self.assertEqual(_hidden(first + "\n\nclass First:\n    pass\n"), ["First"])
        self.assertEqual(_hidden(first.replace("test_two", "test_one")), ["test_one"])
        self.assertEqual(_hidden(first + "\n\n" + first), ["First", "helper"])


@unittest.skipIf(os.environ.get("TRANSCENDRAID_MUTANT"), "mutate_transcendraid.py has changed a source, and these checks read the sources' text")
class CodeHygieneTests(unittest.TestCase):
    def test_no_definition_hides_another_one(self):
        self.assertEqual({path.name: hidden for path in sorted(HERE.glob("*.py")) if (hidden := _hidden(path.read_text(encoding="utf-8")))}, {})

    def test_all_functions_obey_line_limit_and_ban_dynamic_exec(self):
        long_fns = []
        dyn_hits = []
        for path in sorted(HERE.glob("*.py")):
            for name, count in _long_functions(path):
                long_fns.append((path.name, name, count))
            for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if DYN_EXEC_RE.search(line):
                    dyn_hits.append((path.name, idx, line.strip()))
        self.assertEqual(long_fns, [])
        self.assertEqual(dyn_hits, [])

    def test_no_internal_session_credits_or_private_identifiers(self):
        is_collective = (HERE / "SKILL.md").is_file()
        allowed = "cp" + "cs" + "-b18e101"
        hits = []
        for path in sorted(HERE.glob("*.py")):
            for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for m in PRIVATE_RE.finditer(line):
                    if is_collective and m.group(0).lower() == allowed:
                        continue
                    hits.append((path.name, idx, m.group(0), line.strip()[:120]))
        self.assertEqual(hits, [])

    def test_mutation_needles_are_unique_and_syntactically_valid(self):
        faults = _planted_faults()
        if faults is None:
            self.skipTest("mutation runner absent")
        bad = []
        for name, rel_file, old, new, _expect_fail in faults:
            text = (HERE / rel_file).read_text(encoding="utf-8")
            if text.count(old) != 1:
                bad.append((name, rel_file, "count", text.count(old)))
                continue
            try:
                compile(text.replace(old, new, 1), rel_file, "exec")
            except SyntaxError as exc:
                bad.append((name, rel_file, "syntax", str(exc)))
        self.assertEqual(bad, [])

    def test_a_planted_fault_changes_the_code_and_uses_only_names_that_exist(self):
        faults, modules, bad = _planted_faults(), {}, []
        if faults is None:
            self.skipTest("mutation runner absent")
        for name, rel_file, old, new, _expect_fail in faults:
            if rel_file not in modules:
                modules[rel_file] = _Module((HERE / rel_file).read_text(encoding="utf-8"))
            wrong = ["changes nothing"] if modules[rel_file].same(old, new) else sorted(modules[rel_file].unknown(old, new))
            if wrong:
                bad.append((name, rel_file, wrong))
        self.assertEqual(bad, [])

    def test_executive_card_tracks_skill_md_within_budget(self):
        skill_p = HERE / "SKILL.md"
        exec_p = HERE / "SKILL.executive.md"
        if not (skill_p.is_file() and exec_p.is_file()):
            self.skipTest("skill markdown absent")
        want_sha = hashlib.sha256(skill_p.read_bytes()).hexdigest()[:16]
        exec_text = exec_p.read_text(encoding="utf-8")
        self.assertLessEqual(len(exec_text), 2400)
        self.assertIn(f"source_sha256: {want_sha}", exec_text)


if __name__ == "__main__":
    unittest.main()
