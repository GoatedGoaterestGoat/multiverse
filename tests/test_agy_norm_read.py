"""Read synthetic Antigravity histories through the real in-memory trajectory format."""
from contextlib import closing
import json
import sqlite3
import unittest
from dataclasses import replace
from unittest.mock import patch

from isolation import isolate

from multiverse.harnesses.agy import db, norm_formats as fmt, norm_read as read, proto
from multiverse.normalized_transcript import core as nt
from multiverse.normalized_transcript.codec import transcript_from_data, transcript_to_data
from multiverse.normalized_transcript import tools


ID = '1e509e21-4a04-4f51-af1d-2ec7a7cd9aa1'
META = db.TrajectoryMeta(ID, ID, trajectory_type=4)
BRAIN = f'brain/{ID}'
SOURCE = proto.CortexStepSource
STEP = proto.CortexStepType
STATUS = proto.CortexStepStatus


def call(name, args, id='call'):
    return proto.ChatToolCall.build(id=id, name=name, arguments_json=json.dumps(args))


def step(idx, kind, body, *, status=STATUS.DONE, metadata=None, error=None, **fields):
    meta = {'created_at': {'seconds': 100 + idx}, **(metadata or {})}
    return db.StepRow.from_step(idx, proto.CortexStep.build(
        type=kind, status=status, metadata=meta, error={'short_error': error} if error is not None else None,
        **{body[0]: body[1]}, **fields,
    ))


def prompt(idx, text, source=SOURCE.USER_EXPLICIT, **fields):
    return step(idx, STEP.USER_INPUT, ('user_input', {'user_response': text, **fields}), metadata={'source': source})


def planner(idx, *calls, response=None, metadata=None, status=STATUS.DONE, **fields):
    return step(idx, STEP.PLANNER_RESPONSE, ('planner_response', {
        'response': response, 'tool_calls': calls, **fields,
    }), metadata=metadata, status=status)


def result(idx, native, text, *, status=STATUS.DONE, error=None, modified=None, **fields):
    task = fields.pop('task_details', None)
    return step(idx, STEP.GENERIC, ('generic', {'result': {'result': text, **fields}}),
                status=status, error=error, metadata={'tool_call': native, 'modified_tool_call': modified},
                task_details=task)


def system(idx, message, event='', title=None, **fields):
    return step(idx, STEP.SYSTEM_MESSAGE, ('system_message', {
        'message': message, 'event_type': event, 'render_info': {'title': title} if title else None, **fields,
    }))


def read_rows(*rows, **options):
    return read.read_normalized_bytes(db.write_database(META, rows), **options)


def entries(page):
    return tuple(entry for turn in page.transcript.turns for entry in turn.entries)


def body_pair(name, args, text, *, media_files=None, mcp_servers=(), **fields):
    native = call(name, args)
    page = read_rows(prompt(0, 'input'), planner(1, native), result(2, native, text, **fields),
                     media_files=media_files, mcp_servers=mcp_servers)
    return tuple(entry.body for entry in entries(page) if entry.kind in ('tool_call', 'tool_result'))


def body_text(body):
    return ''.join(item.text for item in body.content if isinstance(item, nt.TextPart))


class ToolTests(unittest.TestCase):
    def test_a_failed_question_has_no_answers(self):
        """An error can read like an answer, and would then count as what the user said. Antigravity stores its own timeout as
        an error too, and only that text is taken from one."""
        args = {'questions': [{'question': 'Colour?', 'options': ['Red'], 'is_multi_select': False}]}
        for error, outcome in (('A1: Red', 'error'), ('The user asked for more questions before you proceed.', 'error'),
                               (f'A1: Red\n\n{fmt.ASK_TIMEOUT}', 'error'), (fmt.ASK_TIMEOUT, 'timeout')):
            with self.subTest(error=error):
                _, found = body_pair('ask_question', args, '', status=STATUS.ERROR, error=error)
                self.assertEqual((found.detail.outcome, found.detail.answers), (outcome, ()))
                self.assertEqual(body_text(found), error if outcome == 'error' else '')

    def test_shell_specializations_are_exact(self):
        """Only native foreground sleep and the exact UTC command may become pause and current_time."""
        for cmd, output, name in (
            ('sleep 2.5', fmt.build_shell(fmt.Shell('completed', exit_code=0)), 'pause'),
            ('sleep 2.5', fmt.build_background(fmt.Background('task')), 'shell'),
            ('sleep 2.5 && echo awake', fmt.build_shell(fmt.Shell('completed', 'awake\n', 0)), 'shell'),
            ('git worktree add scratch', fmt.build_shell(fmt.Shell('completed', exit_code=0)), 'shell'),
            (fmt.CURRENT_TIME_COMMAND, fmt.build_shell(fmt.Shell('completed', '2026-12-12 03:04:05 UTC\n', 0)),
             'current_time'),
            (fmt.CURRENT_TIME_COMMAND + ' && echo done', fmt.build_shell(fmt.Shell('completed', exit_code=0)), 'shell'),
        ):
            with self.subTest(command=cmd, tool=name):
                found, reply = body_pair('run_command', {'CommandLine': cmd, 'WaitMsBeforeAsync': 1000,
                                                        'NotificationTimeoutSeconds': 12, 'IsDaemon': False}, output)
                self.assertEqual((found.tool, reply.tool), (name, name))
                if name == 'shell':
                    self.assertEqual(found.arguments.command, cmd)
                    self.assertTrue(found.arguments.tty)
                    self.assertEqual(found.arguments.notification_timeout_s, 12)
                elif name == 'pause':
                    self.assertEqual(found.arguments.duration_ms, 2500)
                    self.assertEqual(reply.detail.outcome, 'completed')
                else:
                    self.assertEqual(reply.detail.time, '2026-12-12 03:04:05 UTC')
        _, cut = body_pair('run_command', {'CommandLine': 'sleep 2'}, fmt.build_shell(fmt.Shell('killed', 'partial')),
                           status=STATUS.INTERRUPTED)
        self.assertEqual(cut.detail.outcome, 'interrupted')
        canceled_call, canceled = body_pair('run_command', {'CommandLine': 'sleep 2'},
                                            fmt.build_shell(fmt.Shell('killed', 'partial')), status=STATUS.CANCELED)
        self.assertEqual((canceled_call.tool, canceled.tool), ('pause', 'pause'))
        self.assertEqual((canceled_call.arguments.duration_ms, canceled.detail, canceled.interruption.kind),
                         (2000, None, 'cancelled'))
        self.assertEqual(body_text(canceled), 'partial')
        user_cut_call, user_cut = body_pair('run_command', {'CommandLine': 'sleep 2'}, 'partial',
                                            status=STATUS.CANCELED, error='Command canceled by user')
        self.assertEqual((user_cut_call.tool, user_cut.tool, user_cut.interruption.kind), ('pause', 'pause', 'cancelled'))
        self.assertEqual((user_cut_call.arguments.duration_ms, user_cut.detail), (2000, None))
        background_call, background_result = body_pair(
            'run_command', {'CommandLine': 'sleep 2'}, fmt.build_shell(fmt.Shell('completed', exit_code=0)),
            task_details={'id': 'background-task'},
        )
        self.assertEqual((background_call.tool, background_result.tool), ('shell', 'shell'))
        self.assertEqual(body_text(cut), 'partial')

    def test_shell_preserves_exit_despite_native_error_status(self):
        """A stored exit code proves the command ran even when its native row is marked as an error."""
        args = {'CommandLine': 'exit 7', 'BypassSandbox': True}
        output = fmt.build_shell(fmt.Shell('completed', 'fixture output', 7))
        for status in (STATUS.DONE, STATUS.ERROR):
            with self.subTest(status=status):
                found, reply = body_pair('run_command', args, output, status=status, error='exit status 7')
                self.assertEqual(found.arguments.sandbox_mode, 'require_escalated')
                self.assertEqual((reply.detail.state, reply.detail.exit_code), ('completed', 7))
                self.assertEqual(body_text(reply), 'fixture output')
        _, reply = body_pair('run_command', args, fmt.build_shell(fmt.Shell('failed', error='could not start')))
        self.assertEqual((reply.detail.state, reply.detail.exit_code), ('error', None))

    def test_task_management_uses_prior_schedule_identity(self):
        """A schedule's kill and a regular task's kill have identical native wording."""
        scheduled = fmt.task_id(ID, 2)
        first = call('schedule', {'Prompt': 'check', 'DurationSeconds': 30, 'TimerCondition': 'done',
                                  'IsDaemon': True}, 'timer')
        cancel = call('manage_task', {'Action': 'kill', 'TaskId': scheduled}, 'cancel')
        listing = call('manage_task', {'Action': 'list', 'Kind': 'schedules'}, 'list')
        page = read_rows(
            prompt(0, 'input'), planner(1, first, cancel, listing),
            result(2, first, fmt.build_background(fmt.Background(scheduled)), status=STATUS.RUNNING,
                   task_details={'id': scheduled}),
            result(3, cancel, fmt.build_task_kill(fmt.TaskKill(scheduled, 'DONE'))),
            result(4, listing, fmt.build_task_list((fmt.cron_row('cron-id', '*/5 * * * *', 'review'),))),
        )
        pairs = [entry.body for entry in entries(page) if entry.kind in ('tool_call', 'tool_result')]
        self.assertEqual([body.tool for body in pairs],
                         ['schedule_prompt', 'cancel_schedule', 'list_schedules',
                          'schedule_prompt', 'cancel_schedule', 'list_schedules'])
        self.assertEqual(pairs[0].arguments.delay_seconds, 30)
        self.assertEqual(pairs[0].arguments.end_early_on, 'done')
        self.assertTrue(pairs[0].arguments.outlive_task)
        self.assertEqual(pairs[4].detail.outcome, 'not_running')
        self.assertEqual(pairs[5].detail.schedules[0].cron, '*/5 * * * *')
        legacy = read_rows(
            prompt(0, 'input'), planner(1, first, cancel),
            result(2, first, fmt.build_background(fmt.Background(scheduled))),
            result(3, cancel, '', status=STATUS.ERROR,
                   error=f'cannot kill task "{scheduled}": task is not running (status: DONE)'),
        )
        old_cancel = entries(legacy)[-1].body
        self.assertEqual((old_cancel.tool, old_cancel.detail.outcome, old_cancel.content),
                         ('cancel_schedule', 'not_running', ()))
        for state, expected in ((None, 'ok'), ('DONE', 'not_running')):
            with self.subTest(state=state):
                _, reply = body_pair('manage_task', {'Action': 'kill', 'TaskId': 'shell-task'},
                                     fmt.build_task_kill(fmt.TaskKill('shell-task', state)))
                self.assertEqual((reply.tool, reply.detail.outcome), ('task_control', expected))
        _, old_kill = body_pair('manage_task', {'Action': 'kill', 'TaskId': 'shell-task'}, '', status=STATUS.ERROR,
                                error='cannot kill task "shell-task": task is not running (status: DONE)')
        self.assertEqual((old_kill.detail.outcome, old_kill.detail.state, old_kill.content),
                         ('not_running', 'completed', ()))
        for native_state, expected_state in (('RUNNING', 'running'), ('DONE', 'completed'),
                                             ('CANCELED', 'cancelled'), ('ERROR', 'failed')):
            with self.subTest(state=native_state):
                ping = fmt.TaskStatus('shell-task', native_state, 'file:///task.log', 'latest output')
                args, reply = body_pair('manage_task', {'Action': 'status', 'TaskId': 'shell-task'},
                                        fmt.build_task_status(ping))
                self.assertEqual((args.arguments.action, reply.detail.state, body_text(reply)),
                                 ('poll', expected_state, 'latest output'))

    def test_numbered_read_and_resumed_byte_range_keep_native_bounds(self):
        """Byte offset is in the numbered stream, and the resumed text can start inside a source line."""
        for literal, text, offset, first, resumed in (
            ('Showing lines 1-2 of 2\n1: a\n2: ', 'a\n\n', None, None, None),
            ('Showing lines 2-3 of 5\n2: b\n3: c', 'b\nc\n', None, None, None),
            ('Partial read (lines 5-12 of 90). Showing bytes 30-58 of 90 in this line range, truncated at the '
             '28-byte limit. To read the rest of this line range, call this tool again with the same StartLine and '
             'EndLine and ByteOffset=58.\nof line eight\n9: nine\n10: te',
             'of line eight\nnine\nte', 30, 8, True),
        ):
            with self.subTest(offset=offset, literal=literal[:28]):
                found, reply = body_pair('read_file', {'Path': '/project/a', 'ByteOffset': offset}, literal)
                self.assertEqual(found.arguments.byte_offset, offset)
                self.assertEqual(reply.detail.outcome, 'ok')
                self.assertEqual((body_text(reply), reply.detail.first_line, reply.detail.starts_mid_line),
                                 (text, first, resumed))

    def test_file_payload_controls_write_outcomes_and_edit_hunks(self):
        """The same Created file result is used for creates, overwrites and appends."""
        for kind, append, outcome in ((1, False, 'created'), (2, False, 'updated'), (3, True, 'appended')):
            with self.subTest(outcome=outcome):
                payload = proto.pack_file_edit(proto.FileEdit.build(kind=kind, path='/project/a',
                    artifact_metadata={'summary': 'Document', 'request_feedback': True}))
                found, reply = body_pair('write_file', {'Path': '/project/a', 'Content': 'x', 'Append': append},
                                         fmt.build_write(True), payload=payload)
                self.assertEqual(found.arguments.artifact_metadata.summary, 'Document')
                self.assertEqual(reply.detail.outcome, outcome)
                self.assertTrue(reply.detail.request_feedback)
        payload = proto.pack_file_edit(proto.FileEdit.build(kind=3, diff={
            'start_line': 3, 'end_line': 4, 'unified_diff': {'lines': [{'text': 'a', 'type': 2}, {'text': 'b', 'type': 1}]},
        }, diff_stats={'additions': 1, 'deletions': 1}))
        found, reply = body_pair('edit_file', {'Path': '/x', 'Edits': [{'Target': 'a', 'Replacement': 'b'}]},
                                 fmt.build_edit(fmt.Edited('/x', additions=1, deletions=1)), payload=payload)
        self.assertEqual(found.arguments.edits, (tools.TextEdit(old_string='a', new_string='b'),))
        self.assertEqual(reply.detail.diff_hunks,
                         (tools.DiffHunk(old_start=3, old_lines=1, new_start=3, new_lines=1, lines=('-a', '+b')),))

    def test_mapped_tools_round_trip_through_the_catalog_codec(self):
        """Native success payloads must match each catalog tool's args and detail types."""
        compiled = proto.Any.build(type_url='type.googleapis.com/exa.cortex.core.tools.DefineSubagent',
                                   value=bytes.fromhex('0a036465762a021001'))
        cases = (
            ('search_web', {'query': 'doc', 'domain': 'example.test'},
             fmt.build_search(fmt.Search('doc', 'source summary', (('Manual', 'https://example.test'),))),
             'web_search', 'ok', {}),
            ('ask_question', {'questions': [{'question': 'Where?', 'options': ['Here'], 'is_multi_select': True}]},
             'A1: Here', 'ask_question', 'answered', {}),
            ('update_steps', {'steps': [{'title': 'Build', 'status': 'done'}]},
             fmt.STEPS_UPDATED, 'update_checklist', 'ok', {}),
            ('enter_plan_mode', {'reason': 'complex'}, fmt.PLAN_ENTERED, 'plan_mode', 'entered', {}),
            ('exit_plan_mode', {'plan': 'example'}, fmt.PLAN_EXITED, 'plan_mode', 'exited', {}),
            ('invoke_subagent', {'TypeName': 'reviewer', 'Role': 'Reviewer', 'Prompt': 'check', 'Workspace': 'branch',
                                 'Fork': True, 'Count': 2},
             fmt.build_spawned((fmt.Spawned('worker-a'), fmt.Spawned('worker-b'))), 'spawn_agent', 'launched', {}),
            ('send_message', {'Recipient': '@children', 'Message': 'next'},
             fmt.build_delivery(fmt.Delivery(('A', 'B'), True)), 'send_agent_message', 'sent', {}),
            ('manage_subagents', {'Action': 'list'}, fmt.build_subagents(fmt.SubagentList(
                rows=(fmt.SubagentRow('id', role='helper', state='running'),))), 'list_agents', 'ok', {}),
            ('manage_subagents', {'Action': 'kill', 'ConversationIds': ['id']},
             fmt.build_subagents_killed(('helper',)), 'stop_agent', 'stopped', {}),
            ('define_subagent', {'Name': 'dev', 'EnableMCPTools': True}, fmt.build_defined('dev'),
             'define_agent_type', 'defined', {'payload': compiled}),
            ('memory_read', {'path': 'notes.md', 'scope': 'project'},
             fmt.build_memory_read(fmt.MemoryDocument('notes.md', content='note', etag='v1')), 'memory_read', 'ok', {}),
            ('memory_write', {'path': 'notes.md', 'mode': 'overwrite', 'expected_etag': 'v1'},
             fmt.build_memory_write(fmt.MemoryChange('notes.md', op='update', etag='v2')), 'memory_write', 'updated', {}),
            ('memory_delete', {'path': 'notes.md'}, fmt.build_memory_delete('notes.md'), 'memory_delete', 'deleted', {}),
            ('memory_search', {'query': 'x'}, fmt.build_memory_search((fmt.MemoryMatch('notes.md', snippet='x'),)),
             'memory_search', 'ok', {}),
            ('memory_search', {'list': True}, fmt.build_memory_search((fmt.MemoryMatch('notes.md'),)),
             'memory_list', 'ok', {}),
            ('generate_image', {'Prompt': 'concept', 'ImagePaths': ['/ref.png']}, fmt.build_image('render.png'),
             'generate_image', 'ok', {'media': [{'mime_type': 'image/png', 'inline_data': b'data'}]}),
            ('run_workflow', {'Script': 'pass', 'Args': {'n': 1}}, fmt.build_workflow(fmt.Workflow(output='done')),
             'run_workflow', 'completed', {}),
            ('finish', {'answer': 42}, fmt.FINISHED, 'structured_output', 'ok', {}),
        )
        for native_name, args, text, tool_name, outcome, fields in cases:
            with self.subTest(native=native_name, tool=tool_name):
                native = call(native_name, args)
                page = read_rows(prompt(0, 'input'), planner(1, native), result(2, native, text, **fields))
                found, reply = [entry.body for entry in entries(page) if entry.kind in ('tool_call', 'tool_result')]
                self.assertEqual((found.tool, reply.tool, reply.detail.outcome), (tool_name, tool_name, outcome))
                self.assertEqual(transcript_from_data(json.loads(json.dumps(transcript_to_data(page.transcript)))),
                                 page.transcript)
                if tool_name == 'define_agent_type':
                    self.assertEqual(reply.detail.compiled_config.data, compiled.to_bytes())
                elif tool_name == 'ask_question':
                    question = found.arguments.questions[0]
                    self.assertEqual((question.header, question.id, question.multi_select), ('Q1', 'q1', True))
                    self.assertEqual(reply.detail.answers[0].selected, ('Here',))
                elif tool_name == 'spawn_agent':
                    self.assertEqual((found.arguments.agent_type, found.arguments.isolation, found.arguments.fork_context),
                                     ('reviewer', 'worktree', True))
                    self.assertEqual([agent.name for agent in reply.detail.agents], ['Reviewer [1/2]', 'Reviewer [2/2]'])
                elif tool_name == 'stop_agent':
                    self.assertEqual(found.arguments.targets, ('id',))

    def test_mcp_preserves_the_tool_and_its_ordered_output(self):
        """Underscores are allowed in server names, and offloaded MCP parts must hold the attachment bytes."""
        uri = f'file:///some/home/{BRAIN}/doc.pdf'
        text = f'First\n[Resource offloaded to {uri}]\nLast'
        tool, reply = body_pair('mcp_docs_internal_find_page', {'query': 'manual'}, text,
                                media_files={f'{BRAIN}/doc.pdf': b'%PDF'}, mcp_servers=('docs', 'docs_internal'))
        self.assertEqual((tool.arguments.server, tool.arguments.tool), ('docs_internal', 'find_page'))
        self.assertEqual([part.kind for part in reply.content], ['text', 'file', 'text'])
        self.assertEqual(reply.content[1].data, b'%PDF')
        tool, reply = body_pair('call_mcp_tool', {'ServerName': 'docs', 'ToolName': 'list', 'Arguments': '{"n": 1}'}, 'ok')
        self.assertEqual((tool.arguments.arguments, tool.arguments.raw_arguments, tool.arguments.indirect),
                         ({'n': 1}, None, True))
        bad_tool, _ = body_pair('call_mcp_tool', {'ServerName': 'docs', 'ToolName': 'list', 'Arguments': '{bad'}, 'ok')
        self.assertEqual((bad_tool.arguments.arguments, bad_tool.arguments.raw_arguments), (None, '{bad'))
        list_tool, _ = body_pair('call_mcp_tool', {'ServerName': 'docs', 'ToolName': 'list', 'Arguments': '[1, 2]'}, 'ok')
        self.assertEqual((list_tool.arguments.arguments, list_tool.arguments.raw_arguments), (None, '[1, 2]'))
        _, listing = body_pair('list_resources', {'ServerName': 'docs'},
                               fmt.build_resources('docs', (fmt.Resource('docs://page', 'Page'),)))
        self.assertEqual(listing.detail.resources[0].uri, 'docs://page')
        _, resource = body_pair('read_resource', {'ServerName': 'docs', 'Uri': 'docs://page'},
            fmt.build_resource('docs', 'docs://page', (fmt.ResourceText('docs://page', 'contents', 'text/plain'),)))
        self.assertEqual((resource.content[0].uri, resource.content[0].text), ('docs://page', 'contents'))

    def test_invoke_subagent_pretty_json_and_fired_timer_duration_read_structured(self):
        """Real Antigravity 1.5.30 invoke_subagent and fired-timer schedule wordings must not fall back to raw."""
        pretty = (
            'Created the following subagent:\n'
            '{\n'
            '  "conversationId":  "sub-1",\n'
            '  "logAbsoluteUri":  "file:///logs/sub-1.jsonl",\n'
            '  "workspaceUris":  [\n'
            '    "file:///work/a"\n'
            '  ]\n'
            '}\n'
            'The subagent will send you a message when it has completed its task or requires guidance. '
            'There is no need to poll for its response.'
        )
        call_s, res_s = body_pair('invoke_subagent', {'TypeName': 'self', 'Role': 'Worker', 'Prompt': 'go'}, pretty)
        self.assertEqual((call_s.tool, res_s.tool, res_s.detail.outcome), ('spawn_agent', 'spawn_agent', 'launched'))
        self.assertEqual(res_s.detail.agents[0].agent_id, 'sub-1')
        self.assertEqual(res_s.detail.agents[0].output_file_path, '/logs/sub-1.jsonl')
        self.assertEqual(res_s.detail.agents[0].workspace_paths, ('/work/a',))

        call_t, res_t = body_pair(
            'schedule', {'DurationSeconds': 60, 'Prompt': 'check', 'TimerCondition': 'any'}, 'Duration: 1m0s',
            task_details={'id': 'conv/task-7'},
        )
        self.assertEqual((call_t.tool, res_t.tool, res_t.detail.outcome, res_t.detail.schedule_id),
                         ('schedule_prompt', 'schedule_prompt', 'fired', 'conv/task-7'))
        self.assertEqual(res_t.content, ())

        # Bare Duration without task_details.id or on a cron call stays raw.
        _, no_id = body_pair('schedule', {'DurationSeconds': 60, 'Prompt': 'check'}, 'Duration: 1m0s')
        self.assertEqual(no_id.detail.outcome, 'raw')
        _, cron_dur = body_pair('schedule', {'CronExpression': '*/5 * * * *', 'Prompt': 'check'}, 'Duration: 1m0s',
                                task_details={'id': 'conv/task-8'})
        self.assertEqual(cron_dur.detail.outcome, 'raw')

    def test_interrupted_timer_duration_preserves_shutdown(self):
        """A timer can retain its duration and task ID after a server shutdown."""
        _, timer = body_pair(
            'schedule', {'DurationSeconds': 60, 'Prompt': 'check'}, 'Duration: 1m0s',
            status=STATUS.INTERRUPTED, task_details={'id': 'conv/task-7'},
        )
        self.assertEqual(timer.detail.outcome, 'error')
        self.assertEqual(timer.interruption, nt.Interruption(
            kind='cancelled', by='harness', reason='Step was interrupted due to server shutdown'))
        self.assertEqual(body_text(timer), 'Duration: 1m0s')

    def test_truncated_tool_output_keeps_the_middle_marker(self):
        """A short preview cannot make separated head and tail lines appear contiguous."""
        marker = '<truncated 80 of 99 bytes from the middle of the output>'
        head = 'Command exited with code 0.\n\nCommand output:\nfirst'
        _, shell = body_pair('run_command', {'CommandLine': 'echo example'},
                             fmt.build_cut(fmt.Cut(head, 'last', 80, 99)))
        self.assertTrue(shell.detail.truncated)
        self.assertEqual(body_text(shell), f'first\n{marker}\nlast')
        _, mcp = body_pair('mcp_docs_find', {}, fmt.build_cut(fmt.Cut('first', 'last', 80, 99)))
        self.assertTrue(mcp.detail.truncated)
        self.assertEqual('\n'.join(part.text for part in mcp.content), f'first\n{marker}\nlast')
        date = '2026-12-12 03:04:05 UTC'
        preview = fmt.build_cut(fmt.Cut(fmt.build_shell(fmt.Shell('completed', date, 0)), '', 80, 139))
        _, clipped_date = body_pair('run_command', {'CommandLine': fmt.CURRENT_TIME_COMMAND}, preview)
        self.assertEqual(clipped_date.tool, 'shell')
        self.assertTrue(clipped_date.detail.truncated)
        self.assertEqual(body_text(clipped_date), f'{date}\n<truncated 80 of 139 bytes from the middle of the output>')

    def test_legacy_or_unknown_steps_keep_their_tool_pairs(self):
        """Legacy payloads lack modern arguments, while an unknown tool still needs an exact same-harness pair."""
        page = read_rows(prompt(0, 'input'),
            step(1, STEP.FINISH, ('finish', {'output_string': '{"answer":42}'})),
            step(2, STEP.GREP_SEARCH, ('grep_search', {'query': 'needle', 'search_path_uri': 'file:///work',
                                                      'match_per_line': True, 'raw_output': 'a:1: needle'})),
            step(3, STEP.LIST_DIRECTORY, ('list_directory', {'directory_path_uri': 'file:///work', 'children': ['a', 'b']})),
            step(4, STEP.WAIT, ('wait', {'duration_ms': 500})),
            step(5, STEP.READ_URL_CONTENT, ('read_url_content', {
                'url': 'https://example.test', 'web_document': {'title': 'Page', 'text': 'text'},
            })),
        )
        pairs = [entry.body for entry in entries(page) if entry.kind in ('tool_call', 'tool_result')]
        self.assertEqual([item.tool for item in pairs[::2]], ['structured_output', 'shell', 'shell', 'pause', 'web_fetch'])
        self.assertEqual(pairs[0].arguments.output, {'answer': 42})
        self.assertEqual(pairs[2].arguments.command, 'rg -n -F -- needle /work')
        self.assertEqual(pairs[4].arguments.command, 'ls -la -- /work')
        self.assertEqual(pairs[6].arguments.duration_ms, 500)
        self.assertEqual(body_text(pairs[9]), 'text')
        unknown = call('desktop', {'Action': 'show'})
        row = result(2, unknown, 'result text')
        found, reply = [entry.body for entry in entries(read_rows(prompt(0, 'start'), planner(1, unknown), row))
                        if entry.kind in ('tool_call', 'tool_result')]
        self.assertEqual(found.arguments.native.data, unknown.to_bytes())
        self.assertEqual(reply.detail.native.data, row.step_payload)
        self.assertEqual(body_text(reply), 'result text')

    def test_legacy_search_failures_come_from_the_payload(self):
        """A done legacy step can still record a tool error and partial output in its payload."""
        page = read_rows(
            prompt(0, 'input'),
            step(1, STEP.GREP_SEARCH, ('grep_search', {'query': 'needle', 'search_path_uri': 'file:///work',
                                                      'grep_error': 'permission denied', 'raw_output': 'partial'})),
            step(2, STEP.FIND, ('find', {'search_directory': '/work', 'find_error': 'invalid pattern'})),
            step(3, STEP.LIST_DIRECTORY, ('list_directory', {'directory_path_uri': 'file:///work/missing',
                                                            'dir_not_found': True})),
        )
        replies = [entry.body for entry in entries(page) if entry.kind == 'tool_result']
        self.assertEqual([(reply.tool, reply.detail.state) for reply in replies], [('shell', 'error')] * 3)
        self.assertEqual([part.text for part in replies[0].content], ['permission denied', 'partial'])
        self.assertEqual(body_text(replies[1]), 'invalid pattern')

    def test_modern_results_left_by_cleared_planners_do_not_synthesize_calls(self):
        """Clearing the planner keeps its result on history without synthesizing a fake tool call."""
        native = call('run_command', {'CommandLine': 'echo past'})
        retained = result(2, native, fmt.build_shell(fmt.Shell('completed', 'past', 0)))
        for cleared in (db.StepRow(1, STEP.PLANNER_RESPONSE, STATUS.CLEARED),
                        planner(1, native, status=STATUS.CLEARED)):
            with self.subTest(payload_present=cleared.step_payload is not None):
                page = read_rows(prompt(0, 'input'), cleared, retained,
                                 step(3, STEP.WAIT, ('wait', {'duration_ms': 500})))
                past, = [entry for entry in entries(page) if entry.ref == 'step-2']
                self.assertEqual((past.kind, past.body.tool, body_text(past.body)), ('tool_result', 'shell', 'past'))
                self.assertFalse(past.abandoned)
                self.assertTrue(past.in_context)
                self.assertEqual(past.body.native.data, retained.step_payload)
                if cleared.step_payload is not None:
                    old_call, = [entry for entry in entries(page) if entry.ref == 'step-1']
                    self.assertEqual(old_call.body.call_id, past.body.call_id)
                    self.assertFalse(old_call.abandoned)
                else:
                    self.assertEqual([entry for entry in entries(page) if entry.ref == 'step-1'], [])
                legacy = [entry for entry in entries(page) if entry.ref == 'step-3']
                self.assertEqual([entry.kind for entry in legacy], ['tool_call', 'tool_result'])
                self.assertTrue(all(entry.in_context and not entry.abandoned for entry in legacy))

    def test_reused_call_id_pairs_compatible_live_call_first(self):
        """A stale call ID cannot steal a live result from the compatible planner response."""
        read_file = call('read_file', {'Path': '/old.txt'}, 'reused')
        older_shell = call('run_command', {'CommandLine': 'echo past'}, 'reused')
        live_shell = call('run_command', {'CommandLine': 'echo current'}, 'reused')
        for older, status in ((read_file, STATUS.CLEARED), (older_shell, STATUS.CLEARED), (read_file, STATUS.DONE)):
            with self.subTest(older=older.get('name'), status=status):
                page = read_rows(prompt(0, 'input'), planner(1, older, status=status), planner(2, live_shell),
                                 result(3, live_shell, fmt.build_shell(fmt.Shell('completed', 'current', 0))))
                old, live, reply = [entry for entry in entries(page) if entry.kind.startswith('tool_')]
                self.assertEqual((old.ref, live.ref, reply.ref), ('step-1', 'step-2', 'step-3'))
                self.assertTrue(old.body.unanswered)
                self.assertFalse(live.body.unanswered)
                self.assertNotEqual(old.body.call_id, live.body.call_id)
                self.assertEqual((reply.body.call_id, reply.body.tool), (live.body.call_id, 'shell'))
                self.assertTrue(live.in_context and reply.in_context)

    def test_empty_cleared_result_reports_a_loss_without_an_entry(self):
        """A routing-only GENERIC stub carries no evidence of a successful tool result."""
        metadata = {'created_at': {'seconds': 101}, 'source': SOURCE.MODEL}
        stub = db.StepRow.from_step(1, proto.CortexStep.build(
            type=STEP.GENERIC, status=STATUS.CLEARED, metadata=metadata,
        ))
        for row in (stub, replace(stub, step_payload=None)):
            with self.subTest(payload_present=row.step_payload is not None):
                page = read_rows(prompt(0, 'input'), row, planner(2, response='answer'))
                self.assertEqual([(entry.ref, entry.kind) for entry in entries(page)],
                                 [('step-0', 'prompt'), ('step-2', 'text')])
                self.assertIn('cleared tool result could not be recovered', page.transcript.lost)

    def test_single_cleared_result_still_answers_its_call(self):
        """A retained call ID must survive eviction of its sole result's status."""
        native = call('run_command', {'CommandLine': 'echo done'})
        completed = result(2, native, fmt.build_shell(fmt.Shell('completed', 'done', 0)))
        for row in (completed, replace(completed, status=STATUS.CLEARED)):
            with self.subTest(status=row.status):
                page = read_rows(prompt(0, 'input'), planner(1, native), row)
                tool_call, tool_result = [entry.body for entry in entries(page) if entry.kind.startswith('tool_')]
                self.assertFalse(tool_call.unanswered)
                self.assertEqual((tool_call.call_id, tool_result.call_id), (native.get('id'), native.get('id')))

    def test_cleared_result_does_not_consume_live_call(self):
        """A cleared result can precede the live result for a reused call ID."""
        native = call('run_command', {'CommandLine': 'echo current'})
        page = read_rows(prompt(0, 'input'), planner(1, native),
                         result(2, native, 'past', status=STATUS.CLEARED),
                         result(3, native, fmt.build_shell(fmt.Shell('completed', 'current', 0))))
        live, past, reply = [entry for entry in entries(page) if entry.kind.startswith('tool_')]
        self.assertEqual([entry.kind for entry in (live, past, reply)], ['tool_call', 'tool_result', 'tool_result'])
        self.assertFalse(past.abandoned)
        self.assertFalse(live.body.unanswered)
        self.assertNotEqual(past.body.call_id, live.body.call_id)
        self.assertEqual(reply.body.call_id, live.body.call_id)
        self.assertEqual(body_text(reply.body), 'current')

    def test_cleared_planner_recovers_calls_only_when_order_count_id_and_name_all_agree(self):
        """Cleared tool calls rebuild from a verified log only when every following DB tool step agrees exactly."""
        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        def read_with_log(rows, cleared_log):
            raw = db.write_database(META, rows)
            with db.open_bytes(raw) as snap:
                headers = tuple(snap.step_headers())
                following = read._following_from_headers(headers, {h.idx: i for i, h in enumerate(headers)})
                media = read._Media(ID, None, None, True)
                tx, _, _ = read._read_transcript(snap, media, ID, None, (), None, None,
                                                 cleared_log=cleared_log, following_tools=following)
                return replace(tx, lost=tuple(dict.fromkeys(media.lost)))

        # Exact match: text + parallel calls recover in order with DB call IDs and no synthetic native blob.
        good_rows = [
            prompt(0, 'check files'),
            cleared_step(1, STEP.PLANNER_RESPONSE),
            cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
            cleared_step(3, STEP.GENERIC, tool_id='c-2', tool_name='read_file'),
            planner(4, response='done'),
        ]
        good_log = {
            1: {'content': 'checking', 'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': 'echo hi'}},
                {'name': 'read_file', 'args': {'Path': '/tmp/demo.txt'}},
            ]},
        }
        tx = read_with_log(good_rows, good_log)
        step1 = [e for e in tx.turns[0].entries if e.ref == 'step-1']
        self.assertEqual([e.kind for e in step1], ['text', 'tool_call', 'tool_call'])
        self.assertEqual(step1[0].body.parts[0].text, 'checking')
        self.assertEqual((step1[1].body.call_id, step1[1].body.tool, step1[1].body.unanswered, step1[1].body.native),
                         ('c-1', 'shell', False, None))
        self.assertEqual(step1[1].body.arguments.command, 'echo hi')
        self.assertEqual((step1[2].body.call_id, step1[2].body.tool, step1[2].body.unanswered, step1[2].body.native),
                         ('c-2', 'read_file', False, None))
        self.assertEqual(step1[2].body.arguments.path, '/tmp/demo.txt')
        results = [e.body for e in tx.turns[0].entries if e.kind == 'tool_result']
        self.assertEqual([(r.call_id, r.tool) for r in results], [('c-1', 'shell'), ('c-2', 'read_file')])
        self.assertIn(read._CLEARED_LOST, tx.lost)

        # Every mismatch or malformed case refuses the entire reply (zero partial pairing) and records lost.
        refusal_cases = (
            ('count_too_few', good_rows, {1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': 'echo hi'}},
            ]}}),
            ('count_too_many', good_rows, {1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': 'echo hi'}},
                {'name': 'read_file', 'args': {'Path': '/tmp/a'}},
                {'name': 'read_file', 'args': {'Path': '/tmp/b'}},
            ]}}),
            ('name_mismatch_second', good_rows, {1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': 'echo hi'}},
                {'name': 'write_file', 'args': {'Path': '/tmp/demo.txt', 'Content': 'x'}},
            ]}}),
            ('missing_db_call_id', [
                prompt(0, 'check'), cleared_step(1, STEP.PLANNER_RESPONSE),
                cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
                cleared_step(3, STEP.GENERIC, tool_id=None, tool_name='read_file'),
                planner(4, response='done'),
            ], good_log),
            ('duplicate_db_call_id', [
                prompt(0, 'check'), cleared_step(1, STEP.PLANNER_RESPONSE),
                cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
                cleared_step(3, STEP.GENERIC, tool_id='c-1', tool_name='read_file'),
                planner(4, response='done'),
            ], good_log),
            ('missing_db_tool_name', [
                prompt(0, 'check'), cleared_step(1, STEP.PLANNER_RESPONSE),
                cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
                cleared_step(3, STEP.GENERIC, tool_id='c-2', tool_name=None),
                planner(4, response='done'),
            ], good_log),
            ('intervening_non_tool', [
                prompt(0, 'check'), cleared_step(1, STEP.PLANNER_RESPONSE),
                cleared_step(2, STEP.GENERIC, tool_id='c-1', tool_name='run_command'),
                system(3, 'intervening note'),
                cleared_step(4, STEP.GENERIC, tool_id='c-2', tool_name='read_file'),
                planner(5, response='done'),
            ], good_log),
            ('malformed_args', good_rows, {1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': 'not-a-dict'},
                {'name': 'read_file', 'args': {'Path': '/tmp/demo.txt'}},
            ]}}),
            ('broken_unicode_args', good_rows, {1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': '\ud800'}},
                {'name': 'read_file', 'args': {'Path': '/tmp/demo.txt'}},
            ]}}),
        )
        for label, rows, log in refusal_cases:
            with self.subTest(label):
                refused = read_with_log(rows, log)
                self.assertEqual([e for e in refused.turns[0].entries if e.kind == 'tool_call'], [])
                self.assertIn(read._CLEARED_LOST, refused.lost)

    def test_cleared_tool_results_match_pre_clearing_read_across_done_error_and_background(self):
        """A cleared GENERIC step read from its verified log line gives what the same step gave before clearing."""
        header = 'Created At: 2026-12-14T01:00:00Z\nCompleted At: 2026-12-14T01:00:01Z\n'
        done_out = fmt.build_shell(fmt.Shell('completed', 'hello world', 0))
        sleep_out = fmt.build_shell(fmt.Shell('completed', '', 0))
        bg_out = fmt.build_background(fmt.Background(f'{ID}/task-9', output='started'))
        err_msg = 'file not found'

        c_done = call('run_command', {'CommandLine': 'echo hello'}, id='c-done')
        c_err = call('edit_file', {'Path': '/tmp/a.py', 'Target': 'x', 'Replacement': 'y'}, id='c-err')
        c_bg = call('run_command', {'CommandLine': 'long_job'}, id='c-bg')
        c_sleep = call('run_command', {'CommandLine': 'sleep 1'}, id='c-sleep')
        notice_text = (
            f'[Message] timestamp=1970-01-01T00:01:46Z sender={ID}/task-9 '
            'priority=MESSAGE_PRIORITY_HIGH content=Task id "task-9" finished with result:\nall good'
        )
        live_rows = [
            prompt(0, 'run tools'),
            planner(1, c_done, c_err, c_bg, c_sleep),
            result(2, c_done, done_out),
            result(3, c_err, None, status=STATUS.ERROR, error=err_msg),
            result(4, c_bg, bg_out, status=STATUS.RUNNING, task_details=proto.TaskDetails.build(id=f'{ID}/task-9')),
            result(5, c_sleep, sleep_out),
            system(6, notice_text, event='task_notification'),
            planner(7, response='finished'),
        ]

        def cleared_step(idx, kind, *, tool_id=None, tool_name=None):
            meta = {'created_at': {'seconds': 100 + idx}}
            if tool_id is not None or tool_name is not None:
                meta['tool_call'] = proto.ChatToolCall.build(id=tool_id or '', name=tool_name or '')
            return db.StepRow.from_step(idx, proto.CortexStep.build(type=kind, status=STATUS.CLEARED, metadata=meta))

        cleared_rows = [
            prompt(0, 'run tools'),
            cleared_step(1, STEP.PLANNER_RESPONSE),
            cleared_step(2, STEP.GENERIC, tool_id='c-done', tool_name='run_command'),
            cleared_step(3, STEP.GENERIC, tool_id='c-err', tool_name='edit_file'),
            cleared_step(4, STEP.GENERIC, tool_id='c-bg', tool_name='run_command'),
            cleared_step(5, STEP.GENERIC, tool_id='c-sleep', tool_name='run_command'),
            system(6, notice_text, event='task_notification'),
            planner(7, response='finished'),
        ]
        cleared_log = {
            1: {'status': 'DONE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': 'echo hello'}},
                {'name': 'edit_file', 'args': {'Path': '/tmp/a.py', 'Target': 'x', 'Replacement': 'y'}},
                {'name': 'run_command', 'args': {'CommandLine': 'long_job'}},
                {'name': 'run_command', 'args': {'CommandLine': 'sleep 1'}},
            ]},
            2: {'status': 'DONE', 'content': f'{header}{done_out}'},
            3: {'status': 'ERROR', 'content': f'{header}Encountered error in step execution: {err_msg}', 'error': err_msg},
            4: {'status': 'RUNNING', 'content': f'{header}{bg_out}'},
            5: {'status': 'DONE', 'content': f'{header}{sleep_out}'},
        }

        def read_with_log(rows, log):
            raw = db.write_database(META, rows)
            with db.open_bytes(raw) as snap:
                headers = tuple(snap.step_headers())
                following = read._following_from_headers(headers, {h.idx: i for i, h in enumerate(headers)})
                media = read._Media(ID, None, None, False)
                tx, _, _ = read._read_transcript(snap, media, ID, None, (), None, None,
                                                 cleared_log=log, following_tools=following)
                return replace(tx, lost=tuple(dict.fromkeys(media.lost)))

        before = read_with_log(live_rows, None)
        after = read_with_log(cleared_rows, cleared_log)

        def shape(tx):
            return [
                (e.ref, e.kind, e.body)
                for e in tx.turns[0].entries
                if e.kind in ('tool_call', 'tool_result', 'task_notice')
            ]

        self.assertEqual(shape(after), shape(before))
        self.assertIn(read._CLEARED_LOST, after.lost)

    def test_legacy_url_rejection_wins_over_a_populated_document(self):
        """An old URL step can carry document data even though the user rejected the fetch."""
        page = read_rows(
            prompt(0, 'input'),
            step(1, STEP.READ_URL_CONTENT, ('read_url_content', {
                'url': 'https://example.test', 'user_rejected': True,
                'web_document': {'title': 'Page', 'text': 'stale content'},
            })),
        )
        reply = entries(page)[-1].body
        self.assertEqual(reply.tool, 'web_fetch')
        self.assertIsNone(reply.detail)
        self.assertEqual(reply.content, ())
        self.assertEqual(reply.interruption, nt.Interruption(kind='rejected', by='user', started=False))


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.home = isolate(self)

    def test_shell_output_paths_require_regular_anchored_files(self):
        """A recorded output reference does not prove the file still exists inside the conversation."""
        (self.home / 'conversations').mkdir()
        brain = self.home / BRAIN
        brain.mkdir(parents=True)
        real = brain / 'real.log'
        real.write_bytes(b'output')
        link = brain / 'linked.log'
        link.symlink_to(real)
        absent = brain / 'absent.log'
        calls = [call('run_command', {'CommandLine': 'echo example'}, str(index)) for index in range(3)]
        outcomes = (
            fmt.build_background(fmt.Background('real', real.as_uri(), 'beginning')),
            fmt.build_cut(fmt.Cut(fmt.build_shell(fmt.Shell('completed', 'partial', 0)), '', 10, 80, link.as_uri())),
            fmt.build_background(fmt.Background('missing', absent.as_uri())),
        )
        location = self.home / 'conversations' / f'{ID}.db'
        location.write_bytes(db.write_database(META, [
            prompt(0, 'input'), planner(1, *calls),
            *(result(index, native, output) for index, (native, output) in enumerate(zip(calls, outcomes), 2)),
        ]))
        replies = [entry.body for entry in entries(read.read_normalized_db(location)) if entry.kind == 'tool_result']
        self.assertEqual([reply.detail.output_file_path for reply in replies], [real.as_uri(), None, None])
        for reply, path in zip(replies, (real, link, absent)):
            self.assertIn(path.as_uri().encode(), reply.native.data)

    def test_native_schema_quote_styles_are_readable(self):
        """Native GORM and the literal migration use different quotes for the same SQLite text default."""
        statements = """
            PRAGMA user_version = 1;
            CREATE TABLE trajectory_meta (
                trajectory_id TEXT PRIMARY KEY, cascade_id TEXT, trajectory_type INTEGER, source INTEGER
            );
            CREATE TABLE steps (
                idx INTEGER, step_type INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL DEFAULT 0,
                has_subtrajectory NUMERIC NOT NULL DEFAULT false, metadata BLOB, error_details BLOB,
                permissions BLOB, task_details BLOB, render_info BLOB, step_payload BLOB,
                step_format INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (idx)
            );
            CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE executor_metadata (idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE trajectory_metadata_blob (id TEXT DEFAULT "main", data BLOB, PRIMARY KEY (id));
            CREATE TABLE battle_mode_infos (idx INTEGER PRIMARY KEY, data BLOB);
        """
        row = prompt(0, 'input')
        for default, readable in (('"main"', True), ("'main'", True), ('"other"', False)):
            with self.subTest(default=default), closing(sqlite3.connect(':memory:')) as native:
                native.executescript(statements.replace('"main"', default))
                native.execute('INSERT INTO trajectory_meta VALUES (?, ?, 4, 17)', (ID, ID))
                native.execute('INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, ?, ?, ?, ?)',
                               (row.idx, row.step_type, row.status, row.metadata, row.step_payload))
                native.execute('INSERT INTO trajectory_metadata_blob (data) VALUES (?)', (b'',))
                native.commit()
                if readable:
                    page = read.read_normalized_bytes(native.serialize())
                    self.assertEqual(entries(page)[0].body.parts[0].text, 'input')
                else:
                    with self.assertRaisesRegex(db.Unreadable, 'trajectory_metadata_blob'):
                        read.read_normalized_bytes(native.serialize())
        with closing(sqlite3.connect(':memory:')) as written:
            written.deserialize(db.write_database(META, [row]))
            self.assertEqual(written.execute('PRAGMA table_info(trajectory_metadata_blob)').fetchone()[4], '"main"')

    def test_planner_groups_thinking_text_calls_and_model_usage(self):
        """Several entries share one native planner response and report its token usage only once."""
        native = call('run_command', {'CommandLine': 'echo a'}, 'original')
        changed = call('run_command', {'CommandLine': 'echo b'}, 'changed')
        page = read_rows(
            prompt(0, 'input'), planner(1, native, response='reply', thinking='thought', raw_thinking='raw',
                signature='legacy', thinking_signature=b'\xff', thinking_redacted=True, stop_reason=10,
                media=[{'mime_type': 'image/png', 'inline_data': b'model-image'}],
                metadata={'model_info': {'model_name': 'gemini-test'},
                          'model_usage': {'api_provider': 24, 'input_tokens': 14, 'cache_read_tokens': 5,
                                          'cache_write_tokens': 0, 'thinking_output_tokens': 3},
                          'model_cost': 0.25}),
            result(2, None, fmt.build_shell(fmt.Shell('completed', 'ok', 0)), modified=changed,
                   tool_result_step={'call_id': 'original'}),
        )
        first, text, tool = [entry for entry in entries(page) if entry.ref == 'step-1']
        self.assertEqual([item.kind for item in (first, text, tool)], ['thinking', 'text', 'tool_call'])
        self.assertEqual([item.part_index for item in (first, text, tool)], [0, 1, 2])
        self.assertEqual({item.group_id for item in (first, text, tool)}, {'step-1'})
        self.assertEqual((first.model, first.stop, first.at), ('gemini-test', 'function_call', '1970-01-01T00:01:41Z'))
        self.assertEqual(first.usage, nt.TokenUsage(input_tokens=19, cached_input_tokens=5, cache_write_tokens=0,
                                                    reasoning_tokens=3, cost_usd=0.25))
        self.assertIsNone(text.usage)
        self.assertEqual(page.transcript.turns[0].usage, first.usage)
        self.assertTrue(first.body.redacted)
        self.assertEqual(first.body.opaque.provider, 'google_gemini')
        signature = proto.CortexStepPlannerResponse.parse(first.body.opaque.data)
        self.assertEqual((signature.get('signature'), signature.get('thinking_signature')), ('legacy', b'\xff'))
        self.assertEqual(text.body.parts[1].data, b'model-image')
        self.assertEqual(tool.body.arguments.command, 'echo a')
        self.assertEqual(entries(page)[-1].body.call_id, 'original')

    def test_signed_thinking_uses_the_linked_generation_model(self):
        """Missing, extra or conflicting generation rows must never shift a signature to another model."""
        def generation(idx, name, indices=(), execution_id='shared-execution'):
            data = proto.CortexStepGeneratorMetadata.build(
                chat_model={'response_model': name}, step_indices=indices, execution_id=execution_id,
            ).to_bytes()
            return db.GenMetadata(idx, data, len(data))

        numeric_ids = {2: 1532, 7: 1535, 10: 1532, 11: 1535, 13: 1532}
        history = [prompt(0, 'input')]
        history.extend(planner(
            idx, thinking='thought', thinking_signature=bytes([idx]),
            metadata={'generator_model': number, 'execution_id': 'shared-execution'},
        ) for idx, number in numeric_ids.items())
        data = db.write_database(META, history, gen_metadata=(
            generation(0, 'gemini-4-neon-xhigh', (0, 7)),
            generation(1, 'gemini-4-neon-high', (2,)),
            db.GenMetadata(2, b'\x0a\x80'),
            generation(3, 'claude-sonnet-5-5-medium'),
            generation(4, 'claude-sonnet-5-5-medium', (11, 13), execution_id='different-execution'),
            generation(5, 'gemini-4-neon-xhigh', (11,)),
            generation(6, 'claude-sonnet-5-5-medium', (11,)),
        ))
        thinking = [item for item in entries(read.read_normalized_bytes(data)) if item.kind == 'thinking']
        self.assertEqual([(item.ref, item.model, item.effort, item.body.opaque.model) for item in thinking], [
            ('step-2', 'gemini-4-neon', 'high', 'gemini-4-neon'),
            ('step-7', 'gemini-4-neon', 'xhigh', 'gemini-4-neon'),
            ('step-10', '1532', None, '1532'),
            ('step-11', '1535', None, '1535'),
            ('step-13', '1532', None, '1532'),
        ])
        self.assertEqual([proto.CortexStepPlannerResponse.parse(item.body.opaque.data).get('thinking_signature')
                          for item in thinking], [bytes([idx]) for idx in numeric_ids])

    def test_native_error_statuses_keep_stored_output_separate_from_error_wording(self):
        """SQLite retains real partial output even when the native tool display hides it."""
        refusal_output = 'Permission denied for fixture.log\nThe subprocess continued.'
        for status, short, stored, expected, interruption in (
            (STATUS.ERROR, 'runtime failure', 'partial', ('runtime failure', 'partial'), None),
            (STATUS.ERROR, 'runtime failure', 'runtime failure', ('runtime failure',), None),
            (STATUS.INVALID, 'bad argument', 'partial', ('bad argument', 'partial'), None),
            (STATUS.CANCELED, 'hidden reason', 'partial', ('partial',), 'cancelled'),
            (STATUS.INTERRUPTED, 'hidden reason', 'partial', ('partial',), 'cancelled'),
            (STATUS.ERROR, 'user denied permission for read_file(/x)', 'partial', ('partial',), 'rejected'),
            (STATUS.ERROR, 'tool call denied by pre-tool hook: fixture', refusal_output, (refusal_output,), 'blocked'),
            (STATUS.CANCELED, 'hidden reason', refusal_output, (refusal_output,), 'cancelled'),
            (STATUS.ERROR, 'runtime failure', 'Duration: 2s\nliteral output',
             ('runtime failure', 'Duration: 2s\nliteral output'), None),
            (STATUS.CANCELED, '', 'Tool execution was canceled', (), 'cancelled'),
        ):
            with self.subTest(status=status, error=short):
                _, reply = body_pair('read_file', {'Path': '/x'}, stored, status=status, error=short,
                                     media=[{'mime_type': 'image/png', 'inline_data': b'partial-image'}])
                self.assertEqual(tuple(item.text for item in reply.content if isinstance(item, nt.TextPart)), expected)
                self.assertEqual(reply.interruption.kind if reply.interruption else None, interruption)
                self.assertEqual(reply.content[-1].data, b'partial-image')
                if short == 'hidden reason':
                    self.assertEqual(reply.interruption.reason, short)
        native = fmt.build_interruption(fmt.Interruption('cancelled', reason='budget exhausted', started=True),
                                        'run_command', output='half')
        self.assertEqual(native.status, STATUS.DONE)
        _, reply = body_pair('run_command', {'CommandLine': 'echo example'}, native.result,
                             status=native.status, error=native.error)
        self.assertEqual(body_text(reply), 'half')
        self.assertEqual(reply.interruption.reason, 'budget exhausted')
        _, shell_reply = body_pair('run_command', {'CommandLine': 'echo example'}, refusal_output,
                                   status=STATUS.CANCELED, error='budget exhausted')
        self.assertEqual(body_text(shell_reply), refusal_output)
        self.assertEqual(shell_reply.interruption.reason, 'budget exhausted')

    def test_cancelled_planner_keeps_text_and_marks_the_turn_interrupted(self):
        """Text from a cancelled planner must survive without being mistaken for a finished reply."""
        page = read_rows(prompt(0, 'input'), planner(1, response='partial', status=STATUS.CANCELED))
        turn, = page.transcript.turns
        self.assertEqual(turn.end_state, 'interrupted')
        self.assertEqual(turn.entries[-1].body.parts, (nt.TextPart(text='partial'),))

    def test_native_messages_and_checkpoints_keep_context_and_provenance(self):
        """The system sender and event type override ambiguous stored agent_message structures."""
        task = fmt.task_id(ID, 10)
        goal = {'item': {'slash_command': {'info': {'name': 'goal', 'model_facing_text': fmt.GOAL_EXPANSION}}}}
        user = prompt(0, '/goal Finish it', items=[goal, {'text': 'Finish it'}],
                      active_user_state=b'\x08\x01', user_config=b'\x30\x01', last_user_config=b'\x30\x00')
        page = read_rows(
            user, prompt(1, 'steer', SOURCE.SYSTEM_SDK), planner(2, response='ready'),
            system(3, fmt.WAKE_PING, agent_message={'sender': 'system', 'content': fmt.WAKE_PING}),
            system(4, fmt.build_envelope(fmt.Envelope('system', 'maintenance', fmt.PRIORITY_LOW)),
                   agent_message={'sender': 'system', 'content': 'maintenance'}),
            system(5, fmt.build_task_notice(fmt.TaskNotice(task, 'completed', 'output')), 'task_notification',
                   agent_message={'sender': task, 'content': 'output'}),
            planner(6, response='done'),
            system(7, fmt.build_envelope(fmt.Envelope(task, 'a message resembling a task')), 'agent_message',
                   agent_message={'sender': task, 'recipient': ID, 'content': 'a message resembling a task'}),
            planner(8, response='ready'),
            system(9, fmt.build_envelope(fmt.Envelope(task, 'wake')), 'task_notification', fmt.schedule_title('cron', 3)),
            system(10, 'continue the active goal', 'goal_stop',
                   media=[{'mime_type': 'audio/wav', 'inline_data': b'audio'}]),
            step(11, STEP.CHECKPOINT, ('checkpoint', {'session_summary': 'summary', 'included_step_index_end': 11,
                                                     'captured_user_requests': [{'text': 'kept prompt'}]})),
            step(12, STEP.DIRECTORY_RULES, ('directory_rules', {'content': 'project instructions'})),
            step(13, STEP.CONFIG, ('config', {'full': {}})),
            step(14, STEP.EPHEMERAL_MESSAGE, ('ephemeral_message', {'content': 'hidden'})),
            step(15, STEP.ERROR_MESSAGE, ('error_message', {'error': {'short_error': 'bad model'}})),
        )
        turns = page.transcript.turns
        self.assertEqual([turn.source for turn in turns], ['person', 'task_notice', 'agent', 'schedule'])
        self.assertFalse(any(turn.in_context for turn in turns[:-1]))
        command = turns[0].entries[0]
        self.assertEqual((command.kind, command.body.name, command.body.args), ('user_command', 'goal', 'Finish it'))
        self.assertEqual(command.native.data, user.step_payload)
        self.assertIn(('steer', 'mv2', False), [
            (item.body.parts[0].text, item.body.source, item.body.started_turn)
            for item in turns[0].entries if isinstance(item.body, nt.Prompt)
        ])
        records = {entry.ref: entry.body for entry in entries(page) if entry.ref not in ('step-0', 'step-1')}
        self.assertNotIn('step-3', records)
        self.assertNotIn('step-14', records)
        self.assertIsInstance(records['step-4'], nt.HarnessNote)
        self.assertEqual(records['step-5'].task_id, task)
        self.assertEqual(records['step-7'].recipient, ID)
        self.assertEqual(records['step-9'].iteration, 3)
        self.assertEqual((records['step-10'].topic, records['step-10'].event), ('goal', 'goal_continue'))
        self.assertEqual(records['step-10'].content[-1].data, b'audio')
        compacted = records['step-11']
        self.assertIn('step-0', compacted.covers)
        self.assertNotIn('step-11', compacted.covers)
        self.assertEqual(compacted.kept[0].body.parts[0].text, 'kept prompt')
        self.assertEqual(records['step-12'].kind, 'directory_rules')
        self.assertEqual(records['step-13'].kind, 'config')
        self.assertEqual(records['step-15'].content[0].text, 'bad model')
        self.assertEqual(transcript_from_data(transcript_to_data(page.transcript)), page.transcript)

    def test_live_goal_reminder_with_an_empty_event_stays_in_the_current_turn(self):
        """The live stop-hook wrapper can make an active goal look like an mv2 delivery."""
        goal = fmt.GoalReminder('Finish the task', '2m', 3)
        text = fmt.build_goal_reminder(goal)
        wrapped = 'Stop hook blocked termination: ' + text
        original_parse = fmt.parse_system_message

        def parse(message, event, title):
            if message == wrapped:
                self.assertEqual(event, '')
                return fmt.SystemNote('goal', text, goal=goal)
            return original_parse(message, event, title)

        with patch.object(fmt, 'parse_system_message', side_effect=parse):
            page = read_rows(prompt(0, 'input'), system(1, wrapped))
        turn, = page.transcript.turns
        self.assertEqual(turn.source, 'person')
        note = turn.entries[-1].body
        self.assertIsInstance(note, nt.HarnessNote)
        self.assertEqual((note.topic, note.event, body_text(note)), ('goal', 'goal_continue', text))

    def test_system_deliveries_use_mv2_provenance_and_turn_boundaries(self):
        """Agent API messages steer an open turn, while a Stop-hook continuation starts a prompt turn."""
        first = 'Message from reviewer:\nStart now.\n'
        steer = 'Message from reviewer:\nOne more detail.'
        stop = 'Message from reviewer:\nContinue after the hook.\n'
        structured = 'Message from reviewer:\nStart another turn.'
        page = read_rows(
            system(0, fmt.build_envelope(fmt.Envelope('system', first))),
            system(1, fmt.build_envelope(fmt.Envelope('system', steer, None))),
            system(2, 'Stop hook blocked termination: ' + stop, 'stop'),
            planner(3, response='finished'),
            system(4, structured, 'agent_message', agent_message={
                'sender': 'system', 'priority': 2, 'content': structured,
            }),
            system(5, fmt.build_envelope(fmt.Envelope('system', 'low notice', fmt.PRIORITY_LOW)), 'agent_message',
                   agent_message={'sender': 'system', 'priority': 1, 'content': 'low notice'}),
            system(6, fmt.build_envelope(fmt.Envelope('system', 'active goal reminder')), 'goal_stop'),
            system(7, fmt.build_goal_reminder(fmt.GoalReminder('finish the task', '2m', 3))),
        )
        turns = page.transcript.turns
        self.assertEqual([turn.source for turn in turns], ['mv2', 'mv2', 'mv2'])
        prompts = [entry.body for entry in entries(page) if entry.kind == 'prompt']
        self.assertEqual([(body.parts[0].text, body.source, body.started_turn) for body in prompts], [
            (first, 'mv2', True), (steer, 'mv2', False), (stop, 'mv2', True), (structured, 'mv2', True),
        ])
        self.assertIsInstance(entries(page)[-3].body, nt.HarnessNote)
        for entry in entries(page)[-2:]:
            self.assertEqual((entry.body.topic, entry.body.event), ('goal', 'goal_continue'))

    def test_media_stays_inside_the_selected_conversation(self):
        """Offloaded media follows the storage home alias while rejecting links inside the brain directory."""
        (self.home / 'conversations').mkdir()
        brain = self.home / BRAIN
        brain.mkdir(parents=True)
        cover = brain / 'cover.png'
        cover.write_bytes(b'actual bytes')
        outside = self.home / 'outside.wav'
        outside.write_bytes(b'outside bytes')
        (brain / 'linked.wav').symlink_to(outside)
        rows = (prompt(0, 'input', media=[{'mime_type': 'image/png', 'uri': cover.as_uri()},
                                         {'mime_type': 'audio/wav', 'uri': (brain / 'linked.wav').as_uri()},
                                         {'mime_type': 'application/pdf', 'uri': f'{BRAIN}/absent.pdf'}]),
                prompt(1, 'older', images=[{'mime_type': 'image/png', 'base64_data': 'bGVnYWN5'}]))
        location = self.home / 'conversations' / f'{ID}.db'
        location.write_bytes(db.write_database(META, rows))
        page = read.read_normalized_db(location)
        parts = page.transcript.turns[0].entries[0].body.parts
        self.assertEqual([part.kind for part in parts], ['text', 'image', 'audio', 'file'])
        self.assertEqual(parts[1].data, b'actual bytes')
        self.assertTrue(parts[2].missing)
        self.assertTrue(parts[3].missing)
        self.assertEqual(page.transcript.turns[1].entries[0].body.parts[1].data, b'legacy')
        alias = self.home / 'home-link'
        alias.symlink_to(self.home, target_is_directory=True)
        aliased = read.read_normalized_db(alias / 'conversations' / location.name)
        alias_parts = aliased.transcript.turns[0].entries[0].body.parts
        self.assertEqual(alias_parts[1].data, b'actual bytes')
        self.assertTrue(alias_parts[2].missing)
        omitted = read.read_normalized_db(location, include_media=False).transcript.turns[0].entries[0].body.parts[1]
        self.assertIsNone(omitted.data)
        self.assertFalse(omitted.missing)
        _, media_result = body_pair('read_file', {'Path': '/x'}, fmt.build_media(fmt.FileMedia('application/pdf')),
                                    media=[{'mime_type': 'application/pdf', 'uri': f'file:///target/{BRAIN}/file.pdf'}],
                                    media_files={f'{BRAIN}/file.pdf': b'%PDF'})
        self.assertEqual(media_result.content[0].data, b'%PDF')
        _, absent = body_pair('read_file', {'Path': '/missing'}, fmt.build_media(fmt.FileMedia('audio/wav')))
        self.assertTrue(absent.content[0].missing)
        _, raw = body_pair('read_file', {'Path': '/x'}, 'unrecognized output',
                           media=[{'mime_type': 'image/png', 'inline_data': b'unparsed-preview'}])
        self.assertEqual((raw.detail.outcome, raw.content[0].text, raw.content[1].data),
                         ('raw', 'unrecognized output', b'unparsed-preview'))

    def test_media_opt_out_omits_unfiltered_native_protobufs(self):
        """Skipping media parts is insufficient if native step or call bytes still contain the attachment."""
        attachment = {'mime_type': 'image/png', 'inline_data': b'inline-image'}
        native = proto.ChatToolCall.build(id='tool', name='desktop', arguments_json='{}',
                                          function_call_parts=[attachment])
        rows = (prompt(0, 'input', media=[attachment]), planner(1, native),
                result(2, native, 'preview', media=[attachment]))
        included = entries(read_rows(*rows))
        self.assertIn(b'inline-image', included[0].native.data)
        self.assertIn(b'inline-image', included[1].body.arguments.native.data)
        self.assertIn(b'inline-image', included[2].body.detail.native.data)
        excluded = entries(read_rows(*rows, include_media=False))
        self.assertEqual([entry.native for entry in excluded], [None] * 3)
        self.assertIsNone(excluded[0].body.parts[1].data)
        self.assertIsNone(excluded[1].body.arguments.native)
        self.assertIsNone(excluded[2].body.detail.native)
        self.assertIsNone(excluded[2].body.content[1].data)

    def test_whole_turn_paging_holds_a_call_and_late_result_together(self):
        """A result stored after the next prompt must page with the tool call that owns it."""
        native = call('read_file', {'Path': '/x'})
        data = db.write_database(META, [prompt(0, 'one'), planner(1, native), prompt(2, 'two'),
                                        result(3, native, fmt.EMPTY_FILE), planner(4, response='answer')])
        first = read.read_normalized_bytes(data, limit_turns=1)
        self.assertTrue(first.transcript.partial)
        self.assertEqual([entry.kind for entry in entries(first)], ['prompt', 'tool_call', 'tool_result'])
        second = read.read_normalized_bytes(data, cursor=first.next_cursor, limit_turns=1)
        self.assertEqual(second.prev_cursor, 'agy-turn-0')
        self.assertEqual([entry.kind for entry in entries(second)], ['prompt', 'text'])
        self.assertIsNone(second.next_cursor)
        budget = len(json.dumps(transcript_to_data(first.transcript), ensure_ascii=True, separators=(',', ':')))
        sized = read.read_normalized_bytes(data, max_bytes=budget)
        self.assertEqual(sized.transcript.turns, first.transcript.turns)
        with self.assertRaisesRegex(ValueError, f'whole turn at offset 0.*requires {budget} bytes'):
            read.read_normalized_bytes(data, max_bytes=budget - 1)
        with self.assertRaisesRegex(ValueError, 'transcript envelope'):
            read.read_normalized_bytes(data, max_bytes=1)
        metadata_only = read.read_normalized_bytes(data, limit_turns=0, max_bytes=budget)
        self.assertEqual(metadata_only.transcript.turns, ())
        self.assertIsNone(metadata_only.next_cursor)

    def test_each_page_spends_its_media_allowance_on_its_own_turns(self):
        """A later page must read its image even when an earlier turn would exhaust the media limit."""
        first, second = f'{BRAIN}/first.png', f'{BRAIN}/second.png'
        data = db.write_database(META, (
            prompt(0, 'one', media=[{'uri': first, 'mime_type': 'image/png'}]),
            prompt(1, 'two', media=[{'uri': second, 'mime_type': 'image/png'}]),
        ))
        lookup = {first: b'one!', second: b'two!'}
        with patch.object(read, '_MAX_PAGE_MEDIA_BYTES', 4):
            one = read.read_normalized_bytes(data, limit_turns=1, media_files=lookup)
            two = read.read_normalized_bytes(data, cursor=one.next_cursor, limit_turns=1, media_files=lookup)
            full = read.read_normalized_bytes(data, media_files=lookup)
        self.assertEqual(entries(one)[0].body.parts[1].data, b'one!')
        self.assertEqual(entries(two)[0].body.parts[1].data, b'two!')
        self.assertEqual((one.transcript.lost, two.transcript.lost), ((), ()))
        self.assertTrue(entries(full)[1].body.parts[1].missing)
        self.assertIn(second, full.transcript.lost[0])

    def test_live_wal_does_not_publish_unfinished_pairs(self):
        """A tool step can move from running to done in the WAL without changing the step index."""
        native = call('desktop', {'Action': 'show'})
        missing = call('desktop', {'Action': 'other'}, 'without-result')
        late = call('desktop', {'Action': 'late'}, 'late-result')
        early = call('desktop', {'Action': 'early'}, 'early-result')
        (self.home / 'conversations').mkdir()
        location = self.home / 'conversations' / f'{ID}.db'
        running = result(3, native, 'done', status=STATUS.RUNNING)
        location.write_bytes(db.write_database(META, [
            prompt(0, 'input'), planner(1, native, late, missing, early), result(2, early, 'early'), running,
            result(4, late, 'late'),
        ]))
        with closing(sqlite3.connect(location)) as writer:
            writer.execute('PRAGMA journal_mode = WAL')
            writer.execute('PRAGMA wal_autocheckpoint = 0')
            before = read.read_normalized_db(location)
            self.assertFalse(before.complete)
            self.assertEqual(before.last_step_index, 2)
            self.assertEqual([entry.body.call_id for entry in entries(before) if entry.kind.startswith('tool_')],
                             ['early-result', 'early-result'])
            writer.execute('UPDATE steps SET status = ? WHERE idx = 3', (STATUS.DONE,))
            writer.commit()
            after = read.read_normalized_db(location)
            self.assertTrue(after.complete)
            self.assertEqual(after.last_step_index, 4)
            calls = [entry.body for entry in entries(after) if entry.kind == 'tool_call']
            self.assertEqual([item.call_id for item in calls if item.unanswered], ['without-result'])
            self.assertEqual(entries(after)[-1].body.call_id, 'late-result')
