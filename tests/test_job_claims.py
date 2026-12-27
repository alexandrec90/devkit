"""`scripts/job_claims.py`: exactly one PC takes a job, with GitHub as the only arbiter.

The claims' whole subject is what git does at a push, so every test of one drives real
git against a bare repository standing in for GitHub, rather than a fake that would only
repeat what this file believes about it.
"""

from __future__ import annotations

import datetime as _dt
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import fix_ledger
import host_memory
import job_claims as jc
import sweep

NOW = 1_800_000_000.0
HOUR = 3600.0


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def clone(root: Path, name: str, remote: Path) -> sweep.Git:
    """A machine's checkout: all a claim needs of one is a repo with `origin` set."""
    path = root / name
    path.mkdir()
    run_git(path, "init", "-q")
    run_git(path, "remote", "add", "origin", remote.as_posix())
    return sweep.git_for(path)


@pytest.fixture
def pcs(tmp_path):
    """Two machines and the remote they share."""
    remote = tmp_path / "remote.git"
    run_git(tmp_path, "init", "-q", "--bare", str(remote))
    return clone(tmp_path, "pc-a", remote), clone(tmp_path, "pc-b", remote), remote


def on_remote(remote: Path, ref: str) -> str:
    return run_git(remote, "rev-parse", "--verify", "--quiet", ref).stdout.strip()


# --- exactly one wins ---------------------------------------------------------------------


def test_pushing_the_same_sha_twice_succeeds_twice_which_is_why_a_claim_differs_per_machine(pcs):
    """The reasoning, held to git. Two PCs making an identical commit would each be told
    "up to date" by the second push, with the lease never consulted, and both would
    believe they had won."""
    a, _, remote = pcs
    ref = jc.claim_ref("same")
    commit = jc.make_commit(a, "claim", NOW, nonce="fixed")
    for _attempt in range(2):
        done = a("push", "--no-verify", f"--force-with-lease={ref}:", "origin", f"{commit}:{ref}")
        assert done.returncode == 0, "and so the lease would decide nothing"
    assert on_remote(remote, ref) == commit


def test_two_machines_in_one_second_make_two_commits(pcs):
    """Host and clock can both match: a renamed clone, a test, two identical boxes."""
    a, b, _ = pcs
    assert jc.make_commit(a, "claim x", NOW) != jc.make_commit(b, "claim x", NOW)
    assert jc.make_commit(a, "claim x", NOW, "n") == jc.make_commit(b, "claim x", NOW, "n"), (
        "the nonce is the difference: without it these two are the identical commit"
    )


def test_the_first_push_wins_and_the_second_is_told_who_holds_it(pcs):
    a, b, remote = pcs
    assert jc.claim(a, "job", jc.RUN, "pc-a", NOW).won
    second = jc.claim(b, "job", jc.RUN, "pc-b", NOW + 1)
    assert second.outcome == jc.LOST and second.holder == "pc-a"
    assert on_remote(remote, jc.claim_ref("job"))


def test_two_machines_racing_never_both_win(pcs):
    a, b, _ = pcs
    for number in range(6):
        with ThreadPoolExecutor(2) as pool:
            jobs = [
                pool.submit(jc.claim, git, f"race-{number}", jc.RUN, host, NOW)
                for git, host in ((a, "pc-a"), (b, "pc-b"))
            ]
            attempts = [job.result() for job in jobs]
        won = [attempt for attempt in attempts if attempt.won]
        assert len(won) == 1, attempts
        assert all(a.outcome in (jc.WON, jc.LOST, jc.FAILED) for a in attempts)
        assert sweep._until is None, "two racing pushes leave no deadline behind them"


def test_a_claim_carries_no_files_and_names_its_holder(pcs):
    a, _, remote = pcs
    jc.claim(a, "job", jc.AGENT, "pc-a", NOW)
    ref = jc.claim_ref("job")
    assert run_git(remote, "rev-parse", f"{ref}^{{tree}}").stdout.strip() == jc.EMPTY_TREE
    assert jc.holder(a, ref).host == "pc-a"
    assert jc.holder(a, ref).at == NOW


# --- a failed push is not a win -------------------------------------------------------------


def test_a_network_failure_is_neither_won_nor_lost(tmp_path):
    """It must not be read as a win: a `run` task would then run on a PC that does not hold
    the claim, while the PC that does runs it too."""
    git = clone(tmp_path, "pc-a", tmp_path / "nowhere.git")
    attempt = jc.claim(git, "job", jc.RUN, "pc-a", NOW)
    assert attempt.outcome == jc.FAILED and not attempt.won
    assert attempt.said


def test_a_refused_ref_that_then_cannot_be_read_is_failed_not_won(pcs):
    """Refused, then unreadable: it was released in between, or the network went."""
    a, _, _ = pcs

    def git(*args, env=None):
        if args[0] == "fetch":
            return subprocess.CompletedProcess(args, 1, "", "no network")
        if args[0] == "push":
            return subprocess.CompletedProcess(args, 1, "", " ! [rejected] x (stale info)")
        return a(*args, env=env)

    attempt = jc.claim(git, "job", jc.RUN, "pc-a", NOW)
    assert attempt.outcome == jc.FAILED


def test_a_commit_that_could_not_be_made_is_failed():
    def git(*args, env=None):
        return subprocess.CompletedProcess(args, 128, "", "no")

    assert jc.claim(git, "job", jc.RUN, "pc-a", NOW).outcome == jc.FAILED
    assert not jc.mark_done(git, jc.done_ref("job"), "done", NOW)


# --- the pre-push hooks ---------------------------------------------------------------------


def test_a_claim_passes_a_failing_pre_push_hook_that_would_stop_a_branch(pcs, tmp_path):
    """A root commit reads to `pre-commit`'s pre-push stage as publishing everything, so a
    machine whose hook is that stage would spend minutes of gate on an empty tree, and a
    failure there would be read as a lost claim. The control is what makes it a test."""
    a, _, _remote = pcs
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    # Git on Linux ignores a hook without its executable bit, and the control then passes.
    (hooks / "pre-push").chmod(0o755)
    a("config", "core.hooksPath", hooks.as_posix())
    commit = jc.make_commit(a, "x", NOW)
    assert a("push", "origin", f"{commit}:refs/heads/branch").returncode != 0, "the control"
    assert jc.claim(a, "job", jc.RUN, "pc-a", NOW).won


def test_the_hook_bypass_cannot_reach_a_branch_or_a_tag(pcs):
    a, _, _ = pcs
    for ref in ("refs/heads/main", "refs/tags/v1.0.0"):
        with pytest.raises(ValueError):
            jc._push(a, "abc", ref, "")
    with pytest.raises(ValueError):
        jc.prune(a, ["refs/heads/main"])


# --- a claim outlives its holder only for a TTL -----------------------------------------------


def test_only_a_win_is_a_win():
    assert jc.Attempt(jc.WON).won
    assert not jc.Attempt(jc.LOST, holder="pc-b").won
    assert not jc.Attempt(jc.FAILED, said="no network").won


def test_a_claim_expires_at_its_own_kinds_ttl_and_no_sooner():
    held = jc.Ref(jc.claim_ref("job"), "1", NOW, "claim fix by pc-a")
    ttl = jc.ttl_of(jc.FIX).total_seconds()
    assert not jc.expired(held, jc.FIX, NOW + ttl - 1)
    assert jc.expired(held, jc.FIX, NOW + ttl)


def test_a_claim_within_its_ttl_stands(pcs):
    a, b, _ = pcs
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    just_inside = NOW + jc.ttl_of(jc.RUN).total_seconds() - 1
    assert jc.claim(b, "job", jc.RUN, "pc-b", just_inside).outcome == jc.LOST


def test_a_stale_claim_is_broken_by_exactly_one_machine(pcs, tmp_path):
    a, b, remote = pcs
    c = clone(tmp_path, "pc-c", remote)
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    late = NOW + jc.ttl_of(jc.RUN).total_seconds() + 1
    first = jc.claim(b, "job", jc.RUN, "pc-b", late)
    assert first.won and first.broke == "pc-a"
    second = jc.claim(c, "job", jc.RUN, "pc-c", late)
    assert second.outcome == jc.LOST and second.holder == "pc-b"


def test_a_breaker_whose_lease_went_stale_loses_rather_than_overwrites(pcs):
    """Two machines read one expired claim and both push: only the first lease is true."""
    a, b, remote = pcs
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    ref = jc.claim_ref("job")
    stale = jc.holder(a, ref)
    assert jc._push(a, jc.make_commit(a, "claim by pc-a", NOW + 5), ref, stale.sha)[0] == jc.WON
    late = jc.make_commit(b, "claim by pc-b", NOW + 6)
    assert jc._push(b, late, ref, stale.sha)[0] == jc.LOST
    assert on_remote(remote, ref) != late


def test_a_holder_asking_again_keeps_its_claim_with_a_fresh_stamp(pcs):
    a, _, _ = pcs
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    again = jc.claim(a, "job", jc.RUN, "pc-a", NOW + 100)
    assert again.won and not again.broke
    assert jc.holder(a, jc.claim_ref("job")).at == NOW + 100


def test_each_kind_of_job_has_a_ttl_and_a_fixers_is_when_the_ledger_looks_again():
    kinds = (jc.RUN, jc.AGENT, jc.ELEVATED, jc.TIDY, jc.FIX, jc.HARNESS, jc.RELEASE, jc.ADOPT)
    for kind in kinds:
        assert jc.ttl_of(kind) == jc.TTL[kind]
    assert jc.ttl_of("unknown") == jc.DEFAULT_TTL
    assert jc.TTL[jc.FIX] == fix_ledger.RESEND_AFTER


# --- release, done, prune -----------------------------------------------------------------------


def test_only_the_holder_can_release(pcs):
    a, b, remote = pcs
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    assert not jc.release(b, "job", "pc-b")
    assert on_remote(remote, jc.claim_ref("job"))
    assert jc.release(a, "job", "pc-a")
    assert not on_remote(remote, jc.claim_ref("job"))
    assert jc.claim(b, "job", jc.RUN, "pc-b", NOW).won


def test_release_of_a_claim_that_was_never_made_says_so(pcs):
    assert not jc.release(pcs[0], "nothing", "pc-a")


def test_done_is_recorded_once_and_a_second_recording_is_still_done(pcs):
    a, b, remote = pcs
    ref = jc.done_ref("abc")
    assert jc.mark_done(a, ref, "done p/x by pc-a: passed", NOW)
    assert jc.mark_done(b, ref, "done p/x by pc-b: passed", NOW + 1)
    assert run_git(remote, "log", "-1", "--format=%s", ref).stdout.strip().endswith("pc-a: passed")


def test_a_done_push_the_server_rejected_is_not_done(pcs):
    """A `[remote rejected]` reads like a lost race, and the ref is not there: said to be
    done, the claim would go back and another PC would run the job again."""
    a, _, remote = pcs
    hook = remote / "hooks" / "update"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho fatal >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)  # git on Linux ignores a hook without its executable bit
    run_git(remote, "config", "core.hooksPath", "hooks")
    assert not jc.mark_done(a, jc.done_ref("abc"), "done p/x by pc-a: passed", NOW)
    assert not on_remote(remote, jc.done_ref("abc"))


def test_a_ref_is_asked_of_the_server_not_the_last_fetch(pcs):
    a, b, _ = pcs
    assert jc.on_server(b, jc.done_ref("abc")) == ""
    jc.mark_done(a, jc.done_ref("abc"), "done p/x by pc-a: passed", NOW)
    assert jc.on_server(b, jc.done_ref("abc"))


def test_a_server_that_cannot_be_asked_is_neither_yes_nor_no(tmp_path):
    git = clone(tmp_path, "pc-a", tmp_path / "nowhere.git")
    assert jc.on_server(git, jc.done_ref("abc")) is None


def test_a_stamp_moves_a_ref_only_from_what_it_was_read_as(pcs):
    a, _, _ = pcs
    ref = jc.handed_ref("abc")
    assert jc.stamp(a, ref, "handed p/x by pc-a: attempt 1", "", NOW)
    first = jc.on_server(a, ref)
    assert jc.stamp(a, ref, "offered p/x by pc-a: attempt 1", first, NOW + 1)
    assert not jc.stamp(a, ref, "handed p/x by pc-b: attempt 2", first, NOW + 2), "stale"


def test_a_heartbeat_is_said_at_most_daily_and_reports_when_it_was_last_seen(pcs):
    a, _, remote = pcs
    ref = jc.host_ref("pc-a")
    assert jc.heartbeat(a, [], "pc-a", NOW) is None, "a host never seen has no last time"
    first = on_remote(remote, ref)
    assert first
    fresh = [jc.Ref(ref, first, NOW, "host pc-a seen")]
    assert jc.heartbeat(a, fresh, "pc-a", NOW + 3600) is None
    assert on_remote(remote, ref) == first
    assert jc.heartbeat(a, fresh, "pc-a", NOW + 2 * 86_400) == NOW
    assert on_remote(remote, ref) != first


def test_a_host_silent_for_thirty_days_stops_counting():
    refs = [
        jc.Ref(jc.host_ref("near"), "1", NOW - 86_400),
        jc.Ref(jc.host_ref("far"), "2", NOW - jc.HOST_UNSEEN_AFTER.total_seconds()),
        jc.Ref(jc.done_ref("abc"), "3", NOW),
    ]
    assert jc.live_hosts(refs, NOW) == {"near"}


def test_refs_are_keyed_by_what_follows_their_prefix():
    refs = [jc.Ref(jc.handed_ref("abc/pc-a"), "1", NOW), jc.Ref(jc.done_ref("x"), "2", NOW)]
    assert set(jc.keys_under(refs, jc.HANDED)) == {"abc/pc-a"}


def test_done_per_host_is_its_own_ref():
    assert jc.done_ref("abc") == "refs/devkit/done/abc"
    assert jc.done_ref("abc", "pc-a") == "refs/devkit/done/abc/pc-a"


def test_what_the_last_fetch_brought_reads_back(pcs):
    a, b, _ = pcs
    jc.mark_done(a, jc.done_ref("abc"), "done p/x by pc-a: passed", NOW)
    jc.mark_done(a, jc.done_ref("def", "pc-a"), "done p/y by pc-a: passed", NOW)
    jc.claim(a, "job", jc.RUN, "pc-a", NOW)
    assert b("fetch", "--quiet", "origin", f"+{jc.REFS}*:{jc.REFS}*").returncode == 0
    refs = jc.read_refs(b)
    assert jc.done_ids(refs) == {"abc", "def/pc-a"}
    held = [ref for ref in refs if ref.name == jc.claim_ref("job")]
    assert held[0].host == "pc-a" and held[0].at == NOW


def test_a_line_of_the_wrong_shape_is_skipped():
    good = "refs/devkit/claim/a\0abc\x00123\0claim run by pc at now"
    assert [ref.name for ref in jc.parse_refs(f"junk\n{good}\nx\0y\0z\0w\n")] == [
        "refs/devkit/claim/a"
    ]


def test_old_claims_are_pruned_and_nothing_else(pcs):
    a, _, remote = pcs
    old, fresh = jc.claim_ref("old"), jc.claim_ref("new")
    refs = [
        jc.Ref(old, "1", NOW - jc.PRUNE_AFTER.total_seconds() - 1),
        jc.Ref(fresh, "2", NOW - 10),
        jc.Ref(jc.done_ref("x"), "3", NOW - 10 * jc.PRUNE_AFTER.total_seconds()),
    ]
    assert jc.prunable(refs, NOW) == [old]
    assert jc.prune(a, [])
    jc.claim(a, "old", jc.RUN, "pc-a", NOW)
    assert jc.prune(a, [old])
    assert not on_remote(remote, old)


# --- who may claim, and how soon ---------------------------------------------------------------


FLOOR = host_memory.SESSION_MB + host_memory.FLOOR_MB


def test_a_machine_under_the_hold_does_not_claim_at_all():
    machine = jc.Machine("pc", free_mb=FLOOR - 1)
    assert jc.refusal(jc.Needs(), machine).startswith("held for memory")
    assert jc.refusal(jc.Needs(memory=False), machine) == ""
    assert jc.refusal(jc.Needs(), jc.Machine("pc", free_mb=FLOOR)) == ""


def test_a_probe_that_failed_holds_nothing_back():
    """The stance `host_memory` documents: a broken probe must not stop every job."""
    assert jc.refusal(jc.Needs(), jc.Machine("pc", free_mb=None)) == ""


@pytest.mark.parametrize(
    ("needs", "machine", "word"),
    [
        (jc.Needs(docker=True), jc.Machine("pc"), "docker"),
        (jc.Needs(checkout="carameli"), jc.Machine("pc"), "carameli"),
        (jc.Needs(idle_seconds=600.0), jc.Machine("pc", idle_seconds=5.0), "idle"),
    ],
)
def test_a_machine_without_a_capability_does_not_claim(needs, machine, word):
    assert word in jc.refusal(needs, machine)


def test_a_machine_with_each_capability_may_claim():
    machine = jc.Machine("pc", docker=True, checkouts=frozenset({"carameli"}), idle_seconds=900.0)
    needs = jc.Needs(docker=True, checkout="carameli", idle_seconds=600.0)
    assert jc.refusal(needs, machine) == ""


def test_more_free_memory_waits_less():
    """Which is the whole of how work drifts to the emptiest machine."""
    delays = [jc.delay_seconds(mb) for mb in (FLOOR, 6000, 9000, 12000, jc.PROMPT_MB)]
    assert delays == sorted(delays, reverse=True)
    assert delays[0] == jc.MAX_DELAY_SECONDS and delays[-1] == 0.0
    assert jc.delay_seconds(jc.PROMPT_MB * 2) == 0.0


def test_a_failed_probe_waits_half_and_the_hold_waits_longest():
    assert jc.delay_seconds(None) == jc.MAX_DELAY_SECONDS / 2
    assert jc.delay_seconds(10) == jc.MAX_DELAY_SECONDS


def test_the_longest_wait_is_well_inside_the_shortest_cycle():
    assert jc.MAX_DELAY_SECONDS < _dt.timedelta(minutes=5).total_seconds() / 2


def test_the_wait_sleeps_once_up_to_its_limit():
    slept: list[float] = []
    assert jc.wait_turn(None, slept.append) == jc.MAX_DELAY_SECONDS / 2
    assert jc.wait_turn(None, slept.append, limit=3.0) == 3.0
    assert jc.wait_turn(None, slept.append, limit=-1.0) == 0.0
    assert jc.wait_turn(jc.PROMPT_MB, slept.append) == 0.0
    assert slept == [jc.MAX_DELAY_SECONDS / 2, 3.0]


# --- a finished job's claim -------------------------------------------------------------------


def test_a_finished_claim_is_never_broken_at_its_ttl_but_its_holder_may_take_it_again(pcs):
    """The medium tier and the local e2e record a run only where it ran, so the other PC
    reads the commit as unjudged: without the mark it broke the claim at the TTL and ran
    the same commit a second time."""
    a, b, _ = pcs
    assert jc.claim(a, "tier-x-1", jc.TIER, "pc-a", NOW).won
    assert jc.finish(a, "tier-x-1", jc.TIER, "pc-a", NOW + 60)
    held = jc.holder(b, jc.claim_ref("tier-x-1"))
    assert held is not None and jc.finished(held) and held.host == "pc-a"
    late = NOW + jc.ttl_of(jc.TIER).total_seconds() * 4
    lost = jc.claim(b, "tier-x-1", jc.TIER, "pc-b", late)
    assert lost.outcome == jc.LOST and lost.holder == "pc-a"
    assert jc.claim(a, "tier-x-1", jc.TIER, "pc-a", late).won, "a red's retest on its own PC"


def test_only_the_holder_can_finish_a_claim(pcs):
    a, b, _ = pcs
    assert not jc.finish(a, "never", jc.TIER, "pc-a", NOW), "nothing to finish"
    jc.claim(a, "tier-x-2", jc.TIER, "pc-a", NOW)
    assert not jc.finish(b, "tier-x-2", jc.TIER, "pc-b", NOW)
    assert not jc.finished(jc.holder(a, jc.claim_ref("tier-x-2")))


def test_an_unfinished_claim_still_expires():
    held = jc.Ref(jc.claim_ref("job"), "1", NOW, "claim tier by pc-a at x")
    assert not jc.finished(held)
    assert jc.finished(jc.Ref(jc.claim_ref("job"), "1", NOW, "finished tier by pc-a at x"))


def test_an_e2e_claim_outlasts_a_run_at_the_default_timeout():
    run = _dt.timedelta(minutes=60)  # `e2e-pass.DEFAULT_TIMEOUT_MINUTES`
    assert jc.ttl_of(jc.E2E) > run


# --- the disk floor -----------------------------------------------------------------------------


def test_a_heavy_job_waits_below_the_disk_floor_and_a_failed_probe_holds_nothing():
    assert jc.disk_refusal(jc.DISK_FLOOR_MB - 1).startswith(jc.HELD_FOR_DISK)
    assert jc.disk_refusal(jc.DISK_FLOOR_MB) == ""
    assert jc.disk_refusal(None) == ""
    short = jc.Machine("pc", free_disk_mb=jc.DISK_FLOOR_MB - 1)
    assert jc.refusal(jc.Needs(), short).startswith(jc.HELD_FOR_DISK)
    assert jc.refusal(jc.Needs(memory=False), short) == "", "a cheap job asks for no disk"


def test_the_disk_floor_leaves_a_thirty_gigabyte_laptop_room_to_work():
    assert 4 * 1024 <= jc.DISK_FLOOR_MB <= 30 * 1024 / 2


def test_free_disk_is_read_off_the_drive_and_an_unreadable_one_is_none(tmp_path):
    free = jc.free_disk_mb(tmp_path)
    assert isinstance(free, int) and free >= 0
    assert jc.free_disk_mb(tmp_path / "missing" / "deeper") is None
    assert jc.disk_here() is not None


# --- the role -----------------------------------------------------------------------------------


LAPTOP = {"laptop": NOW - 180}


def test_only_a_workstation_waits_and_only_until_the_window_closes():
    window = jc.WORKER_FIRST.total_seconds()
    assert jc.worker_first("workstation", NOW, NOW, LAPTOP).startswith(jc.HELD_FOR_WORKER)
    assert jc.worker_first("workstation", NOW, NOW + window - 1, LAPTOP)
    assert jc.worker_first("workstation", NOW, NOW + window, LAPTOP) == ""
    for role in ("worker", ""):
        assert jc.worker_first(role, NOW, NOW, LAPTOP) == "", role


def test_a_workstation_waits_for_no_worker_it_cannot_see_alive():
    """The regression: the only worker offline for two weeks, and every heavy job on the
    workstation held half an hour for it all the same."""
    assert jc.worker_first("workstation", NOW, NOW, {}) == "", "no worker alive"
    assert jc.worker_first("workstation", NOW, NOW, None) == "", "no heartbeat readable"


def test_the_hold_names_the_worker_it_waits_for_and_how_fresh_its_beat_is():
    held = jc.worker_first("workstation", NOW, NOW, LAPTOP)
    assert "laptop" in held and "seen 3 min ago" in held and "30 min" in held


def test_why_a_workstation_did_not_wait_is_said_for_each_cause():
    assert "could not be read" in jc.no_worker_note(None)
    assert "15 min" in jc.no_worker_note({})
    assert jc.no_worker_note(LAPTOP) == ""
    assert not jc.no_worker_note(None).startswith(jc.HELD_FOR_WORKER), "not a tracked hold"


def test_a_live_worker_is_one_whose_beat_is_fresh_and_is_not_this_machine():
    alive = jc.WORKER_ALIVE.total_seconds()
    refs = [
        jc.Ref(jc.worker_ref("laptop"), "1", NOW - 60),
        jc.Ref(jc.worker_ref("old"), "2", NOW - alive),
        jc.Ref(jc.worker_ref("desk"), "3", NOW),
        jc.Ref(jc.host_ref("other"), "4", NOW),
    ]
    assert jc.live_workers(refs, NOW, "desk") == {"laptop": NOW - 60}
    assert jc.live_workers([], NOW, "desk") == {}


def test_a_fix_pass_send_counts_only_a_worker_whose_beat_says_it_dispatches():
    """alex-pc beat with its fix pass off, and the workstation held every fixer for it."""
    refs = [
        jc.Ref(jc.worker_ref("laptop"), "1", NOW - 60, jc.beat_subject("laptop", True)),
        jc.Ref(jc.worker_ref("idle"), "2", NOW - 60, jc.beat_subject("idle")),
    ]
    assert jc.live_workers(refs, NOW, "desk", dispatching=True) == {"laptop": NOW - 60}
    assert set(jc.live_workers(refs, NOW, "desk")) == {"laptop", "idle"}, "queue jobs wait"
    assert jc.DISPATCHES not in jc.beat_subject("idle")


def test_a_job_waits_only_for_a_worker_that_has_its_project():
    """245b4c8e: sprite-bench's red main waited for two workers that never cloned it."""

    def beat(host, *said):
        return jc.Ref(jc.worker_ref(host), "1", NOW - 60, jc.beat_subject(host, True, *said))

    refs = [beat("laptop", ["devkit", "tvshell"]), beat("bare", []), beat("older")]
    assert set(jc.live_workers(refs, NOW, "desk", project="tvshell")) == {"laptop", "older"}
    assert set(jc.live_workers(refs, NOW, "desk", project="tv")) == {"older"}, "whole names"
    assert set(jc.live_workers(refs, NOW, "desk")) == {"laptop", "bare", "older"}
    assert jc.takes(refs[2], "tv") and not jc.takes(refs[1], "tv")
    assert set(jc.live_workers(refs, NOW, "desk", dispatching=True, project="devkit")) == {
        "laptop",
        "older",
    }


def test_a_worker_whose_checkouts_changed_restamps_its_beat_at_once(pcs):
    a, _, remote = pcs
    ref = jc.worker_ref("pc-a")
    assert jc.worker_beat(a, [], "pc-a", NOW, projects=["b", "a"])
    fresh = [jc.Ref(ref, on_remote(remote, ref), NOW, jc.beat_subject("pc-a", projects="ab"))]
    assert not jc.worker_beat(a, fresh, "pc-a", NOW + 1, projects=["a", "b"])
    assert jc.worker_beat(a, fresh, "pc-a", NOW + 1, projects=["a"])


def test_a_hold_asks_for_the_jobs_own_project_and_says_when_no_worker_takes_it(
    tmp_path, monkeypatch
):
    asked: list[dict] = []
    monkeypatch.setattr(jc, "workers_alive", lambda *_a, **k: asked.append(k) or {})
    sightings = jc.Sightings(tmp_path, "fix", "desk", dispatching=True)
    assert sightings.hold("workstation", "job", NOW, project="sprite-bench") == ""
    assert asked == [{"dispatching": True, "project": "sprite-bench"}]
    assert "none that takes sprite-bench has beaten" in sightings.notes["job"]


def test_a_collectors_claim_is_never_pruned():
    """Its age is what says that no PC runs the collector."""
    old = NOW - jc.PRUNE_AFTER.total_seconds()
    refs = [jc.Ref(jc.claim_ref(name), "1", old) for name in ("collector-ibkr", "fix-1")]
    assert jc.prunable(refs, NOW) == [jc.claim_ref("fix-1")]


def test_a_worker_whose_fix_pass_switched_restamps_its_beat_at_once(pcs):
    a, _, remote = pcs
    ref = jc.worker_ref("pc-a")
    assert jc.worker_beat(a, [], "pc-a", NOW, dispatches=True)
    first = on_remote(remote, ref)
    fresh = [jc.Ref(ref, first, NOW, jc.beat_subject("pc-a", True))]
    assert not jc.worker_beat(a, fresh, "pc-a", NOW + 1, dispatches=True)
    assert jc.worker_beat(a, fresh, "pc-a", NOW + 1, dispatches=False), "switched off"
    assert on_remote(remote, ref) != first


def test_sightings_for_a_fix_pass_ask_only_for_dispatching_workers(tmp_path, monkeypatch):
    asked: list[tuple] = []
    monkeypatch.setattr(jc, "workers_alive", lambda *a, **k: asked.append((a, k)) or {})
    jc.Sightings(tmp_path, "fix", "desk", dispatching=True).hold("workstation", "job", NOW)
    assert asked and asked[0][1] == {"dispatching": True}


def test_a_fleet_record_lives_under_its_own_prefix_beside_the_claims():
    assert jc.fleet_ref("pc-a") == f"{jc.FLEET}pc-a"
    assert jc.FLEET.startswith("refs/devkit/") and jc.fleet_ref("pc-a") != jc.worker_ref("pc-a")


def test_a_worker_beat_is_pushed_at_most_every_few_minutes(pcs):
    a, _, remote = pcs
    ref = jc.worker_ref("pc-a")
    assert jc.worker_beat(a, [], "pc-a", NOW)
    first = on_remote(remote, ref)
    assert first
    fresh = [jc.Ref(ref, first, NOW, "worker pc-a alive")]
    soon = NOW + jc.WORKER_BEAT_EVERY.total_seconds() - 1
    assert not jc.worker_beat(a, fresh, "pc-a", soon)
    assert on_remote(remote, ref) == first
    assert jc.worker_beat(a, fresh, "pc-a", NOW + jc.WORKER_BEAT_EVERY.total_seconds())
    assert on_remote(remote, ref) != first


def test_the_beat_cadence_fits_the_after_merge_fires_it_rides_on():
    """Every 5-minute fire beats, and a worker that missed two still counts."""
    fire = _dt.timedelta(minutes=5)
    assert jc.WORKER_BEAT_EVERY < fire
    assert jc.WORKER_ALIVE >= 3 * fire
    assert jc.WORKER_ALIVE < jc.WORKER_FIRST


def test_another_machine_reads_the_beat_off_origin_and_none_from_nowhere(pcs, tmp_path):
    a, b, _ = pcs
    jc.mark_done(a, jc.done_ref("abc"), "done p/x by pc-a: passed", NOW)
    assert jc.read_worker_refs(b) == [], "read, and nobody beating"
    jc.worker_beat(a, [], "pc-a", NOW)
    seen = jc.read_worker_refs(b)
    assert seen is not None and [ref.name for ref in seen] == [jc.worker_ref("pc-a")]
    assert seen[0].at == NOW
    lost = clone(tmp_path, "pc-c", tmp_path / "nowhere.git")
    assert jc.read_worker_refs(lost) is None


def test_the_heartbeat_read_is_one_fetch_per_process_minute(tmp_path, monkeypatch):
    reads: list[object] = []

    def read(git):
        reads.append(git)
        return [jc.Ref(jc.worker_ref("laptop"), "1", NOW - 60)]

    monkeypatch.setattr(jc, "read_worker_refs", read)
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    assert jc.workers_alive(tmp_path, NOW, "desk") == {"laptop": NOW - 60}
    assert jc.workers_alive(tmp_path, NOW, "laptop") == {}, "itself is never waited for"
    assert len(reads) == 1
    monkeypatch.setattr(jc, "read_worker_refs", lambda _git: None)
    assert jc.workers_alive(tmp_path / "other", NOW, "desk") is None


def test_a_workstation_seen_yesterday_is_alive_though_it_never_beats_as_a_worker(
    tmp_path, monkeypatch
):
    """2026-12-18: desktop-ml5f3pj, a workstation on all day, read as gone on the worker
    beat alone, and the laptop took over tvshell's tier."""
    day = 24 * 3600.0
    machines = [
        jc.Ref(jc.host_ref("desk"), "1", NOW - day),
        jc.Ref(jc.host_ref("gone"), "2", NOW - 4 * day),
        jc.Ref(jc.host_ref("me"), "3", NOW),
    ]
    monkeypatch.setattr(jc, "workers_alive", lambda *_a: {"laptop": NOW})
    monkeypatch.setattr(jc, "read_host_refs", lambda _git: machines)
    assert jc.hosts_alive(tmp_path, NOW, "me") == {"desk", "laptop"}
    assert jc.OWNER_SILENT_AFTER > jc.HEARTBEAT_EVERY, "a machine beats only once a day"

    monkeypatch.setattr(jc, "read_host_refs", lambda _git: None)
    assert jc.hosts_alive(tmp_path, NOW, "me") is None, "unread keeps the assignment"
    monkeypatch.setattr(jc, "read_host_refs", lambda _git: machines)
    monkeypatch.setattr(jc, "workers_alive", lambda *_a: None)
    assert jc.hosts_alive(tmp_path, NOW, "me") is None


def test_another_machine_reads_the_daily_heartbeat_off_origin_and_none_from_nowhere(pcs, tmp_path):
    a, b, _ = pcs
    jc.heartbeat(a, [], "pc-a", NOW)
    seen = jc.read_host_refs(b)
    assert seen is not None and [ref.name for ref in seen] == [jc.host_ref("pc-a")]
    lost = clone(tmp_path, "pc-c", tmp_path / "nowhere.git")
    assert jc.read_host_refs(lost) is None


def test_the_window_closes_before_any_heavy_claim_can_expire():
    """A worker that ran a job and has not marked it still holds the claim when the
    workstation's window closes, so the workstation loses to it rather than breaking it."""
    for kind in (jc.RUN, jc.AGENT, jc.FIX, jc.HARNESS, jc.TIER, jc.E2E):
        assert jc.WORKER_FIRST < jc.ttl_of(kind), kind
    assert jc.WORKER_FIRST < jc.FORGET_SIGHTING


def test_a_sighting_keeps_its_first_moment_until_the_key_goes_quiet():
    seen, first = jc.sighted({}, "job", NOW)
    assert first == NOW and seen == {"job": [NOW, NOW]}
    seen, first = jc.sighted(seen, "job", NOW + 600)
    assert first == NOW and seen["job"] == [NOW, NOW + 600]
    quiet = NOW + 600 + jc.FORGET_SIGHTING.total_seconds() + 1
    seen, first = jc.sighted(seen, "job", quiet)
    assert first == quiet, "a key that went and came back is seen afresh"


def test_a_sighting_drops_what_went_quiet_and_what_is_malformed():
    old = NOW - jc.FORGET_SIGHTING.total_seconds() - 1
    seen = {"gone": [old, old], "odd": "x", "flag": [True, True], "live": [NOW - 5, NOW - 5]}
    kept, _ = jc.sighted(seen, "new", NOW)
    assert set(kept) == {"live", "new"}


def alive(now: float) -> dict[str, float]:
    """A `Sightings.workers` with a worker that beat just now."""
    return {"laptop": now}


def test_sightings_span_fires_and_belong_to_the_workstation_alone(tmp_path):
    sightings = jc.Sightings(tmp_path, "tier", "desk", alive)
    assert sightings.hold("workstation", "job", NOW).startswith(jc.HELD_FOR_WORKER)
    assert sightings.path.is_file()
    window = jc.WORKER_FIRST.total_seconds()
    again = jc.Sightings(tmp_path, "tier", "desk", alive)
    assert again.hold("workstation", "job", NOW + window / 2), "the next fire, still waiting"
    assert again.hold("workstation", "job", NOW + window) == ""
    other = jc.Sightings(tmp_path / "w", "tier", "laptop", alive)
    assert other.hold("worker", "job", NOW) == ""
    assert not other.path.exists(), "a worker keeps no file"


def test_an_unreadable_sightings_file_is_a_fresh_start(tmp_path):
    sightings = jc.Sightings(tmp_path, "fix", "desk", alive)
    sightings.path.parent.mkdir(parents=True)
    sightings.path.write_text("not json", encoding="utf-8")
    assert sightings.hold("workstation", "job", NOW).startswith(jc.HELD_FOR_WORKER)


@pytest.mark.parametrize(("seen", "word"), [(None, "could not be read"), ({}, "15 min")])
def test_a_workstation_with_no_worker_alive_runs_it_now_and_says_why(tmp_path, capsys, seen, word):
    sightings = jc.Sightings(tmp_path, "tier", "desk", lambda _now: seen)
    assert sightings.hold("workstation", "job", NOW) == ""
    assert word in sightings.notes["job"]
    assert f"job: {sightings.notes['job']}" in capsys.readouterr().out
    assert sightings.path.is_file(), "still seen, so a worker coming back finds the window"


def test_the_heartbeats_are_read_only_while_the_window_is_open(tmp_path):
    asked: list[float] = []

    def workers(now: float) -> dict[str, float]:
        asked.append(now)
        return {"laptop": now}

    sightings = jc.Sightings(tmp_path, "tier", "desk", workers)
    sightings.hold("worker", "job", NOW)
    assert asked == [], "a worker never asks"
    sightings.hold("workstation", "job", NOW)
    sightings.hold("workstation", "job", NOW + jc.WORKER_FIRST.total_seconds())
    assert asked == [NOW]


def test_by_default_the_heartbeats_are_read_off_the_devkit_checkout(tmp_path, monkeypatch):
    asked: list[tuple] = []
    monkeypatch.setattr(jc, "workers_alive", lambda *a: asked.append(a) or {"laptop": NOW})
    assert jc.Sightings(tmp_path, "tier", "desk").hold("workstation", "job", NOW)
    assert asked == [(tmp_path, NOW, "desk")]
