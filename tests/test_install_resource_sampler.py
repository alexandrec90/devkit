"""`scripts/install-resource-sampler.py`: one memory and disk sample every five minutes.

The contract every installer owes is `tests/test_installer_contract.py`'s and the job
contract `tests/test_scheduled_jobs.py`'s; these are the properties particular to this
job.
"""

from __future__ import annotations

from support import REPO_ROOT, load_script

installer = load_script("scripts/install-resource-sampler.py")
log_wrap = load_script("scripts/log-wrap.py")
host_resources = load_script("scripts/host_resources.py")
schedule_health = load_script("scripts/schedule_health.py")
switch = load_script("scripts/harness-switch.py")

PYTHON = r"C:\py\pythonw.exe"


def test_the_artifact_is_the_one_the_wrapper_writes_for_its_label():
    assert installer.ARTIFACT == f"logs/{log_wrap.slug(installer.LABEL)}.log"
    assert schedule_health.ARTIFACTS[installer.TASK_NAME] == installer.ARTIFACT


def test_the_wrapper_log_is_not_the_samples_file():
    assert installer.ARTIFACT != host_resources.SAMPLES.as_posix()


def test_the_task_runs_the_sampler_under_the_ledger_wrapper_from_this_checkout():
    arguments = installer.pass_arguments(PYTHON, REPO_ROOT)
    assert arguments.startswith(f'"{REPO_ROOT / "scripts" / "log-wrap.py"}" --always')
    assert arguments.endswith(f'"{REPO_ROOT / "scripts" / "host_resources.py"}" record')


def test_runner_script_is_the_sampler_in_the_given_checkout(tmp_path):
    assert installer.runner_script(tmp_path) == tmp_path / "scripts" / "host_resources.py"
    assert installer.runner_script().is_file()


def test_build_parser_defaults_to_a_dry_install_at_the_samplers_interval():
    args = installer.build_parser().parse_args([])
    assert args.install and not args.apply and not args.check
    assert args.name == installer.TASK_NAME
    assert args.minutes == installer.DEFAULT_INTERVAL_MINUTES
    assert installer.build_parser().parse_args(["--check", "--yes"]).apply


def test_it_fires_at_the_samplers_own_interval_for_ever():
    assert installer.DEFAULT_INTERVAL_MINUTES == host_resources.EVERY_MINUTES == 5
    document = installer.task_document(PYTHON, "x", installer.DEFAULT_INTERVAL_MINUTES, REPO_ROOT)
    assert "<Interval>PT5M</Interval>" in document
    assert "<Duration>" not in document


def test_the_task_starts_in_the_checkout_and_is_maintenance_not_delivery():
    document = installer.task_document(PYTHON, "x", 5, REPO_ROOT)
    assert f"<WorkingDirectory>{REPO_ROOT}</WorkingDirectory>" in document
    assert installer.GROUP == "maintenance"
    assert installer.TASK_NAME not in switch.BRANCH_DELIVERY_JOBS


def test_a_dry_run_prints_the_plan_and_registers_nothing(monkeypatch, capsys):
    monkeypatch.setattr(installer, "WINDOWS", True)
    monkeypatch.setattr(
        installer.devkit_schtasks, "register", lambda *_a: (_ for _ in ()).throw(AssertionError)
    )
    assert installer.main([]) == 0
    out = capsys.readouterr().out
    assert "every 5 min" in out and "logs/resources.jsonl" in out


def test_elsewhere_it_says_so_and_does_nothing(monkeypatch, capsys):
    monkeypatch.setattr(installer, "WINDOWS", False)
    assert installer.main(["--yes"]) == 0
    assert "Windows-only" in capsys.readouterr().out


def test_a_box_cannot_register_a_task_that_points_into_itself(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(installer, "WINDOWS", True)
    monkeypatch.setattr(installer.sweep, "source_checkout", lambda root: tmp_path)
    assert installer.main(["--yes"]) == 2
    assert "temporary checkout" in capsys.readouterr().err


def test_a_good_registration_says_so(monkeypatch, capsys):
    monkeypatch.setattr(installer, "WINDOWS", True)
    monkeypatch.setattr(installer.sweep, "source_checkout", lambda root: root)
    monkeypatch.setattr(installer.devkit_schtasks, "register", lambda *_a: (True, ""))
    assert installer.main(["--yes", "--minutes", "7"]) == 0
    assert "every 7 min" in capsys.readouterr().out


def test_run_argv_turns_a_spawn_failure_into_a_returncode():
    done = installer._run_argv(["no-such-binary-anywhere-xyz"])
    assert done.returncode == 1 and done.stderr
