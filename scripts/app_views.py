#!/usr/bin/env python3
"""An app's worktrees, each at an address of its own on the dashboard gateway.

A `devkit.dashboards` entry with `app = true` is not a dashboard but a program somebody is
changing, a game say, served from its working files by a dev server that reloads the page
as they are saved. What its owner wants to see is what an agent just did, which is in a
worktree and on no branch yet, and several sessions may be doing it at once. So
`scripts/dashboards.py` serves every worktree of an app beside its main checkout:

| Address | Serves |
| --- | --- |
| `http://127.0.0.1:<port>` | the main checkout, always: no session can change what it shows |
| `http://<worktree>.localhost:<port>` | `<checkout>/.claude/worktrees/<worktree>` |

A browser resolves every `*.localhost` name to this PC with nothing set up, and sends the
name in `Host`, which is what `Views.route` reads. **Nothing is registered**: the address
is the worktree's directory name, read off the disk per request, so it exists as soon as
the worktree does and ends with it.

**Memory follows the open tabs, not the sessions.** A dev server here holds some 260 MB.
- An open tab's live-reload connection keeps its server awake; once the tab closes, the
  entry's `idleMinutes` stops it.
- `MAX_AWAKE` servers of one app run at once, those still starting included. One more stops
  the one whose page was loaded longest ago before it starts (`Views.start`).
- **Only loading its page wakes an app.** A tab whose server was stopped asks for it back
  every second, so if any request woke it, four open tabs would stop each other forever.
  They did (robo QA of #1319): a tab's request that came while its server was being stopped
  found it awake, waited for the stop, and started it again. So nothing forwarding a request
  starts an app (`dashboards.port_if_awake`).

The dev server is the main checkout's own, run there with the worktree as its argument
(`{tree}`), so a worktree needs no install, and the folder of one that borrows the main
checkout's can be deleted while it is served. `Views.tick` stops the server of a
worktree that is gone.

**An address with nothing to show says so, in a titled page**: a worktree that was landed or
deleted, with links to those that are there, and one whose files hold no page, a branch from
before the app had a web version say. That one's server answers 404 at the app's own page,
so it is stopped at once and holds none of the `MAX_AWAKE` places (`dashboards.NoPage`).

`show` is what an agent runs, through the vendored `/show` skill: it wakes the address of
the tree it stands in and prints it. Tested in `tests/test_app_views.py`.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import worktree_tiers

LOOPBACK = "127.0.0.1"
SUFFIX = ".localhost"
MAX_AWAKE = 3
# A DNS label's own limit; a longer worktree name is cut to it.
LABEL_MAX = 63


class Served(Protocol):
    """What this asks of a `dashboards.Backend`."""

    awake: bool
    last_used: float

    def tick(self) -> None: ...
    def shutdown(self) -> None: ...
    def state(self) -> dict[str, Any]: ...


# --- names ------------------------------------------------------------------------------


def label_of(name: str) -> str:
    """A worktree's directory name as one host name label; "" when nothing of it is left."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower())[:LABEL_MAX].strip("-")


def host_label(host: str) -> str:
    """The worktree a `Host` header names, "" for the main checkout's own address."""
    name = host.rpartition(":")[0] if re.search(r":\d+$", host) else host
    name = name.lower().rstrip(".")
    return name[: -len(SUFFIX)] if name.endswith(SUFFIX) else ""


def gone(host: str) -> str:
    """Why nothing is served at `host`, whose worktree is not there."""
    return f"no worktree here is called {host_label(host)!r}: it was landed or deleted."


def address(port: int, label: str = "", path: str = "/") -> str:
    return f"http://{label + SUFFIX if label else LOOPBACK}:{port}{path}"


def trees(checkout: Path) -> dict[str, Path]:
    """`{label: worktree}` for each worktree under `checkout`. One with no `.git` is what a
    removal left behind; of two names with one label, the first by name has it."""
    found: dict[str, Path] = {}
    try:
        listed = sorted(worktree_tiers.default_root(checkout).iterdir())
    except OSError:
        return found
    for tree in listed:
        label = label_of(tree.name)
        if label and (tree / ".git").exists():
            found.setdefault(label, tree)
    return found


def locate(path: Path) -> tuple[Path, Path] | None:
    """`(checkout, tree)` for a path in a project: the worktree it is inside and the
    checkout owning it, or that checkout twice. None outside any repository."""
    for folder in (path, *path.parents):
        matched = worktree_tiers.match(folder)
        if matched is not None and not matched[0].detached:
            return matched[1], folder
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder, folder
    return None


# --- the servers of one app -------------------------------------------------------------


class Views:
    """An app's main checkout and each worktree of it that has been asked for."""

    def __init__(
        self,
        main: Any,
        checkout: Path,
        make: Callable[[str, Path], Any],
        *,
        log: Callable[[str], None],
        limit: int = MAX_AWAKE,
    ):
        self.main = main
        self.checkout = checkout
        self.make = make
        self.log = log
        self.limit = limit
        self.lock = threading.Lock()
        self.opened: dict[str, tuple[Path, Any]] = {}
        # Held while a place is made and given; each server given one and not up yet, with
        # what is set once it is, or has failed.
        self.room = threading.Lock()
        self.starting: dict[Any, threading.Event] = {}

    def route(self, host: str) -> Any | None:
        """The server a request for `host` is for; None for a worktree that is not there."""
        label = host_label(host)
        if not label:
            return self.main
        tree = trees(self.checkout).get(label)
        with self.lock:
            known = self.opened.get(label)
            if known is not None and known[0] == tree:
                return known[1]
            # A stale one keeps its place until `tick` has stopped it.
            if tree is None or known is not None:
                return None
            backend = self.make(label, tree)
            self.opened[label] = (tree, backend)
            return backend

    def worktrees(self) -> dict[str, Any]:
        with self.lock:
            return {label: backend for label, (_tree, backend) in self.opened.items()}

    def make_room(self, wanted: Any = None) -> None:
        """Stop the longest unused servers until `wanted` fits within `limit`; with none
        wanted, until what is awake does. One still starting holds a place too: it is
        stopped last, and only once it is up."""
        everyone: list[Any] = [self.main, *self.worktrees().values()]
        starting = dict(self.starting) if wanted is not None else {}
        held = [one for one in everyone if one is not wanted and (one.awake or one in starting)]
        held.sort(key=lambda one: (one in starting, one.last_used))
        spare = len(held) - self.limit + (wanted is not None)
        for one in held[: max(0, spare)]:
            if one in starting:
                starting[one].wait()
            if one.awake:
                self.log(f"{one.dashboard.project}: {self.limit} are awake at most, asleep")
            one.shutdown()

    def start(self, wanted: Any, wake: Callable[[], Any]) -> None:
        """Run `wake`, which starts `wanted`, once there is a place for it. Two pages loaded
        at once are given theirs one after the other, or each would see room for itself."""
        up = threading.Event()
        with self.room:
            self.make_room(wanted)
            self.starting[wanted] = up
        try:
            wake()
        finally:
            self.starting.pop(wanted, None)
            up.set()

    def tick(self) -> None:
        """Drop each worktree that is gone, then run the others' clocks."""
        there = trees(self.checkout)
        with self.lock:
            gone = [
                label for label, (tree, _one) in self.opened.items() if there.get(label) != tree
            ]
            dropped = [self.opened[label][1] for label in gone]
        for one in dropped:
            if one.awake:
                self.log(f"{one.dashboard.project}: stopped: its worktree is gone")
            one.shutdown()
        with self.lock:
            for label in gone:
                self.opened.pop(label, None)
        for one in self.worktrees().values():
            one.tick()
        self.make_room()

    def missing(self, host: str, port: int) -> str:
        """What to say to a request for a worktree that is not there."""
        lines = [gone(host), "", *(f"{name}: {url}" for name, url in self.links(port))]
        return "\n".join(lines) + "\n"

    def links(self, port: int) -> list[tuple[str, str]]:
        """`(name, address)` of everything of this app that can be opened."""
        there = trees(self.checkout).items()
        found = [("main checkout", address(port))]
        return found + [(tree.name, address(port, label)) for label, tree in there]


# --- `dashboards.py show` ---------------------------------------------------------------


@dataclass(frozen=True)
class Shown:
    """What `show` found: the address, whether it was serving before, or why it is not."""

    url: str
    was_awake: bool = False
    problem: str = ""


def ask(port: int, label: str, path: str) -> tuple[int, bytes]:
    """GET `path` at `label`'s address, as a browser loading a page would."""
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=30)
    host = f"{label + SUFFIX if label else LOOPBACK}:{port}"
    try:
        connection.request("GET", path, headers={"Host": host, "Accept": "text/html"})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


Ask = Callable[[int, str, str], tuple[int, bytes]]


def show(
    port: int,
    tree: Path,
    checkout: Path,
    wake_path: str,
    ask: Ask = ask,
    pause: Callable[[float], None] = time.sleep,
) -> Shown:
    """Wake `tree`'s address and wait until it serves, or say why it does not. The gateway
    bounds the wait: a wake that outlasts `startSeconds` ends as an error."""
    label = "" if tree == checkout else label_of(tree.name)
    url = address(port, label)
    if label and trees(checkout).get(label) != tree:
        return Shown(url, problem=f"another worktree already has the name {label!r}")
    if tree != checkout and not label:
        return Shown(url, problem=f"{tree.name!r} makes no address; rename the worktree")
    try:
        was_awake = _progress(ask(port, label, wake_path)).get("awake") is True
        ask(port, label, "/")
        while True:
            now = _progress(ask(port, label, wake_path))
            if now.get("awake"):
                return Shown(url, was_awake)
            if not now.get("waking"):
                return Shown(url, problem=str(now.get("error") or "it stopped as it started"))
            pause(0.2)
    except (OSError, http.client.HTTPException) as exc:
        return Shown(url, problem=f"the dashboard gateway does not answer on {port}: {exc}")


def _progress(answer: tuple[int, bytes]) -> dict[str, Any]:
    """The gateway's own answer on `wake_path`. Anything else means what holds the port is
    no gateway serving this app, and is an `HTTPException`."""
    status, body = answer
    try:
        said = json.loads(body)
    except ValueError:
        said = None
    if status != 200 or not isinstance(said, dict):
        text = body.decode("utf-8", errors="replace").strip().splitlines()
        raise http.client.HTTPException(f"HTTP {status} {text[0] if text else ''}".strip())
    return said
