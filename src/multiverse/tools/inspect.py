"""Show an agent's key facts and the end of its live terminal."""
import re
from ..universe import agents, focus
from ..runtime import effects, lifecycle
from .. import harnesses, universe
from ..display import (clean, error_text, label, launch_refusal, mode, notice_lines, paused_queue, paused_queue_line,
                       startup_prompt_line, state, weakened_limit_lines)

TAIL_LINES = 30


def configure(parser):
    parser.add_argument("agent")
    parser.add_argument("--lines", type=int, default=TAIL_LINES, help=f"Terminal lines to show (default: {TAIL_LINES})")
    parser.add_argument("--json", action="store_true", help="Print the facts and the whole captured terminal as JSON")


def run(root=None, *, agent, lines=None, json=False):  # `lines` and `json` only shape the command line's text
    return lifecycle.terminal_action(universe.resolve(root), agent, "inspect")


def display(root, harness, text):
    """`text`, a capture of an agent's pane, as the dashboard shows it: through its harness's display_pane (the pane
    display protocol), which drops the harness's own chrome. The raw text when the harness has none or doesn't
    load, or when the call fails or returns anything but some of the lines of `text`, in order: a broken adapter
    can't blank or rewrite the pane. Never raises."""
    try:
        adapter = harnesses.load(universe.resolve(root), harness)
        if not isinstance(text, str) or not callable(getattr(adapter, 'display_pane', None)):
            return text
        shown = effects.call(adapter, 'display_pane', text)
        lines = iter(text.split('\n'))
        if isinstance(shown, str) and (shown.strip() or not text.strip()) and all(
                line in lines for line in shown.split('\n')):  # `in` moves on through `lines`: an in-order subset
            return shown
    except Exception:
        pass
    return text


def tail(capture, lines):
    """The last `lines` lines of a capture, without the empty space the pane leaves below the screen
    and with the long rules a terminal draws across its width shortened."""
    rows = [re.sub(r"([─━═│])\1{5,}", r"\1\1\1", row.rstrip()) for row in capture.splitlines()]
    while rows and not rows[-1]:
        rows.pop()
    return rows[-lines:] if lines > 0 else []


def facts(root, agent):
    """The agent's row from the listing: the same facts the dashboard shows."""
    directory = agents.directory(root, agent, allow_damaged=True)
    rows = lifecycle.listing(root, only=directory.name)
    if not rows:
        raise ValueError(f"Agent record folder disappeared: {directory}")
    return rows[0]


def _plugin_facts(recorded):
    """What a launch's plugin record says that is no problem: a plugin that doesn't fit the launch, and single items
    the harness definition or mv2 kept. Its problems are listed on their own."""
    found = recorded.get('plugins') if isinstance(recorded, dict) else None
    lines = []
    for name, detail in sorted(found.items()) if isinstance(found, dict) else ():
        if not isinstance(detail, dict):
            continue
        if detail.get('state') == 'skipped' and detail.get('informational') is True:
            lines.append(f"plugin {name} is not part of this launch: {detail.get('reason') or 'no reason given'}")
        overridden = detail.get('overridden')
        lines += [f"plugin {name}: {item['key']} kept from {item['by']}"
                  for item in (overridden if isinstance(overridden, list) else ())
                  if isinstance(item, dict) and all(isinstance(item.get(part), str) and item[part].strip()
                                                    for part in ('key', 'by'))]
    return lines


def cli_run(root=None, *, agent, lines=TAIL_LINES, json=False):
    root = universe.resolve(root)
    row = facts(root, agent)
    live = row["live"] == "alive"
    # A pane that is gone answers with the reason it is gone, not with a terminal.
    damage = row.get("damaged")
    damage_reason = f"{damage['file']}: {damage['reason']}" if damage else None
    if damage:
        answer, note = "", damage_reason
    else:
        try:
            answer, note = run(root, agent=agent), None
        except (OSError, ValueError, RuntimeError) as error:
            answer, note = "", str(error)
    capture = answer if live else ""
    note = None if live else (answer or note or row.get("reason") or "it is not running")  # kept for --json
    error = damage_reason or (row.get('runtime', {}).get('native_refusal') or {}).get('message') or row.get("connection_error") or row.get("launch_error")
    fallback = (row.get("runtime", {}).get("native_mode") or {}).get("fallback_reason")
    # Plugin outcomes belong to the plugin record. Older launches also put
    # problems in the harness fallback reason; keep those from appearing twice.
    recorded = row.get('runtime', {}).get('plugins')
    problems = recorded.get('problems') if isinstance(recorded, dict) else None
    problems = [item for item in problems if isinstance(item, str) and item not in (fallback or '')] \
        if isinstance(problems, list) else []
    modes = recorded.get('modes') if isinstance(recorded, dict) else None
    modes = [f"{item['plugin']}: {item['mode']}" for item in modes
             if isinstance(item, dict) and isinstance(item.get('plugin'), str) and item['plugin'].strip()
             and isinstance(item.get('mode'), str) and item['mode'].strip()] if isinstance(modes, list) else []
    refusal = launch_refusal(row)
    previous_refusal = [f"Launch refused at {refusal['at']}: {refusal['reason']}"] if refusal else []
    notices = notice_lines(row.get('runtime', {}).get('launch_notices'), previous_refusal,
                           problems, modes, _plugin_facts(recorded),
                           weakened_limit_lines(row.get('runtime', {}).get('weakened_limits')))
    if json:
        result = {"name": row["name"], "harness": row["harness"], "mode": mode(row), "live": row["live"],
                "model": row.get("model"), "effort": row.get("effort"),
                "status": row.get("status"), "phase": row.get("phase"), "summary": row.get("summary", ""),
                "error": error, "fallback": fallback, "focus": row.get("focus"),
                "terminal": capture if capture else None, "note": note}
        if damage:
            result['damaged'] = damage
        if notices:
            result['notices'] = notices
        if row.get('delivery_problem'):
            result['delivery_problem'] = row['delivery_problem']
        if row.get('restart_required'):
            result['restart_required'] = row['restart_required']
        if live and isinstance(row.get('runtime', {}).get('startup_prompt'), dict):
            result['startup_prompt'] = {key: row['runtime']['startup_prompt'].get(key) for key in ('title', 'detail')}
        if row.get('runtime', {}).get('auto_recovery'):
            result['recovery'] = row['runtime']['auto_recovery']
        paused = paused_queue(row)
        if paused is not None:
            result['paused_queue'] = paused
        return result
    description = 'leftover folder' if damage and damage.get('recover') == 'remove' else label(row)
    head = f'{row["name"]} · {description} · {state(row)}'
    reported = " — ".join(part for part in (row.get("phase"), " ".join(row.get("summary", "").split())) if part)
    out = [head] + ([f"Reported: {reported}"] if reported else []) + ([f"Last error: {error if damage else error_text(error, tail=5)}"] if error else []) \
        + ([f"Note: {fallback}"] if fallback else [])
    if row.get('model'):
        out.append(f"Model: {clean(row['model'])}" + (f" (effort: {clean(row['effort'])})" if row.get('effort') else ''))
    out.extend('Note: ' + notice for notice in notices)
    if row.get('restart_required'):
        out.append(row['restart_required'])
    if row.get('delivery_problem'):
        out.append(row['delivery_problem'])
    asked = startup_prompt_line(row, row.get('runtime', {}).get('startup_prompt')) if live else None
    if asked:
        out.append(asked)
    if row.get('recovery_note'):
        out.append('Note: Reconnected automatically.')
    paused_line = paused_queue_line(row)
    if paused_line:
        out.append('Note: ' + paused_line)
    if row.get('focus'):
        out.append(f"Focused {focus.ends(row['focus'])}: agents' messages to it wait in its inbox.")
    shown = tail(capture, lines)
    if shown:
        out += ["", f"Terminal (last {len(shown)} lines):", *shown]
    elif note:
        out += ["", "No live terminal: " + {"dormant": "it is dormant.", "stopped": "it is stopped.", "ending": "it is ending."}.get(
            row["live"], "its state is unknown.")]
    return "\n".join(out)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
