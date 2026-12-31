#!/usr/bin/env python3
"""Whether Claude Code on this PC is signed in, to which account, and until when.

The dashboard's Claude logins tab (`devkit_dashboard.merge_logins`) shows one row per PC.
A PC whose login lapses runs no Remote Control, and no fixer either unless it has a token
for them (`fixer_token.py`). Before this tab, the only sign was a "your step" row filed
after a fixer had already been refused. On 2026-12-22 alex-pc's login "could not be
refreshed", and nothing said when it had last worked.

Read from `claude auth status`, which prints JSON. `loginExpiresAt` is fixed at the
sign-in: using Claude does not move it, and only signing in again does (desktop-ml5f3pj's
was the same on 2026-12-25 and 12-30, its token refreshed daily). The credentials file is
rewritten on every sign-in and refresh, so its modified time is the last of either. The email and plan
are the owner's own, shown on a page served only to this machine (`devkit_dashboard.HOST`).
"""

from __future__ import annotations

import datetime as _dt
import json
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import fixer_token
import rc_machine
import sweep

CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
STATUS_TIMEOUT = 60
# Every login ends about a month after the sign-in, so the owner gets a week to do it again.
EXPIRING_DAYS = 7
OK, WARN, FAIL, IDLE = "ok", "warn", "fail", "idle"
SIGN_IN = "run `claude auth login` on this PC"

Status = Callable[[], dict]
# The dashboard's worker reads every 30 seconds. A login changes on the scale of days, and
# each read starts the Claude CLI, so the server asks at most this often.
ASK_EVERY = 300.0


def read_status(run: Callable[..., subprocess.CompletedProcess] = sweep.run_windowless) -> dict:
    """`claude auth status` as a dict; `{"error": why}` when it cannot be read."""
    # Another PC reads this over SSH, whose PATH lacks the native install's folder.
    found = rc_machine.claude_executable(shutil.which)
    if not found:
        return {"error": "claude is not on PATH here, nor under ~/.local/bin"}
    try:
        done = run(
            [found, "auth", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=STATUS_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"claude auth status: {type(exc).__name__}: {exc}"}
    try:
        said = json.loads(done.stdout)
    except ValueError:
        tail = (done.stdout or done.stderr or "").strip()[-200:]
        return {"error": f"claude auth status exited {done.returncode}: {tail}"}
    return said if isinstance(said, dict) else {"error": "claude auth status answered oddly"}


class Cached:
    """`read` asked at most once every `every` seconds; in between, its last answer.

    An answer that is an error is not held: one CLI start that timed out on a busy PC would
    leave its row "not known" for the whole interval. The dashboard's early and full reads
    ask at the same time, so a second asker waits for the first one's answer."""

    def __init__(
        self,
        read: Status = read_status,
        every: float = ASK_EVERY,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.read, self.every, self.clock = read, every, clock
        self.said: dict | None = None
        self.at = 0.0
        self.lock = threading.Lock()

    def __call__(self) -> dict:
        with self.lock:
            now = self.clock()
            if self.said is None or "error" in self.said or now - self.at >= self.every:
                self.said, self.at = self.read(), now
            return self.said


cached_status = Cached()


def parse_when(raw: object) -> _dt.datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def renewed_at(credentials: Path) -> _dt.datetime | None:
    """When the login was last signed in or refreshed: the credentials file's mtime."""
    try:
        stamp = credentials.stat().st_mtime
    except OSError:
        return None
    return _dt.datetime.fromtimestamp(stamp, _dt.timezone.utc)


def _iso(when: _dt.datetime | None) -> str:
    return when.isoformat(timespec="seconds") if when else ""


def judge(said: dict, now: _dt.datetime) -> tuple[str, str]:
    """`(state, detail)`. Signed out or expired is red, since nothing that needs the login
    runs on that PC. Close to expiry, or unreadable, is amber."""
    if "error" in said:
        return WARN, str(said["error"])
    if not said.get("loggedIn"):
        return FAIL, f"signed out: {SIGN_IN}"
    expires = parse_when(said.get("loginExpiresAt"))
    if expires is None:
        return OK, ""
    if expires <= now:
        return FAIL, f"login expired: {SIGN_IN}"
    if expires - now <= _dt.timedelta(days=EXPIRING_DAYS):
        return WARN, f"login expires soon, and only signing in again extends it: {SIGN_IN}"
    return OK, ""


def with_token(state: str, detail: str, token: str) -> tuple[str, str]:
    """`judge`'s answer with the fixer token's state (`fixer_token.view`) added. A login that
    is out stays red with a good token: Remote Control and connectors are still down."""
    said = {
        fixer_token.EXPIRING_SOON: f"the fixer token ends soon: {fixer_token.SETUP}",
        fixer_token.EXPIRED: f"the fixer token has ended: {fixer_token.SETUP}",
        fixer_token.REFUSED: f"Claude refused the fixer token: {fixer_token.SETUP}",
    }.get(token, "")
    if state == FAIL and token in (fixer_token.OK, fixer_token.EXPIRING_SOON):
        said = "; ".join(filter(None, ["fixers still run, on their token", said]))
    if not said:
        return state, detail
    return WARN if state == OK else state, "; ".join(filter(None, [detail, said]))


def signed_out(status: Status = read_status, now: _dt.datetime | None = None) -> bool:
    """Whether `claude auth status` says this PC is signed out or its login has expired.
    Unreadable is not signed out: the fix pass then probes with a session, as before."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return judge(status(), now)[0] == FAIL


def view(
    now: _dt.datetime | None = None,
    status: Status | None = None,
    credentials: Path = CREDENTIALS,
) -> dict:
    """This PC's row for the tab; `status` defaults to `cached_status`, looked up at call
    time so a test can stand in for the CLI."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    said = (status or cached_status)()
    token = fixer_token.view(now)
    state, detail = with_token(*judge(said, now), token["state"])
    return {
        "state": state,
        "token": token,
        "detail": detail,
        "logged_in": bool(said.get("loggedIn")),
        "method": str(said.get("authMethod") or ""),
        "email": str(said.get("email") or ""),
        "org": str(said.get("orgName") or ""),
        "plan": str(said.get("planTier") or said.get("subscriptionType") or ""),
        "expires": _iso(parse_when(said.get("loginExpiresAt"))),
        "renewed": _iso(renewed_at(credentials)),
        "checked": _iso(now),
    }
