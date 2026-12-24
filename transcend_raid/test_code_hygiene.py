#!/usr/bin/env python3
"""Self-enforcing hygiene checks: function length, forbidden dynamic exec, uncleaned credits, needles, and doc hash."""
import hashlib
import importlib.util
import pathlib
import re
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


class CodeHygieneTests(unittest.TestCase):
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
        mut_path = HERE / "mutate_transcendraid.py"
        if not mut_path.is_file():
            self.skipTest("mutation runner absent")
        spec = importlib.util.spec_from_file_location("hygiene_mut", str(mut_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        bad = []
        for name, rel_file, old, new, _expect_fail in mod.MUTATIONS:
            text = (HERE / rel_file).read_text(encoding="utf-8")
            if text.count(old) != 1:
                bad.append((name, rel_file, "count", text.count(old)))
                continue
            try:
                compile(text.replace(old, new, 1), rel_file, "exec")
            except SyntaxError as exc:
                bad.append((name, rel_file, "syntax", str(exc)))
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
