"""Launch an agent in a tagged tmux pane."""
from pathlib import Path
from ..display import cause, outcome
from ..runtime import lifecycle
from .. import universe
from ..universe import agents
from . import _launch
from ._common import add_wait


def configure(parser):
    parser.add_argument("--name", required=True)
    parser.add_argument("--harness", default="codex", help="Configured harness name (default: codex)")
    task = parser.add_mutually_exclusive_group()
    task.add_argument("--task", "--prompt", help="Initial prompt sent to the new agent")
    task.add_argument("--task-file", type=Path)
    parser.add_argument("--model", help="Model ID or alias; passed to the harness unless a subset or effort requires validation")
    parser.add_argument("--effort", help="Effort for this agent only, from its model's allowed levels; default leaves it unset when permitted")
    parser.add_argument("--successor", action="store_true",
                        help="Spawn your successor in this universe, then retire yourself once it is ready")
    add_wait(parser)
    _launch.add_weaker_limits_flag(parser)
    parser.add_argument("--json", action="store_true", help="Print the full launch record as JSON")


def run(root=None, *, name, task=None, task_file=None, harness="codex", model=None, effort=None, wait=False, wait_timeout=60,
        json=False, screen=False, ask_weaker_limits=False, weaker_limits_confirmation=None, accept_weaker_limits=False,
        successor=False):
    root = universe.resolve(root)
    prompt = Path(task_file).read_text() if task_file is not None else task
    return lifecycle.start(root, name, prompt, harness, model, effort=effort, wait=wait, wait_timeout=wait_timeout,
                           screen=screen, ask_weaker_limits=ask_weaker_limits and not accept_weaker_limits,
                           weaker_limits_confirmation=weaker_limits_confirmation, successor=successor)


def cli_run(root=None, *, name, task=None, task_file=None, harness="codex", model=None, effort=None, wait=False,
            wait_timeout=60, json=False, accept_weaker_limits=False, successor=False):
    try:
        record = _launch.confirm(run, root=root, name=name, task=task, task_file=task_file, harness=harness, model=model,
                                 effort=effort, wait=wait, wait_timeout=wait_timeout, screen=True,
                                 json=json, accept_weaker_limits=accept_weaker_limits, successor=successor)
    except (RuntimeError, ValueError) as error:
        if json:
            return _launch.failure_record(root, name, error)
        problem = cause(error, name, "did not start")
        try:
            saved = agents.directory(universe.resolve(root), name)
            if agents.runtime(saved).get('state') == 'failed':
                problem = ValueError(str(problem).rstrip('.') +
                    f'. Remove it with mv2 remove {name} to reuse the name, or fix the cause and resume it')
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Optional advice cannot hide the original launch failure.
        raise problem from error
    return record if json else outcome(record, "Started", "did not start")


if __name__ == "__main__":
    from ._common import main
    main(configure, cli_run)
