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
# `let mut child = c;`, `child = &mut c;` or `let child = c.arg(..)`: another variable for the command in one of {}.
# Groups: the new name, a borrow marker, the tracked name, and what follows it (`;` a move, `.` a method borrow).
MOVED = r"\b(\w+)\s*(?::[^=;{{}}]*)?=\s*(&\s*(?:mut\b\s*)?)?\(?\s*({})\b\s*\)?\s*([;.])"
# A `let`/`for` pattern, up to its `=`/`in` (or the `;` of a bare declaration): names in it are newly bound.
PATTERN = re.compile(r"\b(?:let|for)\s+(.+?)(?:(?<![=!<>])=(?![=>])|\s+in\b|;)", re.S)
CONDITION = re.compile(r"\b(?:if|while)\s+let\b|\bfor\b")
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


def rebound_names(code, begin, end, names):
    """Tracked names the statement in `code[begin:end]` binds to something else, each to whether a `let`/`for`
    binds it (shadowing only until its block ends) rather than an assignment (for good)."""
    text = code[begin:end]
    rebound = {}
    if pattern := PATTERN.search(text):
        rebound = {name: True for name in names if re.search(rf"\b{name}\b", pattern[1])}
    for name in names:
        if name not in rebound and re.search(rf"(?<![\w.]){name}\s*=(?![=>])", text):
            rebound[name] = False
    return rebound


def command_spans(code, start):
    """The spans of blanked `code` that build and run the command made at `start`: the statement there and, when it
    puts the command in a variable, the later ones that name it (or a variable it is moved to or borrowed by), up to
    the one that runs it. Where the statement
    neither runs it nor puts it in a variable (a closure makes it, say), every later one without a command of its own
    counts. A name the command is moved out of, or that a later `let`/assignment binds to something else, stops
    counting: what that name then selects belongs to another command. At most 40 lines, and never past the end of
    the helper that returns it built (a `}` left of the first line)."""
    line = code.rfind("\n", 0, start) + 1
    indent = len(code[line:start]) - len(code[line:start].lstrip())
    limit = len(code)
    for count, newline in enumerate(NEWLINE.finditer(code, start), 1):
        text = code[newline.end():code.find("\n", newline.end()) % (len(code) + 1)]
        if count == 40 or (text.strip() == "}" and len(text) - len(text.lstrip()) < indent):
            limit = newline.start()
            break
    bound = VARIABLE.search(code, max(0, start - BINDING), start)
    # Tracked names, each with the brace depth its binding lives at (an alias bound in a block stops counting
    # when the block ends); names a `let` in a block shadows until that block ends; and every `let`/`for`
    # binding seen, so an assignment into a block-local name expires with the block too.
    names = {bound[1]: 0} if bound else {}
    shadowed, locals_, depth, spans = {}, {}, 0, []
    for begin, end in pieces(code, start, limit):
        own = without_nested(code, begin, end)
        piece_depth = depth
        depth = max(0, depth + code[begin:end].count("{") - code[begin:end].count("}"))
        if begin != start:
            for name in [n for n, lives in names.items() if lives > piece_depth]:
                del names[name]
            for name in [n for n, lives in shadowed.items() if lives > piece_depth]:
                names[name] = 0
                del shadowed[name]
            for stack in locals_.values():
                while stack and stack[-1] > piece_depth:
                    stack.pop()
            if pattern := PATTERN.search(code[begin:end]):
                lives = depth if CONDITION.search(code, begin, end) else piece_depth
                for name in re.findall(r"\w+", pattern[1]):
                    locals_.setdefault(name, []).append(lives)
            if not names:
                if shadowed:
                    continue
                if bound:
                    break  # nothing names the command any more
                if any(START.search(code, *span) for span in own):
                    continue  # another command's statement, for an unbound (closure-made) rerun
            else:
                held = "|".join(sorted(names))
                if not any(re.compile(rf"\b(?:{held})\b").search(code, *span) for span in own):
                    continue
                moved = None if any(START.search(code, *span) for span in own) else \
                    re.compile(MOVED.format(held)).search(code, begin, end)
                if moved:
                    new, borrow, source, follows = moved.groups()
                    if new != source:
                        let_bound = bool(re.search(rf"\blet\s+(?:mut\s+)?{new}\b",
                                                   code[begin:moved.start() + len(new)]))
                        names[new] = (depth if CONDITION.search(code, begin, end) else piece_depth) if let_bound \
                            else (locals_.get(new) or [0])[-1]
                        if not borrow and follows == ";":
                            names.pop(source, None)  # moved out: reusing the name is another command
                else:
                    rebound = rebound_names(code, begin, end, names)
                    if rebound or any(START.search(code, *span) for span in own):
                        # It now holds another command (or a new one): its selections no longer count.
                        for name, let_bound in rebound.items():
                            names.pop(name, None)
                            if let_bound:
                                shadowed[name] = depth if CONDITION.search(code, begin, end) else piece_depth
                        if not names and not shadowed:
                            break
                        continue
        spans += own
        if any(END.search(code, *span) for span in own):
            break
    return spans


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
