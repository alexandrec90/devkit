"""Days of the real dispatch code on throwaway projects, with a stand-in for Claude.

Every part had its own tests, and between 2026-12-27 and 12-29 nothing was fixed all the
same: each did what it said, and together they sent nobody. So this runs them together. The
fix pass is `fix-pass.py`'s `run`, whole; the health run, the acceptance checks, the daily
limit, the claims, the two ledgers, the mirror between PCs and the outcome watch are the real
ones, over real git. What stands in is what is outside this machine's code: GitHub (the
stubs `test_fix_pass.py`'s `world` has), Claude (`Week.dispatch`), SSH and the clock.

It has what broke the real week, a test each so they run side by side: several apps red at
once with a check failing on a PC that sends nobody, a login that goes and comes back, and
the sending PC off for half a day.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from support import load_script

# The pass's own stand-ins, fixtures every test here gets. `no_other_pc` is left out: the
# claims are real.
from test_fix_pass import (  # noqa: F401 - fixtures, used by name
    current_tree,
    fix_pass,
    git_trusted,
    no_elevated_worker_owed,
    no_session_busy,
    no_tripwires,
    nothing_to_provision,
    online,
    prs_still_open,
    store_healed,
    tools_on_path,
    unelevated,
    world,
)

after_merge_pass = load_script("scripts/after-merge-pass.py")
watch = load_script("scripts/outcome_watch.py")
fix_send, fix_loop, fix_plan = fix_pass.fix_send, fix_pass.fix_loop, fix_pass.fix_plan
events = fix_loop.fix_findings.harness_events
health = fix_pass.fix_red.runtime_health
acceptance = health.acceptance
results = fix_pass.fix_red.e2e_results
triage = fix_loop.triage
budget = watch.session_budget
# Kept before `world` stubs them: both are what this file is about.
LEDGER_FAILURE = fix_pass.fix_red.fix_backlog.ledger_failure
GIVEN_UP = fix_loop.fix_checks.findings

SENDER, OTHER = "pc-sender", "pc-other"
APPS = ("radio", "carameli", "photolab")
START = _dt.datetime(2027, 1, 4, 5, 0, tzinfo=_dt.UTC)
HOUR = _dt.timedelta(hours=1)
CHECK = 'request = "It plays"\non = "{on}"\nrun = ["measure {name}"]\n[measure.gaps]\nmax = 0\n'


def git(cwd: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false")
    done = subprocess.run(
        ["git", *who, *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


class Pc:
    """One PC: its checkouts under `root`, and the Claude transcripts sessions leave on it."""

    def __init__(self, host: str, root: Path, mode: str):
        self.host, self.root, self.mode = host, root, mode
        self.devkit = root / "devkit"
        self.claude = root / "claude-projects"
        self.online = True
        self.behind = False  # on a devkit from before the outcome watch, so with no report
        (root / ".devkit-machine.json").write_text(
            json.dumps({"devkit.fixPass": mode}), encoding="utf-8"
        )


class Week:
    def __init__(self, tmp_path: Path, table: dict, monkeypatch):
        self.table, self.patch = table, monkeypatch
        self.now = START
        self.signed_in = True
        self.broken: set[str] = set()  # apps whose end-to-end tests fail
        self.failing: set[str] = set()  # acceptance checks that miss
        self.updates: set[str] = set()  # apps Dependabot waits in
        self.gap_days = 0.0  # how long what waits there has been open
        self.sessions: list[tuple[_dt.datetime, tuple[str, ...], str]] = []
        self.unread: list = []  # sessions sent this tick, whose work lands before the next
        self.pushes: list[tuple[_dt.datetime, str]] = []
        self.commits = 0
        self.remotes = tmp_path / "remotes"
        self.remotes.mkdir()
        (tmp_path / "other").mkdir()
        self.sender = Pc(SENDER, tmp_path, "dispatch")
        self.other = Pc(OTHER, tmp_path / "other", "off")
        self.pcs = (self.sender, self.other)
        for name in ("devkit", *APPS):
            self._project(name)

    def _project(self, name: str) -> None:
        remote = self.remotes / f"{name}.git"
        git(self.remotes, "init", "-q", "--bare", "-b", "main", remote.name)
        first = self.sender.root / name
        first.mkdir(exist_ok=True)
        git(first, "init", "-q", "-b", "main")
        git(first, "remote", "add", "origin", remote.as_posix())
        (first / ".gitignore").write_text("logs/\n", encoding="utf-8")
        self.merge(name, pull=False)
        git(self.other.root, "clone", "-q", remote.as_posix(), name)

    def merge(self, name: str, path: str = "", text: str = "", pull: bool = True) -> None:
        """A commit on `name`'s default branch, and every PC's checkout brought to it."""
        first = self.sender.root / name
        self.commits += 1
        target = first / (path or "work.txt")
        target.parent.mkdir(exist_ok=True)
        target.write_text(text or f"{self.commits}\n", encoding="utf-8")
        git(first, "add", "-A")
        git(first, "commit", "-q", "--no-verify", "-m", f"change {self.commits}")
        git(first, "push", "-q", "--no-verify", "origin", "HEAD:main")
        git(first, "fetch", "-q", "origin")
        if pull:
            git(self.other.root / name, "pull", "-q", "--ff-only")

    # --- Claude ----------------------------------------------------------------------------

    def dispatch(self, decision, root: Path, _launch, _problem: str = "") -> int:
        """What `fix_send.dispatch` does as far as the pass can see: a session opens. It
        leaves a transcript, and answers only while Claude is signed in."""
        if decision.action in fix_plan.NO_SESSION:
            return 0
        pc = next(pc for pc in self.pcs if pc.root == root)
        path = pc.claude / "p" / f"{len(list(pc.claude.glob('p/*')))}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {
                "type": "user",
                "timestamp": (self.now + _dt.timedelta(seconds=len(self.unread))).isoformat(),
                "message": {"role": "user", "content": f"{watch.OPENINGS[0]} Fix it."},
            },
            {
                "type": "assistant",
                "message": {"model": "claude-opus-5-6" if self.signed_in else watch.NO_REPLY},
            },
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        os.utime(path, (self.now.timestamp(), self.now.timestamp()))
        what = tuple(sorted({f.project for f in decision.failures}))
        kind = decision.failures[0].kind
        self.sessions.append((self.now, what, kind if self.signed_in else "died"))
        self.unread.append((decision, self.signed_in))
        return 0

    def finish(self) -> None:
        """What the sessions sent last tick came to, read back as `fix_loop` does: one that
        was answered fixed what it was sent at, and one that was not is given back free."""
        ledger = self.sender.root / ".worktrees" / "dispatch.json"
        worked = False
        for decision, answered in self.unread:
            if not answered:
                fix_pass.fix_ledger.mark_interrupted(
                    ledger, fix_pass.fix_ledger.decision_key(decision), "login refused"
                )
                login = fix_loop.fixer_login
                found = fix_loop.fix_findings.Finding(
                    login.LOGIN_KIND, "devkit", login.LOGIN_DETAIL
                )
                rows = triage.load(self.sender.devkit)
                fix_loop.fix_findings.record_all([found], rows, self.sender.devkit, code=())
                continue
            worked = True
            for failure in decision.failures:
                self._fixed(failure)
        self.unread = []
        if worked:
            ctx = SimpleNamespace(devkit_dir=self.sender.devkit)
            fix_loop.retire_login(ctx, self.now.isoformat(timespec="seconds"))

    def _fixed(self, failure) -> None:
        if failure.kind == fix_plan.DEPENDABOT:
            self.updates.discard(failure.project)
        elif failure.kind == fix_plan.LEDGER:
            for claim in failure.claims:
                for name in [n for n in self.failing if claim.endswith(f"-{n}")]:
                    self.failing.discard(name)
        elif failure.workflow == results.HEALTH.workflow:
            for name in [n for n in self.failing if f"::{n}" in " ".join(failure.signature)]:
                self.failing.discard(name)
        else:
            self.broken.discard(failure.project)
        if failure.project in APPS:
            self.merge(failure.project)

    # --- the scheduled jobs ----------------------------------------------------------------

    def _measure(self, command, _timeout, **_kwargs):
        name = str(command).split()[-1]
        gaps = 3 if name in self.failing else 0
        return subprocess.CompletedProcess(command, 0, f"gaps = {gaps}\n", "")

    def tests(self, pc: Pc) -> None:
        """The end-to-end and health runs of one PC, at origin's tip."""
        for name in APPS:
            checkout = pc.root / name
            if pc is self.sender:
                # Read as `e2e-pass.py` leaves it: what it runs is each project's own.
                tip = git(checkout, "rev-parse", "origin/main")
                red = name in self.broken
                results.write(
                    results.Result(
                        name,
                        results.FAILED if red else results.PASSED,
                        sha=tip,
                        base="main",
                        # Its own name: one id red in two projects is one devkit session.
                        signature=(f"tests/test_{name}.py::test_it_opens",) if red else (),
                    ),
                    pc.devkit,
                )
            if not (checkout / "checks").is_dir():
                continue
            seams = acceptance.Seams(
                root=pc.devkit,
                runner=self._measure,
                notify=lambda *_a, **_k: None,
                now=lambda: self.now.astimezone().replace(tzinfo=None),
                host=pc.host,
            )
            health.check_project(name, checkout, seams=seams, owned=pc is self.sender)

    def after_merge(self, pc: Pc, *steps) -> None:
        """The steps of that pass this is about: `_given_up` and `_watch`."""
        self.on(pc)
        journal = fix_loop.fix_findings.Journal(pc.devkit)
        cycle = after_merge_pass.Cycle(
            after_merge_pass.Seams(root=pc.devkit, host=pc.host, watch=self.look), journal
        )
        for step in steps:
            step({"devkit": SimpleNamespace(path=pc.devkit)}, cycle)
        after_merge_pass._file(cycle)

    def look(self, devkit: Path) -> list[str]:
        pc = next(pc for pc in self.pcs if pc.devkit == devkit)
        if pc.behind:
            return []
        login = {"loggedIn": self.signed_in or pc is not self.sender}

        def report(root: Path, now: _dt.datetime) -> dict:
            names = ["devkit", *APPS] if pc is self.sender else []
            return watch.report_here(
                root, now, host=pc.host, login=lambda: login, claude_root=pc.claude, projects=names
            )

        def ask(_root: Path, mine: dict):
            peers = [p for p in self.pcs if p is not pc]
            read = {p.host: watch._read(p.devkit / watch.REPORT) for p in peers if p.online}
            off = tuple(p.host for p in peers if not p.online)
            none = tuple(host for host, said in read.items() if not said)
            return watch.Fleet((mine, *filter(None, read.values())), silent=off, unknown=none)

        def push(_title: str, message: str, **_kwargs) -> bool:
            self.pushes.append((self.now, message))
            return True

        return watch.look(
            devkit, watch.Seams(ask=ask, report=report, push=push, now=lambda: self.now)
        )

    def mirror(self) -> None:
        """`ledger_mirror`, both ways between the PCs that are on."""
        copy = after_merge_pass.ledger_mirror
        for pc in self.pcs:
            for peer in (p for p in self.pcs if p is not pc and p.online and pc.online):
                self.on(peer)
                shard = copy.shard(peer.devkit)
                copy.keep(peer_dir(pc), shard["name"], shard["text"], shard["drains"])

    def on(self, pc: Pc) -> None:
        """This process is now `pc`."""
        self.patch.setenv(events.HOST_ENV, pc.host)
        self.patch.setattr(fix_pass, "REPO_ROOT", pc.devkit)
        self.patch.setattr(fix_pass.fix_red, "REPO_ROOT", pc.devkit)
        self.patch.setattr(acceptance.socket, "gethostname", lambda: pc.host)

    def _updates(self) -> list:
        return [
            fix_plan.Failure(
                kind=fix_plan.DEPENDABOT,
                project=name,
                number=0,
                title="updates",
                url="https://example.com",
                base="main",
                signature=(f"pip in {name}",),
                days_waiting=self.gap_days,
            )
            for name in sorted(self.updates)
        ]

    def tick(self, hours: int = 3) -> None:
        """The last round's sessions end, every job of every PC that is on fires once, and
        `hours` go by."""
        self.finish()
        self.table["dependabot"] = self._updates()
        awake = [pc for pc in self.pcs if pc.online]
        for pc in awake:
            self.on(pc)
            self.tests(pc)
            self.after_merge(pc, after_merge_pass._given_up)
        self.mirror()
        for pc in awake:
            self.on(pc)
            mode = fix_pass.fix_cycle.mode_here(pc.root)
            assert mode == pc.mode
            fix_pass.run(pc.root, mode, "claude", self.now)
        for pc in awake:
            self.after_merge(pc, after_merge_pass._watch)
        self.now += _dt.timedelta(hours=hours)

    def looks(self, minutes: int) -> None:
        """Only the outcome watch, every ten minutes on every PC that is on."""
        for _ in range(0, minutes, 10):
            self.now += _dt.timedelta(minutes=10)
            for pc in self.pcs:
                if pc.online:
                    self.after_merge(pc, after_merge_pass._watch)

    # --- what came of it --------------------------------------------------------------------

    def state(self, project: str, check: str, pc: Pc):
        return acceptance.load_state(project, check, pc.devkit)

    def kept_the_limit(self) -> None:
        """Never more than a day's sessions in any 24 hours, and all from the one PC."""
        starts = [when for when, _, _ in self.sessions]
        day = _dt.timedelta(days=1)
        assert max(sum(a <= b < a + day for b in starts) for a in starts) <= budget.DAILY
        assert not list(self.other.claude.glob("*/*")), "one PC sends"

    def alerts(self, pc: Pc) -> list[str]:
        rows = watch.notices.view(pc.devkit, self.now)["notices"]
        return [row["title"] for row in rows if row["attention"]]


def peer_dir(pc: Pc) -> Path:
    where = triage.peers_dir(pc.devkit)
    assert where is not None
    return where


@pytest.fixture
def week(tmp_path, world, monkeypatch) -> Week:  # noqa: F811 - the fixture imported above
    red = fix_pass.fix_red
    monkeypatch.setattr(red.fix_backlog, "ledger_failure", LEDGER_FAILURE)
    monkeypatch.setattr(red.fix_backlog, "open_prs", lambda *_a, **_k: {})
    monkeypatch.setattr(fix_loop.fix_checks, "findings", GIVEN_UP)
    monkeypatch.setattr(fix_pass.devkit_project, "known_projects", lambda: ["devkit", *APPS])
    monkeypatch.setattr(fix_send.fix_claims.job_claims, "wait_turn", lambda *_a, **_k: 0.0)
    monkeypatch.setattr(fix_send.job_claims, "free_disk_mb", lambda *_a: None)
    # No app here has a scheduled task, and asking takes four git calls a pass.
    monkeypatch.setattr(fix_loop.project_tasks, "declared", lambda *_a, **_k: {})
    world["branches"] = {name: (True, None) for name in ("devkit", *APPS)}
    made = Week(tmp_path, world, monkeypatch)
    monkeypatch.setattr(fix_send, "dispatch", made.dispatch)
    monkeypatch.setattr(fix_send, "_signed_out", lambda: not made.signed_in)

    class Clock(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return made.now.astimezone(tz)

    stamps = SimpleNamespace(**{**vars(_dt), "datetime": Clock})
    monkeypatch.setattr(events, "_dt", stamps)
    return made


def test_several_apps_break_at_once_and_a_check_fails_where_nobody_is_sent(week):
    # Three apps break at once while three have updates waiting.
    week.broken, week.updates = set(APPS), set(APPS)
    week.tick()
    first = [kind for _, _, kind in week.sessions]
    assert first[:3] == [fix_plan.LOCAL] * 3, "broken apps go before updates"
    assert len(first) == budget.DAILY, "and updates get only what the day has left"
    week.tick()
    week.tick(hours=18)
    assert len(week.sessions) == budget.DAILY and not week.broken, "spent for the day"

    # The next day, a check only the other PC can measure fails there, and it sends nobody.
    week.merge("photolab", "checks/tv-plays.toml", CHECK.format(on=OTHER, name="tv-plays"))
    week.failing = {"tv-plays"}
    for _ in range(3):
        week.tick(hours=8)
    assert "tv-plays" not in week.failing, "the sending PC heard of it and sent a session"
    assert not week.updates, "what did not fit on the first day went on the second"
    week.tick()  # a check given up on is measured again once a day
    assert week.state("photolab", "tv-plays", week.other).status == acceptance.PASSED
    assert week.pushes == [] and not week.alerts(week.sender) and not week.alerts(week.other)
    week.kept_the_limit()


@pytest.mark.parametrize(("days", "kind"), [(1.0, fix_plan.LOCAL), (4.0, fix_plan.DEPENDABOT)])
def test_a_gap_open_for_days_gets_the_days_last_session(week, days, kind):
    """2026-12-28 to 12-31: something was always broken, so no update was ever sent."""
    for _ in range(budget.DAILY - 1):
        budget.record(week.sender.devkit, budget.FIXER, "an earlier red", week.now)
    week.broken, week.updates, week.gap_days = set(APPS), {"radio"}, days
    week.tick()
    assert [sent for _, _, sent in week.sessions] == [kind]


def test_the_login_goes_and_comes_back(week):
    """2026-12-27 to 12-29 again: signed out, with other work merging all the while, a check
    used up its attempts on fixers that never ran, and nobody was told. As on 12-30, the other
    PC has no report yet when it starts."""
    week.other.behind = True
    week.merge("radio", "checks/pc-plays.toml", CHECK.format(on=SENDER, name="pc-plays"))
    week.tick()
    assert week.state("radio", "pc-plays", week.sender).status == acceptance.PASSED

    week.signed_in = False
    lost = week.now
    week.looks(60)
    assert [at - lost <= HOUR for at, _ in week.pushes] == [True], "one push, within the hour"
    assert week.alerts(week.sender)
    week.other.behind = False
    week.failing, week.broken = {"pc-plays"}, {"carameli"}
    edited = CHECK.format(on=SENDER, name="pc-plays").replace("It plays", "It plays well")
    week.merge("radio", "checks/pc-plays.toml", edited)
    for _ in range(3):
        week.merge("radio")  # unrelated work lands all the while
        week.tick(hours=12)
    week.finish()  # the pass's last try at the login, read back as dead
    week.looks(40)
    assert all(kind == "died" for _, _, kind in week.sessions)
    held = week.state("radio", "pc-plays", week.sender)
    assert (held.status, held.fails) == (acceptance.FAILED, 1), "nobody tried, so no attempt"
    assert any("nobody sent" in title for title in week.alerts(week.sender))
    assert week.alerts(week.other), "on every dashboard"
    assert len(week.pushes) == 2, "and pushed again a day on, from one PC"

    # Signed in again: both are fixed with nothing else asked of the owner.
    week.signed_in = True
    for _ in range(3):
        week.tick()
    assert not week.broken and not week.failing
    assert week.state("radio", "pc-plays", week.sender).status == acceptance.PASSED
    week.kept_the_limit()


def test_the_pc_that_sends_fixers_is_off_for_half_a_day(week):
    week.tick()
    week.sender.online = False
    week.broken = {"photolab"}
    gone = week.now
    week.looks(60)
    assert [at - gone <= HOUR for at, _ in week.pushes] == [True]
    week.tick(hours=11)
    assert not week.sessions, "a PC set not to send takes over nothing by itself"
    week.sender.online = True
    week.tick()
    week.finish()
    assert not week.broken, "and it is the first thing sent when the PC is back"
    week.kept_the_limit()
