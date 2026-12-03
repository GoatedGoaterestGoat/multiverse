"""Session IDs. Imports no other mv2 module, so the tmux bar's unread counter can check one without loading a harness."""
from uuid import UUID


def normalize_session_id(value: str) -> str:
    """Normalize the UUID used by current harnesses; never discover a session."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError('Native session ID must be a UUID') from error
