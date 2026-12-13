---
name: coordination
description: Coordinate agents within a universe or across subverses.
---

Use `"$MV2_CLI" --help` for the CLI. Your current universe and identity are already in the environment.

Send messages with a quoted heredoc; stdin is read automatically when piped or redirected:

```sh
"$MV2_CLI" send AGENT --delivery follow-up <<'EOF'
Please inspect the current diff.
Keep quotes, apostrophes, $variables and `backticks` literal.
EOF
```

The quoted delimiter needs no escaping inside the message. Use a delimiter that does not occur alone on a message line. `--text` remains useful for short messages, `--file PATH` reads a file and `--stdin` explicitly reads stdin. Empty messages are errors.

- `spawn --name worker --harness codex --task 'initial prompt'` starts an independent agent. Add `--wait` to spawn or resume when a script must send immediately after launch; `--wait-timeout SECONDS` defaults to 60. Read the result; timeout leaves the launch running, so inspect it before retrying. Scripts can request the full record with `--json` and check `ready`/`ok`. Use `claude` for Claude Code or another name from the harness catalog.
- `list --recursive` finds agents in this universe and its descendants. Use `-u /absolute/universe/path` before a command to target another universe. Use the unique agent names shown by `list`; scripts can request full records with `--json`.
- `send AGENT` saves and attempts delivery, printing one short result without echoing your message. `send first,second,third` messages several agents, with one result each; failure for one does not block the others. Saved or accepted is not read or answered. `deliver AGENT --retry` retries definite failures; `deliver AGENT --check` checks uncertain sends and confirms accepted ones without sending again. Both print short results; `--json` keeps full machine records. Never blindly resend an uncertain message.
- Choose delivery explicitly; the CLI's default is `steer`.
  - Use `--delivery inbox-only` when both hold: (a) the recipient needn't act on the message; (b) none of your work waits on a reply. Expect inbox messages not to be read frequently. A background FYI is one example.
  - Use `--delivery follow-up` when both hold: (a) the recipient needs to act or your work needs a reply; (b) the message can wait until the current turn ends. A new task, a needed reply, or task results are examples. It arrives after the current turn, or at once if idle, and wakes stopped agents. A delivered follow-up arrives as a prompt. To await a follow-up reply, end your turn.
  - Use `--delivery steer` when both hold: (a) the message is relevant to the recipient's work at hand; (b) they need it before they finish that work. For example, cancel or stop their current task, change a requirement, or say “don't do X”. It arrives at the next safe pause so the recipient can use it in time.

  Keep asks short: the question plus only what is needed to answer. Put background and side notes in your notes, or inbox-only if both inbox-only tests pass.

  Status updates sent as steer or follow-up pile up on a lead and bury its own work and its questions to the user. Report your status with `report` instead; `list` and the dashboard show it. Put several updates in one message rather than sending each. Ask the user directly for decisions; don't ask another agent to relay your question or the answer.
- Steer/follow-up to a stopped or dormant Claude, Codex or Pi agent resumes its exact conversation with your message as the interactive starting prompt, including plain launches. If the recipient reports blocked on you, an inbox-only send upgrades to follow-up when supported. Focus still holds it. Starting with a message does not prove it was read. Further messages to a starting bridge stay saved and are delivered when ready; startup failures stay saved for explicit retry. A live plain session still reports native delivery unavailable. Check `capabilities --agent AGENT` for `wake` support.
- `inspect AGENT` captures its pane. `attach AGENT` opens its terminal. Use tmux detach to return.
- `resume AGENT` resumes a stopped or dormant agent in its saved native session. `kill AGENT` cancels native work, ends its process and removes its tmux wrapper; `stop AGENT` is an alias. Both work after the pane is gone to cancel surviving shared-server work, and report what was cancelled. Use shutdown only when appropriate. Live states progress through ending, stopped (wrapper retained) and dormant (wrapper gone).
- `inbox` prints unread inbox-only messages and undelivered steers or follow-ups as sender/content blocks and marks them read only after successful output. Inbox-only messages can wait until you finish the task at hand. Pages contain up to 50 messages; repeat until `No unread messages.` to drain them. `inbox --peek` leaves messages unread. `inbox --wait` waits for an unread inbox message; add `--timeout 30s` or `2m` to limit it. Timeout exits 1 without marking messages read. It cannot combine with history options. Native-delivered messages arrive directly with their sender and text. `inbox --all` browses readable history without consuming it; add `--last 20` or `--since 2h` (or an ISO timestamp) for recent messages. Together they filter by time, then select the newest messages and print them oldest first. A history message may still arrive natively. Scripts can use `--json`; cursor paging requires `--all --json --after CURSOR`.
- Use `focus` while waiting for the user's answer. Run mid-turn, it lasts through this turn and the next one. The next turn is normally the user's answer, so your question stays the last thing on their screen until they reply. Only the user can set a timed focus with `--for`. While you are focused, other agents' steer and follow-up messages to you wait in your inbox. When the focus ends, read them with `held`: they were sent for your current work, unlike other inbox messages, which can wait until you are done. Focus also holds a reply you are waiting for from an agent, so focus only when the user's answer should come first. `unfocus` ends the focus and says what waits. A question tool that waits for the answer within your turn needs no focus. A turn started when a background task finishes can end your focus. While background tasks are running, or if `focus` is refused because your harness reports no turns, use `focus --until-unfocus` and run `unfocus` once the user answers. To listen while you wait for the user, start `listen` before `focus`. You can change your own focus. The user can change anyone's. When `send` says a recipient is focused, your message is in its inbox. Do not resend it.

When you are done and waiting, run `"$MV2_CLI" listen` in a background shell. It exits for unread inbox-only messages or definite delivery failures. Run `"$MV2_CLI" inbox` to read them, then start listen again when you have dealt with them. If new work arrives meanwhile, stop that background shell and start it again when you are done and waiting.

- Report your own phase with `report --phase working|blocked|done --summary '...'`. The CLI prints one line such as `Reported working.` Only `done` adds the unread inbox count, for example `Reported done. You have 2 unread inbox messages.` Read those with `mv2 inbox` and address them before ending your turn. Use `report --phase blocked --blocked-on NAME` to name what you wait on (an agent, `user` or `self`). If the report reminds you about unread inbox messages from that agent, read them with `mv2 inbox`. Properties are self-reported. The TUI shows process observations separately.

- `update --check` fetches and checks the running mv2 source checkout; `update` fast-forwards its current branch from its upstream and syncs its environment with `uv sync --locked` when available. Tracked changes, missing upstreams and local commits are refused; no branch changes or stashing. Use `--json` for scripts. Running agents and the dashboard need relaunching to use the new code; `refresh --apply` updates installed universe template files.

Harness instructions live in `harnesses/<name>/`. If an adapter fails, inspect its manifest, docs and pane. Do not type into a pane based only on its window name. Match the recorded universe, agent and launch tags first. Avoid sending keys into an active model turn or an unknown shell.

Workflows are prompts. Read the selected workflow, delegate bounded work, review evidence, and choose the next step. No scheduler decides for you. A manager is an ordinary agent with an appropriate task.
