"""The texts Claude writes for `Read`, `Write`, `Edit` and `NotebookEdit`, both ways.

The errors of these tools are ordinary failures (`results.Failure`): each is a sentence of its own, kept as it is.

`render_*` also build the row's `toolUseResult`, from which alone Claude's screen draws a result. Fields of a record marked
"structured" come from there too: the text the model gets doesn't have them.
"""
from dataclasses import dataclass, replace
import posixpath
import re

from ..... import normalized_transcript as nt
from .. import media
from ..results import Native, Raw, parse_size, render_size
from ..wording import Wording, first

# --- Read ---

REMINDER = Wording('<system-reminder>{text}</system-reminder>')
EMPTY_FILE = 'Warning: the file exists but the contents are empty.'
PAST_END = Wording('Warning: the file exists but is shorter than the provided offset ({start_line:int}). The file has '
                   '{total_lines:int} lines.')
MEMORY_AGE = Wording('This memory is {days:int} days old. Memories are point-in-time observations, not live state — '
                     'claims about code behavior or file:line citations may be outdated. Verify against current code '
                     'before asserting as fact.')
# A page that Claude cut at its token limit. The result is only the page: this text is in an attachment row of its own,
# `read_truncation_notice`, as `banner`. Up to 2.1.196 it stood before the page, in the result.
_PAGE = ('showing lines {first:int}-{last:int} of {total_lines:int} total ({tokens:int} tokens, cap {cap:int}). Call Read with '
         'offset={offset:int} limit={limit:int} for the next page, or Grep to find a specific section.')
_NOT_ALL = ' Do NOT answer from this page alone if the answer may be further in the file.]'
PARTIAL = Wording('[Truncated: PARTIAL view — {path:line}: ' + _PAGE + '{?allow_large} To read it anyway, up to what still fits '
                  'in your context, call Read again with allow_large: true — only if you genuinely need all of it or the user '
                  'asked for the whole file.{/allow_large}' + _NOT_ALL,
                  older={'2.1.196': '[Truncated: PARTIAL view — ' + _PAGE + _NOT_ALL})
# What Claude puts after the last line of some files.
_KEPT = (' Edit and Write will refuse it: to change it, use a shell command that keeps its encoding and other bytes, or ask the '
         'user whether to convert it to UTF-8 or repair it.]')
_KEPT_346 = (' Edit and Write will refuse it: change it with a shell command that keeps its encoding, or ask the user whether to '
             'convert it to UTF-8.]')
_IMAGE = '{?if_image} If it is an image: {if_image:line}{/if_image}'
NOTES = {
    'not text': Wording('\n\n[This file {why:line}.' + _KEPT + _IMAGE,
                        older={'2.1.346': '\n\n[This file {why:line}.' + _KEPT_346 + _IMAGE}),
    'odd length': Wording('\n\n[This file {why:line}. Its last byte is not shown above. Edit will refuse it until its length is '
                          'fixed; Write can replace it.]' + _IMAGE),
    # Claude 2.1.123 put this after every file.
    'malware': Wording('\n\n<system-reminder>\nWhenever you read a file, you should consider whether it would be considered '
                       'malware. You CAN and SHOULD provide analysis of malware, what it is doing. But you MUST refuse to '
                       'improve or augment the code. You can still analyze existing code, write reports, or answer questions '
                       'about the code behavior.\n</system-reminder>\n'),
}
UNCHANGED = {
    'current': Wording('File unchanged since last read. The content from the earlier Read tool_result in this '
                       'conversation is still current — refer to that instead of re-reading.'),
    'wasted': Wording('Wasted call — file unchanged since your last Read. Refer to that earlier tool_result instead.'),
}
PDF_READ = Wording('PDF file read: {path:line} ({size:line})')
PDF_PAGES = Wording('PDF pages extracted: {count:int} page(s) from {path:line} ({size:line}){?total_pages}. This PDF has '
                    '{total_pages:int} pages. These are pages 1-{count:int}. Use the pages parameter to read other pages '
                    '(e.g., pages: "{next:line}").{/total_pages}')
_LINE = re.compile(r'(\d+)([\t:])')
_CELL = re.compile(r'<cell id="')


@dataclass(frozen=True)
class ReadResult:
    """What `Read` answered.

    For a text file, `content` is the file's text without the line numbers Claude puts before each line, and
    `separator` is what stands between the two. For media and notebooks, `parts` holds the result's blocks as stored."""
    kind: str  # text, empty, past_end, unchanged, media, pdf, pdf_pages, notebook
    content: str = ''
    start_line: int | None = None
    total_lines: int | None = None  # structured, for text
    truncated: bool = False  # structured: Claude cut the page at its token limit
    separator: str = '\t'
    partial: dict | None = None  # PARTIAL's fields, where the result itself says that the page was cut
    memory_days: int | None = None  # the file is a memory, last changed this many days ago
    note: tuple | None = None  # a NOTES name and its fields
    unchanged: str | None = None  # an UNCHANGED name
    path: str | None = None  # pdf and pdf_pages
    size: str | None = None
    page_count: int | None = None
    total_pages: int | None = None
    next_pages: str | None = None
    parts: tuple = ()
    apart: bool = False  # `parts` stand in a hidden row after the result, as Claude stored a PDF up to 2.1.233

    @property
    def end_line(self):
        return None if self.start_line is None or self.kind != 'text' else self.start_line + self.content.count('\n')


def parse_read(call_input, native):
    if native.is_error:
        return None
    result = _parse_text(native.content) if isinstance(native.content, str) else _parse_blocks(native.content)
    if result is None or render_read(call_input, result).content != native.content:
        return None
    if result.kind == 'text':
        file = _dict(_structured(native).get('file'))
        result = replace(result, total_lines=file.get('totalLines'), truncated=file.get('truncatedByTokenCap') is True)
    return result


def _dict(value):
    return value if isinstance(value, dict) else {}


def _structured(native):
    return _dict(native.structured)


def _is_path(path, call_input, native):
    """Whether `path`, read from a result, is the file that the call or Claude's record names. If not, it has swallowed a
    note in words that Claude didn't use before."""
    return path in (call_input.get('file_path'), _structured(native).get('filePath'))


def _parse_text(text):
    if found := first(UNCHANGED, text):
        return ReadResult('unchanged', unchanged=found[0])
    if text.startswith('PDF '):
        return _parse_pdf(text, ())
    notes = {}
    while text.startswith('<system-reminder>'):
        reminder, end, rest = text.partition('</system-reminder>')
        if (fields := REMINDER.parse(reminder + end)) is None:
            return None
        if fields['text'] == EMPTY_FILE:
            return None if rest else ReadResult('empty', **notes)
        if past_end := PAST_END.parse(fields['text']):
            return None if rest else ReadResult('past_end', **past_end, **notes)
        if age := MEMORY_AGE.parse(fields['text']):
            notes['memory_days'], text = age['days'], rest.removeprefix('\n')
        elif partial := PARTIAL.parse(fields['text']):
            notes['partial'], text = partial, rest.removeprefix('\n\n')
        else:
            return None
    lines = text.split('\n')
    if (start := _LINE.match(text)) is None:
        return None
    number, separator, count = int(start[1]), start[2], 0
    for line in lines:
        mark = f'{number + count}{separator}'
        if not line.startswith(mark):
            break
        lines[count] = line[len(mark):]
        count += 1
    # Lines that are neither the page's nor a known note's are lost here, so the caller finds that the text doesn't rebuild.
    note = first(NOTES, ''.join('\n' + line for line in lines[count:]))
    return ReadResult('text', '\n'.join(lines[:count]), number, separator=separator, note=note, **notes)


_WHOLE = re.compile(r'[/~\\]|[A-Za-z]:|[a-z][a-z0-9+.-]+://')


def whole(path, ctx):
    """The path of a file as Claude's tools take it. Codex names files from the folder that the agent is in, which its
    transcript records. Where it doesn't, the path stays as it is."""
    if ctx.harness == 'claude' or not ctx.folder or _WHOLE.match(path):
        return path
    return posixpath.normpath(posixpath.join(ctx.folder, path))


def lose_text(tool, parts, ctx):
    """Records a text that another harness gave beside a change that worked, which Claude words itself."""
    if parts:
        ctx.lost(f'{tool}: the text of its result is left out')


def in_order(block):
    """A block, or the source of one, with its fields in one order. Claude stores them in several, which mean the same."""
    return {name: in_order(block[name]) if isinstance(block[name], dict) else block[name]
            for name in sorted(block, key=lambda name: (name == 'data', name != 'type'))}


def _parse_blocks(blocks):
    blocks = [in_order(block) for block in blocks]
    kinds = [block.get('type') for block in blocks]
    if not blocks or not set(kinds) <= {'text', 'image', 'document'}:
        return None
    if kinds[0] == 'text' and blocks[0]['text'].startswith('PDF '):
        return _parse_pdf(blocks[0]['text'], tuple(blocks[1:]))
    if kinds[0] == 'text' and blocks[0]['text'].startswith('<cell id="'):
        return ReadResult('notebook', parts=tuple(blocks))
    return ReadResult('media', parts=tuple(blocks)) if kinds[0] == 'image' else None


def _parse_pdf(text, parts):
    if (fields := PDF_READ.parse(text)) and parse_size(fields['size']) is not None:
        return ReadResult('pdf', path=fields['path'], size=fields['size'], parts=parts)
    if fields := PDF_PAGES.parse(text):
        return ReadResult('pdf_pages', path=fields['path'], size=fields['size'], page_count=fields['count'],
                          total_pages=fields['total_pages'], next_pages=fields['next'], parts=parts)
    return None


def render_read(call_input, result):
    return Native(_read_content(result), structured=_read_record(call_input, result))


def _read_record(call_input, result):
    path = call_input.get('file_path') or result.path or ''
    sources = [part['source'] for part in result.parts if 'source' in part]
    if result.kind == 'media':
        source = sources[0]
        return {'type': 'image', 'file': {'base64': source.get('data'), 'type': source.get('media_type'),
                                          'originalSize': len(source.get('data') or '') * 3 // 4}}
    if result.kind == 'notebook':
        cells = sum(len(_CELL.findall(part['text'])) for part in result.parts if part.get('type') == 'text')
        return {'type': 'notebook', 'file': {'filePath': path, 'cells': [None] * cells}}  # as Claude stores them to save room
    if result.kind == 'pdf':
        data = sources[0].get('data') if sources else ''
        return {'type': 'pdf', 'file': {'filePath': path, 'base64': data, 'originalSize': parse_size(result.size) or 0}}
    if result.kind == 'pdf_pages':
        return {'type': 'parts', 'file': {'filePath': path, 'originalSize': parse_size(result.size) or 0,
                                          'count': result.page_count, 'outputDir': ''}}
    lines = result.content.count('\n') + 1 if result.kind == 'text' else 0 if result.kind == 'past_end' else 1
    start = result.start_line or 1
    file = {'filePath': path, 'content': result.content, 'numLines': lines, 'startLine': start,
            'totalLines': result.total_lines or start + lines - 1}
    if result.truncated:
        file['truncatedByTokenCap'] = True
    return {'type': 'text', 'file': file}


def _read_content(result):
    if result.kind in ('pdf', 'pdf_pages'):
        if result.kind == 'pdf':
            text = PDF_READ.render(path=result.path, size=result.size)
        else:
            text = PDF_PAGES.render(path=result.path, size=result.size, count=result.page_count,
                                    total_pages=result.total_pages, next=result.next_pages)
        return [{'type': 'text', 'text': text}, *result.parts] if result.parts and not result.apart else text
    if result.parts:
        return list(result.parts)
    if result.kind == 'unchanged':
        return UNCHANGED[result.unchanged].render()
    before = ''
    if result.memory_days is not None:
        before += REMINDER.render(text=MEMORY_AGE.render(days=result.memory_days)) + '\n'
    if result.partial is not None:
        before += REMINDER.render(text=PARTIAL.render(**result.partial)) + '\n\n'
    if result.kind == 'empty':
        body = REMINDER.render(text=EMPTY_FILE)
    elif result.kind == 'past_end':
        body = REMINDER.render(text=PAST_END.render(start_line=result.start_line, total_lines=result.total_lines))
    else:
        body = '\n'.join(f'{result.start_line + index}{result.separator}{line}'
                         for index, line in enumerate(result.content.split('\n')))
    after = '' if result.note is None else NOTES[result.note[0]].render(**result.note[1])
    return before + body + after


# --- Write and Edit ---

_CURRENT = '{?current} (file state is current in your context — no need to Read it back){/current}'
_SYNCED = ("{?saved_in_cloud} (saved in the cloud workspace, not on the user's computer){/saved_in_cloud}"
           "{?synced_skill} Note: this file is inside the folder that holds synced copies of the user's account %s. A "
           'change or new file here is not saved to their account, so do not report it as saved, and the next sync from '
           'their account can overwrite or remove it.{synced_skill:line}{/synced_skill}')
_SAVED, _SAVED_347 = _SYNCED % 'skills or plugins', _SYNCED % 'skills'
_PROPOSED = '{?user_modified} The user modified your proposed content before accepting it.{/user_modified}'
_CHANGED = '{?user_modified}.  The user modified your proposed changes before accepting them. {/user_modified}'
_STALE = ('{?stale_recovered} (note: the file had been modified on disk since you last read it — the edit applied cleanly, '
          'but the file contains other changes not in your context. Read it before edits that depend on surrounding '
          'content.){/stale_recovered}')


def _changed(text):
    """A Write or Edit text, which up to 2.1.347 named only skills in the note on synced copies."""
    return Wording(text + _SAVED, older={'2.1.347': text + _SAVED_347})


WRITTEN = {
    'created': _changed('File created successfully at: {path:line}' + _PROPOSED + _CURRENT),
    'updated': _changed('The file {path:line} has been updated successfully.' + _PROPOSED + _CURRENT),
}
EDITED = {
    'once': _changed('The file {path:line} has been updated successfully' + _CHANGED + '.' + _STALE + _CURRENT),
    'everywhere': _changed('The file {path:line} has been updated' + _CHANGED + '. All occurrences were successfully '
                           'replaced.' + _STALE + _CURRENT),
}

# A change to Claude Code's own settings files, held back. Each name is the `stagedWording` Claude stores.
_AGAIN = ' Do not retry the edit or try to make the same change another way.'
_ON_CARD = 'Not applied: {path:line} was NOT modified. The user approved this edit on its permission card, but this path '
STAGED = {
    'review': Wording('Staged for review: {path:line} was NOT modified. Changes to Claude Code settings files made without '
                      'the owner of this computer approving them in person are held for their review; the owner applies or '
                      'discards them with /settings-review, and the change takes effect only if they accept it.' + _AGAIN),
    'card': Wording('Not applied: {path:line} was NOT modified. In the Claude desktop app, a change to a Claude Code settings '
                    'file applies only when the user approves that edit on its permission card. Tell the user what you '
                    'meant to change.' + _AGAIN),
    'cloud': Wording('Not applied: {path:line} was NOT modified. A change to a Claude Code settings file applies only when a '
                     'person approves it at the computer that Claude Code runs on, and a cloud session cannot take that '
                     'approval. Approving the edit in this session does not apply it. The /settings-review command does not '
                     'run in a cloud session, and on another computer it would not list this change. Tell the user what you '
                     'meant to change. If the file is committed to a repository, the user can make the change themselves '
                     'outside this session and push it.' + _AGAIN),
    'linked': Wording(_ON_CARD + 'reaches a Claude Code settings file through a symbolic link, so the approval does not '
                      'apply it. Tell the user what you meant to change.' + _AGAIN),
    'policy': Wording(_ON_CARD + 'is, or may be, a managed policy settings file or the --settings file, so the approval does '
                      'not apply it. Tell the user what you meant to change.' + _AGAIN),
}


@dataclass(frozen=True)
class ChangeResult:
    """What `Write` or `Edit` answered."""
    outcome: str  # created, updated, staged
    path: str
    replaced_all: bool = False
    user_modified: bool = False
    stale_recovered: bool = False  # the file had changed on disk since the model read it
    current: bool = False  # Claude said that the file's state is current in the model's context
    content_not_in_context: bool | None = None  # structured; None where there is no record
    saved_in_cloud: bool = False
    synced_skill: str | None = None  # what to do about a skill whose copy is synced, such as ' To save ...'
    edition: str | None = None  # the older form of the text that Claude wrote, or None for today's
    staged_wording: str | None = None
    hunks: tuple = ()  # structured: the change as whole-line diff hunks


def _hunks(native):
    hunks = _structured(native).get('structuredPatch')
    return tuple(hunks) if isinstance(hunks, list) else ()


def parse_write(call_input, native):
    if native.is_error or native.text is None:
        return None
    if found := first(WRITTEN, native.text, lambda fields: _is_path(fields['path'], call_input, native)):
        return ChangeResult(found[0], **found[1], hunks=_hunks(native))
    if found := first(STAGED, native.text):
        return ChangeResult('staged', found[1]['path'], staged_wording=found[0], hunks=_hunks(native))
    return None


def render_write(call_input, result):
    record = {'type': 'update' if result.outcome == 'updated' else 'create', 'filePath': result.path,
              'content': call_input.get('content', ''), 'structuredPatch': list(result.hunks), 'originalFile': None,
              'userModified': result.user_modified}
    if result.outcome == 'staged':
        return Native(STAGED[result.staged_wording].render(path=result.path),
                      structured={**record, 'staged': True, 'stagedWording': result.staged_wording})
    return Native(WRITTEN[result.outcome].render(
        path=result.path, user_modified=result.user_modified, current=result.current,
        saved_in_cloud=result.saved_in_cloud, synced_skill=result.synced_skill, edition=result.edition), structured=record)


def parse_edit(call_input, native):
    if native.is_error or native.text is None:
        return None
    if found := first(EDITED, native.text, lambda fields: _is_path(fields['path'], call_input, native)):
        record = _structured(native)
        outcome = 'created' if call_input.get('old_string') == '' else 'updated'  # Claude says the same for both
        return ChangeResult(outcome, replaced_all=found[0] == 'everywhere', **found[1], hunks=_hunks(native),
                          content_not_in_context=record.get('contentNotInModelContext') is True if record else None)
    if found := first(STAGED, native.text):
        return ChangeResult('staged', found[1]['path'], staged_wording=found[0], hunks=_hunks(native))
    return None


def render_edit(call_input, result):
    old, new = (value if isinstance(value := call_input.get(key), str) else '' for key in ('old_string', 'new_string'))
    record = {'filePath': result.path, 'oldString': old, 'newString': new, 'originalFile': None,
              'structuredPatch': list(result.hunks) or [_hunk(old, new)], 'userModified': result.user_modified,
              'replaceAll': result.replaced_all}
    if result.outcome == 'staged':
        return Native(STAGED[result.staged_wording].render(path=result.path),
                      structured={**record, 'staged': True, 'stagedWording': result.staged_wording})
    if result.stale_recovered:
        record['staleRecovered'] = True
    if result.content_not_in_context:
        record['contentNotInModelContext'] = True
    return Native(EDITED['everywhere' if result.replaced_all else 'once'].render(
        path=result.path, user_modified=result.user_modified, stale_recovered=result.stale_recovered,
        current=result.current, saved_in_cloud=result.saved_in_cloud, synced_skill=result.synced_skill, edition=result.edition),
        structured=record)


def _hunk(old, new):
    """The change as one hunk, for an edit whose place in the file isn't known. Claude's screen draws the hunks."""
    removed, added = old.splitlines(), new.splitlines()
    return {'oldStart': 1, 'oldLines': len(removed), 'newStart': 1, 'newLines': len(added),
            'lines': [f'-{line}' for line in removed] + [f'+{line}' for line in added]}


# --- NotebookEdit ---

CELL = {
    'replace': Wording('Updated cell {cell_id:word} with {new_source}'),
    'insert': Wording('Inserted {?cell_id}cell {cell_id:word}{/cell_id}{?unnamed}a new cell{/unnamed} with {new_source}'),
    'delete': Wording('Deleted cell {cell_id:word}'),
}


@dataclass(frozen=True)
class NotebookResult:
    """What `NotebookEdit` answered. The new source is the call's own."""
    edit_mode: str
    cell_id: str | None = None
    cell_type: str | None = None  # structured, as the next two
    language: str | None = None
    old_source: str | None = None


def parse_notebook(call_input, native):
    if native.is_error or native.text is None or (found := first(CELL, native.text)) is None:
        return None
    record = _structured(native)
    result = NotebookResult(found[0], found[1]['cell_id'], record.get('cell_type'), record.get('language'),
                            record.get('old_source'))
    return result if render_notebook(call_input, result).content == native.text else None


def render_notebook(call_input, result):
    fields = {} if result.edit_mode == 'delete' else {'new_source': call_input.get('new_source', '')}
    if result.edit_mode == 'insert' and result.cell_id is None:
        fields['unnamed'] = True
    record = {'new_source': call_input.get('new_source', ''), 'old_source': result.old_source, 'cell_id': result.cell_id,
              'cell_type': result.cell_type or call_input.get('cell_type') or 'code', 'language': result.language or 'python',
              'edit_mode': result.edit_mode, 'error': '', 'notebook_path': call_input.get('notebook_path', ''),
              'original_file': '', 'updated_file': ''}
    return Native(CELL[result.edit_mode].render(cell_id=result.cell_id, **fields),
                  structured={name: value for name, value in record.items() if value is not None})


# --- The same as normalized calls and results ---

def _given(**values):
    return {name: value for name, value in values.items() if value is not None}


def lose(tool, record, names, ctx):
    """Records each of these fields that is set, as one that Claude has no place for."""
    for name in names:
        if getattr(record, name) is not None:
            ctx.lost(tool, name)


def _read_args(given, ctx):
    start, limit = given.get('offset'), given.get('limit')
    return nt.ReadFileArgs(path=given['file_path'], start_line=start, pages=given.get('pages'), allow_large=given.get('allow_large'),
                           end_line=None if limit is None else max(start or 1, 1) + limit - 1)


def _read_call(args, ctx):
    lose('read_file', args, ('image_detail', 'environment_id'), ctx)
    limit = None if args.end_line is None else args.end_line - max(args.start_line or 1, 1) + 1
    return 'Read', _given(file_path=whole(args.path, ctx), offset=args.start_line, limit=limit, pages=args.pages, allow_large=args.allow_large)


def _read_detail(args, record, ctx):
    if record.kind == 'unchanged':
        return nt.ReadFileDetail(outcome='unchanged'), ()
    if record.kind == 'empty':
        return nt.ReadFileDetail(empty=True), ()
    if record.kind == 'past_end':
        return nt.ReadFileDetail(start_line=record.start_line, total_lines=record.total_lines), ()
    if record.kind == 'text':
        return nt.ReadFileDetail(
            start_line=record.start_line, end_line=record.end_line, truncated=record.truncated or record.partial is not None or None,
            total_lines=record.total_lines or (record.partial or {}).get('total_lines')), media.to_parts(record.content)
    parts = media.to_parts(record.parts)
    if record.kind == 'pdf' and parts:
        return nt.ReadFileDetail(total_bytes=len(parts[0].data)), parts
    # Which pages of how many these are is in Claude's sentence alone.
    sentence = media.to_parts(_read_content(replace(record, parts=()))) if record.path is not None else ()
    return nt.ReadFileDetail(), sentence + parts


def _read_record_of(args, detail, parts, ctx):
    lose('read_file', detail, ('byte_offset', 'byte_end', 'first_line', 'starts_mid_line'), ctx)
    if detail.outcome == 'unchanged':
        return ReadResult('unchanged', unchanged='current')
    if detail.empty:
        return ReadResult('empty')
    if not parts and detail.end_line is None and detail.start_line is not None and detail.total_lines is not None:
        return ReadResult('past_end', start_line=detail.start_line, total_lines=detail.total_lines)
    if not parts and detail.end_line is None and detail.start_line is None:  # not even that the file is empty
        ctx.lost('the content of a file that its harness does not store')
        return Raw('Result lost in transcript; call Read again if you need it.')
    content = media.to_content(parts, ctx)
    if isinstance(content, list):
        source = content[0].get('source', {})
        if len(content) == 1 and source.get('media_type') == media.PDF:
            size = len(parts[0].data) if detail.total_bytes is None else detail.total_bytes
            return ReadResult('pdf', path=whole(args.path, ctx), size=render_size(size), parts=tuple(content))
        return _parse_blocks(content) or Raw(content)
    if detail.start_line is None:  # so the text is no page of lines
        block = {'type': 'text', 'text': content}
        if record := _parse_pdf(content, ()) or (_parse_blocks([block]) if content else None):
            return record
    if any(part.kind != 'text' for part in parts):  # what is left of a picture or a recording is no line of the file
        return Raw(content)
    if detail.truncated and ctx.harness != 'claude':
        ctx.lost('read_file', 'truncated')
    start, last = detail.start_line or args.start_line or 1, detail.total_lines if detail.end_line is None else detail.end_line
    if last is not None and content.endswith('\n') and start + content.count('\n') > last:
        content = content[:-1]  # the ending of the last line. Claude counts an empty line after it, and others don't
    return ReadResult('text', content, start, detail.total_lines, detail.truncated is True)


def _join_rows(given, record, rows):
    """The record with a PDF's pages from the hidden row after it, and with what the notice about a cut page says."""
    for row in rows:
        content, notice = (row.get('message') or {}).get('content'), row.get('attachment') or {}
        if record.path is not None and isinstance(content, list) and (record.apart or not record.parts):
            record = replace(record, parts=tuple(map(in_order, content)), apart=True)
        elif record.kind == 'text' and (cut := PARTIAL.parse(str(notice.get('banner')))):
            record = replace(record, truncated=True, total_lines=record.total_lines or cut['total_lines'])
    return record


def _split_rows(given, record):
    """The row with a PDF's pages. The notice about a cut page is an entry of its own."""
    return ((list(record.parts), {'isMeta': True}),) if isinstance(record, ReadResult) and record.apart else ()


def _write_call(args, ctx):
    lose('write_file', args, ('artifact_metadata', 'environment_id'), ctx)
    if args.overwrite is False:  # only if the file is new. Claude's tool replaces one that is there
        ctx.lost('write_file', 'overwrite')
    return 'Write', {'file_path': whole(args.path, ctx), 'content': args.content}


def _write_detail(args, record, ctx):
    return nt.WriteFileDetail(outcome=record.outcome, staged_wording=record.staged_wording,
                              user_modified=record.user_modified or None), _held_back(record)


def _held_back(record):
    """Claude's sentence about a change it didn't make, which no other harness has words for."""
    return () if record.outcome != 'staged' else (nt.TextPart(text=STAGED[record.staged_wording].render(path=record.path)),)


def _write_record(args, detail, parts, ctx):
    lose('write_file', detail, ('wall_time_ms', 'request_feedback'), ctx)
    if detail.outcome == 'staged':
        return ChangeResult('staged', whole(args.path, ctx), staged_wording=detail.staged_wording or 'review')
    lose_text('write_file', parts, ctx)
    return ChangeResult('created' if detail.outcome == 'created' else 'updated', whole(args.path, ctx),
                        user_modified=bool(detail.user_modified), current=not detail.user_modified)


def _edit_args(given, ctx):
    return nt.EditFileArgs(path=given['file_path'], replace_all=given.get('replace_all'), edits=(
        nt.TextEdit(old_string=given['old_string'], new_string=given['new_string']),))


def _edit_call(args, ctx):
    """One replacement. Claude has no call for several: `fan_out` writes those."""
    if len(args.edits) != 1:
        return None
    lose('edit_file', args, ('artifact_metadata', 'environment_id'), ctx)
    edit, = args.edits
    return 'Edit', edit_input(whole(args.path, ctx), edit.old_string, edit.new_string,
                              args.replace_all if ctx.harness == 'claude' else bool(args.replace_all))


def edit_input(path, old, new, replace_all=False):
    return {**_given(replace_all=replace_all), 'file_path': path, 'old_string': old, 'new_string': new}


def _settle_edit(given, record, ctx):
    """An `Edit` that replaced nothing made the file."""
    if isinstance(record, ChangeResult) and record.outcome == 'created':
        return nt.WriteFileArgs(path=given['file_path'], content=given['new_string'])
    return None


def _edit_detail(args, record, ctx):
    hunks = tuple(nt.DiffHunk(old_start=hunk['oldStart'], old_lines=hunk['oldLines'], new_start=hunk['newStart'],
                              new_lines=hunk['newLines'], lines=tuple(hunk['lines'])) for hunk in record.hunks)
    return nt.EditFileDetail(
        outcome=record.outcome, diff_hunks=hunks or None, user_modified=record.user_modified or None,
        stale_recovered=record.stale_recovered or None, content_not_in_context=record.content_not_in_context,
        staged_wording=record.staged_wording), _held_back(record)


def _edit_record(args, detail, parts, ctx):
    lose('edit_file', detail, ('replacement_count', 'wall_time_ms', 'request_feedback'), ctx)
    hunks = tuple({'oldStart': hunk.old_start, 'oldLines': hunk.old_lines, 'newStart': hunk.new_start, 'newLines': hunk.new_lines,
                   'lines': list(hunk.lines)} for hunk in detail.diff_hunks or ())
    if detail.outcome == 'staged':
        return ChangeResult('staged', whole(args.path, ctx), staged_wording=detail.staged_wording or 'review', hunks=hunks)
    lose_text('edit_file', parts, ctx)
    noted = detail.user_modified or detail.stale_recovered or detail.content_not_in_context
    return ChangeResult('updated', whole(args.path, ctx), bool(args.replace_all), bool(detail.user_modified), bool(detail.stale_recovered),
                        current=not noted, content_not_in_context=detail.content_not_in_context, hunks=hunks)


def _notebook_args(given, ctx):
    return nt.EditNotebookArgs(path=given['notebook_path'], new_source=given['new_source'], cell_id=given.get('cell_id'),
                               cell_type=given.get('cell_type'), edit_mode=given.get('edit_mode'))


def _notebook_call(args, ctx):
    return 'NotebookEdit', _given(notebook_path=args.path, cell_id=args.cell_id, new_source=args.new_source,
                                  cell_type=args.cell_type, edit_mode=args.edit_mode)


def _notebook_detail(args, record, ctx):
    return nt.EditNotebookDetail(outcome='ok', old_source=record.old_source, language=record.language, cell_id=record.cell_id), ()


def _notebook_record(args, detail, parts, ctx):
    return NotebookResult(args.edit_mode or 'replace', detail.cell_id, args.cell_type, detail.language, detail.old_source)


ARGS = {'Read': _read_args, 'Write': lambda given, ctx: nt.WriteFileArgs(path=given['file_path'], content=given['content']),
        'Edit': _edit_args, 'NotebookEdit': _notebook_args}
CALLS = {'read_file': _read_call, 'write_file': _write_call, 'edit_file': _edit_call, 'edit_notebook': _notebook_call}
DETAILS = {'read_file': (_read_detail, _read_record_of), 'write_file': (_write_detail, _write_record),
           'edit_file': (_edit_detail, _edit_record), 'edit_notebook': (_notebook_detail, _notebook_record)}
SETTLE = {'Edit': _settle_edit}
ROWS = {'Read': (_join_rows, _split_rows)}
# Whole files, which nothing reads back: the one before the change, and the content of a read a second time.
UNKEPT = {'Write': ('originalFile', 'content'), 'Edit': ('originalFile',), 'NotebookEdit': ('original_file', 'updated_file'),
          'Read': ('file.content', 'file.base64')}
