"""`scripts/outcome_watch.py`: whether broken apps are getting fixed, judged by what happened."""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import subprocess
from pathlib import Path

import pytest
from support import load_script

watch = load_script("scripts/outcome_watch.py")
budget = watch.session_budget

NOW = _dt.datetime(2026, 12, 29, 20, 0, tzinfo=_dt.UTC)


def ago(**delta) -> str:
    return (NOW - _dt.timedelta(**delta)).isoformat(timespec="seconds")


def report(host: str = "pc-b", **fields) -> dict:
    """A PC that sends fixers and has nothing wrong."""
    return {
        "host": host,
        "when": ago(minutes=5),
        "dispatches": True,
        "signed_out": "",
        "last_pass": ago(minutes=20),
        "sessions": 2,
        "counted": 2,
        "broken": {},
        "sent": [],
        **fields,
    }


def off(host: str = "pc-a", **fields) -> dict:
    return report(host, **{"dispatches": False, "sessions": 0, "counted": 0, **fields})


def kinds(*reports: dict, **fleet) -> list[str]:
    return [p.kind for p in watch.judge(watch.Fleet(reports, **fleet), NOW)]


# --- judging --------------------------------------------------------------------------------------


def test_a_fleet_that_works_has_no_problem():
    assert kinds(report(), off()) == []


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"signed_out": "signed out: run `claude auth login` on this PC"}, "claude auth login"),
        ({"last_pass": ago(hours=3)}, "fix pass"),
        ({"last_pass": ""}, "fix pass"),
        ({"when": ago(hours=3)}, "scheduled jobs"),
    ],
)
def test_the_one_pc_that_sends_fixers_unable_to_is_told(wrong, said):
    """2026-12-27 to 12-29: signed out, and nothing said so."""
    [problem] = watch.judge(watch.Fleet((report(**wrong), off())), NOW)
    assert problem.kind == watch.CANNOT_SEND and said in problem.message
    assert "pc-b" in problem.message


@pytest.mark.parametrize("fleet", [{"unknown": ("pc-a", "pc-c")}, {"alone": True}])
def test_it_is_told_whatever_the_other_pcs_have_to_say(fleet):
    """2026-12-30: the PC knew it was signed out and told nobody for 16 hours, since the
    others, held at the last green commit, had no report yet."""
    [problem] = watch.judge(watch.Fleet((report(signed_out="signed out"),), **fleet), NOW)
    assert problem.kind == watch.CANNOT_SEND
    assert all(host in problem.message for host in fleet.get("unknown", ()))


def test_a_second_pc_that_can_send_is_enough():
    assert kinds(report(signed_out="signed out"), report("pc-c")) == []


def test_the_sending_pc_off_is_told_by_the_others():
    [problem] = watch.judge(watch.Fleet((off(), off("pc-c")), silent=("pc-b",)), NOW)
    assert problem.kind == watch.CANNOT_SEND and "pc-b" in problem.message


def test_nothing_is_concluded_from_a_pc_with_no_report_yet_or_from_being_alone():
    assert kinds(off(), off("pc-c"), unknown=("pc-b",)) == []
    assert kinds(off(), silent=("pc-b",), alone=True) == []


def test_the_limit_is_counted_across_the_pcs():
    each = budget.DAILY - 1
    fleet = (report(sessions=each, counted=each), off(sessions=2, counted=2))
    [problem] = watch.judge(watch.Fleet(fleet), NOW)
    assert problem.kind == watch.OVER_LIMIT and "pc-a 2" in problem.message
    assert kinds(report(sessions=budget.DAILY, counted=budget.DAILY)) == []


def test_sessions_the_budget_never_counted_are_told():
    assert kinds(report(sessions=3, counted=1)) == [watch.UNCOUNTED]
    assert kinds(report(sessions=1, counted=3)) == [], "one that died at the login is no harm"


def broken(hours: float, claim: str = "") -> dict:
    return {"radio: x": {"project": "radio", "claim": claim, "since": ago(hours=hours)}}


def test_what_is_broken_a_day_with_nobody_sent_is_told_whichever_pc_it_is_on():
    [problem] = watch.judge(watch.Fleet((report(), off(broken=broken(25)))), NOW)
    assert problem.kind == watch.NOBODY_SENT and "radio: x (on pc-a" in problem.message
    assert kinds(report(), off(broken=broken(23))) == []
    assert kinds(report(), off(broken=broken(25), when=ago(hours=5))) == [], "an old report"


def test_a_session_sent_at_it_since_it_broke_is_somebody():
    def sent(hours, projects=("radio",), claims=()):
        return {"when": ago(hours=hours), "projects": list(projects), "claims": list(claims)}

    here = off(broken=broken(30))
    assert kinds(report(sent=[sent(2)]), here) == [], "another PC's session counts"
    assert kinds(report(sent=[sent(40)]), here) == [watch.NOBODY_SENT], "sent at an earlier one"
    assert kinds(report(sent=[sent(2, ["tvshell"])]), here) == [watch.NOBODY_SENT]
    check = off(broken=broken(30, "ledger-check-radio-x"))
    assert kinds(report(sent=[sent(2)]), check) == [watch.NOBODY_SENT], "its project's no longer"
    assert kinds(report(sent=[sent(2, ["devkit"], ["ledger-check-radio-x"])]), check) == []


# --- this PC's report -----------------------------------------------------------------------------


def transcript(
    root: Path, name: str, prompt: str, *, model: str = "claude-opus-5-6", at=""
) -> Path:
    path = root / "a-project" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "mode"},
        {
            "type": "user",
            "timestamp": at or ago(hours=1),
            "message": {"role": "user", "content": prompt},
        },
        {"type": "assistant", "message": {"model": model, "content": []}},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def test_only_automated_sessions_claude_answered_today_are_counted(tmp_path):
    fixer, qa = watch.OPENINGS
    transcript(tmp_path, "fixer", f"{fixer} Fix radio.")
    transcript(tmp_path, "copy", f"{fixer} Fix radio.")
    transcript(tmp_path, "qa", f"{qa} Read it.", at=ago(hours=2))
    transcript(tmp_path, "mine", "Please fix radio", at=ago(hours=3))
    transcript(tmp_path, "dead", f"{fixer} Fix it.", model=watch.NO_REPLY, at=ago(hours=4))
    transcript(tmp_path, "old", f"{fixer} Fix it.", at=ago(hours=30))
    (tmp_path / "a-project" / "torn.jsonl").write_text('{"half', encoding="utf-8")
    assert watch.sessions_since(NOW - watch.DAY, tmp_path) == 2


def test_the_openings_are_the_ones_the_prompts_have():
    prompts = watch.sweep.REPO_ROOT / "scripts"
    fixer, qa = watch.OPENINGS
    assert fixer in (prompts / "fix_prompts.py").read_text(encoding="utf-8")
    assert f'return f"""{qa}' in (prompts / "robo_qa.py").read_text(encoding="utf-8")


@pytest.fixture
def devkit(tmp_path: Path) -> Path:
    """A devkit checkout that sends fixers, with `radio` beside it, assigned to this PC."""
    root = tmp_path / "devkit"
    (root / "logs").mkdir(parents=True)
    (tmp_path / "radio").mkdir()
    machine = {"devkit.fixPass": "dispatch"}
    (tmp_path / ".devkit-machine.json").write_text(json.dumps(machine), encoding="utf-8")
    return root


def here(devkit: Path, now=NOW, said=None) -> dict:
    said = {"loggedIn": True} if said is None else said
    return watch.report_here(
        devkit,
        now,
        host="pc-b",
        login=lambda: said,
        claude_root=devkit / "none",
        projects=["devkit", "radio"],
    )


def red(devkit: Path, tier, status: str = "failed", project: str = "radio") -> None:
    result = watch.e2e_results.Result(project, status, sha="abc", base="main", signature=("t",))
    watch.e2e_results.write(result, devkit, tier)


def test_a_report_says_what_this_pc_can_do_and_did(devkit):
    history = [{"when": ago(minutes=9), "mode": "dispatch", "waiting": {"radio origin/main": "x"}}]
    (devkit / watch.HISTORY).write_text(json.dumps(history[0]) + "\n", encoding="utf-8")
    budget.record(devkit, budget.FIXER, "radio", NOW - _dt.timedelta(hours=1))
    said = here(devkit)
    assert (said["dispatches"], said["signed_out"], said["counted"]) == (True, "", 1)
    assert said["last_pass"] == ago(minutes=9)
    assert list(said["broken"]) == ["radio: its tests on GitHub"]
    assert "claude auth login" in here(devkit, said={"loggedIn": False})["signed_out"]
    assert here(devkit, said={"error": "timed out"})["signed_out"] == "", "not known is not out"
    watch.fixer_token.save("sk-ant-oat01-" + "x" * 40)
    assert here(devkit, said={"loggedIn": False})["signed_out"] == "", "fixers run on the token"


def test_what_is_broken_keeps_the_time_it_was_first_seen(devkit):
    red(devkit, watch.e2e_results.HEALTH)
    first = here(devkit)
    [(name, row)] = first["broken"].items()
    assert name.startswith("radio: ") and row["since"] == NOW.isoformat(timespec="seconds")
    watch._write(devkit / watch.REPORT, first)
    later = here(devkit, NOW + _dt.timedelta(hours=5))
    assert later["broken"] == first["broken"]
    red(devkit, watch.e2e_results.HEALTH, "passed")
    assert here(devkit)["broken"] == {}


def test_a_check_given_up_on_is_broken_until_its_session_is_sent(devkit, monkeypatch):
    stuck = watch.fix_checks.Stuck("radio", "plays", "missed", "")
    monkeypatch.setattr(watch.fix_checks, "stuck", lambda *_a: [stuck])
    claim = watch.fix_checks.claim_of("radio", "plays")
    assert here(devkit)["broken"]["radio: check plays"]["claim"] == claim
    path = devkit.parent / ".worktrees" / watch.fix_ledger.LEDGER_NAME
    plan = watch.fix_red.fix_plan
    failure = plan.Failure(
        kind=plan.LEDGER, project="devkit", number=0, title="", url="", base="main", claims=(claim,)
    )
    watch.fix_ledger.record_sent(path, plan.Decision(plan.UPSTREAM, "n", (failure,)), NOW)
    [sent] = here(devkit)["sent"]
    assert (sent["projects"], sent["claims"]) == (["devkit"], [claim])


def test_a_pc_whose_files_are_missing_or_garbled_has_sent_nobody_and_run_no_pass(devkit):
    assert watch.last_pass(devkit) == "" and watch.sent_here(devkit, NOW) == []
    (devkit / watch.HISTORY).write_text("not json\n", encoding="utf-8")
    (devkit.parent / ".worktrees").mkdir()
    ledger = devkit.parent / ".worktrees" / watch.fix_ledger.LEDGER_NAME
    ledger.write_text("not json", encoding="utf-8")
    assert watch.last_pass(devkit) == "" and watch.sent_here(devkit, NOW) == []


def test_what_github_says_is_broken_is_read_only_where_fixers_are_sent(devkit):
    history = [{"waiting": {"radio origin/main, tvshell #12": "held"}}]
    assert set(watch.broken_here(devkit, ["radio"], True, history)) == {
        "radio: its tests on GitHub"
    }, "a red PR is no broken app"
    assert watch.broken_here(devkit, ["radio"], False, history) == {}


def test_a_transcript_nobody_answered_or_cut_short_is_no_session(tmp_path):
    opening = watch.OPENINGS[0]
    real = transcript(tmp_path, "real", opening, at=ago(hours=1))
    assert watch.session_start(real) == ago(hours=1)
    died = transcript(tmp_path, "died", opening, model=watch.NO_REPLY, at=ago(hours=1))
    assert watch.session_start(died) == ""
    real.write_text(real.read_text(encoding="utf-8")[:40], encoding="utf-8")
    assert watch.session_start(real) == "" == watch.session_start(tmp_path / "gone.jsonl")


def test_a_stopped_pass_and_stopped_jobs_are_told_apart():
    assert watch.cannot(report(), NOW) == ""
    assert "devkit-fix-pass" in watch.cannot(report(last_pass=ago(hours=3)), NOW)
    assert "scheduled jobs" in watch.cannot(report(when=ago(hours=3)), NOW)


def test_the_command_a_peer_runs_prints_the_last_report_as_json(devkit, monkeypatch, capsys):
    monkeypatch.setattr(watch, "REPO_ROOT", devkit)
    assert watch.main(["report"]) == 0
    assert json.loads(capsys.readouterr().out) == {}, "none yet"
    watch._write(devkit / watch.REPORT, report())
    assert watch.main(["report"]) == 0
    assert watch._last_json(capsys.readouterr().out) == report()
    monkeypatch.setattr(watch, "look", lambda **given: [f"looked {given}"])
    assert watch.main(["look"]) == 0
    assert capsys.readouterr().out == "looked {'always': True}\n"


# --- asking the other PCs -------------------------------------------------------------------------


def test_each_pc_is_asked_and_one_that_says_nothing_is_not_one_that_is_off(tmp_path, monkeypatch):
    known = object()
    monkeypatch.setattr(watch.fleet, "known_here", lambda _root: known)
    monkeypatch.setattr(
        watch.fleet,
        "workstations",
        lambda *_a: (["pc-a", "pc-b", "pc-c", "pc-d", "pc-e"], ["pc-f"], ""),
    )
    monkeypatch.setattr(watch.fleet, "remote_for", lambda host, *_a, **_k: [host])
    answers = {
        "pc-b": (0, "a banner\n" + json.dumps(report("someone"))),
        "pc-c": (255, "ssh: connect to host pc-c: timed out"),
        "pc-d": (2, "python: can't open file 'outcome_watch.py'"),
        "pc-e": (0, "{}"),
    }
    fleet = watch.ask(tmp_path, off("pc-a"), lambda argv, _t: answers[argv[0]])
    assert [r["host"] for r in fleet.reports] == ["pc-a", "pc-b"]
    assert set(fleet.silent) == {"pc-c", "pc-f"} and set(fleet.unknown) == {"pc-d", "pc-e"}
    assert not fleet.alone


# --- telling --------------------------------------------------------------------------------------


class Owner:
    """What the owner was told, over a real devkit remote the push is claimed on."""

    def __init__(self, base: Path):
        self.at = NOW
        self.fleet = watch.Fleet((report(), off()))
        self.pushed: list[tuple[str, str]] = []
        self.root = base / "devkit"
        remote = base / "devkit.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        add = ["git", "remote", "add", "origin", remote.as_posix()]
        subprocess.run(add, cwd=self.root, check=True)
        self.seams = watch.Seams(
            ask=lambda _root, _mine: self.fleet,
            report=lambda _root, now: {"host": "pc-a", "when": now.isoformat()},
            push=self._push,
            now=lambda: self.at,
        )

    def _push(self, title: str, message: str, *, priority: str = "default") -> bool:
        self.pushed.append((title, message))
        return True

    def look(self, **after) -> list[str]:
        """A look `after` the last, the PCs' reports as fresh as they were."""
        moved = _dt.timedelta(**after)
        self.at += moved
        return watch.look(self.root, self.seams)

    def notices(self) -> list[dict]:
        return watch.notices.view(self.root, self.at)["notices"]


@pytest.fixture
def owner(tmp_path, monkeypatch) -> Owner:
    monkeypatch.setenv(watch.handoff.harness_events.HOST_ENV, "pc-a")
    monkeypatch.setattr(watch, "judge", lambda fleet, _now: REAL_JUDGE(fleet, NOW))
    return Owner(tmp_path)


REAL_JUDGE = watch.judge
OUT = {"signed_out": "signed out: run `claude auth login` on this PC"}


def test_a_signed_out_pc_is_told_within_the_hour_once_a_day_and_when_it_is_over(owner):
    owner.fleet = watch.Fleet((report(**OUT), off()))
    owner.look()
    assert owner.notices() == [] and owner.pushed == [], "a second look first"
    assert owner.look(minutes=5) == [], "not due"
    owner.look(minutes=20)
    assert owner.at - NOW < _dt.timedelta(hours=1)
    [notice] = owner.notices()
    assert notice["attention"] and "claude auth login" in notice["message"]
    [(title, message)] = owner.pushed
    assert "pc-" not in title + message, "a push goes through a public server"
    owner.look(hours=3)
    assert len(owner.pushed) == 1
    owner.look(hours=22)
    assert len(owner.pushed) == 2, "it lasts, so it is said again"
    owner.fleet = watch.Fleet((report(), off()))
    owner.look(hours=1)
    assert owner.notices()[0]["title"].startswith("Over") and len(owner.pushed) == 2


def test_a_pc_that_restarts_is_no_outage(owner):
    owner.fleet = watch.Fleet((off(), off("pc-c")), silent=("pc-b",))
    owner.look()
    owner.fleet = watch.Fleet((report(), off()))
    owner.look(minutes=25)
    assert owner.notices() == [] and owner.pushed == []


def test_only_one_pc_pushes_and_each_keeps_its_own_notice(owner, monkeypatch):
    owner.fleet = watch.Fleet((report(**OUT), off()))
    owner.look()
    owner.look(minutes=25)
    monkeypatch.setenv(watch.handoff.harness_events.HOST_ENV, "pc-c")
    (owner.root / watch.STATE).unlink()
    owner.look(minutes=1)
    assert "pushed by pc-a" in " ".join(owner.look(minutes=25))
    assert len(owner.pushed) == 1 and len(owner.notices()) == 2


def test_what_waits_because_nothing_can_be_sent_is_one_push(owner):
    owner.fleet = watch.Fleet((report(**OUT, broken=broken(30)), off()))
    owner.look()
    owner.look(minutes=25)
    assert len(owner.notices()) == 2 and len(owner.pushed) == 1


def test_a_try_at_the_login_is_not_somebody_sent_and_the_alert_stands(owner):
    """Signed out, the pass still sends one try every few hours, live in the ledger until it
    is read back as dead: each would call the alert over and raise it again."""
    out = report(**OUT, broken=broken(30))
    owner.fleet = watch.Fleet((out, off()))
    owner.look()
    owner.look(minutes=25)
    probe = {"when": NOW.isoformat(), "projects": ["radio"], "claims": []}
    owner.fleet = watch.Fleet(({**out, "sent": [probe]}, off()))
    owner.look(minutes=50)
    owner.fleet = watch.Fleet((out, off()))
    owner.look(minutes=75)
    owner.look(minutes=100)
    assert len(owner.notices()) == 2


def test_a_push_that_did_not_go_is_said_in_the_log_and_the_notice_stands(owner):
    state = {"first": {watch.UNCOUNTED: ago(hours=1)}}
    seams = dataclasses.replace(owner.seams, push=lambda *_a, **_k: False)
    problem = watch.Problem(watch.UNCOUNTED, "Sessions ran outside the limit", "pc-b: 3 ran")
    lines = watch.tell(owner.root, [problem], state, seams)
    assert lines[-1] == f"outcome: {watch.UNCOUNTED} NOT pushed"
    assert [n["title"] for n in owner.notices()] == [problem.title]


def test_every_kind_has_words_to_push_and_a_claim_as_long_as_its_day():
    assert set(watch.PUSHED) == {
        watch.CANNOT_SEND,
        watch.OVER_LIMIT,
        watch.UNCOUNTED,
        watch.NOBODY_SENT,
    }
    assert watch.job_claims.TTL[watch.job_claims.ALERT] == watch.TELL_AGAIN
    assert watch.EVERY + watch.CONFIRM + watch.EVERY <= _dt.timedelta(hours=1)
