#!/usr/bin/env python3
"""Where robo QA stands for each project, and the dashboard's view of it.

`robo_qa.py` writes one `logs/qa/<project>/state.json` per project; the dashboard reads
them (`view`). This module is the shape of that file and nothing else, so the dashboard,
which a console interpreter serves, imports it without pulling in the fix pass.

A project's state says which commit its merged PRs are QA'd through (`qa_through`),
whether a QA session is out (`QA`), whether its last QA failed and the fix is on its way
through the tests (`FIXING`), the batches whose verdict waits on an acceptance check
(`deferred`), and the reports a person has not yet dismissed (`reports`): a batch that
failed `robo_qa.MAX_ROUNDS` times, a deferred one whose check failed or never arrived,
or a QA session that could not be started.

A deferred batch is QA'd through, so the next batch is not held behind it: what it waits
for is evidence that does not exist yet (a scheduled run, logs from the owner's use),
and that can take days. Each entry is `{target, prs, checks, since, why}`.

Tested in `tests/test_qa_state.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = Path("logs") / "qa"
STATE_FILE = "state.json"
VERDICT_FILE = "verdict.json"
# How many past rounds the file keeps for the page.
HISTORY_KEPT = 20

IDLE = "idle"  # nothing out: QA'd through `qa_through`, or waiting for a green tip
QA = "qa"  # a QA session is validating `target`
FIXING = "fixing"  # QA failed at `target`; the fix goes through every tier, then QA again
STATUSES = (IDLE, QA, FIXING)


@dataclass
class State:
    """One project's robo QA."""

    qa_through: str = ""
    status: str = IDLE
    target: str = ""
    round: int = 0
    dispatched: str = ""
    tree: str = ""
    # While `FIXING`: the branch the failing session ships its fix from, "" when unknown.
    fix_branch: str = ""
    # The acceptance checks this QA holds against a fixer (`robo_qa.take_checks`).
    checks: list[str] = field(default_factory=list)
    prs: list[dict] = field(default_factory=list)
    why: str = ""
    history: list[dict] = field(default_factory=list)
    reports: list[dict] = field(default_factory=list)
    deferred: list[dict] = field(default_factory=list)


def project_dir(project: str, root: Path = REPO_ROOT) -> Path:
    return root / STATE_DIR / project


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(project: str, root: Path = REPO_ROOT) -> State:
    """The project's state; a fresh one where there is none or it will not read."""
    data = _read_json(project_dir(project, root) / STATE_FILE)
    known = {k: v for k, v in data.items() if k in State.__dataclass_fields__}
    try:
        state = State(**known)
    except TypeError:
        return State()
    return state if state.status in STATUSES else replace(state, status=IDLE)


def save(project: str, state: State, root: Path = REPO_ROOT) -> Path:
    path = project_dir(project, root) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    state = replace(state, history=state.history[-HISTORY_KEPT:])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def read_verdict(project: str, root: Path = REPO_ROOT) -> dict:
    return _read_json(project_dir(project, root) / VERDICT_FILE)


def write_verdict(project: str, verdict: dict, root: Path = REPO_ROOT) -> Path:
    path = project_dir(project, root) / VERDICT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")
    return path


def projects(root: Path = REPO_ROOT) -> list[str]:
    """Every project with a state file, by name."""
    base = root / STATE_DIR
    return sorted(p.parent.name for p in base.glob(f"*/{STATE_FILE}")) if base.is_dir() else []


def view(root: Path = REPO_ROOT, now: _dt.datetime | None = None) -> dict:
    """What the dashboard draws: a row per project, and every open report, newest first.

    Read off the files alone: the worker thread calls this, never a request.
    """
    del now  # the page says "ago" itself, from each stamp
    rows, reports = [], []
    for name in projects(root):
        state = load(name, root)
        last = state.history[-1] if state.history else {}
        rows.append(
            {
                "project": name,
                "status": state.status,
                "qa_through": state.qa_through[:12],
                "target": state.target[:12],
                "round": state.round,
                "prs": [pr.get("number") for pr in state.prs],
                "since": state.dispatched,
                "why": state.why,
                "last": last,
                "deferred": [
                    {
                        "target": str(entry.get("target", ""))[:12],
                        "prs": [pr.get("number") for pr in entry.get("prs", [])],
                        "checks": list(entry.get("checks", [])),
                        "since": entry.get("since", ""),
                    }
                    for entry in state.deferred
                ],
            }
        )
        reports += [{"project": name, **report} for report in state.reports]
    reports.sort(key=lambda report: str(report.get("at", "")), reverse=True)
    return {"projects": rows, "reports": reports}
