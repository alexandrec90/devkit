"""Measure for checks/env-keeps-database-login.toml: does filling in a `.env` keep the login
this PC's database was created with, while that database's container is gone?

It makes a real Postgres database with a password that is not the example's, removes its
container as `docker compose down` does, and runs the real fill (`secrets_sync.apply`) over
a scratch checkout holding a real project's `.env.example`. Then it starts the database
again, runs the next pass, and logs in with what the `.env` says.

Prints two `name = value` lines:

- `passwords_lost`: 1 when the fill replaced the password the database was created with;
- `locked_out`: 1 when the `DATABASE_URL` it ended with is one the database refuses, or
  there is none.

With Docker stopped, as it is on an idle night, no database can be made. The fill must then
keep the password too, so that is measured and `locked_out` is 0: nothing was locked.

Everything it makes is under the compose project `PROJECT`, removed before and after. It
reads no real `.env` and prints no value. Stdlib only.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT / "scripts"))
import projects_root  # noqa: E402 - in scripts/, put on the path just above
import secrets_sync  # noqa: E402 - in scripts/, put on the path just above

PROJECT = "devkit-check-env-login"
# The project whose committed example is filled in: the one #1298 locked out.
EXAMPLE_OF = "ibkr_trader"
OWN = "made-with-this-one"
TIMEOUT = 120
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COMPOSE = """\
services:
  db:
    image: postgres:18
    environment:
      POSTGRES_USER: {user}
      POSTGRES_PASSWORD: {password}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U {user}"]
      interval: 1s
      retries: 60
    volumes:
      - pgdata:/var/lib/postgresql
volumes:
  pgdata:
"""


def docker(*args: str) -> bool:
    """Whether `docker <args>` succeeded."""
    try:
        done = subprocess.run(
            ["docker", *args],
            capture_output=True,
            timeout=TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def setting(text: str, key: str) -> str:
    """The value of `key` in a `.env`, or ""."""
    found = re.search(rf"^{key}=(.*)$", text, re.M)
    return found[1].strip() if found else ""


def url_login(text: str) -> tuple[str, str]:
    """The user and password `DATABASE_URL` logs in with; two "" for none."""
    found = re.search(r"://([^:/@]+):([^@]*)@", setting(text, "DATABASE_URL"))
    return (unquote(found[1]), unquote(found[2])) if found else ("", "")


def accepted(user: str, password: str) -> bool:
    """Whether the database lets that login in, asked as another container would."""
    login = 'psql -h "$(hostname)" -U "$1" -d postgres -tAc "select 1"'
    secret = f"PGPASSWORD={password}"
    return docker("exec", "-e", secret, f"{PROJECT}-db-1", "sh", "-c", login, "sh", user)


def measure(example: str, folder: Path) -> tuple[int, int]:
    """`(passwords_lost, locked_out)` for a checkout whose example is `example`."""
    user = setting(example, "POSTGRES_USER")
    checkout = folder / "ws" / PROJECT
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".env.example").write_text(example, encoding="utf-8")
    env = checkout / ".env"
    held = f"{secrets_sync.MARKER}\nPOSTGRES_USER={user}\nPOSTGRES_PASSWORD={OWN}\n"
    env.write_text(held, encoding="utf-8")
    file = folder / "compose.yml"
    file.write_text(COMPOSE.format(user=user, password=OWN), encoding="utf-8")
    compose = ("compose", "-p", PROJECT, "-f", str(file))
    running = docker("version")
    try:
        if running:
            docker(*compose, "down", "-v")
            if not (docker(*compose, "up", "-d", "--wait") and docker(*compose, "down")):
                raise RuntimeError("the database could not be made")
        secrets_sync.apply(checkout.parent, {PROJECT: {}})
        lost = setting(env.read_text(encoding="utf-8"), "POSTGRES_PASSWORD") != OWN
        if not running:
            return int(lost), 0
        if not docker(*compose, "up", "-d", "--wait"):
            raise RuntimeError("the database did not start again")
        secrets_sync.apply(checkout.parent, {PROJECT: {}})
        user, password = url_login(env.read_text(encoding="utf-8"))
        return int(lost), int(not (user and accepted(user, password)))
    finally:
        if running:
            docker(*compose, "down", "-v")


def main() -> int:
    example = projects_root.projects_root() / EXAMPLE_OF / ".env.example"
    with tempfile.TemporaryDirectory() as folder:
        lost, locked = measure(example.read_text(encoding="utf-8"), Path(folder))
    print(f"passwords_lost = {lost}")
    print(f"locked_out = {locked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
