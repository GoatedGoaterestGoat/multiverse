"""Claude native terminal lifecycle; steering through the session's peer inbox ("auto" by default).

In the native-backends model (docs/design/harness-adapters.md, "Claude: a terminal-hosted bridge") Claude has no
native service, an exact session (the assigned UUID), a terminal attachment (the `claude` process in the agent's
pane, which does the work) and, optionally, a bridge: the multiverse mod and the inbox it hosts. The bridge is part
of the Claude process and ends with it, so it carries delivery, receipts, `ask` and status without implying an
external service: Claude declares no shared service, attachment recovery, status observer or retained usage.

Like Codex, `inbox_bridge` unset is auto (the bridge unless this Claude Code cannot run it, with the reason
shown), true requires it and false launches plain. With the bridge, each launch binds Claude's peer inbox at the core-assigned
socket and loads the multiverse mod (`mod/`). `send` writes one steering
message to that inbox at `next` priority, its text tagged for the mod. The mod
types the text in as the person's own words: a steer into the running turn, a
follow-up as a turn of its own (after an interruption, Claude's peer prompt). The mod
registers the bridge (`BRIDGE`) for its launch and reports the session's
status: working, waiting (a permission prompt or question) or idle.

Usage is measured from the session's own transcript, with or without the bridge.

Plugins extend Claude launches through launch contributions and harness
directories, and read its transcripts through the transcript protocol.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import cache
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import stat
import shutil
import subprocess
import sys
import time
from uuid import uuid4

from ...plugins import harness as plugins
from ...plugins import requirements
from ..base import ConfiguredAdapter
from ...runtime import private_files
from ...runtime.process import process_snapshot, start_matches
from ..launch_config import merge_native_settings
from ..types import Capability, LaunchContext, LaunchRefused, NativeEndpoint, NativeResult, ObservedBinding, normalize_session_id
from ..types import RowFact, TranscriptRowsChanged, TranscriptSource, TranscriptUnavailable, TranscriptView, Usage
from ...store import read, retry_missing
from ..types import CommandSpec, RunFailure, RunFile, RunOptions, RunPlan, RunReply, SlashCommand
from . import launch as launch_flags
from . import models as model_table
from . import proof, weaker
from . import native_settings
from . import pane
from . import screen
from . import run as one_shot
from . import transcripts as rows_source
from . import stored_rows, turn_projection
from .transcripts import (  # every transcript reader reads through this one row source
    claude_home, Unreadable, open_regular, read_regular, PROJECT_KEY_LENGTH, project_key, could_hold, project_keys,
    holds_name, session_transcripts, _scan_transcripts, IDENTITY_BYTES, transcript_identity, subagent_transcripts,
    has_saved_conversation, Transcript, _transcripts, _transcripts_lock, counted, context_reading, context_usage,
    measured_usage, DAMAGED, raw_rows, USAGE_KEYS, USAGE_STORE, ROW_STORE, ROW_SAVE_MARGIN)

MOD = Path(__file__).parent / 'mod'
# The mod acts only on text between these tags and removes them. The opening
# tag names the delivery mode, which the mod honors, and the message ID for its
# receipt: `<<MV2 steer id=UUID>>` ... `<</MV2>>`.
CLOSE = '<</MV2>>'
MODES = {'steer': 'steer', 'follow-up': 'follow-up'}
ASK_TIMEOUT = 120
# What the mod reports through `runtime-update --bridge` once it runs in a launch.
BRIDGE = 'claude-mod-v4'  # the mod that also publishes the prompts an agent waits on (`mv2 answer`)
# Mods that read a tag's send time. An older one (v1) is sent tags without one, and a mod older than v3 is never
# sent a command frame: it would miss a tag it can't parse and show the model the raw frame, with no result.
SENT_BRIDGES = ('claude-mod-v2', 'claude-mod-v3', BRIDGE)
COMMAND_BRIDGES = ('claude-mod-v3', BRIDGE)
PROMPT_BRIDGES = (BRIDGE,)
BRIDGES = ('claude-mod-v1', 'claude-mod-v2', 'claude-mod-v3', BRIDGE)
LIST_TIMEOUT = 10  # the mod answers a command list at once, from Claude's own
COMMAND_BYTES = 1 << 20  # a command result holds at most 64 KiB of output, JSON-escaped
RENAME_WAIT = 3  # core holds its launch fence through a rename; an idle session renames in well under this
# A name mv2 slash can address: Claude also lists MCP prompts under a display name with a space ('… (MCP)').
COMMAND_NAME = re.compile(r'[^/\s\x00-\x1f][^\s\x00-\x1f]*')
FUNCTION_HOOKS = 'CLAUDE_CODE_ENABLE_FUNCTION_HOOKS'  # loads the mod: set for bridge launches only
NOT_REGISTERED = 'The multiverse mod has not registered for this launch'
NO_KEY = 'Claude has not published the inbox key for this launch'
RELAUNCHED = "Claude relaunched itself (/restart) without mv2's inbox; restart the agent"
NOT_RUNNING = "This agent isn't running: resume it first"
TOKEN = re.compile(r'^[0-9a-f]{32}$')


def peer_token(socket_path, home=None):
    """The inbox key Claude publishes for this socket, or None before it binds.

    Claude writes `<pid>.<sha256 of the socket path>.key` under its sessions
    directory (in `home`, the launch's storage, else this process's); the socket
    path is unique to one launch.
    """
    digest = hashlib.sha256(os.path.abspath(socket_path).encode()).hexdigest()
    keys = list(((Path(home) if home else claude_home()) / 'sessions').glob(f'*.{digest}.key'))
    if len(keys) != 1:
        return None
    token = json.loads(keys[0].read_text()).get('peerToken')
    return token if isinstance(token, str) and TOKEN.match(token) else None


# Claude writes procStart in its own format: field 22 of /proc/<pid>/stat (clock ticks since boot) on Linux, the
# ticks mv2's own start token ends in (`linux:<boot>:<ticks>`), and `ps -o lstart=` in UTC elsewhere (macOS), the
# same form as the runner's pid_started there.
LINUX = sys.platform.startswith('linux')


def process_file(session):
    """Claude's own file for this running launch's pid (`<home>/sessions/<pid>.json`), or None.

    Reads only that file: a launch that is not running, or has no file, costs no process query.
    Undocumented and Claude's own, like the peer key files beside it.
    """
    pid = session.pid
    if session.state != 'running' or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    home = Path(session.home) if session.home else claude_home()
    try:
        record = json.loads((home / 'sessions' / f'{pid}.json').read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and isinstance(record.get('procStart'), str) else None


def same_process(record, pid):
    """mv2's start of `pid` (as the runner records pid_started) when Claude's file `record` is this live,
    non-zombie process, else None.

    One observation of the process (process_snapshot): one ps on macOS, one read of /proc/<pid>/stat on Linux,
    whose start token ends in the clock ticks Claude writes.
    """
    claimed = ' '.join(record['procStart'].split())
    snapshot = process_snapshot(pid)
    if snapshot is None or snapshot[1].startswith('Z'):
        return None
    start = snapshot[0].rsplit(':', 1)[-1] if LINUX else snapshot[0]
    return snapshot[0] if start == claimed else None


def process_record(session):
    """Claude's file for this exact launch's process, or None.

    Only when three starts are one: the one the runner recorded when it started this
    launch's child, the pid's start now, and the file's procStart (in Claude's format).
    A pid reused by a later process fails the first; execve (/restart) keeps the pid and its start.
    Core compares the recorded start: it knows its forms (a Linux token, or the ctime older launches
    recorded), and is given the start same_process already read, so this costs no extra query.
    """
    record = process_file(session)
    if record is None or not session.pid_started:
        return None
    observed = same_process(record, session.pid)
    return record if observed is not None and start_matches(session.pid_started, session.pid, observed=observed) else None


def unverified_relaunch(session):
    """For a launch recorded before its start was: whether Claude's file for its pid names another socket.

    Never trusted for delivery or a binding, only to tell the person to restart the agent.
    """
    if session.pid_started:
        return False
    record = process_file(session)
    if record is None or not same_process(record, session.pid):
        return False
    path = record.get('messagingSocketPath')
    return isinstance(path, str) and os.path.abspath(path) != os.path.abspath(session.endpoint.address)


def moment(text):
    """A timestamp as a datetime, or None."""
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')) if isinstance(text, str) else None
    except ValueError:
        return None


# The oldest Claude Code the mod runs on: the first whose plugins can put a prompt into the running turn
# ($.prompt.submit with `wait: false`), as the mod submits every steer.
MIN_BRIDGE_VERSION = (2, 1, 333)
# Resume passes `--system-prompt-snapshot off`, which Claude Code has had since this version. With the
# snapshot on (its default) a resumed conversation keeps the system prompt recorded at its first request,
# so a bootstrap changed since then (a plugin's line added or removed, a template update) never applies.
SNAPSHOT_FLAG = '--system-prompt-snapshot'
SNAPSHOT_FLAG_VERSION = (2, 1, 267)
_versions = {}


def claude_version(executable, timeout=10):
    """The (major, minor, patch) of this Claude Code binary, or None when it cannot be told.

    Asked once per binary (an upgrade installs a new binary path), never fatal. An answer that took longer than `timeout`
    seconds (10 by default) is None, and asked again next time.
    """
    path = shutil.which(executable)
    if path is None:
        return None
    key = os.path.realpath(path)
    if key not in _versions:
        try:
            output = subprocess.run([path, '--version'], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=timeout).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        found = re.search(r'(\d+)\.(\d+)\.(\d+)', output)
        if not found:
            return None
        _versions[key] = tuple(int(part) for part in found.groups())
    return _versions[key]


def known_version(executable):
    """The version of this Claude Code binary if it was asked already, or None. Starts nothing."""
    path = shutil.which(executable)
    return _versions.get(os.path.realpath(path)) if path else None


def bridge_problem(executable):
    """Why this Claude Code cannot run the bridge, or None. A version that cannot be read is not a reason."""
    version = claude_version(executable)
    if version is not None and version < MIN_BRIDGE_VERSION:
        return (f'Claude Code {".".join(map(str, version))} is older than '
                f'{".".join(map(str, MIN_BRIDGE_VERSION))}, which the multiverse mod needs')
    return None


# A resume whose session Claude has no conversation for starts it fresh under the same ID (PR #3), and says which
# case it is: never used, or a saved conversation that went missing (Claude deletes them after cleanupPeriodDays).
# The notes say what this launch does, which holds even when the launch then fails at startup.
NEVER_USED = ('Claude has no saved conversation for this session: the agent was stopped before its first message, '
              'so this launch starts it fresh under the same session ID')
CONVERSATION_MISSING = ("Claude's saved conversation for this session is missing (Claude deletes conversations older "
                        'than its cleanupPeriodDays setting): this launch starts it fresh under the same session ID, '
                        'without its earlier context')
# Earlier records joined a note like these onto native_mode.fallback_reason; launch-only causes filter them out.
FRESH_NOTES = (NEVER_USED, CONVERSATION_MISSING,
               'No saved Claude conversation for this session; started it fresh under the same session ID',
               'Claude has no saved conversation for this session: the agent was stopped before its first message, '
               'so it started fresh under the same session ID',
               "Claude's saved conversation for this session is missing (Claude deletes conversations older than its "
               'cleanupPeriodDays setting): the agent started fresh under the same session ID, without its earlier context')
FRESH_SESSION = FRESH_NOTES[2]  # the first note's text, kept for callers that name it
LAUNCH_ONLY = 'This agent is launch-only'


def fresh_start(session, environment):
    """The note for resuming `session` fresh, or None when Claude has its conversation and resume continues it."""
    if not session.native_id or has_saved_conversation(session.native_id, environment, (session.workspace,)):
        return None
    return CONVERSATION_MISSING if had_conversation(session, environment) else NEVER_USED


started_fresh = fresh_start  # resume_notice's `fresh_start` keyword shadows the function there


def had_conversation(session, environment):
    """Whether this session ever had a message, from records that outlive Claude's transcript. False means no
    evidence, never proof: Claude prunes its prompt history too, and a person's prompts leave mv2 nothing else."""
    directory = Path(session.session_file).parent if session.session_file else None
    return bool((directory and (_stored_message(directory, session.native_id)
                                or _context_since_move(directory, session.native_id)))
                or _typed_prompt(session.native_id, environment) and not _only_commands(session, environment))


def _stored_message(directory, native_id):
    """A message core sent to this session whose row the mod confirmed was stored in the conversation."""
    try:
        state = retry_missing(lambda: read(directory / 'inbox-state.json'))
    except (OSError, ValueError):
        return False
    for message_id, record in state.items() if isinstance(state, dict) else ():
        if not isinstance(record, dict):
            continue
        attempts = record.get('attempts') if isinstance(record.get('attempts'), list) else []
        if record.get('target_session') != native_id and not any(
                isinstance(attempt, dict) and attempt.get('native_session_id') == native_id for attempt in attempts):
            continue
        ids = [message_id, *(attempt.get('native_message_id') for attempt in attempts if isinstance(attempt, dict))]
        for identifier in ids:
            try:
                path = directory / 'claude-receipts' / f'{normalize_session_id(identifier)}.json'
            except (ValueError, TypeError, AttributeError):
                continue
            receipt = mod_receipt(path, identifier)
            if receipt and receipt[0] == 'delivered':  # a refusal, or anything else, is no delivery
                return True
    return False


def _context_since_move(directory, native_id):
    """Context the mod reported during the last launch, after the agent last moved to this session (/clear)."""
    try:
        usage = retry_missing(lambda: read(directory / 'runtime.json')).get('usage')
        tokens = usage['context']['tokens']
        reported = moment(usage['reported_at'])
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return False
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0 or reported is None:
        return False
    moved = None
    try:
        for line in (directory / 'sessions.jsonl').read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            at = moment(row.get('at')) if isinstance(row, dict) and row.get('to') == native_id else None
            if at and (moved is None or at > moved):
                moved = at
    except OSError:
        pass
    return moved is None or reported > moved


def _typed_prompt(native_id, environment):
    """A prompt typed into this session, in Claude's own prompt history (each line names its sessionId)."""
    path = claude_home(environment) / 'history.jsonl'
    needle = f'"sessionId":"{native_id}"'.encode()
    try:
        if not path.exists():
            return False
        with open_regular(path) as stream:
            tail = b''
            while chunk := stream.read(1 << 20):
                if needle in tail + chunk:
                    return True
                tail = chunk[-len(needle):]
    except (OSError, Unreadable):
        return False
    return False


# Typed alone, these start no conversation.
NO_MESSAGE = ('/exit', '/quit', '/clear', '/new', '/reset', '/compact', '/model')


def _only_commands(session, environment):
    """Whether only such commands were typed into this session. Claude removes old lines one by one, so this is known
    only where its history file begins before the conversation did."""
    last = None
    try:
        began = _began(session, environment)
        with open_regular(claude_home(environment) / 'history.jsonl') as stream:
            for row in map(json.loads, stream):
                at = row['timestamp'] / 1000
                mine = row.get('sessionId') == session.native_id
                if (not (at < began if last is None else last <= at)
                        or mine and (at < began or row['display'].split(' ')[0] not in NO_MESSAGE)):
                    return False
                last = at
        return True
    except (OSError, Unreadable, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def _began(session, environment):
    """When this conversation began, with this agent and in the Claude home that is read now. Raises or gives None
    when that can't be told."""
    directory, home = Path(session.session_file).parent, os.path.realpath(claude_home(environment))
    if session.native_id in _record(directory / 'inbox-state.json'):
        return None
    moves = [row for row in map(json.loads, _record(directory / 'sessions.jsonl').splitlines())
             if session.native_id in (row['from'], row['to'])]
    if moves:
        fresh = len(moves) == 1 and moves[0]['reason'] == 'clear' and moves[0]['to'] == session.native_id
        return moment(moves[0]['at']).timestamp() if fresh and moves[0]['home'] == home else None
    created = moment(read(directory / 'properties.json')['created_at']).timestamp()
    requests = [launch / 'request.json' for launch in (directory / 'launches').iterdir()]
    kept = abs(min(path.stat().st_mtime for path in requests) - created) < 300  # the launch that made the agent
    made = [read(path) for path in requests]
    homes = {os.path.realpath(claude_home(request['env'])) if request['env'].get('HOME') else None for request in made}
    # A task or a message may have been its prompt, whether Claude lists it or not.
    quiet = all(request.get('task_launch') is False and request['resume_message_id'] is None for request in made)
    return created if session.native_id == session.agent_id and kept and quiet and homes == {home} else None


def _record(path):
    return path.read_text() if path.exists() else ''


BODY_LIMIT = 16 << 20  # a row over this comes without its data
NO_STORAGE = "mv2 has no record of this agent's Claude storage; resume it once"


def reading_storage(session):
    """(home, why) for reading a session's transcript: the recorded home only, never this process's.

    One exception (draft 7 6.2): inside the agent's own session, whose MV2_AGENT_DIR is the
    agent's folder, the inherited environment is the launch's own, so an agent launched before mv2 recorded its
    storage can read until its next resume: CLAUDE_CONFIG_DIR (a relative one against the workspace), else
    HOME/.claude, as its real path, the form session_home records.
    """
    if session.home:
        return (session.home, None) if os.path.isabs(session.home) else (None, NO_STORAGE)
    agent = Path(session.session_file).parent if session.session_file else None
    own = os.environ.get('MV2_AGENT_DIR')
    if agent is None or not own or os.path.realpath(own) != os.path.realpath(agent):
        return None, NO_STORAGE
    value = os.environ.get('CLAUDE_CONFIG_DIR')
    if value:
        home = value if os.path.isabs(value) else os.path.join(session.workspace or '', value)
    else:
        home = os.path.join(os.environ.get('HOME') or str(Path.home()), '.claude')
    return (os.path.realpath(home), None) if os.path.isabs(home) else (None, NO_STORAGE)


def _check(reader):
    """Core's deadline and snapshot check, between the steps of a read."""
    if reader is not None:
        reader.check()


def _deadline(reader):
    """Between the rows of one page, only the deadline: core checks the snapshot itself before the page and before it
    returns, and checking it per row made a large history read several times slower."""
    if reader is not None and time.monotonic() >= reader.deadline:
        reader.check()


def _stored_line(handle, item):
    """A row's line from the open transcript, which must still hold what the index read there."""
    handle.seek(item.offset)
    line = handle.read(item.size)
    if len(line) != item.size or hashlib.sha256(line).hexdigest()[:16] != item.digest:
        raise TranscriptRowsChanged()
    return line


VIEWS = 4  # views kept per transcript index, one per tip a reader asked for


def _empty_view(state, reason, *, retry=False, absent=False):
    """A view without rows. `absent`: Claude's home is known and has no file. Only then may core answer from its store."""
    return TranscriptView(source=TranscriptSource(state=state, reason=reason, retry=retry, native_absent=absent), rows=(), history=(),
                          context_from=0, tip=None, gap=None, history_version=0)


def _room(reader):
    """Whether a read's deadline leaves ROW_SAVE_MARGIN, enough to load or save the optional saved index."""
    return reader is None or reader.deadline - time.monotonic() >= ROW_SAVE_MARGIN


def _row_store(session):
    """The agent's ROW_STORE folder, beside its session file; None when the session has none."""
    return Path(session.session_file).parent / ROW_STORE if session.session_file else None


def _names(item, label):
    # A row that names a command gives its command and args whatever its label: a local command's echo after its
    # caveat is command_output, and still the row that names it.
    return label == 'command' or item.mark == 'command-name'


def _reads_text(item, label):
    """Whether a row's fact reads its text: a view reads it from the transcript for a row taken from a saved index,
    which keeps none. A prompt that joined the running turn is still its sender's words."""
    return label in ('prompt', 'command') or label == 'mid_turn' and item.kind == 'user' or _names(item, label)


def _fact(item, label, source):
    command, args = rows_source.command_of(item.head) if _names(item, label) else (None, None)
    call = item.answers[0] if item.kind == 'user' and item.tool_result and item.answers else item.companion
    return RowFact(position=rows_source.position_of(item), ref=item.ref, kind=item.kind, label=label, source=source,
                   call_id=call, command=command, args=args, stop=item.stop, ends_turn=rows_source.ends_turn(item),
                   at=item.at, size=item.size, preview=item.head[:200] if _reads_text(item, label) else '',
                   typed=rows_source.typed(item, label), turn_end_state=rows_source.turn_end_state(item))


def launch_storage(session, environment):
    """Where a launch's Claude keeps its transcripts, as an environment for claude_home, or None if unknown.

    session.home is pinned before the launch starts; failing that, the launch's own environment. Never this
    process's: a recheck run elsewhere, or after HOME changed, would read another storage, find nothing, and
    take that as proof a prompt never arrived.
    """
    home = getattr(session, 'home', None)
    if isinstance(home, str) and os.path.isabs(home):
        return {'CLAUDE_CONFIG_DIR': home}
    source = environment or {}
    if source.get('CLAUDE_CONFIG_DIR'):  # Claude would resolve a relative one against a working directory we don't know
        return {'CLAUDE_CONFIG_DIR': source['CLAUDE_CONFIG_DIR']} if os.path.isabs(source['CLAUDE_CONFIG_DIR']) else None
    return {'HOME': source['HOME']} if source.get('HOME') and os.path.isabs(source['HOME']) else None


def prompt_evidence(native_id, prompt, since, environment, workspaces=()):
    """(answer, why) for whether Claude recorded `prompt`, a launch's command-line first prompt, in session
    `native_id` from `since` on, reading the storage `environment` names.

    The answer is True for a user row with it, False when the transcript is missing or complete and has none,
    and None when that can't be told. Then `why` says what can't be read and what to fix, or is None where
    core's own facts are missing (no session, prompt, storage, or `since` not an aware time).
    """
    start, text = moment(since), (prompt or '').strip()
    if not native_id or not text or start is None or start.tzinfo is None or not environment:
        return None, None
    try:
        paths = session_transcripts(native_id, environment, workspaces)
    except Unreadable as error:
        return None, f"Claude's storage folder {error.path} can't be read: restore read access to it"
    damaged = None
    for path in paths:
        try:
            rows = raw_rows(path)
        except (OSError, Unreadable):
            return None, f"Claude's transcript {path} can't be read: restore read access to it"
        for row in rows:
            if row is DAMAGED:  # damaged, or the last row cut short while it was being written
                damaged = damaged or path
                continue
            message = row.get('message') if isinstance(row, dict) and row.get('type') == 'user' else None
            content = message.get('content') if isinstance(message, dict) else None
            body = content if isinstance(content, str) else ' '.join(
                str(block.get('text', '')) for block in content if isinstance(block, dict)) if isinstance(content, list) else ''
            if text not in body:
                continue
            when = moment(row.get('timestamp'))
            try:
                if when is None or when >= start:  # a matching row with no usable time still counts as evidence
                    return True, None
            except TypeError:  # a time without a zone can't be compared
                return True, None
    if damaged:
        return None, f"Claude's transcript {damaged} has a damaged or unfinished row: if Claude is still writing it, wait"
    return False, None


def _delivery_row(row):
    """What one transcript row says about mv2's deliveries: ('id', msg_id) for the peer prompt a message runs as
    after an interruption, or an older mod's mid-turn steer (both carry Claude's stamp of the message ID),
    ('text', text, timestamp) for a prompt, None for any other row, or False when a row of either kind is
    malformed (valid JSON in the wrong shape is damage, never an empty message)."""
    if not isinstance(row, dict):
        return False
    if row.get('type') == 'attachment':
        attachment = row.get('attachment')
        if not isinstance(attachment, dict):
            return False
        if attachment.get('type') != 'queued_command':
            return None
        origin = attachment.get('origin', {})
        if not isinstance(attachment.get('prompt'), str) or not isinstance(origin, dict) \
                or not isinstance(origin.get('msg_id', ''), str):
            return False
        if origin.get('msg_id'):
            return 'id', origin['msg_id']
        return 'text', attachment['prompt'], row.get('timestamp') or attachment.get('timestamp')
    if row.get('type') == 'user':
        origin = row.get('origin')
        if isinstance(origin, dict) and origin.get('kind') == 'peer' and 'msg_id' in origin:
            return ('id', origin['msg_id']) if isinstance(origin['msg_id'], str) and origin['msg_id'] else False
        message = row.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, str):
            return 'text', content, row.get('timestamp')
        if not isinstance(content, list) or not all(isinstance(block, dict) and isinstance(block.get('type'), str)
                                                    and (block['type'] != 'text' or isinstance(block.get('text'), str))
                                                    for block in content):
            return False
        return 'text', '\n'.join(block['text'] for block in content if block['type'] == 'text'), row.get('timestamp')
    return None


RECEIPT_WINDOW = timedelta(minutes=1)  # the mod writes a prompt receipt milliseconds after its row is stored


def _receipt(directory, receipts, message_id):
    """A message's delivery receipt: (route, time or None) from the mod's file, else the ledger's copy of it; None
    when there is none; False when one exists but can't be read or isn't a receipt."""
    value = None
    if directory is not None:
        receipt = mod_receipt(Path(directory) / 'claude-receipts' / f'{message_id}.json', message_id)
        if receipt is False:
            return False
        # Not delivered is no receipt to place; the ledger's copy may still say.
        if receipt and receipt[0] == 'delivered':
            value = {'route': receipt[1], 'delivered_at_ms': receipt[2]}
    if value is None:
        value = (receipts or {}).get(message_id)
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('route') not in RECEIPT_ROUTES:
        return False
    at = value.get('delivered_at_ms')
    when = datetime.fromtimestamp(at / 1000, timezone.utc) if type(at) is int and at > 0 else None
    return value['route'], when


# A late message's age at the end of its sender line ("Message from NAME (sent 25 min ago):", after any
# "(in universe U)"): core ages the frame it prepares and the mod ages it again when the row is stored, so framed
# texts are compared without it, and without anything else changed.
AGED = re.compile(r' \(sent \d+ (?:min|hours?|days?) ago\)(?=:$)')
SENDER = re.compile(r'^Message from .+:$')
SENT = re.compile(r'[0-9][0-9T:.+\-Z]*')  # the send time the mod's tag pattern accepts



RECEIPT_ROUTES = ('prompt', 'mid-turn', 'peer-prompt')  # where a delivered message's row was stored
# Routes whose row is a user row, one of the copies identical texts share: its receipt owns one. (A peer prompt's row
# normally carries its msg_id too, but one that lost it is just text, and its receipt must still hold its copy.)
COPY_ROUTES = ('prompt', 'peer-prompt')


def mod_receipt(path, identifier):
    """The mod's receipt for one delivery attempt: ('delivered', route, time in ms or None), ('refused', definite,
    reason), None when there is no file, or False when it can't be read or isn't a receipt for `identifier` in the
    shape the mod writes."""
    value = _json_record(path)
    if value is None or value is False:
        return value
    if not isinstance(value.get('id'), str) or value['id'].lower() != str(identifier).lower():
        return False
    if value.get('delivered') is False:
        reason = value.get('reason')
        return ('refused', value.get('definite') is True, reason) if isinstance(reason, str) and reason else False
    if 'delivered' in value or value.get('route') not in RECEIPT_ROUTES:
        return False
    at = value.get('at')
    return 'delivered', value['route'], at if type(at) is int and at > 0 else None


COMMANDS = Path(__file__).with_name('commands.json')
FORMS = ('runs', 'prompt', 'screen', 'settings', 'managed', 'person', 'hidden')
RUNNABLE = ('runs', 'prompt', 'settings')


def command_table():
    """Claude Code's built-ins mv2 slash may run, as claude-support's version check classified them:
    (the Claude Code version it was checked on, {name: {'bare': form, 'args': form}})."""
    table = json.loads(COMMANDS.read_text())
    commands = table['commands']
    if not isinstance(commands, dict) or any(not isinstance(forms, dict) or not set(forms) <= {'bare', 'args'}
                                             or not set(forms.values()) <= set(FORMS) for forms in commands.values()):
        raise ValueError(f'{COMMANDS} does not classify its commands')
    return table['claude_code'], commands


def _agent_name(session):
    """The agent's name from its record beside the session file, for advice that names it; None when unreadable."""
    record = (_json_record(Path(session.session_file).parent / 'properties.json', 1 << 20, replaced=True)
              if session.session_file else None)
    name = record.get('name') if record else None
    return name if isinstance(name, str) and name.strip() and not any(c.isspace() for c in name) else None


def _restart(session):
    """How the person gets an agent onto the current mod, naming it when its record says who it is."""
    name = _agent_name(session)
    return f'mv2 kill {name}, then mv2 resume {name}' if name else 'mv2 kill, then mv2 resume'


def _form_refusal(forms, version):
    """Why these forms of a built-in don't run, each a screen or not in the table at all, with the version once."""
    why = ['it opens an interactive screen' if form == 'screen' else "it isn't classified" for form in forms]
    reason = why[0] if len(set(why)) == 1 else f'Bare, {why[0]}; with arguments, {why[1]}'
    return f"{reason} {'on' if forms[-1] == 'screen' else 'for'} Claude Code {version}"


def slash_entry(item, version, table):
    """One listed command as mv2 slash describes it: whether it needs arguments, or why it never runs."""
    name = item['name']
    entry = SlashCommand(name=name, description=item.get('description') or '', source=item.get('source') or 'builtin',
                         plugin=item.get('plugin'))
    if entry.source != 'builtin':
        return entry  # a plugin's, the person's or an MCP server's: it prints or prompts
    forms = table.get(name)
    if forms is None:
        return replace(entry, refused=f'Not classified for Claude Code {version}: mv2 runs a built-in command only once '
                                      'its version check has classified it')
    bare, args = forms.get('bare'), forms.get('args')
    if 'managed' in (bare, args):
        return replace(entry, refused='mv2 manages this; use the mv2 command instead')
    if 'person' in (bare, args):
        return replace(entry, refused='Claude runs it only when the person asks for it in the session')
    if 'hidden' in (bare, args):
        return replace(entry, refused='Its output is written into the conversation for the model, not returned to mv2')
    # A settings form also saves the choice as the person's Claude default for every new session: core runs it only
    # for a person (decision H1) and says so.
    entry = replace(entry, changes_settings='settings' in (bare, args))
    if bare not in RUNNABLE:
        if args not in RUNNABLE:
            # What is left is a screen or a form the table leaves out (not classified), and each says which.
            reason = _form_refusal((bare, args), version)
            return replace(entry, refused=reason[0].upper() + reason[1:])
        return replace(entry, needs_args=True)
    return entry


RECEIPT_BYTES = 1 << 16  # a receipt is a few short fields; anything larger isn't one
ANSWER_BYTES = 1 << 22  # an ask answer holds the model's text


def _json_record(path, limit=RECEIPT_BYTES, *, replaced=False):
    """A small JSON object file: the dict, None when there is no file, False when it can't be read, isn't a regular
    file, is over `limit` bytes or isn't a JSON object. It is opened without waiting (open_regular): core reads
    receipts while holding the agent's launch and delivery locks, so a FIFO at its name must never block."""
    try:
        with (retry_missing(lambda: open_regular(path)) if replaced else open_regular(path)) as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        return None
    except (OSError, Unreadable):
        return False
    if len(data) > limit:
        return False
    try:
        value = json.loads(data)
    except ValueError:
        return False
    return value if isinstance(value, dict) else False


def without_age(text):
    """`text` with no age in its sender line, for comparing framed texts."""
    first, newline, rest = text.partition('\n')
    return AGED.sub('', first, count=1) + newline + rest if SENDER.match(first) else text


def message_delivered(native_id, message_id, text, since, environment, workspaces=(), framed=True, cohort=(),
                      directory=None, receipts=None, active=()):
    """(answer, why) for whether a message Claude accepted reached session `native_id`'s conversation.

    Never confirms falsely: when in doubt the answer is None (can't tell). True for our receipt, or a peer row
    that carries our message ID. Otherwise a stored copy of the framed text (a message the mod typed in, equal to
    it once stripped, a steer's queued_command row included) counts once, by its row
    uuid across transcript copies. `cohort` holds the session's other acceptances as (message_id, framed text,
    since). Among those with our text, an exact receipt (the mod's file in `directory`, else the ledger's in
    `receipts`) first takes its own copy: a prompt or peer-prompt receipt the one unused copy stored between its
    accept time and it, within a minute (none, or more than one, leaves this unknown; a peer prompt's row that
    kept its msg_id is an ID row instead); a mid-turn receipt, an older peer row with its ID, none. The remaining copies go to the others from their accept
    times on, oldest first. False only when every transcript that could hold it was read whole and no copy is
    left from our accept time on. With `framed` False, `text` is only the body (older records): a match is not
    proof, since another message can share it; its absence still is. An identical acceptance in `active` (accepted by
    the current live launch) with no receipt yet may still write one for a stored copy, so it leaves us unknown;
    copies of one row uuid that disagree on its type, text or time make that row unknown, whatever order they're
    read in.
    """
    start, needle = moment(since), (without_age(text) if framed else text or '').strip()
    if not native_id or not needle or start is None or start.tzinfo is None or not environment:
        return None, None
    ours = _receipt(directory, receipts, message_id) if message_id else None
    if ours:
        return True, None
    if ours is False:
        return None, "This message's delivery receipt can't be read"
    try:
        paths = session_transcripts(native_id, environment, workspaces)
    except Unreadable as error:
        return None, f"Claude's storage folder {error.path} can't be read: restore read access to it"
    damaged, ids, versions, prints, conflicting = None, set(), {}, {}, set()
    for path in paths:
        try:
            rows = raw_rows(path)
        except (OSError, Unreadable):
            return None, f"Claude's transcript {path} can't be read: restore read access to it"
        for row in rows:
            # A damaged line, or the last row cut short while it was being written, is damage like a malformed row.
            row, seen = (None, False) if row is DAMAGED else (row, _delivery_row(row))
            if seen is False:
                damaged = damaged or path
                continue
            uuid = row.get('uuid') if isinstance(row.get('uuid'), str) and row.get('uuid') else None
            if uuid is not None:  # every copy of a row must agree on what it proves
                # Exactly what allocation reads: the raw ID or text, and a text row's own time selection.
                proof = (row.get('type'), *(seen if seen else (None,)))
                if prints.setdefault(uuid, proof) != proof:
                    conflicting.add(uuid)
            if seen and seen[0] == 'id':
                versions.setdefault(uuid or object(), []).append(('id', seen[1], None, path))
            elif seen and (without_age(seen[1]).strip() == needle if framed else needle in seen[1]):
                versions.setdefault(uuid or object(), []).append(('text', None, seen[2], path))
    copies = []
    for key, found in versions.items():
        uuid = key if isinstance(key, str) else None
        if uuid in conflicting:
            if any(kind == 'text' or value == message_id for kind, value, _, _ in found):
                damaged = damaged or found[0][3]  # copies that disagree prove nothing about this message
            continue  # another message's ID row in doubt: it isn't counted as confirmed either
        kind, value, stamp, path = found[0]
        if kind == 'id':
            ids.add(value)
            continue
        when = moment(stamp)
        if when is None or when.tzinfo is None or uuid is None:
            damaged = damaged or path  # a copy that can't be placed in time, or told from another copy
        else:
            copies.append(when)  # once per uuid, however many copies of the transcript hold it
    if message_id and message_id in ids:
        return True, None
    if damaged:
        return None, f"Claude's transcript {damaged} has a damaged or unfinished row: if Claude is still writing it, wait"
    if not framed:
        if any(when >= start for when in copies):
            return None, ("Only this message's body was recorded, and its conversation holds that body, which another "
                          "message could also carry: delivery can't be told from the text alone")
        return False, None
    rivals, holders = [], []
    for entry in cohort or ():
        if not (isinstance(entry, (tuple, list)) and len(entry) == 3 and all(isinstance(part, str) for part in entry)):
            return None, 'An earlier acceptance on this session has an incomplete record'
        other, other_text, other_since = entry
        if other == message_id or other in ids or without_age(other_text).strip() != needle:
            continue
        accepted = moment(other_since)
        if accepted is None or accepted.tzinfo is None:
            return None, 'An earlier acceptance of the same text has no usable accept time'
        if directory is None and not receipts:
            return None, "Another acceptance of the same text can't be checked for a receipt: no agent folder"
        receipt = _receipt(directory, receipts, other)
        if receipt is False or receipt and receipt[0] in COPY_ROUTES and receipt[1] is None:
            return None, "Another acceptance of the same text has a receipt that can't be placed in time"
        if receipt and receipt[0] in COPY_ROUTES:
            holders.append((receipt[1], accepted))
        elif not receipt and other in (active or ()):
            return None, ("An identical message the live launch accepted may still be stored and confirmed: check again "
                          "once it is confirmed or its launch has ended")
        elif not receipt:  # a mid-turn receipt is an older peer row with its ID: it takes no prompt copy
            rivals.append((accepted, other, False))
    free = sorted(copies)
    for written, accepted in sorted(holders):
        mine = [index for index, when in enumerate(free) if accepted <= when <= written and written - when <= RECEIPT_WINDOW]
        if not mine:
            return None, "A receipt for another message of the same text names a copy the transcript doesn't show"
        if len(mine) > 1:  # which copy it was is a guess, and the guess could decide another message
            return None, "A receipt for another message of the same text could match more than one stored copy"
        free.pop(mine[0])
    for accepted, _, is_ours in sorted([*rivals, (start, message_id or '', True)]):
        taken = next((index for index, when in enumerate(free) if when >= accepted), None)
        if is_ours:
            if taken is not None:
                return True, None
            if any(when >= start for when in copies):
                return None, ("This text was stored fewer times than it was accepted, and the copies went to other "
                              "identical messages: delivery can't be told for this one")
            return False, None
        if taken is not None:
            free.pop(taken)
    return None, None


def prompt_recorded(native_id, prompt, since, environment):
    """prompt_evidence's answer alone: True, False or None."""
    return prompt_evidence(native_id, prompt, since, environment)[0]


PROMPTS_FOLDER = 'claude-prompts'
PROMPT_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
QUEUE_FILE = 'claude-queue.json'  # mv2's messages Claude holds now, written by the mod (queue.ts)
QUEUE_ENTRIES = 512               # far more than an agent's queue holds; a file with more isn't the mod's


def queue_report(record, session, read_at):
    """The mod's queue file as queued_prompts' value: only for this launch and conversation, and complete only when
    the mod said so and every entry reads. Entries name a delivery attempt by its ID (delivery_attempt_ids), as
    receipts do; anything else in the file about the queue (the person's prompts) isn't there to read. The report's
    time is the mod's for a view of this launch, else `read_at`, when the file was found not to say."""
    def unknown(reason, entries=(), observed=None):
        return {'entries': list(entries), 'coverage': 'unknown', 'reason': reason, 'observed_at': observed or read_at}
    if record is None:
        return unknown("This launch's mv2 plugin hasn't written its queue report yet; a plugin from before this mv2 "
                       "writes none until the agent's next start")
    # An exact integer version: JSON true equals 1 in Python.
    if (record is False or type(record.get('schema')) is not int or record['schema'] != 1
            or not isinstance(record.get('entries'), list)):
        return unknown("The agent's queue report can't be read")
    if record.get('launch_id') != session.launch_id:
        return unknown("The agent's queue report is from another launch")
    if record.get('session_id') != session.native_id:
        return unknown("The agent's queue report is for another conversation")
    observed = _short(record.get('observed_at'), 64)
    entries, unread = [], len(record['entries']) > QUEUE_ENTRIES
    for item in record['entries'][:QUEUE_ENTRIES]:
        ident = item.get('message_id') if isinstance(item, dict) else None
        if (not isinstance(ident, str) or PROMPT_ID.fullmatch(ident) is None or item.get('mode') not in ('follow-up', 'steer')
                or item.get('since') is not None and _short(item.get('since'), 64) is None):
            unread = True
            continue
        entries.append({'message_id': ident, 'mode': item['mode'], 'since': item.get('since'), 'native_id': None})
    if unread:
        return unknown("The agent's queue report has entries mv2 can't read", entries, observed)
    if record.get('coverage') != 'complete':
        reason = _short(record.get('reason'), 400) or "The agent's mv2 plugin can't tell everything Claude holds"
        return unknown(reason, entries, observed)
    return {'entries': entries, 'coverage': 'complete', 'reason': None, 'observed_at': observed or read_at}
PROMPT_FILE = re.compile(rf'({PROMPT_ID.pattern})\.json')
PROMPT_BYTES = 1 << 20  # a published prompt keeps its call's input to 64 KiB, JSON-escaped
PROMPT_KINDS = ('permission', 'question', 'plan', 'form')
PROMPTS_SINCE = (2, 1, 319)  # the first Claude Code its answer path was checked on, live
SUBAGENT_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
PROMPT_ROWS = 16 << 20  # how far an outcome read looks into the transcript, from where the prompt opened
NOT_TAKEN_SECONDS = 5  # Claude records a hook's decision at once; this long without one, it didn't take it


def checked_version():
    """The Claude Code version the last version check covered (defaults.json)."""
    return json.loads(Path(__file__).with_name('defaults.json').read_text())['checked_cli_version']


def _version(text):
    found = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', text) if isinstance(text, str) else None
    return tuple(map(int, found.groups())) if found else None


def _short(value, limit=4096):
    return value if isinstance(value, str) and len(value) <= limit else None


def published_prompt(record, id, session):
    """A prompt the mod published, as core lists it, or None when it isn't this launch's and conversation's open
    prompt or doesn't read as one. An answer path not checked on its Claude Code version is listed, not answerable. A
    damaged detail loses only the call's details, never the prompt."""
    if not record or record.get('schema') != 1 or record.get('id') != id or record.get('kind') not in PROMPT_KINDS:
        return None
    if record.get('launch') != session.launch_id or session.native_id and record.get('session') != session.native_id:
        return None
    summary, detail, reason = _short(record.get('summary'), 512), record.get('detail'), record.get('reason')
    if summary is None or type(record.get('answerable')) is not bool or reason is not None and _short(reason) is None:
        return None
    detail = detail if isinstance(detail, dict) else {}
    schema = prompt_schema(record)
    if schema is None:
        return None
    choices, questions, duplicate = schema
    answerable = record['answerable'] and not duplicate
    if duplicate and record['answerable']:  # Claude's dialog tells them apart by place; an answer by label can't
        reason = 'Two of its options have the same label: answer it in the terminal'
    claude = _version(record.get('claude'))
    if answerable and (claude is None or not PROMPTS_SINCE <= claude <= _version(checked_version())):
        answerable = False
        reason = (f"mv2's answers aren't checked on Claude Code {record.get('claude') or 'of unknown version'}: answer it in "
                  'the terminal')
    return {'id': id, 'kind': record['kind'], 'summary': summary, 'display': prompt_display(record, questions), 'detail': detail,
            'request': prompt_request(record),
            'asked_at': _short(record.get('asked_at'), 64),
            'tool': _short(record.get('tool'), 256), 'choices': choices, 'questions': questions, 'answerable': answerable,
            'reason': reason if not answerable else None, 'subagent': _short(record.get('subagent'), 256)}


MEANINGS = ('allow', 'allow_session', 'allow_always', 'deny', 'deny_always', 'stop', 'dismiss', 'approve_plan',
            'keep_planning', 'other')  # core's set (types.PromptChoiceMeaning)
SAVING = ('allow_always', 'deny_always')


def _short_label(text):
    """An 'other' choice's short label as core takes it: 1 to 24 printable characters, not all blank. Core checks
    every character with str.isprintable and refuses the whole listing otherwise (a bidi control, say)."""
    return isinstance(text, str) and 0 < len(text) <= 24 and text.isprintable() and bool(text.strip())


def choice_meaning(item):
    """{'meaning', 'short'} the mod published for a choice, or both None: an older mod's choice, one outside core's
    set, an 'other' without a plain short label of at most 24 characters, or a named meaning that disagrees with
    saves_rule (core would refuse the whole listing; 'other' may save or not). Core fills the short label of every
    meaning but 'other'."""
    meaning, short = item.get('meaning'), item.get('short')
    if (meaning not in MEANINGS or meaning != 'other' and (meaning in SAVING) != item['saves_rule']
            or meaning == 'other' and not _short_label(short)):
        return {'meaning': None, 'short': None}
    return {'meaning': meaning, 'short': short if meaning == 'other' else None}


TOOL_TITLES = {'Bash': ('Run a command', 'command'), 'Edit': ('Edit a file', 'file_path'),
               'MultiEdit': ('Edit a file', 'file_path'), 'Write': ('Write a file', 'file_path'),
               'NotebookEdit': ('Edit a notebook', 'notebook_path'), 'Read': ('Read a file', 'file_path'),
               'Glob': ('Find files', 'pattern'), 'Grep': ('Search files', 'pattern'), 'WebFetch': ('Fetch a web page', None),
               'WebSearch': ('Search the web', 'query'), 'Task': ('Start a subagent', 'description'),
               'Agent': ('Start a subagent', 'description'), 'Skill': ('Use a skill', 'skill')}
TOOL_LINES = {'Bash': ('description',), 'Grep': ('path', 'glob'), 'Glob': ('path',), 'WebFetch': ('prompt',),
              'Task': ('subagent_type',), 'Agent': ('subagent_type',)}
DISPLAY_LINES, DISPLAY_LINE = 8, 200


def _url_host(value):
    """A fetched URL's host and port, for display: never its credentials, path, query or fragment, any of which can
    hold a secret (a signed link's token, a password before the host)."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    host = f'[{host}]' if ':' in host else host
    return f'{host}:{port}' if port else host


def _plain(text, limit):
    """Printable text cut to `limit` characters with an ellipsis; None when nothing printable is left."""
    if not isinstance(text, str):
        return None
    text = ''.join(ch if ch.isprintable() else ' ' for ch in text).strip()
    if not text:
        return None
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def prompt_display(record, questions):
    """What the prompt asks, in core's display shape ({title, subject, lines}), from what the mod published: the tool
    and its input for a permission, the questions, the plan, or the form's server and message."""
    kind, detail = record['kind'], record.get('detail') if isinstance(record.get('detail'), dict) else {}
    data = detail.get('input') if isinstance(detail.get('input'), dict) else {}
    title, subject, lines = None, None, []
    if kind == 'question':
        title = 'Answer a question' if len(questions) == 1 else f'Answer {len(questions)} questions'
        subject = questions[0]['header'] if len(questions) == 1 else None
    elif kind == 'plan':
        title = 'Approve the plan'
        lines = [line for line in str(data.get('plan') or '').splitlines() if line.strip()]
    elif kind == 'form':
        title, subject = 'Fill in a form', detail.get('server')
        lines = str(detail.get('message') or '').splitlines()
    else:
        tool = record.get('tool') if isinstance(record.get('tool'), str) else ''
        mcp = re.fullmatch(r'mcp__(.+?)__(.+)', tool)
        if mcp:
            title, subject = 'Use an MCP tool', f'{mcp[1]}: {mcp[2]}'
        elif tool in TOOL_TITLES:
            title, key = TOOL_TITLES[tool]
            value = data.get(key) if key else None
            text = value if isinstance(value, str) else ''
            subject = _url_host(data.get('url')) if tool == 'WebFetch' else text.splitlines()[0] if text.splitlines() else None
            lines = [data[k] for k in TOOL_LINES.get(tool, ()) if isinstance(data.get(k), str)] + text.splitlines()[1:]
        else:
            title = f'Use {tool}' if tool else 'Allow a tool'
    kept = [cut for line in lines if (cut := _plain(line, DISPLAY_LINE)) is not None][:DISPLAY_LINES]
    return {'title': _plain(title, 80) or 'Answer a prompt', 'subject': _plain(subject, 500), 'lines': kept}


REQUEST_TEXT, REQUEST_BYTES = 64 * 1024, 256 * 1024  # core's bounds for one text and for the whole request, in UTF-8


def _whole_cut():
    """Core's mark for a request that can't be given whole: nothing else beside it, its length unknown."""
    return {'cut': {'$': None}}


def prompt_request(record):
    """What a permission would allow, in core's shape (types.PromptRequest), from the call's input the mod published;
    None for a question, plan or form. The mod cuts each text to 64K characters and names each cut; here each is cut to
    core's 64 KiB of UTF-8, and the longest again until the whole fits. One that can't be given whole, as a mod's
    preview or a damaged record with no input, is core's whole-request mark."""
    detail = record.get('detail') if isinstance(record.get('detail'), dict) else {}
    data, marked, tool = detail.get('input'), detail.get('cut'), record.get('tool') if isinstance(record.get('tool'), str) else ''
    if record.get('kind') != 'permission':
        return None
    if not isinstance(data, dict):  # a damaged record: the call's input is gone
        return _whole_cut()
    if not isinstance(marked, dict):
        if data.keys() == {'truncated', 'preview'} and data['truncated'] is True:  # a mod kept only a preview
            return _whole_cut()
        marked = {}  # an older mod's, which kept an input up to 64 KiB whole
    text = lambda value: value if isinstance(value, str) else None
    edits = [data] if tool == 'Edit' else data.get('edits') if tool == 'MultiEdit' and isinstance(data.get('edits'), list) else None
    request, sources = {}, {}  # sources: a text's path here -> its path in the call's input, where the mod cut it
    if tool == 'Bash' and text(data.get('command')) is not None:
        request, sources = {'command': data['command']}, {'command': 'command'}
        if text(detail.get('cwd')) is not None:
            request['cwd'] = detail['cwd']
    elif tool == 'Write' and text(data.get('file_path')) is not None and text(data.get('content')) is not None:
        request = {'changes': [{'path': data['file_path'], 'action': 'write', 'content': data['content']}]}
        sources = {'changes[0].path': 'file_path', 'changes[0].content': 'content'}
    elif edits and text(data.get('file_path')) is not None and all(
            isinstance(edit, dict) and text(edit.get('old_string')) is not None and text(edit.get('new_string')) is not None for edit in edits):
        request = {'changes': [{'path': data['file_path'], 'action': 'edit', 'old': edit['old_string'], 'new': edit['new_string'],
                                **({'all': True} if edit.get('replace_all') is True else {})} for edit in edits]}
        for index in range(len(edits)):
            within = '' if tool == 'Edit' else f'edits[{index}].'
            sources |= {f'changes[{index}].path': 'file_path', f'changes[{index}].old': f'{within}old_string',
                        f'changes[{index}].new': f'{within}new_string'}
    elif tool == 'WebFetch' and text(data.get('url')) is not None:
        request, sources = {'url': data['url']}, {'url': 'url'}
    else:
        if mcp := re.fullmatch(r'mcp__(.+?)__(.+)', tool):
            request = {'server': mcp[1], 'tool': mcp[2]}
        # A key holding '.', '[' or ']' would make a cut's path name two places, and one past 64 KiB core refuses.
        if _odd_keys(data):
            return _whole_cut()
        request['input'] = data
    cut = {}

    def bound(value, path, limit):
        if isinstance(value, dict):
            return {key: bound(child, f'{path}.{key}' if path else key, limit) for key, child in value.items()}
        if isinstance(value, list):
            return [bound(child, f'{path}[{index}]', limit) for index, child in enumerate(value)]
        if not isinstance(value, str):
            return value
        short = value.encode()[:limit].decode(errors='ignore')
        source = sources.get(path, path.removeprefix('input.') if path.startswith('input.') else None)
        if source in marked or short != value:
            cut.setdefault(path, marked.get(source) if isinstance(marked.get(source), int) else len(value))
        return short
    request = bound(request, '', REQUEST_TEXT)
    if any(len(path.encode()) > REQUEST_TEXT for path in cut):  # a cut's path, deep in long keys, past core's bound
        return _whole_cut()
    while len(json.dumps({**request, 'cut': cut}, ensure_ascii=False).encode()) > REQUEST_BYTES:
        longest = max(_texts(request), key=lambda found: len(found[1].encode()), default=None)
        if longest is None or len(longest[1]) < 2:
            return _whole_cut()
        request = _shorten(request, longest[0], cut)
    return {**request, **({'cut': cut} if cut else {})}


def _odd_keys(value):
    """Whether a key anywhere in `value` holds '.', '[' or ']', or is longer than core takes."""
    if isinstance(value, dict):
        return any(re.search(r'[.\[\]]', key) or len(key.encode()) > REQUEST_TEXT or _odd_keys(child) for key, child in value.items())
    return isinstance(value, list) and any(_odd_keys(child) for child in value)


def _texts(value, path=''):
    """(path, text) for every text in `value`, as core names their paths."""
    if isinstance(value, dict):
        return [found for key, child in value.items() for found in _texts(child, f'{path}.{key}' if path else key)]
    if isinstance(value, list):
        return [found for index, child in enumerate(value) for found in _texts(child, f'{path}[{index}]')]
    return [(path, value)] if isinstance(value, str) else []


def _shorten(value, target, cut, path=''):
    """`value` with the text at `target` cut to half its UTF-8, its whole length kept in `cut`."""
    if isinstance(value, dict):
        return {key: _shorten(child, target, cut, f'{path}.{key}' if path else key) for key, child in value.items()}
    if isinstance(value, list):
        return [_shorten(child, target, cut, f'{path}[{index}]') for index, child in enumerate(value)]
    if path != target:
        return value
    cut.setdefault(path, len(value))
    return value.encode()[:len(value.encode()) // 2].decode(errors='ignore')


def prompt_schema(record):
    """(choices, questions, whether an option label repeats) as the mod published them, or None when they don't read
    as a prompt's: what an answer is checked against, and what an outcome's person_answer is filtered by."""
    choices, questions, duplicate = [], [], False
    for item in record.get('choices') or []:
        if (not isinstance(item, dict) or not isinstance(item.get('id'), str) or not re.fullmatch(r'[a-z_0-9]{1,64}', item['id'])
                or _short(item.get('label'), 512) is None or type(item.get('saves_rule')) is not bool
                or type(item.get('takes_message')) is not bool or any(c['id'] == item['id'] for c in choices)):
            return None
        choices.append({**{k: item[k] for k in ('id', 'label', 'saves_rule', 'takes_message')}, **choice_meaning(item)})
    for item in record.get('questions') or []:
        if not isinstance(item, dict) or _short(item.get('id')) is None or _short(item.get('question')) is None:
            return None
        options, labels = [], set()
        for pair in item.get('options') or []:
            if not isinstance(pair, list) or len(pair) != 2 or _short(pair[0], 512) is None or _short(pair[1]) is None:
                return None
            if pair[0] in labels:
                duplicate = True
                continue
            labels.add(pair[0])
            options.append([pair[0], pair[1]])
        questions.append({'id': item['id'], 'question': item['question'], 'header': _short(item.get('header'), 512) or '',
                          'options': options, 'multiple': item.get('multiple') is True, 'free_text': item.get('free_text') is not False,
                          'secret': False, 'required': True})
    return choices, questions, duplicate


def prompt_answer_problem(prompt, answer):
    """Why the mod would refuse this answer to this prompt (the same checks it makes), or None."""
    message = answer.message if isinstance(answer.message, str) and answer.message.strip() else None
    if prompt['kind'] == 'question':
        given = dict(answer.answers or {})
        if answer.choice is not None:
            return 'A question prompt is answered per question, not with a choice'
        if set(given) != {q['id'] for q in prompt['questions']}:
            return 'Answer every question it asks, and only those'
        for question in prompt['questions']:
            labels = tuple(given[question['id']] or ())
            if not labels or not all(isinstance(label, str) and label.strip() for label in labels):
                return 'Every question needs an answer'
            if len(labels) > 1 and not question['multiple']:
                return 'That question takes one answer'
        return None
    choice = next((c for c in prompt['choices'] if c['id'] == answer.choice), None)
    if choice is None:
        return 'That choice is not offered for this prompt'
    if choice['saves_rule'] and answer.allow_rule is not True:
        return "That choice also saves a rule to the person's settings, so only the person can choose it"
    if message is not None and not choice['takes_message']:
        return 'That choice takes no message'
    if answer.answers:
        return 'This prompt asks no questions'
    return None


# How Claude words a person's refusal in the call's result (2.1.332). A No with text typed after Tab lets the agent
# carry on with that text, as mv2's deny does with its message; a plain No or Esc stops the turn ("[Request
# interrupted by user for tool use]" follows), which no choice mv2 offers does. A note may follow either, behind a
# flag of Claude's.
REJECTED = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file "
            "edit, the new_string was NOT written to the file). ")
SAID = 'To tell you how to proceed, the user said:\n'
STOP_WORDS = 'STOP what you are doing and wait for the user to tell you how to proceed.'
REJECT_NOTE = ("\n\nNote: The user's next message may contain a correction or preference. Pay close attention \u2014 "
               "if they explain what went wrong or how they'd prefer you to work, consider saving that to memory for "
               "future sessions.")
# A question's "Chat about this" (2.1.332): stored as a refusal whose "the user said" text is Claude's own, never the
# person's words.
CHAT_WORDS = 'The user wants to clarify these questions.'

# Claude's own choices, which no choice mv2 offers describes. Each has its own id and long label, and never a message.
STOPPED = {'choice': 'stop', 'label': 'No, or Esc (the turn stopped)', 'meaning': 'stop'}
# Claude stores its stop alike on every dialog: a permission's plain No or Esc, a question's Esc, a plan's Esc or an
# empty "Tell Claude what to change". The label says what the person did on that kind of prompt.
STOP_LABELS = {'question': 'Cancelled with Esc (the turn stopped)', 'plan': 'Esc, or no change given (the turn stopped)'}


def _stopped(kind):
    return {**STOPPED, 'label': STOP_LABELS.get(kind, STOPPED['label'])}
CHAT = {'choice': 'chat', 'label': 'Chat about the questions instead of answering them', 'meaning': 'other',
        'short': 'Chat about this'}
AUTO_MODE = {'choice': 'auto_mode', 'label': 'Yes, and switch to auto mode for this session', 'meaning': 'other',
             'short': 'Allow, auto mode'}
# A plan approved into a mode other than default (where edits are asked for, mv2's own approval): approve_plan, as
# mv2's is, its label naming the mode.
PLAN_MODES = {'auto': 'Yes, and use auto mode', 'acceptEdits': 'Yes, and auto-accept edits',
              'bypassPermissions': 'Yes, and bypass permissions', 'dontAsk': "Yes, and don't ask"}
# How the person answered an MCP server's form (ElicitationResult's action); its contents are never kept.
FORM_ANSWERS = {
    'accept': {'choice': 'submit', 'label': 'Submit the form', 'meaning': 'other', 'short': 'Submit form'},
    'decline': {'choice': 'decline', 'label': 'Decline the form', 'meaning': 'deny'},
    'cancel': {'choice': 'cancel', 'label': 'Cancel the form (Esc)', 'meaning': 'dismiss'},
}
MODE = re.compile(r'[A-Za-z]{1,32}')
# Claude raises no hook between its dialog's answer and the call running, and stores no row that orders a mode change
# against the call (its permission-mode rows are snapshots at save points), so the mode after, read once the call
# ran, also holds any change the person made while it ran. A changed mode is read as the person's choice only for a
# call proved short: one that drew no progress, of a tool that draws its progress whenever it runs long (Bash) or runs
# locally without waiting (the file tools).
SHORT_TOOLS = ('Bash', 'Read', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'Glob', 'Grep', 'LS')


def _mode(value):
    return value if isinstance(value, str) and MODE.fullmatch(value) else None


def _scoped(scope, end):
    """Which choice a person's session- or always-scoped allow was. Claude stores only the scope, so the offered
    choices of that scope (allow_session, allow_session_2, ...) are told apart by the permission modes the mod
    recorded: one from a setMode suggestion fits when the mode after is its mode, any other when the mode didn't
    change. Exactly one fit is that choice. With none, a session-scoped allow that switched to auto mode is Claude's
    own "Yes, and switch to auto mode", which it never offers plugins. Anything else, or an end record with no modes,
    is {}: the person answered, and which choice it was can't be told. Only an always-scoped allow with one offered
    choice of that scope, none switching mode, needs no modes: Claude saves a rule only for an offered suggestion. A
    changed mode pins nothing unless the call was proved short (SHORT_TOOLS, no progress drawn: the mod ended its
    prompt with cause person when it did); a kept mode still pins the choice that kept it."""
    base = 'allow_session' if scope == 'session' else 'allow_always'
    offered = [c.get('id') for c in end.get('choices') or () if isinstance(c, dict)]
    candidates = [c for c in offered if isinstance(c, str) and re.fullmatch(base + r'(_[0-9]+)?', c)]
    modes = end.get('modes') if isinstance(end.get('modes'), dict) else {}
    before, after = _mode(end.get('mode_before')), _mode(end.get('mode_after'))
    if before is None or after is None:
        return {'choice': candidates[0]} if scope == 'always' and len(candidates) == 1 and candidates[0] not in modes else {}
    if after != before and (end.get('cause') == 'person' or end.get('tool') not in SHORT_TOOLS):
        return {'unpinned': 'mode_changed'}  # the mode changed while the call may have been running
    fits = [c for c in candidates if (_mode(modes.get(c)) == after if c in modes else after == before)]
    if len(fits) == 1:
        return {'choice': fits[0]}
    if not fits and scope == 'session' and after == 'auto' and before != 'auto':
        return dict(AUTO_MODE)
    return {}


def _person(decision, row, text=None, end=None):
    """What the person chose, from the call's stored result (`text`, its words) and the prompt's end record (its
    kind, offered choices and the modes the mod recorded): their choice, or their answers to its questions; {} when
    they answered but which choice can't be told. A refusal with text they typed is mv2's deny with that text as its
    message; a question's "Chat about this" and a plain No or Esc are Claude's own choices; a refusal in words mv2
    doesn't know stays a deny, its effect unread."""
    end = end if isinstance(end, dict) else {}
    if decision.get('decision') == 'reject' or row.get('toolDenialKind') == 'user-rejected':
        if isinstance(text, str) and text.startswith(REJECTED + SAID):
            said = text[len(REJECTED + SAID):]
            said = said[:-len(REJECT_NOTE)] if said.endswith(REJECT_NOTE) else said
            if end.get('kind') == 'question' and said.startswith(CHAT_WORDS):
                return dict(CHAT)
            return {'choice': 'deny', 'message': said} if said.strip() else {'choice': 'deny'}
        if isinstance(text, str) and text.startswith(REJECTED + STOP_WORDS):
            return _stopped(end.get('kind'))
        return {'choice': 'deny'}
    result = row.get('toolUseResult')
    answers = result.get('answers') if isinstance(result, dict) else None
    if isinstance(answers, dict) and answers:
        return {'answers': {q: v for q, v in answers.items() if isinstance(q, str) and isinstance(v, str)}}
    if end.get('kind') == 'plan':
        # Claude stores every approval of a plan alike (accept, session-scoped): only the mode after tells them apart.
        after = _mode(end.get('mode_after'))
        if after is None:
            return {}
        if after == 'default':
            return {'choice': 'allow'}
        return {'choice': f'approve_{after}', 'label': PLAN_MODES.get(after, f'Yes, and switch to {after} mode'),
                'meaning': 'approve_plan'}
    if decision.get('grantScope') == 'session':
        return _scoped('session', end)
    if decision.get('source') == 'user_permanent':
        return _scoped('always', end)
    return {'choice': 'allow'}


def sent_decision(end):
    """The decision the mod returned with the answer it sent, 'allow' or 'deny', from its end record (the mod's own
    mapping: a question's answers and a plan's approval allow, every allow choice allows, deny denies), or None."""
    kind, choice = end.get('kind'), end.get('choice')
    if kind == 'question':
        return 'allow' if choice is None else None
    if kind not in ('permission', 'plan') or not isinstance(choice, str):
        return None
    if choice == 'deny':
        return 'deny'
    if choice == 'allow' or kind == 'permission' and re.fullmatch(r'allow_(session|always)(_[0-9]+)?', choice):
        return 'allow'
    return None


def prompt_call_evidence(session, end):
    """What Claude stored for the prompt's call after it opened: {'hook': its decision, 'person': what the person
    chose, 'resolved': whether the call has its result, 'conflict': whether the rows disagree}, or None when the
    call or its transcript can't be read.

    Only this session's own transcript counts: the end record's path must be one of this conversation's transcripts
    in the launch's recorded storage (session.home; linked project folders included), never another storage that
    holds a file of the same name, and never this process's default storage."""
    call = end.get('tool_use_id')
    source = end.get('transcript')
    storage = launch_storage(session, None)
    if not isinstance(call, str) or not call or not isinstance(source, dict) or not session.native_id or storage is None:
        return None
    path = source.get('path')
    if not isinstance(path, str) or Path(path).name != f'{session.native_id}.jsonl':
        return None
    try:
        own = {os.path.realpath(found) for found in
               rows_source.session_transcripts(session.native_id, storage, (session.workspace,), links=True)}
    except (OSError, rows_source.Unreadable):
        return None
    if os.path.realpath(path) not in own:
        return None
    offset = source.get('offset')
    agent = end.get('subagent')
    if agent is not None:
        # A subagent's rows are in its own transcript beside this conversation's: that file, found from the
        # conversation's own, never one the record names.
        if not isinstance(agent, str) or not SUBAGENT_ID.fullmatch(agent):
            return None
        path = Path(path).parent / session.native_id / 'subagents' / f'agent-{agent}.jsonl'
        offset = end.get('subagent_offset')
    try:
        with rows_source.open_regular(path) as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(offset if type(offset) is int and 0 <= offset <= size else 0)
            data = handle.read(PROMPT_ROWS)
    except (OSError, rows_source.Unreadable):
        return None
    found = {'hook': None, 'person': None, 'resolved': False, 'conflict': False}
    hooks = set()
    needle = call.encode()
    for line in data.split(b'\n'):
        if needle not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        # Another conversation's row in this file. A row with no sessionId field is taken as this session's; an
        # explicit null names none, as the delivery evidence reader holds. In a subagent's file, another agent's too.
        if ('sessionId' in row and row['sessionId'] != session.native_id
                or agent is not None and 'agentId' in row and row['agentId'] != agent):
            found['conflict'] = True
            continue
        attachment = row.get('attachment')
        if isinstance(attachment, dict) and attachment.get('type') == 'hook_permission_decision' and attachment.get('toolUseID') == call:
            hooks.add(attachment.get('decision'))
        content = (row.get('message') or {}).get('content') if isinstance(row.get('message'), dict) else None
        block = next((b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result'
                      and b.get('tool_use_id') == call), None) if isinstance(content, list) else None
        if block is not None:
            found['resolved'] = True
            words = block.get('content')
            if isinstance(words, list):  # text blocks, as a result may also be stored
                words = ''.join(b.get('text', '') for b in words if isinstance(b, dict) and isinstance(b.get('text'), str))
            decision = row.get('permissionDecision') if isinstance(row.get('permissionDecision'), dict) else {}
            origin = decision.get('source')
            if origin == 'hook':
                hooks.add({'accept': 'allow', 'reject': 'deny'}.get(decision.get('decision'), decision.get('decision')))
            elif isinstance(origin, str) and origin.startswith('user') or row.get('toolDenialKind') == 'user-rejected':
                found['person'] = _person(decision, row, words, end)
    # One decision, or the rows disagree: two decisions, or a hook's and the person's both for one call. A word other
    # than allow or deny never matches the decision mv2 sent (prompt_settled), so it is never credited either.
    if len(hooks) > 1 or hooks and found['person'] is not None:
        found['conflict'] = True
    found['hook'] = next(iter(hooks)) if len(hooks) == 1 else None
    return found


CONTRADICTED = {'state': 'unknown', 'cause': 'contradicted', 'reason': (
    "Claude's stored rows for this call don't match the answer mv2 sent, so mv2 can't tell whose answer took.")}


def closed_outcome(end):
    """The state and cause a prompt's end record alone gives, with nothing Claude stored: what the mod's prompt.closed
    event carries (hooks/prompts.ts closedOutcome) and what a metadata-only outcome returns. An answer mv2 sent is
    'submitted' here; core puts its own record's state on it."""
    how, cause = end.get('how'), end.get('cause')
    if how == 'sent':
        return {'state': 'submitted', 'cause': None}
    if how == 'refused':
        return {'state': 'refused', 'cause': 'invalid_answer'}
    if cause == 'person':  # a form's action is its answer; anyone else's pick is read once the call's result is stored
        return {'state': 'person', 'cause': 'person' if end.get('kind') == 'form' else 'choice_pending'}
    if cause in ('interrupted', 'turn_ended', 'stopped'):
        return {'state': 'gone', 'cause': cause}
    return {'state': 'gone', 'cause': 'closed'}


def prompt_settled(end, evidence, session=None):
    """The outcome core records, from how the mod ended the prompt and what Claude stored (prompt_call_evidence)."""
    if evidence and evidence['conflict']:
        return dict(CONTRADICTED)
    if end['how'] == 'sent':
        if evidence and evidence['hook'] is not None:
            # A decision row proves which call, not that it is mv2's: it must be the decision mv2 sent.
            if evidence['hook'] != sent_decision(end):
                return dict(CONTRADICTED)
            return {'state': 'answered', 'saved_rule': end.get('saved_rule') is True, 'reason': None}
        if evidence and evidence['person'] is not None:
            person = {k: v for k, v in evidence['person'].items() if k != 'unpinned'}
            return {'state': 'person', 'cause': 'person', 'person_answer': person,
                    'reason': 'The person answered it in the terminal first; mv2 did not replace their answer.'}
        if evidence and evidence['resolved']:
            return {'state': 'unknown', 'reason': "Claude finished the call but didn't record whose answer it took."}
        at = end.get('at')
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(at.replace('Z', '+00:00'))).total_seconds()
        except (AttributeError, TypeError, ValueError):
            age = None
        if age is not None and age < NOT_TAKEN_SECONDS:
            return {'state': 'submitted', 'reason': None}
        return {'state': 'unknown', 'cause': 'not_taken', 'reason': (
            "Claude hasn't recorded taking mv2's answer. For some prompts it takes only a refusal from a plugin (one "
            "auto mode couldn't classify, for example), so this one may still be waiting in the terminal.")}
    cause = end.get('cause')
    if evidence and evidence['person'] is not None or cause == 'person':
        person = evidence['person'] if evidence and isinstance(evidence['person'], dict) else None
        if person is None and end.get('kind') == 'form' and end.get('action') in FORM_ANSWERS:
            person = dict(FORM_ANSWERS[end['action']])  # a form leaves no rows: its end record has the action
        unpinned = person.pop('unpinned', None) if isinstance(person, dict) else None
        if person is None and cause == 'person' and end.get('kind') != 'form':
            # The person answered (their allowed call ran), and Claude hasn't stored the call's result yet: what they
            # chose is read from it once it is, while this launch and conversation are still the prompt's.
            current = (session is not None and session.state == 'running' and end.get('launch') == session.launch_id
                       and end.get('session') == session.native_id)
            if evidence is not None and not evidence['resolved'] and current:
                return {'state': 'person', 'cause': 'choice_pending', 'person_answer': None,
                        'reason': ("The person answered it in the terminal first; what they chose is read once Claude "
                                   "stores the call's result. Nothing was sent.")}
            return {'state': 'person', 'cause': 'person', 'person_answer': None, 'reason': (
                "The person answered it in the terminal first; what they chose couldn't be read. Nothing was sent.")}
        found = person or {}
        # Claude stores Esc on its dialog as the person's rejection, the same as a plain No: both stop the turn.
        reason = ({'question': 'The person cancelled it in the terminal first (Esc), which stopped the turn.',
                   'plan': 'The person stopped it in the terminal first (Esc, or no change given), which stopped the turn.'}
                  .get(end.get('kind'), 'The person refused it in the terminal first (No, or Esc), which stopped the turn.')
                  if found.get('meaning') == 'stop' else
                  'The person refused it in the terminal first and told the agent how to proceed.'
                  if found.get('choice') == 'deny' and 'message' in found else
                  'The person refused it in the terminal first.' if found.get('choice') == 'deny' else
                  "The person answered it in the terminal first; mv2 can't tell which of its choices, since the "
                  "permission mode changed while the call ran." if unpinned == 'mode_changed' else
                  "The person answered it in the terminal first; which of its choices they picked can't be told."
                  if person == {} else
                  'The person answered it in the terminal first.')
        return {'state': 'person', 'cause': 'person', 'person_answer': person, 'reason': reason + ' Nothing was sent.'}
    if cause in ('interrupted', 'turn_ended', 'stopped'):
        return {'state': 'gone', 'cause': cause, 'reason': None}
    # Stopping the agent closed it, whatever the old mod saw last (its calls end as it stops): its launch is no
    # longer the agent's, or it is but no longer runs and Claude stored no result for the call. A person's answer
    # always leaves one (an allow runs the tool; No and Esc store their rejection).
    launch = end.get('launch')
    if isinstance(launch, str) and launch and session is not None and session.launch_id and launch != session.launch_id:
        return {'state': 'gone', 'cause': 'stopped', 'reason': None}
    if session is not None and session.state != 'running' and evidence is not None and not evidence['resolved']:
        return {'state': 'gone', 'cause': 'stopped', 'reason': None}
    # Nothing better is known: it closed during its own launch, without a record of who answered.
    return {'state': 'gone', 'cause': 'closed', 'reason': (
        "The prompt closed before mv2's answer reached it, most likely answered in the terminal. Nothing was sent.")}


def ignored_storage(caller, effective, home=None):
    """A caller's CLAUDE_CONFIG_DIR that the resume replaced with the recorded storage, named as Codex names an
    ignored CODEX_HOME; None when it is unset, the same storage, or nothing says where the kept one is.

    The kept storage is the launch's CLAUDE_CONFIG_DIR when it had one; else, for the default storage, its
    recorded home (session.home), or HOME/.claude of the launch environment. Never this process's.
    """
    requested = (caller or {}).get('CLAUDE_CONFIG_DIR')
    if not isinstance(requested, str) or not requested:
        return None
    effective = effective or {}
    saved = effective.get('CLAUDE_CONFIG_DIR')
    if not (isinstance(saved, str) and saved):
        launch_home = effective.get('HOME')
        saved = (home if isinstance(home, str) and os.path.isabs(home)
                 else os.path.join(launch_home, '.claude') if isinstance(launch_home, str) and os.path.isabs(launch_home)
                 else None)
    if saved is None:
        return None
    try:
        kept = Path(saved).expanduser().resolve()
        if Path(requested).expanduser().resolve() == kept:
            return None
    except (OSError, ValueError, RuntimeError):
        return None  # a diagnostic can't claim a storage choice it couldn't check
    return f'Kept its saved Claude storage {json.dumps(str(kept))}; ignored CLAUDE_CONFIG_DIR={json.dumps(requested)}.'


def launch_only_cause(launch):
    """Why a launch has no connection by design: its harness setting, or what kept an auto launch from the mod."""
    if launch.get('policy') == 'plain':
        return 'its harness sets inbox_bridge to false'
    text = str(launch.get('fallback_reason') or '')
    for note in FRESH_NOTES:  # resume joins its fresh-start note on; it is no cause (the older one holds a '; ')
        text = text.replace(note, '')
    return '; '.join(part for part in text.split('; ') if part.strip()) or 'it was launched without the bridge'


@dataclass(frozen=True)
class Bridge:
    """What one launch's terminal-hosted integration, the multiverse mod, can do now.

    `launched`: this launch loaded the mod (not plain, not an auto fallback). `registered`: the mod
    reported itself for this launch, so its inbox exists. `ready`: steering, `ask` and receipts can be used
    now. `reason` says why not. `launch_only`: the launch has no connection, so restarting it as it is can't
    give it one. `final`: that is the harness's own setting (inbox_bridge false), so no later launch will
    either; an auto launch that fell back because this Claude was too old is not final, since it connects
    once Claude is updated and the agent resumed. None of this is a service or a reconnectable terminal.
    """
    launched: bool
    registered: bool
    ready: bool
    reason: str | None
    launch_only: bool = False
    final: bool = False


def bridge_of(enabled, session):
    """The `Bridge` of a launch: the harness setting says whether the mod is wanted, the launch's own record
    whether it ran (an auto launch may have fallen back to plain), and the mod's report whether it is up."""
    launch = session.native_mode or {}
    plain = launch.get('mode') == 'plain'
    launched = bool(enabled) and not plain
    registered = bool(launched and session.native_id and session.endpoint
                      and session.endpoint.transport == 'unix-lines' and session.bridge in BRIDGES)
    ready = registered and session.state == 'running'
    # Launch-only: restarting as configured now can't connect it. The setting is off (final), or an auto launch
    # fell back because this Claude was too old (until it is updated). A launch made while the setting was off,
    # with it on now, is a restart case: a resume connects it.
    launch_only = not enabled or (plain and launch.get('policy') != 'plain')
    if ready:
        reason = None
    elif launch_only:  # first: resuming a launch-only agent would not connect it
        cause = launch_only_cause({'policy': 'plain'} if not enabled else launch)
        reason = f'{LAUNCH_ONLY}: {cause}'
    elif session.state in ('stopped', 'dormant', 'failed'):
        reason = NOT_RUNNING
    else:
        reason = NOT_REGISTERED
    return Bridge(launched, registered, ready, reason, launch_only, final=launch_only and not enabled)


def ask_refusal(bridge, session):
    """The ASK_CODES code of a side question refused before Claude is asked. A launch-only one has no side questions:
    for good when the harness setting is off (unsupported), until Claude is updated when an auto launch fell back for
    its version (unchecked). A stopped agent isn't running. A running or starting one whose mod hasn't registered yet
    isn't ready: mv2 sets no deadline for the registration, so it can't tell one that never will. Its launch record
    can, though: a registration under a bridge this mv2 doesn't know, or a launch with no conversation or inbox socket
    recorded, never becomes ready on this launch (failed), as an agent whose state mv2 can't tell isn't known to run."""
    if bridge.launch_only:
        return 'unsupported' if bridge.final else 'unchecked'
    if bridge.reason == NOT_RUNNING:
        return 'not_running'
    reachable = bool(session.native_id and session.endpoint and session.endpoint.transport == 'unix-lines')
    known = session.bridge is None or session.bridge in BRIDGES
    return 'not_ready' if reachable and known and session.state in ('running', 'starting') else 'failed'


def unavailable(bridge):
    """Why send or ask can't run now. A launch-only one is flagged, so core advises no plain restart, and says
    whether that is final (core may close its messages) or lasts until Claude is updated and the agent resumed."""
    return NativeResult('unavailable', bridge.reason,
                        {'launch_only': True, 'final': bridge.final} if bridge.launch_only else None)


# This launch's identity, also put in Claude's own settings: a project's settings file may set the same variables for
# the session, and would win over the environment mv2 starts Claude with. Not PATH, which a project may well extend.
IDENTITY = ('MV2_UNIVERSE', 'MV2_AGENT_ID', 'MV2_AGENT_DIR', 'MV2_LAUNCH_ID', 'MV2_CONTROL_SOCKET', 'MV2_RUN_DIR',
            'MV2_CLI', 'MV2_PYTHON', 'MV2_SOURCE')
CONNECT = '. Remove it'
PLAIN = 'set settings.inbox_bridge to false to start without the live connection'


def _remove(blockers):
    return 'remove those settings' if len(blockers) > 1 else 'remove that setting'


def _universe(values, environment, definition):
    """The universe a launch runs in, or None."""
    return plugins.universe_of(values.get('agent_dir')) or next(
        (folder for folder in (environment.get('MV2_UNIVERSE'), *list(Path(definition).parents)[2:3])
         if folder and (Path(folder) / 'universe.json').is_file()), None)


def _may_be_plain(values, environment, definition):
    """Whether an agent may start without the connection. Not where a plugin is required: that start is refused too."""
    root = _universe(values, environment, definition)
    try:
        return not (root and requirements.required_by(root))
    except (OSError, ValueError):  # which are required can't be told
        return False


def _required(values, environment, definition):
    """The plugins required where a launch runs: none when that can't be told (the launch is refused elsewhere then)."""
    root = _universe(values, environment, definition)
    try:
        return frozenset(requirements.required_by(root)) if root else frozenset()
    except (OSError, ValueError):
        return frozenset()


STAND_IN = '/mv2-stand-in'  # for mv2's own values in the copy Claude checks, so agents share one proof
# The terminal's server, which core knows only once the terminal exists: finalize_launch_argv adds it. Until then its
# room is kept in the size of the settings, for the longest socket path there is, every character written as \uXXXX.
LATE_IDENTITY = 'MV2_TMUX_SOCKET'
LATE_ROOM = 'x' * 108 * 6


def provider_of(settings):
    """The variables that choose Claude's model provider which these settings set for the session."""
    return {key: str(settings['env'][key]) for key, _ in model_table.CHOICE if key in settings.get('env', {})}


def own_settings(context, bridge, *, stand_in=False):
    """mv2's part of a launch's Claude settings.

    The agent's own folder becomes a working directory. `--add-dir` would do it, but since Claude Code 2.1.330 it
    stops the launch at an "Adding a new directory" dialog when the folder is under no folder the person trusts,
    because Claude then also loads the folder's own skills, commands and agents. The folder is mv2's state, and an
    agent only needs to read and write files there, which `permissions.additionalDirectories` grants.

    mv2 sends from outside the session, which Claude holds for approval when the session skips permission prompts,
    so the live connection accepts it."""
    folder = context.values.get('agent_dir')
    identity = {key: context.environment[key] for key in IDENTITY if context.environment.get(key)}
    if identity:
        identity[LATE_IDENTITY] = LATE_ROOM
    return {**({'crossSessionInbound': 'accept'} if bridge else {}),
            **({'permissions': {'additionalDirectories': [STAND_IN if stand_in else folder]}} if folder else {}),
            **({'env': dict.fromkeys(identity, STAND_IN) if stand_in else identity} if identity else {})}


@dataclass(frozen=True)
class LaunchInputs:
    """What the harness definition adds to one launch: its flags, its Claude settings, and why it can't be bridged."""
    arguments: launch_flags.Arguments
    settings: dict
    wheres: tuple
    blockers: tuple
    chosen: tuple = ()  # those of them that are the person's own flags
    model: str | None = None  # the one the flags name


class ClaudeAdapter(ConfiguredAdapter):
    resume_prompt_args = ('--', '{task}')
    delivery_attempt_ids = True  # each delivery attempt has its own message ID, so a receipt names one attempt
    shares_rows = False  # a fork's copied rows are stored again as its own: the same row can read otherwise in a fork
    package = Path(__file__).parent
    supports_bridge = True
    family = 'claude'
    bridge_policy = 'auto'
    storage_env = ('CLAUDE_CONFIG_DIR',)
    plans_bootstrap = True
    grouping_version = rows_source.ROW_DERIVATION
    supports_native_settings = True
    system_prompt_snapshot = 'off'

    @classmethod
    def configured(cls, name, settings):
        # Like Codex: unset is auto, true requires the bridge, false launches plain. `settings['inbox_bridge']`
        # holds the effective on/off (auto is on) for everything that reads it; the policy is kept apart.
        raw = settings.get('inbox_bridge')
        # "off" (the default) resumes with --system-prompt-snapshot off, so the current bootstrap applies; "on"
        # leaves Claude's own snapshot, so a resumed conversation keeps the prompt of its first request.
        settings = dict(settings)
        snapshot = settings.pop('system_prompt_snapshot', 'off')
        if snapshot not in ('off', 'on'):
            raise ValueError('system_prompt_snapshot must be "off" or "on"')
        adapter = super().configured(name, {**settings, 'inbox_bridge': True if raw is None else raw})
        adapter.bridge_policy = 'auto' if raw is None else 'required' if raw is True else 'plain'
        adapter.system_prompt_snapshot = snapshot
        return adapter

    # `--effort LEVEL`: Claude's own flag for the current session only; it saves nothing to the person's settings.
    supports_launch_effort = True

    def spawn(self, context):
        return self._prepare(replace(context, mode='spawn'), None)

    def resume(self, session, context):
        super().resume(session, replace(context, mode='resume'))  # refuses a session that isn't this harness's
        values = {**context.values, 'agent_id': session.agent_id, 'session_id': normalize_session_id(session.native_id),
                  'session_file': session.session_file or '', 'workspace': session.workspace}
        return self._prepare(replace(context, mode='resume', values=values), session)

    def select_launch_options(self, check, *, explicit_model, explicit_effort):
        """The model and effort of a launch: what was asked for or recorded, else the definition's own flags, else its
        default. An effort with no model stays the definition's flag: there is no model to check it against."""
        asked = None if explicit_effort == 'default' else explicit_effort
        found = self._inputs(check.mode, self._check_values(check), check.workspace, definition=check.definition,
                             model=explicit_model, effort=asked, environment=check.environment)
        if explicit_effort == 'default' and found.arguments.effort:
            raise LaunchRefused(f'{check.definition}: --effort {found.arguments.effort} in the flags differs from the '
                                'default effort asked for. Remove one')
        model = explicit_model or found.model or check.model
        return model, check.effort or (found.arguments.effort if model else None)

    def validate_launch(self, check):
        """Refuse what the harness definition sets that a launch could not keep. Starts no session; Claude is asked
        to load explicit settings only, in an empty folder, without its model."""
        found = self._inputs(check.mode, self._check_values(check), check.workspace, definition=check.definition,
                             model=check.model, effort=check.effort, environment=check.environment)
        blockers = [*found.blockers, *(f'{check.definition}: {reason}' for reason in native_settings.turned_off_by_files(
            found.settings, claude_home(check.environment), check.workspace, found.arguments.sources))]
        if blockers and (self.bridge_policy == 'required' or check.operation == 'queue-wake'
                               and self.bridge_policy != 'plain'):
            plain = _may_be_plain(check.values, check.environment, check.definition)
            if self.bridge_policy == 'required':
                raise LaunchRefused('; '.join(blockers) + CONNECT + (f', or {PLAIN}' if plain else ''))
            raise LaunchRefused('; '.join(blockers) + ", so mv2 can't wake a stopped agent to retry a message it sent over the live "
                                f'connection. An agent can still start without the connection if its plugins allow that. {_remove(blockers).capitalize()}'
                                + (", or set settings.inbox_bridge to false if you don't want the live connection" if plain else ''))
        if not found.settings:
            return
        bridge = self.bridge_policy != 'plain' and not blockers
        context = LaunchContext(check.mode, {'agent_dir': STAND_IN}, environment=dict.fromkeys(IDENTITY, STAND_IN))
        candidate = self._merged(own_settings(context, bridge, stand_in=True), found, check.definition)
        plugins._base_fits(candidate)
        where = ' and '.join(found.wheres)
        reason, why = native_settings.verdict(self._prove(check, check.environment, check.workspace), candidate)
        if reason:
            raise LaunchRefused(f'{where}: {reason}')
        if why and (key := native_settings.limit(found.settings, any_hook=True)):
            raise LaunchRefused(native_settings.unproved(where, why, where, key))

    def required_plugin_problem(self, check):
        """A reason that can be seen without running anything why no launch here could prove a required plugin, or None."""
        if self.bridge_policy == 'plain':
            return ('settings.inbox_bridge is false, and a required plugin can only be proved with the live connection. '
                    'Remove it')
        try:
            found = self._inputs(check.mode, self._check_values(check), check.workspace, definition=check.definition,
                                 model=check.model, effort=check.effort, environment=check.environment)
        except LaunchRefused:
            return None  # validate_launch says it
        if found.blockers:
            return ('; '.join(found.blockers) + ', and a required plugin can only be proved with the live connection. '
                    'Remove it')
        home, sources = claude_home(check.environment), found.arguments.sources
        off = native_settings.in_force(found.settings, home, check.workspace, sources)
        if off is None:
            path = native_settings.unreadable(home, check.workspace, sources)
            return f"{path or 'One of the settings files of Claude'} cannot be read, so no required plugin can be proved. Fix it"
        if off['hooks_off']:
            return (f"disableAllHooks in {off['by']['hooks_off']} turns off hooks, so a required plugin that uses hooks or a "
                    'Claude folder cannot be proved. Remove it there')
        return None

    @staticmethod
    def _check_values(check):
        values = {**check.values, 'workspace': str(check.workspace)}
        if check.session is not None and check.session.native_id:
            values['session_id'] = normalize_session_id(check.session.native_id)
        return values

    def _definition(self, context):
        if context.check is not None:
            return context.check.definition
        return Path(context.values.get('harness_dir', self.name)) / 'harness.json'

    def _inputs(self, mode, values, workspace, *, definition, model, effort, environment=None):
        """What the definition adds to a spawn or resume, read and checked. Raises LaunchRefused."""
        settings = getattr(self, 'settings', None) or {}
        arguments = launch_flags.arguments(self.launch_arguments(mode), mode, definition, values=values, effort=effort)
        unset = settings.get('unset_env', ())
        native, wheres = native_settings.fold(definition, getattr(self, 'native_settings', {}), arguments, workspace,
                                              values=values, storage=self.storage_env, unset=unset)
        named = self._named_model(arguments.models, model, definition, {**(environment or {}), **provider_of(native)})
        blockers = [f'{definition}: {reason}' for reason in arguments.no_mod]
        if arguments.socket is not None:
            blockers.append(f"{definition}: {arguments.socket[0]}: --messaging-socket-path replaces mv2's inbox")
        chosen = tuple(blockers)
        blockers += native_settings.no_connection(native, ' and '.join(wheres))
        for key in native_settings.SWITCHES:
            if native_settings.on(self.environment.get(key, '')):
                blockers.append(f'{definition}: settings.env: {key} turns off the multiverse mod')
        if self.environment.get(FUNCTION_HOOKS, '1') != '1':
            blockers.append(f'{definition}: settings.env: {FUNCTION_HOOKS} turns off the multiverse mod')
        if FUNCTION_HOOKS in unset:
            blockers.append(f'{definition}: settings.unset_env: the multiverse mod needs {FUNCTION_HOOKS}')
        return LaunchInputs(arguments, native, wheres, tuple(dict.fromkeys(blockers)), chosen, named)

    def _named_model(self, models, chosen, definition, environment):
        """The one model the flags name. Raises LaunchRefused for two, or one that isn't the launch's own."""
        def same(one, other):
            if one == other:
                return True
            found = [self.check_model(name, environment=environment) for name in (one, other)]
            return all(item.ok is True for item in found) and found[0].model == found[1].model

        named = None
        for where, name in models:
            if named is not None and not same(name, named):
                raise LaunchRefused(f'{definition}: {where}: --model {name} differs from --model {named}. Keep one')
            if chosen and not same(name, chosen):
                raise LaunchRefused(f'{definition}: {where}: --model {name} differs from the model of this launch '
                                    f'({chosen}). Remove one, or use mv2 set-model')
            named = named or name
        return named

    def _cannot_connect(self):
        """Why the definition keeps its launches from connecting, where that shows without an agent."""
        try:
            return '; '.join(self._inputs('spawn', {}, os.getcwd(), definition='harness.json', model=None, effort=None).blockers)
        except LaunchRefused:
            return ''  # the launch and mv2 doctor say what is wrong

    @staticmethod
    def _merged(own, found, definition):
        """mv2's settings and the person's as one object."""
        try:
            return merge_native_settings(own, found.settings, additive=native_settings.Additive(native_settings.PERSON_LISTS))
        except LaunchRefused as error:
            raise LaunchRefused(f'{definition}: {error}') from None

    def _prove(self, check, environment, workspace):
        """Claude's check of one launch's settings, all of them together within one time limit."""
        cache = check.cache if check is not None else {}
        budget = cache.setdefault(('claude-settings-time', str(check.definition), check.operation, check.mode)
                                  if check is not None else 'time', native_settings.Budget())
        executable = self.launch_arguments('spawn').recipe[0]
        return lambda settings, again=False: native_settings.problem(
            executable, settings, claude_version, budget, cache, environment=environment, workspace=workspace, again=again)

    def _launch_command(self, context, *, recipe=None):
        # mv2's own recipe alone: the definition's flags are read and added by _with_definition.
        return super()._launch_command(context, recipe=recipe or self.launch_arguments(context.mode).recipe)

    def _prepare(self, context, session):
        """One launch: connected when it can be, and plain otherwise, saying why."""
        definition = self._definition(context)
        workspace = context.values.get('workspace') or os.getcwd()
        found = self._inputs(context.mode, context.values, workspace, definition=definition, model=context.model,
                             effort=context.effort, environment=context.environment)
        policy, executable = self.bridge_policy, self.launch_arguments(context.mode).recipe[0]
        executable = native_settings.program(executable, context.environment, workspace) or executable
        home, sources = claude_home(context.environment), found.arguments.sources
        problem, blockers, fixes = None, [], []
        if policy != 'plain':
            # auto connects unless this Claude or this definition cannot (and says why), required refuses instead of
            # falling back, plain never loads the mod.
            problem = bridge_problem(executable)
            if problem and policy == 'required':
                raise ValueError(problem)
            blockers = [*found.blockers, *native_settings.turned_off_by_files(found.settings, home, workspace, sources)]
            if blockers and policy == 'required':
                raise LaunchRefused('; '.join(blockers) + CONNECT + (
                    f', or {PLAIN}' if _may_be_plain(context.values, context.environment, definition) else ''))
            steps = (['update Claude Code'] if problem else []) + (
                [_remove(blockers)] if blockers else [])
            if steps:  # what a person can do about it, each entry enough alone
                fixes = [' and '.join(steps)] + ([PLAIN] if _may_be_plain(context.values, context.environment, definition) else [])
            problem = '; '.join((*((problem,) if problem else ()), *blockers)) or None
        bridge = policy != 'plain' and not problem
        socket = context.values.get('control_socket')
        environment = {**self.environment, **({FUNCTION_HOOKS: '1'} if bridge else {})}
        settings = self._merged(own_settings(context, bridge), found, definition)
        unset = (getattr(self, 'settings', None) or {}).get('unset_env', ())
        from .plugin_checks import LaunchChecks
        checks = LaunchChecks(
            reserved=unset, definition=found.settings, where=' and '.join(found.wheres),
            policy=cache(lambda: native_settings.person_policy(found.settings, home, workspace, sources)),
            unreadable=lambda: native_settings.unreadable(home, workspace, sources),
            # A person's own flag is their choice. A settings file may be written by an agent.
            connection_lost=problem if not found.chosen else None, connection_fixes=fixes,
            connection_off='; '.join(found.chosen) or None if policy != 'plain' else f'{definition}: settings.inbox_bridge is false',
            version=claude_version(executable) if policy != 'plain' else known_version(executable),
            mod=MOD if bridge else None,  # mv2's own mod, whose name in Claude a plugin's folder may not have
            required=_required(context.values, context.environment, definition),
            candidate=self._merged(own_settings(context, bridge, stand_in=True), found, definition),
            prove=self._prove(context.check, context.environment, workspace), model=context.model or found.model,
            environment={**context.environment, **self.environment, **provider_of(settings)})
        # Plugins on in the agent's universe: their Claude directories (by Claude version), settings and environment.
        # What mv2 and the definition set never changes. A plain launch takes their environment only: it loads no
        # Claude plugin directory. One that the person chose asks Claude for no version.
        plan = plugins.plan_for(context, 'claude', self.name, version=checks.version if policy != 'plain' else None,
                                bridge=bridge, base_settings=settings, base_environment=environment, checks=checks,
                                native_settings=getattr(self, 'native_settings', None) or None)
        context = context.with_bootstrap(plan.omitted)
        command = super().spawn(context) if session is None else super().resume(session, context)
        if session is not None and fresh_start(session, context.environment):
            # The note itself is the resume's notice (`resume_notice`), which core shows and keeps with the launch.
            command = self._reserve_session(command, session.native_id) or command
        argv = self._with_definition(command.argv, context, found.arguments, bridge, found.model)
        # Whoever set them: the definition's settings and each plugin's. mv2's own hold no secret.
        private = any(native_settings.may_hold_secret(settings) for settings in (
            found.settings, *(offer.claude_settings for offer in plan.offers.values())))
        own = [argv[0]]
        if bridge:
            own += ['--plugin-dir', str(MOD), '--messaging-socket-path', socket]
        if payload := self._payload(plan.claude_settings, None):
            own += ['--settings', payload]
        own += [word for directory in plan.claude_plugin_dirs for word in ('--plugin-dir', directory)]
        removed = command.unset_env
        if bridge:
            # A shell inside a Claude started with --safe-mode or --bare passes the switch on.
            removed = (*removed, *(key for key in native_settings.SWITCHES if key not in plan.environment))
        elif FUNCTION_HOOKS not in plan.environment:
            # A tmux server first started from a Claude session passes its hooks switch on; only the bridge sets it.
            removed = (*removed, FUNCTION_HOOKS)
        # Core checks the model against the launch's environment, and Claude uses the provider its settings choose.
        environment = {**plan.environment, **provider_of(plan.claude_settings)}
        argv = (*own, *argv[1:])
        proved, problems = proof.explain(
            argv, environment, plan.offers.values(), checks.unchecked,
            lambda settings: native_settings.in_force(settings, home, workspace, sources),
            lambda: native_settings.unreadable(home, workspace, sources)) if bridge else ((), {})
        weakened = weaker.limits(
            [plan.offers[name] for name in proved], effective=plan.claude_settings, definition=found.settings,
            where=' and '.join(found.wheres), words=[item.format_map({**context.values, 'model': context.model or ''}) for item in found.arguments.extra],
            place=definition, home=home, files=native_settings.settings_files(home, workspace, sources),
            managed=native_settings.managed_settings_files(), workspace=workspace,
            private=private_files.folder(context.environment.get('MV2_RUN_DIR', ''), self.family) if private else None) if proved else ()
        return replace(command, argv=argv, environment=environment, private_flag='--settings' if private else None,
                       unset_env=tuple(dict.fromkeys(removed)), plugins=plan.record(),
                       proved_plugins=proved, plugin_proof_problems=problems, weakened_limits=weakened,
                       control_endpoint=NativeEndpoint('unix-lines', socket) if bridge else None,
                       native_mode={'policy': policy, 'mode': 'bridge' if bridge else 'plain', 'fallback_reason': problem})

    @staticmethod
    def _payload(settings, tmux_socket):
        """The --settings text, with the terminal's server in it once that is known."""
        variables = {key: value for key, value in settings.get('env', {}).items() if key != LATE_IDENTITY}
        if tmux_socket is not None and variables.get('MV2_AGENT_ID'):
            variables[LATE_IDENTITY] = tmux_socket
        settings = {**{key: value for key, value in settings.items() if key != 'env'}, **({'env': variables} if variables else {})}
        return json.dumps(settings) if settings else None

    def finalize_launch_argv(self, command, *, tmux_socket):
        """The prepared command with its terminal's server among the identity in Claude's settings."""
        argv = list(command.argv)
        if '--settings' in argv:  # mv2's own comes first, and is the only one
            at = argv.index('--settings') + 1
            argv[at] = self._payload(json.loads(argv[at]), tmux_socket)
        return tuple(argv)

    def _with_definition(self, argv, context, arguments, bridge, model):
        """mv2's own command with the definition's flags and added instructions, before any `--`."""
        argv, values = list(argv), {**context.values, 'model': context.model or ''}
        text = argv.index('--append-system-prompt') + 1
        files = tuple(item.format_map(values) for item in arguments.append_files)
        added = [item.format_map(values) for item in arguments.appends]
        if len(files) > 1:  # Claude reads only the last file, and one together with the text
            added = [*(self._instructions(path, context) for path in files), *added]
        argv[text] = '\n\n'.join((argv[text].rstrip('\n') if added else argv[text], *added))
        snapshot = text + 1
        executable = native_settings.program(argv[0], context.environment, values.get('workspace') or os.getcwd()) or argv[0]
        if argv[snapshot:snapshot + 2] == [SNAPSHOT_FLAG, 'off'] and not self._passes_snapshot(executable, arguments):
            del argv[snapshot:snapshot + 2]
        end = argv.index('--', text + 1) if '--' in argv[text + 1:] else len(argv)
        # Everything of mv2's comes first: a kept flag mv2 does not know could take the word after it.
        own = []
        if effort := context.effort or arguments.effort:
            own += ['--effort', effort]
        if model and not context.model:
            own += ['--model', model]
        if len(files) == 1:
            own += ['--append-system-prompt-file', files[0]]
        if arguments.socket is not None and not bridge:
            own += ['--messaging-socket-path', arguments.socket[1].format_map(values)]
        extra = [*own, *(item.format_map(values) for item in arguments.extra)]
        if arguments.unknown_last:
            # A flag this mv2 does not know may take the next word. The name is there twice, so nothing is lost.
            extra.append(f'--name={context.values["name"]}')
        argv[end:end] = extra
        return argv

    def _instructions(self, path, context):
        found = launch_flags.local_path(path, context.values.get('workspace') or os.getcwd())
        try:
            return native_settings.text(found)
        except (OSError, UnicodeError):
            raise LaunchRefused(f'{self._definition(context)}: --append-system-prompt-file {found} cannot be read') from None

    def _passes_snapshot(self, executable, arguments):
        """Whether a resume passes mv2's own `--system-prompt-snapshot off`: not when the harness keeps Claude's
        snapshot, when the definition passes the flag itself, or for a Claude known to be too old for it. Only a
        launch that may connect asks for the version; one that cannot be read keeps the flag."""
        if arguments.snapshot is not None or self.system_prompt_snapshot == 'on':
            return False
        version = None if self.bridge_policy == 'plain' else claude_version(executable)
        return version is None or version >= SNAPSHOT_FLAG_VERSION

    def resume_notice(self, session, caller_environment, effective_environment, *, fresh_start=True):
        """What a resume result adds: a caller's CLAUDE_CONFIG_DIR it ignored for the storage recorded at spawn,
        and a fresh start (same evidence as `resume`), unless core has already said the launch starts fresh."""
        notes = [ignored_storage(caller_environment, effective_environment, session.home),
                 started_fresh(session, effective_environment) if fresh_start else None]
        return ' '.join(note for note in notes if note) or None

    def startup_prompt_evidence(self, session, prompt, since, environment):
        """For a launch that exited during startup with a wake prompt: whether its Claude recorded the prompt.
        Core makes the message a definite failure only on False; True or None keep it uncertain."""
        return prompt_evidence(session.native_id, prompt, since, launch_storage(session, environment),
                               (session.workspace,))[0]

    def message_id_evidence(self, session, message_id, home):
        """Whether a message accepted before the mod wrote receipts reached this session, from its exact message ID
        alone: ok with {'delivered': True} when a well-formed row of the session's transcript under the Claude storage
        `home` carries it (the queued_command row a mid-turn steer becomes), else unknown with why. Never False: no
        text is matched and no absence is read, so a message typed in as a prompt stays unknown (mv2 update's
        one-time pass for older records).
        """
        if not isinstance(home, str) or not os.path.isabs(home):
            return NativeResult('unknown', f'Claude storage {home!r} is not an absolute path')
        if not session.native_id or not message_id:
            return NativeResult('unknown', "This message's session or ID isn't recorded")
        try:
            paths = session_transcripts(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,))
        except Unreadable as error:
            return NativeResult('unknown', f"Claude's storage folder {error.path} can't be read: restore read access to it")
        proofs, found = {}, False
        for path in paths:
            try:
                rows = raw_rows(path)
            except (OSError, Unreadable):
                return NativeResult('unknown', f"Claude's transcript {path} can't be read: restore read access to it")
            for row in rows:
                if row is DAMAGED:
                    continue  # a damaged row elsewhere says nothing about this one
                seen = _delivery_row(row)
                uuid = row.get('uuid') if isinstance(row, dict) and isinstance(row.get('uuid'), str) and row['uuid'] else None
                if uuid is not None:
                    # Every copy of a row, whatever it is, must agree on its session and what it proves (which
                    # tells its kind apart: only an attachment proves an ID), or the row proves nothing; so each
                    # copy is fingerprinted before anything is filtered out.
                    # A row with no sessionId field is taken as this session's; an explicit null names none.
                    named = ('named', json.dumps(row['sessionId'])) if 'sessionId' in row else ('unnamed',)
                    proofs.setdefault(uuid, set()).add((named, seen))
                elif seen == ('id', message_id) and row.get('sessionId', session.native_id) == session.native_id:
                    found = True
        ours = ('id', message_id)
        this = {('unnamed',), ('named', json.dumps(session.native_id))}
        if found or any(len(copies) == 1 and next(iter(copies))[1] == ours and next(iter(copies))[0] in this
                        for copies in proofs.values()):
            return NativeResult('ok', value={'delivered': True})
        return NativeResult('unknown', 'No row of this session carries the message ID')

    def accepted_message_evidence(self, session, message_id, text, since, home, *, framed=True, cohort=(),
                                  receipts=None, active_acceptances=()):
        """Whether a message Claude accepted reached this session's conversation, read from its transcript under
        the Claude storage `home`: ok with {'delivered': bool}, or unknown with the reason (LC-30).

        Claude keeps accepted prompts only in memory, so one still queued when its process died is gone. Core
        asks once the accepting launch has exited and a later launch on the same session has come up idle, so a
        queue any Claude restored would already have run; False then means the message was lost.
        """
        if not isinstance(home, str) or not os.path.isabs(home):
            return NativeResult('unknown', f'Claude storage {home!r} is not an absolute path')
        directory = Path(session.session_file).parent if session.session_file else None
        answer, why = message_delivered(session.native_id, message_id, text, since, {'CLAUDE_CONFIG_DIR': home},
                                        (session.workspace,), framed, cohort, directory, receipts,
                                        tuple(active_acceptances or ()))
        if answer is None:
            return NativeResult('unknown', why or "This message's session, text or accept time isn't recorded")
        return NativeResult('ok', value={'delivered': answer})

    def startup_prompt_evidence_reason(self, session, prompt, since, environment):
        """Asked after startup_prompt_evidence said None: what can't be read and what to fix, in one line
        without the command (core adds it), or None when Claude has nothing to add."""
        answer, why = prompt_evidence(session.native_id, prompt, since, launch_storage(session, environment),
                                      (session.workspace,))
        return why if answer is None else None

    @staticmethod
    def _reserve_session(command, native_id):
        """The command starting this exact session fresh, or None if it does not resume it.

        Claude never reserved the ID, so `--session-id` takes it over with every
        other flag, and any wake prompt after `--`, unchanged. If a transcript does
        exist, Claude refuses the ID as already in use, so this cannot overwrite one.
        """
        argv = list(command.argv)
        options = argv.index('--') if '--' in argv else len(argv)
        for index in range(options - 1):
            if argv[index] == '--resume' and argv[index + 1] == native_id:
                argv[index] = '--session-id'
                return replace(command, argv=tuple(argv))
        return None

    def session_home(self, environment):
        """Claude's storage for a launch: CLAUDE_CONFIG_DIR, else HOME/.claude, of that launch's environment."""
        return os.path.realpath(claude_home(environment))

    def session_storage_evidence(self, session, home):
        """Whether this session's own transcript is under the Claude storage `home` (an absolute storage root,
        as session_home gives it): ok with {'present': bool}, or unknown with the reason.

        Core adopts a legacy agent's storage only when exactly one candidate home says present and the
        others absent (LC-28). Absent means every project folder that could hold it was read (the folder
        rule): another workspace's unreadable folder doesn't count, but one that could hold it, or an
        unreadable projects folder, is unknown. An absent answer says `store_read`: true when the
        conversation store (projects/) existed and was read, false when it doesn't exist or is a dangling
        link, with a reason naming it. Only core knows whether a home is the caller's own destination or a
        recorded one, where absence counts only if the store was read.
        """
        if not session.native_id:
            return NativeResult('unknown', 'No Claude session ID to look for')
        if not isinstance(home, str) or not os.path.isabs(home):
            return NativeResult('unknown', f'Claude storage {home!r} is not an absolute path')
        try:
            found, store_read = _scan_transcripts(session.native_id, {'CLAUDE_CONFIG_DIR': home},
                                                  (session.workspace,), links=True)
        except Unreadable as error:
            return NativeResult('unknown', f"Claude's storage folder {error.path} can't be read")
        for path in found:  # presence is the session's own rows in a regular file, never a name
            problem = transcript_identity(path, session.native_id)
            if problem:
                return NativeResult('unknown', problem)
        if found:
            return NativeResult('ok', value={'present': True})
        if not store_read:  # this call's own listing found no store; a later look would prove nothing
            return NativeResult('ok', f"Claude's conversation store {Path(home) / 'projects'} doesn't exist",
                                value={'present': False, 'store_read': False})
        return NativeResult('ok', value={'present': False, 'store_read': True})

    def observed_binding(self, session):
        """The session this launch's exact process is on now, from Claude's own process file, or None.

        A /clear moves the same process to a new session; core compares it with the binding.
        """
        record = process_record(session)
        if record is None:
            return None
        try:
            native_id = normalize_session_id(record.get('sessionId'))
        except (TypeError, ValueError):
            return None
        return ObservedBinding(native_id=native_id, home=session.home or os.path.realpath(claude_home()),
                               evidence='claude-process-file')

    def connection_problem(self, session):
        """Why messages cannot reach this live launch when its process relaunched itself, else None."""
        if session.state != 'running' or not session.endpoint or not self._bridge(session).launched:
            return None
        if peer_token(session.endpoint.address, session.home):
            return None
        target, reason = self._inbox(session)
        return reason if target is None and reason == RELAUNCHED else None

    def _inbox(self, session):
        """(session to write to, its inbox key), or (None, why not).

        The launch's own socket while Claude publishes its key. After /restart the same
        process listens on its own socket instead (its process file names it, with the
        same session and start): delivery follows it there. Nothing is written.
        """
        token = peer_token(session.endpoint.address, session.home)
        if token is not None:
            return session, token
        if session.pid_started is None:
            # Its start was not recorded: the file cannot be tied to this launch, so no heal.
            return None, (RELAUNCHED if unverified_relaunch(session) else NO_KEY)
        record = process_record(session)
        path = record.get('messagingSocketPath') if record else None
        try:
            same = record is not None and normalize_session_id(record.get('sessionId')) == normalize_session_id(session.native_id)
        except (TypeError, ValueError):
            same = False
        if not same or not isinstance(path, str) or os.path.abspath(path) == os.path.abspath(session.endpoint.address):
            return None, NO_KEY
        token = peer_token(path, session.home)
        if token is None or not os.path.exists(path):
            return None, RELAUNCHED
        return replace(session, endpoint=NativeEndpoint('unix-lines', path)), token

    def _bridge(self, session):
        return bridge_of(getattr(self, 'settings', {}).get('inbox_bridge'), session)

    def launch_prompt(self, evidence):
        """The prompt Claude's launch screen asks before its session starts (folder trust, an `--add-dir` folder), as
        {'title', 'detail'}, or None. Its plugin can't report these: Claude runs a plugin's calls only once a session
        has started."""
        return screen.startup_prompt(evidence.get('text') if isinstance(evidence, dict) else None)

    def launch_started(self, evidence):
        """Whether the launch screen shows Claude's input box, the session started."""
        return screen.ready(evidence.get('text') if isinstance(evidence, dict) else None)

    def attachment_ready(self, session):
        """A launch with no inbox is ready once its process runs; a bridged one when the mod has registered.

        Core asks this on every readiness poll, so it stays cheap and independent of the other capabilities.
        """
        return not session.endpoint or self._bridge(session).ready

    def capabilities(self, session, executor=None):
        result = super().capabilities(session, executor)
        result['session_name'] = Capability('supported', mechanism='--name')
        if not session.agent_id:  # `mv2 capabilities --harness`: no agent, so no launch to judge
            return {**result, **self._would_support(executor)}
        # The launch's own record decides whether it used the bridge: an auto launch may have fallen back to plain.
        bridge = self._bridge(session)
        for name in ('send_steer', 'send_follow_up'):
            result[name] = (Capability('supported', mechanism='claude-peer-inbox', required=True) if bridge.ready
                            else Capability('unavailable', bridge.reason,
                                mechanism='launch-only' if bridge.final else None, required=True))
        if bridge.launched and session.session_file:
            result['get_delivery'] = Capability('supported', mechanism='claude-mod-receipt')
        result['ask'] = (Capability('supported', mechanism='claude-model-fork') if bridge.ready and session.session_file
                         else Capability('unavailable', bridge.reason or 'No agent directory recorded'))
        if session.native_id:
            result['get_usage'] = Capability('supported', mechanism='claude-transcript')
        problem = self._slash_bridge(session)
        result['slash'] = (Capability('supported', mechanism='claude-mod-command') if problem is None
                           else Capability('unavailable', problem.reason))
        result['rename'] = result['slash']  # Claude's own /rename, run the way mv2 slash runs a command
        problem = self._prompt_bridge(session)
        result['answer'] = (Capability('supported', mechanism='claude-mod-prompts') if problem is None
                            else Capability('unavailable', problem.reason))
        problem = self._queue_bridge(session)
        result['queued'] = (Capability('supported', mechanism='claude-mod-queue') if problem is None
                            else Capability('unavailable', problem.reason))
        return result

    def _would_support(self, executor):
        """With no launch (`mv2 capabilities --harness`): what this harness's launches get, from its setting and,
        with --probe, the installed Claude Code. Reading the version runs claude, so only --probe does."""
        if self.bridge_policy == 'plain':
            found, why = None, 'Agents of this harness are launch-only: it sets inbox_bridge to false'
        elif executor is None and not self._cannot_connect():
            found = (f'Through the multiverse mod, on Claude Code {".".join(map(str, MIN_BRIDGE_VERSION))} or newer; '
                     '--probe checks the installed version')
            why = None
        else:
            problem = self._cannot_connect() or bridge_problem(self.spec['spawn'][0])
            found = None if problem else 'Through the multiverse mod'
            why = problem and (f'Launches of this harness refuse to start: {problem}' if self.bridge_policy == 'required'
                               else f'Agents of this harness launch without the bridge: {problem}')
        mechanisms = {'send_steer': 'claude-peer-inbox', 'send_follow_up': 'claude-peer-inbox',
                      'ask': 'claude-model-fork', 'get_delivery': 'claude-mod-receipt', 'slash': 'claude-mod-command',
                      'rename': 'claude-mod-command', 'answer': 'claude-mod-prompts', 'queued': 'claude-mod-queue'}
        result = {name: (Capability('supported', found, mechanism, required=name.startswith('send_')) if found
                         else Capability('unavailable', why, required=name.startswith('send_')))
                  for name, mechanism in mechanisms.items()}
        # Usage is measured from the session's transcript, so every launch has it, connected or not.
        result['get_usage'] = Capability('supported', mechanism='claude-transcript')
        return result

    def transcript_view(self, session, *, tip=None, reader=None):
        """The session's transcript as one view for core: every row's facts in stored order (never a body), the
        history as indexes in conversation order from `tip` (or the newest leaf), and where the context starts."""
        _check(reader)
        if not session.native_id:
            return _empty_view('unavailable', 'No Claude session ID recorded')
        home, why = reading_storage(session)
        if home is None:
            return _empty_view('unavailable', why)
        # One deadline, core's reader's, never re-armed here: it is checked right before every step that can block or
        # grow with the transcript (finding its copies, opening and reading it, each row, each analysis phase, the
        # view's facts) and once more before anything is kept. A cold index of a large transcript takes tens of
        # seconds, which a 0.5 s turn-event read must never wait out.
        check = (lambda: _deadline(reader)) if reader is not None else None
        # A short read (a turn event's 0.5 s) neither loads nor saves the saved index: reading the transcript itself
        # comes first, and the index is optional.
        store = _row_store(session) if _room(reader) else None
        try:
            index = rows_source.newest_copy(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,),
                                            check, store)
        except rows_source.CantTell as error:
            return _empty_view('error', str(error))
        if index is None:
            return _empty_view('unavailable', 'Claude has not written a transcript for this session yet', retry=True, absent=True)
        _check(reader)  # indexing a large copy cold takes a moment
        # A read takes several pages, each asking again for an unchanged transcript: keep the view while the index
        # is as it was (a change to the file, or to which copy is newest, rebuilds it).
        key = (tip, home, index.inode, index.offset, index.rewrites, getattr(index, 'history_version', 0),
               tuple(getattr(index, 'copies', None) or ()))
        if key in index.views:
            return index.views[key]
        analysis = rows_source.analyse(index, tip, check)
        entries = index.entries
        made = []
        with contextlib.ExitStack() as opened:
            transcript = None  # opened for a row taken from the saved index, whose text a view needs read from it
            for item, labelled in zip(entries, analysis.labels):
                if check is not None:
                    check()  # every row, as the parse does
                if item.head is None and _reads_text(item, labelled[0]):
                    transcript = transcript or opened.enter_context(rows_source.open_regular(index.path))
                    item = rows_source.with_text(transcript, item)
                made.append(_fact(item, *labelled))
        facts = tuple(made)
        if check is not None:
            check()  # before the view's last fields
        source = TranscriptSource(state='supported', home=home, format='claude-jsonl',
                                  version=next((item.version for item in reversed(entries) if item.version), None),
                                  size=index.offset, updated_at=next((item.at for item in reversed(entries) if item.at), None))
        view = TranscriptView(source=source, rows=facts, history=analysis.history.rows,
                              context_from=rows_source.context_from(entries, analysis.history), tip=analysis.history.tip,
                              gap=analysis.history.gap, summary=analysis.history.summary,
                              history_version=analysis.version, replaced=analysis.history.replaced)
        if check is not None:
            check()  # last, right before the view is kept
        while len(index.views) >= VIEWS:
            index.views.pop(next(iter(index.views)))
        index.views[key] = view
        if tip is None and store is not None and _room(reader):
            def budget():  # the optional save's own: past the read's deadline it stops, and the view stands
                if reader is not None and time.monotonic() >= reader.deadline:
                    raise rows_source.SaveStopped()
            try:
                rows_source.save_rows(index, analysis, store, budget)  # so a new process reads from here (ROW_STORE)
            except rows_source.SaveStopped:
                pass
        return view

    def transcript_index(self, session, *, reader=None):
        """Bring the agent's saved row index (ROW_STORE) up to the transcript, for a process with no report-path limit
        (the plugin host's worker): a full read can finish too close to its deadline to write one, and the transcript
        would then stay cold for good. Reads up to date, analyses from the newest row and writes the index whenever
        the copy there is behind, under the read's deadline. True when the saved index reaches the transcript's end,
        False when it couldn't be written, None when there is nothing to index."""
        _check(reader)
        store = _row_store(session)
        home, _ = reading_storage(session)
        if not session.native_id or store is None or home is None:
            return None
        check = (lambda: _deadline(reader)) if reader is not None else None
        try:
            index = rows_source.newest_copy(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,),
                                            check, store)
        except rows_source.CantTell:
            return None
        if index is None:
            return None
        analysis = rows_source.analyse(index, None, check)
        return rows_source.save_rows(index, analysis, store, check, interval=False)

    def turn_cursor_projection(self, session, transitions, *, reader=None):
        """Prove turn cursors from the saved metadata, or use the general view."""
        _check(reader)
        home, _ = reading_storage(session)
        if home is None or not session.native_id:
            return None
        try:
            return turn_projection.project(session, home, _row_store(session), transitions, lambda: _deadline(reader))
        except (OSError, Unreadable, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
            _check(reader)
            return None

    def stored_turn_rows(self, session, after, through, *, since=None, first=None, reader=None):
        """The history rows a stored-rows report covers (after the latest of `after`, core's checkpoint, `since` and
        the row before `first`, which starts it inclusively, up to `through`), from the saved row index and the rows
        appended since, with what core's cold read gives for each; None when the index can't prove them, and core
        reads cold."""
        _check(reader)
        home, _ = reading_storage(session)
        if home is None or not session.native_id:
            return None
        try:
            return stored_rows.stored(session, home, _row_store(session), after, through, since,
                                      lambda: _deadline(reader), first)
        except (OSError, Unreadable, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
            _check(reader)
            return None

    def transcript_bodies(self, session, view, indexes, *, max_bytes, reader=None):
        """The rows at `indexes` of `view` as stored, a fresh dict each, read again from the newest copy; None for
        a row over `max_bytes` (or 16 MiB) or one that isn't an object. Raises TranscriptRowsChanged when a row's
        bytes changed since the view: its position names the offset after it and a hash chained over every line up
        to it, so an earlier row changing changes it too."""
        index, check = self._viewed(session, reader)
        out = []
        if check is not None:
            check()  # right before the body file opens
        with rows_source.open_regular(index.path) as handle:
            for number in indexes:
                _deadline(reader)
                fact = view.rows[number]
                # The index proved its prefix unchanged when it was read: the row must still have the view's position
                # (its chained hash covers every earlier byte), and its own line's bytes, read now, must still match.
                if number >= len(index.entries) or rows_source.position_of(index.entries[number]) != fact.position:
                    raise TranscriptRowsChanged()
                line = _stored_line(handle, index.entries[number])
                if fact.size > min(max_bytes, BODY_LIMIT):
                    out.append(None)
                    continue
                try:
                    value = json.loads(line)
                except ValueError:
                    value = None
                out.append(value if isinstance(value, dict) else None)
        return out

    def _indexed(self, session, reader):
        """The index of the session's transcript, read up to date, and the check of the read's deadline. The index is None
        when there is no file."""
        _check(reader)
        home, _ = reading_storage(session)
        check = (lambda: _deadline(reader)) if reader is not None else None
        try:
            index = rows_source.newest_copy(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,),
                                            check, _row_store(session) if _room(reader) else None) if home else None
        except rows_source.CantTell as error:  # its copies don't agree
            raise TranscriptRowsChanged() from error
        return index, check

    def _viewed(self, session, reader):
        """The same for a read of the rows of a view, whose file was there."""
        index, check = self._indexed(session, reader)
        if index is None:
            raise TranscriptRowsChanged()
        return index, check

    def normalization_options(self, *, environment):
        """Which versions of the normalized transcript the Claude normalizer reads and writes."""
        from .normalize import provider
        return provider.OPTIONS

    def to_normalized(self, request, *, reader=None):
        """The asked turns of the view as normalized ones (normalize/reader.py)."""
        from .normalize import provider
        index, check = self._viewed(request.session, reader)
        view = request.view
        items = index.entries[:len(view.rows)]
        # A row's position covers every byte before it, so the last one proves them all.
        if len(items) < len(view.rows) or items and rows_source.position_of(items[-1]) != view.rows[-1].position:
            raise TranscriptRowsChanged()
        ticked = rows_source.ticker(check)
        with rows_source.open_regular(index.path) as handle:
            return provider.read(request, items, view, lambda number: _stored_line(handle, items[number]), ticked)

    def normalize_incremental(self, request, *, reader=None):
        """The rows that the stored normalized transcript doesn't have yet (normalize/incremental.py)."""
        from .normalize import incremental
        index, check = self._indexed(request.session, reader)
        if index is None:  # say why, as an ordinary read does: core decides whether what is stored may answer
            source = self.transcript_view(request.session, reader=reader).source
            if source.state == 'supported':  # Claude has written it since
                raise TranscriptRowsChanged()
            raise TranscriptUnavailable(source.reason, state=source.state, retry=source.retry, native_absent=source.native_absent)
        with rows_source.open_regular(index.path) as handle:
            return incremental.normalize(request, index, lambda item: _stored_line(handle, item), check)

    def from_normalized(self, request):
        """A Claude session with the conversation of a normalized transcript (normalize/writer.py), as its file."""
        from .normalize import provider
        model = request.model
        if model is not None:
            checked = self.check_model(model, environment=request.environment)
            if not checked.ok:
                raise ValueError(checked.reason or f'{model} cannot be used here')
            model = checked.model or model
        return provider.write(request, model, executable=self._run_executable(request.environment))

    def models(self, *, environment):
        """The models offered on the provider a launch with `environment` uses, from mv2's table (models.py)."""
        return model_table.catalog(environment)

    def model_names(self, *, environment):
        """Display labels for recorded model spellings, from mv2's table (models.py)."""
        return model_table.names(environment)

    def check_model(self, model, *, effort=None, environment):
        """Whether a launch with `environment` can use `model` at `effort` (models.py)."""
        return model_table.check(model, effort, environment)

    def check_offered_model(self, model, *, effort=None, environment):
        """Require an exact, provider-specific choice when mv2 checks an offer list."""
        checked = self.check_model(model, effort=effort, environment=environment)
        if checked.ok and not checked.verified:
            # Claude reads names in any case. A known one must not pass as an ID mv2 hasn't heard of.
            name = checked.model.lower().removesuffix(model_table.SUFFIX).strip()
            if name in model_table.COMPUTED:
                return replace(checked, ok=False, reason=f'Claude picks the model for {name!r} itself, so a model subset cannot use it')
            if name in model_table.names(environment):
                return replace(checked, ok=False, reason=f"{model!r} is a known Claude model in another spelling or under another "
                               "provider's ID. Use its ID for this provider, in lower case, or its alias")
        return checked

    def display_pane(self, text):
        """The live pane without Claude's input box rules, status rows and empty prompt (pane.py)."""
        return pane.display(text)

    def run_options(self, *, environment):
        """What a one-shot run can do (the run protocol, run.py): any Claude Code from 2.1.267 on, which takes
        --system-prompt-snapshot; images kept; rows of Claude's own transcripts passed through, and normalized turns."""
        from .normalize import provider
        executable = self._run_executable(environment)
        if executable is None:
            return RunOptions(supported=False,
                              reason=f"Claude Code is not installed ({self.spec['spawn'][0]} not found)")
        version = claude_version(executable)
        if version is not None and version < SNAPSHOT_FLAG_VERSION:
            return RunOptions(supported=False, reason=f"Claude Code {'.'.join(map(str, version))} is older than "
                                                      f"{'.'.join(map(str, SNAPSHOT_FLAG_VERSION))}, which runs need")
        return RunOptions(supported=True, images=True, formats=(one_shot.FORMAT,), transport_retries=one_shot.RETRIES,
                          normalized_schemas=provider.OPTIONS.write_schema_versions, normalized_media=True)

    def _run_executable(self, environment):
        """The Claude a run with `environment` starts, as one absolute path, or None when it isn't installed.

        Looked up the way the run's own process looks it up (its PATH, else the system default), so the version
        run_options checks and the binary run_plan runs are the same one; the name alone would be looked up
        again on this process's PATH, which a harness's settings can change."""
        exe_path = os.pathsep.join(os.get_exec_path({key: value for key, value in environment.items()
                                                     if isinstance(value, str)}))
        found = shutil.which(self.spec['spawn'][0], path=exe_path)
        return os.path.abspath(found) if found else None

    def run_plan(self, request, *, environment, run):
        """The one-shot run for `request` in core's run directory `run`: Claude resumes a session file written in
        the selected store's project folder for that directory, named by `run.id` (run.py says what it holds).
        Messages Claude would refuse fail as invalid_request here, before anything is written or spent."""
        checked = self.check_model(request.model, effort=request.effort, environment=environment)
        if not checked.ok:
            raise RunFailure('invalid_request', checked.reason or f'{request.model} cannot be used here')
        model = checked.model or request.model
        effort = checked.effort if checked.verified else request.effort
        cwd = os.path.realpath(run.path)
        key = rows_source.project_key(cwd)  # Claude's own name for the folder, a long path's shortened one included
        lost = []
        try:
            rows = one_shot.session(request.messages, session_id=run.id, cwd=cwd, model=model, lost=lost,
                                    at=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'))
            extra = one_shot.ENVIRONMENT if request.transport_retries is None else \
                one_shot.environment(request.transport_retries)
        except one_shot.Unusable as error:
            raise RunFailure('invalid_request', str(error)) from None
        content = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows).encode()
        # No messages: a question on its own, answered without a session to resume or a file to write.
        executable = self._run_executable(environment)
        if executable is None:
            raise RunFailure('unavailable', f"Claude Code is not installed ({self.spec['spawn'][0]} not found)")
        argv = one_shot.command(executable, prompt=request.prompt, session_id=run.id if rows else None,
                                model=model, effort=effort, system=request.system)

        def interpret(outcome):
            result = one_shot.reply(outcome.returncode, outcome.stdout, outcome.stderr, model=model)
            if result['kind'] is not None:
                raise RunFailure(result['kind'], result['message'], usage=result.get('usage'),
                                 cost_usd=result.get('cost_usd'), model=result.get('model'))
            return RunReply(text=result['text'], model=result['model'], usage=result['usage'],
                            cost_usd=result['cost_usd'], stop=result['stop'], lost=tuple(lost))

        return RunPlan(command=CommandSpec(tuple(argv), one_shot.UNSET, environment=dict(extra)),
                       files=(RunFile(path=f'projects/{key}/{run.id}.jsonl', content=content, root='store'),) if rows
                       else (),
                       disposable=('.claude',),  # Claude can write state in its private working directory.
                       interpret=interpret)

    def transcript_readable(self, session, *, reader=None):
        """Whether an earlier generation's transcript can still be found under its recorded home; None: can't tell."""
        _check(reader)
        home, _ = reading_storage(session)
        if not home or not session.native_id:
            return None
        try:
            return bool(session_transcripts(session.native_id, {'CLAUDE_CONFIG_DIR': home}, (session.workspace,)))
        except Unreadable:
            return None

    def get_usage(self, session, executor=None):
        """Transcript totals and the model and effort of the latest main-thread turn, plus the mod's context/cost/rate
        limits while they belong to this launch."""
        if not session.native_id:
            return NativeResult('unavailable', 'No Claude session ID recorded')
        reported = {}
        try:
            # The agent's runtime record; a missing one leaves nothing reported.
            facts = retry_missing(lambda: read(Path(session.session_file).parent / 'runtime.json'))
            mod = facts.get('usage')
            if isinstance(mod, dict) and session.launch_id and facts.get('launch_id') == session.launch_id:
                reported = {key: mod[key] for key in ('context', 'cost_usd', 'rate_limits') if key in mod}
                reported['context_reported_at'] = mod.get('reported_at')
        except (OSError, ValueError, TypeError):
            pass
        try:
            # The launch's own storage (session.home, pinned before it started), not this process's: a dashboard
            # or CLI with another CLAUDE_CONFIG_DIR would read another storage (LC-26).
            storage = launch_storage(session, None)
            # The agent's saved usage indexes, so a new process parses only what Claude wrote since (USAGE_STORE).
            store = Path(session.session_file).parent / USAGE_STORE if session.session_file else None
            usage = measured_usage(session.native_id, (session.workspace,), storage, store)
            reading = context_reading(session.native_id, (session.workspace,), storage, store)
        except Unreadable as error:
            return NativeResult('error', f"Claude's transcript storage can't be read: {error}")
        context = dict(reported['context']) if isinstance(reported.get('context'), dict) else {}
        responded = moment(reading[1]) if reading else None
        reported_at = moment(reported.get('context_reported_at'))
        if reading and (context.get('tokens') is None or (responded and (reported_at is None or reported_at < responded))):
            # No report from the mod yet, or a response newer than it: the transcript has the real request size.
            context = {key: value for key, value in context.items() if key not in ('tokens', 'percent')}
            context['tokens'] = reading[0]
        if reading and reading[1]:
            # When the latest main-thread response came: a plugin's estimate stands only until one does.
            context['responded_at'] = reading[1]
        if context:
            reported['context'] = context
        # The model and effort the latest main-thread turn used, as Claude recorded them, with that turn's time: core
        # keeps them only for a turn of the current launch.
        observed = reading[2] if reading and len(reading) > 2 and isinstance(reading[2], dict) else {}
        if usage is None:
            if reported:
                return NativeResult('ok', 'Reported by the multiverse mod', {'native_session_id': session.native_id, **reported})
            return NativeResult('unavailable', 'Claude has not written a transcript for this session yet')
        return NativeResult('ok', 'Measured from the Claude session transcript', {**asdict(usage), **observed, **reported})

    def send(self, session, message, executor):
        mode = MODES.get(message.delivery)
        if mode is None:
            return NativeResult('unavailable', f'Unknown delivery mode: {message.delivery}')
        bridge = self._bridge(session)
        if not bridge.ready:
            return unavailable(bridge)
        target, token = self._inbox(session)
        if target is None:
            return NativeResult('unavailable', token)
        # Always `next`: the mod decides from the tag when a follow-up runs.
        # When the sender sent it, for the age the mod adds once the model gets it; only a plain timestamp, so the
        # attribute can never end the tag.
        sent = (f' sent={message.sent_at}' if session.bridge in SENT_BRIDGES and isinstance(message.sent_at, str)
                and SENT.fullmatch(message.sent_at) else '')
        try:
            opening = f'<<MV2 {mode} id={normalize_session_id(message.id)}{sent}>>'
        except ValueError:
            opening = f'<<MV2 {mode}>>'  # no receipt without a UUID
        frame = {'type': 'user', 'priority': 'next', 'session_id': session.native_id, 'msg_id': message.id,
                 'message': {'role': 'user', 'content': opening + (message.framed or message.text) + CLOSE}}
        written = executor.write_lines(target, [json.dumps({'type': 'auth', 'token': token}),
                                                json.dumps(frame, ensure_ascii=False)])
        if written.state != 'ok':
            return written
        return NativeResult('native_queued', 'Written to the Claude session inbox; the mod reports delivery')

    def ask(self, session, question, executor):
        """Answer a side question with $.model.fork over the session's transcript.

        The question travels tagged `ask` over the peer inbox; the mod consumes it,
        so nothing enters the conversation, and writes claude-asks/<id>.json.
        """
        bridge = self._bridge(session)
        if not bridge.ready:
            return replace(unavailable(bridge), code=ask_refusal(bridge, session))
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded', code='failed')
        target, token = self._inbox(session)
        if target is None:
            return NativeResult('unavailable', token, code='failed')
        question_id = str(uuid4())
        answer = Path(session.session_file).parent / 'claude-asks' / f'{question_id}.json'
        frame = {'type': 'user', 'priority': 'next', 'session_id': session.native_id, 'msg_id': question_id,
                 'message': {'role': 'user', 'content': f'<<MV2 ask id={question_id}>>{question}{CLOSE}'}}
        written = executor.write_lines(target, [json.dumps({'type': 'auth', 'token': token}),
                                                json.dumps(frame, ensure_ascii=False)])
        if written.state != 'ok':
            return written
        deadline = time.monotonic() + ASK_TIMEOUT
        while time.monotonic() < deadline:
            record = _json_record(answer, ANSWER_BYTES)
            if not record:  # not written yet, mid-write, or not an answer file
                time.sleep(0.2)
                continue
            answer.unlink(missing_ok=True)
            if record.get('answered'):
                return NativeResult('ok', 'Answered over the session transcript; nothing was added to it',
                                    {'answer': record.get('text', ''), 'usage': record.get('usage')})
            if record.get('reason') == 'nothing-to-fork':
                # Claude forks the main thread's last request in this process; a new or resumed process has none
                # until a turn ends, though the conversation it resumed is all there.
                return NativeResult('unavailable', "This launch hasn't finished a turn yet: Claude answers side "
                                    "questions only after one, so ask again after the agent's next response",
                                    code='no_turn_yet')
            return NativeResult('error', f'Claude did not answer: {record.get("reason", "unknown reason")}', code='failed')
        return NativeResult('unknown', f'No answer within {ASK_TIMEOUT} s; the question may still be answered',
                            code='timeout')

    def _slash_bridge(self, session):
        """(None, None) when this launch's mod runs Claude's commands for mv2, else (None, the NativeResult why not)."""
        bridge = self._bridge(session)
        if not bridge.ready:
            return unavailable(bridge)
        if session.bridge not in COMMAND_BRIDGES:
            return NativeResult('unavailable', "This launch's multiverse mod predates mv2 slash; it runs commands from "
                                f"the agent's next start ({_restart(session)})")
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        return None

    def _command_frame(self, session, executor, mode, frame_id, body):
        target, token = self._inbox(session)
        if target is None:
            return NativeResult('unavailable', token)
        frame = {'type': 'user', 'priority': 'next', 'session_id': session.native_id, 'msg_id': frame_id,
                 'message': {'role': 'user', 'content': f'<<MV2 {mode} id={frame_id}>>{json.dumps(body, ensure_ascii=False)}{CLOSE}'}}
        return executor.write_lines(target, [json.dumps({'type': 'auth', 'token': token}),
                                             json.dumps(frame, ensure_ascii=False)])

    def slash_commands(self, session, executor):
        """The commands the person can run in this session now, from Claude's own list through the mod, each with
        whether mv2 slash needs its arguments or why it never runs it (commands.json, for built-ins)."""
        problem = self._slash_bridge(session)
        if problem is not None:
            return problem
        list_id = str(uuid4())
        written = self._command_frame(session, executor, 'commands', list_id, {})
        if written.state != 'ok':
            return written
        path = Path(session.session_file).parent / 'claude-commands' / f'{list_id}.json'
        deadline = time.monotonic() + LIST_TIMEOUT
        while time.monotonic() < deadline:
            record = _json_record(path, COMMAND_BYTES)
            if record and record.get('id') == list_id and record.get('state') == 'listed':
                path.unlink(missing_ok=True)
                items = record.get('commands')
                if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get('name'), str)
                                                          for item in items):
                    return NativeResult('error', "The mod's command list is damaged")
                version, table = command_table()
                return NativeResult('ok', "Claude's own command list", [asdict(slash_entry(item, version, table))
                                                                        for item in items
                                                                        if COMMAND_NAME.fullmatch(item['name'])])
            time.sleep(0.1)
        return NativeResult('unavailable', f'The multiverse mod did not list the commands within {LIST_TIMEOUT} s')

    def run_slash(self, session, request, executor):
        """Hand one command to the mod, which runs it as if the person typed it once the session is idle and writes
        claude-commands/<id>.json. Submits once and returns at once: the result is slash_result's to read."""
        problem = self._slash_bridge(session)
        if problem is not None:
            return problem
        try:
            frame_id = normalize_session_id(request.id)
        except ValueError:
            return NativeResult('error', 'A command run needs a UUID')
        version, table = command_table()
        forms = table.get(request.command)
        form = forms and forms.get('args' if request.args.strip() else 'bare')
        if forms is not None and form not in RUNNABLE:
            how = 'with arguments' if request.args.strip() else 'without arguments'
            reason = (f'/{request.command} {how}: {_form_refusal((form,), version)}' if form in (None, 'screen')
                      else slash_entry({'name': request.command, 'source': 'builtin'}, version, table).refused)
            return NativeResult('ok', 'Refused', {'state': 'refused', 'reason': reason})
        written = self._command_frame(session, executor, 'command', frame_id,
                                      {'command': request.command, 'args': request.args})
        if written.state != 'ok':
            return written
        return NativeResult('unknown', 'Queued in the Claude session; it runs once the session is idle',
                            {'state': 'queued'})

    def rename_session(self, session, name, executor):
        """Run Claude's own /rename NAME in the running session, through the mod as mv2 slash runs a command, under the
        ID core reserves (executor.command_proof), so the run's turn is mv2's. Claude runs it at once when idle, or once
        its current turn ends. Waits RENAME_WAIT for the mod's record: ran is ok, refused or failed says why, and none
        yet is unknown: a written frame proves only that the socket took it. A record read is removed here, and one
        written later the mod removes when the session ends."""
        problem = self._slash_bridge(session)
        if problem is not None:
            return problem
        frame_id = executor.command_proof(session, command='rename', args=name)
        # transient: the mod removes the run's record when the session ends, as nobody reads it after RENAME_WAIT.
        written = self._command_frame(session, executor, 'command', frame_id,
                                      {'command': 'rename', 'args': name, 'transient': True})
        if written.state != 'ok':
            return written
        path = Path(session.session_file).parent / 'claude-commands' / f'{frame_id}.json'
        deadline = time.monotonic() + RENAME_WAIT
        while time.monotonic() < deadline:
            record = _json_record(path, COMMAND_BYTES)
            if record and record.get('id') == frame_id and record.get('state') in ('ran', 'refused', 'failed'):
                path.unlink(missing_ok=True)
                if record['state'] == 'ran':
                    return NativeResult('ok', 'Renamed')
                reason = record.get('reason')
                return NativeResult('error', f"Claude didn't rename its session: "
                                             f"{reason if isinstance(reason, str) else 'no reason given'}")
            time.sleep(0.1)
        return NativeResult('unknown', 'Claude may finish it after the current turn.')

    def slash_result(self, session, request, executor=None):
        """The mod's result for one command run, read only: works after the launch ended. A missing file is
        unknown and says so (absent); one that can't be read or doesn't describe this run is plain unknown."""
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        try:
            run_id = normalize_session_id(request.id)
        except ValueError:
            return NativeResult('error', 'A command run needs a UUID')
        record = _json_record(Path(session.session_file).parent / 'claude-commands' / f'{run_id}.json', COMMAND_BYTES)
        if record is None:
            return NativeResult('unknown', 'No result yet', {'absent': True})
        state = record.get('state') if record else None
        if not record or record.get('id') != run_id or state not in ('ran', 'failed', 'refused'):
            return NativeResult('unknown', 'The command result could not be read')
        if state != 'ran':
            reason = record.get('reason')
            return NativeResult('ok', 'Not run', {'state': state, 'reason': reason if isinstance(reason, str) else None})
        output, model, native_id = record.get('text'), record.get('model'), record.get('session_id')
        if (output is not None and not isinstance(output, str) or type(record.get('prompted')) is not bool
                or model is not None and not isinstance(model, str) or native_id is not None and not isinstance(native_id, str)):
            return NativeResult('unknown', 'The command result could not be read')
        effort = record.get('effort')
        if effort is not None and not isinstance(effort, str):
            return NativeResult('unknown', 'The command result could not be read')
        _, table = command_table()
        form = (table.get(request.command) or {}).get('args' if request.args.strip() else 'bare')
        value = {'state': 'ran', 'output': output, 'prompted': record['prompted'], 'model': model,
                 'session_id': native_id, 'saved_default': form == 'settings'}
        # Claude has no call that reads the session's effort: only /effort confirms one, from what it saved, and
        # only when the session's model takes that level (Claude saves a level a model ignores, too).
        if effort is not None and model_table.takes_effort(model, effort):
            value['effort'] = effort
        if output is None and not record['prompted'] and record.get('unclear') is True:
            value['reason'] = (f"Command finished, but mv2 can't tell its result from another /{request.command} "
                               'run at the same time.')
        return NativeResult('ok', 'Ran', value)

    # The prompts an agent waits on (`mv2 answer`). The mod publishes each open one as claude-prompts/<id>.json with
    # the choices it can return, holds it, takes core's answer from prompts/<id>.answer.json and writes
    # <id>.end.json once it ends. Whether an answer took, or the person answered first, is what Claude stored.

    def _prompt_bridge(self, session):
        """None when this launch's mod publishes its prompts, else the NativeResult why not."""
        bridge = self._bridge(session)
        if not bridge.ready:
            return (NativeResult('unavailable', "This agent runs without mv2's Claude plugin (launch-only), so mv2 can't "
                                 'see its prompts; answer them in its terminal') if bridge.final else unavailable(bridge))
        if session.bridge not in PROMPT_BRIDGES:
            return NativeResult('unavailable', "This launch's multiverse mod predates mv2 answer; it publishes prompts "
                                f"from the agent's next start ({_restart(session)})")
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        return None

    def _queue_bridge(self, session):
        """None when this launch has a mod to report Claude's queue, else the NativeResult why not. A mod too old to
        write the file is the file's to say (queue_report), so any registered bridge passes here."""
        bridge = self._bridge(session)
        if not bridge.ready:
            return (NativeResult('unavailable', "This agent runs without mv2's Claude plugin (launch-only), so mv2 can't "
                                 'see what Claude has queued for it') if bridge.final else unavailable(bridge))
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        return None

    def queued_prompts(self, session, executor=None):
        """mv2's messages Claude holds for this agent now, taken and not yet in its conversation, oldest first. Only
        reads the mod's file: it never waits, starts, resumes or changes anything."""
        problem = self._queue_bridge(session)
        if problem is not None:
            return problem
        read_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        return NativeResult('ok', value=queue_report(_json_record(Path(session.session_file).parent / QUEUE_FILE,
                                                                replaced=True), session,
                                                     read_at))

    def waiting_prompts(self, session, executor=None):
        """Every prompt this launch's mod has open now, for this conversation, oldest first."""
        problem = self._prompt_bridge(session)
        if problem is not None:
            return problem
        folder = Path(session.session_file).parent / PROMPTS_FOLDER
        try:
            names = set(os.listdir(folder))
        except FileNotFoundError:
            names = set()
        except OSError:
            return NativeResult('unavailable', f"{folder} can't be read")
        prompts = []
        for name in names:
            found = PROMPT_FILE.fullmatch(name)
            if found is None or f'{found[1]}.end.json' in names:
                continue
            prompt = published_prompt(_json_record(folder / name, PROMPT_BYTES), found[1], session)
            if prompt is not None:
                prompts.append(prompt)
        prompts.sort(key=lambda p: (p['asked_at'] or '', p['id']))
        if prompts or session.status != 'waiting':
            return NativeResult('ok', value={'prompts': prompts, 'coverage': 'complete', 'reason': None})
        return NativeResult('ok', value={'prompts': [], 'coverage': 'unknown', 'reason': (
            "The agent waits, but its mv2 plugin has published no prompt yet: one may still be opening, or be one mv2 "
            'cannot see. Read again, or answer it in its terminal')})

    def answer_prompt(self, session, answer, executor):
        """Check the answer against the prompt as the mod published it, then have core write it once."""
        listed = self.waiting_prompts(session, executor)
        if listed.state != 'ok':
            return listed
        prompt = next((p for p in listed.value['prompts'] if p['id'] == answer.id), None)
        if prompt is None:
            return NativeResult('unavailable', 'That prompt is no longer open; read the current prompts')
        if not prompt['answerable']:
            return NativeResult('unavailable', prompt['reason'] or 'mv2 cannot answer this prompt; answer it in the terminal')
        problem = prompt_answer_problem(prompt, answer)
        if problem is not None:
            return NativeResult('error', problem)
        return executor.write_prompt_answer(session, answer)

    def prompt_outcome(self, session, answer, executor=None):
        """How the prompt ended, read only: the mod's end record, and what Claude stored for its call."""
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        if PROMPT_ID.fullmatch(answer.id or '') is None:
            return NativeResult('ok', value={'state': 'unknown', 'reason': 'That is not a prompt ID this agent publishes'})
        folder = Path(session.session_file).parent / PROMPTS_FOLDER
        # An end record keeps the prompt's choices and questions, as the published one does: read it as large.
        end = _json_record(folder / f'{answer.id}.end.json', PROMPT_BYTES)
        if getattr(answer, 'metadata_only', False):
            # Core's check before an agent leaves waiting: closed only on this launch's and conversation's own end
            # record for that prompt, never from Claude's transcript; anything less proves nothing.
            if (isinstance(end, dict) and type(end.get('schema')) is int and end['schema'] == 1 and end.get('id') == answer.id
                    and end.get('how') in ('sent', 'refused', 'closed') and isinstance(end.get('launch'), str)
                    and end['launch'] == session.launch_id and isinstance(end.get('session'), str)
                    and end['session'] == session.native_id):
                return NativeResult('ok', value={'closed': True, **closed_outcome(end)})
            return NativeResult('ok', value={'state': 'unknown', 'reason': (
                "No end record of this launch and conversation shows that prompt closed")})
        if end is None:
            still = _json_record(folder / f'{answer.id}.json', PROMPT_BYTES)
            # Submitted only with core's answer for it, waiting or already taken by the mod: an open prompt mv2 sent
            # nothing to is just open.
            answers = Path(session.session_file).parent / 'prompts'
            sent = any((answers / f'{answer.id}{suffix}').exists() for suffix in ('.answer.json', '.answer.taken.json'))
            if still and sent:
                return NativeResult('ok', value={'state': 'submitted', 'reason': None})
            if still:
                return NativeResult('ok', value={'state': 'unknown', 'cause': 'open',
                                                 'reason': 'That prompt is still open; mv2 has sent no answer to it.'})
            return NativeResult('ok', value={'state': 'unknown', 'reason': 'mv2 has no record of how this prompt ended'})
        if not end or end.get('schema') != 1 or end.get('id') != answer.id or end.get('how') not in ('sent', 'refused', 'closed'):
            return NativeResult('ok', value={'state': 'unknown', 'reason': "The prompt's end record could not be read"})
        if end['how'] == 'refused':
            return NativeResult('ok', value={'state': 'refused', 'cause': 'invalid_answer', 'reason': (
                "The agent's mv2 plugin did not take the answer, so the prompt is left for the person in its terminal")})
        value = prompt_settled(end, prompt_call_evidence(session, end), session)
        schema = prompt_schema(end)
        if schema is not None:
            value['choices'], value['questions'] = schema[0], schema[1]
        person = value.get('person_answer')
        if isinstance(person, dict) and isinstance(person.get('answers'), dict):
            # Claude joins a multi-select's labels with ", ": split it back only where every part is an offered label,
            # so typed text with a comma in it stays whole.
            offered = {q['id']: {label for label, _ in q['options']} for q in (schema[1] if schema else [])}
            person['answers'] = {q: (v.split(', ') if all(part in offered.get(q, ()) for part in v.split(', ')) else [v])
                                 for q, v in person['answers'].items()}
        return NativeResult('ok', value=value)

    def get_delivery(self, session, message_id, executor=None):
        """The mod's receipt for this delivery attempt (core gives each attempt its own message ID): delivered once
        its row entered the conversation, or not delivered once Claude dropped it or left it unstored. A receipt
        that is missing, can't be read or isn't definite leaves it unknown."""
        if not session.session_file:
            return NativeResult('unavailable', 'No agent directory recorded')
        try:
            identifier = normalize_session_id(message_id)
        except ValueError:
            return NativeResult('error', 'Message ID must be a UUID')
        folder = Path(session.session_file).parent / 'claude-receipts'
        # A delivery wins: the mod writes a refusal to a file of its own, which may finish after the row was stored.
        receipt = mod_receipt(folder / f'{identifier}.json', identifier)
        if receipt is None:
            receipt = mod_receipt(folder / f'{identifier}.not-delivered.json', identifier)
            if receipt is not None and receipt is not False and receipt[0] != 'refused':
                receipt = False  # a delivery is never read from the refusal's file
        elif receipt is not False and receipt[0] != 'delivered':
            receipt = False  # nor a refusal from the delivery's
        if receipt is None:
            return NativeResult('unknown', 'No delivery receipt from the multiverse mod yet')
        if receipt is False:
            return NativeResult('unknown', "Can't read the multiverse mod's delivery receipt for this message")
        if receipt[0] == 'refused':
            _, definite, reason = receipt
            if definite:
                return NativeResult('error', f'Not delivered: {reason}', {'transcript_confirmed': False,
                                                                           'route': 'not-delivered', 'definite_failure': True})
            return NativeResult('unknown', f'Not confirmed: {reason}')
        return NativeResult('native_queued', 'Delivered into the Claude conversation',
                            {'transcript_confirmed': True, 'route': receipt[1], 'delivered_at_ms': receipt[2]})
