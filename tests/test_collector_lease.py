"""`scripts/collector_lease.py`: one machine runs a `failover` collector, and it can change."""

from __future__ import annotations

import subprocess

import pytest
from support import load_script

lease = load_script("scripts/collector_lease.py")
config, jc = lease.config, lease.job_claims
sweep = jc.sweep

NOW = 1_800_000_000.0
C = config.Collector("sports", "collector", failover=True)
RUN = {"sports": config.RUN}


def run_git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def pc(tmp_path):
    """`pc(name, at)` is one pass on that machine; `pc.remote` is where they meet."""
    remote = tmp_path / "remote.git"
    run_git(tmp_path, "init", "-q", "--bare", str(remote))

    def one(name, at, assignment=RUN, free=32000, collector=C):
        path = tmp_path / name
        if not path.exists():
            path.mkdir()
            run_git(path, "init", "-q")
            run_git(path, "remote", "add", "origin", remote.as_posix())
        said: list[str] = []
        slept: list[float] = []
        acted = lease.resolve(
            [collector],
            assignment,
            path / "claims.json",
            lease.Claimant(
                sweep.git_for(path),
                name,
                said.append,
                now=lambda: at,
                free_mb=lambda: free,
                sleep=slept.append,
            ),
        )
        one.said, one.slept = said, slept
        return acted.get("sports")

    one.remote = remote
    return one


def test_standing_says_what_the_last_pass_learned():
    def rec(held, holder):
        return {"sports": {lease.HELD: held, lease.HOLDER: holder, lease.AT: NOW}}

    assert lease.standing("sports", {}) == ""
    assert lease.standing("sports", rec(True, "a")) == "this machine holds the claim"
    assert lease.standing("sports", rec(False, "b")) == "b runs it -- standing by here"
    assert lease.standing("sports", rec(False, "")) == "no claim could be made"


def test_exactly_one_machine_runs_it(pc):
    assert pc("a", NOW) == config.RUN
    assert pc("b", NOW + 5) == config.STOP
    assert "a runs it" in pc.said[0]


def test_a_holder_that_renews_is_never_taken_over(pc):
    for step in range(8):
        at = NOW + step * 900
        assert pc("a", at) == config.RUN
        assert pc("b", at + 5) == config.STOP


def test_a_silent_holder_is_taken_over_and_stands_by_when_it_returns(pc):
    assert pc("a", NOW) == config.RUN
    assert pc("b", NOW + 3599) == config.STOP
    assert pc("b", NOW + 3601) == config.RUN
    assert "taken over from a" in pc.said[0]
    assert pc("a", NOW + 3700) == config.STOP


def test_a_holder_cut_off_from_github_stops_before_the_claim_can_be_broken(pc):
    assert pc("a", NOW) == config.RUN
    pc.remote.rename(pc.remote.with_name("gone.git"))
    assert pc("a", NOW + lease.GRACE - 1) == config.RUN
    assert pc("a", NOW + lease.GRACE) == config.STOP
    # A pass every fifteen minutes must land between the grace and the TTL.
    assert lease.GRACE + 900 < jc.ttl_of(jc.COLLECTOR).total_seconds()


def test_a_machine_that_never_held_it_does_not_run_it_offline(pc):
    pc.remote.rename(pc.remote.with_name("gone.git"))
    assert pc("a", NOW) == config.STOP


def test_a_short_machine_waits_longest_yet_runs_it_when_nobody_else_does(pc):
    assert pc("a", NOW, free=100) == config.RUN
    assert pc.slept == [jc.MAX_DELAY_SECONDS]
    assert pc("a", NOW + 900, free=100) == config.RUN
    assert pc.slept == [], "a renewal waits for nobody"


def test_stop_here_gives_the_claim_back_so_another_takes_it_at_once(pc):
    assert pc("a", NOW) == config.RUN
    assert pc("a", NOW + 60, assignment={"sports": config.STOP}) == config.STOP
    assert pc("b", NOW + 70) == config.RUN


def test_a_collector_without_failover_is_untouched(pc):
    plain = config.Collector("sports", "collector")
    assert pc("a", NOW, collector=plain) == config.RUN
    assert pc("b", NOW, collector=plain) == config.RUN


def test_the_tray_sees_stop_on_a_standby_and_run_on_the_holder():
    standby, holder = {"sports": {"held": False}}, {"sports": {"held": True}}
    assert lease.effective([C], RUN, standby) == {"sports": config.STOP}
    assert lease.effective([C], RUN, holder) == RUN
    assert lease.effective([C], RUN, {}) == RUN


def test_runs_here_only_with_the_claim_of_a_failover_collector():
    held, lost = {"sports": {"held": True}}, {"sports": {"held": False}}
    assert lease.runs_here(C, RUN, held)
    assert not lease.runs_here(C, RUN, lost)
    assert not lease.runs_here(C, RUN, {}), "set to run a moment ago, it has claimed nothing"
    assert not lease.runs_here(C, {"sports": config.STOP}, held)
    assert lease.runs_here(config.Collector("sports", "collector"), RUN, {})


def test_runner_elsewhere_reads_origin_first_and_the_last_pass_without_it(pc, tmp_path):
    assert pc("a", NOW) == config.RUN
    assert pc("b", NOW + 5) == config.STOP

    def runner(host, at, record=None):
        git = sweep.git_for(tmp_path / host)
        return lease.runner_elsewhere("sports", record or {}, git, host, at)

    assert runner("b", NOW + 10) == "a"
    assert runner("a", NOW + 10) == "", "its own claim is nobody else's"
    assert runner("b", NOW + 86_400) == "", "a claim past its TTL is no runner"
    run_git(tmp_path / "b", "remote", "set-url", "origin", (tmp_path / "gone").as_posix())
    assert runner("b", NOW + 10, {"sports": {"held": False, "holder": "a"}}) == "a"
    assert runner("b", NOW + 10, {"sports": {"held": True, "holder": "b"}}) == ""
    assert runner("b", NOW + 10) == ""


def test_each_collector_has_a_claim_of_its_own():
    assert lease.claim_id("sports") != lease.claim_id("news")
    # Machines on different devkits must agree on it, or two run the collector at once.
    assert lease.claim_id("sports") == "collector-sports"


def test_a_saved_record_reads_back_and_its_folder_is_made(tmp_path):
    path = tmp_path / "logs" / "claims.json"
    record = {"sports": {lease.HELD: True, lease.HOLDER: "a", lease.AT: NOW}}
    lease.save(path, record)
    assert lease.load(path) == record


def test_a_record_that_does_not_parse_is_empty(tmp_path):
    path = tmp_path / "x.json"
    path.write_text("[", encoding="utf-8")
    assert lease.load(path) == {}
    path.write_text("[]", encoding="utf-8")
    assert lease.load(path) == {}


PLAIN = config.Collector("sports", "collector")


def vouching(tmp_path, name, at, assignment=RUN, collector=PLAIN):
    """One `vouch` on machine `name`; what it said."""
    said: list[str] = []
    path = tmp_path / name
    lease.vouch(
        [collector],
        assignment,
        path / "vouched.json",
        lease.Claimant(sweep.git_for(path), name, said.append, now=lambda: at),
    )
    return said


def claim_on(pc):
    done = subprocess.run(
        ["git", "for-each-ref", "--format=%(committerdate:unix) %(subject)", "refs/devkit/claim"],
        cwd=pc.remote,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_a_collector_without_failover_is_claimed_to_be_seen_and_let_go_by_choice(pc, tmp_path):
    pc("a", NOW, {}, collector=PLAIN)  # only makes the checkout
    assert vouching(tmp_path, "a", NOW) == []
    assert claim_on(pc).startswith(f"{int(NOW)} claim collector by a")
    vouching(tmp_path, "a", NOW + lease.VOUCH_EVERY - 1)
    assert claim_on(pc).startswith(str(int(NOW))), "not pushed again on every pass"
    vouching(tmp_path, "a", NOW + lease.VOUCH_EVERY)
    assert claim_on(pc).startswith(str(int(NOW + lease.VOUCH_EVERY)))
    vouching(tmp_path, "a", NOW + 5000, {"sports": config.STOP})
    assert claim_on(pc) == "", "stopped by choice: nothing left to go stale"
    assert lease.load(tmp_path / "a" / "vouched.json") == {}


def test_vouch_never_claims_a_failover_collector_nor_one_not_run_here(pc, tmp_path):
    pc("a", NOW, {}, collector=PLAIN)
    vouching(tmp_path, "a", NOW, collector=C)
    vouching(tmp_path, "a", NOW, {})
    assert claim_on(pc) == ""


def test_vouch_says_who_still_claims_it_and_a_push_that_stopped_working(pc, tmp_path):
    for name in ("a", "b"):
        pc(name, NOW, {}, collector=PLAIN)
    vouching(tmp_path, "a", NOW)
    [said] = vouching(tmp_path, "b", NOW + 60)
    assert "a still claims it" in said
    pc.remote.rename(pc.remote.with_name("gone.git"))
    [said] = vouching(tmp_path, "a", NOW + lease.VOUCH_EVERY)
    assert "could not say on origin that it runs here" in said


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ({"service": "s", "failover": "yes"}, "`failover` must be"),
        ({"command": ["x"], "minutes": 5, "failover": True}, "is for a `service`"),
    ],
)
def test_a_bad_failover_is_refused(entry, why):
    assert why in config._entry("sports", entry)[1]
