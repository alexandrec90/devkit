#!/usr/bin/env python3
"""What each of the owner's PCs runs: its Node, and the compose services that are up.

A project's files say what it should run. `checks/runtimes-stay-current.toml` read only
those and its own PC's Node, so another PC two majors behind, or a merged database major
that no PC had carried its data to, passed (2026-12-27).

Every PC Tailscale shows online is asked over SSH, with commands rather than a devkit
script, so a peer whose checkout is behind answers too. One that is off is named and not
counted: nothing runs there, its own elevated worker moves its Node once it is on, and the
check, measured for good, reads it then. One that is on and does not answer is unread,
never current. Tested in `tests/test_fleet_versions.py`.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import fleet
import fleet_ssh
import service_majors

REPO_ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 30
NODE = ("node", "--version")
CONTAINERS = ("docker", "ps", "--format", "json")
_LABEL = re.compile(r"com\.docker\.compose\.(project|project\.working_dir)=([^,]*)")

Runner = Callable[[Sequence[str], int], tuple[int, str]]


@dataclass(frozen=True)
class Machine:
    """One PC. `node` is "" where it has none, `running` holds `(project, image)` for each
    compose service up, and `state` says why nothing was read: `off` or `unread`."""

    host: str
    node: str = ""
    running: tuple[tuple[str, str], ...] = ()
    state: str = ""


def owner_project(labels: str, projects: Iterable[str]) -> str:
    """The project a container's compose labels place it in, "" for another's or for a
    worktree's own stack, which holds a copy and goes when its branch does."""
    said = dict(_LABEL.findall(labels))
    parts = PureWindowsPath(said.get("project.working_dir", "")).parts
    found = next((name for name in projects if name in parts), "")
    if ".claude" in parts and said.get("project") != found:
        return ""
    return found


def running(listing: str, projects: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """`(project, image)` for each container of `docker ps --format json`."""
    named = list(projects)
    found = set()
    for line in listing.splitlines():
        if line.startswith("{"):
            container = json.loads(line)
            project = owner_project(container.get("Labels", ""), named)
            if project:
                found.add((project, container.get("Image", "")))
    return tuple(sorted(found))


def read(prefix: Sequence[str], host: str, projects: Iterable[str], run: Runner) -> Machine:
    """One PC's versions, `prefix` being the ssh that reaches it. With no Docker running,
    no service is."""
    code, said = run([*prefix, *NODE], TIMEOUT)
    if code in (255, 124):  # ssh's own failure, and a command that hung
        return Machine(host, state="unread")
    node = said.strip().removeprefix("v") if code == 0 else ""
    code, listing = run([*prefix, *CONTAINERS], TIMEOUT)
    if code in (255, 124):
        return Machine(host, node, state="unread")
    return Machine(host, node, running(listing, projects) if code == 0 else ())


def peers(
    projects: Sequence[str],
    run: Runner = fleet.spawn,
    facts: fleet_ssh.Known | None = None,
    root: Path = REPO_ROOT,
) -> list[Machine]:
    """Every PC of the owner's, this one included."""
    here = handoff.this_host()
    facts = fleet.known_here(root) if facts is None else facts
    online, offline, _why = fleet.workstations(root, run, facts)

    def ssh(host: str) -> list[str]:
        if host == here:
            return []
        record = facts.records.get(host)
        login = ["-l", record.user] if record is not None and record.user else []
        return [*fleet.SSH, *login, host]

    hosts = sorted({*online, here})
    with ThreadPoolExecutor(max(1, len(hosts))) as pool:
        found = list(pool.map(lambda host: read(ssh(host), host, projects, run), hosts))
    return found + [Machine(host, state="off") for host in offline if host != here]


def behind(
    machines: Iterable[Machine], node: str, pins: Mapping[str, Sequence[str]]
) -> tuple[list[str], list[str]]:
    """`(what is behind or unread, what is only worth saying)`, a line each. `node` is the
    newest settled major, and `pins` each project's `image:tag` references."""
    wrong, said = [], []
    for machine in machines:
        if machine.state == "off":
            said.append(f"{machine.host}: off, so not read")
            continue
        if machine.state:
            wrong.append(f"{machine.host}: on, and did not answer")
        if machine.node and node:
            line = f"{machine.host}: node {machine.node}"
            old = int(machine.node.partition(".")[0]) < int(node)
            (wrong if old else said).append(f"{line}, {node} is out" if old else line)
        for project, image in machine.running:
            newer = outdated(image, pins.get(project, ()))
            if newer:
                wrong.append(f"{machine.host}: {project} runs {image}, its file says {newer}")
    return wrong, said


def outdated(image: str, pinned: Sequence[str]) -> str:
    services = [service_majors.Service(*service_majors.split_image(ref), "") for ref in pinned]
    return service_majors.outdated(image, services)
