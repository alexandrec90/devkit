"""Who has this PC's desktop: one unattended session or test run at a time.

110940cb: on 2026-12-26 a robo QA session and an after-merge task of the same project both
waited on `owner_presence.py` for a free PC, and both were told it was free within a
minute. That look knows the owner and nothing of another session, so the two would have
driven one tray and one game together.

The lease is a file under the devkit checkout's `logs/`, which every session's look and
the scheduled end-to-end job share. It is taken by `owner_presence.py` when it answers
"free" and by `e2e-pass.run_due` around each run. It ends when its holder gives it back or
at its `until`, so a session that died holds nobody up for longer than `LOOK_MINUTES`.

Stdlib only. Tested in `tests/test_desktop_lease.py`.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LEASE = Path("logs") / "desktop-lease.json"

# How long one look keeps the desktop for the session that made it: each step that shows
# something is preceded by a look, so this outlasts one step, not a session.
LOOK_MINUTES = 30.0


@dataclass(frozen=True)
class Lease:
    who: str  # what tells one holder from another: a session's id
    name: str  # what a person or another session would recognise it by
    until: float  # epoch seconds

    def __str__(self) -> str:
        end = time.strftime("%H:%M", time.localtime(self.until))
        return f"{self.name} has the desktop, until {end} at the latest"


def _read(path: Path) -> Lease | None:
    """The lease in the file, over or not. It is only ever put in place whole, so one that
    does not parse is nobody's."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return Lease(str(raw["who"]), str(raw["name"]), float(raw["until"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def holder(root: Path = REPO_ROOT, now: float | None = None) -> Lease | None:
    """Who has the desktop now, or None."""
    lease = _read(root / LEASE)
    return lease if lease and (time.time() if now is None else now) < lease.until else None


def take(
    who: str, name: str, minutes: float, root: Path = REPO_ROOT, now: float | None = None
) -> Lease | None:
    """None with the desktop `who`'s for `minutes` from now, a lease it already had
    renewed; otherwise the holder in the way.

    A new lease is hard-linked into place, which fails if the file is there, so of two
    that ask at once one is refused. A lease that is over is removed first. The answer is
    read back off the file, which names whoever got there first. A file that cannot be
    written is no evidence of another holder, so it stops nobody."""
    moment = time.time() if now is None else now
    path = root / LEASE
    mine = holder(root, moment)
    if mine and mine.who != who:
        return mine
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    draft.write_text(json.dumps(asdict(Lease(who, name, moment + minutes * 60))), encoding="utf-8")
    with contextlib.suppress(OSError):
        if mine:
            os.replace(draft, path)
        else:
            if path.exists() and holder(root, moment) is None:
                path.unlink()
            os.link(draft, path)
    with contextlib.suppress(OSError):
        draft.unlink()
    now_held = holder(root, moment)
    return None if now_held is None or now_held.who == who else now_held


def release(who: str, root: Path = REPO_ROOT) -> bool:
    """Give the desktop back; False when it was not `who`'s, which leaves it alone, or
    could not be removed, which leaves it to its `until`."""
    lease = _read(root / LEASE)
    if lease is None or lease.who != who:
        return False
    try:
        (root / LEASE).unlink()
    except OSError:
        return False
    return True


@contextlib.contextmanager
def held(who: str, name: str, minutes: float, root: Path = REPO_ROOT) -> Iterator[Lease | None]:
    """`take` for the length of a block, which is to do nothing when a holder is yielded."""
    other = take(who, name, minutes, root)
    try:
        yield other
    finally:
        if other is None:
            release(who, root)
