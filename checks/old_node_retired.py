"""Measure for checks/old-node-retired-b9fc8vp.toml: is the unsupported Node off a PC, and
everything that needed it on one that is supported?

    old_node_retired.py HOST

Asks HOST over SSH what `nvm list` holds, which `node.exe` it has anywhere an installer or a
person puts one, what there asks for a Node by its version, and whether its shell's own
commands run; and endoflife.date what is out of support. Changes nothing there. A Node held in
`scripts/fleet-holds.toml` counts like any other: a hold says why it is still there, and what
was asked is that it goes. Prints four `name = value` lines:

- `old_node_retired`: 1 once HOST has no Node that is out of support, nvm's or not, and
  nothing there asks for one;
- `default_node_supported`: 1 while the Node HOST's shell runs is still supported;
- `old_nodes_elsewhere`: the unsupported Nodes outside nvm, where one moved rather than
  retired would be;
- `left_broken`: `node`, `npm` and `npx` where they do not run, and, once nvm has no
  unsupported Node, whatever still asks for one.

What asks for a Node: a version file, `engines` or `volta` in a checkout, a tracked script that
switches to one or names its folder, a scheduled task, a service, a program started at login,
PATH, and the settings the agents start their tools from. The global packages of 20.20.2 were
read by hand on 2026-12-28: npm and corepack alone, so none can go missing with it.

Copies in Temp and uv's cache are left out: tests and libraries unpack their own there. So is a
`node.exe` that does not say it is Node.js, as nvm's shim does not.

A PC that ssh cannot reach exits 255 with ssh's words, which `acceptance.py` reads to tell one
that is off. An answer that is not whole exits 1: it is no reading.

Run with the machine's Python, stdlib only. Tested in `tests/test_check_old_node_retired.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps_stay_current import Off, Unreadable, ask, sections
from old_nodes_named import FEED, majors, unsupported, update_coverage

import node_toolchain

COMMANDS = ("node", "npm", "npx")
# Node's own names for its long-term lines, which an `.nvmrc` may hold instead of a number.
LTS = {"gallium": "16", "hydrogen": "18", "iron": "20", "jod": "22", "krypton": "24"}
LISTED = re.compile(r"^[ \t]*(?:\*[ \t]*)?v?(\d+\.\d+\.\d+)\b", re.M)

# Sent as one encoded argument through cmd.exe, which takes 8191 characters: keep it short.
# Only the words that name a Node are printed, never the line they are in, since settings
# hold secrets.
PROBE = r"""
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$re = 'nvm(\.exe)? (use|exec|run) v?\d+|installs[\\/]+v\d+|node-v\d+|\bnode@v?\d+'
function Names($by, $text) { [regex]::Matches("$text", $re, 'IgnoreCase') | % { "$by|$($_.Value)" } }
'== nvm'; nvm list
'== commands'
foreach ($c in 'node', 'npm', 'npx') { $v = cmd /c "$c --version 2>nul"; "$c|$LASTEXITCODE|$v" }
'== nodes'
$in = @(gci $env:LOCALAPPDATA -Directory -Force -EA 0 | ? Name -notin 'Temp', 'uv', 'Application Data' | % { , @($_.FullName, 4) })
$in += $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, $env:APPDATA, "$HOME\.cache", "$HOME\scoop" | % { , @($_, 5) }
$in += , @($HOME, 2)
$in += Get-PSDrive -PSProvider FileSystem | % { , @($_.Root, 2) }
$in += $env:Path -split ';' | ? { $_ } | % { , @($_, 0) }
$in | % { gci -LiteralPath $_[0] -Filter node.exe -File -Recurse -Depth $_[1] -Force -EA 0 } |
    ? { $_.VersionInfo.ProductName -eq 'Node.js' } | % { "$($_.VersionInfo.ProductVersion)|$($_.FullName)" }
'== pins'
foreach ($d in gci "$HOME\vs-code" -Directory) {
    if (-not (Test-Path "$($d.FullName)\.git" -PathType Container)) { continue }
    cd $d.FullName; "checkout|$($d.Name)"
    foreach ($f in git ls-files | ? { $_ -match '(^|/)(\.nvmrc|\.node-version|\.tool-versions|package\.json)$' }) {
        $t = gc $f -Raw -EA 0
        if ($f -like '*.json') { $j = ConvertFrom-Json $t; $t = $j.engines.node, $j.volta.node }
        elseif ($f -like '*.tool-versions') { $t = [regex]::Match($t, '(?m)^node(js)? +(\S+)').Groups[2].Value }
        $t | ? { $_ } | % { "pin|$($d.Name)/$f|$(($_.Trim() -split '\r?\n')[0])" }
    }
    git grep -oIiE 'nvm(\.exe)? (use|exec|run) v?[0-9]+|installs[\\/]+v[0-9]+|\bnode@v?[0-9]+' -- '*.ps1' '*.cmd' '*.bat' '*.sh' '*.json' '*.toml' '*.py' ':!*-lock.json' ':!*tests/*' ':!checks' ':!.devkit-queue' |
        % { "names|$($d.Name)/$($_ -replace ':([^:]*)$', '|$1')" }
}
'== callers'
Get-ScheduledTask | % { $n = $_.TaskName; $_.Actions | % { Names "task $n" "$($_.Execute) $($_.Arguments) $($_.WorkingDirectory)" } }
gcim Win32_Service | % { Names "service $($_.Name)" $_.PathName }
gcim Win32_StartupCommand | % { Names "login $($_.Name)" $_.Command }
'User', 'Machine' | % { Names "$_ PATH" ([Environment]::GetEnvironmentVariable('Path', $_)) }
"$HOME\.claude.json", "$HOME\.claude\settings.json", "$HOME\.codex\config.toml", "$env:APPDATA\Code\User\settings.json", "$HOME\.npmrc" |
    % { Names $_ (gc $_ -Raw -EA 0) }
'== end'
"""


@dataclass(frozen=True)
class Seen:
    """What `PROBE` printed, read."""

    listed: list[str]  # full versions, by `nvm list`
    default: str  # the major the shell runs, "" where `node` does not
    broken: list[str]  # the commands of Node's own that do not run
    elsewhere: list[tuple[str, str]]  # (major, path) of each Node outside nvm
    pins: list[tuple[str, str]]  # (file, the versions it takes)
    named: list[tuple[str, str]]  # (who, the major)


def cells(text: str, count: int) -> list[list[str]]:
    """The rows of `count` cells in a section, the last one keeping any bar it holds."""
    rows = [line.strip().split("|", count - 1) for line in text.splitlines()]
    return [row for row in rows if len(row) == count]


def look(text: str) -> Seen:
    """`Unreadable` where a part that always finds something found nothing."""
    said = sections(text)
    listed = LISTED.findall(said["nvm"])
    found = [(version.lstrip("v"), path) for version, path in cells(said["nodes"], 2)]
    ours = {version for version, path in found if re.search(r"\\nvm\\installs\\", path, re.I)}
    if not listed or not ours.issuperset(listed):
        raise Unreadable(f"nvm lists {listed}, and the search of its disk found {sorted(ours)}")
    ran = {name: (code, version) for name, code, version in cells(said["commands"], 3)}
    if set(ran) != set(COMMANDS):
        raise Unreadable(f"only {sorted(ran)} were tried")
    if "checkout|" not in said["pins"]:
        raise Unreadable("no checkout was found")
    rows = [row for row in cells(said["pins"], 3) if row[0] in ("pin", "names")]
    named = [(who, what) for kind, who, what in rows if kind == "names"]
    named += [(who, what) for who, what in cells(said["callers"], 2)]
    return Seen(
        listed=listed,
        default="".join(majors([ran["node"][1].strip()])),
        broken=[name for name in COMMANDS if ran[name][0] != "0" or not ran[name][1]],
        elsewhere=sorted(
            {
                (version.split(".")[0], path)
                for version, path in found
                if not re.search(r"\\nvm\\installs\\", path, re.I)
            }
        ),
        pins=[(who, what) for kind, who, what in rows if kind == "pin"],
        named=[(who, re.findall(r"\d+", what)[-1]) for who, what in named],
    )


def only_old(spec: str, ended: Collection[str], cycles: Iterable[str]) -> bool:
    """Whether a pin takes a Node out of support and none that is supported. One nothing here
    can read is judged by the numbers in it."""
    alias = LTS.get(spec.removeprefix("lts/").lower())
    if alias:
        return alias in ended
    # Every line's first and last release, and the ones the pin itself names.
    tried = {(int(c), minor, 99) for c in cycles if c.isdigit() for minor in (0, 999)}
    written = re.findall(r"\d+(?:\.\d+){0,2}", spec)
    tried |= {v for v in map(node_toolchain.parse_version, written) if v}
    try:
        taken = {str(v[0]) for v in tried if node_toolchain.satisfies(v, spec.lstrip("v"))}
    except ValueError:
        taken = {one.split(".")[0] for one in written}
    return bool(taken) and taken <= set(ended)


def asking(seen: Seen, ended: Collection[str], cycles: Collection[str]) -> list[str]:
    """What on the PC still asks for a Node that is out of support."""
    pins = [f"{who} pins {spec}" for who, spec in seen.pins if only_old(spec, ended, cycles)]
    return pins + [f"{who} names Node {major}" for who, major in seen.named if major in ended]


def readings(
    seen: Seen, ended: Collection[str], cycles: Collection[str]
) -> tuple[dict[str, int], list[str]]:
    """The four numbers, and a line on each thing that is not right."""
    old = [version for version in seen.listed if version.split(".")[0] in ended]
    moved = [path for major, path in seen.elsewhere if major in ended]
    asks = asking(seen, ended, cycles)
    lines = [f"nvm's Node {version} is out of support and still installed" for version in old]
    lines += [f"{path} is out of support" for path in moved]
    lines += asks + [f"{name} does not run" for name in seen.broken]
    numbers = {
        "old_node_retired": int(not (old or moved or asks)),
        "default_node_supported": int(bool(seen.default) and seen.default not in ended),
        "old_nodes_elsewhere": len(moved),
        "left_broken": len(seen.broken) + (0 if old else len(asks)),
    }
    return numbers, lines


def main(argv: list[str]) -> int:
    host = argv[0]
    try:
        seen = look(ask(host, PROBE))
    except Off as off:
        print(off, file=sys.stderr)
        return 255
    except Unreadable as error:
        print(f"{host} could not be read: {error}", file=sys.stderr)
        return 1
    feed = json.loads(update_coverage.fetch(FEED))
    ended = unsupported(feed, _dt.datetime.now(_dt.UTC).date().isoformat())
    numbers, lines = readings(seen, ended, {str(row["cycle"]) for row in feed})
    for line in lines:
        print(f"  {host}: {line}")
    for name, value in numbers.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
