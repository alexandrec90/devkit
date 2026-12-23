"""Have a project's `.gitignore` ignore every copy of its `.env`, not the one name alone.

The template ignored `.env` and `.env.local`, so sports_betting's `.env.bak-20261210`, a
backup with every secret in it, sat untracked and one `git add -A` from being committed
(fd340d07). A project's `.gitignore` is its own from the day it is generated, so the
template's new lines reach the others only here: `template_refresh.refresh` runs `adopt`
in every adoption box.

- The lines go directly under the project's own `.env` line, so an exception it writes
  further down (`!.env.test`) still wins, as the last match does in git.
- `.env.example` stays committable, and a file git already tracks is not affected.
- A project with no `.env` line, or one already ignoring `.env.*` or `.env*`, is left alone.

Tested in `tests/test_env_ignores.py`.
"""

from __future__ import annotations

import re
from pathlib import Path

GITIGNORE = ".gitignore"
# The project's line for `.env` itself, anchored to the root or not.
ENV_LINE = re.compile(r"^/?\.env[ \t]*(?:\r?\n|\Z)", re.M)
# A line that already covers the copies.
COVERED = re.compile(r"^/?\.env(?:\.?\*)[ \t]*\r?$", re.M)
LINES = (".env.*", "!.env.example")
ADOPTED = "`.env.*` ignored with `.env`, so a backup of it cannot be committed"


def with_copies(text: str) -> str:
    """`text` with `LINES` under its `.env` line, in its own line ending; unchanged when it
    has no such line or already ignores the copies."""
    found = ENV_LINE.search(text)
    if found is None or COVERED.search(text):
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    sep = "" if found.group().endswith("\n") else newline
    block = "".join(f"{line}{newline}" for line in LINES)
    return f"{text[: found.end()]}{sep}{block}{text[found.end() :]}"


def adopt(project: Path) -> str | None:
    """Write `LINES` into `project`'s `.gitignore` where they are missing, and say so.
    None when there is nothing to say."""
    path = project / GITIGNORE
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        return f"{GITIGNORE}: unreadable ({exc}) -- left as it is, add `.env.*` by hand"
    edited = with_copies(text)
    if edited == text:
        return None
    path.write_bytes(edited.encode("utf-8"))
    return f"{GITIGNORE}: {ADOPTED}"
