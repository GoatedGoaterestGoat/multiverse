"""Errors that core, the harness adapters and plugins share. Imports nothing, so raising one loads no harness."""


class LaunchRefused(ValueError):
    """Decline launch preparation with an actionable reason and let core preserve the spawn task."""


class WakeNeedsInbox(LaunchRefused):
    """Decline a wake prompt that the agent must read from its inbox after a manual resume."""
