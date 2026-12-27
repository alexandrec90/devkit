"""checks/dashboard_tab_titles.py: the measure of whether each dashboard's tab names it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import acceptance as ac
import dashboards
import pytest
from support import load_script

measure = load_script("checks/dashboard_tab_titles.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "dashboard-tab-titles.toml"
URL = "http://127.0.0.1:9100/"
OFF_ERROR = "pc-b, the PC that runs it, is off: power it on"


def verdict(**row: object) -> str:
    """The status line `dashboards.py` really prints for a dashboard in this state."""
    dashboard = dashboards.Dashboard(project="p", port=9100, command=("x",))
    state = {"dashboards": {"p": {"listening": True, **row}}}
    found = measure.ROW.search(dashboards.status_lines([dashboard], state)[0])
    assert found and (found["project"], found["url"]) == ("p", URL)
    return found["said"]


@pytest.mark.parametrize(
    ("row", "off", "want"),
    [
        ({"error": OFF_ERROR}, {"pc-b"}, (True, True)),
        ({"error": OFF_ERROR}, set(), (False, False)),  # back on since
        ({"host": "pc-b"}, {"pc-b"}, (True, True)),
        ({"host": "pc-b"}, set(), (False, False)),
        ({"host": "pc-b", "awake": True, "idleSeconds": 60}, set(), (True, False)),
        ({"host": "pc-b", "awake": True, "idleSeconds": 1700}, set(), (False, False)),
        (
            {"host": "pc-b", "awake": True, "standingIn": True, "idleSeconds": 0},
            {"pc-b"},
            (True, False),
        ),
        ({"awake": True, "idleSeconds": 1700}, set(), (False, False)),
        ({}, set(), (False, False)),
    ],
)
def test_it_knows_which_dashboards_opening_wakes_and_whose_pc_is_off(row, off, want):
    assert measure.state_of(verdict(**row), off) == want


def test_a_tab_is_read_once_its_dashboard_is_awake_as_the_starting_page_waits(monkeypatch):
    titles = iter(["p (starting)", "", "P · Overview"])
    wakes = iter(['{"waking": true}', '{"waking": false, "awake": true}'])
    monkeypatch.setattr(measure, "title_at", lambda _url: next(titles))
    monkeypatch.setattr(measure, "get", lambda *_a: ("application/json", next(wakes)))
    far = measure.time.monotonic() + 60
    assert measure.tab_title(URL, far, lambda _s: None) == "P · Overview"


def test_a_failed_start_ends_offline_and_an_endless_one_still_starting(monkeypatch):
    monkeypatch.setattr(measure, "title_at", lambda _url: "p (starting)")
    monkeypatch.setattr(measure, "get", lambda *_a: ("", '{"waking": false, "error": "no"}'))
    far = measure.time.monotonic() + 60
    assert measure.tab_title(URL, far, lambda _s: None) == "p (offline)"
    assert measure.tab_title(URL, 0, lambda _s: None) == "p (starting)"


def test_a_page_that_never_has_a_title_is_given_up_on(monkeypatch):
    loads: list[str] = []
    monkeypatch.setattr(measure, "title_at", lambda url: loads.append(url) or "")
    assert measure.tab_title(URL, measure.time.monotonic() + 60, lambda _s: None) == ""
    assert len(loads) == measure.TRIES


def test_a_title_is_remembered_for_a_day_and_a_broken_record_is_none(tmp_path):
    record = tmp_path / "titles.json"
    assert measure.remembered(record, 0) == {}
    record.write_text(json.dumps({"p": {"title": "P", "at": 100.0}}), encoding="utf-8")
    assert set(measure.remembered(record, 200.0)) == {"p"}
    assert measure.remembered(record, 100.0 + measure.REMEMBERED) == {}
    record.write_text('{"p": 3}', encoding="utf-8")
    assert measure.remembered(record, 200.0) == {}


def test_each_dashboard_of_another_pc_is_opened_with_that_pc_off(tmp_path, monkeypatch):
    """45f29789: the PC that runs most dashboards was on, so no offline tab was tested."""
    declared = [
        dashboards.Dashboard(project="away", port=9100, command=("x",), host="pc-b"),
        dashboards.Dashboard(project="here", port=9101, command=("x",)),
        dashboards.Dashboard(
            project="either", port=9102, command=("x",), host="pc-b", stand_in=True
        ),
    ]
    monkeypatch.setattr(dashboards, "declared", lambda _root: (declared, []))
    monkeypatch.setattr(measure.sys, "path", list(measure.sys.path))
    checkout = Path(__file__).resolve().parents[1]
    assert measure.offline_titles(checkout) == {"away": "away (offline)"}


def test_a_pc_is_off_when_no_node_of_its_name_is_online():
    peers = {"1": {"HostName": "PC-B", "Online": False}, "2": {"HostName": "pc-c", "Online": True}}
    assert measure.hosts_off(json.dumps({"Peer": peers})) == {"pc-b"}
    peers["3"] = {"HostName": "pc-b", "Online": True}
    assert measure.hosts_off(json.dumps({"Peer": peers})) == set()
    assert measure.hosts_off("") == set()


def test_a_title_names_its_project_whatever_the_spelling():
    assert measure.names("Holdings · D2 Trader", "d2-trader")
    assert measure.names("Sports betting · collection", "sports_betting")
    assert not measure.names("", "photolab") and not measure.names("Overview", "photolab")


def test_the_title_is_read_off_a_page_and_never_off_plain_text():
    answers = {
        "/page": ("text/html; charset=utf-8", b"<title>\n a &amp; b </title>"),
        "/text": ("text/plain", b"<title>not a page</title>"),
        "/bare": ("text/html", b"<p>no title</p>"),
    }

    class Pages(BaseHTTPRequestHandler):
        def do_GET(self):
            kind, body = answers[self.path]
            self.send_response(503)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert [measure.title_at(base + path) for path in answers] == ["a & b", "", ""]
    finally:
        server.shutdown()
        server.server_close()
    assert measure.title_at(base + "/page") == "", "nothing listening"


@pytest.mark.parametrize(
    ("title", "unnamed", "silent"),
    [("", 2, 2), ("p", 0, 2), ("p (offline)", 0, 0)],
)
def test_the_numbers_it_prints_are_the_ones_the_check_bounds(
    monkeypatch, capsys, tmp_path, title, unnamed, silent
):
    """Its PC really is off, so its tab is read as it stands and as rehearsed."""
    status = json.dumps({"Peer": {"1": {"HostName": "pc-b", "Online": False}}})
    line = f"p {URL} {verdict(error=OFF_ERROR)}\n"
    monkeypatch.setattr(measure, "said_by", lambda argv: status if argv[0] == "tailscale" else line)
    monkeypatch.setattr(measure, "tab_title", lambda _url, _deadline: title)
    monkeypatch.setattr(measure, "offline_titles", lambda _checkout: {"p": title})
    assert measure.main(["x", str(tmp_path)]) == 0
    printed = ac.readings(capsys.readouterr().out)
    assert (printed["tabs_checked"], printed["offline_tabs_checked"]) == (1, 2)
    assert printed["tabs_not_naming_their_project"] == unnamed
    assert printed["offline_tabs_not_saying_so"] == silent
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems
    assert {bound.name for bound in check.bounds} == set(printed)


@pytest.mark.parametrize(
    ("title", "loads", "unchecked"), [("P", 1, 0), ("Overview", 2, 0), ("p (starting)", 2, 1)]
)
def test_only_a_good_title_is_not_read_again_and_an_unread_one_is_counted(
    monkeypatch, capsys, tmp_path, title, loads, unchecked
):
    opened: list[str] = []
    line = f"p {URL} {verdict(host='pc-b')}\n"
    monkeypatch.setattr(measure, "said_by", lambda argv: "" if argv[0] == "tailscale" else line)
    monkeypatch.setattr(measure, "tab_title", lambda url, _deadline: opened.append(url) or title)
    monkeypatch.setattr(measure, "offline_titles", lambda _checkout: {})
    for _run in range(2):
        assert measure.main(["x", str(tmp_path)]) == 0
        printed = ac.readings(capsys.readouterr().out)
        assert printed["dashboards_not_checked"] == unchecked
        assert printed["tabs_checked"] == 1 - unchecked
    assert len(opened) == loads


def test_a_tree_measures_its_own_code_and_keeps_its_record_where_the_jobs_do(
    monkeypatch, capsys, tmp_path
):
    """Kept in a fixer's worktree, the record was always empty and every run woke them all."""
    asked: list[str] = []
    rehearsed: list[Path] = []

    def said_by(argv: list[str]) -> str:
        if argv[0] == "tailscale":
            return ""
        asked.append(argv[1])
        return f"p {URL} {verdict(host='pc-b')}\n"

    monkeypatch.setattr(measure, "said_by", said_by)
    monkeypatch.setattr(measure, "tab_title", lambda _url, _deadline: "P")
    monkeypatch.setattr(measure, "offline_titles", lambda tree: rehearsed.append(tree) or {})
    assert measure.main(["x", str(tmp_path)]) == 0
    capsys.readouterr()
    tree = Path(__file__).resolve().parents[1]
    assert [Path(script) for script in asked] == [tree / "scripts" / "dashboards.py"]
    assert rehearsed == [tree]
    assert set(measure.remembered(tmp_path / measure.RECORD, measure.time.time())) == {"p"}
