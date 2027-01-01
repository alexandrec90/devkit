"""checks/laptop_coding_jobs.py: the owner's laptop runs coding jobs only, and is not red for it."""

from __future__ import annotations

from pathlib import Path

import acceptance as ac
import machine_jobs
import pytest
from support import load_script

measure = load_script("checks/laptop_coding_jobs.py")
CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "laptop-coding-jobs-only.toml"
RED = "job devkit-collectors: disabled -- nothing is running it"


def _row(**more) -> dict:
    return {"host": "alex-pc", "why": [], "offline": False, "pending": False, **more}


def _run(monkeypatch, capsys, rows, enabled) -> bool:
    monkeypatch.setattr(measure.page, "page_state", lambda: {"machines": rows})
    monkeypatch.setattr(measure, "enabled_there", lambda checkout: enabled)
    assert measure.main(Path("x"), sleep=lambda _s: None) == 0
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert check.problems == ()
    return ac.judge(check, ac.readings(capsys.readouterr().out)).passed


@pytest.mark.parametrize(
    ("rows", "enabled", "passed"),
    [
        ([_row(why=["robo QA: 1 report(s) to read"])], ["devkit-ship"], True),
        ([_row(why=[RED])], ["devkit-ship"], False),
        ([_row()], ["devkit-ship", "devkit-collectors"], False),
        # On, and its scheduler could not be read: nothing was measured.
        ([_row()], None, False),
        # Off, so it runs nothing, and the page holds no job against it.
        ([_row(offline=True)], None, True),
        ([_row(pending=True)], [], False),
        ([], [], False),
    ],
)
def test_the_check_passes_only_when_the_laptop_is_as_asked(
    monkeypatch, capsys, rows, enabled, passed
):
    assert _run(monkeypatch, capsys, rows, enabled) is passed


def test_the_jobs_it_looks_for_exist_and_the_profile_keeps_them_off():
    """A renamed job would leave its name here matching nothing, which reads as off."""
    assert set(measure.NOT_CODING) <= machine_jobs.OTHER


def test_it_asks_the_laptop_by_a_program_that_compiles():
    compile(measure.ASK.format(root="vs-code/devkit"), "ask", "exec")
