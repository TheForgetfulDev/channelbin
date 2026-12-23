"""The text of a source file that a person could be shown, with where it is: the string literals of
a Python or JavaScript file and the markup of a template, never a comment or a docstring. For the
invariants that hold a word out of the app's wording (tests/test_merged_channel_wording.py).

Each reader yields (start, end) spans of the source. A string a route compares or a CSS class is in
them too: a caller looks for wording, a phrase no identifier contains."""
import ast
import io
import re
import tokenize


def python_spans(source):
    """The string literals of a Python source, f-strings' fixed parts included, docstrings not."""
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    docs = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docs.update(range(first.lineno, first.end_lineno + 1))
    middle = getattr(tokenize, 'FSTRING_MIDDLE', None)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in (tokenize.STRING, middle) and tok.start[0] not in docs:
            yield starts[tok.start[0] - 1] + tok.start[1], starts[tok.end[0] - 1] + tok.end[1]


_REGEX_BEFORE = set('(,=:[!&|?{};+-*%~^<>') | {''}


def js_spans(source, at=0, end=None, inner=False):
    """The string and template literals of a JavaScript source, an expression's own strings
    inside a template literal included. Returns (spans, where it stopped); `inner` stops at the
    brace that closes a template literal's expression."""
    end = len(source) if end is None else end
    out, i, depth, last = [], at, 0, ''
    while i < end:
        c = source[i]
        two = source[i:i + 2]
        if two == '//':
            nl = source.find('\n', i, end)
            i = end if nl < 0 else nl
        elif two == '/*':
            close = source.find('*/', i + 2, end)
            i = end if close < 0 else close + 2
        elif c in '\'"':
            j = i + 1
            while j < end and source[j] not in (c, '\n'):
                j += 2 if source[j] == '\\' else 1
            out.append((i + 1, min(j, end)))
            i, last = j + 1, '"'
        elif c == '`':
            i, last = i + 1, '"'
            piece = i
            while i < end and source[i] != '`':
                if source[i] == '\\':
                    i += 2
                elif source[i:i + 2] == '${':
                    out.append((piece, i))
                    found, i = js_spans(source, i + 2, end, inner=True)
                    out.extend(found)
                    i += 1
                    piece = i
                else:
                    i += 1
            out.append((piece, min(i, end)))
            i += 1
        elif c == '/' and (last in _REGEX_BEFORE or re.search(r'\b(?:return|typeof|case)\s*$', source[max(0, i - 12):i])):
            j, in_class = i + 1, False
            while j < end and source[j] != '\n' and (source[j] != '/' or in_class):
                if source[j] == '\\':
                    j += 1
                elif source[j] in '[]':
                    in_class = source[j] == '['
                j += 1
            i, last = j + 1, '"'
        else:
            if inner and c == '}' and not depth:
                return out, i
            if inner and c in '{}':
                depth += 1 if c == '{' else -1
            if not c.isspace():
                last = c
            i += 1
    return out, i


def template_spans(source):
    """A Jinja template's markup and the strings inside its tags, its scripts' string literals,
    and no comment, style block or code."""
    def blank(m):
        return re.sub(r'[^\n]', ' ', m.group())
    dead = re.compile(r'\{#.*?#\}|<!--.*?-->|<style\b.*?</style>', re.S)
    text = dead.sub(blank, source)
    spans, at = [], 0
    for m in re.finditer(r'<script\b[^>]*>(.*?)</script>', text, flags=re.S):
        spans.extend(_markup_spans(text, at, m.start(1)))
        # A Jinja expression in a script is code to the page's reader, its strings still read.
        spans.extend(js_spans(re.sub(r'\{%.*?%\}', blank, text, flags=re.S), m.start(1), m.end(1))[0])
        at = m.end(1)
    spans.extend(_markup_spans(text, at, len(text)))
    # The spans were read off the text with its comments blanked: cut the comments out of them.
    holes = [m.span() for m in dead.finditer(source)]
    for start, end in spans:
        for a, b in holes:
            if a >= end or b <= start:
                continue
            if a > start:
                yield start, a
            start = max(start, b)
        if start < end:
            yield start, end


def _markup_spans(text, at, end):
    for m in re.finditer(r'\{%.*?%\}|\{\{.*?\}\}', text[:end], flags=re.S):
        if m.start() < at:
            continue
        yield at, m.start()
        for s in re.finditer(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", m.group(), flags=re.S):
            yield m.start() + s.start() + 1, m.start() + s.end() - 1
        at = m.end()
    yield at, end


def spans_of(path, source):
    """spans for a file by its extension."""
    if path.endswith('.py'):
        return list(python_spans(source))
    if path.endswith('.js'):
        return js_spans(source)[0]
    if path.endswith('.html'):
        return list(template_spans(source))
    raise ValueError(f'no reader for {path}')
