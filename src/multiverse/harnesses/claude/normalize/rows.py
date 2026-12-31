"""The rows of one new Claude session, built from a plain description of a conversation.

A writer says what happened, in order: `prompt`, `text`, `thinking`, `call`, `result`, `join` (a message that came
in mid-turn), `attach`, `note`, `aside`, `system`, `boundary`. `rows()` then gives the session's rows. What Claude
needs of a stored session is kept here and nowhere else, so no writer can make one that Claude would repair or the
API would refuse (checked on 2.1.346 by resuming built sessions and reading Claude's own request records):

- One content block per assistant row. The blocks of one reply share a message ID and the reply's stop reason.
- A reply's rows come first, then one result per row, each under the row that made its call, then everything else
  said meanwhile, in order. Claude stores rows as they happen and sorts them so when it sends them.
- Every call has exactly one result, and its ID and tool name are ones the API takes. On resume Claude leaves out a
  call with no result, so one that never got any is `abandon`ed instead, which keeps it.
- The API refuses a whole conversation over one prompt of only blank text, or one error result with no content.
- Nothing that belongs to another session, process, request or delivery is written (BOUND, DELIVERY, RECORDS).
  Claude would follow some of it: a stored `prompt_snapshot` replaces the resumed session's own system prompt.
"""
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import uuid as uuidlib

from .. import run
from .results import NO_RESULT

Unusable = run.Unusable

NAME = re.compile(r'[a-zA-Z0-9_-]{1,64}')  # what the API takes as a call ID or a tool name
ID_LENGTH = 64
EMPTY = '(no content)'  # what Claude sends for a message with nothing in it
POSITIONED = (2, 1, 285)  # the first Claude that stores each turn's turnPosition

# The marks of a prompt, by who gave it. They tell Claude's screen and mv2's labels who it was; the model never sees
# them. Other sources (a task notice, a schedule) are the entry writers'.
TYPED = {'origin': {'kind': 'human'}, 'promptSource': 'typed', 'turnOrigin': 'human'}
MV2 = {'origin': {'kind': 'plugin', 'name': 'multiverse', 'asUser': True}, 'promptSource': 'system',
       'turnOrigin': 'system'}

# Row fields a writer's `marks` never set: the builder's own, and those that name the session, process, request,
# queue or delivery a row was first stored by.
BOUND = frozenset((
    'type', 'subtype', 'message', 'attachment', 'uuid', 'parentUuid', 'logicalParentUuid', 'timestamp', 'sessionId',
    'session_id', 'cwd', 'version', 'userType', 'isSidechain', 'agentId', 'promptId', 'turnPromptId', 'turnPosition',
    'sourceToolAssistantUUID', 'toolUseResult', 'wireToolInputs', 'isVirtual', 'entrypoint', 'gitBranch', 'slug',
    'sessionKind', 'permissionMode', 'requestId', 'requestRef', 'promptCacheRequested', 'dataFlowOn', 'sentAtMs',
    'queuePriority', 'queueSkipAttachments', 'queueSkipSlashCommands', 'queueTranscriptOnly', 'interruptedMessageId',
    'refusedMessageId', 'serverClassifierRequest', 'serverClassifierContext', 'wireIngestContext', 'advisorModel'))
# The same within an `origin` and a queued message's attachment.
DELIVERY = frozenset(('delivery_id', 'source_uuid', 'commandUuid', 'deliveryId', 'runId', 'msg_id', 'verifiedPeerPid'))
# Attachments that record a process's own state, never sent as they are.
RECORDS = frozenset(('prompt_snapshot', 'credential_org', 'deferred_tools_record', 'thinking_drop',
                     'secondary_reminder_sent', 'batching_reminder_sent'))
# What a reply's facts may set on its message; the rest of it is the builder's.
MESSAGE = frozenset(('model', 'stop_reason', 'stop_sequence', 'stop_details', 'usage', 'context_management',
                     'container', 'diagnostics', 'input_transformations'))


def _time(at):
    """A row's time: an aware datetime or ISO text (UTC where it names no zone); None when there is none to read."""
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            return None
    if not isinstance(at, datetime):
        return None
    return at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _content(content):
    """Text as it is, or a list of blocks. Which kinds of block Claude takes is for `media` to see to."""
    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)) or any(
            not isinstance(block, dict) or not isinstance(block.get('type'), str) for block in content):
        raise Unusable("a row's content is text or a list of blocks")
    return list(content)


def _blank(content):
    """Whether there is no text to read in `content` and nothing else either."""
    return not (content if isinstance(content, str) else ''.join(
        block.get('text') or '' if block['type'] == 'text' else 'a block' for block in content)).strip()


def _without(fields, names):
    return {key: value for key, value in fields.items() if key not in names}


def carried(row):
    """A row's own fields that go with it into another session: all but those of the session and delivery it is from."""
    return _undelivered(_without(row or {}, BOUND))


def carried_attachment(attachment):
    """The same of an attachment's fields."""
    return _undelivered(_without(attachment, DELIVERY))


def _undelivered(fields):
    if isinstance(fields.get('origin'), dict):
        fields['origin'] = _without(fields['origin'], DELIVERY)
    return fields


def call_id(wanted, taken=()):
    """`wanted` as a call ID the API takes and `taken` doesn't hold: other characters become '_', one too long keeps
    its start and a hash of the whole, and one already used gets the next free `_<n>`."""
    made = re.sub(r'[^a-zA-Z0-9_-]', '_', wanted or '') or f'toolu_{uuidlib.uuid4().hex[:24]}'
    if len(made) > ID_LENGTH:
        made = f'{made[:ID_LENGTH - 13]}_{hashlib.sha256(wanted.encode()).hexdigest()[:12]}'
    base, number = made, 1
    while made in taken:
        number += 1
        made = f'{base[:ID_LENGTH - len(str(number)) - 1]}_{number}'
    return made


class _Reply:
    """The assistant reply being said: its blocks, its calls' results, and what else came in before the next one."""

    def __init__(self, group, message, prompt_id, id):
        self.group, self.prompt_id = group, prompt_id
        self.message = {key: value for key, value in (message or {}).items() if key in MESSAGE}
        self.id = f'msg_{id}'
        self.blocks, self.results, self.after = [], [], []
        self.waiting = {}  # call ID: its block's position, until its result comes


class Session:
    """One new session. `model` is the model replies are stored under when they name none of their own; with neither,
    the rows name no model and Claude resumes on its default. A row said with no time takes the last one's, or `at`."""

    def __init__(self, *, cwd, at, session_id=None, model=None, version=None):
        self.id, self.cwd, self.model, self.version = session_id or str(uuidlib.uuid4()), str(cwd), model, version
        self._made = 0
        self._rows, self._reply, self._ids = [], None, set()
        self.about, self.sources = None, []  # what the caller says now, in its own terms, and the same for every row
        self._now = _time(at)
        if self._now is None:
            raise Unusable('a session needs a time to start from')
        self._prompt_id = self._asked = self._uuid()
        numbers = tuple(int(part) for part in re.findall(r'\d+', version or '')[:3])
        self.counting = len(numbers) == 3 and numbers >= POSITIONED  # off where a compaction's kept rows are written
        self._turns = self._prompts = 0  # turnPosition: the turns begun, and those a person began
        self._position, self._shell = None, False  # the running turn's turnPosition; a ! command not counted yet

    def _uuid(self):
        """The next new ID. All of them follow from the session's, so the same session is the same rows."""
        self._made += 1
        return str(uuidlib.uuid5(uuidlib.NAMESPACE_OID, f'{self.id} {self._made}'))

    def _short(self):
        return self._uuid().replace('-', '')[:24]

    # What was said.

    def prompt(self, content, *, at=None, marks=TYPED):
        """A prompt that starts a turn."""
        self._other('prompt', at, {'content': _content(content), 'marks': marks, 'counted': self.counting})

    def note(self, content, *, at=None, marks=None, asked=False, joins=False):
        """A user row that starts no turn: a hidden companion, a command's output, an interruption marker. `asked`: it and
        the notes after it belong to the prompt before the last boundary, as what Claude says of the /compact typed there.
        `joins`: a prompt or a notice that Claude answered in the turn of the one before it."""
        self._other('note', at, {'content': _content(content), 'marks': marks, 'asked': asked, 'joins': joins,
                                 'counted': self.counting})

    def join(self, content, *, at=None, marks=TYPED, mode='prompt'):
        """A message that came in while the turn ran. Claude takes one only after a tool's result; where the reply it
        came in on made no call, it is stored as the prompt the API would have got."""
        self._other('join', at, {'content': _content(content), 'marks': marks, 'mode': mode, 'counted': self.counting})

    def attach(self, attachment, *, at=None, marks=None, restored=False):
        """Context Claude stores as an attachment. `rendered` among the marks is the text Claude sends for it, word
        for word and whatever the type; without it Claude words a type it knows and sends nothing for another.
        `restored`: it comes from Claude's own rows, the only place an unmet goal may come from, since one alone
        makes the goal active on resume."""
        if not isinstance(attachment, dict) or not isinstance(attachment.get('type'), str):
            raise Unusable('an attachment names its type')
        if attachment['type'] == 'goal_status' and not attachment.get('met') and not restored:
            raise Unusable("an unmet goal_status is written only from Claude's own rows: it starts the goal")
        if attachment['type'] in RECORDS:
            return
        self._other('attachment', at, {'attachment': carried_attachment(attachment), **carried(marks)})

    def system(self, subtype, *, at=None, marks=None):
        """A row for the screen. Claude sends none of them but `local_command`."""
        self._other('system', at, {'subtype': subtype, 'isMeta': False, **carried(marks)})

    def aside(self, text, *, at=None):
        """Words for the person only, such as another harness's reasoning: Claude shows them in its detailed view
        and never sends them. (An unsigned thinking block is sent and refused; marked `isVirtual` it isn't sent, but
        isn't shown either.)"""
        self.system('informational', at=at, marks={'content': text, 'level': 'info'})

    def text(self, text, *, at=None, group=None, message=None, marks=None):
        """Text the assistant said. `group` names the reply it belongs to: blocks with the same one are one reply,
        whatever came between; without one, a reply ends where anything else begins. `message` holds the reply's own
        facts (its model, stop reason, usage), read from its first block. Blank text isn't stored: Claude never
        sends it."""
        if text.strip():
            self._block({'type': 'text', 'text': text}, at, group, message, marks)

    def continues(self, group=None):
        """Whether a block said now, in the reply `group`, belongs to the reply being said."""
        reply = self._reply
        return reply is not None and reply.group == group and (group is not None or not (reply.results or reply.after))

    def redacted(self, data, *, at=None, group=None, message=None, marks=None):
        """A thinking block that came encrypted."""
        self._block({'type': 'redacted_thinking', 'data': data}, at, group, message, marks)

    def thinking(self, text, signature, *, at=None, group=None, message=None, marks=None):
        """A thinking block of Claude's own, with the signature it is sent back under."""
        if not isinstance(signature, str) or not signature:
            raise Unusable("a thinking block needs Claude's signature")
        self._block({'type': 'thinking', 'thinking': text, 'signature': signature}, at, group, message, marks)

    def call(self, name, arguments, *, id=None, caller=None, wire=None, at=None, group=None, message=None,
             marks=None):
        """A tool call; returns the ID its `result` is given under, `id` itself where the API takes it and no other
        call has it. `caller` and `wire` are for Claude's own calls: the API's note on the call, and the arguments as
        the model wrote them where Claude stored them tidied (a `cd` to the current folder dropped, a default filled
        in). Claude sends both back."""
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise Unusable('a tool name is 1 to 64 letters, digits, "_" or "-"')
        if not isinstance(arguments, dict):
            raise Unusable("a tool call's arguments are an object")
        made = call_id(id or f'toolu_{self._short()}', self._ids)
        self._ids.add(made)
        block = {'type': 'tool_use', 'id': made, 'name': name, 'input': arguments}
        if caller is not None:
            block['caller'] = caller
        fields = {} if wire is None else {'wireToolInputs': {made: wire}}
        reply = self._block(block, at, group, message, marks, fields)
        reply.waiting[made] = len(reply.blocks) - 1
        return made

    def result(self, call, content, *, error=None, record=None, at=None, marks=None):
        """The result of `call`. `error` is stored only when given, as Claude stores it; `record` is Claude's
        structured copy, which its screen reads and the model never sees."""
        reply = self._reply
        if reply is None or call not in reply.waiting:
            raise Unusable('a result answers a call of the reply before it, once')
        block = {'tool_use_id': call, 'type': 'tool_result', 'content': _content(content)}
        if error and not block['content']:
            block['content'] = 'Error'
        if error is not None:
            block['is_error'] = bool(error)
        fields = {'message': {'role': 'user', 'content': [block]}, 'promptId': reply.prompt_id, **carried(marks)}
        if record is not None:
            fields['toolUseResult'] = record
        reply.results.append((reply.waiting.pop(call), at, fields, self.about))

    def abandon(self, call, *, at=None):
        """A call that never got a result: the error Claude sends for one while its session runs."""
        self.result(call, NO_RESULT, error=True, at=at)

    def boundary(self, metadata, *, at=None, marks=None):
        """A compaction: what came before is kept in the file and no longer sent. So the calls after it can have the IDs
        of calls before it, as those that a compaction stores again do."""
        self._close()
        self._ids, self._asked = set(), self._prompt_id
        before = self._rows[-1]['uuid'] if self._rows else None
        self._add('system', at, {'subtype': 'compact_boundary', 'content': 'Conversation compacted', 'isMeta': False,
                                 'level': 'info', 'logicalParentUuid': before, 'compactMetadata': metadata,
                                 **carried(marks)}, self.about, parent=None)

    # The session.

    def last(self):
        """The latest row written, such as a boundary that is named only once what it kept is written."""
        return self._rows[-1]

    def rows(self):
        """Every row, checked: the API's pairing rules hold in each stretch between compactions."""
        self._close()
        cuts = [place for place, row in enumerate(self._rows) if row.get('subtype') == 'compact_boundary']
        for start, stop in zip([0, *cuts], [*cuts, len(self._rows)]):
            run.paired(self._rows[start:stop])
        return self._rows

    # How it is stored.

    def _other(self, kind, at, fields):
        if self._reply is not None:
            self._reply.after.append((kind, at, fields, self.about))
        else:
            self._store(kind, at, fields, self.about, joins=False)

    def _block(self, block, at, group, message, marks, fields=None):
        if not self.continues(group):
            self._close()
            self._reply = _Reply(group, message, self._prompt_id, self._short())
        reply = self._reply
        reply.blocks.append((block, at, {**carried(marks), **(fields or {})}, self.about))
        return reply

    def _close(self):
        """Store the reply being said: its blocks, its results, then what else came in."""
        reply, self._reply = self._reply, None
        if reply is None:
            return
        calls = any(block['type'] == 'tool_use' for block, *_ in reply.blocks)
        message = {'id': reply.id, 'type': 'message', 'role': 'assistant', 'usage': {}, 'stop_sequence': None,
                   'stop_reason': 'tool_use' if calls else 'end_turn', **({'model': self.model} if self.model else {}),
                   **reply.message}
        stored = [self._add('assistant', at, {'message': {**message, 'content': [block]}, **marks}, about)
                  for block, at, marks, about in reply.blocks]
        for position, at, fields, about in reply.results:
            source = stored[position]['uuid']
            self._add('user', at, {**fields, 'sourceToolAssistantUUID': source}, about, parent=source)
        joins = bool(reply.results)
        for kind, at, fields, about in reply.after:
            joins = self._store(kind, at, fields, about, joins)

    def _store(self, kind, at, fields, about, joins):
        """One row that isn't the reply's; whether a message can still join the turn after it."""
        if kind == 'join' and joins:
            attachment = {'type': 'queued_command', 'prompt': fields['content'], 'commandMode': fields['mode']}
            origin = carried(fields['marks']).get('origin')
            if origin:
                attachment['origin'] = origin
                if origin.get('kind') == 'plugin':  # or Claude folds the text into the tool's result
                    attachment['sentAs'] = 'system'
            kind, fields = 'attachment', {'attachment': attachment}
        elif kind in ('prompt', 'note', 'join'):
            if kind != 'note':
                self._prompt_id, joins = self._uuid(), False
            elif fields.get('asked'):
                self._prompt_id = self._asked
            content, marks = EMPTY if _blank(fields['content']) else fields['content'], carried(fields['marks'])
            position = self._positioned(kind, content, marks, fields) if fields['counted'] else None
            kind, fields = 'user', {'message': {'role': 'user', 'content': content}, 'promptId': self._prompt_id, **marks}
            if position is not None:
                fields['turnPosition'] = position
        self._add(kind, at, fields, about)
        return joins

    def _positioned(self, kind, content, marks, fields):
        """The turnPosition Claude stores on a user row, or None. It counts each turn begun, and each a person began, along
        the file. A local command begins none; a ! command is counted at its output. A message that joined the turn, also
        one written as a prompt row of its own, and a compaction's summary get the running turn's."""
        text, joined = content if isinstance(content, str) else '', fields.get('joins') or kind == 'join'
        if kind == 'prompt' or kind == 'join' and self._position is None:
            self._shell = text.startswith('<bash-input>')
            if self._shell or text.startswith('<local-command-caveat>'):
                return None
            origin = marks.get('turnOrigin', (marks.get('origin') or {}).get('kind'))
            return self._count(origin == 'human')
        if self._shell and text.startswith('<bash-stdout>'):
            self._shell = False
            return self._count(True)
        if (joined or marks.get('isCompactSummary')) and self._position is not None:
            return dict(self._position)
        return None

    def _count(self, person):
        self._turns, self._prompts = self._turns + 1, self._prompts + person
        self._position = {'promptIndex': self._prompts, 'turnIndex': self._turns}
        return dict(self._position)

    def _add(self, kind, at, fields, about, parent=...):
        self._now = _time(at) or self._now
        row = {'parentUuid': (self._rows[-1]['uuid'] if self._rows else None) if parent is ... else parent,
               'isSidechain': False, 'type': kind, **fields, 'uuid': self._uuid(),
               'timestamp': self._now.isoformat(timespec='milliseconds').replace('+00:00', 'Z'), 'userType': 'external',
               'cwd': self.cwd, 'sessionId': self.id}
        if self.version:
            row['version'] = self.version
        self._rows.append(row)
        self.sources.append(about)
        return row


def encode(rows):
    """The session file's bytes. Every line is strict JSON: Claude drops one it can't parse, and loses the link to what
    came before it. A number JSON has no word for (NaN, Infinity) becomes null, as JavaScript writes it."""
    return ''.join(_line(row) + '\n' for row in rows).encode()


def _line(row):
    try:
        return json.dumps(row, separators=(',', ':'), allow_nan=False)
    except ValueError:
        return json.dumps(_finite(row), separators=(',', ':'), allow_nan=False)


def _finite(value):
    if isinstance(value, dict):
        return {key: _finite(each) for key, each in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(each) for each in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value
