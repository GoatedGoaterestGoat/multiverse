# Normalized tools

The tool catalog of the [normalized transcript](transcript-normalization.md): one entry per normalized tool, with its arguments, its result and how each harness writes it. This is catalog version 1.

The catalog was designed against Claude Code 2.1.337 to 2.1.358, Codex 0.174.0 to 0.180.0 and Antigravity CLI 1.5.25 to 1.6.7. A harness version check compares each harness's tool list with this page ([version checks](transcript-normalization.md#version-checks)).

## Conventions

- **Native** means the call is written as the target harness's own tool, with the result rebuilt in that harness's own result text.
- **Foreign pair** means the call and its result are written as a tool pair under the normalized tool's name, with every argument and the readable result. No note is added to explain it.
- **`lost`** means the conversion records, in its `lost` list, a value the target could not carry. The normalized transcript keeps the value.
- Every argument is optional unless marked required. An unset argument is `None`, never a filled-in default.
- Every result is `ToolResult(content, detail)`. `content` is the payload as an ordered list of parts. `detail` is the typed record named in each entry below.
- A result that carries an interruption record may have no `detail`.
- Every `detail.outcome` list also includes `error` (the tool failed; `content` holds the error text) and `raw` (the reader could not parse the native result; `content` holds its text). The entries below list only the other values.
- `content` is empty on a clean success that each harness words itself, such as "file written".
- Any result can also carry the [interruption record](#interrupted-rejected-and-timed-out-calls).
- A writer that must split one normalized call into several native calls derives their call IDs from the original: `<base>_0`, `<base>_1` and so on, never the bare `<base>`, limited to `[a-zA-Z0-9_-]` and 64 characters, and unique across the transcript.

## Files and shell

### `shell`

Covers Claude `Bash` and `PowerShell`, Codex `exec_command` and the older `local_shell_call`, and Antigravity `run_command`. Legacy Antigravity `grep_search`, `find_by_name`, `list_dir` and `sed_file`, and Claude `Grep` and `Glob`, are read one way into `shell` as the equivalent `rg`, `find`, `ls` or `sed` command.

- **Arguments:** `command` (required), `description`, `cwd`, `shell`, `login`, `tty`, `timeout_ms`, `wait_ms_before_async`, `notification_timeout_s`, `background`, `daemon`, `environment_id`, `max_output_tokens`, `sandbox_mode`, `justification`, `prefix_rule`, `additional_permissions`.
- **`cwd`** is a folder the agent set on this one call (Codex `workdir`). It stays unset for Claude and Antigravity. Written into Claude or Antigravity, it becomes a `cd <cwd> && ` prefix. It is not the agent's default folder, which is recorded on the entry and never written as a prefix.
- **`tty`** is unset for Claude, `True` for Antigravity, and as written for Codex.
- **Timing** stays in separate fields: `timeout_ms` is a hard kill, `wait_ms_before_async` is how long the call blocks before going to the background (Codex `yield_time_ms`, Antigravity `WaitMsBeforeAsync`), `notification_timeout_s` is Antigravity's, `background` is Claude's, `daemon` is Antigravity's.
- **`sandbox_mode`** is the source's own word, except that a call run outside the sandbox is always `require_escalated`.
- **Result (`ShellDetail`):** `state` in place of `outcome` (completed, running, killed, timed_out, error, raw), `exit_code`, `signal`, `task_id`, `output_file_path`, `truncated`, `original_size_bytes`, `original_token_count`, `wall_time_ms`, `chunk_id`, `cwd_reset_to`. `content` is the command's output. `output_file_path` is set only when a real file exists. A command that ran and exited non-zero is `completed` with its `exit_code`; `error` is a command that never ran.

### `task_control`

Covers Claude `GetTask` and `TaskStop`, Codex `write_stdin` and the Code Mode `wait`, and Antigravity `manage_task`.

- **Arguments:** `action` (required: `poll`, `send_input`, `kill`, `list`), `task_id`, `input`, `wait_ms`, `max_output_tokens`, `script` (the task is a Code Mode script).
- **Result (`TaskControlDetail`):** `outcome` (ok, not_running, and for a script terminated and failed), `state`, `exit_code`, `tasks` (for `list`). `content` is the task's output since the last poll. `not_running` is a `kill` of a task that had already finished.

| Action | Claude | Codex | Antigravity |
| --- | --- | --- | --- |
| `poll` | `GetTask` | `write_stdin` with no input; `wait` for a script | `manage_task` status |
| `send_input` | foreign pair | `write_stdin` with input | `manage_task` send_input |
| `kill` | `TaskStop` | `write_stdin` with Ctrl-C for a shell; `wait` with `terminate` for a script; foreign pair otherwise | `manage_task` kill |
| `list` | foreign pair | foreign pair | `manage_task` list |

A `poll` that returned output from a command still running is a foreign pair on Claude, whose `GetTask` holds no output until the command ends.

A Claude `TaskStop` is read as `stop_agent` when it stopped an agent, and as `task_control` otherwise.

### `read_file`

Covers Claude `Read`, Antigravity `read_file` and Codex `view_image`. A Codex shell read stays `shell`.

- **Arguments:** `path` (required), `start_line`, `end_line`, `byte_offset` (Antigravity), `pages` (Claude PDF page range), `allow_large` (Claude), `image_detail` (Codex), `environment_id` (Codex).
- **Result (`ReadFileDetail`):** `outcome` (ok, unchanged), `start_line`, `end_line`, `total_lines`, `empty`, `truncated`, `byte_offset`, `byte_end`, `total_bytes`, and for a read with a `byte_offset`, `first_line` (the line the returned text starts in) and `starts_mid_line`. `content` is the file's text without line numbers, or image, file and text parts for media.
- **Into Codex:** an image read is `view_image`; a text read is a shell `nl -ba` call with numbered output; a raw PDF is a foreign pair with a note of its path and size, and `lost`.
- **`byte_offset`** set: a shell call on Claude and Codex.
- **`unchanged`** is Claude answering a repeated read with no file text. `content` is empty, and each writer words it itself.
- **Claude page images** (`pages`): a foreign pair on Codex and Antigravity that keeps every page image.
- A raw PDF is native between Claude and Antigravity.

### `write_file`

Covers Claude `Write`, a successful Claude `Edit` with an empty `old_string`, Antigravity `write_file`, and a Codex `apply_patch` that adds one file or only appends lines to one file.

- **Arguments:** `path` (required), `content` (required), `overwrite`, `append`, `artifact_metadata` (Antigravity), `environment_id` (Codex).
- **Result (`WriteFileDetail`):** `outcome` (created, updated, appended, staged), `staged_wording`, `user_modified`, `wall_time_ms`, `request_feedback`.
- **`overwrite`** set to false is a write that must not replace a file. Claude and Codex have no form for it, so it is named in `lost`.
- **`append`** into Claude is a shell append. Into Codex it is an `apply_patch` when the content ends with a newline, and a shell `printf` otherwise, so the bytes are exact.

### `edit_file`

Covers Claude `Edit`, Antigravity `edit_file` (one edit or a batch), and a Codex `apply_patch` that updates one file without moving it.

- **Arguments:** `path` (required), `edits` (required; each `old_string`, `new_string`, and for Codex `context_hint` and `at_eof`), `replace_all`, `artifact_metadata`, `environment_id`.
- **Result (`EditFileDetail`):** `outcome` (updated, staged), `diff_hunks` (whole-line hunks), `additions`, `deletions`, `replacement_count`, `user_modified`, `stale_recovered`, `content_not_in_context`, `staged_wording`, `wall_time_ms`, `request_feedback`.
- **Into Codex:** the patch is built from `diff_hunks`. Without them, aligned multi-line edits are diffed; a mid-line or `replace_all` edit is a foreign pair.
- **Into Claude:** several edits become several `Edit` calls in one assistant response.

### `patch_files`

Covers the Codex `apply_patch` forms that are not one write or one edit: delete, move, several files, and a patch that failed to parse.

- **Arguments:** `operations` (ordered: add with `path` and `content`; delete with `path`; update with `path`, `move_to` and hunks of `lines`, `context_hint`, `at_eof`), `environment_id`, `raw_patch` (an unparseable patch).
- **Result (`PatchFilesDetail`):** `outcome` (applied), `wall_time_ms`.
- **Codex:** exact.
- **Into Claude and Antigravity, on success:** split in order into a write per add, a shell `rm --` per delete, a shell `mv --` per move, and an edit per update.
- **On failure:** one failed delete or move is one failing shell call; anything larger is a foreign pair.

### `edit_notebook`

Covers Claude `NotebookEdit`. A foreign pair on Codex and Antigravity.

- **Arguments:** `path` (required), `cell_id`, `new_source` (required), `cell_type` (code, markdown), `edit_mode` (replace, insert, delete).
- **Result:** `outcome` (ok), `old_source`, `language`, `cell_id` (a new cell's ID).

### `enter_worktree` and `exit_worktree`

Cover Claude `EnterWorktree` and `ExitWorktree`.

- **`enter_worktree`:** arguments `name`, `path`; result `outcome` (entered), `created`, `worktree_path`, `branch`.
- **`exit_worktree`:** arguments `action` (keep, remove), `discard_changes`; result `outcome` (exited, refused), `original_dir`, `worktree_path`, `branch`, `discarded_files`, `discarded_commits`.
- After a removal that succeeded, `branch` names only a branch that was deleted with the worktree.
  Claude's record says so from 2.1.358 on. Before that, such a removal has no `branch`.
- **`refused`** also covers a removal the harness tried and could not do. `discarded_files` and `discarded_commits` count only what was really discarded. A refused exit still names its `worktree_path` and `branch`, so another harness can write the failing command.
- **Into Codex and Antigravity:** creating a worktree is a shell `git worktree add <worktree_path> -b <branch>`. Removing one is `git worktree remove <worktree_path>` (with `--force` when changes were discarded) and `git branch -D <branch>`. A refused removal is the same command failing.
- Entering an existing worktree, and leaving with `keep`, change nothing on disk. They are foreign pairs.
- A `git worktree` command in a Codex or Antigravity transcript stays `shell`.

## Web

### `web_search`

Covers Claude `WebSearch`, Antigravity `search_web`, Codex's hosted search call, and a Codex `web.run` that only searches.

- **Arguments:** `query` (required), `queries`, `allowed_domains`, `blocked_domains`, `mode` (standard, extended), `recency`, `response_length`, `hosted_opaque` (the hosted Codex item, for Codex round trips).
- **Result (`WebSearchDetail`):** `outcome` (ok, missing), `sources` (title and URL), `duration_ms`, `search_count`, `plain_page_text`, `has_redirect_urls`. `content` is the summary text.
- **Into Antigravity:** one allowed domain is its `domain`; several fold into the query as `site:` terms, and blocked ones as `-site:`.
- **Into Codex:** `web.run` when the target has standalone web search on and web search enabled; otherwise a foreign pair.
- **A hosted Codex search has no stored result.** Into Claude and Antigravity it is a native search call whose result says the result was lost and to see the reply or search again, with `lost`.

### `web_fetch`

Covers Claude `WebFetch`, Codex's hosted open-page and find-in-page calls, and legacy Antigravity `read_url_content`.

- **Arguments:** `url` (required), `prompt`, `find_pattern`, `offset`, `hosted_opaque`.
- **Result (`WebFetchDetail`):** `outcome` (ok, redirect, http_error, missing), `status_code`, `status_text`, `resolved_url`, `title`, `content_mode` (summary, raw, saved_file), `bytes_size`, `duration_ms`, `saved_path`.
- **Claude:** native. A fetch from Codex or legacy Antigravity is written with an empty prompt, or a "find" prompt.
- **Codex and Antigravity:** a foreign pair, except Codex's own hosted items, which are restored.

## The user

### `ask_question`

Covers Claude `AskUserQuestion`, Codex `request_user_input` and Antigravity `ask_question`. Native on all three.

- **Arguments:** `questions` (required; each `question`, `options` of `label`, `description`, `preview`, and `id`, `header`, `multi_select`, `kind`, `description`, `is_secret`).
- **Result (`AskQuestionDetail`):** `outcome` (answered, timeout, follow_up), `answers` (each `question_index`, `question_id`, `selected`, `free_text`, `note`, `skipped`, `selected_preview`), `free_response`, `afk_timeout_ms`.
- **Into Antigravity:** an option is `label — description`; headers and IDs are dropped. After a timeout or a follow-up, the answers given so far are kept and open questions are marked as such.
- **From Antigravity:** headers `Q1`, `Q2` and IDs `q1`, `q2` are made up, since Claude and Codex require them.
- **Into Codex:** several selected labels are joined, and `multi_select` is `lost`.

### `ask_question_async`

Covers Codex `request_user_input_async`, a question that does not stop the turn. A foreign pair on Claude and Antigravity. The reply arrives later as a [prompt](transcript-normalization.md#prompts).

- **Arguments:** `questions` (required; each `title` and optional plain-text `options`).
- **Result:** `outcome` (accepted).

### `message_user`

Covers Claude `SendUserMessage` and Codex `send_message_to_user_async`. A foreign pair on Antigravity.

- **Arguments:** `message` (required).
- **Result:** `outcome` (delivered), `sent_at`.

### `notify_user`

Covers Claude `PushNotification`. A foreign pair on Codex and Antigravity.

- **Arguments:** `message` (required), `proactive`.
- **Result:** `outcome` (sent, not_sent), `local_sent`, `push_sent`, `not_sent_reason`, `sent_at`. `not_sent` is a normal outcome.

## Planning

### `update_checklist`

Covers Claude `TodoWrite`, Codex `update_plan` and Antigravity `update_steps`. Native on all three; `TodoWrite` is written even where Claude no longer declares it.

- **Arguments:** `items` (required; each `title`, `status` of pending, in_progress, completed, skipped, failed, and `active_form`), `explanation` (Codex).
- **Result:** `outcome` (ok).
- Antigravity's `skipped` and `failed` are written elsewhere as completed and pending, with a `[skipped]` or `[failed]` prefix and `lost`.

### `task_board`

Covers Claude `TaskCreate`, `TaskUpdate`, `TaskGet` and `TaskList`. A foreign pair on Codex and Antigravity.

- **Arguments:** `action` (required: create, update, get, list), `task_id`, `subject`, `description`, `active_form`, `status` (pending, in_progress, completed, deleted), `add_blocks`, `add_blocked_by`, `owner`, `metadata`.
- **Result (`TaskBoardDetail`):** `outcome` (ok, not_found, refused), `task_id`, `task`, `tasks`, `updated_fields`, `status_change`, `app_keeps_statuses`.

### `plan_mode`

Covers Claude `EnterPlanMode` and `ExitPlanMode`, and Antigravity `enter_plan_mode` and `exit_plan_mode` (written even where they are not declared). A foreign pair on Codex.

- **Arguments:** `action` (required: enter, exit), `plan`, `file_path`, `reason`, `allowed_prompts`.
- **Result (`PlanModeDetail`):** `outcome` (entered, approved, edited, submitted, exited, rejected), `plan_was_edited`, `is_agent`, `awaiting_leader_approval`, `request_id`.

### `set_goal`, `get_goal`, `update_goal`

Cover Claude `SetGoal`, `GetGoal` and `PauseGoal`, and Codex `create_goal`, `get_goal` and `update_goal`. Foreign pairs on Antigravity.

- **`set_goal`:** arguments `objective` (required), `token_budget` (Codex), `ask_user` (Claude). Result `outcome` (set, proposed, refused), `goal`, `remaining_tokens`.
- **`get_goal`:** no arguments. Result `outcome` (ok), `goal`, `last_reason` (Claude), `remaining_tokens` (Codex).
- **`update_goal`:** arguments `status` (required: paused, blocked, complete), `reason` (Claude). Result `outcome` (ok, no_goal), `goal`, `remaining_tokens`, `completion_report`.
- **`goal`** holds `objective`, `status` (as the source spelled it), `token_budget`, `tokens_used`, `time_used_seconds`, `created_at`, `updated_at`.
- Values the other harness lacks are dropped with `lost`. A Codex status Claude lacks is written as paused, with `lost`. A Codex `complete` is a foreign pair on Claude, as the new status and in a result: Claude's model cannot complete a goal, and its result would call a finished one paused.

## Subagents and messaging

### `spawn_agent`

Covers Claude `Agent` (and the older `Task`), Codex `spawn_agent` in all three of its versions, and Antigravity `invoke_subagent`. Native on all three.

- **Arguments:** `prompt`, `prompt_opaque` (an encrypted Codex prompt), `prompt_parts`, `label`, `name`, `agent_type`, `model`, `effort`, `service_tier`, `fork_context`, `isolation` (none, worktree, shared, remote), `background`, `count`, `environment_ids` (Codex: the environments the child may use).
- **`background`** is as Claude wrote it, unset when Claude omitted it, and `True` for Codex and Antigravity. A Codex or Antigravity spawn written into Claude sets it explicitly.
- **Result (`SpawnAgentDetail`):** `outcome` (completed, launched, waiting_permission), `agents` (each `agent_id`, `name`, `nickname`, `output_file_path`, `workspace_paths`, `workspace_branch`, `session_url`), `usage`. `content` is the subagent's answer on `completed`.
- **Into Codex:** always the V1 call, which takes a readable prompt.
- **An encrypted Codex prompt** is restored only into Codex with the same account and provider. Elsewhere the prompt is "Task text lost in transcript; see the surrounding messages for what this agent was asked to do." with `lost`. A prompt Codex stored readable is read as text.
- **A Claude foreground spawn** (`completed`) into Codex or Antigravity is that harness's launch notice, followed by a [task notice](transcript-normalization.md#task_notice) carrying the answer.
- `model` and `effort` are dropped with `lost` across harnesses.

### `send_agent_message`

Covers Claude `SendMessage`; Codex `send_message`, `followup_task` and the V1 `send_input`; and Antigravity `send_message`.

- **Arguments:** `to`, `broadcast` (children; Antigravity), `message`, `message_opaque`, `message_parts`, `message_object` (Claude's structured form), `summary`, `notify_when_idle`, `wake`, `interrupt`.
- **Result (`SendAgentMessageDetail`):** `outcome` (sent, resumed, queued, replied, partial, failed), `recipient`, `resumed_agent_id`, `revived_agent_id`, `submission_id`, `delivered_to`, `failed_to`.
- **Into Codex:** the V1 `send_input`. An encrypted message follows the `spawn_agent` rule.
- A broadcast is a foreign pair on Claude and Codex.

### `list_agents`

Covers Claude `ListAgents`, Codex `list_agents` and Antigravity `manage_subagents` (list, list_peers).

- **Arguments:** `scope` (children, peers), `query`, `channel`, `cursor`, `path_prefix`.
- **Result (`ListAgentsDetail`):** `outcome` (ok), `agents` (each `id`, `name`, `ref`, `type`, `group`, `state`, `state_detail`, `last_activity_at`, `transcript_path`), `notes`.

### `stop_agent`

Covers a Claude `TaskStop` that stopped an agent; Codex `stop_agent`, `interrupt_agent` and `close_agent`; and Antigravity `manage_subagents` (kill, kill_all).

- **Arguments:** `targets`, `all`, `mode` (stop, interrupt, close; which Codex tool).
- **Result (`StopAgentDetail`):** `outcome` (stopped, unconfirmed, none_active, partial), `previous_status`, `description`, `stopped_count`, `stopped_names`.
- **Into Codex:** the V1 `close_agent`. Several targets are one call each on Claude and Codex. `all` is a foreign pair on Claude and Codex.

### `wait_agent`

Covers Codex `wait_agent`. A foreign pair on Claude and Antigravity.

- **Arguments:** `targets`, `timeout_ms`.
- **Result (`WaitAgentDetail`):** `outcome` (finished, activity, interrupted, timed_out), `statuses`, `timeout_clamped_to_ms`.

### `define_agent_type`

Covers Antigravity `define_subagent`. A foreign pair on Claude and Codex.

- **Arguments:** `name`, `description`, `system_prompt`, `enable_write_tools`, `enable_subagent_tools`, `enable_mcp_tools`.
- **Result:** `outcome` (defined).
- Written back into Antigravity, it keeps the step's compiled agent configuration, so later spawns of that type resolve.

Codex's V1 `resume_agent` has no normalized tool. Its call and result are dropped on read, with `lost`.

## MCP

### `mcp_call`

Covers every call of an MCP server's tool: Claude `mcp__<server>__<tool>`, a Codex namespaced call, and Antigravity `mcp_<server>_<tool>` or `call_mcp_tool`.

- **Arguments:** `server`, `tool`, `arguments`, `raw_arguments` (an argument string Codex could not parse), `arguments_opaque` (arguments Codex stored encrypted), `indirect` (Antigravity `call_mcp_tool`), `environment_id`, `connector_id`, `connector_name` (Codex Apps).
- **Encrypted arguments** follow the `spawn_agent` rule: restored only into Codex with the same account and provider. Elsewhere the call is written with no arguments, with `lost`.
- **The written name follows the target.** A writer builds the native name from `server` and `tool` by the target session's own rules and settings. How the history spelled the name is not stored. A Codex Apps call uses the connector's name as the server part on Claude and Antigravity.
- **`content`** keeps the server's items as separate parts: text, images, audio, embedded resources (`ResourcePart`: URI, type, and text, data or a saved path) and resource links (`ResourceLinkPart`: URI, name, description, type).
- **Result (`McpCallDetail`):** `outcome` (ok, tool_error, backgrounded), `duration_ms`, `structured_content`, `meta` (the server's `_meta`), `app_view` (opaque display data, used only by its source harness), `truncated`, `saved_path`, `original_size`, `idle`, and for a backgrounded call `task_id`, `server_task_id`, `server_note`, `log_path`.
- **`tool_error`** is a server that answered with an error; `error` is a call that itself failed. Antigravity stores both the same way, so its reader tells them apart only by its own known failure texts.
- **`duration_ms`** is unset for Claude, which stores none. The Codex writer rebuilds its wall-time header from it.
- **Antigravity** joins text items, and cannot write resource links or audio; those are left out with `lost`. Structured content with no text is written as text.
- **A backgrounded call** is native on Claude and Antigravity. On Codex it is a native call with a neutral "still running" result.
- **An encrypted Codex result item** is an opaque part, restored only for the same account. Elsewhere it reads "Result lost in transcript; call the tool again if you need it." with `lost`.

### MCP resources

| Tool | Covers | Arguments | Result |
| --- | --- | --- | --- |
| `mcp_list_resources` | Claude `ListMcpResourcesTool`, Codex `list_mcp_resources`, Antigravity `list_resources` | `server`, `cursor`, `environment_id` | `outcome` (ok), `resources` (each `server`, `uri`, `name`, `description`, `mime_type`, `title`, `size`), `next_cursor` |
| `mcp_read_resource` | Claude `ReadMcpResourceTool`, Codex `read_mcp_resource`, Antigravity `read_resource` | `server`, `uri`, `environment_id` | `outcome` (ok), `meta`, `truncated`, `saved_path`; `content` is one `ResourcePart` per piece |
| `mcp_list_resource_templates` | Codex only | `server`, `cursor`, `environment_id` | `outcome` (ok), `templates`, `next_cursor` |
| `mcp_read_resource_dir` | Claude only | `server`, `uri` | `outcome` (ok), `resources`, `left_out` |

Antigravity must name a server. A list of all servers is written there as one `list_resources` call per server in the result, and as a foreign pair when the result names none.

### Claude's own MCP tools

Each is native on Claude and a foreign pair on Codex and Antigravity.

| Tool | Covers |
| --- | --- |
| `mcp_authenticate` | `mcp__<server>__authenticate` and `complete_authentication`. These two names are never read as `mcp_call`. Arguments `server`, `action` (start, complete), `callback_url` |
| `mcp_enable` | the `enable__mcp__*` tools and `request_computer`. Arguments `family`, `task`; the result is a message |
| `mcp_task_control` | `McpTaskCheck`, `McpTaskResumePolling`, `McpTaskShowQuestion`. Arguments `action`, `task_id`; the result is a message |
| `mcp_wait_for_servers` | `WaitForMcpServers`. Argument `servers`; the result lists servers by state |
| `mcp_refresh_tools` | `RefreshMcpTools` |
| `mcp_registry` | `SearchMcpRegistry`, `ListConnectors`, `SuggestConnectors` |

## Scheduling, time and waiting

### `schedule_prompt`

Covers Claude `ScheduleWakeup` and `CronCreate`, and Antigravity `schedule`. A foreign pair on Codex.

- **Arguments:** `prompt` (required), exactly one of `delay_seconds` and `cron`, `recurring`, `max_iterations`, `end_early_on`, `outlive_task`, `exact_timing`, `reason`, `quiet`, `replaces` (the pending wake-up this call replaced).
- **Result (`SchedulePromptDetail`):** `outcome` (scheduled, fired, completed, cancelled, cancelled_early), `schedule_id`, `next_fire_at`, `human_schedule`, `expires_after_ms`, `clamped_delay_seconds`, `iterations`, `cancelled_by`, `log_path`.
- A Claude wake-up and an Antigravity timer map to each other. So do a recurring Claude cron job and an Antigravity cron. A one-shot Claude cron job is an Antigravity cron limited to one firing.
- On Antigravity, a result that holds only a duration means the timer fired, when its step is `DONE` and has a task ID.
- **An Antigravity timer into Claude** is a `ScheduleWakeup` only when it is the one timer pending and its delay is 60 seconds to an hour; otherwise it is a one-shot `CronCreate`.
- **`replaces`** into Antigravity: the replaced timer is cancelled first, then the new one is scheduled.

### `cancel_schedule`

Covers Claude `CronDelete` and a `ScheduleWakeup` with `stop`, and an Antigravity `manage_task` kill of a task a schedule call created. A foreign pair on Codex.

- **Arguments:** `schedule_id`, `all_pending`.
- **Result:** `outcome` (cancelled, none_pending, not_found, not_running), `cancelled_count`.

A writer walks the transcript once and keeps a table of schedules: each one's ID, how it was written, and whether it is still pending. The table decides the native form of a cancel. When it cannot tell, the Claude writer writes `CronDelete`.

A schedule still pending at the end of the transcript is written as pending, so it keeps running in a harness that restarts schedules from its history, as Claude does for cron jobs. A job that a row of Claude's own says has ended, as when the person stopped it on leaving Claude, is written as ended, so it doesn't start again. After a compaction of Claude's own, mv2 writes such a job as ended only, where Claude also lists it as a task; both stop it.

A Claude cron job is cleared from the table when Claude's own record lists it as ended, when it is deleted, when a one-shot fires, or after 30 days. A restart does not clear it. A wake-up is also cleared at any sign of a restart.

### `list_schedules`

Covers Claude `CronList`. A foreign pair on Codex.

- **Arguments:** none.
- **Result:** `outcome` (ok), `schedules` (each `schedule_id`, `cron`, `human_schedule`, `prompt`, `recurring`, `next_fire_at`).
- **Into Antigravity:** `manage_task` with the action `list` and one extra argument, `Kind: schedules`, with the result in Antigravity's own list form. The same call reads back as `list_schedules`. A plain Antigravity list is `task_control`.

### `pause`

Covers Codex `clock.sleep`, and legacy Antigravity `wait` and `wait_5_seconds` (read only).

- **Arguments:** `duration_ms` (required).
- **Result:** `outcome` (completed, interrupted), `duration_ms`.
- **Into Claude:** a `Bash` call of a bare `sleep <n>`.
- **Into Antigravity:** up to 10 seconds, a foreground shell `sleep`. Longer, a backgrounded `sleep` followed at once by its "task finished" notice, which is how Antigravity stores a long sleep.
- **Read back:** only a foreground call of exactly `sleep <n>` that completed, or was cut short, is read as `pause`. A backgrounded, failed, refused or compound command stays `shell`.

### `current_time`

Covers Codex `clock.curr_time`.

- **Arguments:** none.
- **Result:** `outcome` (ok), `time` (UTC, as `YYYY-MM-DD HH:MM:SS UTC`; every reader keeps the ` UTC` and every writer writes it once).
- **Into Claude and Antigravity:** a shell call of exactly `date -u '+%Y-%m-%d %H:%M:%S UTC'`. Only that exact command with a clean result reads back as `current_time`.

### `monitor`

Covers Claude `Monitor`. A foreign pair on Codex and Antigravity.

- **Arguments:** `description`, `timeout_ms`, `command`, `websocket_url`, `websocket_protocols`.
- **Result:** `outcome` (started), `task_id`, `timeout_ms`.

### `cloud_schedule`

Covers Claude `RemoteTrigger`, written even where Claude does not declare it. A foreign pair on Codex and Antigravity.

- **Arguments:** `action`, `trigger_id`, `session_id`, `cursor`, `body` (opaque JSON).
- **Result:** `outcome` (ok), `status`.

## Memory

The memory tools are a family of their own, separate from `read_file` and `write_file`: their paths name documents in a store, not files.

| Tool | Covers | Arguments | Result |
| --- | --- | --- | --- |
| `memory_read` | Claude cloud `memory_read`, Codex `memories.read`, Antigravity `memory_read` | `path`, `store`, `start_line`, `max_lines` | `outcome` (ok, not_found, refused), `version`, `updated_at`, `store_kind`, `start_line`, `truncated`, `size_bytes`, `line_count`, `doc_type`, `description`, `pinned` |
| `memory_write` | Claude cloud `memory_write`, Codex `memories.add_ad_hoc_note`, Antigravity `memory_write` | `path`, `store`, `mode` (create, overwrite, patch), `content`, `old_text`, `new_text`, `expected_version`, `description`, `doc_type` | `outcome` (created, updated, conflict, missing, refused), `version`, `size_bytes`, `current_version`, `current_content`, `line_count`, `added_lines`, `removed_lines` |
| `memory_delete` | Antigravity `memory_delete` | `path`, `store`, `reason`, `expected_version` | `outcome` (deleted) |
| `memory_search` | Codex `memories.search`, Antigravity `memory_search` | `queries`, `store`, `path`, `doc_type`, `limit`, `match_mode`, `context_lines`, `case_sensitive`, `normalized`, `cursor` | `outcome` (ok), `matches` (each `path`, `store`, `text`, `line_number`, `matched_queries`, `doc_type`, `description`, `score`), `next_cursor`, `truncated` |
| `memory_list` | Claude cloud `memory_list`, Codex `memories.list` | `store`, `path`, `cursor`, `limit` | `outcome` (ok), `entries` (each `path`, `kind`, `size_bytes`, `updated_at`), `stores`, `next_cursor`, `truncated` |

| Target | Written as |
| --- | --- |
| Antigravity | its own memory tools. `memory_list` is `memory_search` with an extra `list: true` argument, which reads back as `memory_list` |
| Codex | its own `memories.*` tools. An overwrite, patch or delete is a foreign pair |
| Claude | regular calls on the session's memory folder, `~/.claude/projects/<project>/memory/<path>`: `Read`, `Write` for create and overwrite, `Edit` for a patch, and `Bash` for delete (`rm`), search and list (`ls`). A document of Antigravity's global scope goes under `global/` |
| Claude, for a call read from Claude's cloud memory | Claude's cloud memory tools |

A Claude `Read`, `Write` or `Edit` in a memory folder is a regular file call when read. It is not read back as a memory call.

## Other tools

### `load_skill`

Covers Claude `Skill`.

- **Arguments:** `name` (required), `args`.
- **Result:** `outcome` (loaded, forked, refused), `skill_dir`, `allowed_tools`, `reinvoked`, `agent_id`, `background`. `content` is the skill's text, which Claude stores in a separate hidden message.
- **Claude:** the call, its short result and the hidden message are rebuilt.
- **Into Antigravity:** a `read_file` of `<skill_dir>/SKILL.md`. **Into Codex:** a shell `cat` of it.
- A forked skill, a skill with no folder, and a call whose text cannot be found are foreign pairs on Codex and Antigravity.
- A read of a `SKILL.md` on Codex or Antigravity stays an ordinary read.

### `tool_search`

Covers Claude `ToolSearch` and Codex `tool_search`. A foreign pair on Antigravity.

- **Arguments:** `query`, `limit`.
- **Result:** `outcome` (ok), `tools` (each `name` and, from Codex, `definition`), `total_deferred`, `pending_servers`, `failed_servers`.
- **Into Codex:** an empty tool list, with the matched names in `lost`. **Into Claude:** tool references with the names converted; definitions are dropped with `lost`.

### `generate_image`

Covers Codex `image_gen.imagegen` and its older hosted form, and Antigravity `generate_image`. A foreign pair on Claude.

- **Arguments:** `prompt`, `reference_image_paths`, `name`, `aspect_ratio`, `transparent_background`, `include_recent_images`, `animated`, `hosted_opaque`.
- **Result:** `outcome` (ok), `saved_paths`, `hint`, `revised_prompt`. `content` is the image.

### `run_workflow`

Covers Claude `Workflow` (JavaScript) and Antigravity `run_workflow` (Python). Each is native only on its own harness. It is a foreign pair between Claude and Antigravity, whose scripts are not interchangeable, and on Codex.

- **Arguments:** `script`, `script_path`, `language`, `name`, `args`, `resume_run_id`, `working_dir`, `description`, `wait_ms_before_async`.
- **Result:** `outcome` (started, completed), `task_id`, `run_id`, `summary`, `script_path`, `transcript_dir`, `session_url`.

### `structured_output`

Covers Claude `StructuredOutput` and Antigravity `finish`. A foreign pair on Codex.

- **Arguments:** `output` (a JSON value).
- **Result:** `outcome` (ok).

### `run_script`

Covers a Codex Code Mode `exec` script. See [Codex Code Mode](transcript-normalization.md#codex-code-mode).

- **Arguments:** `source` (required), `yield_time_ms`, `max_output_tokens`.
- **Result:** `outcome` (completed, running, terminated, failed), `wall_time_ms`, `cell_id`. `content` is what the script printed.
- The entry also holds `actions`: the tool calls recorded inside the script, as ordinary normalized calls.

## The fallback: `other_tool`

`other_tool` carries every tool with no entry above. A tool the catalog does not know never fails a conversion and is never dropped.

- **Arguments:** `name` and `namespace` as the source wrote them, `arguments` (JSON, or raw text for a free-text tool).
- **Result:** `outcome` (ok). `content` is the result as stored.
- **`native`:** the original stored call and result, as an opaque payload tagged with its source harness.
- **Same harness:** the original is restored exactly.
- **Another harness:** a foreign pair under the original name. The writer renames it when the name is also a real tool of the target.

These tools are left to the fallback on purpose: Claude `LSP`, `Yield`, `Poll`, `wait`, `EndConversation`, `ReportFindings`, `SendUserFile`, `McpEvents` and `read_app_message`; Codex `notes.*`, `history.*`, `skills.*`, `codex_settings.*`, `environment_info` and `list_agent_models`; Antigravity's legacy notebook tools; plugin and skill store tools; claude.ai product tools; Codex `request_permissions` and `codex_tui.*`; and Antigravity's swarm, desktop and browser tools.

## Interrupted, rejected and timed-out calls

Any tool result can carry one interruption record.

| Field | Values |
| --- | --- |
| `kind` | cancelled, rejected, blocked, timed_out |
| `by` | user, rule, hook, safety, plugin, harness |
| `reason` | the rule's, hook's or check's explanation |
| `feedback` | what the user typed when rejecting |
| `started` | whether the call had begun and may have had effects |
| `timeout_ms` | the limit, for timed_out |

- A reader recognises its harness's own marks: Claude's row fields and fixed sentences, Codex's fixed lines, Antigravity's step status.
- A writer produces its harness's own form. The harness's sentence is never stored as text.
- `content` keeps only real output, such as a cancelled command's partial output.
- A timeout that is a normal result of a tool stays in that tool's own outcome: `shell`, `ask_question`, `wait_agent`.
- A call with no stored result is marked `unanswered`.
