"""What registering the nightly machine-apps pass has to keep true.

`tests/test_scheduled_jobs.py` and `tests/test_installer_contract.py` hold what every job
shares. This file holds this job's own: `--yes` in the command, a slot after the jobs it
follows, a time limit that outlasts its wait for the worker, and never a box.

Nothing here calls `schtasks`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from support import load_script

installer = load_script("scripts/install-machine-apps.py")
apps = load_script("scripts/machine-apps.py")
ROOT = Path(r"C:\ws\devkit")


class FakeRunner:
    def __init__(self, code: int = 0, stdout: str = "", stderr: str = ""):
        self.calls: list[list[str]] = []
        self.code, self.stdout, self.stderr = code, stdout, stderr

    def __call__(self, argv):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), self.code, self.stdout, self.stderr)


def fake_checkout(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "machine-apps.py").write_text("", encoding="utf-8")
    return root


def test_the_registered_command_carries_yes_and_names_the_runner():
    """Without `--yes` the job fires nightly and upgrades nothing, which looks like coverage."""
    schedule = installer.schedule_for(root=ROOT)
    assert schedule.command[-2:] == ["--yes", "--when-due"]
    assert schedule.script.endswith("machine-apps.py")


def test_the_task_is_a_laptop_proof_daily_run_from_the_checkout():
    xml = installer.task_document(installer.schedule_for(root=ROOT), ROOT)
    # A PC shut down at night catches up at boot, with someone at it: the repeating
    # fire is what finds it idle later (2026-12-18, Docker held four days).
    assert f"<Interval>PT{installer.RETRY_MINUTES}M</Interval>" in xml
    # One trigger, starting at the day's hour: a daily trigger beside it fired with it at
    # 05:00 and the refused twin read as an overlap every day (e699c33a).
    assert "<CalendarTrigger>" not in xml
    assert xml.count("<TimeTrigger>") == 1
    assert f"<StartBoundary>2020-01-01T{installer.DEFAULT_TIME}:00</StartBoundary>" in xml


def test_the_repetition_follows_the_hour_it_is_given():
    xml = installer.task_document(installer.schedule_for(at="06:10", root=ROOT), ROOT)
    assert "<StartBoundary>2020-01-01T06:10:00</StartBoundary>" in xml
    assert "<Duration>" not in xml
    assert "<StartWhenAvailable>true</StartWhenAvailable>" in xml
    assert f"<WorkingDirectory>{ROOT}</WorkingDirectory>" in xml
    assert f"<ExecutionTimeLimit>{installer.TIME_LIMIT}</ExecutionTimeLimit>" in xml


def test_the_time_limit_outlasts_the_wait_for_the_worker():
    """Killed while it waits, the run would leave the Docker it stopped stopped."""
    minutes = int(installer.TIME_LIMIT.removeprefix("PT").removesuffix("M"))
    docker = 2 * apps.DOCKER_TIMEOUT
    listings = 2 * apps.worker.LISTING_TIMEOUT
    users = apps.PYTHONS_TIMEOUT + apps.USER_BUDGET + apps.worker.UPGRADE_TIMEOUT
    assert minutes * 60 > apps.WAIT_FOR + docker + listings + users
    # The slow apps' second try is cut to this, so it ends before the scheduler ends it.
    assert minutes * 60 > apps.PASS_BUDGET


def test_a_retry_fire_refused_for_a_running_pass_is_no_finding():
    """d11693af: a pass may run to `TIME_LIMIT`, so every retry fire inside it is refused.
    The running pass is doing what the refused fire would, so `schedule_health` must not
    file it."""
    health = load_script("scripts/schedule_health.py")
    minutes = int(installer.TIME_LIMIT.removeprefix("PT").removesuffix("M"))
    assert minutes > installer.RETRY_MINUTES
    assert installer.TASK_NAME in health.OVERLAP_EXPECTED


def test_the_slot_follows_the_stop_idle_pass_and_the_global_tools_pass():
    """03:30 stops idle stacks, so most nights there is no container left to wait for."""
    global_tools = load_script("scripts/install-global-tools.py")
    assert installer.DEFAULT_TIME > global_tools.DEFAULT_TIME > "03:30"


@pytest.mark.parametrize(("at", "valid"), [("05:00", True), ("23:59", True), ("5:00", False)])
def test_a_start_time_is_hh_mm(at, valid):
    assert installer.valid_time(at) is valid


def test_the_crontab_line_is_the_same_command_at_the_same_time():
    line = installer.crontab_line(installer.schedule_for("05:00", ROOT))
    assert line.startswith("0 5 * * * ") and line.endswith("--yes --when-due")


def test_the_pass_day_starts_at_the_registered_hour_and_a_retry_beats_the_idle_wait():
    """`due` reads the day from `DAY_STARTS`; a fire rarer than `IDLE_FOR` could miss a
    half-hour away entirely."""
    assert installer.DEFAULT_TIME == f"{apps.DAY_STARTS:02d}:00"
    assert installer.RETRY_MINUTES * 60 < apps.IDLE_FOR


def test_the_interpreter_belongs_to_the_named_checkout_when_it_has_one(tmp_path):
    venv = tmp_path / ".venv" / ("Scripts" if installer.WINDOWS else "bin")
    venv.mkdir(parents=True)
    python = venv / ("python.exe" if installer.WINDOWS else "python")
    python.write_text("", encoding="utf-8")
    assert installer.interpreter(tmp_path) == str(python)
    assert installer.interpreter(tmp_path / "bare")


def test_installing_from_a_box_is_refused_but_its_plan_is_readable(tmp_path):
    box = fake_checkout(tmp_path / installer.BOXES_DIR / "devkit--x-0001")
    runner = FakeRunner()
    assert installer.main(["--yes", "--devkit", str(box)], runner=runner) == 2
    assert installer.main(["--devkit", str(box)], runner=runner) == 0
    assert runner.calls == []


def test_the_task_names_the_shared_windowless_interpreter():
    """By the name `test_scheduled_jobs` finds every job's resolver under."""
    assert installer.windowless is installer.devkit_schtasks.windowless
    assert installer.schedule_for(root=ROOT).python == installer.windowless(
        installer.interpreter(ROOT)
    )


def test_a_checkout_with_no_runner_is_not_scheduled(tmp_path):
    assert installer.main(["--yes", "--devkit", str(tmp_path)], runner=FakeRunner()) == 2


def test_check_compares_against_the_document_yes_would_register(monkeypatch):
    monkeypatch.setattr(installer, "WINDOWS", True)
    schedule = installer.schedule_for(root=ROOT)
    current = FakeRunner(stdout=installer.task_document(schedule, ROOT))
    assert installer.run_check(schedule, current, ROOT)[0] == 0
    gone = installer.task_document(installer.schedule_for(root=Path(r"C:\gone")), Path(r"C:\gone"))
    assert installer.run_check(schedule, FakeRunner(stdout=gone), ROOT)[0] == 1


def test_check_off_windows_has_nothing_to_query(monkeypatch):
    monkeypatch.setattr(installer, "WINDOWS", False)
    schedule = installer.schedule_for(root=Path("/ws/devkit"))
    assert installer.run_check(schedule, FakeRunner(code=1), Path("/ws/devkit"))[0] == 0


def test_install_registers_through_the_shared_builder(monkeypatch):
    monkeypatch.setattr(installer, "WINDOWS", True)
    runner = FakeRunner()
    ok, message = installer.install(installer.schedule_for(root=ROOT), ROOT, runner)
    assert ok and installer.TASK_NAME in message
    assert any("/Create" in call for call in runner.calls)


def test_a_posix_machine_gets_the_line_to_paste(monkeypatch):
    monkeypatch.setattr(installer, "WINDOWS", False)
    ok, message = installer.install(installer.schedule_for(root=ROOT), ROOT, FakeRunner())
    assert not ok and "crontab" in message
    plan = installer.render_plan(installer.schedule_for(root=ROOT), windows=False)
    assert "* * *" in plan


def test_the_plan_names_its_artifact_and_registers_nothing(tmp_path):
    plan = installer.render_plan(installer.schedule_for(root=ROOT), windows=True)
    assert installer.ARTIFACT in plan
    runner = FakeRunner()
    assert installer.main(["--devkit", str(fake_checkout(tmp_path))], runner=runner) == 0
    assert runner.calls == []


def test_uninstall_is_a_dry_run_until_yes(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "WINDOWS", True)
    runner = FakeRunner()
    checkout = str(fake_checkout(tmp_path))
    assert installer.main(["--uninstall", "--devkit", checkout], runner=runner) == 0
    assert runner.calls == []
    assert installer.main(["--uninstall", "--yes", "--devkit", checkout], runner=runner) == 0
    assert ["schtasks", "/Delete", "/TN", installer.TASK_NAME, "/F"] in runner.calls


def test_the_parser_and_runner_path_answer_directly():
    parser = installer.build_parser()
    assert parser.parse_args(["--uninstall", "--yes"]).uninstall is True
    assert installer.runner_script(ROOT) == ROOT / "scripts" / "machine-apps.py"
    assert isinstance(installer.schedule_for(root=ROOT), installer.Schedule)


def test_run_command_reports_a_missing_program_rather_than_raising():
    done = installer.run_command(["definitely-not-a-program-here"])
    assert done.returncode == 1
