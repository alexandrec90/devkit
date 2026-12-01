"""Tests for the alert listener's scheduled-task installer.

What matters is the registered command and the triggers: a resident listener with no
time limit, started at logon, restarted by its own repetition, in the checkout whose
`logs/` it writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support import load_script

installer = load_script("scripts/install-notify.py")

SCRIPT = Path(r"C:\ws\devkit\scripts\notify-listen.py")


def document() -> str:
    return installer.task_document(
        r"C:\py\pythonw.exe", installer.listener_arguments(SCRIPT), SCRIPT
    )


def test_the_task_runs_the_listener_bare():
    assert installer.listener_arguments(SCRIPT) == f'"{SCRIPT}"'
    assert installer.listener_script(Path("/ws/devkit")).name == "notify-listen.py"


def test_it_is_resident_with_no_time_limit():
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in document()


def test_it_starts_at_logon_and_is_restarted_by_its_repetition():
    body = document()
    assert "<LogonTrigger>" in body
    assert f"<Interval>PT{installer.RESTART_MINUTES}M</Interval>" in body
    # The repetition must never start a second listener beside a running one: two
    # would show every alert twice.
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in body


def test_it_starts_in_the_checkout_whose_logs_it_writes():
    assert r"<WorkingDirectory>C:\ws\devkit</WorkingDirectory>" in document()


def test_it_is_not_wrapped_in_log_wrap():
    assert "log-wrap.py" not in document()


def test_the_artifact_is_the_listeners_log():
    runner = load_script("scripts/notify-listen.py")
    assert installer.ARTIFACT == runner.ARTIFACT.as_posix()


def test_off_windows_it_says_so_and_does_nothing(monkeypatch, capsys):
    monkeypatch.setattr(installer, "WINDOWS", False)
    assert installer.main([]) == 0
    assert "Windows-only" in capsys.readouterr().out


def test_the_dry_run_registers_nothing(monkeypatch, capsys):
    monkeypatch.setattr(installer, "WINDOWS", True)

    def never(*_args, **_kwargs):
        raise AssertionError("a dry run reached the scheduler")

    monkeypatch.setattr(installer.devkit_schtasks, "register", never)
    monkeypatch.setattr(installer, "_run_argv", never)
    assert installer.main([]) == 0
    assert "Dry run" in capsys.readouterr().out


def test_yes_from_a_box_is_refused(monkeypatch, capsys, tmp_path):
    """A box's checkout is deleted when its PR merges; a task pointing into it would
    stop at the next logon with nothing saying why."""
    monkeypatch.setattr(installer, "WINDOWS", True)
    monkeypatch.setattr(installer.sweep, "source_checkout", lambda _root: tmp_path)
    assert installer.main(["--yes"]) == 2
    assert "temporary checkout" in capsys.readouterr().err


def test_the_parser_takes_one_mode_and_yes():
    args = installer.build_parser().parse_args(["--check"])
    assert args.check and not args.apply and not args.uninstall
    assert installer.build_parser().parse_args(["--uninstall", "--yes"]).apply
    with pytest.raises(SystemExit):
        installer.build_parser().parse_args(["--check", "--status"])
