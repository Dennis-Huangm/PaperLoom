"""Recognize unmarked mathematical notation in the prose of saved reading answers."""
import re

from markdown_it.token import Token

# Consume paths and identifiers whole so a mathematical-looking suffix inside
# a URL, file name or snake_case identifier can't become a separate formula.
_PROTECTED = r"(?:https?://[^\s\u3000-\u9fff]+|(?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_.-]+|[A-Za-z][\w-]*\.[A-Za-z]\w*|(?!(?:argmax|argmin|max|min|lim)_)[A-Za-z]{2,}_[A-Za-z0-9_]+)"
_WORD = r"(?:argmax|argmin|max|min|log|exp|sin|cos|lim|[A-Za-z]{2,}(?=\())(?![A-Za-z])"
_ATOM = rf"(?:{_WORD}|[A-Za-z](?![A-Za-z])|[0-9]+(?:\.[0-9]+)?|[Α-Ωα-ωϵϕ∑∏∫∞→←≥≤≠≈×·…′∗]|[(){{}}\[\]^_*=+|,'-])"
_RUN = re.compile(rf"{_PROTECTED}|(?<![A-Za-z0-9_$\\])(?P<math>(?>{_ATOM})(?:[ \t]*+(?>{_ATOM}))*+)(?![A-Za-z0-9_$])|[A-Za-z0-9_]+")
_SIGNAL = re.compile(r"[Α-Ωα-ωϵϕ∑∏∫∞≥≤≠≈→←]|[A-Za-z0-9)][_^](?=[{A-Za-z0-9])")
_OPERATORS = {'∑': r'\sum ', '∏': r'\prod ', '∫': r'\int ', '→': r'\to ', '←': r'\gets ',
              '≥': r'\ge ', '≤': r'\le ', '≠': r'\ne ', '≈': r'\approx ', '∞': r'\infty ',
              '…': r'\ldots ', '×': r'\times ', '·': r'\cdot ', '′': "'"}
_NAMES = re.compile(r'(?<![a-zA-Z])([a-zA-Z]{2,})(?=[(_]|$)')
_PAIRS = {')': '(', ']': '[', '}': '{'}


def _tex(source):
    stack = []
    for char in source:
        if char in '([{':
            stack.append(char)
        elif char in _PAIRS and (not stack or stack.pop() != _PAIRS[char]):
            return None
    if stack or source.endswith(('^', '_')):
        return None
    # Uppercase sigma with an index is a summation in this notation. Keep a
    # standalone Greek sigma (e.g. a covariance matrix) as the original symbol.
    tex = re.sub(r'Σ(?=_)', lambda _: r'\sum ', source)
    tex = tex.translate(str.maketrans(_OPERATORS))
    tex = _NAMES.sub(lambda m: r'\operatorname{' + m[0] + '}', tex)
    # Conditional probability has an infix bar, unlike paired norm/absolute-value bars.
    return re.sub(r"(\([a-zA-Zα-ω]['′]?)\|(?=[a-zA-Zα-ω])", lambda m: m[1] + r'\mid ', tex)


def _split(text):
    start = 0
    for match in _RUN.finditer(text):
        expr = match['math']
        if not expr or not _SIGNAL.search(expr):
            continue
        # Natural-language punctuation may abut a formula.
        expr = expr.rstrip(', ')
        tex = _tex(expr)
        if not tex:
            continue
        if start < match.start():
            yield Token('text', '', 0, content=text[start:match.start()])
        yield Token('math_inline', 'span', 0, content=tex)
        start = match.start() + len(expr)
    if start < len(text):
        yield Token('text', '', 0, content=text[start:])


def mark_reading_formulas(tokens):
    for token in tokens:
        if token.type != 'inline':
            continue
        parts = []
        in_link = False
        for child in token.children or ():
            if child.type == 'link_open':
                in_link = True
            elif child.type == 'link_close':
                in_link = False
            if child.type == 'text' and not in_link and _SIGNAL.search(child.content):
                parts.extend(_split(child.content))
            else:
                parts.append(child)
        token.children = parts
