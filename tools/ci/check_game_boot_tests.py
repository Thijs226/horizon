#!/usr/bin/env python3
"""Check the unit tier: a test that boots the game is a daily test.

Fails naming every `#[test]` function that is not `#[ignore]`d and uses a game-boot fixture, directly or through a
helper function of the same file: calling it, or taking it as a value (`let boot = with_game;`, `run(with_game)`),
counts either way, since the value is the fixture. Explicit `use` aliases of fixtures in that file count too. The
fixtures are the names in tools/ci/game-boot-fixtures.txt (one file: add a new fixture there). `verify` runs
without prepared data, so such a test either fails there or returns early having checked nothing. The daily run
(tools/ci/ignored-tests/) runs it with the data. Move one with `#[ignore = "daily"]` and its row,
`python3 tools/ci/move_to_daily.py apply LIST`.

Limits (tools/ci/rust_tests.py reads the source, it does not compile it): uses are matched by name, so a helper
in another file, a method reached through a trait, or a call a macro writes is not followed, and a same-named
function imported from elsewhere counts. A field or method of a fixture's name is not the fixture (fixtures are
free or associated functions), but a same-file helper may be a method, so `obj.helper()` counts and the field
`obj.helper` does not. A local binding of the same name (a parameter, `let`, `for`, closure or match pattern, or
a nested item) shadows the fixture or helper from where Rust scopes it, approximated lexically: a `match` or
closure in a condition or scrutinee, an or-pattern closure parameter, and a binding a macro writes can be read
wrong. Builds nothing.

In the launcher's separate workspace, `Game::new` builds a release model and `with_game` supplies mock
shader-API metadata. Those two names count as engine fixtures only outside that workspace.

Usage: check_game_boot_tests.py [FILE.rs...]   (default: every tracked .rs file under crates/ and launcher/)
"""

import re
import subprocess
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.ci import rust_tests  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("game-boot-fixtures.txt")
LAUNCHER_MODEL_NAMES = {"Game::new", "with_game"}
USE = re.compile(r"(?<!r#)\buse\s+([^;]+);")
AS = re.compile(r"(?<!r#)\bas\b")
IMPORT_ALIAS = re.compile(r"([^\s:{},*]+)\s+as\s+([^\s:{},*]+)")
IDENT = re.compile(r"(?:r#)?[^\W\d]\w*")
BRACES = re.compile(r"[{}]")
# Words that are never the binding a pattern introduces (raw spellings, `r#match`, still bind).
KEYWORDS = frozenset({"_", "as", "async", "await", "break", "const", "continue", "crate", "dyn", "else", "enum",
                      "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop", "match", "mod", "move",
                      "mut", "pub", "ref", "return", "self", "Self", "static", "struct", "super", "trait", "true",
                      "type", "union", "unsafe", "use", "where", "while", "Some", "None", "Ok", "Err"})
# Strict keywords: a function or alias of one of these names is always written raw (`r#match()`), so the
# plain word in a body is the keyword, never a use of it. (`gen` is absent: plain in the launcher's
# Rust 2021, and a 2024 alias of it written `r#gen` still matches the optional raw prefix.)
RAW_KEYWORDS = frozenset({"as", "async", "await", "break", "const", "continue", "crate", "dyn", "else", "enum",
                          "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop", "match",
                          "mod", "move", "mut", "pub", "ref", "return", "self", "Self", "static", "struct",
                          "super", "trait", "true", "try", "type", "unsafe", "use", "where", "while"})


def fixtures(path=FIXTURES):
    """The fixture names (`with_game`, `Game::new`), from the list's rows; `#` starts a comment."""
    names = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        if not re.fullmatch(r"(?:[A-Za-z_]\w*::)*[A-Za-z_]\w*", entry):
            sys.exit(f"{path.name}:{number}: expected a function name or `Type::function`, found {entry!r}")
        names.append(entry)
    if not names:
        sys.exit(f"{path.name} lists no fixtures")
    return names


def _spelling(name):
    """`name` as written in a path, with or without a turbofish on any segment.

    A generic-argument group may follow any path segment (`Game::<T>::new`), as well as the function itself
    (`Game::new::<T>`), so a turbofish on the type cannot hide a fixture from the guard. A `Type::function`
    fixture may also be written as a qualified path (`<Game>::new`, `<crate::Game>::new`), where the closing
    `>` of the bracketed type stands before the `::` the plain spelling expects; the bracket must open the
    path (not a type's generic arguments, as in `Vec<Game>::new`, nor a turbofish, as in `f::<Game>::new`)."""
    args = r"<[^(){};]*>"
    # Between segments: `::`, optionally followed by a turbofish and another `::` (`Game::<T>::new`).
    separator = r"\s*::\s*(?:" + args + r"\s*::\s*)?"
    # On the final segment: an optional `::<...>`.
    function_turbofish = r"(?:::\s*" + args + r")?"
    segments = [(r"r#" if part.removeprefix("r#") in RAW_KEYWORDS else r"(?:r#)?")
                + re.escape(part.removeprefix("r#")) for part in name.split("::")]
    plain = separator.join(segments) + r"\s*" + function_turbofish
    if len(segments) < 2:
        return plain
    # Inside `<...>`, the type's own generic arguments are a plain `<...>` (`<Game<T>>::new`), and the
    # type may carry a path prefix of its own (`<crate::Game>::new`).
    type_path = separator.join(segments[:-1]) + r"(?:\s*" + args + r")?"
    prefix = r"(?:(?:r#)?[^\W\d]\w*\s*::\s*)*"
    qualified = (r"(?<![\w$#:<])<\s*" + prefix + type_path + r"\s*>\s*::\s*" + segments[-1]
                 + r"\s*" + function_turbofish)
    return r"(?:" + plain + r"|" + qualified + r")"


def call(name):
    """A call of `name` (a function, a method or `Type::function`), with or without a turbofish."""
    return re.compile(r"(?<![\w$#])" + _spelling(name) + r"\s*\(")


def reference(name):
    """A use of `name`: a call of it, or the name taken as a value (`let boot = with_game;`).

    The name must stand alone, not inside a longer identifier (`with_game_at`, `my_with_game`); what may
    precede or follow it (a field's `.`, a longer path's `::`, a macro's `!`) is judged in `_uses`, which
    also knows the body's local bindings. A lifetime (`'with_game`) is not a use."""
    return re.compile(r"(?<![\w$#'])" + _spelling(name) + r"(?!\w)")


def fixture_routes(source, names):
    """The spellings of fixtures in this file and the chains to report for them."""
    aliases = {}
    if "use" in source and AS.search(source) and any(name.partition("::")[0] in source for name in names):
        for imports in USE.findall(rust_tests.blank(source)):
            for original, alias in IMPORT_ALIAS.findall(imports):
                original = original.removeprefix("r#")
                alias = alias.removeprefix("r#")
                # Rust identifiers use Unicode identifier classes, including starts outside regex \w.
                if original.isidentifier() and alias.isidentifier() and alias != "_":
                    aliases.setdefault(original, []).append(alias)
    routes = {name: name for name in names}
    for name in names:
        imported, separator, method = name.partition("::")
        if imported not in aliases:
            continue
        seen = {imported}
        pending = deque([(imported, name)])
        while pending:
            original, chain = pending.popleft()
            for alias in aliases.get(original, ()):
                if alias in seen:
                    continue
                seen.add(alias)
                spelling = f"{alias}{separator}{method}"
                expanded = f"{spelling} -> {chain}"
                routes.setdefault(spelling, expanded)
                pending.append((alias, expanded))
    return routes


def _before(text, index):
    """The index of the last non-space character before `index`, or -1."""
    index -= 1
    while index >= 0 and text[index].isspace():
        index -= 1
    return index


def _after(text, index):
    """The index of the first non-space character at or after `index`."""
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _keyword_at(text, index, word):
    """Whether `word` stands alone at `index` (not inside a longer identifier or a path)."""
    if not text.startswith(word, index):
        return False
    before = text[index - 1] if index else ""
    after = text[index + len(word):index + len(word) + 1]
    return not (before.isalnum() or before in "_$#") and not (after.isalnum() or after == "_")


def _scan_top_level(text, start, match, end=None):
    """The first index at or after `start` where `match(index)` holds at delimiter depth zero.

    Delimiters are `()`, `[]` and `{}`; a turbofish's `::<...>` also nests, so its commas are not top level.
    Returns (index or None, where the scan stopped): an unmatched closer or `end` stops it, so the second
    value is where the expression being scanned ends when nothing matched."""
    end = len(text) if end is None else end
    depth = angle = 0
    index = start
    while index < end:
        if text.startswith(("->", "=>"), index):
            if not depth and not angle and match(index):
                return index, index
            index += 2
            continue
        if text.startswith("::", index):
            following = _after(text, index + 2)
            if following < end and text[following] == "<":
                angle += 1
                index = following + 1
                continue
        char = text[index]
        if char in "([{":
            if not depth and not angle and match(index):
                return index, index
            depth += 1
        elif char in ")]}":
            if not depth:
                return None, index
            depth -= 1
        elif char == "<" and angle and not depth:
            angle += 1  # a nested generic argument (`consume::<Vec<u8>, _>`), not a comparison
        elif char == ">" and angle and not depth:
            angle -= 1
        elif not depth and not angle and match(index):
            return index, index
        index += 1
    return None, end


def _matching(text, start, opening, closing):
    """The index just past the delimiter matching the one at `start` (len(text) if it never closes).

    For `<...>`, an arrow's `>` and one in a const expression's braces (`<{ N > 0 }>`) do not close it."""
    depth = braces = 0
    index = start
    while index < len(text):
        if text.startswith("->", index):
            index += 2
            continue
        char = text[index]
        if char == "{" and opening == "<":
            braces += 1
        elif char == "}" and braces:
            braces -= 1
        elif char == opening and not braces:
            depth += 1
        elif char == closing and not braces:
            depth -= 1
            if not depth:
                return index + 1
        index += 1
    return len(text)


def _brace_pairs(text):
    """(open, just past close) for every balanced `{...}` in blanked `text`."""
    pairs, stack = [], []
    for brace in BRACES.finditer(text):
        if brace[0] == "{":
            stack.append(brace.start())
        elif stack:
            pairs.append((stack.pop(), brace.end()))
    return pairs


def _enclosing(pairs, position, end):
    """The smallest brace block containing `position`, or the whole body (0, end)."""
    containing = [(start, stop) for start, stop in pairs if start < position < stop]
    return min(containing, key=lambda pair: pair[1] - pair[0], default=(0, end))


def _split_top_level(text, offset=0):
    """(start, end) of `text`'s comma-separated parts, commas in delimiters or generic arguments aside."""
    parts, start, depth, angle, index = [], 0, 0, 0, 0
    while index < len(text):
        if text.startswith(("->", "=>"), index):
            index += 2
            continue
        char = text[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "<" and not depth:
            before = _before(text, index)
            if before >= 0 and (text[before].isalnum() or text[before] in "_>?]"):
                angle += 1
        elif char == ">" and angle and not depth:
            angle -= 1
        elif char == "," and not depth and not angle:
            parts.append((offset + start, offset + index))
            start = index + 1
        index += 1
    parts.append((offset + start, offset + len(text)))
    return parts


def _pattern_bindings(text, offset=0):
    """(name, start, end) for every binding a pattern in `text` introduces.

    A constructor (`Some(x)`), a path segment (`Foo::Bar`), a struct pattern's name or field
    (`S { field: x }`, where `x` binds), and a range's ends (`A..=B`) are not bindings; everything else
    named in a pattern is, `mut`/`ref` and or-pattern alternatives included."""
    found = []
    for match in IDENT.finditer(text):
        raw, name = match[0], match[0].removeprefix("r#")
        if name in KEYWORDS and not raw.startswith("r#"):
            continue
        if match.start() and (text[match.start() - 1].isalnum() or text[match.start() - 1] == "_"):
            continue  # part of a number or a longer identifier the regex started inside
        before = text[:match.start()].rstrip()
        after = text[match.end():].lstrip()
        if before.endswith(("::", "..", "..=")) or after.startswith(("::", "(", "{", "..")):
            continue
        if after.startswith(":") and text.count("{", 0, match.start()) > text.count("}", 0, match.start()):
            continue  # a struct pattern's field name; a top-level `:` is a type ascription on the binding
        found.append((name, offset + match.start(), offset + match.end()))
    return found


def _parameter_bindings(text, offset=0):
    """The bindings a parameter list's patterns introduce (`mut x: usize`, `S { x }: S`, `(x, y): (A, B)`)."""
    found = []
    for start, end in _split_top_level(text, offset):
        part = text[start - offset:end - offset]
        for first, last in rust_tests.attribute_token_trees(part):
            part = part[:first] + " " * (last - first) + part[last:]
        colon, _ = _scan_top_level(part, 0, lambda index: part[index] == ":"
                                   and not part.startswith("::", index)
                                   and not part.startswith("::", index - 1))
        pattern = part if colon is None else part[:colon]
        found += _pattern_bindings(pattern, start)
    return found


def _generic_names(text):
    """(name, is_const) for the parameters a `<...>` group's contents declare.

    A type parameter (`T: Bound`, `U = V`) shadows a type name; a const parameter (`const N: usize`)
    occupies the value namespace instead, so it shadows a value and leaves a type of its name alone.
    A lifetime (`'a`) shadows neither."""
    names = []
    for start, end in _split_top_level(text):
        segment = text[start:end]
        for first, last in rust_tests.attribute_token_trees(segment):
            segment = segment[:first] + " " * (last - first) + segment[last:]
        match = IDENT.search(segment)
        if not match or segment[:match.start()].rstrip().endswith("'"):
            continue
        if match[0].removeprefix("r#") not in ("const", "dyn", "impl"):
            names.append((match[0].removeprefix("r#"), False))
        else:  # `const N: usize`: the name follows the keyword
            following = IDENT.search(segment, match.end())
            if following:
                names.append((following[0].removeprefix("r#"),
                              match[0].removeprefix("r#") == "const"))
    return names


def _bindings(body, signature):
    """What a body's own names mean: (binding spans, value shadows, type shadows, excluded spans).

    Spans are where a name is bound or defined, never a use. A value shadow is (start, end) where a local
    binding or nested item of that name replaces the fixture or helper of the same name, scoped as Rust
    scopes it: a parameter for its function or closure body, a `let` from its statement to its block's end
    (its initializer still sees the outer name), a `for`/match/`if let` pattern for its block or arm, an
    item for its enclosing block. A type shadow does the same for the first segment of a `Type::function`
    fixture (`struct Game` or a `<Game>` parameter), which a value binding does not shadow. Excluded spans
    are attributes, `use` statements, patterns and signatures, whose names are not uses. The body is blanked
    text, so comments and literals are already gone."""
    spans, shadows, type_shadows = {}, {}, {}
    excluded = rust_tests.attribute_token_trees(body)
    excluded += [(match.start(), match.end()) for match in USE.finditer(body)]
    pairs = _brace_pairs(body)
    closing = dict(pairs)

    def bind(name, span=None, shadow=None, type_shadow=None):
        if span:
            spans.setdefault(name, []).append(span)
        if shadow:
            shadows.setdefault(name, []).append(shadow)
        if type_shadow:
            type_shadows.setdefault(name, []).append(type_shadow)

    def excluded_at(position):
        return any(start <= position < end for start, end in excluded)

    def block_at(position, expression=False):
        """(open, just past close) of the block at or after `position`, or None.

        With `expression`, `position` starts an expression that a block follows (a `for` iterator, a
        `match` scrutinee, an `if let` initializer): blocks that belong to that expression -- a
        block-valued iterator (`for x in { xs } {}`), a nested `if`/`match`, a macro's braces -- are
        passed over, so the block returned is the body or arms block, never the expression's own."""
        if not expression:
            found, _ = _scan_top_level(body, position, lambda index: body[index] in "{;")
            if found is None or body[found] != "{":
                return None
            return found, closing.get(found, len(body))
        index, operand = position, True
        while index < len(body):
            def interesting(at):
                if body[at] in "{;":
                    return True
                if body[at] not in "imwfluact":  # first letters of the block-like keywords below
                    return False
                before = _before(body, at)
                if before >= 0 and ((body[before] == "." and body[before - 1:before] != ".")
                                    or body[:before + 1].endswith("::")):
                    return False  # a method or path segment, not the keyword
                return any(_keyword_at(body, at, word)
                           for word in ("if", "match", "while", "for", "loop", "unsafe", "async",
                                        "try", "const"))
            found, _ = _scan_top_level(body, index, interesting)
            if found is None or body[found] == ";":
                return None
            if body[found] != "{":
                end = block_like_end(found)
                if end is None:
                    return None
                index, operand = end, False
                continue
            region = body[index:found].rstrip()
            if region:
                word = re.search(r"(r#)?[^\W\d]\w*$", region)
                operand = region.endswith(("..", "..=")) or region[-1] in "=<>+-*/%&|^!,:;" \
                    or bool(word and not word[1] and word[0] in
                            ("return", "yield", "break", "move", "else", "in", "mut"))
            if not operand:
                return found, closing.get(found, len(body))
            index, operand = closing.get(found, len(body)), False
        return None

    def block_like_end(position):
        """Just past the block-like expression at `position` (`if .. {} else {}`, `match .. {}`,
        `unsafe {}`, a labelled block, a macro's braces), or None if none starts there."""
        label = re.match(r"'[^\W\d]\w*\s*:", body[position:])
        if label:
            position = _after(body, position + label.end())
            if position < len(body) and body[position] == "{":
                return closing.get(position, len(body))
        for word in ("if", "match", "while", "for"):
            if _keyword_at(body, position, word):
                block = block_at(position + len(word), expression=True)
                if not block:
                    return None
                end = block[1]
                while word == "if":
                    following = _after(body, end)
                    if not _keyword_at(body, following, "else"):
                        break
                    following = _after(body, following + len("else"))
                    if _keyword_at(body, following, "if"):
                        block = block_at(following + len("if"), expression=True)
                        if not block:
                            return None
                        end = block[1]
                    elif following < len(body) and body[following] == "{":
                        end = closing.get(following, len(body))
                        break
                    else:
                        break
                return end
        for word in ("loop", "unsafe", "async", "try", "const"):
            if _keyword_at(body, position, word):
                block = block_at(position + len(word))
                return block[1] if block else None
        macro = re.match(r"(?:r#)?[^\W\d]\w*(?:\s*::\s*(?:r#)?[^\W\d]\w*)*\s*!\s*\{",
                         body[position:])
        if macro:
            return closing.get(position + macro.end() - 1, len(body))
        return None

    # The function's own parameters and type parameters shadow for the whole body.
    rest = signature.lstrip()
    if rest.startswith("<"):
        end = _matching(rest, 0, "<", ">")
        for name, is_const in _generic_names(rest[1:end - 1]):
            bind(name, shadow=(0, len(body)) if is_const else None,
                 type_shadow=None if is_const else (0, len(body)))
        rest = rest[end:].lstrip()
    if rest.startswith("("):
        for name, _, _ in _parameter_bindings(rest[1:_matching(rest, 0, "(", ")") - 1]):
            bind(name, shadow=(0, len(body)))

    # Nested functions: the name is an item of its enclosing block, its parameters shadow in its body.
    for match in re.finditer(r"(?<!r#)\bfn\s+(?:r#)?([^\W\d]\w*)", body):
        if excluded_at(match.start()) or body[:match.start()].rstrip().endswith((".", "::")):
            continue
        name, position = match[1], _after(body, match.end())
        generics = []
        if position < len(body) and body[position] == "<":
            end = _matching(body, position, "<", ">")
            generics = _generic_names(body[position + 1:end - 1])
            position = _after(body, end)
        parameters = []
        if position < len(body) and body[position] == "(":
            end = _matching(body, position, "(", ")")
            parameters = _parameter_bindings(body[position + 1:end - 1], position + 1)
            position = end
        found, _ = _scan_top_level(body, position, lambda index: body[index] in "{;")
        block = (found, closing.get(found, len(body))) if found is not None and body[found] == "{" else None
        excluded.append((match.start(), found if found is not None else position))
        bind(name, span=(match.start(1), match.end(1)),
             shadow=_enclosing(pairs, match.start(), len(body)) if block else None)
        if block:
            for bound, first, last in parameters:
                bind(bound, span=(first, last), shadow=block)
            for bound, is_const in generics:
                bind(bound, shadow=block if is_const else None,
                     type_shadow=None if is_const else block)

    # Other nested items. A unit or tuple struct, a `const` and a `static` are values; the rest name types
    # or modules, which shadow only a path's first segment. An enum's variants are definitions, not uses.
    items = r"(?<!r#)\b(const|static|struct|enum|trait|type|union|mod)\s+(?:mut\s+)?(?:r#)?([^\W\d]\w*)"
    for match in re.finditer(items, body):
        kind, name = match[1], match[2]
        if excluded_at(match.start()) or name in KEYWORDS:
            continue
        enclosing = _enclosing(pairs, match.start(), len(body))
        bind(name, span=(match.start(2), match.end(2)),
             shadow=enclosing if kind in ("const", "static", "struct") else None,
             type_shadow=enclosing if kind in ("struct", "enum", "trait", "type", "union", "mod") else None)
        if kind == "enum" and (block := block_at(match.end())):
            for start, end in _split_top_level(body[block[0] + 1:block[1] - 1], block[0] + 1):
                segment = body[start:end]
                for first, last in rust_tests.attribute_token_trees(segment):
                    segment = segment[:first] + " " * (last - first) + segment[last:]
                variant = IDENT.search(segment)
                if variant and variant[0].removeprefix("r#") not in KEYWORDS:
                    bind(variant[0].removeprefix("r#"),
                         span=(start + variant.start(), start + variant.end()))
    for match in re.finditer(r"(?<!r#)\bmacro_rules\s*!\s*(?:r#)?([^\W\d]\w*)", body):
        if not excluded_at(match.start()):
            bind(match[1], span=(match.start(1), match.end(1)))

    # `let` bindings, plain and in an `if`/`while` condition (a let-chain's later `let` included).
    for match in re.finditer(r"(?<!r#)\blet\b", body):
        if excluded_at(match.start()) or body[:match.start()].rstrip().endswith((".", "::")):
            continue
        equals, stopped = _scan_top_level(body, match.end(), lambda index: body[index] in "=;"
                                          and not body.startswith(("==", "=>"), index)
                                          and body[index - 1] not in "<>!=")
        pattern_end = equals if equals is not None else stopped
        pattern = body[match.end():pattern_end]
        colon, _ = _scan_top_level(pattern, 0, lambda index: pattern[index] == ":"
                                   and not pattern.startswith("::", index)
                                   and not pattern.startswith("::", index - 1))
        if colon is not None:
            pattern = pattern[:colon]
        bindings = _pattern_bindings(pattern, match.end())
        excluded.append((match.start(), pattern_end))
        before = body[:match.start()].rstrip()
        word = IDENT.search(before[::-1])  # the word before `let`, read backwards
        condition = before.endswith("&&") or (word and word[0][::-1] in ("if", "while")
                                              and before.endswith(word[0][::-1]))
        if equals is None or body[equals] == ";":
            shadow = (pattern_end + 1, _enclosing(pairs, match.start(), len(body))[1])
        elif condition:
            clause, _ = _scan_top_level(body, equals + 1, lambda index: body[index] in "{;"
                                        or body.startswith("&&", index))
            block = block_at(equals + 1, expression=True)
            # The shadow starts at the body, or at a let-chain's `&&` (later clauses see the binding);
            # a block-valued initializer still sees the outer name.
            if block and (clause is None or clause >= block[0] or body[clause] == "{"):
                start = block[0]
            else:
                start = clause if clause is not None else len(body)
            shadow = (start, block[1] if block else len(body))
        else:
            # From the statement's end: the initializer (and a let-else block) still sees the outer name.
            _, stopped = _scan_top_level(body, equals + 1, lambda index: body[index] == ";")
            shadow = (min(stopped + 1, len(body)), _enclosing(pairs, match.start(), len(body))[1])
        for name, first, last in bindings:
            bind(name, span=(first, last), shadow=shadow)

    # `for` patterns shadow in the loop body; the iterator expression still sees the outer name.
    for match in re.finditer(r"(?<!r#)\bfor\b", body):
        following = _after(body, match.end())
        if excluded_at(match.start()) or body[:match.start()].rstrip().endswith((".", "::")) \
                or following >= len(body) or body[following] == "<":
            continue
        found, _ = _scan_top_level(body, match.end(), lambda index: body[index] in "{;="
                                   or _keyword_at(body, index, "in"))
        if found is None or not _keyword_at(body, found, "in"):
            continue
        block = block_at(found + 2, expression=True)
        if not block:
            continue
        excluded.append((match.start(), found))
        for name, first, last in _pattern_bindings(body[match.end():found], match.end()):
            bind(name, span=(first, last), shadow=block)

    def expression_end(start):
        """Where the expression at `start` ends: its block, or the top-level `;`/`,`/closer after it.

        A block-like expression (`if .. {}`, `match .. {}`, `unsafe {}`) needs no trailing comma in a
        match arm, so it ends at its block unless an operator, postfix or `as` continues it."""
        following = _after(body, start)
        if following < len(body) and body[following] == "{":
            return closing.get(following, len(body))
        end = block_like_end(following)
        if end is not None:
            following = _after(body, end)
            if following >= len(body) or body[following] in ",;})]":
                return end
            if body[following] not in ".?[(+-*/%&|^<>!=" and not _keyword_at(body, following, "as"):
                return end
        _, stopped = _scan_top_level(body, start, lambda index: body[index] in ";,")
        return stopped

    # Closure parameters shadow in the closure body. A `|` is a closure's only where an operand cannot
    # precede it (after `(`, `=`, `=>`, `return`, `move`, ...), which a bitwise or or-pattern's `|` fails,
    # and only when what follows up to the closing `|` reads as parameters, which a match arm's fails.
    for match in re.finditer(r"\|", body):
        index = match.start()
        if excluded_at(index) or body[index:index + 2] in ("||", "|=") or body[index - 1:index] == "|":
            continue
        before = _before(body, index)
        if before >= 0 and body[before] not in "(,=;:![{":
            word = re.search(r"[^\W\d]\w*$", body[:before + 1])
            if not (body[before] == ">" and body[before - 1:before] == "=") \
                    and not (word and word[0] in ("return", "move", "async")):
                continue
        closing_bar, depth = -1, 0
        for at in range(index + 1, len(body)):
            if body[at] in "([{":
                depth += 1
            elif body[at] in ")]}":
                depth -= 1
                if depth < 0:
                    break
            elif body[at] == "|" and not depth:
                closing_bar = at
                break
        if closing_bar < 0:
            continue
        parameters = body[index + 1:closing_bar]
        if not parameters.strip() or "=>" in parameters \
                or re.search(r"(?<!\.)\.(?!\.)", parameters):
            continue
        depth = 0
        for char in parameters:
            depth += char in "([{"
            depth -= char in ")]}"
            if depth < 0:
                break
        if depth:
            continue
        equals, _ = _scan_top_level(parameters, 0, lambda at: parameters[at] == "=")
        if equals is not None and "<" not in parameters[:equals]:
            continue  # an assignment or comparison, not parameters (a generic argument's `=` aside)
        following = _after(body, closing_bar + 1)
        if body.startswith("->", following):
            block = block_at(following + 2)
            shadow = (closing_bar + 1, block[1] if block else expression_end(closing_bar + 1))
            excluded.append((index, block[0] if block else closing_bar + 1))
        else:
            shadow = (closing_bar + 1, expression_end(closing_bar + 1))
            excluded.append((index, closing_bar + 1))
        for name, first, last in _parameter_bindings(parameters, index + 1):
            bind(name, span=(first, last), shadow=shadow)

    # Match arm patterns shadow in the arm, its guard included.
    for match in re.finditer(r"(?<!r#)\bmatch\b", body):
        following = _after(body, match.end())
        if excluded_at(match.start()) or body[:match.start()].rstrip().endswith((".", "::")) \
                or following >= len(body) or body[following] == "!":
            continue
        block = block_at(match.end(), expression=True)
        if not block:
            continue
        position = block[0] + 1
        while position < block[1] - 1:
            while position < block[1] and body[position] in " \t\r\n,;":
                position += 1
            while body[position:position + 1] == "#":
                attributes = rust_tests.attribute_token_trees(body[position:block[1]])
                if not attributes or attributes[0][0]:
                    break
                position = _after(body, position + attributes[0][1])
            arrow, stopped = _scan_top_level(body, position, lambda index: body.startswith("=>", index),
                                              block[1] - 1)
            if arrow is None:
                break
            guard, _ = _scan_top_level(body, position, lambda index: _keyword_at(body, index, "if"), arrow)
            pattern_end = guard if guard is not None else arrow
            end = expression_end(arrow + 2)
            excluded.append((position, pattern_end))
            for name, first, last in _pattern_bindings(body[position:pattern_end], position):
                bind(name, span=(first, last), shadow=(pattern_end, end))
            position = end + 1 if end < len(body) and body[end] == "," else end

    return spans, shadows, type_shadows, excluded


def _uses(body, name, pattern, bindings, method_call):
    """Whether `body` uses `name` (a fixture, alias or helper) as a call or a value.

    Not a use: the name where it is bound or defined, where a local binding shadows it, in an attribute or
    `use` statement, as a field or method name (a helper may be called as a method, `obj.helper()`, but
    `obj.helper` is a field), as a longer path's segment (`with_game::thing`, where the path-qualified
    `crate::with_game` does count, as calls always have), as a field name or label (`with_game:`), as a
    macro invocation (`with_game!(...)`; a use inside a macro's arguments still counts, as a call there
    always has), or as a pattern binding no rule above recognised (`with_game =>`)."""
    spans, shadows, type_shadows, excluded = bindings
    if "::" in name:
        shadowed = type_shadows.get(name.partition("::")[0], ())
        bound = ()
    else:
        shadowed = shadows.get(name, ())
        bound = spans.get(name, ())
    hidden = [*excluded, *bound]
    for match in pattern.finditer(body):
        start, end = match.span()
        if any(first <= start < last for first, last in hidden):
            continue
        # A local binding shadows only the unqualified name: `crate::fixtures::with_game` and
        # `crate::Game::new` still reach the fixture however the local names read.
        qualified = body[:start].rstrip().endswith("::")
        if not qualified and body[start:start + 1] == "<":
            # A qualified path whose bracketed type is itself qualified (`<crate::Game>::new`)
            # reaches the crate's type, not a local one; a plain `<Game>::new` does not.
            matched = body[start:end]
            bracket_close = matched.rfind(">::")
            inner = matched[1:bracket_close] if bracket_close >= 0 else ""
            first_separator = inner.find("::")
            first_generic = inner.find("<")
            qualified = first_separator >= 0 and (first_generic < 0 or first_separator < first_generic)
        if not qualified and any(first <= start < last for first, last in shadowed):
            continue
        before = _before(body, start)
        after = _after(body, end)
        if before >= 0 and body[before] == "." and body[before - 1:before] != ".":
            if not (method_call and after < len(body) and body[after] == "("):
                continue
        if body.startswith("::", after):
            following = _after(body, after + 2)
            if following < len(body) and body[following] != "<":
                continue  # a longer path; a turbofish the pattern could not span is still a use
        elif after < len(body) and body[after] == ":":
            continue
        elif after < len(body) and body[after] == "!":
            following = _after(body, after + 1)
            if following < len(body) and body[following] in "({[":
                continue
        elif body.startswith("=>", after):
            continue
        return True
    return False


def offenders(source, names):
    """(test function, what it reaches) for every unignored test in `source` that reaches a fixture in `names`.

    Reaching is using the name, as a call or a value; a helper is followed the same way, and may also be
    called as a method, as a fixture (a free or associated function) may not."""
    # name -> (pattern, chain to report, may be a method call)
    uses = {name: (reference(name), chain, False) for name, chain in fixture_routes(source, names).items()}
    # Helpers are followed within the file only, so a file that uses no fixture has no offender.
    if not any(all(part in source for part in name.split("::")) and pattern.search(source)
               for name, (pattern, _, _) in uses.items()):
        return []
    found = rust_tests.functions(source)
    bindings = {}

    def reaches(function, name, pattern, method_call):
        if name.rsplit("::", 1)[-1] not in function.body or not pattern.search(function.body):
            return False
        if id(function) not in bindings:
            bindings[id(function)] = _bindings(function.body, function.signature)
        return _uses(function.body, name, pattern, bindings[id(function)], method_call)

    # Add same-file helpers that reach a fixture until nothing changes.
    changed = True
    while changed:
        changed = False
        for function in found:
            if function.is_test or function.name in uses:
                continue
            for name, (pattern, chain, method_call) in list(uses.items()):
                if reaches(function, name, pattern, method_call):
                    uses[function.name] = (reference(function.name), f"{function.name} -> {chain}", True)
                    changed = True
                    break
    result = []
    for function in found:
        if function.is_test and not function.is_ignored:
            for name, (pattern, chain, method_call) in uses.items():
                if reaches(function, name, pattern, method_call):
                    result.append((function, chain))
                    break
    return result


def tracked_sources():
    listing = subprocess.run(["git", "ls-files", "-z", "--", "crates/*.rs", "launcher/*.rs"], cwd=ROOT, capture_output=True,
                             text=True, check=True)
    return [path for path in listing.stdout.split("\0") if path]


def offenders_in_file(path, names, root=ROOT):
    source = (root / path).resolve()
    if source.is_relative_to((root / "launcher").resolve()):
        names = [name for name in names if name not in LAUNCHER_MODEL_NAMES]
    return offenders(source.read_text(encoding="utf-8", errors="replace"), names)


def main(paths):
    names = fixtures()
    problems = []
    for path in paths or tracked_sources():
        for function, chain in offenders_in_file(path, names, root=ROOT):
            problems.append(f"{path}:{function.line}: test `{function.name}` boots the game ({chain})")
    for problem in problems:
        print(f"::error::{problem}: a game-boot test runs daily; mark it #[ignore = \"daily\"] and add its row "
              "(tools/ci/move_to_daily.py, tools/ci/ignored-tests/README.md)")
    print(f"{len(problems)} unignored tests boot the game ({len(names)} fixtures in "
          f"tools/ci/{FIXTURES.name})")
    return 1 if problems else 0


if __name__ == "__main__":
    if any(argument.startswith("-") for argument in sys.argv[1:]):
        sys.exit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
