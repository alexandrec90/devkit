#!/usr/bin/env python3
"""What each of the owner's PCs runs: its Node, Python and .NET, and the compose services up.

A project's files say what it should run. `checks/runtimes-stay-current.toml` read only
those and its own PC's Node, so another PC two majors behind, or a merged database major
that no PC had carried its data to, passed (2026-12-27). So did one whose only .NET was
two majors old, with Node alone asked (2026-12-28).

What a PC does not have installed is said and is no gap. Older .NET majors beside the
current one are not either, while they are supported: programs built for them ask for them
by number. Each installed package named for a major is judged by `pc_packages.py`.

Every PC Tailscale shows online is asked over SSH, with commands rather than a devkit
script, so a peer whose checkout is behind answers too. One that is off is named and not
counted: nothing runs there, its own elevated worker moves its Node once it is on, and the
check, measured for good, reads it then. How long it may stay unread, and how old the build
of an image may be, is `fleet_age.py`'s. One that is on and does not answer is unread,
never current. Tested in `tests/test_fleet_versions.py`.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import fleet
import fleet_ssh
import pc_packages
import service_majors

REPO_ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 30
NODE, PYTHON, DOTNET = "node", "python", "dotnet"
# Each runtime's command, and a version in what it prints.
ASKED = {
    NODE: ((NODE, "--version"), re.compile(r"^v(\d+\.\d+\.\d+)", re.M)),
    PYTHON: ((PYTHON, "--version"), re.compile(r"^Python (\d+\.\d+)\.\d+", re.M)),
    DOTNET: ((DOTNET, "--list-runtimes"), re.compile(r"^Microsoft\.NETCore\.App (\d+\.\d+)", re.M)),
}
CONTAINERS = ("docker", "ps", "--format", "json")
# `docker ps` names a tag, and only this says which build of it the PC holds.
IMAGES = ("docker", "image", "ls", "--all", "--digests", "--format", "json")
# Each list of installed packages, and what reads the ids that name a major out of it.
INSTALLED = {
    "winget": (pc_packages.LIST, pc_packages.ids),
    "uv": (pc_packages.PYTHONS, pc_packages.pythons),
    "nvm": (pc_packages.NODES, pc_packages.nodes),
}
# What a shell, or `fleet.spawn`, says of a program that is not there.
_ABSENT = re.compile(r"not recognized|not found|FileNotFoundError|No such file", re.I)
# What docker says when it is installed and its engine is stopped.
_STOPPED = re.compile(r"daemon|error during connect|docker API", re.I)
_LABEL = re.compile(r"com\.docker\.compose\.(project|project\.working_dir)=([^,]*)")

Runner = Callable[[Sequence[str], int], tuple[int, str]]


class Build(NamedTuple):
    """Which build of `image` a project's service runs. `digest` and `built`, the day it
    was made, are "" where Docker does not say."""

    project: str
    image: str
    tag: str
    digest: str
    built: str = ""


@dataclass(frozen=True)
class Machine:
    """One PC. A runtime is its newest version there, `running` holds `(project, image)` for
    each compose service up, and `state` says why something was not read: `off` or
    `unread`. `absent` names what is not installed and `silent` what gave no answer, and
    `packages` holds the installed ids that name a major: `left` and `held` are what
    `judged` says of them. `builds` holds which build of its image each service up
    runs, for `fleet_age.py` to compare with the registry."""

    host: str
    node: str = ""
    running: tuple[tuple[str, str], ...] = ()
    state: str = ""
    python: str = ""
    dotnet: str = ""
    absent: tuple[str, ...] = ()
    silent: tuple[str, ...] = ()
    packages: tuple[str, ...] = ()
    left: tuple[str, ...] = ()
    held: tuple[str, ...] = ()
    builds: tuple[Build, ...] = ()


def builds(up: Iterable[tuple[str, str]], images: str) -> tuple[Build, ...]:
    """A `Build` for each `(project, image)` running, from `docker image ls`. One named by
    its id alone has lost its tag to a newer image: its tag is ""."""
    rows = [json.loads(line) for line in images.splitlines() if line.startswith("{")]
    tagged = {(row["Repository"], row["Tag"]): row for row in rows}
    untagged = {row["ID"].removeprefix("sha256:")[:12]: row for row in rows}
    found = []
    for project, image in up:
        name, tag = service_majors.split_image(image)
        row = untagged.get(image.removeprefix("sha256:")[:12])
        if row is not None and not tag:
            name = row["Repository"]
        else:
            tag = tag or "latest"
            row = tagged.get((name, tag), {})
        digest = image.partition("@")[2] or row.get("Digest", "")
        digest = digest if digest.startswith("sha256:") else ""
        found.append(Build(project, name, tag, digest, row.get("CreatedAt", "")[:10]))
    return tuple(sorted(found))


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


def number(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _no_containers(code: int, said: str, absent: list[str], silent: list[str]) -> None:
    """Put a failed `docker ps` where it belongs: ssh's own failure and a timeout are no
    answer whatever was printed, and an engine that is stopped runs nothing."""
    unanswered = code in (255, 124)
    if not unanswered and _ABSENT.search(said):
        absent.append("docker")
    elif unanswered or not _STOPPED.search(said):
        silent.append("docker")


def _packages(
    prefix: Sequence[str], run: Runner, absent: list[str], silent: list[str]
) -> tuple[str, ...]:
    """The installed ids that name a major, from each program that lists some."""
    found: list[str] = []
    for name, (command, reader) in INSTALLED.items():
        code, said = run([*prefix, *command], TIMEOUT)
        if code == 0:
            found += reader(said)
        elif code != 255 and _ABSENT.search(said):
            absent.append(name)
        else:
            silent.append(name)
    return tuple(found)


def read(prefix: Sequence[str], host: str, projects: Iterable[str], run: Runner) -> Machine:
    """One PC's versions, `prefix` being the ssh that reaches it. With no Docker running,
    no service is. Any other failure is no answer: read as nothing installed, it passed."""
    found, absent, silent = {}, [], []
    for runtime, (command, shape) in ASKED.items():
        code, said = run([*prefix, *command], TIMEOUT)
        if code == 255:  # ssh's own failure, which the next command would only repeat
            return Machine(host, state="unread")
        versions = shape.findall(said) if code == 0 else []
        if versions:
            found[runtime] = max(versions, key=number)
        elif _ABSENT.search(said) or (runtime == DOTNET and code == 0):
            absent.append(runtime)
        else:
            silent.append(runtime)
    code, listing = run([*prefix, *CONTAINERS], TIMEOUT)
    if code != 0:
        _no_containers(code, listing, absent, silent)
    up = running(listing, projects) if code == 0 else ()
    code, images = run([*prefix, *IMAGES], TIMEOUT) if up else (0, "")
    if code != 0:
        silent.append("docker's images")
    packages = _packages(prefix, run, absent, silent)
    return Machine(
        host,
        found.get(NODE, ""),
        up,
        "unread" if silent else "",
        found.get(PYTHON, ""),
        found.get(DOTNET, ""),
        tuple(absent),
        tuple(silent),
        packages,
        builds=builds(up, images) if code == 0 else (),
    )


def index(run: Runner = fleet.spawn) -> pc_packages.Index:
    """winget's own list of the ids under a prefix, asked on this PC, each prefix once."""
    known: dict[str, list[str] | None] = {}

    def ask(prefix: str) -> list[str] | None:
        if prefix not in known:
            argv = ("winget", "search", "--id", prefix, "--source", "winget", *pc_packages.QUIET)
            code, said = run(argv, TIMEOUT)
            listed = re.findall(rf"(?<!\S){re.escape(prefix)}[\w.+-]*(?!\S)", said)
            known[prefix] = listed if code == 0 or "No package found" in said else None
        return known[prefix]

    return ask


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


def _runtime(runtime: str, here: str, target: str) -> tuple[bool, str]:
    """Whether a PC's newest `here` is older than `target`, and the line that says so."""
    parts = len(number(target))
    if not target or number(here)[:parts] >= number(target):
        return False, f"{runtime} {here}"
    beside = "; install it beside the old one" if runtime == DOTNET else ""
    return True, f"{runtime} {here}, {target} is out{beside}"


def judged(machines: Iterable[Machine], judge: pc_packages.Judge) -> list[Machine]:
    """Each PC with what `judge` says of its installed packages."""
    found = []
    for machine in machines:
        left, held = judge.lines(machine.host, machine.packages)
        found.append(replace(machine, left=tuple(left), held=tuple(held)))
    return found


def behind(
    machines: Iterable[Machine], latest: Mapping[str, str], pins: Mapping[str, Sequence[str]]
) -> tuple[list[str], list[str]]:
    """`(what is behind or unread, what is only worth saying)`, a line each. `latest` has
    each runtime's newest settled release, and `pins` each project's `image:tag`
    references."""
    wrong, said = [], []
    for machine in machines:
        if machine.state == "off":
            said.append(f"{machine.host}: off, so not read")
            wrong += [f"{machine.host}: {line}" for line in machine.left]
            continue
        if machine.state:
            about = f" about {', '.join(machine.silent)}" if machine.silent else ""
            wrong.append(f"{machine.host}: on, and did not answer{about}")
        if machine.absent:
            said.append(f"{machine.host}: no {', '.join(machine.absent)} installed")
        for runtime in ASKED:
            here = getattr(machine, runtime)
            if here:
                old, line = _runtime(runtime, here, latest.get(runtime, ""))
                (wrong if old else said).append(f"{machine.host}: {line}")
        wrong += [f"{machine.host}: {line}" for line in machine.left]
        said += [f"{machine.host}: {line}" for line in machine.held]
        for project, image in machine.running:
            newer = outdated(image, pins.get(project, ()))
            if newer:
                wrong.append(f"{machine.host}: {project} runs {image}, its file says {newer}")
    return wrong, said


def outdated(image: str, pinned: Sequence[str]) -> str:
    services = [service_majors.Service(*service_majors.split_image(ref), "") for ref in pinned]
    return service_majors.outdated(image, services)
