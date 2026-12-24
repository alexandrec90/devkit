#!/usr/bin/env python3
"""Rebuild a static checkout's `.venv` once `[python] version` has moved past it.

A pin that moves changes nothing already installed: a worktree is provisioned fresh, but
the checkout keeps the `.venv` it was given, and the local e2e tier runs under it. So
every project whose pin moved had a tier red on the interpreter alone, with nothing in
the project for its fixer to change (cecc8ec0).

**The old `.venv` is moved aside whole, never synced over.** `uv sync --python` deletes
the old environment in place, and on Windows it stops at the first file a running program
holds, which leaves neither the old one nor the new. A rename happens or it does not, and
what was moved goes back when the new one cannot be built.

**One that a program is running from is left alone** (`IN_USE`): that program would import
the new Python's packages into the old interpreter.

Tested in `tests/test_venv_pin.py`.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import box_teardown
import worktree_env

# In `logs/`, which every project ignores, and on the checkout's own drive.
ASIDE = Path("logs") / "replaced-venv"
# The state of this PC, which no change to the project can move.
IN_USE = "a program is running from the checkout's .venv, which its Python pin has moved past"

_VERSION = re.compile(r"^version(?:_info)?\s*=\s*(\d+(?:\.\d+)*)", re.M)


def venv_python(checkout: Path) -> str:
    """The version `checkout`'s `.venv` was built on, as its builder wrote it, or ""."""
    try:
        text = (checkout / worktree_env.VENV_DIR / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    found = _VERSION.search(text)
    return found[1] if found else ""


def same_python(running: str, pin: str) -> bool:
    """Whether the two agree as far as both say: uv records `3.12` for a `3.12.7` pin."""
    return all(a == b for a, b in zip(running.split("."), pin.split("."), strict=False))


def moved(checkout: Path) -> tuple[str, str]:
    """`(running, pin)` when the `.venv` is on another Python than the pin, else two "".
    An unpinned project, or a `.venv` that does not say its version, has not moved."""
    pin = worktree_env.manifest_python(checkout)[1]
    running = venv_python(checkout)
    if not pin or not running or same_python(running, pin):
        return "", ""
    return running, pin


def in_use(venv: Path) -> bool:
    """Whether an interpreter of `venv` is running: Windows refuses to open a running
    program for writing. Nothing is written, and elsewhere nothing matches the glob."""
    for python in venv.glob("Scripts/python*.exe"):
        try:
            with python.open("r+b"):
                pass
        except OSError:
            return True
    return False


def _delete(path: Path) -> None:
    """`path` gone, or as much of it as Windows lets go; the next rebuild tries again."""
    if path.exists():
        box_teardown.remove_tree_longpath(path, set_aside=True)


def rebuild(checkout: Path, provision: Callable[[], str]) -> str:
    """ "" once `checkout`'s `.venv` is on its pin, or already was; else why not, with the
    old `.venv` back in place. `provision` builds one where there is none, and answers ""
    or why it could not."""
    running, pin = moved(checkout)
    if not pin:
        return ""
    venv, aside = checkout / worktree_env.VENV_DIR, checkout / ASIDE
    if in_use(venv):
        return f"{IN_USE} ({running} to {pin})"
    aside.parent.mkdir(exist_ok=True)
    _delete(aside)
    try:
        os.rename(venv, aside)
    except PermissionError:
        # Windows' answer when a file inside is open, a loaded `.pyd` for one.
        return f"{IN_USE} ({running} to {pin})"
    except OSError as error:
        return f"could not move the .venv aside: {error}"
    print(f"  {checkout.name}: rebuilding .venv on Python {pin}, from {running}", flush=True)
    why = provision()
    if not why and not venv.exists():
        why = "provisioning built no .venv"
    if why:
        _delete(venv)
        try:
            os.rename(aside, venv)
        except OSError as error:
            why = f"{why}; and the old .venv is still at {aside}: {error}"
        return why
    _delete(aside)
    built = venv_python(checkout)
    if built and not same_python(built, pin):
        return f"provisioning rebuilt the .venv on Python {built}, not the pinned {pin}"
    return ""
