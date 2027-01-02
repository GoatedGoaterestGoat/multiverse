"""One definition per fixed Claude text, used in both directions.

Claude words its tool results and notices from fixed templates. A `Wording` holds one such text and gives both
directions: `parse` pulls the fields out of a stored text, for the reader, and `render` builds the text from the fields,
for the writer. A version check then has one place to compare with Claude.

A template is the text itself, with:

| Written | Means |
| --- | --- |
| `{name}` | any text, newlines and the empty text included |
| `{name:line}` | any text without a newline |
| `{name:word}` | one or more characters, none of them white space |
| `{name:int}` | a whole number, parsed to an int |
| `{?name}...{/name}` | a part Claude leaves out at times, which may hold parts of its own |
| `{{` and `}}` | a literal brace |

A name used twice is the same text in both places. An optional part named after a field inside it is there when that
field isn't None. Any other name is a flag, True or False. An optional field or flag may be left out of `render`.

`parse` never half-matches. It returns None unless the whole text matches and rendering the fields gives the same text
back, so a caller that gets None keeps the text as it is.
"""
import json
import re

KINDS = {None: r'[\s\S]*?', 'line': r'[^\n]*?', 'word': r'\S+?', 'int': r'\d+'}
_TOKEN = re.compile(r'\{\{|\}\}|\{([?/]?)(\w+)(?::(\w+))?\}|[{}]')


class _Template:
    """One text: its pattern, and the pieces `render` joins. A piece is a literal text, a `(name,)` place or a
    `(name, pieces)` optional part."""

    def __init__(self, source):
        self.source = source
        self.numbers, self.flags, self.optional, self.fields = set(), set(), set(), set()
        self.pieces = self._read(iter(_split(source)), None)
        self.pattern = re.compile(self._pattern(self.pieces, set()))

    def _read(self, tokens, closing):
        pieces = []
        for mark, name, kind in tokens:
            if mark == 'text':
                pieces.append(name)
            elif mark == '?':
                inner = self._read(tokens, name)
                self.optional.add(name)
                if name not in _places(inner):
                    self.flags.add(name)
                pieces.append((name, inner))
            elif mark == '/':
                if name != closing:
                    raise ValueError(f'{{/{name}}} closes no part in {self.source!r}')
                return pieces
            else:
                if kind not in KINDS:
                    raise ValueError(f'unknown kind {kind!r} in {self.source!r}')
                if kind == 'int':
                    self.numbers.add(name)
                self.fields.add(name)
                pieces.append((name, kind, None))
        if closing is not None:
            raise ValueError(f'{{?{closing}}} is never closed in {self.source!r}')
        return pieces

    def _pattern(self, pieces, seen):
        source = []
        for piece in pieces:
            if isinstance(piece, str):
                source.append(re.escape(piece))
            elif len(piece) == 3:
                name, kind, _ = piece
                source.append(f'(?P={name})' if name in seen else f'(?P<{name}>{KINDS[kind]})')
                seen.add(name)
            else:
                name, inner = piece
                source.append(f'(?P<{name}>{self._pattern(inner, seen)})?' if name in self.flags
                              else f'(?:{self._pattern(inner, seen)})?')
        return ''.join(source)

    def parse(self, text):
        match = self.pattern.fullmatch(text)
        if match is None:
            return None
        fields = match.groupdict()
        for name, value in fields.items():
            if name in self.flags:
                fields[name] = value is not None
            elif name in self.numbers and value is not None:
                fields[name] = int(value)
        return fields if self.render(fields) == text else None

    def render(self, fields):
        return self._join(self.pieces, fields)

    def _join(self, pieces, fields):
        text = []
        for piece in pieces:
            if isinstance(piece, str):
                text.append(piece)
            elif len(piece) == 3:
                if fields.get(piece[0]) is None:
                    raise ValueError(f'no {piece[0]} for {self.source!r}')
                text.append(str(fields[piece[0]]))
            elif (value := fields.get(piece[0])) is not None and value is not False:  # 0 and '' are values
                text.append(self._join(piece[1], fields))
        return ''.join(text)


def _split(source):
    """The template as ('text', literal, None), ('?', name, None), ('/', name, None) and ('', name, kind) tokens."""
    at, literal = 0, []
    for match in _TOKEN.finditer(source):
        literal.append(source[at:match.start()])
        at = match.end()
        if match[0] in ('{{', '}}'):
            literal.append(match[0][0])
        elif match[2] is None:
            raise ValueError(f'a lone {match[0]} in {source!r}')
        else:
            yield 'text', ''.join(literal), None
            literal = []
            yield match[1], match[2], match[3]
    yield 'text', ''.join(literal) + source[at:], None


def _places(pieces):
    """The names with a place in these pieces, at any depth."""
    names = set()
    for piece in pieces:
        if not isinstance(piece, str):
            names |= {piece[0]} if len(piece) == 3 else _places(piece[1])
    return names


class Wording:
    """One Claude text. `older` gives its earlier forms by name, such as `older={'before 2.1.300': '...'}`: `parse`
    reads them all, and `render` writes the current one unless it is given an `edition`."""

    def __init__(self, current, older=None):
        self._editions = {None: _Template(current)}
        self._editions.update((name, _Template(source)) for name, source in (older or {}).items())
        self._names = set().union(*(each.fields | each.flags for each in self._editions.values()))

    def parse(self, text, accept=None):
        """The fields of `text`, or None when it isn't exactly this wording. A wording with older forms adds
        `edition`: the name of the form that matched, or None for the current one. `render(**parse(text))` is `text`.
        `accept`, given the fields, can refuse a form whose free field took in the words of another form."""
        for name, template in self._editions.items():
            if (fields := template.parse(text)) is not None:
                fields = {**fields, 'edition': name} if len(self._editions) > 1 else fields
                if accept is None or accept(fields):
                    return fields
        return None

    def render(self, edition=None, **fields):
        """The text with these fields, in the current form unless `edition` names an older one. A field with no value,
        or one this wording doesn't have, is an error."""
        if unknown := fields.keys() - self._names:
            raise ValueError(f'{", ".join(sorted(unknown))}: no place in {self._editions[None].source!r}')
        return self._editions[edition].render(fields)


def to_json(value):
    """`value` as Claude writes JSON into a result (JavaScript's `JSON.stringify`): no spaces, no escaped letters."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def first(wordings, text, accept=None):
    """The name and fields of the first of `wordings` (a name -> Wording mapping) that `text` is, or None. `accept` is
    as in `Wording.parse`."""
    for name, wording in wordings.items():
        if (fields := wording.parse(text, accept)) is not None:
            return name, fields
    return None
