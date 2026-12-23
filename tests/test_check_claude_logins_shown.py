"""checks/claude_logins_shown.py: the measure robo QA wrote when devkit #1212 failed."""

from __future__ import annotations

import http.client
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

measure = load_script("checks/claude_logins_shown.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "claude-logins-shown.toml"
OWN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "email": "owner@example.com",
    "planTier": "max_5x",
    "loginExpiresAt": "2027-01-15T12:01:28.417Z",
}
RIGHT = {
    "host": "pc-a",
    "state": "ok",
    "logged_in": True,
    "method": "claude.ai",
    "email": "owner@example.com",
    "plan": "max_5x",
    "expires": "2027-01-15T07:01:28-05:00",
    "checked": "2026-12-23T09:00:00+00:00",
}
READING = {"host": "pc-a", "state": "idle", "detail": "reading"}
UNREAD = {**RIGHT, "state": "warn", "logged_in": False, "email": "", "plan": ""}
OFF = {"host": "pc-b", "offline": True, "error": "offline on Tailscale"}


def page(rows: list[dict], machines: list[dict]) -> dict:
    return {"logins": {"hosts": rows}, "machines": machines}


def test_what_1212_shipped_is_counted():
    """2026-12-23: an unread login worded "signed out", and no row for a PC that is off."""
    found = measure.readings(page([UNREAD], [{"host": "pc-a"}, OFF]), OWN, "pc-a")
    assert found == {
        "login_rows": 1,
        "pcs_without_a_row": 1,
        "unread_logins": 1,
        "own_row_wrong": 1,
    }


def test_a_right_page_counts_nothing_and_an_off_pc_may_be_unread():
    rows = [RIGHT, {"host": "pc-b", "state": "idle", "detail": "offline on Tailscale"}]
    found = measure.readings(page(rows, [{"host": "PC-A"}, OFF]), OWN, "pc-a")
    assert found == {
        "login_rows": 2,
        "pcs_without_a_row": 0,
        "unread_logins": 0,
        "own_row_wrong": 0,
    }


def test_a_signed_out_pc_shown_red_is_a_right_row():
    row = {**UNREAD, "state": "fail", "method": "", "expires": ""}
    found = measure.readings(page([row], [{"host": "pc-a"}]), {"loggedIn": False}, "pc-a")
    assert (found["unread_logins"], found["own_row_wrong"]) == (0, 0)


@pytest.mark.parametrize(
    "wrong",
    [
        {"expires": ""},
        {"expires": "2028-01-15T07:01:28-05:00"},
        {"expires": "soon"},
        {"method": "api_key"},
        {"plan": "pro"},
        {"logged_in": False, "state": "fail"},
    ],
    ids=str,
)
def test_a_row_wrong_in_anything_the_request_names_is_counted(wrong):
    """The first check compared neither the expiry nor how the PC was signed in."""
    state = page([{**RIGHT, **wrong}], [{"host": "pc-a"}])
    assert measure.readings(state, OWN, "pc-a")["own_row_wrong"] == 1


COLD = page([READING], [{"host": "pc-a"}])
PEER_COLD = page([RIGHT, {**READING, "host": "pc-b"}], [{"host": "pc-a"}, {"host": "pc-b"}])
PEER_PENDING = page([RIGHT], [{"host": "pc-a"}, {"host": "pc-b", "pending": True}])
WARM = page([RIGHT], [{"host": "pc-a"}, OFF])


@pytest.mark.parametrize("cold", [{}, COLD, PEER_COLD, PEER_PENDING])
def test_a_page_just_opened_is_read_again_until_every_row_is_in(monkeypatch, cold):
    answers = [cold, cold, WARM]
    monkeypatch.setattr(measure, "page_state", lambda: answers.pop(0))
    monkeypatch.setattr(measure.time, "sleep", lambda _s: None)
    assert measure.settled_page("pc-a") == WARM
    assert not answers


def test_a_page_that_never_settles_is_judged_as_it_stands(monkeypatch):
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(measure, "page_state", lambda: COLD)
    monkeypatch.setattr(measure.time, "sleep", lambda _s: None)
    monkeypatch.setattr(measure.time, "monotonic", lambda: next(clock))
    found = measure.readings(measure.settled_page("pc-a"), OWN, "pc-a")
    assert (found["unread_logins"], found["own_row_wrong"]) == (1, 1)


def test_another_account_or_an_unreadable_cli_is_not_a_right_row():
    right = page([RIGHT], [{"host": "pc-a"}])
    assert measure.readings(right, {**OWN, "email": "other@example.com"}, "pc-a")["own_row_wrong"]
    assert measure.readings(right, {}, "pc-a")["own_row_wrong"] == 1


def test_a_page_that_does_not_answer_measures_no_rows(monkeypatch):
    class Refused:
        def __init__(self, *_args, **_kw):
            pass

        def request(self, *_args):
            raise ConnectionRefusedError

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Refused)
    assert measure.page_state() == {}
    assert measure.readings({}, OWN, "pc-a")["login_rows"] == 0


def test_the_check_reads_every_value_the_script_prints(monkeypatch, capsys):
    monkeypatch.setattr(measure, "page_state", lambda: page([RIGHT], [{"host": "pc-a"}]))
    monkeypatch.setattr(measure, "own_login", lambda: dict(OWN))
    monkeypatch.setattr(measure.socket, "gethostname", lambda: "PC-A")
    assert measure.main() == 0
    text = CHECK.read_text(encoding="utf-8")
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    for line in lines:
        assert f"[measure.{line.split(' = ')[0]}]" in text
    assert "owner@example.com" not in "".join(lines)
