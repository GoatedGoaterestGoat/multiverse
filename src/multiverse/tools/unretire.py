"""Return a retired agent to normal messaging."""
from ..display import clean
from ..runtime import agent_policy


def configure(parser):
    parser.add_argument('agent', help='Agent name or ID')
    parser.add_argument('--json', action='store_true', help='Print the retirement result as JSON')


def run(root=None, *, agent, json=False):
    return agent_policy.retire(root, agent, undo=True)


def cli_run(root=None, *, agent, json=False):
    result = run(root, agent=agent)
    return result if json else f"Unretired {clean(result['name'])}."


if __name__ == '__main__':
    from ._common import main
    main(configure, cli_run)
