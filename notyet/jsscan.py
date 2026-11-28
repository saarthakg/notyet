"""Reading JavaScript and TypeScript well enough for the leftover checks, without a parser.

`scan` splits each line into its code, with string and template contents blanked (so a "debugger" or "TODO" inside a
string isn't one), and its comment text. `definitions` finds top-level functions, classes and arrow-function
constants, and whether each is exported. Regex literals are recognized by what comes before the slash, as a JavaScript
tokenizer does; it gets odd code wrong in the direction of finding nothing.
"""
import re
from dataclasses import dataclass

_REGEX_BEFORE = set("(,=:[!&|?{};+-*%<>~^") | {""}
_REGEX_WORDS = {"return", "typeof", "case", "do", "else", "in", "of", "void", "yield", "await", "delete", "throw"}


def scan(text: str) -> tuple[dict[int, str], dict[int, str]]:
    """({line: code with strings blanked}, {line: comment text}), lines counted from 1."""
    code: dict[int, list[str]] = {}
    comments: dict[int, list[str]] = {}
    line, i, n = 1, 0, len(text)
    state = "code"
    quote = ""
    braces: list[int] = []      # template nesting: brace depth at each `${`
    depth = 0
    last = ""                   # last significant code token, for regex detection

    def put(where: dict[int, list[str]], ch: str) -> None:
        where.setdefault(line, []).append(ch)

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "\n":
            if state == "line":
                state = "code"
            elif state == "string":       # unterminated: a syntax error, give up on the string
                state = "code"
            line += 1
            i += 1
            continue
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line"
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block"
                i += 2
                continue
            if ch in "'\"":
                state, quote = "string", ch
                put(code, ch)
            elif ch == "`":
                state = "template"
                put(code, ch)
            elif ch == "/" and (last in _REGEX_BEFORE or last in _REGEX_WORDS):
                state = "regex"
                put(code, ch)
            else:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    if braces and braces[-1] == depth:
                        braces.pop()
                        state = "template"
                        put(code, ch)
                        i += 1
                        continue
                    depth -= 1
                put(code, ch)
                if not ch.isspace():
                    if ch.isalnum() or ch in "_$":
                        last = (last + ch) if last and (last[-1].isalnum() or last[-1] in "_$") else ch
                    else:
                        last = ch
            i += 1
        elif state in ("line", "block"):
            if state == "block" and ch == "*" and nxt == "/":
                state = "code"
                i += 2
                continue
            put(comments, ch)
            i += 1
        elif state == "string":
            if ch == "\\":
                put(code, " ")
                put(code, " ")
                i += 2
                continue
            if ch == quote:
                state, last = "code", "a"
                put(code, ch)
            else:
                put(code, " ")
            i += 1
        elif state == "template":
            if ch == "\\":
                put(code, " ")
                put(code, " ")
                i += 2
                continue
            if ch == "`":
                state, last = "code", "a"
                put(code, ch)
            elif ch == "$" and nxt == "{":
                depth += 1
                braces.append(depth)
                state = "code"
                put(code, "$")
                put(code, "{")
                last = "{"
                i += 2
                continue
            else:
                put(code, " ")
            i += 1
        elif state == "regex":
            if ch == "\\":
                put(code, " ")
                put(code, " ")
                i += 2
                continue
            if ch == "/":
                state, last = "code", "a"
                put(code, ch)
            else:
                put(code, " ")
            i += 1
    return ({k: "".join(v) for k, v in code.items()},
            {k: re.sub(r"^\s*\*+\s?", "", "".join(v)).strip() for k, v in comments.items()})


@dataclass
class Definition:
    name: str
    line: int
    kind: str           # function | class | const
    exported: bool
    default: bool


_DEF = re.compile(r"^(export\s+(default\s+)?)?(declare\s+)?(async\s+)?"
                  r"(?:(function\*?)\s+([A-Za-z_$][\w$]*)|(abstract\s+)?(class)\s+([A-Za-z_$][\w$]*)|"
                  r"(const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(async\s+)?(\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>)")


def definitions(code: dict[int, str]) -> list[Definition]:
    """Top-level functions, classes and arrow-function constants: a definition at the start of a line, outside any
    braces."""
    out = []
    depth = 0
    for n in sorted(code):
        text = code[n]
        if depth == 0:
            m = _DEF.match(text)
            if m and not m.group(3):
                name = m.group(6) or m.group(9) or m.group(11)
                kind = "function" if m.group(5) else "class" if m.group(8) else "const"
                out.append(Definition(name, n, kind, bool(m.group(1)), bool(m.group(2))))
        depth += text.count("{") - text.count("}")
        depth = max(depth, 0)
    return out
