"""checks/claude_logins_shown.py: the measure robo QA wrote when devkit #1212 failed."""

from __future__ import annotations

import http.client
from pathlib import Path

import acceptance as ac
from support import load_script

measure = load_script("checks/claude_logins_shown.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "claude-logins-shown.toml"
OWN = {"loggedIn": True, "email": "owner@example.com", "planTier": "max_5x"}
RIGHT = {
    "host": "pc-a",
    "state": "ok",
    "logged_in": True,
    "email": "owner@example.com",
    "plan": "max_5x",
    "checked": "2026-12-23T09:00:00+00:00",
}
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
    row = {**UNREAD, "state": "fail"}
    found = measure.readings(page([row], [{"host": "pc-a"}]), {"loggedIn": False}, "pc-a")
    assert (found["unread_logins"], found["own_row_wrong"]) == (0, 0)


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
    assert measure.main() == 0
    text = CHECK.read_text(encoding="utf-8")
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    for line in lines:
        assert f"[measure.{line.split(' = ')[0]}]" in text
    assert "owner@example.com" not in "".join(lines)
