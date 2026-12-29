"""scripts/carried_sessions.py: which copy of a carried session's worktree is the older one."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import carried_sessions as carried
import pytest

HERE = "desk-here"
AWAY = "desk-away"
KEEPER = "desk-keeper"

# What `sftp -b` prints of `df` and `ls -ln`, from a real Windows server.
LISTING = """\
sftp> -df
        Size         Used        Avail       (root)    %Capacity
   975702236    512000000    463702236    463702236          52%
sftp> -ls -ln .agent-terminal-sync/machines/*.json
-rw-------    ? 0        0             300 Dec 11 11:27 .agent-terminal-sync/machines/desk-away.json
sftp> -ls -ln .agent-terminal-sync/blobs/*/*/*
-rw-------    ? 0        0            1000 Dec 11 11:27 .agent-terminal-sync/blobs/a/s/a file
drwx------    ? 0        0            4096 Dec 11 11:27 .agent-terminal-sync/blobs/a/s/folder
"""


@pytest.fixture(autouse=True)
def this_pc(monkeypatch):
    monkeypatch.delenv(carried.HOST_ENV, raising=False)
    monkeypatch.setattr(carried, "this_machine", lambda: HERE)
    monkeypatch.setattr(carried, "_cache", {})


def entry(version: str, *ancestry: str, session: str = "s1", tree: str = "", work: bool = True):
    return {
        "session_id": session,
        "version": version,
        "ancestry": list(ancestry),
        "tab": {"cwd": tree},
        "work": {"branch": "claude/x"} if work else None,
    }


def index(*entries: dict, working: tuple[str, ...] = (), schema: int = carried.SCHEMA) -> dict:
    return {"schema": schema, "entries": list(entries), "working": list(working)}


def data(tmp_path: Path, *entries: dict, host: str = KEEPER) -> Path:
    """agent-terminal's data directory on this PC, having saved `entries`."""
    folder = tmp_path / "data"
    folder.mkdir(exist_ok=True)
    if host:
        (folder / carried.HOST_FILE).write_text(f"{host}\n", encoding="utf-8-sig")
    known = {one["session_id"]: {"entry": one, "commit": None} for one in entries}
    (folder / carried.KNOWN_FILE).write_text(json.dumps(known), encoding="utf-8")
    return folder


def me(version: str = "v2", *ancestry: str) -> carried.Mine:
    return carried.Mine("s1", version, frozenset(ancestry), "C:/x")


def done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


# --- this PC ----------------------------------------------------------------------------


def test_the_data_directory_is_agent_terminals(tmp_path):
    assert carried.data_dir({"LOCALAPPDATA": str(tmp_path)}) == tmp_path / "AgentTerminal"
    assert carried.data_dir({}).parts[-3:] == ("AppData", "Local", "AgentTerminal")


def test_the_host_is_the_environments_then_the_files_then_none(tmp_path):
    folder = data(tmp_path)
    assert carried.sync_host(folder, {}) == KEEPER
    assert carried.sync_host(folder, {carried.HOST_ENV: " other "}) == "other"
    assert carried.sync_host(tmp_path / "none", {}) == ""


def test_this_machine_is_spelled_as_its_index_is(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(carried.socket, "gethostname", lambda: "Desk 1.local")
    assert carried.this_machine() == "Desk-1-local"


def test_mine_lists_sessions_with_a_worktree_of_their_own(tmp_path):
    folder = data(
        tmp_path,
        entry("v2", "v1", tree="C:/x"),
        entry("v1", session="main", tree="C:/repo", work=False),
    )
    assert carried.mine(folder) == ([carried.Mine("s1", "v2", frozenset({"v1"}), "C:/x")], "")


def test_mine_is_empty_without_a_file_and_says_why_it_cannot_read_one(tmp_path):
    assert carried.mine(tmp_path) == ([], "")
    for text in ("{", "[]", '{"s1": {}}'):
        (tmp_path / carried.KNOWN_FILE).write_text(text, encoding="utf-8")
        found, why = carried.mine(tmp_path)
        assert found == [] and "not as devkit reads it" in why


# --- the store --------------------------------------------------------------------------


def test_the_listing_gives_the_room_left_and_every_files_size():
    free, sizes = carried.parse_listing(LISTING)
    assert free == 463702236 // 1024
    assert sizes == {
        ".agent-terminal-sync/machines/desk-away.json": 300,
        ".agent-terminal-sync/blobs/a/s/a file": 1000,
    }
    assert carried.parse_listing("") == (None, {})


def test_a_look_may_only_list_and_fetch_each_step_failing_alone():
    commands = carried.batch("C:/scratch").splitlines()
    assert [line.split()[0] for line in commands] == ["-df", "-ls", "-ls", "-get"]


def test_where_the_store_is():
    assert carried.is_folder("D:\\share") and carried.is_folder("/mnt/x")
    assert not carried.is_folder(KEEPER)
    assert carried.is_here(HERE.upper()) and not carried.is_here(KEEPER)


def test_the_reason_is_sshs_last_word_and_not_its_notices():
    assert carried.reason(done(255, err="a\nrefused\n** notice\n"), "pc") == "pc: refused"


def test_a_folder_store_not_made_yet_is_empty(tmp_path):
    reading = carried.read_folder(tmp_path / carried.STORE)
    assert (reading.problem, reading.indexes, reading.store_bytes) == ("", {}, 0)


def fake_sftp(files: dict[str, str], out: str = LISTING, code: int = 0, err: str = ""):
    seen: list[tuple[list[str], str]] = []

    def run(argv, _timeout):
        commands = Path(argv[argv.index("-b") + 1]).read_text(encoding="utf-8")
        seen.append((argv, commands))
        folder = Path(commands.split('"')[1])
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        return done(code, out, err)

    return run, seen


def test_a_remote_store_is_read_in_one_batch_that_changes_nothing():
    run, seen = fake_sftp({"desk-away.json": json.dumps(index())})
    reading = carried.read_store(KEEPER, run)
    assert reading == carried.Reading("", {AWAY: index()}, 463702236 // 1024, 1300)
    [(argv, commands)] = seen
    assert argv[0] == "sftp" and argv[-1] == KEEPER and "BatchMode=yes" in argv
    assert {line.split()[0] for line in commands.splitlines()} == {"-df", "-ls", "-get"}


def test_a_store_that_does_not_answer_says_why():
    run, _ = fake_sftp({}, "", 255, "ssh: connect: timed out\n** a notice of OpenSSH's\n")
    assert carried.read_store(KEEPER, run).problem == f"{KEEPER}: ssh: connect: timed out"
    run, _ = fake_sftp({}, "", 255)
    assert carried.read_store(KEEPER, run).problem == f"{KEEPER}: sftp exited 255"


def test_no_sftp_at_all_and_a_name_that_is_no_host_are_problems():
    def missing(*_args):
        raise FileNotFoundError("sftp")

    assert "sftp" in carried.read_store(KEEPER, missing).problem
    assert "not an SSH host" in carried.read_store("-oProxyCommand=x").problem


def test_an_index_listed_but_not_fetched_is_a_problem_not_an_absence():
    run, _ = fake_sftp({})
    assert "could not read every PC's sessions" in carried.read_store(KEEPER, run).problem


def test_the_pc_that_keeps_the_store_reads_its_own_folder(tmp_path, monkeypatch):
    root = tmp_path / carried.STORE
    (root / "machines").mkdir(parents=True)
    (root / "machines" / "desk-away.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(carried.Path, "home", classmethod(lambda cls: tmp_path))
    for where in (HERE.upper(), str(root)):
        reading = carried.read_store(where)
        assert reading.problem == "" and reading.indexes == {AWAY: None}
        assert reading.store_bytes == 1 and reading.free_mb is not None
    assert carried.read_store(str(tmp_path / "gone" / "store")).problem


def test_sftp_takes_a_login_of_its_own():
    run, seen = fake_sftp({})
    carried.sftp(KEEPER, '-get x "."\n', run, "someone")
    assert "User=someone" in seen[0][0]


# --- which copy is older ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("theirs", "kind"),
    [
        (index(entry("v3", "v1", "v2")), carried.OLDER),
        (index(entry("v9", "v1")), carried.BESIDE),
        (index(entry("v2", "v1"), working=("s1",)), carried.BUSY),
        (index(entry("v2", "v1")), None),
        (index(entry("v1")), None),  # they are the older one
        (index(entry("v3", "v2", session="other")), None),
        (index(schema=99), carried.UNKNOWN),
        (index({"session_id": "s1"}), carried.UNKNOWN),
        (None, carried.UNKNOWN),
    ],
)
def test_each_relation_of_another_pcs_copy_to_this_one(theirs, kind):
    gone = carried.compare(me("v2", "v1"), {AWAY: theirs})
    assert (gone.kind if gone else None) == kind
    assert gone is None or AWAY in gone.text


def test_this_pcs_own_index_says_nothing_and_the_surest_answer_wins():
    newer = index(entry("v3", "v2"))
    assert carried.compare(me(), {HERE.upper(): newer}) is None
    gone = carried.compare(me(), {"a": None, "b": newer})
    assert gone is not None and gone.kind == carried.OLDER


def ask(tmp_path, reading: carried.Reading, state: dict | None = None, tree: str = "C:/x"):
    folder = data(tmp_path, entry("v2", "v1", tree="C:\\X"))
    return carried.gone_on(tree, folder, lambda _where: reading, state or {})


def test_an_older_copy_is_named_whatever_the_paths_case(tmp_path):
    gone = ask(tmp_path, carried.Reading("", {AWAY: index(entry("v3", "v2"))}))
    assert gone is not None and gone.kind == carried.OLDER


def test_a_tree_in_no_carried_session_never_waits_on_the_network(tmp_path):
    def never(_where):
        pytest.fail("the store was read")

    folder = data(tmp_path, entry("v2", tree="C:/x"))
    assert carried.gone_on("C:/other", folder, never, {}) is None
    (folder / carried.HOST_FILE).unlink()
    assert carried.gone_on("C:/x", folder, never, {}) is None, "carried nowhere"


def test_a_store_that_cannot_be_read_holds_a_carried_tree(tmp_path):
    gone = ask(tmp_path, carried.Reading("timed out"))
    assert gone is not None and gone.kind == carried.UNKNOWN and "timed out" in gone.text


def test_a_copy_once_older_stays_so_until_this_pcs_version_changes(tmp_path):
    """The other PC's tab closed, so its entry left the store."""
    note = {"version": "v2", "kind": carried.OLDER, "text": "away went on"}
    gone = ask(tmp_path, carried.Reading(), {"older": {"s1": note}})
    assert gone == carried.Gone(carried.OLDER, "away went on")
    assert ask(tmp_path, carried.Reading("down"), {"older": {"s1": note}}) == gone
    assert ask(tmp_path, carried.Reading(), {"older": {"s1": {**note, "version": "v1"}}}) is None
    assert ask(tmp_path, carried.Reading(), {"older": "garbled"}) is None


def test_older_now_keeps_what_was_found_and_forgets_what_was_taken_up():
    newer = carried.Reading("", {AWAY: index(entry("v3", "v2"))})
    first = carried.older_now([me()], newer, {})
    assert first["s1"]["version"] == "v2" and first["s1"]["kind"] == carried.OLDER
    assert carried.older_now([me()], carried.Reading(), {"older": first}) == first
    assert carried.older_now([me("v3", "v2")], carried.Reading(), {"older": first}) == {}
    assert carried.older_now([me()], carried.Reading("", {AWAY: None}), {}) == {}


def test_a_note_is_remembered_for_the_version_it_judged_alone():
    note = {"version": "v2", "kind": carried.BESIDE, "text": "both went on"}
    state = {"older": {"s1": note}}
    assert carried.remembered(me("v2"), state) == carried.Gone(carried.BESIDE, "both went on")
    assert carried.remembered(me("v3"), state) is None
    assert carried.remembered(me("v2"), {}) is None


def test_one_reading_serves_a_pass(monkeypatch):
    reads: list[str] = []
    monkeypatch.setattr(carried, "read_store", lambda w: reads.append(w) or carried.Reading())
    carried._cached(KEEPER)
    carried._cached(KEEPER)
    assert reads == [KEEPER]


def test_the_state_is_empty_when_missing_or_not_an_object(tmp_path):
    assert carried.read_state(tmp_path) == {}
    path = tmp_path / carried.STATE
    path.parent.mkdir()
    path.write_text("[]", encoding="utf-8")
    assert carried.read_state(tmp_path) == {}


# --- what a fixer may use ---------------------------------------------------------------


def git_says(status: str, ahead: str, code: int = 0):
    return lambda argv, _t: done(code, status if "status" in argv else ahead)


def test_a_tree_holds_its_own_work_unless_git_shows_it_does_not():
    assert not carried.holds_own("t", git_says("", "0\n"))
    assert carried.holds_own("t", git_says(" M a.py\n", "0\n"))
    assert carried.holds_own("t", git_says("", "2\n"))
    assert carried.holds_own("t", git_says("", "0\n", code=128))


def test_an_older_copy_with_nothing_of_its_own_may_be_used(monkeypatch):
    monkeypatch.setattr(carried, "gone_on", lambda tree: carried.Gone(carried.OLDER, "went on"))
    monkeypatch.setattr(carried, "holds_own", lambda tree: True)
    assert carried.not_for_a_fixer("t") == "went on"
    monkeypatch.setattr(carried, "holds_own", lambda tree: False)
    assert carried.not_for_a_fixer("t") == ""
    monkeypatch.setattr(carried, "gone_on", lambda tree: None)
    monkeypatch.setattr(carried, "holds_own", lambda tree: pytest.fail("git was asked"))
    assert carried.not_for_a_fixer("t") == ""


# --- agent-terminal's refs --------------------------------------------------------------


def test_no_script_pushes_every_ref_or_names_agent_terminals():
    """`refs/agent-terminal/*` hold uncommitted files, and `before/` the only copy of what
    a worktree had. The push gate alone names them, to refuse them."""
    scripts = Path(carried.__file__).parent
    naming = []
    for path in scripts.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert '"--mirror"' not in text, path
        if "refs/agent-terminal" in text:
            naming.append(path.relative_to(scripts).as_posix())
    assert naming == ["git_policy/branch.py"]
