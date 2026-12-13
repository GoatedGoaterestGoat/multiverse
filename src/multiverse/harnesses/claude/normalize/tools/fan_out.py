"""File calls of other harnesses that Claude has no single tool for: several edits in one, a patch of several files, text
added to the end of a file, and a read by bytes. Each becomes a few calls of `Write` and `Edit`, or a shell command.

A call that worked is split, in order, with a result for each part. One that failed is not: its one error can't be told
for each part. It is one failing command where one command stands for it, and a foreign pair otherwise.
"""
import shlex

from ..... import normalized_transcript as nt
from ..context import Step
from ..results import text_of
from . import files, shell


def shell_step(command, result, native, output=''):
    """One `Bash` call that stands for a call which printed `output`. `native` is its result when every tool words that alike."""
    if result is None:
        return Step('Bash', {'command': command})
    if native is None:
        native = shell.render({}, shell.ShellResult(output, exit_code=0))
    elif result.interruption is None and result.detail.outcome == 'error':
        native = shell.render({}, shell.ShellResult(text_of(result.content) or '', exit_code=1))
    return Step('Bash', {'command': command}, native)


def _appended(path, text):
    """The command that adds exactly `text`, whether or not it ends with a newline."""
    return f"printf '%s' {shlex.quote(text)} >> {shlex.quote(path)}"


def _edit_step(path, old, new, replace_all, result):
    given = files.edit_input(path, old, new, replace_all)
    done = files.ChangeResult('updated', path, replace_all, current=True)
    return Step('Edit', given, None if result is None else files.render_edit(given, done))


def _write_file(call, result, native, ctx):
    args = call.arguments
    if not args.append:
        return NotImplemented
    files.lose('write_file', args, ('artifact_metadata', 'environment_id'), ctx)
    if result is not None and native is None:
        files.lose('write_file', result.detail, ('wall_time_ms', 'request_feedback'), ctx)
        files.lose_text('write_file', result.content, ctx)
    return [shell_step(_appended(files.whole(args.path, ctx), args.content), result, native)]


def _edit_file(call, result, native, ctx):
    args = call.arguments
    if native is None:
        for name in ('context_hint', 'at_eof'):
            if any(getattr(edit, name) for edit in args.edits):
                ctx.lost('edit_file', name)
    if len(args.edits) == 1 and (args.edits[0].old_string or native is not None):
        return NotImplemented
    if native is not None or not args.edits or result is not None and result.detail.outcome == 'staged':
        return None
    files.lose('edit_file', args, ('artifact_metadata', 'environment_id'), ctx)
    if result is not None:
        files.lose('edit_file', result.detail, ('replacement_count', 'wall_time_ms', 'request_feedback'), ctx)
        files.lose_text('edit_file', result.content, ctx)
    path = files.whole(args.path, ctx)
    return [_edit_step(path, edit.old_string, edit.new_string, bool(args.replace_all), result) if edit.old_string
            else shell_step(_appended(path, edit.new_string), result, None) for edit in args.edits]


def _patch_files(call, result, native, ctx):
    args = call.arguments
    if args.raw_patch is not None or not args.operations:
        return None
    if native is not None and not (len(args.operations) == 1 and _command(args.operations[0], ctx, only=True)):
        return None
    files.lose('patch_files', args, ('environment_id',), ctx)
    if native is None and result is not None:
        files.lose('patch_files', result.detail, ('wall_time_ms',), ctx)
        files.lose_text('patch_files', result.content, ctx)
    steps = []
    for each in args.operations:
        if (command := _command(each, ctx)) is not None:
            steps.append(shell_step(command, result, native))
        if isinstance(each, nt.PatchAdd):
            given = {'file_path': files.whole(each.path, ctx), 'content': each.content}
            done = files.ChangeResult('created', given['file_path'], current=True)
            steps.append(Step('Write', given, None if result is None else files.render_write(given, done)))
        elif isinstance(each, nt.PatchUpdate):
            path = files.whole(each.move_to or each.path, ctx)
            steps += [step for hunk in each.hunks if (step := _hunk_step(path, hunk, result, ctx))]
    return steps or None  # a patch that changes nothing has no call of Claude's to stand for it


def _command(operation, ctx, only=False):
    """The command for a file that is deleted or moved, or None. With `only`, it must be all that the operation does."""
    path = shlex.quote(files.whole(operation.path, ctx))
    if isinstance(operation, nt.PatchDelete):
        return f'rm -- {path}'
    if isinstance(operation, nt.PatchUpdate) and operation.move_to is not None:
        if not (only and any(_changes(hunk) for hunk in operation.hunks)):
            return f'mv -- {path} {shlex.quote(files.whole(operation.move_to, ctx))}'
    return None


def _changes(hunk):
    return any(line[:1] in ('-', '+') for line in hunk.lines)


def _hunk_step(path, hunk, result, ctx):
    """One hunk as an edit, or None when it only shows lines. New lines alone go to the end of the file, as Codex does it."""
    if not _changes(hunk):
        return None
    for name in ('context_hint', 'at_eof'):
        if getattr(hunk, name):
            ctx.lost('patch_files', name)
    old, new = ('\n'.join(line[1:] for line in hunk.lines if line[:1] != other) for other in '+-')
    if all(line[:1] == '+' for line in hunk.lines):
        return shell_step(_appended(path, new + '\n'), result, None)
    return _edit_step(path, old, new, False, result)


def _read_file(call, result, native, ctx):
    """A read by bytes. They are counted from the start of the lines that were asked for."""
    args = call.arguments
    if args.byte_offset is None:
        return NotImplemented
    files.lose('read_file', args, ('allow_large', 'image_detail', 'environment_id'), ctx)
    path, pieces = shlex.quote(files.whole(args.path, ctx)), []
    if args.start_line is not None or args.end_line is not None:
        pieces.append(f"sed -n '{args.start_line or 1},{args.end_line or '$'}p' {path}")
        path = ''
    pieces.append(f'tail -c +{args.byte_offset + 1} {path}'.rstrip())
    if native is not None or result is None:
        return [shell_step(' | '.join(pieces), result, native)]
    files.lose('read_file', result.detail, ('total_lines', 'total_bytes', 'first_line', 'starts_mid_line'), ctx)
    if result.detail.byte_end is not None:
        pieces.append(f'head -c {max(result.detail.byte_end - args.byte_offset, 0)}')
    return [shell_step(' | '.join(pieces), result, None, text_of(result.content) or '')]


WRITE = {'write_file': _write_file, 'edit_file': _edit_file, 'patch_files': _patch_files, 'read_file': _read_file}
