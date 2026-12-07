"""Report agent phase and current work."""
import os
import re

from ..universe import agents, blocked, focus
from ..universe import mailbox
from ..store import lock
from .. import display
from . import listen
from ._common import add_agent, callback
from ._messaging import inbox_reminder

def configure(parser):
    add_agent(parser)
    parser.add_argument("--phase", choices=("starting", "working", "blocked", "done"))
    parser.add_argument("--summary")
    parser.add_argument("--blocked-on", help="With --phase blocked: agent name/ID, user, or self; agent:NAME disambiguates")
    parser.add_argument("--blocked-on-universe", help="Universe or subverse of the blocked-on agent (otherwise this universe)")


def run(root=None, *, agent=None, phase=None, summary=None, blocked_on=None, blocked_on_universe=None):
    if blocked_on is not None and phase != 'blocked':
        raise ValueError('--blocked-on requires --phase blocked')
    if blocked_on_universe is not None and blocked_on is None:
        raise ValueError('--blocked-on-universe requires --blocked-on')
    root, directory, launch_id = callback(root, agent, agent_scoped=True)
    if launch_id:
        from ..runtime import native
        native.try_shell_callback(root, directory, launch_id)
    from ..runtime.agent_policy import repair_handoff
    repair_handoff(root, directory)
    dependency = blocked.select(root, directory, blocked_on, blocked_on_universe) if blocked_on is not None else None
    # Serialize the phase/dependency change with send's upgrade decision. Same order as focus and send.
    with lock(directory / '.send.lock', create_parent=False), lock(directory / '.launch.lock', create_parent=False):
        callback(root, agent, agent_scoped=True)
        return agents.report(root, agent, phase, summary, blocked_on=dependency)


def unread(directory):
    """Unread inbox-only messages: the count `mv2 inbox --peek` shows, taken in this process.

    Nothing is marked read, and an inbox that cannot be read never fails the report.
    """
    try:
        return len(mailbox.inbox(directory, limit=None, peek=True, blocking=False)['messages'])
    except (OSError, ValueError):
        return 0


def cli_run(root=None, *, agent=None, phase=None, summary=None, blocked_on=None, blocked_on_universe=None):
    """Report the phase, with a general unread count only when the phase is done."""
    record = run(root, agent=agent, phase=phase, summary=summary, blocked_on=blocked_on,
                 blocked_on_universe=blocked_on_universe)
    directory = callback(root, agent, agent_scoped=True)[1]
    dependency = blocked.current(record)
    target = blocked.display(directory.parent.parent.parent, record) if dependency else None
    label = display.blocked_label(target)
    line = f"Reported blocked on {label}." if label else f"Reported {record.get('phase') or 'unknown'}."
    if agents.retired(record):
        line += f" Listings show {display.clean(record['name'])} as retired."
    if record.get('phase') == 'done':
        count = unread(directory)
        if count:
            noun = 'message' if count == 1 else 'messages'
            line += f" You have {count} unread inbox {noun}."
    if (os.environ.get('MV2_AGENT_ID') and dependency and dependency['kind'] == 'agent'
            and dependency['id'] in mailbox.unread_senders(directory)):
        line += ' ' + inbox_reminder(target['name'])
    if record.get('phase') == 'blocked':
        if dependency is None:
            line += ' Name what you are blocked on with --blocked-on: an agent, user, or self.'
        elif dependency['kind'] == 'user' and focus.current(directory) is None:
            line += (" Consider enabling focus mode if you want to wait for the user's decision before addressing "
                     "further messages from other agents.")
        elif dependency['kind'] == 'self' and not re.search(r'\bETA\b', record.get('summary') or '', re.IGNORECASE):
            line += ' You are encouraged, if possible, to report the ETA of the process you are blocked on.'
    if phase == 'working' and _own_listener(directory):
        line += '\nStop your mv2 listen background shell while you work.'
    return line


def _own_listener(directory):
    from ..runtime.agent_identity import sender_actor
    try:
        launch_id = agents.runtime(directory).get('launch_id')
        if not launch_id:
            return False
        caller = sender_actor(acting='check the listener')
        return (caller is not None and caller.directory.resolve() == directory.resolve()
                and listen.running(directory, launch_id))
    except (OSError, ValueError, KeyError, RuntimeError):
        return False


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
