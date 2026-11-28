"""Vitest and Jest: running tests, and reading their results and coverage.

Both write the same JSON report (Vitest adopted Jest's), and both can select the tests related to a set of source
files by following imports (`vitest related`, `jest --findRelatedTests`), so notyet needs no import graph of its own
for JavaScript and TypeScript. Coverage comes from the runner too (Jest's built-in, or Vitest's `@vitest/coverage-v8`
or `-istanbul` when installed), as Istanbul's `coverage-final.json`: statement maps with hit counts.

A test's id is `file::Describe > nested > title`, like pytest's `file::test` so the rest of notyet reads it the same
way. A file that failed to run at all (a syntax error, an import that doesn't resolve) is one result with the file's
path as its id, as a pytest collection error is.
"""
import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
from typing import Optional

from notyet.testrun import Run, TestResult, clean_environ

SOURCE = re.compile(r"\.(?:[mc]?[jt]sx?)$")
TEST = re.compile(r"(?:[._-](?:test|spec)\.[mc]?[jt]sx?$)|(?:(?:^|/)__tests__/.+\.[mc]?[jt]sx?$)|"
                  r"(?:(?:^|/)(?:test|spec)(?:\.[\w-]+)*\.[mc]?[jt]sx?$)")       # date-fns: addDays/test.ts, test.tp.ts
SKIP_DIRS = ("node_modules/", "dist/", "build/", "coverage/", ".next/", "out/")
OUTCOMES = {"passed": "passed", "failed": "failed", "pending": "skipped", "skipped": "skipped", "todo": "skipped",
            "disabled": "skipped", "focused": "passed"}
GRACE = 5


def runner_of(command: Optional[str]) -> Optional[str]:
    """"vitest" or "jest" when the test command runs one of them, else None (pytest, or nothing)."""
    if not command:
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    for word in argv[:4]:
        base = os.path.basename(word)
        if base in ("vitest", "vitest.mjs") or base.startswith("vitest@"):
            return "vitest"
        if base in ("jest", "jest.js") or base.startswith("jest@"):
            return "jest"
    return None


def is_source(path: str) -> bool:
    return bool(SOURCE.search(path)) and not path.endswith(".d.ts") and not any(
        path.startswith(d) or f"/{d}" in path for d in SKIP_DIRS)


def is_test(path: str) -> bool:
    return is_source(path) and bool(TEST.search(path))


def detect_command(root: str) -> Optional[str]:
    """How this repo runs Vitest or Jest, if it does: from package.json's dependencies and test script."""
    try:
        with open(os.path.join(root, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        return None
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    script = str(pkg.get("scripts", {}).get("test", ""))
    for name in ("vitest", "jest"):
        if name in deps or re.search(rf"\b{name}\b", script):
            local = os.path.join("node_modules", ".bin", name)
            return local if os.path.exists(os.path.join(root, local)) else f"npx {name}"
    for package in test_packages(root):        # a workspace: each package runs its own; this names the runner
        if package and (inner := detect_command(os.path.join(root, package))):
            return f"npx {runner_of(inner)}"
    return None


def listed(command: str, root: str, timeout: float = 120) -> Optional[str]:
    """What the test command finds, said in a few words ("4 test(s)", "2 test file(s)"), or None if it doesn't run."""
    runner = runner_of(command) or "jest"
    argv = shlex.split(command)
    argv = (argv[:-1] if argv[-1:] == ["run"] else argv) + (["list", "--json"] if runner == "vitest" else ["--listTests", "--json"])
    try:
        proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout,
                              env={**clean_environ(), "CI": "1", "NO_COLOR": "1"})
        found = json.loads(proc.stdout[proc.stdout.find("["):] or "x")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not isinstance(found, list):
        return None
    return f"{len(found)} test(s)" if runner == "vitest" else f"{len(found)} test file(s)"


def coverage_available(runner: str, root: str, paths: tuple[str, ...] | list[str] = ()) -> bool:
    """Can the runner record coverage, at the root or in the packages of `paths`?"""
    if runner == "jest":
        return True
    folders = {root} | {os.path.join(root, package_of(root, p)) for p in paths}
    return any(os.path.isdir(os.path.join(f, "node_modules", "@vitest", p)) for f in folders
               for p in ("coverage-v8", "coverage-istanbul"))


def run(command: str, cwd: str, *, files: Optional[list[str]] = None, related: Optional[list[str]] = None,
        coverage_of: Optional[list[str]] = None, timeout: float = 300, env: Optional[dict] = None, base: Optional[str] = None
        ) -> tuple[Run, Optional[dict[str, dict[str, set[int]]]]]:
    """Run the tests in `files`, or those related to the source files in `related` (or all, with neither), paths
    relative to `cwd`. Returns the run, and for `coverage_of` {path: {"lines": executable, "hit": ran}}. Paths in the
    results are relative to `base` (default `cwd`): a package's run in a monorepo reports repo paths."""
    base = base or cwd
    runner = runner_of(command) or "jest"
    argv = shlex.split(command)
    if runner == "vitest" and argv[-1:] == ["run"]:
        argv = argv[:-1]
    with tempfile.TemporaryDirectory(prefix="notyet-js-") as tmp:
        report, cov_dir = os.path.join(tmp, "report.json"), os.path.join(tmp, "coverage")
        if runner == "vitest":
            argv += ["related", *(related or [])] if related else ["run", *(files or [])]
            argv += ["--run", "--reporter=json", f"--outputFile={report}", "--passWithNoTests"]
            if coverage_of:
                argv += ["--coverage.enabled", "--coverage.reportOnFailure", "--coverage.reporter=json",
                         f"--coverage.reportsDirectory={cov_dir}",
                         *[f"--coverage.include={p}" for p in coverage_of]]
        else:
            argv += ["--findRelatedTests", *(related or [])] if related else ["--runTestsByPath", *(files or [])] if files else []
            argv += ["--json", f"--outputFile={report}", "--passWithNoTests", "--ci"]
            if coverage_of:
                argv += ["--coverage", "--coverageReporters=json", f"--coverageDirectory={cov_dir}",
                         *[f"--collectCoverageFrom={p}" for p in coverage_of]]
        start = time.monotonic()
        environ = {**clean_environ(), **(env or {}), "CI": "1", "FORCE_COLOR": "0", "NO_COLOR": "1"}
        try:
            proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environ,
                                    start_new_session=True)
        except OSError as e:
            return Run(crashed=f"couldn't start the test command: {e}"), None
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop(proc)
            stdout, stderr = "", ""
        results = read_report(report, base)
        out = Run(results=results, seconds=time.monotonic() - start, timed_out=timed_out, empty=_empty_files(report, base))
        if not results and not timed_out and (proc.returncode != 0 or not os.path.exists(report)):
            tail = (stdout + stderr).strip().splitlines()[-6:]
            out.crashed = f"the test command exited {proc.returncode} without results: " + " | ".join(tail)
        elif not timed_out and proc.returncode != 0 and not out.failures:
            # it says it failed and no test did: an error outside the tests (a setup file, a browser that won't start),
            # and the files it never got to report as passed with no tests in them
            out.outside = _first_error(stdout + stderr) or f"the test command exited {proc.returncode}"
        hits = read_coverage(os.path.join(cov_dir, "coverage-final.json"), base) if coverage_of and not timed_out else None
        return out, hits


def package_of(root: str, path: str) -> str:
    """The repo-relative folder of the package whose test runner covers `path`: the nearest one with Vitest or Jest
    in its package.json or a config file of theirs. "" for the repo's root (a single package)."""
    folder = os.path.dirname(path)
    while folder:
        if has_runner(os.path.join(root, folder)):
            return folder
        folder = os.path.dirname(folder)
    return ""


def has_runner(folder: str) -> bool:
    if any(os.path.exists(os.path.join(folder, f"{name}.config.{ext}")) for name in ("vitest", "jest")
           for ext in ("ts", "mts", "cts", "js", "mjs", "cjs", "json")):
        return True
    try:
        with open(os.path.join(folder, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        return False
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    return "vitest" in deps or "jest" in deps or bool(re.search(r"\b(vitest|jest)\b", str(pkg.get("scripts", {}).get("test", ""))))


def test_packages(root: str) -> list[str]:
    """Every package with its own test runner: the root's, or a workspace's (apps/server, packages/core)."""
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "dist", "build", "coverage") and not d.startswith(".")]
        rel = os.path.relpath(folder, root)
        if rel.count(os.sep) > 3:
            dirs[:] = []
        if "package.json" in files and has_runner(folder):
            found.append("" if rel == "." else rel)
    return sorted(found) or [""]


def command_for(command: str, root: str, package: str) -> str:
    """The configured command, or the package's own copy of its runner when it has one."""
    if not package:
        return command
    runner = runner_of(command) or "vitest"
    local = os.path.join(root, package, "node_modules", ".bin", runner)
    return shlex.quote(local) if os.path.exists(local) else command


def run_packages(command: str, root: str, *, files: Optional[list[str]] = None, related: Optional[list[str]] = None,
                 coverage_of: Optional[list[str]] = None, timeout: float = 300
                 ) -> tuple[Run, Optional[dict[str, dict[str, set[int]]]]]:
    """`run`, for a repo whose packages each have their own runner: each package's files run from its folder, and the
    results come back as one run with repo paths. A single-package repo is one ordinary run."""
    groups: dict[str, dict[str, list[str]]] = {}
    if files is None and related is None:
        for package in test_packages(root):
            groups[package] = {"files": [], "related": [], "cov": []}
    for key, paths in (("files", files or []), ("related", related or []), ("cov", coverage_of or [])):
        for p in paths:
            groups.setdefault(package_of(root, p), {"files": [], "related": [], "cov": []})[key].append(p)
    if list(groups) == [""] or not groups:
        return run(command, root, files=files, related=related, coverage_of=coverage_of, timeout=timeout)
    merged, hits = Run(), None
    deadline = time.monotonic() + timeout
    for package, g in sorted(groups.items()):
        if not (g["files"] or g["related"]) and (files is not None or related is not None):
            continue
        here, cov = run(command_for(command, root, package), os.path.join(root, package),
                        files=_within(package, g["files"]) if files is not None else None,
                        related=_within(package, g["related"]) if related is not None else None,
                        coverage_of=_within(package, g["cov"]) or None, timeout=max(5.0, deadline - time.monotonic()), base=root)
        merged.results.update(here.results)
        merged.seconds += here.seconds
        merged.timed_out = merged.timed_out or here.timed_out
        merged.empty += here.empty
        merged.crashed = merged.crashed or (f"{package}: {here.crashed}" if here.crashed else None)
        merged.outside = merged.outside or (f"{package}: {here.outside}" if here.outside else None)
        if cov is not None:
            hits = {**(hits or {}), **cov}
    return merged, hits


def _within(package: str, paths: list[str]) -> list[str]:
    return [os.path.relpath(p, package or ".") for p in paths]


def _stop(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=GRACE)
    except (subprocess.TimeoutExpired, OSError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def read_report(path: str, cwd: str) -> dict[str, TestResult]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    real = os.path.realpath(cwd)
    out: dict[str, TestResult] = {}
    for suite in data.get("testResults", []):
        rel = _relative(suite.get("name", ""), real)
        cases = suite.get("assertionResults") or []
        if not cases and suite.get("status") == "failed":
            out[rel] = TestResult(rel, "error", _plain(suite.get("message", "")))
            continue
        for case in cases:
            name = " > ".join([*case.get("ancestorTitles", []), case.get("title", "")])
            nodeid = f"{rel}::{name}"
            outcome = OUTCOMES.get(case.get("status", ""), "failed")
            message = _plain("\n".join(case.get("failureMessages") or []))
            out[nodeid] = TestResult(nodeid, outcome, message, (case.get("duration") or 0) / 1000)
    return out


def _empty_files(path: str, cwd: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    real = os.path.realpath(cwd)
    return sorted(_relative(s.get("name", ""), real) for s in data.get("testResults", [])
                  if not s.get("assertionResults") and s.get("status") != "failed")


_ERROR = re.compile(r"^\s*((?:[A-Z]\w*)?Error\b.*)$", re.MULTILINE)


def _first_error(text: str) -> Optional[str]:
    m = _ERROR.search(_plain(text))
    return m.group(1).strip()[:200] if m else None


def read_coverage(path: str, cwd: str) -> Optional[dict[str, dict[str, set[int]]]]:
    """{file: {"lines": lines that start a statement, "hit": those of them that ran}}, from Istanbul's JSON."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    real = os.path.realpath(cwd)
    out: dict[str, dict[str, set[int]]] = {}
    for name, cov in data.items():
        statements = cov.get("statementMap", {})
        counts = cov.get("s", {})
        lines = {s["start"]["line"] for s in statements.values()}
        hit = {statements[k]["start"]["line"] for k, n in counts.items() if n and k in statements}
        out[_relative(cov.get("path", name), real)] = {"lines": lines, "hit": hit}
    return out


def _relative(path: str, real_cwd: str) -> str:
    full = os.path.realpath(path)
    return os.path.relpath(full, real_cwd) if full.startswith(real_cwd + os.sep) else path


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI.sub("", text)
