"""`scripts/fixer_login.py`: a refused login is this machine's while its row stands open."""

from __future__ import annotations

import fix_findings
import fix_loop
import fixer_login
import harness_triage as triage


def test_login_refused_here_reads_this_machines_open_row(tmp_path, monkeypatch):
    env = fix_findings.harness_events.HOST_ENV
    monkeypatch.setenv(env, "pc-a")
    assert not fixer_login.login_refused_here(tmp_path)
    found = fix_findings.Finding(fixer_login.LOGIN_KIND, "devkit", fixer_login.LOGIN_DETAIL)
    fix_findings.record_all([found], [], tmp_path, code=())
    assert fixer_login.login_refused_here(tmp_path)
    monkeypatch.setenv(env, "pc-b")
    assert not fixer_login.login_refused_here(tmp_path), "pc-b's own login works"
    history = triage.load(tmp_path)
    assert fixer_login.login_refused(history, "pc-a")
    triage.resolve([triage.open_items(history)[0].id], "signed in", root=tmp_path)
    assert not fixer_login.login_refused(triage.load(tmp_path), "pc-a")


def test_fix_loop_keeps_the_names_its_callers_read():
    assert fix_loop.LOGIN_KIND == fixer_login.LOGIN_KIND
    assert fix_loop.login_refused is fixer_login.login_refused
    assert fix_loop.login_refused_here is fixer_login.login_refused_here
