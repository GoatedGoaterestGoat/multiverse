# Future work

Ideas that have been discussed and agreed on but are not scheduled yet. Each entry says what it is, why it is wanted, and what is known about it. When an item is scheduled, it moves to a design doc or a PR and leaves this list.

## Plugins

- **Sandboxed plugins.** Plugin code runs inside mv2's processes, so effect classes and permissions are enforced only at mv2's API, plus a best-effort Python audit hook that is not a security boundary. Real isolation means running plugins in separate, sandboxed processes that reach mv2 only through an API. The plugin host's worker processes are the starting point. Until then, trust (`mv2 plugins trust`) is the security line.
- **Numeric spend caps.** Access levels (observe, spend, act) are the main control. A cap on how much a plugin may spend (runs per hour, tokens, money) can be added later if someone needs it.
- **Startup cost.** Built-in commands read plugin manifests only, never plugin code or the trust hash. When last measured, after PR #20, they cost 20 to 30 ms more than with plugins off, measured with a 47 MB universe plugin. Agents call `send` and `report` constantly, so keep measuring it.

## Harness adapter protocols

The transcript protocols (reading rows by cursor, labels, turns, model metadata, the one-shot run) are designed in their own document, [transcript-protocols.md](transcript-protocols.md), and provide reading and model metadata for Claude and Codex, and the one-shot run for both.

- **Provider routing for per-agent runs, with per-agent models and checks.** A one-shot run for an agent replays its recorded storage, but which provider it reaches (Anthropic, Bedrock, Vertex) comes from the process running it, since launches don't record those variables. Record the routing variables at launch (never keys or tokens), and answer `models()` and `check()` for an agent from them.
- **Pi reading, model metadata and one-shot runs.** Pi still needs providers for these transcript protocols.
- **Install by seeding a new session.** A generic fallback for harnesses without an in-process compaction hook: start a new session from the compacted rows and rebind the agent to it. It costs a restart and the agent's in-memory state.
- **Interrupt:** stop the current turn without ending the session. Today the only option is kill.
- **Native compaction trigger:** ask the harness to compact now, where it supports it.
- **Fork:** start a new agent from another agent's conversation so far.
- **Switching model or effort mid-session.** `mv2 set-model` saves the choice for the agent's next resume. Changing it in a running session needs the harness's own command, which differs between harnesses.

## Normalized transcripts

The harness-neutral transcript, its stored copy and the session writers are designed in [transcript-normalization.md](transcript-normalization.md), which also lists their current limits.

- **Row-level liveness of the stored transcript.** The plugin host normalizes a conversation once per finished turn. Watching the transcript file and normalizing rows as they are written would let a plugin follow a turn while it runs. Wanted when the remote control plugin is reworked. It needs no change to the schema or the store.
- **Starting an agent on a written session.** A writer builds a session of another harness from a normalized transcript, and today only a plugin can ask for one. Installing that session into the harness's home and starting an agent on it would let a person move an agent from one harness to another.
- **Tree compaction on the normalized transcript.** The compaction plugin reads Claude's rows directly. Porting it to the normalized transcript would bring it to Codex and Antigravity CLI.
- **mv2 commands for harness-only tools.** A schedule, a watch and a notification exist as tools in some harnesses only, so a written session can only describe them. `mv2 schedule`, a watch command and `mv2 notify` would give every harness the same thing to call.

## Harnesses

- **Following a Codex terminal's actual selection.** mv2 follows Codex's explicit navigation requests (`/new`, `/clear`, `/resume`) once Codex accepts them; a terminal that then fails to load the chosen history stays on the old thread unnoticed. Following the view itself needs a Codex event that says which thread a terminal shows.
- **Plugin worker liveness outside tmux.** Covered in PR #20 by workers checking their parent. Revisit if the host ever runs without tmux by design.
