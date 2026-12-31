"""No after-merge task is ever silently lost, and none runs twice by accident.

Each test here was written from a reproduction against real bare repositories, and failed
before its fix: a task's identity, what "done" means, the clock every state owes, and what
a slow or second PC may do on a board read minutes ago.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

import pytest
import session_trees
from after_merge_world import (
    TOUCH,
    after_merge_pass,
    am,
    fix_reports,
    git,
    jc,
    make_world,
    out,
    refusing_push,
    triage,
)

QUEUED = f"{am.QUEUE_DIR}/job.toml"
SLEEPING = (
    'start /b "" "{py}" -c "import time; time.sleep(9)" & exit 0'
    if sys.platform == "win32"
    else "sleep 9 & exit 0"
)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


# --- identity: a task is its path and the commit that added it -------------------------------


def test_the_same_bytes_queued_again_later_are_a_new_task(world):
    world.queue(TOUCH)
    world.run()
    assert world.ran() == 1
    world.remove("carameli", QUEUED)
    world.run()
    world.queue(TOUCH)
    world.run()
    assert world.ran() == 2


def test_two_files_with_the_same_bytes_are_two_tasks(world):
    first = world.queue(TOUCH, name="one")
    second = world.queue(TOUCH, name="two")
    world.run()
    assert first != second and world.ran() == 2
    assert world.done(first) and world.done(second)


def test_a_whitespace_rewrite_of_a_finished_task_is_not_a_new_task(world):
    """What a tidy's end-of-file fixer does to a file: it must not run the task again."""
    first = world.queue(TOUCH)
    world.run()
    assert world.queue(TOUCH + "\n") == first
    world.run()
    assert world.ran() == 1


def test_an_edit_to_a_finished_task_does_not_run_it_again(world):
    first = world.queue(TOUCH)
    world.run()
    assert world.queue(TOUCH.replace("ran>>", "again>>")) == first
    world.run()
    assert world.ran() == 1


def test_an_edit_to_an_unfinished_task_runs_as_edited(world):
    world.queue('run = "echo stale>> ran.txt"\nwhen = "released"\n')
    world.queue('run = "echo fresh>> ran.txt"\nwhen = "merged"\n')
    world.run()
    assert (world.checkout / "ran.txt").read_text(encoding="utf-8").strip() == "fresh"


# --- done means finished ----------------------------------------------------------------------


def test_an_agent_task_handed_to_a_session_is_handed_not_done(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    assert world.on_remote(jc.handed_ref(task)) and not world.done(task)
    assert world.claimed(task), "the claim stands until done is on the server"


def test_a_tree_that_shipped_an_intent_marks_the_task_done(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.ship_from(world.trees[0])
    world.run()
    assert world.done(task) and not world.claimed(task)
    assert len(world.launches) == 1


def test_it_is_judged_on_a_pc_whose_fix_pass_is_off(world):
    """The second PC is off today, so nothing else there would ever read the tree."""
    world.mode = "off"
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.ship_from(world.trees[0])
    world.run()
    assert world.done(task)


def test_a_tree_gone_after_its_pr_merged_is_done(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.merged_branches.add(world.result(task)["branch"])
    tree = world.trees[0]
    (tree / "logs" / "fix-dispatch.json").unlink()
    (tree / "logs").rmdir()
    tree.rmdir()
    world.run()
    assert world.done(task) and len(world.launches) == 1


@pytest.mark.parametrize(
    "state", [fix_reports.NO_OUTCOME, fix_reports.INTERRUPTED, fix_reports.NEVER_STARTED]
)
def test_a_dead_session_offers_the_task_again_on_the_next_cycle(world, state):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = state
    world.run()
    assert not world.done(task)
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2


@pytest.mark.parametrize(
    "state", [fix_reports.UNTRUSTED, fix_reports.NEVER_STARTED, fix_reports.NO_OUTCOME]
)
def test_a_dead_sessions_tree_is_marked_dead_so_the_reaper_can_take_it(world, state):
    """25 host-scripts trees were left unmarked while the checkout was untrusted, and
    `session_trees.stillborn` reaps only a tree whose stamp says it died."""
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = state
    world.run()
    assert fix_reports.read_stamp(world.trees[0]).get("dead") == state


def test_a_working_sessions_tree_is_not_marked_dead(world):
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert fix_reports.read_stamp(world.trees[0]).get("dead") is None


@pytest.mark.parametrize("state", [fix_reports.NO_OUTCOME, fix_reports.INTERRUPTED])
def test_a_dead_sessions_idle_process_is_stopped_before_the_task_is_offered_again(world, state):
    """2026-12-01: a worker held 25 idle sessions and 8.4 GB a day after it could first
    launch them -- every spent attempt stayed resident while the next one started."""
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = state
    world.run()
    assert world.stopped == [world.trees[0]]


def test_a_shipped_sessions_idle_process_is_stopped_once_the_task_is_done(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.ship_from(world.trees[0])
    world.run()
    assert world.done(task) and world.stopped == [world.trees[0]]


def test_a_working_session_is_never_stopped(world):
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    world.run()
    assert world.stopped == []


def test_attempts_are_counted_on_the_remote_and_then_it_fails_visibly(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.NO_OUTCOME
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert len(world.launches) == am.MAX_ATTEMPTS
    assert not world.done(task) and world.on_remote(jc.failed_ref(task))
    assert not world.claimed(task)
    assert any("failed after" in line and "job" in line for line in world.findings())


def test_a_logged_out_session_spends_no_attempt_and_holds_agents_until_the_login_works(world):
    """d512611d, 82f4bec5, e0c7ba83, 8e5f9434, 48decf7f, cc2e90ae: six tasks were failed
    for good, each after three sessions killed at their first reply by a lapsed login."""
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.LOGGED_OUT
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert len(world.launches) == 1, "held while the login is refused"
    assert not world.on_remote(jc.failed_ref(task))
    marker = f"{after_merge_pass.fix_loop.LOGIN_KIND}: "
    rows = [i for i in triage.load(world.devkit) if i.fields.get("detail", "").startswith(marker)]
    assert rows and triage.PERSON_STEP in rows[0].fields["detail"]
    # What `fix_loop.retire_login` does once a session reaches an outcome again.
    triage.resolve([row.id for row in rows], "the login works again", root=world.devkit)
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2
    assert world.result(task)["attempt"] == 1, "the logged-out session gave its attempt back"


def test_a_logged_out_session_is_offered_again_when_a_fixer_token_is_next(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    after_merge_pass.fix_loop.fixer_login.fixer_token.save("sk-ant-oat01-" + "x" * 40)
    world.session = fix_reports.LOGGED_OUT
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2 and world.result(task)["attempt"] == 1
    marker = f"{after_merge_pass.fix_loop.LOGIN_KIND}: "
    details = [item.fields.get("detail", "") for item in triage.load(world.devkit)]
    assert not [said for said in details if said.startswith(marker)], "no step for the owner"


def test_login_refused_here_reads_this_machines_open_login_row(tmp_path):
    fl = after_merge_pass.fix_loop
    assert not after_merge_pass.login_refused_here(tmp_path)
    found = after_merge_pass.Finding(fl.LOGIN_KIND, "devkit", fl.LOGIN_DETAIL)
    after_merge_pass.fix_findings.record_all([found], [], tmp_path, code=())
    assert after_merge_pass.login_refused_here(tmp_path)
    [row] = triage.open_items(triage.load(tmp_path))
    triage.resolve([row.id], "signed in", root=tmp_path)
    assert not after_merge_pass.login_refused_here(tmp_path)


@pytest.mark.parametrize(
    "state", [fix_reports.INTERRUPTED, fix_reports.OFFLINE, fix_reports.HOOK_BLOCKED]
)
def test_a_session_the_machine_killed_never_fails_the_task(world, state):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = state
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert not world.on_remote(jc.failed_ref(task))
    assert not any("failed after" in line for line in world.findings())


def test_a_dead_session_of_its_own_still_spends_the_attempt(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.NO_OUTCOME
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert world.result(task)["attempt"] == 2


WAITED = "https://github.com/alexandrec90/devkit/pull/813"


def _stopped_waiting(world, state: str) -> str:
    """A task whose session ended naming `WAITED`, which reads `state`."""
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    blocked = world.trees[0] / fix_reports.BLOCKED_FILE
    blocked.write_text(f"Waits on: {WAITED}\n", encoding="utf-8")
    # What the fix pass on this PC does with the report, often before the queue looks.
    fix_reports.file_away(world.trees[0], fix_reports.BLOCKED_FILE)
    world.session = fix_reports.NO_OUTCOME
    world.pr_states[WAITED] = state
    return task


@pytest.mark.parametrize("state", ["OPEN", ""])
def test_a_session_waiting_on_an_open_pr_holds_the_task_and_spends_nothing(world, state):
    """7231b0c9, 1a419168: three sessions in a row were sent at a wall only a release
    removed, and the task failed before the release was out."""
    task = _stopped_waiting(world, state)
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert len(world.launches) == 1 and not world.on_remote(jc.failed_ref(task))
    world.pr_states[WAITED] = "MERGED"
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2
    assert world.result(task)["attempt"] == 1, "the wait gave its attempt back"


def test_pr_state_reads_any_repositorys_pr_by_url_and_an_unreadable_one_as_empty(world):
    gh = world.gh_for(world.checkout)
    assert after_merge_pass.fix_send.pr_state(gh, WAITED) == ""
    world.pr_states[WAITED] = "MERGED"
    assert after_merge_pass.fix_send.pr_state(gh, WAITED) == "MERGED"


def test_a_merged_devkit_pr_holds_the_task_until_a_release_has_it(world, monkeypatch):
    """71c34c35: the merge of a vendored fix gives a project nothing before its tag."""
    delivery = after_merge_pass.fix_delivery
    released = []
    monkeypatch.setattr(
        delivery.Devkit,
        "wait",
        lambda self, url, state: state if released else delivery.UNRELEASED,
    )
    _stopped_waiting(world, "MERGED")
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert len(world.launches) == 1
    released.append("v2")
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2


def test_a_session_waiting_on_a_pr_already_closed_spends_its_attempt(world):
    task = _stopped_waiting(world, "CLOSED")
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    assert len(world.launches) == am.MAX_ATTEMPTS and world.on_remote(jc.failed_ref(task))


def test_a_wait_past_its_days_is_an_attempt_spent(world):
    task = _stopped_waiting(world, "OPEN")
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 1)
    world.run()
    world.session = fix_reports.WORKING
    world.run()
    assert len(world.launches) == 2 and world.result(task)["attempt"] == 2


def test_a_failed_task_is_visible_in_status_and_stays_in_the_repo(world, capsys):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.NO_OUTCOME
    for _cycle in range(2 * am.MAX_ATTEMPTS + 2):
        world.run()
    capsys.readouterr()
    after_merge_pass.status(world.ws, [], world.seams())
    assert f"[{task}]: failed" in capsys.readouterr().out
    boards = after_merge_pass._read_boards(world.ws, ["carameli"], world.seams())
    assert am.removable(boards["carameli"].tasks, boards["carameli"].done) == []


def test_a_refused_launch_writes_nothing_and_retries_next_cycle(world):
    world.launch_code = 1
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    assert not world.done(task) and not world.on_remote(jc.handed_ref(task))
    assert not world.claimed(task)
    assert world.findings() == []
    world.launch_code = 0
    world.run()
    assert world.on_remote(jc.handed_ref(task))


def test_a_refused_launch_does_not_run_the_failed_command_again(world):
    task = world.queue('run = "echo ran>> ran.txt& exit 3"\nwhen = "merged"\n')
    world.launch_code = 1
    world.run()
    world.launch_code = 0
    world.run()
    assert world.ran() == 1 and world.on_remote(jc.handed_ref(task))


def test_a_failed_command_is_handed_and_not_done(world):
    task = world.queue('run = "exit 3"\nwhen = "merged"\n')
    world.run()
    assert not world.done(task) and world.on_remote(jc.handed_ref(task))
    world.ship_from(world.trees[0])
    world.run()
    assert world.done(task)


def test_a_session_on_a_pc_gone_for_days_is_offered_to_another(world):
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.host = "pc-b"
    world.run()
    assert len(world.launches) == 1, "it is pc-a's while pc-a may yet read it back"
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(world.launches) == 2 and not world.done(task)


def test_an_elevated_request_is_not_done_until_the_worker_takes_it(world):
    world.spool.mkdir()
    task = world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    assert (world.spool / "restart-wsl-service.request").is_file()
    assert not world.done(task) and world.on_remote(jc.handed_ref(task))
    world.run()
    assert not world.done(task)
    (world.spool / "restart-wsl-service.request").unlink()
    world.run()
    assert world.done(task)


def test_only_done_is_removable_in_the_tidy(world):
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    boards = after_merge_pass._read_boards(world.ws, ["carameli"], world.seams())
    assert am.removable(boards["carameli"].tasks, boards["carameli"].done) == []


# --- a dependency needs success ----------------------------------------------------------------


def test_a_dependency_that_failed_does_not_release_what_waits_on_it(world):
    world.queue('when = "merged"\nrun = "exit 3"\n', name="a")
    world.queue('when = "task:a"\nrun = "echo ran>> ran.txt"\n', name="b")
    world.run()
    world.run()
    assert world.ran() == 0


def test_a_dependency_finished_by_its_session_releases_what_waits_on_it(world):
    world.queue('when = "merged"\nrun = "exit 3"\n', name="a")
    world.queue('when = "task:a"\nrun = "echo ran>> ran.txt"\n', name="b")
    world.run()
    world.ship_from(world.trees[0])
    world.run()
    world.run()
    assert world.ran() == 1


def test_a_dependency_on_an_every_machine_task_means_this_hosts_own_run(world):
    world.queue('when = "merged"\non = "every-machine"\nrun = "echo x"\n', name="a")
    world.run()
    world.queue('when = "task:a"\non = "pc-b"\nrun = "echo ran>> ran.txt"\n', name="b")
    world.host = "pc-b"
    facts_board = after_merge_pass._read_boards(world.ws, ["carameli"], world.seams())
    board = facts_board["carameli"]
    assert not am.named_done("a", board.tasks, board.successes, board.done_names, "pc-b")
    assert am.named_done("a", board.tasks, board.successes, board.done_names, "pc-a")


def test_a_done_ref_of_an_unknown_status_is_no_success():
    assert am.is_success(am.PASSED) and am.is_success(am.SHIPPED)
    assert not am.is_success("filed") and not am.is_success("requested")


# --- a reroute consumes nothing ---------------------------------------------------------------


def test_a_condition_never_met_sends_an_agent_and_the_task_still_runs_when_it_comes_true(world):
    task = world.queue('when = "pr:carameli#7"\nrun = "echo ran>> ran.txt"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(world.launches) == 1 and "pr:carameli#7" in world.launches[0][1]
    assert not world.done(task) and world.on_remote(jc.rerouted_ref(task))
    world.run()
    assert len(world.launches) == 1, "at most once per three days"
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(world.launches) == 2
    world.merged_prs.add(("carameli", 7))
    world.run()
    assert world.ran() == 1 and world.done(task)


def test_a_late_condition_sends_no_agent_from_a_machine_whose_login_is_refused(world, capsys):
    """2026-12-22, alex-pc: only a memory hold kept agent-terminal's late task from
    launching into a refused login, which spends the fleet's one note for three days."""
    task = world.queue('when = "pr:carameli#7"\nrun = "echo x"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run(login_refused=lambda _devkit: True)
    assert world.launches == [] and not world.on_remote(jc.rerouted_ref(task))
    assert after_merge_pass.LOGIN_HELD in capsys.readouterr().out
    world.run()
    assert len(world.launches) == 1, "a machine that is signed in still sends it"


def test_a_spent_day_holds_an_agent_and_files_nothing_however_long_it_lasts(world, capsys):
    """Held by the budget is held on purpose, so its clock stops as a refused login's does."""
    budget = after_merge_pass.session_budget
    spent = {"over_budget": lambda _devkit, _pinned: f"{budget.HELD} is spent"}
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run(**spent)
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run(**spent)
    assert world.launches == [] and stuck(world) == []
    assert budget.HELD in capsys.readouterr().out
    world.run()
    assert len(world.launches) == 1
    assert budget.sent(world.devkit) == [budget.TASK]


def test_a_pc_that_does_not_dispatch_starts_only_a_task_pinned_to_it(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    (tmp_path / ".devkit-machine.json").write_text('{"devkit.fixPass": "off"}', encoding="utf-8")
    assert after_merge_pass.over_budget_here(root, False) == (
        after_merge_pass.session_budget.ANOTHER_PC
    )
    assert after_merge_pass.over_budget_here(root, True) == ""


def test_only_a_task_that_names_its_machine_is_pinned_to_it(world):
    asked = []

    def over(_devkit, pinned):
        asked.append(pinned)
        return "held"

    world.queue('agent = "x"\nwhen = "merged"\n', name="anywhere")
    world.run(over_budget=over)
    assert asked and not any(asked)
    asked.clear()
    world.queue(f'agent = "x"\nwhen = "merged"\non = "{world.host}"\n', name="here")
    world.run(over_budget=over)
    assert True in asked


def test_a_reroute_on_a_second_pc_does_not_double_up(world):
    world.queue('when = "pr:carameli#7"\nrun = "echo x"\n')
    world.run()
    world.host = "pc-b"
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    world.host = "pc-a"
    world.run()
    assert len(world.launches) == 1


# --- every state has a clock ------------------------------------------------------------------


def stuck(world) -> list[str]:
    return [line for line in world.findings() if "after-merge-stuck" in line]


def test_a_claim_refused_for_three_days_is_filed_once(world):
    world.queue(TOUCH)
    git_for = refusing_push(world)
    world.run(git_for=git_for)
    assert stuck(world) == []
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run(git_for=git_for)
    world.run(git_for=git_for)
    assert len(stuck(world)) == 1 and world.ran() == 0


def test_a_memory_hold_for_three_days_is_filed(world):
    world.free_mb = 1000
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(stuck(world)) == 1


def test_a_stuck_findings_evidence_counts_every_reason_it_waited(world):
    """919a7c56: data-lake's pool-slots-reinstall-1214 sat three days on two PCs, and each
    filed only its last cycle's reason, `held for memory: 1325 MB free`, which cleared five
    minutes on: what held it for the three days was nowhere."""
    world.free_mb = 1000
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.free_mb = 1100
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.free_mb = 32 * 1024
    world.launch_code = 1
    world.run()
    [item] = [row for row in triage.load(world.devkit) if "after-merge-stuck" in row.detail]
    evidence = Path(str(item.fields["evidence"])).read_text(encoding="utf-8")
    assert "2 cycles: held for memory: # MB free" in evidence
    assert "1 cycle: the launch was refused" in evidence
    assert evidence.startswith("last: the launch was refused")


def test_a_task_that_starts_forgets_what_held_it(world):
    world.free_mb = 1000
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    assert after_merge_pass.read_state(world.seams())["held"]
    world.free_mb = 32 * 1024
    world.run()
    assert after_merge_pass.read_state(world.seams())["held"] == {}


def test_a_login_hold_for_three_days_files_nothing_beside_the_login_row(world):
    """51c94fd5, b155c257, 34c4a149, f7ee3908, a7fbca4c: five `every-machine` agent tasks
    on desktop-b9fc8vp, each filed stuck for a fixer while the one cause, the refused
    login, already awaited a person."""
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.session = fix_reports.LOGGED_OUT
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    world.run()
    assert stuck(world) == []
    assert after_merge_pass.login_refused_here(world.devkit)
    assert not world.done(task)


def test_a_login_hold_files_nothing_when_memory_is_short_too(world):
    """91cb9fe2, c1cd95fe, b34340ad, 41b484e4, a594ab1d: the same five tasks, filed again
    as `held for memory` because the memory refusal was read before the login, though no
    amount of memory runs a session on a machine whose login is refused."""
    fl = after_merge_pass.fix_loop
    login = after_merge_pass.Finding(fl.LOGIN_KIND, "devkit", fl.LOGIN_DETAIL)
    after_merge_pass.fix_findings.record_all([login], [], world.devkit, code=())
    world.free_mb = 1000
    task = world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    world.run()
    assert stuck(world) == []
    assert not world.done(task)


def test_days_held_by_a_refused_login_are_not_counted_once_it_is_back(world):
    """79893975, 9ab72d44, 8cd2d392, d36fd63d, 7230c8e7, 5055c2da: five tasks held three
    days by desktop-b9fc8vp's refused login were filed stuck at the first memory hold
    after it came back, and every one of them started within the hour. The clock measures
    days a task could have run; a login hold is the person's, filed once already."""
    fl = after_merge_pass.fix_loop
    login = after_merge_pass.Finding(fl.LOGIN_KIND, "devkit", fl.LOGIN_DETAIL)
    after_merge_pass.fix_findings.record_all([login], [], world.devkit, code=())
    world.free_mb = 1000
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    rows = after_merge_pass.triage.load(world.devkit)
    after_merge_pass.triage.resolve([row.id for row in rows], "logged in", root=world.devkit)
    assert not after_merge_pass.login_refused_here(world.devkit)
    world.run()
    assert stuck(world) == []
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(stuck(world)) == 1


def test_a_variable_unset_for_three_days_is_a_persons_step_and_sends_no_agent(world):
    """1239fda7, 79893975, 5173fd4b: d2-trader's devkit-notify-1202 needed the PC's
    DEVKIT_NTFY_TOPIC, ran three sessions that each found it unset, and failed for good,
    so the containers would never be recreated once a person set it. `env:` waits instead."""
    task = world.queue('agent = "recreate"\nwhen = "env:DEVKIT_NTFY_TOPIC"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    world.run()
    [row] = [row for row in after_merge_pass.triage.load(world.devkit) if "stuck" in row.detail]
    assert "DEVKIT_NTFY_TOPIC" in row.detail
    assert after_merge_pass.triage.person_step(row)
    assert world.launches == [] and not world.done(task)
    world.run(env=lambda name: name == "DEVKIT_NTFY_TOPIC")
    assert len(world.launches) == 1


def test_a_spool_unwritable_for_three_days_is_filed(world):
    world.spool.mkdir()
    (world.spool / "restart-wsl-service.request").mkdir()
    world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(stuck(world)) == 1


def test_a_refused_launch_for_three_days_is_filed(world):
    world.launch_code = 1
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(stuck(world)) == 1


def test_a_fetch_failing_for_three_days_is_filed(world):
    git(world.checkout, "remote", "set-url", "origin", "../gone.git")
    world.run()
    assert not [line for line in world.findings() if "after-merge-unread" in line]
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    world.run()
    assert len([line for line in world.findings() if "after-merge-unread" in line]) == 1


def test_a_task_that_starts_stops_its_clock(world):
    task = world.queue(TOUCH)
    world.free_mb = 1000
    world.run()
    world.free_mb = 32 * 1024
    world.run()
    assert world.done(task)
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert stuck(world) == []


def test_a_stuck_finding_resolved_while_still_stuck_is_filed_again(world):
    world.free_mb = 1000
    world.queue('agent = "x"\nwhen = "merged"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    [item] = [row for row in after_merge_pass.triage.load(world.devkit) if "stuck" in row.detail]
    after_merge_pass.triage.resolve([item.id], "looked", root=world.devkit)
    world.run()
    assert len(stuck(world)) == 2


def test_an_elevated_task_with_no_worker_sends_an_agent_as_well_as_the_persons_step(world):
    task = world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    assert world.launches == []
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    assert len(world.launches) == 1 and "restart-wsl-service" in world.launches[0][1]
    assert any(after_merge_pass.triage.PERSON_STEP in line for line in world.findings())
    assert world.on_remote(jc.handed_ref(task)) and not world.done(task)


# --- a slow or second PC -----------------------------------------------------------------------


def test_a_pc_that_wins_a_claim_after_another_finished_stops(world):
    """pc-b waits its memory turn while pc-a takes, finishes and releases the same task."""
    task = world.queue(TOUCH)
    world.free_mb = 8 * 1024

    def other_pc_runs(_seconds):
        host, world.host, world.free_mb = world.host, "pc-a", 32 * 1024
        world.run()
        world.host, world.free_mb = host, 8 * 1024

    world.host = "pc-b"
    world.run(sleep=other_pc_runs)
    assert world.ran() == 1 and world.done(task)


def test_an_elevated_request_is_not_written_twice_by_that_race(world):
    world.spool.mkdir()
    world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.free_mb = 8 * 1024
    seen = []

    def other_pc_runs(_seconds):
        host, world.host = world.host, "pc-a"
        world.run(free_mb=lambda: 32 * 1024)
        (world.spool / "restart-wsl-service.request").unlink()
        world.run(free_mb=lambda: 32 * 1024)
        seen.append(world.host)
        world.host = host

    world.host = "pc-b"
    world.run(sleep=other_pc_runs)
    assert seen and not (world.spool / "restart-wsl-service.request").exists()


def reject_done(world) -> None:
    """A server-side `update` hook that refuses every done ref, as a bad day on GitHub does."""
    hooks = world.remote() / "hooks"
    hooks.mkdir(exist_ok=True)
    script = hooks / "update"
    script.write_text(
        '#!/bin/sh\ncase "$1" in refs/devkit/done/*) echo "fatal" >&2; exit 1;; esac\nexit 0\n',
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)  # git on Linux ignores a hook without its executable bit
    git(world.remote(), "config", "core.hooksPath", "hooks")


def test_a_done_push_the_server_rejected_keeps_the_claim_and_never_reruns(world):
    reject_done(world)
    task = world.queue(TOUCH)
    world.run()
    assert not world.done(task) and world.claimed(task)
    world.host = "pc-b"
    world.run()
    world.host = "pc-a"
    world.run()
    assert world.ran() == 1, "the job ran once however often its done ref was refused"
    (world.remote() / "hooks" / "update").unlink()
    world.run()
    assert world.done(task) and not world.claimed(task) and world.ran() == 1


def test_a_task_reverted_while_the_pass_ran_an_earlier_one_does_not_run(world):
    world.queue('when = "merged"\nrun = "echo first"\n', name="a-first")
    second = world.queue(TOUCH, name="b-second")
    real = world.seams().runner

    def runner(command, timeout, **kwargs):
        if "echo first" in command:
            world.remove("carameli", f"{am.QUEUE_DIR}/b-second.toml")
        return real(command, timeout, **kwargs)

    world.run(runner=runner)
    assert world.ran() == 0 and not world.claimed(second) and not world.done(second)


def test_an_identity_that_cannot_be_confirmed_runs_nothing(world):
    """Fail closed: a task that may have been reverted waits for a fetch that works."""
    world.queue(TOUCH)
    real = world.seams().git_for
    fetches = []

    def git_for(path):
        call = real(path)

        def fake(*args, env=None):
            if args[0] == "fetch":
                fetches.append(args)
                if len(fetches) > 1:
                    return subprocess.CompletedProcess(args, 1, "", "no network")
            return call(*args, env=env)

        return fake

    world.run(git_for=git_for)
    assert world.ran() == 0 and len(fetches) >= 2


# --- running ----------------------------------------------------------------------------------


def test_a_command_that_leaves_a_background_child_is_a_success_not_a_hang(world, monkeypatch):
    monkeypatch.setattr(after_merge_pass, "RUN_TIMEOUT", 6)
    command = SLEEPING.format(py=sys.executable)
    task = world.queue(f"when = {json.dumps('merged')}\nrun = {json.dumps(command)}\n")
    world.run()
    assert world.result(task)["exit_code"] == 0 and world.done(task)


# --- every machine ------------------------------------------------------------------------------


def devkit_world(world) -> None:
    """Heartbeats live in devkit's repository, so the world needs one."""
    world.add_project("devkit")


def test_a_pass_records_its_host_in_devkits_repo_at_most_daily(world):
    devkit_world(world)
    world.run()
    ref = jc.host_ref("pc-a")
    assert world.on_remote(ref, "devkit")
    first = out(world.remote("devkit"), "rev-parse", ref)
    world.run()
    assert out(world.remote("devkit"), "rev-parse", ref) == first
    world.advance(1.1)
    world.run()
    assert out(world.remote("devkit"), "rev-parse", ref) != first


def test_a_pass_joins_the_fleet_from_devkits_checkout_and_files_no_person_s_step(world, capsys):
    """A key only an administrator may add is the elevated worker's, so nothing here is."""
    devkit_world(world)
    world.joined = after_merge_pass.fleet_ssh.Joined(["pc-b not yet in the file: requested"])
    world.run()
    assert world.joins == [world.ws / "devkit"]
    assert "fleet: pc-b not yet in the file: requested" in capsys.readouterr().out
    assert not [line for line in world.findings() if triage.PERSON_STEP in line]


def test_a_pass_says_and_files_what_the_look_at_the_session_store_found(world, capsys):
    devkit_world(world)
    found = after_merge_pass.Finding("session-sync", "devkit", "the PC is out of reach")
    looked = after_merge_pass.session_sync.Watched(["sessions kept on pc-b"], [found])
    world.run(sessions=lambda devkit, git: looked)
    assert "sessions: sessions kept on pc-b" in capsys.readouterr().out
    assert any("the PC is out of reach" in line for line in world.findings())


def test_a_pass_with_no_devkit_checkout_joins_nothing(world):
    world.run(sessions=lambda devkit, git: pytest.fail("looked"))
    assert world.joins == []
    assert world.mirrored == []
    assert world.watched == []


@pytest.mark.parametrize("sends", [True, False])
def test_a_pc_that_sends_no_fixer_files_the_checks_it_gave_up_on(world, monkeypatch, sends):
    """Its fix pass, which files them elsewhere, is off, so the PC that mirrors this ledger
    never heard of one."""
    devkit_world(world)
    checks = after_merge_pass.fix_checks
    stuck = [checks.Stuck("carameli", "plays", "missed", "")]
    monkeypatch.setattr(checks, "stuck", lambda _devkit, _root: list(stuck))
    seams = {"dispatches": lambda _root: sends}
    world.run(**seams)
    world.run(**seams)
    filed = [line for line in world.findings() if line.startswith(f"{checks.KIND}: ")]
    assert len(filed) == (0 if sends else 1)
    stuck.clear()
    world.run(**seams)
    open_now = triage.open_items(triage.load(world.devkit), ("fix-pass-finding",))
    assert not [i for i in open_now if i.fields["detail"].startswith(checks.KIND)]


def test_a_pass_looks_at_the_outcome_from_devkits_checkout(world, capsys):
    """The fix pass cannot report that it sends nobody, so another job on every PC looks."""
    devkit_world(world)
    world.run()
    assert world.watched == [world.ws / "devkit"]
    assert "outcome: devkit looked at" in capsys.readouterr().out


def test_a_pass_mirrors_its_peers_ledgers_from_devkits_checkout(world, capsys):
    """alex-pc's and desktop-b9fc8vp's rows waited for a fixer no PC sent (fleet audit
    2026-12-11): every pass now copies each peer's shard here (`ledger_mirror.pull`)."""
    devkit_world(world)
    world.run()
    assert world.mirrored == [world.ws / "devkit"]
    assert "ledger-mirror: devkit read" in capsys.readouterr().out


def test_an_every_machine_task_stays_until_each_counted_host_ran_it(world):
    devkit_world(world)
    task = world.queue('when = "merged"\non = "every-machine"\nrun = "echo x"\n')
    world.host = "pc-b"
    world.run(free_mb=lambda: 1000)
    world.host = "pc-a"
    world.run()
    boards = after_merge_pass._read_boards(world.ws, ["carameli", "devkit"], world.seams())
    board = boards["carameli"]
    hosts = jc.live_hosts(boards["devkit"].refs, world.now())
    assert hosts == {"pc-a", "pc-b"}
    assert am.removable(board.tasks, board.done, hosts) == []
    assert am.removable(board.tasks, frozenset({f"{task}/pc-a", f"{task}/pc-b"}), hosts)


def test_a_host_unseen_for_thirty_days_is_not_counted():
    now = 1_800_000_000.0
    refs = [
        jc.Ref(jc.host_ref("pc-a"), "1", now - 29 * 86_400, "host pc-a seen"),
        jc.Ref(jc.host_ref("pc-b"), "2", now - 31 * 86_400, "host pc-b seen"),
    ]
    assert jc.live_hosts(refs, now) == {"pc-a"}


def test_with_no_host_list_an_every_machine_task_is_kept():
    task = am.Task("p", am.QUEUE_DIR + "/x.toml", "abc", on=am.EVERY_MACHINE, run="x")
    assert am.removable([task], frozenset({"abc/pc-a"})) == []


def test_a_host_back_after_the_file_left_is_told_once_naming_the_task(world):
    devkit_world(world)
    world.host = "pc-b"
    world.run()
    world.host = "pc-a"
    world.advance(31)
    task = world.queue('when = "merged"\non = "every-machine"\nrun = "echo x"\n', name="sync")
    world.run()
    assert world.done(task, "pc-a")
    world.remove("carameli", f"{am.QUEUE_DIR}/sync.toml")
    world.advance(1)
    world.host = "pc-b"
    world.run()
    world.run()
    missed = [line for line in world.findings() if "after-merge-missed" in line]
    assert len(missed) == 1 and "sync" in missed[0]


def test_a_new_host_is_not_told_of_every_task_before_it_existed(world):
    devkit_world(world)
    world.queue('when = "merged"\non = "every-machine"\nrun = "echo x"\n', name="sync")
    world.run()
    world.remove("carameli", f"{am.QUEUE_DIR}/sync.toml")
    world.host = "pc-new"
    world.run()
    assert [line for line in world.findings() if "after-merge-missed" in line] == []


def test_fix_loop_leaves_an_after_merge_tree_to_the_queue(world, tmp_path):
    """A restart under a handed session read "sent again" with nothing to send it."""
    fix_loop = after_merge_pass.fix_send.fix_loop
    tree = tmp_path / "tree"
    (tree / "logs").mkdir(parents=True)
    key = f"{am.SESSION_KEY}carameli/abc"
    fix_reports.stamp(tree, key, "after-merge", problem=key, agent="claude-bg")
    found = fix_reports.Tree("carameli", tree, "b", fix_reports.read_stamp(tree), [])
    ledger = tmp_path / "dispatch.json"
    ledger.write_text("{}", encoding="utf-8")

    class Context:
        writes = True
        ledger_path = ledger
        root = tmp_path
        now = _dt.datetime.now(_dt.UTC)

    journal = after_merge_pass.fix_findings.Journal(tmp_path)
    lines = fix_loop.judge_dead(Context, found, "w", fix_reports.INTERRUPTED, "t", journal)
    assert journal.findings == [] and "sent again" not in " ".join(lines)
    assert fix_reports.read_stamp(tree).get("dead") is None


def _after_merge_tree(tmp_path, sent: _dt.datetime):
    tree = tmp_path / "tree"
    (tree / "logs").mkdir(parents=True)
    key = f"{am.SESSION_KEY}agent-terminal/83ec45df91a7"
    fix_reports.stamp(tree, key, "after-merge", problem=key, agent="claude-bg")
    fix_reports.note_on_stamp(tree, "when", sent.isoformat())
    return tree, fix_reports.Tree("agent-terminal", tree, "b", fix_reports.read_stamp(tree), [])


@pytest.mark.parametrize(
    ("age_days", "marked"),
    [(am.UNCLAIMED_AFTER_DAYS + 2, True), (am.UNCLAIMED_AFTER_DAYS, True), (1, False)],
)
def test_an_after_merge_tree_the_queue_let_go_is_left_to_the_reaper(tmp_path, age_days, marked):
    """desktop-b9fc8vp, 2026-12-19: four trees of tasks done since 12-14 were never read
    back, so never marked, so never reaped -- and reported on every pass for days."""
    fix_loop = after_merge_pass.fix_send.fix_loop
    now = _dt.datetime(2026, 12, 19, 12, tzinfo=_dt.UTC)
    tree, found = _after_merge_tree(tmp_path, now - _dt.timedelta(days=age_days))

    class Context:
        writes = True
        ledger_path = tmp_path / "dispatch.json"
        root = tmp_path

    Context.now = now
    journal = after_merge_pass.fix_findings.Journal(tmp_path)
    lines = fix_loop.judge_dead(Context, found, "w", fix_reports.LOGGED_OUT, "t", journal)
    assert journal.findings == []
    assert (fix_reports.read_stamp(tree).get("dead") == fix_reports.LOGGED_OUT) is marked
    assert ("reaper" in " ".join(lines)) is marked
    # And the reaper takes what was marked: nothing of the tree's is only here.
    pushed = subprocess.CompletedProcess([], 0, stdout="0\n", stderr="")
    reaper = session_trees.Tree(tree, "b", "HEAD", locked=False)
    assert session_trees.stillborn(reaper, lambda *_a, **_k: pushed, now) is marked


def test_a_dry_pass_never_marks_an_after_merge_tree(tmp_path):
    fix_loop = after_merge_pass.fix_send.fix_loop
    now = _dt.datetime(2026, 12, 19, 12, tzinfo=_dt.UTC)
    tree, found = _after_merge_tree(tmp_path, now - _dt.timedelta(days=10))

    class Context:
        writes = False
        ledger_path = tmp_path / "dispatch.json"
        root = tmp_path

    Context.now = now
    journal = after_merge_pass.fix_findings.Journal(tmp_path)
    fix_loop.judge_dead(Context, found, "w", fix_reports.LOGGED_OUT, "t", journal)
    assert fix_reports.read_stamp(tree).get("dead") is None


def test_an_unreadable_stamp_time_keeps_the_tree_held():
    fix_loop = after_merge_pass.fix_send.fix_loop
    now = _dt.datetime(2026, 12, 19, 12, tzinfo=_dt.UTC)
    assert not fix_loop.queue_let_go({"when": "not a time"}, now)
    assert not fix_loop.queue_let_go({"when": "2026-12-01T00:00:00"}, now)  # no offset
    assert not fix_loop.queue_let_go({}, now)
