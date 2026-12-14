"""A Codex Code Mode script that was still running when Codex answered, as the one command it had started.

Claude has no scripts, but it has commands in the background, with an ID for the calls that ask about them later. So a script
that is known to have started one command, and nothing else, is written as that command. Any other is a foreign pair.
"""
from dataclasses import dataclass

from ..... import normalized_transcript as nt
from ..context import Step, Task
from . import shell


@dataclass(frozen=True)
class Script(Task):
    """The task that stands for a script. Codex numbers scripts and commands apart, so `ctx.tasks` has it under `key`."""
    ended: nt.ToolResult | None = None  # what the command came to, which Codex records but showed the model only later


def key(cell_id):
    return f'script {cell_id}'


def _command(call, result):
    """The recorded action that is the command, or None when the script is no single command in the background."""
    detail = result and result.detail
    if detail is None or detail.outcome != 'running' or detail.cell_id is None or len(detail.actions) != 1:
        return None
    return detail.actions[0] if detail.actions[0].call.tool == 'shell' else None


def _write(call, result, native, ctx):
    if (action := _command(call, result)) is None:
        return None
    for name in ('source', 'yield_time_ms', 'max_output_tokens'):
        if getattr(call.arguments, name) is not None:
            ctx.lost('run_script', name)
    args, detail = action.call.arguments, result.detail
    name, given = shell.CALLS['shell'](args, ctx)
    began = nt.ShellDetail(state='running', task_id=detail.cell_id, wall_time_ms=detail.wall_time_ms)
    return [Step(name, given, shell.render(given, shell.DETAILS['shell'][1](args, began, result.content, ctx)))]


def _track(call, result, ctx):
    if (action := _command(call, result)) is not None:
        ctx.tasks[key(result.detail.cell_id)] = Script(call.call_id, 'shell', action.call.arguments.command, ctx.at,
                                                       ended=action.result)


TRACK = {'run_script': _track}
WRITE = {'run_script': _write}
