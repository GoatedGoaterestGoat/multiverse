"""What every recogniser of Claude's result texts is checked for, beside its own cases."""
from dataclasses import replace
import re

from multiverse.harnesses.claude.normalize.results import MISSING


def check(test, parse, render, call_input, record):
    """`record` goes into Claude's text and back, and a text that is nearly that one is never misread.

    A near miss is kept raw, or read into a record that gives the same text back. Where the row still has Claude's record,
    one with a word of Claude's own left out stays raw: otherwise another version's wording would be taken in as someone's
    words, with nothing to show it."""
    made = render(call_input, record)
    test.assertEqual(parse(call_input, made), record)
    content = made.content
    if isinstance(content, list) and not (content and content[-1].get('type') == 'text'):
        return
    text = content if isinstance(content, str) else content[-1]['text']
    words = set(re.findall(r'\w+', re.sub(r'\\n', ' ', repr((record, call_input)))))
    for near, word in near_misses(text):
        changed = near if isinstance(content, str) else [*content[:-1], {**content[-1], 'text': near}]
        for structured in (made.structured, MISSING):
            got = parse(call_input, replace(made, content=changed, structured=structured))
            if got is not None:
                test.assertEqual(render(call_input, got).content, changed)
                test.assertTrue(structured is MISSING or word is None or word in words or any(map(str.isdigit, word)),
                                f'{word!r} left out, and read all the same: {got}')


def near_misses(text):
    """`(text, word)`: the text with something added, or with the word `word` left out."""
    lines = text.split('\n')
    for near in (text + '\nsomething else', text + ' more', text + '\n', 'x' + text, '\n'.join(lines[:-1]), '\n'.join([*lines, lines[-1]])):
        if near != text:
            yield near, None
    for match in re.finditer(r'(\w+) ', text):
        yield text[:match.start()] + text[match.end():], match[1]
