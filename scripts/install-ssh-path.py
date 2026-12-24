#!/usr/bin/env python3
"""Put the real folder of a linked `uv` or Node on the user PATH, so an SSH login finds it.

winget installs a portable tool under `WinGet\\Packages` and puts it on PATH as a symbolic
link in `WinGet\\Links`. Windows refuses an SSH login a link an unelevated user made
(WinError 448, "untrusted mount point"), so on desktop-ml5f3pj `uv` worked in every window
and was "not on PATH" for every session that reached the PC over SSH (8fa5ca07) -- which
is how a fixer or a QA session on one PC works on another. `machine_path.linked_folder`
reads where the link points; this puts that folder on the user PATH.

**Right before the folder holding the link, never at the end.** PowerShell, the shell an
SSH login lands in, takes the first `uv.exe` on PATH and fails on it ("No application is
associated with the specified file"); only some programs go on to the next one.

**Node, where nvm for Windows installed it.** nvm's PATH entry, `.nodejs`, is a junction to
the folder of its shims, and `nvm use` makes it again each time. An SSH login follows one an
administrator's process made and not one the user's did, so on desktop-b9fc8vp the first
Node `machine-apps.py` moved by itself took `node` away from every SSH session, while each
window there had the new one (#1240, 2026-12-24). The shims' own folder never moves.

**Never a folder named for a version.** One PATH held on to would keep the PC on it after
the next upgrade: nvm's link mode, where `.nodejs` points at one Node, is left alone. The
folder winget gives `uv` carries no version either.

**Exit codes**, matching every other installer: 0 current, 1 needs installing, 2 left
alone -- not Windows, a user PATH that cannot be read, or no tool here behind a link.

No `TASK_NAME`/`GROUP`: this registers no scheduled job, like `install-agent-env.py`.
`installers.py` runs it on every maintenance pass. Stdlib only, every decision an
importable function, tested in `tests/test_install_ssh_path.py`.
"""

from __future__ import annotations

import argparse
import ntpath
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_path

TOOLS = ("uv", "node")
NAME = "install-ssh-path"
ONE_VERSION = re.compile(r"\d+\.\d+\.\d+")


def without_folder(path: str, folder: str) -> str:
    """The PATH value `path` with each entry naming `folder` taken out."""
    return ";".join(raw for raw in path.split(";") if not machine_path.holds(raw, folder))


def with_folder(tool: str, path: str, folder: str) -> str:
    """The PATH value `path` with `folder` once, right before the entry whose link points
    into it, and every other entry as it was. A value already so comes back unchanged."""
    entries = without_folder(path, folder).split(";")
    links = (i for i, raw in enumerate(entries) if machine_path.linked_folder(tool, raw) == folder)
    at = next(links, len(entries))
    return ";".join([*entries[:at], folder, *entries[at:]])


def real_folder(tool: str, path: str) -> str:
    """The folder `tool`'s link on the user PATH `path` points into, whether or not it is on
    `path` already; "" with no link, with an install of its own ahead of the link, or with a
    folder that is one version's."""
    linked = (machine_path.linked_folder(tool, raw) for raw in path.split(";"))
    folder = next(filter(None, linked), "")
    if not folder or ONE_VERSION.search(ntpath.basename(folder)):
        return ""
    return folder if machine_path.linked_folder(tool, without_folder(path, folder)) else ""


def write_user_path(value: str) -> None:
    """Store `value` as the user PATH, keeping the registry kind it has: one rewritten as a
    plain string stops expanding its `%VAR%` entries. Nothing is told to re-read it: every
    new login does, and a running program can follow the link."""
    if sys.platform != "win32":
        raise OSError("the user PATH is in the registry, which only Windows has")
    import winreg

    access = winreg.KEY_READ | winreg.KEY_SET_VALUE
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, machine_path.USER_KEY, 0, access) as key:
        _old, kind = winreg.QueryValueEx(key, "Path")
        winreg.SetValueEx(key, "Path", 0, kind, value)


def build_parser() -> argparse.ArgumentParser:
    """The CLI, shaped like every installer's: the verbs in one exclusive group, and
    `--yes` / `--dry-run` in another so `--uninstall --yes` can be spelled."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="print the plan without changing anything (default)",
    )
    apply_mode.add_argument(
        "--yes",
        dest="dry_run",
        action="store_false",
        help="apply: add the folders, or confirm an --uninstall",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether an SSH login can find uv and Node; exit 1 when it cannot",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="take the folders off the user PATH (dry run unless --yes)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    user = machine_path.user_path()
    if user is None:
        print(f"{NAME}: no user PATH to read here -- left alone")
        return 2
    folders = {tool: folder for tool in TOOLS if (folder := real_folder(tool, user))}
    if not folders:
        print(f"{NAME}: no {' or '.join(TOOLS)} on the user PATH through a link -- left alone")
        return 2
    wanted, moves = user, {}
    for tool, folder in folders.items():
        before = wanted
        wanted = (
            without_folder(before, folder) if args.uninstall else with_folder(tool, before, folder)
        )
        if wanted != before:
            moves[tool] = folder
    if not moves:
        print(f"{NAME}: up to date ({', '.join(folders.values())})")
        return 0
    if args.check:
        for tool, folder in moves.items():
            print(
                f"{NAME}: the first {tool} on the user PATH is behind a link, which an SSH "
                f"login cannot follow; {folder} is not ahead of it. "
                f"Re-run: python scripts/{NAME}.py --yes",
                file=sys.stderr,
            )
        return 1
    verb = "take off the user PATH" if args.uninstall else "put ahead of its link on the user PATH"
    for folder in moves.values():
        print(f"Would {verb}: {folder}")
    if args.dry_run:
        print("\nDry run -- nothing changed. Re-run with --yes.")
        return 0
    try:
        write_user_path(wanted)
    except OSError as error:
        print(f"\n{NAME}: REFUSED -- {error}", file=sys.stderr)
        return 2
    print(f"\n{NAME}: user PATH written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
