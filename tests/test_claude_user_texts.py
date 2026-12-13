"""Claude's results for questions and messages to the user must read into their parts and build back unchanged."""
import unittest

from claude_texts import check
from multiverse.harnesses.claude.normalize.results import Native
from multiverse.harnesses.claude.normalize.tools import user
from multiverse.harnesses.claude.normalize.tools.user import Answers, Delivered, Notified, QuestionAnswer

ASKED = {'questions': [
    {'question': 'Which "one"?', 'options': [{'label': 'A'}, {'label': 'B, with more'}]},
    {'question': 'Which parts?', 'multiSelect': True, 'options': [{'label': 'Docs'}, {'label': 'Tests, all'}, {'label': 'C'}]},
    {'question': 'When?', 'options': [{'label': 'Now'}, {'label': 'Later'}]},
]}


class QuestionTextTest(unittest.TestCase):
    def test_answers_read_back_from_the_text_alone(self):
        """Two thirds of the stored results have lost `toolUseResult`, so the person's answers exist only in this one
        sentence, with their own quotes and commas in it. One given to the wrong question is a wrong decision."""
        picked = QuestionAnswer(0, 'B, with more', ('B, with more',), selected_preview='x = 1\ny = 2')
        several = QuestionAnswer(1, 'Docs, "Tests, all"', ('Docs', 'Tests, all'))
        typed = QuestionAnswer(2, 'After "Which parts?", or Friday', free_text='After "Which parts?", or Friday')
        for record in (
            Answers('answered', (picked, several), plain=True),
            Answers('answered', (picked, several, typed), plain=False),
            Answers('answered', (QuestionAnswer(0, 'A', ('A',), note='but "soon"'), QuestionAnswer(2, skipped=True)),
                    plain=False),
            Answers('answered', (QuestionAnswer(1, note='none of these'),), plain=False),
            Answers('answered', free_response='Let me think: "A"?'),
            Answers('answered'),
            Answers('follow_up', (picked,), 'Ask about cost.'),
            Answers('follow_up'),
            Answers('timeout', (picked,), afk_timeout_ms=60_000),
            Answers('timeout', afk_timeout_ms=60_000),
            Answers('answered', (picked,), plain=True, edition='2.1.144'),
        ):
            with self.subTest(record):
                self.assertEqual(user.parse_answers(ASKED, Native(user.render_answers(ASKED, record).content)), record)
                check(self, user.parse_answers, user.render_answers, ASKED, record)

    def test_answers_from_another_harness_get_the_text_claude_would_choose(self):
        """Claude tells the model to go on only when every answer is an option. A typed answer may say not to."""
        for answer, start in ((QuestionAnswer(0, selected=('A',)), 'Your questions have been answered'),
                              (QuestionAnswer(0, free_text='Neither'), 'The user answered'),
                              (QuestionAnswer(1, selected=('Docs', 'Tests, all')), 'Your questions have been answered')):
            made = user.render_answers(ASKED, Answers('answered', (answer,)))
            self.assertTrue(made.content.startswith(start), made.content)
            self.assertEqual(user.parse_answers(ASKED, made).answers[0].selected, answer.selected)

    def test_a_message_and_a_notification_go_both_ways(self):
        for name, record in (
            ('SendUserMessage', Delivered('2026-01-01T00:00:00Z')),
            ('SendUserMessage', Delivered(more=' (1 attachment included)')),
            ('PushNotification', Notified('sent', True, True)),
            ('PushNotification', Notified('sent', True, False, 'no_transport')),
            ('PushNotification', Notified('not_sent', False, False, 'user_present')),
            ('PushNotification', Notified('not_sent', False, False, 'config_off')),
        ):
            parse, render = user.RESULTS[name]
            with self.subTest(record):
                check(self, parse, render, {}, record)


if __name__ == '__main__':
    unittest.main()
