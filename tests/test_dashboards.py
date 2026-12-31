"""Tests for the dashboard gateway: the setting, the wake/sleep/redeploy decisions, and
forwarding over real loopback sockets."""

from __future__ import annotations

import datetime as _dt
import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

dashboards = load_script("scripts/dashboards.py")
script_runs = load_script("scripts/script_runs.py")
Dashboard = dashboards.Dashboard
Head = dashboards.Head


def no_port(_project):
    return None


def setting(entries):
    """`SETTING`'s value as `project_registry.setting` hands it over: the entries."""
    return entries


# --- the setting -----------------------------------------------------------------------


def test_a_command_entry_takes_its_port_from_the_registry():
    found, notes = dashboards.parse_setting(
        setting({"p": {"command": ["serve", "--port", "{port}"]}}), lambda _p: 8003
    )
    assert notes == []
    assert found == [Dashboard(project="p", port=8003, command=("serve", "--port", "{port}"))]


def test_an_explicit_port_wins_over_the_registry():
    found, _notes = dashboards.parse_setting(
        setting({"p": {"command": ["s", "{port}"], "port": 8765}}), lambda _p: 8003
    )
    assert found[0].port == 8765


def test_a_service_entry_needs_its_backend_port():
    found, notes = dashboards.parse_setting(setting({"p": {"service": "app"}}), lambda _p: 8010)
    assert found == []
    assert "backendPort" in notes[0]
    found, notes = dashboards.parse_setting(
        setting({"p": {"service": "app", "backendPort": 18010}}), lambda _p: 8010
    )
    assert notes == []
    assert found[0].container and found[0].backend_port == 18010 and found[0].port == 8010


@pytest.mark.parametrize(
    ("entry", "says"),
    [
        ({}, "exactly one"),
        ({"command": ["s", "{port}"], "service": "app", "backendPort": 1}, "exactly one"),
        ({"command": ["serve"]}, "{port}"),
        ({"command": "serve {port}"}, "list"),
        ({"command": ["s", "{port}"], "idleMinutes": True}, "idleMinutes"),
        ({"command": ["s", "{port}"], "idleMinutes": 0}, "idleMinutes"),
        ({"command": ["s", "{port}"], "startSeconds": -1}, "startSeconds"),
        ({"command": ["s", "{port}"], "port": 70000}, "port"),
        ({"command": ["s", "{port}", "{tree}"], "app": "yes"}, "`app` must be"),
        ({"command": ["s", "{port}"], "app": True}, "{tree}"),
        ({"service": "app", "backendPort": 1, "app": True}, "{tree}"),
        ({"command": ["s", "{port}", "{tree}"], "app": True, "standIn": True}, "standIn"),
        ({"command": ["s", "{port}"], "path": "health"}, "path"),
        ({"service": "app", "backendPort": 8010, "port": 8010}, "differ"),
        ("not an object", "object"),
    ],
)
def test_a_malformed_entry_is_a_note_not_silence(entry, says):
    found, notes = dashboards.parse_setting(setting({"p": entry}), lambda _p: 8000)
    assert found == []
    assert len(notes) == 1 and says in notes[0] and notes[0].startswith("p:")


def test_parse_entry_answers_a_dashboard_or_why_not():
    dashboard, why = dashboards.parse_entry(
        "p", {"service": "app", "backendPort": 19100, "idleMinutes": 5}, lambda _p: 9100
    )
    assert why == ""
    assert dashboard == Dashboard(
        project="p", port=9100, service="app", backend_port=19100, idle_minutes=5
    )
    dashboard, why = dashboards.parse_entry("p", {"command": []}, lambda _p: 9100)
    assert dashboard is None and dashboards.PORT_SLOT in why


def test_no_port_anywhere_is_a_note():
    found, notes = dashboards.parse_setting(setting({"p": {"command": ["s", "{port}"]}}), no_port)
    assert found == [] and "ports.toml" in notes[0]


def test_two_dashboards_on_one_port_keep_the_first():
    found, notes = dashboards.parse_setting(
        setting(
            {
                "a": {"command": ["s", "{port}"], "port": 9100},
                "b": {"service": "app", "backendPort": 9100, "port": 9200},
            }
        ),
        no_port,
    )
    assert [d.project for d in found] == ["a"]
    assert "a's" in notes[0]


def test_the_options_are_read():
    found, _notes = dashboards.parse_setting(
        setting(
            {
                "p": {
                    "command": ["s", "{port}"],
                    "port": 9100,
                    "idleMinutes": 5,
                    "startSeconds": 9,
                    "path": "/health",
                }
            }
        ),
        no_port,
    )
    assert (found[0].idle_minutes, found[0].start_seconds, found[0].path) == (5, 9, "/health")
    assert found[0].url == "http://127.0.0.1:9100/health"


def test_the_defaults_are_thirty_minutes_and_the_root():
    found, _notes = dashboards.parse_setting(
        setting({"p": {"command": ["s", "{port}"], "port": 9100}}), no_port
    )
    assert found[0].idle_minutes == 30 and found[0].path == "/"


@pytest.mark.parametrize(
    ("value", "notes"),
    [
        (None, []),
        ([], ["object keyed by project"]),
        ("p", ["object keyed by project"]),
    ],
)
def test_the_setting_itself(value, notes):
    found, said = dashboards.parse_setting(value, no_port)
    assert found == []
    assert len(said) == len(notes)
    assert all(want in got for want, got in zip(notes, said, strict=True))


def test_the_committed_registry_declares_the_eight_dashboards_cleanly():
    declared, notes = dashboards.declared(REPO_ROOT)
    assert notes == []
    (game,) = [d for d in declared if d.app]
    # Its own Vite port, on the PC its sessions run on, and stopped soon after its tab.
    assert game.project == "sprite-arena" and game.url == "http://127.0.0.1:5194/"
    assert game.host == "desktop-ml5f3pj" and game.idle_minutes == 5
    assert "{tree}" in game.command
    found = [d for d in declared if not d.app]
    by_project = {d.project: d for d in found}
    assert set(by_project) == {
        "d2-trader",
        "data-lake",
        "devkit",
        "ibkr_trader",
        "photolab",
        "social-scraper",
        "sports_betting",
        "sprite-bench",
    }
    # The album's public port is its frontend's, not its `app` slot (8007), which
    # album.py's own API server binds.
    assert by_project["photolab"].port == 5180
    assert by_project["photolab"].command[1] == "scripts/album.py"
    assert by_project["photolab"].command[-3:] == ("--port", "{port}", "--no-open")
    assert by_project["data-lake"].port == 8791
    assert "scripts/lake-dashboard.py" in by_project["data-lake"].command
    assert by_project["d2-trader"].port == 8010 and by_project["d2-trader"].container
    assert by_project["ibkr_trader"].port == 8001
    assert by_project["social-scraper"].port == 8002
    assert by_project["social-scraper"].command[-2:] == ("--port", "{port}")
    assert by_project["sports_betting"].port == 8765
    assert by_project["devkit"].port == 8790
    assert by_project["devkit"].command[1] == "scripts/devkit_dashboard.py"
    assert (REPO_ROOT / by_project["devkit"].command[1]).is_file()
    # sprite-bench tells its server the public port, which must be the one it is given.
    painter = by_project["sprite-bench"]
    assert painter.port == 8020 and painter.command[-2:] == ("--public-port", "8020")
    # The workstation is short of memory and sleeps at night: the always-on PC runs them,
    # but for the one that paints on the workstation's graphics card.
    assert painter.host == "desktop-ml5f3pj"
    assert {d.host for d in found if d is not painter} == {"desktop-b9fc8vp"}


def test_the_registry_port_is_the_app_port_plus_the_slot():
    port = dashboards.registry_port(REPO_ROOT)
    assert port("ibkr_trader") == 8001
    assert port("no-such-project") is None


def test_an_unreadable_registry_gives_no_port(tmp_path):
    assert dashboards.registry_port(tmp_path)("ibkr_trader") is None


# --- decisions -------------------------------------------------------------------------


def test_expand_fills_both_tokens():
    assert dashboards.expand(["{python}", "x.py", "--port={port}"], 4321, "py.exe") == [
        "py.exe",
        "x.py",
        "--port=4321",
    ]


def test_idle_is_thirty_minutes_of_no_bytes():
    assert not dashboards.is_idle(0, 29 * 60 + 59, 30)
    assert dashboards.is_idle(0, 30 * 60, 30)


@pytest.mark.parametrize(
    ("started", "now", "expected"),
    [
        ("a", Head("main", "b"), True),
        ("a", Head("main", "a"), False),
        ("a", Head("feature", "b"), False),
        ("a", None, False),
        ("", Head("main", "b"), False),
    ],
)
def test_only_a_move_on_the_default_branch_redeploys(started, now, expected):
    assert dashboards.should_redeploy(started, now, "main") is expected


def test_the_unavailable_answer_is_a_complete_503():
    raw = dashboards.unavailable("no checkout")
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 503")
    assert f"Content-Length: {len(body)}".encode() in head
    assert b"no checkout" in body


def test_respond_is_a_complete_uncached_answer_that_closes():
    raw = dashboards.respond("200 OK", "text/html; charset=utf-8", b"<p>waking</p>")
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and body == b"<p>waking</p>"
    assert b"Content-Type: text/html; charset=utf-8" in head
    assert b"Content-Length: 13" in head
    assert b"Cache-Control: no-store" in head and b"Connection: close" in head


def completed(argv, code=0, out=""):
    return subprocess.CompletedProcess(argv, code, out, "")


def test_read_head_and_the_default_branch():
    answers = {
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): "main\n",
        ("git", "rev-parse", "HEAD"): "abc\n",
        ("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"): "origin/trunk\n",
    }

    def run(argv, **_kwargs):
        return completed(argv, 0, answers[tuple(argv)])

    assert dashboards.read_head(Path("."), run) == Head("main", "abc")
    assert dashboards.default_branch(Path("."), run) == "trunk"

    def fail(argv, **_kwargs):
        return completed(argv, 128)

    assert dashboards.read_head(Path("."), fail) is None
    assert dashboards.default_branch(Path("."), fail) == "main"


def test_status_lines_read_the_state_file():
    asleep = Dashboard(project="a", port=9100, command=("s", "{port}"))
    awake = Dashboard(project="b", port=9101, command=("s", "{port}"))
    broken = Dashboard(project="c", port=9102, command=("s", "{port}"))
    unseen = Dashboard(project="d", port=9103, command=("s", "{port}"))
    state = {
        "dashboards": {
            "a": {"listening": True, "awake": False, "error": ""},
            "b": {"listening": True, "awake": True, "idleSeconds": 125, "error": ""},
            "c": {"listening": False, "awake": False, "error": "port 9102 is taken"},
        }
    }
    lines = dashboards.status_lines([asleep, awake, broken, unseen], state)
    assert lines[0].endswith("asleep")
    assert lines[1].endswith("awake, idle 2 min")
    assert lines[2].endswith("error: port 9102 is taken")
    assert lines[3].endswith("no gateway has served it")
    assert "none declared" in dashboards.status_lines([], {})[0]


# --- one dashboard's lifecycle, with the machine faked ---------------------------------


class FakeProcess:
    pid = 4242

    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


MAIN_AT_C1 = Head("main", "c1")


class Machine:
    """Everything `Backend` asks of the machine, recorded."""

    def __init__(self, *, ready_after=0, head=MAIN_AT_C1, up_code=0):
        self.clock = Clock()
        self.started: list[list[str]] = []
        self.stopped: list[FakeProcess] = []
        self.commands: list[list[str]] = []
        self.process = FakeProcess()
        self.ready_after = ready_after
        self.probes = 0
        self.head = head
        self.up_code = up_code
        self.lines: list[str] = []
        self.peer_says: bool | None = None  # what Tailscale says of another PC
        self.peers_asked: list[str] = []

    def peer(self, host):
        self.peers_asked.append(host)
        return self.peer_says

    def run(self, argv, **_kwargs):
        self.commands.append(list(argv))
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return completed(argv, 0, self.head.branch)
        if argv[:2] == ["git", "rev-parse"]:
            return completed(argv, 0, self.head.sha)
        if argv[:2] == ["git", "symbolic-ref"]:
            return completed(argv, 0, "origin/main")
        if argv[:3] == ["docker", "compose", "up"]:
            return completed(argv, self.up_code)
        return completed(argv)

    def start(self, argv, _cwd, _output):
        self.started.append(list(argv))
        self.process = FakeProcess()
        return self.process

    def stop(self, process):
        self.stopped.append(process)
        process.returncode = 1

    def probe(self, _port, _path):
        self.probes += 1
        return self.probes > self.ready_after

    def pause(self, seconds):
        self.clock.advance(seconds)

    def backend(self, dashboard, checkout):
        return dashboards.Backend(
            dashboard,
            checkout,
            python="py",
            log=self.lines.append,
            output=checkout / "out.log",
            machinery=dashboards.Machinery(
                run=self.run,
                start=self.start,
                stop=self.stop,
                probe=self.probe,
                clock=self.clock,
                pause=self.pause,
                node=lambda _checkout: None,
                peer=self.peer,
            ),
        )


HOST_DASHBOARD = Dashboard(project="p", port=9100, command=("serve", "{port}"), start_seconds=10)
CONTAINER = Dashboard(project="p", port=9100, service="app", backend_port=19100, start_seconds=10)


def test_the_first_wake_starts_it_and_the_next_reuses_it(tmp_path):
    machine = Machine(ready_after=2)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    port = backend.wake()
    assert machine.started == [["serve", str(port)]]
    assert backend.wake() == port
    assert len(machine.started) == 1
    assert backend.awake and backend.code.started == "c1"


def test_a_dashboard_that_exits_before_serving_is_a_wake_error(tmp_path):
    machine = Machine(ready_after=10**6)

    def start(argv, cwd, output):
        process = machine.start(argv, cwd, output)
        process.returncode = 3
        return process

    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.start = start
    with pytest.raises(dashboards.WakeError, match=r"exited \(3\)"):
        backend.wake()
    assert not backend.awake
    assert "exited (3)" in backend.state()["error"]


def test_a_wake_that_dies_names_the_cause_its_output_printed(tmp_path):
    """desktop-ml5f3pj, 2026-11-27: ibkr_trader's `npm run build` under Node 18 died on
    `styleText`, and the 503 said only `exited (1)`. The cause reaches state and log."""
    machine = Machine(ready_after=10**6)

    def start(argv, cwd, output):
        output.write_text(
            "> vite build\n"
            "SyntaxError: The requested module 'node:util' does not provide an export "
            "named 'styleText'\n"
            "    at ModuleJob._instantiate (node:internal/modules/esm/module_job:123:21)\n"
            "npm ERR! A complete log of this run can be found in: C:\\npm\\x.log\n",
            encoding="utf-8",
        )
        process = machine.start(argv, cwd, output)
        process.returncode = 1
        return process

    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.start = start
    with pytest.raises(dashboards.WakeError, match="styleText"):
        backend.wake()
    assert "styleText" in backend.state()["error"]
    assert any("could not wake" in line and "styleText" in line for line in machine.lines)


def test_build_cause_prefers_an_engine_refusal(tmp_path):
    out = tmp_path / "out.log"
    out.write_text(
        "npm warn EBADENGINE Unsupported engine { required: { node: '>=24' } }\n"
        "Error: build failed\n",
        encoding="utf-8",
    )
    assert "EBADENGINE" in dashboards.build_cause(out)
    out.write_text("serving\nbye\n", encoding="utf-8")
    assert dashboards.build_cause(out) == "bye"
    assert dashboards.build_cause(tmp_path / "missing.log") == ""


def test_a_node_nothing_can_provide_is_a_503_naming_the_shortfall(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.node = lambda _checkout: dashboards.node_toolchain.Provision(
        ">=24", have="18.15.0", problem="node 18.15.0 < >=24 (frontend/package.json engines.node)"
    )
    with pytest.raises(dashboards.WakeError, match=r"node 18\.15\.0 < >=24"):
        backend.wake()
    assert machine.started == []
    assert "node 18.15.0 < >=24" in backend.state()["error"]


def test_a_provided_node_goes_first_on_the_dashboards_path(tmp_path):
    """A `>=24` frontend on a PC whose PATH holds Node 18 runs its build under the
    per-user copy `node_toolchain` provides."""
    machine = Machine()
    seen = {}

    def start(argv, cwd, output, env=None):
        seen["env"] = env
        return machine.start(argv, cwd, output)

    copy = tmp_path / "node-v24"
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.start = start
    backend.node = lambda _checkout: dashboards.node_toolchain.Provision(
        ">=24", have="18.15.0", version="24.5.0", bin_dir=copy
    )
    backend.wake()
    path = next(value for key, value in seen["env"].items() if key.upper() == "PATH")
    assert path.split(dashboards.os.pathsep)[0] == str(copy)


def test_spawn_passes_the_env_it_is_given(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        dashboards.subprocess, "Popen", lambda argv, **kwargs: calls.update(kwargs) or "p"
    )
    assert dashboards.spawn(["x"], tmp_path, tmp_path / "o.log", {"PATH": "n"}) == "p"
    assert calls["env"] == {"PATH": "n"}
    dashboards.spawn(["x"], tmp_path, tmp_path / "o.log")
    assert calls["env"] is None


def test_a_dashboard_that_never_answers_is_stopped_at_its_deadline(tmp_path):
    machine = Machine(ready_after=10**6)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    with pytest.raises(dashboards.WakeError, match="not serving after 10s"):
        backend.wake()
    assert machine.stopped and not backend.awake


def test_a_missing_checkout_is_a_wake_error(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path / "gone")
    with pytest.raises(dashboards.WakeError, match="no checkout"):
        backend.wake()
    assert machine.started == []


def test_it_sleeps_after_its_idle_minutes_without_a_byte(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake()
    machine.clock.advance(29 * 60)
    backend.touch()
    machine.clock.advance(29 * 60)
    backend.tick()
    assert backend.awake and not machine.stopped
    machine.clock.advance(60)
    backend.tick()
    assert not backend.awake and machine.stopped
    assert any("asleep" in line for line in machine.lines)
    backend.wake()
    assert len(machine.started) == 2


def test_a_merge_on_the_default_branch_stops_it_for_the_next_request(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake()
    machine.head = Head("main", "c2")
    backend.tick()
    assert not backend.awake and machine.stopped


def test_a_request_right_after_a_merge_does_not_wait_for_the_tick(tmp_path):
    """87fd19a3: a session POSTed 5 s after its merge reached the checkout, was answered
    by the old code, and killed the dashboard 6 s later, inside the clock's 30 s."""
    reflog = tmp_path / ".git" / "logs" / "HEAD"
    reflog.parent.mkdir(parents=True)
    reflog.write_text("c1\n", encoding="utf-8")
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.refresh()
    assert not machine.commands, "asleep: nothing to refresh"
    backend.wake()
    asked = len(machine.commands)
    backend.refresh()
    assert len(machine.commands) == asked, "an unmoved checkout costs a request no git call"
    reflog.write_text("c1\nc2\n", encoding="utf-8")
    machine.head = Head("topic", "c2")
    backend.refresh()
    assert backend.awake, "a feature branch redeploys nothing here either"
    reflog.write_text("c1\nc2\nc3\n", encoding="utf-8")
    machine.head = Head("main", "c3")
    backend.refresh()
    assert not backend.awake and machine.stopped
    backend.wake()
    assert backend.code.started == "c3" and len(machine.started) == 2


def test_code_never_started_here_has_not_moved(tmp_path):
    """A container's or another PC's: a request to it must not tick the gateway."""
    reflog = tmp_path / ".git" / "logs" / "HEAD"
    reflog.parent.mkdir(parents=True)
    reflog.write_text("c1\n", encoding="utf-8")
    code = dashboards.RunningCode(tmp_path, Machine().run)
    assert not code.moved() and not code.merged()


def test_start_container_answers_the_published_port_or_says_why_not(tmp_path):
    assert dashboards.start_container(CONTAINER, tmp_path, Machine().run) == 19100
    with pytest.raises(dashboards.WakeError, match="compose up failed"):
        dashboards.start_container(CONTAINER, tmp_path, Machine(up_code=1).run)


def test_a_checkout_with_no_reflog_has_no_stamp_and_one_that_moves_a_new_one(tmp_path):
    assert dashboards.reflog_stamp(tmp_path) is None
    reflog = tmp_path / ".git" / "logs" / "HEAD"
    reflog.parent.mkdir(parents=True)
    reflog.write_text("c1\n", encoding="utf-8")
    first = dashboards.reflog_stamp(tmp_path)
    reflog.write_text("c1\nc2\n", encoding="utf-8")
    assert first is not None and dashboards.reflog_stamp(tmp_path) != first


def test_a_connection_refreshes_the_dashboard_before_it_is_answered(monkeypatch):
    order: list[str] = []

    class Backend:
        views = None

        def refresh(self):
            order.append("refresh")

    def answered(_client, _first, _backend):
        order.append("answered")
        return True

    monkeypatch.setattr(dashboards, "answered_here", answered)
    here, there = socket.socketpair()
    with there:
        there.sendall(b"POST /api/plan HTTP/1.1\r\n\r\n")
        dashboards.serve_connection(here, Backend())
    assert order == ["refresh", "answered"]


def test_a_feature_branch_in_the_checkout_redeploys_nothing(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake()
    machine.head = Head("topic", "c2")
    backend.tick()
    assert backend.awake and not machine.stopped


def test_a_dashboard_that_died_is_counted_asleep(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake()
    machine.process.returncode = 1
    backend.tick()
    assert not backend.awake
    assert any("exited (1)" in line for line in machine.lines)


def test_a_container_wakes_with_compose_up_and_sleeps_with_compose_stop(tmp_path):
    machine = Machine()
    backend = machine.backend(CONTAINER, tmp_path)
    assert backend.wake() == 19100
    assert ["docker", "compose", "up", "-d", "--wait", "app"] in machine.commands
    machine.clock.advance(30 * 60)
    backend.tick()
    assert ["docker", "compose", "stop", "app"] in machine.commands
    assert not backend.awake


def test_a_container_is_never_redeployed_by_the_gateway(tmp_path):
    machine = Machine()
    backend = machine.backend(CONTAINER, tmp_path)
    backend.wake()
    machine.head = Head("main", "c2")
    backend.tick()
    assert backend.awake


def test_a_failed_compose_up_is_a_wake_error(tmp_path):
    machine = Machine(up_code=1)
    backend = machine.backend(CONTAINER, tmp_path)
    with pytest.raises(dashboards.WakeError, match="docker compose up failed"):
        backend.wake()


def test_a_container_left_up_is_adopted_and_sleeps_on_the_clock(tmp_path):
    machine = Machine()
    backend = machine.backend(CONTAINER, tmp_path)
    backend.adopt()
    assert backend.awake
    machine.clock.advance(30 * 60)
    backend.tick()
    assert not backend.awake


def test_a_container_started_behind_the_gateways_back_is_adopted_on_a_tick(tmp_path):
    machine = Machine()
    backend = machine.backend(CONTAINER, tmp_path)
    backend.tick()
    assert backend.awake
    assert not any(argv[:3] == ["docker", "compose", "up"] for argv in machine.commands)


def test_a_host_dashboard_is_never_adopted(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.adopt()
    assert not backend.awake


def test_lost_counts_it_asleep(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake()
    backend.lost()
    assert not backend.awake and machine.stopped


# --- a dashboard that fails to start (`dashboard_failures.py`) ------------------------

# What photolab's wake printed on desktop-b9fc8vp on 2026-12-25, two minutes after a boot.
DOCKER_DOWN = (
    "failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine; check "
    "if the path is correct and if the daemon is running: open //./pipe/dockerDesktopLinux"
    "Engine: The system cannot find the file specified.\n"
    "[album] failed with 1: docker compose up --detach --wait db\n"
)


class Failing(Machine):
    """A machine whose dashboard exits at once, printing `says`, until `mend`; Docker is up
    once the clock reaches `docker_at`."""

    def __init__(self, says, docker_at=0.0):
        super().__init__()
        self.says = says
        self.docker_at = docker_at
        self.asked = 0
        self.reports: list[tuple] = []

    def mend(self):
        self.says = ""

    def engine(self):
        self.asked += 1
        if self.clock() < self.docker_at:
            return False
        self.mend()
        return True

    def start(self, argv, cwd, output):
        process = super().start(argv, cwd, output)
        output.write_text(self.says, encoding="utf-8")
        if self.says:
            process.returncode = 1
        return process

    def report(self, project, why, output, *, engine):
        self.reports.append((project, why, engine))

    def backend(self, dashboard, checkout):
        backend = super().backend(dashboard, checkout)
        backend.recovery.engine, backend.recovery.report = self.engine, self.report
        return backend

    def tick(self, backend, seconds):
        """The gateway's clock `seconds` on, and any retry it starts seen through."""
        self.clock.advance(seconds)
        backend.tick()
        if backend.kicked is not None:
            backend.kicked.join(5)


def test_a_page_load_that_finds_docker_down_waits_and_starts_by_itself(tmp_path):
    """2026-12-25: photolab still showed this error an hour after Docker came up."""
    machine = Failing(DOCKER_DOWN, docker_at=1000 + 5 * 60)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake_in_background().join(5)
    assert backend.ready() and len(machine.started) == 2 and machine.asked > 2
    assert backend.state()["error"] == "" and not backend.state()["failing"]
    assert not machine.reports


def test_the_wait_for_docker_is_said_and_holds_nobody_else(tmp_path):
    machine = Failing(DOCKER_DOWN, docker_at=10**6)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    during = {}

    def pause(seconds):
        if not during:
            during.update(backend.progress(), locked=backend.lock.locked())
            with pytest.raises(dashboards.WakeError, match="waiting for it to start"):
                backend.wake()
        machine.clock.advance(seconds)

    backend.recovery.pause = pause
    backend.wake_in_background().join(5)
    assert during["waking"] and during["error"] == "" and not during["locked"]
    assert "waiting for it to start" in during["output"][-1]
    assert "Docker is not answering" in backend.progress()["error"], "it gives up in the end"
    assert backend.recovery.waiting == "" and len(machine.started) == 2


def test_a_request_no_page_watches_does_not_wait_for_docker(tmp_path):
    machine = Failing(DOCKER_DOWN, docker_at=10**6)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    with pytest.raises(dashboards.EngineDown, match="Docker is not answering"):
        backend.wake()
    assert machine.asked == 0


def test_a_containers_failure_on_docker_is_told_from_any_other(tmp_path):
    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, "", DOCKER_DOWN.splitlines()[0])

    with pytest.raises(dashboards.EngineDown):
        dashboards.start_container(CONTAINER, tmp_path, run)


def test_a_failed_start_is_tried_again_and_forgotten_once_it_serves(tmp_path):
    machine = Failing("Error: address in use\n")
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake_in_background().join(5)
    machine.tick(backend, 60)
    assert len(machine.started) == 1, "not before it is due"
    machine.mend()
    machine.tick(backend, 15 * 60)
    assert backend.ready() and not backend.state()["failing"] and not machine.reports


@pytest.mark.parametrize(("says", "engine"), [("Error: broken\n", False), (DOCKER_DOWN, True)])
def test_a_failure_that_lasts_is_reported_for_a_fixer(tmp_path, says, engine):
    machine = Failing(says, docker_at=10**6)
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    backend.wake_in_background().join(5)
    machine.tick(backend, 15 * 60)
    machine.tick(backend, 15 * 60)
    assert [(project, down) for project, _why, down in machine.reports] == [("p", engine)]
    assert any("on the ledger for a fixer" in line for line in machine.lines)
    with pytest.raises(dashboards.WakeError):
        backend.wake()
    assert len(machine.reports) == 1, "an open tab asking again reports nothing new"


def test_an_app_and_another_pcs_dashboard_are_not_tried_again(tmp_path):
    machine = Failing("Error: broken\n")
    app = machine.backend(dashboards.replace(HOST_DASHBOARD, app=True), tmp_path)
    away = machine.backend(HOST_DASHBOARD, tmp_path)
    away.remote = "pc-b"
    for backend in (app, away):
        with pytest.raises(dashboards.WakeError):
            backend.wake()
        assert not backend.state()["failing"]


def test_a_new_gateway_goes_on_trying_what_the_last_one_left_failing(tmp_path):
    machine = Failing("Error: broken\n")
    left = machine.backend(HOST_DASHBOARD, tmp_path)
    left.wake_in_background().join(5)
    state = {"dashboards": {"p": left.state()}}
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    dashboards.resume([backend], {})
    dashboards.resume([backend], {"dashboards": {"p": {"failing": False}}})
    assert not backend.state()["failing"]
    dashboards.resume([backend], state)
    assert "broken" in backend.state()["error"]
    machine.mend()
    machine.tick(backend, 15 * 60)
    assert backend.ready()


def test_a_death_on_docker_is_told_from_any_other(tmp_path):
    out = tmp_path / "out.log"
    assert dashboards.output_tail(out) == ""
    out.write_text(DOCKER_DOWN, encoding="utf-8")
    assert dashboards.output_tail(out).splitlines() == DOCKER_DOWN.splitlines()
    assert isinstance(dashboards.died(1, out), dashboards.EngineDown)
    out.write_text("Error: broken\n", encoding="utf-8")
    other = dashboards.died(1, out)
    assert not isinstance(other, dashboards.EngineDown) and "Error: broken" in str(other)


def test_the_error_page_goes_on_asking_so_a_retry_that_works_loads_it():
    page = dashboards.starting_page("p").decode()
    failed = page.split("if (s.error) {", 1)[1].split("}", 1)[0]
    assert "return setTimeout(poll" in failed


# --- the page a browser sees while a dashboard wakes ----------------------------------


def test_a_background_wake_starts_it_once_and_reports_it_serving(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    assert not backend.ready()
    assert backend.progress()["seconds"] == 0, "no wake started yet"
    gate = threading.Event()
    backend.probe = lambda _port, _path: gate.wait(5)
    thread = backend.wake_in_background()
    assert thread is not None
    assert backend.wake_in_background() is None, "a second page load starts no second wake"
    while not backend.lock.locked() and thread.is_alive():
        time.sleep(0.01)
    during = backend.progress()
    assert during["waking"] and not during["awake"] and during["limit"] == 10
    gate.set()
    thread.join(5)
    after = backend.progress()
    assert after["awake"] and not after["waking"] and after["error"] == ""
    assert len(machine.started) == 1 and backend.ready()


def test_a_background_wake_that_fails_reports_why_and_a_new_one_clears_it(tmp_path):
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path / "gone")
    backend.wake_in_background().join(5)
    failed = backend.progress()
    assert not failed["awake"] and not failed["waking"] and "no checkout" in failed["error"]
    gate = threading.Event()
    backend.checkout = tmp_path
    backend.probe = lambda _port, _path: gate.wait(5)
    thread = backend.wake_in_background()
    assert backend.progress()["error"] == "", "a retry does not show the last failure"
    gate.set()
    thread.join(5)
    assert backend.ready()


def test_the_page_shows_only_this_wakes_output(tmp_path):
    out = tmp_path / "out.log"
    out.write_text("".join(f"line {i}\n" for i in range(40)), encoding="utf-8")
    assert dashboards.tail_since(out, 0) == [f"line {i}" for i in range(26, 40)]
    assert dashboards.tail_since(out, time.time() + 60) == [], "an earlier wake's output"
    assert dashboards.tail_since(tmp_path / "missing.log", 0) == []


def test_a_dev_servers_colours_are_not_shown_as_text(tmp_path):
    out = tmp_path / "out.log"
    out.write_text("\x1b[32mready\x1b[39m\n\x1b[31mError: \x1b[1mno\x1b[0m\n", encoding="utf-8")
    assert dashboards.tail_since(out, 0) == ["ready", "Error: no"]
    assert dashboards.build_cause(out) == "Error: no"


def test_a_containers_progress_carries_no_output(tmp_path):
    machine = Machine()
    backend = machine.backend(CONTAINER, tmp_path)
    (tmp_path / "out.log").write_text("stale\n", encoding="utf-8")
    assert backend.progress()["output"] == []


@pytest.mark.parametrize(
    ("raw", "page_load"),
    [
        (b"GET / HTTP/1.1\r\nSec-Fetch-Mode: navigate\r\nAccept: text/html\r\n\r\n", True),
        (b"GET /api HTTP/1.1\r\nSec-Fetch-Mode: cors\r\nAccept: */*\r\n\r\n", False),
        (b"GET /x HTTP/1.1\r\nSec-Fetch-Mode: no-cors\r\nAccept: text/html\r\n\r\n", False),
        (b"GET / HTTP/1.1\r\nAccept: text/html,application/xhtml+xml\r\n\r\n", True),
        (b"GET /api HTTP/1.1\r\nHost: x\r\n\r\n", False),
        (b"POST / HTTP/1.1\r\nSec-Fetch-Mode: navigate\r\n\r\n", False),
    ],
)
def test_only_a_browser_navigating_is_a_page_load(raw, page_load):
    request = dashboards.parse_request(raw)
    assert request is not None and dashboards.is_page_load(request) is page_load


def test_a_request_is_read_with_its_query_apart_and_anything_else_is_none():
    request = dashboards.parse_request(b"GET /a/b?c=1 HTTP/1.1\r\nX-Thing:  y \r\n\r\nbody")
    assert request == dashboards.Request("GET", "/a/b", {"x-thing": "y"}, "c=1")
    assert dashboards.parse_request(b"GET /a HTTP/1.1\r\n\r\n").query == ""
    assert dashboards.parse_request(b"\x16\x03\x01 TLS hello") is None
    assert dashboards.parse_request(b"") is None


def test_the_starting_page_escapes_the_project_and_polls_the_wake_path():
    status, _, rest = dashboards.starting_page("<a&b>").partition(b"\r\n")
    assert status == b"HTTP/1.1 503 Service Unavailable"
    text = rest.decode()
    assert "Cache-Control: no-store" in text and "text/html" in text
    assert "&lt;a&amp;b&gt;" in text and "<a&b>" not in text
    assert f'fetch("{dashboards.WAKE_PATH}"' in text and "$" + "PROJECT" not in text
    assert "<title>&lt;a&amp;b&gt; (starting)</title>" in text
    assert 'document.title.replace("(starting)", "(offline)")' in text, "a failed wake"


def test_the_starting_page_loads_the_dashboard_that_answers_its_poll():
    """Robo QA of #1319: the poll went out on a connection already forwarded to the app,
    whose own page came back, and the tab said "Waiting for the dashboard gateway" for 30 s
    with the app awake. Only a request that got no answer may say that."""
    script = dashboards.STARTING_PAGE.partition("async function poll()")[2]
    asking, _, reading = script.partition("s = await res.json();")
    assert asking.index("await fetch(") < asking.index("} catch") < asking.index("Waiting for")
    assert reading.index("catch") < reading.index("location.reload()") < reading.index("s.output")
    assert "Waiting for" not in reading


def test_the_offline_page_links_where_else_to_go():
    page = dashboards.offline_page("p", "gone", (("<a>", "http://a/?b&c"),), "404 Not Found")
    assert page.startswith(b"HTTP/1.1 404 Not Found")
    assert b'<li><a href="http://a/?b&amp;c">&lt;a&gt;</a></li>' in page
    assert b"<ul>" not in dashboards.offline_page("p", "gone")


def test_page_status_asks_as_a_browser_does(tmp_path):
    asked: list[str] = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers["Accept"])
            self.send_error(404)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert dashboards.page_status(server.server_address[1], "/") == 404
    finally:
        server.shutdown()
        server.server_close()
    assert asked[0].startswith("text/html")
    assert dashboards.page_status(server.server_address[1], "/") == 0, "nothing answers"


def test_the_offline_page_is_titled_with_the_project_and_escapes_the_reason():
    status, _, rest = dashboards.offline_page("<a&b>", "no $PROJECT <x>").partition(b"\r\n")
    assert status == b"HTTP/1.1 503 Service Unavailable"
    text = rest.decode()
    assert "text/html" in text and "<title>&lt;a&amp;b&gt; (offline)</title>" in text
    assert "no $PROJECT &lt;x&gt;" in text and "$WHY" not in text


# --- forwarding, over real loopback sockets --------------------------------------------


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"hello {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


class FakeBackend:
    remote = ""
    views = None

    def __init__(self, port=0, error=None):
        self.port = port
        self.error = error
        self.wakes = 0
        self.touches = 0
        self.losses = 0

    def refresh(self):
        """Its checkout never moves."""

    def wake(self):
        self.wakes += 1
        if self.error:
            raise dashboards.WakeError(self.error)
        return self.port

    def touch(self):
        self.touches += 1

    def lost(self):
        self.losses += 1


def gateway_for(backend):
    """A listener on a free port handing every connection to `backend`."""
    server = dashboards.listen(0)

    def accept():
        while True:
            try:
                client, _address = server.accept()
            except OSError:
                return
            threading.Thread(
                target=dashboards.serve_connection, args=(client, backend), daemon=True
            ).start()

    threading.Thread(target=accept, daemon=True).start()
    return server


def get(port, path="/x"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


def test_a_request_is_forwarded_to_the_woken_dashboard(upstream):
    backend = FakeBackend(port=upstream)
    server = gateway_for(backend)
    try:
        assert get(server.getsockname()[1]) == (200, "hello /x")
    finally:
        server.close()
    assert backend.wakes == 1 and backend.touches >= 2


def test_a_connection_that_sends_nothing_wakes_nothing(upstream):
    backend = FakeBackend(port=upstream)
    server = gateway_for(backend)
    try:
        with socket.create_connection(server.getsockname(), timeout=5):
            pass
        time.sleep(0.2)
    finally:
        server.close()
    assert backend.wakes == 0


def test_a_dashboard_that_cannot_wake_answers_503_with_the_reason():
    backend = FakeBackend(error="no checkout at C:/x")
    server = gateway_for(backend)
    try:
        status, body = get(server.getsockname()[1])
    finally:
        server.close()
    assert status == 503 and "no checkout at C:/x" in body


def test_a_refused_dial_counts_the_dashboard_lost_and_retries_once():
    closed = dashboards.free_port()
    backend = FakeBackend(port=closed)
    server = gateway_for(backend)
    try:
        status, body = get(server.getsockname()[1])
    finally:
        server.close()
    assert status == 503 and "accepted no connection" in body
    assert backend.wakes == 2 and backend.losses == 2


class AsleepBackend(FakeBackend):
    """A `FakeBackend` the page-load path can ask about, recording background wakes."""

    def __init__(self, port=0, ready=False):
        super().__init__(port=port)
        self.dashboard = Dashboard(project="photo<lab>", port=9100, command=("x",))
        self.serving = ready
        self.kicks = 0

    def ready(self):
        return self.serving

    def wake_in_background(self):
        self.kicks += 1

    def progress(self):
        return {"awake": self.serving, "waking": True, "seconds": 3}


def navigate(port, path="/"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path, headers={"Sec-Fetch-Mode": "navigate"})
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


def test_a_page_load_on_an_asleep_dashboard_gets_the_starting_page_at_once(upstream):
    backend = AsleepBackend(port=upstream)
    server = gateway_for(backend)
    try:
        status, body = navigate(server.getsockname()[1])
    finally:
        server.close()
    assert status == 503 and "Starting photo&lt;lab&gt;" in body
    assert backend.kicks == 1 and backend.wakes == 0, "nothing waited on the wake"


def test_a_page_load_on_a_serving_dashboard_is_forwarded(upstream):
    backend = AsleepBackend(port=upstream, ready=True)
    server = gateway_for(backend)
    try:
        assert navigate(server.getsockname()[1], "/home") == (200, "hello /home")
    finally:
        server.close()
    assert backend.kicks == 0 and backend.wakes == 1


def test_an_api_call_on_an_asleep_dashboard_still_waits_for_the_wake(upstream):
    backend = AsleepBackend(port=upstream)
    server = gateway_for(backend)
    try:
        assert get(server.getsockname()[1], "/api") == (200, "hello /api")
    finally:
        server.close()
    assert backend.kicks == 0 and backend.wakes == 1


def test_the_wake_path_is_answered_by_the_gateway_and_wakes_nothing(upstream):
    backend = AsleepBackend(port=upstream)
    server = gateway_for(backend)
    try:
        status, body = get(server.getsockname()[1], dashboards.WAKE_PATH + "?t=1")
    finally:
        server.close()
    assert status == 200 and json.loads(body) == {"awake": False, "waking": True, "seconds": 3}
    assert backend.wakes == 0 and backend.kicks == 0


def test_probe_http_counts_any_answer_and_nothing_else(upstream):
    assert dashboards.probe_http(upstream, "/missing")
    assert not dashboards.probe_http(dashboards.free_port(), "/", timeout=0.5)


def test_a_probe_of_a_closed_port_does_not_wait_for_windows_to_refuse_it():
    """Two seconds an address, so a server up in under one was seen after four."""
    started = time.monotonic()
    assert not dashboards.probe_http(dashboards.free_port(), "/")
    assert time.monotonic() - started < 1.5


def test_a_slow_first_answer_still_counts_once_connected(upstream, monkeypatch):
    slow = Hello.do_GET

    def late(self):
        time.sleep(dashboards.CONNECT_TIMEOUT * 2)
        slow(self)

    monkeypatch.setattr(Hello, "do_GET", late)
    assert dashboards.probe_http(upstream, "/")


def test_a_dashboard_listening_only_on_ipv6_loopback_is_served():
    """Vite binds `localhost`, which Node resolved to `::1` alone on the dashboard host:
    photolab served there and the gateway waited out its whole wake (1e104b0e)."""

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = Server(("::1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        assert dashboards.probe_http(port, "/")
        with dashboards.connect(port) as sock:
            assert sock.getpeername()[:2] == ("::1", port)
    finally:
        server.shutdown()
        server.server_close()


def test_a_port_that_moves_back_to_ipv4_is_dialled_there(upstream, monkeypatch):
    monkeypatch.setitem(dashboards.ANSWERED_ON, upstream, "::1")
    assert dashboards.probe_http(upstream, "/")
    with dashboards.connect(upstream) as sock:
        assert sock.getpeername() == ("127.0.0.1", upstream)


def test_a_taken_port_is_logged_once_and_retried(tmp_path):
    lines: list[str] = []
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    calls = {"n": 0}

    def bind(_port):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("in use")
        return dashboards.listen(0)

    gateway = dashboards.Gateway([backend], log=lines.append, bind=bind)
    try:
        gateway.bind_missing()
        gateway.bind_missing()
        assert sum("taken" in line for line in lines) == 1
        assert "p" not in gateway.listeners
        gateway.bind_missing()
        assert "p" in gateway.listeners
    finally:
        gateway.close()


def test_the_gateway_writes_its_state(tmp_path):
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    state = tmp_path / "state.json"
    gateway = dashboards.Gateway(
        [backend], log=lambda _line: None, state_path=state, bind=lambda _p: dashboards.listen(0)
    )
    try:
        gateway.tick()
    finally:
        gateway.close()
    payload = json.loads(state.read_text(encoding="utf-8"))
    assert payload["dashboards"]["p"]["url"] == "http://127.0.0.1:9100/"
    assert payload["dashboards"]["p"]["awake"] is False


def test_the_log_starts_over_and_appends(tmp_path):
    path = tmp_path / "logs" / "dashboards.log"
    path.parent.mkdir()
    path.write_text("old\n", encoding="utf-8")
    log = dashboards.Log(path)
    log("one")
    log("two")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [line.split(" ", 1)[1] for line in lines] == ["one", "two"]


def test_status_is_the_default_verb():
    assert dashboards.build_parser().parse_args([]).verb is None
    assert dashboards.build_parser().parse_args(["open", "p"]).project == "p"


def test_pump_copies_until_close_and_passes_the_close_on():
    left, right = socket.socketpair()
    out_left, out_right = socket.socketpair()
    touched: list[int] = []
    try:
        left.sendall(b"abc")
        left.shutdown(socket.SHUT_WR)
        dashboards.pump(right, out_left, lambda: touched.append(1))
        assert out_right.recv(10) == b"abc"
        assert out_right.recv(10) == b""
        assert touched
    finally:
        for sock in (left, right, out_left, out_right):
            sock.close()


def test_connect_dials_loopback(upstream):
    with dashboards.connect(upstream) as sock:
        assert sock.getpeername()[1] == upstream


def test_run_quiet_turns_a_missing_program_into_a_returncode():
    result = dashboards.run_quiet(["no-such-program-devkit-dashboards"])
    assert result.returncode == 1 and result.stderr


def test_spawn_writes_its_output_and_kill_tree_stops_it(tmp_path):
    output = tmp_path / "logs" / "p.log"
    process = dashboards.spawn(
        [sys.executable, "-c", "print('up', flush=True); import time; time.sleep(60)"],
        tmp_path,
        output,
    )
    deadline = time.monotonic() + 20
    while b"up" not in output.read_bytes() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert b"up" in output.read_bytes()
    dashboards.kill_tree(process)
    assert process.poll() is not None


def test_read_state_tolerates_a_missing_or_broken_file(tmp_path):
    assert dashboards.read_state(tmp_path / "none.json") == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert dashboards.read_state(broken) == {}


def test_the_gateway_run_ticks_until_closed(tmp_path):
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    state = tmp_path / "state.json"
    gateway = dashboards.Gateway(
        [backend], log=lambda _line: None, state_path=state, bind=lambda _p: dashboards.listen(0)
    )
    gateway.closing.set()
    gateway.run(tick_seconds=0)
    gateway.close()
    assert state.is_file()


def test_the_gateway_rereads_path_before_it_starts_anything_and_on_every_tick(
    tmp_path, monkeypatch
):
    # 09c9f29e: pip's uv was removed and winget's added while a gateway ran, so every
    # `uv run` dashboard it started from then on found no uv.
    calls: list[str] = []
    monkeypatch.setattr(dashboards.machine_path, "refresh", lambda: calls.append("path"))
    gateway = quiet_gateway(Machine().backend(HOST_DASHBOARD, tmp_path), lambda: False)

    def tick():
        calls.append("tick")
        if calls.count("tick") == 2:
            gateway.closing.set()

    monkeypatch.setattr(gateway, "tick", tick)
    try:
        gateway.run(tick_seconds=0)
    finally:
        gateway.close()
    assert calls == ["path", "tick", "path", "tick"]


# --- the gateway redeploying itself -----------------------------------------------------


class Loaded:
    def __init__(self, path):
        self.__file__ = str(path)


def test_own_sources_are_the_loaded_modules_under_scripts_only(tmp_path):
    scripts = tmp_path / "scripts"
    (scripts / "hooks").mkdir(parents=True)
    mine, nested, foreign = scripts / "a.py", scripts / "hooks" / "b.py", tmp_path / "c.py"
    modules = {
        "a": Loaded(mine),
        "b": Loaded(nested),
        "c": Loaded(foreign),
        "builtin": object(),
        "namespace": type("M", (), {"__file__": None})(),
    }
    found = dashboards.own_sources(modules, scripts)
    assert found == tuple(sorted({mine.resolve(), nested.resolve()}))


def test_fingerprint_follows_content_and_survives_a_missing_file(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("one", encoding="utf-8")
    first = dashboards.fingerprint([path])
    assert dashboards.fingerprint([path]) == first
    path.write_text("two", encoding="utf-8")
    assert dashboards.fingerprint([path]) != first
    missing = dashboards.fingerprint([tmp_path / "gone.py"])
    assert missing and missing != dashboards.fingerprint([path])


def own_code(tmp_path, machine):
    source = tmp_path / "dashboards.py"
    source.write_text("old", encoding="utf-8")
    return source, dashboards.OwnCode.now(tmp_path, [source], machine.run)


def test_own_code_is_fresh_while_its_files_read_the_same_and_asks_git_nothing(tmp_path):
    machine = Machine()
    _source, own = own_code(tmp_path, machine)
    assert own.head == "c1"
    machine.commands.clear()
    machine.head = Head("main", "c2")
    assert not own.stale()
    assert machine.commands == []


def test_own_code_is_stale_once_merged_code_changed_a_file_it_loaded(tmp_path):
    machine = Machine()
    source, own = own_code(tmp_path, machine)
    source.write_text("new", encoding="utf-8")
    assert not own.stale()  # an edit with HEAD where it was is someone working there
    machine.head = Head("feature", "c2")
    assert not own.stale()  # a feature branch is never deployed
    machine.head = Head("main", "c2")
    assert own.stale()


def test_own_code_with_an_unreadable_head_never_goes_stale(tmp_path):
    source = tmp_path / "dashboards.py"
    source.write_text("old", encoding="utf-8")

    def broken(argv, **_kwargs):
        return completed(argv, 128)

    own = dashboards.OwnCode.now(tmp_path, [source], broken)
    assert own.head == ""
    source.write_text("new", encoding="utf-8")
    assert not own.stale()


def quiet_gateway(backend, stale, lines=None):
    return dashboards.Gateway(
        [backend],
        log=(lines if lines is not None else []).append,
        bind=lambda _p: dashboards.listen(0),
        stale=stale,
    )


def test_the_gateway_stops_for_merged_code_once_nothing_is_awake(tmp_path):
    lines: list[str] = []
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    gateway = quiet_gateway(backend, lambda: True, lines)
    try:
        assert gateway.run(tick_seconds=0)  # returns rather than looping, saying it is merged
    finally:
        gateway.close()
    assert dashboards.HANDOVER_LINE in lines


def test_a_closed_gateway_says_it_was_not_replaced(tmp_path):
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    gateway = quiet_gateway(backend, lambda: False)
    gateway.closing.set()
    try:
        assert gateway.run(tick_seconds=0) is False
    finally:
        gateway.close()


def test_serve_exits_restart_once_merged_code_replaced_it_and_keeps_the_log(tmp_path, monkeypatch):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    (tmp_path / "p").mkdir()
    (devkit / dashboards.ARTIFACT).write_text("2026-12-18T22:00:00-05:00 earlier\n", "utf-8")
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    monkeypatch.setattr(dashboards.Gateway, "run", lambda self: True)  # binds nothing
    dashboard = Dashboard(project="p", port=9100, command=("s", "{port}"))
    restart = dashboards.resident.RESTART_EXIT
    assert dashboards.serve(devkit, [dashboard], [], fresh=False) == restart
    log = (devkit / dashboards.ARTIFACT).read_text(encoding="utf-8")
    assert log.startswith("2026-12-18T22:00:00-05:00 earlier\n") and "gateway stopped" in log
    monkeypatch.setattr(dashboards.Gateway, "run", lambda self: False)
    assert dashboards.serve(devkit, [dashboard], []) == 0
    assert "earlier" not in (devkit / dashboards.ARTIFACT).read_text(encoding="utf-8")


def test_supervised_starts_the_log_over_and_supervises_the_merged_gateway(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    (tmp_path / dashboards.ARTIFACT).write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "no job objects here")
    handed: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        dashboards.resident, "supervise", lambda name, log, argv: handed.append((name, argv)) or 7
    )
    assert dashboards.supervised(tmp_path) == 7
    script = Path(dashboards.__file__).resolve()
    assert handed == [("gateway", dashboards.resident.child_argv(script, "gateway"))]
    log = (tmp_path / dashboards.ARTIFACT).read_text(encoding="utf-8")
    assert "old" not in log and "may outlive this supervisor: no job objects here" in log


HANDED = f"2026-12-18T22:04:14-05:00 {dashboards.HANDOVER_LINE}"


def test_a_handover_ends_at_the_first_port_listening_again():
    now = _dt.datetime.fromisoformat("2026-12-18T23:00:00-05:00")
    lines = [
        "2026-12-18T18:45:04-05:00 devkit: listening on http://127.0.0.1:8790/",
        HANDED,
        "2026-12-18T22:04:14-05:00 gateway stopped",
        "2026-12-18T22:04:15-05:00 starting the merged gateway",
        "2026-12-18T22:04:17-05:00 devkit: listening on http://127.0.0.1:8790/",
        "2026-12-18T22:04:18-05:00 data-lake: listening on http://127.0.0.1:8791/",
    ]
    gaps = dashboards.resident.restart_gaps(
        lines, now, dashboards.HANDOVER_LINE, dashboards.listening
    )
    assert gaps == [3.0]
    assert not dashboards.listening("gateway stopped")


def test_main_gaps_prints_the_checks_numbers(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    assert dashboards.main(["gaps"]) == 0
    assert capsys.readouterr().out.splitlines() == ["restarts = 0", "longest_gap_seconds = 0"]
    (tmp_path / "logs").mkdir()
    listening = "2026-12-18T22:04:44-05:00 devkit: listening on http://127.0.0.1:8790/"
    (tmp_path / dashboards.ARTIFACT).write_text(f"{HANDED}\n{listening}\n", encoding="utf-8")
    assert dashboards.main(["gaps"]) == 0
    assert capsys.readouterr().out.splitlines() == ["restarts = 1", "longest_gap_seconds = 30"]


def test_merged_gateway_code_waits_an_hour_at_most_for_an_awake_dashboard(tmp_path):
    """Robo QA of #1314: desktop-b9fc8vp's gateway served replaced code for over four
    hours, since one of its seven dashboards was always awake."""
    machine = Machine()
    backend = machine.backend(HOST_DASHBOARD, tmp_path)
    stale = [False]
    asked: list[int] = []
    gateway = quiet_gateway(backend, lambda: asked.append(1) or stale[0])
    gateway.clock = machine.clock
    try:
        backend.awake = True
        machine.clock.advance(5 * dashboards.HANDOVER_WAIT)
        assert not gateway.retiring(), "the hour runs from the merge, not from the start"
        stale[0] = True
        assert not gateway.retiring()
        asked.clear()
        machine.clock.advance(dashboards.HANDOVER_WAIT - 1)
        assert not gateway.retiring()
        assert asked == [], "known to be replaced: git is not asked again every tick"
        machine.clock.advance(1)
        assert gateway.retiring()
        stale[0] = False  # the checkout left the default branch meanwhile
        assert not gateway.retiring()
        stale[0] = True
        assert not gateway.retiring(), "the hour starts over"
        backend.awake = False
        assert gateway.retiring(), "at once, when nobody is cut off"
    finally:
        backend.awake = False
        gateway.close()


def test_a_gateway_with_no_staleness_check_or_a_failing_one_keeps_serving(tmp_path):
    lines: list[str] = []
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    assert not quiet_gateway(backend, None).retiring()

    def broken():
        raise OSError("git vanished")

    gateway = quiet_gateway(backend, broken, lines)
    try:
        assert not gateway.retiring()
    finally:
        gateway.close()
    assert any("git vanished" in line for line in lines)


def registry_with(tmp_path, entries) -> Path:
    """A devkit checkout under `tmp_path` whose `projects.toml` declares `entries`, each
    a command dashboard on an explicit port -- never the live registry: these run in CI."""
    devkit = tmp_path / "devkit"
    (devkit / "logs").mkdir(parents=True)
    text = ""
    for project, entry in entries.items():
        command = ", ".join(json.dumps(part) for part in entry["command"])
        text += f'[settings."{dashboards.SETTING}".{project}]\ncommand = [{command}]\n'
        text += f"port = {entry['port']}\n"
    (devkit / "projects.toml").write_text(text, encoding="utf-8")
    return devkit


def test_declared_reads_the_registry_of_the_checkout(tmp_path):
    missing = tmp_path / "nowhere"
    found, notes = dashboards.declared(missing)
    assert found == [] and len(notes) == 1 and "no projects.toml" in notes[0]
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    found, notes = dashboards.declared(devkit)
    assert [d.project for d in found] == ["p"] and notes == []
    assert dashboards.checkout_of("p", devkit) == tmp_path / "p"


def test_home_prefers_devkit_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    assert dashboards.home() == tmp_path


def test_serve_with_no_checkout_on_this_pc_serves_nothing(tmp_path, monkeypatch):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    dashboard = Dashboard(project="p", port=9100, command=("s", "{port}"))
    monkeypatch.setattr(dashboards, "checkout_of", lambda project, root: tmp_path / "absent")
    assert dashboards.serve(devkit, [dashboard], ["a note"]) == 0
    log = (devkit / dashboards.ARTIFACT).read_text(encoding="utf-8")
    assert "note: a note" in log and "no checkout on this PC" in log
    assert "nothing to serve" in log


def test_main_status_and_open(tmp_path, monkeypatch, capsys):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    monkeypatch.setenv("DEVKIT_DIR", str(devkit))
    opened: list[str] = []
    monkeypatch.setattr(dashboards.webbrowser, "open", opened.append)
    assert dashboards.main([]) == 0
    assert "no gateway has served it" in capsys.readouterr().out
    assert dashboards.main(["open", "p"]) == 0
    assert opened == ["http://127.0.0.1:9100/"]
    assert dashboards.main(["open", "q"]) == 2
    assert "declares no dashboard" in capsys.readouterr().out
    assert dashboards.main(["scripts", "p"]) == 0
    assert opened[-1] == "http://127.0.0.1:9100/.devkit-gateway/scripts"
    assert dashboards.main(["scripts", "q"]) == 2


# --- the scripts page, answered by the gateway itself ----------------------------------


class ScriptsBackend(FakeBackend):
    """A backend whose port serves a scripts page; it must never be woken for one."""

    def __init__(self, scripts):
        super().__init__(error="woken for a scripts request")
        self.scripts = scripts


def scripts_runner(tmp_path, port, started):
    checkout = tmp_path / "p"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "scripts" / "tool.py").write_text("print('hi')\n", encoding="utf-8")
    (checkout / ".devkit.toml").write_text(
        '[[scripts.run]]\nname = "tool"\ndescription = "says hi"\n'
        'command = ["{python}", "scripts/tool.py"]\n',
        encoding="utf-8",
    )

    def start(argv, cwd, output):
        started.append(argv)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("hi\n", encoding="utf-8")
        return subprocess.Popen([sys.executable, "-c", "pass"])

    return script_runs.ScriptRunner(
        script_runs.Place("p", checkout, port, tmp_path / "out"),
        python="py",
        token="t0ken",
        machinery=script_runs.RunMachinery(start=start),
    )


def exchange(port, raw: bytes) -> tuple[int, bytes]:
    """Send `raw`, its body (if any) a moment after its head, and read the whole answer:
    a body the gateway must wait for, as a browser's POST often is."""
    head, mark, body = raw.partition(b"\r\n\r\n")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(head + mark + body[:3])
        if body[3:]:
            time.sleep(0.05)
            sock.sendall(body[3:])
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    status, _, payload = answer.partition(b"\r\n\r\n")
    return int(status.split(b" ")[1]), payload


def test_the_scripts_page_runs_a_listed_script_without_waking_the_dashboard(tmp_path):
    started: list[list[str]] = []
    server = dashboards.listen(0)
    port = server.getsockname()[1]
    backend = ScriptsBackend(scripts_runner(tmp_path, port, started))
    serve_on(server, backend)
    host = f"Host: 127.0.0.1:{port}\r\n".encode()
    try:
        status, page = exchange(port, b"GET /.devkit-gateway/scripts HTTP/1.1\r\n" + host + b"\r\n")
        assert status == 200 and b"t0ken" in page and b"p scripts" in page
        body = b'{"name": "tool", "values": {}}'
        post = (
            b"POST /.devkit-gateway/scripts/run HTTP/1.1\r\n"
            + host
            + b"X-Devkit-Token: t0ken\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        status, said = exchange(port, post)
        assert status == 202, said
        assert started == [["py", "scripts/tool.py"]]
        forged = post.replace(b"t0ken", b"guess")
        assert exchange(port, forged)[0] == 403
        rebound = post.replace(host, b"Host: evil.example:80\r\n")
        assert exchange(port, rebound)[0] == 403
    finally:
        server.close()
    assert backend.wakes == 0


def serve_on(server, backend):
    """`gateway_for`, on a listener opened before the backend was built."""

    def accept():
        while True:
            try:
                client, _address = server.accept()
            except OSError:
                return
            threading.Thread(
                target=dashboards.serve_connection, args=(client, backend), daemon=True
            ).start()

    threading.Thread(target=accept, daemon=True).start()


def test_serve_scripts_answers_on_the_socket_it_is_handed(tmp_path):
    """`serve_scripts` alone, over a socket pair: the answer, then nothing woken."""
    started: list[list[str]] = []
    backend = ScriptsBackend(scripts_runner(tmp_path, 9100, started))
    raw = b"GET /.devkit-gateway/scripts/state HTTP/1.1\r\nHost: 127.0.0.1:9100\r\n\r\n"
    ours, theirs = socket.socketpair()
    with ours, theirs:
        dashboards.serve_scripts(ours, raw, dashboards.parse_request(raw), backend)
        ours.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := theirs.recv(65536):
            answer += chunk
    assert answer.startswith(b"HTTP/1.1 200 OK") and b'"name": "tool"' in answer
    assert backend.wakes == 0 and started == []
    assert Dashboard(project="p", port=9100).scripts_url == (
        "http://127.0.0.1:9100/.devkit-gateway/scripts"
    )


def test_a_port_with_no_runner_has_no_scripts_page():
    backend = FakeBackend(error="woken for a scripts request")
    backend.scripts = None
    server = gateway_for(backend)
    try:
        status, _body = get(server.getsockname()[1], "/.devkit-gateway/scripts")
    finally:
        server.close()
    assert status == 404 and backend.wakes == 0


class Peer:
    """A socket that hands back `chunks`, then end of stream."""

    def __init__(self, *chunks):
        self.chunks = list(chunks)

    def recv(self, _size):
        return self.chunks.pop(0) if self.chunks else b""


def test_a_body_is_read_past_the_first_chunk_up_to_its_length():
    first = b"POST /x HTTP/1.1\r\nContent-Length: 6\r\n\r\nab"
    request = dashboards.parse_request(first)
    assert dashboards.read_body(Peer(b"cd", b"efgh"), first, request) == b"abcdef"
    assert dashboards.read_body(Peer(), first, request) is None
    big = b"POST /x HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % (dashboards.BODY_MAX + 1)
    assert dashboards.read_body(Peer(), big, dashboards.parse_request(big)) is None
    bare = b"GET /x HTTP/1.1\r\n\r\n"
    assert dashboards.read_body(Peer(), bare, dashboards.parse_request(bare)) == b""


def test_the_gateway_never_retires_while_a_script_runs(tmp_path):
    started: list[list[str]] = []
    runner = scripts_runner(tmp_path, 9100, started)
    backend = Machine().backend(HOST_DASHBOARD, tmp_path)
    backend.scripts = runner
    gateway = quiet_gateway(backend, lambda: True)
    try:
        runner.busy = lambda: True
        assert not gateway.retiring()
        runner.busy = lambda: False
        assert gateway.retiring()
    finally:
        gateway.close()


# --- a dashboard another PC runs -------------------------------------------------------


def test_an_entry_runs_on_the_default_host_unless_it_names_its_own():
    found, notes = dashboards.parse_setting(
        setting(
            {
                "a": {"command": ["s", "{port}"], "port": 9100},
                "b": {"command": ["s", "{port}"], "port": 9101, "host": "PC-Two.tail12.ts.net"},
            }
        ),
        no_port,
        "pc-one",
    )
    assert notes == []
    assert [(d.project, d.host) for d in found] == [("a", "pc-one"), ("b", "pc-two")]


def test_with_no_host_anywhere_every_pc_runs_its_own():
    found, _notes = dashboards.parse_setting(
        setting({"a": {"command": ["s", "{port}"], "port": 9100}}), no_port
    )
    assert found[0].host == ""


@pytest.mark.parametrize("host", ["", "  ", "...", 7, None, ["pc"]])
def test_a_host_that_names_no_pc_is_a_note(host):
    found, notes = dashboards.parse_setting(
        setting({"p": {"command": ["s", "{port}"], "port": 9100, "host": host}}), no_port
    )
    assert found == [] and notes == ["p: `host` must be a PC's name"]


def test_a_host_can_never_reach_ssh_as_an_option():
    host = dashboards.parse_host("-oProxyCommand=calc")
    assert host and not host.startswith("-")


def test_the_default_host_setting_is_read_or_named_as_wrong():
    assert dashboards.default_host_of(None) == ("", [])
    assert dashboards.default_host_of("Desktop-B9FC8VP") == ("desktop-b9fc8vp", [])
    host, notes = dashboards.default_host_of(3)
    assert host == "" and dashboards.HOST_SETTING in notes[0]


def test_declared_reads_the_default_host(tmp_path):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    text = (devkit / "projects.toml").read_text(encoding="utf-8")
    head = f'[settings]\n"{dashboards.HOST_SETTING}" = "pc-b"\n\n'
    (devkit / "projects.toml").write_text(head + text, encoding="utf-8")
    found, notes = dashboards.declared(devkit)
    assert notes == [] and found[0].host == "pc-b"


@pytest.mark.parametrize(
    ("host", "here", "remote"),
    [
        ("", ("pc-a",), ""),
        ("pc-a", ("pc-a",), ""),
        ("pc-a", ("renamed", "PC-A"), ""),
        ("pc-b", ("pc-a", "PC-A"), "pc-b"),
    ],
)
def test_a_dashboard_is_remote_only_where_its_host_is_not_this_pc(host, here, remote):
    dashboard = Dashboard(project="p", port=9100, command=("s", "{port}"), host=host)
    assert dashboards.remote_host(dashboard, here) == remote


def test_names_here_include_the_hostname(monkeypatch):
    monkeypatch.setattr(dashboards.socket, "gethostname", lambda: "DESKTOP-X")
    assert "DESKTOP-X" in dashboards.names_here()


def test_the_tunnel_holds_loopback_at_both_ends_and_never_prompts():
    argv = dashboards.tunnel_argv("pc-b", 50123, 8790)
    assert argv[0] == "ssh" and argv[-1] == "pc-b" and "-N" in argv
    assert argv[argv.index("-L") + 1] == "127.0.0.1:50123:127.0.0.1:8790"
    for option in ("BatchMode=yes", "ExitOnForwardFailure=yes"):
        assert option in argv


class RemoteMachine(Machine):
    """A `Machine` that also records the path each probe asked for."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.paths: list[str] = []

    def probe(self, port, path):
        self.paths.append(path)
        return super().probe(port, path)

    def backend(self, dashboard, checkout):
        made = super().backend(dashboard, checkout)
        made.remote = "pc-b"
        return made


REMOTE_CONTAINER = Dashboard(
    project="p", port=9100, service="app", backend_port=19100, start_seconds=600, host="pc-b"
)


def test_waking_a_remote_dashboard_opens_a_tunnel_to_its_hosts_gateway(tmp_path):
    machine = RemoteMachine(ready_after=1)
    backend = machine.backend(REMOTE_CONTAINER, tmp_path / "no-checkout-here")
    port = backend.wake()
    assert machine.started == [dashboards.tunnel_argv("pc-b", port, 9100)]
    assert set(machine.paths) == {dashboards.WAKE_PATH}, "asks the gateway, wakes nothing"
    assert not any(c[:1] in (["docker"], ["git"]) for c in machine.commands)
    assert backend.state()["host"] == "pc-b"


def test_a_tunnel_that_never_reaches_the_host_names_it(tmp_path):
    machine = RemoteMachine(ready_after=10**6)
    backend = machine.backend(REMOTE_CONTAINER, tmp_path)
    with pytest.raises(dashboards.WakeError, match=r"pc-b's gateway did not answer on port 9100"):
        backend.wake()
    assert machine.stopped, "the tunnel is closed, not left half open"
    assert machine.clock.now - 1000.0 < REMOTE_CONTAINER.start_seconds


def test_an_ssh_that_exits_says_what_it_printed(tmp_path):
    machine = RemoteMachine(ready_after=10**6)

    def start(argv, cwd, output):
        output.write_text("ssh: connect to host pc-b port 22: Connection timed out\n")
        process = machine.start(argv, cwd, output)
        process.returncode = 255
        return process

    backend = machine.backend(REMOTE_CONTAINER, tmp_path)
    backend.start = start
    with pytest.raises(dashboards.WakeError, match="Connection timed out"):
        backend.wake()


def test_a_remote_dashboard_sleeps_by_closing_its_tunnel_and_is_never_adopted(tmp_path):
    machine = RemoteMachine()
    backend = machine.backend(REMOTE_CONTAINER, tmp_path)
    backend.tick()
    assert not backend.awake and machine.paths == [], "no compose service of its own to adopt"
    backend.wake()
    machine.clock.advance(31 * 60)
    backend.tick()
    assert not backend.awake and machine.stopped == [machine.process]
    assert not any(c[:1] == ["docker"] for c in machine.commands)


def test_a_dashboard_whose_host_is_off_says_so_without_waiting_on_ssh(tmp_path):
    machine = RemoteMachine()
    machine.peer_says = False
    backend = machine.backend(REMOTE_CONTAINER, tmp_path)
    with pytest.raises(dashboards.WakeError, match="pc-b, the PC that runs it, is off: power it"):
        backend.wake()
    assert machine.started == [], "neither ssh nor the dashboard itself"
    assert not any(c[:1] == ["docker"] for c in machine.commands)


STAND_IN = Dashboard(
    project="p", port=9100, command=("serve", "{port}"), host="pc-b", stand_in=True
)


def test_a_stand_in_runs_here_while_its_host_is_off_and_goes_back_after(tmp_path):
    """Robo QA of #1303: the page telling the owner to power on desktop-b9fc8vp was
    served by desktop-b9fc8vp, so every PC that was on answered 503."""
    machine = RemoteMachine()
    machine.peer_says = False
    backend = machine.backend(STAND_IN, tmp_path)
    port = backend.wake()
    assert machine.started == [["serve", str(port)]], "the dashboard itself, and no tunnel"
    assert backend.state()["standingIn"] and backend.state()["error"] == ""

    asked = len(machine.peers_asked)
    backend.tick()
    assert backend.awake and len(machine.peers_asked) == asked, "not asked on every tick"
    machine.clock.advance(dashboards.STAND_IN_CHECK_SECONDS)
    backend.touch()
    backend.tick()
    assert backend.awake and len(machine.peers_asked) == asked + 1, "still off: still here"

    machine.peer_says = True
    machine.clock.advance(dashboards.STAND_IN_CHECK_SECONDS)
    backend.touch()
    backend.tick()
    assert not backend.awake and any("pc-b is back" in line for line in machine.lines)
    port = backend.wake()
    assert machine.started[-1] == dashboards.tunnel_argv("pc-b", port, 9100)
    assert not backend.state()["standingIn"]


def test_a_stand_in_runs_here_when_the_tunnel_fails_whatever_tailscale_says(tmp_path):
    machine = RemoteMachine()
    machine.peer_says = None

    def start(argv, cwd, output):
        process = machine.start(argv, cwd, output)
        if argv[0] == "ssh":
            process.returncode = 255
        return process

    backend = machine.backend(STAND_IN, tmp_path)
    backend.start = start
    backend.wake()
    assert [argv[0] for argv in machine.started] == ["ssh", "serve"]
    assert backend.state()["standingIn"]


def test_a_stand_in_that_cannot_run_here_names_both_reasons(tmp_path):
    machine = RemoteMachine()
    machine.peer_says = False
    backend = machine.backend(STAND_IN, tmp_path / "absent")
    with pytest.raises(dashboards.WakeError, match=r"pc-b.* is off.*could not run here: no check"):
        backend.wake()
    assert not backend.state()["standingIn"]


def test_a_stand_in_restarts_on_merged_code(tmp_path):
    machine = RemoteMachine()
    machine.peer_says = False
    backend = machine.backend(STAND_IN, tmp_path)
    backend.wake()
    assert dashboards.stop_reason(backend) == ""
    machine.head = dashboards.Head("main", "c2")
    assert dashboards.stop_reason(backend) == "merged code; next request starts it"
    backend.tick()
    assert not backend.awake and any("merged code" in line for line in machine.lines)


@pytest.mark.parametrize(
    ("entry", "stand_in", "note"),
    [
        ({"command": ["s", "{port}"], "standIn": True}, True, ""),
        ({"command": ["s", "{port}"]}, False, ""),
        ({"command": ["s", "{port}"], "standIn": "yes"}, None, "`standIn` must be true"),
        ({"service": "app", "backendPort": 1, "standIn": True}, None, "on a `command` entry"),
    ],
)
def test_stand_in_is_read_off_a_command_entry_only(entry, stand_in, note):
    found, why = dashboards.parse_entry("p", {"port": 9100, **entry}, lambda _p: None, "pc-b")
    assert note in why and (found.stand_in if found else None) == stand_in


def test_devkits_own_dashboard_stands_in():
    """The live registry: the page that says a PC is off may not depend on that PC."""
    found, _notes = dashboards.declared(REPO_ROOT)
    assert next(d for d in found if d.project == "devkit").stand_in


@pytest.mark.parametrize(
    ("self_on", "peer_on", "said"),
    [(True, True, True), (True, False, False), (False, False, None)],
)
def test_peer_up_says_off_only_when_tailscale_is_sure(monkeypatch, self_on, peer_on, said):
    status = {
        "Self": {"HostName": "pc-a", "Online": self_on},
        "Peer": {"k": {"HostName": "PC-B", "Online": peer_on}},
    }
    monkeypatch.setattr(dashboards.tailnet_peers, "status", lambda: json.dumps(status))
    assert dashboards.peer_up("pc-b") is said
    assert dashboards.peer_up("pc-unknown") is None


def test_status_says_a_dashboard_is_standing_in():
    rows = {"listening": True, "host": "pc-b", "awake": True, "standingIn": True}
    (line,) = dashboards.status_lines([STAND_IN], {"dashboards": {"p": rows}})
    assert line.endswith("runs on pc-b, which is out of reach: awake here, idle 0 min")


def test_a_stand_in_serves_its_scripts_page_from_here(upstream):
    """The page links to it, and here no other gateway is there to answer."""
    backend = RemoteBackend(port=upstream, ready=True)
    backend.scripts = None
    backend.host = dashboards.HostWatch(lambda _host: False, lambda: 0.0, standing_in=True)
    server = gateway_for(backend)
    try:
        status, body = navigate(server.getsockname()[1], dashboards.script_runs.SCRIPTS_PATH)
    finally:
        server.close()
    assert (status, body) == (404, "no scripts page on this port\n"), "the gateway's own answer"
    assert backend.wakes == 0


class RemoteBackend(AsleepBackend):
    remote = "pc-b"
    host = dashboards.HostWatch(lambda _host: None, lambda: 0.0)


@pytest.mark.parametrize(
    "path",
    ["/", dashboards.WAKE_PATH, dashboards.script_runs.SCRIPTS_PATH],
)
def test_every_request_for_a_remote_dashboard_goes_through_the_tunnel(upstream, path):
    backend = RemoteBackend(port=upstream)
    server = gateway_for(backend)
    try:
        assert navigate(server.getsockname()[1], path) == (200, f"hello {path}")
    finally:
        server.close()
    assert backend.wakes == 1 and backend.kicks == 0


def test_a_page_load_on_a_dashboard_whose_pc_is_off_gets_a_titled_page():
    """2026-12-25: six tabs read `127.0.0.1:<port>`, because the 503 was plain text."""
    backend = RemoteBackend()
    backend.error = "pc-b, the PC that runs it, is off: power it on"
    server = gateway_for(backend)
    try:
        status, page = navigate(server.getsockname()[1])
        _status, text = get(server.getsockname()[1])
    finally:
        server.close()
    assert status == 503 and "<title>photo&lt;lab&gt; (offline)</title>" in page
    assert "pc-b, the PC that runs it, is off: power it on" in page
    assert text.startswith("dashboard unavailable: pc-b"), "not a page to a script"


def test_refusal_is_a_page_only_to_a_browser_navigating():
    backend = AsleepBackend()
    assert b"(offline)</title>" in dashboards.refusal(backend, PAGE_LOAD, "why")
    for other in (b"", b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", b"\x16\x03\x01"):
        assert dashboards.refusal(backend, other, "why") == dashboards.unavailable("why")


PAGE_LOAD = b"GET / HTTP/1.1\r\nHost: x\r\nSec-Fetch-Mode: navigate\r\n\r\n"


def test_answered_here_serves_the_starting_page_but_never_for_a_remote_dashboard():
    here, there = socket.socketpair()
    with here, there:
        asleep = AsleepBackend()
        assert dashboards.answered_here(here, PAGE_LOAD, asleep) and asleep.kicks == 1
        assert there.recv(65536).startswith(b"HTTP/1.1 503"), "the starting page, at once"
        assert not dashboards.answered_here(here, PAGE_LOAD, AsleepBackend(ready=True))
        remote = RemoteBackend()
        assert not dashboards.answered_here(here, PAGE_LOAD, remote) and remote.kicks == 0


def test_dial_upstream_tells_the_client_why_there_is_no_connection():
    here, there = socket.socketpair()
    with here, there:
        backend = FakeBackend(port=1)

        def refuse(port):
            raise OSError("refused")

        assert dashboards.dial_upstream(here, backend, refuse) is None
        assert backend.wakes == 2 and backend.losses == 2
        assert b"accepted no connection" in there.recv(65536)
        failing = FakeBackend(error="no checkout")
        assert dashboards.dial_upstream(here, failing, refuse) is None and failing.wakes == 1
        assert b"no checkout" in there.recv(65536)
        dialled = dashboards.dial_upstream(here, FakeBackend(port=7), lambda port: port)
        assert dialled == 7


def test_status_says_where_a_remote_dashboard_runs():
    dashboard = Dashboard(project="a", port=9100, command=("s", "{port}"), host="pc-b")
    rows = {"listening": True, "error": "", "host": "pc-b"}
    closed = dashboards.status_lines([dashboard], {"dashboards": {"a": rows}})
    assert closed[0].endswith("runs on pc-b, tunnel closed")
    rows.update(awake=True, idleSeconds=60)
    opened = dashboards.status_lines([dashboard], {"dashboards": {"a": rows}})
    assert opened[0].endswith("runs on pc-b, tunnel open, idle 1 min")


@pytest.mark.parametrize("checkout_here", [False, True])
def test_serve_stands_in_only_with_a_checkout_here(tmp_path, monkeypatch, checkout_here):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    checkout = tmp_path / "p"
    if checkout_here:
        checkout.mkdir(exist_ok=True)
    made: list[dashboards.Backend] = []

    def gateway(backends, **_kwargs):
        made.extend(backends)
        return types.SimpleNamespace(run=lambda: False, close=lambda: None)

    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    monkeypatch.setattr(dashboards, "names_here", lambda: ("pc-a",))
    monkeypatch.setattr(dashboards, "checkout_of", lambda project, root: checkout)
    monkeypatch.setattr(dashboards, "Gateway", gateway)
    own = types.SimpleNamespace(stale=lambda: False)
    monkeypatch.setattr(dashboards.OwnCode, "now", classmethod(lambda cls, *a, **k: own))
    assert dashboards.serve(devkit, [STAND_IN], []) == 0
    (backend,) = made
    assert backend.remote == "pc-b"
    assert backend.dashboard.stand_in is checkout_here
    assert backend.checkout == (checkout if checkout_here else devkit)
    assert (backend.scripts is not None) is checkout_here


def test_serve_forwards_a_remote_dashboard_with_no_checkout_here(tmp_path, monkeypatch):
    devkit = registry_with(tmp_path, {"p": {"command": ["s", "{port}"], "port": 9100}})
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    monkeypatch.setattr(dashboards, "names_here", lambda: ("pc-a",))
    monkeypatch.setattr(dashboards, "checkout_of", lambda project, root: tmp_path / "absent")
    made: list[dashboards.Gateway] = []

    class Stub:
        def __init__(self, backends, **_kwargs):
            self.backends = backends
            made.append(self)

        def run(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(dashboards, "Gateway", Stub)
    fresh = types.SimpleNamespace(stale=lambda: False)
    monkeypatch.setattr(dashboards.OwnCode, "now", classmethod(lambda cls, *a, **k: fresh))
    dashboard = Dashboard(project="p", port=9100, command=("s", "{port}"), host="pc-b")
    assert dashboards.serve(devkit, [dashboard], []) == 0
    (backend,) = made[0].backends
    assert backend.remote == "pc-b" and backend.scripts is None
    log = (devkit / dashboards.ARTIFACT).read_text(encoding="utf-8")
    assert "p: runs on pc-b; forwarded over ssh" in log
