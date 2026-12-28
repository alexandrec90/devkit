#!/usr/bin/env python3
"""Which packages on a PC are named for a major that has been left behind.

winget calls `OpenJS.NodeJS.18` current at the last 18, which is how a PC sat on a Node out
of support while every reading said current. `fleet_versions` asks each runtime for its
newest version, and that is not the same question: a PC with .NET 10 also had .NET 6, 8 and
the 8 SDK, all out of support, and read as current (2026-12-28). So every installed id that
carries a number is judged:

- **.NET, Node and Python**, uv's Pythons and nvm's Nodes too, which winget lists under no id
  that says so (a Node 20 of nvm's went unnamed, 2026-12-28), by the feeds `update_coverage`
  reads: one is behind once it is out of support, whatever stands beside it. Until then an
  older one is there for the programs that ask for it by number.
- **Any other** by winget's own index: behind when the same id exists with a higher number, or
  with none, and that one is not installed.
- **Not the side-by-side parts Windows apps bring** (`PARTS`): each number is its own ABI, an
  app that asks for one runs on no other, and the app is what updates it.

What a vendor's app still needs is held in `fleet-holds.toml`, with a reason, the day it was
first held and a day to look again, at most `dependabot_holds.LIMIT` after the first. Tested
in `tests/test_pc_packages.py`.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import re
import sys
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dependabot_holds import LIMIT

HOLDS = Path(__file__).resolve().parent / "fleet-holds.toml"
QUIET = ("--accept-source-agreements", "--disable-interactivity")
LIST = ("winget", "list", *QUIET)
PYTHONS = ("uv", "python", "list", "--only-installed")
UV_PYTHON = "uv.Python."
NODES = ("nvm", "list")
NVM_NODE = "nvm.NodeJS."
PARTS = (
    "Microsoft.DotNet.Native.",
    "Microsoft.UI.Xaml.",
    "Microsoft.VCLibs.",
    "Microsoft.VCRedist.",
    "Microsoft.WindowsAppRuntime.",
    "WindowsAppRuntime.",
)
FAMILIES = (
    ("dotnet", re.compile(r"Microsoft\.DotNet\.\w+\.(\d+)(?:\.\w+)?")),
    ("node", re.compile(r"(?:OpenJS|nvm)\.NodeJS\.(\d+)")),
    ("python", re.compile(r"(?:Python\.Python|uv\.Python)\.(\d+\.\d+)")),
)
_ID = re.compile(r"(?<!\S)([A-Za-z][\w+-]{2,}(?:\.[\w+-]+)+)(?!\S)")
_NUMBER = re.compile(r"(?<=\.)\d+(?=\.|$)")
_CPYTHON = re.compile(r"^cpython-(\d+\.\d+)\.", re.M)
# A line of `nvm list`; the default's opens with a star.
_NVM_NODE = re.compile(r"^[ \t]*(?:\*[ \t]*)?v?(\d+)\.\d+\.\d+\b", re.M)

# The ids winget lists under a prefix; None when it cannot say.
Index = Callable[[str], list[str] | None]


def ids(listing: str) -> list[str]:
    """Every package id with a number in it that `winget list` prints."""
    found = {one for one in _ID.findall(listing) if _NUMBER.search(one)}
    return sorted(one for one in found if not one.startswith(PARTS))


def pythons(listing: str) -> list[str]:
    """uv's own Pythons, spelled as ids: `uv.Python.3.12`."""
    return sorted({f"{UV_PYTHON}{version}" for version in _CPYTHON.findall(listing)})


def nodes(listing: str) -> list[str]:
    """nvm's own Nodes, spelled as ids: `nvm.NodeJS.20`."""
    return sorted({f"{NVM_NODE}{major}" for major in _NVM_NODE.findall(listing)})


def _numbers(one: str) -> tuple[int, ...]:
    return tuple(int(n) for n in _NUMBER.findall(one))


def family(one: str) -> tuple[str, str]:
    """`(runtime, release)` of an id a feed answers for, else `("", "")`."""
    for name, shape in FAMILIES:
        found = shape.fullmatch(one)
        if found:
            return name, found[1]
    return "", ""


def _successor(one: str, installed: Iterable[str], index: Index) -> str:
    """Why an id no feed knows is behind; "" when it is not."""
    listed = index(re.split(r"\.\d+(?=\.|$)", one, maxsplit=1)[0])
    if listed is None:
        return f"{one}, and winget's index did not answer"
    have = set(installed)
    alike = {
        other for other in {*listed, *have} if _NUMBER.sub("#", other) == _NUMBER.sub("#", one)
    }
    # Visual Studio dropped the year from its ids after 2022: no number is the newest.
    bare = re.sub(r"\.\d+(?=\.|$)", "", one)
    best = bare if bare in listed else max({*alike, one}, key=_numbers)
    return f"{one}, and {best} is out" if best != one and best not in have else ""


def behind(
    installed: Iterable[str], ended: Mapping[str, Iterable[str]], index: Index
) -> list[tuple[str, str]]:
    """`(id, why)` for each installed package left on an old major. `ended` has the releases
    of each runtime that are out of support."""
    have = sorted(set(installed))
    found = []
    for one in have:
        runtime, release = family(one)
        if not runtime:
            line = _successor(one, have, index)
        else:
            line = f"{one} is out of support" if release in ended.get(runtime, ()) else ""
        if line:
            found.append((one, line))
    return found


@dataclass(frozen=True)
class Hold:
    """One package a PC keeps, for something of somebody else's that needs it."""

    host: str
    package: str
    since: _dt.date
    until: _dt.date

    def covers(self, host: str, one: str, today: _dt.date) -> bool:
        good = today < self.until <= self.since + LIMIT
        named = fnmatch.fnmatchcase(one, self.package)
        return good and named and fnmatch.fnmatchcase(host.lower(), self.host.lower())


def load_holds(path: Path = HOLDS) -> list[Hold]:
    """The holds written down. One with no reason, or a day missing, holds nothing."""
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("hold", [])
    return [
        Hold(one["host"], one["package"], one["since"], one["until"])
        for one in entries
        if one.get("reason") and all(isinstance(one.get(k), _dt.date) for k in ("since", "until"))
    ]


def held(host: str, one: str, holds: Iterable[Hold], today: _dt.date) -> Hold | None:
    """The good hold that covers a package on a PC, if any does."""
    return next((hold for hold in holds if hold.covers(host, one, today)), None)


@dataclass(frozen=True)
class Judge:
    """What the packages of every PC are held against."""

    today: _dt.date
    ended: Mapping[str, Iterable[str]] = field(default_factory=dict)
    index: Index = lambda _prefix: []
    holds: tuple[Hold, ...] = ()

    def lines(self, host: str, installed: Iterable[str]) -> tuple[list[str], list[str]]:
        """`(what is behind on a PC, what is held there)`, a line each that opens with the
        id, which is what its age is kept by."""
        wrong, said = [], []
        for one, line in behind(installed, self.ended, self.index):
            hold = held(host, one, self.holds, self.today)
            if hold is None:
                wrong.append(line)
            else:
                said.append(f"{line}, held until {hold.until}")
        return wrong, said
