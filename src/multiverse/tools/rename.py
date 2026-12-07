"""Rename an agent and, where possible, its exact native session."""
from ..display import clean
from ..runtime import agent_policy


def configure(parser):
    parser.add_argument('agent', metavar='OLD', help='Current agent name or ID')
    parser.add_argument('name', metavar='NEW', help='New name in the same universe')
    parser.add_argument('--json', action='store_true', help='Print the rename result as JSON')


def run(root=None, *, agent, name, json=False):
    return agent_policy.rename(root, agent, name)


def describe(result):
    """Render the saved rename and any native session result for the CLI and dashboard."""
    if result['session_name'] == 'unchanged':
        return f"{clean(result['name'])} already has that name."
    native = {
        'renamed': 'Renamed the harness session too.',
        'queued': 'The harness session takes the new name when its current turn ends.',
        'unconfirmed': ("mv2 couldn't confirm the harness session's new name. "
                        "It will use the saved name by its next resume."),
        'next_resume': 'The harness session takes the new name at its next resume.',
        'unavailable': 'The harness session name could not be changed.',
    }[result['session_name']]
    lines = [f"Renamed {clean(result['previous'])} to {clean(result['name'])}.", native]
    if reason := result.get('session_reason'):
        lines.append(clean(reason))
    return '\n'.join([*lines, *result['notices']])


def cli_run(root=None, *, agent, name, json=False):
    result = run(root, agent=agent, name=name)
    return result if json else describe(result)


if __name__ == '__main__':
    from ._common import main
    main(configure, cli_run)
