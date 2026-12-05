"""Read messages as sender/content blocks, with a note when follow-ups are queued for you; use --json for scripts."""
from datetime import datetime, timedelta, timezone
import json as json_module
import re
import time
from ..plugins import access
from ..universe import agents
from .. import store, universe
from ..universe import mailbox
from ._common import add_agent, callback
from ._messaging import queued_note

# What an unread message shows; `intended` marks a steer or follow-up that a focus held, and `as_user` a plugin's
# message relaying the person's words, listed as theirs.
FIELDS = ('at', 'from', 'text', 'delivery', 'intended', 'as_user')


def configure(parser):
    add_agent(parser)
    parser.add_argument("--all", dest="all_messages", action="store_true", help="Browse full history, including native delivery")
    parser.add_argument("--after", type=int, help="Page --all --json history after this byte cursor")
    parser.add_argument("--peek", action="store_true", help="Show unread messages without marking them read")
    parser.add_argument("--json", action="store_true", help="Return machine-readable JSON")
    parser.add_argument("--last", type=int, help="Show the newest N messages from --all, oldest first")
    parser.add_argument("--since", help="Filter --all by ISO timestamp or duration such as 30m or 2h")
    parser.add_argument("--wait", action="store_true", help="Wait for an unread message")
    parser.add_argument("--timeout", help="Limit --wait (seconds, or a duration such as 30s or 2m)")


def since_time(value):
    if value is None:
        return None
    try:
        relative = re.fullmatch(r'(\d+(?:\.\d+)?)([smhdw])', value.strip())
        if relative:
            seconds = float(relative[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[relative[2]]
            return datetime.now(timezone.utc) - timedelta(seconds=seconds)
        timestamp = datetime.fromisoformat(value.strip())
        return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError) as error:
        raise ValueError('--since must be an ISO timestamp or duration such as 30m or 2h') from error


def run(root=None, *, agent=None, after=None, all_messages=False, peek=False,
        json=False, last=None, since=None, limit=50, wait=False, timeout=None, check_queue=False, _present=None):
    """`check_queue` adds `queue_note` when an agent reading its own inbox has follow-ups queued; the command line asks
    for it. That read can take up to 2 s, so it's made while no lock is held, and by `wait` only as it times out: a
    message it waited for is never shown later for it."""
    access.require('observe' if peek or all_messages else 'act', 'read inbox' if peek or all_messages else 'mark inbox read')
    if wait and (all_messages or after is not None or last is not None or since is not None):
        raise ValueError('--wait reads unread messages; history options cannot be combined with it')
    if timeout is not None and not wait:
        raise ValueError('--timeout requires --wait')
    seconds = timeout_seconds(timeout)
    deadline = time.monotonic() + seconds if seconds is not None else None
    root, directory, launch_id = callback(root, agent, agent_scoped=True)
    if launch_id:
        from ..runtime import native
        native.try_shell_callback(root, directory, launch_id)
    def public_result(result):
        if all_messages:
            return result
        return {**result, 'messages': [{key: message[key] for key in FIELDS if key in message}
                                      for message in result['messages']]}
    cutoff = since_time(since)
    previous = None
    result = {'messages': [], 'cursor': 0}
    note = queued_note(directory, 'inbox') if check_queue and not wait else None
    class NoUnread(Exception):
        pass
    def noted(value):
        return {**value, 'queue_note': note} if note else value
    def present(value):
        nonlocal result
        result = public_result(value)
        if wait and not result['messages']:
            raise NoUnread()
        result = noted(result)
        if _present:
            _present(root, result)
    while True:
        # Serialize output/read position with launch replacement, but release
        # both locks between polls so senders and resume can make progress.
        with store.lock(directory / '.launch.lock'):
            callback(root, agent, agent_scoped=True)
            if launch_id and agents.runtime(directory).get('launch_id') != launch_id:
                raise ValueError('Outdated launch')
            if wait and not store.is_file_replaced(directory / 'properties.json'):
                raise ValueError('Agent is no longer available at this location')
            current = mailbox.inbox_signature(directory) if wait else None
            if not wait or current != previous:
                try:
                    value = mailbox.inbox(directory, limit=limit, after=after, all_messages=all_messages, peek=peek,
                                        last=last, since=cutoff, present=present)
                except NoUnread:
                    previous = current
                else:
                    return noted(public_result(value))
        remaining = deadline - time.monotonic() if deadline is not None else None
        if remaining is not None and remaining <= 0:
            note = queued_note(directory, 'inbox') if check_queue else None
            return noted({**result, 'timed_out': True, 'ok': False})
        time.sleep(min(.2, remaining) if remaining is not None else .2)


def unread(root, agent, *, blocking=True):
    """An agent's unread inbox messages for a person to read, oldest first. Like --peek it never marks them read, and
    it takes only the inbox's own lock, so the dashboard can call it on every refresh. blocking=False raises
    BlockingIOError instead of waiting while another reader or sender holds that lock. Inbox data and lock
    files are opened nonblocking and checked on their descriptors; special files are damage, never read."""
    access.require('observe', 'read inbox')
    directory = agents.directory(universe.resolve(root), agent, allow_damaged=True)
    return [{key: message[key] for key in FIELDS if key in message}
            for message in mailbox.unread(directory, blocking=blocking)]


def unread_many(root, references):
    """Read-only nonblocking fleet peek; return each reference's messages or its local read error."""
    access.require('observe', 'read inbox')
    root = universe.resolve(root)
    directories, result = {}, {}
    for reference in references:
        try:
            directories[reference] = agents.directory(root, reference, allow_damaged=True)
        except (OSError, ValueError) as error:
            result[reference] = error
    readings = mailbox.unread_many(directories.values())
    for reference, directory in directories.items():
        value = readings[directory]
        result[reference] = (value if isinstance(value, Exception) else
                             [{key: message[key] for key in FIELDS if key in message} for message in value])
    return result


def timeout_seconds(value):
    if value is None:
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([smhdw]?)', str(value).strip())
    if match is None:
        raise ValueError('--timeout must be seconds or a duration such as 30s or 2m')
    seconds = float(match[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[match[2]]
    if not seconds < float('inf'):
        raise ValueError('--timeout is too large')
    return seconds


def nothing(all_messages=False, since=None):
    """What an inbox read that found no messages says: unread ones, or the history filter that matched none."""
    if not all_messages:
        return 'No unread messages.'
    if since is None:
        return 'No messages.'
    return (f'No messages in the last {since}.' if re.fullmatch(r'\d+(?:\.\d+)?[smhdw]', str(since).strip())
            else f'No messages since {since}.')


def _shown_name(sender):
    """Who a sender with no agent of its own reads as: the name send saved for an agent's session, only when it
    marked it as its own (`labelled`); an older flagged record, as an agent's session; a plugin's, as that plugin;
    anyone else, as the person."""
    from ..plugins import manifest
    if sender.get('agent_process') is True:
        return str(sender.get('name')) if sender.get('labelled') is True else "an agent's session"
    plugin = sender.get('plugin')
    if isinstance(plugin, str) and manifest.NAME.fullmatch(plugin):
        return f'plugin {plugin}'
    return 'user'


def readable(root, result, empty='No unread messages.'):
    from ..runtime.native import _plugin_as_user, framed_text
    blocks = []
    for message in result['messages']:
        original = message.get('from') or {}
        # Whether it lists as the person's is decided from the sender as saved, before its shown name is chosen.
        as_user = message.get('as_user') is True and _plugin_as_user(original)
        sender = original
        # A sender with no agent of its own reads as the person, unless it is mv2's, a plugin's (its name says so),
        # or was sent from inside an agent's session (its name says whose, never the person's).
        if not sender.get('agent_id') and sender.get('core') is not True:
            sender = {**sender, 'name': _shown_name(sender)}
        blocks.append(framed_text(root, {**message, 'from': sender, 'as_user': as_user}, listing=True))
    return '\n\n'.join(blocks) if blocks else empty


def with_note(text, result):
    """The printed messages, then the note about queued follow-ups when there is one."""
    return text + '\n\n' + result['queue_note'] if result.get('queue_note') else text


def cli_run(root=None, *, agent=None, after=None, all_messages=False, peek=False,
            json=False, last=None, since=None, wait=False, timeout=None):
    if after is not None and not (json and all_messages):
        raise ValueError('--after requires --all --json')
    def present(root, result):
        text = (json_module.dumps(result, indent=2, ensure_ascii=False) if json
                else with_note(readable(root, result, nothing(all_messages, since)), result))
        print(text, flush=True)
    result = run(root, agent=agent, after=after, all_messages=all_messages, peek=peek,
        last=last, since=since, limit=None if last is not None or (all_messages and not json) else 50,
        wait=wait, timeout=timeout, check_queue=True, _present=present)
    if result.get('timed_out'):
        print(json_module.dumps(result, indent=2, ensure_ascii=False) if json else
              with_note('Timed out waiting for unread messages.', result), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    from ._common import main
    main(configure, run)
