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
    assert jsrun.is_test("src/addDays/test.ts") and jsrun.is_test("src/addDays/test.tp.ts")
    assert not jsrun.is_test("src/latest.ts") and not jsrun.is_test("src/contest.ts")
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
    done = subprocess.run(["npm", "i", "-D", "-s", "--no-audit", "--no-fund", "vitest@5", "@vitest/coverage-v8@5",
                           "typescript@5", "eslint@9"],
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
    assert [r for r, _ in found] == ["untested-change", "unwired-code"]
    verdict, found = _check(tsrepo, "broken", [("test/calc.test.ts", "describe(", "describe((")])
    assert found == [("test-regression", "test/calc.test.ts")]


def _finish(repo, session):
    from notyet import snapshot
    from notyet.engines import finish
    from notyet.findings import Context
    root = str(repo)
    current = snapshot.snapshot(root)
    ctx = Context(root=root, session=session, config=config.load(root, session.baseline_tree),
                  baseline_tree=session.baseline_tree, current_tree=current,
                  deltas=snapshot.diff_trees(root, session.baseline_tree, current))
    return finish.run(ctx).findings


@pytest.fixture
def plain_ts(tmp_path):
    repo = tmp_path / "plain"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "src/calc.ts", CALC)
    _write(repo, "src/index.ts", 'export { add, sub } from "./calc"\n')
    _write(repo, "test/calc.test.ts", TESTS)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def test_leftovers_in_added_typescript(plain_ts):
    session = store.start_session(str(plain_ts), "l", "session-start")
    _write(plain_ts, "src/calc.ts", CALC.replace("  return a + b\n", "  debugger\n  // TODO: handle NaN\n  return a + b\n")
           + 'const note = "debugger; // TODO not a comment"\n\nexport function mul(a: number, b: number): number {\n'
             '  throw new Error("not implemented")\n}\n\n// const old = add(1, 2)\n// return old;\n'
             '\n// Multiply two numbers, a and b,\n// the slow way round.\n'
             'export function div(a: number, b: number): number {\n  console.debug("div", a, b)\n  return a / b\n}\n')
    _write(plain_ts, "src/index.ts", 'export { add, sub, mul, div } from "./calc"\n')
    found = {f.rule: f for f in _finish(plain_ts, session)}
    assert set(found) == {"debugger-left", "todo-added", "placeholder", "commented-out-code", "debug-print"}
    assert found["todo-added"].evidence == ["line 3: // TODO: handle NaN"]       # not the one in the string
    assert found["commented-out-code"].evidence == ["line 16: const old = add(1, 2) / return old;"]


def test_new_typescript_nothing_calls(plain_ts):
    session = store.start_session(str(plain_ts), "u", "session-start")
    _write(plain_ts, "src/calc.ts", CALC + "\nexport function mul(a: number, b: number): number {\n  return a * b\n}\n"
           "\nfunction helper(): number {\n  return 1\n}\n\nexport const half = (x: number) => x / 2\n"
           "\nexport default function main() {\n  return 0\n}\n")
    _write(plain_ts, "test/calc.test.ts", TESTS + 'import { half } from "../src/calc"\nit("halves", () => { expect(half(2)).toBe(1) })\n')
    found = {f.key.split("|")[1]: f.rule for f in _finish(plain_ts, session) if f.rule in ("unwired-code", "only-tests-use")}
    assert found == {"mul": "unwired-code", "helper": "unwired-code", "half": "only-tests-use"}
    # re-exported whole by an index: the package's API
    _write(plain_ts, "src/index.ts", 'export * from "./calc"\n')
    found = {f.key.split("|")[1] for f in _finish(plain_ts, session) if f.rule in ("unwired-code", "only-tests-use")}
    assert found == {"helper"}


def test_examples_a_comment_introduces_and_integration_helpers(plain_ts):
    # both from merged react-router commits
    session = store.start_session(str(plain_ts), "e", "session-start")
    _write(plain_ts, "src/calc.ts", CALC + "\n// Handle export specifiers such as:\n//   export { default } from './component';\n"
                                          "//   export { Component as default };\nexport const two = 2\n")
    _write(plain_ts, "integration/helpers/console.ts", "export function isNoise(s: string): boolean {\n  return !s\n}\n")
    _write(plain_ts, "integration/a-test.ts", 'import { isNoise } from "./helpers/console"\nisNoise("")\n')
    _write(plain_ts, "src/index.ts", 'export * from "./calc"\n')
    assert _finish(plain_ts, session) == []


def test_an_error_outside_the_tests_is_not_a_pass(tmp_path, monkeypatch):
    # date-fns: a browser project couldn't start; the report said success, 39 of 40 files "passed" with no tests in
    # them, and vitest exited 1
    root = tmp_path.resolve()
    report = {"success": True, "testResults": [
        {"name": str(root / "a/test.ts"), "status": "passed", "assertionResults": [
            {"ancestorTitles": [], "title": "t", "status": "passed", "failureMessages": []}]},
        {"name": str(root / "b/test.ts"), "status": "passed", "assertionResults": []}]}

    class Done:
        returncode, pid = 1, 0

        def __init__(self, argv, **kw):
            out = argv[[i for i, a in enumerate(argv) if a.startswith("--outputFile=")][0]].split("=", 1)[1]
            with open(out, "w") as f:
                json.dump(report, f)

        def communicate(self, timeout=None):
            return "", "Error: browserType.launch: Executable doesn't exist at /x/chrome\n    at y.js:1"
    monkeypatch.setattr(jsrun.subprocess, "Popen", Done)
    run, _ = jsrun.run("node_modules/.bin/vitest", str(root), related=["src/a.ts"])
    assert run.outside == "Error: browserType.launch: Executable doesn't exist at /x/chrome"
    assert run.empty == ["b/test.ts"] and not run.crashed


def test_typescript_suppressions():
    from notyet.engines import jsstatic
    source = ('const s = "// @ts-ignore as any"\n// @ts-ignore\nconst x = y as any\n'
              '/* eslint-disable no-var */\nconst z = w as unknown as Foo\n// eslint-disable-next-line no-console\n')
    assert [(n, kind) for n, kind, _ in jsstatic.suppressions(source)] == [
        (2, "// @ts-ignore"), (3, "as any"), (4, "// eslint-disable"), (6, "// eslint-disable-next-line")]


def test_new_type_and_lint_errors(tsrepo):
    _write(tsrepo, "tsconfig.json", '{"compilerOptions": {"strict": true, "noEmit": true, "module": "esnext", '
                                    '"moduleResolution": "bundler", "skipLibCheck": true}, "include": ["src"]}\n')
    _write(tsrepo, "eslint.config.js", 'export default [{ files: ["**/*.js"], rules: { "no-var": "error" } }];\n')
    _write(tsrepo, "src/util.js", "export function twice(x) {\n  return x * 2\n}\n")
    _write(tsrepo, ".notyet.toml", (tsrepo / ".notyet.toml").read_text().replace(
        "[gate]", '[static]\ntsc = "node_modules/.bin/tsc"\neslint = "node_modules/.bin/eslint"\n[gate]'))
    _git(tsrepo, "add", "-A")
    _git(tsrepo, "commit", "-qm", "static")
    # a changed signature breaks its caller in another file; `var` in new JavaScript
    verdict, found = _check(tsrepo, "static", [
        ("src/calc.ts", "export function add(a: number, b: number): number {\n  return a + b",
         "export function add(a: number, b: number): string {\n  return `${a + b}`"),
        ("src/util.js", "  return x * 2\n", "  var y = x * 2\n  return y\n")])
    assert [r for r, where in found if where.startswith("src/total.ts")] == ["type-error-new"]
    assert ("lint-new", "src/util.js:2") in found
    assert _check(tsrepo, "fine", [("src/util.js", "  return x * 2\n", "  const y = x * 2\n  return y\n")])[1] == [
        ("untested-change", "src/util.js:2")]
