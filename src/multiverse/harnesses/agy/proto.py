"""Antigravity's SQLite protobufs and a dependency-free wire codec.

The named fields and enum values come from the CLI 1.5.30 descriptors. A parsed
message retains all wire fields in order, including fields outside these schemas.
"""
from dataclasses import dataclass
from enum import IntEnum
import struct


class InvalidProto(ValueError):
    """An invalid or truncated protobuf wire value."""


_MAX_VARINT = (1 << 64) - 1
_MAX_FIELD = (1 << 29) - 1
# Bound object allocation and work even for fields that occupy only two bytes.
_MAX_WIRE_ITEMS = 128_000
_MAX_NESTING = 100


class _WireBudget:
    def __init__(self):
        self.remaining = _MAX_WIRE_ITEMS

    def consume(self) -> None:
        if self.remaining == 0:
            raise InvalidProto('Protobuf field and packed value limit exceeded')
        self.remaining -= 1


def encode_varint(value: int) -> bytes:
    if not 0 <= value <= _MAX_VARINT:
        raise ValueError('Protobuf varint is outside uint64 range')
    result = bytearray()
    while value >= 0x80:
        result.append((value & 0x7f) | 0x80)
        value >>= 7
    result.append(value)
    return bytes(result)


def decode_varint(data: bytes | memoryview, offset: int = 0) -> tuple[int, int]:
    """Read an unsigned varint and return its value and the next offset."""
    if offset < 0:
        raise InvalidProto('Negative protobuf offset')
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise InvalidProto('Truncated protobuf varint')
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, offset
    raise InvalidProto('Protobuf varint exceeds uint64 range')


def encode_zigzag(value: int) -> int:
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError('Protobuf zig-zag input is outside int64 range')
    return (value << 1) ^ (value >> 63)


def decode_zigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


class WireType(IntEnum):
    VARINT = 0
    FIXED64 = 1
    LENGTH_DELIMITED = 2
    START_GROUP = 3
    END_GROUP = 4
    FIXED32 = 5


@dataclass(frozen=True, slots=True)
class WireField:
    """One field with its original tag, value encoding and length prefix."""

    number: int
    wire_type: WireType
    value: int | bytes
    raw: bytes


_FIXED_WIDTH = {WireType.FIXED32: 4, WireType.FIXED64: 8}


def _tag(data: memoryview, offset: int) -> tuple[int, WireType, int]:
    tag, offset = decode_varint(data, offset)
    number = tag >> 3
    if not 0 < number <= _MAX_FIELD or tag & 7 > WireType.FIXED32:
        raise InvalidProto('Invalid protobuf tag')
    return number, WireType(tag & 7), offset


def _value(data: bytes | memoryview, offset: int, wire: WireType) -> tuple[int | bytes | memoryview, int]:
    if wire == WireType.VARINT:
        return decode_varint(data, offset)
    if wire == WireType.LENGTH_DELIMITED:
        size, offset = decode_varint(data, offset)
    else:
        size = _FIXED_WIDTH[wire]
    end = offset + size
    if end > len(data):
        raise InvalidProto('Truncated protobuf field')
    chunk = data[offset:end]
    if wire in _FIXED_WIDTH:
        return int.from_bytes(chunk, 'little'), end
    return chunk, end


def _group(data: memoryview, offset: int, number: int, budget: _WireBudget) -> tuple[memoryview, int]:
    start = offset
    groups = [number]
    while groups:
        budget.consume()
        tag_offset = offset
        number, wire, offset = _tag(data, offset)
        if wire == WireType.START_GROUP:
            if len(groups) >= _MAX_NESTING:
                raise InvalidProto('Protobuf group nesting limit exceeded')
            groups.append(number)
        elif wire == WireType.END_GROUP:
            if number != groups.pop():
                raise InvalidProto('Mismatched protobuf group tags')
        else:
            _, offset = _value(data, offset, wire)
    return data[start:tag_offset], offset


def _wire_fields(data: memoryview, budget: _WireBudget):
    offset = 0
    while offset < len(data):
        budget.consume()
        start = offset
        number, wire, offset = _tag(data, offset)
        if wire == WireType.START_GROUP:
            value, offset = _group(data, offset, number, budget)
        elif wire == WireType.END_GROUP:
            raise InvalidProto('Unexpected protobuf end group')
        else:
            value, offset = _value(data, offset, wire)
        yield number, wire, value, start, offset


def _materialize(data: memoryview, number: int, wire: WireType, value: int | memoryview,
                 start: int, end: int) -> WireField:
    return WireField(number, wire, value if isinstance(value, int) else value.tobytes(), data[start:end].tobytes())


def decode_fields(data: bytes) -> tuple[WireField, ...]:
    """Read bounded fields in wire order, retaining duplicates and nonminimal varints."""
    view = memoryview(data)
    return tuple(_materialize(view, *field) for field in _wire_fields(view, _WireBudget()))


def encode_field(number: int, wire: WireType, value: int | bytes) -> bytes:
    """Encode a field. Fixed-width values use unsigned integers for their bits."""
    wire = WireType(wire)
    if not 0 < number <= _MAX_FIELD:
        raise ValueError('Invalid protobuf field number')
    tag = encode_varint(number << 3 | wire)
    if wire == WireType.VARINT:
        return tag + encode_varint(value)
    if wire in _FIXED_WIDTH:
        return tag + value.to_bytes(_FIXED_WIDTH[wire], 'little')
    if not isinstance(value, bytes):
        raise TypeError('Protobuf length-delimited and group values require bytes')
    if wire == WireType.LENGTH_DELIMITED:
        return tag + encode_varint(len(value)) + value
    if wire == WireType.START_GROUP:
        return tag + value + encode_varint(number << 3 | WireType.END_GROUP)
    raise ValueError('An end group must have a matching start group')


class CortexTrajectoryReferenceType(IntEnum):
    UNSPECIFIED = 0
    PRUNE = 1
    FORK = 2
    BATTLE_MODE = 3
    THOUGHT_REWRITE = 4
    BATTLE_MODE_REFERENCE_BACKUP = 5
    SUBAGENT_FORK = 6


class CortexStepType(IntEnum):
    UNSPECIFIED = 0
    FINISH = 2
    GREP_SEARCH = 7
    VIEW_FILE = 8
    LIST_DIRECTORY = 9
    USER_INPUT = 14
    PLANNER_RESPONSE = 15
    ERROR_MESSAGE = 17
    RUN_COMMAND = 21
    CHECKPOINT = 23
    FIND = 25
    COMMAND_STATUS = 28
    READ_URL_CONTENT = 31
    SEARCH_WEB = 33
    MCP_TOOL = 38
    LIST_RESOURCES = 51
    READ_RESOURCE = 52
    BROWSER_CLICK_ELEMENT = 79
    EPHEMERAL_MESSAGE = 90
    SYSTEM_MESSAGE = 101
    WAIT = 102
    GENERIC = 132
    DIRECTORY_RULES = 139
    CONFIG = 141


class CortexStepStatus(IntEnum):
    UNSPECIFIED = 0
    PENDING = 1
    RUNNING = 2
    DONE = 3
    INVALID = 4
    CLEARED = 5
    CANCELED = 6
    ERROR = 7
    GENERATING = 8
    WAITING = 9
    QUEUED = 11
    INTERRUPTED = 12


class CortexStepSource(IntEnum):
    UNSPECIFIED = 0
    MODEL = 2
    USER_IMPLICIT = 3
    USER_EXPLICIT = 4
    SYSTEM = 5
    SYSTEM_SDK = 6


class FileEditKind(IntEnum):
    UNSPECIFIED = 0
    CREATE = 1
    OVERWRITE = 2
    EDIT = 3


class UnifiedDiffLineType(IntEnum):
    UNSPECIFIED = 0
    INSERT = 1
    DELETE = 2
    UNCHANGED = 3


# A scalar that can be packed uses the same wire reader for its packed elements.
_SCALAR_WIRES = {
    'uint32': WireType.VARINT, 'uint64': WireType.VARINT,
    'int32': WireType.VARINT, 'int64': WireType.VARINT, 'bool': WireType.VARINT,
    'float': WireType.FIXED32, 'double': WireType.FIXED64,
}
_FLOAT_FORMATS = {'float': '<f', 'double': '<d'}
_SCALARS = {*_SCALAR_WIRES, 'string', 'bytes', 'opaque'}
_SCHEMAS: dict[str, 'MessageType'] = {}


@dataclass(frozen=True)
class _Field:
    number: int
    name: str
    kind: str
    repeated: bool = False
    oneof: str | None = None

    @property
    def wire(self) -> WireType:
        return _SCALAR_WIRES.get(self.kind, WireType.LENGTH_DELIMITED)

    @property
    def packed(self) -> bool:
        return self.repeated and self.wire != WireType.LENGTH_DELIMITED

    def accepts(self, wire: WireType) -> bool:
        return self.wire == wire or (self.packed and wire == WireType.LENGTH_DELIMITED)

    def decode(self, value: int | bytes):
        if self.kind == 'string':
            try:
                return value.decode('utf-8')
            except UnicodeDecodeError as error:
                raise InvalidProto(f'Invalid UTF-8 in {self.name}') from error
        if self.kind in ('bytes', 'opaque'):
            return value
        if self.kind == 'bool':
            return bool(value)
        if self.kind in _FLOAT_FORMATS:
            return struct.unpack(_FLOAT_FORMATS[self.kind], value.to_bytes(_FIXED_WIDTH[self.wire], 'little'))[0]
        if self.kind in ('int32', 'int64'):
            width = int(self.kind[3:])
            value &= (1 << width) - 1
            return (value ^ (1 << (width - 1))) - (1 << (width - 1))
        if self.kind in ('uint32', 'uint64'):
            return value & ((1 << int(self.kind[4:])) - 1)
        return _SCHEMAS[self.kind].parse(value)

    def encode(self, value):
        if self.kind == 'string':
            return value.encode('utf-8')
        if self.kind in ('bytes', 'opaque'):
            if isinstance(value, Message) and self.kind == 'opaque':
                return value.to_bytes()
            if not isinstance(value, bytes):
                raise TypeError(f'{self.name} requires bytes')
            return value
        if self.kind == 'bool':
            if not isinstance(value, bool):
                raise TypeError(f'{self.name} requires a boolean')
            return int(value)
        if self.kind in _FLOAT_FORMATS:
            return int.from_bytes(struct.pack(_FLOAT_FORMATS[self.kind], value), 'little')
        if self.kind in _SCALAR_WIRES:
            signed = self.kind.startswith('int')
            width = int(self.kind.removeprefix('u')[3:])
            bound = 1 << (width - signed)
            if not isinstance(value, int) or not (-bound if signed else 0) <= value < bound:
                raise ValueError(f'{self.name} is outside {self.kind} range')
            return value & _MAX_VARINT
        schema = _SCHEMAS[self.kind]
        if isinstance(value, Message):
            if value.schema is not schema:
                raise TypeError(f'{self.name} requires {self.kind}')
            return value.to_bytes()
        if isinstance(value, bytes):
            return value
        return schema.build(**value).to_bytes()


class MessageType:
    """A named protobuf schema. Build from named values or parse wire bytes."""

    def __init__(self, name: str, fields: tuple[_Field, ...]):
        self.name = name
        self._by_number = {field.number: field for field in fields}
        self._by_name = {field.name: field for field in fields}

    def parse(self, data: bytes) -> 'Message':
        """Validate known descendants, retaining unknown fields and bytes payloads verbatim."""
        view = memoryview(data)
        return Message(self, tuple(_materialize(view, *field) for field in self._checked_fields(view, _WireBudget(), 0)))

    def _checked_fields(self, view: memoryview, budget: _WireBudget, depth: int):
        if depth >= _MAX_NESTING:
            raise InvalidProto('Protobuf message nesting limit exceeded')
        for number, wire, value, start, end in _wire_fields(view, budget):
            spec = self._by_number.get(number)
            if spec and wire == WireType.LENGTH_DELIMITED and spec.accepts(wire):
                if spec.packed:
                    offset = 0
                    while offset < len(value):
                        budget.consume()
                        _, offset = _value(value, offset, spec.wire)
                elif spec.kind == 'string':
                    try:
                        str(value, 'utf-8')
                    except UnicodeDecodeError as error:
                        raise InvalidProto(f'Invalid UTF-8 in {spec.name}') from error
                elif spec.kind == 'opaque':
                    # These are descriptor-confirmed messages without a named schema here.
                    for _ in _wire_fields(value, budget):
                        pass
                elif spec.kind not in _SCALARS:
                    # Descendants are checked over views, without creating WireFields or copies.
                    for _ in _SCHEMAS[spec.kind]._checked_fields(value, budget, depth + 1):
                        pass
            yield number, wire, value, start, end

    def build(self, **values) -> 'Message':
        """Build from scalars, nested messages/dicts/bytes and repeated iterables.

        Use None to omit a field. Repeated message fields with map-entry types
        take an iterable of entries in wire order.
        """
        data = bytearray()
        oneofs = set()
        for name, value in values.items():
            field = self._by_name[name]
            if value is None:
                continue
            if field.oneof:
                if field.oneof in oneofs:
                    raise ValueError(f'Multiple values for {self.name}.{field.oneof}')
                oneofs.add(field.oneof)
            items = value if field.repeated else (value,)
            if field.packed:
                parts = (field.encode(item) for item in items)
                if field.wire == WireType.VARINT:
                    packed = b''.join(encode_varint(part) for part in parts)
                else:
                    packed = b''.join(part.to_bytes(_FIXED_WIDTH[field.wire], 'little') for part in parts)
                if packed:
                    data += encode_field(field.number, WireType.LENGTH_DELIMITED, packed)
            else:
                for item in items:
                    data += encode_field(field.number, field.wire, field.encode(item))
        return self.parse(bytes(data))


@dataclass(frozen=True)
class Message:
    schema: MessageType
    fields: tuple[WireField, ...]

    def to_bytes(self) -> bytes:
        return b''.join(field.raw for field in self.fields)

    @property
    def unknown_fields(self) -> tuple[WireField, ...]:
        known = self.schema._by_number
        return tuple(field for field in self.fields
                     if field.number not in known or not known[field.number].accepts(field.wire_type))

    def get(self, name: str, default=None):
        """Read a named value, an empty tuple for absent repeated fields, or default."""
        spec = self.schema._by_name[name]
        matches = []
        for field in self.fields:
            if field.number == spec.number and spec.accepts(field.wire_type):
                if spec.packed and field.wire_type == WireType.LENGTH_DELIMITED:
                    offset = 0
                    while offset < len(field.value):
                        value, offset = _value(field.value, offset, spec.wire)
                        matches.append(value)
                else:
                    matches.append(field.value)
            elif spec.oneof:
                other = self.schema._by_number.get(field.number)
                if other and other.oneof == spec.oneof and other.accepts(field.wire_type):
                    matches.clear()
        if spec.repeated:
            return tuple(spec.decode(value) for value in matches)
        if not matches:
            return default
        # Repeated encodings of one singular message merge in field order.
        value = b''.join(matches) if spec.kind not in _SCALARS or spec.kind == 'opaque' else matches[-1]
        return spec.decode(value)

    def replace(self, **values) -> 'Message':
        """Replace or clear named fields while copying unrelated raw fields verbatim."""
        edited = [self.schema._by_name[name] for name in values]
        groups = {spec.oneof for spec in edited if spec.oneof and values[spec.name] is not None}
        removed = {spec.number for spec in edited}
        removed.update(spec.number for spec in self.schema._by_name.values() if spec.oneof in groups)
        fields = tuple(field for field in self.fields if field.number not in removed
                       or not self.schema._by_number[field.number].accepts(field.wire_type))
        return Message(self.schema, fields + self.schema.build(**values).fields)


def _message(name: str, declarations: str) -> MessageType:
    # Each line has a field number, name and type. A leading * marks a repeated
    # field. An optional fourth word names its oneof.
    fields = []
    for line in declarations.strip().splitlines():
        number, field, kind, *oneof = line.split()
        fields.append(_Field(int(number), field, kind.lstrip('*'), kind.startswith('*'),
                             oneof[0] if oneof else None))
    schema = MessageType(name, tuple(fields))
    _SCHEMAS[name] = schema
    return schema


StringEntry = _message('StringEntry', '''
1 key string
2 value string
''')

Timestamp = _message('Timestamp', '''
1 seconds int64
2 nanos int32
''')

Duration = _message('Duration', '''
1 seconds int64
2 nanos int32
''')

Any = _message('Any', '''
1 type_url string
2 value bytes
''')

Blobref = _message('Blobref', '''
1 blob_id string
''')

ImageData = _message('ImageData', '''
1 base64_data string
2 mime_type string
3 caption string
4 uri string
''')

Media = _message('Media', '''
1 mime_type string
2 inline_data bytes payload
3 blobref Blobref payload
4 description string
5 uri string
6 thumbnail bytes
7 duration_seconds float
8 media_id string
9 display_name string
10 ingestion_options Any
11 start_page int32 _start_page
12 end_page int32 _end_page
13 start_time_ms int64
14 end_time_ms int64
15 fps double
16 media_resolution int32
17 content_layers *int32
18 encoded_preprocessed_input bytes payload
19 document_content_layers *int32
20 sheet_index int32 _sheet_index
21 visible_cells string
22 spreadsheet_content_layers *int32
23 intrinsic_metadata opaque
24 ref_origin int32
25 source_uri string
''')

TextBlock = _message('TextBlock', '''
1 content string
2 file_line_range FileLineRange identifier
3 label string identifier
4 display_label string _display_label
''')

GoogleValue = _message('GoogleValue', '''
1 null_value int32 kind
2 number_value double kind
3 string_value string kind
4 bool_value bool kind
5 struct_value GoogleStruct kind
6 list_value GoogleListValue kind
''')

GoogleStruct = _message('GoogleStruct', '''
1 fields *GoogleStructFieldsEntry
''')

GoogleStructFieldsEntry = _message('GoogleStructFieldsEntry', '''
1 key string
2 value GoogleValue
''')

GoogleListValue = _message('GoogleListValue', '''
1 values *GoogleValue
''')

GenaiValue = _message('GenaiValue', '''
1 null_value int32 kind
2 number_value double kind
3 string_value string kind
4 bool_value bool kind
5 struct_value GenaiStruct kind
6 list_value GenaiListValue kind
7 content_value opaque kind
9 function_value opaque kind
''')

GenaiStruct = _message('GenaiStruct', '''
1 fields *GenaiField
''')

GenaiListValue = _message('GenaiListValue', '''
1 values *GenaiValue
''')

GenaiField = _message('GenaiField', '''
1 name string
2 value GenaiValue
''')

GenaiStep = _message('GenaiStep', '''
1 user_input opaque type
2 model_output opaque type
3 thought opaque type
4 tool_call ToolCallStep type
5 tool_result ToolResultStep type
6 text opaque type
7 image opaque type
8 audio opaque type
9 document opaque type
10 video opaque type
11 compaction opaque type
12 content opaque type
13 elicitation_call opaque type
14 elicitation_result opaque type
16 description string
28 system_input opaque type
29 harness_message opaque type
''')

# The CLI stores gemini_coder.Step. Field 6 is its subtrajectory and
# field 31 is its CortexErrorDetails. RenderInfo lives on individual
# payloads and can also occupy a separate SQLite column.
CortexStep = _message('CortexStep', '''
1 type int32
4 status int32
5 metadata CortexStepMetadata
6 subtrajectory opaque
7 dummy opaque step
8 plan_input opaque step
9 mquery opaque step
10 code_action opaque step
11 git_commit opaque step
12 finish CortexStepFinish step
13 grep_search CortexStepGrepSearch step
14 view_file opaque step
15 list_directory CortexStepListDirectory step
16 compile opaque step
19 user_input CortexStepUserInput step
20 planner_response CortexStepPlannerResponse step
21 file_breakdown opaque step
22 view_code_item opaque step
23 write_to_file opaque step
24 error_message CortexStepErrorMessage step
28 run_command opaque step
30 checkpoint CortexStepCheckpoint step
31 error CortexErrorDetails
32 propose_code opaque step
34 find CortexStepFind step
35 search_knowledge_base opaque step
36 suggested_responses opaque step
37 command_status opaque step
38 memory opaque step
39 lookup_knowledge_base opaque step
40 read_url_content CortexStepReadUrlContent step
41 view_content_chunk opaque step
42 search_web opaque step
43 retrieve_memory opaque step
47 mcp_tool opaque step
48 manager_feedback opaque step
49 tool_call_proposal opaque step
50 tool_call_choice opaque step
52 trajectory_choice opaque step
55 clipboard opaque step
56 requested_interaction opaque
58 view_file_outline opaque step
59 check_deploy_status opaque step
60 post_pr_review opaque step
62 list_resources opaque step
63 read_resource opaque step
64 lint_diff opaque step
65 find_all_references opaque step
66 brain_update opaque step
67 open_browser_url opaque step
68 run_extension_code opaque step
69 user_annotations opaque
71 proposal_feedback opaque step
72 trajectory_search opaque step
73 execute_browser_javascript opaque step
74 list_browser_pages opaque step
75 capture_browser_screenshot opaque step
76 click_browser_pixel opaque step
77 read_terminal opaque step
78 capture_browser_console_logs opaque step
79 read_browser_page opaque step
80 browser_get_dom opaque step
85 code_search opaque step
86 browser_input opaque step
87 browser_move_mouse opaque step
88 browser_select_option opaque step
89 browser_scroll_up opaque step
90 browser_scroll_down opaque step
91 browser_click_element opaque step
92 browser_press_key opaque step
93 task_boundary opaque step
94 notify_user opaque step
95 code_acknowledgement opaque step
96 internal_search opaque step
97 browser_subagent opaque step
98 file_change opaque step
100 move opaque step
101 browser_scroll opaque step
102 knowledge_generation opaque step
103 ephemeral_message CortexStepEphemeralMessage step
104 generate_image opaque step
105 delete_directory opaque step
106 compile_applet opaque step
107 install_applet_dependencies opaque step
108 install_applet_package opaque step
109 browser_resize_window opaque step
110 browser_drag_pixel_to_pixel opaque step
111 conversation_history opaque step
112 knowledge_artifacts opaque step
113 send_command_input opaque step
114 system_message CortexStepSystemMessage step
115 wait CortexStepWait step
116 agency_tool_call opaque step
117 cider_agent_dummy opaque step
118 build_cleaner opaque step
119 blaze_build_targets opaque step
120 blaze_test_targets opaque step
121 set_up_firebase opaque step
122 moma opaque step
123 restart_dev_server opaque step
124 deploy_firebase opaque step
125 browser_mouse_wheel opaque step
126 lint_applet opaque step
127 shell_exec opaque step
129 ki_insertion opaque step
130 retrieve_content opaque step
131 critique opaque step
132 findings opaque step
133 permissions TrajectoryPermissions
134 browser_mouse_up opaque step
135 browser_mouse_down opaque step
136 workspace_api opaque step
137 browser_list_network_requests opaque step
138 browser_get_network_request opaque step
139 browser_refresh_page opaque step
140 generic CortexStepGeneric step
141 edit_notebook opaque step
142 write_blob opaque step
143 invoke_subagent opaque step
144 read_notebook opaque step
145 propose_ai_comments opaque step
146 start_code_review opaque step
147 completed_interactions *opaque
148 task_details TaskDetails
149 set_up_cloudsql opaque step
150 execute_notebook opaque step
151 cloudsql_update_schema opaque step
152 rpc_action opaque step
153 cloudsql_execute_sql opaque step
154 ask_question opaque step
155 attachments *Any
156 directory_rules CortexStepDirectoryRules step
157 tool_search opaque step
158 custom_extensions opaque
159 generic_step CortexStep
160 config CortexStepConfig step
''')

PathScopeItem = _message('PathScopeItem', '''
1 absolute_path_migrate_me_to_uri string
2 workspace_relative_paths_migrate_me_to_workspace_uris *StringEntry
3 num_files uint32
4 num_bytes uint64
5 absolute_uri string
6 workspace_uris_to_relative_paths *StringEntry
''')

FileLineRange = _message('FileLineRange', '''
1 absolute_uri string
2 start_line uint32
3 end_line uint32
''')

SlashCommandInfo = _message('SlashCommandInfo', '''
1 name string
2 model_facing_text string
3 type int32
4 icon string
5 definition_path string _definition_path
6 display_name string
7 logo string
8 plugin opaque
''')

SlashCommandScopeItem = _message('SlashCommandScopeItem', '''
1 info SlashCommandInfo
2 argument_values *StringEntry
''')

McpPromptArgument = _message('McpPromptArgument', '''
1 name string
2 description string
3 required bool
''')

McpPromptMessage = _message('McpPromptMessage', '''
1 role string
2 text string content
3 media Media content
4 resource opaque content
''')

McpPromptScopeItem = _message('McpPromptScopeItem', '''
1 server_name string
2 name string
3 description string
4 arguments *McpPromptArgument
5 argument_values *StringEntry
6 messages *McpPromptMessage
''')

RecipeScopeItem = _message('RecipeScopeItem', '''
1 recipe_id string
2 title string
3 description string
4 system_prompt string
5 uri string _uri
''')

ContextScopeItem = _message('ContextScopeItem', '''
1 file PathScopeItem scope_item
2 directory PathScopeItem scope_item
3 repository opaque scope_item
4 code_context opaque scope_item
6 cci_with_subrange opaque scope_item
7 repository_path opaque scope_item
8 slack opaque scope_item
9 github opaque scope_item
10 file_line_range FileLineRange scope_item
11 text_block TextBlock scope_item
12 jira opaque scope_item
13 google_drive opaque scope_item
14 console_log opaque scope_item
15 dom_element opaque scope_item
16 recipe RecipeScopeItem scope_item
17 knowledge opaque scope_item
18 rule opaque scope_item
19 mcp_resource opaque scope_item
20 browser_page opaque scope_item
21 browser_code_block opaque scope_item
22 browser_text opaque scope_item
23 conversation opaque scope_item
24 user_activity opaque scope_item
25 terminal opaque scope_item
26 mcp_prompt McpPromptScopeItem scope_item
27 slash_command SlashCommandScopeItem scope_item
28 dynamic_context opaque scope_item
29 link opaque scope_item
30 plugin opaque scope_item
''')

TextOrScopeItem = _message('TextOrScopeItem', '''
1 text string chunk
2 item ContextScopeItem chunk
''')

ChatToolCall = _message('ChatToolCall', '''
1 id string
2 name string
3 arguments_json string
4 invalid_json_str string
5 invalid_json_err string
6 thought_signature string
7 thinking_signature bytes
8 original_arguments_json string
9 original_name string
10 function_call_parts *Media
''')

ModelUsageStats = _message('ModelUsageStats', '''
1 model int32
2 input_tokens uint64
3 output_tokens uint64
4 cache_write_tokens uint64
5 cache_read_tokens uint64
6 api_provider int32
7 message_id string
8 response_header *StringEntry
9 thinking_output_tokens uint64
10 response_output_tokens uint64
11 response_id string
12 provider_assigned_message_id string
13 service_tier string
14 prompt_tokens_details *opaque
15 cache_tokens_details *opaque
16 candidates_tokens_details *opaque
17 tool_use_prompt_tokens_details *opaque
''')

ChatModelMetadata = _message('ChatModelMetadata', '''
19 response_model string
''')

CortexStepGeneratorMetadata = _message('CortexStepGeneratorMetadata', '''
1 chat_model ChatModelMetadata generation
2 step_indices *uint32
4 execution_id string
7 injected opaque generation
''')

ModelOrAlias = _message('ModelOrAlias', '''
1 model int32 choice
2 alias int32 choice
''')

StatusTransition = _message('StatusTransition', '''
1 updated_status int32
2 timestamp Timestamp
''')

CortexStepInternalMetadata = _message('CortexStepInternalMetadata', '''
1 status_transitions *StatusTransition
''')

SourceTrajectoryStepInfo = _message('SourceTrajectoryStepInfo', '''
1 trajectory_id string
2 step_index uint32
3 metadata_index uint32
4 cascade_id string
''')

CortexTrajectoryReference = _message('CortexTrajectoryReference', '''
1 trajectory_id string
2 step_index int32
3 trajectory_type int32
4 step_type int32
5 reference_type int32
6 conversation_id string
''')

CortexStepMetadata = _message('CortexStepMetadata', '''
1 created_at Timestamp
3 source int32
4 tool_call ChatToolCall
5 arguments_order *string
6 viewable_at Timestamp
7 finished_generating_at Timestamp
8 completed_at Timestamp
9 model_usage ModelUsageStats
10 model_cost float
11 generator_model int32
12 execution_id string
13 requested_model ModelOrAlias
14 flow_credits_used int32
15 prompt_credits_used int32
16 tool_call_choices *ChatToolCall
17 tool_call_choice_reason string
18 non_standard_credit_reasons *int32
19 cortex_request_source int32
20 source_trajectory_step_info SourceTrajectoryStepInfo
21 step_generation_version uint32
22 last_completed_chunk_at Timestamp
23 tool_call_output_tokens int32
24 model_info ModelInfo
25 snapshot_metadata opaque
26 internal_metadata CortexStepInternalMetadata
27 wait_for_previous_tools bool
28 retry_infos *opaque
29 modified_tool_call ChatToolCall
30 tool_summary string
31 tool_action string
32 started_at Timestamp
33 is_interrupting_step bool _is_interrupting_step
34 pre_tool_hook_results *opaque
35 model_api_content_id string
36 data_access opaque
37 remote_control_details opaque
38 tool_source int32
39 sensitivity_level int32
''')

UserIdentity = _message('UserIdentity', '''
1 username string
''')

CortexStepUserInput = _message('CortexStepUserInput', '''
1 query string
2 user_response string
3 items *TextOrScopeItem
4 active_user_state opaque
5 images *ImageData
6 is_queued_message bool
7 artifact_comments *opaque
8 client_type int32
9 media *Media
10 file_diff_comments *opaque
11 file_comments *opaque
12 user_config opaque
13 last_user_config opaque
15 side_channels *Any
16 tags *string
17 user_identity UserIdentity
18 user_agent_spec opaque
19 client_message_id string
''')

CortexStepPlannerResponse = _message('CortexStepPlannerResponse', '''
1 response string
2 knowledge_base_items *opaque
3 thinking string
4 signature string
5 thinking_redacted bool
6 message_id string
7 tool_calls *ChatToolCall
8 modified_response string
11 thinking_duration Duration
12 stop_reason int32
13 recitation_metadata opaque
14 thinking_signature bytes
15 provider_assigned_message_id string
16 raw_thinking string _raw_thinking
17 side_channels *Any
18 passback_context *Any
19 grounding_metadata opaque
20 media *Media
21 steps *GenaiStep
''')

FunctionCallStep = _message('FunctionCallStep', '''
1 name string
2 arguments GenaiStruct
''')

FunctionResultStep = _message('FunctionResultStep', '''
2 name string
3 is_error bool
7 result GenaiValue
''')

ToolCallStep = _message('ToolCallStep', '''
1 id string
2 signature bytes
3 function_call FunctionCallStep type
4 code_execution_call opaque type
5 url_context_call opaque type
6 mcp_server_tool_call opaque type
7 google_search_call opaque type
8 file_search_call opaque type
9 google_maps_call opaque type
11 tool_search_call opaque type
12 find_file_call opaque type
13 list_directory_call opaque type
14 search_directory_call opaque type
15 view_file_call opaque type
16 edit_file_call opaque type
17 generate_image_call opaque type
18 processing_call opaque type
19 skill_lookup_call opaque type
25 experimental_tool_call opaque type
26 manage_task_call opaque type
27 finish_call FinishCallStep type
28 agent_tool_call opaque type
''')

ToolResultStep = _message('ToolResultStep', '''
1 call_id string
2 signature bytes
3 function_result FunctionResultStep type
4 code_execution_result opaque type
5 url_context_result opaque type
6 google_search_result opaque type
7 mcp_server_tool_result opaque type
8 file_search_result opaque type
9 google_maps_result opaque type
11 tool_search_result opaque type
12 find_file_result opaque type
13 list_directory_result opaque type
14 search_directory_result opaque type
15 edit_file_result opaque type
16 generate_image_result opaque type
17 processing_result opaque type
18 view_file_result opaque type
19 skill_lookup_result opaque type
20 error string
22 background ToolResultStepBackgroundTask
25 experimental_tool_result opaque type
26 manage_task_result opaque type
27 finish_result opaque type
28 agent_tool_result opaque type
''')

ToolResultStepBackgroundTask = _message('ToolResultStepBackgroundTask', '''
1 task_id string
''')

FinishCallStep = _message('FinishCallStep', '''
1 arguments GenaiStruct
''')

GenericStepResult = _message('GenericStepResult', '''
1 result string
2 metadata *StringEntry
3 step_render_info StepRenderInfo
4 media *Media
5 data *GenericStepResultDataEntry
6 payload Any
7 full_output_uri string
8 tool_call_step ToolCallStep
9 tool_result_step ToolResultStep
10 result_struct GoogleStruct
11 result_value GenaiValue
''')

GenericStepResultDataEntry = _message('GenericStepResultDataEntry', '''
1 key string
2 value Any
''')

FileEdit = _message('FileEdit', '''
1 kind int32
2 path string
3 diff DiffBlock
4 diff_stats DiffStats
5 artifact_metadata ArtifactMetadata
6 is_artifact_file bool
7 acknowledgement_type int32
''')

DiffBlock = _message('DiffBlock', '''
1 start_line int32
2 end_line int32
3 unified_diff UnifiedDiff
''')

UnifiedDiff = _message('UnifiedDiff', '''
3 lines *UnifiedDiffLine
''')

UnifiedDiffLine = _message('UnifiedDiffLine', '''
1 text string
2 type int32
''')

DiffStats = _message('DiffStats', '''
1 additions int32
2 deletions int32
''')

ArtifactMetadata = _message('ArtifactMetadata', '''
1 artifact_type int32
2 summary string
3 created_at Timestamp
4 updated_at Timestamp
5 version int64
6 request_feedback bool
7 user_facing bool
''')

_FILE_EDIT_FULL_NAME = 'exa.cortex.core.tools.FileEdit'
FILE_EDIT_TYPE_URL = f'type.googleapis.com/{_FILE_EDIT_FULL_NAME}'


def pack_file_edit(edit: Message) -> Message:
    """Wrap a FileEdit for GenericStepResult.payload."""
    if edit.schema is not FileEdit:
        raise TypeError('Expected a FileEdit')
    return Any.build(type_url=FILE_EDIT_TYPE_URL, value=edit.to_bytes())


def unpack_file_edit(payload: Message | None) -> Message | None:
    """Read a FileEdit from an Any payload when its type URL identifies FileEdit."""
    if payload is None:
        return None
    if payload.schema is not Any:
        raise TypeError('Expected a protobuf Any')
    _, separator, name = payload.get('type_url', '').rpartition('/')
    if separator and name == _FILE_EDIT_FULL_NAME:
        return FileEdit.parse(payload.get('value', b''))
    return None


# The native input is a repeated string map (ArgsEntry), alongside
# GenericStepResult. It has no separate input wrapper message.
GenericStepInput = _message('GenericStepInput', '''
1 key string
2 value string
''')

CortexStepGeneric = _message('CortexStepGeneric', '''
1 args *GenericStepInput
2 result GenericStepResult
3 tool_call_step ToolCallStep
''')

SourceMetadata = _message('SourceMetadata', '''
1 tool opaque payload
2 sidecar opaque payload
3 hide_from_conversation_list bool
4 conversation_id string
5 step_index int32 _step_index
6 root_conversation_id string
9 content_kind int32
''')

AgentMessage = _message('AgentMessage', '''
1 id string
2 recipient string
3 sender string
4 content string payload
5 priority int32
6 timestamp Timestamp
9 step_payload bytes payload
10 render_details opaque
11 hide_from_user bool
12 source_metadata SourceMetadata
13 delivery_strategy int32
''')

CortexStepSystemMessage = _message('CortexStepSystemMessage', '''
1 message string
2 render_info StepRenderInfo
3 event_type string
4 agent_message AgentMessage
5 metadata *StringEntry
6 media *Media
''')

CortexStepCheckpoint = _message('CortexStepCheckpoint', '''
1 checkpoint_index uint32
3 included_step_indices *uint32
4 user_intent string
5 session_summary string
6 code_change_summary string
7 edited_file_map *CortexStepCheckpointEditedFileMapEntry
8 memory_summary string
9 intent_only bool
10 conversation_title string
11 included_step_index_start uint32
12 included_step_index_end uint32
14 artifact_snapshots *opaque
15 conversation_log_uris *string
16 model_summarization_failed bool
17 used_fallback_summary bool
18 trajectory_file_diffs *opaque
19 user_requests *string
20 subagent_snapshots *opaque
21 running_task_snapshots *opaque
24 render_latest_checkpoint bool
25 render_user_message_step_index int64 _render_user_message_step_index
26 accumulated_sections *opaque
27 total_subagent_count uint32 _total_subagent_count
28 summary_prompt_content_id string
29 summary_content_id string
30 captured_user_requests *CapturedUserRequest
31 captured_parent_messages *CapturedUserRequest
32 grounding_metadata opaque
''')

CortexStepCheckpointEditedFileMapEntry = _message('CortexStepCheckpointEditedFileMapEntry', '''
1 key string
2 value opaque
''')

CortexErrorDetails = _message('CortexErrorDetails', '''
1 user_error_message string
2 short_error string
3 full_error string
4 is_benign bool
5 details string
6 error_id string
7 error_code uint32
8 structured_error_parts *opaque
9 model_error_message string
10 rpc_error_details *string
11 sherlog_link string
12 user_error_number string
''')

CortexStepErrorMessage = _message('CortexStepErrorMessage', '''
3 error CortexErrorDetails
4 should_show_model bool
5 should_show_user bool
6 effect int32
''')

CortexStepEphemeralMessage = _message('CortexStepEphemeralMessage', '''
1 content string
2 media *Media
3 triggered_heuristics *string
4 attachments *Media
5 dom_tree_uri string
6 metadata *StringEntry
''')

CortexStepDirectoryRules = _message('CortexStepDirectoryRules', '''
1 content string
2 rule_file_uris *string
''')

CortexStepConfig = _message('CortexStepConfig', '''
1 full CortexStepConfigFull payload
2 delta CortexStepConfigDelta payload
''')

CortexStepConfigFull = _message('CortexStepConfigFull', '''
1 prompt_sections *opaque
2 tools *opaque
''')

CortexStepConfigPromptEntry = _message('CortexStepConfigPromptEntry', '''
1 unchanged_title string entry
2 section opaque entry
''')

CortexStepConfigPromptList = _message('CortexStepConfigPromptList', '''
1 entries *CortexStepConfigPromptEntry
''')

CortexStepConfigToolEntry = _message('CortexStepConfigToolEntry', '''
1 unchanged_name string entry
2 tool opaque entry
''')

CortexStepConfigToolList = _message('CortexStepConfigToolList', '''
1 entries *CortexStepConfigToolEntry
''')

CortexStepConfigDelta = _message('CortexStepConfigDelta', '''
1 prompt_sections CortexStepConfigPromptList
2 tools CortexStepConfigToolList
''')

CortexStepFinish = _message('CortexStepFinish', '''
1 output *StringEntry
2 output_string string
''')

StepRenderInfo = _message('StepRenderInfo', '''
1 title string
2 markdown string
4 hidden bool
5 title_prefix string
6 icon string
7 aggregation_key string
8 progress RenderStepProgress
9 title_parts *RenderTitlePart
10 content_blocks *RenderContentBlock
11 show_on_error bool
''')

RenderStepProgress = _message('RenderStepProgress', '''
1 progress double
2 progress_total double
3 progress_message string
''')

RenderFileRef = _message('RenderFileRef', '''
1 uri string
2 start_line int32
3 end_line int32
4 total_lines int32 _total_lines
5 total_bytes int64 _total_bytes
''')

RenderFileDiffRef = _message('RenderFileDiffRef', '''
1 uri string
2 diff_stats opaque
''')

RenderTitlePart = _message('RenderTitlePart', '''
1 text string part
2 file RenderFileRef part
3 badge RenderBadge part
4 file_diff RenderFileDiffRef part
5 agent RenderAgentRef part
''')

RenderMediaRef = _message('RenderMediaRef', '''
1 uri string
2 mime_type string
3 alt string
''')

RenderTerminalBlock = _message('RenderTerminalBlock', '''
1 command string
2 cwd string
3 exit_code int32 _exit_code
4 output string
5 num_lines_above int32
''')

RenderAgentRef = _message('RenderAgentRef', '''
1 conversation_id string
2 title string
3 subtitle string
4 log_uri string
5 workspace_uris *string
''')

RenderStepBlock = _message('RenderStepBlock', '''
1 render_info StepRenderInfo
2 status int32
''')

RenderContentBlock = _message('RenderContentBlock', '''
1 markdown string block
2 media RenderMediaRef block
3 terminal RenderTerminalBlock block
4 agent RenderAgentRef block
5 step RenderStepBlock block
''')

RenderBadge = _message('RenderBadge', '''
1 icon string
2 label string
3 tooltip string
''')

TrajectoryPermissions = _message('TrajectoryPermissions', '''
1 file_access_permissions *opaque
2 permission_grants *opaque
''')

TaskDetails = _message('TaskDetails', '''
1 id string
2 log_uri string
3 progress string
4 description string
5 requires_input_approval bool
6 is_daemon bool
7 title string
8 moved_to_background_at Timestamp
''')


# Fields used when reading legacy steps and planner model provenance.
ModelInfo = _message('ModelInfo', '''
1 model_id int32
7 api_provider int32
8 model_name string
12 chat_model_name string
19 thinking_level int32
20 display_name string
24 model_provider int32
''')

CortexStepReadUrlContent = _message('CortexStepReadUrlContent', '''
1 url string
2 web_document KnowledgeBaseItem
3 resolved_url string
4 latency_ms uint32
5 user_rejected bool
6 content_path string
''')

KnowledgeBaseItem = _message('KnowledgeBaseItem', '''
2 text string
3 url string
4 title string
7 summary string
8 image ImageData
10 media Media
''')

CortexStepGrepSearch = _message('CortexStepGrepSearch', '''
1 query string
2 includes *string
3 raw_output string
5 grep_error string
8 match_per_line bool
9 case_insensitive bool
10 command_run string
11 search_path_uri string
14 is_regex bool
''')

CortexStepFind = _message('CortexStepFind', '''
1 pattern string
3 excludes *string
4 type int32
5 max_depth int32
8 find_error string
9 command_run string
10 search_directory string
11 raw_output string
12 extensions *string
13 full_path bool
14 truncated_output string
''')

CortexStepListDirectory = _message('CortexStepListDirectory', '''
1 directory_path_uri string
2 children *string
4 dir_not_found bool
''')

CortexStepWait = _message('CortexStepWait', '''
1 duration_ms int64
''')

CortexTrajectoryMetadata = _message('CortexTrajectoryMetadata', '''
7 workspace_uris *string
''')

CapturedUserRequest = _message('CapturedUserRequest', '''
1 text string
2 media *Media
''')
