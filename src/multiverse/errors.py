"""Errors that core, the harness adapters and plugins share. Imports nothing, so raising one loads no harness."""


class LaunchRefused(ValueError):
    """Decline launch preparation with an actionable reason and let core preserve the spawn task."""


class WakeNeedsInbox(LaunchRefused):
    """Decline a wake prompt that the agent must read from its inbox after a manual resume."""


class WeakenedLimits(LaunchRefused):
    """This person needs to approve the current launch's weaker plugin limits."""
    def __init__(self, lines, fingerprint):
        self.lines, self.fingerprint = tuple(lines), fingerprint
        super().__init__("Required plugin limits would be weaker. " + " ".join(self.lines)
                         + " Run the launch again with --accept-weaker-limits to continue once.")
