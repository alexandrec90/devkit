"""checks/table_headers_stay.py: the measure of whether a scrolled table keeps its header."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

measure = load_script("checks/table_headers_stay.py")
dash = load_script("scripts/devkit_dashboard.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "table-headers-stay.toml"
PAGE = b"<!doctype html><body><p>page</p></body></html>"


def seen(table: str, shown: bool = True) -> dict:
    return {"table": table, "shown": shown}


def serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def ask(port: int, method: str, path: str, body: bytes = b"") -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body)
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


@pytest.fixture
def through() -> Iterator[tuple[int, list, threading.Event]]:
    """The measuring server in front of a page that answers every GET with `PAGE`."""

    class Page(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)

    answers: list = []
    done = threading.Event()
    page = serve(Page)
    front = serve(measure.handler(page.server_address[1], answers, done))
    try:
        yield front.server_address[1], answers, done
    finally:
        for server in (front, page):
            server.shutdown()
            server.server_close()


def test_a_header_lost_at_either_window_is_counted():
    said = measure.measured([[seen("jobs"), seen("qa")], [seen("jobs", shown=False)]])
    assert said == {"jobs_table_scrolled": 1, "tables_scrolled": 3, "headers_out_of_sight": 1}


def test_a_page_with_nothing_to_scroll_measured_nothing():
    said = measure.measured([[], []])
    assert said == {"jobs_table_scrolled": 0, "tables_scrolled": 0, "headers_out_of_sight": 0}


def test_every_value_printed_has_a_bound():
    text = CHECK.read_text(encoding="utf-8")
    for name in measure.measured([[], []]):
        assert f"[measure.{name}]" in text


def test_only_the_page_itself_gains_the_script(through):
    port, _answers, _done = through
    page = ask(port, "GET", "/")[1]
    assert page.endswith(b"</script>\n</body></html>") and measure.REPORT.encode() in page
    assert ask(port, "GET", "/api/state") == (200, PAGE)


def test_what_the_script_saw_is_taken_and_no_other_post_is(through):
    port, answers, done = through
    assert ask(port, "POST", "/api/job", b"{}")[0] == 405
    assert not answers and not done.is_set()
    assert ask(port, "POST", measure.REPORT, json.dumps([seen("jobs")]).encode())[0] == 200
    # Set just after the reply goes out, so the reply can be read here first.
    assert done.wait(10) and answers == [[seen("jobs")]]


def test_a_page_that_is_not_there_answers_502():
    gone = serve(BaseHTTPRequestHandler)
    port = gone.server_address[1]
    gone.shutdown()
    gone.server_close()
    front = serve(measure.handler(port, [], threading.Event()))
    try:
        assert ask(front.server_address[1], "GET", "/api/state")[0] == 502
    finally:
        front.shutdown()
        front.server_close()


@pytest.mark.local
@pytest.mark.dashboard_e2e
def test_the_page_keeps_every_header_in_a_real_browser():
    """The page of this checkout over rows of its own, long enough to scroll, at both
    windows: in the narrow one the table is too wide for its box and scrolls sideways."""
    jobs = [{"name": f"job-{i}", "host": "pc", "state": "ok", "runs": []} for i in range(60)]
    state = dash.State(lambda: {"partial": False, "jobs": jobs, "machines": []})
    state.prime()
    server = serve(dash.handler(state))
    try:
        for size in measure.WINDOWS:
            assert seen("jobs") in measure.look(server.server_address[1], size), size
    finally:
        server.shutdown()
        server.server_close()
