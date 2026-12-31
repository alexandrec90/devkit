#!/usr/bin/env python3
"""Every project's dashboard on its own port, awake only while someone is using it.

A dashboard is wanted almost all the time and used a few minutes at a stretch, and memory
on these PCs is tight: every container shares one capped Docker VM, and a server left up
all day holds memory nobody is using. So the dashboards do not stay up. One small stdlib
process, this gateway, holds each dashboard's **public** port on 127.0.0.1. The first
request starts the dashboard behind it and is forwarded once it answers. When no bytes
have passed for the dashboard's `idleMinutes` (30 by default), the dashboard is stopped,
and the next request starts it again. The gateway forwards TCP and knows nothing of HTTP
beyond the probe that says a dashboard is up, so the project's framework is the project's
business.

**Which dashboards exist** is `devkit.dashboards` in devkit's `projects.toml`, beside
`devkit.collectors`, keyed by project. An entry is one of two kinds:

- **a host command** (`command`): argv run from the project's checkout, carrying a
  `{port}` token that the gateway fills with a free loopback port for each wake. It may
  listen on 127.0.0.1 or on `::1` (`LOOPBACKS`).
  `{python}` is the gateway's console interpreter, for a project script that is stdlib
  until it hands itself to the project's `.venv`. On a merge it is **redeployed**: the
  gateway stops it once the checkout's HEAD moves on the default branch, and the next
  request starts the merged code. A feature branch checked out there, or an uncommitted
  edit, changes nothing (`should_redeploy`), the rule d2-trader's `release.py` chose.
- **a compose service** (`service` and `backendPort`): `docker compose up -d --wait` on
  wake, `docker compose stop` on sleep, forwarded to the host port the service publishes.
  Redeploying a container stays the project's own business.

`port` is the public port. Without one it is the project's `app` port in `ports.toml`
(base plus its slot), so a project with a registered slot needs nothing written. `path` is
what the readiness probe asks for (any HTTP answer counts, a 404 included).
`startSeconds` bounds a wake.

A connection wakes nothing until the client sends a byte, so a port scan, a `status`
check or a browser's speculative preconnect leaves an asleep dashboard asleep. A request
that cannot be served gets a `503` that names why, and the same line goes to
`logs/dashboards.log`. To a browser that `503` is a page (`offline_page`), so its tab is
titled with the project; to anything else it is a line of text.

**A page load is answered at once, not held for the wake** (`is_page_load`). A wake can
take minutes -- a build, a `uv sync`, a migration -- and a browser holding its first
request that long shows a blank spinner. So a browser navigating to a dashboard that is
not serving yet starts the wake in the background and gets `starting_page`: the wake's
elapsed time and its output so far, polled from `WAKE_PATH`, which the gateway answers
itself on every dashboard's port, and a reload once the dashboard serves. Any other
request -- an API call, an extension's fetch, `curl` -- waits for the wake as before, so
nothing but a person's browser ever sees that page. A dashboard's own output from its latest wake is in
`logs/dashboards/<project>.log`, and a wake that dies before serving names the line of it
that says why (`build_cause`).

**Every port also serves its project's scripts page**, `script_runs.SCRIPTS_PATH`, whether
the dashboard is awake or asleep: each script the project lists under `[[scripts.run]]` in
its `.devkit.toml`, run with a button and its output followed on the page. The gateway
answers it itself and never wakes the dashboard for it; `script_runs.py` says how a run is
started and who may start one.

**A dashboard that fails to start is not left at that** (`dashboard_failures.py`). A page
load that finds Docker down waits for it and goes on by itself; any other failure is tried
again on the gateway's clock, and one that lasts is put on the ledger for a fixer.

A host command runs under the Node its checkout's frontend asks for
(`node_toolchain.ensure`): PATH's when it satisfies the pin or `engines.node`, else a
per-user copy, fetched once. When none can be had the 503 says `node <have> < <need>`.

**The gateway redeploys itself too** (`OwnCode`). It is resident from logon, so a fix to
it or to `projects.toml` would otherwise wait for the next sign-in: the Node provisioning
above merged at noon on 2026-11-27 and a gateway started at 09:00 went on building
ibkr_trader under Node 18 all evening. Once devkit's HEAD has moved on its default branch
and a file the gateway loaded from `scripts/`, or the registry, reads differently, it
stops as soon as no dashboard is awake, so nobody's page is cut off, and at the latest
`HANDOVER_WAIT` after it saw the merge: a dashboard still awake then is stopped, and its
next request wakes it under the merged code. Two things it waits out however long they
take, because nothing would start them again: a running script, and an awake app, whose
open tab does not wake its server. It exits `resident.RESTART_EXIT`. What the task runs,
`serve`, only supervises (`resident.supervise`): it starts the merged gateway the moment
that one exits, so the ports are closed for an interpreter's start, not until the task's
next 15-minute fire.
`dashboards.py gaps` reads each handover's gap back off the log.

**A dashboard can run on another PC** (`HOST_SETTING`, or an entry's own `host`): a
fleet name, as `fleet_ssh.py` writes it into `~/.ssh/config`. The PC of that name serves
it as above. Every other PC's gateway still holds the same public port, so a URL and a
bookmark work from any PC. It never starts the dashboard there; it opens an SSH tunnel
to the host's gateway on that same port (`tunnel_argv`) and forwards through it. The
host's gateway then wakes the dashboard, draws its starting page, and runs its scripts,
because every request goes through the tunnel unanswered here, `WAKE_PATH` and the
scripts page included. The tunnel is up once the host's gateway answers `WAKE_PATH`,
which wakes nothing there, and it sleeps on the dashboard's idle clock. Both gateways
stay on loopback, so the tailnet gains no open port, and the scripts page's same-origin
checks hold because the port is the same at both ends. An unreachable host is a `503`
saying the host is off, or what `ssh` said, and not a local start: the point is that this
PC's memory is spared. The dashboard reads its data on the host, so one that reads only
this PC's files shows the host's.

**One marked `standIn` runs here while its host cannot be reached.** devkit's own is, since
it is the page that says a PC is off: with desktop-b9fc8vp down on 2026-12-25, the step
"power on desktop-b9fc8vp" was on a page only desktop-b9fc8vp served (robo QA, #1303). It
is stdlib and reads every PC, so it costs little here and shows the same fleet. Once
Tailscale says the host is back (`STAND_IN_CHECK_SECONDS`), the copy here stops and the
next request goes to the host.

**An entry with `app = true` is a program being changed, not a dashboard** (`app_views.py`):
served from its working files, `{tree}` in its command, with each of its worktrees at
`http://<worktree>.localhost:<port>` beside the main checkout. A merge restarts none of
them, since a dev server follows its files, and only a page load wakes one. One whose
files hold no page is refused with the reason (`NoPage`), rather than served as a 404.

On Windows the gateway puts itself in a job object that kills its children when it ends
(`resident.die_with_me`), so a dashboard never outlives its gateway holding memory on a
port nothing forwards to.

    dashboards.py                 # status: each dashboard's URL, and whether it is awake
    dashboards.py serve           # the gateway, supervised: what `devkit-dashboards` runs
    dashboards.py gateway         # one gateway, until stopped or replaced: what `serve` runs
    dashboards.py gaps            # how long the ports were closed across each restart
    dashboards.py open PROJECT    # its page in the browser, which wakes it
    dashboards.py scripts PROJECT # its scripts page in the browser, which wakes nothing
    dashboards.py show [PATH]     # an app's worktree (default: this one) on screen

`install-dashboards.py` registers the task. Tested in `tests/test_dashboards.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import functools
import hashlib
import html
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app_views
import collector_handoff
import dashboard_failures
import devkit_ports
import machine_path
import node_toolchain
import project_registry
import resident
import script_runs
import sweep
import tailnet_peers

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"

SETTING = "devkit.dashboards"
# The PC that runs every dashboard whose entry names no `host` (module docstring).
HOST_SETTING = "devkit.dashboardHost"

HOST = "127.0.0.1"
# Where a dashboard may listen. A server told `localhost` (Vite's default) binds only the
# address its runtime resolves that to, which on some PCs is `::1`.
LOOPBACKS = (HOST, "::1")
# Each backend port's address, as its last good probe found it. Kept rather than tried
# again per connection: Windows takes two seconds to refuse a closed loopback port.
ANSWERED_ON: dict[int, str] = {}
DEFAULT_IDLE_MINUTES = 30
DEFAULT_START_SECONDS = 120
DEFAULT_PATH = "/"
# The `ports.toml` service whose port a dashboard takes when its entry names none.
DEFAULT_SERVICE = "app"

# The placeholders a `command` carries (module docstring).
PORT_SLOT = "{port}"
PYTHON_SLOT = "{python}"
# The folder an app is served from: its main checkout or one of its worktrees.
TREE_SLOT = "{tree}"

ARTIFACT = Path("logs/dashboards.log")
STATE = Path("logs/dashboards.state.json")
OUTPUT_DIR = Path("logs/dashboards")
# The log is appended for the life of the gateway, so it is started over past this.
ARTIFACT_MAX_BYTES = 1_000_000

TICK_SECONDS = 30

# Logged as a gateway hands over to merged code, and read back by `resident.restart_gaps`
# up to the first line saying a port is served again.
HANDOVER_LINE = "gateway code merged; handing over to the merged code"
# How long merged code waits for every dashboard to sleep before the gateway hands over
# anyway. With seven dashboards on one PC, a moment with none awake may not come all day.
HANDOVER_WAIT = 60 * 60
LISTENING = ": listening on "
# How long a tunnel has to reach the host's gateway: the host's own wake is its business.
TUNNEL_SECONDS = 20
# How often a dashboard standing in here asks whether its own host is back.
STAND_IN_CHECK_SECONDS = 300
PROBE_INTERVAL = 0.1
PROBE_TIMEOUT = 2.0
# How long a probe waits to connect. A listening loopback port accepts at once, and Windows
# takes two seconds to refuse a closed one, on each of `LOOPBACKS`: a server up in under a
# second was seen four seconds later.
CONNECT_TIMEOUT = 0.25
# How long an accepted connection may send nothing before it is dropped unserved.
FIRST_BYTE_SECONDS = 60
CHUNK = 65536

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class Dashboard:
    """One project's dashboard, as `devkit.dashboards` declares it (module docstring)."""

    project: str
    port: int
    command: tuple[str, ...] = ()
    service: str = ""
    backend_port: int = 0
    path: str = DEFAULT_PATH
    idle_minutes: int = DEFAULT_IDLE_MINUTES
    start_seconds: int = DEFAULT_START_SECONDS
    # The PC that runs it, as `collector_handoff.host_key` spells it; "" is every PC.
    host: str = ""
    # Whether another PC runs it itself while `host` cannot be reached (module docstring).
    stand_in: bool = False
    # A program being changed, its worktrees served beside it (`app_views`), and which of
    # them this is: "" for the main checkout.
    app: bool = False
    view: str = ""

    @property
    def container(self) -> bool:
        return bool(self.service)

    @property
    def url(self) -> str:
        return app_views.address(self.port, self.view, self.path)

    @property
    def scripts_url(self) -> str:
        return f"http://{HOST}:{self.port}{script_runs.SCRIPTS_PATH}"


# --- the setting -----------------------------------------------------------------------


def _positive(raw: object) -> int | None:
    """A positive int, refusing a bool, which JSON's `true` would otherwise pass as 1."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw


def _port(raw: object) -> int | None:
    value = _positive(raw)
    return value if value is not None and value < 65536 else None


# Each helper below answers `(fields, "")`, or `({}, why)` naming the first thing wrong.
Fields = tuple[dict[str, Any], str]


def _command_fields(project: str, command: object) -> Fields:
    if not isinstance(command, list) or not all(isinstance(p, str) and p for p in command):
        return {}, f"{project}: `command` must be a list of non-empty strings"
    if not any(PORT_SLOT in part for part in command):
        return {}, f"{project}: `command` must carry {PORT_SLOT}, the port it serves on"
    return {"command": tuple(command)}, ""


def _service_fields(project: str, service: object, backend_raw: object) -> Fields:
    backend = _port(backend_raw)
    if not isinstance(service, str) or not service or backend is None:
        return {}, f"{project}: a `service` needs `backendPort`, the port it publishes"
    return {"service": service, "backend_port": backend}, ""


def _kind_fields(project: str, raw: Mapping[str, Any]) -> Fields:
    """The host-command or compose-service half of an entry: exactly one of them."""
    command = raw.get("command")
    service = raw.get("service")
    if (command is None) == (service is None):
        return {}, f"{project}: give exactly one of `command` and `service`"
    if command is not None:
        return _command_fields(project, command)
    return _service_fields(project, service, raw.get("backendPort"))


def _public_port(
    project: str, raw: Mapping[str, Any], default_port: Callable[[str], int | None]
) -> tuple[int | None, str]:
    if "port" not in raw:
        port = default_port(project)
        return (
            port,
            "" if port is not None else f"{project}: no `port`, and no slot for it in ports.toml",
        )
    port = _port(raw["port"])
    return port, "" if port is not None else f"{project}: `port` must be a port number"


def parse_host(raw: object) -> str:
    """A PC's name as `collector_handoff.host_key` spells it, "" for anything that is not
    one. The key cannot start with `-`, so it can never reach `ssh` as an option."""
    return collector_handoff.host_key(raw) if isinstance(raw, str) else ""


def _option_fields(project: str, raw: Mapping[str, Any]) -> Fields:
    fields: dict[str, Any] = {}
    if "host" in raw:
        host = parse_host(raw["host"])
        if not host:
            return {}, f"{project}: `host` must be a PC's name"
        fields["host"] = host
    for key, name in (("idleMinutes", "idle_minutes"), ("startSeconds", "start_seconds")):
        if key not in raw:
            continue
        value = _positive(raw[key])
        if value is None:
            return {}, f"{project}: `{key}` must be a positive whole number"
        fields[name] = value
    if "path" in raw:
        path = raw["path"]
        if not isinstance(path, str) or not path.startswith("/"):
            return {}, f"{project}: `path` must start with /"
        fields["path"] = path
    if "standIn" in raw:
        # A compose service's data is in its host's volumes: a second stack here would
        # show an empty or stale copy as if it were the real one.
        if not isinstance(raw["standIn"], bool) or "service" in raw:
            return {}, f"{project}: `standIn` must be true or false, on a `command` entry"
        fields["stand_in"] = raw["standIn"]
    return fields, ""


def _app_fields(project: str, raw: Mapping[str, Any]) -> Fields:
    """`app`, on a command that says which folder to serve. Never with `standIn`: another
    PC's worktrees are not here."""
    if "app" not in raw:
        return {}, ""
    app = raw["app"]
    if not isinstance(app, bool):
        return {}, f"{project}: `app` must be true or false"
    if app and not any(TREE_SLOT in part for part in raw.get("command") or ()):
        return {}, f"{project}: an `app`'s `command` must carry {TREE_SLOT}, the folder to serve"
    if app and raw.get("standIn"):
        return {}, f"{project}: an `app` cannot have `standIn`"
    return {"app": app}, ""


def parse_entry(
    project: str,
    raw: object,
    default_port: Callable[[str], int | None],
    default_host: str = "",
) -> tuple[Dashboard | None, str]:
    """`(dashboard, "")`, or `(None, why)` for an entry that declares nothing usable.
    An entry naming no `host` runs on `default_host`."""
    if not isinstance(raw, dict):
        return None, f"{project}: an entry must be an object"
    fields, why = _kind_fields(project, raw)
    if why:
        return None, why
    port, why = _public_port(project, raw, default_port)
    if port is None:
        return None, why
    if fields.get("backend_port") == port:
        return None, f"{project}: `backendPort` and `port` must differ"
    options, why = _option_fields(project, raw)
    if why:
        return None, why
    app, why = _app_fields(project, raw)
    if why:
        return None, why
    options.update(app)
    options.setdefault("host", default_host)
    return Dashboard(project=project, port=port, **fields, **options), ""


def parse_setting(
    raw: object, default_port: Callable[[str], int | None], default_host: str = ""
) -> tuple[list[Dashboard], list[str]]:
    """`(dashboards, notes)` out of `SETTING`'s value, as stored. Never raises.

    A malformed entry is a note, not silence: a dashboard dropped quietly reads exactly
    like a dashboard nobody declared. Two entries on one port keep the first.
    """
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], [f"`{SETTING}` must be an object keyed by project name"]
    found: list[Dashboard] = []
    notes: list[str] = []
    taken: dict[int, str] = {}
    for project, entry in raw.items():
        dashboard, note = parse_entry(project, entry, default_port, default_host)
        if dashboard is None:
            notes.append(note)
            continue
        ports = [dashboard.port] + ([dashboard.backend_port] if dashboard.container else [])
        clash = next((taken[p] for p in ports if p in taken), None)
        if clash is not None:
            notes.append(f"{project}: its port is already {clash}'s")
            continue
        taken.update(dict.fromkeys(ports, str(project)))
        found.append(dashboard)
    return found, notes


def registry_port(root: Path) -> Callable[[str], int | None]:
    """A project's `app` port from `ports.toml`, or None where it has no slot."""
    try:
        registry = devkit_ports.load(root)
    except (OSError, ValueError):
        return lambda _project: None

    def port(project: str) -> int | None:
        try:
            return registry.ports_for(project, [DEFAULT_SERVICE])[DEFAULT_SERVICE]
        except (devkit_ports.RegistryError, KeyError):
            return None

    return port


def home(root: Path = REPO_ROOT) -> Path:
    """The checkout whose `logs/` this writes: `$DEVKIT_DIR`, else the static checkout."""
    named = (os.environ.get("DEVKIT_DIR") or "").strip()
    if named and Path(named).is_dir():
        return Path(named)
    return sweep.source_checkout(root)


def declared(root: Path) -> tuple[list[Dashboard], list[str]]:
    """The dashboards the devkit checkout at `root` declares in its `projects.toml`, with
    any notes -- one naming the file when it is missing or does not parse."""
    try:
        raw = project_registry.setting(SETTING, repo_root=root)
        raw_host = project_registry.setting(HOST_SETTING, repo_root=root)
    except (project_registry.RegistryError, OSError) as exc:
        return [], [str(exc)]
    default_host, notes = default_host_of(raw_host)
    found, more = parse_setting(raw, registry_port(root), default_host)
    return found, notes + more


def default_host_of(raw: object) -> tuple[str, list[str]]:
    """`HOST_SETTING`'s PC, and a note when it is set to something that is not one: then
    every dashboard runs where its gateway does, as with the setting unset."""
    if raw is None:
        return "", []
    host = parse_host(raw)
    if host:
        return host, []
    return "", [f"`{HOST_SETTING}` must be a PC's name; each PC serves its own dashboards"]


def remote_host(dashboard: Dashboard, here: Iterable[str]) -> str:
    """The PC this gateway tunnels `dashboard` to, "" when it runs here. `here` is every
    name this PC answers to: a host it does not recognise as itself would tunnel to its
    own port, and a gateway forwarding to itself forwards forever."""
    names = {parse_host(name) for name in here}
    return "" if not dashboard.host or dashboard.host in names else dashboard.host


def names_here() -> tuple[str, ...]:
    """This PC's names: the one devkit files under (`$DEVKIT_HOST` or the hostname), and
    the hostname itself, for a `$DEVKIT_HOST` that renamed it."""
    return (collector_handoff.this_host(), socket.gethostname())


def tunnel_argv(host: str, local_port: int, remote_port: int) -> list[str]:
    """`ssh` holding `local_port` on this PC's loopback open to `remote_port` on the
    host's. `BatchMode` because nobody is there to type a password, and
    `ExitOnForwardFailure` so a refused forward is an exit, not a tunnel that drops
    every connection."""
    return [
        "ssh",
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "LogLevel=ERROR",
        "-L",
        f"{HOST}:{local_port}:{HOST}:{remote_port}",
        host,
    ]


def checkout_of(project: str, root: Path) -> Path:
    """The project's static checkout, at the projects root beside `root`."""
    return sweep.projects_root.projects_root(root) / project


# --- decisions -------------------------------------------------------------------------


def expand(command: Sequence[str], port: int, python: str, tree: str = "") -> list[str]:
    """`command` with its tokens filled in."""
    filled = ((PORT_SLOT, str(port)), (PYTHON_SLOT, python), (TREE_SLOT, tree))
    parts = list(command)
    for slot, value in filled:
        parts = [part.replace(slot, value) for part in parts]
    return parts


def is_idle(last_activity: float, now: float, idle_minutes: int) -> bool:
    """No bytes either way for `idle_minutes`. An open but silent connection is nobody
    looking: a tab left open on a page that polls keeps its dashboard awake, as it should."""
    return now - last_activity >= idle_minutes * 60


@dataclass(frozen=True)
class Head:
    branch: str
    sha: str


def should_redeploy(started_at: str, now: Head | None, default_branch: str) -> bool:
    """Whether a host dashboard started at commit `started_at` runs stale code.

    Only a move on the default branch counts. A checkout switched to a feature branch is
    someone working in it, and a dashboard restarted onto their half-finished branch is a
    deploy nobody asked for. An unreadable HEAD changes nothing.
    """
    return bool(
        started_at and now is not None and now.sha != started_at and now.branch == default_branch
    )


def own_sources(
    modules: Mapping[str, object] | None = None, scripts: Path = SCRIPTS_DIR
) -> tuple[Path, ...]:
    """Every file under `scripts` a loaded module came from: the gateway's own code."""
    base = scripts.resolve()
    found: set[Path] = set()
    for module in (sys.modules if modules is None else modules).values():
        name = getattr(module, "__file__", None)
        if not isinstance(name, str):
            continue
        path = Path(name).resolve()
        if base in path.parents:
            found.add(path)
    return tuple(sorted(found))


def fingerprint(paths: Iterable[Path]) -> str:
    """One digest of the bytes of `paths`; a missing file counts as its own content."""
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path).encode() + b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"\0missing")
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class OwnCode:
    """What the gateway ran from when it started, to tell when merged code replaced it.

    The same rule `should_redeploy` holds a host dashboard to, applied to devkit's own
    checkout, plus a content check: most devkit merges touch nothing the gateway loads,
    and each stop costs up to the task's repetition interval of closed ports.
    """

    root: Path
    paths: tuple[Path, ...]
    started: str
    head: str
    run: Run

    @classmethod
    def now(cls, root: Path, paths: Sequence[Path], run: Run | None = None) -> OwnCode:
        run = run or run_quiet
        head = read_head(root, run)
        return cls(root, tuple(paths), fingerprint(paths), head.sha if head else "", run)

    def stale(self) -> bool:
        if fingerprint(self.paths) == self.started:
            return False
        return should_redeploy(
            self.head, read_head(self.root, self.run), default_branch(self.root, self.run)
        )


def respond(status: str, kind: str, body: bytes) -> bytes:
    """A complete HTTP answer the gateway gives itself, closing the connection."""
    head = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {kind}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    return head + body


def unavailable(message: str) -> bytes:
    """The HTTP answer to a request this gateway could not hand to its dashboard."""
    body = f"dashboard unavailable: {message}\n".encode()
    return respond("503 Service Unavailable", "text/plain; charset=utf-8", body)


# --- the page a browser sees while its dashboard wakes ---------------------------------

# The one path the gateway answers itself, on every dashboard's port: `starting_page`
# polls it. Dotted so that no dashboard's own route is plausibly under it.
WAKE_PATH = "/.devkit-gateway/wake"
# How much of a waking dashboard's output the page shows, from the end.
TAIL_LINES = 14
TAIL_BYTES = 16 * 1024


@dataclass(frozen=True)
class Request:
    """What the gateway reads of a request: its first line and its headers, lowercased."""

    method: str
    path: str
    headers: Mapping[str, str]
    query: str = ""


def parse_request(first: bytes) -> Request | None:
    """The request in a connection's first chunk; None for anything that is not HTTP/1,
    which is forwarded untouched as before."""
    head = first.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    path, _mark, query = parts[1].partition("?")
    return Request(parts[0].upper(), path, headers, query)


# The most of a request body the gateway reads for itself: a scripts-page POST is a name
# and a few values.
BODY_MAX = 64 * 1024


def read_body(client: socket.socket, first: bytes, request: Request) -> bytes | None:
    """The request's body, read past `first` up to its `Content-Length`; None when it is
    larger than `BODY_MAX` or the connection ends first."""
    length_said = request.headers.get("content-length", "0")
    length = int(length_said) if length_said.isdigit() else 0
    if length > BODY_MAX:
        return None
    body = first.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in first else b""
    while len(body) < length:
        try:
            more = client.recv(CHUNK)
        except OSError:
            return None
        if not more:
            return None
        body += more
    return body[:length]


def serve_scripts(client: socket.socket, first: bytes, request: Request, backend: Backend) -> None:
    """Answer one request under `script_runs.SCRIPTS_PATH` from the backend's runner."""
    runner = backend.scripts
    if runner is None:
        answer = respond("404 Not Found", "text/plain", b"no scripts page on this port\n")
    else:
        body = read_body(client, first, request)
        if body is None:
            answer = respond("413 Content Too Large", "text/plain", b"request body refused\n")
        else:
            status, kind, payload = runner.handle(
                request.method, request.path, request.query, request.headers, body
            )
            answer = respond(status, kind, payload)
    with contextlib.suppress(OSError):
        client.sendall(answer)


def is_page_load(request: Request) -> bool:
    """Whether a browser is navigating here, so a page it can watch beats a held request.

    `Sec-Fetch-Mode` says so exactly where it is sent; without it, a GET that accepts
    HTML. An API call, an extension's fetch or a script is none of these and waits.
    """
    if request.method != "GET":
        return False
    mode = request.headers.get("sec-fetch-mode")
    if mode:
        return mode == "navigate"
    return "text/html" in request.headers.get("accept", "")


# A dev server colours its output, and a page shows the codes as text.
_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def tail_since(path: Path, since: float, lines: int = TAIL_LINES) -> list[str]:
    """The last `lines` of `path`, or none if it was last written before `since` (epoch
    seconds): until the wake spawns, the file still holds the previous wake's output."""
    try:
        if path.stat().st_mtime < since:
            return []
        with path.open("rb") as source:
            source.seek(0, os.SEEK_END)
            source.seek(max(0, source.tell() - TAIL_BYTES))
            text = source.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    text = _ESCAPES.sub("", text)
    return [line.rstrip() for line in text.splitlines() if line.strip()][-lines:]


STARTING_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$PROJECT (starting)</title>
<style>
:root { color-scheme: light dark; --muted: #6b6b6b; --bad: #b42318; --line: #d9d9d9; }
@media (prefers-color-scheme: dark) { :root { --muted: #a3a3a3; --bad: #f97066; --line: #3a3a3a; } }
body { font: 15px/1.5 system-ui, sans-serif; max-width: 820px; margin: 10vh auto; padding: 0 20px; }
h1 { font-size: 20px; margin: 0 0 6px; }
#status { margin: 0 0 4px; }
.muted { color: var(--muted); font-size: 13px; }
.bad { color: var(--bad); }
.bar { height: 3px; background: var(--line); border-radius: 2px; overflow: hidden; margin: 14px 0; }
.bar i { display: block; height: 100%; width: 30%; background: currentColor; opacity: .5;
  animation: slide 1.4s ease-in-out infinite; }
@keyframes slide { from { transform: translateX(-100%); } to { transform: translateX(340%); } }
pre { font: 12px/1.45 ui-monospace, Consolas, monospace; border: 1px solid var(--line);
  border-radius: 6px; padding: 10px 12px; overflow-x: auto; white-space: pre-wrap; min-height: 1em; }
pre:empty { display: none; }
button { font: inherit; padding: 5px 12px; margin-top: 8px; cursor: pointer; }
</style>
</head>
<body>
<h1 id="heading">Starting $PROJECT</h1>
<p id="status" role="status" aria-live="polite">Waking it up…</p>
<p class="muted" id="hint">It was asleep to save memory. This page reloads by itself once it serves.</p>
<div class="bar" id="bar"><i></i></div>
<pre id="output"></pre>
<button id="retry" type="button" hidden>Try again</button>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
$("retry").onclick = () => location.reload();
async function poll() {
  let res, s;
  try {
    res = await fetch("$WAKE_PATH", {cache: "no-store"});
  } catch (e) {
    $("status").textContent = "Waiting for the dashboard gateway…";
    return setTimeout(poll, 2000);
  }
  // Not the gateway's JSON: this connection already leads to the dashboard, so it serves.
  try { s = await res.json(); } catch (e) { return location.reload(); }
  $("output").textContent = (s.output || []).join("\\n");
  if (s.awake) { $("status").textContent = "Ready, loading…"; return location.reload(); }
  if (s.error) {
    document.title = document.title.replace("(starting)", "(offline)");
    $("heading").textContent = document.title;
    $("status").innerHTML = '<span class="bad"></span>';
    $("status").firstChild.textContent = "Could not start: " + s.error;
    $("bar").hidden = true; $("hint").hidden = true; $("retry").hidden = false;
    // The gateway tries it again by itself, and this page then loads.
    return setTimeout(poll, 15000);
  }
  if (!s.waking) return location.reload();
  $("status").textContent = `Starting… ${s.seconds}s` + (s.limit ? ` (allowed ${s.limit}s)` : "");
  setTimeout(poll, s.seconds < 5 ? 200 : 1000);
}
poll();
</script>
</body>
</html>
"""


def starting_page(project: str) -> bytes:
    """The answer to a page load while `project` wakes (module docstring)."""
    page = STARTING_PAGE.replace("$PROJECT", html.escape(project)).replace("$WAKE_PATH", WAKE_PATH)
    return respond("503 Service Unavailable", "text/html; charset=utf-8", page.encode())


OFFLINE_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$PROJECT (offline)</title>
<style>
:root { color-scheme: light dark; }
body { font: 15px/1.5 system-ui, sans-serif; max-width: 820px; margin: 10vh auto; padding: 0 20px; }
h1 { font-size: 20px; margin: 0 0 6px; }
</style>
</head>
<body>
<h1>$PROJECT is offline</h1>
<p>$WHY</p>
$LINKS<p><a href="">Try again</a></p>
</body>
</html>
"""


def offline_page(
    project: str,
    why: str,
    links: Sequence[tuple[str, str]] = (),
    status: str = "503 Service Unavailable",
) -> bytes:
    """`unavailable` for a page load: a browser names a tab with no title after its
    address, so a plain-text answer left six tabs reading `127.0.0.1:<port>`. `links` are
    the `(name, address)` pairs to go to instead."""
    rows = "".join(
        f'<li><a href="{html.escape(url)}">{html.escape(name)}</a></li>\n' for name, url in links
    )
    page = OFFLINE_PAGE.replace("$PROJECT", html.escape(project))
    page = page.replace("$LINKS", f"<ul>\n{rows}</ul>\n" if rows else "")
    # The reason goes in last: it is arbitrary text, and may hold another token.
    page = page.replace("$WHY", html.escape(why))
    return respond(status, "text/html; charset=utf-8", page.encode())


def refusal(backend: Backend, first: bytes, why: str) -> bytes:
    """Why there is no dashboard, as a page to a browser navigating and text to the rest."""
    request = parse_request(first)
    if request is not None and is_page_load(request):
        return offline_page(backend.dashboard.project, why)
    return unavailable(why)


# --- the machine: git, processes, sockets ----------------------------------------------

Run = Callable[..., subprocess.CompletedProcess]


def run_quiet(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` with no window, captured output, and a failure to spawn as a
    returncode rather than a traceback."""
    kwargs.setdefault("timeout", 60)
    try:
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            creationflags=NO_WINDOW,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 1, "", str(exc))


def read_head(checkout: Path, run: Run = run_quiet) -> Head | None:
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=checkout)
    sha = run(["git", "rev-parse", "HEAD"], cwd=checkout)
    if branch.returncode or sha.returncode:
        return None
    return Head(branch.stdout.strip(), sha.stdout.strip())


def reflog_stamp(checkout: Path) -> tuple[int, int] | None:
    """What changes on every move of the checkout's HEAD, for the cost of a `stat`; None
    where there is no reflog to read, which leaves a move to the gateway's clock."""
    try:
        found = (checkout / ".git" / "logs" / "HEAD").stat()
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def default_branch(checkout: Path, run: Run = run_quiet) -> str:
    """origin's default branch, by name; `main` where the clone never recorded one."""
    found = run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=checkout)
    name = found.stdout.strip() if found.returncode == 0 else ""
    return name.partition("/")[2] or "main"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


def probe_http(port: int, path: str, timeout: float = PROBE_TIMEOUT) -> bool:
    """Whether anything answers HTTP on `port`, on either loopback. Any status counts.

    The address that answered is kept in `ANSWERED_ON` for `connect`.
    """
    for host in LOOPBACKS:
        if _answers(host, port, path, timeout):
            ANSWERED_ON[port] = host
            return True
    return False


def _answers(host: str, port: int, path: str, timeout: float) -> bool:
    """A connect alone is not enough: Docker Desktop's port proxy accepts a connection to
    a published port before the container behind it listens, then resets it.

    The connect has a shorter limit of its own (`CONNECT_TIMEOUT`)."""
    connection = http.client.HTTPConnection(host, port, timeout=min(timeout, CONNECT_TIMEOUT))
    try:
        connection.connect()
        connection.sock.settimeout(timeout)
        connection.request("GET", path)
        connection.getresponse().read(0)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()
    return True


def page_status(port: int, path: str, timeout: float = 10.0) -> int:
    """The HTTP status a browser loading `path` gets on `port`; 0 for no answer."""
    host = ANSWERED_ON.get(port, HOST)
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Accept": "text/html,*/*"})
        return connection.getresponse().status
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        connection.close()


def spawn(
    argv: Sequence[str], cwd: Path, output: Path, env: Mapping[str, str] | None = None
) -> subprocess.Popen:
    """A host dashboard, windowless, its output in `output` (this wake's only).
    `env` None inherits the gateway's; `Backend` passes one only to put a Node first."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as sink:
        return subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
            start_new_session=not WINDOWS,
        )


def kill_tree(process: subprocess.Popen, run: Run = run_quiet) -> None:
    """Stop a host dashboard and everything it started: `uv run` is a parent, and
    `ui-task.py` serves from a child, so killing the top process alone leaks the server."""
    if process.poll() is not None:
        return
    if WINDOWS:
        run(["taskkill", "/PID", str(process.pid), "/T", "/F"])
    elif sys.platform != "win32":  # also what tells mypy on Windows `killpg` is POSIX's
        with contextlib.suppress(OSError):
            os.killpg(process.pid, 15)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


class Log:
    """`logs/dashboards.log`: started over by each `serve`, appended, thread-safe.

    A gateway `serve` supervises appends (`fresh=False`), so the log keeps the handover
    and the merged gateway's first lines together, which is what `gaps` reads.
    """

    def __init__(
        self,
        path: Path,
        clock: Callable[[], _dt.datetime] | None = None,
        *,
        fresh: bool = True,
    ):
        self.path = path
        self.clock = clock or (lambda: _dt.datetime.now().astimezone())
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        if fresh:
            path.write_text("", encoding="utf-8")

    def __call__(self, line: str) -> None:
        stamp = self.clock().isoformat(timespec="seconds")
        with self.lock:
            with contextlib.suppress(OSError):
                if self.path.stat().st_size > ARTIFACT_MAX_BYTES:
                    self.path.write_text("", encoding="utf-8")
            with contextlib.suppress(OSError), self.path.open("a", encoding="utf-8") as sink:
                sink.write(f"{stamp} {line}\n")


# --- one dashboard's lifecycle ---------------------------------------------------------


class WakeError(RuntimeError):
    """A dashboard that could not be started; the message says why."""


class Asleep(WakeError):
    """An app's server that is not running, asked for by something that may not start it."""


ASLEEP = "it is asleep, and only loading its page wakes it"


class NoPage(WakeError):
    """An app's tree whose server runs and has no page to show. The tree's, not a failure:
    its log line is not the "could not wake" that counts as one."""


class EngineDown(WakeError):
    """A dashboard whose start failed because Docker's engine is not there."""


# How much of a failed wake's output `build_cause` reads, from the end.
CAUSE_TAIL_BYTES = 64 * 1024
# Lines that say why a build died, strongest first: an engine refusal names the Node
# that was too old, and an error line beats whatever npm printed after it.
_CAUSE_PATTERNS = (
    re.compile(r"EBADENGINE|Unsupported engine|engine \"node\"|requires? node", re.IGNORECASE),
    re.compile(r"\b(?:\w*Error|ERR!|error)\b[:\s]"),
)
# npm's closing lines point at its own log and name no cause.
_NOISE = re.compile(r"A complete log of this run|npm (?:ERR!|error) *$|^\s*at ", re.IGNORECASE)


def output_tail(output: Path) -> str:
    """The end of a wake's output, "" when there is none to read."""
    try:
        with output.open("rb") as source:
            source.seek(0, os.SEEK_END)
            source.seek(max(0, source.tell() - CAUSE_TAIL_BYTES))
            return source.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def build_cause(output: Path) -> str:
    """The line in a failed wake's output that says why, "" when it holds none.

    A dashboard that dies before serving was, at ibkr_trader, a `npm run build` under
    Node 18 (`node:util` has no `styleText`), and the 503 said only `exited (1)`. The
    output was on disk all along, so the cause is read from it rather than left to
    whoever opens the file.
    """
    text = _ESCAPES.sub("", output_tail(output))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    lines = [line for line in lines if not _NOISE.search(line)]
    for pattern in _CAUSE_PATTERNS:
        hits = [line for line in lines if pattern.search(line)]
        if hits:
            return hits[0] if pattern is _CAUSE_PATTERNS[0] else hits[-1]
    return lines[-1] if lines else ""


def died(code: int | None, output: Path) -> WakeError:
    """The error for a dashboard that exited with `code` before it served."""
    if dashboard_failures.engine_down(output_tail(output)):
        return EngineDown(f"{dashboard_failures.ENGINE_DOWN}; see {output}")
    cause = build_cause(output)
    said = f": {cause}" if cause else ""
    return WakeError(f"exited ({code}) before serving{said}; see {output}")


def peer_up(host: str) -> bool | None:
    """Whether Tailscale says `host` is on: False only when it surely is off, None when
    that cannot be told, which leaves `ssh` to find out."""
    status = tailnet_peers.status()
    if tailnet_peers.is_off(status, host):
        return False
    return tailnet_peers.presence(status, host) or None


@dataclass(frozen=True)
class Machinery:
    """Everything `Backend` asks of the machine, so a test can stand in for any of it.
    `stop` unset is `kill_tree` through `run`. `node` is the Node a host command runs
    under (`node_toolchain.ensure`): None for a checkout that asks for none. `report` is
    where a start that keeps failing goes, as `dashboard_failures.report` takes it."""

    run: Run = run_quiet
    start: Callable[..., subprocess.Popen] = spawn
    stop: Callable[[subprocess.Popen], None] | None = None
    probe: Callable[[int, str], bool] = probe_http
    clock: Callable[[], float] = time.monotonic
    pause: Callable[[float], None] = time.sleep
    node: Callable[[Path], node_toolchain.Provision | None] = node_toolchain.ensure
    peer: Callable[[str], bool | None] = peer_up
    engine: Callable[[], bool] = dashboard_failures.engine_answers
    report: Callable[..., None] = lambda *_args, **_kwargs: None


@dataclass
class RunningCode:
    """The commit a host dashboard was started from, and whether its checkout left it.
    Never started, as for a container or another PC's dashboard, it has none to leave."""

    checkout: Path
    run: Run
    started: str = ""
    seen: tuple[int, int] | None = None  # the reflog as last looked at

    def start(self) -> None:
        # The stamp first: a move between the two reads is then looked at again.
        self.seen = reflog_stamp(self.checkout)
        head = read_head(self.checkout, self.run)
        self.started = head.sha if head else ""

    def moved(self) -> bool:
        """The checkout's HEAD moved since the last look, by any road; one `stat`."""
        return bool(self.started) and reflog_stamp(self.checkout) != self.seen

    def merged(self) -> bool:
        """The dashboard runs code a merge replaced (`should_redeploy`)."""
        self.seen = reflog_stamp(self.checkout)
        return should_redeploy(
            self.started,
            read_head(self.checkout, self.run),
            default_branch(self.checkout, self.run),
        )


@dataclass
class HostWatch:
    """Whether a dashboard of another PC is being run here meanwhile, and whether that PC
    is back. Only a `Dashboard.stand_in` one ever stands in."""

    peer: Callable[[str], bool | None]
    clock: Callable[[], float]
    standing_in: bool = False
    asked: float = 0.0

    def left(self) -> None:
        """The host could not be reached: this PC runs the dashboard from now."""
        self.standing_in = True
        self.asked = self.clock()

    def back(self, host: str) -> bool:
        """Tailscale says `host` is on again, asked every `STAND_IN_CHECK_SECONDS`."""
        if not self.standing_in or self.clock() - self.asked < STAND_IN_CHECK_SECONDS:
            return False
        self.asked = self.clock()
        return self.peer(host) is True


def stop_reason(backend: Backend) -> str:
    """Why an awake dashboard that still runs should stop; "" when it should not."""
    dashboard = backend.dashboard
    if is_idle(backend.last_activity, backend.clock(), dashboard.idle_minutes):
        return f"idle {dashboard.idle_minutes} min, asleep"
    if backend.host.back(backend.remote):
        return f"{backend.remote} is back; next request goes there"
    runs_here = backend.host.standing_in or not backend.remote
    follows_files = dashboard.container or dashboard.app
    if runs_here and not follows_files and backend.code.merged():
        return "merged code; next request starts it"
    return ""


def start_container(dashboard: Dashboard, checkout: Path, run: Run) -> int:
    """Bring `dashboard`'s compose service up, and the host port it publishes."""
    up = run(
        ["docker", "compose", "up", "-d", "--wait", dashboard.service],
        cwd=checkout,
        timeout=dashboard.start_seconds,
    )
    if up.returncode:
        said = up.stderr or up.stdout or ""
        if dashboard_failures.engine_down(said):
            raise EngineDown(dashboard_failures.ENGINE_DOWN)
        tail = said.strip().splitlines()[-1:]
        raise WakeError(f"docker compose up failed: {' '.join(tail) or up.returncode}")
    return dashboard.backend_port


class Backend:
    """One dashboard: asleep, or awake behind `backend_port`.

    Every transition holds `lock`, so the burst of connections a page load opens wakes it
    once: the first starts it and the rest wait on the lock for its port.

    With `remote` set, the dashboard runs on that PC, and awake is a tunnel to its gateway
    (module docstring): `checkout` is only where `ssh` runs from, unless the dashboard may
    stand in. `serve` sets it, as it hands over `scripts`, after construction.
    """

    def __init__(
        self,
        dashboard: Dashboard,
        checkout: Path,
        *,
        python: str,
        log: Callable[[str], None],
        output: Path,
        machinery: Machinery | None = None,
    ):
        machinery = machinery or Machinery()
        run = machinery.run
        self.machinery = machinery
        # The port's scripts page, which `serve` hands each backend; None serves none.
        self.scripts: script_runs.ScriptRunner | None = None
        # An app's servers, one of them this; None for a dashboard. `serve` sets it.
        self.views: app_views.Views | None = None
        # The folder an app serves: a worktree's own, with `checkout` still the main one.
        self.tree = checkout
        # The PC this dashboard runs on, when it is not this one.
        self.remote = ""
        self.host = HostWatch(machinery.peer, machinery.clock)
        self.dashboard = dashboard
        self.checkout = checkout
        self.python = python
        self.log = log
        self.output = output
        self.run = run
        self.start = machinery.start
        self.stop = machinery.stop or (lambda process: kill_tree(process, run))
        self.probe = machinery.probe
        self.node = machinery.node
        self.clock = machinery.clock
        self.pause = machinery.pause
        self.lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.awake = False
        self.backend_port = 0
        self.code = RunningCode(checkout, run)
        self.last_activity = self.clock()
        # When a page of it was last loaded, which an open tab's own traffic is not.
        self.last_used = self.last_activity
        self.error = ""
        self.recovery = dashboard_failures.Recovery(dashboard.project, output, log, machinery)
        # The wake a page load started (`wake_in_background`), and when, for its page.
        self.kick_lock = threading.Lock()
        self.kicked: threading.Thread | None = None
        self.kicked_at = 0.0
        self.kicked_wall = 0.0

    # Called from every pump on every chunk, so it takes no lock: a float store is atomic.
    def touch(self) -> None:
        self.last_activity = self.clock()

    def wake(self) -> int:
        """The port the dashboard serves on, starting it first if it sleeps."""
        if self.recovery.waiting and not self.awake:
            raise WakeError(self.recovery.waiting)
        with self.lock:
            started = self.last_activity = self.clock()
            if self.awake and self._alive():
                return self.backend_port
            self.awake = False
            try:
                self._start()
            except WakeError as exc:
                self.error = str(exc)
                failed = "nothing to show" if isinstance(exc, NoPage) else "could not wake"
                self.log(f"{self.dashboard.project}: {failed}: {exc}")
                if not (self.dashboard.app or (self.remote and not self.host.standing_in)):
                    self.recovery.failed(self.error, engine=isinstance(exc, EngineDown))
                raise
            self.awake = True
            self.error = ""
            self.recovery.failures.clear()
            took = f"after {self.clock() - started:.1f}s"
            self.log(f"{self.dashboard.project}: awake on {self.backend_port} {took}")
            return self.backend_port

    def ready(self) -> bool:
        """Awake and serving. Read without the lock, which a wake holds for minutes."""
        return self.awake and self._alive()

    def wake_in_background(self) -> threading.Thread | None:
        """Start a wake nobody waits on, for a page load; None when one is already going.
        Its failure lands in `error` and the log, as `wake`'s does."""
        with self.kick_lock:
            if self.kicked is not None and self.kicked.is_alive():
                return None
            self.kicked_at = self.clock()
            self.kicked_wall = time.time()
            self.error = ""
            self.kicked = threading.Thread(target=self._wake_unwatched, daemon=True)
            self.kicked.start()
            return self.kicked

    def _wake_unwatched(self) -> None:
        with contextlib.suppress(WakeError):  # recorded in `error` by `wake`
            if self.views is None:
                self.recovery.patiently(self.wake, EngineDown)
            else:
                self.views.start(self, self.wake)

    def progress(self) -> dict[str, Any]:
        """What `starting_page` polls: serving yet, still waking, or why not."""
        ready = self.ready()
        kicked = self.kicked
        waking = not ready and (self.lock.locked() or (kicked is not None and kicked.is_alive()))
        output = [] if self._compose else tail_since(self.output, self.kicked_wall)
        return {
            "project": self.dashboard.project,
            "awake": ready,
            "waking": waking,
            "seconds": int(self.clock() - self.kicked_at) if kicked is not None else 0,
            "limit": self.dashboard.start_seconds,
            "error": "" if ready or waking else self.error,
            "output": output + [said for said in [self.recovery.waiting] if said],
        }

    @property
    def _compose(self) -> bool:
        """A compose service this gateway starts and stops: not one another PC runs."""
        return self.dashboard.container and not self.remote

    def lost(self) -> None:
        """The dashboard refused a connection: count it asleep, so the next one wakes it."""
        with self.lock:
            if self.awake:
                self.log(f"{self.dashboard.project}: stopped answering")
                self._halt()

    def adopt(self) -> None:
        """A container found serving -- left up by an earlier gateway, or started by
        someone else -- is awake, and sleeps on the usual clock rather than running on
        unmanaged."""
        dashboard = self.dashboard
        if self._compose and self.probe(dashboard.backend_port, dashboard.path):
            with self.lock:
                self.awake = True
                self.backend_port = dashboard.backend_port
                self.last_activity = self.clock()
                self.error = ""
                self.recovery.failures.clear()
            self.log(f"{dashboard.project}: found awake, adopted")

    def tick(self) -> None:
        """Put it to sleep when idle; stop a host dashboard running stale code.

        An asleep container is probed too: a `docker compose up -d` of the whole stack,
        by hand or by another job, starts it behind the gateway's back, and unadopted it
        would never sleep again. One whose last start failed is tried again when due.
        """
        if not self.awake:
            if self._compose:
                self.adopt()
            if not self.awake and self.recovery.failures.due():
                self.wake_in_background()
            return
        with self.lock:
            if not self.awake:
                return
            if not self._alive():
                code = self.process.returncode if self.process else None
                why = f"exited ({code}); see {self.output}"
            else:
                why = stop_reason(self)
            if why:
                self.log(f"{self.dashboard.project}: {why}")
                self._halt()

    def refresh(self) -> None:
        """Before a request is answered: tick now if the checkout moved since the last
        look, so that request gets the merged code rather than up to `TICK_SECONDS` of
        the old (87fd19a3). An unmoved checkout costs one `stat`."""
        if self.awake and self.code.moved():
            self.touch()
            self.tick()

    def shutdown(self) -> None:
        with self.lock:
            if self.awake:
                self._halt()

    def state(self) -> dict[str, Any]:
        idle_for = max(0, int(self.clock() - self.last_activity))
        return {
            "url": self.dashboard.url,
            "awake": self.awake,
            "idleSeconds": idle_for if self.awake else None,
            "error": self.error,
            "failing": self.recovery.failures.since is not None,
            "host": self.remote,
            "standingIn": self.awake and self.host.standing_in,
        }

    # --- under the lock ---

    def _alive(self) -> bool:
        if self._compose:
            return True
        return self.process is not None and self.process.poll() is None

    def _start(self) -> None:
        self.host.standing_in = False
        if not self.remote:
            self._start_here()
            return
        try:
            if self.host.peer(self.remote) is False:
                raise WakeError(f"{self.remote}, the PC that runs it, is off: power it on")
            deadline = self.clock() + TUNNEL_SECONDS
            port = free_port()
            self._launch(tunnel_argv(self.remote, port, self.dashboard.port))
            self._await(port, deadline, WAKE_PATH)
        except WakeError as away:
            if not self.dashboard.stand_in:
                raise
            self.log(f"{self.dashboard.project}: running here instead: {away}")
            self.host.left()
            try:
                self._start_here()
            except WakeError as exc:
                raise WakeError(f"{away}; and it could not run here: {exc}") from exc

    def _start_here(self) -> None:
        dashboard = self.dashboard
        if not self.checkout.is_dir():
            raise WakeError(f"no checkout at {self.checkout}")
        if dashboard.container:
            deadline = self.clock() + dashboard.start_seconds
            port = start_container(dashboard, self.checkout, self.run)
        else:
            # Before the deadline starts: a first fetch of a Node is not the dashboard
            # being slow to serve.
            node = self.node(self.checkout)
            if node is not None and not node.ok:
                raise WakeError(node.problem)
            deadline = self.clock() + dashboard.start_seconds
            port = free_port()
            self.code.start()
            argv = expand(dashboard.command, port, self.python, str(self.tree))
            self._launch(argv, node_toolchain.environ(node))
        self._await(port, deadline)
        # A dev server serves any folder, so one with no page in it still answers.
        if dashboard.app and page_status(port, dashboard.path) == 404:
            self._halt()
            raise NoPage(
                f"{self.tree.name} has no page to show: its server answers {dashboard.path}"
                " with HTTP 404, so its files may be from before the web version"
            )

    def _launch(self, argv: list[str], env: Mapping[str, str] | None = None) -> None:
        """Run `argv` as this dashboard's process, under `env` when it needs its own."""
        extra = {} if env is None else {"env": env}
        try:
            self.process = self.start(argv, self.checkout, self.output, **extra)
        except OSError as exc:
            raise WakeError(f"could not run {argv[0]}: {exc}") from exc

    def _await(self, port: int, deadline: float, path: str = "") -> None:
        """Probe `port` until it answers, the process dies, or `deadline` passes."""
        dashboard = self.dashboard
        while True:
            if not self._alive():
                code = self.process.returncode if self.process else None
                self.process = None
                raise died(code, self.output)
            if self.probe(port, path or dashboard.path):
                self.backend_port = port
                return
            if self.clock() >= deadline:
                self._halt()
                if self.remote and not self.host.standing_in:
                    raise WakeError(
                        f"{self.remote}'s gateway did not answer on port {dashboard.port}"
                        f" within {TUNNEL_SECONDS}s; see {self.output}"
                    )
                raise WakeError(f"not serving after {dashboard.start_seconds}s; see {self.output}")
            self.pause(PROBE_INTERVAL)

    def _halt(self) -> None:
        dashboard = self.dashboard
        if self._compose:
            self.run(["docker", "compose", "stop", dashboard.service], cwd=self.checkout)
        elif self.process is not None:
            self.stop(self.process)
        self.process = None
        self.awake = False


def resume(backends: Iterable[Backend], state: Mapping[str, Any]) -> None:
    """Go on trying what the gateway before this one, whose `state` this is, left failing:
    a handover to merged code would otherwise forget it."""
    rows = state.get("dashboards")
    for backend in backends:
        row = rows.get(backend.dashboard.project) if isinstance(rows, Mapping) else None
        if isinstance(row, Mapping) and row.get("failing") and not backend.remote:
            backend.error = str(row.get("error") or "")
            backend.recovery.failures.failed()


def views_of(main: Backend) -> app_views.Views:
    """The servers of the app `main` is the main checkout of: each worktree's is `main`'s
    command run on that worktree, from the main checkout and its install."""
    project = main.dashboard.project

    def make(label: str, tree: Path) -> Backend:
        backend = Backend(
            replace(main.dashboard, project=f"{project}/{label}", view=label),
            main.checkout,
            python=main.python,
            log=main.log,
            output=main.output.with_name(f"{project}--{label}.log"),
            machinery=main.machinery,
        )
        backend.tree = tree
        backend.views = views
        return backend

    views = app_views.Views(main, main.checkout, make, log=main.log)
    return views


# --- forwarding ------------------------------------------------------------------------


def pump(source: socket.socket, sink: socket.socket, touch: Callable[[], None]) -> None:
    """Copy one direction until it closes, then pass the close on."""
    with contextlib.suppress(OSError):
        while True:
            data = source.recv(CHUNK)
            if not data:
                break
            touch()
            sink.sendall(data)
    with contextlib.suppress(OSError):
        sink.shutdown(socket.SHUT_WR)


def connect(port: int) -> socket.socket:
    """The dashboard on `port`, at the loopback address its probe found it on."""
    return socket.create_connection((ANSWERED_ON.get(port, HOST), port), timeout=10)


def answered_here(client: socket.socket, first: bytes, backend: Backend) -> bool:
    """Answer a request the gateway serves itself -- the scripts page, `WAKE_PATH`, or the
    starting page while the dashboard wakes -- and say whether it did. Another PC's
    dashboard answers none here, unless it is awake here standing in: its own gateway
    answers all of these itself."""
    elsewhere = backend.remote and not (backend.host.standing_in and backend.ready())
    request = None if elsewhere else parse_request(first)
    if request is None:
        return False
    if request.path.startswith(script_runs.SCRIPTS_PATH):
        serve_scripts(client, first, request, backend)
        return True
    if request.path == WAKE_PATH:
        body = json.dumps(backend.progress()).encode()
        with contextlib.suppress(OSError):
            client.sendall(respond("200 OK", "application/json", body))
        return True
    loading = is_page_load(request)
    views = backend.views
    if views is not None and loading:
        backend.last_used = backend.clock()
    if (views is None and not loading) or backend.ready():
        return False
    if loading:
        answer = started_for_page(backend)
    else:
        answer = unavailable(ASLEEP)
    with contextlib.suppress(OSError):
        client.sendall(answer)
    return True


def started_for_page(backend: Backend) -> bytes:
    """Start `backend` for a page load, and the page to watch it start on."""
    backend.wake_in_background()
    return starting_page(backend.dashboard.project)


def routed(client: socket.socket, first: bytes, backend: Backend) -> Backend | None:
    """The server `first` is for: `backend`, or for an app the one its `Host` names. None
    once `client` has been told there is no such worktree."""
    request = None if backend.views is None else parse_request(first)
    if backend.views is None or request is None:
        return backend
    host = request.headers.get("host", "")
    views, dashboard = backend.views, backend.dashboard
    found = views.route(host)
    if found is None:
        status = "404 Not Found"
        if is_page_load(request):
            name = f"{dashboard.project}/{app_views.host_label(host)}"
            links = views.links(dashboard.port)
            answer = offline_page(name, app_views.gone(host), links, status)
        else:
            said = views.missing(host, dashboard.port).encode()
            answer = respond(status, "text/plain; charset=utf-8", said)
        with contextlib.suppress(OSError):
            client.sendall(answer)
    return found


def port_if_awake(app: Backend) -> int:
    """The port `app` serves on; `Asleep` rather than a start, also for one that was being
    stopped as this was asked, which the lock waits out."""
    with app.lock:
        if not app.ready():
            raise Asleep(ASLEEP)
        app.touch()
        return app.backend_port


def dial_upstream(
    client: socket.socket,
    backend: Backend,
    dial: Callable[[int], socket.socket],
    first: bytes = b"",
) -> socket.socket | None:
    """The woken dashboard's connection, tried twice; None once `client` has been told why
    there is none, in the form its request `first` asks for (`refusal`). An app is never
    started here: one stopped since `answered_here` found it ready is started by a page
    load as any asleep one is, and by nothing else."""
    for _attempt in range(2):
        try:
            return dial(backend.wake() if backend.views is None else port_if_awake(backend))
        except Asleep as exc:
            request = parse_request(first)
            loading = request is not None and is_page_load(request)
            answer = started_for_page(backend) if loading else unavailable(str(exc))
            with contextlib.suppress(OSError):
                client.sendall(answer)
            return None
        except WakeError as exc:
            with contextlib.suppress(OSError):
                client.sendall(refusal(backend, first, str(exc)))
            return None
        except OSError:
            backend.lost()
    with contextlib.suppress(OSError):
        client.sendall(refusal(backend, first, "it accepted no connection"))
    return None


def serve_connection(
    client: socket.socket,
    listener: Backend,
    dial: Callable[[int], socket.socket] = connect,
) -> None:
    """Hand one accepted connection to its dashboard, waking it on the first byte."""
    with contextlib.closing(client):
        client.settimeout(FIRST_BYTE_SECONDS)
        try:
            first = client.recv(CHUNK)
        except OSError:
            return
        if not first:
            return
        backend = routed(client, first, listener)
        if backend is None:
            return
        backend.refresh()
        if answered_here(client, first, backend):
            return
        upstream = dial_upstream(client, backend, dial, first)
        if upstream is None:
            return
        with contextlib.closing(upstream):
            client.settimeout(None)
            upstream.settimeout(None)
            try:
                upstream.sendall(first)
            except OSError:
                return
            backend.touch()
            inbound = threading.Thread(
                target=pump, args=(client, upstream, backend.touch), daemon=True
            )
            inbound.start()
            pump(upstream, client, backend.touch)
            # The dashboard is done with this connection, or was put to sleep: a browser
            # holding its keep-alive open would otherwise park the other pump forever.
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)
            inbound.join()


def listen(port: int) -> socket.socket:
    """The public port, held exclusively: a second gateway fails to bind rather than
    sharing it, as Windows otherwise would with a socket that set `SO_REUSEADDR`."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    try:
        if exclusive is not None:
            server.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        server.bind((HOST, port))
        server.listen(64)
    except OSError:
        server.close()
        raise
    return server


class Gateway:
    """Every backend's listener, and the clock that puts them to sleep."""

    def __init__(
        self,
        backends: Iterable[Backend],
        *,
        log: Callable[[str], None],
        state_path: Path | None = None,
        bind: Callable[[int], socket.socket] = listen,
        dial: Callable[[int], socket.socket] = connect,
        stale: Callable[[], bool] | None = None,
    ):
        self.backends = list(backends)
        self.log = log
        self.state_path = state_path
        self.bind = bind
        self.dial = dial
        self.stale = stale
        self.clock: Callable[[], float] = time.monotonic
        # When this gateway's code was first seen replaced, by `clock`.
        self.replaced_since: float | None = None
        self.listeners: dict[str, socket.socket] = {}
        self.bind_errors: dict[str, str] = {}
        self.closing = threading.Event()

    def bind_missing(self) -> None:
        """Bind every port not yet held. A port something else holds is retried every
        tick and logged once, so a stack still publishing it is a line, not a loop."""
        for backend in self.backends:
            project = backend.dashboard.project
            if project in self.listeners:
                continue
            try:
                server = self.bind(backend.dashboard.port)
            except OSError as exc:
                message = f"port {backend.dashboard.port} is taken ({exc}); retrying"
                if self.bind_errors.get(project) != message:
                    self.log(f"{project}: {message}")
                self.bind_errors[project] = message
                continue
            self.bind_errors.pop(project, None)
            self.listeners[project] = server
            self.log(f"{project}: listening on {backend.dashboard.url}")
            threading.Thread(target=self._accept, args=(server, backend), daemon=True).start()

    def _accept(self, server: socket.socket, backend: Backend) -> None:
        while not self.closing.is_set():
            try:
                client, _address = server.accept()
            except OSError:
                return
            threading.Thread(
                target=serve_connection, args=(client, backend, self.dial), daemon=True
            ).start()

    def tick(self) -> None:
        self.bind_missing()
        for backend in self.backends:
            try:
                backend.tick()
                if backend.views is not None:
                    backend.views.tick()
            # One dashboard's fault must not stop the others' clock: what a tick's git,
            # docker and process calls raise is logged, and anything else is a bug.
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
                self.log(f"{backend.dashboard.project}: tick failed: {exc!r}")
        self.write_state()

    def write_state(self) -> None:
        if self.state_path is None:
            return
        state = {}
        for backend in self.backends:
            entry = backend.state()
            entry["error"] = entry["error"] or self.bind_errors.get(backend.dashboard.project, "")
            entry["listening"] = backend.dashboard.project in self.listeners
            if backend.views is not None:
                worktrees = backend.views.worktrees()
                entry["worktrees"] = {name: one.state() for name, one in worktrees.items()}
            state[backend.dashboard.project] = entry
        payload = {"pid": os.getpid(), "dashboards": state}
        with contextlib.suppress(OSError):
            self.state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def servers(self) -> list[Backend]:
        """Every backend, an app's worktrees included."""
        found = list(self.backends)
        for backend in self.backends:
            if backend.views is not None:
                found.extend(backend.views.worktrees().values())
        return found

    def _free_to_stop(self, waited: bool) -> bool:
        """Whether a stop ends nothing for good; `waited`, one that wakes again may be cut."""
        awake = [backend for backend in self.servers() if backend.awake]
        if any(backend.dashboard.app for backend in awake) or (awake and not waited):
            return False
        return not any(one.scripts is not None and one.scripts.busy() for one in self.backends)

    def retiring(self) -> bool:
        """Whether to stop for merged gateway code: once no dashboard is awake, or
        `HANDOVER_WAIT` after the merge was seen; never while a script runs or an app is
        awake, which a stop would end for good (module docstring)."""
        if self.stale is None:
            return False
        since = self.replaced_since
        free = self._free_to_stop(since is not None and self.clock() - since >= HANDOVER_WAIT)
        # Known to be replaced: git is asked again only right before acting on it.
        if since is not None and not free:
            return False
        try:
            replaced = self.stale()
        except (OSError, subprocess.SubprocessError) as exc:
            self.log(f"could not read the gateway's own code: {exc!r}")
            return False
        if not replaced:
            self.replaced_since = None
        elif since is None:
            self.replaced_since = self.clock()
            if not free:
                self.log("gateway code merged; it takes over once what is in use allows")
        return replaced and free

    def run(self, tick_seconds: float = TICK_SECONDS) -> bool:
        """Serve until closed, False, or until merged code replaces this gateway's, True.
        PATH is reread on every tick: a dashboard starts under this process's."""
        machine_path.refresh()
        for backend in self.backends:
            backend.adopt()
        self.tick()
        while not self.closing.wait(tick_seconds):
            machine_path.refresh()
            self.tick()
            if self.retiring():
                self.log(HANDOVER_LINE)
                return True
        return False

    def close(self) -> None:
        self.closing.set()
        for server in self.listeners.values():
            with contextlib.suppress(OSError):
                server.close()
        for backend in self.servers():
            backend.shutdown()
        self.write_state()


# --- the CLI ---------------------------------------------------------------------------


def _verdict(row: object) -> str:
    """What one dashboard's row in the state file says about it."""
    if not isinstance(row, Mapping):
        return "no gateway has served it"
    if row.get("error"):
        return f"error: {row['error']}"
    if not row.get("listening"):
        return "not listening"
    if row.get("host"):
        where = f"runs on {row['host']}"
        if row.get("standingIn"):
            idle = int(row.get("idleSeconds") or 0) // 60
            return f"{where}, which is out of reach: awake here, idle {idle} min"
        if row.get("awake"):
            return f"{where}, tunnel open, idle {int(row.get('idleSeconds') or 0) // 60} min"
        return f"{where}, tunnel closed"
    if row.get("awake"):
        return f"awake, idle {int(row.get('idleSeconds') or 0) // 60} min"
    return "asleep"


def status_lines(dashboards: Sequence[Dashboard], state: Mapping[str, Any]) -> list[str]:
    """One line per dashboard from the gateway's state file. Pure."""
    rows = state.get("dashboards", {}) if isinstance(state, Mapping) else {}
    if not dashboards:
        return [f"dashboards: none declared in `{SETTING}`"]
    if not isinstance(rows, Mapping):
        rows = {}
    lines = []
    for dashboard in dashboards:
        row = rows.get(dashboard.project)
        lines.append(f"{dashboard.project:<16} {dashboard.url:<28} {_verdict(row)}")
        worktrees = row.get("worktrees") if isinstance(row, Mapping) else None
        for name, one in (worktrees or {}).items():
            url = app_views.address(dashboard.port, name)
            lines.append(f"  {url}  {_verdict({'listening': True, **one})}")
    return lines


def read_state(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    verbs = parser.add_subparsers(dest="verb")
    verbs.add_parser("status", help="each dashboard's URL and whether it is awake")
    verbs.add_parser("serve", help="run the gateway until stopped, restarting it on a merge")
    verbs.add_parser("gateway", help="one gateway, until stopped or replaced by merged code")
    verbs.add_parser("gaps", help="how long the ports were closed across each restart")
    opener = verbs.add_parser("open", help="open a dashboard in the browser, waking it")
    opener.add_argument("project")
    lister = verbs.add_parser("scripts", help="open a project's scripts page in the browser")
    lister.add_argument("project")
    shower = verbs.add_parser("show", help="serve an app's worktree and print its address")
    shower.add_argument("path", nargs="?", type=Path, help="the worktree (default: this one)")
    shower.add_argument("--no-open", action="store_true", help="print it, open no browser tab")
    return parser


def open_page(project: str, dashboards: Sequence[Dashboard], *, scripts: bool) -> int:
    """The `open` and `scripts` verbs: 2 for a project that declares no dashboard."""
    match = next((d for d in dashboards if d.project == project), None)
    if match is None:
        known = ", ".join(d.project for d in dashboards) or "none"
        print(f"dashboards: {project} declares no dashboard (declared: {known})")
        return 2
    url = match.scripts_url if scripts else match.url
    webbrowser.open(url)
    print(f"opening {url}")
    return 0


def show(path: Path, dashboards: Sequence[Dashboard], *, browse: bool) -> int:
    """The `show` verb: 0 once the worktree serves, 1 when it does not, 2 for a project
    that declares no app. A tab is opened only for one that was asleep, so one already
    open is not opened twice."""
    located = app_views.locate(path.resolve())
    checkout, tree = located or (path, path)
    match = next((d for d in dashboards if d.app and d.project == checkout.name), None)
    if match is None:
        print(f"dashboards: {checkout.name} declares no `app` in devkit's `{SETTING}`")
        return 2
    if elsewhere := remote_host(match, names_here()):
        print(f"dashboards: {match.project} is served by {elsewhere}, from its own files")
        return 1
    shown = app_views.show(match.port, tree, checkout, WAKE_PATH)
    if shown.problem:
        print(f"dashboards: {shown.url} is not serving: {shown.problem}")
        return 1
    if browse and not shown.was_awake:
        webbrowser.open(shown.url)
    print(shown.url)
    return 0


def serve(
    root: Path, dashboards: Sequence[Dashboard], notes: Sequence[str], *, fresh: bool = True
) -> int:
    """One gateway's life: 0 once stopped, `resident.RESTART_EXIT` once merged code
    replaced it."""
    log = Log(root / ARTIFACT, fresh=fresh)
    log(f"gateway {os.getpid()} starting")
    for note in notes:
        log(f"note: {note}")
    why = resident.die_with_me()
    if why:
        log(f"note: children may outlive this gateway: {why}")
    python = sweep.console_python()
    # One token per gateway: the scripts page carries it, and a POST without it is refused
    # (`script_runs.refused`). A gateway restart makes an open page say to reload.
    token = secrets.token_hex(16)
    here = names_here()
    backends = []
    for dashboard in dashboards:
        output = root / OUTPUT_DIR / f"{dashboard.project}.log"
        remote = remote_host(dashboard, here)
        checkout = checkout_of(dashboard.project, root)
        if remote:
            log(f"{dashboard.project}: runs on {remote}; forwarded over ssh")
        if remote and not (dashboard.stand_in and checkout.is_dir()):
            # With no checkout here there is nothing to stand in with.
            only_there = replace(dashboard, stand_in=False)
            forwarded = Backend(only_there, root, python=python, log=log, output=output)
            forwarded.remote = remote
            backends.append(forwarded)
            continue
        if not checkout.is_dir():
            log(f"{dashboard.project}: no checkout on this PC; skipped")
            continue
        place = script_runs.Place(
            dashboard.project,
            checkout,
            dashboard.port,
            root / script_runs.OUTPUT_DIR / dashboard.project,
        )
        backend = Backend(
            dashboard,
            checkout,
            python=python,
            log=log,
            output=output,
            machinery=Machinery(report=functools.partial(dashboard_failures.report, root)),
        )
        backend.remote = remote
        if dashboard.app:
            backend.views = views_of(backend)
        backend.scripts = script_runs.ScriptRunner(
            place,
            python=python,
            token=token,
            machinery=script_runs.RunMachinery(stop=kill_tree),
        )
        backends.append(backend)
    if not backends:
        log("nothing to serve on this PC")
        return 0
    own = OwnCode.now(REPO_ROOT, [*own_sources(), project_registry.registry_path(root)])
    gateway = Gateway(backends, log=log, state_path=root / STATE, stale=own.stale)
    resume(backends, read_state(root / STATE))
    merged = False
    try:
        merged = gateway.run()
    except KeyboardInterrupt:
        pass
    finally:
        gateway.close()
        log("gateway stopped")
    return resident.RESTART_EXIT if merged else 0


def listening(text: str) -> bool:
    """Whether a log line's text says a port is served again after a handover."""
    return LISTENING in text


def supervised(root: Path) -> int:
    """The `serve` verb: a fresh log, the job object, then `resident.supervise`."""
    log = Log(root / ARTIFACT)
    why = resident.die_with_me()  # `schtasks /End` then takes the gateway and its dashboards
    if why:
        log(f"note: the gateway may outlive this supervisor: {why}")
    argv = resident.child_argv(Path(__file__).resolve(), "gateway")
    return resident.supervise("gateway", log, argv)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    root = home()
    if args.verb == "gaps":
        now = _dt.datetime.now().astimezone()
        print("\n".join(resident.gap_lines(root / ARTIFACT, now, HANDOVER_LINE, listening)))
        return 0
    if args.verb == "serve":
        return supervised(root)
    dashboards, notes = declared(root)
    if args.verb == "gateway":
        return serve(root, dashboards, notes, fresh=False)
    if args.verb == "show":
        return show(args.path or Path.cwd(), dashboards, browse=not args.no_open)
    if args.verb in ("open", "scripts"):
        return open_page(args.project, dashboards, scripts=args.verb == "scripts")
    for line in status_lines(dashboards, read_state(root / STATE)):
        print(line)
    for note in notes:
        print(f"note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
