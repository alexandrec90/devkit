"""Measure for checks/dashboard-gateway-current.toml: does a waking dashboard's tab name it,
and does the gateway that serves that page take merged code while dashboards are in use?

    dashboard_gateway_current.py CHECKOUT

Reads which process is the dashboard gateway (`logs/dashboards.state.json` in CHECKOUT) and
when it started, then walks CHECKOUT's reflog for the first move since that changed a file
the gateway runs from. Prints:

- `gateways_running`: 1 when that process is there;
- `hours_on_replaced_code`: the hours since that move, 0 when there was none. Hours before
  `DEVKIT_ACCEPTANCE_SINCE`, when that is set, do not count. A git that cannot answer ends
  the run: silence is not "never replaced";
- `starting_tabs_mistitled`: 1 when the page the gateway shows while a dashboard wakes is
  not titled "<project> (starting)";
- `longest_awake_handover_hours`: the longest a merge waited for a gateway whose dashboards
  were in use, over the handovers in its log since `DEVKIT_ACCEPTANCE_SINCE`; a merge git
  shows was reverted and landed again waits from when it landed again;
- `awake_handovers`: how many such handovers its log holds, 0 until the page above has been
  read under the gateway running now. The check waits for one.

**The title is read once per gateway.** Only an asleep dashboard shows that page, so reading
it wakes one, and this runs every half hour: every fire would keep it awake for good. The
page comes from the code the gateway started with, so what one gateway served once it serves
until it is replaced, and the reading is kept in `READING` until then.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import functools
import html
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
Move = tuple[dt.datetime, str]
STATE = Path("logs/dashboards.state.json")
LOG = Path("logs/dashboards.log")
READING = Path("logs/dashboard-starting-tab.json")
# The dashboard the promise names, so the one read wherever it is asleep.
PROMISED = "photolab"
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
# What the gateway logs on seeing merged code while something is in use, and on going.
IN_USE = "gateway code merged; it takes over once what is in use allows"
HANDS_OVER = "gateway code merged; handing over to the merged code"
STARTING = re.compile(r"gateway \d+ starting$")


def said_by(argv: Sequence[str], cwd: Path) -> str:
    """What `argv` printed, "" when it could not run or failed."""
    try:
        done = subprocess.run(
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def git_said(args: Sequence[str], cwd: Path) -> str:
    """What `git args` printed. One that fails ends the measure rather than reading as
    "nothing changed"."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=True,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"git {args[0]} did not answer, so nothing is measured: {exc}") from exc
    return done.stdout


def when(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(text.strip()).astimezone()
    except ValueError:
        return None


def read_json(path: Path) -> dict:
    try:
        found = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def started_at(checkout: Path) -> dt.datetime | None:
    """When the gateway the state file names started; None when it is not running."""
    try:
        pid = int(read_json(checkout / STATE)["pid"])
    except (ValueError, KeyError, TypeError):
        return None
    asked = (
        f"$p = Get-Process -Id {pid} -ErrorAction Stop;"
        " if ($p.ProcessName -like 'python*') { $p.StartTime.ToString('yyyy-MM-ddTHH:mm:sszzz') }"
    )
    return when(said_by(["powershell", "-NoProfile", "-Command", asked], checkout))


def moves(reflog: str) -> list[Move]:
    """The checkout's moves, oldest first, off `git reflog --format='%gd %H' --date=iso-strict`."""
    found: list[Move] = []
    for line in reflog.splitlines():
        ref, _, sha = line.rpartition(" ")
        stamp = when(ref.partition("{")[2].rstrip("}"))
        if stamp is not None and sha:
            found.append((stamp, sha))
    return found[::-1]


def replaced_at(
    history: Sequence[Move], started: dt.datetime, changed: Callable[[str, str], bool]
) -> dt.datetime | None:
    """When the checkout first moved to a commit that changes the code it held at `started`.
    None when it never did, or when it has moved back since."""
    before = [sha for stamp, sha in history if stamp <= started]
    after = [move for move in history if move[0] > started]
    if not after:
        return None
    ran = before[-1] if before else after[0][1]
    if not changed(ran, after[-1][1]):
        return None
    return next(stamp for stamp, sha in after if changed(ran, sha))


def gateway_files(checkout: Path) -> list[str]:
    """The files a gateway runs from: its own modules and the registry."""
    sys.path.insert(0, str(checkout / "scripts"))
    import dashboards

    return [str(path) for path in dashboards.own_sources()] + [str(checkout / "projects.toml")]


def code_history(checkout: Path) -> tuple[list[Move], Callable[[str, str], bool]]:
    """CHECKOUT's moves, and whether the gateway's code differs between two commits."""
    files = gateway_files(checkout)

    def changed(old: str, new: str) -> bool:
        return bool(git_said(["diff", "--name-only", old, new, "--", *files], checkout).strip())

    log = git_said(["reflog", "--format=%gd %H", "--date=iso-strict", "HEAD"], checkout)
    return moves(log), changed


def code_replaced_at(checkout: Path, started: dt.datetime) -> dt.datetime | None:
    """When a move of CHECKOUT replaced the code of the gateway that started at `started`."""
    history, changed = code_history(checkout)
    return replaced_at(history, started, changed)


def taken_back(checkout: Path, started: dt.datetime, seen: dt.datetime, again: dt.datetime) -> bool:
    """Whether, between `seen` and `again`, CHECKOUT moved back to the code the gateway that
    started at `started` ran: the merge seen first was reverted, and nothing waited on it."""
    history, changed = code_history(checkout)
    ran = [sha for stamp, sha in history if stamp <= started]
    between = [sha for stamp, sha in history if seen < stamp <= again]
    return bool(ran) and any(not changed(ran[-1], sha) for sha in between)


def asleep_here(state: Mapping) -> list[tuple[str, str]]:
    """`(project, url)` of each dashboard this PC runs that is asleep, `PROMISED` first."""
    rows = state.get("dashboards") or {}
    found = [
        (project, str(row["url"]))
        for project, row in rows.items()
        if row.get("listening") and not row.get("awake") and not row.get("host")
    ]
    return sorted(found, key=lambda one: one[0] != PROMISED)


def page_at(url: str) -> tuple[int, str]:
    """`(status, title)` of what a browser loading `url` gets; `(0, "")` for no answer."""
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=30)
    try:
        connection.request("GET", "/", headers={"Accept": "text/html"})
        response = connection.getresponse()
        text = response.read().decode("utf-8", errors="replace")
        status = response.status
    except (OSError, http.client.HTTPException):
        return 0, ""
    finally:
        connection.close()
    found = TITLE.search(text)
    return status, " ".join(html.unescape(found[1]).split()) if found else ""


def starting_tab(checkout: Path, started: dt.datetime) -> tuple[str, str] | None:
    """`(project, title)` of a page the gateway running since `started` served as it woke a
    dashboard: the reading kept for that gateway, else one taken now. None while every
    dashboard is awake, since none shows the page then."""
    kept = read_json(checkout / READING)
    if kept.get("gateway") == started.isoformat():
        return str(kept.get("project")), str(kept.get("title"))
    for project, url in asleep_here(read_json(checkout / STATE)):
        status, title = page_at(url)
        if status != http.HTTPStatus.SERVICE_UNAVAILABLE:
            continue  # woken since the state was written: that is the dashboard's own page
        reading = {"gateway": started.isoformat(), "project": project, "title": title}
        (checkout / READING).write_text(json.dumps(reading) + "\n", encoding="utf-8")
        return project, title
    return None


def awake_handovers(
    log: str, reverted: Callable[[dt.datetime, dt.datetime, dt.datetime], bool]
) -> list[tuple[dt.datetime, float]]:
    """`(when, the hours the merge had waited)` for each time the gateway handed over to
    merged code it had first seen while something was in use.

    A merge seen again before the gateway went is the same wait, unless git shows the first
    was `reverted` in between (`taken_back`). On 2026-12-28 #1419 merged at 16:54, was
    reverted at 17:40 and landed again at 18:00: one hour's wait read as 2.1."""
    found = []
    started: dt.datetime | None = None
    seen: dt.datetime | None = None
    for line in log.splitlines():
        stamp, _, said = line.partition(" ")
        at = when(stamp)
        if at is None:
            continue
        if STARTING.match(said):
            started = at
        elif said == IN_USE:
            if seen is None or (started is not None and reverted(started, seen, at)):
                seen = at
        elif said == HANDS_OVER:
            if seen is not None:
                found.append((at, (at - seen).total_seconds() / 3600))
            seen = None
    return found


def local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def measured(checkout: Path, started: dt.datetime, now: dt.datetime) -> dict[str, float]:
    """The numbers for the gateway running since `started`, with what they rest on said."""
    since = when(os.environ.get("DEVKIT_ACCEPTANCE_SINCE", ""))
    replaced = code_replaced_at(checkout, started)
    print(f"started {started.isoformat()}, its code replaced {replaced or 'never'}")
    waited = 0.0
    if replaced is not None:
        waited = max(0.0, (now - max(replaced, since or replaced)).total_seconds() / 3600)
    tab = starting_tab(checkout, started)
    print(f"the page it shows while a dashboard wakes: {tab or 'not seen, all are awake'}")
    try:
        log = (checkout / LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        log = ""
    handovers = awake_handovers(log, functools.partial(taken_back, checkout))
    return {
        "hours_on_replaced_code": waited,
        "starting_tabs_mistitled": int(tab is not None and tab[1] != f"{tab[0]} (starting)"),
        "longest_awake_handover_hours": max(
            (hours for at, hours in handovers if since is None or at >= since), default=0.0
        ),
        "awake_handovers": len(handovers) if tab is not None else 0,
    }


def main(argv: list[str], clock: Callable[[], dt.datetime] = local_now) -> int:
    checkout = Path(argv[1]).resolve()
    started = started_at(checkout)
    print(f"gateways_running = {int(started is not None)}")
    if started is not None:
        for name, value in measured(checkout, started, clock()).items():
            print(f"{name} = {value:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
