"""`scripts/fix_backlog.py`: the harness-defect ledger as one failure for the pass."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_backlog
import fix_checks
import fix_ledger
import fix_plan
import job_claims
import pytest
import sweep

REAL_SENDS = fix_backlog.sends


@pytest.fixture(autouse=True)
def every_row_sends(monkeypatch):
    """What becomes of a row that sends does not turn on its kind, so most tests here take
    whichever is shortest to write; `sends` itself is tested below."""
    monkeypatch.setattr(fix_backlog, "sends", lambda _item: True)


def row(event: str, fields: str) -> fix_backlog.triage.Item:
    item = fix_backlog.triage.parse_line(
        f"2026-12-28T06:00:00+00:00\tevent={event}\tagent=claude\thost=h\tproject=devkit\t{fields}"
    )
    assert item is not None
    return item


@pytest.mark.parametrize(
    ("event", "fields", "sent"),
    [
        ("fix-pass-finding", "detail=unsaved-tree: on h the session tree x holds edits", True),
        ("fix-pass-finding", "detail=pass-step-crashed: step 'send' raised OSError", True),
        ("fix-pass-finding", "detail=fixers-exhausted: radio main: 2 sessions left it red", True),
        ("fix-pass-finding", "detail=blind-evidence: radio main: names nothing", True),
        ("fix-pass-finding", "detail=fixer-blocked: radio: the fix is in devkit", True),
        ("fix-pass-finding", "detail=after-merge-failed: radio: task x failed", True),
        ("fix-pass-finding", "detail=dashboard-down: radio's dashboard does not start", True),
        ("scheduled-job-failed", "message=unattended task 'Scheduled: Ship' failed", True),
        ("scheduled-job-failed", "message=unattended task 'Scheduled: Reap Stale' failed", False),
        ("fix-pass-finding", "detail=check-reported: on h the acceptance check x failed", True),
        ("fix-pass-finding", "detail=tripwire: homelab #1 open past 4h", False),
        ("session-friction", "detail=poll: a session waited in a sleep", False),
        ("agent-report", "message=lint cannot pass on the pinned Node", False),
    ],
)
def test_only_lost_work_stopped_delivery_and_a_held_project_send_a_session(event, fields, sent):
    """The held projects were missed at first (#1422): a problem escalated to this session
    is held until its row is resolved, so with nobody sent it was held for good. So was a
    reported check until 2026-12-29: `acceptance.py` had stopped sending at it too."""
    assert REAL_SENDS(row(event, fields)) is sent


def test_a_row_that_sends_nobody_is_not_shown_to_the_session_either(monkeypatch, tmp_path):
    """Shown, a session sent at lost work would sweep the whole ledger as it always did."""
    monkeypatch.setattr(fix_backlog, "sends", REAL_SENDS)
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    shard = fix_backlog.triage.ledger_file(tmp_path)
    shard.parent.mkdir(parents=True)
    head = "2026-12-28T06:00:00+00:00\tevent={}\tagent=claude\thost=h\tproject=devkit\tdetail={}\n"
    noise = head.format("session-friction", "poll: a session waited in a sleep")
    shard.write_text(noise, encoding="utf-8")
    assert fix_backlog.ledger_failure(tmp_path, tmp_path / "ev", held=dict) is None
    lost = head.format("fix-pass-finding", "unsaved-tree: on h the session tree x holds edits")
    shard.write_text(noise + lost, encoding="utf-8")
    backlog = fix_backlog.ledger_failure(tmp_path, tmp_path / "ev", held=dict)
    assert backlog is not None and len(backlog.signature) == 1
    log = (Path(backlog.evidence) / "harness-triage.log").read_text(encoding="utf-8")
    assert "unsaved-tree" in log and "waited in a sleep" not in log


def test_the_backlog_becomes_one_failure_with_its_groups_as_evidence(monkeypatch, tmp_path):
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    lines = [
        "2026-09-18T06:02:17+00:00\tevent=scheduled-job-failed\tagent=claude\thost=h"
        "\tproject=devkit\tdetail=unattended task 'Scheduled: Devkit Release' failed",
        "2026-09-18T13:58:38+00:00\tevent=agent-report\tagent=claude\thost=h"
        "\tproject=carameli\tversion=7572259\tmessage=lint cannot pass on the pinned Node",
        "2026-09-18T14:58:38+00:00\tevent=agent-report\tagent=claude\thost=h"
        "\tproject=carameli\tversion=7572259\tmessage=lint cannot pass on the pinned Node",
    ]
    shard.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert backlog is not None
    assert (backlog.kind, backlog.project, backlog.base) == (fix_plan.LEDGER, "devkit", "main")
    assert len(backlog.signature) == 2, "two groups, not three lines"
    assert backlog.signature[0].startswith("agent-report carameli [")
    assert backlog.signature[0].endswith(" x2")
    assert len(backlog.sha) == fix_ledger.KEY_DIGEST
    log = Path(backlog.evidence) / "harness-triage.log"
    assert "Scheduled: Devkit Release" in log.read_text(encoding="utf-8")
    assert fix_plan.describe(backlog).startswith("2 open group(s) on the harness-defect ledger")


def test_a_recurrence_in_an_open_group_sends_no_second_session(monkeypatch, tmp_path):
    """Every scheduled job now files each failed run, and a 15-minute job failing all
    day is ~96 rows in one group. Keyed on every open id, each row changed the sha and
    sent a devkit session at a defect one already had (2026-10-03). Keyed on the groups,
    only a new group -- or a retired one -- is a new dispatch."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    row = "\tevent=scheduled-job-failed\tagent=claude\thost=h\tproject=devkit\tmessage=job failed"
    shard.write_text("2026-10-03T10:00:00+00:00" + row + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    first = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    with shard.open("a", encoding="utf-8") as handle:
        handle.write("2026-10-03T10:15:00+00:00" + row + "\n")
    again = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert first is not None and again is not None
    assert again.signature[0].endswith(" x2"), "the recurrence is still shown"
    assert again.sha == first.sha, "and sends nobody"
    other = "2026-10-03T10:30:00+00:00\tevent=agent-report\tagent=claude\thost=h\tproject=devkit\tmessage=m"
    with shard.open("a", encoding="utf-8") as handle:
        handle.write(other + "\n")
    newer = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert newer is not None and newer.sha != first.sha, "a new group is a new dispatch"


def test_a_retired_group_changes_the_key_and_an_empty_ledger_is_no_failure(monkeypatch, tmp_path):
    """The dispatch ledger keys on the sha, so a resolution -- or a new group -- is a new
    dispatch, and the same backlog twice is not."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    line = "2026-09-18T06:02:17+00:00\tevent=scheduled-job-failed\tagent=claude\thost=h\tproject=devkit\tdetail=x\n"
    shard.write_text(line, encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    first = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    again = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert first is not None and again is not None and first.sha == again.sha
    fix_backlog.triage.resolve(
        [first.signature[0].split("[")[1].split("]")[0]], "fixed", root=devkit
    )
    assert fix_backlog.ledger_failure(devkit, tmp_path / "ev") is None
    (tmp_path / "empty").mkdir()
    assert fix_backlog.ledger_failure(tmp_path / "empty", tmp_path / "ev") is None


def test_a_group_whose_fix_is_in_flight_is_shown_but_sends_no_session(monkeypatch, tmp_path):
    """d677ea57: #410's isolation-guard fix sat unmerged while the detector kept filing,
    and every new row changed the backlog's sha -- a devkit session each time, sent to
    re-prove a group whose fix was one merge away. Such a group is listed as pending and
    left out of the dispatch; alone, it is no failure at all."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    row = (
        "\tevent=session-friction\tagent=claude\thost=h\tproject=devkit\tdetail=isolation-guard: x"
    )
    first = "2026-09-26T21:00:00+00:00" + row
    ref = fix_backlog.triage.item_id(first)
    resolved = f"2026-09-26T21:10:00+00:00\tevent=triage-resolved\tref={ref}\tpr=410\tnote=n"
    again = "2026-09-26T23:00:00+00:00" + row
    shard.write_text("\n".join((first, resolved, again)) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    assert fix_backlog.ledger_failure(devkit, tmp_path / "ev", {ref: "410"}) is None
    other = "2026-09-26T23:30:00+00:00\tevent=agent-report\tagent=claude\thost=h\tproject=devkit\tmessage=m"
    with shard.open("a", encoding="utf-8") as handle:
        handle.write(other + "\n")
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev", {ref: "410"})
    assert backlog is not None and len(backlog.signature) == 1
    assert backlog.signature[0].startswith("agent-report devkit [")
    log = (Path(backlog.evidence) / "harness-triage.log").read_text(encoding="utf-8")
    assert "PENDING on 410" in log
    assert len(fix_backlog.ledger_failure(devkit, tmp_path / "ev").signature) == 2, "landed"


def test_a_group_awaiting_a_person_is_shown_but_sends_no_fixer(monkeypatch, tmp_path):
    """A step only the owner can take (`harness_triage.PERSON_ONLY`) sends no fixer: one
    could only re-check it and stop (aa6a9022, 28a97046)."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    step = fix_backlog.triage.PERSON_STEP
    hung = (
        "2026-10-13T06:01:04+00:00\tevent=scheduled-job-failed\tagent=claude\thost=h"
        "\tproject=devkit\tmessage=unattended task 'Scheduled: Collectors' failed"
        "\tcause=error: pc-b does not answer"
        f"\tsaid=error: pc-b does not answer -- {step} power on pc-b and let it rejoin the tailnet"
    )
    shard.write_text(hung + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    assert fix_backlog.ledger_failure(devkit, tmp_path / "ev") is None
    other = "2026-10-13T06:30:00+00:00\tevent=agent-report\tagent=claude\thost=h\tproject=devkit\tmessage=m"
    with shard.open("a", encoding="utf-8") as handle:
        handle.write(other + "\n")
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert backlog is not None and len(backlog.signature) == 1
    assert backlog.signature[0].startswith("agent-report devkit [")
    log = (Path(backlog.evidence) / "harness-triage.log").read_text(encoding="utf-8")
    assert "AWAITS A PERSON -- power on pc-b and let it rejoin the tailnet" in log


def overlap_row(host: str, stamp: str) -> str:
    return (
        f"{stamp}\tevent=fix-pass-finding\tagent=claude\thost={host}\tproject=devkit"
        "\tdetail=scheduled-job: devkit-machine-apps: a run was still going"
    )


def test_one_defect_on_two_pcs_is_one_cross_pc_claim():
    """The signature leaves the host out, so its claim must too: d11693af was filed on
    desktop-b9fc8vp and desktop-ml5f3pj a minute apart, and both sent a fixer (5ca4d1d2)."""
    here = fix_backlog.triage.parse_line(overlap_row("pc-a", "2026-12-19T10:03:42+00:00"))
    there = fix_backlog.triage.parse_line(overlap_row("pc-b", "2026-12-19T10:04:19+00:00"))
    assert here is not None and there is not None and here.id != there.id
    claim = fix_backlog.group_claim(here.signature)
    assert claim == fix_backlog.group_claim(there.signature)
    assert claim.startswith(fix_backlog.GROUP_CLAIM)
    other = fix_backlog.triage.parse_line(overlap_row("pc-a", "x").replace("going", "gone"))
    assert other is not None and fix_backlog.group_claim(other.signature) != claim


def test_a_group_another_pc_holds_is_shown_but_sends_nothing_here(monkeypatch, tmp_path):
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    row = overlap_row("pc-a", "2026-12-19T10:03:42+00:00")
    shard.write_text(row + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    item = fix_backlog.triage.parse_line(row)
    assert item is not None
    claim = fix_backlog.group_claim(item.signature)
    mine = fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=dict)
    assert mine is not None and mine.claims == (claim,)
    assert fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=lambda: {claim: "pc-b"}) is None
    other = "2026-12-19T10:30:00+00:00\tevent=agent-report\tagent=claude\thost=pc-a\tproject=devkit\tmessage=m"
    with shard.open("a", encoding="utf-8") as handle:
        handle.write(other + "\n")
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=lambda: {claim: "pc-b"})
    assert backlog is not None and len(backlog.signature) == len(backlog.claims) == 1
    assert backlog.signature[0].startswith("agent-report devkit [")
    assert backlog.sha != mine.sha
    log = (Path(backlog.evidence) / "harness-triage.log").read_text(encoding="utf-8")
    assert f"[{item.id}]" in log and "pc-b's fixer holds it" in log
    assert "devkit-machine-apps" in log
    assert fix_backlog.held_elsewhere([item], {}) == "", "nothing held, nothing said"
    no_artifact = fix_backlog.triage.groups([item])
    assert fix_backlog.copied_beside(no_artifact, devkit, tmp_path) == "", "no file, no line"
    asked: list[str] = []

    def held() -> dict[str, str]:
        asked.append("held")
        return {}

    assert fix_backlog.peer_groups([], devkit, held) == {}
    assert asked == [], "an empty backlog fetches no claim"


def check_row(ident: str) -> str:
    detail = fix_checks.Stuck("agent-terminal", ident, "it fell short", "").detail()
    return (
        "2026-12-28T06:05:35+00:00\tevent=fix-pass-finding\tagent=claude\thost=pc-a"
        f"\tproject=agent-terminal\tdetail={fix_checks.KIND}: {detail}"
    )


def test_a_check_a_robo_qa_holds_sends_no_fixer(monkeypatch, tmp_path):
    """63dde3f6: a QA session and a fixer rewrote `runtimes-stay-current` at once, since
    the group's claim was a digest the QA knew nothing of."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    shard.write_text(check_row("runtimes-stay-current") + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    claim = fix_checks.claim_of("agent-terminal", "runtimes-stay-current")
    assert claim.startswith(fix_backlog.GROUP_CLAIM), "or `peer_held` would not fetch it"
    sent = fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=dict)
    assert sent is not None and sent.claims == (claim,)
    held = lambda: {claim: "robo-qa@pc-a"}
    assert fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=held) is None


def test_a_session_is_told_what_another_pcs_fixer_is_at(monkeypatch, tmp_path):
    """a5061f2f: one PC's fixer was at the elevated worker's failure and another's at the
    check that measures it, under two claims, and neither was told of the other."""
    triage = fix_backlog.triage
    devkit = tmp_path / "devkit"
    shard = triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    shard.write_text(check_row("android-studio-replaced") + "\n", encoding="utf-8")
    failed = (
        "2026-12-28T16:20:00+00:00\tevent=scheduled-job-failed\tagent=claude\thost=pc-b"
        "\tproject=devkit\tmessage=upgrade-machine-apps failed"
        "\tcause=FAILED (still there) Google.AndroidStudio"
    )
    idle = failed.replace("upgrade-machine-apps", "some-other-job")
    peers = triage.peers_dir(devkit)
    assert peers is not None
    peers.mkdir(parents=True)
    (peers / "drains.json").write_text('{"harness-events-pc-b.log": true}', encoding="utf-8")
    mirror = peers / "harness-events-pc-b.log"
    mirror.write_text(f"{failed}\n{idle}\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    item = triage.parse_line(failed)
    assert item is not None
    reads: list[str] = []

    def held() -> dict[str, str]:
        reads.append("held")
        return {fix_backlog.group_claim(item.signature): "pc-b"}

    def log() -> str:
        sent = fix_backlog.ledger_failure(devkit, tmp_path / "ev", held=held)
        assert sent is not None and len(sent.signature) == 1, "the peer's row is not sent at"
        return (Path(sent.evidence) / "harness-triage.log").read_text(encoding="utf-8")

    said = log()
    assert reads == ["held"], "one fetch a pass"
    assert f"[{item.id}] pc-b: upgrade-machine-apps failed" in said
    assert "said: FAILED (still there) Google.AndroidStudio" in said
    assert "some-other-job" not in said, "nobody holds that one"
    assert "    resolved" not in said
    mirror.write_text(
        f"{failed}\n2026-12-28T17:32:42+00:00\tevent=triage-resolved\tagent=claude\thost=pc-b"
        f"\tref={item.id}\tpr=agent/fix-b\tnote=runs the uninstaller silently\n",
        encoding="utf-8",
    )
    assert "resolved, PR or branch agent/fix-b: runs the uninstaller silently" in log()


def test_nothing_held_elsewhere_reads_no_ledger():
    def rows() -> list[fix_backlog.triage.Item]:
        raise AssertionError("read for nothing")

    assert fix_backlog.at_work_elsewhere({}, rows) == ""
    item = fix_backlog.triage.parse_line(overlap_row("pc-b", "2026-12-19T10:03:42+00:00"))
    assert item is not None
    peers = {fix_backlog.group_claim(item.signature): "pc-b"}
    assert len(fix_backlog.held_lines("pc-b", item, [])) == 1, "no cause, no fix: one line"
    assert "pc-b: scheduled-job" in fix_backlog.at_work_elsewhere(peers, lambda: [item])
    assert fix_backlog.at_work_elsewhere(peers, lambda: [item], {item.signature}) == ""
    assert fix_backlog.at_work_elsewhere({"ledger-other": "pc-b"}, lambda: [item]) == ""


def test_a_group_of_two_checks_claims_both():
    """A signature is cut inside the check's name, so two checks can share a group."""
    rows = [fix_backlog.triage.parse_line(check_row(i)) for i in ("reaped-a", "reaped-b")]
    items = [row for row in rows if row is not None]
    assert fix_backlog.group_claims(items[0].signature, items) == (
        fix_checks.claim_of("agent-terminal", "reaped-a"),
        fix_checks.claim_of("agent-terminal", "reaped-b"),
    )


def test_this_machines_read_of_the_peers_claims_names_it(monkeypatch, tmp_path):
    seen: list[str] = []

    def peer_held(_git: object, host: str) -> dict[str, str]:
        seen.append(host)
        return {}

    monkeypatch.setattr(fix_backlog.triage.harness_events, "host_name", lambda: "pc-a")
    monkeypatch.setattr(fix_backlog, "peer_held", peer_held)
    assert fix_backlog.peer_held_here(tmp_path) == {}
    assert seen == ["pc-a"]


def git_in(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def test_peer_held_reads_each_live_group_claim_another_pc_holds(tmp_path):
    remote = tmp_path / "devkit.git"
    git_in(tmp_path, "init", "-q", "--bare", remote.name)
    trees = {}
    for host in ("pc-a", "pc-b"):
        tree = tmp_path / host
        tree.mkdir()
        git_in(tree, "init", "-q")
        git_in(tree, "remote", "add", "origin", remote.as_posix())
        trees[host] = sweep.git_for(tree)
    assert job_claims.claim(trees["pc-b"], "ledger-theirs", job_claims.HARNESS, "pc-b").won
    assert job_claims.claim(trees["pc-a"], "ledger-mine", job_claims.HARNESS, "pc-a").won
    assert job_claims.claim(trees["pc-b"], "harness", job_claims.HARNESS, "pc-b").won
    assert fix_backlog.peer_held(trees["pc-a"], "pc-a") == {"ledger-theirs": "pc-b"}
    later = time.time() + job_claims.ttl_of(job_claims.HARNESS).total_seconds() + 60
    assert fix_backlog.peer_held(trees["pc-a"], "pc-a", later) == {}, "a lapsed claim holds nothing"
    assert job_claims.release(trees["pc-b"], "ledger-theirs", "pc-b")
    assert fix_backlog.peer_held(trees["pc-a"], "pc-a") == {}, "a released one is pruned"
    assert fix_backlog.peer_held(sweep.git_for(tmp_path / "nowhere"), "pc-a") == {}


def failed_job_row(project: str, artifact: str, stamp: str = "2026-10-07T21:00:00+00:00") -> str:
    return (
        f"{stamp}\tevent=scheduled-job-failed\tagent=claude\thost=h\tproject={project}"
        f"\tartifact={artifact}\texit=1\tmessage=unattended task '{project}' failed"
    )


def test_a_failed_jobs_kept_output_rides_beside_the_backlog(monkeypatch, tmp_path):
    """8751095b: a scheduled job's group reached its session as the triage text alone; the
    failed run's `.failed.log`, which named the 240 s timeout, was found only by searching
    the devkit checkout's `logs/`. The copy is taken now, because the job's next failure
    rewrites the file, and the triage text names both the path and the copy."""
    devkit = tmp_path / "work" / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    (devkit / "logs" / "scheduled-reap-stale.failed.log").write_text(
        "timed out after 240 s\n", encoding="utf-8"
    )
    project = tmp_path / "work" / "social-scraper" / "logs"
    project.mkdir(parents=True)
    (project / "collector.failed.log").write_text("x: empty\n", encoding="utf-8")
    rows = [
        failed_job_row("devkit", "logs/scheduled-reap-stale.failed.log"),
        failed_job_row("social-scraper", "logs/collector.failed.log"),
        failed_job_row("devkit", "logs/gone.failed.log").replace("'devkit'", "'gone'"),
    ]
    shard.write_text("\n".join(rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert backlog is not None
    slot = Path(backlog.evidence)
    ids = {
        row.split("project=")[1].split("\t")[0] + row.split("artifact=")[1].split("\t")[0]: (
            fix_backlog.triage.item_id(row)
        )
        for row in rows
    }
    reap = ids["devkitlogs/scheduled-reap-stale.failed.log"]
    scraper = ids["social-scraperlogs/collector.failed.log"]
    assert (slot / f"{reap}-scheduled-reap-stale.failed.log").read_text(
        encoding="utf-8"
    ) == "timed out after 240 s\n"
    assert (slot / f"{scraper}-collector.failed.log").read_text(encoding="utf-8") == "x: empty\n"
    log = (slot / "harness-triage.log").read_text(encoding="utf-8")
    assert "artifact logs/scheduled-reap-stale.failed.log" in log
    assert f"[{reap}] {reap}-scheduled-reap-stale.failed.log <- " in log
    assert "gone.failed.log <-" not in log, "a file that is not there is not claimed"
    assert sorted(p.name for p in slot.iterdir()) == sorted(
        [
            "harness-triage.log",
            f"{reap}-scheduled-reap-stale.failed.log",
            f"{scraper}-collector.failed.log",
        ]
    )


def test_a_row_naming_no_artifact_adds_nothing_to_the_evidence(monkeypatch, tmp_path):
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    row = "2026-10-07T21:00:00+00:00\tevent=agent-report\tagent=claude\thost=h\tproject=devkit\tmessage=m"
    shard.write_text(row + "\n", encoding="utf-8")
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev")
    assert backlog is not None
    assert [p.name for p in Path(backlog.evidence).iterdir()] == ["harness-triage.log"]
    assert "copied beside" not in (Path(backlog.evidence) / "harness-triage.log").read_text(
        encoding="utf-8"
    )


def _local(stamp: str) -> str:
    """`stamp` (UTC ISO) as `log-wrap.py` writes `# when:`, in this machine's local time."""
    return fix_backlog._dt.datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def test_a_later_failures_copy_is_not_handed_over_as_this_groups(tmp_path):
    """96d2638e / e711daa0: a row naming the job's `.failed.log` was copied as its own
    evidence when the file held the job's newest failure, hours after the row was filed.
    A copy whose `# when:` is the row's is still taken."""
    devkit = tmp_path / "devkit"
    (devkit / "logs").mkdir(parents=True)
    kept = devkit / "logs" / "job.failed.log"
    kept.write_text(
        f"# source: x\n# task: Job\n# when: {_local('2026-10-08T16:30:33+00:00')}\n# exit: 2\nnewest\n",
        encoding="utf-8",
    )
    older = fix_backlog.triage.parse_line(
        failed_job_row("devkit", "logs/job.failed.log", "2026-10-08T15:24:18+00:00")
    )
    own = fix_backlog.triage.parse_line(
        failed_job_row("devkit", "logs/job.failed.log", "2026-10-08T16:30:34+00:00")
    )
    assert older is not None and own is not None

    line = fix_backlog.copy_artifact(older, devkit, tmp_path)
    assert "not copied: it holds the failure of" in line and "cause/said" in line
    assert not (tmp_path / f"{older.id}-job.failed.log").exists()
    assert "<-" in fix_backlog.copy_artifact(own, devkit, tmp_path)
    assert (tmp_path / f"{own.id}-job.failed.log").exists()


def test_an_artifact_with_no_stamp_is_not_judged(tmp_path):
    source = tmp_path / "plain.log"
    source.write_text("no header\n", encoding="utf-8")
    assert fix_backlog.later_failure(source, "2026-10-08T15:24:18+00:00") is None
    stamped = tmp_path / "bad.log"
    stamped.write_text("# when: yesterday\n", encoding="utf-8")
    assert fix_backlog.later_failure(stamped, "2026-10-08T15:24:18+00:00") is None
    assert fix_backlog.later_failure(source, "not a stamp") is None
    assert fix_backlog.later_failure(tmp_path / "missing.log", "2026-10-08T15:24:18") is None


def test_an_artifact_that_cannot_be_copied_is_said_not_raised(monkeypatch, tmp_path):
    devkit = tmp_path / "devkit"
    (devkit / "logs").mkdir(parents=True)
    (devkit / "logs" / "job.failed.log").write_text("boom\n", encoding="utf-8")
    item = fix_backlog.triage.parse_line(failed_job_row("devkit", "logs/job.failed.log"))
    assert item is not None

    def refuse(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(fix_backlog.shutil, "copyfile", refuse)
    line = fix_backlog.copy_artifact(item, devkit, tmp_path)
    assert line.startswith(f"[{item.id}] ") and "could not be copied: in use" in line


def test_an_absolute_artifact_is_read_where_it_says(tmp_path):
    kept = tmp_path / "elsewhere" / "run.log"
    kept.parent.mkdir()
    kept.write_text("r\n", encoding="utf-8")
    item = fix_backlog.triage.parse_line(failed_job_row("carameli", str(kept)))
    assert item is not None
    assert fix_backlog.artifact_path(item, tmp_path / "devkit") == kept


class _Done:
    def __init__(self, stdout: str, returncode: int = 0):
        self.stdout, self.returncode = stdout, returncode


def _gh_answering(answers: dict[tuple[str, str], _Done], asked: list):
    """A `gh_for` whose `gh pr list --head <branch>` answers per `(checkout, branch)`."""

    def gh_for(home):
        def gh(*args):
            branch = args[args.index("--head") + 1]
            asked.append((home.name, branch))
            return answers.get((home.name, branch), _Done("[]"))

        return gh

    return gh_for


def test_the_handed_backlog_names_the_open_pr_a_group_names(monkeypatch, tmp_path):
    """e3d8cb27: d32ffcc2 named `agent/fix-harness-ledger-1011-9`, whose #629 was open and
    red on its own diff; the session handed the group found that only after several calls."""
    devkit = tmp_path / "devkit"
    shard = fix_backlog.triage.ledger_file(devkit)
    shard.parent.mkdir(parents=True)
    shard.write_text(
        "2026-10-11T23:20:41+00:00\tevent=agent-report\tagent=claude\thost=h\tproject=devkit"
        "\tmessage=align_path_sources (agent/fix-harness-ledger-1011-9) closes one case\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        fix_backlog.tb, "detect_default_branch", lambda git, fallback="main": "main"
    )
    rollup = [{"conclusion": "FAILURE"}, {"conclusion": "SUCCESS"}]
    row = {
        "number": 629,
        "url": "https://github.com/o/devkit/pull/629",
        "statusCheckRollup": rollup,
    }
    asked: list = []
    gh_for = _gh_answering(
        {("devkit", "agent/fix-harness-ledger-1011-9"): _Done(json.dumps([row]))}, asked
    )
    backlog = fix_backlog.ledger_failure(devkit, tmp_path / "ev", gh_for=gh_for)
    assert backlog is not None
    text = (Path(backlog.evidence) / "harness-triage.log").read_text(encoding="utf-8")
    assert (
        "OPEN PR  #629 https://github.com/o/devkit/pull/629 -- its gate is red (1 failing) "
        "on agent/fix-harness-ledger-1011-9"
    ) in text
    assert asked == [("devkit", "agent/fix-harness-ledger-1011-9")], "asked once, found"


def test_open_prs_asks_the_groups_own_project_too_and_survives_a_gh_that_cannot_answer(tmp_path):
    devkit, carameli = tmp_path / "devkit", tmp_path / "carameli"
    devkit.mkdir()
    carameli.mkdir()
    rows = [
        "2026-10-11T10:00:00+00:00\tevent=agent-report\tproject=carameli\tmessage=on agent/x-1",
        "2026-10-11T10:00:01+00:00\tevent=agent-report\tproject=carameli\tmessage=on agent/gone",
        "2026-10-11T10:00:02+00:00\tevent=agent-report\tproject=carameli\tmessage=nothing named",
    ]
    grouped = fix_backlog.triage.groups(fix_backlog.triage.read_items("\n".join(rows)))
    asked: list = []
    answers = {
        ("carameli", "agent/x-1"): _Done(json.dumps([{"number": 7, "statusCheckRollup": []}])),
        ("devkit", "agent/gone"): _Done("", returncode=1),
        ("carameli", "agent/gone"): _Done("not json"),
    }
    found = fix_backlog.open_prs(devkit, grouped, _gh_answering(answers, asked))
    assert found == {"agent/x-1": "#7 -- no failing check"}
    assert ("carameli", "agent/x-1") in asked and ("devkit", "agent/x-1") in asked
    assert len(asked) == 4, "a backlog line naming no branch costs no gh call"


def test_open_pr_reads_nothing_out_of_an_answer_with_no_pr():
    assert fix_backlog.open_pr(lambda *a: _Done("[]"), "agent/x") == ""
    assert fix_backlog.open_pr(lambda *a: _Done('[{"url": "u"}]'), "agent/x") == ""
    assert fix_backlog.open_pr(lambda *a: _Done('{"number": 1}'), "agent/x") == ""

    def no_gh(*args):
        raise FileNotFoundError("gh")

    assert fix_backlog.open_pr(no_gh, "agent/x") == "", "a missing gh names no PR"
