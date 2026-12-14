"""What the reader, the writer and the tool modules hand each other."""
from dataclasses import dataclass, field

from ....normalized_transcript import OpaquePayload
from .results import Native
from .tools.schedule_table import ScheduleTable

# The formats of the payloads only Claude reads: what a row, a call or a result holds that its record doesn't.
ROW, CALL, RESULT = 'claude-row', 'claude-call', 'claude-result'


def keep(format, values):
    """The payload that holds `values`, or None when there are none."""
    return OpaquePayload.from_json(dict(values), format=format, harness='claude') if values else None


def kept(payload):
    """The values of a payload of Claude's, and {} for one of another harness."""
    return payload.to_json() if payload is not None and payload.harness == 'claude' else {}


@dataclass(frozen=True)
class Step:
    """One Claude call that a normalized call is written as. The writer gives it its ID."""
    name: str
    input: dict
    result: Native | None = None  # None: the call never got one
    caller: dict | None = None
    wire: dict | None = None  # the arguments as the model wrote them, where Claude stored others
    # Hidden rows after the result, as (content, marks). `sourceToolUseID: True` among the marks is the call's ID.
    rows: tuple = ()


@dataclass(frozen=True)
class Task:
    """Work a call started in the background, for the later calls that only name its ID."""
    call_id: str
    kind: str | None = None  # as in a task notice: shell, agent, mcp, workflow, monitor
    title: str | None = None  # its command, or what it was called
    started_at: int | None = None  # in milliseconds
    output_path: str | None = None


@dataclass
class Context:
    """The conversation as far as it has been read or written."""
    harness: str = 'claude'  # the one the turn at hand came from
    cwd: str = ''
    memory_dir: str | None = None  # the folder of Claude's memory files for `cwd`
    at: int | None = None  # the time of the entry at hand, in milliseconds
    folder: str | None = None  # the agent's own folder at that entry
    schedules: ScheduleTable = field(default_factory=ScheduleTable)
    tasks: dict[str, Task] = field(default_factory=dict)
    _lost: dict[str, int] = field(default_factory=dict)

    def lost(self, what, name=None):
        """Something that can't be carried: a sentence, or a tool and the field of it that is left out."""
        line = what if name is None else f'{what}: {name} is left out'
        self._lost[line] = self._lost.get(line, 0) + 1

    def take(self):
        """The kinds of what was lost since the last time, without their counts."""
        lost, self._lost = tuple(self._lost), {}
        return lost

    def losses(self):
        """What was lost, one line for each kind."""
        return tuple(line if count == 1 else f'{line} ({count:,} times)' for line, count in self._lost.items())
