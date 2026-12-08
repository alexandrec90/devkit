"""Tests for scripts/install-fleet-audit.py: the daily fleet audit's registration.

The shared verbs, the ledger wrapper and the windowless spawn are held for every job by
`tests/test_installer_contract.py` and `tests/test_scheduled_jobs.py`; what is here is
this job's own shape.
"""

from pathlib import Path

from support import load_script

sched = load_script("scripts/install-fleet-audit.py")

WINDOWS_PYTHONW = r"C:\py\pythonw.exe"


def a_schedule(**overrides):
    base = {
        "name": sched.TASK_NAME,
        "python": r"C:\py\python.exe",
        "root": Path(r"C:\ws\devkit"),
        "at": "06:30",
    }
    return sched.Schedule(**{**base, **overrides})


def test_it_runs_the_audit_under_the_ledger_wrapper():
    args = a_schedule().arguments
    assert args.startswith('"') and "log-wrap.py" in args
    assert f'--always "{sched.LABEL}" --' in args
    assert args.rstrip().endswith('fleet-audit.py" run'), (
        "the scheduled fire must audit, not snapshot"
    )


def test_the_inner_interpreter_is_a_console_one(monkeypatch, tmp_path):
    console = tmp_path / "python.exe"
    console.write_text("", encoding="utf-8")
    pythonw = str(tmp_path / "pythonw.exe")
    assert sched.console(pythonw) == str(console)
    assert sched.console(r"C:\py\python.exe") == r"C:\py\python.exe"
    assert sched.console(str(tmp_path / "missing" / "pythonw.exe")).endswith("pythonw.exe")


def test_the_task_command_names_the_windowless_interpreter(monkeypatch):
    """`windowless` is the call site for `devkit_schtasks.windowless`, and both the
    task document and the command go through it."""
    monkeypatch.setattr(sched.devkit_schtasks, "windowless", lambda python: "GUI:" + python)
    assert sched.windowless(r"C:\py\python.exe") == r"GUI:C:\py\python.exe"
    assert a_schedule().command.startswith('"GUI:')


def test_it_fires_daily_after_the_night_and_before_the_morning_status():
    assert sched.DEFAULT_AT == "06:30"
    document = sched.task_document(a_schedule())
    assert "<CalendarTrigger>" in document and "T06:30" in document
    assert "<WorkingDirectory>" in document, "log-wrap resolves logs/ from the cwd"


def test_it_is_upkeep_so_standing_delivery_down_does_not_blind_it():
    assert sched.GROUP == "maintenance"


def test_the_artifact_is_the_file_the_wrapper_writes():
    assert sched.ARTIFACT == "logs/scheduled-fleet-audit.log"


def test_valid_time_and_crontab_line():
    assert (
        sched.valid_time("06:30") and not sched.valid_time("6:30") and not sched.valid_time("24:00")
    )
    assert sched.crontab_line(a_schedule()).startswith("30 6 * * * ")


def test_the_plan_says_what_it_would_do_and_registers_nothing(capsys):
    assert sched.main([]) == 0
    out = capsys.readouterr().out
    assert sched.TASK_NAME in out and "Nothing was registered" in out


def test_install_off_windows_gives_the_crontab_line(monkeypatch):
    monkeypatch.setattr(sched, "WINDOWS", False)
    ok, message = sched.install(a_schedule())
    assert not ok and "crontab" in message
    code, said = sched.run_check(a_schedule())
    assert code == sched.devkit_schtasks.CHECK_CURRENT and "not a Windows machine" in said


def test_render_plan_names_the_log_and_the_one_pc_a_day_rule():
    plan = sched.render_plan(a_schedule(), windows=False)
    assert sched.ARTIFACT in plan and "One PC a day" in plan and "crontab" in plan


def test_the_paths_and_arguments_resolve_from_the_checkout(monkeypatch):
    root = Path(r"C:\ws\devkit")
    assert sched.audit_script(root) == root / "scripts" / "fleet-audit.py"
    assert sched.wrapper_script(root) == root / "scripts" / "log-wrap.py"
    assert sched.audit_arguments(r"C:\py\python.exe", root) == a_schedule().arguments
    seen = {}
    monkeypatch.setattr(sched.subprocess, "run", lambda argv, **k: seen.update(argv=argv, **k))
    sched.run_command(["schtasks", "/Query"])
    assert seen["argv"] == ["schtasks", "/Query"] and seen["capture_output"] is True
    args = sched.build_parser().parse_args(["--uninstall", "--yes", "--at", "07:15"])
    assert args.uninstall and args.yes and args.at == "07:15"


def test_schedule_for_uses_the_given_interpreter():
    schedule = sched.schedule_for("07:00", Path(r"C:\ws\devkit"), python=WINDOWS_PYTHONW)
    assert schedule.at == "07:00" and schedule.python == WINDOWS_PYTHONW
    assert schedule.command.startswith('"')
