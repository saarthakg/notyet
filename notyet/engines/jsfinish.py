"""Unfinished work in JavaScript and TypeScript the session added: engines/finish.py's checks, read with jsscan.

- debugger statements, anywhere;
- debug output in source: `console.debug`, `.dir`, `.trace`, `.table`; a `console.log` in a module that has a logger,
  or one that dumps ("debug ...", ">>>", `JSON.stringify(...)`);
- new TODO / FIXME / XXX / HACK comments;
- placeholders: `throw new Error("not implemented")` and the comments models put where they left code out;
- commented-out code: two or more added `//` lines in a row that read as code;
- code nothing calls: a new top-level function, class or arrow-function constant in source whose name appears nowhere
  else. An exported one that only tests use is shown to the user. A module that an index re-exports with
  `export * from` is API, and so is anything package.json names as an entry point; default exports aren't looked at.
"""
import json
import os
import re
from collections import Counter
from pathlib import PurePosixPath

from notyet import jsrun, jsscan, snapshot
from notyet.findings import Context, Finding

DEBUGGER = re.compile(r"(?<![\w$.])debugger\b")
NOISY = re.compile(r"\bconsole\.(debug|dir|trace|table)\s*\(")
LOG = re.compile(r"\bconsole\.log\s*\(")
DUMP = re.compile(r"""console\.log\(\s*(["'`]\s*(debug|DEBUG|>>>|---|\*\*\*|XXX|here|HERE)|JSON\.stringify\()""")
LOGGER = re.compile(r"""\b(logger|log)\.(info|warn|error|debug)\(|from\s+["'](winston|pino|log4js|loglevel|debug|consola)["']|"""
                    r"""require\(["'](winston|pino|log4js|loglevel|debug)["']\)""")
MARKER = re.compile(r"(TODO|FIXME|XXX|HACK)\b")
NOT_IMPLEMENTED = re.compile(r"""throw\s+new\s+\w*Error\(\s*["'`]\s*(not\s+(yet\s+)?implemented|unimplemented|todo)\b""",
                             re.IGNORECASE)
CODEY = re.compile(r"^(const|let|var|return|if|else|for|while|import|export|await|function|class|throw|try|switch)\b|"
                   r"[;{}]\s*$|^[\w$.\[\]]+\(.*\)\s*;?$|^[\w$.\[\]]+\s*[+\-*/]?=[^=>]")
TEST_DIRS = {"test", "tests", "__tests__", "__mocks__", "e2e", "spec", "fixtures", "integration"}


def is_test_side(path: str) -> bool:
    return jsrun.is_test(path) or bool(TEST_DIRS & set(PurePosixPath(path).parts[:-1]))


def leftovers(ctx: Context, deltas: list) -> dict[str, list[tuple[str, int, str]]]:
    from notyet.engines.finish import ELISION
    added = snapshot.added_lines(ctx.root, ctx.baseline_tree, ctx.current_tree, deltas)
    found: dict[str, list[tuple[str, int, str]]] = {}
    for d in deltas:
        text = snapshot.show(ctx.root, ctx.current_tree, d.path)
        if text is None or d.path not in added:
            continue
        before = snapshot.show(ctx.root, ctx.baseline_tree, d.old_path or d.path) or ""
        lines = text.splitlines()
        gained = Counter(x.strip() for x in lines) - Counter(x.strip() for x in before.splitlines())
        code, comments = jsscan.scan(text)
        test_side = is_test_side(d.path)
        logs = bool(LOGGER.search(text))
        run: list[tuple[int, str]] = []
        examples = False
        for n in sorted(added[d.path]) + [None]:
            if n is None or n > len(lines) or gained[lines[n - 1].strip()] <= 0:
                _commented(d.path, run, found)
                run, examples = [], False
                continue
            raw, here, comment = lines[n - 1], code.get(n, ""), comments.get(n, "")
            kind = None
            if DEBUGGER.search(here):
                kind = "debugger-left"
            elif comment and MARKER.match(comment):
                kind = "todo-added"
            elif comment and ELISION.match("# " + comment):
                kind = "placeholder"
            elif not test_side and NOT_IMPLEMENTED.search(raw) and "throw" in here:
                kind = "placeholder"
            elif not test_side and (NOISY.search(here) or (LOG.search(here) and (logs or DUMP.search(raw)))):
                kind = "debug-print"
            if kind:
                gained[raw.strip()] -= 1
                found.setdefault(kind, []).append((d.path, n, raw.strip()[:140]))
            if comment and not here.strip() and not MARKER.match(comment) and raw.lstrip().startswith("//"):
                if not run and (examples or comments.get(n - 1, "").rstrip().endswith(":")):
                    examples = True     # examples a comment introduces ("such as:"), not code left in
                    continue
                run.append((n, comment))
            else:
                _commented(d.path, run, found)
                run, examples = [], False
    return found


def _commented(path: str, run: list[tuple[int, str]], found: dict) -> None:
    """A run of added `//` lines, every one of which reads as code, and not examples a comment introduces ("such as:")."""
    consecutive: list[tuple[int, str]] = []
    examples = False
    for n, text in run + [(-1, "")]:
        codey = n > 0 and bool(CODEY.search(text.strip()))
        if codey and examples:
            continue
        examples = text.rstrip().endswith(":")
        if consecutive and codey and n == consecutive[-1][0] + 1:
            consecutive.append((n, text))
            continue
        if len(consecutive) >= 2:
            found.setdefault("commented-out-code", []).append(
                (path, consecutive[0][0], " / ".join(t.strip() for _, t in consecutive)[:140]))
        consecutive = [(n, text)] if codey else []


def unwired(ctx: Context, deltas: list) -> list[Finding]:
    from notyet.engines.finish import _uses
    added = snapshot.added_lines(ctx.root, ctx.baseline_tree, ctx.current_tree, deltas)
    entries = _entry_points(ctx.root)
    reexported = _star_exported(ctx)
    new: list[tuple[str, jsscan.Definition]] = []
    for d in deltas:
        path = d.path
        if is_test_side(path) or re.search(r"\.config\.[mc]?[jt]s$", path) or path in entries or path not in added:
            continue
        text = snapshot.show(ctx.root, ctx.current_tree, path) or ""
        old = {x.name for x in jsscan.definitions(jsscan.scan(snapshot.show(ctx.root, ctx.baseline_tree, d.old_path or path) or "")[0])}
        stem = PurePosixPath(path).with_suffix("").as_posix()
        for x in jsscan.definitions(jsscan.scan(text)[0]):
            if x.line in added[path] and x.name not in old and not x.default and not (x.exported and stem in reexported):
                new.append((path, x))
    if not new:
        return []
    uses = _uses(ctx, {x.name for _, x in new})
    out = []
    for path, x in new:
        elsewhere = [(p, n) for p, n in uses.get(x.name, []) if not (p == path and n == x.line)]
        product = [(p, n) for p, n in elsewhere if not is_test_side(p)]
        what = f"{'class' if x.kind == 'class' else 'function'} {x.name}"
        if not elsewhere:
            out.append(Finding(
                rule="unwired-code", severity="resolve", location=f"{path}:{x.line}",
                title=f"new {what} ({path}:{x.line}) isn't used anywhere",
                action="Call it where it's needed, or remove it if it isn't.", key=f"{path}|{x.name}"))
        elif not product:
            tests = sorted({p for p, _ in elsewhere})
            out.append(Finding(
                rule="only-tests-use", severity="resolve", location=f"{path}:{x.line}",
                title=f"new {what} ({path}:{x.line}) is used only by tests",
                evidence=[f"used in {', '.join(tests[:3])}" + (f" and {len(tests) - 3} more" if len(tests) > 3 else "")],
                action="If something in the product should call it, connect it; if it's API for others, say so.",
                key=f"{path}|{x.name}"))
    return out


def _entry_points(root: str) -> set[str]:
    """Files package.json names (main, module, types, bin, exports): what they export is the package's API."""
    try:
        with open(os.path.join(root, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        return set()
    found: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, str):
            found.add(os.path.normpath(value).removeprefix("./"))
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
    for key in ("main", "module", "types", "bin", "exports"):
        walk(pkg.get(key))
    # a built entry (dist/index.js) stands for its source (src/index.ts)
    return found | {re.sub(r"^(dist|build|lib|out)/", "src/", re.sub(r"\.(d\.ts|[mc]?js)$", ".ts", p)) for p in found}


def _star_exported(ctx: Context) -> set[str]:
    """Modules some file re-exports whole (`export * from "./calc"`), as repo paths without their extension."""
    try:
        files = snapshot.git(ctx.root, "-c", "grep.fullName=false", "grep", "-l", "-I", "-E", r"export \* (as \w+ )?from",
                             ctx.current_tree, "--", "*.ts", "*.tsx", "*.js", "*.mjs", "*.cjs", "*.mts", "*.cts", "*.jsx").splitlines()
    except snapshot.GitError:
        files = []
    found: set[str] = set()
    for f in files:
        f = f.split(":", 1)[-1]
        text = snapshot.show(ctx.root, ctx.current_tree, f) or ""
        for m in re.finditer(r"""export \* (?:as \w+ )?from\s+["'](\.[^"']+)["']""", text):
            target = os.path.normpath(os.path.join(os.path.dirname(f), m.group(1)))
            found.add(re.sub(r"\.(ts|tsx|js|mjs|cjs|mts|cts|jsx)$", "", target))
            found.add(target + "/index")
    return found
