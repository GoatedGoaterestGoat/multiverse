# Universe commands

Create universes and subverses, choose templates and check a universe from a shell. For subverses in the dashboard and a full example, see [subverses](../use/subverses.md).

## Create a universe

```sh
mv2 init ~/my-project
mv2 init ~/my-project --template qa --name my-project
```

`init` installs a template into `DIRECTORY/.multiverse`, where `DIRECTORY` defaults to the current directory. It prints `Created universe NAME in PATH.` (`--json` prints the record) and refuses if a `.multiverse` is already there. Running `mv2` with no command, in a folder without a universe, does the same with the `base` template and then opens the dashboard. Neither command starts any agents.

## Choose which universe a command uses

| Where you run mv2 | Universe used |
| --- | --- |
| Inside an agent session | The agent's own universe |
| Anywhere else | The nearest `.multiverse/` in the current directory or a parent |
| With `-u PATH` | That universe or subverse, or the workspace containing its `.multiverse`; it must exist |

Put `-u` before the command: `mv2 -u ~/other-project/.multiverse list`.

An explicit `-u` path never falls back to an enclosing universe. An empty value, a missing path, an ordinary subfolder or an abandoned subverse is refused before the command runs or migrates settings. If the selected universe disappears during the command, later reads fail instead of switching to its parent. Without `-u`, discovery from the current directory or `MV2_UNIVERSE` still searches parent directories.

## Subverses

```sh
mv2 subverse review
mv2 subverse tests --template qa
mv2 subverse feature-x --workspace ~/worktrees/feature-x
mv2 -u .multiverse/subverses/review spawn --name reviewer --task 'Review the open PR.'
```

A subverse is a universe at `subverses/NAME/` with its own definitions, agents and view. `subverse` prints `Created subverse NAME in PATH.`; `--json` prints the record. It uses its parent's workspace unless `--workspace` points somewhere else, such as an existing Git worktree. mv2 doesn't create the worktree for you. A name can use letters, numbers, `_` and `-`, up to 64 characters.

Without `--template`, a subverse copies its immediate parent's template and current definition files, including local edits and deletions. These include harnesses, views, skills, workflows, prompts, commands, enabled plugins, plugin settings and `.gitignore`. Other template-managed files, such as report forms in `artifacts/`, are copied too. Generated artifacts, notes and plugin code not installed by a template are not copied.

The copy has fresh identity and empty agent state. Agents, inboxes, runtime records, plugin trust and secrets are never copied. Later parent edits do not flow into it. Plugin secrets use a separate store: a subverse without its own value reads its nearest parent's value live, independently of the copied settings.

When an enabled plugin's parent-local copy is absent in the new subverse, creation names it and shows how to review the subverse's plugin list. A same-named parent directory or link is enough to report a copy with an unreadable manifest. The copied switch keeps its setting. The notice also names any omitted plugin that the subverse requires for launches.

If the parent has a damaged `plugins.json`, `mv2 subverse` warns that it copied the file as-is. Repair the named copy before starting agents in the subverse.

The copied install history keeps the parent's template base, so refresh treats inherited edits as local changes. If the parent's install record is missing or damaged, or its template is unavailable, creation refuses. Repair the parent record, or pass `--template NAME` to create a clean copy of that template instead.

To move or remove a subverse, use `mv2 move --subverse` or `mv2 remove --subverse`; see [agents](agents.md#move-and-remove).

## Templates

mv2 bundles two templates. `base` has the coordination and mv2-help skills, a help command, a review workflow, and Claude, Codex and Pi harness definitions, with default models for Claude (`opus`, the Opus model Claude Code selects for the current provider, chosen again at each launch, resume and wake) and Codex (`gpt-6.2-sol`); `mv2 init` uses it unless you pass `--template`. `mv2 subverse` copies its parent unless you pass `--template`. `Silicon23` is a team template: leads own the high-level direction of an area and implementers own the details of their features, as its `team` skill describes. It has Claude and Codex harnesses that skip their permission prompts (`--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`), with Opus 5.6 (`claude-opus-5-6`) as Claude's default model and the same Codex default, and that allow only Fable 5.2, Opus, Sonnet and Haiku 5.5, Opus and Sonnet 5.6, and Sonnet 4.6 for Claude and GPT-6.3-Astra, GPT-6.2-Sol, GPT-6.1-Terra and GPT-6-Luna for Codex (their `models` setting also accepts aliases). Its dashboard leaves out the Live column and gives the models short names, such as `Opus` or `Sol` (its harnesses' `model_names`). `Opus` and `Sonnet` name the 5.6 models; the 5.5 models keep their full names, `Opus 5.5` and `Sonnet 5.5`. Silicon23 enables the compaction plugin in `plugins.json` and gives Claude a tree compaction budget of 150,000 tokens in `plugin-settings/compaction.json`, with Sonnet 5.6 (`claude-sonnet-5-6`) as the model that builds the trees. Its other settings use the plugin's defaults, including Sonnet 4.6 as the fallback for a Claude turn the primary model refuses to summarize.

For GPT-6.3-Astra, Silicon23 offers `low`, `medium`, `high`, `xhigh`, `max` and `ultra` to the dashboard, agents and plugins. It defaults to `high` when no effort is set. You can still type `persistent` in the dashboard's Effort field or pass `--effort persistent` on the CLI. Persistent remains available in `base`.

If your edited Codex model list conflicts with the template, refresh keeps your whole list and reports a `settings.models` conflict. Edit the Astra entry in your own list to apply the limit while keeping your other choices.

`mv2 init --template Silicon23` and `mv2 subverse NAME --template Silicon23` turn on compaction in the new universe. `mv2 refresh --apply` can also turn it on in an existing Silicon23 universe without a switch file. See [refresh a universe](../use/updating.md#refresh-a-universe).

If compaction is enabled but missing, Claude agents can't start. The refusal names the plugin and gives the recovery commands. Run `mv2 plugins install compaction`, which also works if you installed mv2 with pip, or run `mv2 -u PATH plugins disable compaction` to start Claude without it in that universe. A Claude launch also refuses if compaction needs a live connection and mv2 can't establish it, for example because Claude Code is too old. Compaction adds only to Claude launches. See [install a checkout plugin](../use/plugins.md#install-a-checkout-plugin).

`--template` takes a directory path or a name. mv2 looks a name up in `~/.multiverse/templates/NAME` first, then in `src/multiverse/templates/`. A template is a directory with a `universe.json` at its top (name, workspace and description) and the definition files you want: `bootstrap.md`, `skills/`, `harnesses/` and so on. It can't contain symlinks. To make your own, such as the `qa` template above, copy `src/multiverse/templates/base/` to `~/.multiverse/templates/qa` and edit it; [templates](../develop/templates.md) explains the layout. Templates are trusted files, since their harness definitions can run programs.

## Prompts

`mv2 catalog` lists a universe's skills, workflows and commands. `mv2 command NAME` prints one of them. See [prompts](prompts.md).

## Update

The [updating](../use/updating.md) page covers `mv2 update` and `mv2 refresh`.

## Check a universe

```sh
mv2 doctor
```

Doctor bases launch advice on the required plugins of the universe it is checking. It checks the following in each universe and subverse:

- Its workspace exists.
- Its prompts load.
- Its plugins and their settings are usable.
- Every inbox is readable.
- No agent has a failed launch, a lost connection or an unknown state.

If a recovered agent's folder name differs from its stored ID, `doctor` checks the inbox in that existing folder. It does not create a second agent folder under the stored ID. If an older doctor already created a recordless folder there, it reports that leftover and still checks the real inbox. When that folder's recovery address is ambiguous or cannot be verified, the advice names its full path for manual inspection instead of suggesting `mv2 remove` with the conflicting ID. Shortening a conflicting ID does not resolve that ambiguity.

It answers in sentences: `No problems.`, or a list of what's wrong. It exits non-zero when something is wrong. It checks every `harness.json` too, in each kind of launch, and names the file, the setting and the fix. Identical harness diagnostics appear once, even when several universes share them. For Claude settings it may ask Claude to load a copy, which starts no session. See [troubleshooting](../use/troubleshooting.md).

Doctor lists launch blockers before its advice about undelivered messages.
A queued-wake blocker that applies to the whole harness is listed once.
Plugins' launch contributions are checked at launch, so a plugin can still
fail after a clean doctor report.

## Files

[Files](../reference/files.md) lists everything in `.multiverse/`. It says which files you edit, which ones mv2 owns, and what fields they have.
