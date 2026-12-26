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
SCRIPTS = "http://127.0.0.1:9100" + dashboards.script_runs.SCRIPTS_PATH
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
        ({"error": OFF_ERROR}, {"pc-b"}, (URL, True)),
        ({"error": OFF_ERROR}, set(), ("", False)),  # back on since: no tunnel is opened
        ({"host": "pc-b"}, {"pc-b"}, (URL, True)),
        ({"host": "pc-b"}, set(), ("", False)),
        ({"host": "pc-b", "awake": True, "idleSeconds": 60}, set(), (URL, False)),
        ({"host": "pc-b", "awake": True, "idleSeconds": 1700}, set(), ("", False)),
        (
            {"host": "pc-b", "awake": True, "standingIn": True, "idleSeconds": 0},
            {"pc-b"},
            (URL, False),
        ),
        ({"awake": True, "idleSeconds": 1700}, set(), ("", False)),
        ({}, set(), (SCRIPTS, False)),
    ],
)
def test_it_loads_only_what_wakes_nothing_and_keeps_nothing_awake(row, off, want):
    assert measure.page_to_load(URL, verdict(**row), off) == want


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
    [("", 1, 1), ("p", 0, 1), ("p (offline)", 0, 0)],
)
def test_the_numbers_it_prints_are_the_ones_the_check_bounds(
    monkeypatch, capsys, title, unnamed, silent
):
    status = json.dumps({"Peer": {"1": {"HostName": "pc-b", "Online": False}}})
    line = f"p {URL} {verdict(error=OFF_ERROR)}\n"
    monkeypatch.setattr(
        measure, "said_by", lambda argv: status if argv[0] == "tailscale" else line
    )
    monkeypatch.setattr(measure, "title_at", lambda _url: title)
    assert measure.main(["x", "checkout"]) == 0
    printed = ac.readings(capsys.readouterr().out)
    assert printed["tabs_checked"] == 1
    assert printed["tabs_not_naming_their_project"] == unnamed
    assert printed["offline_tabs_not_saying_so"] == silent
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == set(printed)
