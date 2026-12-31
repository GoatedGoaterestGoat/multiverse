"""Shared Codex conversion state. No live session or provider access."""
from collections.abc import Collection
from dataclasses import dataclass, field
from uuid import uuid4

from multiverse import normalized_transcript as n

from . import mcp
from .target import Target


@dataclass(kw_only=True)
class Context:
    """One conversion. Unknown provenance never matches an encrypted payload."""
    cwd: str
    model: str | None = None
    provider: str | None = None
    account: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    target: Target | None = None
    source_harness: str | None = None
    lost: list[str] = field(default_factory=list)
    question_ids: dict[str, str] = field(default_factory=dict)
    mcp_names: dict[mcp.Tool, tuple[str, str]] = field(default_factory=dict)
    non_prefixed_servers: tuple[str, ...] = ()
    shell_task_ids: Collection[str] = frozenset()

    def opaque(self, format, value):
        return n.OpaquePayload.from_json(value, format=format, harness='codex', model=self.model,
                                         provider=self.provider, account=self.account)

    def matches(self, payload, *, model=False):
        return bool(payload and payload.harness == 'codex' and self.account and self.provider
                    and self.account == payload.account and self.provider == payload.provider
                    and (not model or self.model and self.model == payload.model))

    def allows_file_id(self):
        return self.source_harness == 'codex'

    def new_id(self):
        return str(uuid4())


@dataclass(frozen=True, kw_only=True)
class Native:
    """A native call, optional direct result body, nested JS value and UI item.

    The dispatcher inserts the API output envelope and decides whether to wrap
    the call in exec. A hosted call has no separate output row.
    """
    call: dict
    output: object = None
    nested: object = None
    item: dict | None = None
    wall_time_ms: int | float | None = None
    # A handler can deliberately emit a foreign pair with no JS implementation.
    direct: bool = False
