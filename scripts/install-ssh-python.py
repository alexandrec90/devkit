#!/usr/bin/env python3
"""Make the junctions uv reaches its Pythons by ones an SSH login may follow.

uv starts every Python it manages through a minor-version junction
(`cpython-3.14-windows-x86_64-none`), and so do the venvs it makes and the `python` in
`~/.local/bin`. Windows' SSH server runs each login under the redirection-trust policy,
which refuses a link an unelevated process made (WinError 448, "untrusted mount point").
So on desktop-ml5f3pj on 2026-12-21, with `uv` itself on PATH (`install-ssh-path.py`),
`uv --version` answered over SSH while `uv run`, `uv venv` and `python` all failed.

**The same junction, made again by an administrator's process, is followed by every
login**, and uv neither notices nor cares. Every PC's SSH login is an administrator's, so:

- run over SSH or elevated, `--yes` replaces each refused junction itself;
- run unelevated, as `installers.py` does on every maintenance pass, it has a peer do it:
  ssh to one, and from there back to this PC, where the first case holds.

`machine-apps.py` runs this after it moves a uv Python to a new patch, since uv makes that
junction afresh, unelevated.

**What would be refused is tried, not guessed** (`refused`): a child process puts itself
under the same policy and follows each junction, so an ordinary login sees what an SSH one
would. Who owns the junction would be a guess.

**Exit codes**, matching every other installer: 0 current, 1 needs doing, 2 left alone --
not Windows, no uv junction, or no peer set up to go through -- or, from `--yes`, failed.
With every peer off, `--yes` says so and exits 0: the next pass tries again, and
`checks/uv-runs-over-ssh.toml` is red for as long as it stays undone.

No `TASK_NAME`/`GROUP`: this registers no scheduled job. Stdlib only, tested in
`tests/test_install_ssh_python.py`.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import elevated_request
import fleet
import fleet_ssh
import worktree_env

NAME = "install-ssh-python"
SCRIPT = Path(__file__).resolve()
WINDOWS = sys.platform == "win32"
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROBE_TIMEOUT = 30
# Two logins and two interpreter starts.
HOP_TIMEOUT = 90
# ssh's own exit code for a connection it could not make, and `fleet_ssh.spawn`'s for a
# command that hung or never started.
UNREACHABLE = (255, 124)

# A junction on its way in, and one on its way out: named so a run cut short is tidied.
FRESH = ".devkit-new"
SPENT = ".devkit-old"

# Run in a child, because a process cannot leave the policy again. 16 is
# `ProcessRedirectionTrustPolicy` and 1 its `EnforceRedirectionTrust` flag; a Windows with
# no such policy refuses the call, and nothing there refuses a junction either.
PROBE = """
import ctypes, os, sys
flags = ctypes.c_uint32(1)
if ctypes.WinDLL("kernel32").SetProcessMitigationPolicy(16, ctypes.byref(flags), 4):
    for link in sys.argv[1:]:
        try:
            os.stat(os.path.join(link, "python.exe"))
        except OSError as error:
            if error.winerror == 448:
                print(link)
"""

Spawn = Callable[[Sequence[str], int], tuple[int, str]]


def python_root() -> Path | None:
    """The folder uv keeps its Pythons in, or None when there is none here."""
    named = os.environ.get("UV_PYTHON_INSTALL_DIR", "")
    roaming = os.environ.get("APPDATA", "")
    root = Path(named) if named else Path(roaming) / "uv" / "python" if roaming else None
    return root if root is not None and root.is_dir() else None


def junctions(root: Path) -> list[Path]:
    """uv's junctions in `root`, without this script's own halfway names."""
    return sorted(
        path
        for path in root.iterdir()
        if path.is_junction() and not path.name.endswith((FRESH, SPENT))
    )


def cut_short(root: Path) -> list[Path]:
    """The junctions a run killed between its two renames left missing, by their own names."""
    gone = [
        path.with_name(path.name.removesuffix(SPENT))
        for path in root.iterdir()
        if path.is_junction() and path.name.endswith(SPENT)
    ]
    return sorted(path for path in gone if not os.path.lexists(path))


def refused(links: Sequence[Path]) -> list[Path]:
    """Those of `links` an SSH login is refused; raises OSError when it cannot be tried."""
    if not links:
        return []
    done = subprocess.run(
        [worktree_env.console_python(), "-I", "-S", "-c", PROBE, *map(str, links)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        timeout=PROBE_TIMEOUT,
        check=False,
        creationflags=NO_WINDOW,
    )
    if done.returncode:
        said = done.stderr.strip().splitlines()
        raise OSError(f"the link probe failed: {said[-1] if said else done.returncode}")
    held = set(done.stdout.splitlines())
    return [link for link in links if str(link) in held]


def make_junction(target: str, link: Path) -> None:
    if sys.platform != "win32":
        raise OSError("only Windows has junctions")
    import _winapi

    _winapi.CreateJunction(target, str(link))


def drop(link: Path) -> None:
    """Remove a junction, never what it points at."""
    if link.is_junction():
        link.rmdir()


def relink(link: Path) -> None:
    """Replace `link` with a junction to the same folder, made by this process. Made beside
    it and renamed in, so a Python starting meanwhile misses it for two renames at most; a
    second rename that fails puts the old one back."""
    fresh, spent = link.with_name(link.name + FRESH), link.with_name(link.name + SPENT)
    drop(fresh)
    if not os.path.lexists(link):
        spent.rename(link)
    drop(spent)
    make_junction(os.readlink(link).removeprefix("\\\\?\\"), fresh)
    link.rename(spent)
    try:
        fresh.rename(link)
    except OSError:
        spent.rename(link)
        drop(fresh)
        raise
    drop(spent)


def is_elevated() -> bool:
    return sys.platform == "win32" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def peers() -> list[str]:
    """The PCs devkit's block in `~/.ssh/config` names: the ones it set SSH up both ways with."""
    try:
        text = (Path.home() / ".ssh" / "config").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return sorted(fleet_ssh.configured_hosts(text))


def here_command() -> list[str]:
    """This script on this PC as a peer's ssh spells it: under the login's home where it
    can be, since the login starts there. The interpreter is the real one, `python` on PATH
    being one of the things this mends."""
    home = Path.home()
    inside = fleet_ssh.interpreter_under_home(home)
    python = fleet.remote_program(inside) if inside else elevated_request.real_interpreter()
    try:
        script = SCRIPT.relative_to(home.resolve()).as_posix()
    except ValueError:
        script = SCRIPT.as_posix()
    return [python, script, "--yes", "--here"]


def through_a_peer(hosts: Sequence[str], run: Spawn = fleet_ssh.spawn) -> tuple[int, str]:
    """Have the first peer that answers run this back here: its exit code and last line. 0
    when none could be reached, saying so."""
    command = here_command()
    if any(" " in word for word in command):  # two shells deep, no quoting survives
        return 2, f"a path with a space cannot be sent through a peer: {' '.join(command)}"
    for host in hosts:
        code, out = run([*fleet.SSH, host, *fleet.SSH, handoff.this_host(), *command], HOP_TIMEOUT)
        if code in UNREACHABLE:
            continue
        said = out.strip().splitlines()
        return code, f"through {host}: {said[-1] if said else f'exit {code}'}"
    return 0, f"not done yet: none of {', '.join(hosts)} answered; the next pass tries again"


def replace_all(links: Sequence[Path]) -> tuple[int, str]:
    """Replace each of `links` from this process, then try them again."""
    try:
        for link in links:
            relink(link)
        left = refused(links)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 2, f"FAILED: {error}"
    if left:
        return 2, f"FAILED: still refused after being made again: {named(left)}"
    return 0, f"an SSH login can now follow {named(links)}"


def named(links: Sequence[Path]) -> str:
    return ", ".join(link.name for link in links)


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
        help="apply: replace each refused junction, through a peer when not elevated",
    )
    parser.add_argument(
        "--here",
        action="store_true",
        help="never go through a peer: what a peer is asked to run",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether an SSH login can start uv's Pythons; exit 1 when it cannot",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="nothing to take off: the junctions are uv's, and lead where they always did",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.uninstall:
        print(f"{NAME}: nothing to take off; the junctions are uv's own")
        return 0
    root = python_root() if WINDOWS else None
    links = junctions(root) if root else []
    missing = cut_short(root) if root else []
    if not links and not missing:
        print(f"{NAME}: no uv-managed Python here -- left alone")
        return 2
    held = refused(links) + missing
    if not held:
        print(f"{NAME}: an SSH login can follow {named(links)}")
        return 0
    return settle(held, args)


def settle(held: Sequence[Path], args: argparse.Namespace) -> int:
    """Report, plan or replace the junctions in `held`, as `args` asks."""
    direct = args.here or is_elevated()
    hosts = [] if direct else peers()
    if not direct and not hosts:
        print(f"{NAME}: no peer in ~/.ssh/config to go through -- left alone ({named(held)})")
        return 2
    if args.check:
        print(
            f"{NAME}: an SSH login cannot follow {named(held)}, so uv and python fail there. "
            f"Re-run: {elevated_request.real_interpreter()} {SCRIPT} --yes",
            file=sys.stderr,
        )
        return 1
    if args.dry_run:
        print(f"Would make again, {'here' if direct else 'through a peer'}: {named(held)}")
        print("\nDry run -- nothing changed. Re-run with --yes.")
        return 0
    code, said = replace_all(held) if direct else through_a_peer(hosts)
    print(f"{NAME}: {said}", file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
