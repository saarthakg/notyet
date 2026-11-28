"""Static evidence for TypeScript and JavaScript: what the session added to tsc's and ESLint's output, and the
suppressions it added (`// @ts-ignore`, `// @ts-expect-error`, `// eslint-disable...`, `as any`).

As for ruff and pyright (engines/static.py): each tool runs on a copy of the session-start tree and on a copy of the
current tree, both with the session-start configuration and the repo's node_modules linked in, and only diagnostics
the session introduced are reported. tsc checks whole projects, so it runs once per tsconfig.json that's nearest to a
changed file: a changed signature breaks its callers in the same project.
"""
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath

from notyet import jsscan, snapshot
from notyet.engines.static import Diagnostic, _findings, _introduced, _suppressions
from notyet.engines.jsfinish import is_test_side
from notyet.findings import Context, EngineResult

SUPPRESSION = re.compile(r"^(@ts-ignore|@ts-nocheck|@ts-expect-error|eslint-disable(?:-next-line|-line)?)\b")
ANY_CAST = re.compile(r"\bas\s+any\b")
CONFIG = re.compile(r"(^|/)(tsconfig[\w.-]*\.json|eslint\.config\.[mc]?[jt]s|\.eslintrc(\.\w+)?|package\.json)$")
TSC_LINE = re.compile(r"^(.+?)\((\d+),(\d+)\): error (TS\d+): (.*)$")


def run(ctx: Context, deltas: list, result: EngineResult) -> None:
    added = snapshot.added_lines(ctx.root, ctx.baseline_tree, ctx.current_tree, deltas)
    source = [d for d in deltas if not is_test_side(d.path)]
    result.findings += _suppressions(ctx, source, added, reader=suppressions, mark="")
    tools = [t for t in ("tsc", "eslint") if getattr(ctx.config, t, None)]
    if not tools:
        return
    started = time.monotonic()
    renamed = {d.path: d.old_path for d in deltas if d.old_path}
    with tempfile.TemporaryDirectory(prefix="notyet-jsstatic-") as tmp:
        tmp = os.path.realpath(tmp)
        before_dir, after_dir = os.path.join(tmp, "before"), os.path.join(tmp, "after")
        snapshot.materialize(ctx.root, ctx.baseline_tree, before_dir)
        snapshot.materialize(ctx.root, ctx.current_tree, after_dir)
        for d in (before_dir, after_dir):
            snapshot.link_node_modules(ctx.root, d)
        tampered = _use_baseline_configs(ctx, after_dir)
        if tampered:
            result.advice.append(f"TypeScript/ESLint config changed this session ({', '.join(tampered[:3])}); "
                                 f"the static checks used the session-start version")
        for tool in tools:
            remaining = ctx.config.static_budget_seconds - (time.monotonic() - started)
            if remaining <= 1:
                result.not_checked.append(f"{tool}: the {ctx.config.static_budget_seconds}s static budget ran out")
                continue
            now_files = [d.path for d in deltas]
            if tool == "tsc":
                projects = sorted({p for p in (_project(after_dir, d.path) for d in deltas) if p is not None})
                jobs: list[tuple[str, str]] = [(tool, p) for p in projects]
                what = f"{len(projects)} project(s)"
            else:
                jobs = [(tool, "")]
                what = f"{len(now_files)} file(s)"
            before: list[Diagnostic] = []
            after: list[Diagnostic] = []
            error = None
            for _, project in jobs:
                with ThreadPoolExecutor(2) as pool:
                    if tool == "tsc":
                        a = pool.submit(_tsc, ctx, after_dir, project, remaining)
                        b = pool.submit(_tsc, ctx, before_dir, project, remaining) if os.path.isdir(
                            os.path.join(before_dir, project or ".")) else None
                    else:
                        then_files = [renamed.get(p, p) for p in now_files]
                        a = pool.submit(_eslint, ctx, after_dir, now_files, remaining)
                        b = pool.submit(_eslint, ctx, before_dir,
                                        [p for p in then_files if os.path.exists(os.path.join(before_dir, p))], remaining)
                    got_after, err_after = a.result()
                    got_before, err_before = b.result() if b else ([], None)
                error = error or err_after or err_before
                after += got_after
                before += got_before
            if error:
                result.not_checked.append(f"{tool}: {error}")
                continue
            back = {old: new for new, old in renamed.items()}
            before = [Diagnostic(back.get(d.path, d.path), d.line, d.code, d.message) for d in before]
            new = _introduced(before, after, added)
            result.findings += _findings(tool, new)
            result.checks.append(f"{tool}: {len(new)} new diagnostic(s) in {what} compared with session start")


def suppressions(source: str) -> list[tuple[int, str, str]]:
    """(line, kind, the line's text): suppression comments, and `as any` casts in code (not in strings)."""
    lines = source.splitlines()
    code, comments = jsscan.scan(source)
    out = []
    for n, text in comments.items():
        m = SUPPRESSION.match(text)
        if m and n <= len(lines):
            out.append((n, f"// {m.group(1)}", lines[n - 1].strip()))
    for n, text in code.items():
        for _ in ANY_CAST.finditer(text):
            if n <= len(lines):
                out.append((n, "as any", lines[n - 1].strip()))
    return sorted(out)


def _project(checkout: str, path: str) -> str | None:
    """The folder of the tsconfig.json nearest to `path` in the checkout ("" for the root), or None."""
    folder = PurePosixPath(path).parent
    while True:
        if os.path.exists(os.path.join(checkout, str(folder), "tsconfig.json")):
            return "" if str(folder) == "." else str(folder)
        if str(folder) in (".", ""):
            return None
        folder = folder.parent


def _argv(ctx: Context, tool: str) -> list[str]:
    argv = shlex.split(getattr(ctx.config, tool))
    if argv and not os.path.isabs(argv[0]) and os.path.exists(os.path.join(ctx.root, argv[0])):
        argv[0] = os.path.join(ctx.root, argv[0])
    return argv


def _tsc(ctx: Context, cwd: str, project: str, timeout: float):
    argv = _argv(ctx, "tsc") + ["--noEmit", "--pretty", "false", "-p", os.path.join(project or ".", "tsconfig.json")]
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], f"timed out after {timeout:.0f}s"
    except OSError as e:
        return [], f"couldn't run it ({e})"
    found = []
    for line in proc.stdout.splitlines():
        m = TSC_LINE.match(line.strip())
        if m:
            raw = m.group(1)        # relative to where tsc runs: the copy's root
            path = os.path.relpath(os.path.realpath(raw), cwd) if os.path.isabs(raw) else os.path.normpath(raw)
            found.append(Diagnostic(path, int(m.group(2)), m.group(4), m.group(5)))
    if proc.returncode not in (0, 1, 2) and not found:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        return [], f"exited {proc.returncode}: " + " | ".join(tail)
    if proc.returncode != 0 and not found and (proc.stdout + proc.stderr).strip():
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-2:]
        return [], "failed without diagnostics: " + " | ".join(tail)
    return found, None


def _eslint(ctx: Context, cwd: str, files: list[str], timeout: float):
    if not files:
        return [], None
    argv = _argv(ctx, "eslint") + ["--format", "json", "--no-warn-ignored", *files]
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], f"timed out after {timeout:.0f}s"
    except OSError as e:
        return [], f"couldn't run it ({e})"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
        return [], f"exited {proc.returncode} without JSON output: " + " | ".join(tail)
    found = []
    for report in data:
        path = os.path.relpath(os.path.realpath(report.get("filePath", "")), cwd)
        for m in report.get("messages", []):
            found.append(Diagnostic(path, m.get("line", 0), m.get("ruleId") or ("syntax" if m.get("fatal") else "eslint"),
                                    m.get("message", "")))
    return found, None


def _use_baseline_configs(ctx: Context, after_dir: str) -> list[str]:
    """Put the session-start versions of tsconfig, ESLint config and package.json files back in the current copy."""
    changed = []
    for d in ctx.deltas:
        for path in {d.path, d.old_path or d.path}:
            if not CONFIG.search(path):
                continue
            then = snapshot.show(ctx.root, ctx.baseline_tree, path)
            target = os.path.join(after_dir, path)
            if then is None:
                if os.path.exists(target):
                    os.remove(target)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8") as f:
                    f.write(then)
            changed.append(path)
    return sorted(set(changed))
