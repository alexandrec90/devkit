"""`scripts/after-merge-pass.py`: a project's queue, read off origin and carried out.

What each kind of task does, end to end against real refs (`after_merge_world`). What a
task's state may and may not become is `tests/test_after_merge_lifecycle.py`.
"""

from __future__ import annotations

import json
import subprocess
import time

import elevated_request
import pytest
from after_merge_world import (
    DAY,
    TOUCH,
    after_merge_pass,
    am,
    git,
    jc,
    make_world,
    out,
    refusing_push,
    triage,
)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


# --- a run task ---------------------------------------------------------------------------------


def test_a_due_command_runs_in_the_static_checkout_and_is_recorded_on_github(world):
    task = world.queue(TOUCH)
    assert world.run() == 0
    assert (world.checkout / "ran.txt").is_file()
    assert world.done(task) and not world.claimed(task), "done, and the claim given back"
    assert world.result(task)["status"] == am.PASSED
    assert world.result(task)["exit_code"] == 0
    assert world.launches == []


def test_a_finished_task_never_runs_again(world):
    world.queue(TOUCH)
    world.run()
    (world.checkout / "ran.txt").unlink()
    world.run()
    assert not (world.checkout / "ran.txt").exists()


def test_a_checkout_behind_origin_is_fast_forwarded_first(world):
    world.queue('run = "echo x"\nwhen = "merged"\n')
    world.run()
    assert out(world.checkout, "rev-parse", "HEAD") == out(world.remote(), "rev-parse", "main")


@pytest.mark.parametrize("state", ["branch", "dirty"])
def test_a_checkout_a_person_is_in_is_left_and_a_throwaway_tree_runs_it(world, state):
    """Skipped would be the dead end; moved would be someone's work lost."""
    if state == "branch":
        git(world.checkout, "checkout", "-q", "-b", "agent/theirs")
    else:
        (world.checkout / "README.md").write_text("edited\n", encoding="utf-8")
    task = world.queue(TOUCH)
    head = out(world.checkout, "rev-parse", "HEAD")
    world.run()
    assert not (world.checkout / "ran.txt").exists()
    assert out(world.checkout, "rev-parse", "HEAD") == head
    assert "after-merge" in world.result(task)["where"]
    assert world.done(task)
    assert len(out(world.checkout, "worktree", "list").splitlines()) == 1, "the tree was removed"


def test_a_failed_command_goes_to_an_agent_with_its_command_and_output(world):
    # `&&`, not `&`: under POSIX sh a lone `&` backgrounds the echo, racing its output
    # against the exit; cmd.exe and sh both read `&&` as "then".
    task = world.queue('run = "echo it-broke&& exit 3"\nwhen = "merged"\n')
    world.run()
    [(name, prompt)] = world.launches
    assert name == "job" and "exit 3" in prompt and "it-broke" in prompt
    assert "ship intent" in prompt
    assert str(world.devkit) in prompt, "the whole output's path is in the prompt"
    result = world.result(task)
    assert result["exit_code"] == 3 and "it-broke" in result["output"]
    assert result["status"] == after_merge_pass.HANDED


def test_an_untrusted_checkout_refuses_the_command_and_files_it(world):
    real = world.seams().git_for

    def git_for(path):
        git_call = real(path)

        def fake(*args, env=None):
            if args[0] == "rev-parse" and "--is-inside-work-tree" in args:
                said = "fatal: detected dubious ownership in repository at x"
                return subprocess.CompletedProcess(args, 128, "", said)
            return git_call(*args, env=env)

        return fake

    task = world.queue(TOUCH)
    world.run(git_for=git_for)
    assert not (world.checkout / "ran.txt").exists()
    assert not world.done(task) and not world.claimed(task)
    assert any("dubious ownership" in line for line in world.findings())


def test_a_done_ref_that_failed_to_push_is_retried_without_running_again(world):
    task = world.queue(TOUCH)
    world.run()
    # As a pass that finished the job and lost the network before the done ref landed.
    git(world.remote(), "update-ref", "-d", jc.done_ref(task))
    (world.checkout / "ran.txt").unlink()
    world.run()
    assert not (world.checkout / "ran.txt").exists()
    assert world.done(task)


# --- an agent task --------------------------------------------------------------------------


def test_an_agent_task_starts_a_session_told_what_to_do(world):
    world.queue('agent = "Rebuild the index."\nwhen = "merged"\n')
    world.run()
    [(_, prompt)] = world.launches
    assert "Rebuild the index." in prompt and "ship intent" in prompt


def test_a_task_another_session_is_already_finishing_starts_no_second_one(world):
    """6e6db16e: a fixer had removed the task's file in its own tree, and the queue, which
    reads origin, sent a second session at the same work."""
    task = world.queue('agent = "Rebuild the index."\nwhen = "merged"\n')
    tree = world.base / "fixer"
    git(world.checkout, "fetch", "-q", "origin")
    git(world.checkout, "worktree", "add", "-q", "-b", "agent/fix", str(tree), "origin/main")
    (tree / am.QUEUE_DIR / "job.toml").unlink()
    (tree / "logs").mkdir()
    world.ship_from(tree)
    world.run()
    assert world.launches == [] and not world.claimed(task)
    (tree / "logs" / "ship-intent.md").unlink()
    world.run()
    assert len(world.launches) == 1, "that session is gone, and the task still stands"


def test_a_checkout_claude_code_does_not_trust_starts_no_session_and_awaits_a_person(
    world, monkeypatch
):
    """2026-11-20/21: host-scripts' queue cut four trees in 13 hours, each refused at launch
    as an untrusted workspace, and filed nothing but a record line. Only a checkout the
    pass cannot answer the prompt for (`fix_reports.trust`) gets this far."""
    monkeypatch.setattr(after_merge_pass.fix_reports, "trust", lambda _checkout: False)
    task = world.queue('agent = "Rebuild the index."\nwhen = "merged"\n')
    world.run()
    world.run()
    assert world.launches == [] and not world.done(task) and not world.claimed(task)
    marker = f"{after_merge_pass.fix_loop.UNTRUSTED_KIND}: "
    filed = [line for line in world.findings() if line.startswith(marker)]
    assert len(filed) == 1 and triage.PERSON_STEP in filed[0]
    monkeypatch.setattr(after_merge_pass.fix_reports, "trust", lambda _checkout: True)
    world.run()
    assert len(world.launches) == 1, "trusted, the next cycle starts it"


def test_a_checkout_the_pass_can_trust_starts_its_session_with_nothing_filed(world, monkeypatch):
    """Claude Code's prompt is answered by the pass (`fix_reports.trust`), never relayed."""
    answered: list = []
    monkeypatch.setattr(
        after_merge_pass.fix_reports, "trust", lambda checkout: answered.append(checkout) or True
    )
    world.queue('agent = "Rebuild the index."\nwhen = "merged"\n')
    world.run()
    assert answered and len(world.launches) == 1
    marker = f"{after_merge_pass.fix_loop.UNTRUSTED_KIND}: "
    assert not any(line.startswith(marker) for line in world.findings())


def test_a_session_that_died_untrusted_files_the_persons_step(world, monkeypatch):
    world.queue('agent = "Rebuild the index."\nwhen = "merged"\n')
    world.run()
    monkeypatch.setattr(after_merge_pass.fix_reports, "trust", lambda _checkout: False)
    world.session = after_merge_pass.fix_reports.UNTRUSTED
    world.run()
    marker = f"{after_merge_pass.fix_loop.UNTRUSTED_KIND}: "
    assert any(line.startswith(marker) for line in world.findings())


def test_a_malformed_file_reaches_an_agent_instead_of_being_dropped(world):
    world.queue('run = "no closing quote\n', name="broken")
    world.run()
    [(name, prompt)] = world.launches
    assert name == "broken" and "not a valid after-merge task" in prompt


def test_a_stray_file_in_the_queue_reaches_an_agent_too(world):
    world.write("carameli", f"{am.QUEUE_DIR}/notes.md", "remember to rebuild\n")
    world.run()
    [(_, prompt)] = world.launches
    assert "remember to rebuild" in prompt


@pytest.mark.parametrize("devkit_toml", ["", '[delivery]\nflow = "direct"\n'])
def test_a_session_named_for_a_pc_starts_there_whatever_its_fix_pass_is_set_to(world, devkit_toml):
    """Holding it would stall the task three days and send it elsewhere, which is the
    cross-PC case this queue exists for; an intent left a while is what the ship task
    is for, and a stalled task is what nothing picks up."""
    world.mode = "off"
    if devkit_toml:
        world.write("carameli", ".devkit.toml", devkit_toml)
    world.queue(f'agent = "x"\nwhen = "merged"\non = "{world.host}"\n')
    world.run()
    assert [name for name, _ in world.launches] == ["job"]


def test_a_failed_command_reaches_an_agent_whatever_the_fix_pass_is_set_to(world):
    world.mode = "off"
    task = world.queue('run = "exit 3"\nwhen = "merged"\n')
    world.run()
    assert world.result(task)["status"] == after_merge_pass.HANDED


# --- what is read, and when it counts --------------------------------------------------------


def test_the_queue_comes_from_origin_never_from_a_working_tree(world):
    queue = world.checkout / am.QUEUE_DIR
    queue.mkdir()
    (queue / "local.toml").write_text(TOUCH, encoding="utf-8")
    world.run()
    assert not (world.checkout / "ran.txt").exists() and world.launches == []


def test_a_revert_removes_the_task_with_its_file(world):
    world.queue('run = "echo x> ran.txt"\nwhen = "pr:carameli#5"\n')
    world.remove("carameli", f"{am.QUEUE_DIR}/job.toml")
    world.merged_prs.add(("carameli", 5))
    world.run()
    assert not (world.checkout / "ran.txt").exists()


def _on_main(world, *args: str) -> None:
    """One git step in carameli's seed, on the remote's `main` as a merged PR would be."""
    git(world.base / "carameli-seed", *args)


def test_a_revert_that_restores_a_finished_tasks_file_does_not_run_it_again(world):
    """02e32438: the fix pass reverted agent-terminal's "Remove finished after-merge tasks",
    which put a finished `reland-d74c7ea.toml` back, and the queue sent a session at it."""
    task = world.queue(TOUCH)
    world.run()
    assert world.done(task)
    world.remove("carameli", f"{am.QUEUE_DIR}/job.toml")
    _on_main(world, "revert", "--no-edit", "HEAD")
    (world.checkout / "ran.txt").unlink()
    world.run()
    assert not (world.checkout / "ran.txt").exists()
    assert world.launches == []


def test_a_reland_task_whose_work_is_already_relanded_finishes_with_no_session(world):
    """agent-terminal's `reland-894ba8c` was re-landed by #85, and a second session was
    still sent at its task."""
    sha = "894ba8c" + "0" * 33
    task = world.queue('agent = "Land it again."\nwhen = "merged"\n', name="reland-894ba8c")
    _on_main(
        world,
        "commit",
        "-q",
        "--no-verify",
        "--allow-empty",
        "-m",
        "Land it",
        "-m",
        f"Reland-of: {sha}",
    )
    world.run()
    assert world.launches == []
    assert world.done(task)


def test_a_reland_whose_added_files_are_back_on_main_gets_no_session(world):
    """c23321ee: sports_betting's #144 re-added every file of the reverted c614d87 with its
    fixes and no `Reland-of:`, and `reland-c614d87-retry-1208` still sent a session, whose
    cherry-pick conflicted add/add."""
    world.write("carameli", "models/evaluate.py", "work\n")
    seed = world.base / "carameli-seed"
    sha = git(seed, "rev-parse", "HEAD").stdout.strip()
    task = world.queue(
        'agent = "Land it again."\nwhen = "merged"\n', name=f"reland-{sha[:7]}-retry-1208"
    )
    world.run()
    assert world.launches == []
    assert world.done(task)


def test_a_reland_whose_added_files_are_still_gone_gets_its_session(world):
    world.write("carameli", "models/evaluate.py", "work\n")
    seed = world.base / "carameli-seed"
    sha = git(seed, "rev-parse", "HEAD").stdout.strip()
    world.remove("carameli", "models/evaluate.py")
    world.queue('agent = "Land it again."\nwhen = "merged"\n', name=f"reland-{sha[:7]}")
    world.run()
    [(name, _)] = world.launches
    assert name == f"reland-{sha[:7]}"


def test_a_reland_task_nobody_relanded_still_gets_its_session(world):
    world.queue('agent = "Land it again."\nwhen = "merged"\n', name="reland-894ba8c")
    _on_main(
        world, "commit", "-q", "--no-verify", "--allow-empty", "-m", "x", "-m", "Reland-of: 1234567"
    )
    world.run()
    [(name, _)] = world.launches
    assert name == "reland-894ba8c"


def test_green_waits_for_the_green_branch_in_a_direct_project(world):
    world.write("carameli", ".devkit.toml", '[delivery]\nflow = "direct"\n')
    task = world.queue('run = "echo x> ran.txt"\n')
    world.run()
    assert not world.done(task), "a missing green branch is not yet"
    git(world.remote(), "branch", "green", "main")
    world.run()
    assert world.done(task)


def test_green_reads_as_merged_in_a_gated_project_with_no_green_branch_yet(world):
    """Every commit of its default branch passed the gate before it merged, and nothing
    should stall before the project adopts the branch."""
    task = world.queue('run = "echo x> ran.txt"\n')
    world.run()
    assert world.done(task)


@pytest.mark.parametrize("devkit_toml", ["", '[delivery]\nflow = "direct"\n'])
def test_a_green_branch_is_honoured_in_every_flow(world, devkit_toml):
    """The post-merge job advances it in gated projects too, and a commit it has not
    reached is not green there either."""
    if devkit_toml:
        world.write("carameli", ".devkit.toml", devkit_toml)
    git(world.remote(), "branch", "green", "main")
    task = world.queue('run = "echo x> ran.txt"\n')
    world.run()
    assert not world.done(task), "green is behind the commit that queued it"
    git(world.remote(), "branch", "-f", "green", "main")
    world.run()
    assert world.done(task)


def test_released_waits_for_a_tag_containing_the_commit(world):
    task = world.queue('run = "echo x"\nwhen = "released"\n')
    world.run()
    assert not world.done(task)
    git(world.remote(), "tag", "v1.0.0", "main")
    world.run()
    assert world.done(task)


def test_adopted_waits_for_a_stamp_that_holds_the_devkit_commit(world):
    """edbd9812: a re-land whose fix was vendored had no condition to wait on."""
    world.add_project("devkit")
    before = git(world.remote("devkit"), "rev-parse", "main").stdout.strip()
    world.write("devkit", "fix.py", "fixed\n")
    fix = git(world.remote("devkit"), "rev-parse", "main").stdout.strip()
    world.write("devkit", "release.py", "released\n")
    release = git(world.remote("devkit"), "rev-parse", "--short", "main").stdout.strip()
    world.write("carameli", "DEVKIT_VERSION", f"{before}\n")
    task = world.queue(f'run = "echo x"\nwhen = "adopted:{fix[:7]}"\n')
    world.run()
    assert not world.done(task)
    world.write("carameli", "DEVKIT_VERSION", f"{release}\n")
    world.run()
    assert world.done(task)


def test_a_pr_condition_is_asked_of_rest_and_waits_for_merged(world):
    task = world.queue('run = "echo x"\nwhen = "pr:carameli#7"\n')
    world.run()
    assert not world.done(task)
    world.merged_prs.add(("carameli", 7))
    world.run()
    assert world.done(task)


def test_a_task_condition_can_wait_on_another_projects_queue(world):
    world.add_project("devkit")
    first = world.queue('run = "echo x"\nwhen = "released"\n', name="first", project="devkit")
    second = world.queue('run = "echo y"\nwhen = "task:devkit/first"\n')
    world.run()
    assert not world.done(second)
    git(world.remote("devkit"), "tag", "v1", "main")
    world.run()
    assert world.done(first, project="devkit")
    world.run()
    assert world.done(second)


def test_a_task_condition_survives_the_tidy_that_removed_the_file_it_names(world):
    world.queue('run = "echo x"\nwhen = "merged"\n', name="first")
    world.run()
    world.remove("carameli", f"{am.QUEUE_DIR}/first.toml")
    second = world.queue('run = "echo y"\nwhen = "task:first"\n', name="second")
    world.run()
    assert world.done(second)


# --- which PC ------------------------------------------------------------------------------------


def test_a_hostname_runs_only_there(world):
    task = world.queue('run = "echo x"\nwhen = "merged"\non = "pc-b"\n')
    world.run()
    assert not world.done(task)
    world.host = "pc-b"
    world.run()
    assert world.done(task)


def test_a_task_any_pc_can_take_is_taken_once(world):
    task = world.queue(TOUCH)
    world.run()
    world.host = "pc-b"
    (world.checkout / "ran.txt").unlink()
    world.run()
    assert not (world.checkout / "ran.txt").exists() and world.done(task)


def test_a_task_another_pc_has_claimed_is_left_to_it(world):
    task = world.queue(TOUCH)
    git(world.checkout, "fetch", "-q", "origin")
    assert jc.claim(after_merge_pass.sweep.git_for(world.checkout), task, jc.RUN, "pc-b").won
    world.run()
    assert not (world.checkout / "ran.txt").exists() and not world.done(task)
    assert world.slept == [], "a claim already seen is not worth waiting a turn for"


def test_a_stale_claim_of_a_gone_pc_is_broken_and_the_task_runs(world):
    task = world.queue(TOUCH)
    git(world.checkout, "fetch", "-q", "origin")
    long_ago = time.time() - jc.TTL[jc.RUN].total_seconds() - 60
    git_call = after_merge_pass.sweep.git_for(world.checkout)
    assert jc.claim(git_call, task, jc.RUN, "pc-b", long_ago).won
    world.run()
    assert world.done(task) and (world.checkout / "ran.txt").is_file()


def test_every_machine_runs_once_per_host_with_no_claim_between_them(world):
    task = world.queue('run = "echo x> ran.txt"\nwhen = "merged"\non = "every-machine"\n')
    world.run()
    assert world.done(task, "pc-a") and not world.claimed(task)
    (world.checkout / "ran.txt").unlink()
    world.run()
    assert not (world.checkout / "ran.txt").exists(), "once on each"
    world.host = "pc-b"
    world.run()
    assert world.done(task, "pc-b")


def test_a_network_failure_while_claiming_is_not_a_win(world):
    """The whole of why `FAILED` exists: try next cycle, never go ahead."""
    task = world.queue(TOUCH)
    world.run(git_for=refusing_push(world))
    assert not (world.checkout / "ran.txt").exists()
    world.run()
    assert (world.checkout / "ran.txt").is_file() and world.done(task)


def test_a_pc_under_the_memory_hold_claims_nothing(world):
    world.free_mb = 1000
    task = world.queue(TOUCH)
    world.run()
    assert not world.claimed(task) and not world.done(task)


def test_a_pc_short_of_disk_claims_nothing_heavy(world):
    task = world.queue(TOUCH)
    world.run(disk=lambda: jc.DISK_FLOOR_MB - 1)
    assert not world.claimed(task) and not world.done(task)
    world.run(disk=lambda: jc.DISK_FLOOR_MB)
    assert world.done(task)


def test_the_world_never_reads_this_pcs_own_drive(world):
    """A PC under the disk floor turned 47 of these tests red, every one held for disk:
    the world faked memory and left the drive on `job_claims.disk_here`."""
    probes = {
        name: field.default
        for name, field in after_merge_pass.Seams.__dataclass_fields__.items()
        if name in {"free_mb", "disk"}
    }
    seams = world.seams()
    assert set(probes) == {"free_mb", "disk"}
    assert all(getattr(seams, name) is not real for name, real in probes.items())
    assert seams.disk() >= jc.DISK_FLOOR_MB


def test_a_worker_says_it_is_alive_on_devkit_and_a_workstation_does_not(world):
    world.add_project("devkit")
    world.run(role=lambda _root: "workstation")
    assert not world.on_remote(jc.worker_ref("pc-a"), "devkit")
    world.host = "pc-b"
    world.run(role=lambda _root: "worker")
    assert world.on_remote(jc.worker_ref("pc-b"), "devkit")


def test_a_worker_beat_says_whether_its_own_fix_pass_dispatches(world):
    """alex-pc beat with `devkit.fixPass` off and the workstation held every fixer half
    an hour for it (fleet audit 2026-12-11): the beat now says which it is."""
    world.add_project("devkit")
    ref = jc.worker_ref("pc-b")
    world.host = "pc-b"
    world.run(role=lambda _root: "worker", dispatches=lambda _root: False)
    subject = out(world.remote("devkit"), "log", "-1", "--format=%s", ref)
    assert jc.DISPATCHES not in subject
    world.run(role=lambda _root: "worker", dispatches=lambda _root: True)
    subject = out(world.remote("devkit"), "log", "-1", "--format=%s", ref)
    assert jc.DISPATCHES in subject, "a switched pass restamps the beat on the next fire"


def test_a_worker_beat_names_the_projects_it_has(world):
    world.add_project("devkit")
    world.host = "pc-b"
    world.run(role=lambda _root: "worker")
    subject = out(world.remote("devkit"), "log", "-1", "--format=%s", jc.worker_ref("pc-b"))
    beat = jc.Ref(jc.worker_ref("pc-b"), "1", 0.0, subject.strip())
    assert jc.TAKES in subject and jc.takes(beat, "devkit")
    assert not jc.takes(beat, "sprite-bench")


def test_a_worker_whose_login_is_refused_does_not_say_it_dispatches(world):
    """Both workers' logins were refused, so every fixer they sent died at its first
    reply, and the workstation still held each red half an hour for them (4a252280)."""
    world.add_project("devkit")
    ref = jc.worker_ref("pc-b")
    world.host = "pc-b"
    for refused in (True, False):
        world.run(
            role=lambda _root: "worker",
            dispatches=lambda _root: True,
            login_refused=lambda _devkit, refused=refused: refused,
        )
        subject = out(world.remote("devkit"), "log", "-1", "--format=%s", ref)
        assert (jc.DISPATCHES in subject) is not refused


def test_each_cycle_adopts_settings_left_in_the_retired_workspace_file_first(world, capsys):
    """desktop-b9fc8vp came back after #901 with its settings only there (2026-12-11)."""
    asked = []
    world.run(adopt=lambda root: asked.append(root) or "adopted devkit.fixPass from x")
    assert asked == [world.devkit]
    assert "after-merge: adopted devkit.fixPass" in capsys.readouterr().out


def test_a_workstation_leaves_a_command_to_a_live_worker_until_its_beat_goes_quiet(world, capsys):
    """A worker that went quiet -- off, asleep, offline -- stops costing the workstation
    anything once its beat is older than `WORKER_ALIVE`, window or no window."""
    world.add_project("devkit")
    world.host = "pc-b"
    world.run(role=lambda _root: "worker")
    world.host = "pc-a"
    task = world.queue(TOUCH)
    world.run(role=lambda _root: "workstation")
    assert not world.claimed(task) and not world.done(task)
    assert "held for a worker (pc-b" in capsys.readouterr().out
    world.advance(jc.WORKER_ALIVE.total_seconds() / DAY)
    world.run(role=lambda _root: "workstation")
    assert world.done(task), "the window is still open, and nobody is there to fill it"
    assert "no worker to wait for" in capsys.readouterr().out


def test_a_workstation_with_no_worker_beating_takes_a_command_at_once(world):
    """The regression: the only worker offline for two weeks, and every heavy job on
    the workstation held half an hour for it all the same."""
    world.add_project("devkit")
    task = world.queue(TOUCH)
    world.run(role=lambda _root: "workstation")
    assert world.done(task)


def test_a_worker_takes_a_command_at_once(world):
    task = world.queue(TOUCH)
    world.run(role=lambda _root: "worker")
    assert world.done(task)


def test_only_a_heavy_task_that_another_machine_could_take_waits_for_a_worker(world):
    cycle = after_merge_pass.Cycle(
        world.seams(), after_merge_pass.fix_findings.Journal(world.devkit), role="workstation"
    )
    unread = am.parse("carameli", f"{am.QUEUE_DIR}/n.toml", "c" * 12, 'run = "x"')
    assert after_merge_pass._left_to_a_worker(unread, cycle) == "", "no devkit refs read"
    cycle.devkit_refs = (jc.Ref(jc.worker_ref("pc-b"), "1", world.now()),)
    every = am.parse(
        "carameli", f"{am.QUEUE_DIR}/e.toml", "a" * 12, f'run = "x"\non = "{am.EVERY_MACHINE}"'
    )
    assert after_merge_pass._left_to_a_worker(every, cycle) == ""
    run = am.parse("carameli", f"{am.QUEUE_DIR}/r.toml", "b" * 12, 'run = "x"')
    assert after_merge_pass._left_to_a_worker(run, cycle).startswith(jc.HELD_FOR_WORKER)
    assert after_merge_pass.HEAVY == {am.RUN, am.AGENT}


def test_a_pc_waits_its_turn_once_a_pass_by_how_full_it_is(world):
    world.free_mb = 6000
    world.queue('run = "echo x"\nwhen = "merged"\n', name="one")
    world.queue('run = "echo y"\nwhen = "merged"\n', name="two")
    world.run()
    assert world.slept == [jc.delay_seconds(6000)]


def test_docker_is_only_asked_when_a_task_wants_it(world):
    asked = []

    def docker():
        asked.append(True)
        return True

    world.queue('run = "echo x"\nwhen = "merged"\n')
    world.run(docker=docker)
    assert asked == []
    task = world.queue('run = "echo y"\nwhen = "merged"\non = "docker"\n', name="rebuild")
    world.run(docker=docker)
    assert asked == [True] and world.done(task)


def test_a_machine_without_docker_leaves_a_docker_task(world):
    task = world.queue('run = "echo y"\nwhen = "merged"\non = "docker"\n')
    world.run()
    assert not world.done(task) and not world.claimed(task)


def test_a_host_gone_for_days_loses_its_task_to_an_agent_on_a_pc_that_is_awake(world):
    task = world.queue('run = "make db"\nwhen = "merged"\non = "never-seen"\n')
    world.run()
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    [(_, prompt)] = world.launches
    assert "never-seen" in prompt and "make db" in prompt
    assert "may be off" in prompt and "never seen" in prompt, "Tailscale said nothing"
    assert world.on_remote(jc.handed_ref(task)) and not world.done(task)
    assert world.tailnet_reads == 1


def test_a_reroute_says_its_host_is_on_the_tailnet_when_tailscale_does(world):
    """desktop-b9fc8vp answered SSH with nobody logged on, and was reported unreachable."""
    world.tailnet_status = json.dumps(
        {"Self": {"HostName": world.host}, "Peer": {"k": {"HostName": "pc-b", "Online": True}}}
    )
    world.queue('run = "make db"\nwhen = "merged"\non = "pc-b"\n')
    world.run()
    assert world.tailnet_reads == 0, "a pass that reroutes nothing asks no tailscale"
    world.advance(am.UNCLAIMED_AFTER_DAYS + 0.1)
    world.run()
    [(_, prompt)] = world.launches
    assert "pc-b, which is on the tailnet" in prompt and "SSH" in prompt


def test_the_first_sight_of_a_task_starts_its_clock_and_it_is_kept(world):
    task = world.queue('run = "x"\nwhen = "merged"\non = "never-seen"\n')
    world.run()
    first = after_merge_pass.read_state(world.seams())["seen"][f"carameli/{task}"]
    world.run()
    assert after_merge_pass.read_state(world.seams())["seen"][f"carameli/{task}"] == first
    assert world.launches == []


# --- elevated ----------------------------------------------------------------------------------


def test_an_elevated_task_writes_its_request_for_the_worker(world):
    world.spool.mkdir()
    task = world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    assert [path.name for path in world.spool.iterdir()] == ["restart-wsl-service.request"], (
        "the name is the whole request, and nothing else belongs in the folder"
    )
    assert (world.spool / "restart-wsl-service.request").stat().st_size == 0, (
        "an unelevated process leaves only an empty file (elevated_worker.py)"
    )
    record = world.result(task)
    assert record["id"] == task and record["project"] == "carameli", "kept as a record"
    assert record["requested_by"] == world.host and record["status"] == "requested"


def test_the_queue_spells_the_request_as_the_worker_reads_it():
    """One spelling, owned by `elevated_request.py`, so a verb the worker gains or a spool
    it moves reaches the queue without a second edit."""
    assert am.ELEVATED_VERBS == elevated_request.VERBS
    assert am.ELEVATED_SPOOL == elevated_request.SPOOL
    assert am.REQUEST_SUFFIX == elevated_request.REQUEST_SUFFIX


@pytest.mark.parametrize("verb", am.ELEVATED_VERBS)
def test_the_request_file_is_exactly_the_verb_with_its_suffix(world, verb):
    world.spool.mkdir()
    world.queue(f'elevated = "{verb}"\nwhen = "merged"\n')
    world.run()
    assert (world.spool / f"{verb}.request").is_file()


def test_a_session_asking_for_a_reboot_gets_an_agent_told_why_it_did_not_happen(world):
    """No such verb, no request and no person's step: the worker is not what is missing."""
    world.spool.mkdir()
    world.queue('elevated = "reboot-when-idle"\nwhen = "merged"\n')
    world.run()
    [(_, prompt)] = world.launches
    assert "did not happen" in prompt and "reboot-when-idle" in prompt
    assert list(world.spool.iterdir()) == []
    assert not [line for line in world.findings() if triage.PERSON_STEP in line]


def test_no_elevated_task_means_no_persons_step_however_absent_the_worker(world):
    """A machine with no worker and nothing asking for one is told nothing."""
    world.queue(TOUCH)
    world.run()
    assert not [line for line in world.findings() if "after-merge-no-worker" in line]


def test_no_spool_folder_is_a_persons_step_and_the_task_stays_open(world):
    """The worker may yet be installed, and then it should still happen."""
    task = world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    world.run()
    assert not world.done(task) and not world.claimed(task)
    [detail] = [line for line in world.findings() if "after-merge-no-worker" in line]
    assert triage.PERSON_STEP in detail and "restart-wsl-service" in detail
    # dafe6d4c: this PC's own interpreter, never a bare `python` (uv's trampoline over SSH).
    assert f"{elevated_request.real_interpreter()} -I -S " in detail
    assert "install-elevated-worker.py" in detail and "--yes" in detail
    assert "administrator shell" in detail and world.host in detail
    world.spool.mkdir()
    world.run()
    assert (world.spool / "restart-wsl-service.request").is_file()


def test_a_spool_that_cannot_be_written_is_tried_next_cycle(world):
    world.spool.mkdir()
    (world.spool / "restart-wsl-service.request").mkdir()
    task = world.queue('elevated = "restart-wsl-service"\nwhen = "merged"\n')
    world.run()
    assert not world.done(task) and not world.claimed(task)


# --- the verbs -----------------------------------------------------------------------------------


def test_status_says_what_is_due_and_touches_nothing(world, capsys):
    task = world.queue(TOUCH)
    assert after_merge_pass.status(world.ws, [], world.seams()) == 0
    said = capsys.readouterr().out
    assert f"carameli job [{task}]: take" in said
    assert not world.claimed(task) and not (world.checkout / "ran.txt").exists()


def test_tidy_now_takes_no_task_and_keeps_the_rest_of_the_state(world):
    finished = world.queue(TOUCH, name="finished")
    world.run()
    world.queue(TOUCH.replace("ran.txt", "new.txt"), name="waiting")
    seen = after_merge_pass.read_state(world.seams())["seen"]
    created = []

    def gh_for(path):
        real = world.gh_for(path)

        def gh(*args):
            created.append(args)
            return real(*args)

        return gh

    assert after_merge_pass.tidy_now(world.ws, [], world.seams(gh_for=gh_for)) == 0
    assert not (world.checkout / "new.txt").exists(), "the queue is not run by a tidy"
    assert any(call[:2] == ("pr", "create") and finished in " ".join(call) for call in created)
    assert after_merge_pass.read_state(world.seams())["seen"] == seen


def test_held_kind_masks_the_numbers_a_reason_was_read_at():
    one = after_merge_pass.held_kind("held for memory: 1325 MB free")
    assert one == after_merge_pass.held_kind("held for memory: 2142 MB free")
    assert one == "held for memory: # MB free"
    assert after_merge_pass.held_kind("the pass ran out of time") == "the pass ran out of time"


def test_held_evidence_leads_with_the_last_reason_then_counts_by_cycles():
    tally = {"held for memory: # MB free": 1, "the pass ran out of time": 40}
    told = after_merge_pass.held_evidence("held for memory: 1325 MB free", tally)
    assert told.splitlines() == [
        "last: held for memory: 1325 MB free",
        "waited on, by cycles:",
        "40 cycles: the pass ran out of time",
        "1 cycle: held for memory: # MB free",
    ]
    assert after_merge_pass.held_evidence("x", {}).startswith("last: x\n")


def test_a_pass_with_nothing_queued_reports_and_writes_its_state(world, capsys):
    seams = world.seams()
    assert isinstance(seams, after_merge_pass.Seams)
    assert after_merge_pass.run_pass(world.ws, [], seams) == 0
    assert "1 queues read on pc-a" in capsys.readouterr().out
    assert set(after_merge_pass.read_state(seams)) == {"seen", "due", "held", "unread", "tidied"}


def test_a_project_with_no_checkout_here_is_another_pcs(world):
    world.projects.append("elsewhere")
    assert after_merge_pass.here(world.ws, []) == ["carameli"]


def test_a_named_project_narrows_the_pass(world):
    world.add_project("devkit")
    assert after_merge_pass.here(world.ws, ["devkit"]) == ["devkit"]


def test_a_fetch_that_fails_is_next_cycles_and_no_other_projects_problem(world, capsys):
    world.add_project("devkit")
    git(world.ws / "devkit", "remote", "set-url", "origin", "../gone.git")
    task = world.queue(TOUCH)
    assert world.run() == 0
    assert world.done(task)
    assert "devkit: fetch failed" in capsys.readouterr().out


def test_a_session_is_stamped_as_the_passs_and_told_how_to_finish(world, monkeypatch):
    """Stamped, its PR merges itself and a dead one is the pass's to offer again. The prompt
    carries the fixer's frame, which is how a session knows nobody is watching."""
    tree = world.base / "tree"
    tree.mkdir()
    opened = {}

    def open_session(launch, where, branch, prompt, title):
        opened.update(launch=launch, where=where, prompt=prompt)
        return 0

    fix_trees = after_merge_pass.fix_trees
    monkeypatch.setattr(after_merge_pass.agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(fix_trees, "cut_fresh_tree", lambda *a: (tree, "agent/after-merge-x-1106"))
    monkeypatch.setattr(fix_trees, "provision_tree", lambda path: ["provisioned"])
    monkeypatch.setattr(after_merge_pass.fix_send.fix_prs, "open_session", open_session)
    task = am.parse("carameli", f"{am.QUEUE_DIR}/x.toml", "a" * 12, 'agent = "do it"')
    board = after_merge_pass.Board("carameli", world.checkout, "main")
    code, said, where, branch = after_merge_pass.launch_session(task, board, am.task_prompt(task))
    assert code == 0 and "provisioned" in said
    assert where == str(tree) and branch == "agent/after-merge-x-1106"
    assert opened["launch"].agent == "claude-bg" and opened["where"] == tree
    assert opened["prompt"].startswith(after_merge_pass.fix_prompts.ROLE)
    assert "do it" in opened["prompt"] and "ship intent" in opened["prompt"]
    assert "the fix pass commits, pushes" in opened["prompt"]
    assert "\n" not in opened["prompt"]
    stamp = after_merge_pass.fix_reports.read_stamp(tree)
    assert stamp["key"] == f"{am.SESSION_KEY}{am.seen_key(task)}"
    assert (tree / after_merge_pass.fix_reports.ORIGIN_FILE).is_file()


def test_a_session_with_no_tree_to_open_in_says_so(world, monkeypatch):
    monkeypatch.setattr(after_merge_pass.agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(after_merge_pass.fix_trees, "cut_fresh_tree", lambda *a: (None, "x"))
    task = am.parse("carameli", f"{am.QUEUE_DIR}/x.toml", "a" * 12, 'agent = "do it"')
    board = after_merge_pass.Board("carameli", world.checkout, "main")
    code, said, _, _ = after_merge_pass.launch_session(task, board, "go")
    assert code == 1 and "could not cut" in said
    assert after_merge_pass.Session(code, said).tree == ""


def test_an_elevated_pass_cuts_no_tree_for_a_session_it_may_not_launch(world, monkeypatch):
    """2026-11-30: a worker's jobs ran as the built-in Administrator, which UAC never
    filters, so every launch was refused after its tree was cut and provisioned -- 2,293
    trees in four days. Refused first, there is nothing to leave behind."""
    cut: list = []
    monkeypatch.setattr(after_merge_pass.agent_tabs, "is_elevated", lambda: True)
    monkeypatch.setattr(after_merge_pass.fix_trees, "cut_fresh_tree", lambda *a: cut.append(a))
    task = am.parse("carameli", f"{am.QUEUE_DIR}/x.toml", "a" * 12, 'agent = "do it"')
    board = after_merge_pass.Board("carameli", world.checkout, "main")
    code, said, where, branch = after_merge_pass.launch_session(task, board, "go")
    assert code != 0 and cut == []
    assert after_merge_pass.agent_tabs.ELEVATED in said
    assert (where, branch) == ("", "")


def test_a_refused_launch_takes_its_tree_and_branch_away(world, monkeypatch):
    """No session reads a refused tree back, and the next cycle cuts a fresh one."""
    monkeypatch.setattr(after_merge_pass.agent_tabs, "is_elevated", lambda: False)
    monkeypatch.setattr(after_merge_pass.fix_trees, "provision_tree", lambda path: [])
    monkeypatch.setattr(
        after_merge_pass.fix_send.fix_prs, "open_session", lambda *a: 1, raising=True
    )
    task = am.parse("carameli", f"{am.QUEUE_DIR}/x.toml", "a" * 12, 'agent = "do it"')
    board = after_merge_pass.Board("carameli", world.checkout, "main")
    code, _, where, branch = after_merge_pass.launch_session(task, board, "go")
    assert code != 0 and (where, branch) == ("", "")
    assert len(out(world.checkout, "worktree", "list").splitlines()) == 1, "the tree is gone"
    assert "after-merge" not in out(world.checkout, "branch", "--list"), "and its branch"


def test_stopping_a_trees_idle_session_is_the_fix_passs_own_stop(monkeypatch, tmp_path):
    """One rule for whose session may be stopped: `bg_sessions` stops only an idle
    background one, never an interactive or a working session."""
    asked = []
    monkeypatch.setattr(
        after_merge_pass.bg_sessions,
        "stop_finished",
        lambda trees, runner: asked.append((list(trees), runner)) or ["id-1 in t"],
    )
    assert after_merge_pass.stop_idle_in(tmp_path) == ["id-1 in t"]
    assert asked == [([str(tmp_path)], after_merge_pass.ship_intent.run_quiet)]


def test_a_tree_with_no_stamp_has_no_session_left_to_wait_for(tmp_path, monkeypatch):
    monkeypatch.setattr(
        after_merge_pass.fix_loop, "session_listing", lambda: pytest.fail("nothing to ask about")
    )
    state = after_merge_pass.session_state(tmp_path, time.time())
    assert state == after_merge_pass.fix_reports.NO_OUTCOME


def test_a_queue_session_that_looks_over_is_checked_against_the_live_ones(tmp_path, monkeypatch):
    """807cd4ac: a quiet session waiting on its own background task reads as ended until
    the listing shows its process, and the queue would offer its task a second time."""
    reports = after_merge_pass.fix_reports
    seen = []

    def judged(tree, now, booted=None, live=frozenset()):
        seen.append(live)
        return (reports.WORKING if "s" in live else reports.NO_OUTCOME), "s.jsonl"

    monkeypatch.setattr(reports, "session_state", judged)
    row = {"kind": "background", "pid": 7, "sessionId": "s"}
    monkeypatch.setattr(after_merge_pass.fix_loop, "session_listing", lambda: [row])
    assert after_merge_pass.session_state(tmp_path, time.time()) == reports.WORKING
    assert seen == [frozenset(), frozenset({"s"})]


def test_a_cycle_waits_its_turn_once_and_counts_each_session_against_memory(world):
    journal = after_merge_pass.fix_findings.Journal(world.devkit)
    cycle = after_merge_pass.Cycle(world.seams(), journal, free_mb=8192)
    cycle.turn()
    cycle.turn()
    assert world.slept == [jc.delay_seconds(8192)]
    cycle.spent_session()
    assert cycle.free_mb == 8192 - after_merge_pass.host_memory.SESSION_MB
    assert cycle.machine("carameli").checkouts == {"carameli"}


def test_output_too_long_keeps_both_ends():
    text = "a" * 5000 + "z" * 5000
    kept = after_merge_pass.clipped(text, 1000)
    assert kept.startswith("aaa") and kept.endswith("zzz") and len(kept) < 1100
    assert after_merge_pass.clipped("short", 1000) == "short"


def test_docker_works_asks_the_daemon_and_a_missing_binary_is_no():
    assert after_merge_pass.docker_works(
        lambda argv, timeout: subprocess.CompletedProcess(argv, 0, "27.0\n", "")
    )
    assert not after_merge_pass.docker_works(
        lambda argv, timeout: subprocess.CompletedProcess(argv, 1, "", "no daemon")
    )

    def missing(argv, timeout):
        raise FileNotFoundError("docker")

    assert not after_merge_pass.docker_works(missing)


def test_the_parser_has_the_three_verbs():
    parser = after_merge_pass.build_parser()
    for verb in ("run", "status", "tidy"):
        assert parser.parse_args([verb, "carameli"]).projects == ["carameli"]


def test_main_refuses_a_missing_projects_root(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        after_merge_pass.project_registry, "projects_root", lambda root: tmp_path / "nope"
    )
    assert after_merge_pass.main(["run"]) == 2
    assert "no projects root" in capsys.readouterr().err


def test_main_runs_over_the_projects_root_with_no_workspace_file(monkeypatch, tmp_path):
    """The registry names the projects, so the workspace file is not needed: the pass
    is handed the directory the checkouts sit in."""
    monkeypatch.setattr(after_merge_pass.project_registry, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(after_merge_pass.git_trust, "adopt", lambda root, write: None)
    seen = []
    monkeypatch.setattr(
        after_merge_pass, "status", lambda root, only, seams: seen.append((root, only)) or 0
    )
    assert after_merge_pass.main(["status", "carameli"]) == 0
    assert seen == [(tmp_path, ["carameli"])]
