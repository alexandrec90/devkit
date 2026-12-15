"""`scripts/fix_machine_path.py`: the open quote in the machine PATH, and whose step it is."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_cycle
import fix_findings
import fix_loop
import fix_machine_path

NOW = _dt.datetime(2026, 12, 15, 19, 0, tzinfo=_dt.UTC)
OPEN = 'C:\\Python314;C:\\Program Files\\WireGuard";C:\\Warp'
CLOSED = OPEN.replace('"', "")
triage = fix_findings.triage


@pytest.fixture(autouse=True)
def host(monkeypatch):
    monkeypatch.setenv(triage.harness_events.HOST_ENV, "pc-one")


def _ctx(tmp_path: Path) -> fix_loop.Context:
    devkit = tmp_path / "devkit"
    devkit.mkdir(exist_ok=True)
    return fix_loop.Context(
        tmp_path, [], devkit, tmp_path / "l.json", tmp_path / "h", fix_cycle.DISPATCH, NOW
    )


def run_pass(ctx, path: str | None) -> list[str]:
    journal = fix_findings.Journal(ctx.devkit_dir)
    lines = fix_machine_path.check(ctx, journal, lambda: path)
    fix_loop.record(ctx, journal)
    return lines


def open_rows(ctx):
    return triage.open_items(triage.load(ctx.devkit_dir))


def test_an_open_quote_awaits_a_person_with_the_whole_command(tmp_path):
    ctx = _ctx(tmp_path)
    run_pass(ctx, OPEN)
    run_pass(ctx, OPEN)
    [row] = open_rows(ctx)
    assert row.detail == f"{fix_machine_path.KIND}: {fix_machine_path.detail('pc-one')}"
    step = triage.person_step(row)
    assert "on pc-one" in step and step.endswith(f"`{fix_machine_path.CLOSE_COMMAND}`")


def test_the_row_goes_once_the_quote_does_and_only_its_own_pcs(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    run_pass(ctx, OPEN)
    monkeypatch.setenv(triage.harness_events.HOST_ENV, "pc-two")
    assert run_pass(ctx, CLOSED) == []
    assert len(open_rows(ctx)) == 1
    monkeypatch.setenv(triage.harness_events.HOST_ENV, "pc-one")
    assert run_pass(ctx, None) == [], "an unreadable PATH says nothing either way"
    assert len(open_rows(ctx)) == 1
    [line] = run_pass(ctx, CLOSED)
    assert line.startswith("retired [")
    assert open_rows(ctx) == []


def test_two_pcs_are_two_rows(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    run_pass(ctx, OPEN)
    monkeypatch.setenv(triage.harness_events.HOST_ENV, "pc-two")
    run_pass(ctx, OPEN)
    assert len(open_rows(ctx)) == 2


def test_the_command_keeps_the_values_kind_and_holds_no_quote():
    command = fix_machine_path.CLOSE_COMMAND
    assert '"' not in command and "`" not in command
    assert "'ExpandString'" in command and "DoNotExpandEnvironmentNames" in command
