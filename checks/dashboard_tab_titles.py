"""Measure for checks/dashboard-tab-titles.toml: does each dashboard's tab say whose it is?

    dashboard_tab_titles.py CHECKOUT

Asks `scripts/dashboards.py status` in CHECKOUT which dashboards there are, loads a page of
each as a browser would, and reads its `<title>`. Prints one line per page read, then:

- `tabs_checked`: pages read;
- `tabs_not_naming_their_project`: those whose title is missing or does not name the project;
- `offline_tabs_not_saying_so`: dashboards whose PC is off, whose title does not say so.

It runs every half hour, so it must neither wake a dashboard nor keep one awake. It loads:

- the dashboard itself where its PC is off (nothing there to wake), or where someone used it
  in the last `IN_USE_MINUTES`, which this script's own last load no longer counts as;
- else, for a dashboard this PC runs, its scripts page, which the gateway answers itself;
- else nothing: asking would open a tunnel to the PC that runs it.

Deliberately shares no code with the gateway it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import html
import http.client
import json
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

TIMEOUT = 30
IN_USE_MINUTES = 5
SCRIPTS_PATH = "/.devkit-gateway/scripts"
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ROW = re.compile(r"^(?P<project>\S+)\s+(?P<url>http://\S+)\s+(?P<said>.+)$", re.MULTILINE)
# A row names the PC a dashboard runs on when that is not this one, its last error included.
HOST = re.compile(r"\bruns on (?P<host>[\w.-]+)|(?P<away>[\w.-]+), the PC that runs it, is off\b")
IDLE = re.compile(r"\bidle (?P<minutes>\d+) min\b")
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def said_by(argv: list[str]) -> str:
    """What `argv` printed, "" when it could not run or failed."""
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def hosts_off(status: str) -> set[str]:
    """The PCs `status` (`tailscale status --json`) says are off, lowercased."""
    try:
        peers = (json.loads(status).get("Peer") or {}).values()
    except ValueError:
        return set()
    named = [(str(p.get("HostName") or "").lower(), bool(p.get("Online"))) for p in peers]
    on = {name for name, online in named if online}
    return {name for name, _online in named} - on


def page_to_load(url: str, said: str, off: set[str]) -> tuple[str, bool]:
    """`(the page to load, whether its PC is off)` for one status row; "" loads none."""
    host = HOST.search(said)
    idle = IDLE.search(said)
    if idle:  # awake, a stand-in for a PC that is off included
        return (url if int(idle["minutes"]) < IN_USE_MINUTES else ""), False
    if host:
        away = (host["host"] or host["away"]).lower() in off
        return (url if away else ""), away
    return urllib.parse.urljoin(url, SCRIPTS_PATH), False


def title_at(url: str) -> str:
    """The title of the page a browser gets at `url`, "" when it has none."""
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=TIMEOUT)
    try:
        connection.request(
            "GET", parts.path or "/", headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"}
        )
        response = connection.getresponse()
        text = response.read().decode("utf-8", errors="replace")
        is_page = "text/html" in (response.getheader("Content-Type") or "")
    except (OSError, http.client.HTTPException):
        return ""
    finally:
        connection.close()
    found = TITLE.search(text) if is_page else None
    return " ".join(html.unescape(found[1]).split()) if found else ""


def names(title: str, project: str) -> bool:
    """Whether `title` holds the project's name, whatever its case and punctuation."""

    def plain(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    return plain(project) in plain(title)


def main(argv: list[str]) -> int:
    script = Path(argv[1]) / "scripts" / "dashboards.py"
    rows = list(ROW.finditer(said_by([sys.executable, str(script), "status"])))
    off = hosts_off(said_by(["tailscale", "status", "--json"]))
    checked = unnamed = silent = 0
    for row in rows:
        page, away = page_to_load(row["url"], row["said"], off)
        if not page:
            continue
        title = title_at(page)
        checked += 1
        unnamed += not names(title, row["project"])
        silent += away and "offline" not in title.lower()
        print(f"{row['project']}: {page} is titled {title!r}")
    print(f"tabs_checked = {checked}")
    print(f"tabs_not_naming_their_project = {unnamed}")
    print(f"offline_tabs_not_saying_so = {silent}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
