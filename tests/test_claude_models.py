"""Claude's models: mv2's table, the script that updates it, and the check (harnesses/claude/models.py)."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from isolation import isolate
from multiverse.harnesses.claude import models as m

ROOT = Path(__file__).resolve().parents[1]


def model(ident, efforts=(), default_effort=None, long=None, default=False, picker=('first_party', 'bedrock'), name=None,
          **ids):
    return {'id': ident, 'name': name or ident, 'family': 'sonnet', 'efforts': list(efforts), 'default_effort': default_effort,
            'inputs': ['text', 'image'], 'context_window': 200000, 'long_context_window': long,
            'max_output_tokens': 64000, 'default': default, 'picker': list(picker),
            'provider_ids': {'first_party': ident, **ids}}


TABLE = {'schema': 1, 'claude_code': '9.9.9', 'models': [
    model('claude-new', ['low', 'medium', 'high', 'xhigh', 'max'], 'medium', default=True, bedrock='us.claude-new',
          name='New'),
    model('claude-old', ['low', 'medium', 'high', 'max'], long=1000000, picker=('bedrock',), bedrock='us.claude-old',
          name='Old'),
    model('claude-plain', bedrock='us.claude-plain', name='Plain'),
    model('claude-direct', ['low', 'medium', 'high'], name='Direct'),  # not offered on Bedrock
    {**model('claude-split', ['low', 'high'], 'high', bedrock='us.claude-split', name='Split'), 'efforts_on': {'bedrock': []}},
    model('claude-opus-4-1', name='Opus 4.1'),  # an ID Claude remaps to the current Opus; its label stays the table's
], 'aliases': {'sonnet': {'default': 'claude-new', 'per_provider': {'bedrock': 'claude-plain'}},
               'direct': {'default': 'claude-direct', 'per_provider': {}}}}


def generator():
    spec = importlib.util.spec_from_file_location('gen_claude_models', ROOT / 'scripts' / 'gen_claude_models.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ClaudeModelsTest(unittest.TestCase):
    def setUp(self):
        isolate(self)
        patcher = patch.object(m, 'table', return_value=TABLE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_names_resolve_for_the_launchs_provider(self):
        """An alias means another model on each provider; a Bedrock launch checked as first-party would pass
        efforts its model ignores, and nothing would show it. A recorded full ID keeps its label whatever the
        provider is now, so a launch moved to Bedrock still names its first-party choice."""
        bedrock = {'CLAUDE_CODE_USE_BEDROCK': 'Yes', 'CLAUDE_CODE_USE_VERTEX': '1'}  # Claude's order: Bedrock first
        for name, effort, environment, expected in [
            ('first party', None, {}, (True, 'claude-new', 'medium')),  # no effort given: the model's default
            ('a variable set to 0 is not set', None, {'CLAUDE_CODE_USE_BEDROCK': '0'}, (True, 'claude-new', 'medium')),
            ('bedrock', 'medium', bedrock, (False, 'us.claude-plain', None)),  # its sonnet takes no effort
            ('bedrock, no effort', None, bedrock, (True, 'us.claude-plain', None)),
        ]:
            with self.subTest(name):
                found = m.check('sonnet', effort, environment)
                self.assertEqual((found.ok, found.model, found.effort), expected)
        with self.subTest('a full ID, as the provider names it'):
            self.assertEqual(m.check('us.claude-old', None, bedrock).model, 'us.claude-old')
            self.assertEqual(m.check('claude-old', None, bedrock).model, 'us.claude-old')
        with self.subTest('not offered on this provider'):
            found = m.check('direct', None, bedrock)
            self.assertEqual((found.ok, found.reason), (False, "claude-direct isn't offered on Amazon Bedrock"))
        catalog = m.catalog(bedrock)
        self.assertEqual((catalog.provider, catalog.source, catalog.version, catalog.free_form),
                         ('bedrock', 'table', '9.9.9', True))
        self.assertEqual([(item.id, item.aliases, item.default, item.hidden) for item in catalog.models],
                         [('us.claude-new', (), True, False), ('us.claude-old', (), False, False),
                          ('us.claude-plain', ('sonnet',), False, False), ('us.claude-split', (), False, False)])
        # Hidden where that provider's picker doesn't list it.
        self.assertEqual([item.id for item in m.catalog({}).models if item.hidden], ['claude-old'])
        for spelling, environment, expected in [
            ('claude-new', bedrock, 'New'),              # a table ID, on another provider
            ('us.claude-old', {}, 'Old'),                # a Bedrock ID, on first party
            ('claude-direct', bedrock, 'Direct'),        # not offered on Bedrock, still the recorded choice's label
            ('sonnet', {}, 'New'),                       # an alias, as this provider means it
            ('sonnet', bedrock, 'Plain'),
            ('direct', bedrock, None),                   # an alias not offered here names nothing
            ('claude-opus-4-1', {}, 'Opus 4.1'),         # a remapped ID keeps the table's label
            ('claude-old[1m]', bedrock, 'Old [1m]'),
            ('us.claude-old[1m]', {}, 'Old [1m]'),
            ('claude-new[1m]', {}, None),                # [1m] only where the model takes it
            ('sonnet[1m]', {}, None),
            ('claude-next', {}, None),                   # not in the table
        ]:
            with self.subTest(names=spelling, provider=m.provider(environment)):
                self.assertEqual(m.names(environment).get(spelling), expected)

        with self.subTest('a model that takes an effort only on some providers'):
            found = m.check('claude-split', 'high', bedrock)
            self.assertEqual((found.ok, found.reason), (False, 'claude-split does not take an effort on Amazon Bedrock'))
            self.assertEqual([m.check('claude-split', None, place).effort for place in ({}, bedrock)], ['high', None])
            self.assertEqual([(item.efforts, item.default_effort) for place in ({}, bedrock) for item in m.catalog(place).models if item.name == 'Split'],
                             [(('low', 'high'), 'high'), ((), None)])
            self.assertEqual([m.takes_effort(name, 'high') for name in ('claude-split', 'us.claude-split', 'claude-split[1m]')], [True, False, True])

    def test_the_check_refuses_what_claude_code_would_quietly_change(self):
        """Claude Code never refuses an effort or a suffix itself (it falls back), so a wrong one in a setting would
        silently run at another effort; a model mv2 doesn't know passes, marked unverified."""
        for name, args, expected in [
            ('an effort the model lacks', ('claude-old', 'xhigh'), (False, 'claude-old does not take effort xhigh')),
            ('a model that takes none', ('claude-plain', 'low'), (False, 'claude-plain does not take an effort')),
            ('an effort it takes', ('claude-old', 'max'), (True, None)),
            ('[1m] where the model takes it', ('claude-old[1m]', None), (True, None)),
            ('[1m] where it does not', ('sonnet[1m]', None), (False, 'claude-new does not take the [1m] suffix')),
        ]:
            with self.subTest(name):
                found = m.check(*args, {})
                self.assertEqual((found.ok, found.reason), expected)
                self.assertEqual(found.verified, found.ok)
        self.assertEqual(m.check('claude-old[1m]', None, {}).model, 'claude-old[1m]')
        unknown = m.check('claude-next', 'high', {})
        self.assertEqual((unknown.ok, unknown.verified, unknown.model, unknown.effort), (True, False, 'claude-next', 'high'))
        self.assertIn("isn't in mv2's table of Claude Code 9.9.9's models", unknown.reason)

    def test_the_generator_takes_only_what_the_catalog_and_claude_code_say(self):
        """Its two sources are Anthropic's and may change shape in any release; a wrong or partial table written quietly
        would refuse or pass the wrong models or efforts until someone noticed."""
        gen = generator()
        old = {'schema': 1, 'claude_code': '1.0.0', 'models': [
            {**model('claude-a', ['low'], 'low', long=1000000, default=False), 'efforts_on': {'gateway': ['max']}, 'provider_ids': {'first_party': 'claude-a-1', 'bedrock': 'us.a', 'gateway': 'a'}},
            {**model('claude-b', default=True), 'efforts_on': {'bedrock': ['high']}, 'provider_ids': {'first_party': 'claude-b', 'bedrock': 'us.b'}},
            model('claude-gone', ['low'], 'low')],
            'aliases': {'sonnet': {'default': 'claude-b', 'per_provider': {'gateway': 'claude-a', 'bedrock': 'claude-b'}}}}

        def entry(ident, **changes):
            return {'id': ident, 'name': ident.title(), 'runtime': {'family': 'sonnet', 'max_input_tokens': 200000, 'max_output_tokens': 9},
                    'offered_on': ['vertex', 'bedrock'], 'min_claude_code_version': '2.0.0', **changes}

        def build(change=lambda catalog, replies: None, table=old):
            cc = {'model_selector_state': [{'model': 'claude-a-1'}],
                  'model_selector_config': [{'models': [entry('claude-a-1'), entry('claude-next', min_claude_code_version='2.0.10')]}]}
            # What Claude makes of each name: the model it runs, its efforts, its default, and whether it knows the name.
            replies = {('first_party', 'claude-a-1'): ('claude-a-1', ['low', 'high'], 'high', True), ('bedrock', 'us.a'): ('us.a', [], None, True),
                       ('first_party', 'claude-b'): ('claude-b', ['low'], 'low', False),    # shown as typed, with efforts of its own
                       ('bedrock', 'us.b'): ('us.b', ['low', 'max'], 'low', False),         # shown as typed, like a made-up name
                       ('first_party', 'claude-gone'): ('claude-a-1', ['high'], 'high', True),  # runs another model
                       ('first_party', 'sonnet'): ('claude-a-1', [], None, True), ('bedrock', 'sonnet'): ('us.a[1m]', [], None, True)}
            catalog = {'schema_version': 1, 'surfaces': {'cc': cc}}
            change(catalog, replies)

            def ask(key, name):
                runs, efforts, effort, known = replies.get((key, name), ('us.a' if name == 'sonnet' else name, ['low', 'max'], 'low', False))
                return {'models': [{'value': name, 'resolvedModel': runs, 'displayName': 'Known' if known else name, 'supportedEffortLevels': efforts}],
                        'model': runs, 'effort': effort, 'provider': replies.get('provider') or key.title().replace('_', '')}
            return gen.updated(table, catalog, '2.0.9', ask)

        with patch.object(gen, 'ASKED', dict.fromkeys(('first_party', 'bedrock'), {})):
            table, unsure = build()
            first, second, gone = table['models']
            self.assertEqual(tuple(first[key] for key in ('name', 'efforts', 'efforts_on', 'default_effort', 'default', 'picker', 'max_output_tokens')),
                             ('Claude-A-1', ['low', 'high'], {'gateway': ['max'], 'bedrock': []}, 'high', True, ['bedrock', 'vertex'], 9))  # named by its dated ID
            self.assertEqual((first['context_window'], first['long_context_window'], first['provider_ids']), (200000, 1000000, old['models'][0]['provider_ids']))
            # An ID Claude doesn't know, or runs as another model, is named. It keeps what the table had, unless Claude
            # answers for it otherwise than for a made-up name: some of its effort rules go by the name.
            self.assertEqual((second['efforts'], second['efforts_on'], second['picker'], second['default']), (['low'], {'bedrock': ['high']}, [], False))
            self.assertEqual((gone['efforts'], gone['default_effort']), (['low'], 'low'))
            self.assertEqual(unsure, ['claude-b on first_party', 'us.b on bedrock', 'claude-gone on first_party (it runs claude-a-1)'])
            self.assertEqual(table['aliases'], {'sonnet': {'default': 'claude-a', 'per_provider': {'gateway': 'claude-a', 'bedrock': 'claude-a'}}})
            self.assertEqual((table['claude_code'], build(table=table)[0]), ('2.0.9', table))  # run again, it changes nothing

            def of(catalog):
                return catalog['surfaces']['cc']['model_selector_config'][0]['models'][0]
            for name, change in {
                'a new schema': lambda c, r: c.update(schema_version=2),
                'no Claude Code surface': lambda c, r: c.update(surfaces={'chat': {}}),
                'a model without an id': lambda c, r: of(c).pop('id'),
                'a model without its limits': lambda c, r: of(c)['runtime'].pop('max_output_tokens'),
                'another context size': lambda c, r: of(c)['runtime'].update(max_input_tokens=300000),
                'an unknown provider': lambda c, r: of(c).update(offered_on=['moon']),
                'a model the table lacks': lambda c, r: of(c).update(id='claude-c'),
                'a default model it lacks': lambda c, r: c['surfaces']['cc'].update(model_selector_state=[{'model': 'claude-z'}]),
                'an alias for a model it lacks': lambda c, r: r.update({('bedrock', 'sonnet'): ('us.z', [], None, True)}),
                'an unknown effort': lambda c, r: r.update({('bedrock', 'us.a'): ('us.a', ['extreme'], None, True)}),
                'a default effort the model lacks': lambda c, r: r.update({('first_party', 'claude-a-1'): ('claude-a-1', ['low'], 'max', True)}),
                'an answer for another provider': lambda c, r: r.update(provider='vertex'),
                'no answer': lambda c, r: r.update({('bedrock', 'us.a'): (None, [], None, True)}),
            }.items():
                with self.subTest(name), self.assertRaises(SystemExit):
                    build(change)

    def test_the_table_is_from_the_tested_claude_code(self):
        """A version check that bumps the tested version but forgets to regenerate the table would go unnoticed."""
        defaults = json.loads((ROOT / 'src/multiverse/harnesses/claude/defaults.json').read_text())
        shipped = json.loads((ROOT / 'src/multiverse/harnesses/claude/models.json').read_text())
        self.assertEqual(shipped['claude_code'], defaults['checked_cli_version'])
