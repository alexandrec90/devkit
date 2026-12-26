#!/usr/bin/env python3
"""What the collectors job manages, and what *this machine* was told to do with each.

Two answers from two places, and the split between them is the whole design:

- **Which collectors exist** is `devkit.collectors` in devkit's committed
  `projects.toml`, beside `devkit.remoteControl` (`project_registry.setting`). That file
  is the same on every workstation, so declaring a collector there declares it
  everywhere -- once, with a branch and a review, and without an edit to the project
  that owns it.
- **Whether this machine runs one** is a file under this checkout's `logs/`, which git
  ignores and nothing syncs. That is what keeps a laptop that shares the workspace from
  starting an ingestion job just because the desktop runs one: two collectors against
  one provider quota, or two writers into one Parquet archive, is the failure this exists
  to prevent. **Absent means hands off** -- neither started nor stopped -- so a new
  workstation does nothing until someone assigns it.

Moving a collector between machines is one command on the machine that runs it,
`collectors.py move <project> --to <host>`, for a collector of either kind that declares
a `handoff` (`Collector.handoff`): its data goes with it, and the other machine takes it
over on its next pass. One without a `handoff` moves by hand -- `stop-here` on the one
and `run-here` on the other -- and moves no data. The mechanism is in `collectors.py`; this module only
reads and writes the two answers, and spawns nothing.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import project_registry
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

SETTING = "devkit.collectors"

# The two things a machine can be told. Anything else in the file is dropped on read,
# which lands on "hands off" -- the direction that neither starts a second writer nor
# stops the only one.
RUN = "run"
STOP = "stop"
MODES = frozenset({RUN, STOP})

# devkit's own scheduled jobs' namespace (`schedule_health.PREFIX`), spelled here because
# this module spawns nothing and imports nothing that does.
DEVKIT_PREFIX = "devkit-"

# Machine-local by construction: `logs/` is ignored in every devkit checkout.
ASSIGNMENT = Path("logs/collectors.machine.json")

# Minutes a started or redeployed container goes unjudged (`Collector.settle`). An hour
# covers ibkr_trader's half-hourly `reddit` and hourly `sentiment` with a pass to spare.
DEFAULT_SETTLE = 60


@dataclass(frozen=True)
class Collector:
    """One piece of ingestion that does scheduled work with nobody connected to it.

    Two kinds, told apart by which field is set:

    - **a container** (`service`): a compose service keeping its own clock inside, which
      this job keeps up. `health` is a command run *inside* it, whose exit code is the
      project's own verdict on whether ingestion is actually pulling data. Empty means the
      project offers none, and only "is the container up" is reported. A failing one may
      print `unhealthy: <job>, <job>` (`collectors.UNHEALTHY_LINE`), which makes each
      job's failure its own group on the ledger rather than one per project.
    - **a scheduled command** (`command`): argv run on the host from the project's
      checkout every `minutes`, by a Windows Scheduled Task of its own named after the
      collector (`collector_tasks`). For work that cannot live in a container --
      social-scraper drives the host's Chrome. `needs` are compose services started
      before each fire. The command's exit code is the verdict, so 0 has to cover "ran
      and deliberately did nothing".

    `settle` is how many minutes after a container starts -- this job starting or
    redeploying it, or the engine restarting it -- its `health` is not run
    (`collectors.settling`): until each job inside has fired on the new code, or caught
    up on the runs a stopped engine cost it, the verdict is about the time it was down.
    Set it to the longest interval of a job whose failure would otherwise outlive the fix
    or the restart that cured it.

    `builds_from` (`buildsFrom`) names the sibling checkouts a container's image copies in
    beside its own -- ibkr_trader's `COPY data-lake` -- so a merge there redeploys it as
    one in the project does (`collectors.redeploy`). Without it a data-lake fix reached
    the container only with ibkr_trader's next unrelated merge (110defb0). A sibling the
    project's own PR gate pins, as ibkr_trader's now does, is built at that pin instead of
    its HEAD (`collectors.source_heads`, 8e3c4a67), so a merge there redeploys nothing
    until the pin moves; a failing health verdict says so (`collectors.pin_gap`, 78b0f147).

    `handoff` is the argv prefix of the project's own command that carries its data
    between machines (`collector_handoff`), run on the host from the project's checkout
    with a verb appended: `export --from A --to B`, `pending --host H`, `import --host H`.
    Empty means the collector moves by hand and its data stays where it is. Either kind
    takes one: for the export a container collector has its service stopped, a scheduled
    one its task removed and any run in flight waited out, its `needs` left up for the
    dump (`collectors.stop_service`).

    `memory_gb` (`memoryGb`) and `rebalance` are for `fleet.py`: what the collector costs a
    machine where `docker stats` cannot see it, and whether a rebalance may pick it. Only
    one whose move is cheap should say `rebalance`, and it takes a `handoff` to move.

    `failover` lets several machines be assigned `run` at once and has exactly one act on
    it, by a claim on GitHub (`collector_lease`). Containers only, and only where a second
    machine collecting into its own copy of the data loses nothing: no data moves.

    `host` is the one PC that can run it, for a collector whose data cannot leave that PC:
    the dashboard offers no other, and `run-here` refuses anywhere else. Empty is any PC.
    It excludes `handoff` and `failover`, each of which says another PC may have it.

    `publish` is the argv of the project's own command that puts what a container wrote on
    this machine's disk where the other machines read it, run on the host from its checkout
    every `publish_minutes` (`publishMinutes`) by the machine running the collector
    (`collector_publish`), with the collector still running.
    """

    project: str
    service: str = ""
    health: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    minutes: int = 0
    needs: tuple[str, ...] = ()
    settle: int = DEFAULT_SETTLE
    builds_from: tuple[str, ...] = ()
    handoff: tuple[str, ...] = ()
    memory_gb: float = 0.0
    rebalance: bool = False
    failover: bool = False
    host: str = ""
    publish: tuple[str, ...] = ()
    publish_minutes: int = 0

    @property
    def scheduled(self) -> bool:
        return bool(self.command)

    def may_run_on(self, host: str) -> bool:
        """Whether the PC named `host` (`collector_handoff.this_host`) can run it."""
        return self.host in ("", host)


def home(root: Path = REPO_ROOT) -> Path:
    """The checkout whose `logs/` holds this machine's answer.

    `$DEVKIT_DIR` first, then the static checkout this one belongs to -- so `run-here`
    typed in a box or an agent's worktree lands where the scheduled job reads, rather
    than in a directory deleted when that tree's PR merges.
    """
    named = (os.environ.get("DEVKIT_DIR") or "").strip()
    if named and Path(named).is_dir():
        return Path(named)
    return sweep.source_checkout(root)


def _argv(raw: object) -> tuple[str, ...] | None:
    """A JSON list of non-empty strings as a tuple; None for anything else."""
    if not isinstance(raw, list) or not all(isinstance(part, str) and part for part in raw):
        return None
    return tuple(raw)


def _movement(project: str, raw: dict) -> tuple[dict[str, Any], str]:
    """What either kind declares about moving between machines -- `handoff`, `memoryGb`,
    `rebalance` -- or about not moving, `host`, as `Collector` fields, or the reason one
    was refused."""
    handoff = _argv(raw.get("handoff", []))
    if handoff is None:
        return {}, f"{project}: `handoff` must be a list of strings (argv, not a shell line)"
    memory = raw.get("memoryGb", 0)
    # `bool` is an `int`, as for `minutes`.
    if isinstance(memory, bool) or not isinstance(memory, int | float) or memory < 0:
        return {}, f"{project}: `memoryGb` must be a number of gigabytes, 0 or more"
    rebalance = raw.get("rebalance", False)
    if not isinstance(rebalance, bool):
        return {}, f"{project}: `rebalance` must be true or false"
    if rebalance and not handoff:
        return {}, f"{project}: `rebalance` needs a `handoff` to carry its data"
    host = raw.get("host", "")
    if not isinstance(host, str) or ("host" in raw and not host.strip()):
        return {}, f"{project}: `host` must be the name of the one PC that can run it"
    if host and (handoff or raw.get("failover")):
        return {}, f"{project}: `host` keeps it on one PC, so it takes no `handoff` or `failover`"
    return {
        "handoff": handoff,
        "memory_gb": float(memory),
        "rebalance": rebalance,
        "host": host.strip().lower(),
    }, ""


def _publishing(project: str, raw: dict) -> tuple[dict[str, Any], str]:
    """`publish` and `publishMinutes` as `Collector` fields, or the reason one was refused."""
    publish = _argv(raw.get("publish", []))
    if publish is None:
        return {}, f"{project}: `publish` must be a list of strings (argv, not a shell line)"
    minutes = raw.get("publishMinutes", 0)
    # `bool` is an `int`, as for `minutes`.
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
        return {}, f"{project}: `publishMinutes` must be a whole number of minutes"
    if bool(publish) != bool(minutes):
        return {}, f"{project}: `publish` and a positive `publishMinutes` go together"
    return {"publish": publish, "publish_minutes": minutes}, ""


def _scheduled_entry(project: str, raw: dict) -> tuple[Collector | None, str]:
    """A `command` entry, or `None` and the reason it was refused."""
    if "service" in raw:
        return None, f"{project}: has both `service` and `command` -- a collector is one kind"
    command = _argv(raw["command"])
    if not command:
        return None, f"{project}: `command` must be a non-empty list of strings (argv)"
    minutes = raw.get("minutes")
    # `bool` is an `int`: `"minutes": true` would register a one-minute task.
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        return None, f"{project}: `minutes` must be a positive whole number of minutes"
    needs = _argv(raw.get("needs", []))
    if needs is None:
        return None, f"{project}: `needs` must be a list of compose service names"
    if raw.get("failover"):
        return None, f"{project}: `failover` is for a `service`, not a scheduled `command`"
    if "publish" in raw:
        # Its command runs on the host already, so a push is a step of that command.
        return None, f"{project}: `publish` is for a `service`; put it in the `command`"
    if project.startswith(DEVKIT_PREFIX):
        # The task is named after the collector, and `devkit-` is devkit's own jobs'
        # namespace: `schedule_health` and the fix pass would report it as a devkit job.
        return None, f"{project}: a collector's name may not start with `{DEVKIT_PREFIX}`"
    movement, why = _movement(project, raw)
    if why:
        return None, why
    return Collector(project, command=command, minutes=minutes, needs=needs, **movement), ""


def _entry(project: str, raw: object) -> tuple[Collector | None, str]:
    """One setting entry as a `Collector`, or `None` and the reason it was refused."""
    if not isinstance(raw, dict):
        return None, (
            f"{project}: expected an object with a `service` or a `command`, "
            f"got {type(raw).__name__}"
        )
    if "command" in raw:
        return _scheduled_entry(project, raw)
    return _container_entry(project, raw)


def _container_entry(project: str, raw: dict) -> tuple[Collector | None, str]:
    """A `service` entry, or `None` and the reason it was refused."""
    service = raw.get("service")
    if not isinstance(service, str) or not service:
        return None, f"{project}: no `service` -- which compose service is the collector?"
    health = _argv(raw.get("health", []))
    if health is None:
        return None, f"{project}: `health` must be a list of strings (argv, not a shell line)"
    settle = raw.get("settle", DEFAULT_SETTLE)
    # `bool` is an `int`, as for `minutes`.
    if isinstance(settle, bool) or not isinstance(settle, int) or settle < 0:
        return None, f"{project}: `settle` must be a whole number of minutes, 0 or more"
    builds_from = _argv(raw.get("buildsFrom", []))
    if builds_from is None or any("/" in name or "\\" in name for name in builds_from):
        return None, f"{project}: `buildsFrom` must be a list of sibling checkout names"
    failover = raw.get("failover", False)
    if not isinstance(failover, bool):
        return None, f"{project}: `failover` must be true or false"
    movement, why = _movement(project, raw)
    publishing, unpublished = _publishing(project, raw)
    if why or unpublished:
        return None, why or unpublished
    return Collector(
        project,
        service,
        health,
        settle=settle,
        builds_from=builds_from,
        failover=failover,
        **movement,
        **publishing,
    ), ""


def parse_value(raw: object) -> tuple[list[Collector], list[str]]:
    """`(collectors, notes)` out of the setting's value, as stored. Never raises.

    The setting is hand-edited, so a malformed entry is a note rather than silence: an
    entry that quietly declared nothing would read, on the machine meant to run it,
    exactly like a collector nobody had asked for.
    """
    if raw is None:
        return [], []
    if not isinstance(raw, dict):
        return [], [f"`{SETTING}` must be an object keyed by project name"]
    found: list[Collector] = []
    notes: list[str] = []
    for project, entry in raw.items():
        collector, note = _entry(project, entry)
        if collector is None:
            notes.append(note)
        else:
            found.append(collector)
    return found, notes


def declared(root: Path) -> tuple[list[Collector], list[str]]:
    """The collectors the checkout at `root` declares, with any notes.

    Read through `project_registry.setting`, off `projects.toml` in `root` and nothing
    else. A file that is missing or malformed is a note naming it, rather than a crash
    of the scheduled job.
    """
    try:
        raw = project_registry.setting(SETTING, repo_root=root)
    except (project_registry.RegistryError, OSError) as exc:
        return [], [str(exc)]
    return parse_value(raw)


def load_assignment(path: Path) -> dict[str, str]:
    """`{project: mode}` for this machine. Never raises; unreadable is "hands off"."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): mode for name, mode in raw.items() if isinstance(mode, str) and mode in MODES
    }


def save_assignment(path: Path, assignment: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(sorted(assignment.items())), indent=2) + "\n", encoding="utf-8")


def assign(
    assignment: Mapping[str, str], projects: Iterable[str], mode: str | None
) -> dict[str, str]:
    """A new assignment with `projects` set to `mode`, or released when `mode` is None."""
    if mode is not None and mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {sorted(MODES)}")
    updated = dict(assignment)
    for project in projects:
        if mode is None:
            updated.pop(project, None)
        else:
            updated[project] = mode
    return updated


def pick(collectors: list[Collector], names: list[str]) -> tuple[list[Collector], list[str]]:
    """`(chosen, unknown)`: every declared collector when `names` is empty.

    A name the setting does not declare is returned rather than dropped, because the
    caller is a person who typed it and a typo that assigned nothing looks like success.
    """
    if not names:
        return list(collectors), []
    by_name = {collector.project: collector for collector in collectors}
    return [by_name[name] for name in names if name in by_name], [
        name for name in names if name not in by_name
    ]
