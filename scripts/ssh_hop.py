"""Run one of devkit's scripts on this PC as an administrator, with nobody asked: every PC's
SSH login is an administrator's, so an unelevated process goes out to a peer over ssh and
from there back here.

`install-ssh-python.py` and `install-ssh-user-path.py` share it. Each is run back with
`--yes --here`, and `--here` is what keeps that second run from hopping again.

Stdlib only, tested in `tests/test_ssh_hop.py`.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_handoff as handoff
import elevated_request
import fleet
import fleet_ssh

# Two logins and two interpreter starts.
HOP_TIMEOUT = 90
# ssh's own exit code for a connection it could not make, and `fleet_ssh.spawn`'s for a
# command that hung or never started.
UNREACHABLE = (255, 124)

Spawn = Callable[[Sequence[str], int], tuple[int, str]]


def is_elevated() -> bool:
    return sys.platform == "win32" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def peers() -> list[str]:
    """The PCs devkit's block in `~/.ssh/config` names: the ones it set SSH up both ways with."""
    try:
        text = (Path.home() / ".ssh" / "config").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return sorted(fleet_ssh.configured_hosts(text))


def here_command(script: Path) -> list[str]:
    """`script` on this PC as a peer's ssh spells it: under the login's home where it can
    be, since the login starts there. The interpreter is the real one: `python` on PATH may
    be a link that login is refused."""
    home = Path.home()
    inside = fleet_ssh.interpreter_under_home(home)
    python = fleet.remote_program(inside) if inside else elevated_request.real_interpreter()
    try:
        spelled = script.relative_to(home.resolve()).as_posix()
    except ValueError:
        spelled = script.as_posix()
    return [python, spelled, "--yes", "--here"]


def through_a_peer(
    command: Sequence[str], hosts: Sequence[str], run: Spawn = fleet_ssh.spawn
) -> tuple[int, str]:
    """Have the first of `hosts` that answers run `command` back here: its exit code and
    last line. 0 when none could be reached, saying so."""
    if any(" " in word for word in command):  # two shells deep, no quoting survives
        return 2, f"a path with a space cannot be sent through a peer: {' '.join(command)}"
    for host in hosts:
        code, out = run([*fleet.SSH, host, *fleet.SSH, handoff.this_host(), *command], HOP_TIMEOUT)
        if code in UNREACHABLE:
            continue
        said = out.strip().splitlines()
        return code, f"through {host}: {said[-1] if said else f'exit {code}'}"
    return 0, f"not done yet: none of {', '.join(hosts)} answered; the next pass tries again"
