"""Source-only Wire declaration guard (no dependence on Cargo OUT_DIR caches).

Generator templates are checked before interpolation, so adding another event or
provider cannot silently bypass the rule. Keep API_TEMPLATE_FILES aligned with
horizon-mod-api-gen's API output writers when introducing a new output writer.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
API_TEMPLATE_FILES = (
    "lib.rs", "host.rs", "dispatch.rs", "capability_providers.rs", "wire/calls.rs",
)
# Strings/comments are tokens so doc examples and quoted test programs never
# become declarations. Raw Rust strings and nested block comments are supported.
# Char/byte-char literals are single tokens too, so '{' or '}' in a test item
# cannot skew brace counting; lifetimes ('a, 'static) have no closing quote
# after one character and stay separate tokens.
TOKEN = re.compile(
    r'r(?P<hashes>\#*)".*?"(?P=hashes)|"(?:\\.|[^"\\])*"'
    r"|b?'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|.)|[^'\\])'"
    r'|//[^\n]*|/\*|\*/|\b\w+\b|[^\s]', re.S)


def tokens(source):
    result, depth = [], 0
    for m in TOKEN.finditer(source):
        value = m.group()
        if value == "/*":
            depth += 1
        elif value == "*/" and depth:
            depth -= 1
        elif not depth:
            result.append((value, m.start()))
    return result


def cfg_requires_test(values):
    """True only if the cfg predicate cannot hold with test disabled.

    Other configuration atoms are unknown; any(test, feature) and not(test)
    therefore remain production code. Nested all/any/not are evaluated.
    """
    def possible(parts):
        if parts == ['test']:
            return {False}
        if len(parts) >= 3 and parts[0] in ('all', 'any', 'not') and parts[1] == '(' and parts[-1] == ')':
            args, start, depth = [], 2, 0
            for j in range(2, len(parts) - 1):
                depth += (parts[j] == '(') - (parts[j] == ')')
                if parts[j] == ',' and not depth:
                    if j > start:
                        args.append(possible(parts[start:j]))
                    start = j + 1
            if start < len(parts) - 1:
                args.append(possible(parts[start:-1]))
            if parts[0] == 'not':
                return {not v for v in args[0]} if len(args) == 1 else {True, False}
            outcomes = {parts[0] == 'all'}
            for arg in args:
                outcomes = {(a and b) if parts[0] == 'all' else (a or b)
                            for a in outcomes for b in arg}
            return outcomes
        return {True, False}
    return True not in possible(values)


def code_tokens(source):
    """Remove examples and test-only modules/functions, retaining attributes."""
    # A lone "'" is a lifetime's apostrophe, not a char literal: keep it so
    # consumers still see e.g. &'a self as a receiver. Only complete char /
    # byte-char literals (longer tokens starting with "'" or "b'") are dropped.
    ts = [(v, p) for v, p in tokens(source)
          if v == "'" or not v.startswith(('//', '"', 'r"', 'r#', "'", "b'"))]
    out, i = [], 0
    while i < len(ts):
        end = i + 2
        if [v for v, _ in ts[i:i + 4]] == ['#', '[', 'cfg', '(']:
            while end < len(ts) and ts[end][0] != ']':
                end += 1
        else:
            end = i
        if end > i and cfg_requires_test([v for v, _ in ts[i + 4:end - 1]]):
            i = end + 1
            while i < len(ts) and ts[i][0] not in ('{', ';'):
                i += 1
            if i < len(ts) and ts[i][0] == '{':
                depth = 1
                i += 1
                while i < len(ts) and depth:
                    depth += (ts[i][0] == '{') - (ts[i][0] == '}')
                    i += 1
            else:
                i += 1
        else:
            out.append(ts[i])
            i += 1
    return out


def violations(source):
    ts = code_tokens(source)
    missing = []
    for i, (value, pos) in enumerate(ts):
        if value != 'pub' or i + 2 >= len(ts) or ts[i + 1][0] not in ('struct', 'enum', 'type'):
            continue
        name = ts[i + 2][0]
        if name in ('$', '{', '#'):
            name += ts[i + 3][0]  # macro or format/quote template placeholder
        # Only the attached attribute/comment block can justify a declaration.
        start = pos
        j = i - 1
        while j >= 0 and ts[j][0] == ']':
            depth = 1
            j -= 1
            while j >= 0 and depth:
                depth += (ts[j][0] == ']') - (ts[j][0] == '[')
                j -= 1
            if j >= 0 and ts[j][0] == '#':
                start = ts[j][1]
                j -= 1
            else:
                break
        line_start = source.rfind('\n', 0, start) + 1
        prefix = source[line_start:start]
        before = source[:line_start].splitlines()
        while before and before[-1].strip().startswith('//'):
            prefix = before.pop() + '\n' + prefix
        attrs = source[start:pos]
        derive = any(re.search(r'(?:^|[,\s])(?:\w+::)*Wire(?:\s|,|$)', a)
                     for a in re.findall(r'#\s*\[\s*derive\s*\((.*?)\)\s*\]', attrs, re.S))
        reason = re.search(r'(?m)^[ \t]*// no wire:[ \t]*\S[^\n]*', prefix + attrs)
        if not (derive or reason):
            missing.append((source.count('\n', 0, pos) + 1, name))
    return missing


# Rust string escapes, decoded once from left to right. An escaped backslash
# consumes only itself, so "a\\nb" is a backslash followed by 'n', not a newline.
_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', '0': '\0', '\\': '\\', '"': '"', "'": "'"}


def _decode_escapes(text):
    out, i = [], 0
    while i < len(text):
        char = text[i]
        if char != '\\':
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(text):
            out.append('\\')
            break
        escaped = text[i]
        if escaped == 'u' and i + 1 < len(text) and text[i + 1] == '{':
            close = text.find('}', i + 2)
            if close != -1:
                try:
                    out.append(chr(int(text[i + 2:close], 16)))
                    i = close + 1
                    continue
                except ValueError:
                    pass
        out.append(_ESCAPES.get(escaped, '\\' + escaped))
        i += 1
    return ''.join(out)


def decode_literal(literal):
    if literal.startswith('"'):
        return _decode_escapes(literal[1:-1])
    if re.match(r'r#*"', literal):
        return literal.split('"', 1)[1].rsplit('"', 1)[0]
    return None


def template_violations(source):
    """Check literal templates, resolving only proven literal policy fragments.

    An if/else binding qualifies only when BOTH literal arms explicitly satisfy
    the policy. Unknown expressions, reassignment and out-of-scope bindings fail
    closed. No variable name (including wire_form) gets special treatment.
    """
    ts = tokens(source)
    scopes, stack = {}, []
    for value, pos in ts:
        scopes[pos] = tuple(stack)
        if value == '{':
            stack.append(pos)
        elif value == '}' and stack:
            stack.pop()
    literal_pattern = r'"(?:\\.|[^"\\])*"'
    binding_pattern = re.compile(
        r'\blet\s+(\w+)\s*=\s*if\s+[^{};]+\{\s*(' + literal_pattern
        + r')\s*\}\s*else\s*\{\s*(' + literal_pattern + r')\s*\}\s*;', re.S)
    bindings = []
    for match in binding_pattern.finditer(source):
        # Ignore matches inside comments or string literals.
        if match.start() not in scopes:
            continue
        forms = [decode_literal(match[n]) for n in (2, 3)]
        if all(not violations(form + '\npub struct __PolicyProbe;') for form in forms):
            bindings.append(match)
    result = []
    for literal, pos in ts:
        template = decode_literal(literal)
        if template is None:
            continue
        for binding in bindings:
            if binding.end() > pos:
                continue
            scope = scopes[binding.start()]
            if scopes[pos][:len(scope)] != scope:
                continue
            name = binding[1]
            if re.search(r'\b' + re.escape(name) + r'\s*=', source[binding.end():pos]):
                continue
            # Both arms proved valid; use the first for policy inspection only.
            template = template.replace('{' + name + '}', decode_literal(binding[2]) + '\n')
        result.extend((source.count('\n', 0, pos) + 1, line, name)
                      for line, name in violations(template))
    return result


def runtime_reexport_names(source):
    """Follow public use trees, including groups and aliases, into the runtime."""
    ts = [value for value, _ in code_tokens(source)]
    names = set()

    def walk(parts, prefix=()):
        i = 0
        while i < len(parts):
            path = list(prefix)
            grouped = False
            while i < len(parts) and parts[i] != ',':
                value = parts[i]
                i += 1
                if value == '{':
                    start, depth = i, 1
                    while i < len(parts) and depth:
                        depth += (parts[i] == '{') - (parts[i] == '}')
                        i += 1
                    walk(parts[start:i - 1], tuple(path))
                    grouped = True
                elif value == 'as':
                    i += 1  # The exported alias does not rename its definition.
                elif value != ':':
                    path.append(value)
            if not grouped and path and path[0] == 'horizon_mod_runtime':
                names.add(path[-1])
            i += 1

    for i in range(len(ts) - 1):
        if ts[i:i + 2] == ['pub', 'use']:
            end = i + 2
            while end < len(ts) and ts[end] != ';':
                end += 1
            walk(ts[i + 2:end])
    return names


def production_source(source):
    """Blank out cfg(test)-only items, keeping every other byte in place.

    The old textual split on '#[cfg(test)]' discarded the whole rest of a
    generator file when that substring first appeared in a comment or a
    string, and also at the first real test-module declaration near the top
    of a file. Tokenising first means comments and string/char literals are
    single tokens that can never look like an attribute, and only the item
    a real test-only attribute is attached to is removed. Blanking (rather
    than deleting) preserves offsets and line numbers for the template
    check, and string literals outside test items survive for it.
    """
    ts = tokens(source)
    spans = []
    i = 0
    while i < len(ts):
        start = i
        # An inner attribute is '#', '!', '[', ...; a plain one drops the '!'.
        shift = 1 if (ts[i][0] == '#' and i + 1 < len(ts)
                      and ts[i + 1][0] == '!') else 0
        inner = bool(shift)
        if not (ts[i][0] == '#' and i + shift + 3 < len(ts)
                and ts[i + shift + 1][0] == '['
                and ts[i + shift + 2][0] == 'cfg'
                and ts[i + shift + 3][0] == '('):
            i = start + 1
            continue
        end = i + shift + 4
        while end < len(ts) and ts[end][0] != ']':
            end += 1
        if end >= len(ts) or not cfg_requires_test(
                [v for v, _ in ts[i + shift + 4:end - 1]]):
            i = start + 1
            continue
        if inner:
            # An inner attribute applies to its enclosing scope, not to the
            # whole file: #![cfg(test)] at the top of `mod fixtures { .. }`
            # makes only that module test-only. Blank the enclosing item
            # (its header through the matching '}'); only an inner
            # attribute with no enclosing block covers the whole file.
            stack = []
            for idx in range(start):
                if ts[idx][0] == '{':
                    stack.append(idx)
                elif ts[idx][0] == '}' and stack:
                    stack.pop()
            if not stack:
                return ''.join('\n' if c == '\n' else ' ' for c in source)
            open_idx = stack[-1]
            # The item header runs back to the previous item boundary
            # (';', '{' or '}' at nesting depth 0); ';' inside () or []
            # (e.g. fn parameters) is not a boundary.
            depth = 0
            k = open_idx - 1
            while k >= 0:
                value = ts[k][0]
                if not depth and value in (';', '{', '}'):
                    break
                if value in (')', ']'):
                    depth += 1
                elif value in ('(', '['):
                    depth -= 1
                k -= 1
            depth = 1
            j = open_idx + 1
            while j < len(ts) and depth:
                depth += (ts[j][0] == '{') - (ts[j][0] == '}')
                j += 1
            stop = ts[j - 1][1] + 1 if depth == 0 else len(source)
            spans.append((ts[k + 1][1], stop))
            i = j
            continue
        # Identify the attributed item's kind, skipping any further
        # attributes, visibility, line comments and modifiers, so a
        # const/static initializer is not mistaken for an item body
        # below. 'const' is a fn modifier, not a const item, when the
        # full fn qualifier sequence follows it (const / async /
        # unsafe / extern "ABI", in any combination, possibly with
        # line comments between qualifiers) and ends in 'fn'; only a
        # 'const' whose next non-qualifier token is not 'fn' starts a
        # const item.
        kind = None
        saw_const = False
        k = end + 1
        while k < len(ts):
            value = ts[k][0]
            if value.startswith('//'):
                k += 1
            elif value == '#' and k + 1 < len(ts) and ts[k + 1][0] == '[':
                depth = 1
                k += 2
                while k < len(ts) and depth:
                    depth += (ts[k][0] == '[') - (ts[k][0] == ']')
                    k += 1
            elif value == 'pub':
                k += 1
                if k < len(ts) and ts[k][0] == '(':
                    depth = 1
                    k += 1
                    while k < len(ts) and depth:
                        depth += (ts[k][0] == '(') - (ts[k][0] == ')')
                        k += 1
            elif value in ('unsafe', 'async', 'default'):
                k += 1
            elif value == 'extern':
                k += 1
                while k < len(ts) and ts[k][0].startswith('//'):
                    k += 1
                if k < len(ts) and ts[k][0].startswith('"'):
                    k += 1
            elif value == 'const':
                saw_const = True
                k += 1
            elif value in ('fn', 'static'):
                kind = value
                break
            else:
                kind = 'const' if saw_const else value
                break
        if kind in ('const', 'static'):
            # A const/static item ends at its terminating ';' at depth 0.
            # Its initializer may span several blocks (if/else, match, a
            # bare block), so consume every block until that ';' rather
            # than stopping after the first balanced block.
            braces = parens = 0
            j = end + 1
            stop = len(source)
            while j < len(ts):
                value = ts[j][0]
                if value == ';' and not braces and not parens:
                    stop = ts[j][1] + 1
                    j += 1
                    break
                braces += (value == '{') - (value == '}')
                parens += (value in ('(', '[')) - (value in (')', ']'))
                j += 1
            spans.append((ts[start][1], stop))
            i = j
            continue
        # Skip the attributed item, mirroring code_tokens: up to its '{'
        # (then the balanced block) or its ';'. A ';' or '{' inside nested
        # () or [] (e.g. an array type in a fn parameter) does not end
        # the header.
        j = end + 1
        parens = 0
        while j < len(ts):
            value = ts[j][0]
            if not parens and value in ('{', ';'):
                break
            parens += (value in ('(', '[')) - (value in (')', ']'))
            j += 1
        if j < len(ts) and ts[j][0] == '{':
            depth = 1
            j += 1
            while j < len(ts) and depth:
                depth += (ts[j][0] == '{') - (ts[j][0] == '}')
                j += 1
            stop = ts[j - 1][1] + 1
        elif j < len(ts):
            stop = ts[j][1] + 1
            j += 1
        else:
            stop = len(source)
        spans.append((ts[start][1], stop))
        i = j
    if not spans:
        return source
    chars = list(source)
    for first, last in spans:
        for k in range(first, last):
            if chars[k] != '\n':
                chars[k] = ' '
    return ''.join(chars)


def repository_violations(root=ROOT):
    sources = {}
    for crate in ('horizon-mod-api', 'horizon-mod-vocab'):
        api = root / 'crates' / crate / 'src'
        for path in sorted(api.rglob('*.rs')):
            if path.name == '__private.rs' or path.name.endswith('_tests.rs'):
                continue
            sources[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
    result = []
    for path, source in sources.items():
        result.extend(f'{path}:{line}: {name}' for line, name in violations(source))
    # Runtime-owned types are public API too; policy lives on their definition,
    # not on a use alias or on an unrelated hand-written impl with the same name.
    runtime_names = set().union(*(runtime_reexport_names(s) for s in sources.values()))
    if '*' in runtime_names:
        result.append('runtime re-export: wildcard requires explicit named exports for Wire policy')
    runtime = root / 'crates/horizon-mod-runtime/src'
    for path in sorted(runtime.rglob('*.rs')):
        result.extend(f'{path.relative_to(root)}:{line}: {name}'
                      for line, name in violations(path.read_text(encoding="utf-8")) if name in runtime_names)
    gen = root / 'crates/horizon-mod-api-gen/src'
    for relative in API_TEMPLATE_FILES:
        path = gen / relative
        source = path.read_text(encoding="utf-8")
        # Only production string literals, never Rust generator implementation
        # types or cfg(test) fixture programs, are emitted API templates.
        production = production_source(source)
        for source_line, line, name in template_violations(production):
            result.append(f'{path.relative_to(root)}:{source_line}: template line {line}: {name}')
    return result


if __name__ == '__main__':
    failures = repository_violations()
    for failure in failures:
        print(f'{failure}: missing Wire policy; add #[derive(mod_api::Wire)] or document an opt-out with // no wire: <reason>.')
    raise SystemExit(bool(failures))
