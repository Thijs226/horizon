#!/usr/bin/env python3
"""verify-tree's guard of the unit tier: a test that starts a child process is a daily test.

Fails naming every `#[test]` function that is not `#[ignore]`d and starts a process, directly or through a helper
function of the same file. A function starts one when its body:
- runs a built `Command`: `.spawn()` (a thread's `spawn` takes its closure, so an empty one is a process's), or
  `.output()` / `.status()` in a file that names `Command` and a body that builds one (`Command`, `.arg(`, `.args(`,
  `.env(`, `.current_dir(`, or construction through an explicit `std::process::Command` import or `type` alias, resolved in
  the scope it is used in, also when a tuple, `match`, `if let`, `while let`, `let ... else` or `for` pattern binds what it built). Other types also
  have these methods, such as a status effect's `.status()`;
  A direct finish on an explicitly Command-typed parameter (an imported alias counts as the type too, in its scope) or a bare same-file Command-returning helper also counts;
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
same-file helper `new` that starts a process also matches another type's `new(` in that file; a `Command` alias
counts only where its import is in scope (a shadowing type, module or generic parameter hides it); a helper in another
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
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.ci import check_game_boot_tests, rust_tests  # noqa: E402
from tools.layering.rust_text import use_leaves  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SPAWNS = Path(__file__).with_name("process-spawns.txt")
SPAWN = re.compile(r"\.\s*spawn\s*\(\s*\)")
FINISH = re.compile(r"\.\s*(?:output|status)\s*\(\s*\)")
BUILDS = re.compile(r"\bCommand\b|\.\s*(?:args?|env|current_dir)\s*\(")
COMMAND = re.compile(r"\bCommand\b")
COMMAND_PATHS = frozenset({("std", "process", "Command"), ("tokio", "process", "Command"),
                           ("process", "Command")})
IDENT = r"(?:r#)?[^\W\d]\w*"
COMMAND_TYPE = r"(?:(?:(?:::\s*)?(?:std|tokio)\s*::\s*)?process\s*::\s*)?Command"
COMMAND_ALIAS = re.compile(rf"\bCommand\s+as\b|\btype\s+{IDENT}\s*=\s*{COMMAND_TYPE}\s*;")
SCOPE_EVENT = re.compile(
    rf"\buse\s+(?P<imports>[^;]+);|(?P<module>\bmod\s+{IDENT}\s*\{{)"
    rf"|\btype\s+(?P<alias>{IDENT})\s*=\s*(?P<target>{COMMAND_TYPE}|{IDENT})\s*;"
    rf"|\b(?:struct|enum|union|trait|type|mod)\s+(?P<binding>{IDENT})|(?P<brace>[{{}}])"
)
RUST_TOKEN = re.compile(rf"{IDENT}|::|==|=>|[^\s]")
WRAPPERS = {"Some", "Ok", "Err"}
KEEPS_VALUE = {"as_mut", "as_ref", "iter", "iter_mut", "into_iter", "take", "unwrap", "expect"}
COMMAND_METHODS = {"arg", "args", "env", "envs", "env_remove", "env_clear", "current_dir", "stdin", "stdout", "stderr"}
SIGNATURE_TYPE = rf"(?:{COMMAND_TYPE}|{IDENT})"
COMMAND_PARAM = re.compile(r"\s*(?:mut\s+)?([A-Za-z_]\w*)\s*:\s*"
                           r"(?:&\s*(?:'\w+\s+)?(?:mut\s+)?)?" + "(" + SIGNATURE_TYPE + r")\s*")
COMMAND_RETURN = re.compile(r"\s*->\s*(" + SIGNATURE_TYPE + r")\s*(?:where\b.*)?", re.S)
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
IDENT_RE = re.compile(r"[A-Za-z_]\w*\Z")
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


def generic_type_parameters(signature):
    """Names of outer type parameters, not names in their nested bounds."""
    text = signature.lstrip()
    if not text.startswith("<"):
        return set()
    stop = signature_group_end(text, 0)
    if stop is None:
        return set()
    names = set()
    start = offset = 1
    while match := SIGNATURE_DELIMITERS.search(text, offset, stop):
        token = match[0]
        offset = match.end()
        if token in GROUP_END:
            offset = signature_group_end(text, match.start())
            if offset is None:
                return set()
        elif token in {",", ">"}:
            # Lifetime and const parameters don't shadow a type alias.
            if (name := re.match(rf"\s*({IDENT})(?!\w)", text[start:match.start()])) and name[1] != "const":
                names.add(name[1].removeprefix("r#"))
            start = offset
            if token == ">":
                break
    return names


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
            if not IDENT_RE.fullmatch(token.removeprefix("r#")):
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
    # Repeat until nothing new: an alias may import through another alias, declared before or after it.
    found = True
    while found:
        found = False
        for path, alias in imports:
            for name in list(names):
                parts = name.split("::")
                for split in range(1, len(parts) + 1):
                    if path[-split:] == parts[:split]:
                        candidate = "::".join([alias, *parts[split:]])
                        if candidate not in names:
                            names.append(candidate)
                            found = True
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
            if text == "<" and (IDENT_RE.fullmatch(previous) or previous in ("::", ">", ">>")):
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
        if len(simple) == 1 and IDENT_RE.fullmatch(simple[0].removeprefix("r#")) \
                and simple[0].removeprefix("r#") != "self":
            annotation = " ".join(stripped[colon + 1:]) if colon is not None else ""
            state = bool(annotation_pattern.fullmatch(annotation)) if colon is not None else None
            bindings.append((simple[0].removeprefix("r#"), state))
        else:
            bindings += [(name, None) for name in pattern_names(pattern)]
    return bindings


def runs_command(body, builders, non_builders, parameters, aliases=(), resolves=None, body_start=0):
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

    def alias_at(index, name):
        # An imported alias counts only where its import is in scope at that token: a sibling module's
        # same-named type, or a shadowing import inside the body, is not a `Command`.
        return name in aliases and (resolves is None or resolves(body_start + tokens[index][1], name))

    def scoped_aliases(index, shadowed=()):
        return {alias for alias in aliases if alias not in shadowed and alias_at(index, alias)}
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
        while cursor + 1 < len(texts) and IDENT_RE.fullmatch(name_at(cursor) or "") and texts[cursor + 1] == "::":
            segments.append(name_at(cursor))
            cursor += 2
        if cursor < len(texts) and texts[cursor] == ">":  # a qualified path: <Command>::new(...)
            cursor += 1
            if cursor + 1 < len(texts) and texts[cursor] == "::":
                cursor += 1
        if segments and (segments[-1] == "Command" and all(
                segment in ("std", "tokio", "process") for segment in segments[:-1])
                or len(segments) == 1 and alias_at(index, segments[0])) and name_at(cursor) == "new":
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
        # A same-file builder: bare, or through self::/Self::/super::/Type:: (never a module path).
        cursor = index
        if (name_at(cursor) in ("self", "Self", "super") or (name_at(cursor) or "")[:1].isupper()) \
                and cursor + 1 < len(texts) and texts[cursor + 1] == "::":
            cursor += 2
        if name_at(cursor) in builders and (end := call_end(cursor + 1)) is not None:
            # A local of the same name shadows the helper function.
            return (cursor != index or visible(name_at(cursor)) is None) and chain(end, finish=False)
        entry = visible(name_at(index)) if IDENT_RE.fullmatch(name_at(index) or "") else None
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
        entry = visible(name_at(index)) if IDENT_RE.fullmatch(name_at(index) or "") else None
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
                if text == "<" and cursor and (IDENT_RE.fullmatch(previous) or previous in ("::", ">", ">>")):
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
                if text == "<" and (IDENT_RE.fullmatch(previous) or previous in ("::", ">", ">>")):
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
                if len(stripped) == 1 and IDENT_RE.fullmatch(stripped[0].removeprefix("r#")) and (
                        not opening or (texts[opening - 1] not in (".", "::")
                                        and not IDENT_RE.fullmatch(name_at(opening - 1) or ""))):
                    cursor = opening + 1 + inner.index(stripped[0])  # a parenthesized receiver: `(c).output()`
                    continue
                method = opening - 1
                if method >= 1 and name_at(method) in BUILDER_METHODS and texts[method - 1] == ".":
                    cursor = method - 2  # through a builder chain: `c.args(x).output()` is a finish on `c`
                    continue
                if method >= 0 and name_at(method) in builders | non_builders \
                        and visible(name_at(method)) is not None:
                    return True  # a local shadows the same-file helper: its return is not the helper's
                return bool(method >= 0 and name_at(method) in non_builders
                            and visible(name_at(method)) is None
                            and (not method or texts[method - 1] not in (".", "::")))
            if IDENT_RE.fullmatch(name_at(cursor) or "") and (not cursor or texts[cursor - 1] not in (".", "::", "'")):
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
            if len(simple) == 1 and IDENT_RE.fullmatch(simple[0].removeprefix("r#")):
                if colon is not None:
                    annotation = body[tokens[index + 1 + colon][2]:tokens[end][1]] if end < len(texts) else ""
                    # An alias annotation counts only where that alias resolves to `Command` here.
                    state = bool(annotation_pattern.fullmatch(annotation)) and (
                        bool(COMMAND_ANNOTATION.fullmatch(annotation)) or any(
                            alias_at(cursor, name_at(cursor))
                            for cursor in range(index + 2 + colon, end)))
                    if not state and end < len(texts) and texts[end] == "=" and rhs_is_command(end + 1):
                        state = True  # annotated with another name, but bound from a tracked builder
                    elif not state and any(name_at(cursor) == "Command" or alias_at(cursor, name_at(cursor))
                                           for cursor in range(index + 2 + colon, end)):
                        state = None  # a wrapper such as `Box<Command>` may still run it through autoderef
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
                bound_names = pattern_names(texts[index + 1:end])
                # One name drawn from an array that starts with a tracked Command is itself a Command.
                state = True if len(bound_names) == 1 and texts[end + 1:end + 2] == ["["] \
                    and rhs_is_command(end + 2) else None
                if body_index is not None:
                    pending.setdefault(body_index, []).extend(
                        (bound_name, state, brace + 1, None) for bound_name in bound_names)
                else:
                    for bound_name in bound_names:
                        bind(bound_name, state, brace + 1)
        elif text == "fn" and index + 1 < len(texts) and IDENT_RE.fullmatch(name_at(index + 1) or ""):
            signature_text = body[tokens[index + 1][2]:]
            parameters_text, _ = outer_signature(signature_text)
            for bound_name, state in param_bindings(
                    [[match[0] for match in TOKEN.finditer(parameter)] for parameter in parameters_text],
                    scoped_aliases(index, generic_type_parameters(signature_text))):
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
                bound = param_bindings(split_top(texts[index + 1:cursor]), scoped_aliases(index))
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
        elif IDENT_RE.fullmatch(name or "") and (text.startswith("r#") or name not in KEYWORDS):
            following = texts[index + 1] if index + 1 < len(texts) else None
            if name == "Command" and previous != ".":
                # A UFCS finish, with any std/tokio/process prefix or <Command> wrapper, but no other module's
                # Command: the prefix segments before this one must be exactly those.
                segments, cursor = [], index
                while cursor >= 2 and texts[cursor - 1] == "::" and IDENT_RE.fullmatch(name_at(cursor - 2) or ""):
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
            if (name in ("std", "tokio", "process", "Command") or alias_at(index, name)) and previous != "." \
                    and not (previous == "::" and index >= 2
                             and (IDENT_RE.fullmatch(name_at(index - 2) or "") or texts[index - 2] in (">", ")", "]"))):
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


def command_alias_scopes(source):
    """Resolve explicit process aliases to their lexical block or module."""
    events = list(SCOPE_EVENT.finditer(source))
    imports = {event.start(): use_leaves(event["imports"].replace("r#", ""))
               for event in events if event["imports"]}
    names = {name for leaves in imports.values() for path, name in leaves
             if path in COMMAND_PATHS and name not in ("Command", "_")}
    # `type D = C;` names whatever `C` does, so one alias can lead to the next.
    aliases = [(event["alias"].removeprefix("r#"), event["target"].removeprefix("r#"))
               for event in events if event["alias"]]
    names |= {name for name, target in aliases if re.fullmatch(COMMAND_TYPE, target)}
    while more := {name for name, target in aliases if target in names} - names:
        names |= more
    names.discard("Command")
    if not names:
        return names, None
    # A bare `Command` is taken for a process's unless the file has another item of that name.
    default = {"Command": not any((event["binding"] or event["alias"] or "").removeprefix("r#") == "Command"
                                  for event in events)}

    def lookup(frames, name):
        """Whether `name` is a process's Command. An alias may stand before what it names, so its target is
        looked up only here, where the alias stands and with every item of the file known."""
        seen = set()
        while True:
            frame = next((frame for frame in reversed(frames) if name in frame), None)
            if frame is None:
                return default.get(name, False)
            if isinstance(frame[name], bool):
                return frame[name]
            if (id(frame), name) in seen:
                return False  # Aliases that name each other.
            seen.add((id(frame), name))
            frames, name = frame[name]

    frames = [({},)]
    offsets, scopes = [0], [frames[-1]]
    for event in events:
        if event["imports"]:
            frames[-1][-1].update((name, path in COMMAND_PATHS) for path, name in imports[event.start()]
                                   if name in names or name == "Command")
            continue
        if binding := event["alias"] or event["binding"]:
            name, target = binding.removeprefix("r#"), (event["target"] or "").removeprefix("r#")
            if name in names or name == "Command":
                frames[-1][-1][name] = (frames[-1], target) if target and "::" not in target else bool(target)
            continue
        if event["module"]:
            frames.append(({},))  # A child module has its own import namespace.
        elif event["brace"] == "{":
            frames.append((*frames[-1], {}))
        elif len(frames) > 1:
            frames.pop()
        offsets.append(event.end())
        scopes.append(frames[-1])

    def resolves(offset, name):
        frames = scopes[bisect_right(offsets, offset) - 1]
        return lookup(frames, name)

    return names, resolves


def pattern_scopes(values, ends, size):
    """Recognize the names that loops, conditional patterns, tuple lets, let-else and match arms bind.

    Each name comes with the expressions it can take its value from, as (start, stop) token
    ranges: the checker does not infer a pattern binding's type, only whether one of them builds
    a Command. A tuple, an array or `Some(..)` is matched part by part with an expression of the
    same shape. Where the shapes can't be compared, a name takes the whole expression only if it
    is the pattern's one name: which of several gets the Command isn't known. Skip nested groups
    while locating the enclosing expression delimiters.
    """
    starts, stops, locals_after, pattern_lets = {}, {}, {}, set()

    def top_level(start, stop):
        while start < stop:
            yield start
            start = ends.get(start, start + 1)

    def elements(start, stop):
        """The parts of a tuple or array that is all of start..stop, or None."""
        while start < stop and values[start] in {"&", "mut"}:
            start += 1
        if start >= stop or values[start] not in {"(", "["} or ends.get(start) != stop:
            return None
        parts, begin = [], start + 1
        for i in top_level(start + 1, stop - 1):
            if values[i] == ",":
                parts.append((begin, i))
                begin = i + 1
        return parts + [(begin, stop - 1)] if begin < stop - 1 else parts

    def wrapper(start, stop):
        """`Some`, `Ok` or `Err` around all of start..stop, or None."""
        named = values[start] in WRAPPERS and values[start + 1] == "(" and ends.get(start + 1) == stop
        return values[start] if start < stop and named else None

    def bindings_in(start, stop, sources):
        """The names of a pattern, each with those of `sources` it can take its value from."""
        found = {values[i]: [] for i in range(start, stop) if values[i].isidentifier()
                 and values[i] not in {"mut", "ref", "_", "true", "false"}
                 and values[i - 1] not in {"::", "."}
                 and values[i + 1] not in {"::", ":", "(", "{"}}
        if not found:
            return found
        around, pattern = wrapper(start, stop), elements(start, stop)
        for source in sources:
            other, built = wrapper(*source), elements(*source)
            if around and other:
                parts = [((start + 1, stop), (source[0] + 1, source[1]))] if around == other else []
            elif pattern and built:
                # `..` stands for the elements between those before and those after it.
                rest = next((n for n, (at, _) in enumerate(pattern) if values[at] == values[at + 1] == "."), None)
                if rest is None:
                    parts = zip(pattern, built) if len(pattern) == len(built) else []
                else:
                    after = len(pattern) - rest - 1
                    parts = [*zip(pattern[:rest], built), *zip(pattern[rest + 1:], built[len(built) - after:])]
            else:
                if len(found) == 1:
                    next(iter(found.values())).append(source)
                continue
            for part, value in parts:
                for name, ranges in bindings_in(*part, [value]).items():
                    found[name] += ranges
        return found

    def shadow(start, stop, sources, visible_from, visible_to):
        names = bindings_in(start, stop, sources)
        if names and visible_from < visible_to:
            starts.setdefault(visible_from, []).append(names)
            stops[visible_to] = stops.get(visible_to, 0) + 1

    def items(start, stop):
        """What a loop over start..stop goes through: the elements of an array or `vec!`, or else that expression."""
        whole = (start, stop)
        if values[stop - 4] == "." and values[stop - 3] in {"iter", "iter_mut", "into_iter"}:
            stop -= 4
        if values[start:start + 2] == ["vec", "!"]:
            start += 2
        found = elements(start, stop)
        return [whole] if found is None else found

    def arms(opening, source):
        stop = ends[opening] - 1
        # The direct tokens of a match body contain its arrows. Nested matches
        # are handled separately, not mistaken for arms of this match.
        direct = list(top_level(opening + 1, stop))
        if not any(values[i] == "=>" for i in direct):
            return False
        arm = 0
        while arm < len(direct):
            arrow = next((j for j in range(arm, len(direct)) if values[direct[j]] in {"=>", ","}), None)
            if arrow is None or values[direct[arrow]] != "=>":
                break
            guard = next((direct[j] for j in range(arm, arrow) if values[direct[j]] == "if"), direct[arrow])
            value = arrow + 1
            if value == len(direct):
                break
            end = value
            while end < len(direct):
                at = direct[end]
                if values[at] == ",":
                    break
                if values[at] == "=>":
                    # An unsupported comma-less compound arm: do not extend
                    # the preceding pattern into the next arm.
                    return True
                end += 1
                if values[at] == "{" and (end == len(direct) or
                        values[direct[end]] not in {".", "?", "(", "[", "+", "-", "*", "/", "%", "&", "|",
                                                    "^", "<", ">", "=", "==", "!", "as", "else"}):
                    # Block-valued arms can omit the comma.
                    break
            visible_to = direct[end] if end < len(direct) else stop
            shadow(direct[arm], guard, [source], guard if guard != direct[arrow] else direct[value], visible_to)
            arm = end + (end < len(direct) and values[direct[end]] == ",")
        return True

    # A conditional pattern binds only in its successful body, not the
    # scrutinee or else branch. For let-else the pattern binds after the
    # diverging else block, for the rest of the surrounding lexical block.
    # Inspect conditional lets first so they are not treated as statements.
    for i in range(size):
        if values[i] in {"if", "while"} and values[i + 1] == "let":
            pattern_lets.add(i + 1)
            separator = next((j for j in top_level(i + 2, size) if values[j] in {"=", ";", "}", "=>"}), None)
            if separator is None or values[separator] != "=":
                continue
            opening = next((j for j in top_level(separator + 1, size)
                            if values[j] in {"{", ";", "}", "=>"}), None)
            if opening is None or values[opening] != "{" or opening not in ends:
                continue
            if values[separator + 1] == "{":
                opening = ends[opening]
                if values[opening] != "{" or opening not in ends:
                    continue
            elif values[separator + 1] in {"if", "match", "loop", "unsafe", "async", "const"}:
                continue  # Complex scrutinee: don't guess which block is the body.
            shadow(i + 2, separator, [(separator + 1, opening)], opening + 1, ends[opening] - 1)
        elif values[i] == "let" and i not in pattern_lets:
            separator = next((j for j in top_level(i + 1, size) if values[j] in {"=", ";", "}", "=>"}), None)
            if separator is None or values[separator] != "=":
                continue
            # The else must end this statement. In particular do not take an
            # ordinary if-expression's else as the diverging let-else branch.
            if values[separator + 1] == "if":
                continue
            following = next((j for j in top_level(separator + 1, size)
                              if values[j] in {"else", ";", "}", "=>"}), None)
            if (following is not None and values[following] == "else"
                    and values[following + 1] == "{" and following + 1 in ends
                    and values[ends[following + 1]] == ";"):
                pattern_lets.add(i)
                locals_after.setdefault(ends[following + 1] + 1, {}).update(
                    bindings_in(i + 1, separator, [(separator + 1, following)]))
            elif following is not None and values[following] == ";" and values[i + 1] in {"(", "[", "&"}:
                pattern_lets.add(i)
                typed = next((j for j in top_level(i + 1, separator) if values[j] == ":"), separator)
                locals_after.setdefault(following + 1, {}).update(
                    bindings_in(i + 1, typed, [(separator + 1, following)]))

    seen_matches = set()
    for i in reversed(range(size)):
        if values[i] == "for":
            separator = next((j for j in top_level(i + 1, size)
                              if values[j] in {"in", "{", ";", "}", "=>"}), None)
            if separator is None or values[separator] != "in":
                continue
            opening = next((j for j in top_level(separator + 1, size)
                            if values[j] in {"{", ";", "}", "=>"}), None)
            if opening is None or values[opening] != "{" or opening not in ends:
                continue
            # A block-valued iterable is evaluated before the pattern binds.
            # Only peel such a block when the iterable starts as a block
            # expression; a separate block following a normal loop is not its body.
            if values[separator + 1] in {"{", "if", "match", "loop", "unsafe", "async", "const"}:
                following = ends[opening]
                if values[following] != "{" or following not in ends:
                    continue  # More complex iterable expression: don't guess.
                opening = following
            shadow(i + 1, separator, items(separator + 1, opening), opening + 1, ends[opening] - 1)
        elif values[i] == "match":
            for j in top_level(i + 1, size):
                if values[j] in {";", "}", "=>", ","}:
                    break
                if values[j] == "{" and j in ends and j not in seen_matches and arms(j, (i + 1, j)):
                    seen_matches.add(j)
                    break
    return starts, stops, locals_after, pattern_lets


def command_alias_activity(body, body_start, names, resolves, parameters=()):
    """Find a finishing call and any builder calls on known command alias receivers."""
    tokens = list(RUST_TOKEN.finditer(body))
    values = [token[0].removeprefix("r#") for token in tokens] + ["", "", ""]
    ends, groups = {}, []
    for i, value in enumerate(values):
        if value in ("(", "[", "{"):
            groups.append(i)
        elif value in (")", "]", "}") and groups:
            ends[groups.pop()] = i + 1
    starts, stops, locals_after, pattern_lets = pattern_scopes(values, ends, len(tokens))
    bindings, builder_calls = [dict.fromkeys(parameters, True)], set()

    def expression(start):
        if start >= len(tokens) or (start and values[start - 1] in (".", "::")):
            return False, False
        receiver = start
        closing = []
        if values[start] == "(":
            previous = values[start - 1] if start else ""
            # The parentheses of a call or macro do not group its argument as a receiver.
            if previous in {")", "]", ">", "!", "?"} or (
                previous.isidentifier() and previous not in {"return", "break", "yield"}
            ):
                return False, False
        # Peel nested groups, references and explicit dereferences, including
        # an ungrouped borrow on a binding or assignment RHS. A tuple or
        # unrelated expression cannot stand in for a Command receiver.
        while values[receiver] in ("(", "&", "*"):
            if values[receiver] == "(":
                end = ends.get(receiver)
                if end is None:
                    return False, False
                closing.append(end)
                receiver += 1
            else:
                borrow = values[receiver] == "&"
                receiver += 1
                if borrow and values[receiver] == "mut":
                    receiver += 1
        name = values[receiver]
        if (name in names and values[receiver + 1:receiver + 4] == ["::", "new", "("]
                and resolves(body_start + tokens[receiver].start(), name)):
            after = ends.get(receiver + 3)
        else:
            if not next((block[name] for block in reversed(bindings) if name in block), False):
                return False, False
            after = receiver + 1
        while after is not None:
            if closing and after == closing[-1] - 1:
                after = closing.pop()
                continue
            if values[after] != "." or values[after + 2] != "(":
                break
            method = values[after + 1]
            if method in ("status", "output"):
                return False, True
            if method not in COMMAND_METHODS:
                return False, False
            builder_calls.add(tokens[after].start())
            after = ends.get(after + 2)
        return after is not None and not closing, False

    def builds(source):
        """Whether an expression hands out a builder: itself, or in a tuple, an array or an enum's value."""
        i, stop = source
        while i < stop:
            if expression(i)[0]:
                return True
            previous = values[i - 1] if i else ""
            opens = values[i] == "[" or values[i] == "(" and (
                previous in WRAPPERS or not (previous.isidentifier() or previous in {")", "]", ">", "!", "?"}))
            after = ends.get(i, i + 1)
            # A method can turn what is inside into something else, as `Some(C::new("x")).map(Ui::new)` does.
            if opens and values[after] == "." and values[after + 1] not in KEEPS_VALUE:
                return False
            i = i + 1 if opens else after
        return False

    def bound(names):
        return {name: any(builds(source) for source in sources) for name, sources in names.items()}

    for i, value in enumerate(values[:len(tokens)]):
        for _ in range(stops.get(i, 0)):
            bindings.pop()
        bindings.extend([bound(names) for names in starts.get(i, ())])
        bindings[-1].update(bound(locals_after.get(i, {})))
        if value == "{":
            bindings.append({})
        elif value == "}" and len(bindings) > 1:
            bindings.pop()
        elif value == "let" and i not in pattern_lets:
            name_at = i + (2 if values[i + 1] == "mut" else 1)
            name, after = values[name_at], name_at + 1
            if name.isidentifier() and values[after] in (":", "=", ";"):
                while values[after] not in ("=", ";", "{", "}", ""):
                    after += 1
                builder, ran = expression(after + 1) if values[after] == "=" else (False, False)
                if ran:
                    return True, builder_calls
                bindings[-1][name] = builder
        elif value == "(" and expression(i)[1]:
            return True, builder_calls
        elif value.isidentifier():
            if values[i + 1] == "=" and values[i - 1] not in ("let", "mut", ".", "::"):
                scope = next((block for block in reversed(bindings) if value in block), None)
                if scope is not None:
                    scope[value], ran = expression(i + 2)
                    if ran:
                        return True, builder_calls
            elif expression(i)[1]:
                return True, builder_calls
    return False, builder_calls


def offenders_in(source, listed):
    """(test function, how it starts a process) for every un-ignored test in `source` that starts one."""
    if not TEST_HINT.search(source):
        return []
    names = aliased_names(source, listed)
    # A `Command` in a comment or a string literal is not a constructed process (the bodies checked below are
    # already blanked by rust_tests.functions), so decide this on a comment/string-free view of the source.
    # Plain substrings first, as rust_tests.blank is slow and most test files have nothing to find.
    spawns = "spawn" in source and bool(SPAWN.search(source))
    clean = rust_tests.blank(source) if "Command" in source else ""
    command = bool(clean and COMMAND.search(clean))
    if not spawns and not command and not any(
            all(part in source for part in name.split("::")) for name in names):
        return []
    aliases, resolves = command_alias_scopes(clean) if command and COMMAND_ALIAS.search(clean) else ((), None)
    # A regex search per function and name is most of the scan's time: a body without the name's last part can't match.
    patterns = {name: (name.rsplit("::", 1)[-1], check_game_boot_tests.call(name)) for name in names}
    body_starts = [] if aliases else None
    found = rust_tests.functions(source, WINDOWS, body_starts=body_starts)
    # Only unique names: two same-file helpers with the same name may return different types.
    name_counts = Counter(function.name for function in found) if command else {}
    builders, non_builders, parameters_of, local_finish, fallback_finish = [], [], {}, {}, {}
    command_parameters, alias_activity = {}, {}
    if command:
        for index, function in enumerate(found):
            offset = body_starts[index] if aliases else None
            parameters, tail = outer_signature(function.signature)
            visible_aliases = set(aliases) - generic_type_parameters(function.signature) if aliases else ()

            def alias_type(type_name, visible=visible_aliases, at=offset):
                name = type_name.removeprefix("r#")
                return bool(name in visible and resolves(at - 1, name))

            # Parameters annotated with an alias count only where that alias resolves at this signature.
            scoped = {alias for alias in visible_aliases if resolves(offset - 1, alias)} if aliases else ()
            parameters_of[id(function)] = param_bindings(
                [[match[0] for match in TOKEN.finditer(parameter)] for parameter in parameters], scoped)
            command_parameters[id(function)] = []
            alias_parameters = []
            for parameter in parameters:
                if match := COMMAND_PARAM.fullmatch(parameter):
                    if re.fullmatch(COMMAND_TYPE, match[2]):
                        command_parameters[id(function)].append(match[1])
                    elif alias_type(match[2]):
                        alias_parameters.append(match[1])
            if name_counts[function.name] == 1 and (returned := COMMAND_RETURN.fullmatch(tail)):
                if re.fullmatch(COMMAND_TYPE, returned[1]) or alias_type(returned[1]):
                    builders.append(function.name)
            if name_counts[function.name] == 1 and function.name not in builders:
                if not tail.strip() or tail.strip().startswith("where"):
                    non_builders.append(function.name)  # no return type: it returns `()`, not a Command
                elif tail.strip().startswith("->"):
                    return_type = tail.strip()[2:].strip()
                    # A return type naming Command (`Result<Command>`), an imported alias, a trait object,
                    # `Self` or a bare generic could still hand back a Command, so only a plain other type
                    # is known not to.
                    if not re.search(r"\bCommand\b", return_type) \
                            and not any(re.search(r"\b" + re.escape(alias) + r"\b", return_type)
                                        for alias in aliases) \
                            and not re.match(r"(?:Self|impl|dyn)\b", return_type) \
                            and not re.fullmatch(r"[A-Z]", return_type.split()[0] if return_type else ""):
                        non_builders.append(function.name)
            if visible_aliases and FINISH.search(function.body) and (
                    alias_parameters or any(alias in function.body for alias in visible_aliases)):
                alias_activity[id(function)] = command_alias_activity(
                    function.body, offset, visible_aliases, resolves, alias_parameters)
        for index, function in enumerate(found):
            tracked = unknown = False
            if FINISH.search(function.body) or UFCS_ANY.search(function.body):
                visible_aliases = set(aliases) - generic_type_parameters(function.signature) if aliases else ()
                tracked, unknown = runs_command(
                    function.body, builders, non_builders, parameters_of[id(function)],
                    visible_aliases, resolves, body_starts[index] if aliases else 0)
            local_finish[id(function)] = tracked
            # The body-wide fallback is the safety net for a finish the tracker cannot attribute (a local bound
            # from another module's builder, a pattern-bound Command, a field): it counts only when some finish's
            # receiver is of unknown type, so a finish on a local known to be another type does not trip it.
            fallback_finish[id(function)] = unknown
    starting = {}

    def listed_or_chain(function):
        body = function.body
        return next((name for name, (short, pattern) in patterns.items()
                     if short in body and pattern.search(body)), None) or next(
            (f"{name} -> {chain}" for name, chain in starting.items()
             if name in body and local_call(name).search(body)), None)

    def how(function):
        body = function.body
        ran_alias, alias_builders = alias_activity.get(id(function), (False, ()))
        if SPAWN.search(body) or ran_alias or local_finish.get(id(function)):
            return "runs a Command"
        if command and FINISH.search(body):
            # Alias constructors and their builder calls need an actual finishing call on the same receiver:
            # they are not body-wide evidence that some other receiver's finish runs a process. A `use`
            # naming Command is not construction either.
            direct_body = body
            if aliases and "use" in body:
                direct_body = check_game_boot_tests.USE.sub(lambda match: " " * len(match[0]), body)
            if alias_builders:
                builds_direct = any(match.start() not in alias_builders for match in BUILDS.finditer(direct_body))
            else:
                builds_direct = BUILDS.search(direct_body)
            if fallback_finish.get(id(function)) and (builds_direct
                    or any(direct_finish(body, parameter)
                           for parameter in command_parameters.get(id(function), ()))
                    or any(name in body and direct_finish(body, name, call=True) for name in builders)):
                return "runs a Command"
        return listed_or_chain(function)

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
