#!/usr/bin/env python3
"""What has stood too long on one of the owner's PCs, for `update_coverage`'s measurement.

`fleet_versions` reads what each PC runs and compares its majors. Two things only time shows,
and both read as current (the checker of `checks/runtimes-stay-current.toml`, 2026-12-28):

- **An image nobody pulled again.** `postgres:18` and `ib-gateway:stable` name whatever the
  registry holds, so the project's file was right while desktop-b9fc8vp ran both from
  September. The build a container runs is compared with the one its tag points at now, and
  counts as behind once that one, or the day this first saw a newer one, is
  `service_majors.SETTLE` old. A tag built again each month never looks that old, so an
  image over `MISSED` old whose tag has moved on is behind at once. So is a release older
  than the project's file says, by the same clocks: a deploy that never came.
- **A PC that is never on when it is asked.** One that is off runs nothing, but for
  `OFF_LIMIT` in a row nobody knows what it holds.

The days are kept in the measurement's own record (`update_coverage.SEEN`). An image built on
the PC, and one the project's compose files no longer name, have no registry to ask and are
left out. Tested in `tests/test_fleet_age.py`.
"""

from __future__ import annotations

import datetime as _dt
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import service_majors
from fleet_versions import Machine
from service_majors import SETTLE, Service

# How long a PC may be off at every measurement, one each half hour while a peer is on.
OFF_LIMIT = _dt.timedelta(days=30)
# How old an image may be with a newer build out, whenever that one came.
MISSED = 2 * SETTLE

# `(digest, day built)` of what a tag points at now, both "" with no answer.
Now = Callable[[Service], tuple[str, str]]


def registry(get: service_majors.Get = service_majors.http_get) -> Now:
    """`service_majors.current_build`, each image asked once however many PCs run it."""
    known: dict[tuple[tuple[str, str], str], tuple[str, str]] = {}

    def ask(service: Service) -> tuple[str, str]:
        slot = service_majors.repository(service.name), service.tag
        if slot not in known:
            known[slot] = service_majors.current_build(service, get)
        return known[slot]

    return ask


def _pinned(name: str, refs: Iterable[str]) -> list[str]:
    """The tags a project's compose files give the image `name`."""
    split = [service_majors.split_image(ref) for ref in refs]
    here = service_majors.repository(name)
    return [tag for other, tag in split if service_majors.repository(other) == here]


def _behind(name: str, tag: str, digest: str, pinned: Sequence[str], now: Now) -> tuple[str, str]:
    """`(why a running image is old, the day the newer one was built)`; `("", "")` when it
    is not. A major behind is `fleet_versions.behind`'s to say."""
    newer = next((other for other in pinned if service_majors.older(tag, other)), "")
    if newer:
        return f"its file says {newer}", ""
    if tag and tag not in pinned:
        return "", ""
    # An image whose tag has moved on to a newer one on this PC has none of its own left.
    current, day = now(Service(name, tag or pinned[0], ""))
    if not current or not digest:
        return "nothing says which build it is", ""
    return (f"{tag or pinned[0]} is now a newer build", day) if current != digest else ("", "")


def _since(stamps: dict[str, str], key: str, day: str, now: _dt.datetime) -> str:
    """The first day a newer build was known of: the day it was built, or this first saw it."""
    seen = stamps.setdefault(key, now.isoformat())
    return min(seen[:10], day) if day else seen[:10]


def _images(
    machine: Machine, pins: Mapping[str, Sequence[str]], current: Now, seen: dict, now: _dt.datetime
) -> list[str]:
    """A line for each of a PC's containers whose image is old, opened by the image's name,
    which is what its age is kept by. With none up, the days stand: a Docker that is stopped
    now and then would start each again."""
    if not machine.builds:
        return []
    before = seen.setdefault("builds", {})
    stamps = {key: day for key, day in before.items() if key.startswith(f"{machine.host} ")}
    kept, lines = {}, []
    for project, name, tag, digest, built in machine.builds:
        pinned = _pinned(name, pins.get(project, ()))
        why, day = _behind(name, tag, digest, pinned, current) if pinned else ("", "")
        if not why:
            continue
        key = f"{machine.host} {project} {name}:{tag} {digest}"
        since = _since(stamps, key, day, now)
        kept[key] = stamps[key]
        old = bool(built) and now.date() - _dt.date.fromisoformat(built) >= MISSED
        if old or now.date() - _dt.date.fromisoformat(since) >= SETTLE:
            of = f" built {built}" if built else ""
            lines.append(f"{name} {tag or 'untagged'}{of} runs in {project}: {why}")
    for key in stamps.keys() | kept.keys():
        before.pop(key, None)
    before.update(kept)
    return lines


def judged(
    machines: Iterable[Machine],
    pins: Mapping[str, Sequence[str]],
    current: Now,
    seen: dict,
    now: _dt.datetime,
) -> list[Machine]:
    """Each PC with what has stood too long there added to `left`. `seen` keeps the days."""
    read = seen.setdefault("read", {})
    found = []
    for machine in machines:
        host = machine.host
        if machine.state != "off":
            read[host] = now.isoformat()
            lines = _images(machine, pins, current, seen, now)
        else:
            last = read.setdefault(host, now.isoformat())
            days = (now - _dt.datetime.fromisoformat(last)).days
            late = days >= OFF_LIMIT.days
            lines = [f"off at every reading since {last[:10]}"] if late else []
        found.append(replace(machine, left=(*machine.left, *lines)))
    return found
