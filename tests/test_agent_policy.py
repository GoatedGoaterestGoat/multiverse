"""Persist agent labels and retirement policy across conversations and message deferrals."""
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from multiverse import harnesses
from multiverse.harnesses.types import Capability, NativeResult, TurnStarted
from multiverse.plugins import access
from multiverse.runtime import agent_identity, agent_policy, lifecycle, native, turn_events
from multiverse.store import lock, read, uid, write
from multiverse.tools import inspect, remove, rename, report, retire, send, unretire
from multiverse.universe import agents, mailbox, templates
from test_multiverse import BaseTest, TerminalBase, until


class AgentPolicyTest(BaseTest):
    def agent(self, name, root=None):
        root = self.root if root is None else root
        folder = root / 'state/agents' / uid()
        write(folder / 'properties.json', {'id': folder.name, 'name': name, 'harness': 'codex',
              'universe_id': read(root / 'universe.json')['id'], 'workspace': str(self.work)})
        write(folder / 'runtime.json', {})
        return folder

    def sending_as(self, directory, name):
        return patch.object(agent_identity, 'sender_actor', return_value=agent_identity.AgentActor(
            directory.parents[2], directory, directory.name, name))

    def test_rename_keeps_identity_and_only_hints_at_old_names(self):
        """A former name cannot route a message or reserve the name of a different agent."""
        first, other = self.agent('first'), self.agent('other')
        with self.assertRaisesRegex(ValueError, 'already has an agent'):
            rename.run(self.root, agent='first', name='other')
        with self.assertRaisesRegex(ValueError, 'choose a name instead of a UUID'):
            rename.run(self.root, agent='first', name=uid())
        report = rename.run(self.root, agent='first', name='renamed')
        self.assertEqual((report['id'], report['previous'], report['name']), (first.name, 'first', 'renamed'))
        self.assertEqual(agents.directory(self.root, 'renamed'), first)
        with self.assertRaisesRegex(ValueError, r'No agent named first here\. It was renamed to renamed\.'):
            send.run(self.root, agent='first', text='hello', delivery='inbox-only')
        self.assertFalse((first / 'inbox.jsonl').exists())
        self.assertEqual([row['name'] for row in lifecycle.listing(self.root, only=first.name)[0]['renamed_from']],
                         ['first'])
        self.assertEqual(rename.run(self.root, agent=other.name, name='first')['id'], other.name)
        self.assertEqual(agents.directory(self.root, 'first'), other)

    def test_rename_explains_when_a_custom_harness_has_no_session_naming(self):
        """A saved mv2 rename cannot promise a native title for a custom command."""
        folder = self.agent('worker')
        write(folder / 'properties.json', {**read(folder / 'properties.json'), 'harness': 'custom'})
        write(self.root / 'harnesses/custom/harness.json',
              {'schema': 1, 'session': 'assigned', 'spawn': ['/bin/true'], 'resume': ['/bin/true']})
        result = rename.run(self.root, agent=folder.name, name='renamed')
        self.assertEqual(result['session_name'], 'unavailable')
        self.assertIn('This harness has no session naming.', rename.describe(result))
        self.assertEqual(read(folder / 'properties.json')['name'], 'renamed')

    def test_same_name_rename_leaves_a_pending_note_and_native_title_alone(self):
        """Repeating a rename must have no native or note-delivery side effects."""
        folder = self.agent('first')
        rename.run(self.root, agent=folder.name, name='current')
        before = (folder / 'properties.json').read_bytes()
        self.assertIn('policy_notes', read(folder / 'properties.json'))
        with patch.object(agent_policy, '_rename_native') as native_rename, \
                patch.object(agent_policy, 'deliver_notes') as deliver, patch.object(agent_policy, '_event') as event:
            result = rename.run(self.root, agent=folder.name, name='current')
        native_rename.assert_not_called()
        deliver.assert_not_called()
        event.assert_not_called()
        self.assertEqual(result['session_name'], 'unchanged')
        self.assertEqual(rename.describe(result), 'current already has that name.')
        self.assertEqual((folder / 'properties.json').read_bytes(), before)

    def test_retirement_overrides_reports_and_still_allows_person_and_successor(self):
        """Only the successor exception applies between agents, even under force or in a plugin command."""
        first, next_agent, other = (self.agent(name) for name in ('first', 'next-agent', 'other'))
        with patch.object(agent_identity, 'runs_in_agent', return_value=True):
            for call in (lambda: retire.run(self.root, agent='first'),
                         lambda: rename.run(self.root, agent='first', name='renamed'),
                         lambda: unretire.run(self.root, agent='first')):
                with self.assertRaisesRegex(ValueError, 'An agent cannot'):
                    call()
        with self.assertRaisesRegex(ValueError, 'its own successor'):
            retire.run(self.root, agent='first', successor='first')
        retire.run(self.root, agent='next-agent', successor='first')
        with self.assertRaisesRegex(ValueError, 'is retired.*active successor'):
            retire.run(self.root, agent='first', successor='next-agent')
        unretire.run(self.root, agent='next-agent')
        retire.run(self.root, agent='first', successor='next-agent')
        self.assertIn('Reported working. Listings show first as retired.',
                      report.cli_run(self.root, agent=first.name, phase='working', summary='still saved'))
        agents.report(self.root, other.name, 'blocked', blocked_on={
            'kind': 'agent', 'id': first.name, 'name': 'first', 'universe': str(self.root)})
        rows = {row['id']: row for row in lifecycle.listing(self.root)}
        self.assertEqual(rows[first.name]['phase'], 'retired')
        self.assertEqual(rows[other.name]['blocked_on']['retired'], True)
        self.assertEqual(rows[next_agent.name]['succeeds'], [{'id': first.name, 'name': 'first'}])
        self.assertEqual(read(first / 'properties.json')['phase'], 'working')
        write(first / 'runtime.json', {'state': 'dormant'})
        damaged = lifecycle.listing(self.root, only=first.name)[0]
        self.assertTrue(damaged.get('damaged'))
        self.assertEqual(damaged['phase'], 'retired')
        write(first / 'runtime.json', {})
        reason = "first is retired. first's work has been handed over to next-agent."
        with self.sending_as(other, 'other'), patch.object(agent_identity, 'runs_in_agent', return_value=True):
            for mode in ('steer', 'follow-up', 'inbox-only'):
                result = send.run(self.root, agent='first', text='blocked', delivery=mode, force=True)
                self.assertEqual((result['ok'], result['saved'], result['reason']), (False, False, reason))
            result = send.run(self.root, agent='first', text='plugin cannot bypass', delivery='inbox-only',
                              sender={'plugin': 'helper'}, as_user=True)
            self.assertEqual((result['saved'], result['reason']), (False, reason))
        with self.sending_as(first, 'first'), patch.object(agent_identity, 'runs_in_agent', return_value=True):
            self.assertEqual(send.run(self.root, agent='other', text='blocked', delivery='inbox-only')['reason'], reason)
            self.assertTrue(send.run(self.root, agent='next-agent', text='handoff', delivery='inbox-only')['saved'])
        with self.sending_as(next_agent, 'next-agent'), patch.object(agent_identity, 'runs_in_agent', return_value=True):
            self.assertTrue(send.run(self.root, agent='first', text='question', delivery='inbox-only')['saved'])
        for sender in (None, {'plugin': 'helper'}):
            self.assertTrue(send.run(self.root, agent='first', text='person or plugin', delivery='inbox-only',
                                     sender=sender)['saved'])
        self.assertFalse((other / 'inbox.jsonl').exists())
        self.assertEqual(unretire.run(self.root, agent='first')['successor']['id'], next_agent.name)
        self.assertEqual(lifecycle.listing(self.root, only=first.name)[0]['phase'], 'working')

    def test_deferred_message_is_refused_after_retirement_across_subverses(self):
        """A retry must recheck the saved sender, keep the unread copy and avoid waking a retired counterpart."""
        child = templates.create(self.root / 'subverses' / 'child', 'child', workdir=self.work)
        source, target = self.agent('source', child), self.agent('target')
        actor = agent_identity.AgentActor(child, source, source.name, 'source')
        message = mailbox.append_message(target, 'waiting', actor.sender(), 'steer')
        retire.run(child, agent='source')
        with patch.object(lifecycle, 'start', side_effect=AssertionError('Retirement refusal cannot wake')):
            result = native.send_or_wake(self.root, target.name, message['id'], retry=True)
        self.assertEqual(result['reason'], 'source is retired.')
        unread = mailbox.inbox(target, peek=True)['messages']
        self.assertEqual([(item['id'], item['text']) for item in unread], [(message['id'], 'waiting')])

    def test_policy_notes_use_only_the_latest_change_and_exact_launch(self):
        """A busy lock must not strand saved notes when the exact launch becomes ready."""
        first = self.agent('first')
        rename.run(self.root, agent=first.name, name='earlier')
        rename.run(self.root, agent=first.name, name='current')
        retire.run(self.root, agent=first.name)
        unretire.run(self.root, agent=first.name)
        session = SimpleNamespace(launch_id=uid())
        facts = {'launch_id': session.launch_id, 'state': 'running', 'pid': 1,
                 'startup_checked': True, 'attachment': {'readiness': 'process'}}
        write(first / 'runtime.json', facts)
        write(first / 'launches' / session.launch_id / 'request.json', {})
        executor = Mock(facts=facts)
        adapter = Mock()
        adapter.capabilities.side_effect = lambda _, probe: {
            'send_follow_up': Capability('supported' if probe is executor else 'unavailable')}
        with patch.object(native, 'context', return_value=(first, adapter, session, executor)), \
                patch.object(lifecycle, 'observe', return_value={'live': 'alive'}), \
                patch.object(native, 'submit_input', return_value=NativeResult('ok')) as submit:
            agent_policy.deliver_notes(self.root, first, uid())
            submit.assert_not_called()
            saved = read(first / 'properties.json')
            for busy in ('.launch.lock', '.delivery.lock'):
                with self.subTest(busy=busy), ExitStack() as occupied:
                    write(first / 'properties.json', saved)
                    submit.reset_mock()
                    occupied.enter_context(lock(first / busy))

                    def release(_):
                        occupied.close()
                        with lock(first / '.launch.lock', blocking=False):
                            pass  # The callback must release any launch lock before waiting.

                    with patch('time.sleep', side_effect=release) as retry:
                        lifecycle.note_ready(self.root, first, session.launch_id)
                    retry.assert_called_once()
                    self.assertNotIn('policy_notes', read(first / 'properties.json'))
                    lifecycle.note_ready(self.root, first, session.launch_id)
                    self.assertEqual([(c.args[3].delivery, c.args[3].framed) for c in submit.call_args_list],
                                     [('follow-up', 'You are now named current.'),
                                      ('follow-up', 'You are no longer retired.')])

    def test_a_persisted_ready_handoff_can_finish_once_after_interruption(self):
        """The two-record handoff may be interrupted after verified readiness and before retirement."""
        first, child = self.agent('first'), self.agent('child')
        launch = uid()
        first_file, child_file = first / 'properties.json', child / 'properties.json'
        write(first_file, {**read(first_file), 'handoff_pending': {'id': child.name, 'launch': launch}})
        link = {'id': first.name, 'launch': launch}
        write(child_file, {**read(child_file), 'handoff_from': link})
        with patch.object(agents, '_event') as event:
            agent_policy.repair_handoff(self.root, first)
            self.assertFalse(agents.retired(read(first_file)))
            self.assertIn('handoff_pending', read(first_file))
            event.assert_not_called()
            write(child_file, {**read(child_file), 'handoff_from': {**link, 'ready': True}})
            agent_policy.repair_handoff(self.root, first)
            agent_policy.repair_handoff(self.root, first)
        self.assertEqual(read(first_file)['successor'], {'id': child.name, 'name': 'child'})
        self.assertTrue(agents.retired(read(first_file)))
        self.assertEqual([call.args[1] for call in event.call_args_list], ['agent.retired'])


class AgentPolicyTerminalTest(TerminalBase):
    def register(self, harness, command):
        write(self.root / 'harnesses' / harness / 'harness.json',
              {'schema': 1, 'session': 'assigned', 'spawn': command, 'resume': command})

    def test_rename_updates_the_owned_window_and_exact_native_session(self):
        """A native title update must use this agent's binding and leave its tmux session identifier alone."""
        self.register('recorder', ['/bin/sleep', '60'])
        launched = lifecycle.start(self.root, 'original', harness='recorder', socket_path=self.socket, wait=True)
        directory = agents.directory(self.root, launched['id'])
        adapter = harnesses.load(self.root, 'recorder')

        def verify_proof(session, title, executor):
            stale = replace(session, launch_id=uid())
            with self.assertRaisesRegex(ValueError, 'No matching live session rename'):
                executor.command_proof(stale, command='rename', args=title)
            with self.assertRaisesRegex(ValueError, 'No matching live session rename'):
                executor.command_proof(session, command='rename', args='another-name')
            with access.within('observe', 'a transcript reader'), self.assertRaisesRegex(access.Denied, 'needs act'):
                executor.command_proof(session, command='rename', args=title)
            wire = executor.command_proof(session, command='rename', args=title)
            edge = TurnStarted(turn='command', kind='command', ref=None, source='person', attempt=wire)
            self.assertEqual(turn_events.attribution(directory, session, 0, (edge,), deadline=0),
                             {0: turn_events.Attribution()})
            self.assertEqual(turn_events.attribution(directory, stale, 0, (edge,), deadline=0), {})
            self.assertFalse((directory / 'slash' / 'pending.json').exists())
            return NativeResult('ok')

        with patch.object(harnesses, 'load', return_value=adapter), \
                patch.object(adapter, 'rename_session', side_effect=verify_proof, create=True) as rename_session:
            result = rename.run(self.root, agent=launched['id'], name='renamed')
        self.assertEqual(result['session_name'], 'renamed')
        session, title, _ = rename_session.call_args.args
        self.assertEqual((session.agent_id, session.launch_id, title),
                         (launched['id'], launched['runtime']['launch_id'], 'renamed'))
        tmux = launched['runtime']['tmux']
        self.assertEqual(self.backend.run('display-message', '-p', '-t', tmux['pane'], '#{window_name}').strip(),
                         'renamed')
        self.assertEqual(agents.runtime(agents.directory(self.root, launched['id']))['tmux'], tmux)

        for state, outcome, words in (
            ('native_queued', 'queued', 'The harness session takes the new name when its current turn ends.'),
            ('unknown', 'unconfirmed', "mv2 couldn't confirm the harness session's new name. "
                                       "It will use the saved name by its next resume."),
        ):
            with self.subTest(state=state), patch.object(harnesses, 'load', return_value=adapter), \
                    patch.object(adapter, 'rename_session', return_value=NativeResult(state, 'Waiting'), create=True):
                result = rename.run(self.root, agent=launched['id'], name=outcome)
                self.assertEqual(result['session_name'], outcome)
                self.assertEqual(agents.directory(self.root, outcome).name, launched['id'])
                self.assertIn(words, rename.describe(result).splitlines())

    def test_retirement_after_wake_preparation_fences_the_child(self):
        """Only a known retired sender can block a saved wake before the child receives it."""
        marker, release = self.work / 'wrote-task', self.work / 'release-runner'
        self.register('recorder', ['/bin/sh', '-c', 'printf "%s" "$1" > "$2"; exec /bin/sleep 60',
                                   'sh', '{task}', str(marker)])
        original = lifecycle.start(self.root, 'recipient', harness='recorder', socket_path=self.socket, wait=True)
        source = lifecycle.start(self.root, 'sender', harness='recorder', socket_path=self.socket, wait=True)
        directory = agents.directory(self.root, original['id'])
        lifecycle.kill(self.root, original['id'])
        marker.unlink(missing_ok=True)
        sender = {'agent_id': source['id'], 'name': 'sender', 'universe': str(self.root)}
        sender['agent_origin'] = dict(sender)
        message = mailbox.append_message(directory, 'wake input', sender, 'steer')
        later = mailbox.append_message(directory, 'wake after removal', sender, 'steer')
        adapter = harnesses.load(self.root, 'recorder')
        adapter.resume_prompt_args = ()
        create = lifecycle.Tmux.create

        def waiting(backend, name, workdir, argv):
            return create(backend, name, workdir, [
                '/bin/sh', '-c', 'while [ ! -e "$1" ]; do sleep .05; done; shift; exec "$@"',
                'wait-for-release', str(release), *argv,
            ])

        self.addCleanup(release.touch, exist_ok=True)
        with patch.object(harnesses, 'load', return_value=adapter), patch.object(lifecycle.Tmux, 'create', waiting):
            lifecycle.start(self.root, resume=original['id'], resume_message_id=message['id'], socket_path=self.socket)
        self.assertEqual(mailbox.message_record(directory, message['id'])[1]['submission_state'], 'submitting')
        retire.run(self.root, agent='sender')
        release.touch()
        until(lambda: mailbox.message_record(directory, message['id'])[1]['submission_state'] == 'failed')
        tracked = mailbox.message_record(directory, message['id'])[1]
        self.assertIn('sender is retired.', tracked['attempts'][-1]['reason'])
        self.assertEqual([item['text'] for item in mailbox.inbox(directory, peek=True)['messages']], ['wake input'])
        self.assertFalse(marker.exists())
        facts = agents.runtime(directory)
        self.assertIn(facts['state'], ('stopped', 'dormant'))
        viewed = inspect.cli_run(self.root, agent=original['id'], json=True)
        self.assertIsNone(viewed['error'])
        self.assertIn('sender is retired.', viewed['notices'])
        until(lambda: (agents.runtime(directory).get('wrapper_cleanup') or {}).get('state') == 'done')
        lifecycle.kill(self.root, source['id'])
        remove.run(self.root, target=source['id'])
        with patch.object(harnesses, 'load', return_value=adapter):
            result = lifecycle.start(self.root, resume=original['id'], resume_message_id=later['id'],
                                     socket_path=self.socket, wait=True)
        self.assertTrue(result['ready'], result)
        self.assertIn('wake after removal', marker.read_text())

    def test_successor_start_retires_the_caller_only_on_readiness(self):
        """A failed successor leaves the predecessor active. A verified start commits the link without a subscriber."""
        self.register('recorder', ['/bin/sleep', '60'])
        self.register('fails', ['/usr/bin/false'])
        parent = lifecycle.start(self.root, 'first', harness='recorder', socket_path=self.socket, wait=True)
        directory = agents.directory(self.root, parent['id'])
        actor = agent_identity.AgentActor(self.root, directory, parent['id'], 'first')
        with self.assertRaisesRegex(ValueError, 'Only an agent'):
            lifecycle.start(self.root, 'external', harness='recorder', socket_path=self.socket, successor=True)
        child_root = templates.create(self.root / 'subverses' / 'child', 'child', workdir=self.work)
        collect = agent_policy.handoff_result

        def check_runner_cleanup(root, child, launch, predecessor, result):
            if not result['ready']:
                pane = result['runtime']['tmux']['pane']
                until(lambda: self.backend.snapshot()[0].get(pane, {}).get('pane_dead', '1') == '1')
                # The runner must settle the handoff even before the waiting caller can do it.
                self.assertNotIn('handoff_pending', read(directory / 'properties.json'))
                self.assertNotIn('handoff_from', read(child / 'properties.json'))
            return collect(root, child, launch, predecessor, result)

        with patch.object(agent_identity, 'sender_actor', return_value=actor), \
                patch.object(agent_policy, 'handoff_result', side_effect=check_runner_cleanup):
            with self.assertRaisesRegex(ValueError, 'calling agent.s universe'):
                lifecycle.start(child_root, 'external', harness='recorder', socket_path=self.socket, successor=True)
            for harness, ready in (('fails', False), ('recorder', True)):
                with self.subTest(harness=harness):
                    result = lifecycle.start(self.root, 'successor-' + harness, harness=harness,
                                             socket_path=self.socket, successor=True)
                    self.assertIs(result['ready'], ready)
                    saved = read(directory / 'properties.json')
                    self.assertEqual(agents.retired(saved), ready)
                    self.assertNotIn('handoff_pending', saved)
                    self.assertEqual((saved.get('successor') or {}).get('id'), result['id'] if ready else None)
                    if ready:
                        self.assertIn('Retired first after its successor started.', result['notices'])
