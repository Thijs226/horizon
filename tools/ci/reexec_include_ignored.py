#!/usr/bin/env python3
"""Make every test that reruns its own test executable select the test whatever its ignore state (arismoko/horizon#4022).

A test that reruns a test executable as a child (any `Command::new(...)` passing libtest's `--exact NAME`: its own,
from `current_exe()`, or a copy of it)
and passes neither `--ignored` nor `--include-ignored` runs nothing in the child once NAME is `#[ignore]`d: libtest
reports the test ignored, exits 0, and the parent passes having checked nothing. That is every such test the daily
tier moved. This script inserts `"--include-ignored"` before the first `"--exact"` of each such rerun (in an
`.args([...])` list, or `.arg("--include-ignored")` before `.arg("--exact")`), so the child runs the named test as
before when it is not ignored and runs it too when it is. A rerun is read from its `Command::new(` to the
`.status()`, `.output()` or `.spawn()` that runs it, or to the end of the helper that returns it built (at most 40
lines). One kept in a variable is read from the statements that name it, so another command between them doesn't
count, and neither does what a comment or string says. Running it again changes nothing.

A rerun whose child reads its own argv as launch arguments (`LaunchArguments` takes an argument it does not know as a
`--key value` pair, so a lone `--include-ignored` would take `--exact` as its value and leave NAME without one) is
left alone when its statements carry a `// reexec_include_ignored: skip` comment saying so.

Usage: reexec_include_ignored.py [--check]   (--check: list the reruns that lack it, change nothing; exit 1 if any)
"""
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import rust_tests
else:
    import rust_tests

ROOT = Path(__file__).resolve().parents[2]
START = re.compile(r"Command::new\(")
END = re.compile(r"\.\s*(?:status|output|spawn)\s*\(\s*\)")
SELECTS = re.compile(r'"--(?:include-)?ignored"')
EXACT = re.compile(r'(?:\br(?P<hashes>#*)"--exact"(?P=hashes)|"--exact")')
ARGUMENTS = frozenset({"--exact", "--ignored", "--include-ignored"})
SINGLE_ARG = re.compile(r"\.\s*arg\s*\(\s*$")
# What may end a statement, and the brackets inside which it doesn't.
BOUNDARY = re.compile(r"[()\[\];{}]")
LINE_REST = re.compile(r"(?:[^\S\n]*(?=\n|\Z))?")
NEWLINE = re.compile(r"\n")
# `let mut c = std::process::` before a `Command::new(`.
VARIABLE = re.compile(r"\b(\w+)\s*(?::[^=;{}]*)?=\s*(?:\{\s*)*(?:\w+\s*::\s*)*\Z")
# `child = c;`, `child = &mut c;` or `child = c.arg(..)`: another variable for the command in one of {}.
# Groups: the new name, a borrow marker, the tracked name, and what follows it (`;` a move, `.` a method borrow).
# Neither name may be a field (`holder.child = c` aliases no local `child`, `child = holder.c` reads no local `c`).
MOVED = r"(?<![\w.*])(\w+)\s*(?::[^=;{{}}]*)?=\s*(&\s*(?:mut\b\s*)?)?\(?\s*(?<![\w.])({})\b\s*\)?\s*([;.])"
# A `let`/`for` pattern, up to its `=`/`in` (or the `;` of a bare declaration): names in it are newly bound.
PATTERN = re.compile(r"\b(?:let|for)\s+(.+?)(?:(?<![=!<>])=(?![=>])|\s+in\b|;)", re.S)
CONDITION = re.compile(r"\b(?:if|while)\s+let\b|\bfor\b")
# Command builder methods return `&mut Command`, so a variable bound to one still names the command; `status`,
# `output` and `spawn` return something else.
BUILDER_METHODS = frozenset({"arg", "args", "env", "envs", "env_clear", "env_remove", "current_dir", "stdin",
                             "stdout", "stderr"})
CONSTRUCTORS = frozenset({"Some", "Ok", "Err"})
KEYWORDS = frozenset({"mut", "ref", "box", "in", "let", "for", "if", "else", "match", "move", "dyn", "impl",
                      "true", "false", "self", "Self", "super", "crate", "_"})
# How far before a `Command::new(` its variable is looked for.
BINDING = 400
NESTING = re.compile(r"Command::new\(|[()\[\]{},]")
SKIP = re.compile(r"//\s*reexec_include_ignored:\s*skip\b")


def pieces(code, start, limit):
    """The spans of the statements in `code[start:limit]`: each ends at a `;`, `{` or `}` outside brackets, and takes
    what is left of a line with no more code on it (a comment, in blanked text)."""
    depth, begin = 0, start
    for match in BOUNDARY.finditer(code, start, limit):
        if match[0] in "([":
            depth += 1
        elif match[0] in ")]":
            depth -= 1
        elif depth <= 0:
            end = LINE_REST.match(code, match.end(), limit).end()
            yield begin, end
            depth, begin = 0, end
    if begin < limit:
        yield begin, limit


def without_nested(code, begin, end):
    """The parts of the statement `code[begin:end]` outside any command made inside its brackets (an argument's value,
    say), whose own arguments and `.output()` say nothing about the statement's command."""
    spans, position, depth, nested = [], begin, 0, None
    for match in NESTING.finditer(code, begin, end):
        token = match[0]
        if nested is not None and (depth == nested if token == "," else token in ")]}" and depth <= nested):
            position, nested = match.start(), None
        if token in ")]}":
            depth -= 1
        elif token != ",":
            if nested is None and depth > 0 and token.startswith("Command"):
                spans.append((position, match.start()))
                nested = depth
            depth += 1
    return spans if nested is not None else [*spans, (position, end)]


def _masked(text, spans):
    """`text` with the given (begin, end) spans blanked, offsets and line breaks kept."""
    chars = list(text)
    for begin, end in spans:
        for index in range(max(0, begin), min(len(chars), end)):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)


def _matching(text, start):
    """The index just past the bracket matching the one at `start` in blanked `text`, or len(text)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for index in range(start, len(text)):
        char = text[index]
        if char in pairs:
            stack.append(pairs[char])
        elif stack and char == stack[-1]:
            stack.pop()
            if not stack:
                return index + 1
    return len(text)


def _bracket_depth(text, pos):
    """How deep in `()`/`[]` the position `pos` in `text` sits (braces don't count)."""
    return sum(1 if char in "([" else -1 for char in text[:pos] if char in "()[]")


def _top_level(text, needles, start=0):
    """The (index, needle) of each needle occurrence in `text` outside any brackets or braces."""
    found, depth, index = [], 0, start
    while index < len(text):
        if depth == 0:
            for needle in needles:
                if text.startswith(needle, index):
                    found.append((index, needle))
                    index += len(needle)
                    break
            else:
                if text[index] in "([{":
                    depth += 1
                index += 1
                continue
            continue
        if text[index] in "([{":
            depth += 1
        elif text[index] in ")]}":
            depth -= 1
        index += 1
    return found


def pattern_names(pattern):
    """The names a pattern binds: not keywords, paths, field names, constructors, or a type ascription."""
    depth, cut = 0, len(pattern)
    for index, char in enumerate(pattern):
        if char in "([{<":
            depth += 1
        elif char in ")]}>":
            depth -= 1
        elif char == ":" and depth == 0 and pattern[index + 1:index + 2] != ":" and pattern[index - 1:index] != ":":
            cut = index
            break
    pattern = pattern[:cut]
    names = []
    for match in re.finditer(r"[A-Za-z_]\w*", pattern):
        before, after = pattern[:match.start()].rstrip(), pattern[match.end():].lstrip()
        if match[0] in KEYWORDS or before.endswith(("::", ".")) or after.startswith("::"):
            continue
        if after.startswith(":"):  # a field name; the binding follows the colon
            continue
        names.append(match[0])
    if len(names) > 1:  # a capitalised name beside a binding is the constructor or struct wrapping it
        names = [name for name in names if name not in CONSTRUCTORS and not name[0].isupper()] or names
    return names


def source_of(rhs, names):
    """What an expression evaluates to, when that is a tracked name itself: (name, borrowed, via a builder
    method), unwrapping `&mut`, parentheses, a block, an array, and one-argument constructors (`Some(&mut c)`
    borrows the command, `Some(c)` moves it). Anything else (a call taking it, a field, a tuple) is None."""
    text, borrow = rhs.strip(), False
    text = re.sub(r"\belse\s*\{\s*$", "", text).strip()
    while text:
        text = text.strip().rstrip(";").strip()
        if not text:
            break
        if text.endswith("{") and text.count("{") > text.count("}"):
            text = text[:-1].strip()  # the block an `if let`/`for` header opens, not part of the expression
        elif text.startswith("&"):
            borrow, text = True, re.sub(r"^&\s*(?:mut\b)?\s*", "", text)
        elif text.startswith("*"):
            text = text[1:].strip()
        elif text[:1] in "([{" and _matching(text, 0) == len(text):
            inner = text[1:-1].strip()
            if _top_level(inner, [",", ";"]):
                return None
            text = inner
        elif match := re.fullmatch(r"((?:\w+\s*::\s*)*\w+)\s*\((.*)\)", text, re.S):
            last = match[1].rsplit("::", 1)[-1].strip()
            if not (last in CONSTRUCTORS or last[:1].isupper() or last in ("once", "new")) \
                    or _top_level(match[2], [","]):
                return None
            text = match[2]
        else:
            break
    match = re.match(r"(\w+)\b\s*(.*)$", text, re.S)
    if not match or match[1] not in names:
        return None
    rest = match[2].strip()
    if rest in ("", ";", "{"):
        return match[1], borrow, False
    if method := re.match(r"\.\s*(\w+)", rest):
        if method[1] in BUILDER_METHODS:
            return match[1], borrow, True
    return None


def find_closure(text):
    """The first closure in `text`: (start, parameter text, body begin, body end), or None. A `|` only opens
    one where a value is expected (after `=`, `(`, `,`, `=>`, `return`, `move`, ...), never as pattern `|` or
    bitwise or. The body ends at its block's `}`, or at the delimiter that ends the enclosing expression."""
    for match in re.finditer(r"\|", text):
        start = match.start()
        if text[start + 1:start + 2] == "|":
            params, body = "", start + 2
        else:
            close = text.find("|", start + 1)
            if close < 0:
                continue
            params, body = text[start + 1:close], close + 1
            if any(char in params for char in ";{}=") or "=>" in params \
                    or not re.fullmatch(r"[\w\s,&:<>[\]()'*+?]*", params):
                continue
        before = text[:start].rstrip()
        if not before or not (before[-1] in "=(:,;{" or before.endswith(("=>", "&&", "||"))
                              or re.search(r"\b(?:return|move)$", before)):
            continue
        rest = text[body:].lstrip()
        body += len(text[body:]) - len(rest)
        if rest.startswith("{"):
            return start, params, body, body + _matching(text[body:], 0)
        depth, end = 0, body
        while end < len(text):
            char = text[end]
            if depth == 0 and char in ",;)]}":
                break
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            end += 1
        return start, params, body, end
    return None


def find_match(text):
    """The first `match` expression in `text`: (start, scrutinee text, arms begin, arms end, end), or None.
    Arms end is None when the match block runs past `text` (a header piece)."""
    for match in re.finditer(r"\bmatch\b", text):
        depth, index = 0, match.end()
        while index < len(text):
            char = text[index]
            if char in "([":
                depth += 1
            elif char in ")]":
                depth -= 1
            elif char == "{" and depth == 0:
                end = index + _matching(text[index:], 0)
                arms_end = end - 1 if end <= len(text) and text[end - 1:end] == "}" else None
                return match.start(), text[match.end():index], index + 1, arms_end, end
            index += 1
    return None


class _Tracker:
    """Which names name one command as its statements are read, and which spans count for it.

    `names` maps each name currently naming the command to the brace depth its binding lives at. Every scoped
    binding (a shadowing `let`, a conditional move or reassignment, a match-arm or closure parameter, an alias
    bound in a block) pushes an entry on that name's stack recording what it replaced, so leaving the scope
    restores exactly that: an outer shadow stays shadowed, a block-local alias expires with its block, and a
    name a conditional branch moved or replaced names the command again in the other branch and afterwards.
    """

    def __init__(self, code, bound):
        self.code, self.bound = code, bound
        self.names = {bound: 0} if bound else {}
        self.stacks, self.locals, self.scopes, self.pending = {}, {}, [], []
        self.spans, self.ended = [], False

    # -- state primitives -------------------------------------------------
    def known(self):
        return set(self.names) | {name for name, stack in self.stacks.items() if stack}

    def push(self, name, expiry, lives, kind="depth"):
        """Bind `name` in a scope ending at `expiry`: to the command (binding lives at `lives`) or to something
        else (`lives` None). `kind` says what ends the scope: leaving that brace depth, the end of the
        statement that defined a closure, or the next match arm."""
        self.stacks.setdefault(name, []).append(
            {"expiry": expiry, "saved": self.names.get(name), "lives": lives, "kind": kind})
        if lives is None:
            self.names.pop(name, None)
        else:
            self.names[name] = lives

    def _restore(self, name, entry):
        if entry["saved"] is None:
            self.names.pop(name, None)
        else:
            self.names[name] = entry["saved"]

    def pop_entries(self, checkpoint):
        """Undo every binding pushed since `checkpoint` (a {name: stack length} snapshot), newest first."""
        for name, stack in self.stacks.items():
            while len(stack) > checkpoint.get(name, 0):
                self._restore(name, stack.pop())

    def checkpoint(self):
        return {name: len(stack) for name, stack in self.stacks.items()}

    def expire(self, piece_depth, statement_ended):
        for name, stack in self.stacks.items():
            while stack:
                entry = stack[-1]
                if entry["kind"] == "depth" and entry["expiry"] > piece_depth:
                    pass
                elif entry["kind"] == "statement" and (piece_depth < entry["expiry"]
                                                       or statement_ended and piece_depth <= entry["expiry"]):
                    pass
                elif entry["kind"] == "arm" and piece_depth < entry["expiry"]:
                    pass
                else:
                    break
                self._restore(name, stack.pop())
        for name in [name for name, lives in self.names.items()
                     if lives > piece_depth and not self.stacks.get(name)]:
            del self.names[name]  # an assignment alias into a block-local name, whose block has ended
        for stack in self.locals.values():
            while stack and stack[-1] > piece_depth:
                stack.pop()

    def pop_arm_bindings(self, match_depth):
        for name, stack in self.stacks.items():
            while stack and stack[-1]["kind"] == "arm" and stack[-1]["expiry"] == match_depth:
                self._restore(name, stack.pop())

    def invalidate(self, name, conditional_depth):
        """`name` stops naming the command: until the enclosing conditional scope ends when there is one (the
        other path still holds it), for good otherwise. A permanent loss also clears what scoped bindings of
        the name would restore, since they named the same command."""
        if name not in self.names:
            return
        if conditional_depth is None:
            self.names.pop(name, None)
            for entry in self.stacks.get(name, []):
                entry["saved"] = None
        else:
            self.push(name, conditional_depth, None)

    def record_locals(self, names, expiry):
        for name in names:
            self.locals.setdefault(name, []).append(expiry)

    def bind_pattern(self, pattern, rhs, expiry, conditional_depth, kind="depth", scrutinee=None):
        """Apply a pattern binding: a single name bound to the command itself (directly, borrowed, or wrapped:
        `let ref mut child = c`, `if let Some(c) = Some(&mut c)`, a match arm over `&mut c`) becomes an alias
        for the pattern's scope; any known name it binds to something else is shadowed for that scope."""
        candidates = pattern_names(pattern)
        self.record_locals(candidates, expiry)
        source = scrutinee or (source_of(rhs, self.names) if rhs is not None else None)
        if source and len(candidates) == 1:
            name, (source_name, borrow, method) = candidates[0], source
            borrow = borrow or method or bool(re.search(rf"\bref\s+(?:mut\s+)?{re.escape(name)}\b", pattern))
            self.push(name, expiry, expiry, kind)
            if not borrow:
                if name == source_name:
                    self.stacks[name][-1]["saved"] = None  # moved into its own shadow: nothing to restore
                    for entry in self.stacks[name][:-1]:
                        entry["saved"] = None
                else:
                    self.invalidate(source_name, conditional_depth)
            return candidates
        for name in candidates:
            if name in self.known():
                self.push(name, expiry, None, kind)
        return candidates

    def assign_alias(self, name, source_name, borrow, method, conditional_depth):
        """`name = c` (or a borrow/builder form): `name` names the command for as long as its own binding
        lives, and a move takes the command out of `source_name`."""
        stack = self.stacks.get(name)
        self.names[name] = stack[-1]["expiry"] if stack else (self.locals.get(name) or [0])[-1]
        if not borrow and not method and name != source_name:
            self.invalidate(source_name, conditional_depth)

    def apply_entry(self, entry):
        if entry["kind"] == "invalidate":
            self.invalidate(entry["name"], entry["conditional"])
        elif entry["source"]:
            source_name, borrow, method = entry["source"]
            self.push(entry["names"][0], entry["depth"], entry["depth"])
            if not borrow and not method and entry["names"][0] != source_name:
                self.invalidate(source_name, entry["conditional"])
        else:
            for name in entry["names"]:
                self.push(name, entry["depth"], None)

    def apply_pending(self, depth, statement_ended=False):
        """Bindings and assignments whose right-hand side was a block/match/closure construct take effect only
        once it has been evaluated, at the end of its statement (`statement_ended`, at `depth`): entries from
        an outer construct still being evaluated wait. When a scope instead ends at `depth`, an assignment
        inside it still happened but a `let` binding inside it simply expires."""
        ready, self.pending = self.pending, []
        for entry in ready:
            if statement_ended:
                if entry["depth"] < depth:
                    self.pending.append(entry)
                else:
                    self.apply_entry(entry)
            elif entry["depth"] <= depth:
                self.pending.append(entry)
            elif entry["kind"] == "invalidate":
                self.apply_entry(entry)

    # -- span accounting ----------------------------------------------------
    def mentions(self, own, names=None):
        names = self.names if names is None else names
        return {name for name in names
                if any(re.search(rf"(?<![\w.]){re.escape(name)}\b", self.code[begin:end])
                       for begin, end in own)}

    def intersect(self, own, begin, end):
        return [(max(begin, span_begin), min(end, span_end)) for span_begin, span_end in own
                if max(begin, span_begin) < min(end, span_end)]

    def counted(self, own, begin, end):
        spans = self.intersect(own, begin, end)
        if any(END.search(self.code, span_begin, span_end) for span_begin, span_end in spans):
            self.ended = True
        return spans

    def conditional_depth(self):
        depths = [scope["depth"] for scope in self.scopes if scope["kind"] in ("conditional", "match")]
        return max(depths) if depths else None

    # -- units --------------------------------------------------------------
    def process_unit(self, begin, end, depth, conditional, own, held=frozenset(), scrutinee=None):
        """Read one statement-sized unit of blanked code, returning the spans that count for the command.
        `held` names the command in the enclosing statement outside any nested construct, so a chain split by
        an argument block or closure still counts its later links. `scrutinee` is set when the unit sits
        directly in a match block whose scrutinee is the command."""
        if self.code[begin:end].strip().startswith("{") \
                and _matching(self.code[begin:end].strip(), 0) == len(self.code[begin:end].strip()):
            return self.process_block(begin + self.code[begin:end].index("{"), end, depth, conditional, own)
        text = _masked(self.code[begin:end],
                       [(0, span_begin - begin) for span_begin, _ in own if span_begin > begin]
                       + [(span_end - begin, end - begin) for _, span_end in own if span_end < end])
        if scrutinee is not None or (self.scopes and self.scopes[-1]["kind"] == "match"
                                     and depth == self.scopes[-1]["depth"] and _top_level(text, ["=>"])):
            return self.process_arms(begin, end, depth, own, text,
                                     scrutinee if scrutinee is not None else self.scopes[-1]["scrutinee"])
        construct = self.find_construct(text)
        if construct:
            return self.process_construct(begin, end, depth, conditional, own, held, text, construct)
        return self.process_leaf(begin, end, depth, conditional, own, held, text)

    def find_construct(self, text):
        """The earliest nested construct in a unit whose bindings are scoped inside it: a closure, a `match`
        expression, or a block expression. (start, kind, details)."""
        candidates = []
        if closure := find_closure(text):
            candidates.append((closure[0], "closure", closure))
        if match := find_match(text):
            if match[3] is not None:
                candidates.append((match[0], "match", match))
        for index, char in enumerate(text):
            if char == "{" and _bracket_depth(text, index) > 0:
                candidates.append((index, "block", (index, index + _matching(text[index:], 0))))
                break
        return min(candidates, default=None)

    def process_construct(self, begin, end, depth, conditional, own, held, text, construct):
        start, kind, details = construct
        before, spans = text[:start], []
        # A binding or assignment whose right-hand side is the construct applies only after it; an
        # `if let`/`for` pattern before a block applies inside the block instead.
        pending, scoped = None, None
        if pattern := self.pattern_at(before):
            candidates = pattern_names(pattern[1])
            rhs = before[pattern.end():]
            if CONDITION.search(before):
                scoped = (pattern[1], rhs)
            elif len(candidates) == 1 and kind == "block" \
                    and (source := source_of(text[start:details[1]], self.names)):
                pending = {"kind": "bind", "names": candidates, "depth": depth,
                           "conditional": conditional, "source": source}
            elif any(name in self.known() for name in candidates):
                pending = {"kind": "bind",
                           "names": [name for name in candidates if name in self.known()],
                           "depth": depth, "conditional": conditional, "source": None}
            if not scoped:
                self.record_locals(candidates, depth)
        elif assign := re.search(r"(?<![\w.*])(\w+)\s*=(?![=>])\s*$", before):
            if assign[1] in self.known():
                pending = {"kind": "invalidate", "name": assign[1], "depth": depth, "conditional": conditional}
        if held & set(self.names) or self.mentions(self.intersect(own, begin, begin + start)):
            spans += self.counted(own, begin, begin + start)
        checkpoint, names_before, pending_before = self.checkpoint(), dict(self.names), len(self.pending)
        if kind == "closure":
            _, params, body_begin, body_end = details
            for param in self.split_params(params):
                self.bind_pattern(param, None, depth, depth)
            held_body = self.mentions(self.intersect(own, begin + body_begin, begin + body_end))
            spans += self.process_unit(begin + body_begin, begin + body_end, depth, depth, own, held_body)
            construct_end = body_end
            self.pop_entries(checkpoint)
            self.names = names_before  # a closure body has not run: nothing it assigns has happened yet
            del self.pending[pending_before:]
        elif kind == "match":
            _, scrutinee_text, arms_begin, arms_end, construct_end = details
            source = source_of(scrutinee_text, self.names)
            if source and not source[1] and not source[2]:
                self.invalidate(source[0], conditional)
            spans += self.process_arms(begin + arms_begin, begin + arms_end, depth, own,
                                       text[arms_begin:arms_end], source)
            for name, stack in self.stacks.items():
                while len(stack) > checkpoint.get(name, 0) and stack[-1]["expiry"] > depth:
                    self._restore(name, stack.pop())
            for name in [name for name, lives in self.names.items() if lives > depth and name not in names_before]:
                del self.names[name]
        else:  # a block expression: its `let`s are scoped inside it, its assignments are not
            block_begin, block_end = details
            if scoped:
                self.bind_pattern(scoped[0], scoped[1], depth + 1, conditional)
            block_conditional = depth + 1 if re.search(
                r"\b(?:if|else|while|for|loop|async)\b[^;{}]*$|=>\s*$|(?:&&|\|\|)\s*$", before) else conditional
            spans += self.process_block(begin + block_begin, begin + block_end, depth, block_conditional, own)
            construct_end = block_end
            for name, stack in self.stacks.items():
                while len(stack) > checkpoint.get(name, 0) and stack[-1]["expiry"] > depth:
                    self._restore(name, stack.pop())
            for entry in self.pending[pending_before:]:
                if entry["kind"] == "invalidate":
                    self.apply_entry(entry)
            del self.pending[pending_before:]
        if pending:
            self.apply_entry(pending)
        if construct_end < len(text):
            spans += self.process_unit(begin + construct_end, end, depth, conditional, own, held)
        return spans

    def split_params(self, params):
        """Closure parameters, split at top-level commas; each is a pattern with an optional type."""
        parts, depth, begin = [], 0, 0
        for index, char in enumerate(params):
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            elif char == "," and depth == 0:
                parts.append(params[begin:index])
                begin = index + 1
        parts.append(params[begin:])
        return [part.strip() for part in parts if part.strip()]

    def pattern_at(self, text):
        """The first `let`/`for` pattern at bracket depth 0 in `text` (one inside an argument block binds
        only there, never the outer name), or None."""
        for pattern in PATTERN.finditer(text):
            if _bracket_depth(text, pattern.start()) == 0:
                return pattern
        return None

    def process_block(self, begin, end, depth, conditional, own):
        """The statements inside a block expression at `begin`..`end`, read like pieces one depth deeper."""
        spans, piece_depth, statement_ended = [], depth + 1, False
        for piece_begin, piece_end in pieces(self.code, begin + 1, end - 1):
            text = self.code[piece_begin:piece_end]
            next_depth = max(depth + 1, piece_depth + text.count("{") - text.count("}"))
            self.expire(piece_depth, statement_ended)
            self.apply_pending(piece_depth, statement_ended)
            if text.strip().startswith("}") and "{" not in text:
                pass
            elif text.rstrip().endswith("{"):
                spans += self.process_header(piece_begin, piece_end, piece_depth, own)
            else:
                held = self.mentions(self.intersect(own, piece_begin, piece_end))
                spans += self.process_unit(piece_begin, piece_end, piece_depth, conditional, own, held)
            while self.scopes and self.scopes[-1]["depth"] > next_depth:
                self.scopes.pop()
            statement_ended = bool(_top_level(text, [";"])) and next_depth <= piece_depth
            piece_depth = next_depth
            if self.ended:
                break
        return spans

    def process_arms(self, begin, end, depth, own, text, scrutinee):
        """Match arms in `text` (the unit at `begin`..`end`): each arm's pattern binds only in its body, so a
        flag added through an arm parameter shadowing the command's name does not count, and a move or
        reassignment in one arm leaves the name naming the command in the others."""
        spans, position = [], 0
        while True:
            arrows = _top_level(text, ["=>"], position)
            if not arrows:
                break
            arrow = arrows[0][0]
            pattern = text[position:arrow]
            guard = _top_level(pattern, [" if "])
            if guard:
                pattern = pattern[:guard[0][0]]
            body_begin = arrow + 2
            commas = _top_level(text, [","], body_begin)
            body_end = commas[0][0] if commas else len(text)
            checkpoint, names_before = self.checkpoint(), dict(self.names)
            pending_before = len(self.pending)
            self.bind_pattern(pattern, None, depth, depth, scrutinee=scrutinee)
            body = text[body_begin:body_end]
            if body.strip().startswith("{"):
                block_begin = body_begin + body.index("{")
                spans += self.process_block(begin + block_begin, begin + body_end, depth, depth, own)
            else:
                held_body = self.mentions(self.intersect(own, begin + body_begin, begin + body_end))
                spans += self.process_unit(begin + body_begin, begin + body_end, depth, depth, own, held_body)
            for name, stack in self.stacks.items():
                while len(stack) > checkpoint.get(name, 0) and stack[-1]["expiry"] >= depth:
                    self._restore(name, stack.pop())
            for name in [name for name, lives in self.names.items()
                         if lives >= depth and name not in names_before]:
                del self.names[name]
            del self.pending[pending_before:]
            if body_end >= len(text):
                break
            position = body_end + 1
        return spans

    def process_leaf(self, begin, end, depth, conditional, own, held, text):
        """A unit with no nested construct: a pattern binding, an alias assignment, a reassignment, or a plain
        use of a tracked name."""
        if pattern := self.pattern_at(text):
            candidates = pattern_names(pattern[1])
            rhs = text[pattern.end():]
            source = source_of(rhs, self.names) if len(candidates) == 1 else None
            if CONDITION.search(text[:pattern.end()]):
                expiry = depth + 1  # an `if let`/`for` header whose block is a following piece
            else:
                expiry = depth
            self.bind_pattern(pattern[1], rhs, expiry, conditional)
            masked = _masked(text, [(pattern.start(), pattern.end())])
            if self.names and re.search(r"(?<![\w.])(?:%s)\b" % "|".join(map(re.escape, self.names)), masked):
                return self.counted(own, begin, end)
            # The right-hand side may still configure the command (`let child = c.args([..])`).
            if source and source[2]:
                return self.counted(own, begin, end)
            return []
        if self.names and (moved := re.compile(MOVED.format("|".join(map(re.escape, self.names)))).search(text)):
            new, borrow, source_name, follows = moved.groups()
            method = None
            if follows == ".":
                method = re.match(r"\s*(\w+)", text[moved.end():])
                method = method[1] if method else None
            if follows == ";" or method in BUILDER_METHODS:
                self.assign_alias(new, source_name, borrow, method in BUILDER_METHODS, conditional)
                return self.counted(own, begin, end)
        # A reassignment of a known name, with `let` patterns masked out so an argument-local `let c = ..`
        # (or the binding itself) is not read as one.
        masked = text
        for pattern in PATTERN.finditer(text):
            masked = _masked(masked, [(pattern.start(), pattern.end())])
        rebound = [name for name in self.known()
                   if re.search(rf"(?<![\w.*]){re.escape(name)}\s*=(?![=>])", masked)]
        if rebound:
            for name in rebound:
                self.invalidate(name, conditional)
            # What the right-hand side does to the command still counts (`c = make(c.args([..]))`).
            rhs = masked[masked.index("=") + 1:] if "=" in masked else ""
            if self.names and re.search(r"(?<![\w.])(?:%s)\b" % "|".join(map(re.escape, self.names)), rhs):
                return self.counted(own, begin, end)
            return []
        if held & set(self.names) or self.mentions(own):
            return self.counted(own, begin, end)
        return []

    # -- pieces ---------------------------------------------------------------
    def process_header(self, begin, end, piece_depth, own):
        """A piece opening a block: classify the scope, apply any binding it introduces (an `if let`/`for`
        pattern, a match-arm pattern, closure parameters) for that scope, and count the header itself only
        when its condition/scrutinee/iterable uses the command."""
        text = self.code[begin:end]
        depth_after = piece_depth + 1
        conditional = self.conditional_depth()
        scrutinee, kind = None, "plain"
        match = find_match(text)
        closure = find_closure(text)
        arm = None
        if self.scopes and self.scopes[-1]["kind"] == "match" and piece_depth == self.scopes[-1]["depth"] \
                and _top_level(text, ["=>"]):
            arm = _top_level(text, ["=>"])[0][0]
        counted_text = text
        if arm is not None:
            pattern = text[:arm]
            guard = _top_level(pattern, [" if "])
            if guard:
                pattern = pattern[:guard[0][0]]
            self.bind_pattern(pattern, None, piece_depth, piece_depth, kind="arm",
                              scrutinee=self.scopes[-1]["scrutinee"])
            counted_text = text[arm + 2:]
            kind = "conditional"
        if closure and closure[2] >= (arm or 0):
            for param in self.split_params(closure[1]):
                self.bind_pattern(param, None, piece_depth, piece_depth, kind="statement")
            counted_text = text[:closure[0]]
            kind = "conditional"
            if arm is None and (pattern := self.pattern_at(text[:closure[0]])):
                candidates = pattern_names(pattern[1])
                if any(name in self.known() for name in candidates):
                    self.pending.append({"kind": "bind",
                                         "names": [name for name in candidates if name in self.known()],
                                         "depth": piece_depth, "conditional": conditional, "source": None})
                self.record_locals(candidates, piece_depth)
            elif arm is None and (assign := re.search(r"(?<![\w.*])(\w+)\s*=(?![=>])", text[:closure[0]])):
                if assign[1] in self.known():
                    self.pending.append({"kind": "invalidate", "name": assign[1], "depth": piece_depth,
                                         "conditional": conditional})
        elif pattern := self.pattern_at(text):
            candidates = pattern_names(pattern[1])
            rhs = text[pattern.end():]
            if CONDITION.search(text[:pattern.end()]):
                self.bind_pattern(pattern[1], rhs, depth_after, conditional)
                kind = "conditional"
            else:
                # `let c = match/if/{ .. }`: the binding applies once the construct has been evaluated.
                source = source_of(rhs, self.names) if len(candidates) == 1 else None
                if source or any(name in self.known() for name in candidates):
                    self.pending.append({"kind": "bind", "names": candidates if source else
                                         [name for name in candidates if name in self.known()],
                                         "depth": piece_depth, "conditional": conditional, "source": source})
                self.record_locals(candidates, piece_depth)
            counted_text = rhs
        elif assign := re.search(r"(?<![\w.*])(\w+)\s*=(?![=>])", text):
            if assign[1] in self.known():
                self.pending.append({"kind": "invalidate", "name": assign[1], "depth": piece_depth,
                                     "conditional": conditional})
            counted_text = text[assign.end():]
        if match:
            kind = "match"
            scrutinee = source_of(match[1], self.names)
            if scrutinee and not scrutinee[1] and not scrutinee[2]:
                self.invalidate(scrutinee[0], conditional)
            counted_text = match[1]
        elif re.search(r"\b(?:if|else|while|for|loop|async)\b", text) or kind == "conditional":
            kind = "conditional"
        self.scopes.append({"depth": depth_after, "kind": kind, "scrutinee": scrutinee})
        if self.names and re.search(r"(?<![\w.])(?:%s)\b" % "|".join(map(re.escape, self.names)), counted_text):
            return self.counted(own, begin, end)
        return []

    def process_piece(self, begin, end, piece_depth, own, statement_ended):
        text = self.code[begin:end]
        self.expire(piece_depth, statement_ended)
        self.apply_pending(piece_depth, statement_ended)
        if self.scopes and self.scopes[-1]["kind"] == "match" and piece_depth == self.scopes[-1]["depth"] \
                and _top_level(text, ["=>"]) and not text.lstrip().startswith("else"):
            self.pop_arm_bindings(piece_depth)
            self.expire(piece_depth, statement_ended)
        if text.strip().startswith("}") and "{" not in text:
            while self.scopes and self.scopes[-1]["depth"] > piece_depth - 1:
                self.scopes.pop()
            return []
        if text.rstrip().endswith("{"):
            return self.process_header(begin, end, piece_depth, own)
        held = self.mentions(own)
        return self.process_unit(begin, end, piece_depth, self.conditional_depth(), own, held)


def command_spans(code, start):
    """The spans of blanked `code` that build and run the command made at `start`: the statement there and, when it
    puts the command in a variable, the later ones that name it (or a variable it is moved to or borrowed by), up to
    the one that runs it. Where the statement neither runs it nor puts it in a variable (a closure makes it, say),
    every later one without a command of its own counts. A name the command is moved out of, or that a later
    `let`/assignment binds to something else, stops counting: what that name then selects belongs to another
    command; a move or reassignment inside a conditional branch stops it only there, since the other path still
    holds the original. At most 40 lines, and never past the end of the helper that returns it built (a `}` left
    of the first line)."""
    line = code.rfind("\n", 0, start) + 1
    indent = len(code[line:start]) - len(code[line:start].lstrip())
    limit = len(code)
    for count, newline in enumerate(NEWLINE.finditer(code, start), 1):
        text = code[newline.end():code.find("\n", newline.end()) % (len(code) + 1)]
        if count == 40 or (text.strip() == "}" and len(text) - len(text.lstrip()) < indent):
            limit = newline.start()
            break
    bound = VARIABLE.search(code, max(0, start - BINDING), start)
    tracker = _Tracker(code, bound[1] if bound else None)
    depth, statement_ended = 0, False
    for begin, end in pieces(code, start, limit):
        own = without_nested(code, begin, end)
        piece_depth = depth
        depth = max(0, depth + code[begin:end].count("{") - code[begin:end].count("}"))
        if begin == start:
            tracker.spans += own
            if any(END.search(code, *span) for span in own):
                break
        elif bound:
            tracker.spans += tracker.process_piece(begin, end, piece_depth, own, statement_ended)
            while tracker.scopes and tracker.scopes[-1]["depth"] > depth:
                tracker.scopes.pop()
            if tracker.ended:
                break
            if not tracker.names and not any(tracker.stacks.values()) and not tracker.pending \
                    and not any(scope["scrutinee"] for scope in tracker.scopes):
                break  # nothing names the command any more (a match scrutinee may yet alias it in an arm)
        else:
            if any(START.search(code, *span) for span in own):
                continue  # another command's statement, for an unbound (closure-made) rerun
            tracker.spans += own
            if any(END.search(code, *span) for span in own):
                break
        statement_ended = bool(_top_level(code[begin:end], [";"])) and depth <= piece_depth
    return tracker.spans


def reruns(text):
    """For each rerun in `text` that names `--exact`: where it starts, its spans, and its first `--exact`."""
    code = rust_tests.blank(text, keep=ARGUMENTS)
    for start in START.finditer(code):
        spans = command_spans(code, start.start())
        exact = next(filter(None, (EXACT.search(code, *span) for span in spans)), None)
        if exact:
            yield start.start(), spans, exact, code


def lacking(text):
    """The reruns in `text` that select by `--exact` without `--ignored` or `--include-ignored`, and not marked
    `// reexec_include_ignored: skip`: (start, first `--exact`, blanked text)."""
    return [(start, exact, code) for start, spans, exact, code in reruns(text)
            if not any(SELECTS.search(code, *span) or SKIP.search(text, *span) for span in spans)]


def missing(lines):
    """lacking()'s reruns, as (first line, line of the `--exact`) indexes."""
    text = "\n".join(lines)
    return [(text.count("\n", 0, start), text.count("\n", 0, exact.start())) for start, exact, _ in lacking(text)]


def fix(lines):
    text = "\n".join(lines)
    edits = {}
    for _, exact, code in lacking(text):
        if arg := SINGLE_ARG.search(code, 0, exact.start()):
            # Keep the original .arg call, including any comments and line breaks around its argument.
            edits[arg.start()] = '.arg("--include-ignored")'
            continue
        offset = exact.start()
        line = text.rfind("\n", 0, offset) + 1
        alone = text[line:].partition("\n")[0].strip() == f"{exact.group()},"
        edits[offset] = f'"--include-ignored",\n{text[line:offset]}' if alone else '"--include-ignored", '
    # From the last to the first: two commands' statements may alternate, and an edit moves what follows it.
    for offset in sorted(edits, reverse=True):
        text = text[:offset] + edits[offset] + text[offset:]
    return text.split("\n")


def sources():
    listing = subprocess.run(["git", "ls-files", "-z", "--", "*.rs"], cwd=ROOT, capture_output=True,
                             text=True, check=True)
    return [ROOT / path for path in filter(None, listing.stdout.split("\0"))]


def main(check):
    problems = 0
    for path in sources():
        text = path.read_text(encoding="utf-8")
        if "Command::new" not in text or '--exact"' not in text:
            continue
        lines = text.split("\n")
        found = missing(lines)
        problems += len(found)
        for start, _ in found:
            print(f"{path.relative_to(ROOT)}:{start + 1}: reruns its test executable by --exact without "
                  "--include-ignored (or --ignored), so the child runs nothing once the test is ignored")
        if found and not check:
            path.write_text("\n".join(fix(lines)), encoding="utf-8")
    print(f"{problems} reruns {'lack' if check else 'gained'} --include-ignored")
    return 1 if check and problems else 0


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--check"]):
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1:] == ["--check"]))
