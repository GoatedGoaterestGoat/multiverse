"""One test's environment: its own HOME, tmux socket folder (TMUX_TMPDIR) and run folder (MV2_RUN_DIR), and nothing
the shell or agent running the suite would pass on: no agent identity, and no variable that looks like a credential.

    from isolation import isolate

    def setUp(self):
        isolate(self)   # first in setUp, before anything reads HOME or starts a process; returns the HOME

The processes a test starts inherit them, so neither the test nor the runners, relays and CLI calls it starts can
write the real ~/.multiverse or reach the live agents' tmux servers and native sockets. BaseTest calls it; a
TestCase that is not a BaseTest can too.

    track(tmux_socket=socket)   # a tmux server, or track(pid=pid) a daemon, started outside the test's process group

so that tests/run.py ends it even if the test is stopped before its cleanups run.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock

from credentials import credential
import home_safety  # captures the real ~/.multiverse at import, before any test moves HOME
import tracking

# What a test must not inherit from the shell or agent running the suite: the agent's identity, universe,
# tmux server and messaging socket, and the harnesses' homes, and any credential.
INHERITED_PREFIXES = ("MV2_", "CODEX_", "CLAUDE_CODE_", "ANTIGRAVITY_", "AGY_")
# The mv2 under test, which a test or what it starts may call: this checkout's, never the running agent's.
OWN = {"MV2_CLI": str(Path(__file__).resolve().parents[1] / "bin" / "mv2"), "MV2_PYTHON": sys.executable}
INHERITED = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CONFIG_DIR", "TMUX", "TMUX_PANE")
STARTED_WITH = dict(os.environ)  # before any test changed it: a value a test set itself is the test's to keep
TRACKED = os.environ.get("MV2_TEST_TRACKED")  # where tests/run.py reads what to end after this unit


def _inherited(key, value):
    return ((key.startswith(INHERITED_PREFIXES) or key in INHERITED or credential(key))
            and STARTED_WITH.get(key) == value)


def isolated_environment(home):
    """os.environ without what was inherited, with HOME and TMUX_TMPDIR `home` and MV2_RUN_DIR `home`/run, each unless
    the test already gave itself one."""
    environment = {key: value for key, value in os.environ.items() if not _inherited(key, value)}
    for key, value in OWN.items():
        environment.setdefault(key, value)  # unless the test set its own
    # Short waits (store.fast_test_timings) unless the test, or the run, asked for the real ones.
    environment["MV2_TEST_TIMINGS"] = "real" if os.environ.get("MV2_TEST_TIMINGS") == "real" else "fast"
    # TMUX_TMPDIR and MV2_RUN_DIR: where the live agents' default tmux servers and native sockets are. The run folder
    # is short, for the native sockets' paths.
    for key, value in (("HOME", home), ("TMUX_TMPDIR", home), ("MV2_RUN_DIR", home / "run")):
        if os.environ.get(key) == STARTED_WITH.get(key):
            environment[key] = str(value)
    return environment


def isolate(test):
    """Isolate `test` (a TestCase, from its setUp) until it ends; returns the HOME it now has."""
    home_safety.install()
    home_safety.running(test.id())
    test.addCleanup(home_safety.check, test.id())  # registered first, so it runs last: this test's refused writes
    test.addCleanup(home_safety.running, None)
    # Short: many tests drop every MV2_* variable, MV2_RUN_DIR with it, and then a launch's native socket is in the
    # default run folder under this HOME, ~/.multiverse/run/native/<launch>/rpc.sock, within macOS's 103 bytes.
    temporary = tempfile.TemporaryDirectory(prefix="mv2-h-", dir="/tmp")
    test.addCleanup(temporary.cleanup)
    test.enterContext(mock.patch.dict(os.environ, isolated_environment(Path(temporary.name).resolve()),
                                      clear=True))
    # What is required is read in the account's own home too: here the test's. An mv2 it starts reads the real one.
    test.enterContext(mock.patch("multiverse.plugins.requirements._account_home", lambda: Path(os.environ["HOME"])))
    return Path(os.environ["HOME"])


def track(*, tmux_socket=None, pid=None):
    """Tell tests/run.py about a tmux server (by its socket) or a process (by PID) this test started outside its own
    process group, where the runner's kill cannot reach. The runner ends it after the unit, even if the test was
    stopped or killed before its cleanups ran; for a process that leads its own group (a daemon), the whole group,
    helpers included, even once the leader has exited. Does nothing when the tests run some other way.

    The runner sees who is in a group now, every 0.5 s and as the unit ends, and ends the group only while a process
    it saw there is still in it. A helper that starts after one look, when everything seen has exited before the
    next, is left running: track the helper itself, or call track(pid=leader) again once its helpers have started."""
    if not TRACKED:
        return
    from multiverse.runtime.process import process_started  # home_safety put this checkout's src on the path
    record = {}
    if tmux_socket is not None:
        record["tmux_socket"] = str(tmux_socket)
    if pid is not None and (started := process_started(pid)):
        record.update(pid=pid, started=started)  # its start time, so that a later process with its PID is spared
        try:
            if os.getpgid(pid) == pid:
                record["group"] = pid  # it leads its group: tests/run.py records who joins it, and ends them all
        except OSError:
            pass
    if record:
        with open(TRACKED, "a") as out:
            out.write(json.dumps(record) + "\n")
        if "group" in record:
            tracking.sample(TRACKED)  # who is in it now, while its leader is known to be alive
