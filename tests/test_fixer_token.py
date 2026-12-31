"""`scripts/fixer_token.py`: the token fixers run on, and what a refused one does."""

from __future__ import annotations

import datetime as _dt
import io
import json
import os
import subprocess
from typing import Any

import agent_models
import agent_tabs
import fix_findings
import fix_reports
import fixer_login
import fixer_token as token
import pytest

GOOD = "sk-ant-oat01-" + "a1_B-" * 18
NOW = _dt.datetime(2026, 12, 30, 12, tzinfo=_dt.UTC)
REFUSAL = "Failed to authenticate. API Error: 401 OAuth access token is invalid."


@pytest.fixture(autouse=True)
def _claude(monkeypatch):
    monkeypatch.setattr(token.rc_machine, "claude_executable", lambda *_a: "claude")


def answers(code: int = 0, out: str = "pong"):
    seen = []

    def run(argv, **kw):
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, code, out, "")

    answer: Any = run
    answer.seen = seen
    return answer


def saved(age_days: float = 0, now: _dt.datetime = NOW) -> None:
    token.save(GOOD)
    made = (now - _dt.timedelta(days=age_days)).timestamp()
    os.utime(token.path(), (made, made))


@pytest.mark.parametrize(
    ("age", "state", "handed_over"),
    [(0, "ok", True), (350, "ok", True), (352, "expiring", True), (365, "expired", False)],
)
def test_a_token_is_handed_over_for_the_year_it_is_good(age, state, handed_over):
    saved(age)
    assert token.view(NOW)["state"] == state
    assert token.flags(NOW) == (["--settings", str(token.path())] if handed_over else [])


def test_a_pc_with_no_token_launches_as_before():
    assert token.view(NOW) == {"state": "none", "expires": ""}
    assert token.flags(NOW) == []
    argv = agent_tabs.background_argv("claude", agent_models.Launch(), "fix it")
    assert "--settings" not in argv


def test_a_background_session_gets_the_file_and_never_the_token_itself():
    """`claude --bg` drops the token from its launcher's environment (2026-12-30), and the
    launch record keeps the command line."""
    token.save(GOOD)
    argv = agent_tabs.background_argv("claude", agent_models.Launch(), "fix it")
    assert argv[argv.index("--settings") + 1] == str(token.path())
    assert token.used(argv) and not token.used(["claude", "--bg", "--settings", "other.json"])
    assert argv.index("--settings") < argv.index("--") and GOOD not in " ".join(argv)
    assert json.loads(token.path().read_text(encoding="utf-8")) == {"env": {token.TOKEN_ENV: GOOD}}


def test_a_token_is_stored_once_claude_answers_on_it():
    run = answers()
    broken = f"  {GOOD[:40]}\r\n{GOOD[40:]}\n"  # as a terminal wraps it
    assert token.store(broken, run) == ""
    assert token._saved() == GOOD
    [(argv, kw)] = run.seen
    assert kw["env"][token.TOKEN_ENV] == GOOD and GOOD not in " ".join(argv)


@pytest.mark.parametrize(
    ("text", "run", "why"),
    [
        ("", answers(), "not a token"),
        ("sk-ant-api03-" + "x" * 60, answers(), "not a token"),
        (GOOD, answers(1, REFUSAL), "401"),
        (GOOD, answers(1, f"odd {GOOD}"), "<token>"),
    ],
)
def test_what_does_not_answer_is_not_stored(text, run, why):
    said = token.store(text, run)
    assert why in said and GOOD not in said
    assert not token.path().exists()


def test_a_token_that_could_not_be_tried_is_neither_good_nor_refused(monkeypatch):
    def times_out(argv, **_kw):
        raise subprocess.TimeoutExpired([*argv, GOOD], 1)

    assert token.try_out(GOOD, times_out) == (token.UNKNOWN, "TimeoutExpired")
    assert token.try_out(GOOD, answers(1, "529 overloaded"))[0] == token.UNKNOWN
    monkeypatch.setattr(token.rc_machine, "claude_executable", lambda *_a: "")
    assert token.try_out(GOOD)[0] == token.UNKNOWN


def test_a_refused_token_is_set_aside_so_the_stored_login_is_next():
    """A refused token does not fall back by itself: kept, it stops a signed-in PC."""
    token.save(GOOD)
    assert "set aside" in token.after_refusal(True, run=answers(1, REFUSAL))
    assert token.flags() == [] and token.view()["state"] == "refused"
    assert token.after_refusal(False, run=answers(1, REFUSAL)) == "", "now the owner signs in"
    token.save(GOOD)
    assert token.view()["state"] == "ok", "a new one replaces it"


@pytest.mark.parametrize(
    ("used", "writes", "run"),
    [
        (True, True, answers()),  # one odd refusal
        (True, True, answers(1, "network down")),
        (False, True, answers(1, REFUSAL)),  # it was the stored login that was refused
        (True, False, answers(1, REFUSAL)),  # a dry pass
    ],
)
def test_a_token_not_refused_twice_is_kept(used, writes, run):
    token.save(GOOD)
    assert token.after_refusal(used, writes, run) == "the fixer token is next"
    assert token.usable()


def test_a_refused_session_is_read_against_what_it_was_launched_with(tmp_path, monkeypatch):
    token.save(GOOD)
    tried = []
    monkeypatch.setattr(token, "try_out", lambda *_a: tried.append(1) or (token.REFUSED, ""))
    done = subprocess.CompletedProcess([], 0, "", "")
    fix_reports.record_launch(tmp_path, ["claude", "--bg", "p"], done)
    assert fixer_login.refused_again(tmp_path) and not tried
    fix_reports.record_launch(tmp_path, ["claude", "--bg", *token.flags(), "p"], done)
    assert "set aside" in fixer_login.refused_again(tmp_path) and tried
    assert fixer_login.refused_again(None) == ""
    assert fix_reports.launch_argv(tmp_path / "no-such-tree") == []


def test_a_lapsed_login_holds_nothing_while_there_is_a_token(tmp_path):
    found = fix_findings.Finding(fixer_login.LOGIN_KIND, "devkit", fixer_login.LOGIN_DETAIL)
    fix_findings.record_all([found], [], tmp_path, code=())
    assert fixer_login.login_refused_here(tmp_path)
    token.save(GOOD)
    assert not fixer_login.login_refused_here(tmp_path)


def test_status_and_store_from_a_terminal(monkeypatch, capsys):
    assert token.main(["status"]) == 0 and capsys.readouterr().out == "none\n"
    monkeypatch.setattr(token.sys, "stdin", io.StringIO("nonsense"))
    assert token.main(["store"]) == 1
    monkeypatch.setattr(token, "try_out", lambda *_a: (token.OK, ""))
    monkeypatch.setattr(token.sys, "stdin", io.StringIO(GOOD))
    assert token.main(["store"]) == 0
    said = capsys.readouterr()
    assert "good until" in said.out and GOOD not in said.out + said.err
