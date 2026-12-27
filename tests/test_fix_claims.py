"""`scripts/fix_claims.py`: two PCs on `devkit.fixPass: dispatch` send one fixer, not two.

Real git against bare repositories, as in `tests/test_job_claims.py`; `send_all`'s wiring
of this is asserted through the pass in `tests/test_fix_pass.py`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from support import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import fix_claims
import fix_cycle
import fix_ledger
import fix_plan
import fix_stall
import job_claims as jc

HOST_ENV = fix_claims.fix_findings.harness_events.HOST_ENV


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def machine(root: Path, remotes: Path) -> Path:
    """A workspace root holding a checkout of each project."""
    root.mkdir()
    for project in ("devkit", "carameli"):
        path = root / project
        path.mkdir()
        run_git(path, "init", "-q")
        run_git(path, "remote", "add", "origin", (remotes / f"{project}.git").as_posix())
    return root


@pytest.fixture
def pcs(tmp_path, monkeypatch):
    remotes = tmp_path / "remotes"
    remotes.mkdir()
    for project in ("devkit", "carameli"):
        run_git(remotes, "init", "-q", "--bare", f"{project}.git")
    monkeypatch.setattr(fix_claims.job_claims, "wait_turn", lambda *a, **k: 0.0)
    return machine(tmp_path / "a", remotes), machine(tmp_path / "b", remotes), remotes


@pytest.fixture(autouse=True)
def host_restored(monkeypatch):
    """`turn` names the machine through `$DEVKIT_HOST`; this puts it back."""
    monkeypatch.setenv(HOST_ENV, "pc-a")


def turn(root: Path, host: str, writes: bool = True, busy: str = "") -> fix_claims.Turn:
    os.environ[HOST_ENV] = host
    return fix_claims.Turn(root, writes, None, busy)


def red(sha: str = "abc", project: str = "carameli") -> fix_plan.Failure:
    return fix_plan.Failure(
        fix_plan.PR, project, 5, "t", "u", head="agent/x", base="main", sha=sha, signature=("s",)
    )


def session(sha: str = "abc") -> fix_plan.Decision:
    return fix_plan.Decision(fix_plan.DISPATCH, "n", (red(sha),))


def harness() -> fix_plan.Decision:
    return fix_plan.Decision(fix_plan.UPSTREAM, "n", (red(), red(project="devkit")))


def test_two_pcs_at_the_same_red_send_one_fixer(pcs):
    a, b, _ = pcs
    assert turn(a, "pc-a").held(session()) == ""
    why = turn(b, "pc-b").held(session())
    assert why.startswith(fix_claims.CLAIMED_BY) and "pc-a" in why


def test_the_same_red_at_a_new_commit_is_a_new_claim(pcs):
    """As it is a new key in the ledger: a fixer that pushed and left it red."""
    a, b, _ = pcs
    assert turn(a, "pc-a").held(session("one")) == ""
    assert turn(b, "pc-b").held(session("two")) == ""


def test_a_claim_lives_in_the_project_it_is_about(pcs):
    a, _, remotes = pcs
    turn(a, "pc-a").held(session())
    claim_id, _kind = fix_claims.claim_of(session())
    assert claim_id.startswith("fix-")
    found = run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout
    assert claim_id in found


def test_the_harness_session_is_one_claim_in_devkit_whatever_its_failures(pcs):
    a, b, remotes = pcs
    assert fix_claims.claim_of(harness()) == (fix_claims.HARNESS_CLAIM, jc.HARNESS)
    assert fix_claims.repo_of(harness()) == fix_cycle.DEVKIT
    assert turn(a, "pc-a").held(harness()) == ""
    assert turn(b, "pc-b", busy="").held(harness()).startswith(fix_claims.CLAIMED_BY)
    found = run_git(remotes / "devkit.git", "for-each-ref", jc.CLAIM).stdout
    assert jc.claim_ref(fix_claims.HARNESS_CLAIM) in found


def ledger_only() -> fix_plan.Decision:
    ledger = fix_plan.Failure(fix_plan.LEDGER, "devkit", 0, "ledger", "", signature=("l",))
    return fix_plan.Decision(fix_plan.UPSTREAM, "n", (ledger,))


def test_a_session_at_a_machines_own_ledger_is_claimed_by_that_machine_alone(pcs):
    """Each PC files to its own shard, so another PC's session cannot drain it: one PC
    restamping the shared claim held the other's ledger for nine hours (d61eb2e4)."""
    a, b, _ = pcs
    assert fix_claims.claim_of(ledger_only(), "pc-a") == (
        fix_claims.own_ledger_claim("pc-a"),
        jc.HARNESS,
    )
    assert fix_claims.claim_of(ledger_only()) == (fix_claims.HARNESS_CLAIM, jc.HARNESS)
    assert fix_claims.claim_of(harness(), "pc-a")[0] == fix_claims.HARNESS_CLAIM, "a gate is shared"
    assert turn(a, "pc-a").held(harness()) == ""
    assert turn(b, "pc-b").held(ledger_only()) == "", "pc-a's session cannot drain pc-b's"
    assert turn(b, "pc-b").held(harness()).startswith(fix_claims.CLAIMED_BY)


def ledger_groups(*claims: str) -> fix_plan.Decision:
    """A session at this machine's own ledger, carrying the cross-PC claim of each group."""
    ledger = fix_plan.Failure(
        fix_plan.LEDGER, "devkit", 0, "ledger", "", signature=("l",), claims=claims
    )
    return fix_plan.Decision(fix_plan.UPSTREAM, "n", (ledger,))


def test_two_pcs_at_one_ledger_group_send_one_fixer(pcs):
    """A group's signature leaves the host out, so one defect filed on two PCs is one
    group on both, and each PC's own-ledger claim let both send at it: d11693af was
    worked on desktop-ml5f3pj's 1219-7 and desktop-b9fc8vp's 1219-8 at once (5ca4d1d2)."""
    a, b, remotes = pcs
    assert fix_claims.group_claims(ledger_groups("ledger-abc")) == ("ledger-abc",)
    assert fix_claims.group_claims(session()) == (), "only a ledger group carries one"
    assert turn(a, "pc-a").held(ledger_groups("ledger-abc")) == ""
    assert turn(b, "pc-b").held(ledger_groups("ledger-abc")) == (
        f"{fix_claims.CLAIMED_BY} pc-a, which sent it"
    )
    assert turn(b, "pc-b").held(ledger_groups("ledger-other")) == "", "another group is not"
    found = run_git(remotes / "devkit.git", "for-each-ref", jc.CLAIM).stdout
    assert jc.claim_ref("ledger-abc") in found


def test_a_ledger_send_held_by_a_peers_group_keeps_no_claim_it_took(pcs):
    """Held whole -- the next pass leaves the peer's group out (`fix_backlog.peer_held`)
    -- so the groups it won on the way are given back for the peer to take meanwhile."""
    a, b, remotes = pcs
    assert turn(a, "pc-a").held(ledger_groups("ledger-abc")) == ""
    held = turn(b, "pc-b").held(ledger_groups("ledger-new", "ledger-abc"))
    assert held.startswith(fix_claims.CLAIMED_BY)
    found = run_git(remotes / "devkit.git", "for-each-ref", jc.CLAIM).stdout
    assert jc.claim_ref("ledger-new") not in found
    assert jc.claim_ref(fix_claims.own_ledger_claim("pc-b")) not in found
    assert turn(a, "pc-a").held(ledger_groups("ledger-new")) == ""


def test_a_failed_ledger_send_hands_its_group_claims_back(pcs):
    a, b, _ = pcs
    sending = turn(a, "pc-a")
    assert sending.held(ledger_groups("ledger-abc")) == ""
    sending.failed(ledger_groups("ledger-abc"))
    assert turn(b, "pc-b").held(ledger_groups("ledger-abc")) == ""


def test_a_machines_own_ledger_claim_goes_back_once_its_session_has_finished(pcs):
    a, _, remotes = pcs
    assert turn(a, "pc-a").held(ledger_only()) == ""
    ref = jc.claim_ref(fix_claims.own_ledger_claim("pc-a"))
    assert ref in run_git(remotes / "devkit.git", "for-each-ref", jc.CLAIM).stdout
    turn(a, "pc-a", busy="").held(session("two"))
    assert ref not in run_git(remotes / "devkit.git", "for-each-ref", jc.CLAIM).stdout


def test_the_harness_claim_goes_back_once_that_machines_session_has_finished(pcs):
    """Or the other PC would sit out the TTL for a session that ended hours ago."""
    a, b, _ = pcs
    assert turn(a, "pc-a").held(harness()) == ""
    turn(a, "pc-a", busy="tree").held(session("one"))
    assert turn(b, "pc-b").held(harness()).startswith(fix_claims.CLAIMED_BY), "still working"
    turn(a, "pc-a", busy="").held(session("two"))
    assert turn(b, "pc-b").held(harness()) == ""


def test_a_machine_sending_again_is_not_held_by_its_own_claim(pcs):
    """Its ledger decided that, and it is the one that knows its session died."""
    a, _, _ = pcs
    assert turn(a, "pc-a").held(session()) == ""
    assert turn(a, "pc-a").held(session()) == ""


def test_a_send_that_failed_hands_its_claim_back(pcs):
    a, b, _ = pcs
    first = turn(a, "pc-a")
    first.held(session())
    first.failed(session())
    assert turn(b, "pc-b").held(session()) == ""


def test_a_send_the_clock_ended_hands_its_claims_back_past_the_deadline(pcs):
    """#1350's QA: the send was held for time and its give-back held to the deadline that
    had just passed, so no git call started and origin kept the claim for its TTL."""
    a, b, remotes = pcs
    for decision in (session(), ledger_groups("ledger-abc")):
        left = [60.0]
        os.environ[HOST_ENV] = "pc-a"
        sending = fix_claims.Turn(a, True, None, "tree", lambda left=left: left[0])
        assert sending.held(decision) == ""
        left[0] = -120.0
        with fix_claims.sweep.until(time.monotonic() - 1):
            sending.failed(decision)
        assert turn(b, "pc-b").held(decision) == ""
        repo = remotes / f"{fix_claims.repo_of(decision)}.git"
        said = run_git(repo, "log", "--format=%s", "--glob=refs/devkit/claim/*").stdout
        assert "pc-a" not in said


def test_giving_claims_back_ends_by_its_own_bound(pcs, monkeypatch):
    """It runs past the pass's deadline, so a stalled network must not reach the record."""
    a, _, _ = pcs
    asked: list[float] = []

    def stalled(argv, timeout, **_kwargs):
        asked.append(timeout)
        clock[0] += timeout
        return subprocess.CompletedProcess(argv, fix_claims.sweep.TIMED_OUT, "", "")

    clock = [1000.0]
    monkeypatch.setattr(fix_claims.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fix_claims.sweep, "run_to_files", stalled)
    os.environ[HOST_ENV] = "pc-a"
    late = fix_claims.Turn(a, True, None, "tree", lambda: -5.0)
    late.failed(ledger_groups("ledger-one", "ledger-two"))
    assert asked and sum(asked) <= fix_claims.GIVE_BACK_SECONDS


def test_a_plan_pass_claims_nothing(pcs):
    a, _, remotes = pcs
    planning = turn(a, "pc-a", writes=False)
    assert planning.held(session()) == ""
    planning.failed(session())
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout == ""


def test_a_claim_that_could_not_be_made_fails_open_and_says_so(tmp_path, monkeypatch):
    """Every fixer on every project stopping for a push problem is far worse than a rare
    duplicate, so the send goes, and its record line carries why it went unclaimed."""
    monkeypatch.setattr(fix_claims.job_claims, "wait_turn", lambda *a, **k: 0.0)
    root = machine(tmp_path / "a", tmp_path / "nowhere")
    sending = turn(root, "pc-a")
    assert sending.held(session()) == ""
    assert "claim failed open" in sending.note(session())
    assert sending.note(session("other")) == ""


def logged_out(root: Path, host: str) -> fix_claims.Turn:
    os.environ[HOST_ENV] = host
    return fix_claims.Turn(root, True, None, "", login_refused=True)


def test_a_logged_out_machine_holds_no_claim_another_pc_waits_behind(pcs):
    """Its sessions die at their first reply and are sent again every pass, so its
    restamped claim kept d2-trader's main red for six hours (4184e87a)."""
    a, b, remotes = pcs
    assert turn(a, "pc-a").held(session()) == ""
    sending = logged_out(a, "pc-a")
    assert sending.held(session()) == "", "it still sends: the re-send shows the login back"
    assert "unclaimed" in sending.note(session()) and "login" in sending.note(session())
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout == ""
    assert turn(b, "pc-b").held(session()) == ""


def test_a_machine_auth_status_calls_signed_out_sends_no_session_and_holds_no_claim(pcs):
    """The probe a refused login sends to see it come back dies too, and `claude auth
    status` can say so without a session: 50 d2-trader probes on 2026-12-18 on each PC."""
    a, b, remotes = pcs
    assert turn(a, "pc-a").held(session()) == ""
    os.environ[HOST_ENV] = "pc-a"
    out = fix_claims.Turn(a, True, None, "", login_refused=True, signed_out=True)
    assert out.held(session()) == fix_claims.SIGNED_OUT
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout == ""
    assert turn(b, "pc-b").held(session()) == "", "another PC takes it"
    update = fix_plan.Decision(fix_plan.UPDATE, "n", (red(),))
    assert out.held(update) == "", "what opens no session is still this PC's"


def test_a_logged_out_machine_still_claims_what_opens_no_session(pcs):
    a, b, _ = pcs
    update = fix_plan.Decision(fix_plan.UPDATE, "n", (red(),))
    assert logged_out(a, "pc-a").held(update) == ""
    assert turn(b, "pc-b").held(update).startswith(fix_claims.CLAIMED_BY)


def test_a_won_claim_leaves_the_record_line_alone(pcs):
    a, _, _ = pcs
    sending = turn(a, "pc-a")
    sending.held(session())
    assert sending.note(session()) == ""


def test_nothing_to_send_costs_no_call_to_github(tmp_path, monkeypatch):
    """A pass with nothing to send on a bad network held `send` for a five-minute fetch."""
    called = []
    monkeypatch.setattr(fix_claims.job_claims, "release", lambda *a: called.append(a))
    turn(tmp_path, "pc-a")
    assert called == []


def test_the_fetch_for_the_harness_claim_is_bounded_and_respects_the_deadline(pcs, monkeypatch):
    a, _, _ = pcs
    seen = []

    def release(*_args):
        seen.append(fix_claims.sweep._until - fix_claims.time.monotonic())
        return False

    monkeypatch.setattr(fix_claims.job_claims, "release", release)
    os.environ[HOST_ENV] = "pc-a"
    fix_claims.Turn(a, True, None, "", lambda: 5.0).held(session())
    assert seen and 0 < seen[0] <= 5.0
    seen.clear()
    fix_claims.Turn(a, True, None, "", lambda: 900.0).held(session())
    assert 0 < seen[0] <= fix_claims.RELEASE_SECONDS


def test_the_claims_push_respects_the_deadline(pcs, monkeypatch):
    a, _, _ = pcs
    seen = []

    def claim(*_args):
        seen.append(fix_claims.sweep._until - fix_claims.time.monotonic())
        return jc.Attempt(jc.WON)

    monkeypatch.setattr(fix_claims.job_claims, "claim", claim)
    os.environ[HOST_ENV] = "pc-a"
    fix_claims.Turn(a, True, None, "tree", lambda: 5.0).held(session())
    assert seen and 0 < seen[0] <= 5.0


def test_a_wait_on_another_pcs_claim_is_no_stale_wait():
    """It ends on its own at the TTL."""
    assert fix_stall.tracked(f"{fix_claims.CLAIMED_BY} pc-a, which sent it")


def test_a_workstation_leaves_a_fixer_to_a_live_worker_and_pushes_nothing_meanwhile(
    pcs, monkeypatch
):
    """The worker on `dispatch` sends it first; the workstation's window closing is the
    fallback for a worker that beats and never claims."""
    a, b, remotes = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    beat = jc.sweep.git_for(b / fix_cycle.DEVKIT)
    assert jc.worker_beat(beat, [], "pc-b", time.time(), dispatches=True)
    os.environ[HOST_ENV] = "pc-a"
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation")
    held = desk.held(session())
    assert held.startswith(jc.HELD_FOR_WORKER) and "pc-b" in held, "it names the worker"
    found = run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout
    assert found == "", "a held send claims nothing"
    assert (a / fix_cycle.DEVKIT / jc.SIGHTINGS_DIR / f"{fix_claims.SIGHTINGS}.json").is_file()
    laptop = turn(b, "pc-b")
    laptop.role = "worker"
    assert laptop.held(session()) == ""


def test_a_workstation_sends_a_runtime_health_red_at_once_with_a_worker_beating(pcs, monkeypatch):
    """32cf95b6: its evidence is on the PC that ran the check, so a worker cannot read
    it, and a person's mark waited half an hour "held for a worker"."""
    a, b, remotes = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    beat = jc.sweep.git_for(b / fix_cycle.DEVKIT)
    assert jc.worker_beat(beat, [], "pc-b", time.time(), dispatches=True)
    os.environ[HOST_ENV] = "pc-a"
    health = fix_plan.Failure(
        fix_plan.LOCAL,
        "carameli",
        0,
        "",
        "",
        base="main",
        sha="abc",
        workflow=fix_plan.RUNTIME_HEALTH,
        signature=("carameli::helper-down",),
    )
    decision = fix_plan.Decision(fix_plan.DISPATCH, "n", (health,))
    assert fix_claims.on_this_machine(decision)
    deploy = fix_plan.Decision(fix_plan.DISPATCH, "n", (replace(health, workflow=fix_plan.DEPLOY),))
    assert fix_claims.on_this_machine(deploy), "a deploy installs on this PC alone"
    assert not fix_claims.on_this_machine(session())
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation")
    assert desk.held(decision) == ""
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout, "claimed"


def test_a_workstation_does_not_hold_a_fixer_for_a_worker_whose_fix_pass_is_off(pcs, monkeypatch):
    """The regression (fleet audit 2026-12-11): alex-pc beat as a worker with
    `devkit.fixPass` off, so it could never send a fixer, and every fixer on the
    workstation sat out the whole window "held for a worker (alex-pc, ...)"."""
    a, b, remotes = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    assert jc.worker_beat(jc.sweep.git_for(b / fix_cycle.DEVKIT), [], "pc-b", time.time())
    os.environ[HOST_ENV] = "pc-a"
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation")
    decision = session()
    assert desk.held(decision) == ""
    assert "no worker to wait for" in desk.note(decision)
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout, "claimed"


def test_a_workstation_does_not_hold_a_fixer_for_a_worker_without_the_project(pcs, monkeypatch):
    """245b4c8e: sprite-bench's red main was held for two workers with no checkout of it."""
    a, b, _ = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    beat = jc.sweep.git_for(b / fix_cycle.DEVKIT)
    assert jc.worker_beat(beat, [], "pc-b", time.time(), dispatches=True, projects=["devkit"])
    os.environ[HOST_ENV] = "pc-a"
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation")
    decision = session()
    assert desk.held(decision) == ""
    assert "none that takes carameli" in desk.note(decision)
    assert desk.held(harness()).startswith(jc.HELD_FOR_WORKER), "devkit it does have"


def test_a_workstation_with_no_worker_beating_sends_at_once_and_says_why(pcs, monkeypatch):
    """The regression: the only worker offline for two weeks, and the devkit session at
    a red main held half an hour on the workstation all the same."""
    a, _, remotes = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    os.environ[HOST_ENV] = "pc-a"
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation")
    decision = session()
    assert desk.held(decision) == ""
    assert "no worker to wait for" in desk.note(decision)
    assert run_git(remotes / "carameli.git", "for-each-ref", jc.CLAIM).stdout, "claimed"


def test_a_workstation_does_not_wait_for_its_own_old_worker_beat(pcs, monkeypatch):
    """A PC switched from worker to workstation keeps its ref until it ages out."""
    a, _, _ = pcs
    monkeypatch.setattr(jc, "_WORKER_READS", {})
    jc.worker_beat(jc.sweep.git_for(a / fix_cycle.DEVKIT), [], "pc-a", time.time())
    os.environ[HOST_ENV] = "pc-a"
    assert fix_claims.Turn(a, True, None, "tree", role="workstation").held(session()) == ""


def test_an_update_or_a_rerun_is_never_held_for_a_worker_or_for_disk(pcs):
    a, _, _ = pcs
    os.environ[HOST_ENV] = "pc-a"
    desk = fix_claims.Turn(a, True, None, "tree", role="workstation", free_disk_mb=1)
    for action in fix_plan.NO_SESSION:
        assert desk.held(fix_plan.Decision(action, "n", (red(action),))) == ""


def test_a_machine_short_of_disk_sends_no_session(pcs):
    a, _, _ = pcs
    os.environ[HOST_ENV] = "pc-a"
    short = fix_claims.Turn(a, True, None, "tree", free_disk_mb=jc.DISK_FLOOR_MB - 1)
    assert short.held(session()).startswith(jc.HELD_FOR_DISK)


def test_a_wait_for_a_worker_is_no_stale_wait():
    """It ends on its own when `job_claims.WORKER_FIRST` closes."""
    assert fix_stall.tracked(jc.worker_first("workstation", 0.0, 0.0, {"pc-b": 0.0}))


def test_the_wait_for_a_turn_is_taken_once_a_pass_and_stops_at_the_deadline(pcs, monkeypatch):
    a, _, _ = pcs
    waits: list[tuple] = []
    monkeypatch.setattr(
        fix_claims.job_claims, "wait_turn", lambda free, limit: waits.append((free, limit))
    )
    sending = fix_claims.Turn(a, True, 4096, "", lambda: 30.0)
    sending.held(session("one"))
    sending.held(session("two"))
    assert waits == [(4096, 30.0)]


def test_the_digest_is_of_the_key_the_ledger_records(pcs):
    claim_id, kind = fix_claims.claim_of(session())
    assert kind == jc.FIX and len(claim_id) == len("fix-") + fix_ledger.KEY_DIGEST
    assert claim_id != fix_claims.claim_of(session("other"))[0]
