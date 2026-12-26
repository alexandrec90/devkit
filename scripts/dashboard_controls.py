#!/usr/bin/env python3
"""Turn a scheduled job on or off, and choose which PC runs a collector, from devkit's
dashboard.

`devkit_dashboard.py` only showed these. This module is what lets it change them, and it
adds no new mechanism: each control runs the command a person would type, on the PC
it concerns, over the same ssh reach the dashboard already uses to read that PC
(`fleet.remote_for`).

| Control | Runs | On |
| --- | --- | --- |
| a job's switch | `harness-switch.py --on/--off --job NAME` | the PC whose job it is |
| a collector set to "off" | `collectors.py stop-here PROJECT` | each PC that runs it |
| a collector set to a PC, from off | `collectors.py run-here PROJECT` | that PC |
| a collector set to another PC | `collectors.py move PROJECT --to PC` | the PC that runs it now |

`harness-switch.py` records the job in its ledger as well as in the scheduler, so a job
switched off here stays off when its installer runs again. A move carries the
collector's data with it, so it is offered only for a collector that declares a
`handoff`. Any other collector has to be turned off on one PC and then on at the other,
in two steps that each say what they do.

**A request starts a control and returns. It never waits for one**
(`.claude/rules/dashboards.md`). The control runs on its own thread. The page polls
`/api/state`, whose `controls` show each control running, done or failed, and the
dashboard reads the state again once a control ends. A move can take hours, as long as
its data export takes. If the dashboard stops before the move ends (closed for its idle
time, or redeployed after a merge), nothing is lost: `collectors.py move` breaks a dead
holder's lock, the collector stays assigned to the PC it was on, and that PC's
`devkit-collectors` job starts it again. Every control that ends is a line in
`CONTROL_LOG`.

**Only a name the dashboard showed can be acted on** (`plan`). A job is one some PC
reported. A collector is one `devkit.collectors` declares. A PC is one that answered
the dashboard's latest read. The request chooses among those and never supplies a
command, a script or an ssh target of its own. A request that would act on a collector
while any online PC has not reported its assignment is refused, because one of those
PCs may already run it.

**Anything on the machine can reach 127.0.0.1, including a web page in the same
browser** (`script_runs.py` says the same of the scripts page), so `refused` holds every
POST to three things. The `Host` is a loopback name, because a DNS-rebound name is not.
An `Origin`, where one is sent, is that same host. The request carries `TOKEN_HEADER`
with the token this server wrote into its page. The custom header makes a cross-site
`fetch` preflight, which nothing here answers. The port is not checked: the gateway
forwards the dashboard's public port to a private one, so the `Host` names a port this
server does not listen on.

Tested in `tests/test_dashboard_controls.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectors
import collectors_config as config
import fleet
import schedule_health
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTROL_LOG = Path("logs") / "devkit-dashboard.controls.jsonl"
CONTROL_PATH = "/api/control"
TOKEN_HEADER = "x-devkit-token"  # noqa: S105 - the header's name, not a credential
# Written into the page where the server puts its token (`page_with_token`).
TOKEN_SLOT = b"__DEVKIT_CONTROL_TOKEN__"
LOOPBACK = frozenset({"127.0.0.1", "localhost"})
# Every name a control passes on: a job, a project, a PC. ssh hands its arguments to the
# far side's shell as one line, so a name with anything else in it is refused, even one
# a peer reported.
PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

JOB, COLLECTOR = "job", "collector"
RUNNING, DONE, FAILED = "running", "done", "failed"
# How long one step may take. Switching a job is one `schtasks`. Starting or stopping a
# collector can bring up its compose services. A move waits as long as its lock may be
# held (`collectors.move_bound`), plus a minute for ssh.
JOB_SECONDS = 120
COLLECTOR_SECONDS = 900
MOVE_SECONDS = int(max(collectors.MOVE_BOUND, collectors.SCHEDULED_MOVE_BOUND)) + 60
# How much of a failed step's output the page shows.
SAID_CHARS = 600


@dataclass(frozen=True)
class Ask:
    """One request: a job's switch on a PC, or the PC a collector runs on ("" for off)."""

    kind: str
    name: str
    host: str
    on: bool = False


def parse(body: bytes) -> Ask | str:
    """The `Ask` in a request body, or why there is none."""
    try:
        raw = json.loads(body or b"{}")
    except ValueError:
        return "the body is not JSON"
    if not isinstance(raw, dict):
        return "the body is not a JSON object"
    kind, name, host = raw.get("kind"), raw.get("name"), raw.get("host", "")
    if kind not in (JOB, COLLECTOR):
        return f"`kind` must be {JOB!r} or {COLLECTOR!r}"
    if not isinstance(name, str) or not name:
        return "`name` must be a non-empty string"
    if not isinstance(host, str):
        return "`host` must be a string"
    if kind == JOB:
        if not host:
            return "a job's switch names the PC whose job it is"
        if not isinstance(raw.get("on"), bool):
            return "a job's switch says `on`: true or false"
        return Ask(JOB, name, host, raw["on"])
    return Ask(COLLECTOR, name, host)


@dataclass(frozen=True)
class Placement:
    """Where one declared collector runs, by every PC that reported."""

    project: str
    handoff: bool
    runs_on: tuple[str, ...] = ()
    # The one PC that can run it (`collectors_config.Collector.host`); "" is any.
    only_on: str = ""


@dataclass(frozen=True)
class Known:
    """What the dashboard's latest read showed: the only names a control may act on."""

    jobs: frozenset[tuple[str, str]] = frozenset()
    hosts: frozenset[str] = frozenset()
    collectors: Mapping[str, Placement] = field(default_factory=dict)
    # Online PCs that have not reported their collectors' assignment.
    blind: tuple[str, ...] = ()


def known_from(state: Mapping[str, Any]) -> Known:
    """`Known` from the state `devkit_dashboard.snapshot` hands the page."""
    jobs = state.get("jobs")
    switchable = frozenset(
        (str(row["host"]), str(row["name"]))
        for row in (jobs if isinstance(jobs, list) else [])
        if isinstance(row, dict) and switchable_job(row)
    )
    view = state.get("collectors")
    view = view if isinstance(view, dict) else {}
    rows = view.get("collectors")
    placements = {
        str(row["project"]): Placement(
            str(row["project"]),
            bool(row.get("handoff")),
            tuple(row.get("runs_on") or ()),
            str(row.get("only_on") or ""),
        )
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("project")
    }
    return Known(
        switchable,
        frozenset(answering(state.get("machines"))),
        placements,
        tuple(str(host) for host in view.get("blind") or ()),
    )


def answering(machines: object) -> list[str]:
    """The PCs in the fleet strip that answered the latest read: neither offline, nor
    unanswered, nor kept from an answer before an error. Only these can be acted on."""
    return [
        str(row["host"])
        for row in (machines if isinstance(machines, list) else [])
        if isinstance(row, dict)
        and row.get("host")
        and not row.get("offline")
        and not row.get("pending")
        and not row.get("error")
    ]


def switchable_job(row: Mapping[str, Any]) -> bool:
    """Whether the page offers a switch for this jobs row: a devkit job the scheduler
    reported on a named PC. A collector's task is not one: its PC is chosen instead."""
    return (
        row.get("kind") == JOB
        and isinstance(row.get("enabled"), bool)
        and bool(row.get("host"))
        and str(row.get("name", "")).startswith(schedule_health.PREFIX)
    )


@dataclass(frozen=True)
class Step:
    """One command: `script` from devkit's `scripts/`, with `args`, run on `host`."""

    host: str
    script: str
    args: tuple[str, ...]
    seconds: int

    def says(self) -> str:
        return f"{self.script} {' '.join(self.args)} on {self.host}"


def key_of(ask: Ask) -> str:
    """What one control at a time is held to: a job on one PC, or a collector anywhere."""
    return f"{JOB}:{ask.host}/{ask.name}" if ask.kind == JOB else f"{COLLECTOR}:{ask.name}"


def plan(ask: Ask, known: Known) -> tuple[list[Step], str]:
    """The steps that carry out `ask`, or why it is refused (module docstring)."""
    for word in (ask.name, ask.host):
        if word and not PLAIN.fullmatch(word):
            return [], f"{word!r} is not a name a control acts on"
    if ask.kind == JOB:
        return plan_job(ask, known)
    return plan_collector(ask, known)


def plan_job(ask: Ask, known: Known) -> tuple[list[Step], str]:
    if (ask.host, ask.name) not in known.jobs:
        return [], f"{ask.host} reported no job {ask.name} in the dashboard's latest read"
    if ask.host not in known.hosts:
        return [], f"{ask.host} is not answering the dashboard now"
    verb = "--on" if ask.on else "--off"
    return [Step(ask.host, "harness-switch.py", (verb, "--job", ask.name), JOB_SECONDS)], ""


def plan_collector(ask: Ask, known: Known) -> tuple[list[Step], str]:
    placement = known.collectors.get(ask.name)
    if placement is None:
        return [], f"{ask.name} is not declared in `{config.SETTING}`"
    if known.blind:
        return [], (
            f"{', '.join(known.blind)} has not reported its collectors yet, and may run "
            f"{ask.name}: try again once it has"
        )
    project, now, target = placement.project, placement.runs_on, ask.host
    if target and placement.only_on not in ("", target):
        return [], f"{project} runs only on {placement.only_on}"
    if target and target not in known.hosts:
        return [], f"{target} is not answering the dashboard now"
    if not target:
        if not now:
            return [], f"{project} runs nowhere already"
        steps = [Step(h, "collectors.py", ("stop-here", project), COLLECTOR_SECONDS) for h in now]
        return steps, ""
    if target in now:
        return [], f"{target} already runs {project}"
    if not now:
        return [Step(target, "collectors.py", ("run-here", project), COLLECTOR_SECONDS)], ""
    if len(now) > 1:
        return [], f"{project} runs on {', '.join(now)}: turn it off first, then choose one PC"
    if not placement.handoff:
        return [], (
            f"{project} declares no `handoff`, so its data cannot go with it: turn it off, "
            f"then choose {target}"
        )
    move = ("move", project, "--to", target)
    return [Step(now[0], "collectors.py", move, MOVE_SECONDS)], ""


def argv_for(step: Step, here: str, root: Path, facts: fleet.fleet_ssh.Known) -> list[str]:
    """`step` as it runs: here with the console interpreter, elsewhere over ssh."""
    if step.host == here:
        script = config.home(root) / "scripts" / step.script
        return [sweep.console_python(), str(script), *step.args]
    return fleet.remote_for(step.host, root, step.script, *step.args, facts=facts)


def refused(headers: Mapping[str, str], token: str) -> str:
    """Why a control request may not act, "" when it may (module docstring)."""
    host = headers.get("host", "")
    if host.rsplit(":", 1)[0] not in LOOPBACK:
        return "the dashboard takes controls only on 127.0.0.1"
    origin = headers.get("origin")
    if origin and origin != f"http://{host}":
        return f"a request from {origin} may not change anything here"
    if not token or not secrets.compare_digest(headers.get(TOKEN_HEADER, ""), token):
        return "reload the dashboard: its token is not this server's"
    return ""


def page_with_token(page: bytes, host: str, token: str) -> bytes:
    """`page` with the token written in, when it was asked for on a loopback name. A
    page asked for under any other name gets an empty token, which `refused` rejects."""
    loopback = host.rsplit(":", 1)[0] in LOOPBACK
    return page.replace(TOKEN_SLOT, token.encode("ascii") if loopback else b"")


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= SAID_CHARS else "..." + text[-SAID_CHARS:]


class Controls:
    """Every control asked of this server, each on a thread of its own.

    `known` hands over what the dashboard's latest read showed (`known_from`).
    `ended` is called once a control ends, on the control's thread, so the dashboard
    reads its state again. Every control that ends is a line in `root`'s `CONTROL_LOG`."""

    def __init__(
        self,
        known: Callable[[], Known],
        root: Path = REPO_ROOT,
        run: fleet.Runner = fleet.spawn,
        here: str | None = None,
        facts: Callable[[], fleet.fleet_ssh.Known] | None = None,
        ended: Callable[[], None] = lambda: None,
    ):
        self.known = known
        self.root = root
        self.run = run
        self.here = here if here is not None else fleet.handoff.this_host()
        self.facts = facts or (lambda: fleet.known_here(root))
        self.ended = ended
        self.log = root / CONTROL_LOG
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.runs: dict[str, dict[str, Any]] = {}

    def start(self, ask: Ask) -> tuple[int, dict[str, Any]]:
        """`(HTTP status, body)`: 202 with the control started, 409 while the same one
        runs or when `plan` refuses it."""
        steps, why = plan(ask, self.known())
        if why:
            return 409, {"error": why}
        key = key_of(ask)
        with self.lock:
            if self.runs.get(key, {}).get("state") == RUNNING:
                return 409, {"error": "a control for this is already running"}
            entry = {
                "key": key,
                "kind": ask.kind,
                "name": ask.name,
                "host": ask.host,
                "on": ask.on,
                "state": RUNNING,
                "started": _now(),
                "doing": "; ".join(step.says() for step in steps),
                "said": "",
            }
            self.runs[key] = entry
            # Copied before the thread starts: a quick control ends before `dict` reads it.
            started = dict(entry)
        thread = threading.Thread(target=self._work, args=(key, steps), daemon=True)
        thread.start()
        return 202, started

    def _work(self, key: str, steps: Iterable[Step]) -> None:
        # Recorded in `finally`, so a control never sits as running forever. An error no
        # handler names still ends it failed, and goes on to the thread's own report.
        state, said = FAILED, "the control raised an error the dashboard's output names"
        try:
            state, said = self._carry_out(steps)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            said = f"{type(exc).__name__}: {exc}"
        finally:
            with self.lock:
                entry = self.runs[key]
                entry.update(state=state, said=said, ended=_now())
                record = dict(entry)
            self._record(record)
            self.ended()

    def _carry_out(self, steps: Iterable[Step]) -> tuple[str, str]:
        """`(state, said)` once every step has run, or the first one has failed."""
        facts, said = self.facts(), ""
        for step in steps:
            code, out = self.run(argv_for(step, self.here, self.root, facts), step.seconds)
            if code != 0:
                return FAILED, f"{step.says()} exited {code}: {_tail(out)}"
            said = _tail(out)
        return DONE, said

    def _record(self, entry: Mapping[str, Any]) -> None:
        try:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with self.log.open("a", encoding="utf-8") as sink:
                sink.write(json.dumps(entry) + "\n")
        except OSError:
            return  # the page still shows it; a full disk must not end the control's thread

    def view(self) -> list[dict[str, Any]]:
        """Every control asked of this server, running first, then newest first."""
        with self.lock:
            rows = [dict(entry) for entry in self.runs.values()]
        newest = sorted(rows, key=lambda r: r["started"], reverse=True)
        return sorted(newest, key=lambda r: r["state"] != RUNNING)
