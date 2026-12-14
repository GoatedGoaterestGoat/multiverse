"""Focused tests for the normalized transcript schema and plain-data codec."""
from dataclasses import replace
import json
import math
import subprocess
import sys
import unittest

import multiverse.normalized_transcript as nt


def _opaque(label: str, raw: bytes = b'\x00\xff\x80opaque') -> nt.OpaquePayload:
    return nt.OpaquePayload(
        format=f'test_{label}',
        data=raw,
        harness='codex',
        model='gpt-6.2-sol',
        account='acct-1',
        provider='openai',
        byte_size=len(raw),
    )


def _all_tool_samples() -> list[tuple[str, object, object, tuple]]:
    nested_shell_call = nt.ToolCall(
        call_id='nested-1',
        arguments=nt.ShellArgs(command='printf hi', cwd='/repo', tty=False),
    )
    nested_shell_result = nt.ToolResult(
        call_id='nested-1',
        content=(nt.TextPart(text='hi'),),
        detail=nt.ShellDetail(state='completed', exit_code=0, wall_time_ms=12.5),
    )
    return [
        (
            'shell',
            nt.ShellArgs(
                command='ls -la', description='list files', cwd='/repo', shell='/bin/zsh',
                login=False, tty=True, timeout_ms=5000, wait_ms_before_async=1000,
                notification_timeout_s=30, background=False, daemon=False,
                environment_id='local', max_output_tokens=2000, sandbox_mode='workspace-write',
                justification='inspect', prefix_rule=('ls',), additional_permissions={'read': ['/tmp']},
            ),
            nt.ShellDetail(
                state='completed', exit_code=0, signal=None, task_id='t1',
                output_file_path='/tmp/out.txt', truncated=False, original_size_bytes=1024,
                original_token_count=200, wall_time_ms=42.5, chunk_id='c1', cwd_reset_to='/repo',
            ),
            (nt.TextPart(text='total 0\n'),),
        ),
        (
            'task_control',
            nt.TaskControlArgs(
                action='poll', task_id='cell-42', input='', wait_ms=500, max_output_tokens=400, script=True,
            ),
            nt.TaskControlDetail(
                outcome='ok', state='running', exit_code=None, tasks=({'id': 'cell-42'},),
            ),
            (nt.TextPart(text='still running'),),
        ),
        (
            'read_file',
            nt.ReadFileArgs(
                path='/repo/a.py', start_line=1, end_line=50, byte_offset=128,
                pages='1-2', allow_large=True, image_detail='high', environment_id='local',
            ),
            nt.ReadFileDetail(
                outcome='ok', start_line=1, end_line=50, total_lines=200, empty=False,
                truncated=True, byte_offset=128, byte_end=256, total_bytes=4096,
                first_line=5, starts_mid_line=True,
            ),
            (nt.TextPart(text='line content'),),
        ),
        (
            'write_file',
            nt.WriteFileArgs(
                path='/repo/new.md', content='hello\n', overwrite=True, append=False,
                artifact_metadata=nt.ArtifactMetadata(summary='plan', user_facing=True, request_feedback=False),
                environment_id='local',
            ),
            nt.WriteFileDetail(
                outcome='staged', staged_wording='Held for settings review',
                user_modified=False, wall_time_ms=10, request_feedback=False,
            ),
            (),
        ),
        (
            'edit_file',
            nt.EditFileArgs(
                path='/repo/a.py',
                edits=(nt.TextEdit(old_string='a', new_string='b', context_hint='def f', at_eof=False),),
                replace_all=False,
                artifact_metadata=nt.ArtifactMetadata(summary='edit', user_facing=False, request_feedback=False),
                environment_id='local',
            ),
            nt.EditFileDetail(
                outcome='updated',
                diff_hunks=(nt.DiffHunk(old_start=1, old_lines=1, new_start=1, new_lines=1, lines=('-a', '+b')),),
                additions=1, deletions=1, replacement_count=1, user_modified=False,
                stale_recovered=False, content_not_in_context=False, staged_wording=None,
                wall_time_ms=8, request_feedback=False,
            ),
            (),
        ),
        (
            'patch_files',
            nt.PatchFilesArgs(
                operations=(
                    nt.PatchAdd(path='a.txt', content='hi\n'),
                    nt.PatchDelete(path='old.txt'),
                    nt.PatchUpdate(
                        path='b.txt', move_to='c.txt',
                        hunks=(nt.PatchHunk(lines=(' ctx', '-old', '+new'), context_hint='fn', at_eof=True),),
                    ),
                ),
                environment_id='local',
                raw_patch=None,
            ),
            nt.PatchFilesDetail(outcome='applied', wall_time_ms=15),
            (),
        ),
        (
            'edit_notebook',
            nt.EditNotebookArgs(path='/repo/nb.ipynb', cell_id='c1', new_source='x = 1', cell_type='code', edit_mode='insert'),
            nt.EditNotebookDetail(outcome='ok', old_source='x = 0', language='python', cell_id='c2'),
            (),
        ),
        (
            'enter_worktree',
            nt.EnterWorktreeArgs(name='feat', path='/repo/.wt'),
            nt.EnterWorktreeDetail(outcome='entered', created=True, worktree_path='/repo/.wt', branch='worktree-feat'),
            (),
        ),
        (
            'exit_worktree',
            nt.ExitWorktreeArgs(action='remove', discard_changes=True),
            nt.ExitWorktreeDetail(
                outcome='exited', original_dir='/repo', worktree_path='/repo/.wt',
                branch='worktree-feat', discarded_files=2, discarded_commits=1,
            ),
            (),
        ),
        (
            'web_search',
            nt.WebSearchArgs(
                query='python dataclasses', queries=('python dataclasses', 'kw_only'),
                allowed_domains=('docs.python.org',), blocked_domains=('example.com',),
                mode='standard', recency=7, response_length='medium', hosted_opaque=_opaque('ws'),
            ),
            nt.WebSearchDetail(
                outcome='ok', sources=(nt.WebSource(title='Docs', url='https://docs.python.org'),),
                duration_ms=250, search_count=2, plain_page_text=False, has_redirect_urls=False,
            ),
            (nt.TextPart(text='summary'),),
        ),
        (
            'web_fetch',
            nt.WebFetchArgs(
                url='https://example.com', prompt='summarize', find_pattern='foo',
                offset=0, hosted_opaque=_opaque('wf'),
            ),
            nt.WebFetchDetail(
                outcome='ok', status_code=200, status_text='OK', resolved_url='https://example.com/',
                title='Example', content_mode='summary', bytes_size=512, duration_ms=100, saved_path=None,
            ),
            (nt.TextPart(text='fetched'),),
        ),
        (
            'ask_question',
            nt.AskQuestionArgs(questions=(
                nt.QuestionItem(
                    question='Pick one',
                    options=(nt.QuestionOption(label='A', description='First', preview='a()'),),
                    id='q1', header='Choice', multi_select=False, kind='single',
                    description='desc', is_secret=False,
                ),
            )),
            nt.AskQuestionDetail(
                outcome='answered',
                answers=(nt.QuestionAnswer(
                    question_index=0, question_id='q1', selected=('A',),
                    free_text=None, note='ok', skipped=False, selected_preview='a()',
                ),),
                free_response=None, afk_timeout_ms=None,
            ),
            (),
        ),
        (
            'ask_question_async',
            nt.AskQuestionAsyncArgs(questions=(nt.AsyncQuestionItem(title='Deploy?', options=('Yes', 'No')),)),
            nt.AskQuestionAsyncDetail(outcome='accepted'),
            (),
        ),
        (
            'message_user',
            nt.MessageUserArgs(message='Working on it'),
            nt.MessageUserDetail(outcome='delivered', sent_at='2026-12-12T00:00:00Z'),
            (),
        ),
        (
            'notify_user',
            nt.NotifyUserArgs(message='Done', proactive=True),
            nt.NotifyUserDetail(
                outcome='not_sent', local_sent=False, push_sent=False,
                not_sent_reason='terminal active', sent_at='2026-12-12T00:00:00Z',
            ),
            (),
        ),
        (
            'update_checklist',
            nt.UpdateChecklistArgs(
                items=(nt.ChecklistItem(title='Step 1', status='in_progress', active_form='Doing step 1'),),
                explanation='starting',
            ),
            nt.UpdateChecklistDetail(outcome='ok'),
            (),
        ),
        (
            'task_board',
            nt.TaskBoardArgs(
                action='update', task_id='1', subject='Fix', description='Details',
                active_form='Fixing', status='in_progress', add_blocks=('2',),
                add_blocked_by=('0',), owner='agent-1', metadata={'k': 'v'},
            ),
            nt.TaskBoardDetail(
                outcome='ok', task_id='1',
                task=nt.TaskRecord(
                    id='1', subject='Fix', status='in_progress', description='Details',
                    blocks=('2',), blocked_by=('0',), owner='agent-1',
                ),
                tasks=(), updated_fields=('status',), status_change={'from': 'pending', 'to': 'in_progress'},
                app_keeps_statuses=True,
            ),
            (),
        ),
        (
            'plan_mode',
            nt.PlanModeArgs(
                action='exit', plan='# Plan', file_path='/tmp/plan.md',
                reason='ready', allowed_prompts=({'tool': 'Bash', 'prompt': 'run tests'},),
            ),
            nt.PlanModeDetail(
                outcome='approved', plan_was_edited=False, is_agent=False,
                awaiting_leader_approval=False, request_id='req-1',
            ),
            (),
        ),
        (
            'set_goal',
            nt.SetGoalArgs(objective='Ship v1', token_budget=50000, ask_user=False),
            nt.SetGoalDetail(
                outcome='set',
                goal=nt.GoalRecord(
                    objective='Ship v1', status='active', token_budget=50000,
                    tokens_used=0, time_used_seconds=0.0,
                    created_at='2026-12-12T00:00:00Z', updated_at='2026-12-12T00:00:00Z',
                ),
                remaining_tokens=50000,
            ),
            (),
        ),
        (
            'get_goal',
            nt.GetGoalArgs(),
            nt.GetGoalDetail(outcome='ok', goal=nt.GoalRecord(objective='Ship v1', status='active'), last_reason='ok', remaining_tokens=40000),
            (),
        ),
        (
            'update_goal',
            nt.UpdateGoalArgs(status='paused', reason='waiting'),
            nt.UpdateGoalDetail(outcome='ok', goal=nt.GoalRecord(status='paused'), remaining_tokens=40000, completion_report={'done': False}),
            (),
        ),
        (
            'spawn_agent',
            nt.SpawnAgentArgs(
                prompt='Audit code', prompt_opaque=_opaque('spawn'),
                prompt_parts=(nt.TextPart(text='Audit code'),),
                label='Auditor', name='audit-1', agent_type='research',
                model='sonnet', effort='high', service_tier='default',
                fork_context=False, isolation='worktree', background=True, count=1,
                environment_ids=('local', 'staging'),
            ),
            nt.SpawnAgentDetail(
                outcome='launched',
                agents=(nt.SpawnedAgent(
                    agent_id='ag-1', name='audit-1', nickname='aud',
                    output_file_path='/tmp/ag.log', workspace_paths=('/repo/.wt',),
                    workspace_branch='audit', session_url='https://example.com/sessions/ag-1',
                ),),
                usage=nt.TaskUsage(tokens=120, tool_uses=3, duration_ms=1500),
            ),
            (),
        ),
        (
            'send_agent_message',
            nt.SendAgentMessageArgs(
                to='audit-1', broadcast=None, message='Status?', message_opaque=_opaque('msg'),
                message_parts=(nt.TextPart(text='Status?'),), message_object={'type': 'ping'},
                summary='ping', notify_when_idle=False, wake=True, interrupt=False,
            ),
            nt.SendAgentMessageDetail(
                outcome='sent', recipient=nt.AgentRecipient(name='audit-1', id='ag-1', ref='r1'),
                resumed_agent_id=None, revived_agent_id=None, submission_id='sub-1',
                delivered_to=('audit-1',), failed_to=(),
            ),
            (),
        ),
        (
            'list_agents',
            nt.ListAgentsArgs(scope='children', query='audit', channel='all', cursor='c0', path_prefix='/'),
            nt.ListAgentsDetail(
                outcome='ok',
                agents=(nt.AgentRecord(
                    id='ag-1', name='audit-1', ref='r1', type='research', group='subagents',
                    state='idle', state_detail='done', last_activity_at='2026-12-12T00:00:00Z',
                    transcript_path='/tmp/t.jsonl',
                ),),
                notes=(nt.AgentListNote(kind='info', text='1 active'),),
            ),
            (),
        ),
        (
            'stop_agent',
            nt.StopAgentArgs(targets=('ag-1',), all=False, mode='stop'),
            nt.StopAgentDetail(
                outcome='stopped', previous_status='running', description='Auditor',
                stopped_count=1, stopped_names=('audit-1',),
            ),
            (),
        ),
        (
            'wait_agent',
            nt.WaitAgentArgs(targets=('ag-1',), timeout_ms=30000),
            nt.WaitAgentDetail(
                outcome='finished',
                statuses=(nt.AgentWaitStatus(agent_id='ag-1', state='completed', state_detail='All good'),),
                timeout_clamped_to_ms=30000,
            ),
            (),
        ),
        (
            'define_agent_type',
            nt.DefineAgentTypeArgs(
                name='auditor', description='Audits', system_prompt='Be thorough',
                enable_write_tools=False, enable_subagent_tools=False, enable_mcp_tools=True,
            ),
            nt.DefineAgentTypeDetail(outcome='defined', compiled_config=_opaque('agent_cfg')),
            (),
        ),
        (
            'mcp_call',
            nt.McpCallArgs(
                server='linear', tool='search', arguments={'q': 'bug', 'limit': None},
                raw_arguments=None, arguments_opaque=_opaque('mcp_args'), indirect=False,
                environment_id='local', connector_id='conn-1', connector_name='linear',
            ),
            nt.McpCallDetail(
                outcome='ok', duration_ms=123.4, structured_content={'items': []},
                meta={'cursor': None}, app_view=_opaque('app_view'), truncated=False,
                saved_path=None, original_size=64, idle=False, task_id=None,
                server_task_id=None, server_note=None, log_path=None,
            ),
            (
                nt.TextPart(text='result'),
                nt.ResourcePart(uri='mcp://linear/1', mime_type='text/plain', text='body'),
                nt.ResourceLinkPart(uri='mcp://linear/2', name='Issue 2', description='Desc', mime_type='text/plain'),
                _opaque('mcp_enc_item'),
            ),
        ),
        (
            'mcp_list_resources',
            nt.McpListResourcesArgs(server='linear', cursor='c1', environment_id='local'),
            nt.McpListResourcesDetail(
                outcome='ok',
                resources=(nt.McpResourceInfo(
                    server='linear', uri='mcp://linear/1', name='r1',
                    description='d', mime_type='text/plain', title='T', size=10,
                ),),
                next_cursor='c2',
            ),
            (),
        ),
        (
            'mcp_read_resource',
            nt.McpReadResourceArgs(server='linear', uri='mcp://linear/1', environment_id='local'),
            nt.McpReadResourceDetail(outcome='ok', meta={'etag': '1'}, truncated=False, saved_path=None),
            (nt.ResourcePart(uri='mcp://linear/1', mime_type='application/octet-stream', data=b'\x01\x02'),),
        ),
        (
            'mcp_list_resource_templates',
            nt.McpListResourceTemplatesArgs(server='linear', cursor=None, environment_id='local'),
            nt.McpListResourceTemplatesDetail(
                outcome='ok',
                templates=(nt.McpResourceTemplate(
                    server='linear', name='issue', uri_template='mcp://linear/{id}',
                    title='Issue', description='One issue', mime_type='application/json',
                ),),
                next_cursor=None,
            ),
            (),
        ),
        (
            'mcp_read_resource_dir',
            nt.McpReadResourceDirArgs(server='docs', uri='mcp://docs/'),
            nt.McpReadResourceDirDetail(
                outcome='ok',
                resources=(nt.McpResourceDirEntry(uri='mcp://docs/a', name='a', mime_type='text/markdown'),),
                left_out=0,
            ),
            (),
        ),
        (
            'mcp_authenticate',
            nt.McpAuthenticateArgs(server='linear', action='start', callback_url='http://127.0.0.1/cb'),
            nt.McpAuthenticateDetail(outcome='ok'),
            (),
        ),
        (
            'mcp_enable',
            nt.McpEnableArgs(family='chrome', task='browse'),
            nt.McpEnableDetail(outcome='ok'),
            (nt.TextPart(text='Enabled'),),
        ),
        (
            'mcp_task_control',
            nt.McpTaskControlArgs(action='check', task_id='mt-1'),
            nt.McpTaskControlDetail(outcome='ok'),
            (nt.TextPart(text='Running'),),
        ),
        (
            'mcp_wait_for_servers',
            nt.McpWaitForServersArgs(servers=('linear',)),
            nt.McpWaitForServersDetail(outcome='ok', servers={'linear': 'ready'}),
            (),
        ),
        (
            'mcp_refresh_tools',
            nt.McpRefreshToolsArgs(),
            nt.McpRefreshToolsDetail(outcome='ok'),
            (),
        ),
        (
            'mcp_registry',
            nt.McpRegistryArgs(action='search', arguments={'q': 'git'}),
            nt.McpRegistryDetail(outcome='ok', results=[{'name': 'github'}]),
            (),
        ),
        (
            'schedule_prompt',
            nt.SchedulePromptArgs(
                prompt='Check CI', delay_seconds=300, cron=None, recurring=False,
                max_iterations=1, end_early_on='any', outlive_task=False,
                exact_timing=False, reason='poll', quiet=False, replaces='sched-0',
            ),
            nt.SchedulePromptDetail(
                outcome='scheduled', schedule_id='sched-1', next_fire_at='2026-12-12T00:05:00Z',
                human_schedule='in 5 minutes', expires_after_ms=3600000,
                clamped_delay_seconds=300, iterations=0, cancelled_by=None, log_path=None,
            ),
            (),
        ),
        (
            'cancel_schedule',
            nt.CancelScheduleArgs(schedule_id='sched-1', all_pending=False),
            nt.CancelScheduleDetail(outcome='cancelled', cancelled_count=1),
            (),
        ),
        (
            'list_schedules',
            nt.ListSchedulesArgs(),
            nt.ListSchedulesDetail(
                outcome='ok',
                schedules=(nt.ScheduleInfo(
                    schedule_id='sched-1', cron='*/5 * * * *', human_schedule='every 5m',
                    prompt='Check', recurring=True, next_fire_at='2026-12-12T00:05:00Z',
                ),),
            ),
            (),
        ),
        (
            'pause',
            nt.PauseArgs(duration_ms=5000),
            nt.PauseDetail(outcome='completed', duration_ms=5002),
            (),
        ),
        (
            'current_time',
            nt.CurrentTimeArgs(),
            nt.CurrentTimeDetail(outcome='ok', time='2026-12-12 00:00:00 UTC'),
            (),
        ),
        (
            'monitor',
            nt.MonitorArgs(description='watch logs', timeout_ms=60000, command='tail -f a.log', websocket_url=None, websocket_protocols=None),
            nt.MonitorDetail(outcome='started', task_id='mon-1', timeout_ms=60000),
            (),
        ),
        (
            'cloud_schedule',
            nt.CloudScheduleArgs(action='create', trigger_id='tr-1', session_id='s-1', cursor=None, body={'cron': '0 9 * * *'}),
            nt.CloudScheduleDetail(outcome='ok', status=200),
            (),
        ),
        (
            'memory_read',
            nt.MemoryReadArgs(path='MEMORY.md', store='project', start_line=1, max_lines=100),
            nt.MemoryReadDetail(
                outcome='ok', version='v1', updated_at='2026-12-12T00:00:00Z', store_kind='project',
                start_line=1, truncated=False, size_bytes=128, line_count=4,
                doc_type='index', description='Main', pinned=True,
            ),
            (nt.TextPart(text='# Memory'),),
        ),
        (
            'memory_write',
            nt.MemoryWriteArgs(
                path='notes.md', store='project', mode='patch', content=None,
                old_text='a', new_text='b', expected_version='v1', description='d', doc_type='note',
            ),
            nt.MemoryWriteDetail(
                outcome='updated', version='v2', size_bytes=64, current_version='v2',
                current_content=None, line_count=2, added_lines=1, removed_lines=1,
            ),
            (),
        ),
        (
            'memory_delete',
            nt.MemoryDeleteArgs(path='old.md', store='project', reason='stale', expected_version='v1'),
            nt.MemoryDeleteDetail(outcome='deleted'),
            (),
        ),
        (
            'memory_search',
            nt.MemorySearchArgs(
                queries=('schema',), store='project', path=None, doc_type='note', limit=10,
                match_mode='fts', context_lines=2, case_sensitive=False, normalized=True, cursor=None,
            ),
            nt.MemorySearchDetail(
                outcome='ok',
                matches=(nt.MemoryMatch(
                    path='notes.md', store='project', text='schema v1', line_number=3,
                    matched_queries=('schema',), doc_type='note', description='d', score=0.9,
                ),),
                next_cursor=None, truncated=False,
            ),
            (),
        ),
        (
            'memory_list',
            nt.MemoryListArgs(store='project', path='', cursor=None, limit=50),
            nt.MemoryListDetail(
                outcome='ok',
                entries=(nt.MemoryListEntry(path='MEMORY.md', kind='file', size_bytes=128, updated_at='2026-12-12T00:00:00Z'),),
                stores=('project', 'global'), next_cursor=None, truncated=False,
            ),
            (),
        ),
        (
            'load_skill',
            nt.LoadSkillArgs(name='commit', args='--amend'),
            nt.LoadSkillDetail(
                outcome='loaded', skill_dir='/skills/commit', allowed_tools=('Bash',),
                reinvoked=False, agent_id=None, background=False,
            ),
            (nt.TextPart(text='Skill instructions'),),
        ),
        (
            'tool_search',
            nt.ToolSearchArgs(query='linear', limit=5),
            nt.ToolSearchDetail(
                outcome='ok',
                tools=(nt.ToolSearchMatch(name='mcp__linear__search', definition={'type': 'function'}),),
                total_deferred=20, pending_servers=(), failed_servers=(),
            ),
            (),
        ),
        (
            'generate_image',
            nt.GenerateImageArgs(
                prompt='blue cube', reference_image_paths=('/tmp/ref.png',), name='cube',
                aspect_ratio='1:1', transparent_background=True, include_recent_images=0,
                animated=False, hosted_opaque=_opaque('img_gen'),
            ),
            nt.GenerateImageDetail(outcome='ok', saved_paths=('/tmp/cube.png',), hint='ok', revised_prompt='A blue cube'),
            (nt.ImagePart(mime_type='image/png', data=b'\x89PNG\r\n\x1a\n', path='/tmp/cube.png'),),
        ),
        (
            'run_workflow',
            nt.RunWorkflowArgs(
                script='print(1)', script_path=None, language='python', name='wf',
                args=['--fast', 1], resume_run_id=None, working_dir='/repo',
                description='run wf', wait_ms_before_async=1000,
            ),
            nt.RunWorkflowDetail(
                outcome='completed', task_id='wf-1', run_id='run-1',
                summary='done', script_path='/tmp/wf.py', transcript_dir='/tmp/wf',
                session_url='https://example.com/wf/run-1',
            ),
            (nt.TextPart(text='1\n'),),
        ),
        (
            'structured_output',
            nt.StructuredOutputArgs(output={'ok': True, 'missing': None, 'count': 0}),
            nt.StructuredOutputDetail(outcome='ok'),
            (),
        ),
        (
            'run_script',
            nt.RunScriptArgs(source='const r = await tools.exec_command({cmd:"printf hi"}); text(r.output);', yield_time_ms=1000, max_output_tokens=2000),
            nt.RunScriptDetail(
                outcome='completed', wall_time_ms=25.0, cell_id='cell-1',
                actions=(nt.ScriptAction(call=nested_shell_call, result=nested_shell_result, ref='item-1', at='2026-12-12T00:00:01Z'),),
            ),
            (nt.TextPart(text='hi'),),
        ),
        (
            'other_tool',
            nt.OtherToolArgs(name='LSP', namespace=None, arguments={'op': 'hover', 'line': 0}, native=_opaque('other_call')),
            nt.OtherToolDetail(outcome='ok', native=_opaque('other_res')),
            (nt.TextPart(text='int'),),
        ),
    ]


class NormalizedTranscriptSchemaTests(unittest.TestCase):
    def test_leaf_package_imports_no_harnesses_or_runtime(self):
        """Importing multiverse.normalized_transcript must load no harnesses, runtime, universe or plugins."""
        code = (
            'import sys, multiverse.normalized_transcript as nt\n'
            'forbidden = [m for m in sys.modules if any('
            'm == p or m.startswith(p + ".") for p in '
            '("multiverse.harnesses", "multiverse.runtime", "multiverse.universe", "multiverse.plugins"))]\n'
            'assert not forbidden, forbidden\n'
            'assert nt.SCHEMA_VERSION == 1 and nt.CATALOG_VERSION == 1\n'
        )
        completed = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_catalog_covers_all_tools_and_round_trips_through_json(self):
        """Every catalog v1 tool must resolve via tool_spec and round-trip losslessly through JSON."""
        samples = _all_tool_samples()
        self.assertEqual([name for name, _, _, _ in samples], list(nt.TOOL_NAMES))

        entries = []
        for idx, (name, args, detail, content) in enumerate(samples):
            spec = nt.tool_spec(name)
            self.assertIs(type(args), spec.args_type)
            self.assertIs(type(detail), spec.detail_type)
            call = nt.ToolCall(call_id=f'call-{idx}', arguments=args)
            res = nt.ToolResult(call_id=f'call-{idx}', content=content, detail=detail)
            self.assertEqual(call.tool, name)
            self.assertEqual(res.tool, name)
            entries.append(nt.Entry(body=call, role='assistant', ref=f'r-{idx}a'))
            entries.append(nt.Entry(body=res, role='harness', ref=f'r-{idx}b'))

        transcript = nt.NormalizedTranscript(
            turns=(nt.Turn(id='t-tools', kind='prompt', source='person', source_harness='codex', entries=tuple(entries)),),
        )
        encoded = nt.transcript_to_data(transcript)
        wire = json.dumps(encoded, allow_nan=False)
        decoded = nt.transcript_from_data(json.loads(wire))
        self.assertEqual(decoded, transcript)

    def test_all_entry_kinds_parts_and_nested_compaction_round_trip(self):
        """Every entry kind, media/opaque part (including raw bytes) and nested compaction.kept must round-trip losslessly."""
        json_opaque = nt.OpaquePayload.from_json(
            {'caller': 'direct', 'wire': {'a': None}, 'cut_emoji': 'hi\ud83d'},
            format='claude_row', harness='claude',
        )
        self.assertEqual(json_opaque.to_json(), {'caller': 'direct', 'wire': {'a': None}, 'cut_emoji': 'hi\ud83d'})

        all_parts = (
            nt.TextPart(text='hello'),
            nt.ImagePart(mime_type='image/png', data=b'\x89PNG\x00\xff', path='/tmp/a.png', detail='high', size_bytes=6),
            nt.ImagePart(path='/tmp/gone.png', missing=True),
            nt.AudioPart(mime_type='audio/wav', data=b'RIFF\x00\x01', path='/tmp/a.wav', file_id='aud_1', size_bytes=6),
            nt.FilePart(mime_type='application/pdf', data=b'%PDF-1.7\x00', path='/tmp/a.pdf', name='a.pdf', size_bytes=9),
            nt.FilePart(file_id='file_123', missing=False),
            nt.ResourcePart(uri='file:///x', mime_type='application/octet-stream', data=b'', size_bytes=0),
            nt.ResourceLinkPart(uri='file:///y', name='y', description='link', mime_type='text/plain'),
            _opaque('part'),
        )

        kept_entry = nt.Entry(body=nt.Text(parts=(nt.TextPart(text='kept'),)), role='assistant', ref='k-1')
        call_entry = nt.Entry(
            body=nt.ToolCall(call_id='c-1', arguments=nt.ShellArgs(command='sleep 1'), unanswered=True, native=json_opaque),
            role='assistant', group_id='msg-1', model='claude-sonnet-4-6', effort='medium',
            usage=nt.TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15, reasoning_tokens=0, cost_usd=0.001),
            native=json_opaque,
        )
        res_entry_1 = nt.Entry(
            body=nt.ToolResult(
                call_id='c-1',
                tool='shell',
                content=(nt.TextPart(text='partial'),),
                detail=None,
                interruption=nt.Interruption(kind='cancelled', by='user', reason='esc', feedback='stop', started=None, timeout_ms=None),
                native=json_opaque,
            ),
            role='harness',
        )
        res_entry_2 = nt.Entry(
            body=nt.ToolResult(call_id='c-1', content=(nt.TextPart(text='notify'),), detail=nt.ShellDetail(state='running')),
            role='harness',
        )

        entries = (
            nt.Entry(body=nt.Prompt(parts=all_parts, source='person', started_turn=True, reply_to='q-1', question='Go?', answer='Yes'), role='user', working_dir='/repo'),
            nt.Entry(body=nt.Text(parts=(nt.TextPart(text='reply'),)), role='assistant', phase='final', stop='end_turn'),
            nt.Entry(body=nt.Thinking(text='hmm', opaque=_opaque('think'), redacted=False), role='assistant'),
            call_entry,
            res_entry_1,
            res_entry_2,
            nt.Entry(body=nt.UserCommand(name='compact', args='focus', output='done', expansion='Summarize', model_saw=True), role='user'),
            nt.Entry(body=nt.UserShell(command='pwd', output='/repo\n', stderr='', exit_code=0), role='user'),
            nt.Entry(body=nt.SessionContext(kind='environment', text='cwd=/repo', opaque=_opaque('ctx')), role='harness', native=nt.OpaquePayload.from_json({'codex_role': 'developer'}, format='codex_row', harness='codex')),
            nt.Entry(body=nt.HarnessNote(content=(nt.TextPart(text='Goal continues'), nt.ImagePart(mime_type='image/png', data=b'\x89PNG', path='/tmp/m.png')), event='goal_continue', topic='goal', started_turn=False), role='harness'),
            nt.Entry(body=nt.TaskNotice(task_id='t-1', started_by='c-1', task_kind='shell', status='completed', summary='ok', content=(nt.TextPart(text='out'),), usage=nt.TaskUsage(tokens=10, tool_uses=1, duration_ms=50), output_path='/tmp/o', workspace='/repo', started_turn=True), role='harness'),
            nt.Entry(body=nt.AgentMessage(sender='lead', recipient='worker', relation='coordinator', content=(nt.TextPart(text='do x'),), opaque=_opaque('am'), sent_at='2026-12-12T00:00:00Z', priority='high', summary='task', started_turn=True), role='user'),
            nt.Entry(body=nt.ScheduledPrompt(prompt='ping', schedule_id='s-1', kind='cron', iteration=2, fired_at='2026-12-12T00:05:00Z', started_turn=True), role='user'),
            nt.Entry(body=nt.Compaction(trigger='person', instructions='keep tests', summary='Summary', opaque=_opaque('cmp'), covers=(), kept=(kept_entry,)), role='harness'),
        )
        self.assertEqual({e.kind for e in entries}, set(nt.ENTRY_BODY_TYPES))

        turn = nt.Turn(
            id='turn-1', kind='prompt', source='harness', source_harness='claude', source_format='claude-jsonl',
            started_at='2026-12-12T00:00:00Z', ended_at='2026-12-12T00:01:00Z',
            end_state='interrupted', end_reason='user', model='claude-sonnet-4-6', effort='high',
            usage=nt.TokenUsage(input_tokens=100, output_tokens=50, total_tokens=150, cached_input_tokens=20, cache_write_tokens=10, reasoning_tokens=5, cost_usd=0.01),
            in_context=True,
            native=json_opaque,
        ).with_entries(entries)

        transcript = nt.NormalizedTranscript(
            partial=True, session_id='sess-1', generation='gen-1', cwd='/repo',
            title='Test', system='You are helpful', tip='r-9', gap=None, summary='s-0',
            lost=('dropped audio',),
        ).with_turn(turn)

        wire = json.dumps(nt.to_data(transcript), allow_nan=False)
        decoded = nt.from_data(json.loads(wire), nt.NormalizedTranscript)
        self.assertEqual(decoded, transcript)

    def test_codec_preserves_none_vs_falsy_and_json_null_inside_arguments(self):
        """Omitted/None fields must stay distinct from False, 0, empty bytes/containers and JSON null inside arguments."""
        arg_map = {'null_val': None, 'zero': 0, 'false': False, 'empty_str': '', 'empty_list': [], 'empty_dict': {}}
        entry = nt.Entry(
            body=nt.ToolCall(
                call_id='c-falsy',
                arguments=nt.McpCallArgs(server='s', tool='t', arguments=arg_map, indirect=False),
            ),
            usage=nt.TokenUsage(input_tokens=0, output_tokens=None, reasoning_tokens=0, cost_usd=0.0),
        )
        res_zero_mcp = nt.Entry(
            body=nt.ToolResult(
                call_id='c-falsy',
                content=(nt.ResourcePart(uri='u://1', data=b''),),
                detail=nt.McpCallDetail(
                    outcome='ok', duration_ms=0, structured_content={'x': None}, meta={'k': None},
                    truncated=False, original_size=0, idle=False,
                ),
                interruption=nt.Interruption(kind='cancelled', started=False),
            ),
        )
        res_zero_shell = nt.Entry(
            body=nt.ToolResult(
                call_id='c-zero',
                detail=nt.ShellDetail(state='completed', exit_code=0, truncated=False, wall_time_ms=0),
            ),
        )
        res_none = nt.Entry(
            body=nt.ToolResult(
                call_id='c-none',
                detail=nt.ShellDetail(state='running', exit_code=None, truncated=None, wall_time_ms=None),
                interruption=nt.Interruption(kind='cancelled', started=None),
            ),
        )

        spawn_empty_envs = nt.Entry(body=nt.ToolCall(call_id='c-env-empty', arguments=nt.SpawnAgentArgs(environment_ids=())))
        spawn_none_envs = nt.Entry(body=nt.ToolCall(call_id='c-env-none', arguments=nt.SpawnAgentArgs(environment_ids=None)))
        read_unchanged = nt.Entry(body=nt.ToolResult(call_id='c-read', content=(), detail=nt.ReadFileDetail(outcome='unchanged')))

        for original in (entry, res_zero_mcp, res_zero_shell, res_none, spawn_empty_envs, spawn_none_envs, read_unchanged):
            encoded = nt.entry_to_data(original)
            decoded = nt.entry_from_data(json.loads(json.dumps(encoded, allow_nan=False)))
            self.assertEqual(decoded, original)

        self.assertEqual(nt.entry_from_data(nt.entry_to_data(spawn_empty_envs)).body.arguments.environment_ids, ())
        self.assertIsNone(nt.entry_from_data(nt.entry_to_data(spawn_none_envs)).body.arguments.environment_ids)

        decoded_call = nt.entry_from_data(nt.entry_to_data(entry))
        self.assertEqual(decoded_call.body.arguments.arguments, arg_map)
        self.assertIs(decoded_call.body.arguments.indirect, False)
        self.assertIsNone(decoded_call.body.arguments.environment_id)
        self.assertEqual(decoded_call.usage.input_tokens, 0)
        self.assertIsNone(decoded_call.usage.output_tokens)

        decoded_res_none = nt.entry_from_data(nt.entry_to_data(res_none))
        self.assertIsNone(decoded_res_none.body.detail.exit_code)
        self.assertIsNone(decoded_res_none.body.interruption.started)

        # Mutating the returned plain dict must not mutate the frozen schema object.
        dumped = nt.entry_to_data(entry)
        dumped['body']['arguments']['arguments']['null_val'] = 'mutated'
        self.assertIsNone(entry.body.arguments.arguments['null_val'])

    def test_tool_call_and_result_validate_tool_binding_and_replace(self):
        """ToolCall/ToolResult must reject mismatched args/detail types and stay compatible with dataclasses.replace."""
        call = nt.ToolCall(call_id='c1', arguments=nt.ShellArgs(command='ls'))
        self.assertEqual(call.tool, 'shell')
        updated = replace(call, arguments=nt.ShellArgs(command='pwd'))
        self.assertEqual(updated.arguments.command, 'pwd')

        self.assertFalse(hasattr(nt.ShellDetail(state='completed'), 'outcome'))
        interrupted = nt.ToolResult(call_id='c2', tool='write_file', interruption=nt.Interruption(kind='rejected', by='user'))
        self.assertIsNone(interrupted.detail)

        with self.assertRaises(TypeError):
            nt.ToolCall(call_id='c1', tool='shell', arguments=nt.ReadFileArgs(path='a'))
        with self.assertRaises(TypeError):
            nt.ToolResult(call_id='c1', tool='shell', detail=nt.ReadFileDetail(outcome='ok'))
        with self.assertRaises(ValueError):
            nt.ToolResult(call_id='c1', tool='shell', detail=None, interruption=None)
        with self.assertRaises(ValueError):
            nt.ToolResult(call_id='c1', detail=None, interruption=nt.Interruption(kind='cancelled'))
        with self.assertRaises(ValueError):
            nt.ToolCall(call_id='c1', tool='no_such_tool', arguments=nt.ShellArgs(command='ls'))
        with self.assertRaises(ValueError):
            nt.tool_spec('no_such_tool')

    def test_codec_rejects_bad_versions_unknown_fields_and_invalid_types(self):
        """Fail-closed decoding must reject bad versions, unknown fields, bool-for-int, non-finite floats and bad base64."""
        bad_transcripts = [
            {},
            {'schema_version': 99, 'catalog_version': 1, 'turns': []},
            {'schema_version': 1, 'catalog_version': 99, 'turns': []},
            {'schema_version': True, 'catalog_version': 1, 'turns': []},
            {'schema_version': 1, 'catalog_version': 1, 'turns': [], 'extra': 1},
        ]
        for payload in bad_transcripts:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    nt.transcript_from_data(payload)

        bad_entries = [
            {'kind': 'unknown_kind', 'body': {}},
            {'kind': 'text', 'body': {'parts': []}, 'role': 'developer'},
            {'kind': 'text', 'body': {'parts': []}, 'bogus': 1},
            {'kind': 'tool_call', 'body': {'call_id': '1', 'tool': 'shell', 'arguments': {'command': 'ls', 'timeout_ms': True}}},
            {'kind': 'tool_result', 'body': {'call_id': '1', 'tool': 'shell'}},
            {'kind': 'tool_result', 'body': {'call_id': '1', 'tool': 'write_file', 'detail': {'outcome': 'bogus'}}},
            {'kind': 'prompt', 'body': {'parts': [{'kind': 'image', 'data': 'not-valid-base64!!!'}]}},
            {'kind': 'harness_note', 'body': {'content': [], 'topic': 'goal', 'event': 'not_a_goal_event'}},
            {'kind': 'tool_call', 'body': {'call_id': '1', 'tool': 'structured_output', 'arguments': {'output': {'x': math.nan}}}},
        ]
        for payload in bad_entries:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    nt.entry_from_data(payload)

        with self.assertRaises(ValueError):
            nt.to_data(nt.Entry(body=nt.ToolCall(call_id='1', arguments=nt.StructuredOutputArgs(output=math.inf))))
        with self.assertRaises(TypeError):
            nt.to_data(nt.Entry(body='hello'))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            nt.to_data(nt.TextPart(text=None))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            nt.turn_to_data(nt.Turn(entries=None))  # type: ignore[arg-type]

    def test_normalizer_protocol_effects_and_relative_file_paths(self):
        """NormalizerProvider hooks must be observe in EFFECTS and NormalizedFile must reject paths escaping the harness home."""
        from multiverse.harnesses import types

        for hook in ('normalization_options', 'normalization_view', 'to_normalized', 'normalize_incremental', 'from_normalized'):
            self.assertEqual(types.EFFECTS[hook], 'observe')

        good = types.NormalizedFile(path='projects/-repo/abc.jsonl', content=b'{}\n')
        self.assertEqual(good.path, 'projects/-repo/abc.jsonl')
        boundary = types.NormalizedWriteBoundary(
            through='row-2',
            rows=(types.WrittenRowLink(native_row='row-1', turn_index=0, entry_index=0, turn_id='t1'),),
            state={'offset': 12},
        )
        write_res = types.NormalizeWriteResult(native_id='sess-1', files=(good,), written=boundary)
        self.assertEqual(write_res.written.through, 'row-2')
        inc = types.NormalizeIncrementalResult(
            rewinds=(types.NormalizedRewind(cut_after_row='row-1', off_rows=('row-2',)),),
            rows=(types.NormalizedRowRecord(native_row='row-3', turn_id='t1', entries=()),),
            updates=(types.NormalizedEntryUpdate(
                native_row='row-1', part_index=None, caused_by_row='row-3',
                entry=nt.Entry(body=nt.Text(parts=())),
            ),),
            turns=(types.NormalizedTurnMeta(
                id='t1', started_at='2026-12-13T00:00:00Z', ended_at='2026-12-13T00:00:05Z',
                end_state='finished', clear=('end_reason',), caused_by_row='row-3',
            ),),
            matched_rows=('row-0',),
            state={'cursor': 'row-3'},
        )
        self.assertEqual(inc.rewinds[0].off_rows, ('row-2',))
        self.assertEqual(inc.rows[0].native_row, 'row-3')
        self.assertEqual(inc.turns[0].clear, ('end_reason',))
        for bad_path in ('', '/abs/path', '../escape', 'a/../b', 'a/./b', 'a\\b', 'a\x00b'):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    types.NormalizedFile(path=bad_path, content=b'x')
        with self.assertRaises(TypeError):
            types.NormalizedFile(path='a.db', content='not-bytes')  # type: ignore[arg-type]

        opts = types.RunOptions(supported=True, normalized_schemas=(1,), normalized_media=True)
        self.assertEqual(opts.normalized_schemas, (1,))
        self.assertTrue(opts.normalized_media)


if __name__ == '__main__':
    unittest.main()
