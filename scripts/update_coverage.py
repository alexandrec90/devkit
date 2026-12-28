#!/usr/bin/env python3
"""What no updater moves in a project, as a failure the fix pass sends a fixer at.

The owner's call, 2026-12-23: every library, framework and runtime is kept current
everywhere by the tasks, and what an update breaks is a fixer's. Dependabot does that for
each manifest its config names. Three things sat outside it and said nothing:

- **A pinned runtime.** `.nvmrc` and the Python minor are pinned in several files that
  only work moved together with the lock, so Dependabot is told to leave them and nobody
  else was told to take them: nearly every project was on Python 3.12 with 3.14 a year old.
- **A manifest the config does not name.** roguelike's `package.json` had no npm entry,
  and no project had one for its pre-commit revs, which Dependabot reads since 2026-03.
- **A compose service's major** (`service_majors.py`), whose data has to be carried across.
  One service at a time, and only in a project with neither of the others: its session
  moves live data, and does nothing else.

All are read off `origin/<base>` and become one `fix_plan.DEPENDABOT` failure per project
(`failure`), so the plan, the ledger and the daily cap treat it like any other. It is made
only for a project with no alert and no failing update job (`fix_dependabot.collect`): a
security bump never waits on a runtime migration.

**A release counts once it has settled** (`SETTLE`): Node a month after it becomes a
long-term release, Python half a year after its first, when the libraries have wheels.
The dates are endoflife.date's; with no answer the last ones read stand.

**Not covered, on purpose:** a language floor such as `requires-python`, which says what
the code needs rather than what it runs on.

`STATE` keeps when each gap was first seen and when each project was last read, which is
what `--measure` reports for `checks/runtimes-stay-current.toml`. It holds the projects
checked out on this PC; `--measure` reads the owner's others off GitHub (`every_project`).
Tested in `tests/test_update_coverage.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_plan
import gate_evidence
import node_toolchain
import project_dependabot
import project_registry
import service_majors
import utf8_console

REPO_ROOT = Path(__file__).resolve().parents[1]
STATE = REPO_ROOT / "logs" / "update-coverage.json"
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# How far back `landing` counts merged updates: Dependabot's schedules are weekly.
LANDED_WITHIN = _dt.timedelta(days=14)
# A repository nobody registered with devkit is a project while it was pushed to this lately.
ACTIVE_WITHIN = _dt.timedelta(days=90)
# How many of one project's files are asked of GitHub at once.
FETCHES = 8
FEED = "https://endoflife.date/api/{}.json"
FEED_TIMEOUT = 20
NODE, PYTHON = "node", "python"
# Each runtime's feed, and which of a release's dates starts its `SETTLE` clock: Node's odd
# majors never become long-term releases, so theirs is `False` and they are never offered.
FEEDS = {NODE: ("nodejs", "lts"), PYTHON: ("python", "releaseDate")}
SETTLE = {NODE: _dt.timedelta(days=30), PYTHON: _dt.timedelta(days=180)}
# How long a feed's answer stands before it is asked again: the pass runs every half hour.
FEED_EVERY = _dt.timedelta(hours=24)
# A record older than this is a pass that stopped reading, not a project that is current.
STALE_AFTER = _dt.timedelta(days=3)

# Whose files these are is not this project's to update: fixtures, and what devkit renders.
SKIPPED_PARTS = frozenset({"node_modules", "templates", "tests", "test", "fixtures", "vendor"})
PRE_COMMIT = ".pre-commit-config.yaml"
WORKFLOWS = ".github/workflows/"
# `(what the finding calls it, the file's name, the ecosystems that answer for it, whether
# an entry on a parent directory does too)`, the first name match winning.
MANIFESTS = (
    ("npm", re.compile(r"package\.json"), frozenset({"npm", "bun"}), True),
    ("uv", re.compile(r"pyproject\.toml|requirements[\w.-]*\.txt"), frozenset({"uv", "pip"}), True),
    ("nuget", re.compile(r".+\.csproj"), frozenset({"nuget"}), True),
    ("cargo", re.compile(r"Cargo\.toml"), frozenset({"cargo"}), True),
    ("gomod", re.compile(r"go\.mod"), frozenset({"gomod"}), True),
    ("docker", re.compile(r"Dockerfile|.+\.Dockerfile"), frozenset({"docker"}), False),
    ("docker-compose", service_majors.COMPOSE, frozenset({"docker-compose"}), False),
    ("pre-commit", re.compile(re.escape(PRE_COMMIT)), frozenset({"pre-commit"}), False),
)
_COMPOSE_PATH = re.compile(r"(?:.*/)?" + service_majors.COMPOSE.pattern)
# Where a runtime is pinned: the file, then the pin in it.
PINS = (
    (NODE, re.compile(r"(?:.*/)?\.(?:nvmrc|node-version)"), re.compile(r"\A\s*v?(\d+)")),
    (NODE, re.compile(r"(?:.*/)?Dockerfile"), re.compile(r"^FROM\s+node:(\d+)", re.M | re.I)),
    (NODE, _COMPOSE_PATH, re.compile(r"^\s*image:\s*['\"]?node:(\d+)", re.M)),
    (PYTHON, _COMPOSE_PATH, re.compile(r"^\s*image:\s*['\"]?python:(\d+\.\d+)", re.M)),
    (
        NODE,
        re.compile(re.escape(WORKFLOWS) + r"[^/]+\.ya?ml"),
        re.compile(r"^\s*node-version:\s*['\"]?(\d+)", re.M),
    ),
    (PYTHON, re.compile(r"(?:.*/)?\.python-version"), re.compile(r"\A\s*(\d+\.\d+)")),
    (
        PYTHON,
        re.compile(r"\.devkit\.toml"),
        re.compile(r"^\[python\][^\[]*?^version\s*=\s*['\"](\d+\.\d+)", re.M | re.S),
    ),
    (
        PYTHON,
        re.compile(r"(?:.*/)?Dockerfile"),
        re.compile(r"^FROM\s+python:(\d+\.\d+)", re.M | re.I),
    ),
    (
        PYTHON,
        re.compile(re.escape(WORKFLOWS) + r"[^/]+\.ya?ml"),
        re.compile(r"^\s*python-version:\s*['\"]?(\d+\.\d+)", re.M),
    ),
)
_REMOTE_HOOK = re.compile(r"^\s*-\s*repo:\s*['\"]?https?://(?!\S*/devkit['\"]?\s*$)", re.M)
_ENTRY = re.compile(
    rf"(?:{re.escape(fix_plan.RUNTIME_ENTRY)}(\w+) \S+ -> (\S+)"
    rf"|{re.escape(fix_plan.SERVICE_ENTRY)}(\S+) \S+ -> (\S+)"
    rf"|{re.escape(fix_plan.UNCOVERED_ENTRY)}(\S+) in .+)"
)

Git = Callable[..., object]
Opener = Callable[[str], bytes]


@dataclass(frozen=True)
class Gap:
    """One thing nothing updates. `entry` is what the signature says of it, `key` the part
    that outlives a newer release, and `where` the files a fixer has to change."""

    key: str
    entry: str
    where: tuple[str, ...]


# --- what is out ---------------------------------------------------------------------


def version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text))


def _date(raw: object) -> _dt.date | None:
    try:
        return _dt.date.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def newest(rows: object, runtime: str, today: _dt.date) -> str:
    """The newest cycle of `runtime` in its feed that has settled; "" when none has."""
    since = FEEDS[runtime][1]
    settled = [
        str(row.get("cycle", ""))
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and (began := _date(row.get(since))) is not None
        and began + SETTLE[runtime] <= today
    ]
    return max(settled, key=version, default="")


def fetch(url: str) -> bytes:
    """GET `url`, one of `FEED`'s."""
    request = urllib.request.Request(url, headers={"User-Agent": "devkit-update-coverage"})
    with urllib.request.urlopen(request, timeout=FEED_TIMEOUT) as response:
        return response.read()


def releases(state: dict, now: _dt.datetime, opener: Opener = fetch) -> dict[str, str]:
    """`runtime -> its newest settled release`, asked at most every `FEED_EVERY` and kept
    in `state`. A feed that does not answer leaves what was last read of it."""
    known = {k: v for k, v in (state.get("newest") or {}).items() if k in FEEDS and v}
    asked = _moment(state.get("asked"))
    if len(known) == len(FEEDS) and asked is not None and now - asked < FEED_EVERY:
        return known
    answered = 0
    for runtime, (product, _since) in FEEDS.items():
        try:
            found = newest(json.loads(opener(FEED.format(product))), runtime, now.date())
        except (OSError, ValueError):
            continue
        if found:
            known[runtime] = found
            answered += 1
    state["newest"] = known
    if answered == len(FEEDS):
        state["asked"] = now.isoformat()
    return known


# --- what a project has --------------------------------------------------------------


def _ours(path: str) -> bool:
    return not SKIPPED_PARTS & set(PurePosixPath(path).parts[:-1])


def _directory(path: str) -> str:
    return PurePosixPath("/" + path.strip().lstrip("/")).as_posix()


def _manifest(path: str) -> tuple[str, frozenset[str], bool] | None:
    for name, shape, answers, inherits in MANIFESTS:
        if shape.fullmatch(PurePosixPath(path).name):
            return name, answers, inherits
    return None


def wanted(path: str) -> bool:
    """Whether `gaps` reads this file: a pin's, or a manifest's."""
    if not _ours(path):
        return False
    return _manifest(path) is not None or any(where.fullmatch(path) for _, where, _ in PINS)


def declares(name: str, text: str) -> bool:
    """Whether a manifest holds anything an updater could move: a `package.json` that is
    only scripts, or a pre-commit config of local hooks and devkit's own (whose rev the
    adoption moves), holds nothing."""
    if name == "npm":
        try:
            parsed = json.loads(text)
        except ValueError:
            return False
        kinds = ("dependencies", "devDependencies", "optionalDependencies")
        return isinstance(parsed, dict) and any(parsed.get(kind) for kind in kinds)
    if name == "pre-commit":
        return _REMOTE_HOOK.search(text) is not None
    if name == "docker":
        return re.search(r"^FROM\s+\S+[:@]", text, re.M | re.I) is not None
    if name == "docker-compose":
        return bool(service_majors.services({"compose.yaml": text}))
    return True


def covered(
    directory: str, answers: frozenset[str], inherits: bool, entries: Iterable[tuple[str, str]]
) -> bool:
    """Whether a `dependabot.yml` entry reads a manifest in `directory`. An entry naming no
    single directory (`directories:`) is taken to: which it covers is not known here."""
    here = PurePosixPath(directory)
    for ecosystem, where in entries:
        if ecosystem not in answers:
            continue
        at = PurePosixPath(_directory(where))
        if not where or at == here or (inherits and at in here.parents):
            return True
    return False


def uncovered(files: Mapping[str, str], config: str | None) -> list[Gap]:
    """The manifests no Dependabot entry reads. `config` None is a project with no
    `dependabot.yml`; one whose entries cannot be read says nothing."""
    entries = project_dependabot.update_entries(config) if config is not None else []
    if config is not None and not entries:
        return []
    found: dict[tuple[str, str], list[str]] = {}
    for path in sorted(files):
        manifest = _manifest(path) if _ours(path) else None
        if manifest is None:
            continue
        name, answers, inherits = manifest
        directory = _directory(str(PurePosixPath(path).parent))
        if declares(name, files[path]) and not covered(directory, answers, inherits, entries):
            found.setdefault((name, directory), []).append(path)
    return [
        Gap(f"{name} {where}", f"{fix_plan.UNCOVERED_ENTRY}{name} in {where}", tuple(paths))
        for (name, where), paths in sorted(found.items())
    ]


def old_pins(files: Mapping[str, str], runtime: str, target: str) -> dict[str, str]:
    """`path -> the oldest version of `runtime` it pins`, for each file with one below
    `target`."""
    shapes = [(where, pin) for name, where, pin in PINS if name == runtime]
    pins = {}
    for path, text in files.items():
        read = [pin for where, pin in shapes if _ours(path) and where.fullmatch(path)]
        old = [v for pin in read for v in pin.findall(text) if version(v) < version(target)]
        if old:
            pins[path] = min(old, key=version)
    return pins


def behind(files: Mapping[str, str], latest: Mapping[str, str]) -> list[Gap]:
    """The runtimes pinned below their newest settled release, one gap each, naming the
    oldest pin and every file that holds one."""
    found = []
    for runtime in FEEDS:
        target = latest.get(runtime, "")
        pins = old_pins(files, runtime, target) if target else {}
        if pins:
            oldest = min(pins.values(), key=version)
            entry = f"{fix_plan.RUNTIME_ENTRY}{runtime} {oldest} -> {target}"
            found.append(Gap(runtime, entry, tuple(sorted(pins))))
    return found


def _out(result: object) -> str | None:
    if getattr(result, "returncode", 1) != 0:
        return None
    return str(getattr(result, "stdout", "") or "")


def service_gaps(
    files: Mapping[str, str], config: str | None, majors: service_majors.Majors
) -> list[Gap]:
    """The first service with a newer major, alone, or nothing: one migration at a time."""
    for service in service_majors.services({p: files[p] for p in files if _ours(p)}, config):
        newer = majors.newer(service)
        if newer:
            old, new = service_majors.label(service.tag), service_majors.label(newer)
            entry = f"{fix_plan.SERVICE_ENTRY}{service.name} {old} -> {new}"
            where = f"{service.path}: {service.name}:{service.tag}, and {newer} is out"
            return [Gap(f"service {service.name}", entry, (where,))]
    return []


def read_gaps(
    git: Git, base: str, latest: Mapping[str, str], majors: service_majors.Majors | None = None
) -> list[Gap] | None:
    """`origin/<base>`'s gaps, a service's only where there is no other; None when git
    cannot show the tree or a file in it."""
    listed = _out(git("ls-tree", "-r", "--name-only", f"origin/{base}"))
    if not listed:
        return None
    paths = set(listed.splitlines())
    files = {}
    for path in sorted(p for p in paths if wanted(p)):
        text = _out(git("show", f"origin/{base}:{path}"))
        if text is None:
            return None
        files[path] = text
    config = None
    for name in (project_dependabot.DEPENDABOT_FILE, ".github/dependabot.yaml"):
        if name in paths:
            config = _out(git("show", f"origin/{base}:{name}"))
            if config is None:
                return None
            break
    found = behind(files, latest) + uncovered(files, config)
    return found if found or majors is None else service_gaps(files, config, majors)


def current_gaps(
    git: Git, base: str, latest: Mapping[str, str], majors: service_majors.Majors | None = None
) -> list[Gap] | None:
    """`read_gaps`, read again after a fetch when it found any: a tip from before the fix
    merged would send a second fixer at a gap already closed. A project with none is not
    fetched for, since the pass reads every project every half hour."""
    found = read_gaps(git, base, latest, majors)
    if not found:
        return found
    git("fetch", "--quiet", "origin", base)
    return read_gaps(git, base, latest, majors)


# --- what is already being done ------------------------------------------------------


def names(gap: Gap, pr: Mapping[str, object]) -> bool:
    """Whether an open PR says it closes `gap`: the runtime or service and its target, or
    the ecosystem and Dependabot, in its title or body."""
    text = f"{pr.get('title', '')} {pr.get('body', '')}".lower()
    parsed = _ENTRY.fullmatch(gap.entry)
    if parsed is None:
        return False
    runtime, version_, service, major, ecosystem = parsed.groups()
    words = (runtime or service, version_ or major) if not ecosystem else (ecosystem, "dependabot")
    return all(re.search(rf"(?<![\w.]){re.escape(w)}(?!\w|\.\d)", text) for w in words)


# --- the record ----------------------------------------------------------------------


def _moment(raw: object) -> _dt.datetime | None:
    try:
        when = _dt.datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.UTC)


def load(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def record(state: dict, project: str, gaps: Iterable[Gap], now: _dt.datetime) -> None:
    """Keep when each of `project`'s gaps was first seen, drop the closed ones, and say it
    was read: with no gap it would otherwise look like a project nothing read."""
    state.setdefault("checked", {})[project] = now.isoformat()
    seen = state.setdefault("projects", {})
    before = seen.get(project) or {}
    kept = {gap.key: before.get(gap.key) or now.isoformat() for gap in gaps}
    if kept:
        seen[project] = kept
    else:
        seen.pop(project, None)


# --- the failure ---------------------------------------------------------------------


def evidence_text(project: str, gaps: Iterable[Gap]) -> str:
    lines = [f"# What no updater moves in {project}", ""]
    for gap in gaps:
        lines += [f"- {gap.entry}", *(f"  - {path}" for path in gap.where)]
    return "\n".join([*lines, ""])


@dataclass(frozen=True)
class Source:
    """One project, and how to ask about it. `open_prs` answers None when it cannot say."""

    project: str
    base: str
    git: Git
    open_prs: Callable[[], list[dict] | None]
    # None asks no registry, so no service is read.
    majors: service_majors.Majors | None = None


def failure(source: Source, root: Path, state: dict, now: _dt.datetime) -> fix_plan.Failure | None:
    """The project's gaps no open PR says it closes, as one failure with its evidence on
    disk. Open PRs that cannot be read hold it for the next pass, as an alert's do."""
    project, base = source.project, source.base
    gaps = current_gaps(source.git, base, state.get("newest") or {}, source.majors)
    if gaps is None:
        return None
    record(state, project, gaps, now)
    prs = source.open_prs() if gaps else []
    if prs is None:
        return None
    left = [gap for gap in gaps if not any(names(gap, pr) for pr in prs)]
    if not left:
        return None
    made = fix_plan.Failure(
        kind=fix_plan.DEPENDABOT,
        project=project,
        number=0,
        title=f"{project} has {len(left)} thing(s) no updater moves",
        url="",
        base=base,
        workflow="update coverage",
        signature=tuple(gap.entry for gap in left),
    )
    where = root / gate_evidence.evidence_slot(made)
    where.mkdir(parents=True, exist_ok=True)
    (where / fix_plan.DEPENDABOT_EVIDENCE).write_text(
        evidence_text(project, left), encoding="utf-8"
    )
    return replace(made, evidence=str(where))


# --- every project the owner has ------------------------------------------------------


@dataclass(frozen=True)
class Hub:
    """GitHub, and whose repositories to ask it about."""

    owner: str
    ask: Callable[[Sequence[str]], str]

    def repositories(self) -> list[dict]:
        fields = "name,isArchived,isFork,pushedAt,defaultBranchRef"
        argv = ("gh", "repo", "list", self.owner, "--limit", "1000", "--json", fields)
        return json.loads(self.ask(argv))

    def git(self, project: str, base: str) -> Git:
        """The two `git` reads `read_gaps` makes, answered for a project not checked out.
        Listing the tree fetches the files it will ask for, side by side: one after the
        other, twenty projects took longer than the check may."""
        root, ref = f"repos/{self.owner}/{project}", quote(base, safe="")
        held: dict[str, str] = {}

        def text(path: str) -> str:
            raw = ("gh", "api", "-H", "Accept: application/vnd.github.raw+json")
            return self.ask((*raw, f"{root}/contents/{quote(path)}?ref={ref}"))

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            if args[0] == "show":
                path = args[1].partition(":")[2]
                return subprocess.CompletedProcess(args, 0, held.get(path) or text(path))
            tree = json.loads(self.ask(("gh", "api", f"{root}/git/trees/{ref}?recursive=1")))
            paths = [entry["path"] for entry in tree["tree"] if entry["type"] == "blob"]
            ahead = [path for path in paths if wanted(path)]
            with ThreadPoolExecutor(FETCHES) as pool:
                held.update(zip(ahead, pool.map(text, ahead), strict=True))
            # A tree GitHub cut short is one it did not show.
            return subprocess.CompletedProcess(args, int(tree["truncated"]), "\n".join(paths))

        return git


class EveryMajor(service_majors.Majors):
    """`Majors`, noting that an image's registry gave no answer: the record says so only
    for the projects on this PC."""

    unanswered = False

    def newer(self, service: service_majors.Service) -> str | None:
        found = super().newer(service)
        self.unanswered = self.unanswered or found is None
        return found


def live(repos: Iterable[dict], registered: Iterable[str], now: _dt.datetime) -> dict[str, str]:
    """Each project to keep current, with its default branch, "" when GitHub names none: the
    registered ones, and any repository that is no fork and was pushed to lately. An
    archived one is retired, registered or not."""
    found = dict.fromkeys(registered, "")
    for repo in repos:
        name, pushed = repo["name"], _moment(repo["pushedAt"])
        active = not repo["isFork"] and pushed is not None and now - pushed <= ACTIVE_WITHIN
        if repo["isArchived"]:
            found.pop(name, None)
        elif active or name in found:
            found[name] = (repo["defaultBranchRef"] or {}).get("name", "")
    return found


def every_project(
    state: dict, hub: Hub, registered: Iterable[str], majors: EveryMajor
) -> list[str]:
    """Make `state["projects"]` cover every project of the owner's and return those that
    could not be read. The fix pass records only what is checked out on its own PC, so a
    project that is not (radio, on the PC the check runs on) was behind and never named.
    One with no record from the last `STALE_AFTER` is read off GitHub here."""
    now = majors.now
    current = live(hub.repositories(), registered, now)
    recorded, checked = state.get("projects") or {}, state.get("checked") or {}
    state["projects"] = {name: gaps for name, gaps in recorded.items() if name in current}
    unread = []
    for name, base in sorted(current.items()):
        last = _moment(checked.get(name))
        if last is not None and now - last <= STALE_AFTER:
            continue
        majors.unanswered = False
        latest = state.get("newest") or {}
        gaps = read_gaps(hub.git(name, base), base, latest, majors) if base else None
        if gaps is not None:
            record(state, name, gaps, now)
        if gaps is None or (majors.unanswered and not gaps):
            unread.append(name)
    return unread


# --- the owner's check ---------------------------------------------------------------


def measure(
    state: Mapping[str, object], node: str, now: _dt.datetime, unread_projects: Sequence[str] = ()
) -> list[str]:
    """`checks/runtimes-stay-current.toml`'s readings. One that cannot be taken is left
    out, which the check reads as a fail: no Node, no feed ever read, or a record nothing
    has written for `STALE_AFTER`. A project that could not be read is not current."""
    lines = []
    latest = state.get("newest")
    target = latest.get(NODE, "") if isinstance(latest, dict) else ""
    if node and target:
        lines.append(f"  node {node} here, {target} is the newest settled release")
        lines.append(f"node_majors_behind = {max(0, version(target)[0] - version(node)[0])}")
    read = _moment(state.get("read"))
    if read is None or now - read > STALE_AFTER:
        return [*lines, "  the projects have not been read lately"]
    projects = state.get("projects")
    waits = [
        ((now - since).total_seconds() / 86400, f"{project}: {key}")
        for project, gaps in (projects.items() if isinstance(projects, dict) else ())
        for key, stamp in gaps.items()
        if (since := _moment(stamp)) is not None
    ]
    lines += [f"  {name}, {days:.1f} day(s)" for days, name in sorted(waits, reverse=True)]
    lines += [f"  {project}: could not be read" for project in unread_projects]
    unread = service_majors.unread(state, now)
    lines += [f"  {ref}: its registry has not answered" for ref in unread]
    worst = max((days for days, _ in waits), default=0)
    return [
        *lines,
        f"projects_all_current = {int(not waits and not unread_projects)}",
        f"days_behind = {worst:.1f}",
        f"images_unread = {len(unread)}",
    ]


def command_output(argv: Sequence[str]) -> str:
    """`argv`'s output. A failure raises with what the program said, so `acceptance.py` can
    tell GitHub's rate limit from a fault of the check's."""
    done = subprocess.run(
        list(argv),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        creationflags=NO_WINDOW,
    )
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(argv[:3])}: {done.stderr.strip() or done.returncode}")
    return done.stdout


def owner(ask: Callable[[Sequence[str]], str]) -> str:
    """Whose repository this one is, off its origin."""
    origin = ask(("git", "remote", "get-url", "origin")).strip()
    return re.split(r"[:/]", origin.removesuffix(".git"))[-2]


def landing(now: _dt.datetime, ask: Callable[[Sequence[str]], str]) -> list[str]:
    """Whether library updates land: how many of Dependabot's PRs merged in the last
    `LANDED_WITHIN`, across every repository of this one's owner, and how long the oldest
    still open has waited. One that broke its project stays open until a fixer repairs it,
    so a long wait is also a repair nobody made."""
    search = (
        *("gh", "search", "prs", "--author", "app/dependabot", "--owner", owner(ask)),
        *("--archived=false", "--limit", "200", "--json", "url,createdAt"),
    )
    since = (now - LANDED_WITHIN).date().isoformat()
    merged = json.loads(ask((*search, "--merged-at", f">={since}")))
    waits = [
        ((now - opened).total_seconds() / 86400, str(pull["url"]))
        for pull in json.loads(ask((*search, "--state", "open")))
        if (opened := _moment(pull["createdAt"])) is not None
    ]
    return [
        *(f"  {url}: open {days:.1f} day(s)" for days, url in sorted(waits, reverse=True)),
        f"updates_landed = {len(merged)}",
        f"updates_waiting_days = {max((days for days, _ in waits), default=0):.1f}",
    ]


def main(
    argv: Sequence[str] | None = None,
    path: Path = STATE,
    node: Callable[[], str] = node_toolchain.machine_version,
    opener: Opener = fetch,
    ask: Callable[[Sequence[str]], str] = command_output,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--measure", action="store_true", help="print the owner's check's readings")
    parser.add_argument("--state", type=Path, default=path, help="the record the fix pass keeps")
    args = parser.parse_args(argv)
    if not args.measure:
        parser.print_help()
        return 0
    now = _dt.datetime.now(_dt.UTC)
    state = load(args.state)
    # Read-only: the fix pass owns the record, and both may run at once.
    releases(state, now, opener)
    try:
        registered = project_registry.all_projects(REPO_ROOT)
        unread = every_project(state, Hub(owner(ask), ask), registered, EveryMajor(state, now))
        print("\n".join(measure(state, node(), now, unread)))
        print("\n".join(landing(now, ask)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"GitHub could not be read: {error}")
        return 1
    return 0


if __name__ == "__main__":
    utf8_console.pin()
    raise SystemExit(main())
