"""Measure for checks/app-worktree-refused.toml: what an app says of a worktree it cannot show.

    app_worktree_refused.py CHECKOUT WORK APP

Two worktrees the owner can open and not see the app in:

- one from before the app had a web page. Its files are the app's own, taken into WORK from
  the commit before `index.html` was added, and served by CHECKOUT's gateway code with the
  app's real command and install, on a port of its own, at the address of its own a worktree
  has. Only where the gateway looks for worktrees is stood in for, as this one is in WORK;
- one that is not there, asked of the gateway already running, which starts nothing for it.

Each address is opened in a real browser (`browser_tab.py`), and what counts is what its tab
ends up showing: the title once the page has settled, and the reason among its words.

Prints `trees_tried`, `old_worktree_tabs_untitled`, `trees_refused_without_a_reason`,
`server_places_held`, `missing_worktree_tabs_untitled` and
`missing_worktree_pages_without_a_reason`, one `name = value` line each. Stdlib only:
`acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_tab import Browser, Page

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MISSING = "no-such-worktree"
OLD = "before-the-page"
PAGE = "index.html"
# On top of what the app itself is allowed to start in.
SETTLE_SECONDS = 20.0


def git(checkout: Path, *args: str) -> bytes:
    done = subprocess.run(
        ["git", *args],
        cwd=checkout,
        capture_output=True,
        check=True,
        timeout=60,
        creationflags=NO_WINDOW,
    )
    return done.stdout


def before_the_page(checkout: Path) -> str:
    """The commit before the first one that added the app's page, "" when there is none."""
    added = ("log", "--all", "--reverse", "--diff-filter=A", "--format=%P", "--", PAGE)
    lines = git(checkout, *added).decode().splitlines()
    return lines[0].split()[0] if lines and lines[0].split() else ""


def export(checkout: Path, commit: str, into: Path) -> Path:
    """`commit`'s files under `into`, touching nothing in `checkout`."""
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(git(checkout, "archive", commit))) as files:
        files.extractall(into, filter="data")
    return into


def settled(page: Page) -> bool:
    """Whether the tab has stopped changing: devkit's own starting page is still working."""
    return bool(page.title) and "(starting)" not in page.title


def titled(page: Page, app: str) -> bool:
    """Whether the tab names the app and says it is not there to be used."""
    return app in page.title and "offline" in page.title.lower()


def gives(page: Page, why: str) -> bool:
    """Whether the page says `why`, however its lines are broken."""
    return bool(why) and " ".join(why.split()) in " ".join(page.text.split())


def refused(
    dashboards: Any, browser: Any, entry: Any, checkout: Path, tree: Path, output: Path
) -> tuple[Page, str, bool]:
    """`(what a tab at `tree`'s own address shows, why the gateway refused it, whether a
    server is still up for it)`."""
    entry = replace(entry, host="", port=dashboards.free_port())
    main = dashboards.Backend(entry, checkout, python=sys.executable, log=print, output=output)
    main.views = dashboards.views_of(main)
    views = dashboards.app_views
    found, views.trees = views.trees, lambda _checkout: {OLD: tree}
    gateway = dashboards.Gateway([main], log=print)
    try:
        gateway.bind_missing()
        url = views.address(entry.port, OLD)
        page = browser.look(url, settled, entry.start_seconds + SETTLE_SECONDS)
        opened = main.views.worktrees().get(OLD)
        why = opened.error if opened is not None else ""
        return page, why, main.awake or (opened is not None and opened.awake)
    finally:
        gateway.close()
        views.trees = found


def main(argv: list[str]) -> int:
    devkit, work, app = Path(argv[1]).resolve(), Path(argv[2]).resolve(), argv[3]
    sys.path.insert(0, str(devkit / "scripts"))
    import dashboards

    dashboards.resident.die_with_me()  # a check that is killed takes its server with it
    entry = next(one for one in dashboards.declared(devkit)[0] if one.project == app)
    checkout = dashboards.checkout_of(app, devkit)
    commit = before_the_page(checkout)
    old, why, held = Page("", ""), "", False
    with Browser(work / "browser") as browser:
        url = dashboards.app_views.address(entry.port, MISSING)
        missing = browser.look(url, settled, SETTLE_SECONDS)
        print(f"{url}: titled {missing.title!r}, saying {missing.text!r}")
        if commit:
            tree = export(checkout, commit, work / OLD)
            old, why, held = refused(dashboards, browser, entry, checkout, tree, work / "app.log")
            print(f"{commit[:8]}: titled {old.title!r}, saying {old.text!r}")
    gone = dashboards.app_views.gone(f"{MISSING}.localhost")
    print(f"trees_tried = {int(bool(commit))}")
    print(f"old_worktree_tabs_untitled = {int(bool(commit) and not titled(old, app))}")
    print(f"trees_refused_without_a_reason = {int(bool(commit) and not gives(old, why))}")
    print(f"server_places_held = {int(held)}")
    print(f"missing_worktree_tabs_untitled = {int(not titled(missing, app))}")
    print(f"missing_worktree_pages_without_a_reason = {int(not gives(missing, gone))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
