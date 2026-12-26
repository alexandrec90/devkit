"""checks/collector_listed.py: is a project's collector on the dashboard, on or off?"""

from __future__ import annotations

from support import load_script

dash = load_script("scripts/devkit_dashboard.py")
measure = load_script("checks/collector_listed.py")

PCS = [{"host": "pc-a"}, {"host": "pc-b"}]
OFF: dict = {"pc-a": {}, "pc-b": {}}


def page(told: dict, *projects: str, host: str = "pc-a") -> dict:
    """The page's data as the dashboard really builds it."""
    declared = [
        dash.collectors_config.Collector(project=p, service="worker", host=host) for p in projects
    ]
    return {"collectors": dash.collectors_view(declared, [], told, PCS)}


def run(monkeypatch, capsys, *pages: dict) -> dict[str, str]:
    left = list(pages)
    monkeypatch.setattr(measure, "page_state", lambda: left.pop(0) if left[1:] else left[0])
    monkeypatch.setattr(measure.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(measure, "SETTLE", 0.05)
    assert measure.main(["x", "d2-trader", "pc-a"]) == 0
    return dict(line.split(" = ") for line in capsys.readouterr().out.splitlines())


def test_a_collector_that_never_ran_anywhere_is_listed_and_can_be_turned_on():
    assert measure.measured(page(OFF, "d2-trader"), "d2-trader", "pc-a") == {
        "collector_listed": 1,
        "pcs_to_choose": 1,
        "wrong_pcs_offered": 0,
        "collector_on": 0,
        "pcs_not_reported": 0,
    }


def test_a_pc_without_its_data_must_not_be_offered():
    found = measure.measured(page(OFF, "d2-trader", host=""), "d2-trader", "pc-a")
    assert (found["pcs_to_choose"], found["wrong_pcs_offered"]) == (2, 1)


def test_one_that_runs_is_on():
    told = {"pc-a": {"d2-trader": "run"}, "pc-b": {}}
    assert measure.measured(page(told, "d2-trader"), "d2-trader", "pc-a")["collector_on"] == 1


def test_an_undeclared_one_is_not_listed(monkeypatch, capsys):
    """2026-12-25: the page listed the other collectors and not this one."""
    found = run(monkeypatch, capsys, page(OFF, "ibkr_trader"))
    assert found["collector_listed"] == "0" and found["pcs_to_choose"] == "0"


def test_a_page_that_does_not_answer_lists_nothing(monkeypatch, capsys):
    assert run(monkeypatch, capsys, {})["collector_listed"] == "0"


def test_a_page_still_reading_is_read_again(monkeypatch, capsys):
    reading = {"collectors": {"pending": True}}
    found = run(monkeypatch, capsys, reading, page(OFF, "d2-trader"))
    assert found["collector_listed"] == "1"


def test_an_unreachable_port_is_no_data(monkeypatch):
    class Refused:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args):
            raise ConnectionRefusedError

        def close(self):
            pass

    monkeypatch.setattr(measure.http.client, "HTTPConnection", Refused)
    assert measure.page_state() == {}
