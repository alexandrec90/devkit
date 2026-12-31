#!/usr/bin/env python3
"""Make each PC's year-long fixer token: one browser approval each, all from this PC.

    python scripts/setup-fixer-token.py                      # this PC
    python scripts/setup-fixer-token.py --pc desktop-b9fc8vp --pc alex-pc

Runs `claude setup-token`, which opens the browser and prints a token, takes the token off
the clipboard, and has the PC it is for save it (`fixer_token.py store`, over SSH for
another PC, on stdin so it is on no command line). The PC tries it before saving it. One
token per PC, so one that leaks or is revoked stops one PC. Nothing prints a token but
`claude setup-token` itself.

It waits for a person, so no job runs it.
"""

from __future__ import annotations

import argparse
import getpass
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import fixer_token
import fleet
import fleet_ssh
import rc_machine

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_TIMEOUT = 180

Run = Callable[..., subprocess.CompletedProcess]


def clipboard(run: Run = subprocess.run) -> str:
    """What the person copied. Off Windows, or where the clipboard cannot be read, a prompt
    that does not show what is pasted."""
    shell = shutil.which("powershell")
    if shell:
        input("Copy the token, then press Enter here. ")
        done = run(
            [shell, "-NoProfile", "-Command", "Get-Clipboard -Raw; Set-Clipboard -Value ' '"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if done.returncode == 0:
            return done.stdout
    return getpass.getpass("Paste the token (it is not shown): ")


def store_argv(host: str, here: str, facts: fleet_ssh.Known | None) -> list[str]:
    """What saves a token on `host`, reading it from stdin."""
    if host == here:
        return [sys.executable, str(REPO_ROOT / "scripts" / "fixer_token.py"), "store"]
    return fleet.remote_for(host, REPO_ROOT, "fixer_token.py", "store", facts=facts)


def set_up(
    host: str, here: str, facts: fleet_ssh.Known | None, read: Callable[[], str], run: Run
) -> str:
    """Make and save one PC's token; why it was not saved, or ""."""
    claude = rc_machine.claude_executable()
    if not claude:
        return "claude is not on PATH here, nor under ~/.local/bin"
    if run([claude, "setup-token"], check=False).returncode != 0:
        return "`claude setup-token` did not finish"
    token = "".join(read().split())
    if not fixer_token.TOKEN.fullmatch(token):
        return "what was copied is not the token (sk-ant-oat...)"
    try:
        done = run(
            store_argv(host, here, facts),
            input=token,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=STORE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    if done.returncode == 0:
        return ""
    return (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-300:]


def main(argv: Sequence[str] | None = None, read=clipboard, run: Run = subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--pc", action="append", help="a PC to make one for; default this one")
    here = handoff.this_host()
    hosts = [handoff.host_key(pc) for pc in parser.parse_args(argv).pc or [here]]
    facts = fleet.known_here(REPO_ROOT) if set(hosts) - {here} else None
    failed = False
    for host in hosts:
        print(f"\n{host}: approve the sign-in in the browser.")
        why = set_up(host, here, facts, read, run)
        failed = failed or bool(why)
        print(f"{host}: {'NOT saved -- ' + why if why else 'saved, good for a year'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
