"""Carry a lint allowance devkit's `ruff.toml` template gained to a project already generated.

`ruff.toml` is the project's own, rendered once, so no pull or refresh touches it. But
some of its `[lint.per-file-ignores]` entries describe a directory devkit defines in every
project, and those arrive with the harness whatever the project's age: `checks/**` came
with acceptance checks (#1190), the template alone gained its line, and social-scraper's
first `checks/*.py` that shelled out turned its main red on S603 (130b1e7a). Every other
consumer lacked the line too.

So `adopt` writes each entry of the template's table whose glob the project's table does
not name, comment included. `template_refresh.refresh` runs it in every adoption box. It
reads the entries off the template rather than from a list here, so the next allowance
added there needs no edit to reach the projects.

- An entry the project has is its own, whatever its codes; `"<glob>" = []` declines one.
- A template entry with a `{{ }}` in it differs per project and is left out.
- A project with no such table in a `ruff.toml` is left alone: the two that configure ruff
  in `pyproject.toml` do not select the `S` rules these entries relax.

Tested in `tests/test_ruff_allowances.py`.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

CONFIG = "ruff.toml"
TEMPLATE = "templates/core/ruff.toml.tmpl"
HEADER = re.compile(r"^\[lint\.per-file-ignores\][ \t]*(#[^\r\n]*)?(\r?\n|$)", re.M)
ENTRY = re.compile(r'^"(?P<glob>[^"]+)"\s*=\s*\[.*\]')


def template_entries(template: str) -> dict[str, str]:
    """Glob -> its line under the comment directly above it, for each entry of the
    template's per-file-ignores table that renders the same in every project."""
    header = HEADER.search(template)
    entries: dict[str, str] = {}
    if header is None:
        return entries
    comment: list[str] = []
    for line in template[header.end() :].splitlines():
        if line.startswith("["):
            break
        if line.startswith("#"):
            comment.append(line)
            continue
        entry = ENTRY.match(line)
        if entry and "{{" not in line:
            entries[entry["glob"]] = "\n".join([*comment, line])
        comment = []
    return entries


def ignores(text: str) -> dict | None:
    """The per-file-ignores table of ruff config `text`; None when it cannot be read."""
    try:
        table = tomllib.loads(text).get("lint", {}).get("per-file-ignores", {})
    except (tomllib.TOMLDecodeError, AttributeError):
        return None
    return table if isinstance(table, dict) else None


def with_entries(text: str, entries: list[str]) -> str:
    """`text` with `entries` directly under its table header, in its own line ending;
    unchanged when it has no such header."""
    header = HEADER.search(text)
    if header is None or not entries:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    block = "".join(f"{line}{newline}" for entry in entries for line in entry.splitlines())
    sep = "" if header.group(2) else newline
    return f"{text[: header.end()]}{sep}{block}{text[header.end() :]}"


def adopt(project: Path, devkit: Path) -> str | None:
    """Write the template entries `project`'s `ruff.toml` lacks, and say which.

    None when there is nothing to say: no `ruff.toml`, no such table in it, or every
    entry already there. A config the edit would not leave readable is left and named.
    """
    path = project / CONFIG
    try:
        text = path.read_bytes().decode("utf-8")
        template = (devkit / TEMPLATE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        return f"{CONFIG}: unreadable ({exc}) -- lint allowances left as they are"
    if HEADER.search(text) is None:
        return None
    held = ignores(text)
    if held is None:
        return f"{CONFIG}: not readable TOML -- lint allowances left as they are"
    missing = {
        glob: entry for glob, entry in template_entries(template).items() if glob not in held
    }
    if not missing:
        return None
    globs = ", ".join(f"`{glob}`" for glob in missing)
    edited = with_entries(text, list(missing.values()))
    if set(ignores(edited) or {}) != {*held, *missing}:
        return f"{CONFIG}: {globs} would not parse in place -- add by hand"
    path.write_bytes(edited.encode("utf-8"))
    return f"{CONFIG}: lint allowance for {globs} added from devkit's template"
