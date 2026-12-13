"""Memory calls of other harnesses, as ordinary file calls on Claude's own memory folder for the project.

Claude's memory is plain Markdown files there, and it has no tool of its own for them. The calls of Claude's other memory, of
the claude.ai account, are in `misc.py`. Nothing is read back into a memory call here: a file call stays one.
"""
import shlex

from ..... import normalized_transcript as nt
from ..context import Step
from ..results import Failure, render_failure, text_of
from . import files
from .fan_out import shell_step

CHANGED = 'File has been modified since read, either by the user or by a linter. Read it again before attempting to write it.'
_MISSING = 'File does not exist. Note: your current working directory is {cwd}.'


def _path(args, ctx):
    """The file that a document is in Claude's memory, or the folder when the call names none."""
    folder = ctx.memory_dir.rstrip('/')
    if (args.store or '').casefold() == 'global':
        folder += '/global'
    elif args.store is not None and args.store.casefold() != 'project':
        ctx.lost(args.tool_name, 'store')
    return f"{folder}/{args.path.lstrip('/')}" if args.path else folder


def _in_folder(write):
    """`write` for a session whose memory folder is known. Without one, the call is a foreign pair."""
    return lambda call, result, native, ctx: None if ctx.memory_dir is None else write(call, result, native, ctx)


def _failed(detail, parts, ctx):
    """Claude's error for a memory call that its own harness answered without doing it, or None when it was done."""
    if detail.outcome == 'conflict':  # its harness says whether the document was changed, or was there already
        files.lose('memory_write', detail, ('current_version', 'current_content'), ctx)
        return render_failure(Failure(text_of(parts) or CHANGED, tagged=True))
    if detail.outcome in ('not_found', 'missing'):
        return render_failure(Failure(_MISSING.format(cwd=ctx.cwd)))
    if detail.outcome == 'refused':
        return render_failure(Failure(text_of(parts) or 'The memory was not available.'))
    return None


def _read(call, result, native, ctx):
    args = call.arguments
    end = None if args.max_lines is None else (args.start_line or 1) + args.max_lines - 1
    as_file = nt.ReadFileArgs(path=_path(args, ctx), start_line=args.start_line, end_line=end)
    name, given = files.CALLS['read_file'](as_file, ctx)
    if result is not None and native is None and (native := _failed(result.detail, result.content, ctx)) is None:
        detail = result.detail
        files.lose('memory_read', detail, ('version', 'updated_at', 'doc_type', 'description', 'pinned'), ctx)
        page = nt.ReadFileDetail(empty=True) if not result.content else nt.ReadFileDetail(
            start_line=detail.start_line or args.start_line or 1, total_lines=detail.line_count, truncated=detail.truncated)
        native = files.render_read(given, files.DETAILS['read_file'][1](as_file, page, result.content, ctx))
    return [Step(name, given, native)]


def _write(call, result, native, ctx):
    args, path = call.arguments, _path(call.arguments, ctx)
    files.lose('memory_write', args, ('expected_version', 'description', 'doc_type'), ctx)
    if args.mode == 'patch':
        name, given = 'Edit', files.edit_input(path, args.old_text or '', args.new_text or '')
    else:
        name, given = 'Write', {'file_path': path, 'content': args.content or ''}
    if result is not None and native is None and (native := _failed(result.detail, result.content, ctx)) is None:
        files.lose('memory_write', result.detail, ('version', 'line_count', 'added_lines', 'removed_lines'), ctx)
        files.lose_text('memory_write', result.content, ctx)
        done = files.ChangeResult(result.detail.outcome, path, current=True)
        native = files.render_edit(given, done) if name == 'Edit' else files.render_write(given, done)
    return [Step(name, given, native)]


def _delete(call, result, native, ctx):
    files.lose('memory_delete', call.arguments, ('reason', 'expected_version'), ctx)
    return [shell_step(f'rm -- {shlex.quote(_path(call.arguments, ctx))}', result, native)]


def _search(call, result, native, ctx):
    args = call.arguments
    files.lose('memory_search', args, ('doc_type', 'limit', 'match_mode', 'normalized', 'cursor'), ctx)
    words = ['grep', '-rnF' if args.case_sensitive else '-rniF']
    words += [f'-C {args.context_lines}'] if args.context_lines else []
    words += [f'-e {shlex.quote(query)}' for query in args.queries or ('',)]
    output = ''
    if result is not None and native is None:
        files.lose('memory_search', result.detail, ('next_cursor', 'truncated'), ctx)
        output = ('\n--\n' if args.context_lines else '\n').join(
            _match(each, args.context_lines or 0, ctx) for each in result.detail.matches)
    return [shell_step(' '.join([*words, shlex.quote(_path(args, ctx))]), result, native, output)]


def _match(match, context, ctx):
    """A hit as `grep` prints it. Codex's text starts with up to `context` lines before the hit, as many as the file has.
    Antigravity's hits are documents, with no line number."""
    where, text = _path(nt.MemoryReadArgs(path=match.path, store=match.store), ctx), match.text or match.description or ''
    if match.line_number is None:
        return f'{where}:{text}'
    start = max(match.line_number - context, 1)
    return '\n'.join(f'{where}:{number}:{line}' if number == match.line_number else f'{where}-{number}-{line}'
                     for number, line in enumerate(text.removesuffix('\n').split('\n'), start))


def _list(call, result, native, ctx):
    files.lose('memory_list', call.arguments, ('cursor', 'limit'), ctx)
    output = ''
    if result is not None and native is None:
        files.lose('memory_list', result.detail, ('stores', 'next_cursor', 'truncated'), ctx)
        output = '\n'.join((each.path or '') + ('/' if (each.kind or '').startswith('dir') else '') for each in result.detail.entries)
    return [shell_step(f'ls -p {shlex.quote(_path(call.arguments, ctx))}', result, native, output)]


WRITE = {'memory_read': _in_folder(_read), 'memory_write': _in_folder(_write), 'memory_delete': _in_folder(_delete),
         'memory_search': _in_folder(_search), 'memory_list': _in_folder(_list)}
