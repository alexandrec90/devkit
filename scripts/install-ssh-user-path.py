#!/usr/bin/env python3
"""Give an SSH login its user PATH back where OpenSSH 10.4 drops it.

OpenSSH 10.4.0.0 for Windows builds a login's PATH as the machine's, then the user's, and
joins the two by the byte count Windows reports for the first. For a value holding
`%SystemRoot%` that count is larger than the expanded text (1196 bytes for 1176 on
desktop-900mt6f, 2026-12-27), so a NUL lands between the two and everything the user's
PATH holds is lost: `uv`, which winget puts there, was "not recognized" in every SSH
session while each window on the PC had it. PowerShell/Win32-OpenSSH#2474 has the report;
the fix is on its main branch, and no release carries it.

**With no `%VAR%` left in the machine PATH the count is exact**, so this writes those
entries out: `%SystemRoot%\\system32` becomes `C:\\WINDOWS\\system32`, the same folder in the
same place, in a value of the same registry kind. Only variables that are the same for
every account are written out (`MACHINE_WIDE`); one that is not is named and left alone.

Chosen over going back to OpenSSH 10.0, which restarts the one way into a PC with nobody
at it, and which the nightly upgrade would undo; and over putting the user's folders on
the machine PATH, where what a user can write would run as SYSTEM.

The machine PATH is an administrator's to write. Over SSH or elevated, `--yes` does it
itself; unelevated, as `installers.py` runs it every maintenance pass, it goes through a
peer (`ssh_hop.py`). An installer that adds a `%VAR%` entry later is put right the same way.

**Exit codes**, matching every other installer: 0 current, 1 needs doing, 2 left alone --
not Windows, an SSH server that is absent or not an affected one, or no peer to go through
-- or, from `--yes`, failed. With every peer off, `--yes` says so and exits 0.

No `TASK_NAME`/`GROUP`: this registers no scheduled job. Stdlib only, tested in
`tests/test_install_ssh_user_path.py`.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import elevated_request
import machine_path
import ssh_hop

NAME = "install-ssh-user-path"
SCRIPT = Path(__file__).resolve()
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SERVICE_KEY = r"SYSTEM\CurrentControlSet\Services\sshd"
VERSION_TIMEOUT = 20
# `sshd -V` leads with "OpenSSH_for_Windows_10.4p1". A fixed build that still calls itself
# 10.4 only has the same folders spelled out.
AFFECTED = re.compile(r"OpenSSH_for_Windows_10\.4(?!\d)")
VARIABLE = re.compile(r"%([^%;]+)%")
MACHINE_WIDE = frozenset(
    {"systemroot", "windir", "systemdrive", "programdata", "programfiles", "programfiles(x86)"}
)

is_elevated = ssh_hop.is_elevated
peers = ssh_hop.peers


def sshd_version() -> str:
    """What the SSH server registered as this PC's service says it is; "" with none."""
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, SERVICE_KEY) as key:
            image = str(winreg.QueryValueEx(key, "ImagePath")[0])
        done = subprocess.run(
            [os.path.expandvars(image).strip().strip('"'), "-V"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=VERSION_TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout + done.stderr).strip()


def written_out(path: str, env: Mapping[str, str] | None = None) -> str:
    """The PATH value `path` with each `MACHINE_WIDE` variable replaced by what it holds,
    and everything else, a variable that is not one included, as it was."""
    values = {name.lower(): value for name, value in (os.environ if env is None else env).items()}

    def value_of(match: re.Match[str]) -> str:
        name = match.group(1).lower()
        return values.get(name, match.group()) if name in MACHINE_WIDE else match.group()

    return VARIABLE.sub(value_of, path)


def write_machine_path(value: str) -> None:
    """Store `value` as the machine PATH, keeping the registry kind it has. Nothing is told
    to re-read it: each entry leads where it did."""
    if sys.platform != "win32":
        raise OSError("the machine PATH is in the registry, which only Windows has")
    import winreg

    access = winreg.KEY_READ | winreg.KEY_SET_VALUE
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, machine_path.ENVIRONMENT_KEY, 0, access) as key:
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
        help="apply: write the machine PATH, through a peer when not elevated",
    )
    parser.add_argument(
        "--here",
        action="store_true",
        help="never go through a peer: what a peer is asked to run",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether an SSH login gets the user PATH; exit 1 when it does not",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="nothing to take off: every entry leads where it always did",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.uninstall:
        print(f"{NAME}: nothing to take off; every machine PATH entry leads where it did")
        return 0
    path = machine_path.machine_path()
    if path is None or not AFFECTED.search(sshd_version()):
        print(f"{NAME}: no OpenSSH 10.4 server here -- left alone")
        return 2
    wanted = written_out(path)
    if others := VARIABLE.findall(wanted):
        print(f"{NAME}: the machine PATH holds %{others[0]}%, not one to write out -- left alone")
        return 2
    if wanted == path:
        print(f"{NAME}: an SSH login gets the user PATH")
        return 0
    return settle(wanted, args)


def settle(wanted: str, args: argparse.Namespace) -> int:
    """Report, plan or write `wanted` as the machine PATH, as `args` asks."""
    direct = args.here or is_elevated()
    hosts = [] if direct else peers()
    if not direct and not hosts:
        print(f"{NAME}: no peer in ~/.ssh/config to go through -- left alone")
        return 2
    if args.check:
        print(
            f"{NAME}: OpenSSH 10.4 drops the user PATH from every SSH login while the machine "
            f"PATH holds a %VAR%. Re-run: {elevated_request.real_interpreter()} {SCRIPT} --yes",
            file=sys.stderr,
        )
        return 1
    if args.dry_run:
        print(f"Would write the machine PATH, {'here' if direct else 'through a peer'}: {wanted}")
        print("\nDry run -- nothing changed. Re-run with --yes.")
        return 0
    if direct:
        code, said = apply(wanted)
    else:
        code, said = ssh_hop.through_a_peer(ssh_hop.here_command(SCRIPT), hosts)
    print(f"{NAME}: {said}", file=sys.stderr if code else sys.stdout)
    return code


def apply(wanted: str) -> tuple[int, str]:
    """Write `wanted` from this process, then read it back."""
    try:
        write_machine_path(wanted)
    except OSError as error:
        return 2, f"FAILED: {error}"
    if machine_path.machine_path() != wanted:
        return 2, "FAILED: the machine PATH does not read back as written"
    return 0, "machine PATH written out; the next SSH login gets the user PATH"


if __name__ == "__main__":
    raise SystemExit(main())
