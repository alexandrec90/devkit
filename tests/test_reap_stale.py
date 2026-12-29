"""`reap-stale.py`: the verdicts, the order, and what the pass leaves behind.

Two properties this suite is here to pin:

- **Nothing a person is in is ever a candidate.** An interactive session, a session with
  a fresh transcript, a stray server with an active session under it, and a dev server
  under a living editor all come out as `kept` -- and `status` never calls the stopper.
- **A tree is stopped once.** A session under a stray that is itself reaped is reported
  as covered, not stopped separately, and the history counts what actually ended.
"""

from __future__ import annotations

import datetime as _dt
import os
import subprocess
import time
from pathlib import Path

import pytest
from support import load_script

rc_config = load_script("scripts/rc_config.py")
rc_machine = load_script("scripts/rc_machine.py")
reap_machine = load_script("scripts/reap_machine.py")
reap = load_script("scripts/reap-stale.py")
wrap = load_script("scripts/log-wrap.py")

P = reap_machine.Process
CLAUDE = r'"C:\bin\claude.EXE"'

# The real clock, captured once: the `main` tests run with `time.time()` as "now", and a
# fixture stamped against anything else reads as negative idle -- which is "active".
NOW = time.time()
WHEN = _dt.datetime(2026, 9, 7, 15, 40)


def table():
    return [
        P(1, 0, "explorer", "explorer.exe"),
        P(10, 1, "code", "Code.exe"),
        P(12, 10, "claude", f"{CLAUDE} -w"),
        P(20, 999, "claude", f"{CLAUDE} remote-control --name carameli --spawn worktree"),
        P(21, 20, "claude", f"{CLAUDE} --print --sdk-url u --session-id cse_OLD"),
        P(22, 20, "claude", f"{CLAUDE} --print --sdk-url u --session-id cse_NEW"),
        P(30, 998, "claude", f"{CLAUDE} remote-control --name devkit --spawn same-dir"),
        P(31, 30, "claude", f"{CLAUDE} --print --sdk-url u --session-id cse_STRAYED"),
        P(40, 997, "claude", f"{CLAUDE} remote-control --name roguelike --spawn same-dir"),
        P(50, 996, "node", r'"C:\nvm\npm.exe" run dev'),
        P(51, 50, "node", r'"node" "C:\p\node_modules\vite\bin\vite.js"'),
        P(60, 10, "node", r'"node" "C:\p\node_modules\vite\bin\vite.js" --port 5300'),
    ]


def touch(path, age_seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    os.utime(path, (NOW - age_seconds, NOW - age_seconds))


@pytest.fixture(autouse=True)
def no_git_bash(monkeypatch):
    """The tables here are made up, so this machine's real MSYS pids must not touch them."""
    monkeypatch.setattr(reap_machine, "linked", lambda table: (table, ""))


@pytest.fixture
def store(tmp_path):
    """A transcript store: one session idle ten hours, one active three minutes ago, and
    the stray's session filed under the project directory, idle five hours."""
    root = tmp_path / "projects"
    touch(root / "C--ws-carameli--claude-worktrees-bridge-cse-OLD" / "a.jsonl", 10 * 3600)
    touch(root / "C--ws-carameli--claude-worktrees-bridge-cse-NEW" / "a.jsonl", 180)
    touch(rc_machine.transcript_dir(tmp_path / "devkit", root) / "a.jsonl", 5 * 3600)
    return root


def plan_for(tmp_path, store, known=(20,), projects=("carameli", "devkit", "roguelike"), **kw):
    settings = reap.Settings(**kw) if kw else reap.Settings()
    return reap.Plan(
        table=table(),
        store=store,
        settings=settings,
        root=tmp_path,
        projects=tuple(projects),
        known=frozenset(known),
        now=NOW,
    )


def verdicts(findings):
    return {finding.row.pid: finding.reap for finding in findings}


# --- settings -----------------------------------------------------------------------


def test_settings_default_when_absent_or_malformed():
    for value in (None, "", [1], {"sessionIdleMinutes": None}):
        assert reap.settings_of(value) == reap.Settings()


def test_settings_read_the_idle_window_the_switch_and_the_pattern():
    parsed = reap.settings_of(
        {"sessionIdleMinutes": 45, "devServers": False, "devServerPattern": "x"}
    )
    assert parsed == reap.Settings(
        session_idle_minutes=45, dev_servers=False, dev_server_pattern="x"
    )


@pytest.mark.parametrize("bad", [0, -5, True, "60", 1.5])
def test_an_unusable_idle_window_falls_back(bad):
    parsed = reap.settings_of({"sessionIdleMinutes": bad})
    assert parsed.session_idle_minutes == reap.DEFAULT_SESSION_IDLE_MINUTES


def test_only_a_bare_false_switches_dev_servers_off():
    assert reap.settings_of({"devServers": "false"}).dev_servers
    assert not reap.settings_of({"devServers": False}).dev_servers


def test_read_settings_reads_projects_toml(tmp_path):
    root = tmp_path / "devkit"
    root.mkdir()
    assert reap.read_settings(root) == reap.Settings(), "no projects.toml: the defaults"
    (root / "projects.toml").write_text(
        '[settings."devkit.reapStale"]\nsessionIdleMinutes = 30\n', encoding="utf-8"
    )
    assert reap.read_settings(root).session_idle_minutes == 30
    (root / "projects.toml").write_text("[settings\n", encoding="utf-8")
    assert reap.read_settings(root) == reap.Settings()


def test_the_default_window_is_longer_than_the_restart_window():
    """A stop that does not resume must wait longer than a restart that does."""
    assert reap.DEFAULT_SESSION_IDLE_MINUTES > rc_config.DEFAULT_IDLE_MINUTES


# --- sessions -----------------------------------------------------------------------


def test_an_idle_session_is_reaped_and_a_fresh_one_kept(tmp_path, store):
    findings = reap.assess_sessions(plan_for(tmp_path, store))
    assert verdicts(findings) == {21: True, 22: False, 31: True}
    by_pid = {finding.row.pid: finding for finding in findings}
    assert by_pid[21].reason == "idle 600 min"
    assert by_pid[22].reason == "idle 3 min"
    assert "cse_OLD" in by_pid[21].label and "carameli" in by_pid[21].label


def test_the_idle_window_is_the_setting(tmp_path, store):
    findings = reap.assess_sessions(plan_for(tmp_path, store, session_idle_minutes=2))
    assert verdicts(findings)[22] is True


def test_a_session_whose_activity_is_unknowable_is_kept(tmp_path):
    findings = reap.assess_sessions(plan_for(tmp_path, tmp_path / "no-store"))
    assert all(not finding.reap for finding in findings)
    assert {finding.reason for finding in findings} == {"activity unknown"}


def test_an_interactive_session_is_never_a_finding(tmp_path, store):
    assert 12 not in verdicts(reap.assess(plan_for(tmp_path, store)))


# --- strays -------------------------------------------------------------------------


def test_a_stray_is_reaped_once_nothing_live_is_under_it(tmp_path, store):
    plan = plan_for(tmp_path, store)
    findings = reap.assess_strays(plan, reap.assess_sessions(plan))
    assert verdicts(findings) == {30: True, 40: True}
    reasons = {finding.row.pid: finding.reason for finding in findings}
    assert reasons[30] == "1 idle session(s) under it"
    assert reasons[40] == "no sessions under it"


def test_a_stray_with_an_active_session_is_kept_whole(tmp_path, store):
    plan = plan_for(tmp_path, store, known=())  # the served server is now a stray too
    findings = reap.assess_strays(plan, reap.assess_sessions(plan))
    assert verdicts(findings)[20] is False
    assert {f.reason for f in findings if f.row.pid == 20} == {"1 active session(s) under it"}


def test_a_server_the_state_file_owns_is_not_this_jobs(tmp_path, store):
    plan = plan_for(tmp_path, store, known=(20, 30, 40))
    assert reap.assess_strays(plan, []) == []


def test_a_server_for_an_unserved_project_was_started_by_hand(tmp_path, store):
    plan = plan_for(tmp_path, store, projects=("carameli",))
    assert 30 not in verdicts(reap.assess_strays(plan, reap.assess_sessions(plan)))


# --- dev servers --------------------------------------------------------------------


def test_orphaned_dev_servers_are_found_and_owned_ones_are_not(tmp_path, store):
    findings = reap.assess_dev_servers(plan_for(tmp_path, store))
    assert verdicts(findings) == {50: True}
    assert findings[0].label == "dev server pid 50 `npm.exe run dev`"


def test_a_dev_server_a_living_session_started_is_not_found(tmp_path, store):
    plan = plan_for(tmp_path, store)
    plan.session_of = lambda _pid: 12
    assert reap.assess_dev_servers(plan) == []


def test_the_dev_server_label_shortens_paths_of_either_slant(tmp_path, store):
    plan = plan_for(tmp_path, store)
    plan.table = [
        P(9, 999, "node", "C:/nvm/node.exe C:/proj/node_modules/vite/bin/vite.js --host 127.0.0.1")
    ]
    assert (
        reap.assess_dev_servers(plan)[0].label
        == "dev server pid 9 `node.exe vite.js --host 127.0.0.1`"
    )


def test_dev_servers_can_be_switched_off(tmp_path, store):
    assert reap.assess_dev_servers(plan_for(tmp_path, store, dev_servers=False)) == []


# --- docker CLIs and the engine -----------------------------------------------------

DOCKER = r'"C:\Program Files\Docker\Docker\resources\bin\docker.exe"'


def docker_plan(tmp_path, store, **kw):
    plan = plan_for(tmp_path, store, **kw)
    plan.table = [
        *plan.table,
        P(70, 5844, "docker", f"{DOCKER} compose up -d --wait db", created=NOW - 3 * 3600),
        P(71, 70, "docker-compose", "docker-compose.exe up", created=NOW - 3 * 3600),
        P(72, 12, "docker", f"{DOCKER} compose down", created=NOW - 3 * 3600),
    ]
    return plan


def test_an_orphaned_docker_cli_is_reaped_and_labelled_by_what_it_runs(tmp_path, store):
    findings = reap.assess_docker_clis(docker_plan(tmp_path, store))
    assert verdicts(findings) == {70: True}
    assert findings[0].label == "docker cli pid 70 `docker compose up -d --wait`"
    assert findings[0].reason == "no living owner above it, 180 min old"


def test_a_docker_cli_this_token_cannot_read_is_kept_not_failed(tmp_path, store):
    """2026-12-19 04:00 (c503a7ee): an orphaned `docker` an administrator's SSH login had
    started was matched by image alone, and its `taskkill` answered "Access is denied",
    failing the job every half hour. A row with no command line is one this unelevated
    token could not even open, so it cannot stop it either: report it, keep it."""
    plan = docker_plan(tmp_path, store)
    plan.table = [*plan.table, P(73, 6416, "docker", "", created=NOW - 3 * 3600)]
    findings = {finding.row.pid: finding for finding in reap.assess_docker_clis(plan)}
    assert findings[70].reap
    assert not findings[73].reap
    assert "elevated" in findings[73].reason
    assert findings[73].label == "docker cli pid 73 `docker`"


def test_docker_clis_can_be_switched_off(tmp_path, store):
    assert reap.assess_docker_clis(docker_plan(tmp_path, store, docker_clis=False)) == []


def test_assess_ends_with_the_docker_clis(tmp_path, store):
    findings = reap.assess(docker_plan(tmp_path, store))
    assert findings[-1].row.pid == 70


def test_only_a_bare_false_switches_docker_clis_off():
    assert reap.settings_of({"dockerClis": "no"}).docker_clis
    assert not reap.settings_of({"dockerClis": False}).docker_clis


# --- a Chrome with no window ----------------------------------------------------------


def chrome_plan(tmp_path, store, windows, **kw):
    """A Chrome under a living `explorer`, as one started from the taskbar is."""
    plan = plan_for(tmp_path, store, **kw)
    plan.table = [
        P(1, 0, "explorer", "explorer.exe"),
        P(80, 1, "chrome", "chrome.exe", created=NOW - 3 * 3600),
        P(81, 80, "chrome", "chrome.exe --type=renderer", created=NOW - 3 * 3600),
    ]
    plan.windows = lambda: windows
    plan.pause = lambda _seconds: None
    return plan


def test_a_chrome_with_no_window_is_reaped_whole(tmp_path, store):
    findings = reap.assess(chrome_plan(tmp_path, store, {80: False}))
    assert verdicts(findings) == {80: True}
    assert findings[0].label == "chrome pid 80"
    assert findings[0].reason == "no window open, started 180 min ago"


def test_a_chrome_somebody_has_open_is_no_finding(tmp_path, store):
    assert reap.assess_chrome(chrome_plan(tmp_path, store, {80: True})) == []


def test_a_chrome_whose_windows_cannot_be_seen_is_kept(tmp_path, store):
    findings = reap.assess_chrome(chrome_plan(tmp_path, store, None))
    assert verdicts(findings) == {80: False}
    assert "cannot be seen" in findings[0].reason


def test_idle_chrome_can_be_switched_off_by_a_bare_false_alone(tmp_path, store):
    plan = chrome_plan(tmp_path, store, {80: False}, idle_chrome=False)
    assert reap.assess_chrome(plan) == []
    assert reap.settings_of({"idleChrome": "no"}).idle_chrome
    assert not reap.settings_of({"idleChrome": False}).idle_chrome


def test_assess_puts_sessions_before_strays_before_dev_servers(tmp_path, store):
    kinds = [finding.label.split()[0] for finding in reap.assess(plan_for(tmp_path, store))]
    assert kinds == ["session", "session", "session", "stray", "stray", "dev"]


# --- acting -------------------------------------------------------------------------


def test_act_stops_each_tree_once_and_writes_the_history(tmp_path, store):
    plan = plan_for(tmp_path, store)
    stopped = []
    report = reap.Pass()
    history = tmp_path / "logs" / "history.log"
    count = reap.act(
        plan, reap.assess(plan), report, lambda pid: stopped.append(pid) or "", history, WHEN
    )
    # 21 idle; 22 kept; 31 covered by 30; 30 and 40 strays; 50 dev server.
    assert stopped == [21, 30, 40, 50]
    assert count == 4
    assert report.failures == 0
    lines = report.lines
    assert any(line.endswith("-- with pid 30") and "cse_STRAYED" in line for line in lines)
    assert any(line.endswith("-- kept") and "cse_NEW" in line for line in lines)
    written = history.read_text(encoding="utf-8").splitlines()
    assert len(written) == 4
    assert written[0].startswith("2026-09-07T15:40:00 session cse_OLD")


def test_a_stop_that_fails_is_a_failure_of_the_pass(tmp_path, store):
    plan = plan_for(tmp_path, store)
    report = reap.Pass()
    count = reap.act(plan, reap.assess(plan), report, lambda pid: "access denied", None, WHEN)
    assert count == 0
    assert report.failures == 4
    assert any("could not stop: access denied" in line for line in report.lines)


def test_a_finding_not_marked_for_reaping_never_reaches_the_stopper(tmp_path, store):
    plan = plan_for(tmp_path, store)
    kept = reap.Finding(plan.table_row(22), "session x", "idle 3 min", False)
    report = reap.Pass()

    def stop(pid):
        raise AssertionError(f"stopped {pid}")

    assert reap.act(plan, [kept], report, stop, None, WHEN) == 0
    assert report.lines == ["session x: idle 3 min -- kept"]


def test_history_is_append_only_and_an_unwritable_one_is_not_fatal(tmp_path):
    path = tmp_path / "h.log"
    reap.append_history(path, "one")
    reap.append_history(path, "two")
    assert path.read_text(encoding="utf-8") == "one\ntwo\n"
    reap.append_history(tmp_path / "h.log" / "under-a-file", "three")  # a file is not a directory


def test_describe_reports_verdicts_without_a_stopper(tmp_path, store):
    report = reap.Pass()
    reap.describe(reap.assess(plan_for(tmp_path, store)), report)
    assert sum(line.endswith("-- would reap") for line in report.lines) == 5
    assert sum(line.endswith("-- kept") for line in report.lines) == 1


def test_a_pass_counts_only_the_failures():
    report = reap.Pass()
    report.say("fine")
    report.fail("not fine")
    assert (report.failures, report.lines) == (1, ["fine", "not fine"])


def test_the_plan_looks_a_row_up_by_pid(tmp_path, store):
    plan = plan_for(tmp_path, store)
    assert plan.table_row(21).ppid == 20
    with pytest.raises(KeyError):
        plan.table_row(9999)


# --- the artifact and the plan --------------------------------------------------------


def test_render_leads_with_the_stamp_the_mode_and_the_failure_count():
    text = reap.render(["a", "b"], 0, WHEN, "maintain")
    assert text == "# reap-stale 2026-09-07T15:40:00 [maintain] -- 0 failure(s)\na\nb\n"
    failed = reap.render(["a", "b"], 1, WHEN, "maintain")
    assert failed.splitlines()[:3] == [
        "# reap-stale 2026-09-07T15:40:00 [maintain] -- 1 failure(s)",
        "a",
        "b",
    ]
    assert failed.splitlines()[3] == reap.cause_line(["a", "b"], 1)


# --- the cause the ledger files -------------------------------------------------------

# The two Reap Stale failures of 2026-10-03 (9d0f1476): one defect -- a uv-hardlinked
# image mapped through another link -- on two trees, each refusing a different file.
HUSK_LINES = (
    r"session tree data-lake:social-scraper-connector-1003: could not remove its husk: "
    r"\\?\C:\ws\data-lake\.claude\worktrees\social-scraper-connector-1003\.venv\Lib"
    r"\site-packages\pyarrow\arrow.dll: Access is denied",
    r"session tree social-scraper:x-timeline-op-1003: could not remove its husk: "
    r"\\?\C:\ws\social-scraper\.claude\worktrees\x-timeline-op-1003\.venv\Lib"
    r"\site-packages\greenlet\_greenlet.cp312-win_amd64.pyd: Access is denied",
)
HUSK_KIND = "a session tree's husk could not be removed"


def test_one_defect_on_two_trees_is_one_cause_on_the_ledger():
    """9d0f1476: `log-wrap` read the cause off the pass's last line, which named the tree
    and the refused file. Its fold keeps a basename, so `arrow.dll` and `_greenlet.pyd`
    filed two groups, and the fix pass sent a fixer to re-verify a defect whose fix was
    already in review."""
    causes = {
        wrap.failure_cause(reap.render(["stopped 0 process tree(s)", line], 1, WHEN, "maintain"))
        for line in HUSK_LINES
    }
    assert causes == {f"error: {HUSK_KIND}"}


def test_the_cause_names_each_kind_once_in_a_fixed_order():
    stop = "session cse_X (pid 2, carameli): idle 600 min -- could not stop: access denied"
    lines = [HUSK_LINES[1], stop, HUSK_LINES[0], "stopped 0 process tree(s)"]
    assert reap.cause_line(lines, 3) == f"error: a process tree could not be stopped; {HUSK_KIND}"
    assert reap.cause_line(list(reversed(lines)), 3) == reap.cause_line(lines, 3)
    assert reap.cause_line(lines, 0) == ""
    assert reap.cause_line(["something nobody named"], 1) == "error: reap-stale failed"


def test_each_way_a_session_tree_fails_files_its_own_kind(tmp_path, monkeypatch):
    """Driven through `session_trees` itself, so a reworded line cannot leave its kind
    behind: an unclassified failure would read `reap-stale failed` and merge with all."""
    st = reap.session_trees
    monkeypatch.setattr(st, "admin_only", lambda path: "")
    checkout = tmp_path / "carameli"

    def tree(name, stack=False):
        path = checkout / ".claude" / "worktrees" / name
        path.mkdir(parents=True)
        if stack:
            (path / ".env").write_text(f"COMPOSE_PROJECT_NAME={name}\n", "utf-8")
        return st.Tree(path, f"agent/{name}", "abc", False)

    def run(argv):
        if argv == st.ENGINE_PROBE:  # the engine answers: the failure is the stack's
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "docker":
            return subprocess.CompletedProcess(argv, 1, "", "volume is in use")
        if "remove" in argv:
            return subprocess.CompletedProcess(argv, 255, "", "fatal: Invalid argument")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def git_refuses(argv):
        if "remove" in argv:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: validation failed")
        return run(argv)

    refused = lambda path: ("denied", [])
    # Gone, and refused in git's words rather than the filesystem's: a tree gone after a
    # *delete* refusal is reaped (ad9e1a06), so it would file no kind at all.
    gone = st.Tree(checkout / "gone", "agent/gone", "abc", False)
    reaps = {
        "a merged session tree's stack would not come down": st.reap(
            tree("stacked", stack=True), checkout, run
        ),
        "a merged session tree could not be removed after git refused it": st.reap(
            tree("husked"), checkout, run, remove=refused
        ),
        "git refused to remove a merged session tree": st.reap(gone, checkout, git_refuses),
    }
    for kind, error in reaps.items():
        line, failed = st.reap_outcome(gone.path, error)
        assert (
            failed and reap.cause_line([f"session tree carameli:x: {line}"], 1) == f"error: {kind}"
        )

    said: list[str] = []
    st.sweep_husks(checkout, [], True, said.append, lambda path: 10**9, refused)
    assert said and reap.cause_line(said, len(said)) == f"error: {HUSK_KIND}"


def test_the_artifact_lands_under_logs_in_the_named_root(tmp_path):
    reap.write_artifact("x\n", tmp_path)
    assert (tmp_path / reap.ARTIFACT).read_text(encoding="utf-8") == "x\n"


def write_settings(tmp_path, serving=("carameli",), idle: int | None = None) -> Path:
    """`tmp_path` as both devkit checkout and projects root: its `projects.toml` serves
    `serving` and sets the idle window when `idle` is given. The root, which is what the
    pass is handed."""
    names = ", ".join(f'"{name}"' for name in serving)
    text = f'[settings]\n"{rc_config.RC_SETTING}" = [{names}]\n'
    if idle is not None:
        text += f'"{reap.SETTING}" = {{sessionIdleMinutes = {idle}}}\n'
    (tmp_path / "projects.toml").write_text(text, encoding="utf-8")
    return tmp_path


def test_the_plan_reads_the_registry_settings_and_the_state_file(tmp_path, store):
    checkouts = write_settings(tmp_path, idle=30)
    (tmp_path / reap.RC_STATE).parent.mkdir()
    rc_machine.State(servers={"carameli": 20}).save(tmp_path / reap.RC_STATE)
    report = reap.Pass()
    plan = reap.build_plan(table(), checkouts, tmp_path, report, store)
    assert plan.projects == ("carameli",)
    assert plan.known == frozenset({20})
    assert plan.settings.session_idle_minutes == 30
    assert plan.root == tmp_path
    assert plan.session_of is reap.reap_machine.session_pid
    assert plan.windows is reap.idle_chrome.read_windows
    assert report.lines == []


def test_nothing_served_is_reported_and_leaves_the_pass_stray_blind(tmp_path, store):
    report = reap.Pass()
    plan = reap.build_plan(table(), tmp_path, tmp_path, report, store)
    assert plan.projects == ()
    assert report.lines and "no served projects" in report.lines[0]
    assert reap.assess_strays(plan, []) == []
    # Sessions filed under a bridge directory are still assessable by id alone.
    assert verdicts(reap.assess_sessions(plan))[21] is True


def test_the_plan_defaults_the_store_to_claudes(tmp_path):
    plan = reap.build_plan([], tmp_path, tmp_path, reap.Pass())
    assert plan.store == rc_machine.sessions_store()
    assert plan.now == pytest.approx(time.time(), abs=5)


# --- main ---------------------------------------------------------------------------


def test_parse_args_defaults_to_the_read_only_mode():
    assert reap.parse_args([]).mode == "status"
    assert reap.parse_args(["maintain"]).mode == "maintain"
    with pytest.raises(SystemExit):
        reap.parse_args(["cycle"])


def test_status_reports_and_never_stops(tmp_path, store, monkeypatch, capsys):
    checkouts = write_settings(tmp_path)
    monkeypatch.setattr(reap_machine, "read_table", lambda: (table(), ""))
    # The table's pids are made up; the machine's real ones must not answer for them.
    monkeypatch.setattr(reap_machine, "session_pid", reap_machine.no_session)
    monkeypatch.setattr(rc_machine, "sessions_store", lambda: store)
    stopped = []
    monkeypatch.setattr(reap_machine, "stop_tree", lambda pid: stopped.append(pid) or "")
    code = reap.main(["status", "--root", str(checkouts), "--devkit", str(tmp_path)])
    assert code == 0
    assert stopped == []
    out = capsys.readouterr().out
    assert "would reap" in out and "[status]" in out
    assert (tmp_path / reap.ARTIFACT).read_text(encoding="utf-8") == out
    assert not (tmp_path / reap.HISTORY).exists()


def test_maintain_stops_what_status_would_and_records_it(tmp_path, store, monkeypatch, capsys):
    write_settings(tmp_path)
    monkeypatch.setattr(reap_machine, "read_table", lambda: (table(), ""))
    monkeypatch.setattr(reap_machine, "session_pid", reap_machine.no_session)
    monkeypatch.setattr(rc_machine, "sessions_store", lambda: store)
    stopped = []
    monkeypatch.setattr(reap_machine, "stop_tree", lambda pid: stopped.append(pid) or "")
    code = reap.main(["maintain", "--root", str(tmp_path), "--devkit", str(tmp_path)])
    assert code == 0
    # Only carameli is served here, so devkit's and roguelike's servers are by-hand and
    # kept -- but an idle session is idle whoever's server spawned it.
    assert stopped == [21, 31, 50]
    assert "stopped 3 process tree(s)" in capsys.readouterr().out
    assert len((tmp_path / reap.HISTORY).read_text(encoding="utf-8").splitlines()) == 3


def test_an_unreadable_table_assesses_nothing_and_exits_red(tmp_path, monkeypatch, capsys):
    why = "the lister did not answer within 240 s"
    monkeypatch.setattr(reap_machine, "read_table", lambda: (None, why))
    code = reap.main(["maintain", "--devkit", str(tmp_path)])
    assert code == 2
    out = capsys.readouterr().out
    # The artifact says why; the cause line names only the kind, so one defect stays one
    # ledger group whatever the lister said.
    assert f"could not be read ({why})" in out
    assert out.rstrip().splitlines()[-1] == f"error: {reap.NO_TABLE}"
    assert (tmp_path / reap.ARTIFACT).is_file()


def maintained(tmp_path, monkeypatch, linked):
    """The pids a `maintain` pass stops on `table()` once `linked` has read its owners."""
    stopped = []
    monkeypatch.setattr(reap_machine, "read_table", lambda: (table(), ""))
    monkeypatch.setattr(reap_machine, "linked", linked)
    monkeypatch.setattr(reap_machine, "session_pid", reap_machine.no_session)
    monkeypatch.setattr(reap_machine, "stop_tree", lambda pid: stopped.append(pid) or "")
    assert reap.main(["maintain", "--root", str(tmp_path), "--devkit", str(tmp_path)]) == 0
    return stopped


def test_a_server_git_bash_says_a_session_owns_is_not_stopped(tmp_path, monkeypatch):
    """451d7a56: the pass ended a live session's test run, whose Windows parent was dead."""

    def under_the_session(rows):
        return [P(r.pid, 12, r.name, r.cmdline) if r.pid == 50 else r for r in rows], ""

    assert 50 in maintained(tmp_path, monkeypatch, lambda rows: (rows, ""))
    assert 50 not in maintained(tmp_path, monkeypatch, under_the_session)


def test_ownerless_reaps_only_what_git_bash_was_asked_about(tmp_path, store):
    plan = plan_for(tmp_path, store)
    row = plan.table_row(50)
    assert reap.ownerless(plan, row, "x", "why") == reap.Finding(row, "x", "why", True)
    plan.unlinked = "hung"
    assert not reap.ownerless(plan, row, "x", "why").reap


def test_nothing_is_ended_as_ownerless_while_git_bash_cannot_be_asked(
    tmp_path, store, monkeypatch, capsys
):
    assert 50 not in maintained(tmp_path, monkeypatch, lambda rows: (rows, "its `ps` hung"))
    assert "could not be asked who owns it: its `ps` hung -- kept" in capsys.readouterr().out
    plan = docker_plan(tmp_path, store)
    plan.unlinked = "its `ps` hung"
    assert verdicts(reap.assess_docker_clis(plan)) == {70: False}


def test_a_quiet_machine_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(reap_machine, "read_table", lambda: ([P(1, 0, "explorer", "")], ""))
    assert reap.main(["maintain", "--root", str(tmp_path), "--devkit", str(tmp_path)]) == 0
    assert "nothing left behind" in capsys.readouterr().out


def test_a_failed_stop_reddens_the_pass(tmp_path, store, monkeypatch):
    checkouts = write_settings(tmp_path)
    monkeypatch.setattr(reap_machine, "read_table", lambda: (table(), ""))
    monkeypatch.setattr(rc_machine, "sessions_store", lambda: store)
    monkeypatch.setattr(reap_machine, "stop_tree", lambda pid: "denied")
    assert reap.main(["reap", "--root", str(checkouts), "--devkit", str(tmp_path)]) == 2


def test_maintain_reaps_an_orphaned_docker_cli_and_records_it(tmp_path, monkeypatch, capsys):
    """The 2026-10-08 orphan: a `compose up --wait` whose parent died, hours old, under
    a Docker Desktop that is itself running. Only the orphan is stopped."""
    now = time.time()
    rows = [
        P(1, 0, "explorer", ""),
        P(40, 1, "docker desktop", "Docker Desktop.exe", created=now - 5 * 3600),
        P(41, 40, "docker", f"{DOCKER} stats --no-stream", created=now - 5 * 3600),
        P(70, 5844, "docker", f"{DOCKER} compose up -d --wait db", created=now - 3 * 3600),
    ]
    stopped = []
    monkeypatch.setattr(reap_machine, "read_table", lambda: (rows, ""))
    monkeypatch.setattr(reap_machine, "stop_tree", lambda pid: stopped.append(pid) or "")
    assert reap.main(["maintain", "--root", str(tmp_path), "--devkit", str(tmp_path)]) == 0
    assert stopped == [70]
    assert "docker cli pid 70" in capsys.readouterr().out
    history = (tmp_path / reap.HISTORY).read_text(encoding="utf-8")
    assert "docker cli pid 70" in history
