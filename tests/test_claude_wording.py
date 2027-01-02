"""A Claude text's template must read back exactly what it writes, or a converted session shows the model other words."""
import unittest

from multiverse.harnesses.claude.normalize.wording import Wording, first


class WordingTest(unittest.TestCase):
    def test_every_parsed_text_renders_back_to_itself(self):
        """The reader drops a recognised text and the writer rebuilds it, so a field split wrong, or a part lost,
        changes what the model is sent with nothing to show it."""
        notice = Wording('Agent {id:word} started.{?hint} Use {{"to": "{id}"}} to reach it.{/hint}'
                         '{?limit} It stops after {limit:int} turns{?why} ({why:line}){/why}.{/limit}')
        for text, fields in (
                ('Agent a1 started.', {'id': 'a1', 'hint': False, 'limit': None, 'why': None}),
                ('Agent a1 started. Use {"to": "a1"} to reach it.',
                 {'id': 'a1', 'hint': True, 'limit': None, 'why': None}),
                ('Agent a1 started. It stops after 12 turns.', {'id': 'a1', 'hint': False, 'limit': 12, 'why': None}),
                ('Agent a1 started. Use {"to": "a1"} to reach it. It stops after 0 turns (a (b) c).',
                 {'id': 'a1', 'hint': True, 'limit': 0, 'why': 'a (b) c'})):
            with self.subTest(text):
                self.assertEqual(notice.parse(text), fields)
                self.assertEqual(notice.render(**fields), text)

    def test_a_text_that_would_not_render_back_is_not_parsed(self):
        """A near match must stay raw: reading it would replace Claude's words with slightly different ones."""
        wording = Wording('{name:word} has {count:int} lines: {text}{?again} {name}{/again}')
        for text in ('a b has 3 lines: x',  # not one word
                     'a has 03 lines: x',  # the int would lose its zero
                     'a has many lines: x',
                     ' a has 3 lines: x',
                     'a has 3 lines'):
            with self.subTest(text):
                self.assertIsNone(wording.parse(text))
        self.assertIsNone(Wording('{id:word} is {id}').parse('a is b'))

    def test_an_older_form_reads_back_as_itself_and_new_text_takes_the_current_form(self):
        """Stored sessions hold every wording since 2.1.121; writing an old one back in today's words would change
        the history, and writing a new one in old words would teach the model a form Claude no longer uses."""
        wording = Wording('Saved {path:line}.', older={'a': 'Wrote {path:line} ({size:int} bytes).', 'b': 'Wrote {path:line}.'})
        for text, edition in (('Saved /x y.', None), ('Wrote /x (3 bytes).', 'a'), ('Wrote /x.', 'b')):
            with self.subTest(text):
                fields = wording.parse(text)
                self.assertEqual(fields['edition'], edition)
                self.assertEqual(wording.render(**fields), text)
        self.assertEqual(wording.render(path='/x'), 'Saved /x.')
        self.assertEqual(first({'other': Wording('Gone.'), 'saved': wording}, 'Wrote /x.'),
                         ('saved', {'path': '/x', 'edition': 'b'}))
        # A free field can take in the words of another form, as `b` does here; the reader can then refuse that form.
        self.assertEqual(wording.parse('Wrote /x (3 bytes).', lambda fields: fields['path'] == '/x (3 bytes)')['edition'], 'b')
        self.assertIsNone(first({'saved': wording}, 'Wrote /x.', lambda fields: fields['path'] == '/y'))

    def test_a_writer_cannot_leave_a_place_open_or_fill_one_that_is_not_there(self):
        """A misspelt field would otherwise write a half-built sentence into a session."""
        wording = Wording('{a:word} and {b:word}')
        with self.assertRaises(ValueError):
            wording.render(a='1')
        with self.assertRaises(ValueError):
            wording.render(a='1', b='2', c='3')


if __name__ == '__main__':
    unittest.main()
