"""Resume an agent, or explicitly recover its missing native conversation."""
from ..runtime import lifecycle
from .. import universe
from ..universe import agents
from . import _launch
from ._common import add_wait
from ..display import cause, outcome

def configure(parser):
    parser.add_argument("agent")
    parser.add_argument("--model", help="Allowed model ID or alias; overrides the recorded choice")
    parser.add_argument("--effort", help="Allowed effort for this agent, retained on later resumes; default clears it when permitted")
    parser.add_argument('--start-fresh', action='store_true',
                        help='Recover a missing conversation with a new one, only after every candidate storage proves it absent')
    add_wait(parser)
    _launch.add_weaker_limits_flag(parser)
    parser.add_argument("--json", action="store_true", help="Print the full launch record as JSON")


def run(root=None, *, agent, model=None, effort=None, wait=False, wait_timeout=60, json=False, start_fresh=False,
        screen=False, ask_weaker_limits=False, weaker_limits_confirmation=None, accept_weaker_limits=False):
    return lifecycle.start(universe.resolve(root), resume=agent, model=model, wait=wait, wait_timeout=wait_timeout,
                           start_fresh=start_fresh, effort=effort, screen=screen,
                           ask_weaker_limits=ask_weaker_limits and not accept_weaker_limits,
                           weaker_limits_confirmation=weaker_limits_confirmation)


def cli_run(root=None, *, agent, model=None, effort=None, wait=False, wait_timeout=60, json=False, start_fresh=False,
            accept_weaker_limits=False):
    try:
        record = _launch.confirm(run, root=root, agent=agent, model=model, wait=wait, wait_timeout=wait_timeout,
                                 start_fresh=start_fresh, effort=effort, screen=True,
                                 json=json, accept_weaker_limits=accept_weaker_limits)
    except agents.AgentNotFound as error:
        if not json:
            raise
        return _launch.failure_record(root, agent, error)
    except (RuntimeError, ValueError) as error:
        if json:
            return _launch.failure_record(root, agent, error)
        raise cause(error, agent, "did not resume") from error
    return record if json else outcome(record, "Resumed", "did not resume")


if __name__ == "__main__":
    from ._common import main
    main(configure, cli_run)
