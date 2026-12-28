"""Measure for checks/android-studio-replaced.toml: did the elevated worker replace an app
whose installer refuses upgrades, on the PC that has one?

    android_studio_replaced.py HOST

Reads HOST over SSH and changes nothing there: the elevated worker's own log, and, apart from
it, the version Android Studio registered with Windows, its program file and the owner's
settings and SDK. Prints four `name = value` lines:

- `replaced`: 1 once the log says it was upgraded, by a worker that can replace it, and
  Windows has that version installed;
- `failed`: 1 while the worker's newest word on it is a failure;
- `gone`: 1 where the worker has finished with it and it is not installed. While the worker is
  between the two steps it is missing with nothing logged yet, which is named and not counted;
- `owner_files_missing`: how many of its settings, SDK and `.android` folders are missing.

A PC that is off has measured nothing: every reading is 0. One that answers and cannot be
read exits 1. Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps_stay_current import Off, Unreadable, ask, numbers, sections

APP = "Google.AndroidStudio"
# When the worker that can replace an app was installed on every PC then on; its log is in UTC.
# A line before this is the old worker's, which could only fail.
SINCE = "2026-12-27T22:30:00Z"
LINE = re.compile(
    r"^(?P<at>\S+Z) upgrade-machine-apps: (?P<verdict>upgraded|FAILED)\b.*?"
    rf"{re.escape(APP)} (?P<old>\S+) -> (?P<new>\S+)"
)
FOLDERS = ("settings", "sdk", ".android")

# The program is looked for beside the icon Windows was given: that names `studio.exe`, and
# 2025.2 on desktop-ml5f3pj has only `studio64.exe`.
PROBE = r"""
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
'== log'
Get-Content 'C:\ProgramData\devkit\elevated\worker.log' -EA 0 | Select-String -SimpleMatch 'Google.AndroidStudio' |
    ForEach-Object { $_.Line }
'== installed'
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -EA 0 |
    Where-Object { $_.DisplayName -like 'Android Studio*' -and $_.DisplayIcon } |
    Where-Object { Test-Path "$(Split-Path $_.DisplayIcon.Trim('"'))\studio*.exe" } |
    ForEach-Object { $_.DisplayVersion } | Select-Object -First 1
'== folders'
if (Test-Path "$env:APPDATA\Google\AndroidStudio*") { 'settings' }
if (Test-Path "$env:LOCALAPPDATA\Android\Sdk\*") { 'sdk' }
if (Test-Path "$HOME\.android\*") { '.android' }
'== end'
"""


def same_release(installed: str, wanted: str) -> bool:
    """Whether `installed`, which Windows is told as `2026.2`, is `wanted`, winget's
    `2026.2.3.7`, or newer."""
    here = numbers(installed)
    return bool(here) and here >= numbers(wanted)[: len(here)]


def measure(text: str) -> tuple[list[str], dict[str, int]]:
    """What to say about HOST, and its readings, from what `PROBE` printed there."""
    said = sections(text)
    installed = said["installed"].strip()
    found = [match for line in said["log"].splitlines() if (match := LINE.match(line.strip()))]
    runs = [match for match in found if match["at"] >= SINCE]
    last = runs[-1] if runs else None
    upgraded = last is not None and last["verdict"] == "upgraded"
    missing = [name for name in FOLDERS if name not in said["folders"].split()]
    lines = [f"Android Studio installed: {installed or 'none'}"]
    lines.append(f"the worker's last word: {last.string if last else 'none yet'}")
    if not installed and last is None:
        lines.append("not installed with no run logged: the worker may be part-way through")
    if missing:
        lines.append(f"missing: {', '.join(missing)}")
    return lines, {
        "replaced": int(upgraded and last is not None and same_release(installed, last["new"])),
        "failed": int(last is not None and not upgraded),
        "gone": int(last is not None and not installed),
        "owner_files_missing": len(missing),
    }


def main(argv: list[str]) -> int:
    host = argv[0]
    try:
        lines, readings = measure(ask(host, PROBE))
    except Off as error:
        lines = [f"{host} is off: {error}"]
        readings = dict.fromkeys(("replaced", "failed", "gone", "owner_files_missing"), 0)
    except Unreadable as error:
        print(f"{host} could not be read: {error}")
        return 1
    print("\n".join([*lines, *(f"{name} = {value}" for name, value in readings.items())]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
