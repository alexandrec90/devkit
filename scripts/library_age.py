#!/usr/bin/env python3
"""How long each library a project depends on has been behind its newest release.

Counting Dependabot's merged PRs said nothing of a library no PR was ever opened for:
ibkr_trader read as current with sixteen of its direct Python dependencies behind, one with
an open security alert, because its updater failed on a path dependency and said so nowhere
(2026-12-27). So this reads the result instead of the updater: the version the lock holds,
against the releases its registry lists, whatever the reason nothing moved it.

- **Direct dependencies only**, of `uv.lock` and `package-lock.json`: what the project
  chose. The rest move with them, and an alert covers one that cannot wait.
- **A release counts once it has been out for `SETTLE`**: Dependabot runs weekly, and what
  a new version breaks is a fixer's to repair.
- **A cap of the project's own is no excuse; one of somebody else's is, for `HELD_LIMIT`.**
  Where the newest release of a library that depends on this one refuses every newer
  version, it is held and says by what. Past the limit it is a gap like any other: an
  upstream that has not followed in half a year is one to replace.

Registries are asked anonymously, each package once a day and `LOOKUPS` per pass.
`update_coverage` is the caller. Tested in `tests/test_library_age.py`.
"""

from __future__ import annotations

import datetime as _dt
import gzip
import json
import re
import sys
import tomllib
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import node_toolchain
import service_majors

UV, NPM = "uv", "npm"
LOCKS = {"uv.lock": UV, "package-lock.json": NPM}
SETTLE = _dt.timedelta(days=21)
HELD_LIMIT = _dt.timedelta(days=180)
# Packages asked per fix pass, side by side, and how long an answer stands.
LOOKUPS = 120
FETCHES = 8
ASK_EVERY = _dt.timedelta(hours=24)
# Releases kept of one package: a daily one has some two months in as many.
KEPT = 40
_STABLE = re.compile(r"v?(\d+(?:\.\d+)*)(?:\.post(\d+))?(?:\+[\w.]+)?")
_CLAUSE = re.compile(r"(===|==|~=|!=|<=|>=|<|>)\s*(\d+(?:\.\d+)*)(\.\*)?")
_REQUIREMENT = re.compile(r"\s*([\w.-]+)\s*(?:\[[^\]]*\])?\s*([^;]*)(?:;(.*))?")
_EXTRA = re.compile(r"extra\s*==\s*['\"]([^'\"]+)['\"]")
_PYTHON_FLOOR = re.compile(r">=?\s*(\d+\.\d+)")

Key = tuple[tuple[int, ...], int, int]


@dataclass(frozen=True)
class Library:
    """One direct dependency as a lock holds it. `holders` are the other locked packages
    that depend on it, each with the extra that does, "" for none."""

    ecosystem: str
    name: str
    version: str
    path: str
    holders: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Standing:
    """What the registry says of a library: `target` is the newest settled release, "" when
    the lock has it, `since` the day the first one it lacks came out, and `held_by` the
    package whose own newest release refuses them all."""

    target: str = ""
    since: str = ""
    held_by: str = ""


# --- versions ------------------------------------------------------------------------


def key(version: str) -> Key:
    """Sorts versions as PEP 440 and semver do, a prerelease before its release."""
    stable = _STABLE.fullmatch(version)
    led = re.match(r"v?(\d+(?:\.\d+)*)", version)
    numbers = [int(n) for n in led[1].split(".")] if led else []
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers), int(stable is not None), int((stable and stable[2]) or 0)


def _clause_allows(version: tuple[int, ...], clause: tuple[str, str, str]) -> bool:
    operator, raw, wild = clause
    named = tuple(int(n) for n in raw.split("."))
    bound = key(raw)[0]
    if operator == "~=":
        same = _clause_allows(version, ("==", ".".join(raw.split(".")[:-1]), ".*"))
        return version >= bound and same
    if wild:
        padded = (*version, *[0] * len(named))[: len(named)]
        return (padded == named) is (operator != "!=")
    return {
        "==": version == bound,
        "===": version == bound,
        "!=": version != bound,
        "<": version < bound,
        "<=": version <= bound,
        ">": version > bound,
        ">=": version >= bound,
    }[operator]


def allows(ecosystem: str, spec: str, version: str) -> bool:
    """Whether a requirement admits `version`. One this cannot read admits it: calling a
    library held on a guess would hide that it is behind."""
    if ecosystem == NPM:
        parsed = node_toolchain.parse_version(version)
        try:
            return parsed is None or node_toolchain.satisfies(parsed, spec)
        except ValueError:
            return True
    numbers = key(version)[0]
    return all(_clause_allows(numbers, clause) for clause in _CLAUSE.findall(spec))


def specs_on(requires: Iterable[str], name: str, extra: str) -> list[str]:
    """What `requires` asks of `name`, always or for `extra`: one per environment."""
    found = []
    for line in requires:
        parsed = _REQUIREMENT.fullmatch(line)
        if parsed is None or normal(parsed[1]) != name:
            continue
        needs = _EXTRA.search(parsed[3] or "")
        if needs is None or normal(needs[1]) == normal(extra):
            found.append(parsed[2].strip(" ()"))
    return found


# --- what a project locks ------------------------------------------------------------


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _uv_needs(package: Mapping) -> Iterator[tuple[str, str]]:
    """`(dependency, the extra that brings it)` of one `[[package]]`."""
    for dep in package.get("dependencies", []):
        yield dep["name"], ""
    for table in ("optional-dependencies", "dev-dependencies"):
        for extra, deps in package.get(table, {}).items():
            for dep in deps:
                yield dep["name"], extra


def uv_libraries(path: str, text: str) -> list[Library]:
    """The direct dependencies a `uv.lock` holds from a registry, each at its newest: a lock
    forked by Python version holds several."""
    packages = tomllib.loads(text).get("package", [])
    versions: dict[str, str] = {}
    holders: dict[str, set[tuple[str, str]]] = {}
    direct: set[str] = set()
    for package in packages:
        name, source = package["name"], package.get("source", {})
        if "registry" in source:
            versions[name] = max(versions.get(name, ""), package.get("version", ""), key=key)
            for needed, extra in _uv_needs(package):
                holders.setdefault(needed, set()).add((name, extra))
        elif "." in (source.get("editable"), source.get("virtual")):
            direct |= {needed for needed, _ in _uv_needs(package)}
    return [
        Library(UV, name, versions[name], path, tuple(sorted(holders.get(name, ()))))
        for name in sorted(direct & versions.keys())
    ]


def npm_libraries(path: str, text: str) -> list[Library]:
    """The direct dependencies a `package-lock.json` holds from the registry, its
    workspaces' included. Only a peer dependency holds one back: npm nests the others."""
    packages = json.loads(text).get("packages", {})
    direct: set[str] = set()
    holders: dict[str, set[tuple[str, str]]] = {}
    for where, package in packages.items():
        if "node_modules/" not in where:
            kinds = ("dependencies", "devDependencies", "optionalDependencies")
            direct |= {name for kind in kinds for name in package.get(kind, {})}
            continue
        optional = package.get("peerDependenciesMeta", {})
        name = where.rpartition("node_modules/")[2]
        for peer in package.get("peerDependencies", {}):
            if not optional.get(peer, {}).get("optional"):
                holders.setdefault(peer, set()).add((name, ""))
    found = []
    for name in sorted(direct):
        held = packages.get(f"node_modules/{name}", {})
        if held.get("version") and not held.get("link"):
            by = tuple(sorted(holders.get(name, ())))
            found.append(Library(NPM, held.get("name", name), held["version"], path, by))
    return found


def is_lock(path: str) -> bool:
    return PurePosixPath(path).name in LOCKS


def libraries(files: Mapping[str, str]) -> list[Library]:
    """Every direct dependency the locks in `files` hold; ValueError for one that will not
    parse."""
    found: list[Library] = []
    for path in sorted(files):
        ecosystem = LOCKS.get(PurePosixPath(path).name)
        if ecosystem:
            read = uv_libraries if ecosystem == UV else npm_libraries
            found += read(path, files[path])
    return found


def declares(path: str, text: str) -> bool:
    """Whether a manifest asks for a library, so that one with no lock beside it is known
    to be unread rather than taken for a project with none."""
    if PurePosixPath(path).name != "pyproject.toml":
        return True
    parsed = tomllib.loads(text)
    project = parsed.get("project", {})
    return bool(
        project.get("dependencies")
        or project.get("optional-dependencies")
        or parsed.get("dependency-groups")
    )


# --- the registries ------------------------------------------------------------------


def _pypi(document: Mapping, python: str) -> dict:
    """PyPI's answer as `releases` a Python as new as `python` can install, and `requires`."""
    releases = {}
    for version, uploads in document.get("releases", {}).items():
        live = [upload for upload in uploads if not upload.get("yanked")]
        if not live or not _STABLE.fullmatch(version):
            continue
        floor = _PYTHON_FLOOR.search(live[0].get("requires_python") or "")
        if floor is None or not python or key(floor[1]) <= key(python):
            releases[version] = min(upload["upload_time_iso_8601"] for upload in live)[:10]
    return {"releases": releases, "requires": document["info"].get("requires_dist") or []}


def _npm(document: Mapping) -> dict:
    """npm's answer, less what its `latest` tag has not reached and what was withdrawn."""
    latest = document["dist-tags"]["latest"]
    times = document.get("time", {})
    releases = {
        version: times[version][:10]
        for version, about in document.get("versions", {}).items()
        if version in times
        and "deprecated" not in about
        and re.fullmatch(r"\d+\.\d+\.\d+", version)
        and key(version) <= key(latest)
    }
    peers = document["versions"].get(latest, {}).get("peerDependencies", {})
    return {"releases": releases, "requires": peers}


def ask(ecosystem: str, name: str, python: str, get: service_majors.Get) -> dict | None:
    """A package's newest releases and what its latest requires; None with no answer."""
    if ecosystem == UV:
        url = f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json"
    else:
        url = f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
    try:
        # Compressed: vite's whole history took 37 seconds without it.
        status, _headers, body = get(url, {"Accept-Encoding": "gzip"})
        if status != 200:
            return None
        document = json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)
        answer = _pypi(document, python) if ecosystem == UV else _npm(document)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    kept = sorted(answer["releases"], key=key, reverse=True)[:KEPT]
    return {**answer, "releases": {version: answer["releases"][version] for version in kept}}


class Libraries:
    """`Standing` for each library, over the answers kept in `state["libraries"]`. `python`
    is the newest runtime a project is asked to be on: a release needing a newer one is
    not out yet."""

    def __init__(
        self,
        state: dict,
        now: _dt.datetime,
        get: service_majors.Get = service_majors.http_get,
        lookups: int = LOOKUPS,
    ):
        self.known: dict[str, dict] = state.setdefault("libraries", {})
        self.python = str((state.get("newest") or {}).get("python", ""))
        self.now, self.get, self.left = now, get, lookups

    def _due(self, slot: str) -> bool:
        try:
            asked = _dt.datetime.fromisoformat(self.known[slot]["asked"])
        except (KeyError, ValueError):
            return True
        return self.now - asked >= ASK_EVERY

    def learn(self, packages: Iterable[tuple[str, str]]) -> None:
        """Ask about each `(ecosystem, name)` whose answer is a day old. One that does not
        answer keeps its last, and is asked again next pass."""
        due = [p for p in dict.fromkeys(packages) if self._due(" ".join(p))][: self.left]
        self.left -= len(due)
        with ThreadPoolExecutor(FETCHES) as pool:
            answers = pool.map(lambda p: ask(p[0], p[1], self.python, self.get), due)
        for package, answer in zip(due, answers, strict=True):
            if answer is not None:
                self.known[" ".join(package)] = {**answer, "asked": self.now.isoformat()}

    def _settled(self, library: Library) -> dict[str, str]:
        """The releases newer than the locked one that have been out for `SETTLE`."""
        by = (self.now - SETTLE).date().isoformat()
        releases = self.known[f"{library.ecosystem} {library.name}"]["releases"]
        here = key(library.version)
        return {v: day for v, day in releases.items() if key(v) > here and day <= by}

    def standings(self, found: Iterable[Library]) -> list[tuple[Library, Standing | None]]:
        """Each library with its `Standing`, None where a registry has not answered yet."""
        listed = list(found)
        self.learn((library.ecosystem, library.name) for library in listed)
        known = [lib for lib in listed if f"{lib.ecosystem} {lib.name}" in self.known]
        # Whoever could hold back one that is behind is asked too, and nobody else.
        behind = [library for library in known if self._settled(library)]
        self.learn((lib.ecosystem, holder) for lib in behind for holder, _ in lib.holders)
        return [(lib, self._standing(lib) if lib in known else None) for lib in listed]

    def _standing(self, library: Library) -> Standing | None:
        settled = self._settled(library)
        if not settled:
            return Standing()
        free, held_by = dict(settled), ""
        for holder, extra in library.holders:
            answer = self.known.get(f"{library.ecosystem} {holder}")
            if answer is None:
                return None
            requires = answer["requires"]
            if library.ecosystem == NPM:
                specs = [requires[library.name]] if library.name in requires else []
            else:
                specs = specs_on(requires, library.name, extra)
            if specs:
                before = len(free)
                free = {
                    v: day
                    for v, day in free.items()
                    if any(allows(library.ecosystem, spec, v) for spec in specs)
                }
                held_by = holder if len(free) < before else held_by
        left = free or settled
        return Standing(max(left, key=key), min(left.values()), "" if free else held_by)

    def overdue(self, standing: Standing) -> bool:
        """Whether a held library has been held for longer than `HELD_LIMIT`."""
        return standing.since < (self.now - HELD_LIMIT).date().isoformat()
