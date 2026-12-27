"""Measure for checks/apps-stay-current.toml: how long has any app on any PC sat out of date?

    apps_stay_current.py RECORD

Asks every PC of the fleet, this one and each that `~/.ssh/config` names, what is behind on
it right now: winget's own upgrade listings, WSL, uv and Docker each against winget's newest,
and the Pythons uv manages. What the update job wrote about itself is not read, so a job that
stopped running, or never names an app, hides nothing. Prints five `name = value` lines:

- `nights_behind`: the most nights any app sat behind with its installed version unmoved,
  kept in RECORD, a file outlasting the run. A day turns at `DAY_STARTS`, after the nightly
  job, and counts once however often it was read; an app seen today for the first time is 0;
- `docker_nights`: the most nightly runs any PC's Docker sat behind through, which the owner
  asked to be none: seen behind before `NIGHTLY`, the PC up from then on, and still the same
  version after `DAY_STARTS`. A PC off or asleep at `NIGHTLY` had no nightly run to miss, and
  its Docker is held by `nights_behind` like any other app;
- `apps_behind`: how many are behind now, each named above with its PC and nights;
- `pcs_measured`: the PCs watched through more nights than the bound allows, so that an app
  left alone there would show. A PC that is off keeps its last reading, and is named;
- `pcs_unreadable`: the PCs that answered and could not be read for a whole day.

Two kinds of row are named and not counted, each on evidence from the PC itself: an app
whose version winget cannot read (`Unknown`) while its installed program is newer than what
winget offers, so it updates itself; and one winget says it has no installer for there.

Deliberately shares no code with the job it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SSH = ("ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15")
PROBE_TIMEOUT = 100
# An ssh that says one of these reached no PC: it is off, or its network is.
OFF = re.compile(r"timed out|unreachable|No route to host|Could not resolve hostname", re.I)
FLEET = re.compile(r"^# >>> devkit fleet.*?^# <<< devkit fleet", re.M | re.S)
HOST = re.compile(r"^\s*Host\s+([A-Za-z0-9][A-Za-z0-9.-]*)\s*$", re.M)

# The bound in the check: a PC watched through this many nights and one more could miss it.
NIGHTS_ALLOWED = 2
# When the nightly job starts, and when it is over at its slowest, after midnight.
NIGHTLY = _dt.timedelta(hours=5)
DAY_STARTS = _dt.timedelta(hours=8)
DAYS_KEPT = 30
UNREADABLE_AFTER = _dt.timedelta(days=1)
# Fewer installed apps than this is winget failing to look, not a bare PC.
FEWEST_INSTALLED = 5

APP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
NOTHING = re.compile(r"^No .*(?:found|available)", re.M)
FOOTER = re.compile(r"^(\d+) upgrades? available", re.M)
NO_INSTALLER = "No applicable installer found"
UV = "astral-sh.uv"
WSL = "Microsoft.WSL"
DOCKER = "Docker.DockerDesktop"

# Windows PowerShell 5, in one encoded argument: it is all every PC has, whatever shell its
# ssh gives a login. It changes nothing. `up` is the minutes since the PC last started
# (Kernel-Boot 27 too, as a fast startup leaves the boot time alone) or woke from sleep (107).
# Leaving modern standby (507) is not one: scheduled jobs run during it.
START = """
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$quiet = '--source', 'winget', '--disable-interactivity', '--accept-source-agreements'
"""
PROBE = (
    START
    + r"""
'== all'; winget upgrade --include-unknown @quiet
'== machine'; winget upgrade --include-unknown --scope machine @quiet
'== user'; winget upgrade --include-unknown --scope user @quiet
'== installed'; @(winget list @quiet).Count
'== wsl'; (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Lxss\MSI' -EA 0).Version
'== wsl newest'; winget show --id Microsoft.WSL --exact @quiet | Select-String '^Version:'
'== unversioned'
foreach ($root in 'HKLM:\SOFTWARE', 'HKLM:\SOFTWARE\WOW6432Node', 'HKCU:\SOFTWARE') {
    Get-ItemProperty "$root\Microsoft\Windows\CurrentVersion\Uninstall\*" -EA 0 |
        Where-Object { $_.DisplayName -and -not $_.DisplayVersion -and $_.DisplayIcon } |
        ForEach-Object {
            $file = Get-Item -LiteralPath ($_.DisplayIcon -split ',')[0].Trim('"') -EA 0
            if ($file) { "$($_.DisplayName)|$($file.VersionInfo.FileVersionRaw)" }
        }
}
$uv = Get-Command uv, "$HOME\.local\bin\uv.exe" -EA 0 | Select-Object -First 1
'== uv'; if ($uv) { & $uv.Source --version }
'== uv newest'; winget show --id astral-sh.uv --exact @quiet | Select-String '^Version:'
'== pythons'
if ($uv) { (& $uv.Source python list --managed-python --output-format json) -join '' }
'== docker'
'HKLM:', 'HKCU:' | ForEach-Object {
    (Get-ItemProperty "$_\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop" -EA 0).DisplayVersion
} | Select-Object -First 1
'== docker newest'; winget show --id Docker.DockerDesktop --exact @quiet | Select-String '^Version:'
'== up'
$on = @((Get-CimInstance Win32_OperatingSystem).LastBootUpTime)
$on += Get-WinEvent -MaxEvents 1 -EA 0 -FilterHashtable @{ LogName = 'System'; Id = 27, 107
    ProviderName = 'Microsoft-Windows-Kernel-Boot', 'Microsoft-Windows-Kernel-Power' } |
    ForEach-Object { $_.TimeCreated }
[int]((Get-Date) - ($on | Sort-Object)[-1]).TotalMinutes
'== end'
"""
)


class Unreadable(Exception):
    """A PC that answered with something that is not a full reading."""


class Off(Exception):
    """A PC ssh could not reach."""


@dataclass
class Reading:
    """What one PC says is behind: `{app: (installed, available)}`, and what is excused; how
    long it has been up; and its Docker beside winget's newest, "" where it has none."""

    behind: dict[str, tuple[str, str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    up: _dt.timedelta = _dt.timedelta()
    docker: str = ""


def powershell(script: str) -> list[str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return ["powershell", "-NoProfile", "-EncodedCommand", encoded]


def ask(host: str, script: str) -> str:
    """What `script` prints on `host`, "" being this PC."""
    argv = powershell(script)
    if host:
        argv = [*SSH, host, " ".join(argv)]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT,
            creationflags=NO_WINDOW,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise Unreadable(f"no answer in {PROBE_TIMEOUT} seconds") from None
    except OSError as error:
        raise Unreadable(str(error)) from None
    said = done.stderr.decode("utf-8", "replace")
    if host and done.returncode == 255:
        last = (said.strip().splitlines() or ["ssh failed"])[-1]
        raise (Off if OFF.search(last) else Unreadable)(last)
    return done.stdout.decode("utf-8", "replace")


# --- one PC's answer --------------------------------------------------------------


def sections(text: str) -> dict[str, str]:
    """`{name: text}` of each `== name` section; `Unreadable` when the script did not end."""
    parts = re.split(r"^== (.+?)\s*$", text.replace("\r", "\n"), flags=re.M)
    found = dict(zip(parts[1::2], parts[2::2], strict=True))
    if "end" not in found:
        raise Unreadable("the probe did not finish")
    return found


def rows(listing: str, name: str) -> Iterator[tuple[str, str, str, str]]:
    """`(title, id, installed, available)` of each row of winget's table, cut at the columns
    its header names. A listing with neither rows nor winget's words for none, or with fewer
    rows than its own count, is `Unreadable`."""
    found = 0
    columns: list[int] = []
    for line in listing.splitlines():
        if re.match(r"^Name\s+Id\s+Version\s+Available", line):
            columns = [line.index(word) for word in ("Id", "Version", "Available")]
            continue
        cells = _cells(line, columns)
        if cells:
            found += 1
            yield cells
    promised = sum(int(count) for count in FOOTER.findall(listing))
    if found < promised or not (columns or NOTHING.search(listing)):
        raise Unreadable(f"winget's listing ({name}) could not be read")


def _cells(line: str, columns: Sequence[int]) -> tuple[str, str, str, str] | None:
    if not columns or len(line) <= columns[-1] or any(line[at - 1] != " " for at in columns):
        return None
    app_at, old_at, new_at = columns
    title, app = line[:app_at].strip(), line[app_at:old_at].strip()
    old, rest = line[old_at:new_at].strip(), line[new_at:].strip()
    new = re.sub(r"\s+winget$", "", rest)
    return (title, app, old, new) if APP_ID.match(app) and old and new else None


def numbers(version: str) -> tuple[int, ...]:
    """The numbers of a version, trailing zeros off: `3.0.5.0` is `3.0.5`."""
    found = re.match(r"\s*(?:Version:|uv)?\s*(\d+(?:\.\d+)*)", version)
    parts = [int(part) for part in found[1].split(".")] if found else []
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def pythons_behind(text: str) -> dict[str, tuple[str, str]]:
    """Each minor Python uv manages whose newest installed patch is older than uv's newest."""
    if not text.strip():
        return {}
    try:
        listed = json.loads(text)
    except ValueError:
        raise Unreadable("uv's list of Pythons is not JSON") from None
    here: dict[str, tuple[int, ...]] = {}
    newest: dict[str, tuple[int, ...]] = {}
    for row in listed:
        version = str(row.get("version"))
        if row.get("implementation") != "cpython" or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            continue
        minor = f"Python {version.rpartition('.')[0]} ({row.get('variant', 'default')})"
        patch = tuple(int(part) for part in version.split("."))
        newest[minor] = max(patch, newest.get(minor, ()))
        if row.get("path"):
            here[minor] = max(patch, here.get(minor, ()))
    return {
        minor: (".".join(map(str, patch)), ".".join(map(str, newest[minor])))
        for minor, patch in here.items()
        if patch < newest[minor]
    }


def read(text: str) -> Reading:
    """A PC's reading from what `PROBE` printed there."""
    said = sections(text)
    count = said["installed"].strip()
    if not count.isdigit() or int(count) < FEWEST_INSTALLED:
        raise Unreadable("winget lists no installed apps")
    if not said["up"].strip().isdigit():
        raise Unreadable("how long the PC has been up could not be read")
    reading = Reading(up=_dt.timedelta(minutes=int(said["up"])))
    programs = dict(
        line.strip().rsplit("|", 1) for line in said["unversioned"].splitlines() if "|" in line
    )
    for scope in ("all", "machine", "user"):
        for title, app, old, new in rows(said[scope], scope):
            program = programs.get(title, "")
            if old == "Unknown" and numbers(program) > numbers(new) > ():
                note = f"{app}: updates itself: its program is {program}, winget offers {new}"
                if note not in reading.notes:
                    reading.notes.append(note)
            else:
                reading.behind.setdefault(app, (old, new))
    for app, name in ((WSL, "wsl"), (UV, "uv"), (DOCKER, "docker")):
        here, newest = numbers(said[name]), numbers(said[f"{name} newest"])
        if here and not newest:
            raise Unreadable(f"winget's newest {name} could not be read")
        versions = (".".join(map(str, here)), ".".join(map(str, newest)))
        if here and here < newest:
            # Over the listing's own spelling of it: a night the listing left the app out would
            # else read as another version, and start its nights over.
            reading.behind[app] = versions
        if here and app == DOCKER:
            reading.docker = f"Docker is {versions[0]}, winget's newest {versions[1]}"
    reading.behind.update(pythons_behind(said["pythons"]))
    return reading


# --- the record, and how many nights it shows --------------------------------------


def nights(days: Sequence[str]) -> int:
    return max(len(days) - 1, 0)


def add_day(days: Sequence[str], day: str) -> list[str]:
    return sorted({*days, day})[-DAYS_KEPT:]


def nightly_runs(since: _dt.datetime, now: _dt.datetime) -> list[str]:
    """The days whose nightly job began and ended between the two."""
    midnight = _dt.datetime.combine(since.date(), _dt.time())
    days = [midnight + _dt.timedelta(days=n) for n in range((now - midnight).days + 1)]
    return [
        day.date().isoformat() for day in days if since <= day + NIGHTLY and day + DAY_STARTS <= now
    ]


def note_docker(
    before: dict[str, Any], held: dict[str, Any], up: _dt.timedelta, now: _dt.datetime
) -> None:
    """Put in `held`, Docker's entry, since when it was seen behind at this version and the
    nightly runs it sat through with the PC up. `before` is its entry until now."""
    same = before if before.get("old") == held["old"] else {}
    held["since"] = same.get("since", now.isoformat(timespec="minutes"))
    began = max(_dt.datetime.fromisoformat(held["since"]), now - up)
    held["missed"] = sorted({*same.get("missed", []), *nightly_runs(began, now)})[-DAYS_KEPT:]


def note_reading(pc: dict[str, Any], reading: Reading, now: _dt.datetime) -> None:
    """Put `reading` in the PC's part of the record. An app is one entry while its installed
    version stands, and one no longer behind, or moved and behind again, starts over."""
    day = (now - DAY_STARTS).date().isoformat()
    before = pc.get("behind", {})
    pc["behind"] = {}
    for app, (old, new) in reading.behind.items():
        held = before.get(app, {})
        days = held.get("days", []) if held.get("old") == old else []
        pc["behind"][app] = {"old": old, "new": new, "days": add_day(days, day)}
    if DOCKER in pc["behind"]:
        note_docker(before.get(DOCKER, {}), pc["behind"][DOCKER], reading.up, now)
    pc["docker"] = reading.docker
    pc["watched"] = add_day(pc.get("watched", []), day)
    pc["read"] = now.isoformat(timespec="minutes")
    pc["notes"] = reading.notes
    pc.pop("failing", None)


def excuse_uninstallable(host: str, pc: dict[str, Any], excused: dict[str, Any]) -> None:
    """Drop each app past the bound that winget, asked there, has no installer for. Where
    winget does not answer this once, the apps it `excused` last time stay so."""
    late = [app for app, held in pc["behind"].items() if nights(held["days"]) > NIGHTS_ALLOWED]
    late = [app for app in late if APP_ID.match(app)]
    if not late:
        return
    lines = [f"'== {app}'; winget show --id {app} --exact @quiet" for app in late]
    try:
        said = sections(ask(host, "\n".join([START, *lines, "'== end'"])))
    except (Off, Unreadable):
        said = dict.fromkeys(excused, NO_INSTALLER)
    for app in late:
        if NO_INSTALLER in said.get(app, ""):
            held = pc["behind"][app]
            pc["notes"].append(
                f"{app} {held['old']} -> {held['new']}: winget has no installer for this PC"
            )
            pc.setdefault("excused", {})[app] = held
            del pc["behind"][app]


def visit(host: str, pc: dict[str, Any], now: _dt.datetime) -> str:
    """Read one PC into its part of the record; why not, or ""."""
    try:
        reading = read(ask(host, PROBE))
        # An excused app keeps its days, or it would be new again at every reading.
        excused = pc.pop("excused", {})
        pc["behind"] = {**excused, **pc.get("behind", {})}
        note_reading(pc, reading, now)
        excuse_uninstallable(host, pc, excused)
    except Off as error:
        pc.pop("failing", None)
        return f"off: {error}"
    except Unreadable as error:
        pc.setdefault("failing", now.isoformat(timespec="minutes"))
        return f"could not be read since {pc['failing']}: {error}"
    return ""


def fleet(config: str) -> list[str]:
    """The peers `~/.ssh/config` names in devkit's own block."""
    block = FLEET.search(config)
    return HOST.findall(block[0]) if block else []


def report(record: dict[str, Any], why: dict[str, str], now: _dt.datetime) -> list[str]:
    """What the run prints: every PC, every app behind on it, then the readings."""
    lines, worst, behind, measured, unreadable = [], 0, 0, 0, 0
    docker = [pc.get("behind", {}).get(DOCKER, {}) for pc in record.values()]
    for name, pc in sorted(record.items()):
        seen = nights(pc.get("watched", []))
        measured += seen > NIGHTS_ALLOWED
        failing = pc.get("failing")
        unreadable += bool(
            failing and now - _dt.datetime.fromisoformat(failing) >= UNREADABLE_AFTER
        )
        said = f"; {why[name]}" if why.get(name) else ""
        lines.append(f"{name}: last read {pc.get('read', 'never')}, {seen} night(s) watched{said}")
        if pc.get("docker"):
            lines.append(f"  {pc['docker']}")
        for app, held in sorted(pc.get("behind", {}).items()):
            count = nights(held["days"])
            worst, behind = max(worst, count), behind + 1
            missed = (
                f", not moved by the nightly run of {held['missed']}" if held.get("missed") else ""
            )
            lines.append(f"  {app} {held['old']} -> {held['new']}: {count} night(s){missed}")
        lines += [f"  not counted: {note}" for note in pc.get("notes", [])]
    return [
        *lines,
        f"nights_behind = {worst}",
        f"docker_nights = {max((len(held.get('missed', [])) for held in docker), default=0)}",
        f"apps_behind = {behind}",
        f"pcs_measured = {measured}",
        f"pcs_unreadable = {unreadable}",
    ]


def load(path: Path) -> dict[str, Any]:
    """The record; a missing or broken one starts over, which `pcs_measured` then shows."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def main(argv: Sequence[str], now: _dt.datetime | None = None, home: Path | None = None) -> int:
    now = now or _dt.datetime.now()
    path = Path(argv[0])
    here = socket.gethostname().lower()
    try:
        config = ((home or Path.home()) / ".ssh" / "config").read_text(encoding="utf-8")
    except OSError:
        config = ""
    hosts = {here: "", **{peer.lower(): peer for peer in fleet(config) if peer.lower() != here}}
    held = load(path)
    # A PC taken out of the fleet is nobody's to update, so its record goes with it.
    record: dict[str, Any] = {name: held.get(name, {}) for name in hosts}
    with ThreadPoolExecutor(len(hosts)) as pool:
        said = pool.map(lambda name: visit(hosts[name], record[name], now), hosts)
        why = dict(zip(hosts, said, strict=True))
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fresh.write_text(json.dumps(record, indent=1), encoding="utf-8")
    os.replace(fresh, path)
    print("\n".join(report(record, why, now)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
