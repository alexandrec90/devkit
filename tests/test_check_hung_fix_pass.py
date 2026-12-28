"""checks/hung_fix_pass_reported.py: the measure of a fix pass run ended at its time limit."""

from __future__ import annotations

from support import REPO_ROOT, load_script

probe = load_script("checks/hung_fix_pass_reported.py")


def test_a_run_that_hung_is_reported_by_the_next_and_a_finished_one_is_not():
    """Real processes, one of them killed: what the scheduler does at the limit."""
    assert probe.probe(REPO_ROOT) == (1, 1, 0)


def test_only_a_hung_pass_on_the_ledger_is_counted(tmp_path):
    logs = tmp_path / "devkit" / "logs"
    logs.mkdir(parents=True)
    assert probe.rows(tmp_path) == 0
    (logs / "harness-events-pc.log").write_text(
        "t fix-pass-finding detail=pass-hung: a run\n"
        "t fix-pass-finding detail=pass-crashed: KeyError\n"
        "t triage-resolved detail=pass-hung: a run\n",
        encoding="utf-8",
    )
    assert probe.rows(tmp_path) == 1


def test_the_report_is_one_named_value_a_line():
    assert probe.report(1, 1, 0) == (
        "runs_ended = 1\nended_runs_reported = 1\nfinished_runs_reported = 0"
    )
