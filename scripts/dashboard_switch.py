#!/usr/bin/env python3
"""Turn `[dashboard] enabled` on in every project devkit serves a dashboard for.

`devkit.dashboards` in devkit's `projects.toml` is where devkit learns a project has a
dashboard. The project's own suite learns it from `[dashboard] enabled = true` in its
`.devkit.toml`: from then on the vendored `test_dashboard_tests.py` fails that suite
until it holds a `dashboard_e2e` and a `dashboard_perf` test
(`.claude/rules/dashboards.md`). This joins the two, so the red is the project's, in its
own suite, and goes to that project's fixer.

A check in devkit's suite would have joined them the wrong way: a project lacking the
switch made *devkit* red, and a red devkit goes to the devkit session, which does not own
the project's tests.

So `upgrade-project.py` runs `turn_on` in every adoption box, after the pull and before
the commit, as it wires the temp-root plugin. It is a text edit: the project's
`.devkit.toml` keeps its comments and order. An `enabled = false` is turned on too, since
the gateway serving the dashboard is the fact and the switch only says so. What it
cannot edit with certainty it leaves as it was and says why.

**`[scripts] enabled` is joined the same way** (`turn_on(..., table=SCRIPTS)`): a project
devkit serves a dashboard for gets the gateway's scripts page on that dashboard's port, so
from then on the vendored `test_script_index.py` fails its suite until every script it
keeps is listed there or exempted with a reason.

Tested in `tests/test_dashboard_switch.py`.
"""

from __future__ import annotations

import re
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import dashboards
import harness_config

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ".devkit.toml"

DASHBOARD = "dashboard"
SCRIPTS = "scripts"

TURNED_ON = "turned [dashboard] enabled on"
ALREADY = "[dashboard] enabled already"
NOT_SERVED = "serves no dashboard"

BLOCK = (
    "# devkit serves this project's dashboard, so its suite keeps dashboard_e2e and\n"
    "# dashboard_perf tests: .claude/rules/dashboards.md.\n"
    "[dashboard]\n"
    "enabled = true\n"
)
SCRIPTS_BLOCK = (
    "# devkit serves this project's dashboard, and its scripts page runs every script\n"
    "# listed here; each one is listed or exempted: .claude/rules/dashboards.md.\n"
    "[scripts]\n"
    "enabled = true\n"
)
BLOCKS = {DASHBOARD: BLOCK, SCRIPTS: SCRIPTS_BLOCK}
_NEXT_TABLE = re.compile(r"^[ \t]*\[", re.M)
_ENABLED = re.compile(r"^[ \t]*enabled[ \t]*=.*$", re.M)


def _header(table: str) -> re.Pattern[str]:
    return re.compile(rf"^[ \t]*\[{table}\][ \t]*(?:#.*)?$", re.M)


def turned_on(table: str) -> str:
    """What `turn_on` says when it switched `table` on."""
    return TURNED_ON.replace(DASHBOARD, table)


def already(table: str) -> str:
    """What `turn_on` says when `table` was on before it looked."""
    return ALREADY.replace(DASHBOARD, table)


def served(registry: Path = REPO_ROOT) -> set[str]:
    """The projects the devkit checkout at `registry` declares a dashboard for. An `app`
    is none: it is the program itself, with no worker whose results it hands over."""
    found, _notes = dashboards.declared(registry)
    return {dashboard.project for dashboard in found if not dashboard.app}


def switched_on(text: str, name: str = DASHBOARD) -> tuple[str, str]:
    """`text` with `[<name>] enabled = true`: `(new text, "")`, or `(text, why not)`.
    The table is appended when there is none; an `enabled` line in it is replaced."""
    table = _header(name).search(text)
    if table is None:
        tail = "" if not text or text.endswith("\n") else "\n"
        gap = "\n" if text.strip() else ""
        return _checked(text, text + tail + gap + BLOCKS[name], name)
    original = text
    newline = text.find("\n", table.end())
    if newline == -1:
        text += "\n"
        newline = len(text) - 1
    start = newline + 1
    following = _NEXT_TABLE.search(text, start)
    end = following.start() if following else len(text)
    body = text[start:end]
    line = _ENABLED.search(body)
    if line is None:
        body = "enabled = true\n" + body
    else:
        body = body[: line.start()] + "enabled = true" + body[line.end() :]
    return _checked(original, text[:start] + body + text[end:], name)


def _is_on(parsed: dict[str, Any], name: str) -> bool:
    return bool(getattr(harness_config.from_dict(parsed), name).enabled)


def _checked(original: str, edited: str, name: str) -> tuple[str, str]:
    """`(edited, "")` when it parses and turns the switch on; else `(original, why
    not)`, so a refused edit hands its input back untouched."""
    try:
        parsed = tomllib.loads(edited)
    except tomllib.TOMLDecodeError as error:
        return original, f"the edited {MANIFEST} does not parse: {error}"
    if not _is_on(parsed, name):
        return original, f"the edited {MANIFEST} still leaves [{name}] enabled off"
    return edited, ""


def turn_on(root: Path, project: str, served_here: Iterable[str], table: str = DASHBOARD) -> str:
    """`root`'s `.devkit.toml` with `[table]`'s switch on when `project` is in
    `served_here`: `turned_on(table)`, `already(table)`, `NOT_SERVED`, or why it was
    left as it was."""
    if project not in set(served_here):
        return NOT_SERVED
    path = root / MANIFEST
    raw = path.read_bytes() if path.is_file() else b""
    text = raw.decode("utf-8").replace("\r\n", "\n")
    try:
        current = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return f"left off: {MANIFEST} does not parse: {error}"
    if _is_on(current, table):
        return already(table)
    new, why = switched_on(text, table)
    if why:
        return f"left off: {why}"
    ending = b"\r\n" if b"\r\n" in raw else b"\n"
    path.write_bytes(new.encode("utf-8").replace(b"\n", ending))
    return turned_on(table)
