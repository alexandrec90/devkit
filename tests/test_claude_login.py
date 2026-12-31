"""`scripts/claude_login.py`: one PC's Claude Code login, for the dashboard's tab."""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
import threading
import time

import pytest
from support import load_script

login = load_script("scripts/claude_login.py")

NOW = _dt.datetime(2026, 12, 22, 12, 0, tzinfo=_dt.UTC)
SIGNED_IN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "email": "owner@example.com",
    "orgName": "Owner's Organization",
    "planTier": "max_5x",
    "subscriptionType": "max",
    "loginExpiresAt": "2027-01-21T05:35:10.787Z",
}


def test_signed_out_is_signed_out_or_expired_and_never_an_unreadable_status():
    """The fix pass holds every session on a yes, so only a status that says so counts."""
    expired = {**SIGNED_IN, "loginExpiresAt": "2026-12-01T00:00:00Z"}
    assert login.signed_out(lambda: {"loggedIn": False}, NOW)
    assert login.signed_out(lambda: expired, NOW)
    assert not login.signed_out(lambda: SIGNED_IN, NOW)
    assert not login.signed_out(lambda: {"error": "claude is not on PATH here"}, NOW)
    assert not login.signed_out(lambda: {**SIGNED_IN, "loginExpiresAt": ""}, NOW)


def done(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["claude"], code, stdout, "")


def test_read_status_parses_the_cli_json(monkeypatch):
    monkeypatch.setattr(login.shutil, "which", lambda name: "C:/bin/claude.exe")
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return done(json.dumps(SIGNED_IN))

    assert login.read_status(run) == SIGNED_IN
    assert seen["argv"] == ["C:/bin/claude.exe", "auth", "status"]
    assert seen["kw"]["timeout"] == login.STATUS_TIMEOUT
    assert login.read_status.__defaults__ == (login.sweep.run_windowless,), "window-less"


@pytest.mark.parametrize(
    ("which", "run", "said"),
    [
        (None, None, "not on PATH"),
        ("claude", lambda argv, **kw: done("Failed to authenticate", 1), "exited 1: Failed"),
        ("claude", lambda argv, **kw: done("[1, 2]"), "answered oddly"),
        (
            "claude",
            lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 60)),
            "TimeoutExpired",
        ),
    ],
    ids=["no-cli", "not-json", "not-an-object", "timed-out"],
)
def test_read_status_says_why_it_could_not_read(monkeypatch, tmp_path, which, run, said):
    monkeypatch.setattr(login.shutil, "which", lambda name: which)
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    assert said in login.read_status(run)["error"]


def test_read_status_finds_the_native_install_off_path(monkeypatch, tmp_path):
    """2026-12-23: a peer reads this over SSH, whose PATH lacks `~/.local/bin`, so the page
    called desktop-900mt6f signed out while it was signed in (#1212)."""
    installed = tmp_path / ".local" / "bin" / "claude.exe"
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")
    monkeypatch.setattr(login.shutil, "which", lambda name: None)
    monkeypatch.setattr(login.Path, "home", lambda: tmp_path)
    asked = []

    def run(argv, **kw):
        asked.append(argv)
        return done(json.dumps(SIGNED_IN))

    assert login.read_status(run) == SIGNED_IN
    assert asked == [[str(installed), "auth", "status"]]


@pytest.mark.parametrize(
    ("said", "state", "detail"),
    [
        (SIGNED_IN, login.OK, ""),
        ({**SIGNED_IN, "loginExpiresAt": None}, login.OK, ""),
        ({"loggedIn": False, "loginExpiresAt": None}, login.FAIL, "signed out"),
        ({**SIGNED_IN, "loginExpiresAt": "2026-12-22T11:00:00Z"}, login.FAIL, "expired"),
        ({**SIGNED_IN, "loginExpiresAt": "2026-12-24T12:00:00Z"}, login.WARN, "expires soon"),
        # Using Claude does not extend a login, so the owner is told a week ahead.
        ({**SIGNED_IN, "loginExpiresAt": "2026-12-28T12:00:00Z"}, login.WARN, login.SIGN_IN),
        ({"error": "claude is not on PATH here"}, login.WARN, "not on PATH"),
    ],
    ids=["signed-in", "no-expiry", "signed-out", "expired", "expiring", "a-week", "unreadable"],
)
def test_judge(said, state, detail):
    got_state, got_detail = login.judge(said, NOW)
    assert got_state == state and detail in got_detail
    if state == login.FAIL:
        assert login.SIGN_IN in got_detail, "red says what to do"


@pytest.mark.parametrize(
    ("state", "token", "shown", "said"),
    [
        (login.OK, "none", login.OK, ""),
        (login.OK, "ok", login.OK, ""),
        (login.OK, "expiring", login.WARN, "ends soon"),
        (login.OK, "expired", login.WARN, "has ended"),
        (login.OK, "refused", login.WARN, "refused the fixer token"),
        (login.FAIL, "ok", login.FAIL, "fixers still run"),
        (login.FAIL, "none", login.FAIL, "why"),
        (login.FAIL, "refused", login.FAIL, "refused the fixer token"),
    ],
)
def test_the_token_is_judged_beside_the_login(state, token, shown, said):
    """A signed-out PC stays red with a good token: its Remote Control is still down."""
    got, detail = login.with_token(state, "why" if state == login.FAIL else "", token)
    assert got == shown and said in detail
    if state == login.FAIL:
        assert detail.startswith("why"), "the login's own step is not lost"
    if token == "refused":
        assert "fixers still run" not in detail and login.fixer_token.SETUP in detail


def test_view_reports_account_plan_expiry_and_when_it_was_last_renewed(tmp_path):
    creds = tmp_path / ".credentials.json"
    creds.write_text("{}", encoding="utf-8")
    renewed = _dt.datetime(2026, 12, 22, 5, 35, tzinfo=_dt.UTC)
    os.utime(creds, (renewed.timestamp(), renewed.timestamp()))
    row = login.view(NOW, lambda: dict(SIGNED_IN), creds)
    assert row == {
        "state": login.OK,
        "token": {"state": "none", "expires": ""},
        "detail": "",
        "logged_in": True,
        "method": "claude.ai",
        "email": "owner@example.com",
        "org": "Owner's Organization",
        "plan": "max_5x",
        "expires": "2027-01-21T05:35:10+00:00",
        "renewed": "2026-12-22T05:35:00+00:00",
        "checked": "2026-12-22T12:00:00+00:00",
    }


def test_view_of_a_pc_that_never_signed_in(tmp_path):
    row = login.view(NOW, lambda: {"loggedIn": False}, tmp_path / "missing.json")
    assert (row["state"], row["logged_in"], row["renewed"], row["expires"]) == (
        login.FAIL,
        False,
        "",
        "",
    )
    assert row["plan"] == "", "subscriptionType is the plan only when planTier is absent"


def test_view_falls_back_to_the_subscription_type_and_defaults_to_the_cached_cli(monkeypatch):
    monkeypatch.setattr(
        login, "cached_status", lambda: {"loggedIn": True, "subscriptionType": "pro"}
    )
    assert login.view(NOW)["plan"] == "pro"


def test_cached_asks_the_cli_at_most_once_per_interval():
    calls = []
    clock = [0.0]
    cached = login.Cached(lambda: calls.append(1) or {"n": len(calls)}, 300.0, lambda: clock[0])
    assert cached() == {"n": 1}
    clock[0] = 299.0
    assert cached() == {"n": 1} and len(calls) == 1
    clock[0] = 300.0
    assert cached() == {"n": 2}


def test_a_status_that_could_not_be_read_is_asked_again_at_once():
    """Held for the interval, one CLI start that timed out was five minutes of a row
    saying "not known" about a PC that was signed in."""
    answers = [{"error": "timed out"}, SIGNED_IN]
    cached = login.Cached(lambda: answers.pop(0), 300.0, lambda: 0.0)
    assert "error" in cached()
    assert cached() == SIGNED_IN and cached() == SIGNED_IN


def test_two_readers_at_once_start_the_cli_once():
    calls = []
    both = threading.Barrier(2)

    def read():
        calls.append(1)
        time.sleep(0.05)
        return SIGNED_IN

    cached = login.Cached(read, 300.0, lambda: 0.0)
    said = []

    def ask():
        both.wait(5)
        said.append(cached())

    readers = [threading.Thread(target=ask) for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(5)
    assert said == [SIGNED_IN, SIGNED_IN] and calls == [1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2027-01-21T05:35:10.787Z", _dt.datetime(2027, 1, 21, 5, 35, 10, 787000, _dt.UTC)),
        ("2027-01-21T05:35:10", _dt.datetime(2027, 1, 21, 5, 35, 10, tzinfo=_dt.UTC)),
        ("not a time", None),
        (None, None),
        ("", None),
    ],
)
def test_parse_when(raw, expected):
    assert login.parse_when(raw) == expected


def test_renewed_at_is_the_credentials_mtime_or_none(tmp_path):
    assert login.renewed_at(tmp_path / "missing") is None
    creds = tmp_path / "c.json"
    creds.write_text("{}", encoding="utf-8")
    assert login.renewed_at(creds) is not None
