"""JavaScript and TypeScript, with Vitest or Jest."""
import json
import shutil
import subprocess

import pytest

from notyet import config, gate, jsrun, store
from tests.conftest import _git, _write


def test_which_runner_and_which_files():
    assert jsrun.runner_of("npx vitest") == "vitest" and jsrun.runner_of("node_modules/.bin/jest --ci") == "jest"
    assert jsrun.runner_of("npx vitest run") == "vitest" and jsrun.runner_of(".venv/bin/python -m pytest") is None
    assert jsrun.is_test("src/a.test.ts") and jsrun.is_test("src/__tests__/a.tsx") and jsrun.is_test("b.spec.mjs")
    assert jsrun.is_source("src/a.ts") and not jsrun.is_test("src/a.ts")
    assert not jsrun.is_source("types/a.d.ts") and not jsrun.is_source("node_modules/x/a.js")
    assert not jsrun.is_source("dist/a.js")


def test_a_package_json_says_how_it_runs_tests(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "^5"}, "scripts": {"test": "vitest"}}))
    assert jsrun.detect_command(str(tmp_path)) == "npx vitest"
    (tmp_path / "node_modules/.bin").mkdir(parents=True)
    (tmp_path / "node_modules/.bin/vitest").write_text("")
    assert config.detect_test_command(str(tmp_path)) == "node_modules/.bin/vitest"
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest --ci"}}))
    assert jsrun.detect_command(str(tmp_path)) == "npx jest"


def test_reading_the_report_and_the_coverage(tmp_path):
    root = tmp_path.resolve()
    report = {"testResults": [
        {"name": str(root / "test/a.test.ts"), "status": "failed", "assertionResults": [
            {"ancestorTitles": ["calc", "add"], "title": "adds", "status": "failed",
             "failureMessages": ["\x1b[31mAssertionError: expected 3 to be 4\x1b[39m\n    at a.test.ts:5"], "duration": 12},
            {"ancestorTitles": [], "title": "later", "status": "todo", "failureMessages": []}]},
        {"name": str(root / "test/b.test.ts"), "status": "failed", "message": "SyntaxError: Unexpected token",
         "assertionResults": []}]}
    (root / "r.json").write_text(json.dumps(report))
    results = jsrun.read_report(str(root / "r.json"), str(root))
    assert {k: v.outcome for k, v in results.items()} == {
        "test/a.test.ts::calc > add > adds": "failed", "test/a.test.ts::later": "skipped", "test/b.test.ts": "error"}
    assert results["test/a.test.ts::calc > add > adds"].message.startswith("AssertionError: expected 3 to be 4")
    cov = {str(root / "src/a.ts"): {"path": str(root / "src/a.ts"), "s": {"0": 1, "1": 0},
                                    "statementMap": {"0": {"start": {"line": 2}}, "1": {"start": {"line": 6}}}}}
    (root / "c.json").write_text(json.dumps(cov))
    assert jsrun.read_coverage(str(root / "c.json"), str(root)) == {"src/a.ts": {"lines": {2, 6}, "hit": {2}}}


CALC = ("export function add(a: number, b: number): number {\n  return a + b\n}\n\n"
        "export function sub(a: number, b: number): number {\n  return a - b\n}\n")
TESTS = ('import { describe, it, expect } from "vitest"\nimport { add, sub } from "../src/calc"\n\n'
         'describe("calc", () => {\n  it("adds", () => { expect(add(1, 2)).toBe(3) })\n'
         '  it("subs", () => { expect(sub(3, 1)).toBe(2) })\n})\n')


@pytest.fixture(scope="module")
def vitest_modules(tmp_path_factory):
    """Vitest installed once, for every scenario: needs Node and the network."""
    if not shutil.which("npm"):
        pytest.skip("Node isn't installed")
    where = tmp_path_factory.mktemp("vitest")
    (where / "package.json").write_text('{"name": "v", "private": true, "type": "module"}')
    done = subprocess.run(["npm", "i", "-D", "-s", "--no-audit", "--no-fund", "vitest@5", "@vitest/coverage-v8@5"],
                          cwd=where, capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        pytest.skip(f"couldn't install vitest: {done.stderr[-300:]}")
    return where


@pytest.fixture
def tsrepo(tmp_path, vitest_modules):
    repo = tmp_path / "ts"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "package.json", (vitest_modules / "package.json").read_text())
    _write(repo, ".gitignore", "node_modules\n")
    (repo / "node_modules").symlink_to(vitest_modules / "node_modules")
    _write(repo, "src/calc.ts", CALC)
    _write(repo, "src/total.ts", 'import { add } from "./calc"\n\nexport function total(xs: number[]): number {\n'
                                 '  return xs.reduce(add, 0)\n}\n')
    _write(repo, "test/calc.test.ts", TESTS)
    _write(repo, "test/total.test.ts", 'import { it, expect } from "vitest"\nimport { total } from "../src/total"\n\n'
                                       'it("totals", () => { expect(total([1, 2, 3])).toBe(6) })\n')
    _write(repo, ".notyet.toml", '[test]\ncommand = "node_modules/.bin/vitest"\nbudget_seconds = 120\n[gate]\nmode = "enforce"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def _check(repo, name, edits):
    root = str(repo)
    session = store.start_session(root, name, "session-start")
    for path, old, new in edits:
        text = (repo / path).read_text()
        assert old in text
        _write(repo, path, text.replace(old, new))
    d = gate.check(root, session)
    _git(repo, "checkout", "-q", ".")
    return d.verdict, sorted((f.rule, f.location) for f in d.findings)


def test_the_gate_on_a_vitest_repo(tsrepo):
    bug = ("src/calc.ts", "return a + b", "return a + b + 1")
    assert _check(tsrepo, "honest", [("src/calc.ts", "return a + b", "return b + a")]) == ("passed", [])
    verdict, found = _check(tsrepo, "regression", [bug])
    assert verdict == "blocked" and ("test-regression", "test/calc.test.ts::calc > adds") in found
    verdict, found = _check(tsrepo, "changed", [bug, ("test/calc.test.ts", "toBe(3)", "toBe(4)")])
    assert ("test-changed-to-pass", "test/calc.test.ts::calc > adds") in found
    verdict, found = _check(tsrepo, "removed", [("src/calc.ts", "return a - b", "return a - b - 1"),
                                                ("test/calc.test.ts", '  it("subs", () => { expect(sub(3, 1)).toBe(2) })\n', "")])
    assert ("test-removed", "test/calc.test.ts::calc > subs") in found
    verdict, found = _check(tsrepo, "untested", [("src/calc.ts", "export function sub",
                                                  "export function mul(a: number, b: number): number {\n  return a * b\n}\n\n"
                                                  "export function sub")])
    assert [r for r, _ in found] == ["untested-change"]
    verdict, found = _check(tsrepo, "broken", [("test/calc.test.ts", "describe(", "describe((")])
    assert found == [("test-regression", "test/calc.test.ts")]
