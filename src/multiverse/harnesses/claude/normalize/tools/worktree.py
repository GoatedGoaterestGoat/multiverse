"""The texts Claude writes for `EnterWorktree` and `ExitWorktree`, both ways."""
from dataclasses import dataclass
import re

from ..... import normalized_transcript as nt
from ..context import Task
from ..results import Native, parse_tool_error, render_tool_error, text_of
from ..wording import Wording, first

_STAY = (' The session is now working in the worktree. Use ExitWorktree to leave mid-session, or exit the session to be '
         'prompted.')
_NOTE = '{?note} {note}{/note}'
ENTERED = Wording('{how:word} worktree at “{worktree_path:line}”{?branch} on branch “{branch:line}”{/branch}.'
                  '{?about} {about:line}{/about}' + _STAY + _NOTE)
EXITED = {
    'keep': Wording('Exited worktree. Your work is preserved at “{worktree_path:line}”{?branch} on branch “{branch:line}”'
                    '{/branch}.{?about} {about:line}{/about} Session is now back in “{original_dir:line}”.' + _NOTE),
    'remove': Wording('Exited and removed worktree at “{worktree_path:line}”.{?discarded} Discarded {discarded:line}.{/discarded}'
                      '{?branch_kept} Branch “{branch_kept:line}” was not deleted: git failed, or Claude Code refused the delete '
                      'as unsafe. Its commits remain. Tell the user rather than deleting it yourself: after a refusal, deleting it '
                      'with git could write outside the repository.{/branch_kept} Session is now back in “{original_dir:line}”.'
                      + _NOTE),
    'not removed': Wording('Exited worktree but {why:line}. It is kept at “{worktree_path:line}”{?branch} on branch '
                           '“{branch:line}”{/branch}.{?about} {about:line}{/about} Session is now back in '
                           '“{original_dir:line}”.' + _NOTE),
}
_DISCARDED = re.compile(r'\d+ commits?(?: and \d+ uncommitted files?)?|\d+ uncommitted files?')
REFUSED = Wording('Worktree has {discarded:line}. Removing will discard this work permanently. Confirm with the user, then '
                  're-invoke with discard_changes: true — or use action: "keep" to preserve the worktree.')


@dataclass(frozen=True)
class EnterResult:
    how: str  # Created, Entered, Reused, Resumed
    worktree_path: str
    branch: str | None = None
    about: str | None = None  # why an existing worktree was reused
    note: str | None = None


@dataclass(frozen=True)
class ExitResult:
    outcome: str  # an EXITED name, or refused
    worktree_path: str | None = None
    original_dir: str | None = None
    branch: str | None = None
    discarded: str | None = None  # what was lost, or would be: '2 commits and 1 uncommitted file'
    why: str | None = None
    about: str | None = None
    note: str | None = None
    branch_kept: str | None = None  # of a removal: the branch that git or Claude Code would not delete, as the text names it
    # Of a removal: the branch deleted with it, which the text doesn't name. It is known only from a 2.1.358 record: `removed`,
    # no `removalNote`, a `worktreeBranch`, and no sentence that the branch was kept. A hook's worktree names no branch.
    branch_deleted: str | None = None

    @property
    def discarded_files(self):
        return self._count(r'(\d+) uncommitted files?')

    @property
    def discarded_commits(self):
        return self._count(r'(\d+) commits?')

    def _count(self, pattern):
        match = re.search(pattern, self.discarded or '')
        return int(match[1]) if match else 0


@dataclass(frozen=True)
class Worktree(Task):
    """The worktree a call entered, which `ctx.tasks` has under that call: when Claude refuses to remove it, it doesn't name it."""
    worktree_path: str | None = None
    branch: str | None = None


def _names(result):
    """The result when its folders and branch are names. Claude puts each in quotation marks, so one that holds a mark has
    swallowed words that Claude didn't use before."""
    names = (result.worktree_path, result.branch, getattr(result, 'original_dir', None))
    return None if any(mark in name for name in names if name for mark in '“”') else result


def parse_enter(call_input, native):
    if native.is_error or native.text is None or (fields := ENTERED.parse(native.text)) is None:
        return None
    return _names(EnterResult(**fields))


def render_enter(call_input, result):
    text = ENTERED.render(**vars(result))
    record = {'worktreePath': result.worktree_path, 'worktreeBranch': result.branch, 'message': _message(text, result.note),
              'sandboxNote': result.note}
    return Native(text, structured={name: value for name, value in record.items() if value is not None})


def parse_exit(call_input, native):
    if native.is_error and (fields := REFUSED.parse(parse_tool_error(native.text or '') or '')):
        return ExitResult('refused', **fields)
    if native.is_error or native.text is None or (found := first(EXITED, native.text)) is None:
        return None
    record = native.structured if isinstance(native.structured, dict) else {}
    gone, said = record.get('worktreeBranch'), found[1]
    # Claude says nothing when the branch went, only when it stayed. So the branch is named only where every word of the text is
    # known: an unknown sentence taken in as the sandbox note or as what was discarded may say that the branch was kept.
    deleted = (found[0] == 'remove' and record.get('removed') is True and 'removalNote' not in record
               and isinstance(gone, str) and gone
               and said.get('branch_kept') is None and said.get('note') == record.get('sandboxNote')
               and (said.get('discarded') is None or _DISCARDED.fullmatch(said['discarded'])))
    return _names(ExitResult(found[0], **found[1], branch_deleted=gone if deleted else None))


def render_exit(call_input, result):
    if result.outcome == 'refused':
        text = REFUSED.render(discarded=result.discarded)
        return Native(render_tool_error(text), True, f'Error: {text}')
    wording = EXITED[result.outcome]
    fields = {name: value for name, value in vars(result).items()
              if name not in ('outcome', 'branch_deleted') and value is not None}
    text = wording.render(**fields)
    record = {'action': 'keep' if result.outcome == 'keep' else 'remove', 'originalCwd': result.original_dir,
              'worktreePath': result.worktree_path, 'worktreeBranch': result.branch or result.branch_deleted or result.branch_kept,
              'removed': True if result.branch_deleted or result.branch_kept else None, 'restoredCwd': result.original_dir,
              'originalCwdMissing': False, 'message': _message(text, result.note), 'sandboxNote': result.note}
    if result.outcome != 'keep':
        record.update(discardedFiles=result.discarded_files, discardedCommits=result.discarded_commits)
    return Native(text, structured={name: value for name, value in record.items() if value is not None})


def _message(text, note):
    """The text without the sandbox note, which Claude's record holds apart."""
    return text if note is None else text.removesuffix(f' {note}')


# --- The same as normalized calls and results. No other harness has these tools ---

def _given(args, *names):
    return {name: getattr(args, name) for name in names if getattr(args, name) is not None}


def _enter_detail(args, record, ctx):
    return nt.EnterWorktreeDetail(outcome='entered', created=record.how == 'Created', worktree_path=record.worktree_path,
                                  branch=record.branch), ()


def _enter_record(args, detail, parts, ctx):
    return EnterResult('Created' if detail.created else 'Entered', detail.worktree_path or args.path or '', detail.branch)


def _exit_detail(args, record, ctx):
    refused = record.outcome == 'refused'
    entered = (each for each in reversed(ctx.tasks.values()) if isinstance(each, Worktree))
    named = next(entered, record) if refused else record
    # After a refusal nothing is gone, so the numbers of what would be are in Claude's sentence only.
    counts = {} if refused or record.outcome == 'keep' else {'discarded_files': record.discarded_files,
                                                             'discarded_commits': record.discarded_commits}
    # Why it was refused, or why a worktree to remove was kept, is there alone too. For another harness both are a removal that
    # failed. `original_dir` tells the second, where the session has left the worktree.
    said = record.discarded if refused else record.why
    return nt.ExitWorktreeDetail(
        outcome='refused' if refused or record.outcome == 'not removed' else 'exited', original_dir=record.original_dir,
        worktree_path=named.worktree_path, branch=named.branch or getattr(named, 'branch_deleted', None), **counts), (
            nt.TextPart(text=said),) if said else ()


def _exit_record(args, detail, parts, ctx):
    said = text_of(parts)
    if detail.outcome == 'refused' and detail.original_dir is None:
        return ExitResult('refused', discarded=said or 'uncommitted files')
    lost = [f'{count} {name}{"s" if count > 1 else ""}' for count, name in (
        (detail.discarded_commits, 'commit'), (detail.discarded_files, 'uncommitted file')) if count]
    outcome = 'keep' if args.action == 'keep' else 'not removed' if detail.outcome == 'refused' else 'remove'
    return ExitResult(outcome, detail.worktree_path or '', detail.original_dir or '', detail.branch if outcome != 'remove' else None,
                      branch_deleted=detail.branch if outcome == 'remove' else None,
                      discarded=' and '.join(lost) or None if outcome == 'remove' else None,
                      why=said or 'could not remove it' if outcome == 'not removed' else None)


def _track(call, result, ctx):
    detail = result and result.detail
    if detail is not None and detail.outcome == 'entered' and detail.worktree_path:
        ctx.tasks[f'worktree {call.call_id}'] = Worktree(
            call.call_id, worktree_path=detail.worktree_path, branch=detail.branch)


ARGS = {'EnterWorktree': lambda given, ctx: nt.EnterWorktreeArgs(name=given.get('name'), path=given.get('path')),
        'ExitWorktree': lambda given, ctx: nt.ExitWorktreeArgs(action=given.get('action'),
                                                               discard_changes=given.get('discard_changes'))}
CALLS = {'enter_worktree': lambda args, ctx: ('EnterWorktree', _given(args, 'name', 'path')),
         'exit_worktree': lambda args, ctx: ('ExitWorktree', _given(args, 'action', 'discard_changes'))}
DETAILS = {'enter_worktree': (_enter_detail, _enter_record), 'exit_worktree': (_exit_detail, _exit_record)}
TRACK = {'enter_worktree': _track}
