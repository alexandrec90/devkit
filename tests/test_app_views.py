"""`app_views.py`: an app's worktrees, each at its own address on the gateway.

The routing, waking and stopping run through `dashboards.py`'s real gateway over loopback
sockets, with a stand-in dev server; which one to stop is decided over plain stubs.
"""

from __future__ import annotations

import http.client
import json
import re
import shutil
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

dashboards = load_script("scripts/dashboards.py")
app_views = dashboards.app_views
switch = load_script("scripts/dashboard_switch.py")

SKILL = REPO_ROOT / ".claude" / "skills" / "show" / "SKILL.md"

# Serves the folder it is given, saying which: `<folder name> <path>`.
SERVER = """
import http.server, pathlib, sys
tree, port = pathlib.Path(sys.argv[1]), int(sys.argv[2])
if (tree / "broken").exists():
    sys.exit("SyntaxError: the change does not parse")
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if not (tree / "page").exists():
            return self.send_error(404)
        body = f"{tree.name} {(tree / 'page').read_text()}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", port), Page).serve_forever()
"""


def make_tree(checkout: Path, name: str) -> Path:
    tree = checkout / ".claude" / "worktrees" / name
    tree.mkdir(parents=True)
    (tree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    (tree / "page").write_text("v1", encoding="utf-8")
    return tree


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "game"
    (root / ".git").mkdir(parents=True)
    (root / "page").write_text("v1", encoding="utf-8")
    return root


# --- names ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("jump-physics", "jump-physics"),
        ("Jump_Physics.2", "jump-physics-2"),
        ("--x--", "x"),
        ("___", ""),
        ("a" * 80, "a" * 63),
    ],
)
def test_a_worktrees_name_becomes_one_host_label(name, label):
    assert app_views.label_of(name) == label


@pytest.mark.parametrize(
    ("host", "label"),
    [
        ("127.0.0.1:5194", ""),
        ("localhost:5194", ""),
        ("[::1]:5194", ""),
        ("", ""),
        ("jump-physics.localhost:5194", "jump-physics"),
        ("Jump-Physics.LOCALHOST", "jump-physics"),
    ],
)
def test_the_host_header_names_the_worktree_or_the_main_checkout(host, label):
    assert app_views.host_label(host) == label


def test_only_folders_that_are_worktrees_have_an_address(checkout):
    assert app_views.trees(checkout) == {}
    tree = make_tree(checkout, "one")
    (checkout / ".claude" / "worktrees" / "husk").mkdir()
    first = make_tree(checkout, "a-b")
    make_tree(checkout, "a_b")
    assert app_views.trees(checkout) == {"one": tree, "a-b": first}


def test_a_path_is_located_in_its_worktree_or_its_checkout(checkout, tmp_path):
    tree = make_tree(checkout, "one")
    (tree / "src").mkdir()
    assert app_views.locate(tree / "src") == (checkout, tree)
    assert app_views.locate(tree) == (checkout, tree)
    (checkout / "src").mkdir()
    assert app_views.locate(checkout / "src") == (checkout, checkout)


# --- which server to stop ---------------------------------------------------------------


class Stub:
    def __init__(self, name, used, awake=True):
        self.dashboard = types.SimpleNamespace(project=name)
        self.last_used = used
        self.awake = awake

    def shutdown(self):
        self.awake = False


def views_over(stubs, limit=2):
    main, *others = stubs
    views = app_views.Views(main, Path("."), lambda *_: None, log=lambda _line: None, limit=limit)
    views.opened = {one.dashboard.project: (Path(), one) for one in others}
    return views


def test_room_is_made_by_stopping_the_longest_unused():
    main, a, b, c = Stub("main", 3), Stub("a", 1), Stub("b", 2), Stub("c", 9, awake=False)
    views_over([main, a, b, c], limit=3).make_room(c)
    assert [one.awake for one in (main, a, b)] == [True, False, True]


def test_the_main_checkout_is_stopped_like_any_other():
    main, a, b = Stub("main", 1), Stub("a", 2), Stub("b", 3, awake=False)
    views_over([main, a, b]).make_room(b)
    assert not main.awake and a.awake


def test_nothing_is_stopped_while_there_is_room_or_for_one_already_awake():
    main, a = Stub("main", 1), Stub("a", 2)
    views = views_over([main, a])
    views.make_room(a)
    views.make_room()
    assert main.awake and a.awake


def test_two_woken_at_once_are_brought_back_under_the_limit():
    stubs = [Stub("main", 1), Stub("a", 2), Stub("b", 3)]
    views_over(stubs).make_room()
    assert [one.awake for one in stubs] == [False, True, True]


def test_one_still_starting_holds_a_place_and_is_stopped_only_once_up():
    """Robo QA of #1319: two pages loaded at once each saw room, and one too many ran."""
    main, a, b = Stub("main", 1, awake=False), Stub("a", 2, awake=False), Stub("b", 3, awake=False)
    views = views_over([main, a, b], limit=1)
    starting, up, ready = threading.Event(), threading.Event(), []

    def wake_a():
        starting.set()
        up.wait(10)
        a.awake = True

    def wake_b():
        ready.append((a.awake, up.is_set()))
        b.awake = True

    first = threading.Thread(target=views.start, args=(a, wake_a))
    second = threading.Thread(target=views.start, args=(b, wake_b))
    first.start()
    assert starting.wait(10)
    second.start()
    second.join(0.2)
    assert second.is_alive() and ready == [], "b has no place until a can be stopped"
    up.set()
    first.join(10)
    second.join(10)
    assert ready == [(False, True)] and b.awake and views.starting == {}


def test_an_awake_one_is_stopped_before_one_still_starting():
    main, a, b = Stub("main", 9), Stub("a", 1, awake=False), Stub("b", 2, awake=False)
    views = views_over([main, a, b])
    views.starting[a] = threading.Event()
    views.make_room(b)
    assert not main.awake


def test_a_start_that_fails_gives_its_place_back():
    main, a = Stub("main", 1, awake=False), Stub("a", 2, awake=False)
    views = views_over([main, a], limit=1)

    def fail():
        raise dashboards.WakeError("no")

    with pytest.raises(dashboards.WakeError):
        views.start(a, fail)
    views.start(main, lambda: setattr(main, "awake", True))
    assert main.awake and views.starting == {}


# --- through the real gateway -----------------------------------------------------------


class Served:
    """A gateway over a real `game` checkout, on a free port."""

    def __init__(self, checkout, tmp_path):
        script = tmp_path / "server.py"
        script.write_text(SERVER, encoding="utf-8")
        self.port = dashboards.free_port()
        self.lines: list[str] = []
        self.state = tmp_path / "state.json"
        self.checkout = checkout
        entry = dashboards.Dashboard(
            project="game",
            port=self.port,
            command=("{python}", str(script), "{tree}", "{port}"),
            start_seconds=30,
            app=True,
        )
        self.main = dashboards.Backend(
            entry,
            checkout,
            python=sys.executable,
            log=self.lines.append,
            output=tmp_path / "out" / "game.log",
            machinery=dashboards.Machinery(node=lambda _checkout: None),
        )
        self.main.views = dashboards.views_of(self.main)
        self.gateway = dashboards.Gateway([self.main], log=self.lines.append, state_path=self.state)
        self.gateway.tick()

    def get(self, label="", *, page=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        host = app_views.address(self.port, label).split("/")[2]
        accept = "text/html" if page else "*/*"
        try:
            connection.request("GET", "/", headers={"Host": host, "Accept": accept})
            answer = connection.getresponse()
            return answer.status, answer.read().decode()
        finally:
            connection.close()

    def show(self, tree):
        return app_views.show(self.port, tree, self.checkout, dashboards.WAKE_PATH)


@pytest.fixture
def served(checkout, tmp_path):
    found = Served(checkout, tmp_path)
    yield found
    found.gateway.close()


def test_each_worktree_and_the_main_checkout_are_served_side_by_side(served, checkout):
    one, two = make_tree(checkout, "one"), make_tree(checkout, "two")
    assert served.show(one) == app_views.Shown(f"http://one.localhost:{served.port}/")
    assert not served.show(two).problem and not served.show(checkout).problem
    assert served.get("one") == (200, "one v1")
    assert served.get("two") == (200, "two v1")
    assert served.get() == (200, "game v1")
    (one / "page").write_text("v2", encoding="utf-8")
    assert served.get("one") == (200, "one v2"), "the working file, uncommitted"
    assert served.show(one).was_awake


def test_only_a_page_load_wakes_an_app(served, checkout):
    """A tab whose server was stopped asks for it back every second."""
    make_tree(checkout, "one")
    for label in ("", "one"):
        status, body = served.get(label, page=False)
        assert status == 503 and "only loading its page wakes it" in body
    assert not any(one.awake for one in served.gateway.servers())
    status, body = served.get("one")
    assert status == 503 and "Starting game/one" in body


def test_a_worktree_that_is_not_there_is_a_404_listing_those_that_are(served, checkout):
    make_tree(checkout, "one")
    status, body = served.get("gone", page=False)
    assert status == 404 and "'gone'" in body
    assert f"http://one.localhost:{served.port}/" in body


def test_a_browser_at_a_worktree_that_is_not_there_gets_a_titled_page(served, checkout):
    """Robo QA of #1319: the tab was named by its address, as plain text has no title."""
    make_tree(checkout, "one")
    status, body = served.get("gone")
    assert status == 404 and "<title>game/gone (offline)</title>" in body
    assert "landed or deleted" in body
    assert f'<a href="http://one.localhost:{served.port}/">one</a>' in body
    assert f'<a href="http://127.0.0.1:{served.port}/">main checkout</a>' in body
    status, text = served.get("gone", page=False)
    assert status == 404 and "<" not in text and "landed or deleted" in text


def test_a_worktree_with_no_page_says_why_and_holds_no_server(served, checkout):
    """Robo QA of #1319: a branch from before the game had a web version opened as Chrome's
    own "HTTP ERROR 404", counted awake and holding one of the three places."""
    tree = make_tree(checkout, "old")
    (tree / "page").unlink()
    shown = served.show(tree)
    assert "no page to show" in shown.problem and "HTTP 404" in shown.problem
    backend = served.main.views.worktrees()["old"]
    assert not backend.awake and backend.process is None
    assert "no page to show" in backend.progress()["error"], "what the starting page says"
    assert not any("could not wake" in line for line in served.lines), "nothing broke"
    with pytest.raises(dashboards.NoPage):
        backend.wake()
    (tree / "page").write_text("v2", encoding="utf-8")
    assert not served.show(tree).problem and served.get("old") == (200, "old v2")


def test_a_deleted_worktrees_server_is_stopped_and_its_address_ends(served, checkout):
    tree = make_tree(checkout, "one")
    served.show(tree)
    backend = served.main.views.worktrees()["one"]
    process = backend.process
    shutil.rmtree(tree)
    served.gateway.tick()
    assert process.poll() is not None and served.main.views.worktrees() == {}
    assert served.get("one")[0] == 404
    assert "game/one: stopped: its worktree is gone" in served.lines
    # The name cut again is a new worktree, not the old one's server.
    assert served.show(make_tree(checkout, "one")).problem == ""


def test_a_worktree_whose_change_breaks_the_server_says_why(served, checkout):
    tree = make_tree(checkout, "one")
    (tree / "broken").touch()
    assert "the change does not parse" in served.show(tree).problem


def test_one_past_the_limit_stops_the_one_loaded_longest_ago(served, checkout):
    served.main.views.limit = 2
    trees = [make_tree(checkout, name) for name in ("one", "two", "three")]
    served.show(trees[0])
    served.show(trees[1])
    served.get("one")
    assert not served.show(trees[2]).problem
    awake = {name for name, one in served.main.views.worktrees().items() if one.awake}
    assert awake == {"one", "three"}


@pytest.mark.parametrize("page", [False, True])
def test_a_request_during_the_stop_starts_an_app_only_for_a_page(served, checkout, page):
    """Robo QA of #1319: the stopped tab's own request, sent every second, found its server
    awake, waited for the stop and started it again, so four tabs took turns for good."""
    served.show(make_tree(checkout, "one"))
    backend = served.main.views.worktrees()["one"]
    stop, stopping, go = backend.stop, threading.Event(), threading.Event()

    def slow_stop(process):
        stopping.set()
        go.wait(10)
        stop(process)

    backend.stop = slow_stop
    answers: list[tuple[int, str]] = []
    stopper = threading.Thread(target=backend.shutdown)
    asker = threading.Thread(target=lambda: answers.append(served.get("one", page=page)))
    stopper.start()
    assert stopping.wait(10)
    asker.start()
    asker.join(0.3)
    assert asker.is_alive(), "it found the server awake, and waits for the stop"
    go.set()
    stopper.join(10)
    asker.join(10)
    ((status, body),) = answers
    assert status == 503
    if page:
        assert "Starting game/one" in body
        backend.kicked.join(20)
        assert served.get("one") == (200, "one v1")
    else:
        assert "only loading its page wakes it" in body
        assert backend.kicked is None or not backend.kicked.is_alive()
        assert not backend.awake and backend.process is None


def test_asking_an_app_for_its_port_never_starts_it(served, checkout):
    served.show(checkout)
    assert dashboards.port_if_awake(served.main) == served.main.backend_port
    served.main.shutdown()
    with pytest.raises(dashboards.Asleep):
        dashboards.port_if_awake(served.main)
    assert not served.main.awake
    assert b"Starting game" in dashboards.started_for_page(served.main)
    served.main.kicked.join(30)
    assert served.main.ready()


def test_an_app_that_takes_no_connection_is_not_restarted_by_a_tab(served, checkout):
    served.show(make_tree(checkout, "one"))
    backend = served.main.views.worktrees()["one"]
    here, there = socket.socketpair()

    def refuse(_port):
        backend.process.kill()
        backend.process.wait()
        raise OSError("refused")

    first = b"GET / HTTP/1.1\r\nHost: one.localhost\r\nUpgrade: websocket\r\n\r\n"
    with here, there:
        assert dashboards.dial_upstream(here, backend, refuse, first) is None
        assert b"only loading its page wakes it" in there.recv(65536)
    assert not backend.awake


def test_pages_loaded_all_at_once_never_run_more_than_the_limit(served, checkout):
    views, most, done = served.main.views, [0], threading.Event()
    views.limit = 2
    trees = [make_tree(checkout, name) for name in ("one", "two", "three", "four")]

    def watch():
        while not done.wait(0.01):
            alive = [one.process for one in served.gateway.servers()]
            most[0] = max(most[0], sum(p is not None and p.poll() is None for p in alive))

    watcher = threading.Thread(target=watch)
    loads = [threading.Thread(target=served.get, args=(tree.name,)) for tree in trees]
    for thread in (watcher, *loads):
        thread.start()
    for thread in loads:
        thread.join(20)
    for backend in views.worktrees().values():
        backend.kicked.join(30)
    done.set()
    watcher.join(10)
    assert most[0] == 2 and sum(one.awake for one in views.worktrees().values()) == 2


def test_the_gateways_state_and_status_name_the_worktrees(served, checkout):
    served.show(make_tree(checkout, "one"))
    served.gateway.write_state()
    state = json.loads(served.state.read_text(encoding="utf-8"))
    assert state["dashboards"]["game"]["worktrees"]["one"]["awake"] is True
    lines = dashboards.status_lines([served.main.dashboard], state)
    assert lines[1].split() == [
        f"http://one.localhost:{served.port}/",
        "awake,",
        "idle",
        "0",
        "min",
    ]


def test_merged_gateway_code_waits_for_a_worktree_on_screen(served, checkout):
    served.gateway.stale = lambda: True
    served.show(make_tree(checkout, "one"))
    assert not served.gateway.retiring()
    # However long: an open app tab does not wake its server, so it would stay stopped.
    served.gateway.clock = lambda: time.monotonic() + 10 * dashboards.HANDOVER_WAIT
    assert not served.gateway.retiring()
    served.main.views.worktrees()["one"].shutdown()
    assert served.gateway.retiring()


def test_closing_the_gateway_stops_every_worktrees_server(served, checkout):
    served.show(make_tree(checkout, "one"))
    process = served.main.views.worktrees()["one"].process
    served.gateway.close()
    assert process.poll() is not None


def test_a_merge_restarts_no_app(served, checkout):
    """Its dev server follows its files, and nothing but a page load would wake it."""
    served.show(checkout)
    served.main.code = types.SimpleNamespace(merged=lambda: True, moved=lambda: True)
    assert served.get() == (200, "game v1")
    assert dashboards.stop_reason(served.main) == ""


def test_a_backend_is_what_views_asks_for(served):
    wanted = [*app_views.Served.__annotations__, "tick", "shutdown", "state"]
    assert [name for name in wanted if not hasattr(served.main, name)] == []


def test_a_dashboard_is_never_routed_by_host():
    """Only an app reads `Host`: any name that reaches a dashboard's port is its own."""
    board = types.SimpleNamespace(views=None)
    first = b"GET / HTTP/1.1\r\nHost: one.localhost:9100\r\n\r\n"
    assert dashboards.routed(None, first, board) is board


def test_ask_loads_the_worktrees_page_as_a_browser_would(served, checkout):
    make_tree(checkout, "one")
    status, body = app_views.ask(served.port, "one", "/")
    assert status == 503 and b"Starting game/one" in body


def test_opening_a_page_is_refused_for_a_project_with_none(browser, capsys):
    assert dashboards.open_page("game", [APP], scripts=False) == 0
    assert dashboards.open_page("other", [APP], scripts=True) == 2
    assert browser == ["http://127.0.0.1:5194/"]
    assert "other declares no dashboard" in capsys.readouterr().out


# --- the `show` verb --------------------------------------------------------------------


def test_show_names_a_gateway_that_is_not_there(checkout):
    shown = app_views.show(dashboards.free_port(), checkout, checkout, dashboards.WAKE_PATH)
    assert "gateway does not answer" in shown.problem


def test_show_is_not_fooled_by_something_else_on_the_port(checkout):
    shown = app_views.show(1, checkout, checkout, "/w", ask=lambda *_: (200, b"<html>vite"))
    assert "gateway does not answer" in shown.problem and "<html>vite" in shown.problem


def test_show_refuses_a_worktree_with_no_address_of_its_own(checkout):
    make_tree(checkout, "a-b")
    taken, nameless = make_tree(checkout, "a_b"), make_tree(checkout, "___")
    assert "already has the name" in app_views.show(1, taken, checkout, "/w").problem
    assert "makes no address" in app_views.show(1, nameless, checkout, "/w").problem


def test_show_waits_out_the_wake(checkout):
    said = [{"awake": False}, {}, {"waking": True}, {"waking": True}, {"awake": True}]
    pauses: list[float] = []
    answers = iter(said)
    shown = app_views.show(
        5194,
        checkout,
        checkout,
        "/w",
        ask=lambda *_: (200, json.dumps(next(answers)).encode()),
        pause=pauses.append,
    )
    assert shown == app_views.Shown("http://127.0.0.1:5194/") and len(pauses) == 2


APP = dashboards.Dashboard(project="game", port=5194, command=("s", "{port}", "{tree}"), app=True)


@pytest.fixture
def browser(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(dashboards.webbrowser, "open", opened.append)
    monkeypatch.setattr(dashboards, "names_here", lambda: ("pc-a",))
    return opened


def test_the_verb_opens_a_tab_only_for_one_that_was_asleep(checkout, browser, monkeypatch, capsys):
    url = "http://one.localhost:5194/"
    tree = make_tree(checkout, "one")
    asleep = [app_views.Shown(url), app_views.Shown(url, was_awake=True), app_views.Shown(url)]
    monkeypatch.setattr(app_views, "show", lambda *_: asleep.pop(0))
    assert [dashboards.show(tree, [APP], browse=browse) for browse in (True, True, False)] == [
        0
    ] * 3
    assert browser == [url] and capsys.readouterr().out.splitlines() == [url] * 3


def test_the_verb_says_why_it_shows_nothing(checkout, browser, monkeypatch, capsys):
    not_app = dashboards.replace(APP, app=False)
    assert dashboards.show(checkout, [not_app], browse=True) == 2
    assert "declares no `app`" in capsys.readouterr().out
    elsewhere = dashboards.replace(APP, host="pc-b")
    assert dashboards.show(checkout, [elsewhere], browse=True) == 1
    assert "served by pc-b" in capsys.readouterr().out
    monkeypatch.setattr(app_views, "show", lambda *_: app_views.Shown("u", problem="it broke"))
    assert dashboards.show(checkout, [APP], browse=True) == 1
    assert "it broke" in capsys.readouterr().out and browser == []


def test_main_shows_the_folder_it_is_run_from(checkout, monkeypatch):
    asked = []
    monkeypatch.setattr(dashboards, "declared", lambda _root: ([APP], []))
    monkeypatch.setattr(
        dashboards, "show", lambda path, found, browse: asked.append((path, browse)) or 0
    )
    monkeypatch.chdir(checkout)
    assert dashboards.main(["show"]) == 0
    assert dashboards.main(["show", "elsewhere", "--no-open"]) == 0
    assert asked == [(Path.cwd(), True), (Path("elsewhere"), False)]


# --- its registration, its skill, its check ---------------------------------------------


def test_serve_gives_an_app_its_worktrees_and_a_dashboard_none(tmp_path, monkeypatch):
    made: list = []

    def gateway(backends, **_kwargs):
        made.extend(backends)
        return types.SimpleNamespace(run=lambda: False, close=lambda: None)

    (tmp_path / "projects.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    monkeypatch.setattr(dashboards, "checkout_of", lambda project, root: tmp_path)
    monkeypatch.setattr(dashboards, "Gateway", gateway)
    board = dashboards.Dashboard(project="board", port=9100, command=("s", "{port}"))
    assert dashboards.serve(tmp_path, [APP, board], []) == 0
    assert made[0].views.main is made[0] and made[1].views is None


def test_an_app_is_not_held_to_a_dashboards_tests(monkeypatch):
    board = dashboards.Dashboard(project="board", port=9100, command=("s", "{port}"))
    monkeypatch.setattr(switch.dashboards, "declared", lambda _registry: ([APP, board], []))
    assert switch.served() == {"board"}


def test_the_skill_runs_a_script_that_is_where_it_says(tmp_path):
    text = SKILL.read_text(encoding="utf-8")
    project = tmp_path / "game"
    from_here = {
        "a worktree": project / ".claude" / "worktrees" / "one",
        "the main checkout": project,
    }
    for where, folder in from_here.items():
        (script,) = re.findall(rf"\| {where}[^|]*\| `([^`]+)` \|", text)
        folder.mkdir(parents=True, exist_ok=True)
        assert (folder / script).resolve() == tmp_path / "devkit" / "scripts" / "dashboards.py"
    assert dashboards.build_parser().parse_args(["show", "--no-open"]).no_open


check = load_script("checks/app_worktrees_shown.py")


def test_the_check_reads_what_the_gateway_writes(served, checkout):
    """Its patterns against the real lines, so a reworded log line fails here."""
    one, broken = make_tree(checkout, "one"), make_tree(checkout, "broken-one")
    (broken / "broken").touch()
    served.show(one)
    served.show(checkout)
    served.show(broken)
    shutil.rmtree(one)
    served.gateway.tick()
    stamp = "2026-12-26T10:00:00-05:00"
    seen = check.tally([f"{stamp} {line}" for line in served.lines], "game")
    assert (seen.shown, seen.failed, seen.most, seen.up) == (1, 1, 2, {"game"})
    assert 0 < seen.slowest < 30


def test_the_check_counts_from_the_install_and_one_app(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "dashboards.log").write_text(
        "2026-12-26T09:00:00-05:00 game/old: awake on 1 after 90.0s\n"
        "2026-12-26T11:00:00-05:00 other/x: awake on 1 after 80.0s\n"
        "2026-12-26T11:00:00-05:00 game/a: awake on 1 after 1.5s\n"
        "2026-12-26T11:01:00-05:00 gateway 12 starting\n"
        "2026-12-26T11:02:00-05:00 game/a: awake on 2 after 0.9s\n"
        "2026-12-26T11:09:00-05:00 game/a: idle 5 min, asleep\n"
        "not a log line\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEVKIT_ACCEPTANCE_SINCE", "2026-12-26T10:00:00-05:00")
    assert check.main(["check", str(tmp_path), "game"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "worktrees_shown = 2",
        "failed_starts = 0",
        "slowest_start_seconds = 1.5",
        "most_awake_at_once = 1",
    ]
    assert check.main(["check", str(tmp_path / "nowhere"), "game"]) == 1


def test_the_sleep_clock_runs_for_a_worktree_too(served, checkout):
    served.show(make_tree(checkout, "one"))
    backend = served.main.views.worktrees()["one"]
    backend.last_activity = time.monotonic() - backend.dashboard.idle_minutes * 60 - 1
    served.gateway.tick()
    assert not backend.awake
    assert "game/one: idle 30 min, asleep" in served.lines
