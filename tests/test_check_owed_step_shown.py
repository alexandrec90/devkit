"""checks/owed_step_shown.py: the measure robo QA wrote when devkit #1303 failed."""

from __future__ import annotations

import json
from pathlib import Path

import acceptance as ac
import harness_triage
import pytest
from support import load_script

measure = load_script("checks/owed_step_shown.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "owed-step-shown.toml"
STEP = "power on pc-b and let it rejoin the tailnet"
REGISTRY = '[settings]\n"devkit.dashboardHost" = "pc-b"\n'


def status(*online: bool) -> str:
    peers = {str(i): {"HostName": "PC-B", "Online": on} for i, on in enumerate(online)}
    return json.dumps({"Peer": peers})


def run(monkeypatch, tmp_path, capsys, triage: str | None, pages: list[dict]) -> dict[str, str]:
    (tmp_path / "projects.toml").write_text(REGISTRY, encoding="utf-8")
    said = {"tailscale": status(False)}
    monkeypatch.setattr(measure, "said_by", lambda argv: said.get(argv[0], triage))
    monkeypatch.setattr(measure, "page_state", lambda: pages.pop(0) if pages[1:] else pages[0])
    monkeypatch.setattr(measure.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(measure, "SETTLE", 0.05)
    assert measure.main(["x", str(tmp_path)]) == 0
    return dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())


def triage_report() -> str:
    """The report `harness_triage.py` really writes for a PC that is off."""
    line = (
        "2026-12-25T20:00:00+00:00\tevent=fix-pass-finding\tproject=devkit\tagent=claude"
        f"\tdetail=collector x has stopped -- {harness_triage.PERSON_STEP} {STEP}"
    )
    return harness_triage.render(harness_triage.read_items(line))


def test_the_step_is_read_off_the_real_triage_report():
    assert measure.owed(triage_report()) == {STEP}


def test_a_page_that_does_not_answer_shows_no_step(monkeypatch, tmp_path, capsys):
    """2026-12-25 on desktop-900mt6f: 503, with the step on the ledger."""
    found = run(monkeypatch, tmp_path, capsys, triage_report(), [{}])
    assert found == {
        "page_answers": "0",
        "owed_steps": "1",
        "owed_steps_not_shown": "1",
        "dashboard_host_off": "1",
    }


def test_a_page_still_reading_is_read_again(monkeypatch, tmp_path, capsys):
    full = {"passes": {"person": [{"step": STEP}]}}
    found = run(monkeypatch, tmp_path, capsys, triage_report(), [{"partial": True}, full])
    assert found["page_answers"] == "1" and found["owed_steps_not_shown"] == "0"


def test_an_unread_ledger_leaves_the_bound_value_out(monkeypatch, tmp_path, capsys):
    found = run(monkeypatch, tmp_path, capsys, None, [{"passes": {}}])
    assert "owed_steps_not_shown" not in found


@pytest.mark.parametrize(
    ("said", "off"),
    [(status(False), True), (status(True), False), (status(False, True), False), ("", False)],
)
def test_host_off_needs_every_node_of_that_name_offline(said, off):
    assert measure.host_off(REGISTRY, said) is off


def test_the_check_bounds_what_the_measure_prints():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == {"page_answers", "owed_steps_not_shown"}
