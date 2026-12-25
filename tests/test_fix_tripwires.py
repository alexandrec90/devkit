"""`scripts/fix_tripwires.py`: outcomes that mean the loop is not closing, filed at once."""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy_merged
import fix_ledger
import fix_tripwires as tw

NOW = _dt.datetime(2026, 12, 1, 20, 0, tzinfo=_dt.UTC)


def ago(hours: float) -> str:
    return (NOW - _dt.timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def check(name, conclusion, started, workflow="PR Gate"):
    return {
        "workflowName": workflow,
        "name": name,
        "conclusion": conclusion,
        "startedAt": started,
        "completedAt": started,
    }


def pr(number=183, hours=3.0, labels=("automerge",), rollup=None, **extra):
    row = {
        "number": number,
        "title": "Adopt devkit v0.11.111",
        "createdAt": ago(hours),
        "isDraft": False,
        "labels": [{"name": name} for name in labels],
        "mergeable": "MERGEABLE",
        "statusCheckRollup": rollup
        if rollup is not None
        else [check("Tests", "SUCCESS", ago(2.9))],
    }
    row.update(extra)
    return row


# --- open PRs ---------------------------------------------------------------------------


def test_a_green_labelled_pr_unmerged_past_two_hours_trips():
    """2026-12-01: roguelike #183, green at its newest run beside a superseded cancelled
    one, sat unmerged from 07:50 into the night."""
    rollup = [check("Tests", "CANCELLED", ago(2.95)), check("Tests", "SUCCESS", ago(2.9))]
    [found] = tw.pr_trips("roguelike", [pr(rollup=rollup)], NOW)
    assert (found.kind, found.project) == ("tripwire", "roguelike")
    assert found.detail.startswith("roguelike #183 green and labelled automerge, unmerged past 2h")
    assert tw.ASK in found.detail


def test_a_pr_whose_gate_started_twice_is_swept_and_reads_as_green():
    """d8f332ca: homelab #95 sat past twelve hours, never swept, because the cancelled
    first run's E2E outranked the one the green second run skipped."""

    def ran(name, conclusion, hours, run_id):
        url = f"https://github.com/o/r/actions/runs/{run_id}/job/1"
        return {**check(name, conclusion, ago(hours)), "detailsUrl": url}

    rollup = [
        ran("Tests", "CANCELLED", 2.95, 1),
        ran("E2E", "CANCELLED", 2.94, 1),
        ran("Tests", "SUCCESS", 2.9, 2),
        ran("E2E", "SKIPPED", 2.89, 2),
    ]
    assert tw.wants_sweep([pr(rollup=rollup)], NOW)
    [found] = tw.pr_trips("homelab", [pr(rollup=rollup)], NOW)
    assert "green and labelled automerge" in found.detail


def test_a_green_pr_younger_than_the_threshold_does_not_trip():
    assert tw.pr_trips("roguelike", [pr(hours=1.5)], NOW) == []


def test_any_pr_open_past_twelve_hours_trips_whatever_its_colour():
    red = pr(number=124, hours=13, labels=(), rollup=[check("Tests", "FAILURE", ago(12))])
    [found] = tw.pr_trips("data-lake", [red], NOW)
    assert found.detail.startswith("data-lake #124 open past 12h -- ")


def test_red_unlabelled_conflicting_or_draft_prs_wait_for_the_twelve_hours():
    rows = [
        pr(number=1, labels=()),
        pr(number=2, rollup=[check("Tests", "FAILURE", ago(2.9))]),
        pr(number=3, mergeable="CONFLICTING"),
        pr(number=4, isDraft=True),
        pr(number=5, rollup=[]),
    ]
    assert tw.pr_trips("p", rows, NOW) == []


def test_a_persons_hold_never_trips():
    assert tw.pr_trips("p", [pr(hours=100, labels=("automerge", "hold"))], NOW) == []


def test_the_detail_is_stable_across_passes():
    """Filed only when no open finding shares its detail: no ages or counts in it."""
    early = tw.pr_trips("p", [pr(hours=13, labels=())], NOW)
    late = tw.pr_trips("p", [pr(hours=40, labels=())], NOW)
    assert [f.detail for f in early] == [f.detail for f in late]


def test_junk_rows_are_skipped():
    assert tw.pr_trips("p", [None, "x", {"number": 1, "createdAt": "not a time"}], NOW) == []


# --- the default branch -----------------------------------------------------------------


def run(conclusion, hours, status="completed"):
    return {"conclusion": conclusion, "status": status, "createdAt": ago(hours)}


def test_red_since_is_the_first_red_run_of_the_unbroken_streak():
    runs = [
        run("", 0.1, status="in_progress"),
        run("failure", 1),
        run("cancelled", 2),
        run("failure", 7),
        run("success", 8),
        run("failure", 9),
    ]
    assert tw.red_since(runs) == ago(7)
    assert tw.red_since([run("success", 1), run("failure", 2)]) == ""
    assert tw.red_since([]) == ""


def test_a_default_branch_red_past_six_hours_trips_once():
    runs = [run("failure", 1), run("failure", 7)]
    [found] = tw.red_main_trip("data-lake", "main", runs, NOW, {})
    assert found.detail.startswith("data-lake main red past 6h -- ")
    assert tw.red_main_trip("data-lake", "main", [run("failure", 5)], NOW, {}) == []
    assert tw.red_main_trip("data-lake", "main", [run("success", 9)], NOW, {}) == []


SITE = "https://d2runewizard.com/api/trackers/terror-zone"


def sent(hours, waits="", project="d2-trader", sha="s1", action="dispatch"):
    entry = {"when": ago(hours), "sent": 1}
    return {f"branch:{project}:0:{sha}:dig:{action}": entry | ({"waits": waits} if waits else {})}


def trips_on(ledger, red_for=7.0):
    return bool(tw.red_main_trip("d2-trader", "main", [run("failure", red_for)], NOW, ledger))


def test_a_red_main_waiting_on_a_site_that_is_down_does_not_trip():
    """1afa04c9: d2-trader's main, red only on d2runewizard.com's outage, sent a session."""
    first = sent(4, sha="s0")
    assert not trips_on(first | sent(2, SITE))
    assert trips_on(first), "a send that waits on nothing holds nothing"
    assert trips_on(sent(2, "https://github.com/o/r/pull/5")), "somebody can merge a PR"
    assert trips_on(sent(2, SITE, project="d2r-tools")), "another project's wait"
    assert trips_on(sent(9, SITE)), "a wait from before this red began"
    assert trips_on({"branch:d2-trader:0:s1:dig:dispatch": "junk"} | {"k": {"when": "?"}})


def test_a_wait_on_a_site_holds_the_tripwire_for_a_day_at_most():
    assert not trips_on(sent(23, SITE), red_for=30)
    assert trips_on(sent(25, SITE), red_for=30)


def test_the_first_send_after_a_site_wait_restarts_the_clock():
    """The site is back and the red run is re-running: that is not a stall yet."""
    waited = sent(20, SITE)
    assert not trips_on(waited | sent(1, action="rerun"), red_for=30)
    again = waited | sent(7, action="rerun") | sent(1, sha="s2")
    assert trips_on(again, red_for=30), "later sends do not push it back for ever"


def held_at(*hours, why=f"waits on {SITE}: no answer", name="d2-trader origin/main"):
    """History lines of passes that held `name` that many hours ago."""
    return [{"when": ago(h), "waiting": {name: why}} for h in hours]


def trip_held(ledger, history, red_for=30.0):
    return tw.red_main_trip("d2-trader", "main", [run("failure", red_for)], NOW, ledger, history)


def test_an_outage_the_pass_still_holds_does_not_trip_on_its_second_day():
    """eec9c73c: the day's cap ran out with the site still down, and the tripwire sent
    another devkit session at it. The 01:00 pass of that night held nothing, the gate
    being mid-run, so one line without the hold does not end it."""
    ledger = sent(25, SITE)
    assert trip_held(ledger, [*held_at(8, 2, 1), {"when": ago(0.2), "waiting": {}}]) == []
    back = [*held_at(8, 7), {"when": ago(6.5), "waiting": {}}]
    assert trip_held(ledger, back), "the site is back and nothing re-ran the red"
    assert trip_held(ledger, held_at(1, why="waits on https://github.com/o/r/pull/5: open"))
    assert trip_held(ledger, held_at(1, name="d2-trader origin/main (local e2e)"))
    again = ledger | sent(20, action="rerun")
    assert trip_held(again, held_at(1)) == [], "down again after a re-run, and held again"


def test_an_outage_past_three_days_trips_once_as_a_source_to_replace():
    [found] = trip_held(sent(73, SITE), held_at(2, 1), red_for=80)
    assert found.detail.startswith(f"d2-trader main red on {SITE}, down past 72h -- ")
    assert tw.SITE_ASK in found.detail and tw.ASK not in found.detail


def test_a_hold_counts_when_the_first_red_run_has_left_the_listing():
    """`RUN_LIMIT` runs of a busy `main` date the red from after the send that waits."""
    assert trip_held(sent(25, SITE), held_at(1), red_for=20) == []
    assert trip_held(sent(25, SITE), held_at(22), red_for=20), "held only in an earlier red"


def test_the_first_pass_after_the_pc_slept_does_not_trip_on_a_held_outage():
    """5d2ba582: no pass ran for twelve hours, and the first one read its own last hold as
    the site having come back."""
    assert trip_held(sent(45, SITE), held_at(13, 12)) == []
    [found] = trip_held(sent(80, SITE), held_at(13, 12), red_for=90)
    assert tw.SITE_ASK in found.detail, "three days is still the end of it"


def test_hold_now_is_the_old_hold_once_a_later_pass_let_it_go():
    name = "d2-trader origin/main"
    assert tw.hold_now(name, ago(30), held_at(12), NOW) == (NOW, SITE)
    let_go = [*held_at(12), {"when": ago(11), "waiting": {}}]
    assert tw.hold_now(name, ago(30), let_go, NOW) == (NOW - _dt.timedelta(hours=12), SITE)
    assert tw.hold_now(name, ago(30), [], NOW) is None


def test_last_hold_is_the_newest_and_skips_lines_it_cannot_read():
    history = [*held_at(3, 1), {"when": ago(0)}, {"when": "?", "waiting": {"x": "y"}}]
    newest = (NOW - _dt.timedelta(hours=1), SITE)
    assert tw.last_hold("d2-trader origin/main", ago(9), history) == newest
    assert tw.last_hold("d2-trader origin/main", ago(0.5), history) is None, "an earlier red's"
    assert tw.last_hold("d2-trader origin/main", "", history) is None
    assert tw.last_hold("d2-trader origin/main", ago(9), []) is None


def test_clock_start_is_the_red_itself_when_nothing_waits():
    assert tw.clock_start("d2-trader", ago(7), {}, NOW) == NOW - _dt.timedelta(hours=7)
    assert tw.clock_start("d2-trader", "", {}, NOW) is None


# --- spiralling fixers ------------------------------------------------------------------

PROBLEM = "red:ibkr_trader:0:abc123def456"


def test_one_problem_sent_four_fixers_in_two_days_trips():
    ledger = {
        "red:ibkr_trader:0:sha1:abc123def456": {"when": ago(30), "sent": 2, "problem": PROBLEM},
        "red:ibkr_trader:0:sha2:abc123def456": {"when": ago(2), "sent": 2, "problem": PROBLEM},
        "red:other:0:sha:fff": {"when": ago(1), "sent": 1, "problem": "red:other:0:fff"},
    }
    [found] = tw.spiral_trips(ledger, NOW)
    assert found.project == "ibkr_trader"
    assert found.detail.startswith(f"{PROBLEM} sent 4+ fixers in 48h without going green")


def test_the_devkit_ledger_session_resent_at_each_new_backlog_is_no_spiral():
    """Six ledger sessions on 2026-12-01, each a different defect, each merged."""
    ledger = {
        f"upstream:{n}:d{n}": {"when": ago(n), "sent": 1, "problem": "upstream:devkit"}
        for n in range(6)
    }
    ledger["ledger:devkit:0:abc:def"] = {
        "when": ago(1),
        "sent": 5,
        "problem": "ledger:devkit:0:def",
    }
    assert tw.spiral_trips(ledger, NOW) == []


def test_sends_older_than_the_window_do_not_count():
    ledger = {
        "red:ibkr_trader:0:sha1:abc123def456": {"when": ago(60), "sent": 3, "problem": PROBLEM},
        "red:ibkr_trader:0:sha2:abc123def456": {"when": ago(2), "sent": 1, "problem": PROBLEM},
        "junk": "not an entry",
    }
    assert tw.spiral_trips(ledger, NOW) == []


DEPLOY_PROBLEM = "local:pathswitch:0:231ceb45b806:dispatch"


def deploy_sends(*sent):
    """The ledger of a fixer sent at pathswitch's red deploy, `(hours ago, sends)` each."""
    return {
        f"local:pathswitch:0:sha{hours}:231ceb45b806:dispatch": {
            "when": ago(hours),
            "sent": count,
            "problem": DEPLOY_PROBLEM,
            "signature": ["pathswitch: scripts/deploy.py failed (exit 1)"],
        }
        for hours, count in sent
    }


def test_deploy_fixers_sent_before_the_last_clean_deploy_are_no_spiral():
    """d6e7065e: pathswitch's deploy needs an administrator, so each merge is one fixer that
    installs it. Four in two days, each followed by a clean deploy, read as a spiral."""
    ledger = deploy_sends((37, 2), (11, 1), (0.5, 1))
    assert tw.spiral_trips(ledger, NOW, {"pathswitch": ago(4)}) == []


def test_deploy_fixers_since_the_last_clean_deploy_still_trip():
    ledger = deploy_sends((37, 2), (11, 1), (0.5, 1))
    for deployed in ({}, {"pathswitch": ""}, {"pathswitch": ago(40)}, {"tvshell": ago(0)}):
        [found] = tw.spiral_trips(ledger, NOW, deployed)
        assert found.project == "pathswitch"


def test_a_clean_deploy_forgives_no_other_problem_of_its_project():
    """A health red that comes back after each deploy is fixers failing."""
    ledger = deploy_sends((37, 2), (11, 2))
    for entry in ledger.values():
        entry["signature"] = ["health::check::pathswitch::tray-false-alarms"]
    assert len(tw.spiral_trips(ledger, NOW, {"pathswitch": ago(4)})) == 1


def test_tripped_reads_the_last_clean_deploy_from_devkits_record(tmp_path, monkeypatch):
    (tmp_path / "devkit").mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    path = tmp_path / "dispatch.json"
    path.write_text(json.dumps(deploy_sends((37, 2), (11, 1), (0.5, 1))), encoding="utf-8")

    def spirals():
        found = tw.tripped(tmp_path, ["pathswitch"], path, NOW, gh_answering([], [])).findings
        return [f for f in found if DEPLOY_PROBLEM in f.detail]

    assert len(spirals()) == 1
    red = deploy_merged.Deployed("pathswitch", "s", "failed", ago(0.6), "exit 1", ago(4))
    deploy_merged.write(red, "", tmp_path / "devkit")
    assert spirals() == []


# --- reading GitHub, and retiring -------------------------------------------------------


def gh_answering(prs, runs, code=0):
    def gh_for(_path):
        def gh(*args):
            payload = prs if args[:2] == ("pr", "list") else runs
            return subprocess.CompletedProcess(["gh", *args], code, json.dumps(payload), "")

        return gh

    return gh_for


def test_tripped_reads_every_checkout_and_devkit(tmp_path, monkeypatch):
    for name in ("devkit", "roguelike"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    gh_for = gh_answering([pr()], [run("failure", 7)])
    trips = tw.tripped(tmp_path, ["roguelike", "gone"], tmp_path / "d.json", NOW, gh_for)
    assert trips.read == {"devkit", "roguelike", tw.SPIRAL}
    assert sorted(f.project for f in trips.findings) == [
        "devkit",
        "devkit",
        "roguelike",
        "roguelike",
    ]


def test_a_project_checked_out_only_on_another_pc_is_read_by_its_slug(tmp_path, monkeypatch):
    """2026-12-24: sprite-bench's main was red over ten hours. Its only checkout was on a
    PC that was off, and the two that were on skipped a project they had no checkout of."""
    (tmp_path / "devkit").mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    monkeypatch.setattr(tw.fix_verify, "elsewhere", lambda _dir: {"sprite-bench": "o/sprite-bench"})
    asked = []

    def gh_for(path):
        def gh(*args):
            asked.append((path.name, args))
            away = "o/sprite-bench" in args
            if args[0] == "api":
                return subprocess.CompletedProcess(args, 0, "trunk\n", "")
            pulls = args[:2] == ("pr", "list")
            payload = ([pr()] if pulls else [run("failure", 10)]) if away else []
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        return gh

    trips = tw.tripped(tmp_path, [], tmp_path / "d.json", NOW, gh_for)
    assert trips.read == {"devkit", "sprite-bench", tw.SPIRAL}
    assert [f.detail.split(" -- ")[0] for f in trips.findings] == [
        "sprite-bench #183 green and labelled automerge, unmerged past 2h",
        "sprite-bench trunk red past 6h",
    ]
    assert {path for path, _args in asked} == {"devkit"}, "gh runs where there is a checkout"
    assert trips.sweep == [], "no checkout to dispatch it from"


def test_a_remote_default_branch_gh_will_not_name_reads_as_main():
    def gh(*args):
        return subprocess.CompletedProcess(args, 1, "", "HTTP 502")

    assert tw._remote_base(gh, "o/r") == "main"


def test_read_project_judges_prs_and_the_default_branch_together(tmp_path, monkeypatch):
    monkeypatch.setattr(tw, "_base", lambda project_dir: "trunk")
    found = tw.read_project(
        tmp_path / "data-lake", NOW, gh_answering([pr(hours=1)], [run("failure", 9)])
    )
    assert [f.detail.split(" -- ")[0] for f in found] == ["data-lake trunk red past 6h"]


def listing(all_runs, green):
    """`gh_for` whose unfiltered run list is `all_runs` and whose green-only one is `green`."""

    def gh_for(_path):
        def gh(*args):
            payload = [] if args[0] == "pr" else green if "--status" in args else all_runs
            code = 1 if payload is None else 0
            return subprocess.CompletedProcess(["gh", *args], code, json.dumps(payload), "")

        return gh

    return gh_for


def test_a_red_read_off_an_incomplete_listing_does_not_trip(tmp_path, monkeypatch):
    """65aceebe: tvshell's main tripped with ten green gates since its last red one."""
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    old = [{**run("failure", 39), "url": "https://github.com/o/r/actions/runs/1"}]
    project = tmp_path / "tvshell"
    assert tw.read_project(project, NOW, listing(old, [run("success", 3)])) == []
    # A green older than the streak, none at all, or no answer: the red stands, with the
    # run it was read from.
    for green in ([run("success", 40)], [], None):
        [found] = tw.read_project(project, NOW, listing(old, green))
        assert found.detail.startswith("tvshell main red past 6h -- ")
        assert found.evidence == old[0]["url"]


def test_green_since_asks_for_the_newest_green_gate_run_alone():
    asked = []

    def gh(*args):
        asked.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps([run("success", 3)]), "")

    assert tw.green_since(gh, "main", ago(39))
    assert not tw.green_since(gh, "main", ago(2)), "older than the streak"
    assert asked[0][asked[0].index("--status") + 1] == "success"
    assert asked[0][asked[0].index("--limit") + 1] == "1"


def test_newest_red_is_the_newest_run_with_a_verdict():
    runs = [
        "junk",
        run("", 0.1, status="in_progress"),
        run("cancelled", 1),
        {**run("failure", 2), "url": "u2"},
        {**run("failure", 7), "url": "u7"},
    ]
    assert tw.newest_red(runs) == "u2"
    assert tw.newest_red([]) == ""


def test_wants_sweep_from_half_an_hour_and_never_for_a_hold_a_draft_or_a_red():
    """2026-12-01: photolab #37 and sports_betting #134/#135, green, sat past the tripwire
    because GitHub ran their hourly sweep every eight to ten hours."""
    assert tw.wants_sweep([pr(hours=0.6)], NOW)
    assert not tw.wants_sweep([pr(hours=0.2)], NOW), "the gate's own sweep is still due"
    assert not tw.wants_sweep([pr(labels=("automerge", "hold"))], NOW)
    assert not tw.wants_sweep([pr(isDraft=True), pr(labels=())], NOW)
    assert not tw.wants_sweep([pr(rollup=[check("Tests", "FAILURE", ago(2.9))])], NOW)
    assert not tw.wants_sweep(["junk", pr(mergeable="CONFLICTING")], NOW)


def test_tripped_names_the_checkouts_whose_sweep_is_due(tmp_path, monkeypatch):
    (tmp_path / "roguelike").mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    trips = tw.tripped(tmp_path, ["roguelike"], tmp_path / "d.json", NOW, gh_answering([pr()], []))
    assert trips.sweep == [tmp_path / "roguelike"]
    quiet = tw.tripped(tmp_path, ["roguelike"], tmp_path / "d.json", NOW, gh_answering([], []))
    assert quiet.sweep == []


def test_sweep_stalled_dispatches_the_merge_sweep_and_says_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    calls = []

    def gh_for(project_dir):
        def gh(*args):
            calls.append((project_dir.name, args))
            code = 0 if project_dir.name == "photolab" else 1
            return subprocess.CompletedProcess(["gh", *args], code, "", "HTTP 403: no\n")

        return gh

    trips = tw.Trips(sweep=[tmp_path / "photolab", tmp_path / "sports_betting"])
    lines = tw.sweep_stalled(trips, gh_for)
    assert calls == [
        ("photolab", ("workflow", "run", tw.SWEEP_WORKFLOW, "--ref", "main")),
        ("sports_betting", ("workflow", "run", tw.SWEEP_WORKFLOW, "--ref", "main")),
    ]
    assert lines[0] == f"photolab: dispatched {tw.SWEEP_WORKFLOW} for a green PR waiting"
    assert lines[1].endswith("could not dispatch dependabot-automerge.yml: HTTP 403: no")
    assert tw.sweep_stalled(tw.Trips(), gh_for) == []


def test_the_sweep_workflow_is_the_vendored_one():
    root = Path(__file__).resolve().parents[1]
    assert (root / ".github" / "workflows" / tw.SWEEP_WORKFLOW).is_file()


def test_a_project_gh_cannot_read_is_not_read(tmp_path, monkeypatch):
    (tmp_path / "roguelike").mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    trips = tw.tripped(tmp_path, ["roguelike"], tmp_path / "d.json", NOW, gh_answering([], [], 1))
    assert trips.read == {tw.SPIRAL} and trips.findings == []


def claimed(project, hours):
    at = (NOW - _dt.timedelta(hours=hours)).timestamp()
    return tw.job_claims.Ref(f"refs/devkit/claim/collector-{project}", "1", at)


def test_a_collector_whose_claim_went_stale_trips_and_one_with_none_does_not():
    """a1f46c2f: ibkr_trader's only PC was reinstalled, and no other could see it stop."""
    claims = [claimed("ibkr_trader", 25), claimed("sports_betting", 23), claimed("gone", 99)]
    [found] = tw.idle_trips(["sports_betting", "ibkr_trader", "off-by-choice"], claims, NOW)
    assert found.project == "devkit"
    assert found.detail.startswith("collector ibkr_trader has run on no PC for 24h -- ")


def idle_on(online: bool, hours=25):
    """The finding for a collector `pc-b` ran, as a connected PC reads `pc-b`."""
    ref = claimed("ibkr_trader", hours)
    claim = tw.job_claims.Ref(ref.name, ref.sha, ref.at, "devkit claim collector by pc-b at x")
    peer = {"HostName": "PC-B", "Online": online}
    status = json.dumps({"Self": {"HostName": "pc-a", "Online": True}, "Peer": {"k": peer}})
    [found] = tw.idle_trips(["ibkr_trader"], [claim], NOW, lambda: status)
    return found


def test_a_collector_whose_pc_is_off_awaits_the_owner_until_it_is_back():
    """c6e3d14e: a fixer was sent at two collectors whose PC had been off for a day."""
    triage = tw.fix_findings.triage
    row = triage.Item("t", tw.fix_findings.FINDING, {"detail": idle_on(online=False).headline})
    step = triage.person_step(row)
    assert triage.person_only(step)
    assert tw.tailnet_peers.named_down(step) == ["pc-b"], "what retires it once pc-b is back"
    assert triage.PERSON_STEP not in idle_on(online=True).detail


def test_tailscale_is_asked_only_when_a_collector_is_idle():
    def asked():
        raise AssertionError("asked")

    assert tw.idle_trips(["ibkr_trader"], [claimed("ibkr_trader", 1)], NOW, asked) == []


def test_a_pc_that_is_on_gets_an_hour_to_claim_its_collector_again(tmp_path):
    def kept(finding, minutes, write=True):
        now = NOW + _dt.timedelta(minutes=minutes)
        return tw.settled([finding], tmp_path, now, write)

    off, on = idle_on(online=False), idle_on(online=True)
    assert kept(on, 0, write=False) == [] and not list(tmp_path.iterdir())
    assert kept(off, 0) == [off], "the owner is told at once"
    assert kept(on, 30) == [], "just back"
    assert kept(on, 91) == [on]
    assert kept(off, 120) == [off]
    assert kept(on, 150) == [], "off in between starts the hour again"
    assert kept(idle_on(online=True, hours=30), 300) == [], "another claim, another hour"
    other = tw.pr_trips("roguelike", [pr()], NOW)
    assert tw.settled(other, tmp_path, NOW) == other


def test_idle_collectors_reads_the_claims_off_origin(tmp_path, monkeypatch):
    devkit = tmp_path / "devkit"

    def git(where, *args):
        subprocess.run(["git", *args], cwd=where, check=True, capture_output=True)

    git(tmp_path, "init", "-q", "--bare", "origin.git")
    git(tmp_path, "init", "-q", "devkit")
    git(devkit, "remote", "add", "origin", (tmp_path / "origin.git").as_posix())
    assert tw.idle_collectors(devkit, NOW) is None, "no registry to read is no answer"
    declared = [tw.collectors_config.Collector("ibkr_trader", "app")]
    monkeypatch.setattr(tw.collectors_config, "declared", lambda _root: (declared, []))
    assert tw.idle_collectors(devkit, NOW) == [], "never claimed"
    jc = tw.job_claims
    old = (NOW - _dt.timedelta(hours=30)).timestamp()
    won = jc.claim(tw.sweep.git_for(devkit), "collector-ibkr_trader", jc.COLLECTOR, "pc-b", now=old)
    assert won.won
    off = json.dumps(
        {"Self": {"Online": True}, "Peer": {"k": {"HostName": "pc-b", "Online": False}}}
    )
    monkeypatch.setattr(tw.tailnet_peers, "status", lambda: off)
    [found] = tw.idle_collectors(devkit, NOW)
    assert found.off and "power on pc-b and let it rejoin" in found.detail
    trips = tw.tripped(tmp_path, [], tmp_path / "d.json", NOW, gh_answering([], []))
    assert tw.COLLECTORS in trips.read and len(trips.findings) == 1
    (tmp_path / "origin.git").rename(tmp_path / "away.git")
    assert tw.idle_collectors(devkit, NOW) is None, "origin unread retires nothing"


def test_a_collector_that_runs_again_is_retired_only_when_the_claims_were_read():
    [found] = tw.idle_trips(["ibkr_trader"], [claimed("ibkr_trader", 25)], NOW)
    row = Row("devkit", found.headline)
    assert tw.cleared(tw.Trips(read={"devkit"}), [row]) == []
    assert tw.cleared(tw.Trips(read={tw.COLLECTORS}), [row]) == [row]
    assert tw.cleared(tw.Trips(findings=[found], read={tw.COLLECTORS}), [row]) == []


class Row:
    def __init__(self, project: str, detail: str):
        self.fields = {"project": project, "detail": detail}


def test_cleared_retires_only_what_this_pass_could_judge_and_no_longer_trips():
    still = tw.pr_trips("roguelike", [pr()], NOW)[0]
    trips = tw.Trips(findings=[still], read={"roguelike", tw.SPIRAL})
    kept = Row("roguelike", still.headline)
    moved = Row("roguelike", "tripwire: roguelike #9 open past 12h -- x")
    unread = Row("data-lake", "tripwire: data-lake #124 open past 12h -- x")
    spiral = Row(
        "ibkr_trader", f"tripwire: {PROBLEM} sent 4+ fixers in 48h without going green -- x"
    )
    other = Row("roguelike", "stalled: blocking since x: roguelike adoption -- y")
    assert tw.cleared(trips, [kept, moved, unread, spiral, other]) == [moved, spiral]


def test_tripped_reads_the_wait_a_fixer_recorded(tmp_path, monkeypatch):
    (tmp_path / "d2-trader").mkdir()
    monkeypatch.setattr(tw, "_base", lambda project_dir: "main")
    path = tmp_path / "dispatch.json"
    key = "branch:d2-trader:0:s1:dig:dispatch"
    fix_ledger.record(path, key, "n", NOW, problem="branch:d2-trader:0:dig:dispatch")
    answers = gh_answering([], [run("failure", 9)])
    assert tw.tripped(tmp_path, ["d2-trader"], path, NOW, answers).findings
    assert fix_ledger.mark_waiting(path, key, SITE)
    assert tw.tripped(tmp_path, ["d2-trader"], path, NOW, answers).findings == []
    later = NOW + _dt.timedelta(hours=30)
    assert tw.tripped(tmp_path, ["d2-trader"], path, later, answers).findings
    holds = [
        {"when": later.isoformat(), "waiting": {"d2-trader origin/main": f"waits on {SITE}: x"}}
    ]
    assert not tw.tripped(tmp_path, ["d2-trader"], path, later, answers, history=holds).findings


def test_ledger_round_trip_counts_sends_under_one_problem(tmp_path):
    path = tmp_path / "dispatch.json"
    for sha in ("s1", "s2"):
        for _ in range(2):
            fix_ledger.record(path, f"red:p:0:{sha}:dig", "n", NOW, problem="red:p:0:dig")
    [found] = tw.spiral_trips(fix_ledger.read_ledger(path), NOW)
    assert found.project == "p"
