# Updating

Update mv2 itself, then bring your universes' files up to date.

## Update mv2

```sh
mv2 update --check    # what's new
mv2 update            # get it
```

`update` updates the git checkout that mv2 runs from, whatever directory you're in, and syncs its Python environment. It also updates the plugins checked out under `plugins/`. It refuses to run in these cases:

- The checkout has uncommitted changes.
- Its branch has no upstream.
- Its branch has diverged from its upstream.

It never switches branches, rebases or stashes.

The first update to the message-age and delivery-summary release also checks
older accepted messages once in this universe and its subverses. Only an exact
message ID in the recorded conversation can add a confirmation; text matches,
missing evidence and accepted wake prompts stay unchanged. Nothing is resent or
marked lost. The pass runs beside plugin settings conversion and records its
completion in `state/migrations/message-id-receipts-v1.json`. Records that cannot
be read or whose storage cannot be proved stay unchanged; this pass does not
retry them automatically. Transcript scans share a 60-second budget across the
selected tree, checked between messages; anything not checked stays unchanged,
and the completion record says when that budget was reached. To repeat a pass
after repairing records, back up and remove that completion file, then run
`mv2 plugins migrate --apply` in that universe. Already confirmed messages are
not revisited. If you update by
`git pull` instead, run `mv2 plugins migrate --apply --recursive` once to perform
this pass; later runs do not rescan the messages.

The same step restarts the universe tree's [plugin host](plugins.md#the-plugin-host)
when it still runs the code from before the update, once the work it has in
flight is done, and the update says so. The first update from an mv2 older
than this runs that older updater, which doesn't show what became of the host:
afterwards, `mv2 plugins host` says whether it still runs the code from before,
and `mv2 plugins migrate --apply` restarts it then. After a `git pull`, `mv2
plugins migrate --apply` restarts it too. A host whose process can't be proven
to be the host (it may have ended, its pid now another process's) is never
signalled; the update says so.

The update that adds prompt answering to `act` still runs the old updater. Afterwards, `mv2 plugins`, `mv2 doctor`, the Plugins screen and subsequent `mv2 update` runs show which existing `act` grants need confirmation.

A plugin can run a one-time step after an update, such as compaction carrying its summaries over to a new grouping of turns. When one fails or doesn't finish in the update's time, `mv2 update` says so in one line, and `mv2 doctor` names which, until `mv2 plugins migrate --apply` or the plugin's next use finishes it. The update to the version that adds this runs the old updater, which doesn't print that line; `mv2 doctor` still names the step.

Each update reads a commit's plugin pins and URLs once. It still rechecks local changes before moving the checkout or a plugin.

After updating, do these three things:

1. **Restart the dashboard.**
2. **Restart running agents** when convenient. Stop each one with `K` and resume it with `r`. Until then, they keep running the old code.
   Codex may keep a loaded conversation's old tool settings after a frontend restart. The current mv2 verifies its retained bridge request for data callbacks; a separate old checkout still runs its old checks. See [troubleshooting](troubleshooting.md#codex-callbacks-retain-an-old-launch-identity).
3. **Refresh each universe**, as described below.

## Refresh a universe

Refresh reports a managed definition that is not a regular file, such as a named pipe. Replace it with a regular file before retrying.

A universe keeps its own copy of its template's files: bootstrap, skills, workflows, harness settings and view. Updating mv2 doesn't touch them. `refresh` brings in the template's changes for files you haven't edited:

```sh
mv2 refresh             # show what would change
mv2 refresh --diff      # with the differences
mv2 refresh --apply     # take the changes
mv2 refresh --apply --recursive    # this universe and every subverse
```

| Your copy | What `--apply` does |
| --- | --- |
| Unchanged since install | Takes the template's new version |
| Edited by you | Keeps yours |
| Edited by you and changed in the template | Keeps yours, and lists it as a conflict; `--take PATH --apply` takes the template's |
| New in the template | Adds it |
| Plugin settings the template gained after you had your own | Keeps yours |
| Plugin switches (`plugins.json`) new in the template | Adds the file if you have none. Keeps your file as a whole if you have one |
| Gone from the template, or deleted by you | Reports it and leaves it alone |

When refresh adds or replaces `plugins.json`, it previews which plugins will turn on and confirms them after writing the file. For a newly enabled plugin that is missing, it says which launches will be refused and how to recover. This includes compaction when refresh adds Silicon23's switches. Install it with `mv2 plugins install compaction` before starting Claude, or turn it off in that universe. See [Silicon23](../cli/universes.md#templates).

A harness's `harness.json` and a plugin's `plugin-settings/*.json` are merged key by key instead. When you and the template have both changed one, `--apply` brings in the keys the template added, changed or removed, and keeps your value for every key you changed. For plugin settings, if the old template left a key unset and your file holds the plugin's own default for it, refresh treats that key as unedited and takes the template's new value while keeping every other key (the dry run prints both public values for that replacement, and never prints other plugin-settings values); a value you changed stays a conflict. A key you both changed keeps yours and stays a conflict until you take the template's file with `--take`. A harness's model subset (`models`) counts as one value, never combined key by key. The dry run lists the keys it merges, and `--diff` shows the merged file. refresh never writes a merge that mv2 couldn't load, whose model settings would refuse every launch (such as a default outside the subset), or that breaks an installed plugin's settings schema: it keeps your file and lists it as a conflict that says why. A file you edit while refresh runs is left as you saved it, and reported. The merge starts from the version of the file your universe was installed or last refreshed with, which mv2 saves. For a universe made before mv2 saved it, refresh finds that version among the ones mv2's bundled templates have shipped, so a key you deleted, such as a permission-skipping flag in `args`, stays deleted. When it can't find it (a template of your own, or a universe with no install record), it merges nothing: the file stays a conflict, or unknown, until you take the template's file with `--take`. A settings file that isn't a JSON object is kept whole, as a conflict.

Replaced files are saved in the universe's `trash/`. `refresh` never touches agent state. New skills and workflows work at once. A changed bootstrap reaches each agent the next time it starts or resumes.

When a refused launch or `mv2 doctor` reports a problem in files that `mv2 refresh --apply` would update from the template, the message names `mv2 refresh --apply` and those files; locally kept or conflicting files are not named.

## Install or update a plugin

Plugins that live in their own repositories are optional submodules of the mv2 checkout. You install each one once:

```sh
mv2 plugins install compaction
```

After that, `mv2 update` keeps it up to date. See [plugins](plugins.md).
