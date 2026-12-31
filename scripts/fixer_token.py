#!/usr/bin/env python3
"""The year-long Claude token that the sessions devkit starts by itself run on.

A PC's `claude auth login` ends about once a month and using it does not extend it, so
every fixer there died until the owner signed in again with a browser. `claude setup-token`
makes a token good for a year. It cannot run Remote Control or claude.ai connectors, so it
is not set for the whole PC: `agent_tabs.launch_background` alone hands it over.

**In a settings file, never the environment.** `claude --bg` drops
`CLAUDE_CODE_OAUTH_TOKEN` from the shell that launched it: measured 2026-12-30, a session
launched with a made-up token in its environment answered on the stored login, and one given
the same token by `--settings <file>` was refused. The file also keeps the token off the
command line, which `fix_reports.record_launch` writes down.

**A refused token never falls back to the stored login** (same measurement), so a revoked
one would stop every fixer on a PC that is signed in. `after_refusal` tries it once more by
itself and sets a bad one aside; the next send uses the stored login. An expired one is not
handed over at all.

    python scripts/fixer_token.py status    # this PC's: none, ok, expiring, expired, refused
    python scripts/fixer_token.py store     # save the token given on stdin, once it answers

`scripts/setup-fixer-token.py` makes one and stores it, on this PC or another.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_machine
import sweep

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 - the variable's name, not a token
# Where the file is, for the tests: `tests/claude_config_plugin.py` points it away from
# the workstation's own.
FILE_ENV = "DEVKIT_FIXER_TOKEN_FILE"
TOKEN = re.compile(r"sk-ant-oat[\w-]{20,}")
# What `claude setup-token` says it makes. The file is written when the token is made.
LIFETIME = _dt.timedelta(days=365)
EXPIRING = _dt.timedelta(days=14)

NONE, OK, EXPIRING_SOON, EXPIRED, REFUSED = "none", "ok", "expiring", "expired", "refused"
UNKNOWN = "unknown"
SETUP = "run `python scripts/setup-fixer-token.py` in devkit"

ANSWER_TIMEOUT = 120
# What `claude -p` prints for a token the API does not take.
REFUSED_SAID = re.compile(r"\b401\b|failed to authenticate", re.IGNORECASE)

Run = Callable[..., subprocess.CompletedProcess]


def path() -> Path:
    given = os.environ.get(FILE_ENV)
    return Path(given) if given else Path.home() / ".devkit" / "fixer-login" / "settings.json"


def _refused_path() -> Path:
    return path().with_suffix(".refused")


def _made(file: Path) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromtimestamp(file.stat().st_mtime, _dt.UTC)
    except OSError:
        return None


def view(now: _dt.datetime | None = None) -> dict[str, str]:
    """`{"state", "expires"}` of this PC's token; `expires` is "" where there is none."""
    now = now or _dt.datetime.now(_dt.UTC)
    made = _made(path())
    if made is None:
        return {"state": REFUSED if _refused_path().is_file() else NONE, "expires": ""}
    ends = made + LIFETIME
    state = EXPIRED if ends <= now else EXPIRING_SOON if ends - now <= EXPIRING else OK
    return {"state": state, "expires": ends.isoformat(timespec="seconds")}


def usable(now: _dt.datetime | None = None) -> bool:
    return view(now)["state"] in (OK, EXPIRING_SOON)


def flags(now: _dt.datetime | None = None) -> list[str]:
    """What a `claude --bg` command line gains so its session runs on the token; none
    without a usable one."""
    return ["--settings", str(path())] if usable(now) else []


def used(argv: Sequence[str]) -> bool:
    """Whether a launch was handed the token."""
    return str(path()) in argv


def try_out(token: str, run: Run = sweep.run_windowless) -> tuple[str, str]:
    """`(OK, REFUSED or UNKNOWN, why)`: a one-word session on `token`. Unlike `--bg`, `-p`
    takes it from the environment, and a refusal there does not fall back either."""
    exe = rc_machine.claude_executable()
    if not exe:
        return UNKNOWN, "claude is not on PATH here, nor under ~/.local/bin"
    argv = [exe, "-p", "--model", "haiku", "--strict-mcp-config", "Reply with the word pong."]
    try:
        done = run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ANSWER_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
            env={**os.environ, TOKEN_ENV: token},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return UNKNOWN, type(exc).__name__  # never the exception: its text can hold the call
    if done.returncode == 0:
        return OK, ""
    said = f"{done.stdout or ''}{done.stderr or ''}".strip().replace(token, "<token>")[-200:]
    return (REFUSED if REFUSED_SAID.search(said) else UNKNOWN), said


def _saved() -> str:
    try:
        return str(json.loads(path().read_text(encoding="utf-8"))["env"][TOKEN_ENV])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def save(token: str) -> None:
    """Write the settings file whole, readable by this user alone."""
    file = path()
    file.parent.mkdir(parents=True, exist_ok=True)
    partial = file.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    handle = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump({"env": {TOKEN_ENV: token}}, out)
    os.replace(partial, file)
    _refused_path().unlink(missing_ok=True)


def after_refusal(was_used: bool, writes: bool = True, run: Run = sweep.run_windowless) -> str:
    """After a session ended on a refused login: what the next one runs on instead, or ""
    when this PC has nothing else to try and the owner has to sign in.

    A session handed the token has it tried again alone, and only one refused twice is set
    aside: it took the owner's browser to make."""
    if not usable():
        return ""
    if was_used and writes and try_out(_saved(), run)[0] == REFUSED:
        os.replace(path(), _refused_path())
        return "the fixer token was refused and set aside; the stored login is next"
    return "the fixer token is next"


def store(text: str, run: Run = sweep.run_windowless) -> str:
    """Save the token in `text` once Claude answers on it; why not, or ""."""
    # Copied out of a terminal, a long token comes back broken across lines.
    found = TOKEN.fullmatch("".join(text.split()))
    if not found:
        return "that is not a token `claude setup-token` makes (sk-ant-oat...)"
    state, why = try_out(found.group(), run)
    if state != OK:
        return f"Claude did not answer on that token: {why}"
    save(found.group())
    return ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="This PC's token for unattended sessions.")
    parser.add_argument("action", choices=("status", "store"))
    if parser.parse_args(argv).action == "status":
        said = view()
        print(f"{said['state']}{' until ' + said['expires'] if said['expires'] else ''}")
        return 0
    if why := store(sys.stdin.read()):
        print(f"error: {why}", file=sys.stderr)
        return 1
    print(f"saved, good until {view()['expires']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
