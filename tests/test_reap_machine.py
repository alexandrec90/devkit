"""`reap_machine.py`: the table, the ancestry, and the three classifications.

The fixture table is the machine this was written on, reduced: an interactive session
with its MCP server, a served Remote Control server with a spawned session, a stray
server with one, and the two shapes of orphaned dev server -- one under a shell whose
owner has gone, one whose parent is gone outright -- beside a dev server a person
started. Every classification is asserted against that one table, so a change that
makes an owned process look like a leftover fails here before it fails on a desk.
"""

from __future__ import annotations

import datetime as _dt
import os
import subprocess
import sys
import time

import pytest
from support import load_script

rc_machine = load_script("scripts/rc_machine.py")
reap_machine = load_script("scripts/reap_machine.py")
win_process_table = reap_machine.win_process_table

P = reap_machine.Process

CLAUDE = r'"C:\Users\me\.local\bin\claude.EXE"'
NODE = r'"C:\nvm\v26\node.exe"'

TABLE = [
    P(0, 0, "system idle process", ""),
    P(1, 0, "explorer", "explorer.exe"),
    P(10, 1, "code", r'"C:\Code.exe"'),
    P(11, 10, "pwsh", "pwsh"),
    # An interactive session and the MCP server every session starts.
    P(12, 11, "claude", f"{CLAUDE} -w"),
    P(13, 12, "cmd", "cmd /c chrome-devtools-mcp"),
    P(14, 13, "node", f"{NODE} chrome-devtools-mcp.js"),
    # The served server (in the state file) and the session it spawned.
    P(20, 999, "claude", f"{CLAUDE} remote-control --name carameli --spawn worktree --capacity 8"),
    P(21, 20, "claude", f"{CLAUDE} --print --sdk-url https://x --session-id cse_AAA"),
    # A stray server from an earlier configuration, still spawning.
    P(30, 998, "claude", f"{CLAUDE} remote-control --name devkit --spawn same-dir --capacity 8"),
    P(31, 30, "claude", f"{CLAUDE} --print --sdk-url https://x --session-id cse_BBB"),
    # A dev server an agent's shell started; the agent has gone, the shell has not.
    P(40, 997, "bash", "bash"),
    P(41, 40, "npm", r'"C:\nvm\npm.exe" run dev'),
    P(42, 41, "node", f'{NODE} "C:\\nvm\\npm-cli.js" run dev'),
    P(43, 42, "cmd", "cmd /c vite --host"),
    P(44, 43, "node", f'{NODE} "C:\\proj\\node_modules\\vite\\bin\\vite.js" --host'),
    # A dev server a person started in an editor terminal.
    P(50, 11, "node", f'{NODE} "C:\\proj\\node_modules\\vite\\bin\\vite.js" --port 5300'),
    # A dev server whose parent is gone outright.
    P(60, 996, "node", "node C:/proj/node_modules/vite/bin/vite.js --port 4108"),
    # A session-shaped process nobody's server started.
    P(70, 11, "claude", f"{CLAUDE} --print --sdk-url https://x --session-id cse_CCC"),
]


def completed(stdout: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


# --- the table --------------------------------------------------------------------


def test_the_windows_lister_asks_for_the_columns_the_parser_reads():
    argv = reap_machine.table_argv(windows=True)
    assert argv[0] == "powershell"
    assert "-NonInteractive" in argv
    assert "ParentProcessId" in argv[-1] and "CommandLine" in argv[-1]


def test_the_posix_lister_asks_ps_for_the_same_four_columns():
    assert reap_machine.table_argv(windows=False) == ["ps", "-eo", "pid=,ppid=,comm=,args="]


def test_windows_rows_are_read_with_names_normalised_and_null_command_lines_kept():
    text = (
        '[{"ProcessId":4,"ParentProcessId":0,"Name":"System","CommandLine":null},'
        '{"ProcessId":18584,"ParentProcessId":13432,"Name":"claude.EXE",'
        '"CommandLine":"C:\\\\bin\\\\claude.EXE remote-control --name devkit"}]'
    )
    table = reap_machine.parse_windows_table(text)
    assert table == [
        P(4, 0, "system", ""),
        P(18584, 13432, "claude", r"C:\bin\claude.EXE remote-control --name devkit"),
    ]


def test_memory_and_age_are_read_when_the_lister_reports_them():
    text = (
        '{"ProcessId":7,"ParentProcessId":1,"Name":"node.exe","CommandLine":"node x",'
        '"PrivatePageCount":1048576,"WorkingSetSize":2097152,"CreationDate":"\\/Date(1757253540000)\\/"}'
    )
    row = reap_machine.parse_windows_table(text)[0]
    assert (row.private, row.rss, row.created) == (1048576, 2097152, 1757253540.0)
    assert reap_machine.parse_windows_table('{"ProcessId":7,"ParentProcessId":1}')[0].private == 0


def test_a_cim_date_is_read_in_either_spelling_and_nothing_else():
    assert reap_machine.cim_epoch("/Date(1757253540000)/") == 1757253540.0
    iso = _dt.datetime(2026, 9, 7, 13, 59, tzinfo=_dt.timezone.utc).timestamp()
    assert reap_machine.cim_epoch("2026-09-07T13:59:00+00:00") == iso
    assert reap_machine.cim_epoch("yesterday") == 0.0
    assert reap_machine.cim_epoch(None) == 0.0


def test_a_single_row_comes_back_as_an_object_and_is_still_a_table():
    text = '{"ProcessId":7,"ParentProcessId":1,"Name":"node.exe","CommandLine":"node x"}'
    assert reap_machine.parse_windows_table(text) == [P(7, 1, "node", "node x")]


@pytest.mark.parametrize("text", ["", "not json", "[1, 2]", '[{"ProcessId": true}]'])
def test_unusable_windows_output_is_an_empty_table(text):
    assert reap_machine.parse_windows_table(text) == []


def test_posix_rows_split_into_four_columns_with_free_text_last():
    text = "  1     0 systemd /sbin/init splash\n 42     1 node    node vite.js --host\nbad line\n"
    assert reap_machine.parse_posix_table(text) == [
        P(1, 0, "systemd", "/sbin/init splash"),
        P(42, 1, "node", "node vite.js --host"),
    ]


def no_native():
    """A native reader that failed, so a test reaches the PowerShell lister behind it."""
    return None, "the snapshot failed: refused"


def test_the_table_is_none_when_the_lister_fails_or_answers_nothing():
    def table(run):
        return reap_machine.process_table(run, windows=True, native=no_native)

    assert table(lambda argv: completed(returncode=1)) is None
    assert table(lambda argv: completed("[]")) is None

    def boom(argv):
        raise OSError("no powershell")

    assert table(boom) is None


def test_an_unread_table_says_why():
    def why(run):
        return reap_machine.read_table(run, windows=True, native=no_native)

    def slow(argv):
        raise subprocess.TimeoutExpired(argv, 240)

    native = "the snapshot failed: refused, and "
    assert why(slow) == (None, native + "the lister did not answer within 240 s")
    refused = completed(returncode=1)
    refused.stderr = "Get-CimInstance : Call was canceled.\nAt line:1 char:1\n"
    assert why(lambda argv: refused) == (None, native + "the lister exited 1: At line:1 char:1")
    assert why(lambda argv: completed("[]")) == (
        None,
        native + "the lister's answer held no process",
    )
    assert reap_machine.read_table(lambda argv: completed(), windows=False) == (
        None,
        "the lister's answer held no process",
    )


def test_a_windows_table_is_read_in_process_before_powershell_is_asked():
    """6114e177: the WMI query stalled past 240 s on a loaded desk, after ba883e41 had
    already raised its bound from 60 s. Asking it first is what kept failing."""

    def never(argv):
        raise AssertionError(f"the lister was spawned: {argv}")

    rows = [win_process_table.Row(7, 1, "node.EXE", "node x", private=5, rss=6, created=7.0)]
    assert reap_machine.read_table(never, windows=True, native=lambda: (rows, "")) == (
        [P(7, 1, "node", "node x", private=5, rss=6, created=7.0)],
        "",
    )


def test_a_failed_native_read_falls_back_to_the_lister():
    text = '[{"ProcessId":7,"ParentProcessId":1,"Name":"node.exe","CommandLine":"x"}]'
    assert reap_machine.read_table(
        lambda argv: completed(text), windows=True, native=lambda: ([], "")
    ) == ([P(7, 1, "node", "x")], "")
    assert reap_machine.native_table(lambda: ([], "")) == (None, "the native table held no process")


def test_posix_never_asks_the_native_reader():
    def never():
        raise AssertionError("the native reader was asked off Windows")

    assert reap_machine.process_table(
        lambda argv: completed("7 1 node x"), windows=False, native=never
    ) == [P(7, 1, "node", "x")]


def test_the_native_table_holds_this_process_with_its_command_line_and_parent():
    """The real kernel on a Windows desk; anywhere else, a decline that names why."""
    table, why = reap_machine.native_table()
    # The question `win_process_table.read` asks, so the rehearsal's faked platform is
    # answered as a Linux runner's would be.
    if sys.platform != "win32":
        assert (table, why) == (None, "the native table is only implemented on Windows")
        return
    assert table is not None
    me = next(row for row in table if row.pid == os.getpid())
    assert me.ppid == os.getppid()
    assert me.name.startswith("python")
    assert "python" in me.cmdline.lower()
    assert me.private > 0 and me.rss > 0 and 0 < me.created <= time.time()


def test_the_table_read_outlasts_a_loaded_machine(monkeypatch):
    """ba883e41: four passes in a row timed out on a loaded desk at the 60 s bound every
    other probe shares; the fallback lister has its own, inside the task's ten minutes."""
    seen = {}

    def fake_run(argv, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        return completed('[{"ProcessId":7,"ParentProcessId":1,"Name":"x","CommandLine":""}]')

    monkeypatch.setattr(reap_machine.subprocess, "run", fake_run)
    assert reap_machine.process_table(windows=True, native=no_native) == [P(7, 1, "x", "")]
    assert reap_machine.QUICK_TIMEOUT < seen["timeout"] == reap_machine.TABLE_TIMEOUT
    reap_machine.run_table_command(["x"])
    assert seen["timeout"] == reap_machine.TABLE_TIMEOUT
    assert reap_machine.TABLE_TIMEOUT <= 5 * 60  # half of `PT10M`, for the reaps after it


def test_the_table_is_read_through_the_platform_parser():
    text = '[{"ProcessId":7,"ParentProcessId":1,"Name":"node.exe","CommandLine":"x"}]'
    assert reap_machine.process_table(
        lambda argv: completed(text), windows=True, native=no_native
    ) == [P(7, 1, "node", "x")]
    assert reap_machine.process_table(lambda argv: completed("7 1 node x"), windows=False) == [
        P(7, 1, "node", "x")
    ]


def test_run_command_captures_rather_than_streaming():
    result = reap_machine.run_command([os.fsdecode(__import__("sys").executable), "-c", "print(1)"])
    assert result.stdout.strip() == "1"


def test_argv_keeps_windows_paths_whole_and_survives_an_unbalanced_quote():
    assert reap_machine.argv_of(r'"C:\a b\claude.EXE" remote-control --name x') == [
        r'"C:\a b\claude.EXE"',
        "remote-control",
        "--name",
        "x",
    ]
    assert reap_machine.argv_of('"unbalanced') == []


# --- ancestry ----------------------------------------------------------------------


def test_ancestry_walks_to_the_root_nearest_first():
    assert [row.pid for row in reap_machine.ancestors(TABLE, 14)] == [13, 12, 11, 10, 1, 0]


def test_ancestry_stops_at_a_parent_the_table_has_never_heard_of():
    assert [row.pid for row in reap_machine.ancestors(TABLE, 44)] == [43, 42, 41, 40]
    assert reap_machine.ancestors(TABLE, 60) == []


def test_ancestry_is_bounded_when_pids_form_a_loop():
    loop = [P(1, 2, "a", ""), P(2, 1, "b", "")]
    assert [row.pid for row in reap_machine.ancestors(loop, 1)] == [2]
    assert reap_machine.ancestors(TABLE, 0) == []


def test_a_chain_that_reaches_an_editor_or_a_session_is_hosted():
    assert reap_machine.is_hosted(TABLE, 14)  # under an interactive claude
    assert reap_machine.is_hosted(TABLE, 50)  # under Code


def test_a_chain_that_ends_in_a_shell_or_in_nothing_is_not():
    assert not reap_machine.is_hosted(TABLE, 44)
    assert not reap_machine.is_hosted(TABLE, 60)


def git_bash_run(session):
    """451d7a56 as Windows lists it: `timeout`'s parent 9160 was the bash it replaced."""
    return [
        *TABLE,
        P(21100, session, "bash", "bash -c ..."),
        P(8584, 9160, "timeout", "timeout 600 python scripts/run-tests.py"),
        P(17420, 8584, "timeout", "timeout 600 python scripts/run-tests.py"),
        P(17532, 17420, "python", "python scripts/run-tests.py"),
        P(3096, 17532, "python", "python.exe -m pytest --basetemp pytest-dqpr6ef8"),
    ]


GIT_BASH_LINKS = {21100: (), 8584: (21100,), 17532: (8584, 21100)}


def test_a_run_git_bash_started_is_owned_by_the_session_its_shell_is_under():
    """The reap pass ended a session's live test run, started through `timeout`."""
    table = git_bash_run(session=12)
    assert 3096 in {row.pid for row in reap_machine.dev_servers(table)}
    table, why = reap_machine.linked(table, lambda: (GIT_BASH_LINKS, ""))
    assert why == ""
    assert 3096 not in {row.pid for row in reap_machine.dev_servers(table)}


def test_a_git_bash_run_whose_session_has_gone_is_still_an_orphan():
    table, _ = reap_machine.linked(git_bash_run(session=997), lambda: (GIT_BASH_LINKS, ""))
    assert 3096 in {row.pid for row in reap_machine.dev_servers(table)}


def test_linking_takes_the_nearest_ancestor_listed_and_leaves_the_rest_alone():
    table = [P(1, 0, "bash", ""), P(5, 99, "python", ""), P(6, 98, "python", "")]
    links = {5: (77, 1), 6: (77,)}
    rows, _ = reap_machine.linked(table, lambda: (links, ""))
    assert [(row.pid, row.ppid) for row in rows] == [(1, 0), (5, 1), (6, 98)]


def test_unreadable_links_leave_the_table_and_say_why():
    assert reap_machine.linked(TABLE, lambda: (None, "no answer")) == (TABLE, "no answer")


def test_shells_are_not_hosts_because_an_orphan_is_a_shell_whose_owner_left():
    for shell in ("bash", "pwsh", "cmd", "powershell", "python"):
        assert shell not in reap_machine.HOSTS
    for host in ("claude", "code", "windowsterminal", "svchost"):
        assert host in reap_machine.HOSTS


# --- Remote Control rows -------------------------------------------------------------


def test_a_named_server_is_recognised_by_its_mode_and_name():
    assert reap_machine.rc_daemon_name(TABLE[7]) == "carameli"
    assert reap_machine.daemons(TABLE) == {20: "carameli", 30: "devkit"}


@pytest.mark.parametrize(
    "cmdline",
    [
        f"{CLAUDE} -p 'fix remote-control'",  # the word, not the mode
        f"{CLAUDE} remote-control --spawn worktree",  # no --name: not devkit's
        f"{CLAUDE} remote-control --name",  # truncated
        f"{NODE} remote-control --name x",  # not claude
    ],
)
def test_anything_else_is_not_a_server(cmdline):
    name = "node" if cmdline.startswith(NODE) else "claude"
    assert reap_machine.rc_daemon_name(P(1, 0, name, cmdline)) == ""


def test_a_spawned_session_is_recognised_by_sdk_url_and_session_id():
    assert reap_machine.spawned_session_id(TABLE[8]) == "cse_AAA"
    assert reap_machine.spawned_session_id(TABLE[4]) == ""  # interactive: no --sdk-url
    assert reap_machine.spawned_session_id(P(1, 0, "claude", f"{CLAUDE} --sdk-url u")) == ""
    assert reap_machine.spawned_session_id(P(1, 0, "node", "node --sdk-url u --session-id s")) == ""


def test_sessions_are_only_the_children_of_named_servers():
    found = reap_machine.sessions(TABLE)
    assert found == [
        reap_machine.Session(TABLE[8], "cse_AAA", "carameli"),
        reap_machine.Session(TABLE[10], "cse_BBB", "devkit"),
    ]
    assert 70 not in {s.row.pid for s in found}


# --- activity ----------------------------------------------------------------------


def touch(path, age_seconds, now):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    os.utime(path, (now - age_seconds, now - age_seconds))


def test_activity_finds_a_worktree_session_by_the_id_in_its_store_directory(tmp_path):
    now = time.time()
    store = tmp_path / "projects"
    bridge = store / "C--ws-devkit--claude-worktrees-bridge-cse-01ABC"
    touch(bridge / "a.jsonl", 3600, now)
    touch(bridge / "b.jsonl", 60, now)
    touch(store / "C--ws-devkit" / "c.jsonl", 5, now)  # the project's own, not this session's
    latest = reap_machine.session_activity("cse_01ABC", tmp_path / "devkit", store)
    assert latest == pytest.approx(now - 60, abs=2)


def test_activity_falls_back_to_the_project_directory_for_an_in_place_session(tmp_path):
    now = time.time()
    store = tmp_path / "projects"
    project = tmp_path / "devkit"
    touch(rc_machine.transcript_dir(project, store) / "c.jsonl", 300, now)
    latest = reap_machine.session_activity("cse_NOPE", project, store)
    assert latest == pytest.approx(now - 300, abs=2)


def test_activity_is_unknown_without_a_store_or_without_anywhere_to_look(tmp_path):
    assert reap_machine.session_activity("cse_X", tmp_path, tmp_path / "missing") is None
    (tmp_path / "projects").mkdir()
    assert reap_machine.session_activity("cse_X", None, tmp_path / "projects") is None


def test_a_project_the_store_has_never_seen_is_infinitely_idle(tmp_path):
    (tmp_path / "projects").mkdir()
    assert reap_machine.session_activity("cse_X", tmp_path / "new", tmp_path / "projects") == 0.0


def test_newest_transcript_ignores_a_directory_with_none(tmp_path):
    assert reap_machine.newest_transcript(tmp_path) == 0.0


# --- dev servers -------------------------------------------------------------------


def test_orphaned_dev_servers_are_the_top_of_each_unowned_tree():
    assert [row.pid for row in reap_machine.dev_servers(TABLE)] == [41, 60]


def test_a_dev_server_under_an_editor_or_a_session_is_owned():
    owned = [
        *TABLE,
        P(80, 12, "node", f'{NODE} "C:\\proj\\node_modules\\vitest\\vitest.mjs" run'),
    ]
    assert 50 not in {row.pid for row in reap_machine.dev_servers(owned)}
    assert 80 not in {row.pid for row in reap_machine.dev_servers(owned)}


def test_only_a_runtime_image_can_be_a_dev_server():
    """An editor names the file it has open on its command line; `vite.config.ts` is not
    a vite server."""
    editor = [P(1, 999, "code", r'"C:\Code.exe" C:\proj\vite.config.ts')]
    assert reap_machine.dev_servers(editor) == []


@pytest.mark.parametrize(
    "cmdline",
    [
        r'"C:\nvm\node.exe" "C:\p\node_modules\vite\bin\vite.js" --host',
        r'"node" "C:\p\node_modules\.bin\\..\vitest\vitest.mjs" run',
        r'"C:\nvm\node.exe" "C:\nvm\node_modules\npm\bin\npm-cli.js" run dev -- --port 1',
        r'"C:\nvm\npm.exe" run dev',
        "node node_modules/.bin/next dev",
        "node webpack serve",
    ],
)
def test_the_default_pattern_names_the_servers_agents_start(cmdline):
    assert reap_machine.dev_servers([P(1, 999, "node", cmdline)]) == [P(1, 999, "node", cmdline)]


@pytest.mark.parametrize(
    "cmdline",
    [
        r'"C:\nvm\node.exe" chrome-devtools-mcp.js',
        r'"C:\nvm\node.exe" C:\p\scripts\invite.js',  # `invite` is not `vite`
        "node C:/next-app/server.js",  # `next` in a path, no `dev`
    ],
)
def test_the_default_pattern_leaves_other_node_processes_alone(cmdline):
    assert reap_machine.dev_servers([P(1, 999, "node", cmdline)]) == []


PYTHON = r'"C:\p\.venv\Scripts\python.exe"'


@pytest.mark.parametrize(
    ("image", "cmdline"),
    [
        ("python", f"{PYTHON} -m pytest tests/test_a.py -q"),
        ("python", "python -m pytest"),
        ("py", "py -3 -m pytest -x"),
        ("pytest", r'"C:\p\.venv\Scripts\pytest.exe" tests'),
        ("pytest", "pytest -q"),
    ],
)
def test_an_ownerless_pytest_is_reaped_like_a_dev_server(image, cmdline):
    """58c73e03: a PowerShell tool call cut off mid-run left `python -m pytest` alive
    with no owner, holding pytest's temp root and failing every other run's teardown
    with WinError 5 -- and the orphan rule named node images only."""
    row = P(1, 999, image, cmdline)
    assert reap_machine.dev_servers([row]) == [row]


def test_a_pytest_under_a_live_session_is_owned_and_its_workers_are_not_listed():
    """The run a session is waiting on is not a leftover; an orphaned run is returned at
    its top only, since `taskkill /T` takes its xdist workers with it."""
    table = [
        *TABLE,
        P(90, 12, "python", f"{PYTHON} -m pytest -n 4"),
        P(91, 997, "python", f"{PYTHON} -m pytest -n 4"),
        P(92, 91, "python", f"{PYTHON} -m pytest -n 4"),
    ]
    pids = [row.pid for row in reap_machine.dev_servers(table)]
    assert 90 not in pids and 92 not in pids and 91 in pids


@pytest.mark.parametrize(
    "cmdline",
    [
        r'python scripts\harness_triage.py --note "pytest held the temp root"',
        "python -m pytest_cov_report",
        r'"C:\p\.venv\Scripts\python.exe" scripts\run-tests.py',
        "python -c 'import pytest'",
    ],
)
def test_a_python_command_line_that_merely_names_pytest_is_not_a_run(cmdline):
    assert reap_machine.dev_servers([P(1, 999, "python", cmdline)]) == []


SHIMMED = [
    P(12, 1, "claude", f"{CLAUDE} -w", created=100.0),
    P(15, 1, "node", "node other.js", created=100.0),
    # npm's launcher is a `#!/usr/bin/env bash` script: MSYS replaced the process that
    # started this bash, so its parent pid names nothing.
    P(20, 995, "bash", "bash npm run dev", created=200.0),
    P(21, 20, "node", f'{NODE} "C:\\nvm\\npm-cli.js" run dev', created=201.0),
    P(22, 20, "python", "python -m pytest", created=201.0),
]


@pytest.mark.parametrize(
    ("session", "reaped"),
    [
        pytest.param(12, False, id="its-session-is-alive"),
        pytest.param(77, True, id="its-session-has-ended"),
        pytest.param(15, True, id="the-pid-is-something-else-now"),
        pytest.param(0, True, id="no-session-started-it"),
        pytest.param(None, False, id="unreadable-is-busy"),
    ],
)
def test_a_dev_server_whose_chain_broke_is_owned_by_the_session_it_names(session, reaped):
    """27b8443c: `npm run dev` in a live session's background shell was reaped within 15
    minutes, twice, as `no living owner above it`."""
    found = {row.pid for row in reap_machine.dev_servers(SHIMMED, session_of=lambda _: session)}
    assert (21 in found) is reaped
    assert 22 in found, "a cut-off pytest is a leftover while its session lives (58c73e03)"


def test_a_session_younger_than_the_server_is_a_recycled_pid():
    server = SHIMMED[3]
    assert reap_machine.held_by_session(SHIMMED, server, lambda _: 12)
    table = [P(12, 1, "claude", CLAUDE, created=900.0), *SHIMMED[2:]]
    assert not reap_machine.held_by_session(table, server, lambda _: 12)


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"CLAUDE_PID": "25336"}, 25336),
        ({"PATH": "x"}, 0),
        ({"CLAUDE_PID": "soon"}, 0),
        (None, None),
    ],
)
def test_the_session_pid_is_read_off_the_environment(environment, expected):
    assert reap_machine.session_pid(5, lambda _: environment, windows=True) == expected
    assert reap_machine.session_pid(5, lambda _: environment, windows=False) == 0


def test_the_pattern_is_a_parameter():
    custom = [P(1, 999, "node", "node my-server.js")]
    assert reap_machine.dev_servers(custom, pattern=r"my-server") == custom
    assert reap_machine.dev_servers(custom) == []


# --- docker CLIs --------------------------------------------------------------------

NOW = 1_800_000_000.0
OLD = NOW - 2 * reap_machine.DOCKER_CLI_MIN_AGE_SECONDS
DOCKER = r'"C:\Program Files\Docker\Docker\resources\bin\docker.exe"'


def docker_table():
    """The 2026-10-08 machine: an orphaned `compose up --wait` and its plugin child, a
    harness's `compose down` under a live python under a live session, and Docker
    Desktop's own `docker stats` under a Docker Desktop whose launcher has exited."""
    return [
        P(1, 0, "explorer", "explorer.exe"),
        P(10, 1, "claude", "claude"),
        P(11, 10, "python", "python fix.py", created=OLD),
        P(12, 11, "docker", f"{DOCKER} compose -p x down -v", created=OLD),
        P(20, 5844, "docker", f"{DOCKER} compose up -d --wait db", created=OLD),
        P(21, 20, "docker-compose", "docker-compose.exe compose up -d --wait db", created=OLD),
        P(30, 777, "docker desktop", '"Docker Desktop.exe"', created=OLD),
        P(31, 30, "com.docker.backend", "com.docker.backend.exe", created=OLD),
        P(32, 30, "docker", f"{DOCKER} stats --no-stream", created=OLD),
        P(33, 31, "docker", f"{DOCKER} version", created=OLD),
    ]


def test_an_orphaned_docker_cli_is_reaped_at_its_top_only():
    assert [row.pid for row in reap_machine.docker_clis(docker_table(), NOW)] == [20]


def test_a_docker_cli_with_a_live_owner_is_never_in_scope():
    """The CLIs that piled up behind the wedged engine had owners -- a harness, Docker
    Desktop itself -- and cleared once the engine restarted. Reaping them would have
    broken the harness's teardown and the dashboard, and fixed nothing."""
    pids = {row.pid for row in reap_machine.docker_clis(docker_table(), NOW)}
    assert not pids & {12, 32, 33}


def test_a_young_or_undated_orphan_is_kept():
    young = NOW - reap_machine.DOCKER_CLI_MIN_AGE_SECONDS + 60
    rows = [
        P(20, 5844, "docker", f"{DOCKER} compose up -d", created=young),
        P(40, 5845, "docker", f"{DOCKER} build .", created=0.0),
    ]
    assert reap_machine.docker_clis(rows, NOW) == []
    exactly = [P(20, 5844, "docker", "docker ps", created=NOW - 60)]
    assert reap_machine.docker_clis(exactly, NOW, min_age=60) == exactly


def test_only_a_docker_image_is_a_docker_cli():
    """A command line that names docker is an editor, a shell or a script, not a CLI."""
    rows = [
        P(1, 999, "python", "python scripts/docker-maint.py up", created=OLD),
        P(2, 999, "bash", "bash -c 'docker compose up'", created=OLD),
        P(3, 999, "com.docker.backend", "com.docker.backend.exe", created=OLD),
    ]
    assert reap_machine.docker_clis(rows, NOW) == []


def test_docker_desktop_hosts_docker_clis_and_nothing_else():
    """Its own `docker stats` is owned; a vite under it is still an orphan, since the
    docker hosts are not `HOSTS`."""
    assert "docker desktop" not in reap_machine.HOSTS
    assert reap_machine.HOSTS <= reap_machine.DOCKER_HOSTS
    rows = [*docker_table(), P(34, 30, "node", r'"node" C:\p\node_modules\vite\bin\vite.js')]
    assert 34 in {row.pid for row in reap_machine.dev_servers(rows)}


# --- stopping ----------------------------------------------------------------------


def test_alive_is_read_off_tasklist_and_unknown_is_alive():
    row = '"claude.exe","123","Console","1","100 K"\n'
    assert reap_machine.pid_alive(123, lambda argv: completed(row), windows=True)
    assert not reap_machine.pid_alive(123, lambda argv: completed("INFO: none"), windows=True)
    assert reap_machine.pid_alive(123, lambda argv: completed(returncode=1), windows=True)

    def boom(argv):
        raise OSError("no tasklist")

    assert reap_machine.pid_alive(123, boom, windows=True)


def test_alive_off_windows_asks_the_kernel(monkeypatch):
    """Through a stubbed `os.kill`, never the real one: on Windows `os.kill(pid, 0)` is
    `TerminateProcess`, and the real probe on the test's own pid killed the whole pytest
    run at 45% on every local pass, with no summary to say so."""
    asked = []

    def kill(pid, sig):
        asked.append((pid, sig))
        if pid == 4242:
            raise ProcessLookupError
        if pid == 4243:
            raise PermissionError

    monkeypatch.setattr(reap_machine.os, "kill", kill)
    assert reap_machine.pid_alive(4241, windows=False)
    assert not reap_machine.pid_alive(4242, windows=False)
    assert reap_machine.pid_alive(4243, windows=False), "denied is alive, not gone"
    assert asked == [(4241, 0), (4242, 0), (4243, 0)]


def test_stop_is_polite_first_and_forces_only_what_survives():
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "tasklist":
            return completed("INFO: No tasks are running")
        return completed()

    error = reap_machine.stop_tree(
        41, run, sleep=lambda s: calls.append(("sleep", s)), windows=True
    )
    assert error == ""
    assert calls[0] == ["taskkill", "/PID", "41", "/T"]
    assert ("sleep", reap_machine.STOP_GRACE_SECONDS) in calls
    assert not any("/F" in call for call in calls if isinstance(call, list))


def test_stop_escalates_when_the_polite_ask_is_ignored():
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "tasklist":
            return completed('"node.exe","41","Console","1","100 K"\n')
        return completed()

    assert reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True) == ""
    assert ["taskkill", "/PID", "41", "/T", "/F"] in calls


def test_stop_reports_a_force_that_failed_and_a_runner_that_raised():
    def refuse(argv):
        if argv[0] == "tasklist":
            return completed('"node.exe","41","Console","1","100 K"\n')
        return completed("", returncode=1) if "/F" in argv else completed()

    assert "taskkill failed" in reap_machine.stop_tree(
        41, refuse, sleep=lambda s: None, windows=True
    )

    def boom(argv):
        raise subprocess.TimeoutExpired(argv, 1)

    assert reap_machine.stop_tree(41, boom, sleep=lambda s: None, windows=True)


# Verbatim from logs/reap-stale.log, 2026-10-03 15:45: `taskkill /T /F` exits non-zero
# over children that had already gone, and every pid it named was gone a minute later.
_TREE_ALREADY_GONE = (
    "ERROR: The process with PID 16172 (child process of PID 20512) could not be terminated.\n"
    "Reason: There is no running instance of the task.\n\n"
    "ERROR: The process with PID 20512 (child process of PID 9256) could not be terminated.\n"
    "Reason: The operation attempted is not supported.\n"
)


def _force_complains(alive_after_force: set[int]):
    """A runner whose polite ask is ignored and whose `/F` exits 128 with the errors above;
    after the `/F`, only `alive_after_force` still answers `tasklist`."""
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "tasklist":
            pid = int(argv[2].split()[-1])
            forced = any("/F" in call for call in calls)
            if not forced or pid in alive_after_force:
                return completed(f'"node.exe","{pid}","Console","1","100 K"\n')
            return completed("INFO: No tasks are running which match the specified criteria.")
        if "/F" in argv:
            return subprocess.CompletedProcess(argv, 128, stdout="", stderr=_TREE_ALREADY_GONE)
        return completed()

    return run, calls


def test_a_force_that_complains_about_a_tree_already_gone_is_a_success():
    run, calls = _force_complains(alive_after_force=set())
    assert reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True) == ""
    probed = {int(call[2].split()[-1]) for call in calls if call[0] == "tasklist"}
    assert probed >= {41, 16172, 20512}, "every pid taskkill named is checked, not only the root"


def test_a_force_that_complains_reports_only_what_survived():
    run, _ = _force_complains(alive_after_force={20512})
    error = reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True)
    assert "20512" in error and "still running" in error

    run, _ = _force_complains(alive_after_force={41})
    assert "41" in reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True)


def test_the_parent_a_taskkill_complaint_names_is_not_a_survivor():
    """2026-12-19 04:00 (c503a7ee): "The process with PID 3328 (child process of PID 6416)"
    named the root's living parent, which the pass never asked to stop, and the report
    said "still running: pid 3328, 6416". Only the pids taskkill failed to end count."""
    run, _ = _force_complains(alive_after_force={9256})
    assert reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True) == ""

    run, _ = _force_complains(alive_after_force={20512, 9256})
    error = reap_machine.stop_tree(41, run, sleep=lambda s: None, windows=True)
    assert "pid 20512 --" in error and "9256," not in error


def test_stop_off_windows_says_so_rather_than_pretending():
    assert "Windows" in reap_machine.stop_tree(41, lambda argv: completed(), windows=False)
