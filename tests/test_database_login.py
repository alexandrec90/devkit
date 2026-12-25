"""`scripts/database_login.py`: whether this PC's own database accepts a login.

`docker` is the faked half: a runner that answers `ps` and `exec` and records each call.
"""

from __future__ import annotations

import subprocess

import pytest
from support import load_script

login = load_script("scripts/database_login.py")
PASSWORD = "never-in-an-argv"  # pragma: allowlist secret - a made-up value


def docker(calls: list, listed: object, execed: object = None):
    """A runner answering `docker ps` with `listed` and `docker exec` with `execed`, each
    `(returncode, stdout, stderr)` or an exception to raise."""

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        answer = listed if argv[1] == "ps" else execed
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, *answer)

    return run


UP = (0, "ibkr_trader-app-1\tapp\nibkr_trader-db-1\tdb\n", "")
SLOW = subprocess.TimeoutExpired("docker", 30)
WRONG = 'FATAL:  password authentication failed for user "trader"'


@pytest.mark.parametrize(
    ("listed", "execed", "answer"),
    [
        (UP, (0, "1\n", ""), login.ACCEPTED),
        (UP, (2, "", WRONG), login.REFUSED),
        (UP, (1, "", "container is not running"), login.UNKNOWN),
        (UP, SLOW, login.UNKNOWN),
        ((0, "ibkr_trader-app-1\tapp\n", ""), None, login.ABSENT),
        ((0, "", ""), None, login.ABSENT),
        ((1, "", "the engine is not running"), None, login.UNKNOWN),
        (SLOW, None, login.UNKNOWN),
        (FileNotFoundError("docker"), None, login.ABSENT),
    ],
)
def test_ask_tells_a_refusal_from_a_database_it_could_not_ask(listed, execed, answer):
    assert login.ask("ibkr_trader", "trader", PASSWORD, docker([], listed, execed)) == answer


def test_ask_logs_in_to_the_projects_database_with_the_password_out_of_the_argv():
    calls: list = []
    login.ask("Ibkr_Trader", "trader", PASSWORD, docker(calls, UP, (0, "1\n", "")))
    (listing, _), (entry, kwargs) = calls
    assert "label=com.docker.compose.project=ibkr_trader" in listing
    assert "ibkr_trader-db-1" in entry and entry[-1] == "trader"
    assert PASSWORD not in " ".join(entry) and kwargs["env"]["PGPASSWORD"] == PASSWORD
