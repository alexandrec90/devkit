#!/usr/bin/env python3
"""How long each library a project depends on has been behind its newest release.

Counting Dependabot's merged PRs said nothing of a library no PR was ever opened for:
ibkr_trader read as current with sixteen of its direct Python dependencies behind, one with
an open security alert, because its updater failed on a path dependency and said so nowhere
(2026-12-27). So this reads the result instead of the updater: the version the lock holds,
against the releases its registry lists, whatever the reason nothing moved it.

- **Direct dependencies only**, of `uv.lock` and `package-lock.json`, each workspace
  member's included: what the project chose. The rest move with them, and an alert covers
  one that cannot wait. What a project pins outside a lock (an action, a hook, a tool a
  command installs) is `release_pins`' to find and read here the same way.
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
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import node_toolchain
import service_majors

# The last is a repository whose releases are the versions: an action's or a hook's.
UV, NPM, NUGET, GITHUB = "uv", "npm", "nuget", "github"
# A repository whose release tags are no plain version (`v2.56.1.windows.2`, `b13269`), each
# compared with the tags of its own shape; Rust's registry; and a runtime's own downloads.
DOWNLOAD, CRATES, RUNTIME = "download", "crates", "runtime"
# How far back a repository's releases are read, in pages of a hundred: past `SETTLE`, which
# one that releases several times a day fills five pages before.
DOWNLOADS_BACK = _dt.timedelta(days=35)
DOWNLOAD_PAGES = 12
LOCKS = {"uv.lock": UV, "package-lock.json": NPM}
SETTLE = _dt.timedelta(days=21)
HELD_LIMIT = _dt.timedelta(days=180)
# Packages asked per fix pass, side by side, and how long an answer stands.
LOOKUPS = 120
FETCHES = 8
ASK_EVERY = _dt.timedelta(hours=24)
# An answer older than this no longer says that a library is current.
UNREAD_AFTER = _dt.timedelta(days=7)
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
    that depend on it, each with the extra that does, "" for none. `partial` is one pinned
    by hand, where `7` runs every 7.x and only an 8 is newer."""

    ecosystem: str
    name: str
    version: str
    path: str
    holders: tuple[tuple[str, str], ...] = ()
    partial: bool = False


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


def _alike(there: str, library: Library) -> bool:
    return service_majors.skeleton(there) == service_majors.skeleton(library.version)


def _rank(ecosystem: str, version: str) -> tuple:
    return service_majors.numbers(version) if ecosystem == DOWNLOAD else key(version)


def newer(there: str, library: Library) -> bool:
    """Whether the release `there` is one `library` does not run."""
    if library.ecosystem == DOWNLOAD:
        ahead = _rank(DOWNLOAD, there) > _rank(DOWNLOAD, library.version)
        return ahead and _alike(there, library)
    if not library.partial:
        return key(there) > key(library.version)
    here = [int(n) for n in library.version.split(".")]
    padded = [*key(there)[0], *[0] * len(here)][: len(here)]
    return padded > here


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


def uv_members(text: str) -> list[str]:
    """The directories of the project's own packages a `uv.lock` holds, "." for the root.
    One outside it (`../data-lake`) is another project's to move."""
    sources = [package.get("source", {}) for package in tomllib.loads(text).get("package", [])]
    kinds = ("editable", "virtual", "directory")
    found = {source[kind] for source in sources for kind in kinds if kind in source}
    return sorted(
        where for where in found if not where.startswith(("..", "/")) and ":" not in where
    )


def uv_libraries(path: str, text: str) -> list[Library]:
    """The direct dependencies a `uv.lock` holds from a registry, each at its newest: a lock
    forked by Python version holds several."""
    members = set(uv_members(text))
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
        elif members & {source.get(kind) for kind in ("editable", "virtual", "directory")}:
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


def members(path: str, text: str) -> list[str]:
    """The directories whose manifests a lock answers for, relative to its own: a
    `package.json` below a lock that does not list it is in no lock at all."""
    if LOCKS[PurePosixPath(path).name] == UV:
        return uv_members(text)
    packages = json.loads(text).get("packages", {})
    return sorted(where or "." for where in packages if "node_modules/" not in where)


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


def _github(document: Iterable[Mapping]) -> dict:
    """A repository's releases, less drafts, prereleases and what else it publishes under
    another kind of tag. ValueError for none: tags alone carry no day."""
    releases = {
        release["tag_name"]: release["published_at"][:10]
        for release in document
        if not (release.get("draft") or release.get("prerelease"))
        and _STABLE.fullmatch(release["tag_name"])
    }
    if not releases:
        raise ValueError("no release with a version")
    return {"releases": releases, "requires": []}


def _nuget(document: Mapping, fetch: Callable[[str], Any]) -> dict:
    """NuGet's answer, whose longer histories come a page at a time."""
    entries = [
        item["catalogEntry"]
        for page in document["items"]
        for item in (page.get("items") or fetch(page["@id"])["items"])
    ]
    releases = {
        entry["version"]: entry["published"][:10]
        for entry in entries
        if entry.get("listed", True) and _STABLE.fullmatch(entry["version"])
    }
    return {"releases": releases, "requires": []}


def _downloads(document: list[Mapping], url: str, fetch: Callable[[str], Any]) -> dict:
    """A repository's releases whatever their tags look like, the newest of each shape and
    day. One marked a prerelease counts where its tag does not say so: llama.cpp marks every
    build one, and a tag that does say so has a shape of its own."""
    days: dict[tuple[str, str], str] = {}
    newest = document[0]["published_at"][:10] if document else ""
    for page in range(2, DOWNLOAD_PAGES + 2):
        for release in document:
            tag = release["tag_name"]
            if not release.get("draft"):
                slot = service_majors.skeleton(tag), release["published_at"][:10]
                days[slot] = max(days.get(slot, tag), tag, key=service_majors.numbers)
        oldest = min((day for _, day in days), default=newest)
        read = _dt.date.fromisoformat(newest) - _dt.date.fromisoformat(oldest) if days else None
        if len(document) < 100 or (read is not None and read >= DOWNLOADS_BACK):
            break
        document = fetch(f"{url}&page={page}")
    return {"releases": {tag: day for (_, day), tag in days.items()}, "requires": []}


def _crates(document: Mapping) -> dict:
    releases = {
        one["num"]: one["created_at"][:10]
        for one in document["versions"]
        if not one.get("yanked") and _STABLE.fullmatch(one["num"])
    }
    return {"releases": releases, "requires": []}


def _runtime(document: Iterable[Mapping]) -> dict:
    """The long-term releases of nodejs.org's index, or each cycle's newest in
    endoflife.date's list."""
    releases = {
        one["latest"]: one["latestReleaseDate"]
        for one in document
        if _STABLE.fullmatch(str(one.get("latest", "")))
    } or {one["version"].removeprefix("v"): one["date"] for one in document if one.get("lts")}
    if not releases:
        raise ValueError("no release")
    return {"releases": releases, "requires": []}


RUNTIME_FEEDS = {
    "node": "https://nodejs.org/dist/index.json",
    "python": "https://endoflife.date/api/python.json",
}


def ask(ecosystem: str, name: str, python: str, get: service_majors.Get) -> dict | None:
    """A package's newest releases and what its latest requires; None with no answer."""
    quoted = urllib.parse.quote(name, safe="@" if ecosystem == NPM else "/")
    released = f"https://api.github.com/repos/{quoted}/releases?per_page=100"
    urls = {
        UV: f"https://pypi.org/pypi/{quoted}/json",
        NPM: f"https://registry.npmjs.org/{quoted}",
        NUGET: f"https://api.nuget.org/v3/registration5-gz-semver2/{quoted.lower()}/index.json",
        GITHUB: released,
        DOWNLOAD: released,
        CRATES: f"https://crates.io/api/v1/crates/{quoted}",
        RUNTIME: RUNTIME_FEEDS.get(name, ""),
    }

    def fetch(url: str) -> Any:
        # Compressed: vite's whole history took 37 seconds without it.
        status, _headers, body = get(url, {"Accept-Encoding": "gzip"})
        if status != 200:
            raise ValueError(f"{url}: {status}")
        return json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)

    readers: dict[str, Callable[[Any], dict]] = {
        UV: lambda said: _pypi(said, python),
        NPM: _npm,
        NUGET: lambda said: _nuget(said, fetch),
        GITHUB: _github,
        DOWNLOAD: lambda said: _downloads(said, released, fetch),
        CRATES: _crates,
        RUNTIME: _runtime,
    }
    try:
        answer = readers[ecosystem](fetch(urls[ecosystem]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if ecosystem == DOWNLOAD:  # one a day of each shape already, and no order across them
        return answer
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

    def _older(self, slot: str, limit: _dt.timedelta) -> bool:
        """Whether an answer is older than `limit`, or there is none."""
        try:
            asked = _dt.datetime.fromisoformat(self.known[slot]["asked"])
        except (KeyError, ValueError):
            return True
        return self.now - asked >= limit

    def learn(self, packages: Iterable[tuple[str, str]]) -> None:
        """Ask about each `(ecosystem, name)` whose answer is a day old. One that does not
        answer keeps its last, and is asked again next pass."""
        asked = dict.fromkeys(packages)
        due = [p for p in asked if self._older(" ".join(p), ASK_EVERY)][: self.left]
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
        return {v: day for v, day in releases.items() if newer(v, library) and day <= by}

    def standings(self, found: Iterable[Library]) -> list[tuple[Library, Standing | None]]:
        """Each library with its `Standing`, None where a registry has not answered yet, or
        not for `UNREAD_AFTER`."""
        listed = list(found)
        self.learn((library.ecosystem, library.name) for library in listed)
        slots = {lib: f"{lib.ecosystem} {lib.name}" for lib in listed}
        known = [lib for lib in listed if not self._older(slots[lib], UNREAD_AFTER)]
        # Whoever could hold back one that is behind is asked too, and nobody else.
        behind = [library for library in known if self._settled(library)]
        self.learn((lib.ecosystem, holder) for lib in behind for holder, _ in lib.holders)
        return [(lib, self._standing(lib) if lib in known else None) for lib in listed]

    def _unsettled(self, library: Library) -> Standing | None:
        """What nothing newer means: current, or unread for a download whose project has no
        release named as this one is."""
        releases = self.known[f"{library.ecosystem} {library.name}"]["releases"]
        read = library.ecosystem != DOWNLOAD or any(_alike(tag, library) for tag in releases)
        return Standing() if read else None

    def _standing(self, library: Library) -> Standing | None:
        settled = self._settled(library)
        if not settled:
            return self._unsettled(library)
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
        newest = max(left, key=lambda version: _rank(library.ecosystem, version))
        return Standing(newest, min(left.values()), "" if free else held_by)

    def overdue(self, standing: Standing) -> bool:
        """Whether a held library has been held for longer than `HELD_LIMIT`."""
        return standing.since < (self.now - HELD_LIMIT).date().isoformat()
