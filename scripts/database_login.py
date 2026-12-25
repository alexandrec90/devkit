"""Whether a project's own Postgres container on this PC accepts a user and password.

A database keeps the password it was created with, so no file says which one is right on
this PC: `secrets_sync.py` once filled `ibkr_trader`'s `.env` in with the password another
PC's database has, and this one refused it (5613adfb, 2026-12-25). The database is asked
instead. The container's own `POSTGRES_PASSWORD` would not do: compose recreates a
container with whatever `.env` says that day, over a volume that keeps the first one.

The password travels in the environment, never in an argv, and nothing here prints it.

Tested in `tests/test_database_login.py`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sweep

# `ask`'s answers. ABSENT: this PC has no such database, so any password will do for the
# one it creates. UNKNOWN: there is one, or may be, and it could not be asked.
ACCEPTED, REFUSED, ABSENT, UNKNOWN = "accepted", "refused", "absent", "unknown"
# What a compose file calls its database.
SERVICES = frozenset({"db", "postgres", "database"})
# What it calls the volume a database is in: `pgdata`, `db-data`. One matched in error only
# leaves the `.env` for a later pass; one missed writes a login its database refuses.
DATABASE_VOLUME = re.compile(r"pg|postgres|data|db", re.I)
_VOLUME = '{{.Label "com.docker.compose.volume"}}'
TIMEOUT = 30
_LISTED = '{{.Names}}\t{{.Label "com.docker.compose.service"}}'
# By the container's host name: the image trusts any password over 127.0.0.1.
_LOGIN = 'exec psql -h "$(hostname)" -U "$1" -d postgres -tAc "select 1"'
_WRONG = "password authentication failed"

Runner = Callable[..., subprocess.CompletedProcess]


def _docker(args: list[str], runner: Runner, **env: str) -> subprocess.CompletedProcess | None:
    """`docker <args>`; None when it did not finish."""
    try:
        return runner(
            ["docker", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
            env={**os.environ, **env},
        )
    except subprocess.TimeoutExpired:
        return None


def _without_container(label: str, runner: Runner) -> str:
    """ABSENT where the project keeps no database volume either, else UNKNOWN: `docker
    compose down` removes the container and leaves the database, and its password, in the
    volume, so nothing can be asked until the stack is up again."""
    kept = _docker(["volume", "ls", "--filter", label, "--format", _VOLUME], runner)
    if kept is None or kept.returncode != 0:
        return UNKNOWN
    return UNKNOWN if DATABASE_VOLUME.search(kept.stdout) else ABSENT


def ask(project: str, user: str, password: str, runner: Runner = sweep.run_windowless) -> str:
    """Whether the database of the compose project `project` lets `user` in."""
    label = f"label=com.docker.compose.project={project.lower()}"
    try:
        listed = _docker(["ps", "-a", "--filter", label, "--format", _LISTED], runner)
    except OSError:
        return ABSENT  # no docker on this PC, so no container either
    if listed is None or listed.returncode != 0:
        return UNKNOWN
    rows = [line.split("\t") for line in listed.stdout.splitlines()]
    names = [row[0] for row in rows if len(row) == 2 and row[1].strip() in SERVICES]
    if not names:
        return _without_container(label, runner)
    argv = ["exec", "-e", "PGPASSWORD", names[0], "sh", "-c", _LOGIN, "sh", user]
    done = _docker(argv, runner, PGPASSWORD=password)
    if done is None:
        return UNKNOWN
    if done.returncode == 0:
        return ACCEPTED
    return REFUSED if _WRONG in done.stderr else UNKNOWN
