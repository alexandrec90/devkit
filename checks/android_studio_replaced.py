"""Measure for checks/android-studio-replaced.toml: did the elevated worker replace an app
whose installer refuses upgrades, on the PC that has one, and leave the owner's files alone?

    android_studio_replaced.py HOST RECORD

Reads HOST over SSH and changes nothing there: the elevated worker's own log and task, and,
apart from them, the version Android Studio registered with Windows, the newer one winget has
for it, its program file and the owner's settings and SDK. RECORD, a file outlasting the run,
holds what was read before the replacement. Prints six `name = value` lines:

- `replaced`: 1 once the log says it was upgraded, by a worker that can replace it, and
  Windows has that version installed;
- `failed`: 1 while the worker's newest word on it is a failure, or is a success that Windows
  does not bear out;
- `gone`: 1 where it is not installed and the worker is not running. A run cut short between
  the two steps logs nothing, so no line is asked for; the scheduler ends a run that hangs;
- `owner_files_missing`: how many of the owner's things did not come through: each settings
  folder, installed SDK package, emulator device and adb key read before the replacement that
  is now missing, was made anew (its creation time moved) or holds fewer files;
- `passed_over`: how many finished runs in a row left the old version there with nobody using
  it: held as too late in the run, or never named;
- `hours_unrun`: the hours the PC was on, the old version still there, with no run at all for
  longer than a day and a half.

The owner may change those files too, so what was there "before" is read again each time, up
to the replacement, and after one that lost nothing. It starts as `BASELINE`, read by hand
while the old version was installed. A loss is held until the files are back with their old
creation times (`robocopy /COPY:DAT /DCOPY:T`).

A PC that is off keeps its last readings, and has none, all 0, before the first. One that
answers and cannot be read exits 1. Stdlib only: `acceptance.py` runs it with the machine's
Python.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps_stay_current import Off, Unreadable, ask, numbers, sections

APP = "Google.AndroidStudio"
VERB = "upgrade-machine-apps"
# When the code that can replace an app (#1409) was first seen to; the worker's log is in UTC.
# It was run by hand as SYSTEM, which logs nothing there. A line before this is of a worker
# that could only fail: its uninstall waited on a window nobody could see. The worker's own
# first replacement is still to come, with the next release.
SINCE = "2026-12-28T17:33:00Z"
# The release that run installed: a version short of it is still the old one. What is newer
# is winget's to say (`Seen.offered`), or the log's where winget does not answer (`named`).
WANTED = "2026.2.3.7"
# Its row in winget's table: the version installed and, where there is one, the newer one.
OFFER = re.compile(rf"\s{re.escape(APP)}\s+(?:[<>]\s*)?\S+(?:[ \t]+(?P<new>\d\S*))?")
NAMED = re.compile(rf"^(?P<at>\S+Z) {VERB}: .*{re.escape(APP)} \S+ -> (?P<new>\d[\d.]*)")
LINE = re.compile(
    rf"^(?P<at>\S+Z) {VERB}: (?P<verdict>upgraded|FAILED)\b.*?"
    rf"{re.escape(APP)} (?P<old>\S+) -> (?P<new>\S+)"
)
RUN = re.compile(rf"^(?P<at>\S+Z) {VERB}: (?!.*(?:request dropped|; not run)$)")
IN_USE = re.compile(
    rf"^(?P<at>\S+Z) {VERB}: held {re.escape(APP)}\b.*: studio(?:64)?\.exe is running", re.I
)
KINDS = ("settings", "sdk", ".android")
READINGS = ("replaced", "failed", "gone", "owner_files_missing", "passed_over", "hours_unrun")

# A run is asked for each morning and refused within twelve hours of the last, so two can be
# this far apart with nothing wrong.
RUN_DUE = _dt.timedelta(hours=37)
# The check is measured every half hour. A longer gap is not all counted as the PC being on.
LONGEST_GAP = _dt.timedelta(hours=1)

# desktop-ml5f3pj at 2026-12-28T05:11Z, with 2025.2 installed: kind, created, files, path.
BASELINE = r"""
settings|2026-01-31T02:08:24|27|~\AppData\Roaming\Google\AndroidStudio2025.2.3
settings|2026-01-31T02:08:24|0|~\AppData\Local\Google\AndroidStudio2025.2.3
settings|2026-01-31T02:08:25|2|~\AppData\Local\Google\AndroidStudio2025.2.3\LocalHistory
settings|2026-01-31T02:08:27|2|~\AppData\Local\Google\AndroidStudio2025.2.3\plugins
sdk|2026-01-31T02:53:41|170|~\AppData\Local\Android\Sdk\build-tools\36.1.0
sdk|2026-01-31T02:15:36|361|~\AppData\Local\Android\Sdk\emulator
sdk|2026-01-31T02:52:46|7|~\AppData\Local\Android\Sdk\extras\google\Android_Emulator_Hypervisor_Driver
sdk|2026-01-31T02:53:44|15|~\AppData\Local\Android\Sdk\platform-tools
sdk|2026-01-31T02:53:20|11343|~\AppData\Local\Android\Sdk\platforms\android-36
sdk|2026-01-31T02:52:56|16238|~\AppData\Local\Android\Sdk\sources\android-36
sdk|2026-01-31T02:52:31|33|~\AppData\Local\Android\Sdk\system-images\android-36.1\google_apis_playstore\x86_64
sdk|2026-01-31T02:08:40|1|~\AppData\Local\Android\Sdk\licenses
.android|2026-03-19T00:01:25|1|~\.android\adbkey
.android|2026-03-19T00:01:25|1|~\.android\adbkey.pub
.android|2026-01-31T02:53:46|3|~\.android\avd\Medium_Phone.avd
.android|2026-01-31T02:53:46|1|~\.android\avd\Medium_Phone_API_36.1.ini
"""
BASELINE_INSTALLED = "2025.2"

# The task is asked first: one not running then has written its log. The program is looked for
# beside the icon Windows was given: that names `studio.exe`, and 2025.2 on desktop-ml5f3pj has
# only `studio64.exe`. The caches are listed uncounted, since the program empties them itself.
PROBE = r"""
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Show($kind, $path, $count = $true) {
    foreach ($it in Get-Item -Force $path -EA 0) {
        $files = if ($count) { @(Get-ChildItem -LiteralPath $it.FullName -Recurse -Force -File -EA 0).Count } else { 0 }
        "$kind|$($it.CreationTimeUtc.ToString('s'))|$files|$($it.FullName.Replace($HOME, '~'))"
    }
}
'== task'
"$((Get-ScheduledTask -TaskName 'devkit-elevated' -EA 0).State)"
'== started'
Get-Content 'C:\ProgramData\devkit\elevated\rate-limit.json' -Raw -EA 0
'== log'
Get-Content 'C:\ProgramData\devkit\elevated\worker.log' -EA 0 | Select-String -SimpleMatch 'upgrade-machine-apps:' |
    ForEach-Object { $_.Line }
'== installed'
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -EA 0 |
    Where-Object { $_.DisplayName -like 'Android Studio*' -and $_.DisplayIcon } |
    Where-Object { Test-Path "$(Split-Path $_.DisplayIcon.Trim('"'))\studio*.exe" } |
    ForEach-Object { $_.DisplayVersion }
'== offered'
winget list --id Google.AndroidStudio --exact --source winget --disable-interactivity --accept-source-agreements
'== files'
Show 'settings' "$env:APPDATA\Google\AndroidStudio*"
Show 'settings' "$env:LOCALAPPDATA\Google\AndroidStudio*" $false
Show 'settings' "$env:LOCALAPPDATA\Google\AndroidStudio*\LocalHistory"
Show 'settings' "$env:LOCALAPPDATA\Google\AndroidStudio*\plugins"
Get-ChildItem "$env:LOCALAPPDATA\Android\Sdk" -Recurse -Depth 4 -Filter package.xml -EA 0 |
    ForEach-Object { Show 'sdk' $_.DirectoryName }
Show 'sdk' "$env:LOCALAPPDATA\Android\Sdk\licenses"
Show '.android' "$HOME\.android\adbkey*"
Show '.android' "$HOME\.android\debug.keystore*"
Show '.android' "$HOME\.android\avd\*"
'== end'
"""


def moment(stamp: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(stamp)


def same_release(installed: str, wanted: str) -> bool:
    """Whether `installed` is `wanted` or newer. Windows may be told a release short: 2025.2
    was, and 2026.2.3.7 was told whole."""
    here = numbers(installed)
    return bool(here) and here >= numbers(wanted)[: len(here)]


def owner_files(listing: str) -> dict[str, list[Any]]:
    """`{path: [kind, created, files]}` of what `PROBE` or `BASELINE` lists."""
    found: dict[str, list[Any]] = {}
    for line in filter(None, map(str.strip, listing.splitlines())):
        kind, created, files, path = line.split("|", 3)
        found[path] = [kind, created, int(files)]
    return found


def not_kept(before: Mapping[str, list[Any]], now: Mapping[str, list[Any]]) -> list[str]:
    """What of `before` did not come through, each with what became of it."""
    lost = []
    for path, (_kind, created, files) in before.items():
        if path not in now:
            lost.append(f"{path} is missing")
        elif now[path][1] != created:
            lost.append(f"{path} was made anew")
        elif now[path][2] < files:
            lost.append(f"{path} holds {now[path][2]} of its {files} files")
    return lost


@dataclass
class Seen:
    """What `PROBE` printed on HOST, read."""

    busy: bool
    installed: str  # the oldest version, "" for none
    files: dict[str, list[Any]]
    last: re.Match[str] | None  # the new worker's newest verdict on it
    runs: list[str]  # when each finished run ended, oldest first
    taken: str  # the newest run that acted on it or found it in use, "" for none
    cut: bool  # the newest run started never finished, and is not running
    offered: str | None  # the newer version winget has, "" for none, None for no answer
    named: str  # when the log first named a version newer than the installed, "" for never

    @property
    def ran(self) -> str:
        """When the newest finished run ended, "" for none."""
        return self.runs[-1] if self.runs else ""

    def behind(self, record: Mapping[str, Any]) -> bool:
        """Whether there is a newer version for the worker to put on (`note_offer`)."""
        old = not same_release(self.installed, WANTED)
        return bool(self.installed) and (old or "offered_since" in record)

    def passed_over(self, record: Mapping[str, Any]) -> int:
        """The finished runs since it was last taken up that left it behind. One that ended
        before the version was offered had nothing to take up; the one that named it did."""
        if not self.behind(record):
            return 0
        since, offered = max(SINCE, self.taken), record.get("offered_since", "")
        return sum(at > since and at >= offered for at in self.runs)

    @property
    def upgraded(self) -> bool:
        """The worker says it was, and Windows bears it out."""
        last = self.last
        return bool(
            last and last["verdict"] == "upgraded" and same_release(self.installed, last["new"])
        )

    @property
    def state(self) -> list[str]:
        """What moves when anything but the owner has been at it."""
        return [self.last["at"] if self.last else "", self.installed]


def started(text: str) -> float:
    """When the worker last began a run, from the times it saves; 0 for never."""
    try:
        return float(json.loads(text).get(VERB, 0))
    except (ValueError, AttributeError, TypeError):
        return 0.0


def look(text: str) -> Seen:
    said = sections(text)
    log = [line.strip() for line in said["log"].splitlines()]
    runs = sorted({match["at"] for line in log if (match := RUN.match(line))})
    verdicts = [m for line in log if (m := LINE.match(line)) and m["at"] >= SINCE]
    taken = {m["at"] for line in log if (m := LINE.match(line) or IN_USE.match(line))}
    ran = runs[-1] if runs else ""
    busy = said["task"].strip() == "Running"
    # The log's times are whole seconds, cut short.
    unfinished = started(said["started"]) > (moment(ran).timestamp() + 1 if ran else 0)
    installed = sorted(filter(None, map(str.strip, said["installed"].splitlines())), key=numbers)
    oldest = installed[0] if installed else ""
    row = OFFER.search(said["offered"])
    named = [m for line in log if (m := NAMED.match(line))] if oldest else []
    return Seen(
        busy=busy,
        installed=oldest,
        files=owner_files(said["files"]),
        last=verdicts[-1] if verdicts else None,
        runs=runs,
        taken=max(taken, default=""),
        cut=unfinished and not busy,
        offered=(row["new"] or "") if row else None,
        named=min((m["at"] for m in named if not same_release(oldest, m["new"])), default=""),
    )


def note_offer(seen: Seen, record: dict[str, Any], now: _dt.datetime) -> None:
    """Keep in `record` since when there has been a newer version than the one installed, by
    winget or, where it does not answer, by the worker's log. No answer forgets nothing."""
    if seen.offered or (seen.offered is None and seen.named):
        read_at = f"{now.astimezone(_dt.UTC):%Y-%m-%dT%H:%M:%SZ}"
        record.setdefault("offered_since", seen.named or read_at)
    elif seen.offered is not None:
        record.pop("offered_since", None)


def settle_files(seen: Seen, record: dict[str, Any]) -> list[str]:
    """What the owner lost to the worker, and `record` brought up to date. While nothing but
    the owner has been at it, what is there now becomes the "before"."""
    here = {kind for kind, _created, _files in seen.files.values()}
    lost = [f"no {kind} at all" for kind in KINDS if kind not in here]
    if seen.state != record["state"] or seen.cut or record.get("hurt"):
        lost += not_kept(record["before"], seen.files)
    if not seen.busy:
        record["hurt"] = bool(lost)
        if seen.installed and not lost and not seen.cut:
            record.update(state=seen.state, before=seen.files)
    return lost


def unrun(seen: Seen, record: dict[str, Any], now: _dt.datetime) -> float:
    """`hours_unrun`, `record` moved on to `now`."""
    before, record["at"] = record.get("at"), now.isoformat()
    due = moment(seen.ran or SINCE) + RUN_DUE
    if not seen.behind(record) or now < due:
        record["unrun"] = 0.0
    elif before and not seen.busy:
        gap = min(now - max(moment(before), due), LONGEST_GAP)
        record["unrun"] = record.get("unrun", 0.0) + max(gap.total_seconds(), 0) / 3600
    return round(record.get("unrun", 0.0), 2)


def measure(
    text: str, record: dict[str, Any], now: _dt.datetime
) -> tuple[list[str], dict[str, float]]:
    """What to say about HOST, and its readings, from what `PROBE` printed there."""
    seen = look(text)
    lost = settle_files(seen, record)
    note_offer(seen, record, now)
    last = seen.last
    offered = "winget did not answer" if seen.offered is None else seen.offered or "none"
    lines = [
        f"Android Studio installed: {seen.installed or 'none'}",
        f"newer version offered: {offered}",
        f"the worker's last word: {last.string if last else 'none yet'}",
        f"its last finished run: {seen.ran or 'none'}",
        f"the owner's things compared: {len(record['before'])}",
    ]
    if seen.busy:
        lines.append("the worker is running now")
    if seen.cut:
        lines.append("the worker's newest run was cut short")
    return lines + lost, {
        "replaced": int(seen.upgraded),
        "failed": int(last is not None and not seen.upgraded),
        "gone": int(not seen.installed and not seen.busy),
        "owner_files_missing": len(lost),
        "passed_over": seen.passed_over(record),
        "hours_unrun": unrun(seen, record, now),
    }


def load(path: Path) -> dict[str, Any]:
    """The record; a missing or broken one starts from `BASELINE`."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        found = None
    if isinstance(found, dict) and found.get("before") and "state" in found:
        return found
    return {"state": ["", BASELINE_INSTALLED], "before": owner_files(BASELINE)}


def save(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fresh.write_text(json.dumps(record, indent=1), encoding="utf-8")
    os.replace(fresh, path)


def main(argv: list[str], now: _dt.datetime | None = None) -> int:
    host, path = argv[0], Path(argv[1])
    record = load(path)
    try:
        lines, readings = measure(ask(host, PROBE), record, now or _dt.datetime.now(_dt.UTC))
        record["readings"] = readings
    except Off as error:
        lines = [f"{host} is off, so these are its last readings: {error}"]
        readings = {**dict.fromkeys(READINGS, 0), **record.get("readings", {})}
        record.pop("at", None)
    except Unreadable as error:
        print(f"{host} could not be read: {error}")
        return 1
    save(path, record)
    print("\n".join([*lines, *(f"{name} = {value}" for name, value in readings.items())]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
