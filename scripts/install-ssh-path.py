#!/usr/bin/env python3
"""Put the real folder of a winget-linked `uv` on the user PATH, so an SSH login finds it.

winget installs a portable tool under `WinGet\\Packages` and puts it on PATH as a symbolic
link in `WinGet\\Links`. Windows refuses an SSH login a link an unelevated user made
(WinError 448, "untrusted mount point"), so on desktop-ml5f3pj `uv` worked in every window
and was "not on PATH" for every session that reached the PC over SSH (8fa5ca07) -- which
is how a fixer or a QA session on one PC works on another. `machine_path.linked_folder`
reads where the link points; this puts that folder on the user PATH.

**Right before the folder holding the link, never at the end.** PowerShell, the shell an
SSH login lands in, takes the first `uv.exe` on PATH and fails on it ("No application is
associated with the specified file"); only some programs go on to the next one.

**Only `uv`**, because devkit provisions nothing without it. The folder's name carries no
version, so a winget upgrade does not move it.

**Exit codes**, matching every other installer: 0 current, 1 needs installing, 2 left
alone -- not Windows, a user PATH that cannot be read, or a `uv` that needs no link.

No `TASK_NAME`/`GROUP`: this registers no scheduled job, like `install-agent-env.py`.
`installers.py` runs it on every maintenance pass. Stdlib only, every decision an
importable function, tested in `tests/test_install_ssh_path.py`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_path

TOOL = "uv"
NAME = "install-ssh-path"


def without_folder(path: str, folder: str) -> str:
    """The PATH value `path` with each entry naming `folder` taken out."""
    return ";".join(raw for raw in path.split(";") if not machine_path.holds(raw, folder))


def with_folder(path: str, folder: str) -> str:
    """The PATH value `path` with `folder` once, right before the entry whose link points
    into it, and every other entry as it was. A value already so comes back unchanged."""
    entries = without_folder(path, folder).split(";")
    links = (i for i, raw in enumerate(entries) if machine_path.linked_folder(TOOL, raw) == folder)
    at = next(links, len(entries))
    return ";".join([*entries[:at], folder, *entries[at:]])


def real_folder(path: str) -> str:
    """The folder `TOOL`'s link on the user PATH `path` points into, whether or not it is on
    `path` already; "" with no link, or with an install of its own ahead of the link."""
    folder = machine_path.linked_folder(TOOL, path, is_file=lambda _candidate: False)
    if folder and machine_path.linked_folder(TOOL, without_folder(path, folder)):
        return folder
    return ""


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
        help="apply: add the folder, or confirm an --uninstall",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether an SSH login can run uv; exit 1 when it cannot",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="take the folder off the user PATH (dry run unless --yes)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    user = machine_path.user_path()
    if user is None:
        print(f"{NAME}: no user PATH to read here -- left alone")
        return 2
    folder = real_folder(user)
    if not folder:
        print(f"{NAME}: no {TOOL} on the user PATH through a link -- left alone")
        return 2
    wanted = (without_folder if args.uninstall else with_folder)(user, folder)
    if wanted == user:
        print(f"{NAME}: up to date ({folder})")
        return 0
    if args.check:
        print(
            f"{NAME}: the first {TOOL} on the user PATH is a link, which an SSH login cannot "
            f"follow; {folder} is not ahead of it. Re-run: python scripts/{NAME}.py --yes",
            file=sys.stderr,
        )
        return 1
    verb = "take off the user PATH" if args.uninstall else "put ahead of its link on the user PATH"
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
