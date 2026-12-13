# Design records

These pages record decisions, rationale and detailed contracts for maintainers. They aren't user docs, and they may describe history. For how things work today, start at the [docs index](../README.md).

| Record | Covers |
| --- | --- |
| [harness-adapters.md](harness-adapters.md) | The full adapter contract: native services, sessions and attachments, delivery states, bridge resume permissions, Codex recovery, the Claude bridge |
| [session-isolation.md](session-isolation.md) | Launch identity, pane ownership and session binding, and the limits of those checks |
| [session-lineage.md](session-lineage.md) | How an agent follows native session changes such as Claude's `/clear`, and the lineage it records |
| [shared-conversations.md](shared-conversations.md) | Agent identity in shared Codex conversations, the command boundary, attachment cleanup and native refusals |
| [future-work.md](future-work.md) | Agreed ideas that are not scheduled yet |
| [transcript-protocols.md](transcript-protocols.md) | How plugins read an agent's conversation (API 1.13): cursors and generations, labels, history and context, turns, and what a harness adapter provides for them |
| [transcript-normalization.md](transcript-normalization.md) | One harness-neutral form for a conversation (schema version 1): turns and entries, what is read from and written to each harness, Codex Code Mode, media, the stored transcript, and the API |
| [normalized-tools.md](normalized-tools.md) | The normalized tool catalog: each tool's arguments and result, how each harness writes it, the fallback for other tools, and interrupted calls |
| [harness-commands.md](harness-commands.md) | How mv2 runs a harness's own command in a running agent (`mv2 slash`): which commands run, waiting, the result, what mv2 records, and what an adapter provides |
| [waiting-prompts.md](waiting-prompts.md) | How mv2 reads and answers the prompts an agent waits on (`mv2 answer`): who may answer, stale answers, outcomes, and what an adapter provides |
| [queued-prompts.md](queued-prompts.md) | Which of mv2's messages a harness holds for an agent, and why an agent's send is refused while the recipient's follow-ups to it are still queued |
| [observed-model.md](observed-model.md) | The model and effort a running session reports for its latest turn, and the Model cell's rules |
| [rename-retire.md](rename-retire.md) | Renaming and retiring agents (`mv2 rename`, `mv2 retire`): what's stored, who may message a retired agent, successors and the hand-off skill, the harness's own session name |
| [plugins.md](plugins.md) | The plugin system's design: discovery, trust, settings, the API and its versions, harness extensions, the event journal and host, and moving compaction into a plugin |
| [codex-plugins.md](codex-plugins.md) | The Codex investigation behind the plugin design's Codex section: what 0.159.3 and 0.162.1 support, the launch contribution, and the full inventory of config keys |

Tree compaction's design lives with the plugin, in `plugins/compaction/docs/compaction.md`.
