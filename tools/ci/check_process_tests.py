#!/usr/bin/env python3
"""verify-tree's guard of the unit tier: a test that starts a child process is a daily test.

Fails naming every `#[test]` function that is not `#[ignore]`d and starts a process, directly or through a helper
function of the same file. A function starts one when its body:
- runs a built `Command`: `.spawn()` (a thread's `spawn` takes its closure, so an empty one is a process's), or
  `.output()` / `.status()` in a file that names `Command` and a body that builds one (`Command` or a name it is
  imported under, `use std::process::Command as Cmd;`, `.arg(`, `.args(`, `.env(`, `.current_dir(`), as other types
  have methods of those two names (a status effect's `.status()`); a direct finish on an explicitly Command-typed
  parameter (an imported alias counts as the type too) or a bare same-file Command-returning helper also counts;
- calls a helper listed in tools/ci/process-spawns.txt (one file: a helper in another file or package that starts a
  process; a `use ... as` alias of one counts too);
- calls a function of the same file that starts one (bare, `self.`, `self::`, `Self::`, `super::` or `Type::`, with
  further path segments after `self::`/`super::`), until nothing changes.
Starting a process on a loaded machine can take ten times its measured time (cargo-horizon-mod's internals test:
0.5 s measured, 5.47 s on the runner), so the daily run, not `verify`, runs these tests. Move one with
`#[ignore = "daily"]` and its row, `python3 tools/ci/move_to_daily.py apply LIST`, reason `child-process`.

A finish on a receiver known to be another type does not count: locals bound from a Command-typed parameter, a
same-file Command-returning helper or `Command::new` (or an imported alias's `::new`) are tracked through
shadowing bindings, a UFCS finish (`Command::output(&mut ...)` and kin) counts, and a listed helper's prefix
alias (`use crate::Hardware as Hw; Hw::detect()`) counts too.

Limits (tools/ci/rust_tests.py reads the source, it does not compile it): calls are matched by name, so a
same-file helper `new` that starts a process also matches another type's `new(` in that file, and a `Command` alias
imported anywhere in the file counts under that name throughout it; a helper in another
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
COMMAND_PARAM_PREFIX = r"\s*(?:mut\s+)?([A-Za-z_]\w*)\s*:\s*(?:&\s*(?:'\w+\s+)?(?:mut\s+)?)?"
COMMAND_PARAM = re.compile(COMMAND_PARAM_PREFIX + COMMAND_TYPE + r"\s*")
COMMAND_RETURN = re.compile(r"\s*->\s*" + COMMAND_TYPE + r"\s*(?:where\b.*)?", re.S)
USE = re.compile(r"\buse\s+([^;]*);")
# The paths an imported `Command` alias must come from: another crate's `Command` (a mod API's, say) is not one.
COMMAND_PATHS = frozenset({("std", "process", "Command"), ("tokio", "process", "Command"),
                           ("process", "Command")})
PARENS = re.compile(r"[()]")
SIGNATURE_DELIMITERS = re.compile(r"->|[<>(){},\[\]]")
GROUP_END = {"<": ">", "(": ")", "[": "]", "{": "}"}
CALL_ARGS = r"\s*(?:::\s*<[^(){};]*>\s*)?\("
FINISH_METHODS = frozenset({"output", "status", "spawn"})
# Command builder methods returning `&mut Self`, so a finish may follow them in a chain.
BUILDER_METHODS = frozenset({"arg", "args", "env", "env_clear", "env_remove", "current_dir",
                             "stdin", "stdout", "stderr"})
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
TEST_HINT = re.compile(r"#\s*\[\s*(?:(?:\w+\s*::\s*)*test|cfg_attr)\b")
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


def aliased_names(source, listed):
    """The listed helpers plus every `use ... as` alias of one or of a prefix of one.

    Renaming the function (`use crate::leases::isolated_test as isolated;`) and renaming a prefix of it
    (`use crate::Hardware as Hw; Hw::detect()`, `use crate::fixture as f; f::cached_answer()`) both count, as do
    the grouped spellings (`use crate::fixture::{cached_answer as cached};`,
    `use crate::fixture::{cached_answer, self as f};`, nested groups). Only a `use` declaration counts, so a cast
    (`Hardware as Hw`) or a mention in a comment or string does not invent an alias.
    """
    # A cheap look first: most files rename nothing, and blanking is the slow part of the scan. Any whitespace
    # may surround `as`, so this only asks whether a listed segment is renamed somewhere.
    renamed = set(re.findall(r"(?<![\w$])((?:r#)?[A-Za-z_]\w*)\s+as\b", source))
    renamed = {name.removeprefix("r#") for name in renamed}
    if not renamed & ({part for name in listed for part in name.split("::")} | {"self"}):
        return list(listed)
    # Decide on a comment/string-free view, so an alias mentioned in prose is not one.
    blanked = rust_tests.blank(source)
    imports = []  # (path segments, alias) of every renamed import

    def parse_group(tokens, index, prefix):
        """Parse a `{...}` use group at `index`; return the index just past its `}`."""
        index += 1
        while index < len(tokens) and tokens[index] != "}":
            if tokens[index] == ",":
                index += 1
            else:
                index = parse_item(tokens, index, prefix)
        return index + 1

    def parse_item(tokens, index, prefix):
        """Parse one use-tree item under `prefix`; return the index just past it."""
        segments = []
        while index < len(tokens):
            token = tokens[index]
            if token == "{":
                return parse_group(tokens, index, [*prefix, *segments])
            if token == "*":
                return index + 1
            if not IDENT.fullmatch(token.removeprefix("r#")):
                return index + 1
            segments.append(token.removeprefix("r#"))
            index += 1
            if index + 1 < len(tokens) and tokens[index] == "::":
                if tokens[index + 1] == "{":
                    return parse_group(tokens, index + 1, [*prefix, *segments])
                index += 1
                continue
            break
        path = [*prefix, *segments]
        if segments and segments[-1] == "self":
            path = path[:-1]
        if index + 1 < len(tokens) and tokens[index] == "as":
            alias = tokens[index + 1].removeprefix("r#")
            if path and alias != "_":
                imports.append((path, alias))
            return index + 2
        return index

    for declaration in re.finditer(r"\buse\b([^;]*);", blanked):
        tokens = [match[0] for match in TOKEN.finditer(declaration[1])]
        if tokens[:1] in (["::"], ["$"]):  # a leading `::` path or `$crate`
            tokens = tokens[1:]
        if tokens:
            parse_item(tokens, 0, [])
    names = list(listed)
    for path, alias in imports:
        for name in listed:
            parts = name.split("::")
            for split in range(1, len(parts) + 1):
                if path[-split:] == parts[:split]:
                    candidate = "::".join([alias, *parts[split:]])
                    if candidate not in names:
                        names.append(candidate)
    return names


def pattern_names(texts):
    """The names a pattern binds: lowercase identifiers that are not constructors, fields or path segments."""
    names = []
    for index, text in enumerate(texts):
        name = text.removeprefix("r#")
        previous = texts[index - 1] if index else None
        following = texts[index + 1] if index + 1 < len(texts) else None
        if (re.fullmatch(r"[a-z_]\w*", name) and (text.startswith("r#") or name not in KEYWORDS) and name != "_"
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


def command_annotation(aliases):
    """COMMAND_ANNOTATION widened to the names `Command` is imported under in this file."""
    if not aliases:
        return COMMAND_ANNOTATION
    names = "|".join(re.escape(alias) for alias in aliases)
    return re.compile(r"\s*(?:&\s*(?:'\s*\w+\s+)?(?:mut\s+)?)?(?:"
                      + COMMAND_TYPE + r"|" + names + r")\s*")


def param_bindings(params, aliases=()):
    """(name, state) for every name a parameter list (a list of token lists) binds.

    State is True for an explicitly `Command`-typed parameter (an imported alias counts as the type), False for
    one annotated with another type, and None for a pattern binding or an unannotated closure parameter, whose
    type is not known here.
    """
    annotation_pattern = command_annotation(aliases)
    bindings = []
    for texts in params:
        # An attribute on a parameter binds nothing, wherever it sits in the pattern.
        stripped, index = [], 0
        while index < len(texts):
            if texts[index] == "#" and index + 1 < len(texts) and texts[index + 1] in ("[", "!"):
                index += 1 + (texts[index + 1] == "!")
                if index < len(texts) and texts[index] == "[":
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
        if len(simple) == 1 and IDENT.fullmatch(simple[0].removeprefix("r#")) \
                and simple[0].removeprefix("r#") != "self":
            annotation = " ".join(stripped[colon + 1:]) if colon is not None else ""
            state = bool(annotation_pattern.fullmatch(annotation)) if colon is not None else None
            bindings.append((simple[0].removeprefix("r#"), state))
        else:
            bindings += [(name, None) for name in pattern_names(pattern)]
    return bindings


def runs_command(body, builders, non_builders, parameters, aliases=()):
    """(whether `body` finishes a tracked Command, whether it finishes a receiver of unknown type).

    Tracked are Command-typed parameters, locals bound from a same-file Command-returning helper or `Command::new`
    (or an imported alias's `::new`, or moved from another tracked local, or annotated `Command`), and direct
    finishes on such a helper or
    `Command::new`; a UFCS finish `Command::output(&mut ...)` counts whatever it is handed. A binding's state is
    True for a tracked Command, False for a local known to be another type (annotated so, or bound from a same-file
    helper returning another type), and None when its type is not known here (a pattern binding, or a local bound
    from an unknown call): only a finish on a None receiver can be the body-wide fallback's evidence. Bindings are
    followed in token order with brace scopes, so a shadowing `let`/`for`/`match`/closure/nested-`fn` binding hides
    an outer tracked local until its scope ends. A plain reassignment cannot change a local's type, so it only ever
    adds tracking (`let mut c; c = make(); c.output()`).
    """
    tokens = [(match[0], match.start(), match.end()) for match in TOKEN.finditer(body)]
    texts = [token[0] for token in tokens]
    builders, non_builders, aliases = set(builders), set(non_builders), frozenset(aliases)
    annotation_pattern = command_annotation(aliases)
    # name -> stack of (brace depth, state, statement-scope id or None); the innermost visible entry wins.
    bindings = {}
    for name, state in parameters:
        bindings.setdefault(name, []).append((0, state, None))
    scopes = []   # (id, brace, paren, bracket) of closure-parameter and match-arm bindings
    pending = {}  # token index where a binding takes effect -> [(name, state, depth, scope)]
    unknown_finish = False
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

    def bind(name, state, depth, scope=None):
        if state is None:
            # A binding that shadows a tracked Command is the shadowing the tracker already follows: its finish
            # is not the fallback's evidence either, even when the new binding's type is not known here. A
            # pattern/unknown binding with no tracked local under it stays unknown, so the fallback still
            # catches a pattern-bound or other-module Command.
            entry = visible(name)
            if entry and entry[1] is True:
                state = False
        bindings.setdefault(name, []).append((depth, state, scope))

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

    def matching_backward(index, opener, closer):
        """The index of the token opening the group closed at `index`, or None."""
        depth = 0
        for cursor in range(index, -1, -1):
            depth += (texts[cursor] == closer) - (texts[cursor] == opener)
            if not depth:
                return cursor
        return None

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
        """The index just past `Command::new(...)` (any std/tokio/process prefix, or an imported alias's
        `::new(...)`) starting at `index`, or None."""
        segments, cursor = [], index
        while cursor + 1 < len(texts) and IDENT.fullmatch(name_at(cursor) or "") and texts[cursor + 1] == "::":
            segments.append(name_at(cursor))
            cursor += 2
        if cursor < len(texts) and texts[cursor] == ">":  # a qualified path: <Command>::new(...)
            cursor += 1
            if cursor + 1 < len(texts) and texts[cursor] == "::":
                cursor += 1
        if segments and (segments[-1] == "Command" and all(
                segment in ("std", "tokio", "process") for segment in segments[:-1])
                or len(segments) == 1 and segments[0] in aliases) and name_at(cursor) == "new":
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

    def rhs_is_known_non(index):
        """Whether the expression starting at token `index` is known not to be a Command value."""
        while index < len(texts) and texts[index] in ("&", "*"):
            index += 1 + (index + 1 < len(texts) and texts[index + 1] == "mut")
        if index >= len(texts) or texts[index] in ("::", "<"):
            return False
        if texts[index] == "(":
            close = matching(index, "(", ")")
            return (top_level(texts[index + 1:close], ",") is None and rhs_is_known_non(index + 1)
                    and chain(close + 1, finish=False))
        if name_at(index) in non_builders and visible(name_at(index)) is None \
                and (end := call_end(index + 1)) is not None:
            return chain(end, finish=False)
        entry = visible(name_at(index)) if IDENT.fullmatch(name_at(index) or "") else None
        return bool(entry and entry[1] is False and chain(index + 1, finish=False))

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

    def body_brace(start):
        """The index of the `{` opening the body after a `for` iterator or condition scrutinee at `start`.

        A block that is part of the iterator/scrutinee itself (a leading block, a `match`/`if`/`unsafe` block, a
        macro's braces, a closure body, an operand block) is skipped, so the binding activates at the body and the
        iterator/scrutinee still sees the outer local. None when no body block is found.
        """
        cursor, paren_depth, bracket_depth, expect_block = start, 0, 0, False
        while cursor < len(texts):
            token = texts[cursor]
            if token == "(":
                paren_depth += 1
            elif token == "[":
                bracket_depth += 1
            elif token in (")", "]"):
                if not paren_depth and not bracket_depth:
                    return None
                paren_depth -= token == ")"
                bracket_depth -= token == "]"
            elif token == "{" and not paren_depth and not bracket_depth:
                previous_token = texts[cursor - 1] if cursor else None
                if cursor == start or expect_block or previous_token in (
                        "!", "else", "unsafe", "loop", "async", "move", "|", "+", "-", "*", "/", "%", "=",
                        "==", "!=", "<", ">", "<=", ">=", "&&", "||", "&", "^", "<<", ">>", "..", "..=", "?",
                        ":", ",", "=>", "return", "in"):
                    # A block right after match/if/while/for is its scrutinee/condition block; its own block
                    # is still to come.
                    expect_block = previous_token in ("match", "if", "while", "for")
                    cursor = matching(cursor, "{", "}") + 1
                    continue
                return cursor
            elif not paren_depth and not bracket_depth and token in ("}", ";", "=>"):
                return None
            elif not paren_depth and not bracket_depth and token in ("match", "if", "while", "for", "else") \
                    and (not cursor or texts[cursor - 1] not in (".", "::")):
                expect_block = True
            cursor += 1
        return None

    def arm_pattern(index):
        """(pattern tokens, their base index) of the match arm whose `=>` is at `index`.

        The pattern is the text back to the previous arm's end, skipping balanced groups (a guard block, the
        previous arm's block).
        """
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
        if texts[start + 1:start + 2] == ["{"]:  # the previous arm's block, not a pattern
            start = matching(start + 1, "{", "}")
        return texts[start + 1:index], start + 1

    # A match guard sees the arm's pattern bindings, so they are installed at the guard's `if`, not at `=>`
    # (whose handler drops that scope and rebinds them for the arm body).
    guard_bindings = {}
    for index, text in enumerate(texts):
        if text == "=>":
            pattern, base = arm_pattern(index)
            guard = top_level(pattern, "if")
            if guard is not None and (bound_names := pattern_names(pattern[:guard])):
                guard_bindings[base + guard] = bound_names

    def finish_receiver_known(dot):
        """Whether the `.output()`/`.status()` at `dot` is on a receiver known not to be a Command."""
        cursor = dot - 1
        while cursor >= 0:
            if texts[cursor] == ")":
                opening = matching_backward(cursor, "(", ")")
                if opening is None:
                    return False
                inner = texts[opening + 1:cursor]
                stripped = [token for token in inner if token not in ("&", "*", "mut")]
                if len(stripped) == 1 and IDENT.fullmatch(stripped[0].removeprefix("r#")) and (
                        not opening or (texts[opening - 1] not in (".", "::")
                                        and not IDENT.fullmatch(name_at(opening - 1) or ""))):
                    cursor = opening + 1 + inner.index(stripped[0])  # a parenthesized receiver: `(c).output()`
                    continue
                method = opening - 1
                if method >= 1 and name_at(method) in BUILDER_METHODS and texts[method - 1] == ".":
                    cursor = method - 2  # through a builder chain: `c.args(x).output()` is a finish on `c`
                    continue
                return bool(method >= 0 and name_at(method) in non_builders
                            and visible(name_at(method)) is None
                            and (not method or texts[method - 1] not in (".", "::")))
            if IDENT.fullmatch(name_at(cursor) or "") and (not cursor or texts[cursor - 1] not in (".", "::", "'")):
                entry = visible(name_at(cursor))
                return bool(entry and entry[1] is False)
            return False
        return False

    for index, text in enumerate(texts):
        for bound_name, state, depth, scope in pending.pop(index, ()):
            bind(bound_name, state, depth, scope)
        if index in guard_bindings:
            next_scope += 1
            scopes.append((next_scope, brace, paren, bracket))
            for bound_name in guard_bindings[index]:
                bind(bound_name, None, brace, next_scope)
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
            # A closure/match-arm scope cannot outlive the group it was opened in: `consume(|c| ...); c.output()`
            # sees the outer `c` again, even though no `;`/`,` at the closure's own depth intervenes.
            drop_scopes(lambda scope: scope[2] > paren)
        elif text == "[":
            bracket += 1
        elif text == "]":
            bracket -= 1
            drop_scopes(lambda scope: scope[3] > bracket)
        elif text in (";", ","):
            drop_scopes(lambda scope: scope[1:] == (brace, paren, bracket))
        elif text == "=>":
            drop_scopes(lambda scope: scope[1:] == (brace, paren, bracket))
            pattern, _ = arm_pattern(index)
            guard = top_level(pattern, "if")
            next_scope += 1
            scopes.append((next_scope, brace, paren, bracket))
            for bound_name in pattern_names(pattern[:guard] if guard is not None else pattern):
                bind(bound_name, None, brace, next_scope)
        elif text == "let":
            end = group_end(index)
            pattern = texts[index + 1:end]
            colon = top_level(pattern, ":")
            bound_pattern = pattern[:colon] if colon is not None else pattern
            simple = [token for token in bound_pattern if token not in ("mut", "ref")]
            if len(simple) == 1 and IDENT.fullmatch(simple[0].removeprefix("r#")):
                if colon is not None:
                    annotation = body[tokens[index + 1 + colon][2]:tokens[end][1]] if end < len(texts) else ""
                    state = bool(annotation_pattern.fullmatch(annotation))
                elif end < len(texts) and texts[end] == "=":
                    state = True if rhs_is_command(end + 1) else False if rhs_is_known_non(end + 1) else None
                else:
                    state = None
                bound = [(simple[0].removeprefix("r#"), state)]
            else:
                bound = [(bound_name, None) for bound_name in pattern_names(bound_pattern)]
            if previous in ("if", "while", "&&", "||"):  # a condition binding lives in the body block
                # It activates at the body, so the scrutinee still sees the outer local of the same name.
                body_index = body_brace(end + 1) if end < len(texts) and texts[end] == "=" else None
                if body_index is not None:
                    pending.setdefault(body_index, []).extend(
                        (bound_name, state, brace + 1, None) for bound_name, state in bound)
                else:
                    for bound_name, state in bound:
                        bind(bound_name, state, brace + 1)
            else:  # the binding takes effect after its initializer, which still sees the outer local
                pending.setdefault(statement_end(index), []).extend(
                    (bound_name, state, brace, None) for bound_name, state in bound)
        elif text == "for" and (index + 1 >= len(texts) or texts[index + 1] != "<"):
            end = group_end(index)
            if end < len(texts) and texts[end] == "in":
                # The binding activates at the body, so the iterator expression still sees the outer local.
                body_index = body_brace(end + 1)
                if body_index is not None:
                    pending.setdefault(body_index, []).extend(
                        (bound_name, None, brace + 1, None)
                        for bound_name in pattern_names(texts[index + 1:end]))
                else:
                    for bound_name in pattern_names(texts[index + 1:end]):
                        bind(bound_name, None, brace + 1)
        elif text == "fn" and index + 1 < len(texts) and IDENT.fullmatch(name_at(index + 1) or ""):
            parameters_text, _ = outer_signature(body[tokens[index + 1][2]:])
            for bound_name, state in param_bindings(
                    [[match[0] for match in TOKEN.finditer(parameter)] for parameter in parameters_text], aliases):
                bind(bound_name, state, brace + 1)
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
                bound = param_bindings(split_top(texts[index + 1:cursor]), aliases)
                if bound and not any(token in ("let", "if", "while", "match", "for", "return", "in", "as")
                                     for token in texts[index + 1:cursor]):
                    closure_ends.add(cursor)
                    next_scope += 1
                    scopes.append((next_scope, brace, paren, bracket))
                    for bound_name, state in bound:
                        bind(bound_name, state, brace, next_scope)
        elif text == "." and index + 3 < len(texts) and name_at(index + 1) in ("output", "status") \
                and texts[index + 2] == "(" and texts[index + 3] == ")":
            if not finish_receiver_known(index):
                unknown_finish = True
        elif IDENT.fullmatch(name or "") and (text.startswith("r#") or name not in KEYWORDS):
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
                        return True, unknown_finish
                    entry = visible(name_at(argument)) if argument < len(texts) else None
                    if entry and entry[1] and argument + 1 < len(texts) and texts[argument + 1] == ")":
                        return True, unknown_finish
            if (name in ("std", "tokio", "process", "Command") or name in aliases) and previous != "." \
                    and not (previous == "::" and index >= 2
                             and (IDENT.fullmatch(name_at(index - 2) or "") or texts[index - 2] in (">", ")", "]"))):
                if (end := command_path_end(index)) is not None and chain(end, finish=True):
                    return True, unknown_finish
            # A `let` pattern's `name = ...` is the declaration itself, not a reassignment of the outer local:
            # its binding is the let's, at the let's scope, and must not leak out of an inner block.
            cursor = index - 1
            while cursor >= 0 and texts[cursor] in ("mut", "ref"):
                cursor -= 1
            declaration = cursor >= 0 and texts[cursor] == "let"
            if following == "=" and not declaration and previous not in (".", "::") \
                    and rhs_is_command(index + 2):
                entry = visible(name)
                if not (barriers and brace >= barriers[-1] and (entry is None or entry[0] < barriers[-1])):
                    # The assignment keeps the local's own scope, so it survives the block it happens in.
                    pending.setdefault(statement_end(index, comma=True), []).append(
                        (name, True, entry[0] if entry else brace, entry[2] if entry else None))
            entry = visible(name)
            if previous not in (".", "::", "'") and entry and entry[1] and chain(index + 1, finish=True):
                return True, unknown_finish
            if name in builders and following in ("(", "::"):
                qualified = previous == "::" and index >= 2 and (
                    name_at(index - 2) in ("Self", "super") or (name_at(index - 2) or "")[:1].isupper()) \
                    and (index < 4 or texts[index - 3] not in (".", "::"))
                if ((previous not in (".", "::") and entry is None) or qualified) \
                        and (end := call_end(index + 1)) is not None and chain(end, finish=True):
                    return True, unknown_finish
    return False, unknown_finish


def local_call(name):
    """A call of the same file's function `name`: bare, as a method of `self`, or through `self::`, `Self::`,
    `super::` or a type (`Scene::new(`); further path segments may follow `self::`/`super::`
    (`self::sub::helper(` is the same file's `helper` when `sub` is written in it), but never a plain module path
    (`thread::spawn(` is not a helper `spawn`)."""
    return re.compile(r"(?<![\w$:.])(?:(?:Self|[A-Z]\w*)\s*::\s*"
                      r"|(?:self|super)\s*::\s*(?:[A-Za-z_]\w*\s*::\s*)*|self\s*\.\s*)?" + re.escape(name)
                      + CALL_ARGS)


def direct_finish(body, name, call=False):
    """Match a bare receiver (or a bare call, with balanced arguments) immediately finished."""
    pattern = r"(?<![\w$:.])" + re.escape(name) + r"\b"
    if call:
        pattern += CALL_ARGS
    for match in re.finditer(pattern, body):
        if body[:match.start()].rstrip().endswith((".", ":")):
            continue  # a qualified name/field even if whitespace follows its separator
        end = match.end()
        if call:
            depth = 1
            for paren in PARENS.finditer(body, end):
                depth += 1 if paren[0] == "(" else -1
                if not depth:
                    end = paren.end()
                    break
            else:
                continue
        while end < len(body) and body[end].isspace():
            end += 1
        if FINISH.match(body, end):
            return True
    return False


def use_leaves(tree, prefix=()):
    """(path, alias) for every leaf of a `use` tree: `std::{fs, process::Command as Cmd}` gives
    `(("std", "fs"), None)` and `(("std", "process", "Command"), "Cmd")`. A `self` leaf is its prefix itself."""
    leaves = []
    parts, depth, start = [], 0, 0
    for index, char in enumerate(tree):
        depth += (char == "{") - (char == "}")
        if char == "," and not depth:
            parts.append(tree[start:index])
            start = index + 1
    parts.append(tree[start:])
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if "{" in part:
            head, _, rest = part.partition("{")
            segments = tuple(segment.strip() for segment in head.split("::") if segment.strip())
            leaves += use_leaves(rest.rpartition("}")[0], prefix + segments)
        else:
            split = re.split(r"\s+as\s+", part, maxsplit=1)
            name, alias = split if len(split) == 2 else (part, "")
            segments = tuple(segment.strip() for segment in name.split("::") if segment.strip())
            leaves.append((prefix if segments == ("self",) else prefix + segments, alias.strip() or None))
    return leaves


def command_aliases(text):
    """The names `Command` is imported under in blanked `text` (`use std::process::Command as Cmd;`, grouped
    forms included), so a body building one through the alias is seen building a `Command`."""
    return [alias for statement in USE.findall(text) for path, alias in use_leaves(statement)
            if alias and alias != "_" and path in COMMAND_PATHS and re.fullmatch(r"[A-Za-z_]\w*", alias)]


def aliased_patterns(aliases):
    """BUILDS, COMMAND_PARAM and COMMAND_RETURN widened to the imported `Command` aliases."""
    names = "|".join(re.escape(alias) for alias in aliases)
    type_ = r"(?:" + COMMAND_TYPE + r"|" + names + r")"
    return (re.compile(r"\b(?:" + names + r")\b|" + BUILDS.pattern),
            re.compile(COMMAND_PARAM_PREFIX + type_ + r"\s*"),
            re.compile(r"\s*->\s*" + type_ + r"\s*(?:where\b.*)?", re.S))


def offenders_in(source, listed):
    """(test function, how it starts a process) for every un-ignored test in `source` that starts one."""
    if not TEST_HINT.search(source):
        return []
    names = aliased_names(source, listed)
    # A `Command` in a comment or a string literal is not a constructed process (the bodies checked below are
    # already blanked by rust_tests.functions), so decide this on a comment/string-free view of the source.
    # Plain substrings first, as `rust_tests.blank` is slow and most test files have nothing to find.
    spawns = "spawn" in source and bool(SPAWN.search(source))
    blanked = rust_tests.blank(source) if "Command" in source else ""
    command = bool(COMMAND.search(blanked))
    # An alias is imported by naming `Command`, so `command` already holds wherever one is found.
    aliases = command_aliases(blanked) if command else []
    builds, command_param, command_return = aliased_patterns(aliases) if aliases else \
        (BUILDS, COMMAND_PARAM, COMMAND_RETURN)
    if not spawns and not command and not any(
            all(part in source for part in name.split("::")) for name in names):
        return []
    # A regex search per function and name is most of the scan's time: a body without the name's last part can't match.
    patterns = {name: (name.rsplit("::", 1)[-1], check_game_boot_tests.call(name)) for name in names}
    found = rust_tests.functions(source, WINDOWS)
    # Only unique names: two same-file helpers with the same name may return different types.
    name_counts = Counter(function.name for function in found) if command else {}
    builders, non_builders, parameters_of, local_finish, fallback_finish = [], [], {}, {}, {}
    command_parameters = {}
    if command:
        for function in found:
            parameters, tail = outer_signature(function.signature)
            parameters_of[id(function)] = param_bindings(
                [[match[0] for match in TOKEN.finditer(parameter)] for parameter in parameters], aliases)
            command_parameters[id(function)] = [match[1] for parameter in parameters
                                                  if (match := command_param.fullmatch(parameter))]
            if name_counts[function.name] == 1 and command_return.fullmatch(tail):
                builders.append(function.name)
            elif name_counts[function.name] == 1 and (not tail.strip() or tail.strip().startswith("where")):
                non_builders.append(function.name)  # no return type: it returns `()`, not a Command
            elif name_counts[function.name] == 1 and tail.strip().startswith("->"):
                return_type = tail.strip()[2:].strip()
                # A return type naming Command (`Result<Command>`), a trait object, `Self` or a bare generic
                # could still hand back a Command, so only a plain other type is known not to.
                if not re.search(r"\bCommand\b", return_type) \
                        and not any(re.search(r"\b" + re.escape(alias) + r"\b", return_type) for alias in aliases) \
                        and not re.match(r"(?:Self|impl|dyn)\b", return_type) \
                        and not re.fullmatch(r"[A-Z]", return_type.split()[0] if return_type else ""):
                    non_builders.append(function.name)
        for function in found:
            if command_parameters[id(function)]:
                parameters_of[id(function)] = [(name, True if name in command_parameters[id(function)] else state)
                                               for name, state in parameters_of[id(function)]]
            tracked = unknown = False
            if FINISH.search(function.body) or UFCS_ANY.search(function.body):
                tracked, unknown = runs_command(function.body, builders, non_builders, parameters_of[id(function)],
                                                aliases)
            local_finish[id(function)] = tracked
            # The body-wide fallback is the safety net for a finish the tracker cannot attribute (a local bound
            # from another module's builder, a pattern-bound Command, a field): it counts only when some finish's
            # receiver is of unknown type, so a finish on a local known to be another type does not trip it.
            fallback_finish[id(function)] = unknown and bool(builds.search(function.body))
    starting = {}

    def listed_or_chain(function):
        return next((name for name, (short, pattern) in patterns.items()
                     if short in function.body and pattern.search(function.body)), None) or next(
            (f"{name} -> {chain}" for name, chain in starting.items()
             if name in function.body and local_call(name).search(function.body)), None)

    def how(function):
        if SPAWN.search(function.body) or command and FINISH.search(function.body) and builds.search(function.body):
            return "runs a Command"
        if command and FINISH.search(function.body) and (
            any(direct_finish(function.body, parameter) for parameter in command_parameters[id(function)])
            or any(name in function.body and direct_finish(function.body, name, call=True) for name in builders)
        ):
            return "runs a Command"
        return listed_or_chain(function)

    # The body-wide look above, guarded by the tracker verdicts: a tracked finish counts, and without a spawn
    # or a fallback finish it must not name a finish on a receiver known to be another type.
    how_body_wide = how

    def how(function):
        if command and local_finish[id(function)]:
            return "runs a Command"
        if not SPAWN.search(function.body) and not fallback_finish.get(id(function)):
            return listed_or_chain(function)
        return how_body_wide(function)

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
