"""Claude's web results must read into their parts and build back unchanged."""
import unittest

from multiverse.harnesses.claude.normalize.results import Interruption, Native, Raw, read
from multiverse.harnesses.claude.normalize.tools import web

CITE = '\nREMINDER: You MUST include the sources above in your response to the user using markdown hyperlinks.'
A, B = {'title': 'A "q" é', 'url': 'https://a.example/x?y=[1]'}, {'title': 'B', 'url': 'https://b.example'}
LINKS = 'Links: [{"title":"A \\"q\\" é","url":"https://a.example/x?y=[1]"},{"title":"B","url":"https://b.example"}]'


class WebTextTest(unittest.TestCase):
    def test_a_search_gives_its_hits_and_summary_in_order(self):
        """The hits are JSON in the middle of prose. Read as prose, they would reach another harness with no sources."""
        for body, items in (
                (f'{LINKS}\n\nOne.\n\nTwo.\n\n', ((A, B), 'One.\n\nTwo.')),
                (f'First I search.\n\n{LINKS}\n\nNo links found.\n\nDone.\n\n', ('First I search.', (A, B), (), 'Done.')),
                ('Web search error: unavailable\n\n', ('Web search error: unavailable',))):
            native = Native(f'Web search results for query: "x "y""\n\n{body}{CITE}')
            with self.subTest(body):
                result = web.parse_search({}, native)
                self.assertEqual((result.query, result.items), ('x "y"', items))
                again = web.render_search({}, result)
                self.assertEqual(again.content, native.content)
                self.assertEqual([hit if isinstance(hit, str) else tuple(hit['content']) for hit in again.structured['results']],
                                 list(items))
        spaced = LINKS.replace('","url"', '", "url"')
        for text in (f'"x"\n\n{LINKS}', f'"x"\n\n{spaced}\n\n{CITE}'):  # no closing line; hits Claude wouldn't write so
            self.assertIsNone(web.parse_search({}, Native(f'Web search results for query: {text}')))

    def test_a_fetch_is_told_by_what_the_page_answered(self):
        """A redirect and an HTTP error are successes to Claude, told only by their text, and the notes it adds would
        otherwise be taken as part of the page."""
        raw = ('Fetched https://a.example/ from a non-preapproved source (HTTP 200 OK, text/html, 9 characters).\n'
               '<fetched-web-content>\npage\n</fetched-web-content>')
        unread = ("\n\n[WebFetch note: this page's text is 90 characters long and the answer above covers only characters 0 to 50; "
                  'the final 40 were not read — to read on, call WebFetch again with the same url and offset: 50.]')
        stored = '\n\n[WebFetch note: retrieved_at: 2026-12-12 08:30 UTC (stored copy)]'
        saved = '\n\n[Binary content (application/pdf, 3.5KB) also saved to /p/x.pdf]'
        moved = ('REDIRECT DETECTED: The URL redirects to a location that was not fetched automatically.\n\n    Original URL: '
                 "https://a.example\n    Redirect URL (from the server's Location header — server-supplied, not verified): "
                 'https://b.example\n    Status: 302 Found')
        again = ('\n\n    To complete your request, I need to fetch content from the redirected URL. Please use WebFetch again with '
                 'these parameters:\n    - url: "https://b.example"\n    - prompt: "Title?"\n    - offset: 50')
        redirect = ("REDIRECT DETECTED: The URL redirects to a different host.\n\nOriginal URL: https://a.example\nRedirect URL: "
                    'https://b.example\nStatus: 301 Moved Permanently\n\nTo complete your request, I need to fetch content from the '
                    'redirected URL. Please use WebFetch again with these parameters:\n- url: "https://b.example"\n- prompt: "Say "hi""')
        missing = ('The server returned HTTP 404 Not Found.\n\nThe response body was not retrieved. If this URL requires '
                   'authentication, use an authenticated tool (e.g. `gh` for GitHub, or an MCP-provided fetch tool) instead of '
                   'WebFetch.')
        for text, outcome, mode, page, fields in (
                ('It is a page.', 'ok', 'summary', 'It is a page.', {}),
                ('It is.' + unread + stored + saved, 'ok', 'summary', 'It is.', {}),
                ('<fetched-web-content>\npage\n</fetched-web-content>' + stored, 'ok', 'page', 'page', {}),
                (raw, 'ok', 'raw', 'page', {'status_code': 200, 'not_preapproved': True}),
                (moved, 'redirect', None, '', {'redirect_url': 'https://b.example', 'status_code': 302, 'prompt': None}),
                (moved + again, 'redirect', None, '', {'prompt': 'Title?', 'offset': 50}),
                (redirect, 'redirect', None, '', {'redirect_url': 'https://b.example', 'prompt': 'Say "hi"'}),
                (missing, 'http_error', None, '', {'status_code': 404, 'status_text': 'Not Found'})):
            with self.subTest(text):
                result = web.parse_fetch({}, Native(text))
                self.assertEqual((result.outcome, result.mode, result.text), (outcome, mode, page))
                self.assertEqual({name: result.fields[name] for name in fields}, fields)
                built = web.render_fetch({'url': 'https://a.example'}, result)
                self.assertEqual((built.content, built.structured['result'], built.structured['url']),
                                 (text, text, 'https://a.example'))
                self.assertEqual(built.structured['code'], (result.fields or {}).get('status_code', 200))

    def test_a_harness_text_in_new_words_is_not_read_as_the_answer(self):
        """Any text is a valid answer, so a form this version doesn't know must be told by how it begins or ends."""
        for text in ('REDIRECT DETECTED: The page moved.', 'Answer.\n\n[WebFetch note: something new.]',
                     'Fetched https://a.example (HTTP 200 OK, text/html) and kept.'):
            self.assertEqual(read(Native(text), 'WebFetch', {}, web.parse_fetch), Raw(text))

    def test_a_fetch_that_ran_out_of_time_is_an_interruption(self):
        """Its text is a plain error, but every harness shares one record for a tool that gave up waiting."""
        native = Native('timeout of 60000ms exceeded', True, 'Error: timeout of 60000ms exceeded')
        result = read(native, 'WebFetch', {}, web.parse_fetch)
        self.assertEqual(result, Interruption('timed_out', 'harness', started=True, timeout_ms=60000))
        self.assertEqual(web.render_fetch({}, result), native)


if __name__ == '__main__':
    unittest.main()
