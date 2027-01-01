"""`devkit_dashboard.py`: devkit's own dashboard, which replaced the taskbar tray.

What is pinned here is that **no verdict is made on the page**: a job's level comes from
`schedule_health`'s lines, a collector's from `collectors`, the fixers' from what the
pass wrote. The couplings that would otherwise rot silently -- the pass's spellings this
module copies rather than imports -- are each held to their source.
"""

from __future__ import annotations

import datetime as _dt
import http.client
import json
import re
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from support import load_script

dash = load_script("scripts/devkit_dashboard.py")
fix_cycle = load_script("scripts/fix_cycle.py")
fix_prompts = load_script("scripts/fix_prompts.py")
schedule_health = load_script("scripts/schedule_health.py")
triage = load_script("scripts/harness_triage.py")

NOW = _dt.datetime(2026, 11, 27, 18, 0, tzinfo=_dt.UTC)


SIGNED_IN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "email": "owner@example.com",
    "orgName": "Owner's Organization",
    "planTier": "max_5x",
    "loginExpiresAt": "2026-12-27T18:00:00.000Z",
}


@pytest.fixture(autouse=True)
def no_claude_cli(monkeypatch):
    """No test here starts the real Claude CLI: every snapshot reads this login instead."""
    monkeypatch.setattr(dash.claude_login, "cached_status", lambda: dict(SIGNED_IN))


# --- the spellings it copies ------------------------------------------------------------


def test_the_fixer_opening_and_closing_are_the_pass_role():
    """A fixer is recognised by its first prompt; a reworded `ROLE` would hide them all."""
    assert fix_prompts.ROLE.startswith(dash.ROLE_OPENING)
    assert fix_prompts.ROLE.endswith(dash.ROLE_CLOSING)


def test_the_pass_spellings_are_the_pass_own():
    assert dash.DISPATCH == fix_cycle.DISPATCH
    assert {dash.collectors.OK, dash.collectors.WARN, dash.collectors.FAIL} == set(dash.RANK)


def test_every_fail_marker_still_matches_something_schedule_health_can_say():
    source = Path(schedule_health.__file__).read_text(encoding="utf-8")
    for marker in dash.FAIL_MARKERS:
        assert marker in source, f"{marker!r} is gone from schedule_health.py"


def test_the_failed_task_pattern_reads_the_message_log_wrap_writes():
    lw = load_script("scripts/log-wrap.py")
    message = lw.failure_message("Scheduled: Collectors", True)
    assert dash.FAILED_TASK.search(message).group(1) == "Scheduled: Collectors"


def test_the_label_is_read_off_the_command_devkit_schtasks_registers():
    schtasks = load_script("scripts/devkit_schtasks.py")
    arguments = schtasks.logged("Scheduled: Reap Stale", "pythonw.exe", "x.py", "C:/devkit")
    assert dash.label_of(f"C:/py/pythonw.exe {arguments}") == "Scheduled: Reap Stale"
    assert dash.label_of("pythonw.exe tray.py") == ""


# --- reading ------------------------------------------------------------------------------


def test_read_jsonl_skips_what_is_not_an_object_line(tmp_path):
    path = tmp_path / "h.jsonl"
    path.write_text('{"a": 1}\nnot json\n[1]\n{"b": 2}\n', encoding="utf-8")
    assert dash.read_jsonl(path) == [{"a": 1}, {"b": 2}]
    assert dash.read_jsonl(tmp_path / "absent") == []


def test_a_stamp_is_utc_whatever_its_spelling():
    assert dash.parse_stamp("2026-11-27T10:00:00Z") == _dt.datetime(
        2026, 11, 27, 10, tzinfo=_dt.UTC
    )
    assert dash.parse_stamp("2026-11-27T10:00:00").tzinfo is not None
    assert dash.parse_stamp("junk") is None and dash.parse_stamp(None) is None


def test_the_day_axis_ends_today():
    axis = dash.day_axis(NOW, 3)
    assert axis == ["2026-11-25", "2026-11-26", "2026-11-27"]


def test_a_day_is_the_utc_date():
    late = _dt.datetime(2026, 11, 27, 23, 30, tzinfo=_dt.timezone(_dt.timedelta(hours=-5)))
    assert dash.day_of(late) == "2026-11-28"


# --- the fix pass -------------------------------------------------------------------------


def pass_row(when="2026-11-27T17:30:04+00:00", **fields):
    row = {"when": when, "mode": "dispatch", "harness": "clean", "sent": [], "waiting": {}}
    row.update({"working": [], "person": [], "owed": 0, **fields})
    return row


def test_no_history_says_no_pass_has_run():
    assert dash.fixers_verdict([]) == (dash.WARN, "no fix pass has run on this machine")


def test_a_red_harness_holds_sends_and_says_why():
    level, said = dash.fixers_verdict([pass_row(harness=["2 harness failure(s) open"])])
    assert level == dash.WARN and "2 harness failure(s) open" in said


def test_owed_with_nothing_sent_for_six_passes_is_amber_and_five_is_not():
    stuck = [pass_row(owed=1)] * dash.STUCK_PASSES
    assert dash.fixers_verdict(stuck)[0] == dash.WARN
    assert dash.fixers_verdict(stuck[1:])[0] == dash.OK


def test_a_fixer_at_work_or_a_reasoned_wait_is_not_stuck():
    for busy in ({"working": ["devkit x"]}, {"waiting": {"devkit #1": "held"}}):
        assert dash.fixers_verdict([pass_row(owed=1, **busy)] * dash.STUCK_PASSES)[0] == dash.OK


def test_history_written_before_the_owed_fields_is_never_judged_stuck():
    old = {"when": "2026-10-20T00:00:00+00:00", "mode": "dispatch", "harness": "clean"}
    assert dash.fixers_verdict([old] * dash.STUCK_PASSES) == (dash.OK, "clean")


def test_a_pass_that_sends_nothing_by_its_mode_says_so():
    assert dash.fixers_verdict([pass_row(mode="plan")]) == (
        dash.OK,
        "mode=plan: the pass sends nothing",
    )


def test_a_switched_off_fire_is_shown_and_keeps_what_the_last_real_pass_said_waits():
    real = pass_row(waiting={"devkit #1": "held"})
    off = {"when": "2026-11-27T17:45:00+00:00", "mode": "off"}
    view = dash.passes_view([real, off], NOW)
    assert (view["state"], view["last"]["mode"]) == (dash.OK, "off")
    assert view["waiting"] == {"devkit #1": "held"}
    assert dash.passes_view([off], NOW)["waiting"] == {}


LOGIN = "run `claude auth login` on this machine"


def owed_row(host, step=LOGIN, kind="fixer-login-refused", stamp="2026-11-27T10:00:00+00:00"):
    """A ledger line of `host`'s that awaits a person for `step`."""
    detail = f"{kind}: stopped -- {dash.harness_triage.PERSON_STEP} {step}"
    return f"{stamp}\tevent=fix-pass-finding\thost={host}\tproject=devkit\tdetail={detail}"


def resolved_row(item, host):
    return f"2026-11-27T12:00:00+00:00\tevent=triage-resolved\thost={host}\tref={item.id}\tnote=x"


def test_a_step_a_later_row_retired_is_gone_whatever_the_last_pass_wrote_down():
    """2026-12-31: alex-pc's pass had been off since 12-22, and its last one's step, a login
    taken 15 minutes after it, was still on the page."""
    [row] = items(owed_row("pc-a"))
    assert [s["step"] for s in dash.person_steps([row], "pc-a")] == [LOGIN]
    both = items(owed_row("pc-a"), resolved_row(row, "pc-b"))
    assert dash.person_steps(both, "pc-a") == []
    view = dash.passes_view([pass_row(person=[LOGIN])], NOW, person=dash.person_steps(both, "pc-a"))
    assert view["person"] == []


def test_a_pc_answers_for_its_own_rows_and_never_for_a_peers():
    rows = items(owed_row("pc-b"))
    assert dash.person_steps(rows, "pc-a") == []
    assert [s["step"] for s in dash.person_steps(rows, "pc-b")] == [LOGIN]


def test_groups_awaiting_one_step_are_one_step_that_counts_them():
    rows = items(owed_row("pc-a", kind="kind-a"), owed_row("pc-a", kind="kind-b"))
    [found] = dash.person_steps(rows, "pc-a")
    assert (found["step"], found["count"]) == (LOGIN, 2)
    assert found["then"].startswith("python scripts/harness_triage.py --resolve-like ")
    assert dash.person_steps([], "pc-a") == []


def test_only_a_pc_that_cannot_answer_is_spoken_for_by_the_copy_of_its_ledger():
    rows = items(owed_row("pc-b"), owed_row("pc-c"), owed_row("pc-d"), owed_row("pc-e"))
    others = {
        "pc-b": {"offline": True, "error": "offline on Tailscale"},
        "pc-c": {"snapshot": {"host": "pc-c"}, "error": "ssh exited 255"},
        "pc-d": {},
        "pc-e": {"error": "ssh exited 255"},
    }
    assert [(h, p["person"][0]["step"]) for h, p in dash.silent_steps(rows, others)] == [
        ("pc-b", LOGIN),
        ("pc-e", LOGIN),
    ]


def test_the_page_shows_each_pcs_live_steps_and_an_offline_pcs_from_its_copy(tmp_path, monkeypatch):
    monkeypatch.setenv(dash.harness_triage.harness_events.HOST_ENV, "pc-a")
    history = tmp_path / dash.FIX_HISTORY
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps(pass_row(person=["an old step"])) + "\n", encoding="utf-8")
    peers = dash.harness_triage.peers_dir(tmp_path)
    peers.mkdir(parents=True)
    for host in ("pc-b", "pc-c"):
        (peers / f"harness-events-{host}.log").write_text(owed_row(host) + "\n", encoding="utf-8")
    answered = {"host": "pc-c", "passes": dash.passes_view([pass_row()], NOW)}
    others = {"pc-b": {"offline": True, "error": "off"}, "pc-c": {"snapshot": answered}}
    state = dash.snapshot(tmp_path, NOW, skip=dash.SLOW, peers=lambda: others)
    assert [(s["step"], s["hosts"]) for s in state["passes"]["person"]] == [(LOGIN, ["pc-b"])]
    assert f"your step: {LOGIN}" in state["why"]


def test_a_pc_that_never_ran_a_pass_still_shows_its_step():
    step = {"step": LOGIN, "count": 1}
    snap = {"host": "pc-b", "jobs": [], "passes": dash.passes_view([], NOW, person=[step])}
    assert dash.machine_row("pc-b", False, snap, {})["why"] == [f"your step: {LOGIN}"]


def test_passes_are_counted_per_day_and_listed_newest_first():
    history = [
        pass_row("2026-11-26T10:00:00+00:00", sent=["a -- dispatch", "b -- upstream"], filed=1),
        pass_row("2026-11-27T10:00:00+00:00"),
        pass_row("2026-11-27T10:30:00+00:00", filed=2, backlog=3),
        pass_row("2026-10-01T10:00:00+00:00"),  # past the axis: in no day
    ]
    view = dash.passes_view(history, NOW, days=2)
    assert view["days"] == [
        {"day": "2026-11-26", "passes": 1, "sends": 2, "filed": 1},
        {"day": "2026-11-27", "passes": 2, "sends": 0, "filed": 2},
    ]
    assert view["recent"][0]["when"] == "2026-10-01T10:00:00+00:00"
    assert view["last_sent"] == "2026-11-26T10:00:00+00:00"
    assert view["state"] == dash.OK


def test_the_page_reads_the_line_the_pass_writes():
    account = fix_cycle.Account(
        fix_cycle.DISPATCH,
        fix_cycle.harness_state({}, True, []),
        sent=("devkit ledger -- upstream",),
        working=("devkit agent/fix-x",),
        owed=1,
    )
    row = json.loads(fix_cycle.history_line(account, NOW))
    view = dash.passes_view([row], NOW)
    assert view["last"]["sent"] == ["devkit ledger -- upstream"]
    assert view["last"]["working"] == 1 and view["last"]["owed"] == 1
    assert view["last"]["harness"] == []


# --- fixer sessions -----------------------------------------------------------------------


def transcript(
    prompt: str, *, cwd: str = r"C:\ws\devkit\.claude\worktrees\fix-x-1127"
) -> list[dict]:
    """A fixer's transcript as Claude Code writes it: the usage repeated per block."""
    usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 1000,
        "output_tokens": 50,
    }
    return [
        {"type": "custom-title", "customTitle": "devkit/fix-x-1127"},
        {
            "type": "user",
            "cwd": cwd,
            "gitBranch": "agent/fix-x-1127",
            "timestamp": "2026-11-27T10:00:00.000Z",
            "message": {"role": "user", "content": prompt},
        },
        {
            "type": "assistant",
            "requestId": "req1",
            "timestamp": "2026-11-27T10:01:00.000Z",
            "message": {
                "id": "m1",
                "model": "claude-opus-5-5",
                "usage": usage,
                "content": [{"type": "tool_use", "id": "t1"}],
            },
        },
        {
            "type": "assistant",
            "requestId": "req1",
            "message": {"id": "m1", "usage": usage, "content": [{"type": "tool_use", "id": "t2"}]},
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True}]
            },
        },
        {
            "type": "assistant",
            "requestId": "req2",
            "timestamp": "2026-11-27T10:30:00.000Z",
            "message": {"id": "m2", "usage": {**usage, "output_tokens": 7}, "content": []},
        },
    ]


def test_a_fixer_session_counts_each_response_once():
    found = dash.summarise(transcript(f"{fix_prompts.ROLE} Fix the red test in devkit."))
    assert (found["input"], found["cache_write"], found["cache_read"]) == (20, 200, 2000)
    assert found["output"] == 57 and found["responses"] == 2
    assert found["calls"] == 2 and found["failed_calls"] == 1
    assert found["minutes"] == 30.0 and found["started"] == "2026-11-27T10:00:00+00:00"
    assert (found["project"], found["tree"]) == ("devkit", "fix-x-1127")
    assert found["task"] == "Fix the red test in devkit."
    assert found["model"] == "claude-opus-5-5" and found["title"] == "devkit/fix-x-1127"


def test_a_session_that_is_no_fixer_is_none():
    assert dash.summarise(transcript("please add a button")) is None


def test_a_transcript_with_no_prompt_by_its_head_is_none():
    assert dash.summarise([{"type": "mode"}] * (dash.HEAD_RECORDS + 1)) is None
    assert dash.summarise([]) is None


def test_a_long_task_is_cut_with_a_mark():
    task = dash.task_of(f"{fix_prompts.ROLE} " + "x" * 400)
    assert len(task) == 241 and task.endswith("…")


@pytest.mark.parametrize(
    ("cwd", "place"),
    [
        (r"C:\ws\devkit\.claude\worktrees\fix-a", ("devkit", "fix-a")),
        ("/ws/carameli/.claude/worktrees/b/sub", ("carameli", "b")),
        (r"C:\ws\.worktrees\ibkr_trader--fix-c", ("ibkr_trader", "ibkr_trader--fix-c")),
        (r"C:\ws\d2-trader", ("d2-trader", "d2-trader")),
    ],
)
def test_the_place_is_the_checkout_a_tree_hangs_off(cwd, place):
    assert dash.place_of(cwd) == place


def write_transcript(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_a_transcript_is_read_again_only_once_it_changed(tmp_path):
    root = tmp_path / "projects"
    path = write_transcript(root / "slug" / "s1.jsonl", transcript(f"{fix_prompts.ROLE} Fix."))
    other = write_transcript(root / "slug" / "s2.jsonl", transcript("not a fixer"))
    cache = tmp_path / "cache.json"
    read = []

    def counting(p):
        read.append(p.name)
        return dash.read_session(p)

    first = dash.fixer_sessions(root, cache, _dt.datetime.now(_dt.UTC), read=counting)
    again = dash.fixer_sessions(root, cache, _dt.datetime.now(_dt.UTC), read=counting)
    assert [s["session"] for s in first] == ["s1"] and again == first
    assert sorted(read) == ["s1.jsonl", "s2.jsonl"], "the second read came from the cache"
    write_transcript(path, transcript(f"{fix_prompts.ROLE} Fix it again."))
    dash.fixer_sessions(root, cache, _dt.datetime.now(_dt.UTC), read=counting)
    assert read[-1] == "s1.jsonl" and other.name not in read[2:]


def test_a_transcript_past_the_window_is_not_read(tmp_path):
    root = tmp_path / "projects"
    write_transcript(root / "slug" / "s1.jsonl", transcript(f"{fix_prompts.ROLE} Fix."))
    later = _dt.datetime.now(_dt.UTC) + _dt.timedelta(days=dash.SESSION_WINDOW_DAYS + 1)
    assert dash.fixer_sessions(root, tmp_path / "c.json", later) == []
    assert dash.fixer_sessions(tmp_path / "absent", tmp_path / "c.json", later) == []


def test_a_session_is_credited_with_what_its_branch_resolved():
    session = {
        "tree": "fix-x-1127",
        "started": "2026-11-27T10:00:00+00:00",
        "output": 5,
        "input": 1,
        "cache_write": 2,
        "cache_read": 3,
    }
    resolutions = [{"pr": "agent/fix-x-1127-2"}, {"pr": "agent/other"}, {"pr": ""}]
    view = dash.sessions_view([session], resolutions, NOW)
    assert view["sessions"][0]["resolved"] == 1
    assert view["days"][-1] == {"day": "2026-11-27", "sessions": 1, "output": 5, "input": 6}


# --- the ledger ---------------------------------------------------------------------------


def items(*lines: str) -> list:
    return [triage.parse_line(line) for line in lines]


def test_issues_registered_and_resolved_are_counted_per_day():
    found = items(
        "2026-11-26T10:00:00+00:00\tevent=fix-pass-finding\tproject=devkit\tdetail=a",
        "2026-11-27T10:00:00+00:00\tevent=session-friction\tproject=devkit\tdetail=b",
    )
    found += items(
        f"2026-11-27T11:00:00+00:00\tevent=triage-resolved\tref={found[0].id}\tpr=agent/fix-a"
        "\tnote=fixed"
    )
    view = dash.ledger_view(found, NOW, days=2)
    assert view["days"] == [
        {"day": "2026-11-26", "registered": 1, "resolved": 0},
        {"day": "2026-11-27", "registered": 1, "resolved": 1},
    ]
    assert [row["detail"] for row in view["open"]] == ["b"]
    assert view["open_count"] == 1 and view["open_by_kind"] == {"session-friction": 1}
    assert view["resolved"][0]["pr"] == "agent/fix-a"
    assert [row["detail"] for row in view["registered"]] == ["b", "a"]


def test_a_job_failure_is_filed_under_its_label_with_whether_it_is_open():
    found = items(
        "2026-11-27T10:00:00+00:00\tevent=scheduled-job-failed\t"
        "message=unattended task 'Scheduled: Prune' failed\tcause=disk full",
        "2026-11-27T10:05:00+00:00\tevent=session-friction\tdetail=x",
    )
    found += items(f"2026-11-27T11:00:00+00:00\tevent=triage-resolved\tref={found[0].id}")
    failures = dash.job_failures(found)
    assert list(failures) == ["Scheduled: Prune"]
    assert failures["Scheduled: Prune"][0]["cause"] == "disk full"
    assert failures["Scheduled: Prune"][0]["open"] is False


# --- scheduled jobs -----------------------------------------------------------------------


def test_a_line_names_its_job_and_says_how_loud_it_is():
    known = frozenset({"social-scraper"})
    assert dash.named_in("devkit-a: last run failed (exit 2) at 04:45", known) == "devkit-a"
    assert dash.named_in("social-scraper: disabled", known) == "social-scraper"
    assert dash.named_in("something else: happened", known) == ""
    assert dash.severity("devkit-a: last run failed (exit 1)") == dash.FAIL
    assert dash.severity("devkit-a: has not run since 04:30 (3 intervals ago)") == dash.WARN


def test_a_job_keeps_its_worst_line():
    worst = dash.verdicts(
        ["devkit-a: has not run since x", "devkit-a: last run failed (exit 1)"], frozenset()
    )
    assert worst == {"devkit-a": (dash.FAIL, "last run failed (exit 1)")}


def job(name, command="", **fields):
    return schedule_health.Job(name, fields.pop("enabled", True), 0, command=command, **fields)


def test_every_job_is_shown_joined_to_its_runs_and_failures():
    command = 'pythonw.exe "C:/d/scripts/log-wrap.py" --always "Scheduled: A" -- "python.exe" a.py'
    runs = [
        {"task": "Scheduled: A", "started": f"2026-11-27T0{n}:00:00+00:00", "seconds": n, "exit": 0}
        for n in range(1, 4)
    ] + [{"task": "Other", "seconds": 9}]
    failures = {"Scheduled: A": [{"when": "2026-11-26T00:00:00+00:00", "open": True}]}
    machine = dash.Machine(
        [
            job(
                "devkit-a",
                command,
                last_run=_dt.datetime(2026, 11, 27, 3),
                next_run=_dt.datetime(2026, 11, 27, 3, 15),
            ),
            job("devkit-b"),
            job("devkit-off"),
        ],
        ["devkit-b: last run failed (exit 1)"],
        frozenset({"devkit-off"}),
    )
    found = dash.jobs_view(machine, runs, failures, NOW)
    assert [(j["name"], j["state"]) for j in found] == [
        ("devkit-b", dash.FAIL),
        ("devkit-a", dash.OK),
        ("devkit-off", dash.OK),
    ]
    a = found[1]
    assert [r["seconds"] for r in a["runs"]] == [3, 2, 1], "newest first, its own runs only"
    assert a["median_seconds"] == 2 and a["every_minutes"] == 15 and a["label"] == "Scheduled: A"
    assert a["failures_7d"] == 1 and a["open_failures"] == 1
    assert a["artifact"] == ""
    assert found[2]["detail"] == "off on purpose (harness-switch)"


def test_a_job_view_counts_only_this_week_s_failures():
    failures = [
        {"when": "2026-11-01T00:00:00+00:00", "open": True},
        {"when": "2026-11-27T00:00:00+00:00", "open": False},
    ]
    view = dash.job_view(job("devkit-a", enabled=False), (dash.FAIL, "x"), [], failures, NOW)
    assert (view["failures_7d"], view["open_failures"]) == (1, 1)
    assert view["last_failure"] == failures[-1] and view["enabled"] is False
    assert view["every_minutes"] is None and view["median_seconds"] == 0.0
    assert (view["kind"], view["name"]) == ("job", "devkit-a")


def test_scheduler_fields_are_what_the_scheduler_says_of_a_job():
    command = 'pythonw.exe log-wrap.py --always "Scheduled: A" -- a.py'
    fields = dash.scheduler_fields(job("devkit-a", command, last_run=_dt.datetime(2026, 11, 27, 3)))
    assert fields["last_run"] == "2026-11-27T03:00:00" and fields["next_run"] == ""
    assert fields["label"] == "Scheduled: A" and fields["enabled"] is True
    assert fields["every_minutes"] is None


def test_collectors_ride_along_under_their_own_names():
    tasks = {"social-scraper": "logs/collectors/social-scraper.log", "gone": "logs/x.log"}
    machine = dash.Machine(
        [job("social-scraper")],
        [],
        tasks=tasks,
        collector_rows=[("collector: ibkr_trader", dash.WARN, "starting")],
    )
    found = dash.jobs_view(machine, [], {}, NOW)
    by_name = {j["name"]: j for j in found}
    assert by_name["collector: gone"]["state"] == dash.FAIL
    assert by_name["collector: social-scraper"]["artifact"] == tasks["social-scraper"]
    assert by_name["collector: social-scraper"]["kind"] == "collector"
    assert by_name["collector: ibkr_trader"]["detail"] == "starting"
    assert found[0]["name"] == "collector: gone"
    assert dash.collector_row("x", dash.OK, "")["artifact"] == dash.collectors.ARTIFACT.as_posix()


def test_a_count_is_an_int_and_never_a_bool():
    assert dash.count({"a": 3, "b": True, "c": "4"}, "a") == 3
    assert dash.count({"b": True}, "b") == 0 and dash.count({}, "x") == 0


def test_the_harness_reasons_are_a_list_whatever_the_line_wrote():
    assert dash.harness_reasons({"harness": "clean"}) == []
    assert dash.harness_reasons({}) == []
    assert dash.harness_reasons({"harness": ["a", "b"]}) == ["a", "b"]
    assert dash.harness_reasons({"harness": "red"}) == ["red"]
    assert dash.pass_row({"harness": []})["harness"] == []


def test_a_tally_keeps_the_last_copy_of_a_response_and_the_first_cwd():
    tally = dash.Tally()
    tally.note({"cwd": "a", "timestamp": "2026-11-27T10:00:00Z"})
    tally.note({"cwd": "b", "timestamp": "2026-11-27T10:05:00Z"})
    assert tally.info["cwd"] == "a" and tally.info["last"] == "2026-11-27T10:05:00Z"
    row = {"type": "assistant", "requestId": "r"}
    tally.take(row, {"usage": {"output_tokens": 1}})
    tally.take(row, {"usage": {"output_tokens": 4}})
    assert tally.total("output_tokens") == 4
    assert tally.session("x")["responses"] == 1


def test_a_tally_answer_keeps_the_model_usage_and_tool_calls():
    tally = dash.Tally()
    blocks = [{"type": "tool_use", "id": "t1"}, {"type": "text", "text": "hi"}]
    tally.answer({"requestId": ""}, {"id": "m1", "model": "opus", "usage": {}}, blocks)
    assert tally.info["model"] == "opus" and set(tally.usage) == {"m1"}
    assert tally.calls == {"t1"}
    tally.take({"type": "user"}, {"content": [{"type": "tool_result", "is_error": True}]})
    tally.take({"type": "user"}, {"content": "a plain prompt"})
    assert tally.failed == 1


# --- the page -----------------------------------------------------------------------------


def test_the_page_is_as_red_as_its_worst_part():
    assert dash.overall({}) == dash.OK
    assert dash.overall({"jobs": [{"state": dash.WARN}], "passes": {"state": dash.OK}}) == dash.WARN
    assert dash.overall({"jobs": [], "passes": {"state": dash.OK, "person": [{}]}}) == dash.FAIL
    assert dash.overall({"jobs": {"error": "x"}, "passes": {"error": "y"}}) == dash.OK


def test_a_section_that_cannot_be_read_says_so_and_spares_the_rest():
    def broken():
        raise OSError("no scheduler")

    assert dash._section(broken) == {"error": "OSError: no scheduler"}
    assert dash._section(lambda: [1]) == [1]


def test_a_bug_in_a_section_is_raised_not_shown_as_an_unreadable_source():
    """`SECTION_ERRORS` is what a source can raise; anything else is this module's bug."""

    def buggy():
        raise ZeroDivisionError("oops")

    assert OSError in dash.SECTION_ERRORS and ZeroDivisionError not in dash.SECTION_ERRORS
    with pytest.raises(ZeroDivisionError):
        dash._section(buggy)


def test_the_snapshot_assembles_every_section(tmp_path, monkeypatch):
    history = tmp_path / dash.FIX_HISTORY
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps(pass_row()) + "\n", encoding="utf-8")
    monkeypatch.setattr(dash, "CLAUDE_PROJECTS", tmp_path / "none")
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    monkeypatch.setattr(dash.collectors, "scheduled_tasks", lambda root: {})
    monkeypatch.setattr(dash.collectors, "status_rows", lambda root: [])
    monkeypatch.setattr(dash.schedule_health, "query", lambda also=frozenset(): [job("devkit-a")])
    monkeypatch.setattr(dash.schedule_health, "stood_down", lambda: frozenset())
    monkeypatch.setattr(dash.schedule_health, "awake_local", lambda: None)
    monkeypatch.setattr(dash.schedule_health, "problems", lambda *a, **k: [])
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path))
    state = dash.snapshot(tmp_path, NOW)
    assert state["overall"] == dash.OK and state["generated"] == "2026-11-27T18:00:00+00:00"
    assert state["collectors"]["collectors"] == [] and state["collectors"]["blind"] == []
    assert state["assignment"] == {state["machines"][0]["host"]: {}}, "this PC runs none"
    assert [j["name"] for j in state["jobs"]] == ["devkit-a"]
    assert state["passes"]["last"]["mode"] == "dispatch"
    assert state["fixers"]["sessions"] == [] and state["ledger"]["open_count"] == 0
    assert state["dashboards"]["dashboards"] == [], "no projects.toml here: none declared"
    assert state["qa"] == {"projects": [], "reports": []}, "no project QA'd here yet"
    assert state["changes"]["changes"] == [] and state["changes"]["attention"] == 0, "no trail yet"
    json.dumps(state)  # what the page is handed must serialise


def test_the_change_trail_is_joined_from_every_pc_that_sent_one(tmp_path, monkeypatch):
    """Each PC's trail holds only what it ran, so the page is handed every PC's; the
    packed form itself never reaches the page."""
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    handed = {}
    trail = {"projects": ["p"], "changes": [], "attention": 1}
    monkeypatch.setattr(
        dash.change_fleet, "view", lambda root, now, trails: handed.update(trails) or trail
    )
    slow = frozenset({"fixers", "jobs"})
    assert "changes" not in dash.machine_snapshot(tmp_path, NOW, skip=slow)
    peers = {
        "pc-b": {"snapshot": {**machine("pc-b"), "trail": "PACKED"}},
        "pc-c": {"error": "ssh exited 255"},
    }
    state = dash.snapshot(tmp_path, NOW, skip=slow, peers=lambda: peers)
    assert handed == {"pc-b": "PACKED", "pc-c": None} and "PACKED" not in json.dumps(state)
    assert state["changes"] == trail and state["overall"] == dash.WARN
    assert dash.snapshot(tmp_path, NOW, skip=dash.SLOW, peers=lambda: {})["changes"] == dash.PENDING


def test_a_robo_qa_report_asks_for_attention_and_its_tab_is_drawn():
    """A batch that failed QA twice waits for a person on the page, not in a log."""
    quiet = {"jobs": [], "qa": {"projects": [], "reports": []}}
    assert dash.overall(quiet) == dash.OK
    loud = {"jobs": [], "qa": {"projects": [], "reports": [{"project": "tvshell"}]}}
    assert dash.overall(loud) == dash.WARN
    text = dash.PAGE.read_text(encoding="utf-8")
    assert 'data-view="qa"' in text and "renderQa(s)" in text


def test_a_flagged_change_asks_for_attention_and_the_trail_is_drawn_once_read():
    """A revert never relanded or a PR lost unmerged waits for the owner on the page."""
    assert "changes" in dash.SLOW, "every project's trail is read by the worker, not the quick read"
    quiet = {"jobs": [], "changes": {"changes": [], "attention": 0}}
    assert dash.overall(quiet) == dash.OK
    assert dash.overall({"jobs": [], "changes": dict(dash.PENDING)}) == dash.OK
    assert dash.overall({"jobs": [], "changes": {"changes": [], "attention": 2}}) == dash.WARN
    text = dash.PAGE.read_text(encoding="utf-8")
    nav = text.split('<nav class="views"', 1)[1].split("</nav>", 1)[0]
    assert nav.index('data-view="changes"') < nav.index('data-view="fixers"'), "second tab"
    assert "renderChanges(s)" in text and "Technical details" in text
    assert '"Medium"' not in text and "c.flags[0].text" in text, "words come from change_log"


def test_a_request_never_reads_it_only_hands_over_the_last_read():
    reads = []
    state = dash.State(
        lambda: reads.append(1) or {"n": len(reads)}, ttl=3600, quick=lambda: {"q": 1}
    )
    state.prime()
    assert state.get() == {"q": 1} and state.get() == {"q": 1} and reads == []
    state.read_once()
    assert state.get() == {"n": 1} and state.get() == {"n": 1} and reads == [1]


def test_the_worker_reads_at_once_and_again_when_asked():
    reads = []
    asked = threading.Event()

    def read():
        reads.append(1)
        if len(reads) == 2:
            asked.set()
        return {"n": len(reads)}

    state = dash.State(read, ttl=3600, quick=lambda: {"q": 1})
    state.prime()
    state.start()
    deadline = time.monotonic() + 5
    while state.get() == {"q": 1} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state.get() == {"n": 1}, "the first full read starts with the worker"
    state.refresh()
    assert asked.wait(5), "refresh wakes the worker before its ttl"


def test_a_full_read_under_way_does_not_hold_a_request():
    gate = threading.Event()
    state = dash.State(lambda: gate.wait(5) and {"full": 1}, ttl=3600, quick=lambda: {"q": 1})
    state.prime()
    state.start()
    assert state.get() == {"q": 1}, "answered while the full read is still running"
    gate.set()
    deadline = time.monotonic() + 5
    while state.get() != {"full": 1} and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state.get() == {"full": 1}


def wait_for(state, expected):
    deadline = time.monotonic() + 5
    while state.get() != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state.get() == expected


def test_early_answers_are_drawn_while_the_first_full_read_runs_and_never_after():
    gate, asked = threading.Event(), []
    state = dash.State(
        lambda: gate.wait(10) and {"full": 1},
        ttl=3600,
        quick=lambda: {"q": 1},
        early=lambda: asked.append(1) or {"early": len(asked)},
    )
    state.prime()
    state.start()
    wait_for(state, {"early": 1})
    state.refresh()
    wait_for(state, {"early": 2})
    gate.set()
    wait_for(state, {"full": 1})
    state.read_early()
    assert state.get() == {"full": 1}, "an early read that ends late replaces nothing"


def test_the_served_page_shows_this_pcs_login_while_its_scheduler_is_slow(monkeypatch, tmp_path):
    """2026-12-28: a page opened by a deploy still said "reading…" for the login of the PC
    that served it over a minute on, behind that PC's own scheduler query."""
    gate = threading.Event()
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    monkeypatch.setattr(dash, "_jobs", lambda *_: gate.wait(10) and [])
    monkeypatch.setattr(dash.change_fleet, "view", lambda *_: {})
    monkeypatch.setattr(dash, "fixer_sessions", lambda *_: [])
    monkeypatch.setattr(dash.claude_login, "view", lambda now: {"state": "ok", "logged_in": True})
    peers = dash.Fleet(tmp_path)
    state = dash.served_state(peers, tmp_path)
    state.prime()
    assert "logged_in" not in state.get()["logins"]["hosts"][0]
    state.start()
    try:
        deadline = time.monotonic() + 5
        rows: list[dict] = []
        while not any(row.get("logged_in") for row in rows) and time.monotonic() < deadline:
            time.sleep(0.01)
            rows = state.get()["logins"]["hosts"]
        assert [row["status"] for row in rows] == ["signed in"]
        assert state.get()["jobs"] == dash.PENDING, "the scheduler had not answered yet"
        # A peer's first answer is drawn then too, not behind this PC's scheduler.
        peers.record("pc-b", {"snapshot": {**machine("pc-b"), "logins": {"state": "ok"}}})
        peers.heard()
        while len(state.get()["logins"]["hosts"]) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(state.get()["logins"]["hosts"]) == 2
    finally:
        gate.set()


def test_a_read_that_raises_keeps_the_last_state_and_says_why():
    answers = iter([{"n": 1}, RuntimeError("scheduler gone"), {"n": 3}])

    def read():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    state = dash.State(read, ttl=3600)
    state.read_once()
    with pytest.raises(RuntimeError, match="scheduler gone"):
        state.read_once()
    assert state.get() == {"n": 1, "worker_error": "RuntimeError: scheduler gone"}
    state.read_once()
    assert state.get() == {"n": 3}, "a good read clears it"


def test_a_read_that_raises_is_logged_and_the_worker_reads_on(monkeypatch):
    """`read_once` re-raises so the traceback is logged; the worker survives it because
    each read runs on a thread of its own."""
    answers = iter([RuntimeError("scheduler gone"), {"n": 2}])
    second = threading.Event()

    def read():
        answer = next(answers, {"n": 2})
        if isinstance(answer, Exception):
            raise answer
        state.ttl = 3600  # park the worker once the test has what it needs
        second.set()
        return answer

    logged: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: logged.append(args.exc_value))
    state = dash.State(read, ttl=0.01)
    state.start()
    assert second.wait(10), "the worker stopped reading after a read raised"
    assert [type(e) for e in logged] == [RuntimeError]


def test_a_quick_snapshot_leaves_the_slow_sections_pending(tmp_path, monkeypatch):
    # A pass on record, or the empty history is itself a warning and `overall` reads it.
    history = tmp_path / dash.FIX_HISTORY
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps(pass_row()) + "\n", encoding="utf-8")
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])

    def slow(*_args, **_kwargs):
        raise AssertionError("a quick read must not touch a slow section")

    monkeypatch.setattr(dash, "fixer_sessions", slow)
    monkeypatch.setattr(dash, "_jobs", slow)
    state = dash.snapshot(tmp_path, NOW, skip=dash.SLOW)
    assert state["partial"] is True
    assert state["fixers"] == dash.PENDING and state["jobs"] == dash.PENDING
    assert state["ledger"]["open_count"] == 0 and "error" not in state["passes"]
    assert state["overall"] == dash.OK
    json.dumps(state)


def test_quick_snapshot_is_the_snapshot_without_its_slow_sections(monkeypatch):
    calls = []
    monkeypatch.setattr(dash, "snapshot", lambda **kwargs: calls.append(kwargs) or {"q": 1})
    assert dash.quick_snapshot() == {"q": 1}
    assert calls == [{"skip": dash.SLOW}]


def test_the_page_asks_again_while_the_state_is_partial_and_marks_what_is_pending():
    text = dash.PAGE.read_text(encoding="utf-8")
    loader = text.split("async function load()", 1)[1].split("\n}\n", 1)[0]
    assert "s.partial" in loader and "render(s)" in loader
    refresh = text.split("async function refresh()", 1)[1].split("\n}\n", 1)[0]
    assert "?fresh=1" in refresh and "generated !== before" in refresh
    assert "pendingOf(s.jobs)" in text and "pendingOf(f)" in text
    assert "?quick=1" not in text, "the server no longer reads per request; nothing to ask for"


def primed(read):
    state = dash.State(read)
    state.prime()
    return state


def test_the_server_serves_the_page_the_state_and_nothing_else(tmp_path):
    page = tmp_path / "page.html"
    page.write_text("<!doctype html><title>devkit</title>", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), dash.handler(primed(lambda: {"ok": 1}), page))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        answers = {}
        for path in ("/", "/api/state", "/healthz", "/nope"):
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=5
            )
            connection.request("GET", path)
            response = connection.getresponse()
            answers[path] = (response.status, response.read())
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
    assert answers["/"][0] == 200 and b"devkit" in answers["/"][1]
    assert json.loads(answers["/api/state"][1]) == {"ok": 1, "controls": []}
    assert answers["/healthz"] == (200, b"ok")
    assert answers["/nope"][0] == 404


def test_the_page_it_serves_is_there_and_asks_for_the_state():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert "/api/state" in text and text.startswith("<!doctype html>")


def test_the_parent_is_watched_only_where_no_job_object_ends_the_child(monkeypatch):
    """On Windows the gateway's job object ends the dashboard with it; elsewhere an
    orphan is re-parented, and a dashboard nobody forwards to must not hold its port."""
    started = []

    class Thread:
        def __init__(self, target, daemon):
            started.append(daemon)

        def start(self):
            started.append("started")

    monkeypatch.setattr(dash.threading, "Thread", Thread)
    monkeypatch.setattr(dash.os, "name", "nt")
    dash.watch_parent()
    assert started == []
    monkeypatch.setattr(dash.os, "name", "posix")
    monkeypatch.setattr(dash.os, "getppid", lambda: 1234, raising=False)
    dash.watch_parent()
    assert started == [True, "started"]


def test_every_table_keeps_its_header_on_screen():
    """The header sticks through `.tablewrap`, so a table outside one scrolls its column
    names away. `checks/table_headers_stay.py` sees it work, in a browser."""
    text = dash.PAGE.read_text(encoding="utf-8")
    markup = text.split("<main>", 1)[1].split("</main>", 1)[0]
    assert markup.count("<table ") == len(
        re.findall(r'<div class="tablewrap"[^>]*><table ', markup)
    )
    rules = dict(re.findall(r"^(\.tablewrap[^{]*) \{([^}]*)\}", text, re.MULTILINE))
    assert "position: sticky" in rules[".tablewrap > table > thead th"]
    # `auto` or `hidden` on the box would make it, not the page, what the header sticks to.
    assert "overflow: clip" in rules[".tablewrap"]


def test_every_tab_has_its_section_and_every_section_its_tab():
    """A tab with no section shows an empty page; a section with no tab is unreachable."""
    text = dash.PAGE.read_text(encoding="utf-8")
    nav = text.split('<nav class="views"', 1)[1].split("</nav>", 1)[0]
    tabs = re.findall(r'data-view="([^"]+)"', nav)
    sections = re.findall(r'<section data-view="([^"]+)"', text)
    assert tabs and sorted(tabs) == sorted(sections)
    assert "dashboards" in tabs


def test_the_refresh_button_says_it_is_working_and_asks_for_a_fresh_read():
    """A fresh read takes seconds; a button that showed nothing read as broken. The
    request asks the worker for a read (`?fresh=1`) and the page waits for one whose
    `generated` moved, rather than holding a request open while it computes."""
    text = dash.PAGE.read_text(encoding="utf-8")
    handler = text.split('$("refresh").onclick', 1)[1].split("};", 1)[0]
    assert "await refresh()" in handler and "disabled = true" in handler
    assert "Refreshing" in handler
    fresh = text.split("async function refresh()", 1)[1].split("\n}\n", 1)[0]
    assert "?fresh=1" in fresh and "generated" in fresh


# --- the other dashboards -----------------------------------------------------------------


def dashboard(project, **fields):
    fields.setdefault("port", 9000 + len(project))
    fields.setdefault("command", ("{python}", "x.py", "--port", "{port}"))
    return dash.dashboards.Dashboard(project=project, **fields)


def test_every_declared_dashboard_is_listed_with_what_the_gateway_says():
    declared = [
        dashboard("devkit", port=8790),
        dashboard("alpha"),
        dashboard("beta", command=(), service="app", backend_port=18010),
        dashboard("gamma"),
        dashboard("delta"),
    ]
    state = {
        "dashboards": {
            "devkit": {"awake": True, "listening": True, "error": ""},
            "alpha": {"awake": False, "listening": True, "error": ""},
            "beta": {"awake": False, "listening": True, "error": "port 8010 is taken"},
            "gamma": {"awake": False, "listening": False, "error": ""},
        }
    }
    view = dash.dashboards_view(declared, ["x: bad entry"], state)
    rows = {r["project"]: r for r in view["dashboards"]}
    assert [r["project"] for r in view["dashboards"]] == [d.project for d in declared]
    assert rows["devkit"]["own"] and not rows["alpha"]["own"]
    assert rows["devkit"]["url"] == "http://127.0.0.1:8790/" and rows["devkit"]["awake"]
    assert (rows["alpha"]["state"], rows["alpha"]["awake"]) == (dash.OK, False)
    assert rows["beta"]["state"] == dash.FAIL and "taken" in rows["beta"]["detail"]
    assert rows["beta"]["kind"] == "container" and rows["alpha"]["kind"] == "host"
    assert rows["gamma"]["state"] == dash.WARN
    assert rows["delta"]["state"] == dash.WARN, "a dashboard no gateway has served"
    assert view["notes"] == ["x: bad entry"]


def test_a_state_file_of_the_wrong_shape_reads_as_no_gateway():
    for state in ({}, {"dashboards": []}, {"dashboards": {"alpha": "up"}}):
        row = dash.dashboards_view([dashboard("alpha")], [], state)["dashboards"][0]
        assert row["state"] == dash.WARN and row["awake"] is False


def test_the_dashboards_are_read_off_the_registry_the_gateway_serves(tmp_path):
    """A new `devkit.dashboards` entry is on the page with nothing else edited."""
    (tmp_path / "projects.toml").write_text(
        '[settings."devkit.dashboards".newproj]\n'
        'command = ["{python}", "serve.py", "--port", "{port}"]\nport = 8123\n',
        encoding="utf-8",
    )
    state = tmp_path / dash.dashboards.STATE
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"dashboards": {"newproj": {"listening": True}}}), "utf-8")
    view = dash._dashboards(tmp_path)
    assert [(r["project"], r["url"], r["state"]) for r in view["dashboards"]] == [
        ("newproj", "http://127.0.0.1:8123/", dash.OK)
    ]


def test_this_page_is_the_registry_entry_it_calls_its_own():
    found, _notes = dash.dashboards.declared(dash.REPO_ROOT)
    own = [d for d in found if d.project == dash.OWN_DASHBOARD]
    assert own and any("devkit_dashboard.py" in part for part in own[0].command)


def test_once_prints_the_state_as_json(monkeypatch, capsys):
    monkeypatch.setattr(dash, "snapshot", lambda: {"overall": "ok"})
    assert dash.main(["--once"]) == 0
    assert json.loads(capsys.readouterr().out) == {"overall": "ok"}


@pytest.mark.parametrize(
    ("row", "said"),
    [
        (None, (dash.WARN, "no gateway has served it on this PC")),
        ({"error": "port taken", "listening": True}, (dash.FAIL, "port taken")),
        ({"listening": False}, (dash.WARN, "the gateway is not listening for it")),
        ({"listening": True, "awake": True}, (dash.OK, "awake")),
        ({"listening": True}, (dash.OK, "asleep: opening it wakes it")),
    ],
)
def test_dashboard_state_reads_one_gateway_row(row, said):
    assert dash.dashboard_state(row) == said


# --- the fleet: every PC on one page --------------------------------------------------------


def test_the_ledger_is_every_peer_shard_mirrored_here_each_line_once(tmp_path):
    mine = items("2026-11-27T10:00:00+00:00\tevent=session-friction\thost=pc-a\tdetail=mine")
    peers = dash.harness_triage.peers_dir(tmp_path)
    peers.mkdir(parents=True)
    theirs = "2026-11-27T09:00:00+00:00\tevent=fix-pass-finding\thost=pc-b\tdetail=theirs"
    (peers / "harness-events-pc-b.log").write_text(theirs + "\n", encoding="utf-8")
    (peers / "harness-events-pc-c.log").write_text(theirs + "\n", encoding="utf-8")
    found = dash.fleet_items(tmp_path, mine)
    assert [(i.host, i.detail) for i in found] == [("pc-b", "theirs"), ("pc-a", "mine")]
    view = dash.ledger_view(found, NOW)
    assert {row["host"] for row in view["open"]} == {"pc-a", "pc-b"}


def test_no_mirrored_peers_is_this_pc_alone(tmp_path):
    mine = items("2026-11-27T10:00:00+00:00\tevent=session-friction\tdetail=x")
    assert dash.fleet_items(tmp_path, mine) == mine


def passes(host_last=None, **fields):
    history = [pass_row(**fields)] if host_last is None else [pass_row(when=host_last, **fields)]
    return dash.passes_view(history, NOW)


def test_passes_merge_newest_first_and_a_pc_without_a_pass_says_nothing():
    a = passes("2026-11-27T17:00:00+00:00")
    b = passes("2026-11-27T17:30:00+00:00", harness=["red main"])
    none = dash.passes_view([], NOW)
    merged = dash.merge_passes([("pc-a", a), ("pc-b", b), ("pc-c", none)])
    assert merged["state"] == dash.WARN and merged["verdict"].startswith("pc-b: harness red")
    assert "pc-c" not in merged["verdict"], "a PC that runs no pass has no verdict"
    assert merged["last"]["host"] == "pc-b"
    assert [r["host"] for r in merged["recent"]] == ["pc-b", "pc-a"]
    assert merged["days"][-1]["passes"] == 2 and merged["hosts"] == ["pc-a", "pc-b"]


def test_no_pc_with_a_pass_is_amber_and_an_unread_section_passes_through():
    merged = dash.merge_passes([("pc-a", dash.passes_view([], NOW))])
    assert merged["state"] == dash.WARN and "any PC" in merged["verdict"]
    assert dash.merge_passes([("pc-a", {"error": "x"})]) == {"error": "x"}


def test_one_persons_step_on_two_pcs_is_one_step_naming_both():
    step = "run `claude auth login`"
    a = dash.passes_view([pass_row()], NOW, person=[{"step": step, "count": 1}])
    merged = dash.merge_passes([("pc-a", a), ("pc-b", a)])
    assert len(merged["person"]) == 1
    # One pooled group, read by both PCs: counted once, owed on both.
    assert merged["person"][0]["count"] == 1 and merged["person"][0]["hosts"] == ["pc-a", "pc-b"]


def test_fixers_merge_newest_first_with_their_pc_and_add_their_tokens():
    day = {"day": "2026-11-27", "sessions": 1, "output": 5, "input": 6}
    a = {"sessions": [{"started": "2026-11-27T01:00:00Z"}], "days": [day]}
    b = {"sessions": [{"started": "2026-11-27T02:00:00Z"}], "days": [day]}
    merged = dash.merge_fixers([("pc-a", a), ("pc-b", b)])
    assert [s["host"] for s in merged["sessions"]] == ["pc-b", "pc-a"]
    assert merged["days"] == [{"day": "2026-11-27", "sessions": 2, "output": 10, "input": 12}]
    assert dash.merge_fixers([("pc-a", dash.PENDING)]) == dash.PENDING


def test_jobs_merge_worst_first_and_a_peer_scheduler_unread_is_a_row():
    a = [{"name": "devkit-x", "state": dash.OK}]
    b = [{"name": "devkit-x", "state": dash.FAIL}]
    merged = dash.merge_jobs([("pc-a", a), ("pc-b", b), ("pc-c", {"error": "no schtasks"})])
    assert [(j["host"], j["state"]) for j in merged] == [
        ("pc-b", dash.FAIL),
        ("pc-c", dash.WARN),
        ("pc-a", dash.OK),
    ]
    assert "no schtasks" in merged[1]["detail"]
    assert dash.merge_jobs([("pc-a", dash.PENDING), ("pc-b", b)]) == dash.PENDING


def test_qa_keeps_each_project_from_the_pc_whose_round_is_latest():
    idle = {"project": "p", "status": "idle", "last": {"at": "2026-11-26T00:00:00Z"}}
    later = {"project": "p", "status": "idle", "last": {"at": "2026-11-27T00:00:00Z"}}
    running = {"project": "q", "status": "qa", "last": {}}
    a = {"projects": [idle, {"project": "q", "status": "idle", "last": {}}], "reports": []}
    b = {"projects": [later, running], "reports": [{"project": "p", "at": "x"}]}
    merged = dash.merge_qa([("pc-a", a), ("pc-b", b)])
    assert [(r["project"], r["host"]) for r in merged["projects"]] == [("p", "pc-b"), ("q", "pc-b")]
    assert merged["reports"] == [{"project": "p", "at": "x", "host": "pc-b"}]


def test_tagged_names_each_rows_pc_and_drops_what_is_not_a_row():
    assert dash.tagged([{"a": 1}, "junk"], "pc-b") == [{"a": 1, "host": "pc-b"}]
    assert dash.tagged(dict(dash.PENDING), "pc-b") == []


def test_summed_days_adds_every_number_per_day_and_skips_the_rest():
    a = [{"day": "2026-11-26", "sessions": 1, "ok": True}, {"no": "day"}]
    b = [{"day": "2026-11-26", "sessions": 2}, {"day": "2026-11-25", "sessions": 4}]
    assert dash.summed_days([a, b, None]) == [
        {"day": "2026-11-25", "sessions": 4},
        {"day": "2026-11-26", "sessions": 3},
    ]


def test_pass_verdict_is_the_worst_pc_said_by_the_loud_ones():
    assert dash.pass_verdict([])[0] == dash.WARN
    ok = ("pc-a", {"state": dash.OK, "verdict": "fine"})
    bad = ("pc-b", {"state": dash.FAIL, "verdict": "red"})
    assert dash.pass_verdict([ok, bad]) == (dash.FAIL, "pc-b: red")
    assert dash.pass_verdict([ok]) == (dash.OK, "pc-a: fine")


def test_merged_person_steps_are_one_row_per_step_across_pcs():
    a = {"person": [{"step": "reboot", "count": 1}]}
    b = {"person": [{"step": "reboot", "count": 2}, {"step": "elevate", "count": 1}]}
    steps = {s["step"]: s for s in dash.merged_person_steps([("pc-a", a), ("pc-b", b)])}
    assert steps["reboot"]["count"] == 2 and steps["reboot"]["hosts"] == ["pc-a", "pc-b"]
    assert steps["elevate"]["hosts"] == ["pc-b"]


def test_a_step_mirrored_by_peers_is_one_row_named_by_the_pcs_that_owe_it():
    # The dashboard of 2026-12-18: one login group, worded bare by the two PCs that filed
    # it and led by `on <PCs>: ` by the two that mirror it, was two rows naming readers.
    login = "run `claude auth login` on this machine"
    bare = {"person": [{"step": login, "count": 1}]}
    led = {"person": [{"step": f"on desktop-900mt6f, desktop-b9fc8vp: {login}", "count": 1}]}
    parts = [
        ("desktop-b9fc8vp", bare),
        ("desktop-900mt6f", bare),
        ("alex-pc", led),
        ("desktop-ml5f3pj", led),
    ]
    [row] = dash.merged_person_steps(parts)
    assert row["step"] == login and row["count"] == 1
    assert row["hosts"] == ["desktop-900mt6f", "desktop-b9fc8vp"]


def test_owed_on_reads_the_lead_else_the_reporter_unless_the_step_names_a_pc():
    fleet = ["pc-a", "pc-b"]
    assert dash.owed_on("on pc-a, pc-c: reboot", "pc-b", fleet) == ("reboot", ["pc-a", "pc-c"])
    assert dash.owed_on("reboot", "pc-b", fleet) == ("reboot", ["pc-b"])
    assert dash.owed_on("on pc-a, reboot", "pc-b", fleet) == ("on pc-a, reboot", [])


def test_a_step_that_names_its_pc_adds_no_reporters():
    step = 'on desktop-ml5f3pj, from an elevated terminal, run `rmdir /s /q "x"`'
    parts = [(h, {"person": [{"step": step, "count": 1}]}) for h in ("desktop-ml5f3pj", "alex-pc")]
    [row] = dash.merged_person_steps(parts)
    assert row["hosts"] == [] and row["count"] == 1


def machine(host, jobs=None, **sections):
    return {"host": host, "generated": "2026-11-27T18:00:00+00:00", "jobs": jobs or [], **sections}


def test_every_pc_is_a_row_and_one_asleep_at_night_is_grey_not_amber():
    mine = machine("pc-a", passes=passes())
    others = {
        "pc-b": {"snapshot": machine("pc-b", [{"name": "j", "state": dash.FAIL}])},
        "pc-c": {"offline": True, "error": "offline on Tailscale"},
        "pc-d": {},
    }
    merged = dash.merge_machines(mine, others)
    rows = {m["host"]: m for m in merged["machines"]}
    assert rows["pc-a"]["here"] and rows["pc-a"]["state"] == dash.OK
    assert rows["pc-b"]["state"] == dash.FAIL
    assert rows["pc-c"]["state"] == "idle" and rows["pc-c"]["offline"]
    assert rows["pc-d"]["pending"] and rows["pc-d"]["state"] == "idle"
    assert [j["host"] for j in merged["jobs"]] == ["pc-b"]
    assert dash.overall({**merged, "passes": merged["passes"]}) == dash.FAIL


def test_a_pc_that_stopped_answering_keeps_its_last_answer_marked_amber():
    row = dash.machine_row("pc-b", False, machine("pc-b"), {"error": "ssh exited 255"})
    assert row["state"] == dash.WARN and row["generated"] and row["error"]
    never = dash.machine_row("pc-b", False, None, {"error": "key not authorized"})
    assert never["state"] == dash.WARN and not never["pending"]


def test_a_red_pc_says_why_on_its_row():
    """Four PCs red with nothing on hover: the colour came from a person's step that the
    strip never named."""
    step = {"step": "run `claude auth login` on this machine", "count": 1}
    snap = machine("pc-b", passes={**passes(), "person": [step]})
    row = dash.machine_row("pc-b", False, snap, {})
    assert row["state"] == dash.FAIL
    assert row["why"] == ["your step: run `claude auth login` on this machine"]


def test_a_pc_s_reasons_are_worst_first_and_name_the_job():
    jobs = [
        {"name": "devkit-a", "state": dash.WARN, "detail": "late"},
        {"name": "devkit-b", "state": dash.FAIL, "detail": "last run failed"},
        {"name": "devkit-c", "state": dash.OK, "detail": ""},
    ]
    row = dash.machine_row("pc-b", False, machine("pc-b", jobs), {})
    assert row["why"] == ["job devkit-b: last run failed", "job devkit-a: late"]


def test_a_green_pc_has_no_reasons_and_a_silent_one_names_its_error():
    assert dash.machine_row("pc-a", True, machine("pc-a"), {})["why"] == []
    kept = dash.machine_row("pc-b", False, machine("pc-b"), {"error": "ssh exited 255"})
    assert kept["state"] == dash.WARN and kept["why"] == ["ssh exited 255"]


def test_the_page_s_reasons_say_a_step_every_pc_awaits_once():
    step = {"step": "reboot", "count": 1}
    mine = machine("pc-a", passes={**passes(), "person": [step]})
    peer = machine("pc-b", passes={**passes(), "person": [step]})
    merged = dash.merge_machines(mine, {"pc-b": {"snapshot": peer}})
    assert dash.overall(merged) == dash.FAIL
    assert dash.why(merged) == ["your step: reboot"]


def test_judged_is_every_level_overall_takes_the_worst_of():
    state = {
        "jobs": [{"name": "devkit-x", "host": "pc-b", "state": dash.WARN, "detail": "late"}],
        "passes": {"state": dash.OK, "verdict": "clean", "person": [{"step": "reboot"}]},
    }
    assert dash.judged(state) == [
        (dash.WARN, "job devkit-x on pc-b: late"),
        (dash.OK, "fixers: clean"),
        (dash.FAIL, "your step: reboot"),
    ]
    assert dash.overall(state) == dash.FAIL
    assert dash.why(state) == ["your step: reboot", "job devkit-x on pc-b: late"]


def test_every_non_green_colour_has_a_reason():
    states = [
        {"jobs": [{"state": dash.WARN, "name": "j"}]},
        {"passes": {"state": dash.WARN, "verdict": "owed"}},
        {"qa": {"reports": [{}]}},
        {"changes": {"attention": 2}},
        {"resources": resources(dash.FAIL, "C:\\ full")},
        {"machines": [{"host": "pc-b", "state": dash.WARN}]},
    ]
    for state in states:
        assert dash.overall(state) != dash.OK and dash.why(state), state
    assert dash.why({}) == []


def test_a_pc_that_runs_no_pass_is_not_amber_for_it():
    snap = machine("pc-b", passes=dash.passes_view([], NOW))
    assert dash.machine_level(snap) == dash.OK


def resources(state, detail=""):
    return {"state": state, "detail": detail, "latest": {"at": "x"}, "windows": {}}


def test_resources_are_one_row_per_pc_worst_first_and_an_old_peer_is_told_to_pull():
    merged = dash.merge_resources(
        [
            ("pc-a", resources(dash.OK)),
            ("pc-b", resources(dash.FAIL, "C:\\ has 2.0 GB free")),
            ("pc-c", None),
            ("pc-d", {"error": "OSError: denied"}),
        ]
    )
    rows = merged["hosts"]
    assert [r["host"] for r in rows] == ["pc-b", "pc-a", "pc-c", "pc-d"]
    assert rows[2]["state"] == "idle" and "pull" in rows[2]["detail"]
    assert rows[3]["detail"] == "OSError: denied"
    assert merged["windows_hours"] == list(dash.host_resources.WINDOWS_HOURS)


def test_logins_are_one_row_per_pc_worst_first_and_an_old_peer_is_told_to_pull():
    """2026-12-22: alex-pc's login had lapsed and nothing said when it last worked."""
    merged = dash.merge_logins(
        [
            ("pc-a", {"state": dash.OK, "email": "a@x"}),
            ("pc-b", {"state": dash.FAIL, "detail": "signed out"}),
            ("pc-c", None),
            ("pc-d", dash.PENDING),
            ("pc-e", {"error": "OSError: denied"}),
        ]
    )
    rows = merged["hosts"]
    assert [r["host"] for r in rows] == ["pc-b", "pc-a", "pc-c", "pc-d", "pc-e"]
    assert rows[1]["email"] == "a@x"
    assert rows[2]["state"] == "idle" and "pull" in rows[2]["detail"]
    assert rows[3]["detail"] == "reading…"
    assert rows[4]["detail"] == "OSError: denied"
    assert dash.merge_logins([]) == dash.PENDING


def test_a_login_nobody_could_read_is_not_called_signed_out():
    """2026-12-23: desktop-900mt6f was signed in, and the page worded "claude is not on PATH
    here" as signed out."""
    read = {"checked": "2026-12-23T09:03:46+00:00"}
    merged = dash.merge_logins(
        [
            ("in", {**read, "state": dash.OK, "logged_in": True}),
            ("out", {**read, "state": dash.FAIL, "logged_in": False}),
            ("expired", {**read, "state": dash.FAIL, "logged_in": True}),
            ("unread", {**read, "state": dash.WARN, "logged_in": False}),
            ("old", None),
        ]
    )
    assert {row["host"]: row["status"] for row in merged["hosts"]} == {
        "in": "signed in",
        "out": "signed out",
        "expired": "signed in",
        "unread": "not known",
        "old": "",
    }
    assert dash.login_status({**read, "state": dash.WARN}) == "not known", "no `logged_in` at all"
    text = dash.PAGE.read_text(encoding="utf-8")
    body = text.split("function renderLogins(", 1)[1].split("\n}\n", 1)[0]
    assert "esc(h.status)" in body and '"signed out"' not in body


def test_a_pc_that_never_answered_still_has_a_logins_row():
    """The tab was asked for because of alex-pc, which was off and had no row (#1212)."""
    merged = dash.merge_machines(
        machine("pc-a", logins={"state": dash.OK, "logged_in": True}),
        {
            "pc-b": {"offline": True, "error": "offline on Tailscale"},
            "pc-c": {},
            "pc-d": {
                "error": "ssh exited 255",
                "snapshot": machine("pc-d", logins={"state": "ok"}),
            },
        },
    )
    rows = {row["host"]: row for row in merged["logins"]["hosts"]}
    assert sorted(rows) == ["pc-a", "pc-b", "pc-c", "pc-d"]
    assert (rows["pc-b"]["state"], rows["pc-b"]["detail"]) == ("idle", "offline on Tailscale")
    assert rows["pc-c"]["detail"] == "reading…"
    assert rows["pc-d"]["state"] == dash.OK, "its last answer is kept"


def test_each_pc_answers_with_its_claude_login_read_only_in_the_full_read(tmp_path, monkeypatch):
    """Starting the CLI takes seconds, so the quick read leaves it out (`SLOW`)."""
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    monkeypatch.setattr(dash, "_jobs", lambda *a: [])
    monkeypatch.setattr(dash, "CLAUDE_PROJECTS", tmp_path / "none")
    assert "logins" in dash.MACHINE_SECTIONS and "logins" in dash.SLOW
    assert dash.machine_snapshot(tmp_path, NOW, skip=dash.SLOW)["logins"] == dash.PENDING
    full = dash.machine_snapshot(tmp_path, NOW)["logins"]
    assert (full["state"], full["email"], full["plan"]) == (dash.OK, "owner@example.com", "max_5x")
    state = dash.snapshot(tmp_path, NOW, peers=lambda: {})
    assert [row["host"] for row in state["logins"]["hosts"]] == [state["machines"][0]["host"]]
    signed_out = {"loggedIn": False}
    monkeypatch.setattr(dash.claude_login, "cached_status", lambda: signed_out)
    reasons = dash.snapshot(tmp_path, NOW, peers=lambda: {})["why"]
    assert not [r for r in reasons if "login" in r], "the tab's, not another your-step"


def test_a_full_disk_colours_its_pc_and_the_page_once():
    mine = machine("pc-a", resources=resources(dash.OK))
    peer = machine("pc-b", resources=resources(dash.FAIL, "C:\\ full"))
    merged = dash.merge_machines(mine, {"pc-b": {"snapshot": peer}})
    rows = {m["host"]: m["state"] for m in merged["machines"]}
    assert rows == {"pc-a": dash.OK, "pc-b": dash.FAIL}
    assert "state" not in merged["resources"], "the merged section is coloured through machines"
    assert dash.overall(merged) == dash.FAIL


def test_no_samples_yet_leaves_a_pc_green():
    """Grey is no verdict: whether the sampler runs is the jobs tab's to say."""
    snap = machine("pc-a", resources=dash.host_resources.view(Path("/nowhere"), NOW))
    assert snap["resources"]["state"] == "idle"
    assert dash.machine_level(snap) == dash.OK


def test_each_pc_answers_with_its_resources(tmp_path, monkeypatch):
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    taken = {"at": NOW.isoformat(), "mem_total_mb": 1, "mem_used_mb": 0, "disks": []}
    dash.host_resources.record(tmp_path, NOW, probe=lambda: taken)
    snap = dash.machine_snapshot(tmp_path, NOW, skip=dash.SLOW)
    assert "resources" in dash.MACHINE_SECTIONS
    assert snap["resources"]["latest"] == taken


def test_each_pc_answers_with_its_notices(tmp_path, monkeypatch):
    """What devkit's jobs used to push to a phone or a toast is on the page instead."""
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    dash.notices.record("acceptance", "tv: fix passed", "Passed.", root=tmp_path, now=NOW)
    snap = dash.machine_snapshot(tmp_path, NOW, skip=dash.SLOW)
    assert "notices" in dash.MACHINE_SECTIONS
    [notice] = snap["notices"]["notices"]
    assert (notice["source"], notice["title"]) == ("acceptance", "tv: fix passed")


def test_every_pcs_notices_are_merged_newest_first():
    a = {"notices": [{"at": "2026-11-27T10:00:00+00:00", "title": "a"}], "attention": 0}
    b = {"notices": [{"at": "2026-11-27T12:00:00+00:00", "title": "b", "attention": True}]}
    merged = dash.merge_notices([("pc-a", a), ("pc-b", b), ("pc-c", None)])
    assert [(r["title"], r["host"]) for r in merged["notices"]] == [("b", "pc-b"), ("a", "pc-a")]
    assert merged["attention"] == 1


def test_a_pc_predating_notices_has_none_and_an_unreadable_one_says_so():
    assert dash.merge_notices([("pc-a", None)]) == {"notices": [], "attention": 0}
    assert dash.merge_notices([("pc-a", {"error": "OSError: x"})]) == {"error": "OSError: x"}


def test_a_notice_that_needs_the_owner_turns_the_page_amber_and_says_why():
    quiet = machine("pc-a", notices={"notices": [{"title": "x"}], "attention": 0})
    assert dash.overall(dash.merge_machines(quiet, {})) == dash.OK
    loud = machine("pc-a", notices={"notices": [{"title": "x", "attention": True}]})
    merged = dash.merge_machines(loud, {})
    assert dash.overall(merged) == dash.WARN
    assert "1 notice(s) need you on the Notices tab" in dash.why(merged)


def test_the_notices_tab_is_drawn():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert 'data-view="notices"' in text and "renderNotices(s)" in text
    assert 'id="notices"' in text and 'id="count-notices"' in text


def test_the_resources_tab_is_drawn_with_a_window_picker():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert 'data-view="resources"' in text and "renderResources(s)" in text
    assert 'id="resource-tabs"' in text and "windows_hours" in text


class Peers:
    """`fleet.spawn` as `Fleet` calls it: tailscale, then one ssh per peer."""

    def __init__(self, answers):
        self.answers = answers
        self.asked: list[list[str]] = []

    def __call__(self, argv, _timeout):
        self.asked.append(list(argv))
        if argv[0] == "tailscale":
            peers = {
                str(n): {"HostName": h, "OS": "windows", "Online": h != "pc-off"}
                for n, h in enumerate(["pc-b", "pc-c", "pc-off"])
            }
            return 0, json.dumps({"Self": {"HostName": "pc-a", "OS": "windows"}, "Peer": peers})
        host = next(h for h in self.answers if h in argv)
        return self.answers[host]


def fleet_here(monkeypatch, tmp_path, answers):
    monkeypatch.setattr(dash.fleet.handoff, "this_host", lambda: "pc-a")
    monkeypatch.setattr(dash.fleet, "known_here", lambda root: dash.fleet.fleet_ssh.Known())
    # Where the peer's checkout is comes from its fleet record: `fleet.py`'s own tests.
    monkeypatch.setattr(
        dash.fleet,
        "remote_for",
        lambda host, root, script, *args, facts=None: ["ssh", host, script, *args],
    )
    run = Peers(answers)
    return dash.Fleet(tmp_path, run=run), run


def test_the_fleet_asks_every_other_pc_online_and_lists_the_offline(monkeypatch, tmp_path):
    peers, run = fleet_here(
        monkeypatch,
        tmp_path,
        {"pc-b": (0, json.dumps(machine("pc-b"))), "pc-c": (255, "Connection refused")},
    )
    peers.read_once()
    got = peers.get()
    assert got["pc-b"]["snapshot"]["host"] == "pc-b"
    assert "error" in got["pc-c"] and "snapshot" not in got["pc-c"]
    assert got["pc-off"]["offline"]
    ssh = [argv for argv in run.asked if argv[0] == "ssh"]
    assert {argv[1] for argv in ssh} == {"pc-b", "pc-c"}, "this PC is read, never asked"
    assert all("--machine" in argv for argv in ssh)


def test_a_peers_first_answer_does_not_wait_for_its_slow_sections(monkeypatch, tmp_path):
    """2026-12-27: with pc-b busy its scheduler query took 38 s, and the page just opened
    still had no login for it a minute later."""
    quick = {**machine("pc-b"), "logins": {"state": "ok"}, "jobs": dict(dash.PENDING)}
    peers, _run = fleet_here(monkeypatch, tmp_path, {})
    seen = []

    def run(argv, _timeout):
        if argv[0] == "tailscale":
            there = {"1": {"HostName": "pc-b", "OS": "windows", "Online": True}}
            return 0, json.dumps({"Self": {"HostName": "pc-a", "OS": "windows"}, "Peer": there})
        seen.append(("--quick" in argv, peers.get()["pc-b"].get("snapshot")))
        return 0, json.dumps(quick if "--quick" in argv else machine("pc-b"))

    heard = []
    peers.run, peers.heard = run, lambda: heard.append(peers.get()["pc-b"]["snapshot"])
    peers.read_once()
    assert seen == [(True, None), (False, quick)], "shown before the full answer is asked for"
    assert heard == [quick, machine("pc-b")], "the page rereads at each of a first round's answers"
    peers.read_once()
    assert [asked for asked, _ in seen[2:]] == [False], "a PC already read is asked once a round"
    assert len(heard) == 2


def test_a_peer_too_old_for_the_quick_ask_still_answers_in_full(monkeypatch, tmp_path):
    peers, run = fleet_here(monkeypatch, tmp_path, {"pc-c": (0, "{}")})
    refused = (2, "error: unrecognized arguments: --quick")

    def ask(argv, timeout):
        if "pc-b" in argv:
            return refused if "--quick" in argv else (0, json.dumps(machine("pc-b")))
        return run(argv, timeout)

    peers.run = ask
    peers.read_once()
    assert peers.get()["pc-b"] == {"snapshot": machine("pc-b")}


def test_the_quick_machine_answer_has_the_login_and_skips_the_other_slow_sections(
    monkeypatch, capsys
):
    skipped = []
    monkeypatch.setattr(
        dash, "machine_snapshot", lambda skip=None: skipped.append(skip) or {"host": "pc-a"}
    )
    assert dash.main(["--machine", "--quick"]) == 0
    assert json.loads(capsys.readouterr().out) == {"host": "pc-a"}
    assert skipped == [dash.SLOW - {"logins"}]


def test_a_peer_that_stops_answering_keeps_its_last_answer(monkeypatch, tmp_path):
    peers, run = fleet_here(
        monkeypatch, tmp_path, {"pc-b": (0, json.dumps(machine("pc-b"))), "pc-c": (0, "{}")}
    )
    peers.read_once()
    run.answers["pc-b"] = (255, "ssh: connect to host pc-b port 22: timed out")
    peers.read_once()
    said = peers.get()["pc-b"]
    assert said["snapshot"]["host"] == "pc-b" and said["error"]


def test_a_peer_on_an_older_checkout_is_told_to_pull(monkeypatch, tmp_path):
    peers, _run = fleet_here(
        monkeypatch,
        tmp_path,
        {"pc-b": (2, "error: unrecognized arguments: --machine"), "pc-c": (0, "[]")},
    )
    peers.read_once()
    got = peers.get()
    assert "pull devkit" in got["pc-b"]["error"]
    assert got["pc-c"]["error"] == "answered oddly"


def test_the_snapshot_merges_what_the_peers_answered(tmp_path, monkeypatch):
    monkeypatch.setattr(dash, "CLAUDE_PROJECTS", tmp_path / "none")
    monkeypatch.setattr(dash.harness_triage, "load", lambda root: [])
    monkeypatch.setattr(dash, "_jobs", lambda *a: [{"name": "devkit-a", "state": dash.OK}])
    peer = machine("pc-b", [{"name": "devkit-a", "state": dash.WARN}])
    state = dash.snapshot(tmp_path, NOW, peers=lambda: {"pc-b": {"snapshot": peer}})
    assert next((j["host"], j["name"]) for j in state["jobs"]) == ("pc-b", "devkit-a")
    assert [m["host"] for m in state["machines"]][1:] == ["pc-b"]
    assert state["overall"] == dash.WARN
    json.dumps(state)


def test_machine_prints_this_pcs_own_sections_and_its_trail_of_changes(monkeypatch, capsys):
    monkeypatch.setattr(dash, "machine_snapshot", lambda: {"host": "pc-a", "jobs": []})
    monkeypatch.setattr(dash.change_fleet, "packed", lambda: "PACKED")
    assert dash.main(["--machine"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said == {"host": "pc-a", "jobs": [], "trail": "PACKED"}


def test_the_page_shows_which_pc_each_row_is_from():
    text = dash.PAGE.read_text(encoding="utf-8")
    assert 'id="machines"' in text and "s.machines" in text
    for table in ("renderJobs", "renderFixers", "renderPasses", "renderIssues"):
        body = text.split(f"function {table}(", 1)[1].split("\n}\n", 1)[0]
        assert "<th>PC</th>" in body and ("r.host" in body or "j.host" in body), table
