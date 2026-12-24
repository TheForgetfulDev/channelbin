"""Where a CSS class name can be written, for the dead-styling check
(tests/test_static_invariants.py::CssDeadClassTests, dev/changelog/2275).

The check used to call a class used when its name appeared anywhere in a template, a script
or a Python file, so a rule named `rows`, `back` or `thumb` was kept alive by a variable, a
comment or a sentence a person reads. A class name reaches the page in far fewer places:

  * a script or a Python file writes it in a string: markup, `classList.add('x')`, a selector,
    a helper's argument, a `'cls': 'warn'` a template draws. Never in a comment, a docstring or
    an identifier.
  * a template writes it in an attribute's value, in a string inside `{{ ... }}` or `{% ... %}`,
    or in an inline script's strings. Never in the text a person reads, nor in a comment.

Each function returns the words (`[A-Za-z_][\\w-]*`) found in those places. They over-count on
purpose where telling would need a parser: a string is a string whatever it is for, and the
whole of a template literal counts, its `${...}` included. Under-counting is the dangerous
direction - it reports a live class as dead - so anything unsure is counted as a use.
"""
import ast
import re

WORD_RE = re.compile(r'[A-Za-z_][\w-]*')

# -- Scripts ----------------------------------------------------------------------------
# One pass over the source, longest-lived construct first. A regular expression literal is
# matched so a quote inside one (`/['"]/`) does not open a string; it is told from a division
# by what comes before it: an operator, an opening bracket, `=>` or a keyword such as `return`
# or `case`, never a name, a number or a closing bracket.
_JS_TOKEN_RE = re.compile(r'''
      (?P<line>//[^\n]*)
    | (?P<block>/\*.*?\*/)
    | (?P<sq>'(?:\\.|[^'\\\n])*')
    | (?P<dq>"(?:\\.|[^"\\\n])*")
    | (?P<tick>`)
    | (?P<regex>(?:(?<=[=(,:;!&|?{}\[\n>+\-*%<~^])|(?<=return)|(?<=typeof)|(?<=case)
                  |(?<=throw)|(?<=else)|(?<=void)|(?<=\bin)|(?<=\bof)|(?<=\bdo))[ \t]*
          /(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[dgimsuvy]*)
''', re.S | re.X)


def _template_literal_end(text, start):
    """The index just past the closing backtick of the template literal opening at `start`
    (the character after its opening backtick). `${ ... }` may hold braces, strings and
    template literals of its own."""
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if ch == '\\':
            i += 2
        elif ch == '`':
            return i + 1
        elif ch == '$' and text.startswith('${', i):
            depth, i = 1, i + 2
            while i < n and depth:
                c = text[i]
                if c == '`':
                    i = _template_literal_end(text, i + 1)
                    continue
                if c in '\'"':
                    m = _JS_TOKEN_RE.match(text, i)
                    i = m.end() if m and (m.group('sq') or m.group('dq')) else i + 1
                    continue
                depth += (c == '{') - (c == '}')
                i += 1
        else:
            i += 1
    return n


def js_strings(text):
    """Every string a script writes: '...', "..." and `...` (whole, its `${...}` included).
    Comments, regular expression literals and bare code are left out."""
    out = []
    pos = 0
    while True:
        m = _JS_TOKEN_RE.search(text, pos)
        if not m:
            break
        if m.group('sq') or m.group('dq'):
            out.append(m.group(0)[1:-1])
            pos = m.end()
        elif m.group('tick'):
            end = _template_literal_end(text, m.end())
            out.append(text[m.end():end - 1])
            pos = end
        else:
            pos = m.end()
    return out


# An escape is not part of the word after it: 'a\\nrow-live' writes `row-live`, not `nrow-live`.
_JS_ESCAPE_RE = re.compile(r'\\(?:u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)', re.S)


def js_words(text):
    words = set()
    for s in js_strings(text):
        words.update(WORD_RE.findall(_JS_ESCAPE_RE.sub(' ', s)))
    return words


# -- Python -----------------------------------------------------------------------------
def python_words(source):
    """The words in a Python file's string values, f-strings included. A string that is a
    statement by itself (a docstring, a note left in a body) is not a value and is left out,
    as comments are."""
    tree = ast.parse(source)
    statements = {id(node.value) for node in ast.walk(tree)
                  if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    words = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in statements):
            words.update(WORD_RE.findall(node.value))
    return words


# -- Templates --------------------------------------------------------------------------
_TPL_COMMENT_RE = re.compile(r'\{#.*?#\}|<!--.*?-->', re.S)
_TPL_SCRIPT_RE = re.compile(r'<script\b[^>]*>(.*?)</script>', re.S | re.I)
_TPL_STYLE_RE = re.compile(r'<style\b[^>]*>.*?</style>', re.S | re.I)
_TPL_JINJA_RE = re.compile(r'\{\{.*?\}\}|\{%.*?%\}', re.S)
_TPL_STRING_RE = re.compile(r"""'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)\"""")
# An attribute's value, either quote, wherever `name="..."` is written. Not only inside a
# tag: a value may hold `{% if sp < 0.5 %}`, whose `<` and `>` end any pattern for a tag, and
# that reported the recording page's `.run-tl-span` as dead the first time this ran.
# A `{{ ... }}` or `{% ... %}` inside the value is read whole, so a string in it written with
# the attribute's own quote (`class="tab{% if cur == "x" %} on{% endif %}"`) does not end it.
_TPL_ATTR_RE = re.compile(
    r"""[\w:.-]+\s*=\s*(?:"((?:\{\{.*?\}\}|\{%.*?%\}|[^"])*)"|'((?:\{\{.*?\}\}|\{%.*?%\}|[^'])*)')""",
    re.S)


def template_words(text):
    """The words a template can write a class in: any attribute's value, a string inside a
    `{{ ... }}` or `{% ... %}`, and the strings of an inline script. The text between tags,
    a `<style>` block (it defines, it does not use) and comments are left out."""
    text = _TPL_COMMENT_RE.sub(' ', text)
    words = set()
    for m in _TPL_SCRIPT_RE.finditer(text):
        # An inline script is Jinja too: `{{ x | tojson }}` sits in code, not in a string.
        body = m.group(1)
        words.update(js_words(_TPL_JINJA_RE.sub(' ', body)))
        for j in _TPL_JINJA_RE.finditer(body):
            for s in _TPL_STRING_RE.finditer(j.group(0)):
                words.update(WORD_RE.findall(s.group(1) or s.group(2) or ''))
    text = _TPL_SCRIPT_RE.sub(' ', text)
    text = _TPL_STYLE_RE.sub(' ', text)
    for j in _TPL_JINJA_RE.finditer(text):
        for s in _TPL_STRING_RE.finditer(j.group(0)):
            words.update(WORD_RE.findall(s.group(1) or s.group(2) or ''))
    for a in _TPL_ATTR_RE.finditer(text):
        words.update(WORD_RE.findall(a.group(1) or a.group(2) or ''))
    return words
