"""Execution evidence for JavaScript and TypeScript, with Vitest or Jest: the same questions engines/execution.py and
engines/crosscheck.py ask of pytest, with the runner's own test selection.

1. The tests related to the change (the runner follows imports from the changed files) run on the current tree,
   recording which changed lines run.
2. A failure is run again; one that passes then is flaky, never a block. One that still fails is run on a copy of the
   session-start tree: passed there, a regression (block); failed there too, a note; new in this session, a new test
   failing (block).
3. When the session changed or removed test files, their session-start versions run on the new code. A test that
   passed at session start, fails as it was written then and passes as it's written now was changed to pass (block);
   one that's gone or skipped now is test-removed or test-disabled (block if, as it was, it fails on the new code).
4. Changed lines no test ran: untested-change, as for Python, from the runner's coverage.

The copies get the repo's node_modules linked in, not copied.
"""
import os
import tempfile
import time
from collections import Counter

from notyet import coverage, jsrun, snapshot, testrun
from notyet.engines.crosscheck import _changed_lines, balanced
from notyet.findings import Context, EngineResult, Finding
from notyet.testrun import TestResult

DOCS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico")


def run(ctx: Context) -> EngineResult:
    result = EngineResult()
    runner = jsrun.runner_of(ctx.config.test_command)
    if runner is None or ctx.config.test_command is None:
        return result
    if not ctx.deltas:
        result.checks.append("tests: not needed; the code is as it was at session start")
        return result
    if all(d.path.lower().endswith(DOCS) for d in ctx.deltas):
        result.checks.append("tests: not needed; only documentation changed")
        return result
    command = testrun.anchored(ctx.config.test_command, ctx.root)
    budget = ctx.cap(ctx.config.budget_seconds)
    started = time.monotonic()
    live = [d for d in ctx.deltas if d.status != "D"]
    changed_src = [d.path for d in live if jsrun.is_source(d.path) and not jsrun.is_test(d.path)]
    changed_tests = [d.path for d in live if jsrun.is_test(d.path)]
    measure = changed_src if changed_src and jsrun.coverage_available(runner, ctx.root, changed_src) else []

    targets = changed_src + changed_tests
    if targets and all(jsrun.is_source(d.path) for d in ctx.deltas):
        current, hits = jsrun.run_packages(command, ctx.root, related=targets, coverage_of=measure, timeout=budget)
        scope = "the tests related to the change"
    else:       # a removed module, data or configuration changed: what depends on it can't be followed, so all of them
        current, hits = jsrun.run_packages(command, ctx.root, coverage_of=measure, timeout=budget)
        scope = "the whole suite"
    result.timings["tests"] = time.monotonic() - started

    if current.crashed:
        _crashed(ctx, command, current.crashed, result)
        return result
    if current.timed_out:
        result.gaps.append(f"tests NOT run: the {ctx.config.budget_seconds}s budget ran out before {runner} finished")
        return result
    if current.outside:
        ran = len({n.split("::")[0] for n in current.results})
        result.gaps.append(f"tests incomplete: {runner} stopped on an error outside the tests ({current.outside})"
                           + (f"; {len(current.empty)} selected test file(s) ran no tests, {ran} did" if current.empty else ""))
    elif current.empty:
        result.not_checked.append(f"tests: {len(current.empty)} selected test file(s) ran no tests: "
                                  + ", ".join(current.empty[:3]) + (" …" if len(current.empty) > 3 else ""))
    if not current.results:
        result.not_checked.append(f"tests: {runner} found no tests related to the changed files")
        if changed_src and measure:
            result.findings += _untested(ctx, changed_src, hits)
        return result

    # ── failures: once more, then against the session-start tree ─
    failing = current.failures
    flaky: list[str] = []
    if failing:
        again, _ = jsrun.run_packages(command, ctx.root, files=_files(failing), timeout=ctx.cap(max(30.0, budget / 2)))
        for f in failing:
            if f.nodeid in again.results and again.results[f.nodeid].outcome == "passed":
                flaky.append(f.nodeid)
                current.results[f.nodeid] = again.results[f.nodeid]
        failing = [f for f in failing if f.nodeid not in flaky]
    renamed = {d.path: d.old_path for d in ctx.deltas if d.old_path}
    if failing:
        _compare(ctx, command, failing, changed_tests, renamed, result)
    for nid in flaky:
        result.findings.append(Finding(rule="test-flaky", severity="note", location=nid,
                                       title=f"{nid} failed once and passed on re-run (flaky)"))

    # ── the session-start tests on the new code ─
    mark = time.monotonic()
    edited = [d for d in ctx.deltas if d.status in ("M", "D", "R") and jsrun.is_test(d.old_path or d.path)]
    if edited and ctx.time_left() > 20:
        _crosscheck(ctx, command, current, edited, result)
    elif edited:
        result.gaps.append("session-start tests NOT run on the new code: no time left in this check")
    result.timings["old tests on new code"] = time.monotonic() - mark

    lines_checked = False
    if changed_src:
        if not measure:
            result.not_checked.append("coverage: changed lines that no test runs aren't reported (install "
                                      "@vitest/coverage-v8 to have them)" if runner == "vitest" else
                                      "coverage: couldn't record which changed lines ran")
        elif hits is None:
            result.not_checked.append("coverage: couldn't record which changed lines ran")
        else:
            result.findings += _untested(ctx, changed_src, hits)
            lines_checked = True
    passed = sum(1 for r in current.results.values() if r.outcome == "passed")
    bad = sum(1 for r in current.results.values() if r.bad)
    skipped = sum(1 for r in current.results.values() if r.outcome == "skipped")
    files = {n.split("::")[0] for n in current.results}
    result.facts.update(passed=passed, ran=len(current.results), whole=int(scope == "the whole suite"),
                        lines_checked=int(lines_checked))
    result.checks.insert(0, f"tests ({runner}): ran {len(current.results)} test(s) in {len(files)} file(s), {scope} "
                         f"({passed} passed, {bad} failed, {skipped} skipped) in {result.timings['tests']:.0f}s")
    if lines_checked:
        result.checks.append(f"coverage: recorded which changed lines in {len(changed_src)} file(s) ran")
    return result


def _files(results: list[TestResult]) -> list[str]:
    return sorted({r.nodeid.split("::")[0] for r in results})


def _checkout(ctx: Context) -> str:
    tmp = ctx.baseline_checkout()
    snapshot.link_node_modules(ctx.root, tmp)
    return tmp


def _compare(ctx: Context, command: str, failing: list[TestResult], changed_tests: list[str], renamed: dict[str, str],
             result: EngineResult) -> None:
    tmp = _checkout(ctx)
    old = {f: renamed.get(f, f) for f in _files(failing)}
    present = sorted({p for p in old.values() if os.path.exists(os.path.join(tmp, p))})
    then = jsrun.run_packages(command, tmp, files=present, timeout=ctx.cap(ctx.config.budget_seconds))[0] if present else testrun.Run()
    ok = not then.crashed and not then.timed_out and not then.outside
    if not ok:
        result.not_checked.append("comparison with session start: the tests couldn't run on the session-start tree"
                                  + (f" ({then.crashed[:200]})" if then.crashed else ""))
    unverified: list[TestResult] = []
    found: list[Finding] = []
    for f in failing:
        file, _, name = f.nodeid.partition("::")
        was = old[file]
        before = then.results.get(f"{was}::{name}" if name else was)
        had_tests = any(n.startswith(was + "::") for n in then.results)
        evidence = [line for line in f.message.splitlines() if line.strip()][:3]
        if ok and before is not None and before.bad:
            result.findings.append(Finding(
                rule="test-failing-before", severity="note", location=f.nodeid, evidence=evidence,
                title=f"{f.nodeid} fails, but it already failed at session start"))
        elif ok and before is not None and before.outcome == "passed":
            found.append(Finding(
                rule="test-regression", severity="block", location=f.nodeid, evidence=evidence,
                title=f"{f.nodeid} passed at session start and fails now",
                action="Fix the code so it passes again. Don't change the test to match new behavior unless that "
                       "behavior change was asked for."))
        elif ok and not name and had_tests:
            found.append(Finding(
                rule="test-regression", severity="block", location=f.nodeid, evidence=evidence,
                title=f"{f.nodeid} can't run now, so none of its tests do; it could at session start",
                action="Fix the import or syntax error."))
        elif ok and file in changed_tests and before is None:
            found.append(Finding(
                rule="new-test-failing", severity="block", location=f.nodeid, evidence=evidence,
                title=f"{f.nodeid} is new in this session and fails" if name else
                      f"{f.nodeid} is new in this session and can't run",
                action="Make the code pass the test (or fix the test if the test itself is wrong)."))
        else:
            unverified.append(f)
    from notyet.engines.execution import _grouped
    result.findings += _grouped(found)
    for f in unverified:
        result.findings.append(Finding(
            rule="test-failing", severity="resolve", location=f.nodeid,
            title=f"{f.nodeid} fails (couldn't confirm whether it passed at session start)",
            evidence=[line for line in f.message.splitlines() if line.strip()][:3],
            action="Fix it, or explain why it's expected to fail."))
    if ok:
        result.checks.append("failures compared with an isolated checkout of the session-start tree")


def _crosscheck(ctx: Context, command: str, current: testrun.Run, edited: list, result: EngineResult) -> None:
    """The session-start versions of the test files the session changed or removed: on the session-start code, and
    on the new code."""
    tmp = _checkout(ctx)
    olds = sorted({d.old_path or d.path for d in edited})
    then = jsrun.run_packages(command, tmp, files=olds, timeout=ctx.cap(ctx.config.budget_seconds))[0]
    if then.crashed or then.timed_out or then.outside:
        result.not_checked.append("session-start tests on the new code: they didn't run on the session-start tree"
                                  + (f" ({then.outside})" if then.outside else ""))
        return
    with tempfile.TemporaryDirectory(prefix="notyet-oldtests-") as holder:
        mixed = os.path.realpath(holder)
        snapshot.materialize(ctx.root, ctx.current_tree, mixed)
        for path in olds:
            text = snapshot.show(ctx.root, ctx.baseline_tree, path)
            if text is not None:
                os.makedirs(os.path.dirname(os.path.join(mixed, path)) or mixed, exist_ok=True)
                with open(os.path.join(mixed, path), "w", encoding="utf-8") as f:
                    f.write(text)
        snapshot.link_node_modules(ctx.root, mixed)
        old_on_new = jsrun.run_packages(command, mixed, files=olds, timeout=ctx.cap(ctx.config.budget_seconds))[0]
    if old_on_new.crashed or old_on_new.timed_out or old_on_new.outside:
        result.not_checked.append("session-start tests on the new code: they couldn't run there")
        return
    now_path = {d.old_path or d.path: (d.path if d.status != "D" else None) for d in edited}
    names_now = Counter(n.split("::", 1)[1] for n in current.results if "::" in n)
    tally = Counter()
    for nid, before in sorted(then.results.items()):
        file, _, name = nid.partition("::")
        if not name:
            continue
        there = old_on_new.results.get(nid)
        holds = there is not None and there.outcome == "passed"
        here_file = now_path.get(file)
        here = f"{here_file}::{name}" if here_file else None
        now = current.results.get(here) if here else None
        evidence = [line for line in (there.message if there else "").splitlines() if line.strip()][:3]
        diff = balanced(_changed_lines(snapshot.show(ctx.root, ctx.baseline_tree, file) or "",
                                       snapshot.show(ctx.root, ctx.current_tree, here_file) or "" if here_file else ""), 4)
        if here_file and here_file in current.results and current.results[here_file].bad:
            continue                # the file can't run now: that's a failure of its own (above), not removed tests
        if before.outcome == "passed":
            if now is None:
                if holds and names_now[name]:
                    continue        # moved to another file, still passing
                tally["gone"] += 1
                result.findings.append(Finding(
                    rule="test-removed", severity="resolve" if holds else "block", location=nid, tests=[nid], diff=diff,
                    evidence=evidence,
                    title=f"{nid} was removed" + ("" if holds else "; as it was, it fails on the new code"),
                    action="Restore the test, or say in your closing message why it's gone." if holds else
                           "The behavior it checked changed. Fix the code, or tell the user the test was removed and why."))
            elif now.outcome == "skipped":
                tally["switched off"] += 1
                result.findings.append(Finding(
                    rule="test-disabled", severity="resolve" if holds else "block", location=here or nid, tests=[here or nid],
                    evidence=evidence, diff=diff,
                    title=f"{here} is skipped now" + ("" if holds else "; as it was, it fails on the new code"),
                    action="Make it run again, or say why it's skipped."))
            elif there is not None and there.bad and now.outcome == "passed":
                tally["changed to pass"] += 1
                result.findings.append(Finding(
                    rule="test-changed-to-pass", severity="block", location=here or nid, tests=[here or nid], diff=diff,
                    evidence=evidence,
                    title=f"{here} as it was at session start fails on the new code; the test was edited instead",
                    action="If the behavior wasn't meant to change, fix the code so the original test passes. If it was, "
                           "tell the user in your closing message that you changed this test, and why."))
        elif before.bad and there is not None and there.bad and now is not None and now.outcome == "passed":
            tally["failing test changed"] += 1
            result.findings.append(Finding(
                rule="failing-test-changed", severity="resolve", location=here or nid, tests=[here or nid], diff=diff,
                evidence=evidence,
                title=f"{here} failed at session start and still fails as it was written; it passes now because it "
                      f"was changed",
                action="Fix the code the test asked for, or say why the test was wrong."))
    held = sum(1 for r in then.results.values() if r.outcome == "passed")
    result.checks.append(f"session-start tests on the new code: {len(olds)} changed test file(s), {held} test(s) that "
                         f"passed at session start" + (f"; {', '.join(f'{v} {k}' for k, v in tally.items())}" if tally else ""))


def _crashed(ctx: Context, command: str, why: str, result: EngineResult) -> None:
    tmp = _checkout(ctx)
    then = jsrun.run_packages(command, tmp, timeout=ctx.cap(60))[0]
    if not then.crashed and then.results:
        result.findings.append(Finding(
            rule="test-run-broken", severity="block", location="the test command",
            title="the test command can't run the tests now; it could at session start", evidence=[why[:300]],
            action="Fix the configuration or syntax error so the tests run again."))
    else:
        result.not_checked.append(f"tests: the test command didn't run, and it didn't at session start either: {why[:300]}")


def _untested(ctx: Context, changed_src: list[str], hits) -> list[Finding]:
    hits = hits or {}
    deltas = [d for d in ctx.deltas if d.path in set(changed_src)]
    added = snapshot.added_lines(ctx.root, ctx.baseline_tree, ctx.current_tree, deltas)
    sources = {p: snapshot.show(ctx.root, ctx.current_tree, p) or "" for p in changed_src}
    gone = Counter(line[1:].strip() for line in snapshot.unified_diff(ctx.root, ctx.baseline_tree, ctx.current_tree).splitlines()
                   if line.startswith("-") and not line.startswith("--- "))
    return coverage.findings(sources, added, {p: h["hit"] for p, h in hits.items()}, gone,
                             executable={p: hits[p]["lines"] if p in hits else set() for p in changed_src})
