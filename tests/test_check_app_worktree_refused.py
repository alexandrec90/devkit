"""checks/app_worktree_refused.py: the measure robo QA wrote when devkit #1319 failed."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import acceptance as ac
import dashboards
import pytest
from support import load_script

measure = load_script("checks/app_worktree_refused.py")
Page = measure.Page

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ac.CHECKS_DIR / "app-worktree-refused.toml"
# Answers its page only where the tree has one, as a dev server does.
SERVER = """
import http.server, os, sys
class Handler(http.server.SimpleHTTPRequestHandler):
    def list_directory(self, _path):
        self.send_error(404)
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
    for name in ("old.txt", "index.html"):
        (folder / name).write_text(name, encoding="utf-8")
        git(folder, "add", name)
        git(folder, "commit", "-q", "-m", name)
    return folder


def test_the_tree_it_tries_is_the_one_before_the_page(checkout, tmp_path):
    commit = measure.before_the_page(checkout)
    tree = measure.export(checkout, commit, tmp_path / "out" / "tree")
    assert (tree / "old.txt").is_file() and not (tree / "index.html").exists()


def test_an_app_that_always_had_a_page_leaves_nothing_to_try(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "index.html").write_text("x", encoding="utf-8")
    git(tmp_path, "add", "index.html")
    git(tmp_path, "commit", "-q", "-m", "first")
    assert measure.before_the_page(tmp_path) == ""


def test_a_tab_is_judged_by_what_it_ends_up_showing():
    """The old check read the gateway's wake status alone, so an untitled tab passed."""
    starting = Page("game/old (starting)", "Waking it up")
    assert not measure.settled(starting) and not measure.settled(Page("", ""))
    ended = Page("game/old (offline)", "Could not start: it has\nno page to show\n\nTry again")
    assert measure.settled(ended) and measure.titled(ended, "game")
    assert not measure.titled(starting, "game") and not measure.titled(ended, "other")
    assert measure.gives(ended, "it has no page to show")
    assert not measure.gives(ended, "") and not measure.gives(starting, "no page to show")


class Tab:
    """A browser that shows what the gateway answers: its page, then how the wake ended."""

    missing = Page("", "")

    def __init__(self, _profile: Path) -> None: ...
    def __enter__(self) -> Tab:
        return self

    def __exit__(self, *_exc: object) -> None: ...

    def look(self, url: str, _settled, timeout: float) -> tuple[str, str]:
        where = urlsplit(url)
        if measure.MISSING in url:
            return self.missing
        first = self.get(where, "/")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            now = json.loads(self.get(where, dashboards.WAKE_PATH))
            if not now["waking"]:
                break
            time.sleep(0.05)
        title = first.split("<title>")[1].split("</title>")[0]
        return Page(title.replace("(starting)", "(offline)"), f"Could not start: {now['error']}")

    @staticmethod
    def get(where, path: str) -> str:
        asked = http.client.HTTPConnection("127.0.0.1", where.port, timeout=30)
        try:
            asked.request("GET", path, headers={"Host": where.netloc, "Accept": "text/html"})
            return asked.getresponse().read().decode()
        finally:
            asked.close()


GONE = "no worktree here is called 'no-such-worktree': it was landed or deleted."


@pytest.mark.parametrize("missing", [Page("game/no-such-worktree (offline)", GONE), Page("", "")])
def test_the_numbers_it_prints_are_the_ones_the_check_bounds(
    monkeypatch, capsys, checkout, tmp_path, missing
):
    """Through the gateway's own code, which refuses the tree with no page."""
    entry = dashboards.Dashboard(
        "game", 9100, (sys.executable, "-c", SERVER, "{tree}", "{port}"), app=True, start_seconds=30
    )
    monkeypatch.setattr(dashboards, "declared", lambda _root: ([entry], []))
    monkeypatch.setattr(dashboards, "checkout_of", lambda _project, _root: checkout)
    monkeypatch.setattr(dashboards.resident, "die_with_me", lambda: "")
    monkeypatch.setattr(measure, "Browser", Tab)
    monkeypatch.setattr(Tab, "missing", missing)
    trees = dashboards.app_views.trees
    assert measure.main(["x", str(ROOT), str(tmp_path / "work"), "game"]) == 0
    assert dashboards.app_views.trees is trees
    printed = ac.readings(capsys.readouterr().out)
    assert printed == {
        "trees_tried": 1,
        "old_worktree_tabs_untitled": 0,
        "trees_refused_without_a_reason": 0,
        "server_places_held": 0,
        "missing_worktree_tabs_untitled": int(not missing.title),
        "missing_worktree_pages_without_a_reason": int(not missing.text),
    }
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert {bound.name for bound in check.bounds} == set(printed)
