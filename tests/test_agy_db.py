"""Offline wire and SQLite tests for Antigravity CLI trajectories."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from isolation import isolate

from multiverse.harnesses.agy import db, proto, storage


NATIVE_ID = '1e509e21-4a04-4f51-af1d-2ec7a7cd9aa1'
TRAJECTORY = db.TrajectoryMeta('test-trajectory', NATIVE_ID)
RUNNING = proto.CortexStepStatus.RUNNING
DONE = proto.CortexStepStatus.DONE


class ReadAborted(Exception):
    pass


class CancelAfter:
    deadline = float('inf')

    def __init__(self, checks):
        self.remaining = checks

    def check(self):
        if self.remaining == 0:
            raise ReadAborted
        self.remaining -= 1


def user_step(idx=0, status=RUNNING):
    return db.StepRow.from_step(idx, proto.CortexStep.build(
        type=proto.CortexStepType.USER_INPUT, status=status,
        metadata={'source': proto.CortexStepSource.USER_EXPLICIT, 'created_at': {'seconds': 10}},
        user_input={'user_response': 'synthetic user input', 'items': [{'text': 'synthetic user input'}]},
    ))


class WireTests(unittest.TestCase):
    def test_wire_vectors_and_failures(self):
        """Literal vectors catch a codec that round-trips its own invalid wire format."""
        for value, literal in ((0, '00'), (127, '7f'), (300, 'ac02'), (1 << 63, '80808080808080808001'),
                               ((1 << 64) - 1, 'ffffffffffffffffff01')):
            with self.subTest(value=value):
                self.assertEqual(proto.encode_varint(value).hex(), literal)
                self.assertEqual(proto.decode_varint(b'.' + bytes.fromhex(literal), 1), (value, 1 + len(literal) // 2))
        for value, encoded in ((0, 0), (-1, 1), (1, 2), (-2, 3), (-(1 << 63), (1 << 64) - 1)):
            self.assertEqual(proto.encode_zigzag(value), encoded)
            self.assertEqual(proto.decode_zigzag(encoded), value)

        fields = (
            (1, proto.WireType.VARINT, 300, '08ac02'),
            (2, proto.WireType.FIXED64, 0x1234567890abcdef, '11efcdab9078563412'),
            (3, proto.WireType.FIXED32, 0x12345678, '1d78563412'),
            (4, proto.WireType.LENGTH_DELIMITED, b'test', '220474657374'),
            (5, proto.WireType.START_GROUP, b'\x08\0', '2b08002c'),
        )
        for number, wire, value, literal in fields:
            with self.subTest(wire=wire):
                raw = bytes.fromhex(literal)
                self.assertEqual(proto.encode_field(number, wire, value), raw)
                self.assertEqual(proto.decode_fields(raw), (proto.WireField(number, wire, value, raw),))
        for literal in ('00', '0e', '08', '0880808080808080808002', '120461', '190001', '1d0102', '2b34', '2c'):
            with self.subTest(literal=literal), self.assertRaises(proto.InvalidProto):
                proto.decode_fields(bytes.fromhex(literal))

    def test_parent_reference_keeps_signed_empty_reset_index(self):
        """A literal native reference must retain -1 as an empty rewind boundary."""
        encoded = bytes.fromhex('0a017410ffffffffffffffffff011804200e2801320163')
        reference = proto.CortexTrajectoryReference.parse(encoded)
        self.assertEqual(reference.get('trajectory_id'), 't')
        self.assertEqual(reference.get('step_index'), -1)
        self.assertEqual(reference.get('trajectory_type'), 4)
        self.assertEqual(reference.get('step_type'), proto.CortexStepType.USER_INPUT)
        self.assertEqual(reference.get('reference_type'), proto.CortexTrajectoryReferenceType.PRUNE)
        self.assertEqual(reference.get('conversation_id'), 'c')
        self.assertEqual(proto.CortexTrajectoryReference.build(
            trajectory_id='t', step_index=-1, trajectory_type=4, step_type=proto.CortexStepType.USER_INPUT,
            reference_type=proto.CortexTrajectoryReferenceType.PRUNE, conversation_id='c',
        ).to_bytes(), encoded)

    def test_edits_preserve_original_wire_fields(self):
        """Unknown fields and nonminimal encodings must survive editing same-harness payloads."""
        before = bytes.fromhex('1201610a0171a0860081002b08002c')
        parsed = proto.CortexStepUserInput.parse(before)
        self.assertEqual(parsed.to_bytes(), before)
        self.assertEqual([field.raw.hex() for field in parsed.unknown_fields], ['a086008100', '2b08002c'])
        changed = parsed.replace(user_response='b')
        self.assertEqual(changed.to_bytes().hex(), '0a0171a0860081002b08002c120162')
        self.assertEqual(changed.get('user_response'), 'b')
        self.assertEqual(changed.replace(user_response=None).to_bytes().hex(), '0a0171a0860081002b08002c')

        # Unknown wire types on known numbers remain available for a same-harness round trip.
        wrong_wire = proto.CortexStepMetadata.parse(bytes.fromhex('1a00')).replace(source=2)
        self.assertEqual(wrong_wire.to_bytes().hex(), '1a001802')
        self.assertEqual(wrong_wire.get('source'), 2)
        text = proto.TextOrScopeItem.build(text='superseded')
        scope = proto.TextOrScopeItem.build(item={'file': {'absolute_uri': 'file:///tmp/synthetic'}})
        combined = proto.TextOrScopeItem.parse(text.to_bytes() + scope.to_bytes())
        self.assertIsNone(combined.get('text'))
        self.assertEqual(combined.get('item').get('file').get('absolute_uri'), 'file:///tmp/synthetic')
        self.assertEqual(combined.replace(text='replacement').to_bytes(), b'\x0a\x0breplacement')

    def test_step_descriptors(self):
        """The same enum and field number can designate different native step kinds."""
        cases = (
            ('user_input', 14, 19, 'user_response', 'input'),
            ('planner_response', 15, 20, 'response', 'answer'),
            ('error_message', 17, 24, 'should_show_model', True),
            ('checkpoint', 23, 30, 'session_summary', 'summary'),
            ('finish', 2, 12, 'output_string', 'finished'),
            ('ephemeral_message', 90, 103, 'content', 'context'),
            ('system_message', 101, 114, 'message', 'notice'),
            ('generic', 132, 140, 'args', [{'key': 'x', 'value': 'y'}]),
            ('directory_rules', 139, 156, 'content', 'rule'),
            ('config', 141, 160, 'delta', {'prompt_sections': {'entries': [{'unchanged_title': 'prompt'}]}}),
        )
        for name, kind, field_no, child_field, value in cases:
            with self.subTest(step=name):
                self.assertEqual(proto.CortexStepType[name.upper()], kind)
                encoded = proto.CortexStep.build(type=kind, status=DONE, **{name: {child_field: value}})
                parsed = proto.CortexStep.parse(encoded.to_bytes())
                self.assertEqual([field.number for field in parsed.fields], [1, 4, field_no])
                self.assertEqual(parsed.get('type'), kind)
                child = parsed.get(name)
                decoded = child.get(child_field)
                if name == 'config':
                    decoded = decoded.get('prompt_sections').get('entries')[0].get('unchanged_title')
                    value = 'prompt'
                if name == 'generic':
                    decoded = decoded[0].get('value')
                    value = 'y'
                self.assertEqual(decoded, value)
        self.assertEqual(proto.CortexStepType.BROWSER_CLICK_ELEMENT, 79)

    def test_nested_payloads_keep_real_wire_types(self):
        """Native nested payloads mix opaque bytes, scalar formats, packed lists and oneofs."""
        scope_items = (
            {'item': {'slash_command': {'info': {'name': 'goal', 'model_facing_text': 'synthetic'}}}},
            {'item': {'mcp_prompt': {'server_name': 'server', 'name': 'prompt',
                                     'arguments': [{'name': 'arg', 'required': True}]}}},
            {'item': {'recipe': {'recipe_id': 'recipe', 'uri': 'file:///tmp/recipe'}}},
            {'item': {'file_line_range': {'absolute_uri': 'file:///tmp/file', 'start_line': 2, 'end_line': 3}}},
        )
        user = proto.CortexStepUserInput.parse(proto.CortexStepUserInput.build(
            items=scope_items, is_queued_message=True, user_identity={'username': 'example'},
            media=[{'mime_type': 'image/png', 'blobref': {'blob_id': 'image.png'}, 'duration_seconds': 1.25}],
        ).to_bytes())
        slash, prompt, recipe, file_range = (item.get('item') for item in user.get('items'))
        self.assertEqual(slash.get('slash_command').get('info').get('name'), 'goal')
        self.assertTrue(prompt.get('mcp_prompt').get('arguments')[0].get('required'))
        self.assertEqual(recipe.get('recipe').get('uri'), 'file:///tmp/recipe')
        self.assertEqual(file_range.get('file_line_range').get('end_line'), 3)
        self.assertEqual(user.get('user_identity').get('username'), 'example')
        self.assertTrue(user.get('is_queued_message'))
        media = user.get('media')[0]
        self.assertEqual(media.get('blobref').get('blob_id'), 'image.png')
        self.assertEqual(media.get('duration_seconds'), 1.25)

        call = proto.ChatToolCall.build(id='call', name='finish', arguments_json='{}', thinking_signature=b'\xff')
        planner = proto.CortexStepPlannerResponse.parse(proto.CortexStepPlannerResponse.build(
            response='answer', thinking='thought', signature='legacy', thinking_signature=b'\xfe',
            raw_thinking='raw', thinking_duration={'seconds': -1, 'nanos': -3}, tool_calls=[call],
        ).to_bytes())
        self.assertEqual(planner.get('thinking_duration').get('nanos'), -3)
        self.assertEqual(planner.get('thinking_signature'), b'\xfe')
        self.assertEqual(planner.get('tool_calls')[0].get('thinking_signature'), b'\xff')

        metadata = proto.CortexStepMetadata.build(
            source=proto.CortexStepSource.MODEL, tool_call=call, arguments_order=['a', 'b'],
            created_at={'seconds': -1, 'nanos': 7}, model_cost=0.75, flow_credits_used=-3,
            model_usage={'input_tokens': 1 << 40, 'thinking_output_tokens': 12},
            requested_model={'model': 4},
            internal_metadata={'status_transitions': [{'updated_status': DONE, 'timestamp': {'seconds': 10}}]},
        )
        self.assertEqual(metadata.get('created_at').get('seconds'), -1)
        self.assertEqual(metadata.get('model_cost'), 0.75)
        self.assertEqual(metadata.get('flow_credits_used'), -3)
        self.assertEqual(metadata.get('arguments_order'), ('a', 'b'))
        self.assertEqual(metadata.get('model_usage').get('input_tokens'), 1 << 40)
        self.assertEqual(metadata.get('requested_model').get('model'), 4)
        self.assertEqual(metadata.get('internal_metadata').get('status_transitions')[0].get('updated_status'), DONE)

        result = proto.GenericStepResult.build(
            result='result', metadata=[{'key': 'k', 'value': 'v'}],
            step_render_info={'title': 'result', 'content_blocks': [{'markdown': 'preview'}]},
            payload={'type_url': 'example.test/opaque', 'value': b'\0\xff'},
            tool_result_step={'call_id': 'call', 'function_result': {'name': 'finish',
                                                                     'result': {'string_value': 'result'}}},
            result_struct={'fields': [{'key': 'ok', 'value': {'bool_value': True}}]},
            result_value={'number_value': 1.5},
        )
        self.assertEqual(result.get('payload').get('value'), b'\0\xff')
        self.assertEqual(result.get('metadata')[0].get('key'), 'k')
        self.assertEqual(result.get('step_render_info').get('content_blocks')[0].get('markdown'), 'preview')
        self.assertTrue(result.get('result_struct').get('fields')[0].get('value').get('bool_value'))
        self.assertEqual(result.get('result_value').get('number_value'), 1.5)
        self.assertEqual(result.get('tool_result_step').get('function_result').get('result').get('string_value'),
                         'result')
        checkpoint = proto.CortexStepCheckpoint.parse(bytes.fromhex('18051a030701081809'))
        self.assertEqual(checkpoint.get('included_step_indices'), (5, 7, 1, 8, 9))
        self.assertEqual(proto.CortexStepCheckpoint.build(included_step_indices=[5, 7]).to_bytes().hex(), '1a020507')

    def test_file_edit_payload_distinguishes_write_kinds(self):
        """Identical native result text can describe different edits, so the Any and hunk fields must survive."""
        literal = bytes.fromhex(
            '0802 12052f64656d6f 1a1808031004 1a12 1a070a036f6c641002 1a070a036e65771001 220408011001'
        )
        edit = proto.FileEdit.build(
            kind=proto.FileEditKind.OVERWRITE, path='/demo',
            diff={'start_line': 3, 'end_line': 4, 'unified_diff': {'lines': [
                {'text': 'old', 'type': proto.UnifiedDiffLineType.DELETE},
                {'text': 'new', 'type': proto.UnifiedDiffLineType.INSERT},
            ]}},
            diff_stats={'additions': 1, 'deletions': 1},
        )
        self.assertEqual(edit.to_bytes(), literal)
        opaque_field = bytes.fromhex('a00607')
        with_unknown = proto.FileEdit.parse(literal + opaque_field)
        result = proto.GenericStepResult.build(result='Created file.', payload=proto.pack_file_edit(with_unknown))
        self.assertEqual([field.number for field in result.fields], [1, 6])

        step = proto.CortexStep.build(type=proto.CortexStepType.GENERIC, status=DONE, generic={'result': result})
        stored = proto.CortexStep.parse(step.to_bytes()).get('generic').get('result')
        payload = stored.get('payload')
        self.assertEqual(payload.get('type_url'), 'type.googleapis.com/exa.cortex.core.tools.FileEdit')
        decoded = proto.unpack_file_edit(payload)
        self.assertEqual(decoded.to_bytes(), literal + opaque_field)
        self.assertEqual(decoded.get('kind'), proto.FileEditKind.OVERWRITE)
        self.assertEqual(decoded.get('path'), '/demo')
        diff = decoded.get('diff')
        self.assertEqual((diff.get('start_line'), diff.get('end_line')), (3, 4))
        self.assertEqual([(line.get('text'), line.get('type')) for line in diff.get('unified_diff').get('lines')],
                         [('old', proto.UnifiedDiffLineType.DELETE), ('new', proto.UnifiedDiffLineType.INSERT)])
        self.assertEqual(decoded.get('diff_stats').get('additions'), 1)
        self.assertEqual(decoded.get('diff_stats').get('deletions'), 1)
        for kind, number in ((proto.FileEditKind.CREATE, 1), (proto.FileEditKind.EDIT, 3)):
            changed = decoded.replace(kind=kind)
            self.assertEqual(proto.unpack_file_edit(proto.pack_file_edit(changed)).get('kind'), number)
        self.assertIsNone(proto.unpack_file_edit(payload.replace(type_url='type.googleapis.com/example.FileEdit')))

    def test_short_error_only_round_trips_as_field_two(self):
        """Current error rows can omit both the user-facing and model-facing error fields."""
        literal = bytes.fromhex('0884012007fa0108120664656e696564')
        step = proto.CortexStep.parse(literal)
        row = db.StepRow.from_step(0, step)
        decoded = row.decode_error_details()
        self.assertEqual(decoded.get('short_error'), 'denied')
        self.assertIsNone(decoded.get('user_error_message'))
        self.assertIsNone(decoded.get('model_error_message'))
        self.assertEqual(decoded.to_bytes(), proto.CortexErrorDetails.build(short_error='denied').to_bytes())
        self.assertEqual(proto.CortexStep.build(type=proto.CortexStepType.GENERIC, status=proto.CortexStepStatus.ERROR,
                                                error=decoded).to_bytes(), literal)

    def test_decoding_step_rejects_corrupt_known_descendants(self):
        """A corrupt nested field must fail at the database decode boundary even when the caller never asks for it."""
        for field, literal in (
            (140, '80'),              # Generic payload with a truncated tag.
            (140, '12030a01ff'),      # Invalid UTF-8 in GenericStepResult.result.
            (30, '1a0180'),           # Checkpoint with a truncated packed integer.
            (6, '0880'),              # Untyped subtrajectory with broken wire framing.
        ):
            with self.subTest(field=field, literal=literal):
                payload = proto.encode_field(field, proto.WireType.LENGTH_DELIMITED, bytes.fromhex(literal))
                row = replace(user_step(), step_payload=payload)
                with self.assertRaises(db.Unreadable):
                    row.decode_payload()
        row = replace(user_step(), metadata=bytes.fromhex('220180'))
        with self.assertRaises(db.Unreadable):
            row.decode_metadata()

    def test_wire_work_is_bounded_across_fields_groups_and_packed_values(self):
        """Tiny and nested wire fields can otherwise exhaust memory before reaching the byte limit."""
        wire = proto.WireType
        tiny = b'\x08\x00'
        nested = proto.encode_field(140, wire.LENGTH_DELIMITED, proto.encode_field(2, wire.LENGTH_DELIMITED, tiny * 3))
        group = proto.encode_field(9, wire.START_GROUP, tiny * 3)
        with patch.object(proto, '_MAX_WIRE_ITEMS', 4):
            self.assertEqual(len(proto.decode_fields(tiny * 4)), 4)
            for parse, data in (
                (proto.decode_fields, tiny * 5),
                (proto.decode_fields, group),
                (proto.CortexStep.parse, nested),
                (proto.CortexStepCheckpoint.parse, bytes.fromhex('1a0400010203')),
            ):
                with self.subTest(parse=parse, data=data), self.assertRaisesRegex(proto.InvalidProto, 'limit'):
                    parse(data)

        deep = proto.GoogleValue.build(list_value={'values': [{'list_value': {'values': [{'bool_value': True}]}}]})
        with patch.object(proto, '_MAX_NESTING', 4):
            with self.assertRaisesRegex(proto.InvalidProto, 'nesting'):
                proto.GoogleValue.parse(deep.to_bytes())
            with self.assertRaisesRegex(proto.InvalidProto, 'nesting'):
                proto.decode_fields(b'\x0b' * 5 + b'\x0c' * 5)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.home = isolate(self)
        self.directory = self.home / 'conversations'
        self.directory.mkdir()
        self.path = self.directory / f'{NATIVE_ID}.db'
        self.wal = self.path.with_suffix('.db-wal')
        self.shm = self.path.with_suffix('.db-shm')

    def test_native_schema_and_payload_round_trip(self):
        """A self-consistent codec can still emit a database the native CLI won't open."""
        row = user_step(status=DONE)
        row = replace(
            row, error_details=proto.CortexErrorDetails.build(short_error='synthetic error').to_bytes(),
            permissions=proto.TrajectoryPermissions.build(permission_grants=[b'\x08\x01']).to_bytes(),
            task_details=proto.TaskDetails.build(id='task', title='Task').to_bytes(),
            render_info=proto.StepRenderInfo.build(title='Preview').to_bytes(),
        )
        gen = db.GenMetadata(0, b'\x12\x00', 123)
        executor = db.IndexedBlob(0, b'\x08\x03')
        data = db.write_database(
            TRAJECTORY, [row, user_step(3)], trajectory_metadata_blob=b'\x18\x01',
            gen_metadata=[gen], executor_metadata=[executor],
        )
        self.assertEqual(tuple(self.directory.iterdir()), ())
        with closing(sqlite3.connect(':memory:')) as native:
            native.deserialize(data)
            self.assertEqual(native.execute('PRAGMA user_version').fetchone(), (1,))
            self.assertEqual(native.execute('PRAGMA page_size').fetchone(), (32768,))
            self.assertEqual({name for name, in native.execute('SELECT name FROM sqlite_schema WHERE type="table"')}, {
                'trajectory_meta', 'steps', 'gen_metadata', 'executor_metadata', 'parent_references',
                'trajectory_metadata_blob', 'battle_mode_infos',
            })
            self.assertEqual([entry[1:6] for entry in native.execute('PRAGMA table_info(steps)')], [
                ('idx', 'INTEGER', 0, None, 1),
                ('step_type', 'INTEGER', 1, '0', 0),
                ('status', 'INTEGER', 1, '0', 0),
                ('has_subtrajectory', 'NUMERIC', 1, 'false', 0),
                ('metadata', 'BLOB', 0, None, 0),
                ('error_details', 'BLOB', 0, None, 0),
                ('permissions', 'BLOB', 0, None, 0),
                ('task_details', 'BLOB', 0, None, 0),
                ('render_info', 'BLOB', 0, None, 0),
                ('step_payload', 'BLOB', 0, None, 0),
                ('step_format', 'INTEGER', 1, '0', 0),
            ])
            self.assertEqual({item[1] for item in native.execute('PRAGMA index_list(steps)')},
                             {'idx_steps_step_type', 'idx_steps_status'})

        with db.open_bytes(data) as snapshot:
            self.assertEqual(snapshot.trajectory_meta(), TRAJECTORY)
            self.assertEqual(snapshot.stamp, db.SnapshotStamp(None, None, TRAJECTORY.trajectory_id, 2, 3))
            self.assertEqual(tuple(snapshot.steps(1, 1)), (user_step(3),))
            self.assertEqual(tuple(snapshot.steps(limit=0)), ())
            self.assertEqual(tuple(snapshot.gen_metadata()), (gen,))
            self.assertEqual(tuple(snapshot.executor_metadata()), (executor,))
            self.assertEqual(snapshot.trajectory_metadata_blob(), b'\x18\x01')
            decoded, = snapshot.steps(limit=1)
            self.assertEqual(decoded, row)
            self.assertEqual(decoded.decode_payload().get('user_input').get('user_response'), 'synthetic user input')
            self.assertEqual(decoded.decode_metadata().get('source'), proto.CortexStepSource.USER_EXPLICIT)
            self.assertEqual(decoded.decode_error_details().get('short_error'), 'synthetic error')
            self.assertEqual(decoded.decode_permissions().get('permission_grants'), (b'\x08\x01',))
            self.assertEqual(decoded.decode_task_details().get('id'), 'task')
            self.assertEqual(decoded.decode_render_info().get('title'), 'Preview')
        with db.open_bytes(db.write_database(TRAJECTORY, [])) as snapshot:
            self.assertEqual(snapshot.stamp, db.SnapshotStamp(None, None, TRAJECTORY.trajectory_id, 0, None))
            self.assertEqual(tuple(snapshot.gen_metadata()), ())
            self.assertEqual(tuple(snapshot.executor_metadata()), ())

    def test_selected_step_headers_skip_payloads_and_batch_indices(self):
        """Headers must stay readable without step bodies, even beyond a single SQL parameter batch."""
        kinds = proto.CortexStepType
        meta = proto.CortexStepMetadata.build(
            tool_call={'id': '', 'name': ''}, modified_tool_call={'id': 'call', 'name': 'read_file'},
            source=proto.CortexStepSource.MODEL, created_at={'seconds': 10, 'nanos': 500_000_000},
        ).to_bytes()
        first = db.StepRow(2, kinds.GENERIC, RUNNING, True, metadata=meta, task_details=b'', step_payload=b'body')
        rest = [db.StepRow(idx, kinds.USER_INPUT, DONE) for idx in range(3, 505)]
        indices = [1000, *reversed(range(2, 505)), 2]
        with db.open_bytes(db.write_database(TRAJECTORY, [first, *rest])) as snapshot:
            connection = snapshot._connection
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 500)

            def disallow_body(action, table, column, *_):
                return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and (table, column) == ('steps', 'step_payload')
                        else sqlite3.SQLITE_OK)

            connection.set_authorizer(disallow_body)
            headers = list(snapshot.step_headers(indices))
            self.assertEqual([header.idx for header in headers], list(range(2, 505)))
            head = headers[0]
            self.assertEqual(head, db.StepHeader(2, kinds.GENERIC, RUNNING, True, 'call', 'read_file',
                                                proto.CortexStepSource.MODEL, '1970-01-01T00:00:10.5Z', True,
                                                modified_call_id='call', modified_tool_name='read_file'))
            self.assertEqual(storage.moment(head.created_at), datetime.fromtimestamp(10.5, tz=timezone.utc))
            self.assertEqual(headers[1], db.StepHeader(3, kinds.USER_INPUT, DONE, False, None, None, None, None, False))
            self.assertEqual(list(snapshot.step_headers()), headers)
            self.assertEqual(list(snapshot.step_headers([])), [])

            connection.set_authorizer(None)
            rows = snapshot.steps_by_index(indices)
            self.assertEqual(list(rows.values()), [first, *rest])
            revisions = snapshot.step_revisions(indices)
            self.assertEqual(revisions, snapshot.revisions())
            self.assertEqual(revisions[2], db.step_revision(first))
            self.assertEqual(snapshot.steps_by_index([]), {})
            self.assertEqual(snapshot.step_revisions([]), {})

    def test_generic_summary_reads_native_identity_and_error_precedence(self):
        """The compact tool view needs the stored result and model-facing error even on unfinished steps."""
        payload = proto.CortexStep.build(
            type=proto.CortexStepType.GENERIC, status=DONE,
            metadata={'tool_call': {'id': 'original', 'name': ''},
                      'modified_tool_call': {'id': 'modified', 'name': 'run_command'}},
            error={'short_error': 'short', 'user_error_message': 'user', 'model_error_message': 'model'},
            generic={'result': {'result': 'partial', 'full_output_uri': 'file:///result.txt',
                                'tool_result_step': {'call_id': 'result-id'}}},
        )
        row = replace(db.StepRow.from_step(4, payload), status=RUNNING)
        expected = db.GenericStepSummary('run_command', 'original', RUNNING, 'partial', 'short', 'file:///result.txt')
        self.assertEqual(db.generic_step_summary(row), expected)
        self.assertEqual(replace(row, metadata=None, error_details=None).decode_generic_summary(), expected)
        for fields, error in (({'user_error_message': 'user', 'model_error_message': 'model'}, 'user'),
                              ({'model_error_message': 'model'}, 'model'), ({}, None)):
            with self.subTest(error=error):
                details = proto.CortexErrorDetails.build(**fields).to_bytes()
                summary = replace(row, error_details=details).decode_generic_summary()
                self.assertEqual(summary, replace(expected, error_text=error))
        self.assertIsNone(user_step().decode_generic_summary())

    def test_names_match_the_jsonl_step_enums(self):
        """Legacy enum values must preserve the same names as the JSONL transcript rows."""
        self.assertEqual({number: db.STEP_TYPE_NAMES[number] for number in (14, 15, 23, 79, 101, 126, 132)}, {
            14: 'USER_INPUT', 15: 'PLANNER_RESPONSE', 23: 'CHECKPOINT', 79: 'BROWSER_CLICK_ELEMENT',
            101: 'SYSTEM_MESSAGE', 126: 'EDIT_NOTEBOOK', 132: 'GENERIC',
        })
        self.assertEqual((db.STEP_STATUS_NAMES[6], db.STEP_STATUS_NAMES[9], db.STEP_STATUS_NAMES[12]),
                         ('CANCELED', 'WAITING', 'INTERRUPTED'))
        self.assertEqual((db.STEP_SOURCE_NAMES[2], db.STEP_SOURCE_NAMES[4], db.STEP_SOURCE_NAMES[6]),
                         ('MODEL', 'USER_EXPLICIT', 'SYSTEM_SDK'))

    def _writer(self, path):
        path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        writer = self.enterContext(closing(sqlite3.connect(path)))
        self.assertEqual(writer.execute('PRAGMA journal_mode = WAL').fetchone()[0], 'wal')
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        return writer

    def _files(self):
        entries = {}
        for path in (self.directory, *self.directory.iterdir()):
            info = path.stat()
            entries[path.name] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                                  path.read_bytes() if path.is_file() else None)
        return entries

    def test_live_wal_updates_and_uncommitted_tail_are_read_without_side_effects(self):
        """Opening a live WAL directly in SQLite can create -shm or checkpoint the native DB."""
        source = self.home / 'writer.db'
        writer = self._writer(source)
        source_wal = source.with_suffix('.db-wal')
        writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
        writer.commit()
        self.assertTrue(source.with_suffix('.db-shm').exists())
        self.path.write_bytes(source.read_bytes())
        self.wal.write_bytes(source_wal.read_bytes())

        with db.open_bytes(self.path.read_bytes()) as without_wal:
            before = without_wal.revisions()
        with db.open_database(self.home, NATIVE_ID.upper()) as snapshot:
            after = snapshot.revisions()
            stamp = snapshot.stamp
            self.assertEqual(stamp, db.SnapshotStamp(db._signature(self.path.stat()), db._signature(self.wal.stat()),
                                                     TRAJECTORY.trajectory_id, 1, 0))
            self.assertEqual(next(snapshot.steps()).status, DONE)
        transition, = db.step_changes(before, after)
        self.assertTrue(transition.status_changed)
        self.assertFalse(transition.body_changed)
        self.assertEqual((transition.before.status, transition.after.status), (RUNNING, DONE))

        # Spill a real uncommitted transaction, then add a partial final frame to
        # emulate reading after SQLite has written only part of the next page.
        writer.execute('PRAGMA cache_size = 2')
        writer.execute('BEGIN')
        writer.executemany('INSERT INTO steps (idx, step_payload) VALUES (?, ?)',
                           ((idx, bytes(65536)) for idx in range(1, 12)))
        uncommitted = source_wal.read_bytes()
        self.assertGreater(len(uncommitted), self.wal.stat().st_size)
        capture = self.wal.read_bytes()
        frame_size = 24 + 32768
        self.assertEqual((len(uncommitted) - 32) % frame_size, 0)
        for start in range(len(capture), len(uncommitted), frame_size):
            self.assertEqual(struct.unpack_from('>I', uncommitted, start + 4)[0], 0)
        self.wal.write_bytes(uncommitted + uncommitted[-frame_size:-frame_size + 27])
        self.directory.chmod(0o555)
        self.addCleanup(self.directory.chmod, 0o755)
        state = self._files()
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual(snapshot.revisions(), after)
            self.assertEqual(snapshot.stamp.db_signature, stamp.db_signature)
            self.assertNotEqual(snapshot.stamp.wal_signature, stamp.wal_signature)
            self.assertEqual(snapshot.stamp.step_count, stamp.step_count)
            self.assertEqual(next(snapshot.steps()).status, DONE)
        self.assertFalse(self.shm.exists())
        self.assertEqual(self._files(), state)

    def test_rollback_spill_leaves_stale_frames_in_the_current_wal_generation(self):
        """After rollback SQLite can reuse the WAL prefix and leave obsolete uncommitted checksums in its tail."""
        writer = self._writer(self.path)
        writer.execute('PRAGMA cache_size = 4')
        writer.execute('INSERT INTO steps (idx) VALUES (1)')
        writer.commit()
        prior_size = self.wal.stat().st_size

        writer.execute('BEGIN')
        writer.executemany('INSERT INTO steps (idx, step_payload) VALUES (?, ?)',
                           ((idx, bytes(32_000)) for idx in range(3, 23)))
        spilled_size = self.wal.stat().st_size
        self.assertGreater(spilled_size, prior_size)
        writer.rollback()
        writer.execute('INSERT INTO steps (idx) VALUES (2)')
        writer.commit()

        wal = self.wal.read_bytes()
        self.assertEqual(len(wal), spilled_size)
        salts = struct.unpack_from('>2I', wal, 16)
        headers = [struct.unpack_from('>3I', wal, pos + 4) for pos in range(32, len(wal), 24 + 32768)]
        last_commit = max(idx for idx, (commit_size, *_) in enumerate(headers) if commit_size)
        self.assertLess(last_commit, len(headers) - 1)
        self.assertEqual(set(headers[last_commit + 1:]), {(0, *salts)})
        expected = [idx for idx, in writer.execute('SELECT idx FROM steps ORDER BY idx')]
        self.assertEqual(expected, [0, 1, 2])
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual([row.idx for row in snapshot.steps()], expected)

    def test_truncated_commit_header_fails_closed_and_retries_a_finishing_write(self):
        """A stable partial commit cannot be dropped to expose the older database snapshot."""
        source = self.home / 'writer.db'
        writer = self._writer(source)
        writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
        writer.commit()
        self.path.write_bytes(source.read_bytes())
        complete = source.with_suffix('.db-wal').read_bytes()
        frame_start = len(complete) - 24 - 32768
        commit_size, *salts = struct.unpack_from('>3I', complete, frame_start + 4)
        self.assertGreater(commit_size, 0)
        self.assertEqual(salts, list(struct.unpack_from('>2I', complete, 16)))
        self.wal.write_bytes(complete[:frame_start + 24])

        overlay = db._overlay_wal
        with patch.object(db, '_overlay_wal', wraps=overlay) as read:
            with self.assertRaisesRegex(db.Unreadable, 'Truncated.*commit'), db.open_database(self.home, NATIVE_ID):
                pass
            self.assertEqual(read.call_count, db._SNAPSHOT_ATTEMPTS)

        def finish_after_read(data, wal, page_size, *, reader=None):
            if len(wal) < len(complete):
                self.wal.write_bytes(complete)
            return overlay(data, wal, page_size, reader=reader)

        with patch.object(db, '_overlay_wal', side_effect=finish_after_read) as read:
            with db.open_database(self.home, NATIVE_ID) as snapshot:
                self.assertEqual(next(snapshot.steps()).status, DONE)
            self.assertEqual(read.call_count, 2)

    def test_live_source_directory_and_restarted_wal_remain_unchanged(self):
        """Repeated RESTART checkpoints can leave frames from several older WAL generations."""
        writer = self._writer(self.path)
        for idx in range(1, 5):
            writer.execute('INSERT INTO steps (idx, step_payload) VALUES (?, ?)', (idx, bytes(65536)))
            writer.commit()
        prior_wal = self.wal.read_bytes()
        self.assertEqual(writer.execute('PRAGMA wal_checkpoint(RESTART)').fetchone()[0], 0)
        writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
        writer.commit()
        new_wal = self.wal.read_bytes()
        self.assertNotEqual(prior_wal[16:24], new_wal[16:24])
        self.assertEqual(len(prior_wal), len(new_wal))
        self.assertEqual(writer.execute('PRAGMA wal_checkpoint(RESTART)').fetchone()[0], 0)
        writer.execute('INSERT INTO steps (idx, step_payload) VALUES (5, ?)', (bytes(65536),))
        writer.commit()
        newest_wal = self.wal.read_bytes()
        stale_salts = next(newest_wal[start + 8:start + 16]
                           for start in range(32, len(newest_wal), 24 + 32768)
                           if newest_wal[start + 8:start + 16] != newest_wal[16:24])
        self.assertEqual(stale_salts, prior_wal[16:24])
        self.assertTrue(self.shm.exists())
        state = self._files()
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual([row.idx for row in snapshot.steps()], [0, 1, 2, 3, 4, 5])
            self.assertEqual(next(snapshot.steps()).status, DONE)
        self.assertEqual(self._files(), state)

    def test_checkpointed_wal_with_truncation_and_rewrites(self):
        """An early WAL commit can name pages that a later checkpoint already removed."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step(), user_step(10)]))
        with closing(sqlite3.connect(self.path)) as seed:
            seed.execute('UPDATE steps SET step_payload = ? WHERE idx = 10', (bytes(256_000),))
            seed.commit()
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            before = snapshot.revisions()
        writer = self.enterContext(closing(sqlite3.connect(self.path)))
        writer.execute('PRAGMA journal_mode = WAL')
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        writer.execute('UPDATE steps SET metadata = ? WHERE idx = 0', (b'\x18\x06',))
        writer.commit()
        writer.execute('DELETE FROM steps WHERE idx = 10')
        writer.commit()
        writer.execute('VACUUM')
        writer.execute('PRAGMA wal_checkpoint(PASSIVE)')
        self.assertGreater(self.wal.stat().st_size, 32)
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            after = snapshot.revisions()
        rewrite, removal = db.step_changes(before, after)
        self.assertEqual((rewrite.idx, removal.idx), (0, 10))
        self.assertFalse(rewrite.status_changed)
        self.assertTrue(rewrite.body_changed)
        self.assertIsNone(removal.after)

    def test_wal_header_and_complete_frame_corruption_fail_closed(self):
        """A bad full frame must not silently turn a committed transcript into an older snapshot."""
        writer = self._writer(self.path)
        writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
        writer.commit()
        good = self.wal.read_bytes()
        base = self.path.read_bytes()
        first_commit = next(pos for pos in range(32, len(good), 24 + 32768)
                            if struct.unpack_from('>I', good, pos + 4)[0])
        self.assertGreater(first_commit, 32)
        self.wal.write_bytes(b'')
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual(next(snapshot.steps()).status, RUNNING)
        for offset in (0, 4, 8, 16, 24, 32 + 8, 32 + 16, 32 + 24, first_commit + 16):
            with self.subTest(offset=offset):
                corrupt = bytearray(good)
                corrupt[offset] ^= 0x80
                with self.assertRaises(db.Unreadable):
                    with db._open_image(base, bytes(corrupt)):
                        self.fail('invalid WAL was accepted')
        with self.assertRaises(db.Unreadable):
            with db._open_image(base, good[:31]):
                self.fail('incomplete WAL header was accepted')

    def test_big_endian_wal_checksums(self):
        """A big-endian WAL can hold all of the schema before the first checkpoint."""
        writer = self.enterContext(closing(sqlite3.connect(self.path)))
        writer.execute('PRAGMA page_size = 4096')
        writer.execute('PRAGMA journal_mode = WAL')
        writer.execute('PRAGMA wal_autocheckpoint = 0')
        with closing(sqlite3.connect(':memory:')) as seed:
            seed.deserialize(db.write_database(TRAJECTORY, [user_step(status=DONE)]))
            writer.executescript('\n'.join(seed.iterdump()))
        writer.execute('PRAGMA user_version = 1')
        base = self.path.read_bytes()
        self.assertEqual(int.from_bytes(base[60:64], 'big'), 0)
        wal = bytearray(self.wal.read_bytes())
        wal[0:4] = bytes.fromhex('377f0683')

        def checksum(data, first=0, second=0):
            words = [int.from_bytes(data[pos:pos + 4], 'big') for pos in range(0, len(data), 4)]
            for pos in range(0, len(words), 2):
                first = (first + words[pos] + second) % (2 ** 32)
                second = (second + words[pos + 1] + first) % (2 ** 32)
            return first, second

        state = checksum(wal[:24])
        struct.pack_into('>II', wal, 24, *state)
        for start in range(32, len(wal), 24 + 4096):
            state = checksum(wal[start:start + 8], *state)
            state = checksum(wal[start + 24:start + 24 + 4096], *state)
            struct.pack_into('>II', wal, start + 16, *state)
        with db._open_image(base, bytes(wal)) as snapshot:
            self.assertEqual(next(snapshot.steps()).status, DONE)

    def test_links_special_files_and_clean_absence(self):
        """Home aliases open normally, while conversation paths reject symlinks and special files."""
        with db.open_database(self.home, NATIVE_ID) as missing:
            self.assertIsNone(missing)
        target = self.home / 'other.db'
        target.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        self.path.symlink_to(target)
        with self.assertRaises(db.Unreadable), db.open_database(self.home, NATIVE_ID):
            pass
        self.path.unlink()
        self.path.write_bytes(target.read_bytes())
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual(next(snapshot.steps()), user_step())
        ancestor = self.home / 'ancestor-link'
        ancestor.symlink_to(self.home.parent, target_is_directory=True)
        home_link = self.home / 'home-link'
        home_link.symlink_to(self.home, target_is_directory=True)
        for home in (ancestor / self.home.name, home_link):
            with self.subTest(home=home.name), db.open_database(home, NATIVE_ID) as snapshot:
                self.assertEqual(next(snapshot.steps()), user_step())
        self.wal.symlink_to(target)
        with self.assertRaises(db.Unreadable), db.open_database(self.home, NATIVE_ID):
            pass
        self.wal.unlink()
        os.mkfifo(self.wal)
        with self.assertRaises(db.Unreadable), db.open_database(self.home, NATIVE_ID):
            pass
        moved = self.directory.with_name('other')
        self.directory.rename(moved)
        self.directory.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(db.Unreadable), db.open_database(self.home, NATIVE_ID):
            pass

    def test_bad_database_version_schema_and_format(self):
        """An incompatible trajectory may otherwise appear to be an empty or valid partial history."""
        data = db.write_database(TRAJECTORY, [user_step()])
        for sql in (
            'PRAGMA user_version = 0', 'PRAGMA user_version = 2', 'DROP TABLE battle_mode_infos',
            'CREATE TABLE surprise (x)', 'CREATE VIEW surprise AS SELECT * FROM steps',
            'ALTER TABLE steps DROP COLUMN render_info',
            'ALTER TABLE steps RENAME COLUMN step_payload TO content',
            'INSERT INTO steps (idx, step_format) VALUES (12, 99)',
        ):
            with self.subTest(sql=sql), closing(sqlite3.connect(':memory:')) as bad:
                bad.deserialize(data)
                bad.execute(sql)
                bad.commit()
                with self.assertRaises(db.Unreadable), db.open_bytes(bad.serialize()):
                    pass
        for table, original, changed in (
            ('steps', 'status INTEGER NOT NULL', 'status INTEGER'),
            ('steps', 'step_format INTEGER NOT NULL DEFAULT 0', 'step_format INTEGER NOT NULL DEFAULT 1'),
            ('steps', 'has_subtrajectory NUMERIC', 'has_subtrajectory BOOLEAN'),
            ('steps', 'step_format INTEGER NOT NULL DEFAULT 0)', 'step_format INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID'),
            ('gen_metadata', 'DEFAULT 0)', 'DEFAULT 0) STRICT'),
        ):
            with self.subTest(declaration=changed), closing(sqlite3.connect(':memory:')) as bad:
                bad.deserialize(data)
                sql, = bad.execute('SELECT sql FROM sqlite_schema WHERE name = ?', (table,)).fetchone()
                self.assertIn(original, sql)
                bad.execute(f'DROP TABLE {table}')
                bad.execute(sql.replace(original, changed))
                with self.assertRaises(db.Unreadable), db.open_bytes(bad.serialize()):
                    pass
        for corrupt in (b'not a database', data[:100], data[:21] + b'\0' + data[22:],
                        data[:32768] + bytes(len(data) - 32768)):
            with self.subTest(size=len(corrupt)), self.assertRaises(db.Unreadable), db.open_bytes(corrupt):
                pass

    def test_snapshot_size_limits_only_apply_to_in_memory_images(self):
        """Large unused metadata must remain readable when no committed WAL needs replay."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        with patch.object(db, 'MAX_DATABASE_BYTES', self.path.stat().st_size - 1):
            for present in (False, True):
                with self.subTest(empty_wal=present):
                    if present:
                        self.wal.touch()
                    before_read = self._files()
                    with db.open_database(self.home, NATIVE_ID) as snapshot:
                        self.assertEqual(next(snapshot.steps()).status, RUNNING)
                    self.assertEqual(self._files(), before_read)
            writer = self.enterContext(closing(sqlite3.connect(self.path)))
            writer.execute('PRAGMA journal_mode = WAL')
            writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
            writer.commit()
            with self.assertRaisesRegex(db.Unreadable, 'size limit'), db.open_database(self.home, NATIVE_ID):
                pass
        with patch.object(db, 'MAX_WAL_BYTES', self.wal.stat().st_size - 1):
            with self.assertRaisesRegex(db.Unreadable, 'size limit'), db.open_database(self.home, NATIVE_ID):
                pass

    def test_closed_snapshot_rejects_a_wal_started_during_the_read(self):
        """An immutable view must fail closed when the source is reopened for WAL writes."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        writer = self.enterContext(closing(sqlite3.connect(self.path)))
        with self.assertRaisesRegex(db.Unreadable, 'changed while reading'):
            with db.open_database(self.home, NATIVE_ID) as snapshot:
                self.assertEqual(next(snapshot.steps()).status, RUNNING)
                writer.execute('PRAGMA journal_mode = WAL')
                writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
                writer.commit()
        with db.open_database(self.home, NATIVE_ID) as snapshot:
            self.assertEqual(next(snapshot.steps()).status, DONE)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux streams closed databases to a temporary snapshot')
    def test_closed_snapshot_does_not_write_to_tmpdir_inside_home(self):
        """The temp root may point inside the source tree, even before tempfile caches a choice."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        scratch = self.home / 'tmp'
        scratch.mkdir()
        before = scratch.stat()
        with patch.dict(os.environ, {'TMPDIR': str(scratch)}), patch.object(tempfile, 'tempdir', None):
            with db.open_database(self.home, NATIVE_ID) as snapshot:
                self.assertEqual(next(snapshot.steps()).status, RUNNING)
                self.assertEqual(list(scratch.iterdir()), [])
        after = scratch.stat()
        self.assertEqual((after.st_mtime_ns, after.st_ctime_ns), (before.st_mtime_ns, before.st_ctime_ns))

    def test_closed_snapshot_fails_before_creating_a_file_inside_home(self):
        """When every scratch candidate is inside the source, the reader must fail before creating a directory."""
        scratch = self.home / 'tmp'
        scratch.mkdir()
        home = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, home)
        with patch.object(db, '_SNAPSHOT_TEMP_ROOTS', (scratch,)), patch.object(db, 'TemporaryDirectory') as create:
            with self.assertRaisesRegex(db.Unreadable, 'outside the Antigravity home'), db._snapshot_directory(home):
                pass
            create.assert_not_called()

    def test_snapshot_retries_a_changed_file_and_gives_up_consistently(self):
        """A racing mutation must trigger a retry and can never produce an unbounded read loop."""
        writer = self._writer(self.path)
        writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (DONE,))
        writer.commit()
        db_inode = self.path.stat().st_ino
        read = db._read_file

        def mutate(fd, info, limit, *, reader=None):
            data = read(fd, info, limit, reader=reader)
            if info.st_ino == db_inode and (repeat or not mutated):
                os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
                mutated.append(info.st_mtime_ns)
            return data

        for repeat in (False, True):
            mutated = []
            with self.subTest(repeat=repeat), patch.object(db, '_read_file', side_effect=mutate):
                if repeat:
                    with self.assertRaises(db.Unreadable), db.open_database(self.home, NATIVE_ID):
                        pass
                    self.assertEqual(len(mutated), db._SNAPSHOT_ATTEMPTS)
                else:
                    with db.open_database(self.home, NATIVE_ID) as snapshot:
                        self.assertEqual(next(snapshot.steps()).status, DONE)
                    self.assertEqual(len(mutated), 1)

    def test_reader_cancels_between_file_chunks_and_wal_frames(self):
        """A cancelled snapshot must stop before reading or validating the rest of a large WAL."""
        writer = self._writer(self.path)
        for status in (DONE, RUNNING):
            writer.execute('UPDATE steps SET status = ? WHERE idx = 0', (status,))
            writer.commit()
        with self.wal.open('rb') as handle, patch.object(db, '_READ_CHUNK_BYTES', 64):
            with self.assertRaises(ReadAborted):
                db._read_file(handle.fileno(), self.wal.stat(), db.MAX_WAL_BYTES, reader=CancelAfter(2))
            self.assertEqual(handle.tell(), 64)
        base, wal = self.path.read_bytes(), self.wal.read_bytes()
        self.assertGreater(len(wal), 32 + 24 + 32768)
        with self.assertRaises(ReadAborted):
            db._overlay_wal(base, wal, 32768, reader=CancelAfter(1))

    def test_reader_cancels_retry_and_step_iteration(self):
        """Cancellation must escape retries and every step-query entry point without returning a partial result."""
        data = db.write_database(TRAJECTORY, [user_step(), user_step(1)])
        self.path.write_bytes(data)
        with patch.object(db, '_read_snapshot', side_effect=db._ChangedSnapshot('retry')) as read:
            with patch.object(db.time, 'sleep') as wait:
                with self.assertRaises(ReadAborted), db.open_database(self.home, NATIVE_ID, reader=CancelAfter(3)):
                    self.fail('the read should cancel before retrying')
                wait.assert_called_once_with(db._WAL_RETRY_DELAY)
            self.assertEqual(read.call_count, 1)

        with db.open_bytes(data) as snapshot:
            rows = snapshot.steps(reader=CancelAfter(2))
            self.assertEqual(next(rows).idx, 0)
            with self.assertRaises(ReadAborted):
                next(rows)
            for query in (snapshot.step_headers, snapshot.steps_by_index, snapshot.step_revisions):
                with self.subTest(query=query.__name__), self.assertRaises(ReadAborted):
                    list(query([0, 1], reader=CancelAfter(2)))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux streams closed databases to a temporary snapshot')
    def test_reader_cancels_linux_closed_snapshot_copy(self):
        """Cancellation should stop the private Linux copy before SQLite opens it."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        with patch.object(db, '_READ_CHUNK_BYTES', 64), patch.object(db.os, 'pread', wraps=os.pread) as pread:
            with self.assertRaises(ReadAborted), db.open_database(self.home, NATIVE_ID, reader=CancelAfter(4)):
                self.fail('the reader should cancel during the copy')
            self.assertEqual([call.args[1:] for call in pread.call_args_list], [(100, 0), (64, 0)])

    def test_immutable_open_retries_sqlite_cantopen_on_same_descriptor(self):
        """Concurrent macOS /dev/fd/N opens can raise SQLITE_CANTOPEN and must retry on the same descriptor."""
        self.path.write_bytes(db.write_database(TRAJECTORY, [user_step()]))
        before_read = self._files()
        real_connect = sqlite3.connect

        def cantopen():
            err = sqlite3.OperationalError('unable to open database file')
            err.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
            return err

        uris = []

        def flaky(target, *args, **kwargs):
            uris.append(target)
            if len(uris) <= 2:
                raise cantopen()
            return real_connect(target, *args, **kwargs)

        with patch.object(db.sqlite3, 'connect', side_effect=flaky):
            with db.open_database(self.home, NATIVE_ID) as snapshot:
                self.assertEqual(next(snapshot.steps()).status, RUNNING)
        self.assertEqual(len(uris), 3)
        self.assertEqual(len(set(uris)), 1)
        self.assertEqual(self._files(), before_read)

        corrupt = sqlite3.DatabaseError('file is not a database')
        corrupt.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        with patch.object(db.sqlite3, 'connect', side_effect=corrupt) as mocked:
            with self.assertRaisesRegex(db.Unreadable, 'Invalid Antigravity SQLite database'), db.open_database(self.home, NATIVE_ID):
                pass
            self.assertEqual(mocked.call_count, 1)

        with patch.object(db.sqlite3, 'connect', side_effect=lambda *a, **k: (_ for _ in ()).throw(cantopen())) as mocked:
            with patch.object(db.time, 'sleep'):
                with self.assertRaisesRegex(db.Unreadable, 'Invalid Antigravity SQLite database'), db.open_database(self.home, NATIVE_ID):
                    pass
                self.assertEqual(mocked.call_count, db._IMMUTABLE_OPEN_RETRIES + 1)

        with patch.object(db.sqlite3, 'connect', side_effect=lambda *a, **k: (_ for _ in ()).throw(cantopen())) as mocked:
            with self.assertRaises(ReadAborted), db.open_database(self.home, NATIVE_ID, reader=CancelAfter(6)):
                pass
            self.assertGreaterEqual(mocked.call_count, 1)
            self.assertLess(mocked.call_count, db._IMMUTABLE_OPEN_RETRIES + 1)

    def test_database_positions_ignore_status_and_payload_changes(self):
        """DB positions chain trajectory, step index, type and creation time so clearing or completion never moves cursors."""
        kinds = proto.CortexStepType
        before = db.database_positions('traj-1', (
            (0, kinds.USER_INPUT, '2026-12-13T10:00:00Z'),
            (1, kinds.PLANNER_RESPONSE, '2026-12-13T10:00:01Z'),
        ))
        same = db.database_positions('traj-1', (
            (0, kinds.USER_INPUT, '2026-12-13T10:00:00Z'),
            (1, kinds.PLANNER_RESPONSE, '2026-12-13T10:00:01Z'),
        ))
        self.assertEqual(before, same)
        self.assertNotEqual(
            before,
            db.database_positions('traj-2', ((0, kinds.USER_INPUT, '2026-12-13T10:00:00Z'), (1, kinds.PLANNER_RESPONSE, '2026-12-13T10:00:01Z'))),
        )
        self.assertNotEqual(
            before,
            db.database_positions('traj-1', ((0, kinds.USER_INPUT, '2026-12-13T10:00:00Z'), (1, kinds.PLANNER_RESPONSE, '2026-12-13T10:00:02Z'))),
        )
        self.assertEqual(
            db.database_positions('traj-1', ((0, kinds.USER_INPUT, '2026-12-13T10:00:00Z'), (1, kinds.PLANNER_RESPONSE, '2026-12-13T10:00:01Z')), through=0),
            {0: before[0]},
        )
