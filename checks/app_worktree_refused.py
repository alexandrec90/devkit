"""Measure for checks/app-worktree-refused.toml: what an app says of a worktree it cannot show.

    app_worktree_refused.py CHECKOUT WORK APP

Two worktrees the owner can open and not see the app in:

- one from before the app had a web page. Its files are the app's own, taken into WORK from
  the commit before `index.html` was added, and served by CHECKOUT's gateway code with the
  app's real command and install, on a port of its own;
- one that is not there, asked of the gateway already running, which starts nothing for it.

Prints `trees_tried`, `trees_refused_without_a_reason`, `server_places_held` and
`missing_worktree_tabs_untitled`, one `name = value` line each. Stdlib only:
`acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import html
import http.client
import io
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
MISSING = "no-such-worktree"
PAGE = "index.html"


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


def title_of_missing(app: str, port: int) -> str:
    """The title of the page a browser gets at a worktree that is not there."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    host = f"{MISSING}.localhost:{port}"
    headers = {"Host": host, "Accept": "text/html", "Sec-Fetch-Mode": "navigate"}
    try:
        connection.request("GET", "/", headers=headers)
        response = connection.getresponse()
        text = response.read().decode("utf-8", errors="replace")
        is_page = "text/html" in (response.getheader("Content-Type") or "")
    except (OSError, http.client.HTTPException) as exc:
        print(f"{app}: the gateway did not answer on {port}: {exc}")
        return ""
    finally:
        connection.close()
    found = TITLE.search(text) if is_page else None
    return " ".join(html.unescape(found[1]).split()) if found else ""


def refused(dashboards: Any, entry: Any, checkout: Path, tree: Path, output: Path) -> tuple:
    """`(why it is not shown, whether its server is still up)` for `tree`."""
    entry = replace(entry, host="", port=dashboards.free_port())
    say: Callable[[str], None] = print
    backend = dashboards.Backend(entry, checkout, python=sys.executable, log=say, output=output)
    backend.views = dashboards.views_of(backend)
    backend.tree = tree
    gateway = dashboards.Gateway([backend], log=say)
    try:
        gateway.bind_missing()
        shown = dashboards.app_views.show(entry.port, checkout, checkout, dashboards.WAKE_PATH)
        return shown.problem, backend.awake
    finally:
        gateway.close()


def main(argv: list[str]) -> int:
    devkit, work, app = Path(argv[1]).resolve(), Path(argv[2]).resolve(), argv[3]
    sys.path.insert(0, str(devkit / "scripts"))
    import dashboards

    dashboards.resident.die_with_me()  # a check that is killed takes its server with it
    entry = next(one for one in dashboards.declared(devkit)[0] if one.project == app)
    title = title_of_missing(app, entry.port)
    print(f"{MISSING}: titled {title!r}")
    untitled = app not in title or "offline" not in title.lower()

    checkout = dashboards.checkout_of(app, devkit)
    commit = before_the_page(checkout)
    why, held = "", False
    if commit:
        tree = export(checkout, commit, work / "before-the-page")
        why, held = refused(dashboards, entry, checkout, tree, work / "app.log")
        print(f"{commit[:8]}: {why or 'no reason given'}")
    print(f"trees_tried = {int(bool(commit))}")
    print(f"trees_refused_without_a_reason = {int(bool(commit) and not why)}")
    print(f"server_places_held = {int(held)}")
    print(f"missing_worktree_tabs_untitled = {int(untitled)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
