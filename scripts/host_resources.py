#!/usr/bin/env python3
"""Each PC's disk space and memory, sampled on a schedule and summed up for the dashboard.

A gauge read when someone opens the page says nothing about the night a fixer ran the PC
out of memory, so `devkit-resources` (`install-resource-sampler.py`) runs `record` every
`EVERY_MINUTES` on every PC. Each run appends one sample to `SAMPLES` and drops those
older than `KEEP_HOURS`. The dashboard never samples: its worker reads that file
(`view`) and hands over the latest sample with the peak and the average of every
`WINDOWS_HOURS` window, and the page picks the window.

| reading | Windows | elsewhere |
| --- | --- | --- |
| memory in use | `GlobalMemoryStatusEx`: total less available physical | `/proc/meminfo`: `MemTotal` less `MemAvailable` |
| commit in use | the commit limit less what is free of it, past which an allocation fails | `Committed_AS` of `CommitLimit` |
| CPU busy | `GetSystemTimes` over `CPU_INTERVAL` | `/proc/stat`'s `cpu` line over the same |
| disks | every fixed drive (`GetLogicalDrives`, `GetDriveTypeW`) | `/` |

**A colour only for what stops work.** A disk under `DISK_FLOOR_MB` free is red: it is
`job_claims.DISK_FLOOR_MB`, below which every heavy job refuses to start here. One under
`DISK_WARN_FRACTION` free is amber, and so is memory whose latest reading leaves less
than `host_memory.FLOOR_MB` to a new process. High use alone is no fault: a PC is meant
to be used. No sample yet is grey, not amber: whether the job runs is the scheduler's
verdict (`schedule_health`), shown on the jobs tab, and the page must not say it twice.

    host_resources.py record    # take one sample: what the scheduled job runs
    host_resources.py show      # this PC's summary as JSON

Stdlib only: the dashboard's console interpreter imports it. Tested in
`tests/test_host_resources.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as _dt
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_memory

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES = Path("logs") / "resources.jsonl"
MEMINFO = host_memory.MEMINFO

EVERY_MINUTES = 5
# A week of samples at five minutes is ~2000 lines: small enough to read whole on every
# dashboard read, long enough for the widest window.
KEEP_HOURS = 7 * 24
# The windows the page offers; the widest must fit in `KEEP_HOURS`.
WINDOWS_HOURS = (1, 6, 24, KEEP_HOURS)

# `job_claims.DISK_FLOOR_MB`, spelled here so the dashboard imports none of the claims; a
# test holds the two together.
DISK_FLOOR_MB = 8 * 1024
DISK_WARN_FRACTION = 0.10

OK, WARN, FAIL, IDLE = "ok", "warn", "fail", "idle"
RANK = {IDLE: -1, OK: 0, WARN: 1, FAIL: 2}

MB = 1024 * 1024
DRIVE_FIXED = 3

Sample = dict
Prober = Callable[[], Sample]


# --- reading this PC ------------------------------------------------------------------


def _iso(when: _dt.datetime) -> str:
    return when.astimezone(_dt.UTC).isoformat(timespec="seconds")


def windows_memory() -> dict | None:
    if sys.platform != "win32":  # also what tells mypy `windll` exists below
        return None
    status = host_memory._MemoryStatus()
    status.dwLength = ctypes.sizeof(host_memory._MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return {
        "mem_total_mb": status.ullTotalPhys // MB,
        "mem_used_mb": (status.ullTotalPhys - status.ullAvailPhys) // MB,
        "commit_total_mb": status.ullTotalPageFile // MB,
        "commit_used_mb": (status.ullTotalPageFile - status.ullAvailPageFile) // MB,
    }


def meminfo_memory(text: str) -> dict | None:
    """Memory and commit in use from a `/proc/meminfo` body, in MB."""
    kb: dict[str, int] = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        with contextlib.suppress(ValueError, IndexError):
            kb[name.strip()] = int(value.split()[0])
    if "MemTotal" not in kb or "MemAvailable" not in kb:
        return None
    found = {
        "mem_total_mb": kb["MemTotal"] // 1024,
        "mem_used_mb": (kb["MemTotal"] - kb["MemAvailable"]) // 1024,
    }
    if "CommitLimit" in kb and "Committed_AS" in kb:
        found["commit_total_mb"] = kb["CommitLimit"] // 1024
        found["commit_used_mb"] = kb["Committed_AS"] // 1024
    return found


def memory() -> dict | None:
    """This PC's memory and commit in use, in MB; `None` when neither can be read."""
    try:
        if sys.platform == "win32":
            return windows_memory()
        return meminfo_memory(MEMINFO.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return None


def drives_from_mask(mask: int) -> list[str]:
    """`GetLogicalDrives`' bitmask as drive roots: bit 0 is `A:\\`."""
    return [f"{chr(ord('A') + bit)}:\\" for bit in range(26) if mask >> bit & 1]


def fixed_drives() -> list[str]:
    """The roots to sample: every fixed drive on Windows, `/` elsewhere. A removable or
    network drive comes and goes, and its free space is not this PC's to run out of."""
    if sys.platform != "win32":
        return ["/"]
    kernel32 = ctypes.windll.kernel32
    roots = drives_from_mask(kernel32.GetLogicalDrives())
    return [root for root in roots if kernel32.GetDriveTypeW(root) == DRIVE_FIXED] or ["C:\\"]


def disks(roots: Iterable[str], usage: Callable[[str], Any] = shutil.disk_usage) -> list[dict]:
    """Size and free space of each root that answers, in MB."""
    found = []
    for root in roots:
        try:
            got = usage(root)
        except OSError:
            continue
        found.append({"path": root, "total_mb": got.total // MB, "free_mb": got.free // MB})
    return found


class _FileTime(ctypes.Structure):
    _fields_ = (("low", ctypes.c_uint32), ("high", ctypes.c_uint32))

    def ticks(self) -> int:
        return self.high << 32 | self.low


def windows_cpu_times() -> tuple[int, int] | None:
    """`(idle, total)` ticks since boot from `GetSystemTimes`, whose kernel time
    includes the idle time."""
    if sys.platform != "win32":
        return None
    idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
    if not ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        return None
    return idle.ticks(), kernel.ticks() + user.ticks()


def proc_stat_cpu_times(text: str) -> tuple[int, int] | None:
    """`(idle, total)` jiffies from a `/proc/stat` body's `cpu` line; waiting on I/O
    counts as idle, as `top` counts it."""
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == ["cpu"] and len(fields) >= 6:
            ticks = [int(value) for value in fields[1:9]]
            return ticks[3] + ticks[4], sum(ticks)
    return None


def cpu_times() -> tuple[int, int] | None:
    try:
        if sys.platform == "win32":
            return windows_cpu_times()
        return proc_stat_cpu_times(Path("/proc/stat").read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return None


# Long enough to average a burst, short enough that the job stays a blink.
CPU_INTERVAL = 1.0


def cpu_busy_pct(
    read: Callable[[], tuple[int, int] | None] = cpu_times,
    wait: Callable[[float], object] = time.sleep,
) -> float | None:
    """Percent of all cores busy over `CPU_INTERVAL`; `None` when it cannot be read.

    de16c769: on 2026-12-18 every job on desktop-b9fc8vp ran five to twenty times its
    length for 25 minutes with memory and disk unremarkable, and the samples, holding
    only those two, could not say whether the CPU was why."""
    before = read()
    wait(CPU_INTERVAL)
    after = read()
    if before is None or after is None or after[1] <= before[1]:
        return None
    idle, total = after[0] - before[0], after[1] - before[1]
    return round(100.0 * (total - idle) / total, 1)


def sample(
    now: _dt.datetime | None = None, busy: Callable[[], float | None] = cpu_busy_pct
) -> Sample:
    """One reading of this PC: its CPU and memory, where readable, and its fixed disks."""
    now = now or _dt.datetime.now(_dt.UTC)
    cpu = busy()
    found: Sample = {"at": _iso(now), **({"cpu_busy_pct": cpu} if cpu is not None else {})}
    return {**found, **(memory() or {}), "disks": disks(fixed_drives())}


# --- the samples file -----------------------------------------------------------------


def parse_at(raw: object) -> _dt.datetime | None:
    try:
        when = _dt.datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.UTC)


def read(path: Path) -> list[Sample]:
    """Every well-formed sample in `path`, oldest first; none when there is no file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    found: list[tuple[_dt.datetime, Sample]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        at = parse_at(row.get("at")) if isinstance(row, dict) else None
        if at:
            found.append((at, row))
    found.sort(key=lambda pair: pair[0])
    return [row for _at, row in found]


def kept(samples: Iterable[Sample], now: _dt.datetime, hours: float = KEEP_HOURS) -> list[Sample]:
    """The samples no older than `hours`, and none from the future: a clock set back
    would otherwise hold a stale reading at the top of every window."""
    since = now - _dt.timedelta(hours=hours)
    return [s for s in samples if (at := parse_at(s.get("at"))) and since <= at <= now]


def record(
    root: Path = REPO_ROOT, now: _dt.datetime | None = None, probe: Prober | None = None
) -> Sample:
    """Append one sample (`probe`, `sample` by default) to `SAMPLES` and drop those past
    `KEEP_HOURS`, written whole through a temporary file so a reader never sees half a
    file."""
    now = now or _dt.datetime.now(_dt.UTC)
    taken = (probe or sample)()
    path = root / SAMPLES
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = kept([*read(path), taken], now)
    temporary = path.with_suffix(".tmp")
    temporary.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    os.replace(temporary, path)
    return taken


# --- summing up -----------------------------------------------------------------------


def _stat(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"peak": max(values), "avg": round(sum(values) / len(values), 1)}


def _low(values: list[float]) -> dict | None:
    """Free space's worst is its lowest."""
    if not values:
        return None
    return {"low": min(values), "avg": round(sum(values) / len(values), 1)}


def _numbers(samples: Iterable[Sample], key: str) -> list[float]:
    return [
        s[key]
        for s in samples
        if isinstance(s.get(key), int | float) and not isinstance(s.get(key), bool)
    ]


def window(samples: list[Sample], now: _dt.datetime, hours: float) -> dict:
    """The peak and the average of memory and commit in use over the last `hours`, and
    each disk's lowest and average free space."""
    inside = kept(samples, now, hours)
    by_disk: dict[str, list[float]] = {}
    for s in inside:
        for disk in s.get("disks") or []:
            if isinstance(disk, dict) and isinstance(disk.get("free_mb"), int | float):
                by_disk.setdefault(str(disk.get("path", "")), []).append(disk["free_mb"])
    return {
        "hours": hours,
        "samples": len(inside),
        "mem_used_mb": _stat(_numbers(inside, "mem_used_mb")),
        "commit_used_mb": _stat(_numbers(inside, "commit_used_mb")),
        "disks": {path: _low(free) for path, free in sorted(by_disk.items())},
    }


def disk_level(disk: dict) -> tuple[str, str]:
    free, total = disk.get("free_mb") or 0, disk.get("total_mb") or 0
    path = disk.get("path", "?")
    if free < DISK_FLOOR_MB:
        return FAIL, f"{path} has {free / 1024:.1f} GB free: heavy jobs refuse to start here"
    if total and free < total * DISK_WARN_FRACTION:
        return WARN, f"{path} has {free / 1024:.1f} GB free, under {DISK_WARN_FRACTION:.0%}"
    return OK, ""


def memory_level(latest: Sample) -> tuple[str, str]:
    total, used = latest.get("mem_total_mb"), latest.get("mem_used_mb")
    if not isinstance(total, int | float) or not isinstance(used, int | float):
        return OK, ""
    free = total - used
    if free < host_memory.FLOOR_MB:
        return (
            WARN,
            f"memory: {free / 1024:.1f} GB free, under the {host_memory.FLOOR_MB} MB a job leaves",
        )
    return OK, ""


def view(root: Path = REPO_ROOT, now: _dt.datetime | None = None) -> dict:
    """This PC's resources as the dashboard draws them: the latest sample, its colour and
    why, and every `WINDOWS_HOURS` window."""
    now = now or _dt.datetime.now(_dt.UTC)
    samples = kept(read(root / SAMPLES), now)
    if not samples:
        return {
            "state": IDLE,
            "detail": f"no sample yet: devkit-resources records one every {EVERY_MINUTES} minutes",
            "latest": None,
            "windows": {},
        }
    latest = samples[-1]
    disks_now = [d for d in latest.get("disks") or [] if isinstance(d, dict)]
    verdicts = [memory_level(latest), *(disk_level(d) for d in disks_now)]
    state = max((level for level, _ in verdicts), key=lambda level: RANK[level])
    return {
        "state": state,
        "detail": "; ".join(why for level, why in verdicts if why),
        "latest": latest,
        "windows": {str(hours): window(samples, now, hours) for hours in WINDOWS_HOURS},
    }


def main(argv: list[str] | None = None, root: Path = REPO_ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("record", "show"))
    args = parser.parse_args(argv)
    if args.command == "record":
        taken = record(root)
        print(f"recorded {len(taken.get('disks', []))} disk(s) to {SAMPLES.as_posix()}")
        return 0
    print(json.dumps(view(root), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
