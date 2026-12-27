"""`dashboard_controls.py`: switching a job and placing a collector from devkit's dashboard.

Pinned here: a request is turned into only the command a person would type, on the PC
it concerns, and only for a name the dashboard's latest read showed; anything else is
refused with why. A request starts a control and returns, and the control's end is
recorded, logged and followed by a fresh read. The served half, over real HTTP, is in
`tests/test_devkit_dashboard_served.py`.
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from support import load_script

ctl = load_script("scripts/dashboard_controls.py")
dash = load_script("scripts/devkit_dashboard.py")

HERE = "pc-a"


def known(**overrides):
    base = {
        "jobs": frozenset({("pc-a", "devkit-fix-pass"), ("pc-b", "devkit-ship")}),
        "hosts": frozenset({"pc-a", "pc-b", "pc-c"}),
        "collectors": {
            "lake": ctl.Placement("lake", handoff=True, runs_on=("pc-b",)),
            "scraper": ctl.Placement("scraper", handoff=False, runs_on=("pc-a",)),
            "quiet": ctl.Placement("quiet", handoff=True),
            "twice": ctl.Placement("twice", handoff=True, runs_on=("pc-a", "pc-b")),
        },
        "blind": (),
    }
    return ctl.Known(**{**base, **overrides})


def steps_of(ask, facts=None):
    steps, why = ctl.plan(ask, facts or known())
    assert not why, why
    return [(s.host, s.script, s.args) for s in steps]


def refusal_of(ask, facts=None):
    steps, why = ctl.plan(ask, facts or known())
    assert not steps and why
    return why


# --- parsing a request ------------------------------------------------------------------


def test_a_job_request_names_the_pc_and_says_on_or_off():
    body = json.dumps({"kind": "job", "name": "devkit-ship", "host": "pc-b", "on": False})
    assert ctl.parse(body.encode()) == ctl.Ask("job", "devkit-ship", "pc-b", False)


def test_a_collector_request_names_a_pc_or_none_for_off():
    body = json.dumps({"kind": "collector", "name": "lake", "host": ""})
    assert ctl.parse(body.encode()) == ctl.Ask("collector", "lake", "")
    assert ctl.parse(b'{"kind": "collector", "name": "lake"}') == ctl.Ask("collector", "lake", "")


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (b"not json", "not JSON"),
        (b"[]", "not a JSON object"),
        (b'{"kind": "shell", "name": "x"}', "`kind`"),
        (b'{"kind": "job", "name": ""}', "`name`"),
        (b'{"kind": "job", "name": "devkit-x", "host": 3}', "`host`"),
        (b'{"kind": "job", "name": "devkit-x", "on": true}', "names the PC"),
        (b'{"kind": "job", "name": "devkit-x", "host": "pc-a", "on": "yes"}', "`on`"),
    ],
)
def test_a_malformed_request_says_what_is_wrong(body, said):
    why = ctl.parse(body)
    assert isinstance(why, str) and said in why


# --- what the latest read showed --------------------------------------------------------


def test_only_devkit_jobs_a_pc_reported_get_a_switch():
    rows = [
        {"name": "devkit-ship", "kind": "job", "enabled": True, "host": "pc-a"},
        {"name": "devkit-ship", "kind": "job", "enabled": False, "host": "pc-b"},
        {"name": "collector: lake", "kind": "collector", "enabled": True, "host": "pc-a"},
        {"name": "scheduler", "kind": "job", "host": "pc-c"},
        {"name": "other-task", "kind": "job", "enabled": True, "host": "pc-a"},
        {"name": "devkit-x", "kind": "job", "enabled": True},
    ]
    facts = ctl.known_from({"jobs": rows})
    assert facts.jobs == {("pc-a", "devkit-ship"), ("pc-b", "devkit-ship")}
    assert [ctl.switchable_job(row) for row in rows] == [True, True, False, False, False, False]


def test_one_control_at_a_time_is_per_job_and_pc_but_per_collector_anywhere():
    assert ctl.key_of(ctl.Ask("job", "devkit-ship", "pc-b", True)) == "job:pc-b/devkit-ship"
    assert ctl.key_of(ctl.Ask("job", "devkit-ship", "pc-a", True)) == "job:pc-a/devkit-ship"
    assert ctl.key_of(ctl.Ask("collector", "lake", "pc-a")) == "collector:lake"
    assert ctl.key_of(ctl.Ask("collector", "lake", "")) == "collector:lake"


def test_plan_hands_each_kind_to_its_own_planner():
    job = ctl.Ask("job", "devkit-ship", "pc-b", False)
    collector = ctl.Ask("collector", "quiet", "pc-c")
    assert ctl.plan(job, known()) == ctl.plan_job(job, known())
    assert ctl.plan(collector, known()) == ctl.plan_collector(collector, known())
    assert ctl.plan_job(job, known())[0][0].script == "harness-switch.py"
    assert ctl.plan_collector(collector, known())[0][0].args == ("run-here", "quiet")


def test_only_pcs_that_answered_the_latest_read_can_be_acted_on():
    machines = [
        {"host": "pc-a", "here": True},
        {"host": "pc-b"},
        {"host": "pc-off", "offline": True},
        {"host": "pc-new", "pending": True},
        {"host": "pc-stale", "error": "ssh exited 255"},
        "not a row",
    ]
    assert ctl.answering(machines) == ["pc-a", "pc-b"]
    assert ctl.known_from({"machines": machines}).hosts == {"pc-a", "pc-b"}
    assert ctl.answering(None) == []


def test_the_collectors_section_becomes_placements():
    state = {
        "collectors": {
            "collectors": [{"project": "lake", "handoff": True, "runs_on": ["pc-b"]}, {}],
            "blind": ["pc-c"],
        }
    }
    facts = ctl.known_from(state)
    assert facts.collectors == {"lake": ctl.Placement("lake", True, ("pc-b",))}
    assert facts.blind == ("pc-c",)
    assert ctl.known_from({"collectors": {"error": "x"}}).collectors == {}


# --- planning: a job's switch -------------------------------------------------------------


def test_a_jobs_switch_is_harness_switch_on_its_own_pc():
    off = ctl.Ask("job", "devkit-ship", "pc-b", False)
    assert steps_of(off) == [("pc-b", "harness-switch.py", ("--off", "--job", "devkit-ship"))]
    on = ctl.Ask("job", "devkit-fix-pass", "pc-a", True)
    assert steps_of(on) == [("pc-a", "harness-switch.py", ("--on", "--job", "devkit-fix-pass"))]


def test_a_job_no_pc_reported_is_refused():
    assert "reported no job" in refusal_of(ctl.Ask("job", "devkit-ship", "pc-a", True))


@pytest.mark.parametrize(
    "ask",
    [
        ctl.Ask("job", "devkit-ship & calc", "pc-b", True),
        ctl.Ask("job", "devkit-ship", "-oProxyCommand=x", True),
        ctl.Ask("collector", "lake;whoami", ""),
    ],
)
def test_a_name_a_shell_would_read_twice_is_refused_even_if_reported(ask):
    """ssh hands its arguments to the far side's shell as one line."""
    facts = known(
        jobs=frozenset({(ask.host, ask.name)}),
        hosts=frozenset({ask.host}),
        collectors={ask.name: ctl.Placement(ask.name, True, ("pc-a",))},
    )
    assert "not a name" in refusal_of(ask, facts)


def test_a_job_on_a_pc_not_answering_now_is_refused():
    facts = known(hosts=frozenset({"pc-a"}))
    assert "not answering" in refusal_of(ctl.Ask("job", "devkit-ship", "pc-b", False), facts)


# --- planning: where a collector runs -----------------------------------------------------


def test_off_stops_it_on_every_pc_that_runs_it():
    assert steps_of(ctl.Ask("collector", "twice", "")) == [
        ("pc-a", "collectors.py", ("stop-here", "twice")),
        ("pc-b", "collectors.py", ("stop-here", "twice")),
    ]
    assert "runs nowhere already" in refusal_of(ctl.Ask("collector", "quiet", ""))


def test_a_pc_chosen_for_one_that_runs_nowhere_runs_it_there():
    assert steps_of(ctl.Ask("collector", "quiet", "pc-c")) == [
        ("pc-c", "collectors.py", ("run-here", "quiet"))
    ]


def test_another_pc_moves_it_from_the_one_that_runs_it_data_and_all():
    assert steps_of(ctl.Ask("collector", "lake", "pc-a")) == [
        ("pc-b", "collectors.py", ("move", "lake", "--to", "pc-a"))
    ]


def test_one_without_a_handoff_is_turned_off_first_not_moved():
    why = refusal_of(ctl.Ask("collector", "scraper", "pc-b"))
    assert "no `handoff`" in why and "turn it off" in why


def test_one_kept_to_a_pc_is_turned_on_there_and_nowhere_else():
    row = {"project": "kept", "handoff": False, "runs_on": [], "only_on": "pc-b"}
    placements = ctl.known_from({"collectors": {"collectors": [row]}}).collectors
    facts = known(collectors=placements)
    assert steps_of(ctl.Ask("collector", "kept", "pc-b"), facts) == [
        ("pc-b", "collectors.py", ("run-here", "kept"))
    ]
    assert "runs only on pc-b" in refusal_of(ctl.Ask("collector", "kept", "pc-a"), facts)


def test_one_on_several_pcs_is_turned_off_before_one_is_chosen():
    assert "turn it off first" in refusal_of(ctl.Ask("collector", "twice", "pc-c"))


@pytest.mark.parametrize(
    ("ask", "said"),
    [
        (ctl.Ask("collector", "nope", "pc-a"), "not declared"),
        (ctl.Ask("collector", "lake", "pc-b"), "already runs"),
        (ctl.Ask("collector", "lake", "pc-gone"), "not answering"),
    ],
)
def test_a_collector_choice_that_cannot_be_made_says_why(ask, said):
    assert said in refusal_of(ask)


def test_nothing_is_placed_while_a_pc_has_not_said_what_it_runs():
    why = refusal_of(ctl.Ask("collector", "quiet", "pc-a"), known(blind=("pc-c",)))
    assert "pc-c has not reported" in why


def test_a_step_runs_here_with_the_console_python_and_elsewhere_over_ssh(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    monkeypatch.setattr(ctl.sweep, "console_python", lambda: "python.exe")
    here = ctl.Step("pc-a", "collectors.py", ("run-here", "lake"), 1)
    assert ctl.argv_for(here, "pc-a", tmp_path, ctl.fleet.fleet_ssh.Known()) == [
        "python.exe",
        str(tmp_path / "scripts" / "collectors.py"),
        "run-here",
        "lake",
    ]
    monkeypatch.setattr(
        ctl.fleet,
        "remote_for",
        lambda host, root, script, *a, facts=None: ["ssh", host, script, *a],
    )
    there = ctl.Step("pc-b", "harness-switch.py", ("--off", "--job", "devkit-ship"), 1)
    assert ctl.argv_for(there, "pc-a", tmp_path, ctl.fleet.fleet_ssh.Known()) == [
        "ssh",
        "pc-b",
        "harness-switch.py",
        "--off",
        "--job",
        "devkit-ship",
    ]


# --- who may ask ----------------------------------------------------------------------------


def headers(**extra):
    return {"host": "127.0.0.1:8770", ctl.TOKEN_HEADER: "t0ken", **extra}


def test_a_loopback_request_carrying_the_token_may_act_on_any_port():
    """The gateway forwards the public port to a private one: the port is not checked."""
    assert ctl.refused(headers(), "t0ken") == ""
    assert ctl.refused(headers(host="localhost:9", origin="http://localhost:9"), "t0ken") == ""


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"host": "evil.example:8770"}, "only on 127.0.0.1"),
        ({"origin": "http://evil.example"}, "may not change"),
        ({"origin": "http://127.0.0.1:9999"}, "may not change"),
        ({ctl.TOKEN_HEADER: "wrong"}, "token"),
        ({ctl.TOKEN_HEADER: ""}, "token"),
    ],
)
def test_any_other_request_is_refused(given, said):
    assert said in ctl.refused(headers(**given), "t0ken")


def test_no_token_on_the_server_refuses_everything():
    assert "token" in ctl.refused(headers(**{ctl.TOKEN_HEADER: ""}), "")


def test_the_page_carries_the_token_only_when_asked_for_on_loopback():
    page = b'const TOKEN = "' + ctl.TOKEN_SLOT + b'";'
    assert ctl.page_with_token(page, "127.0.0.1:8770", "abc") == b'const TOKEN = "abc";'
    assert ctl.page_with_token(page, "rebound.example:8770", "abc") == b'const TOKEN = "";'


# --- running a control ---------------------------------------------------------------------


class Runner:
    """`fleet.spawn`'s shape; each call waits for `release` and answers `answer`."""

    def __init__(self, answer=(0, "ok")):
        self.answer = answer
        self.asked: list[tuple[list[str], int]] = []
        self.release = threading.Event()
        self.release.set()

    def __call__(self, argv, timeout):
        self.asked.append((list(argv), timeout))
        self.release.wait(10)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def controls(tmp_path, run, facts=None):
    ended = threading.Event()
    made = ctl.Controls(
        lambda: facts or known(),
        root=tmp_path,
        run=run,
        here=HERE,
        facts=lambda: ctl.fleet.fleet_ssh.Known(),
        ended=ended.set,
    )
    return made, ended


@pytest.fixture
def ssh(monkeypatch):
    monkeypatch.setattr(
        ctl.fleet,
        "remote_for",
        lambda host, root, script, *a, facts=None: ["ssh", host, script, *a],
    )


def test_a_control_starts_returns_and_records_its_end(tmp_path, ssh):
    run = Runner()
    run.release.clear()
    made, ended = controls(tmp_path, run)
    status, body = made.start(ctl.Ask("job", "devkit-ship", "pc-b", False))
    assert status == 202 and body["state"] == ctl.RUNNING
    assert body["doing"] == "harness-switch.py --off --job devkit-ship on pc-b"
    assert made.view()[0]["state"] == ctl.RUNNING, "the request did not wait for it"
    run.release.set()
    assert ended.wait(5)
    row = made.view()[0]
    assert row["state"] == ctl.DONE and row["ended"]
    assert run.asked == [
        (["ssh", "pc-b", "harness-switch.py", "--off", "--job", "devkit-ship"], 120)
    ]
    logged = [json.loads(line) for line in (tmp_path / ctl.CONTROL_LOG).read_text().splitlines()]
    assert logged[0]["key"] == "job:pc-b/devkit-ship" and logged[0]["state"] == ctl.DONE


class AtOnce:
    """A thread that runs its target inside `start`: a control that ends before the
    request that started it has answered."""

    def __init__(self, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def test_a_control_that_ends_at_once_still_answers_running(tmp_path, ssh, monkeypatch):
    """Regression: the answer was copied after the thread started, so a quick control
    answered `done` (the PR Gate's red on f0cb2ea)."""
    monkeypatch.setattr(ctl.threading, "Thread", AtOnce)
    made, ended = controls(tmp_path, Runner())
    status, body = made.start(ctl.Ask("job", "devkit-ship", "pc-b", True))
    assert ended.is_set() and made.view()[0]["state"] == ctl.DONE
    assert status == 202 and body["state"] == ctl.RUNNING and "ended" not in body


def test_an_error_no_handler_names_still_ends_the_control(tmp_path, ssh, monkeypatch):
    monkeypatch.setattr(ctl.threading, "Thread", AtOnce)
    made, ended = controls(tmp_path, Runner(answer=KeyError("odd")))
    with pytest.raises(KeyError):
        made.start(ctl.Ask("job", "devkit-ship", "pc-b", True))
    assert ended.is_set()
    row = made.view()[0]
    assert row["state"] == ctl.FAILED and "output names" in row["said"]


def test_the_same_control_is_not_started_twice_while_it_runs(tmp_path, ssh):
    run = Runner()
    run.release.clear()
    made, ended = controls(tmp_path, run)
    ask = ctl.Ask("collector", "lake", "")
    assert made.start(ask)[0] == 202
    status, body = made.start(ctl.Ask("collector", "lake", "pc-c"))
    assert status == 409 and "already running" in body["error"]
    run.release.set()
    assert ended.wait(5)


def test_a_refused_control_starts_nothing(tmp_path, ssh):
    run = Runner()
    made, _ended = controls(tmp_path, run)
    status, body = made.start(ctl.Ask("collector", "nope", "pc-a"))
    assert status == 409 and "not declared" in body["error"]
    assert run.asked == [] and made.view() == []


def test_a_failed_step_stops_the_rest_and_says_why(tmp_path, ssh):
    run = Runner(answer=(1, "collectors: no checkout of twice here"))
    made, ended = controls(tmp_path, run)
    made.start(ctl.Ask("collector", "twice", ""))
    assert ended.wait(5)
    row = made.view()[0]
    assert row["state"] == ctl.FAILED and "exited 1" in row["said"] and "no checkout" in row["said"]
    assert len(run.asked) == 1, "the second PC's stop was not tried after the first failed"


def test_a_control_that_raises_is_failed_not_left_running(tmp_path, ssh):
    made, ended = controls(tmp_path, Runner(answer=OSError("ssh missing")))
    made.start(ctl.Ask("collector", "quiet", "pc-b"))
    assert ended.wait(5)
    row = made.view()[0]
    assert row["state"] == ctl.FAILED and "ssh missing" in row["said"]


def test_a_move_may_take_as_long_as_its_lock(tmp_path, ssh):
    run = Runner()
    made, ended = controls(tmp_path, run)
    made.start(ctl.Ask("collector", "lake", "pc-c"))
    assert ended.wait(5)
    assert run.asked[0][1] == ctl.MOVE_SECONDS >= ctl.collectors.MOVE_BOUND


def test_running_controls_are_listed_first_then_the_newest(tmp_path):
    made, _ended = controls(tmp_path, Runner())
    made.runs = {
        "a": {"state": ctl.DONE, "started": "2026-12-17T10:00:00+00:00"},
        "b": {"state": ctl.FAILED, "started": "2026-12-17T11:00:00+00:00"},
        "c": {"state": ctl.RUNNING, "started": "2026-12-17T09:00:00+00:00"},
    }
    assert [r["started"][11:13] for r in made.view()] == ["09", "11", "10"]


# --- the dashboard's side ------------------------------------------------------------------


def test_each_pcs_assignment_is_merged_and_an_unreported_one_left_out():
    parts = [("pc-a", {"lake": "run"}), ("pc-b", {"error": "x"}), ("pc-c", None), ("pc-d", {})]
    assert dash.merge_assignment(parts) == {"pc-a": {"lake": "run"}, "pc-d": {}}


def test_the_collectors_view_names_where_each_runs_and_who_has_not_said():
    lake = dash.collectors_config.Collector(project="lake", service="db", handoff=("export",))
    cron = dash.collectors_config.Collector(project="cron", command=("run",), minutes=5)
    machines = [
        {"host": "pc-a"},
        {"host": "pc-b"},
        {"host": "pc-c"},
        {"host": "pc-off", "offline": True},
    ]
    told = {"pc-a": {"lake": "stop"}, "pc-b": {"lake": "run", "cron": "run"}}
    view = dash.collectors_view([lake, cron], ["a note"], told, machines)
    rows = {r["project"]: r for r in view["collectors"]}
    assert rows["lake"] == {
        "project": "lake",
        "handoff": True,
        "scheduled": False,
        "only_on": "",
        "runs_on": ["pc-b"],
        "stopped_on": ["pc-a"],
    }
    assert rows["cron"]["handoff"] is False and rows["cron"]["scheduled"] is True
    assert view["hosts"] == ["pc-a", "pc-b", "pc-c"] and view["blind"] == ["pc-c"]
    assert view["notes"] == ["a note"]


def test_a_pc_reports_its_assignment_with_its_own_sections(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    told = tmp_path / dash.collectors_config.ASSIGNMENT
    told.parent.mkdir(parents=True)
    told.write_text(json.dumps({"lake": "run"}), encoding="utf-8")
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    snap = dash.machine_snapshot(tmp_path, skip=dash.SLOW)
    assert snap["assignment"] == {"lake": "run"}
    assert "assignment" in dash.MACHINE_SECTIONS and "assignment" in dash.MERGERS


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def ask(port, method, path, body=b"", **head):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=head)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_the_server_takes_a_control_only_with_its_token(tmp_path, ssh):
    page = tmp_path / "page.html"
    page.write_bytes(b'const TOKEN = "' + ctl.TOKEN_SLOT + b'";')
    state = dash.State(lambda: {"ok": 1})
    state.prime()
    made, ended = controls(tmp_path, Runner())
    server = serve(dash.handler(state, page, made))
    port = server.server_address[1]
    try:
        status, body = ask(port, "GET", "/")
        assert status == 200 and made.token.encode() in body and ctl.TOKEN_SLOT not in body
        request = json.dumps({"kind": "job", "name": "devkit-ship", "host": "pc-b", "on": True})
        assert ask(port, "POST", ctl.CONTROL_PATH, request.encode())[0] == 403
        token = {ctl.TOKEN_HEADER: made.token}
        status, body = ask(port, "POST", ctl.CONTROL_PATH, request.encode(), **token)
        assert status == 202 and json.loads(body)["state"] == ctl.RUNNING
        assert ended.wait(5)
        status, body = ask(port, "GET", "/api/state")
        assert json.loads(body)["controls"][0]["state"] == ctl.DONE
        assert ask(port, "POST", ctl.CONTROL_PATH, b"nope", **token)[0] == 400
        assert ask(port, "POST", "/elsewhere", request.encode(), **token)[0] == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("path", "with_controls", "status"),
    [(ctl.CONTROL_PATH, True, 403), (ctl.CONTROL_PATH, False, 503), ("/elsewhere", True, 404)],
)
def test_a_refusal_waits_for_the_body_it_refuses(tmp_path, ssh, path, with_controls, status):
    # Answered before the body is read, the socket closes on unread bytes, and Windows
    # resets it: the client then gets WinError 10053 in place of the refusal.
    state = dash.State(lambda: {"ok": 1})
    state.prime()
    made = controls(tmp_path, Runner())[0] if with_controls else None
    server = serve(dash.handler(state, tmp_path / "page.html", made))
    try:
        with socket.create_connection(server.server_address, timeout=5) as client:
            client.sendall(f"POST {path} HTTP/1.1\r\nContent-Length: 2\r\n\r\n".encode())
            client.settimeout(0.5)
            with pytest.raises(TimeoutError):
                client.recv(1)
            client.settimeout(5)
            client.sendall(b"{}")
            assert client.recv(4096).split()[1] == str(status).encode()
    finally:
        server.shutdown()
        server.server_close()


def test_a_control_body_is_read_even_when_it_is_refused():
    assert dash.control_body("2", io.BytesIO(b"{}more")) == b"{}"
    assert dash.control_body("0", io.BytesIO(b"")) == b""
    assert dash.control_body("nope", io.BytesIO(b"{}")) is None
    assert dash.control_body("-1", io.BytesIO(b"{}")) is None
    limit = dash.CONTROL_BODY_LIMIT
    assert dash.control_body(str(limit), io.BytesIO(b"x" * limit)) == b"x" * limit
    long = io.BytesIO(b"x" * (limit + 1))
    assert dash.control_body(str(limit + 1), long) is None and long.read() == b""
    endless = io.BytesIO(b"x" * (dash.CONTROL_DRAIN_LIMIT + 1))
    assert dash.control_body(str(10**12), endless) is None and endless.read() == b"x"


def test_a_server_started_without_controls_refuses_them(tmp_path):
    state = dash.State(lambda: {"ok": 1})
    state.prime()
    server = serve(dash.handler(state, Path(tmp_path / "page.html")))
    try:
        status, body = ask(server.server_address[1], "POST", ctl.CONTROL_PATH, b"{}")
        assert status == 503 and dash.CONTROLS_OFF in json.loads(body)["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_the_page_sends_controls_the_way_the_server_takes_them():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert text.count(ctl.TOKEN_SLOT.decode()) == 1
    assert f'fetch("{ctl.CONTROL_PATH}"' in text and f'"{ctl.TOKEN_HEADER}": TOKEN' in text
    switch = text.split("function switchOf(", 1)[1].split("\n}\n", 1)[0]
    assert f'startsWith("{ctl.schedule_health.PREFIX}")' in switch and 'j.kind !== "job"' in switch
    for element in ('id="collectors"', 'id="controls"', "renderCollectors(s)", "renderControls(s)"):
        assert element in text, element
    # A collector kept to one PC offers that PC alone.
    table = text.split("function renderCollectors(", 1)[1].split("\n}\n", 1)[0]
    assert "...(c.only_on ? [c.only_on] : hosts)" in table


def test_the_overview_highlights_every_pc_it_names_in_a_sentence():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert ".pc {" in text
    helper = text.split("function pcNames(", 1)[1].split("\n", 1)[0]
    assert '<span class="pc">${esc(h)}</span>' in helper
    top = text.split("function renderTop(", 1)[1].split("\n}\n", 1)[0]
    assert "on ${pcNames([j.host])}" in top and "${pcNames(step.hosts)}" in top
    # No PC list in the overview is left as plain escaped text.
    assert "on ${j.host}" not in top and 'step.hosts.join(", ")' not in top
    assert "note?.html ?? esc(note)" in top
    # The QA tab's reports name their PC the same way.
    assert "on ${pcNames([r.host])}" in text and "on ${esc(r.host)}" not in text
