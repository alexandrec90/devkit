"""checks/dashboard_gateway_current.py: the measure robo QA wrote when devkit #1314 failed."""

from __future__ import annotations

import datetime as dt
import functools
import json
import socket
import threading
from pathlib import Path

import acceptance as ac
import dashboards
import pytest
from support import load_script

measure = load_script("checks/dashboard_gateway_current.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "dashboard-gateway-current.toml"
# A fixed time, handed to `main` as its clock: against the real one, a reading grew by however
# long the suite took to get here (3.39 h for 3 h, half an hour into a Medium Tier run).
NOW = dt.datetime(2026, 1, 15, 12, tzinfo=dt.UTC).astimezone()


def ago(hours: float) -> dt.datetime:
    return NOW - dt.timedelta(hours=hours)


def by_name(old: str, new: str) -> bool:
    """A commit's first letter stands for the gateway code it holds."""
    return old[0] != new[0]


def test_moves_read_the_reflog_oldest_first():
    log = "HEAD@{2026-12-25T21:46:00-05:00} bbb\nHEAD@{2026-12-25T21:00:00-05:00} aaa\nnoise\n"
    assert [sha for _stamp, sha in measure.moves(log)] == ["aaa", "bbb"]


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([(9, "a1")], None),
        ([(9, "a1"), (3, "a2")], None),  # a merge that changed none of its files
        ([(9, "a1"), (4, "a2"), (3, "b1"), (1, "b2")], 3),  # from the first that did
        ([(9, "a1"), (3, "b1"), (1, "a2")], None),  # and back again
        ([(3, "a1"), (1, "b1")], 1),  # a reflog that starts after the gateway did
        ([], None),
    ],
)
def test_the_code_is_replaced_from_the_first_move_that_changed_it(history, expected):
    moves = [(ago(hours), sha) for hours, sha in history]
    found = measure.replaced_at(moves, ago(5), by_name)
    assert found == (None if expected is None else ago(expected))


def test_a_gateway_nobody_recorded_is_not_running(tmp_path):
    assert measure.started_at(tmp_path) is None


@pytest.mark.parametrize(("installed", "hours"), [(None, 3), (1, 1)])
def test_the_numbers_it_prints_are_the_ones_the_check_bounds(
    monkeypatch, capsys, tmp_path, installed, hours
):
    since = "" if installed is None else ago(installed).isoformat()
    log = "\n".join(
        f"HEAD@{{{ago(when).isoformat()}}} {sha}" for when, sha in ((3, "b1"), (9, "a1"))
    )

    def said(args, _cwd):
        return log if args[0] == "reflog" else "scripts/dashboards.py" * by_name(args[2], args[3])

    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", since)
    monkeypatch.setattr(measure, "started_at", lambda _checkout: ago(5))
    monkeypatch.setattr(measure, "gateway_files", lambda _checkout: [])
    monkeypatch.setattr(measure, "git_said", said)
    monkeypatch.setattr(measure, "starting_tab", lambda *_: ("photolab", "photolab (starting)"))
    (tmp_path / "logs").mkdir()
    (tmp_path / measure.LOG).write_text(
        f"{ago(6).isoformat()} {measure.IN_USE}\n{ago(5).isoformat()} {measure.HANDS_OVER}\n",
        encoding="utf-8",
    )
    assert measure.main(["x", str(tmp_path)], lambda: NOW) == 0
    printed = ac.readings(capsys.readouterr().out)
    assert printed == {
        "gateways_running": 1,
        "hours_on_replaced_code": hours,
        "starting_tabs_mistitled": 0,
        "longest_awake_handover_hours": 1 if installed is None else 0,  # before the install
        "awake_handovers": 1,
    }
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == set(printed)
    assert check.case == "awake_handovers"


@pytest.mark.parametrize(
    ("tab", "mistitled", "handovers"),
    [
        (("photolab", "photolab (starting)"), 0, 1),
        (("photolab", "Starting photolab"), 1, 1),  # the symptom
        (None, 0, 0),  # every dashboard awake: nothing was looked at, so nothing passes
    ],
)
def test_the_waking_tab_is_judged_and_waited_for(monkeypatch, tmp_path, tab, mistitled, handovers):
    monkeypatch.delenv("DEVKIT_ACCEPTANCE_SINCE", raising=False)
    monkeypatch.setattr(measure, "code_replaced_at", lambda *_: None)
    monkeypatch.setattr(measure, "starting_tab", lambda *_: tab)
    monkeypatch.setattr(measure, "awake_handovers", lambda *_: [(ago(1), 1.0)])
    found = measure.measured(tmp_path, ago(5), NOW)
    assert (found["starting_tabs_mistitled"], found["awake_handovers"]) == (mistitled, handovers)


def test_a_git_that_fails_is_no_reading(tmp_path):
    with pytest.raises(SystemExit, match="git diff"):
        measure.git_said(["diff", "--name-only", "a" * 40, "b" * 40], tmp_path)


def test_only_a_merge_first_seen_in_use_is_an_awake_handover():
    log = "\n".join(
        f"2026-12-27T{stamp}:00-05:00 {said}"
        for stamp, said in [
            ("01:00", measure.HANDS_OVER),  # nothing was awake: it went at once
            ("01:33", measure.IN_USE),
            ("02:33", measure.HANDS_OVER),
            ("03:00", "devkit: awake on 1 after 2s"),
            ("04:00", measure.IN_USE),  # still waiting
        ]
    )
    [(at, hours)] = measure.awake_handovers(f"noise\n{log}", lambda *_: False)
    assert (at, hours) == (measure.when("2026-12-27T02:33:00-05:00"), 1.0)


@pytest.mark.parametrize(
    ("moves", "waited"),
    [
        ([(9, "a1"), (4, "b1"), (3, "a2"), (2, "b2")], 1.0),  # reverted, and landed again
        ([(9, "a1"), (4, "b1"), (3, "c1"), (2, "b2")], 3.0),  # never the old code: one wait
        ([(9, "a1"), (4, "b1"), (1.5, "a2")], 3.0),  # back only after it was seen again
        ([(4, "b1"), (3, "a2"), (2, "b2")], 3.0),  # what the gateway ran is not known
    ],
)
def test_a_merge_seen_twice_is_one_wait_unless_git_shows_it_reverted(
    monkeypatch, tmp_path, moves, waited
):
    """2026-12-28: #1419 was reverted and landed again, and an hour's wait read as 2.1."""
    history = [(ago(hours), sha) for hours, sha in moves]
    monkeypatch.setattr(measure, "code_history", lambda _checkout: (history, by_name))
    said = [
        (5, "gateway 3844 starting"),
        (4, measure.IN_USE),
        (2, measure.IN_USE),
        (1, measure.HANDS_OVER),
    ]
    log = "\n".join(f"{ago(hours).isoformat()} {line}" for hours, line in said)
    reverted = functools.partial(measure.taken_back, tmp_path)
    assert measure.awake_handovers(log, reverted) == [(ago(1), waited)]
    # With no start in the log, nothing says what the gateway ran.
    unstarted = log.partition("\n")[2]
    assert measure.awake_handovers(unstarted, reverted) == [(ago(1), 3.0)]


def test_the_lines_it_reads_are_the_ones_the_gateway_logs():
    assert dashboards.HANDOVER_LINE == measure.HANDS_OVER
    source = Path(dashboards.__file__).read_text(encoding="utf-8")
    assert f'"{measure.IN_USE}"' in source
    assert 'log(f"gateway {os.getpid()} starting")' in source
    assert measure.STARTING.match("gateway 3844 starting")
    assert not measure.STARTING.match("starting the merged gateway")


def test_the_promised_dashboard_is_read_first_and_only_one_asleep_here():
    row = {"url": "http://127.0.0.1:1/", "listening": True, "awake": False, "host": ""}
    rows = {
        "awake": {**row, "awake": True},
        "elsewhere": {**row, "host": "pc-b"},
        "unbound": {**row, "listening": False},
        "d2-trader": row,
        "photolab": row,
    }
    assert [p for p, _ in measure.asleep_here({"dashboards": rows})] == ["photolab", "d2-trader"]
    assert measure.asleep_here({}) == []


def test_the_gateways_own_starting_page_is_read_once_per_gateway(monkeypatch, tmp_path):
    """Through a real socket, answered with the bytes the gateway answers with."""
    (tmp_path / "logs").mkdir()
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}/"

        def answer():
            client, _ = server.accept()
            with client:
                client.recv(65536)
                client.sendall(dashboards.starting_page("photolab"))

        threading.Thread(target=answer, daemon=True).start()
        row = {"url": url, "listening": True, "awake": False}
        (tmp_path / measure.STATE).write_text(
            json.dumps({"pid": 1, "dashboards": {"photolab": row}}), encoding="utf-8"
        )
        assert measure.starting_tab(tmp_path, ago(5)) == ("photolab", "photolab (starting)")
    monkeypatch.setattr(measure, "page_at", lambda _url: (200, "photolab"))
    assert measure.starting_tab(tmp_path, ago(5)) == ("photolab", "photolab (starting)")
    # Another gateway is read afresh, and a dashboard's own page is not the starting page.
    assert measure.starting_tab(tmp_path, ago(1)) is None


def test_a_port_nobody_answers_has_no_page():
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    assert measure.page_at(f"http://127.0.0.1:{port}/") == (0, "")


def test_no_gateway_is_said_as_none_running(monkeypatch, capsys):
    monkeypatch.setattr(measure, "started_at", lambda _checkout: None)
    assert measure.main(["x", "checkout"]) == 0
    assert ac.readings(capsys.readouterr().out)["gateways_running"] == 0
