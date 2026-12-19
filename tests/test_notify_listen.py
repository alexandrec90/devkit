"""Tests for `notify-listen.py`, which shows the owner's ntfy alerts as toasts here.

Nothing reaches a network or raises a real toast: the connection, the toast and the
sleep are injected, and each test's `logs/` is a temporary directory.
"""

from __future__ import annotations

import json

import pytest
from support import load_script

listen = load_script("scripts/notify-listen.py")


def line(**event) -> bytes:
    return json.dumps(event).encode() + b"\n"


KEEPALIVE = line(id="k", event="keepalive")
OPEN = line(id="o", event="open")


class FakeResponse:
    def __init__(self, status, lines, error=None):
        self.status = status
        self.lines = list(lines)
        self.error = error

    def readline(self):
        if self.lines:
            return self.lines.pop(0)
        if self.error is not None:
            raise self.error
        return b""


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.requested = []
        self.closed = False

    def request(self, method, url):
        self.requested.append((method, url))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class Opener:
    """Hands out one connection per call, in order, recording where each went."""

    def __init__(self, *connections):
        self.connections = list(connections)
        self.calls = []

    def __call__(self, scheme, netloc, timeout):
        self.calls.append((scheme, netloc, timeout))
        if not self.connections:
            raise OSError("no more connections")
        item = self.connections.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Toasts:
    def __init__(self, ok=True):
        self.ok = ok
        self.shown = []

    def __call__(self, title, body):
        self.shown.append((title, body))
        return self.ok


# --- reading the stream ----------------------------------------------------------


def test_the_stream_path_quotes_the_topic_and_asks_after_the_last_id():
    assert listen.stream_path("", "my topic", "") == "/my%20topic/json"
    assert listen.stream_path("/base/", "t", "abc") == "/base/t/json?since=abc"


def test_a_message_line_becomes_a_message():
    parsed = listen.parse_line(line(id="m1", event="message", title="Gateway", message="down"))
    assert parsed == listen.Message("m1", "Gateway", "down")


def test_a_message_with_no_title_gets_a_plain_one():
    parsed = listen.parse_line(line(id="m1", event="message", message="body"))
    assert parsed == listen.Message("m1", listen.DEFAULT_TITLE, "body")


@pytest.mark.parametrize(
    "raw",
    [KEEPALIVE, OPEN, b"not json\n", b"[1, 2]\n", line(event="message", message="no id")],
    ids=["keepalive", "open", "junk", "not-an-object", "no-id"],
)
def test_anything_but_a_message_is_nothing(raw):
    assert listen.parse_line(raw) is None


def test_the_last_id_survives_a_restart(tmp_path):
    state = tmp_path / "logs" / "notify-listen.json"
    assert listen.load_since(state) == ""
    listen.save_since(state, "m9")
    assert listen.load_since(state) == "m9"


def test_an_unreadable_state_is_a_fresh_start(tmp_path):
    state = tmp_path / "state.json"
    state.write_text("{not json", encoding="utf-8")
    assert listen.load_since(state) == ""
    state.write_text('{"last_id": 3}', encoding="utf-8")
    assert listen.load_since(state) == ""


# --- relaying --------------------------------------------------------------------


def test_each_message_is_toasted_and_remembered():
    toasts, remembered, logged = Toasts(), [], []
    lines = [
        OPEN,
        line(id="a", event="message", title="T1", message="B1"),
        KEEPALIVE,
        line(id="b", event="message", title="T2", message="B2"),
    ]
    shown = listen.relay(lines, toasts, remembered.append, logged.append, lambda: False)
    assert shown == 2
    assert toasts.shown == [("T1", "B1"), ("T2", "B2")]
    assert remembered == ["a", "b"]


def test_a_toast_that_fails_is_logged_and_still_remembered():
    """It would fail the same way on every reconnect; the phone has it regardless."""
    toasts, remembered, logged = Toasts(ok=False), [], []
    lines = [line(id="a", event="message", message="x")]
    assert listen.relay(lines, toasts, remembered.append, logged.append, lambda: False) == 0
    assert remembered == ["a"]
    assert logged == ["toast not shown for a"]


def test_relaying_stops_once_the_code_is_replaced():
    toasts = Toasts()
    lines = [line(id=str(n), event="message", message="x") for n in range(3)]
    listen.relay(lines, toasts, lambda _id: None, lambda _l: None, lambda: True)
    assert len(toasts.shown) == 1


# --- opening the stream ------------------------------------------------------------


def test_the_stream_is_opened_on_the_servers_scheme_and_path():
    connection = FakeConnection(FakeResponse(200, []))
    opener = Opener(connection)
    listen.open_stream("http://ntfy.lan:8080/base", "t", "m1", opener)
    assert opener.calls == [("http", "ntfy.lan:8080", listen.READ_TIMEOUT_SECONDS)]
    assert connection.requested == [("GET", "/base/t/json?since=m1")]


def test_a_server_that_is_not_http_is_refused_before_connecting():
    with pytest.raises(OSError, match="not an http"):
        listen.open_stream("file:///x", "t", "", Opener())


def test_a_refusal_closes_the_connection_and_raises():
    connection = FakeConnection(FakeResponse(403, []))
    with pytest.raises(OSError, match="403"):
        listen.open_stream("https://ntfy.sh", "t", "", Opener(connection))
    assert connection.closed


def test_the_real_connector_picks_the_scheme():
    assert type(listen.connect("http", "example.test", 1.0)).__name__ == "HTTPConnection"
    assert type(listen.connect("https", "example.test", 1.0)).__name__ == "HTTPSConnection"


# --- one connection, start to end ----------------------------------------------------


def listener(tmp_path, opener, toasts, stale=lambda: False):
    logged = []
    made = listen.Listener(
        server="https://ntfy.sh",
        topic="t",
        state=tmp_path / "state.json",
        log=logged.append,
        stale=stale,
        show=toasts,
        opener=opener,
    )
    return made, logged


def test_a_round_relays_and_resumes_after_what_it_showed(tmp_path):
    first = FakeConnection(FakeResponse(200, [line(id="a", event="message", message="x")]))
    second = FakeConnection(FakeResponse(200, []))
    made, _logged = listener(tmp_path, Opener(first, second), Toasts())
    made.one_round()
    made.one_round()
    assert first.requested == [("GET", "/t/json")]
    assert second.requested == [("GET", "/t/json?since=a")]
    assert first.closed and second.closed
    assert made.failures == 0


def test_a_link_that_cannot_be_had_is_counted_and_backs_off(tmp_path):
    made, logged = listener(tmp_path, Opener(OSError("down"), OSError("down")), Toasts())
    made.one_round()
    assert made.pause() == listen.BACKOFF_SECONDS[1]
    made.one_round()
    assert made.failures == 2
    assert "cannot follow the topic: OSError: down" in logged


def test_a_stream_that_breaks_is_counted_and_closed(tmp_path):
    connection = FakeConnection(FakeResponse(200, [KEEPALIVE], error=TimeoutError("quiet")))
    made, logged = listener(tmp_path, Opener(connection), Toasts())
    made.one_round()
    assert made.failures == 1
    assert connection.closed
    assert any(entry.startswith("stream broke: TimeoutError") for entry in logged)


def test_the_backoff_tops_out():
    made = listen.Listener("s", "t", None, print, lambda: False, failures=99)
    assert made.pause() == listen.BACKOFF_SECONDS[-1]


# --- the job --------------------------------------------------------------------------


def test_any_pc_but_the_workstation_exits_at_once(tmp_path):
    def never(*_args):
        raise AssertionError("connected on a worker")

    wiring = listen.Wiring(role=lambda: "worker", lookup=lambda _n: "t", opener=never)
    assert listen.run(tmp_path, wiring) == 0
    assert "not the workstation" in (tmp_path / listen.ARTIFACT).read_text(encoding="utf-8")


def test_no_topic_exits_at_once_and_says_so(tmp_path):
    def never(*_args):
        raise AssertionError("connected with no topic")

    wiring = listen.Wiring(role=lambda: "workstation", lookup=lambda _n: "", opener=never)
    assert listen.run(tmp_path, wiring) == 0
    assert "DEVKIT_NTFY_TOPIC is not set" in (tmp_path / listen.ARTIFACT).read_text(
        encoding="utf-8"
    )


def test_the_job_reconnects_after_a_pause(tmp_path):
    slept = []
    opener = Opener(FakeConnection(FakeResponse(200, [])), FakeConnection(FakeResponse(200, [])))
    lookup = {"DEVKIT_NTFY_TOPIC": "t"}.get
    wiring = listen.Wiring(
        role=lambda: "workstation",
        lookup=lambda name: lookup(name, ""),
        sleep=slept.append,
        show=Toasts(),
        opener=opener,
        own_code=(),
    )
    code = listen.run(tmp_path, wiring, rounds=2)
    assert code == 0
    assert len(opener.calls) == 2
    assert slept == [listen.BACKOFF_SECONDS[0]] * 2


def test_the_job_stops_when_merged_code_replaces_it(tmp_path):
    own = tmp_path / "own.py"
    own.write_text("v1", encoding="utf-8")

    class Replacing(Opener):
        def __call__(self, scheme, netloc, timeout):
            own.write_text("v2", encoding="utf-8")
            return super().__call__(scheme, netloc, timeout)

    slept = []
    wiring = listen.Wiring(
        role=lambda: "workstation",
        lookup=lambda name: "t" if name == "DEVKIT_NTFY_TOPIC" else "",
        sleep=slept.append,
        show=Toasts(),
        opener=Replacing(FakeConnection(FakeResponse(200, []))),
        own_code=(own,),
    )
    code = listen.run(tmp_path, wiring, rounds=5)
    assert code == listen.resident.RESTART_EXIT  # the supervisor starts the merged one
    assert slept == []
    log = (tmp_path / listen.ARTIFACT).read_text(encoding="utf-8").splitlines()
    assert [line.partition(" ")[2] for line in (log[0], log[-1])] == [
        listen.STARTING,
        listen.HANDOVER_LINE,
    ]


def test_the_lines_end_where_the_stream_does():
    assert list(listen.lines_of(FakeResponse(200, [OPEN, KEEPALIVE]))) == [OPEN, KEEPALIVE]


def test_main_listen_runs_the_listener_in_this_checkout(monkeypatch):
    seen = []
    monkeypatch.setattr(listen, "run", lambda root, *_rest: seen.append(root) or 0)
    assert listen.main(["listen"]) == 0
    assert seen == [listen.REPO_ROOT]


def test_main_bare_supervises_the_listener_in_this_checkout(monkeypatch):
    seen = []
    monkeypatch.setattr(listen, "supervised", lambda root: seen.append(root) or 0)
    assert listen.main([]) == 0
    assert seen == [listen.REPO_ROOT]


def test_supervised_runs_listen_under_the_supervisor_in_a_job(tmp_path, monkeypatch):
    monkeypatch.setattr(listen.resident, "die_with_me", lambda: "no job objects here")
    handed = []
    monkeypatch.setattr(
        listen.resident, "supervise", lambda name, log, argv: handed.append((name, argv)) or 0
    )
    assert listen.supervised(tmp_path) == 0
    script = listen.Path(listen.__file__).resolve()
    assert handed == [("listener", listen.resident.child_argv(script, "listen"))]
    log = (tmp_path / listen.ARTIFACT).read_text(encoding="utf-8")
    assert "may outlive this supervisor: no job objects here" in log


def test_main_gaps_reads_the_listeners_handovers(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(listen, "REPO_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / listen.ARTIFACT).write_text(
        f"2026-12-18T22:04:14-05:00 {listen.HANDOVER_LINE}\n"
        "2026-12-18T22:04:15-05:00 following the topic after x\n"
        f"2026-12-18T22:04:16-05:00 {listen.STARTING}\n",
        encoding="utf-8",
    )
    assert listen.main(["gaps"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "notify_restarts = 1",
        "notify_longest_gap_seconds = 2",
    ]


def test_the_log_starts_over_past_its_limit(tmp_path):
    path = tmp_path / "logs" / "x.log"
    log = listen.Log(path, limit=10)
    log("first line, long enough")
    log("second")
    text = path.read_text(encoding="utf-8")
    assert "second" in text and "first" not in text


def test_the_fingerprint_moves_with_any_files_bytes(tmp_path):
    a = tmp_path / "a.py"
    a.write_text("1", encoding="utf-8")
    before = listen.fingerprint((a, tmp_path / "missing.py"))
    a.write_text("2", encoding="utf-8")
    assert listen.fingerprint((a, tmp_path / "missing.py")) != before
