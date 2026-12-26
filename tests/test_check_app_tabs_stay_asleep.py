"""checks/app_tabs_stay_asleep.py: the measure robo QA wrote when devkit #1319 failed again."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import acceptance as ac
import dashboards
import pytest
from support import load_script

measure = load_script("checks/app_tabs_stay_asleep.py")

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ac.CHECKS_DIR / "app-tabs-stay-asleep.toml"
# Serves its tree and holds a live-reload connection open, as a dev server does.
SERVER = """
import http.server, os, sys
class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if "Upgrade" not in self.headers:
            return super().do_GET()
        self.connection.sendall(b"HTTP/1.1 101 Switching Protocols\\r\\n\\r\\n")
        self.connection.recv(1)
        self.close_connection = True
os.chdir(sys.argv[1])
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
"""


def git(folder: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path):
    folder = tmp_path / "game"
    folder.mkdir()
    git(folder, "init", "-q")
    (folder / "index.html").write_text("x", encoding="utf-8")
    git(folder, "add", "index.html")
    git(folder, "commit", "-q", "-m", "first")
    return folder


def test_a_copy_holds_what_is_committed_and_reads_as_a_worktree(checkout, tmp_path):
    (checkout / "scratch.txt").touch()
    tree = measure.copy_of(checkout, tmp_path / "out" / "one")
    assert {path.name for path in tree.iterdir()} == {".git", "index.html"}


def test_the_checkouts_packages_are_lent_and_left_alone(checkout, tmp_path):
    kept = checkout / "node_modules" / "vite.js"
    kept.parent.mkdir()
    kept.write_text("vite", encoding="utf-8")
    with measure.borrowing(checkout, tmp_path / "out"):
        assert (tmp_path / "out" / "node_modules" / "vite.js").read_text() == "vite"
    assert list((tmp_path / "out").iterdir()) == [] and kept.is_file()


def test_a_port_nothing_answers_on_gives_no_connection():
    assert measure.upgraded(dashboards.free_port(), "one.localhost") is None


def test_the_numbers_it_prints_are_the_ones_the_check_bounds(
    monkeypatch, capsys, checkout, tmp_path
):
    """Through the gateway's own code, over four servers of which three may run."""
    entry = dashboards.Dashboard(
        "game", 9100, (sys.executable, "-c", SERVER, "{tree}", "{port}"), app=True, start_seconds=30
    )
    monkeypatch.setattr(dashboards, "declared", lambda _root: ([entry], []))
    monkeypatch.setattr(dashboards, "checkout_of", lambda _project, _root: checkout)
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    work = tmp_path / "work"
    work.mkdir()
    assert measure.main(["x", str(ROOT), str(work), "game"], alone=2) == 0
    printed = ac.readings(capsys.readouterr().out)
    assert printed == {
        "tabs_opened": 4,
        "most_servers_at_once": 3,
        "started_with_nobody_loading": 0,
        "reloads_not_served": 0,
    }
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == set(printed)
