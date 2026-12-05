"""Live tests: those that start a real harness session (Codex, Claude, Pi), slow and with nothing to check unless that
program or its adapter changed. They run only when asked for, with `tests/run.py --live` (or MV2_LIVE_TESTS=1 for
plain unittest), and only where the programs are installed.

One test runs a real program in every run where it is installed: test_claude_bridge's check that the bundled Claude
plugins pass `claude plugin validate` and `claude plugin test`. It starts no session, and any agent may edit the mod's
hooks, so it is the only check before live agents fail to register."""
import os
import shutil
import unittest

VARIABLE = "MV2_LIVE_TESTS"


def live(*programs):
    """Skip a test class or method unless the run asked for live tests and every one of `programs` is installed."""
    if os.environ.get(VARIABLE) != "1":
        return unittest.skip("live test: run with tests/run.py --live")
    missing = [name for name in programs if not shutil.which(name)]
    if missing:
        return unittest.skip(f"{' and '.join(missing)} not installed")
    return lambda item: item
