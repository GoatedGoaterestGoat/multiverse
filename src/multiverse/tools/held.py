"""Read only the steers and follow-ups your last focus held, and mark them read; says when follow-ups are queued for you."""
import json as json_module

from .. import universe
from ..plugins import access
from ..runtime.agent_identity import sender_actor
from ..store import existing_lock
from ..universe import focus, mailbox
from ._messaging import queued_note
from .inbox import FIELDS, readable, with_note

EMPTY = 'No unread messages held during your last focus.'


def configure(parser):
    parser.add_argument('--json', action='store_true', help='Return machine-readable JSON')


def run(root=None, *, json=False, check_queue=False, _present=None):
    """Only the unread messages the latest focus held, however it ended; other unread messages stay unread.

    `check_queue` adds `queue_note` when the agent has follow-ups queued, read before the locks (up to 2 s); the
    command line asks for it."""
    access.require('act', 'mark held messages read')
    caller = sender_actor(acting='read held messages')
    if caller is None:
        raise ValueError('Run held inside an agent session')
    if root is not None and universe.resolve(root).resolve() != caller.root.resolve():
        raise ValueError('An agent can read only its own held messages')
    directory = caller.directory
    # A focused agent is refused below: no need to read its queue first.
    note = queued_note(directory, 'held') if check_queue and not focus.current(directory) else None
    def shown(result):
        return {**public(result), **({'queue_note': note} if note else {})}
    def present(result):
        if _present:
            _present(caller.root, shown(result))
    # The focus lock too: no focus begins between the check and marking the messages read.
    with existing_lock(directory / '.launch.lock'), focus.locked(directory):
        sender_actor(acting='read held messages')
        if focus.current(directory):
            raise ValueError('You are focused: run mv2 held after your focus ends')
        latest = focus.last(directory)
        result = mailbox.held(directory, latest['id'], present=present) if latest else {'messages': []}
        if not latest:
            present(result)
    return shown(result)


def public(result):
    return {'messages': [{key: message[key] for key in FIELDS if key in message} for message in result['messages']]}


def cli_run(root=None, *, json=False):
    def present(root, result):
        # Printed while the inbox is locked: output that fails leaves the messages unread.
        print(json_module.dumps(result, indent=2, ensure_ascii=False) if json else
              with_note(readable(root, result, EMPTY), result), flush=True)
    run(root, json=json, check_queue=True, _present=present)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
