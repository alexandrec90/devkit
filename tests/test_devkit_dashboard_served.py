"""devkit's dashboard as served: end to end, and how fast, over real HTTP.

The unit half (`test_devkit_dashboard.py`) pins each section's verdicts. This pins the
page a person opens, in two kinds `.claude/rules/dashboards.md` asks of every dashboard:

- `dashboard_e2e`: what it serves at each path, that the state it hands over is the one
  the page draws, and that a page opened before the first full read still draws and then
  fills in.
- `dashboard_perf`: every request answers within `[dashboard] budget_ms` of
  `.devkit.toml`, **while a full read is still running** -- the property that a request
  hands over what the worker computed and never computes itself.

Each runs twice: in process over a stand-in read that takes as long as the test says,
in CI; and, marked `local`, as `scripts/devkit_dashboard.py` itself on this workstation
over its real logs and scheduler, whose full read takes seconds.
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterator
from http.server import ThreadingHTTPServer

import pytest
from support import REPO_ROOT, load_script

dash = load_script("scripts/devkit_dashboard.py")
dt = load_script("scripts/hooks/dashboard_tests.py")

# What the page reads off the state: each is a section it draws.
SECTIONS = (
    "generated",
    "host",
    "partial",
    "passes",
    "fixers",
    "ledger",
    "jobs",
    "dashboards",
    "qa",
    "changes",
    "collectors",
    "controls",
    "overall",
)
# How long the real script may take to listen, and then to finish its first full read.
LISTEN_SECONDS = 60
SETTLE_SECONDS = 180
# The paths a page load requests, each held to the budget.
TIMED = ("/", "/api/state", "/healthz")
BUDGET = dt.budget_seconds(REPO_ROOT)


def get(url: str) -> tuple[int, bytes]:
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=10)
    try:
        connection.request("GET", parts.path + (f"?{parts.query}" if parts.query else ""))
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def state_at(base: str) -> dict:
    status, body = get(base + "/api/state")
    assert status == 200
    return json.loads(body)


def full_state(slow: bool) -> dict:
    """A snapshot's shape, every section present; `partial` while the slow ones are pending."""
    state = {
        "generated": "2026-12-02T12:00:00Z",
        "host": "pc",
        "partial": slow,
        "passes": {"state": "ok"},
        "fixers": dict(dash.PENDING) if slow else {"sessions": [], "days": []},
        "ledger": {"open_count": 0, "days": []},
        "jobs": dict(dash.PENDING) if slow else [],
        "dashboards": {"dashboards": [], "notes": []},
        "qa": {"projects": [], "reports": []},
        "changes": dict(dash.PENDING) if slow else {"projects": [], "changes": [], "attention": 0},
        "machines": [{"host": "pc", "here": True}],
        "collectors": {
            "collectors": [{"project": "lake", "handoff": True, "runs_on": [], "stopped_on": []}],
            "hosts": ["pc"],
            "blind": [],
            "notes": [],
        },
    }
    state["overall"] = dash.overall(state)
    return state


@pytest.fixture
def served() -> Iterator[tuple[str, threading.Event]]:
    """The real handler and `State`, whose full read waits for the event it hands back."""
    release = threading.Event()
    state = dash.State(
        lambda: release.wait(30) and full_state(slow=False), quick=lambda: full_state(slow=True)
    )
    state.prime()
    server = ThreadingHTTPServer(("127.0.0.1", 0), dash.handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", release
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.dashboard_e2e
def test_the_page_is_the_dashboard_and_reads_the_state_it_is_served(served):
    base, _release = served
    status, body = get(base + "/")
    page = body.decode("utf-8")
    assert status == 200 and page.startswith("<!doctype html>")
    assert 'fetch("/api/state"' in page
    for element in ('id="overall"', 'id="jobs"', 'id="fixers"', 'id="refresh"'):
        assert element in page, element
    assert get(base + "/index.html")[1] == body
    assert get(base + "/healthz") == (200, b"ok")
    assert get(base + "/missing")[0] == 404


@pytest.mark.dashboard_e2e
def test_a_page_opened_before_the_first_full_read_draws_then_fills_in(served):
    base, release = served
    early = state_at(base)
    assert set(SECTIONS) <= set(early)
    assert early["partial"] is True and early["jobs"] == dash.PENDING
    release.set()
    deadline = time.monotonic() + 10
    state = early
    while state["partial"] and time.monotonic() < deadline:
        time.sleep(0.05)
        state = state_at(base)
    assert state["partial"] is False and state["jobs"] == []


@pytest.mark.dashboard_e2e
def test_refresh_answers_with_what_it_has_and_a_new_read_follows(served):
    base, release = served
    release.set()
    deadline = time.monotonic() + 10
    while state_at(base)["partial"] and time.monotonic() < deadline:
        time.sleep(0.05)
    status, body = get(base + "/api/state?fresh=1")
    assert status == 200 and json.loads(body)["partial"] is False


@pytest.mark.dashboard_perf
def test_every_request_is_within_budget_while_a_full_read_runs(served):
    """The full read is held for the whole test, as a slow scheduler would hold it: a
    request that waited on it would take the fixture's 30 s, not milliseconds."""
    base, _release = served
    for path in TIMED:
        said = dt.too_slow(base + path, BUDGET)
        assert not said, said
    assert state_at(base)["partial"] is True, "the read was still running throughout"


@pytest.mark.dashboard_perf
def test_a_refresh_request_does_not_wait_for_the_read_it_asks_for(served):
    base, _release = served
    said = dt.too_slow(base + "/api/state?fresh=1", BUDGET)
    assert not said, said


# --- the controls: a request starts one and returns -------------------------------------

ctl = load_script("scripts/dashboard_controls.py")


def post(base: str, path: str, body: dict, token: str) -> tuple[int, dict, float]:
    """`(status, body, seconds)` of one control request, as the page sends it."""
    parts = urllib.parse.urlsplit(base)
    connection = http.client.HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=10)
    started = time.monotonic()
    try:
        connection.request(
            "POST",
            path,
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", ctl.TOKEN_HEADER: token},
        )
        response = connection.getresponse()
        answer = json.loads(response.read() or b"{}")
        return response.status, answer, time.monotonic() - started
    finally:
        connection.close()


@pytest.fixture
def controlled(monkeypatch, tmp_path) -> Iterator[tuple[str, str, threading.Event]]:
    """The real handler with real `Controls`, whose one command waits for the event it
    hands back, as a collector's move waits on its export."""
    release = threading.Event()

    def run(_argv, _timeout):
        release.wait(30)
        return 0, "done"

    monkeypatch.setattr(ctl.sweep, "console_python", lambda: sys.executable)
    state = dash.State(lambda: full_state(slow=False))
    state.prime()
    controls = ctl.Controls(
        lambda: ctl.known_from(state.get()),
        run=run,
        here="pc",
        facts=ctl.fleet.fleet_ssh.Known,
        log=tmp_path / "controls.jsonl",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), dash.handler(state, controls=controls))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", controls.token, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.dashboard_e2e
def test_a_control_from_the_page_runs_and_its_end_shows_in_the_state(controlled):
    base, token, release = controlled
    status, page = get(base + "/")
    assert status == 200 and token.encode() in page
    ask = {"kind": "collector", "name": "lake", "host": "pc"}
    status, said, _seconds = post(base, ctl.CONTROL_PATH, ask, token)
    assert status == 202 and said["doing"] == "collectors.py run-here lake on pc"
    assert state_at(base)["controls"][0]["state"] == ctl.RUNNING
    release.set()
    deadline = time.monotonic() + 10
    while state_at(base)["controls"][0]["state"] == ctl.RUNNING and time.monotonic() < deadline:
        time.sleep(0.05)
    assert state_at(base)["controls"][0]["state"] == ctl.DONE


@pytest.mark.dashboard_perf
def test_a_control_request_and_every_read_are_within_budget_while_it_runs(controlled):
    """The control's command is held for the whole test: a request that waited on it
    would take the fixture's 30 s, not milliseconds."""
    base, token, _release = controlled
    ask = {"kind": "collector", "name": "lake", "host": "pc"}
    status, _said, seconds = post(base, ctl.CONTROL_PATH, ask, token)
    assert status == 202 and seconds <= BUDGET, f"POST {ctl.CONTROL_PATH} took {seconds:.3f}s"
    for path in TIMED:
        said = dt.too_slow(base + path, BUDGET)
        assert not said, said
    assert state_at(base)["controls"][0]["state"] == ctl.RUNNING, "it ran throughout"


# --- the real script on this workstation ------------------------------------------------


@pytest.fixture
def running() -> Iterator[str]:
    """`scripts/devkit_dashboard.py --port N`, as the gateway runs it on a wake."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "scripts" / "devkit_dashboard.py"), "--port", str(port)],
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + LISTEN_SECONDS
        while not dt.timed_get(base + "/healthz", 2).ok:
            if process.poll() is not None:
                pytest.fail(f"devkit_dashboard.py exited ({process.returncode}) before serving")
            if time.monotonic() > deadline:
                pytest.fail(f"devkit_dashboard.py not serving after {LISTEN_SECONDS}s")
            time.sleep(0.2)
        yield base
    finally:
        process.kill()
        process.wait(10)


@pytest.mark.local
@pytest.mark.dashboard_perf
def test_the_real_dashboard_answers_within_budget_from_its_first_request(running):
    """Timed straight after it listens, while its first full read of this machine --
    seconds of scheduler query and transcripts -- is still under way."""
    for path in TIMED:
        said = dt.too_slow(running + path, BUDGET)
        assert not said, said


@pytest.mark.local
@pytest.mark.dashboard_e2e
def test_the_real_dashboard_serves_every_section_and_finishes_reading(running):
    early = state_at(running)
    assert set(SECTIONS) <= set(early), sorted(set(SECTIONS) - set(early))
    deadline = time.monotonic() + SETTLE_SECONDS
    state = early
    while state["partial"] and time.monotonic() < deadline:
        time.sleep(1)
        state = state_at(running)
    assert state["partial"] is False, f"no full read within {SETTLE_SECONDS}s"
    assert not state.get("worker_error"), state.get("worker_error")
    for name in ("passes", "fixers", "ledger", "jobs", "dashboards", "qa", "changes", "collectors"):
        section = state[name]
        assert not (isinstance(section, dict) and "error" in section), f"{name}: {section}"
