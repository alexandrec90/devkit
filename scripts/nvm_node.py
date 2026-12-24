"""Keep the Node that nvm for Windows installs current: `machine-apps.py`'s step for it.

`elevated_worker.SUCCESSORS` follows Node out of the major its winget package is named for.
A PC whose Node came from nvm has no such package: winget lists nvm itself and not the
Nodes it installed. On 2026-12-24 desktop-b9fc8vp was still on 24.21.0, two majors behind,
the night after every PC's Node was meant to move by itself.

nvm installs per user, so no administrator is needed. The newest long-term release is
installed beside the old one and made the default, as winget's own `OpenJS.NodeJS.LTS`
would move it: no month's wait, which is for the versions projects pin. The old version is
kept, since a checkout's `.nvmrc` may name it and it is the rollback. A default newer than
the newest long-term release is someone's choice and stays.

nvm keeps global npm packages per version, so the ones the old default had are copied
across; without that, switching would take each of their commands off PATH. npm and
corepack come with Node, and copying them would put the old npm over the new one, so with
nothing else installed nothing is copied.

`nvm use`, run here unelevated, makes the junction PATH reaches Node through again, and an SSH
login is refused one made so. `install-ssh-path.py` keeps the folder behind it on PATH too.

`host` and `report` are `machine-apps.py`'s `Host` and `Report`. Stdlib only, tested in
`tests/test_nvm_node.py`.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

INSTALLED = ("list", "--json")
# Unlimited, because nvm lists the newest twenty by default and the alphas and current
# releases of the next major can fill those.
RELEASES = ("ls-remote", "--no-limit", "--json")
LIST_TIMEOUT = 120
# A Node is about 100 MB; desktop-b9fc8vp has been seen at 1 MB/s.
INSTALL_TIMEOUT = 15 * 60
FINAL = re.compile(r"\d+\.\d+\.\d+")
# The global packages every Node carries.
BUNDLED = frozenset({"npm", "corepack"})


class Host(Protocol):
    @property
    def run(self) -> Callable[[Sequence[str], int], subprocess.CompletedProcess[str]]: ...
    @property
    def which(self) -> Callable[[str], str | None]: ...
    @property
    def online(self) -> Callable[[], bool]: ...


class Report(Protocol):
    def say(self, line: str, failed: bool = False, cause: str = "") -> None: ...


def rows(text: str) -> list[dict[str, object]] | None:
    """The versions in an nvm `--json` answer, or None when it holds none that can be read.
    nvm may write a sentence after the list."""
    try:
        found, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    if not isinstance(found, list):
        return None
    return [
        row
        for row in found
        if isinstance(row, dict) and FINAL.fullmatch(str(row.get("version", "")))
    ]


def key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def default_of(installed: Sequence[dict[str, object]]) -> str:
    """The version `node` runs outside any project's pin; "" when nvm has none."""
    return next((str(row["version"]) for row in installed if row.get("default") is True), "")


def newest_lts(releases: Sequence[dict[str, object]]) -> str:
    found = [str(row["version"]) for row in releases if row.get("lts") is True]
    return max(found, key=key, default="")


def own_globals(nvm: str, version: str) -> list[str]:
    """The global npm packages (or their scopes) someone installed under `version`."""
    folder = Path(nvm).parent / "installs" / f"v{version}" / "node_modules"
    if not folder.is_dir():
        return []
    names = {entry.name for entry in folder.iterdir() if entry.is_dir()}
    return sorted(name for name in names - BUNDLED if not name.startswith("."))


def last_line(done: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in f"{done.stdout}\n{done.stderr}".splitlines() if line.strip()]
    return lines[-1] if lines else f"exit {done.returncode}"


def listed(nvm: str, question: Sequence[str], host: Host) -> list[dict[str, object]] | None:
    """nvm's answer to `INSTALLED` or `RELEASES`, or None when it gave none."""
    return rows(host.run([nvm, *question], LIST_TIMEOUT).stdout or "")


def network_failure(what: str, report: Report, host: Host) -> None:
    """Say `what` went wrong: a failure, unless this PC is offline."""
    offline = not host.online()
    report.say(f"  {'offline' if offline else 'FAILED'}: {what}", failed=not offline)


def upgrade(yes: bool, report: Report, host: Host) -> None:
    """Move nvm's default Node to the newest long-term release. No nvm, or an nvm with no
    default, is nothing to do; offline is said and not failed."""
    nvm = host.which("nvm")
    if not nvm:
        return
    installed = listed(nvm, INSTALLED, host)
    if installed is None:
        report.say("  FAILED: nvm's list of its Nodes could not be read", failed=True)
        return
    old = default_of(installed)
    if not old:
        return
    new = newest_lts(listed(nvm, RELEASES, host) or [])
    if not new:
        network_failure("nvm's list of newer Nodes could not be read", report, host)
    elif key(new) <= key(old):
        return
    elif not yes:
        report.say(f"  would upgrade Node {old} -> {new} (nvm)")
    else:
        here = any(row["version"] == new for row in installed)
        move(nvm, old, new, here, report, host)


def move(nvm: str, old: str, new: str, here: bool, report: Report, host: Host) -> None:
    """Install `new` unless it is `here`, and make it the default in place of `old`."""
    if not here:
        carried = [f"--copy-from={old}"] if own_globals(nvm, old) else []
        done = host.run([nvm, "install", new, *carried], INSTALL_TIMEOUT)
        if done.returncode != 0:
            network_failure(f"nvm install: {last_line(done)}", report, host)
            return
    done = host.run([nvm, "use", new], LIST_TIMEOUT)
    # Read back: what counts is the Node that starts, not what nvm's exit code says.
    if default_of(listed(nvm, INSTALLED, host) or []) != new:
        report.say(f"  FAILED: nvm use: {last_line(done)}", failed=True)
        return
    report.say(f"  upgraded Node {old} -> {new} (nvm)")
    report.say(f"    roll back with: nvm use {old}")
