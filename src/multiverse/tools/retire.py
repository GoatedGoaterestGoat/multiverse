"""Retire an agent and optionally assign its successor."""
import argparse

from ..display import clean
from ..runtime import agent_policy


def configure(parser):
    parser.add_argument('agent', help='Agent name or ID')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--successor', default=argparse.SUPPRESS, metavar='AGENT',
                       help='Assign an active agent in this universe as successor')
    group.add_argument('--no-successor', action='store_true', help='Clear any assigned successor')
    parser.add_argument('--json', action='store_true', help='Print the retirement result as JSON')


def run(root=None, *, agent, successor=agent_policy.KEEP, no_successor=False, json=False):
    if no_successor and successor is not agent_policy.KEEP:
        raise ValueError('Choose one of --successor or --no-successor.')
    return agent_policy.retire(root, agent, successor_ref=None if no_successor else successor)


def cli_run(root=None, *, agent, successor=agent_policy.KEEP, no_successor=False, json=False):
    result = run(root, agent=agent, successor=successor, no_successor=no_successor)
    if json:
        return result
    line = f"Retired {clean(result['name'])}."
    if next_agent := result['successor']:
        line += f" Its successor is {clean(next_agent['name'])}."
    return line


if __name__ == '__main__':
    from ._common import main
    main(configure, cli_run)
