"""Join Codex API items without moving any response or display rows."""
from dataclasses import dataclass, field
import json

from ..transcripts import mapping, string


# LocalShellCall uses FunctionCallOutput in the Responses API. Older files can
# also name the output after the call. Hosted items have no second row.
OUTPUT_TYPES = {
    'function_call': ('function_call_output',),
    'custom_tool_call': ('custom_tool_call_output',),
    'local_shell_call': ('function_call_output', 'local_shell_call_output'),
    'computer_call': ('computer_call_output',),
    'tool_search_call': ('tool_search_output',),
    'web_search_call': (),
    'image_generation_call': (),
}
OUTPUTS = frozenset(name for types in OUTPUT_TYPES.values() for name in types)


@dataclass
class CallIndex:
    """Row positions only. Multiple exec notifications can share the same call ID."""
    outputs: dict[int, list[int]] = field(default_factory=dict)
    owners: dict[int, int] = field(default_factory=dict)
    unpaired: list[int] = field(default_factory=list)

    @classmethod
    def build(cls, rows):
        def items():
            for position, row in enumerate(rows):
                if row and row.get('type') == 'response_item':
                    item = mapping(row.get('payload'))
                    yield position, string(item.get('type')), string(item.get('call_id'))

        return cls.from_items(items())

    @classmethod
    def from_items(cls, items):
        index = cls()
        pending = {}
        for position, kind, call_id in items:
            if kind in OUTPUT_TYPES:
                index.outputs[position] = []
                if call_id is not None:
                    for output_type in OUTPUT_TYPES[kind]:
                        pending[output_type, call_id] = position
            elif kind in OUTPUTS:
                owner = pending.get((kind, call_id))
                if owner is None:
                    index.unpaired.append(position)
                else:
                    index.outputs[owner].append(position)
                    index.owners[position] = owner
        return index


def tool_call(name, arguments, call_id, *, namespace=None, freeform=False):
    """JSON arguments are strings on the wire. Patches and scripts are raw source."""
    if freeform:
        if not isinstance(arguments, str):
            raise ValueError('A Codex custom tool needs text input')
        call = {'type': 'custom_tool_call', 'input': arguments}
    else:
        raw = json.dumps(arguments, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        call = {'type': 'function_call', 'arguments': raw}
    call.update(name=name, call_id=call_id)
    if namespace is not None:
        call['namespace'] = namespace
    return call


def tool_output(call, body):
    """Build the matching output without flattening structured media blocks."""
    kind = call['type']
    if kind == 'tool_search_call':
        if not isinstance(body, list):
            raise ValueError('Codex tool search output requires a tools array')
        return {'type': 'tool_search_output', 'call_id': call.get('call_id'),
                'status': 'completed', 'execution': call['execution'], 'tools': body}
    if kind not in OUTPUT_TYPES or not OUTPUT_TYPES[kind]:
        raise ValueError('This Codex item takes no separate tool output')
    return {'type': OUTPUT_TYPES[kind][0], 'call_id': call['call_id'], 'output': body}
