#!/usr/bin/env python3
"""verify-tree's guard of the unit tier: a test that starts a child process is a daily test.

Fails naming every `#[test]` function that is not `#[ignore]`d and starts a process, directly or through a helper
function of the same file. A function starts one when its body:
- runs a built `Command`: `.spawn()` (a thread's `spawn` takes its closure, so an empty one is a process's), or
  `.output()` / `.status()` in a file that names `Command` and a body that builds one (`Command`, `.arg(`, `.args(`,
  `.env(`, `.current_dir(`), as other types have methods of those two names (a status effect's `.status()`);
  a finish on an explicitly Command-typed parameter, a bare same-file Command-returning helper, or a local
  bound from one of those or `Command::new` also counts (shadowing bindings are followed), as does a UFCS
  finish `Command::output(&mut ...)` / `Command::status(&mut ...)` / `Command::spawn(&mut ...)`;
- calls a helper listed in tools/ci/process-spawns.txt (one file: a helper in another file or package that starts a
  process; a `use ... as` alias of one, or of a prefix of one (`use crate::Hardware as Hw; Hw::detect()`),
  counts too);
- calls a function of the same file that starts one (bare, `self.`, `Self::`, `super::` or `Type::`), until nothing
  changes.
Starting a process on a loaded machine can take ten times its measured time (cargo-horizon-mod's internals test:
0.5 s measured, 5.47 s on the runner), so the daily run, not `verify`, runs these tests. Move one with
`#[ignore = "daily"]` and its row, `python3 tools/ci/move_to_daily.py apply LIST`, reason `child-process`.

Limits (tools/ci/rust_tests.py reads the source, it does not compile it): calls are matched by name, so a
same-file helper `new` that starts a process also matches another type's `new(` in that file; a helper in another
file is followed only through the list, and a call through a trait object, a stored closure or a macro is not
followed. A local bound only by a pattern (a `for`/`match`/closure binding without a `Command` annotation, or
a destructuring `let`) is not tracked as a `Command`, and a `Command` type alias's UFCS finish is not followed.
A Windows-only test (`#[cfg(windows)]`) is not checked: `verify` runs on Linux, the Windows jobs run it. The
launcher (its own workspace) is not read: its process-starting `tests/` targets run in its Windows jobs. Builds
nothing.

Usage: check_process_tests.py [--list]   (--list: tab-separated `path line test packages how` of every offender)
"""
import itertools
import re
import subprocess
import sys
import tomllib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.ci import check_game_boot_tests, rust_tests  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SPAWNS = Path(__file__).with_name("process-spawns.txt")
SPAWN = re.compile(r"\.\s*spawn\s*\(\s*\)")
FINISH = re.compile(r"\.\s*(?:output|status)\s*\(\s*\)")
BUILDS = re.compile(r"\bCommand\b|\.\s*(?:args?|env|current_dir)\s*\(")
COMMAND = re.compile(r"\bCommand\b")
COMMAND_TYPE = r"(?:(?:(?:std|tokio)\s*::\s*)?process\s*::\s*)?Command"
COMMAND_PARAM = re.compile(r"\s*(?:mut\s+)?([A-Za-z_]\w*)\s*:\s*"
                           r"(?:&\s*(?:'\w+\s+)?(?:mut\s+)?)?" + COMMAND_TYPE + r"\s*")
COMMAND_RETURN = re.compile(r"\s*->\s*" + COMMAND_TYPE + r"\s*(?:where\b.*)?", re.S)
SIGNATURE_DELIMITERS = re.compile(r"->|[<>(){},\[\]]")
GROUP_END = {"<": ">", "(": ")", "[": "]", "{": "}"}
CALL_ARGS = r"\s*(?:::\s*<[^(){};]*>\s*)?\("
FINISH_METHODS = frozenset({"output", "status", "spawn"})
# Command builder methods returning `&mut Self`, so a finish may follow them in a chain.
BUILDER_METHODS = frozenset({"arg", "args", "env", "env_clear", "env_remove", "current_dir",
                             "stdin", "stdout", "stderr"})
UFCS_FINISH = re.compile(r"(?<![\w$:.])(?:<\s*)?(?:::)?\s*(?:(?:std|tokio)\s*::\s*)?(?:process\s*::\s*)?"
                         r"Command\s*>?\s*::\s*(?:output|status|spawn)\s*\(\s*&mut\b")
UFCS_ANY = re.compile(r"\bCommand\s*>?\s*::\s*(?:output|status|spawn)\s*\(")
TOKEN = re.compile(r"(?:r#)?[A-Za-z_]\w*|::|=>|->|==|!=|<=|>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<|>>|&&|\|\|"
                   r"|\.\.=|\.\.|[{}()\[\];,.:=<>+\-*/%&|^!?'#@$]")
IDENT = re.compile(r"[A-Za-z_]\w*\Z")
KEYWORDS = frozenset({"as", "async", "await", "box", "break", "const", "continue", "crate", "dyn", "else",
                      "enum", "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop", "match",
                      "mod", "move", "mut", "pub", "ref", "return", "self", "Self", "static", "struct",
                      "super", "trait", "true", "try", "type", "union", "unsafe", "use", "where", "while",
                      "yield"})
# Tokens a closure parameter list may follow (an expression position, not a bitwise-or or match pattern).
CLOSURE_PREV = frozenset({"=", "(", ",", "{", "}", ";", "=>", "[", "?", ":", "&&", "||", "!", "&", "*", "+",
                          "-", "/", "%", "<", ">", "==", "!=", "<=", ">=", "..", "..=", "|", "if", "while",
                          "match", "else", "in", "as", "move", "return"})
COMMAND_ANNOTATION = re.compile(r"\s*(?:&\s*(?:'\s*\w+\s+)?(?:mut\s+)?)?" + COMMAND_TYPE + r"\s*")

# Kept unblanked by rust_tests.functions(keep=...), so `#[cfg(target_os = "windows")]` is seen.
WINDOWS = frozenset({"windows"})
WINDOWS_ONLY = re.compile(r"#\s*\[\s*cfg\s*\(\s*(?:windows|target_os\s*=\s*\"windows\")\s*\)\s*\]")
# Any attribute `Function.is_test` accepts. A file without one has no test to report, and is not parsed.
TEST_HINT = re.compile(r"#\s*\[\s*(?:\w+\s*::\s*)*test\b")
# The crates/horizon-client tree also builds horizon-client-lib (its [lib] path reaches into it).
SHARED = {"crates/horizon-client": ("horizon-client", "horizon-client-lib")}


def spawn_names(path=SPAWNS):
    """The listed process-starting helpers (`Type::function`, `module::function` or `function`); `#` starts a
    comment."""
    names = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        entry = line.split("#", 1)[0].strip()
        if entry and not re.fullmatch(r"(?:[A-Za-z_]\w*::)*[A-Za-z_]\w*", entry):
            sys.exit(f"{path.name}:{number}: expected a function name or `Type::function`, found {entry!r}")
        names += [entry] if entry else []
    return names


def signature_group_end(text, start):
    """The end of a balanced signature group, or None for unsupported/unbalanced input."""
    stack = [GROUP_END[text[start]]]
    for match in SIGNATURE_DELIMITERS.finditer(text, start + 1):
        token = match[0]
        if token in ("->", ",") or (token in ("<", ">") and "}" in stack):
            continue  # arrows are not closers; angle operators in const expressions are not type delimiters
        if token in GROUP_END:
            stack.append(GROUP_END[token])
        elif token != stack.pop():
            return None
        elif not stack:
            return match.end()
    return None


def outer_signature(signature):
    """Only the outer parameter types and the tail after their closing parenthesis.

    Generic bounds and nested groups in parameters may themselves contain function-pointer signatures.
    They must not be interpreted as the enclosing function's parameters or return type.
    """
    text = signature.lstrip()
    if text.startswith("<"):
        end = signature_group_end(text, 0)
        if end is None:
            return (), ""
        text = text[end:].lstrip()
    if not text.startswith("("):
        return (), ""
    parameters = []
    start = offset = 1
    while match := SIGNATURE_DELIMITERS.search(text, offset):
        token = match[0]
        offset = match.end()
        if token in GROUP_END:
            offset = signature_group_end(text, match.start())
            if offset is None:
                return (), ""
        elif token in (",", ")"):
            parameters.append(text[start:match.start()])
            if token == ")":
                return parameters, text[offset:]
            start = offset
        elif token != "->":
            return (), ""
    return (), ""


def local_call(name):
    """A call of the same file's function `name`: bare, as a method of `self`, or through `Self::`, `super::` or a
    type (`Scene::new(`); never through a module path (`thread::spawn(` is not a helper `spawn`)."""
    return re.compile(r"(?<![\w$:.])(?:(?:Self|super|[A-Z]\w*)\s*::\s*|self\s*\.\s*)?" + re.escape(name)
                      + CALL_ARGS)


def aliased_names(source, listed):
    """The listed helpers plus every `use ... as` alias of one or of a prefix of one.

    Renaming the function (`use crate::leases::isolated_test as isolated;`) and renaming a prefix of it
    (`use crate::Hardware as Hw; Hw::detect()`, `use crate::fixture as f; f::cached_answer()`) both count, as does
    the grouped `use crate::Hardware::{self as Hw};` spelling. Only a `use` declaration counts, so a cast
    (`Hardware as Hw`) or a mention in a comment or string does not invent an alias.
    """
    if " as " not in source:
        return list(listed)
    # A cheap look first: most files rename nothing, and the `use` patterns below scan every declaration.
    renamed = set(re.findall(r"(?<![\w$])([A-Za-z_]\w*)\s+as\b", source))
    patterns = []
    for name in listed:
        parts = name.split("::")
        for split in range(1, len(parts) + 1):
            prefix, rest = parts[:split], parts[split:]
            if prefix[-1] not in renamed and not (rest and "self" in renamed):
                continue
            path = r"\s*::\s*".join(r"(?:r#)?" + re.escape(part) for part in prefix)
            patterns.append((re.compile(rf"\buse\b[^;]*?(?<![\w$]){path}\s+as\s+(?:r#)?([A-Za-z_]\w*)"), rest))
            if rest and "self" in renamed:
                patterns.append((re.compile(
                    rf"\buse\b[^;]*?(?<![\w$]){path}\s*::\s*\{{\s*self\s+as\s+(?:r#)?([A-Za-z_]\w*)"), rest))
    if not any(pattern.search(source) for pattern, _ in patterns):
        return list(listed)
    # Decide on a comment/string-free view, so an alias mentioned in prose is not one. Only reached when a
    # candidate alias is present, as blanking is the slow part of the scan.
    blanked = rust_tests.blank(source)
    names = list(listed)
    for pattern, rest in patterns:
        for alias in pattern.findall(blanked):
            candidate = "::".join([alias, *rest])
            if alias != "_" and candidate not in names:
                names.append(candidate)
    return names


def pattern_names(texts):
    """The names a pattern binds: lowercase identifiers that are not constructors, fields or path segments."""
    names = []
    for index, text in enumerate(texts):
        name = text.removeprefix("r#")
        previous = texts[index - 1] if index else None
        following = texts[index + 1] if index + 1 < len(texts) else None
        if (re.fullmatch(r"[a-z_]\w*", name) and name not in KEYWORDS and name != "_"
                and previous not in (".", "::", "'") and following not in ("::", "(", "{", ":")):
            names.append(name)
    return names


def top_level(texts, wanted):
    """The index of the first `wanted` token outside any (), [] or {} group or <> generic argument list."""
    depths = {"(": 0, "[": 0, "{": 0}
    angle = 0
    for index, text in enumerate(texts):
        if text == wanted and not any(depths.values()) and not angle:
            return index
        if text in depths:
            depths[text] += 1
        elif text in (")", "]", "}"):
            depths[{")": "(", "]": "[", "}": "{"}[text]] -= 1
        elif not any(depths.values()):
            previous = texts[index - 1].removeprefix("r#") if index else ""
            if text == "<" and (IDENT.fullmatch(previous) or previous in ("::", ">", ">>")):
                angle += 1
            elif text in (">", ">>") and angle:
                angle = max(0, angle - 1 - (text == ">>"))
    return None


def split_top(texts):
    """`texts` split at the commas that `top_level` would see."""
    parts, start = [], 0
    while (comma := top_level(texts[start:], ",")) is not None:
        parts.append(texts[start:start + comma])
        start += comma + 1
    return [*parts, texts[start:]]


def param_bindings(params):
    """(name, is Command-typed) for every name a parameter list (a list of token lists) binds."""
    bindings = []
    for texts in params:
        # An attribute on a parameter binds nothing.
        stripped, index = [], 0
        while index < len(texts):
            if texts[index] == "#" and index + 1 < len(texts) and texts[index + 1] == "[":
                depth = 0
                while index < len(texts):
                    depth += (texts[index] == "[") - (texts[index] == "]")
                    index += 1
                    if not depth:
                        break
            else:
                stripped.append(texts[index])
                index += 1
        colon = top_level(stripped, ":")
        pattern = stripped[:colon] if colon is not None else stripped
        simple = [text for text in pattern if text not in ("mut", "ref")]
        if len(simple) == 1 and IDENT.fullmatch(simple[0].removeprefix("r#")):
            annotation = " ".join(stripped[colon + 1:]) if colon is not None else ""
            bindings.append((simple[0].removeprefix("r#"), bool(COMMAND_ANNOTATION.fullmatch(annotation))))
        else:
            bindings += [(name, False) for name in pattern_names(pattern)]
    return bindings


def runs_command(body, builders, parameters):
    """Whether `body` finishes a tracked Command.

    Tracked are Command-typed parameters, locals bound from a same-file Command-returning helper or `Command::new`
    (or moved from another tracked local, or annotated `Command`), and direct finishes on such a helper or
    `Command::new`; a UFCS finish `Command::output(&mut ...)` counts whatever it is handed. Bindings are followed
    in token order with brace scopes, so a shadowing `let`/`for`/`match`/closure/nested-`fn` binding hides an
    outer tracked local until its scope ends. A plain reassignment cannot change a local's type, so it only ever
    adds tracking (`let mut c; c = make(); c.output()`).
    """
    tokens = [(match[0], match.start(), match.end()) for match in TOKEN.finditer(body)]
    texts = [token[0] for token in tokens]
    builders = set(builders)
    # name -> stack of (brace depth, is Command, statement-scope id or None); the innermost visible entry wins.
    bindings = {name: [(0, True, None)] for name in parameters}
    scopes = []   # (id, brace, paren, bracket) of closure-parameter and match-arm bindings
    pending = {}  # token index where a let/assignment binding takes effect -> [(name, is Command, depth, scope)]
    barriers = []  # brace depth of each enclosing nested fn's body: it does not capture outer locals
    brace = paren = bracket = 0
    next_scope = 0
    closure_ends = set()

    def name_at(index):
        return texts[index].removeprefix("r#") if 0 <= index < len(texts) else None

    def visible(name):
        """The innermost binding of `name` in scope here, or None."""
        for entry in reversed(bindings.get(name, ())):
            if entry[0] <= brace and not (barriers and brace >= barriers[-1] and entry[0] < barriers[-1]):
                return entry
        return None

    def bind(name, is_command, depth, scope=None):
        bindings.setdefault(name, []).append((depth, is_command, scope))

    def drop_scopes(predicate):
        nonlocal scopes
        dropped = {scope[0] for scope in scopes if predicate(scope)}
        if dropped:
            scopes = [scope for scope in scopes if scope[0] not in dropped]
            for stack in bindings.values():
                stack[:] = [entry for entry in stack if entry[2] not in dropped]

    def matching(index, opener, closer):
        """The index of the token closing the group opened at `index`, or len(texts)."""
        depth = 0
        for cursor in range(index, len(texts)):
            depth += (texts[cursor] == opener) - (texts[cursor] == closer)
            if not depth:
                return cursor
        return len(texts)

    def angle_end(index):
        """The index just past the `>` closing the turbofish `<` at `index`."""
        depth = groups = 0
        for cursor in range(index, len(texts)):
            text = texts[cursor]
            if text in "([{":
                groups += 1
            elif text in ")]}":
                groups -= 1
            elif not groups and text == "<":
                depth += 1
            elif not groups and text in (">", ">>"):
                depth -= 1 + (text == ">>")
                if depth <= 0:
                    return cursor + 1
        return len(texts)

    def call_end(index):
        """The index just past a call whose name ends before `index` (turbofish and arguments), or None."""
        if index + 1 < len(texts) and texts[index] == "::" and texts[index + 1] == "<":
            index = angle_end(index + 1)
        return matching(index, "(", ")") + 1 if index < len(texts) and texts[index] == "(" else None

    def chain(index, finish):
        """Whether tokens from `index` are builder-method calls ending in a finish, or in the expression's end."""
        while index + 2 < len(texts) and texts[index] == "." and name_at(index + 1) in BUILDER_METHODS \
                and texts[index + 2] == "(":
            index = matching(index + 2, "(", ")") + 1
        if finish:
            return (index + 3 < len(texts) and texts[index] == "." and name_at(index + 1) in FINISH_METHODS
                    and texts[index + 2] == "(" and texts[index + 3] == ")")
        return index >= len(texts) or texts[index] in (";", ",", ")", "]", "}", "{", "&&", "||", "else", "=>")

    def command_path_end(index):
        """The index just past `Command::new(...)` (any std/tokio/process prefix) starting at `index`, or None."""
        segments, cursor = [], index
        while cursor + 1 < len(texts) and IDENT.fullmatch(name_at(cursor) or "") and texts[cursor + 1] == "::":
            segments.append(name_at(cursor))
            cursor += 2
        if cursor < len(texts) and texts[cursor] == ">":  # a qualified path: <Command>::new(...)
            cursor += 1
            if cursor + 1 < len(texts) and texts[cursor] == "::":
                cursor += 1
        if segments and segments[-1] == "Command" and all(
                segment in ("std", "tokio", "process") for segment in segments[:-1]) and name_at(cursor) == "new":
            return call_end(cursor + 1)
        return None

    def rhs_is_command(index):
        """Whether the expression starting at token `index` is a tracked Command value."""
        while index < len(texts) and texts[index] in ("&", "*"):
            index += 1 + (index + 1 < len(texts) and texts[index + 1] == "mut")
        if index < len(texts) and texts[index] in ("::", "<"):
            index += 1
        if index >= len(texts):
            return False
        if texts[index] == "(":
            close = matching(index, "(", ")")
            return (top_level(texts[index + 1:close], ",") is None and rhs_is_command(index + 1)
                    and chain(close + 1, finish=False))
        if (end := command_path_end(index)) is not None:
            return chain(end, finish=False)
        # A same-file builder: bare, or through Self::/super::/Type:: (never a module path).
        cursor = index
        if (name_at(cursor) in ("Self", "super") or (name_at(cursor) or "")[:1].isupper()) \
                and cursor + 1 < len(texts) and texts[cursor + 1] == "::":
            cursor += 2
        if name_at(cursor) in builders and (end := call_end(cursor + 1)) is not None:
            # A local of the same name shadows the helper function.
            return (cursor != index or visible(name_at(cursor)) is None) and chain(end, finish=False)
        entry = visible(name_at(index)) if IDENT.fullmatch(name_at(index) or "") else None
        return bool(entry and entry[1] and chain(index + 1, finish=False))

    def statement_end(index, comma=False):
        """Where the let/assignment starting at `index` takes effect: its `;` (or `,`), or an enclosing closer."""
        depths = {"(": 0, "[": 0, "{": 0}
        angle = 0
        for cursor in range(index, len(texts)):
            text = texts[cursor]
            if text in depths:
                depths[text] += 1
            elif text in (")", "]", "}"):
                if not any(depths.values()):
                    return cursor
                depths[{")": "(", "]": "[", "}": "{"}[text]] -= 1
            elif not any(depths.values()):
                previous = name_at(cursor - 1) or ""
                if text == "<" and cursor and (IDENT.fullmatch(previous) or previous in ("::", ">", ">>")):
                    angle += 1
                elif text in (">", ">>") and angle:
                    angle = max(0, angle - 1 - (text == ">>"))
                elif text == ";" or (comma and text == "," and not angle):
                    return cursor
        return len(texts)

    def group_end(index):
        """The index of the `=`/`;`/`in`/`{` ending the pattern starting after token `index`, at its own level."""
        depths = {"(": 0, "[": 0, "{": 0}
        angle = 0
        for cursor in range(index + 1, len(texts)):
            text = texts[cursor]
            if text in depths:
                depths[text] += 1
            elif text in (")", "]", "}"):
                if not any(depths.values()):
                    return cursor
                depths[{")": "(", "]": "[", "}": "{"}[text]] -= 1
            elif not any(depths.values()):
                previous = name_at(cursor - 1) or ""
                if text == "<" and (IDENT.fullmatch(previous) or previous in ("::", ">", ">>")):
                    angle += 1
                elif text in (">", ">>") and angle:
                    angle = max(0, angle - 1 - (text == ">>"))
                elif not angle and text in ("=", ";", "in", "{"):
                    return cursor
        return len(texts)

    for index, text in enumerate(texts):
        for bound_name, is_command, depth, scope in pending.pop(index, ()):
            bind(bound_name, is_command, depth, scope)
        previous = texts[index - 1] if index else None
        name = name_at(index)
        if text == "{":
            brace += 1
        elif text == "}":
            brace -= 1
            for stack in bindings.values():
                while stack and stack[-1][0] > brace:
                    stack.pop()
            drop_scopes(lambda scope: scope[1] > brace)
            barriers[:] = [barrier for barrier in barriers if barrier <= brace]
        elif text == "(":
            paren += 1
        elif text == ")":
            paren -= 1
        elif text == "[":
            bracket += 1
        elif text == "]":
            bracket -= 1
        elif text in (";", ","):
            drop_scopes(lambda scope: scope[1:] == (brace, paren, bracket))
        elif text == "=>":
            # A match arm: its pattern bindings shadow outer locals for the arm only. The pattern is the text
            # back to the previous arm's end, skipping balanced groups (a guard block, the previous arm's block).
            drop_scopes(lambda scope: scope[1:] == (brace, paren, bracket))
            start, depth = index - 1, 0
            while start >= 0:
                token = texts[start]
                if token in (")", "]", "}"):
                    depth += 1
                elif token in ("(", "[", "{"):
                    if not depth:
                        break
                    depth -= 1
                elif not depth and token in (",", ";", "=>"):
                    break
                start -= 1
            pattern = texts[start + 1:index]
            if pattern[:1] == ["{"]:  # the previous arm's block, not a pattern
                pattern = texts[matching(start + 1, "{", "}") + 1:index]
            guard = top_level(pattern, "if")
            next_scope += 1
            scopes.append((next_scope, brace, paren, bracket))
            for bound_name in pattern_names(pattern[:guard] if guard is not None else pattern):
                bind(bound_name, False, brace, next_scope)
        elif text == "let":
            end = group_end(index)
            pattern = texts[index + 1:end]
            colon = top_level(pattern, ":")
            bound_pattern = pattern[:colon] if colon is not None else pattern
            simple = [token for token in bound_pattern if token not in ("mut", "ref")]
            if len(simple) == 1 and IDENT.fullmatch(simple[0].removeprefix("r#")):
                annotation = body[tokens[index + 1 + colon][2]:tokens[end][1]] \
                    if colon is not None and end < len(texts) else ""
                is_command = bool(COMMAND_ANNOTATION.fullmatch(annotation)) or (
                    end < len(texts) and texts[end] == "=" and rhs_is_command(end + 1))
                bound = [(simple[0].removeprefix("r#"), is_command)]
            else:
                bound = [(bound_name, False) for bound_name in pattern_names(bound_pattern)]
            if previous in ("if", "while", "&&", "||"):  # a condition binding lives in the body block
                for bound_name, is_command in bound:
                    bind(bound_name, is_command, brace + 1)
            else:  # the binding takes effect after its initializer, which still sees the outer local
                pending.setdefault(statement_end(index), []).extend(
                    (bound_name, is_command, brace, None) for bound_name, is_command in bound)
        elif text == "for" and (index + 1 >= len(texts) or texts[index + 1] != "<"):
            end = group_end(index)
            if end < len(texts) and texts[end] == "in":
                for bound_name in pattern_names(texts[index + 1:end]):
                    bind(bound_name, False, brace + 1)
        elif text == "fn" and index + 1 < len(texts) and IDENT.fullmatch(name_at(index + 1) or ""):
            parameters_text, _ = outer_signature(body[tokens[index + 1][2]:])
            for bound_name, is_command in param_bindings(
                    [[match[0] for match in TOKEN.finditer(parameter)] for parameter in parameters_text]):
                bind(bound_name, is_command, brace + 1)
            barriers.append(brace + 1)
        elif text == "|" and index not in closure_ends and previous in CLOSURE_PREV:
            cursor, depths = index + 1, {"(": 0, "[": 0, "{": 0}
            while cursor < len(texts):
                token = texts[cursor]
                if token in depths:
                    depths[token] += 1
                elif token in (")", "]", "}"):
                    if not any(depths.values()):
                        break
                    depths[{")": "(", "]": "[", "}": "{"}[token]] -= 1
                elif not any(depths.values()) and token in ("|", ";", "=>", "="):
                    break
                cursor += 1
            if cursor < len(texts) and texts[cursor] == "|":
                bound = param_bindings(split_top(texts[index + 1:cursor]))
                if bound and not any(token in ("let", "if", "while", "match", "for", "return", "in", "as")
                                     for token in texts[index + 1:cursor]):
                    closure_ends.add(cursor)
                    next_scope += 1
                    scopes.append((next_scope, brace, paren, bracket))
                    for bound_name, is_command in bound:
                        bind(bound_name, is_command, brace, next_scope)
        elif IDENT.fullmatch(name or "") and name not in KEYWORDS:
            following = texts[index + 1] if index + 1 < len(texts) else None
            if name == "Command" and previous != ".":
                # A UFCS finish, with any std/tokio/process prefix or <Command> wrapper, but no other module's
                # Command: the prefix segments before this one must be exactly those.
                segments, cursor = [], index
                while cursor >= 2 and texts[cursor - 1] == "::" and IDENT.fullmatch(name_at(cursor - 2) or ""):
                    segments.append(name_at(cursor - 2))
                    cursor -= 2
                cursor = index + 1 + (index + 1 < len(texts) and texts[index + 1] == ">")
                if list(reversed(segments)) in ([], ["process"], ["std"], ["tokio"],
                                                ["std", "process"], ["tokio", "process"]) \
                        and cursor + 2 < len(texts) and texts[cursor] == "::" \
                        and name_at(cursor + 1) in FINISH_METHODS and texts[cursor + 2] == "(":
                    argument = cursor + 3
                    if argument + 1 < len(texts) and texts[argument] == "&" and texts[argument + 1] == "mut":
                        return True
                    entry = visible(name_at(argument)) if argument < len(texts) else None
                    if entry and entry[1] and argument + 1 < len(texts) and texts[argument + 1] == ")":
                        return True
            if name in ("std", "tokio", "process", "Command") and previous != "." \
                    and not (previous == "::" and index >= 2
                             and (IDENT.fullmatch(name_at(index - 2) or "") or texts[index - 2] in (">", ")", "]"))):
                if (end := command_path_end(index)) is not None and chain(end, finish=True):
                    return True
            if following == "=" and previous not in (".", "::") and rhs_is_command(index + 2):
                entry = visible(name)
                if not (barriers and brace >= barriers[-1] and (entry is None or entry[0] < barriers[-1])):
                    # The assignment keeps the local's own scope, so it survives the block it happens in.
                    pending.setdefault(statement_end(index, comma=True), []).append(
                        (name, True, entry[0] if entry else brace, entry[2] if entry else None))
            entry = visible(name)
            if previous not in (".", "::", "'") and entry and entry[1] and chain(index + 1, finish=True):
                return True
            if name in builders and following in ("(", "::"):
                qualified = previous == "::" and index >= 2 and (
                    name_at(index - 2) in ("Self", "super") or (name_at(index - 2) or "")[:1].isupper()) \
                    and (index < 4 or texts[index - 3] not in (".", "::"))
                if ((previous not in (".", "::") and entry is None) or qualified) \
                        and (end := call_end(index + 1)) is not None and chain(end, finish=True):
                    return True
    return False


def offenders_in(source, listed):
    """(test function, how it starts a process) for every un-ignored test in `source` that starts one."""
    if not TEST_HINT.search(source):
        return []
    names = aliased_names(source, listed)
    # A `Command` in a comment or a string literal is not a constructed process (the bodies checked below are
    # already blanked by rust_tests.functions), so decide this on a comment/string-free view of the source.
    # Plain substrings first, as `rust_tests.blank` is slow and most test files have nothing to find.
    spawns = "spawn" in source and bool(SPAWN.search(source))
    command = "Command" in source and bool(COMMAND.search(rust_tests.blank(source)))
    if not spawns and not command and not any(
            all(part in source for part in name.split("::")) for name in names):
        return []
    # A regex search per function and name is most of the scan's time: a body without the name's last part can't match.
    patterns = {name: (name.rsplit("::", 1)[-1], check_game_boot_tests.call(name)) for name in names}
    found = rust_tests.functions(source, WINDOWS)
    # Only unique names: two same-file helpers with the same name may return different types.
    name_counts = Counter(function.name for function in found) if command else {}
    builders, command_parameters, local_finish = [], {}, {}
    if command:
        for function in found:
            parameters, tail = outer_signature(function.signature)
            command_parameters[id(function)] = [match[1] for parameter in parameters
                                                  if (match := COMMAND_PARAM.fullmatch(parameter))]
            if name_counts[function.name] == 1 and COMMAND_RETURN.fullmatch(tail):
                builders.append(function.name)
        for function in found:
            local_finish[id(function)] = bool(UFCS_FINISH.search(function.body)) or (
                bool(FINISH.search(function.body) or UFCS_ANY.search(function.body))
                and runs_command(function.body, builders, command_parameters[id(function)]))
    starting = {}

    def how(function):
        if SPAWN.search(function.body) or command and FINISH.search(function.body) and BUILDS.search(function.body):
            return "runs a Command"
        if command and local_finish[id(function)]:
            return "runs a Command"
        return next((name for name, (short, pattern) in patterns.items()
                     if short in function.body and pattern.search(function.body)), None) or next(
            (f"{name} -> {chain}" for name, chain in starting.items()
             if name in function.body and local_call(name).search(function.body)), None)

    changed = True
    while changed:
        changed = False
        for function in found:
            if not function.is_test and function.name not in starting and (chain := how(function)):
                starting[function.name] = chain
                changed = True
    return [(function, chain) for function in found
            if function.is_test and not function.is_ignored and not WINDOWS_ONLY.search(function.attribute_text)
            and (chain := how(function))]


def scan(path, listed):
    """`offenders_in` of one file, for the process pool."""
    return offenders_in(Path(path).read_text(errors="replace"), listed)


def offenders(root=ROOT):
    """(path, function, how, packages) for every un-ignored test of the game workspace that starts a process."""
    listed = spawn_names()
    folders = {}
    for member in tomllib.loads((root / "Cargo.toml").read_text())["workspace"]["members"]:
        folders[member] = SHARED.get(member, (tomllib.loads((root / member / "Cargo.toml").read_text())["package"]["name"],))
    tracked = subprocess.run(["git", "ls-files", "-z", "--", "*.rs"], cwd=root, capture_output=True,
                             text=True, check=True).stdout.split("\0")
    files = []
    for path in sorted(filter(None, tracked)):
        folder = max((member for member in folders if path.startswith(member + "/")), key=len, default=None)
        if folder is not None:
            files.append((path, folders[folder]))
    # A file is read on its own, so the scan runs on every core.
    with ProcessPoolExecutor() as pool:
        results = pool.map(scan, [str(root / path) for path, _ in files], itertools.repeat(listed), chunksize=16)
        return [(path, function, chain, packages)
                for (path, packages), found in zip(files, results) for function, chain in found]


def main(arguments):
    found = offenders()
    if arguments == ["--list"]:
        for path, function, chain, packages in found:
            print(f"{path}\t{function.line}\t{function.name}\t{' '.join(packages)}\t{chain}")
        return 0
    for path, function, chain, _ in found:
        print(f"::error::{path}:{function.line}: test `{function.name}` starts a process ({chain}): a test that "
              "starts a process runs daily; mark it #[ignore = \"daily\"] and add its row, reason child-process "
              "(tools/ci/move_to_daily.py, tools/ci/ignored-tests/README.md)")
    print(f"{len(found)} unignored tests start a process ({len(spawn_names())} helpers in tools/ci/{SPAWNS.name})")
    return 1 if found else 0


if __name__ == "__main__":
    if any(argument != "--list" for argument in sys.argv[1:]):
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1:]))
