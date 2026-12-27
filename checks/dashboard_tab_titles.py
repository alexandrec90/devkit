"""Measure for checks/dashboard-tab-titles.toml: does each dashboard's tab say whose it is?

    dashboard_tab_titles.py INSTALLED

Asks `scripts/dashboards.py status`, of the tree this file is in, which dashboards there
are, opens each one's own page as a browser would, waits for it to wake, and reads its
`<title>`. Then it opens every dashboard of another PC with that PC off (`offline_titles`),
with that tree's gateway code. Prints one line per tab, then:

- `tabs_checked`: dashboards whose own title was read;
- `dashboards_not_checked`: those whose title could not be, still starting at `WAIT`;
- `tabs_not_naming_their_project`: titles that are missing or do not name the project, the
  offline ones included;
- `offline_tabs_checked`: tabs opened with their PC off;
- `offline_tabs_not_saying_so`: those of them whose title does not say so.

It runs every half hour, and opening a page wakes its dashboard for its whole idle time. So
a good title is remembered for `REMEMBERED` in the `logs/` of INSTALLED, the checkout the
jobs run from, and only a dashboard someone is using, or whose PC is off, is read again
sooner: neither wakes anything. A fixer's worktree has no such record, and one kept there
would wake them all again. A bad title is never remembered. An earlier version skipped what
it would have had to wake, and passed having opened 1 of 9 dashboards (45f29789).

Reads titles with no code of the gateway it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import html
import http.client
import importlib
import json
import re
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# The tree whose code is measured: a fixer's own worktree, or what is installed.
CHECKOUT = Path(__file__).resolve().parents[1]
TIMEOUT = 30
IN_USE_MINUTES = 5
# How long all the dashboards have to wake: the slowest is allowed ten minutes.
WAIT = 780.0
AT_ONCE = 4
# Loads before a tab is called untitled: a gateway restarting on a merge answers none.
TRIES = 10
REMEMBERED = 24 * 3600.0
RECORD = Path("logs") / "dashboard-tab-titles.json"
WAKE_PATH = "/.devkit-gateway/wake"
STARTING, OFFLINE = "(starting)", "(offline)"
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


def state_of(said: str, off: set[str]) -> tuple[bool, bool]:
    """`(whether opening it now wakes nothing, whether its PC is off)` for a status row."""
    idle = IDLE.search(said)
    if idle:  # awake, a stand-in for a PC that is off included
        return int(idle["minutes"]) < IN_USE_MINUTES, False
    host = HOST.search(said)
    away = host is not None and (host["host"] or host["away"]).lower() in off
    return away, away


def get(url: str, path: str, headers: dict[str, str]) -> tuple[str, str]:
    """`(content type, body)` of `path` at `url`'s port, both "" when nothing answers."""
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=TIMEOUT)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        text = response.read().decode("utf-8", errors="replace")
        return response.getheader("Content-Type") or "", text
    except (OSError, http.client.HTTPException):
        return "", ""
    finally:
        connection.close()


def title_at(url: str) -> str:
    """The title of the page a browser gets at `url`, "" when it has none."""
    path = urllib.parse.urlsplit(url).path or "/"
    kind, text = get(url, path, {"Accept": "text/html", "Sec-Fetch-Mode": "navigate"})
    found = TITLE.search(text) if "text/html" in kind else None
    return " ".join(html.unescape(found[1]).split()) if found else ""


def start_failed(url: str, deadline: float, pause: Callable[[float], None]) -> bool:
    """Wait as the starting page's own script does: whether the start ended in an error,
    which that script then puts in the tab."""
    while time.monotonic() < deadline:
        try:
            said = json.loads(get(url, WAKE_PATH, {})[1])
        except ValueError:  # the dashboard itself answered: it serves
            return False
        if not isinstance(said, dict) or not said.get("waking"):
            return isinstance(said, dict) and bool(said.get("error"))
        pause(1)
    return False


def tab_title(url: str, deadline: float, pause: Callable[[float], None] = time.sleep) -> str:
    """What a tab left open at `url` ends up titled. Still "(starting)" at `deadline` for a
    dashboard that never got that far."""
    blank = 0
    while True:
        title = title_at(url)
        if not title:
            blank += 1
            if blank >= TRIES:
                return ""
        elif not title.endswith(STARTING):
            return title
        elif start_failed(url, deadline, pause):
            return title.replace(STARTING, OFFLINE)
        if time.monotonic() >= deadline:
            return title
        pause(1)


def names(title: str, project: str) -> bool:
    """Whether `title` holds the project's name, whatever its case and punctuation."""

    def plain(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    return plain(project) in plain(title)


def remembered(path: Path, now: float) -> dict[str, dict]:
    """The good titles read within `REMEMBERED`, by project."""
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        return {name: one for name, one in kept.items() if 0 <= now - one["at"] < REMEMBERED}
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {}


def offline_titles(checkout: Path) -> dict[str, str]:
    """The title of every other PC's dashboard, opened while that PC is off.

    The PC that runs most of them is almost never off, so waiting for that would leave the
    owner's own case unmeasured. This is the gateway's own code serving the owner's own
    dashboards on spare ports; the one thing changed is what Tailscale says of their PC."""
    sys.path[:0] = [str(checkout / "scripts"), str(checkout / "scripts" / "hooks")]
    dashboards = importlib.import_module("dashboards")
    here = dashboards.names_here()
    backends = []
    for one in dashboards.declared(dashboards.home(checkout))[0]:
        remote = dashboards.remote_host(one, here)
        # One that can run here instead does, and its tab is then its own.
        if not remote or one.stand_in:
            continue
        backend = dashboards.Backend(
            one,
            checkout,
            python=sys.executable,
            log=lambda _line: None,
            output=checkout / "logs" / "dashboard-tab-titles.log",
            machinery=dashboards.Machinery(peer=lambda _host: False),
        )
        backend.remote = remote
        backends.append(backend)
    gateway = dashboards.Gateway(
        backends, log=lambda _line: None, bind=lambda _port: dashboards.listen(0)
    )
    try:
        gateway.bind_missing()
        ports = {name: server.getsockname()[1] for name, server in gateway.listeners.items()}
        return {name: title_at(f"http://127.0.0.1:{port}/") for name, port in ports.items()}
    finally:
        gateway.close()


def main(argv: list[str]) -> int:
    record = Path(argv[1]) / RECORD
    rows = list(
        ROW.finditer(said_by([sys.executable, str(CHECKOUT / "scripts/dashboards.py"), "status"]))
    )
    off = hosts_off(said_by(["tailscale", "status", "--json"]))
    now, deadline = time.time(), time.monotonic() + WAIT
    kept = remembered(record, now)
    states = {row["project"]: state_of(row["said"], off) for row in rows}
    due = [r for r in rows if states[r["project"]][0] or r["project"] not in kept]
    with ThreadPoolExecutor(AT_ONCE) as pool:
        titles = list(pool.map(lambda row: tab_title(row["url"], deadline), due))
    read = {row["project"]: title for row, title in zip(due, titles, strict=True)}
    for row in rows:
        project = row["project"]
        if project in read:
            print(f"{project}: {row['url']} is titled {read[project]!r}")
        else:
            hours = (now - kept[project]["at"]) / 3600
            print(
                f"{project}: {row['url']} was titled {kept[project]['title']!r} {hours:.1f} h ago"
            )
    for project, title in read.items():
        if names(title, project) and not title.endswith((STARTING, OFFLINE)):
            kept[project] = {"title": title, "at": now}
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(kept, indent=2), encoding="utf-8")

    offline = offline_titles(CHECKOUT)
    for project, title in offline.items():
        print(f"{project}: with its PC off, is titled {title!r}")
    unread = [project for project, title in read.items() if title.endswith(STARTING)]
    opened = [*read.items(), *offline.items()]
    # And the tabs of a PC that really is off just now.
    away = [read[project] for project in offline if states.get(project, (False, False))[1]]
    silent = [title for title in [*offline.values(), *away] if "offline" not in title.lower()]
    print(f"tabs_checked = {len(rows) - len(unread)}")
    print(f"dashboards_not_checked = {len(unread)}")
    print(f"tabs_not_naming_their_project = {sum(not names(t, p) for p, t in opened)}")
    print(f"offline_tabs_checked = {len(offline) + len(away)}")
    print(f"offline_tabs_not_saying_so = {len(silent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
