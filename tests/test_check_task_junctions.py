"""checks/task_junctions.py: the measure robo QA wrote when devkit #1197 failed."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import acceptance as ac
from support import load_script

span = load_script("checks/task_junctions.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "task-interpreters-resolved.toml"

LISTING = (
    '"\\devkit-dashboards","N/A","Running"\n'
    '"\\devkit-dashboards","N/A","Running"\n'
    '"\\Microsoft\\Windows\\devkit-lookalike","N/A","Ready"\n'
    '"\\OneDrive Standalone Update Task","12/21/2026","Ready"\n'
)


def task(command: str, arguments: str = "") -> str:
    return (
        f"<Task><Exec><Command>{command}</Command><Arguments>{arguments}</Arguments></Exec></Task>"
    )


def directory_link(link: Path, target: Path) -> None:
    """A symlink where this login may make one, else the junction uv makes."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert made.returncode == 0, made.stderr or made.stdout


def install(tmp_path: Path) -> tuple[Path, Path]:
    """A uv-shaped install and the minor-version link uv reaches it by."""
    real = tmp_path / "cpython-3.14.11-windows-x86_64-none"
    real.mkdir()
    for stem in ("python.exe", "pythonw.exe"):
        (real / stem).write_bytes(b"")
    alias = tmp_path / "cpython-3.14-windows-x86_64-none"
    directory_link(alias, real)
    return real, alias


def test_task_names_keeps_root_devkit_tasks_once():
    assert span.task_names(LISTING) == ["devkit-dashboards"]


def test_interpreters_reads_the_command_and_the_wrapped_one():
    doc = task(
        r"C:\py\pythonw.exe",
        r'"C:\dk\log-wrap.py" --always "Scheduled: X" -- "C:\py 3\python.exe" "C:\dk\x.py"',
    )
    assert span.interpreters(doc) == [r"C:\py\pythonw.exe", r"C:\py 3\python.exe"]


def test_through_link_tells_a_junction_from_the_install(tmp_path):
    real, alias = install(tmp_path)
    assert span.through_link(str(alias / "pythonw.exe"))
    assert not span.through_link(str(real.resolve() / "pythonw.exe"))
    assert not span.through_link(str(tmp_path / "gone" / "pythonw.exe"))


def test_readings_counts_a_task_whose_wrapped_interpreter_is_the_junction(tmp_path):
    real, alias = install(tmp_path)
    clean = task(str(real.resolve() / "pythonw.exe"))
    wrapped = task(str(real.resolve() / "pythonw.exe"), f'-- "{alias / "python.exe"}" x.py')
    assert span.readings({"a": clean, "b": wrapped, "c": task(str(alias / "pythonw.exe"))}) == {
        "devkit_tasks": 3,
        "junction_tasks": 2,
    }


def test_query_reads_nothing_from_a_failed_command(monkeypatch):
    def failed(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 1, stdout="partial", stderr="denied")

    monkeypatch.setattr(span.subprocess, "run", failed)
    assert span.query(["schtasks"]) == ""


def test_main_prints_the_two_counts(monkeypatch, capsys):
    monkeypatch.setattr(span, "query", lambda argv: "" if "/xml" in argv else LISTING)
    assert span.main() == 0
    assert capsys.readouterr().out == "devkit_tasks = 1\njunction_tasks = 0\n"


def test_the_check_is_red_on_any_junction_task():
    check = ac.parse(CHECK.stem, CHECK.read_text(encoding="utf-8"))
    assert not check.problems
    assert check.on in ("", None) and not check.case
    assert ac.judge(check, ac.readings("devkit_tasks = 23\njunction_tasks = 0\n")).passed
    red = ac.judge(check, ac.readings("devkit_tasks = 23\njunction_tasks = 3\n"))
    assert not red.passed and not red.waiting
    assert not ac.judge(check, ac.readings("devkit_tasks = 0\njunction_tasks = 0\n")).passed
