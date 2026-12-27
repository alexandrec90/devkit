"""Tests for scripts/resume-sessions.py (the "reopen my last N sessions" task).

The properties worth pinning are the ones that decide *which* four sessions come back,
because every one of them is a way for a real session to be silently displaced by
something that is not a session at all: a subagent's transcript, an abandoned window, a
box that no longer exists. The ordering is the other half — "chronological" is the whole
request, and a single sort satisfies "most recent four" while getting it backwards.
"""

import json
import os
from pathlib import Path

import pytest

from support import REPO_ROOT, devkit_project, load_script

rs = load_script("scripts/resume-sessions.py")
agent_models = load_script("scripts/agent_models.py")
fix_prompts = load_script("scripts/fix_prompts.py")
watchdog = load_script("scripts/fix-pass-watchdog.py")


# --- fixtures ---------------------------------------------------------------


def write_transcript(
    store: Path,
    session_id: str,
    *,
    cwd: Path,
    prompt: str = "do the thing",
    slug: str = "proj",
    mtime: float | None = None,
    sidechain: bool = False,
    extra: list[dict] | None = None,
) -> Path:
    """A transcript shaped like the real store: `<store>/<slug>/<session>.jsonl`."""
    records: list[dict] = [
        {"type": "mode", "mode": "normal", "sessionId": session_id},
        {
            "type": "user",
            "isSidechain": sidechain,
            "cwd": str(cwd),
            "sessionId": session_id,
            "message": {"role": "user", "content": prompt},
        },
    ]
    records += extra or []
    directory = store / slug
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def write_codex_rollout(
    store: Path,
    session_id: str,
    *,
    cwd: Path,
    prompt: str = "do the Codex thing",
    mtime: float | None = None,
) -> Path:
    """A rollout shaped like `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`."""
    records = [
        {
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": str(cwd), "source": "cli"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "# AGENTS.md instructions\ncontext"},
                    {"type": "input_text", "text": f"<environment_context>{cwd}"},
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
    ]
    directory = store / "2026" / "08" / "10"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-2026-08-10T12-00-00-{session_id}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def session(name: str, mtime: float, cwd: Path, prompt: str = "topic", agent: str = "claude"):
    """One `Session`. Deliberately unannotated: `rs` is loaded by path, so mypy has no
    name to resolve `rs.Session` against and reports the annotation as undefined."""
    return rs.Session(agent=agent, session_id=name, cwd=cwd, prompt=prompt, mtime=mtime)


# --- reading a transcript ----------------------------------------------------


def test_head_records_stops_at_the_line_limit(tmp_path):
    """A megabyte session must not be parsed to find a cwd that is in line two."""
    path = tmp_path / "big.jsonl"
    path.write_text("".join(json.dumps({"n": i}) + "\n" for i in range(50)), encoding="utf-8")
    assert len(rs.head_records(path, max_lines=10)) == 10


def test_head_records_stops_at_the_byte_limit(tmp_path):
    path = tmp_path / "fat.jsonl"
    path.write_text(
        "".join(json.dumps({"pad": "x" * 500}) + "\n" for _ in range(20)), encoding="utf-8"
    )
    assert len(rs.head_records(path, max_bytes=1200)) < 20


def test_a_half_written_last_line_is_skipped_not_fatal(tmp_path):
    """The store is append-only; a LIVE session's final line can be mid-write."""
    path = tmp_path / "live.jsonl"
    path.write_text(json.dumps({"type": "mode"}) + '\n{"type": "us', encoding="utf-8")
    assert rs.head_records(path) == [{"type": "mode"}]


def test_an_unreadable_transcript_yields_no_records(tmp_path):
    assert rs.head_records(tmp_path / "does-not-exist.jsonl") == []


# --- sidechains --------------------------------------------------------------


def test_a_subagents_transcript_is_a_sidechain():
    assert rs.is_sidechain([{"type": "user", "isSidechain": True}])


def test_a_parent_that_later_spawned_a_subagent_is_not_a_sidechain():
    """`any()` over the head would throw away every session that used a subagent."""
    records = [
        {"type": "user", "isSidechain": False},
        {"type": "user", "isSidechain": True},
    ]
    assert not rs.is_sidechain(records)


def test_records_with_no_flag_at_all_are_not_sidechains():
    assert not rs.is_sidechain([{"type": "mode"}])


# --- the opening prompt ------------------------------------------------------


def test_first_prompt_reads_a_plain_string_message():
    records = [{"type": "user", "message": {"role": "user", "content": "fix the gate"}}]
    assert rs.claude_first_prompt(records) == "fix the gate"


def test_first_prompt_reads_text_blocks_and_ignores_tool_results():
    records = [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "content": "hook error"},
                ],
            },
        },
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "real prompt"}]},
        },
    ]
    assert rs.claude_first_prompt(records) == "real prompt"


def test_injected_wrappers_do_not_become_the_title():
    """A slash command's expansion is a user-role record nobody typed."""
    records = [
        {
            "type": "user",
            "message": {"role": "user", "content": "<command-name>/ship</command-name>"},
        },
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
        {"type": "user", "message": {"role": "user", "content": "<system-reminder>ctx"}},
        {"type": "user", "message": {"role": "user", "content": "the actual ask"}},
    ]
    assert rs.claude_first_prompt(records) == "the actual ask"


def test_a_session_nobody_typed_in_has_no_prompt():
    assert rs.claude_first_prompt([{"type": "mode"}, {"type": "assistant"}]) == ""


RELAYED = (
    "Another Claude session sent a message:\n"
    '<cross-session-message from="uds:\\\\.\\pipe\\x" from-name="sib-39" from-mode="bypass">\n'
    "Please move the tray rows\n"
    "second line\n"
    "</cross-session-message>"
)


def test_a_session_another_session_started_is_titled_by_what_it_was_asked():
    records = [
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": RELAYED}},
    ]
    assert rs.relayed_prompt(records) == "Please move the tray rows"


def test_an_ordinary_session_relays_nothing():
    records = [{"type": "user", "message": {"role": "user", "content": "hello"}}]
    assert rs.relayed_prompt(records) == ""


def test_a_session_another_session_started_is_resumable(tmp_path):
    """Found on the real desk: two working sessions of a megabyte each, open in tabs, read
    as "never prompted" because nobody had typed in them, so nothing could reopen them."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    (store / "proj").mkdir(parents=True)
    path = store / "proj" / "relayed.jsonl"
    record = {
        "type": "user",
        "isMeta": True,
        "cwd": str(cwd),
        "message": {"role": "user", "content": RELAYED},
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert rs.parse_claude_session(path).prompt == "Please move the tray rows"


def test_a_typed_prompt_outranks_a_relayed_one(tmp_path):
    """What the person said is what they will recognise the tab by."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    relayed = {"role": "user", "content": RELAYED}
    path = write_transcript(
        store, "both", cwd=cwd, prompt="typed", extra=[{"type": "user", "message": relayed}]
    )
    assert rs.parse_claude_session(path).prompt == "typed"


def test_codex_first_prompt_skips_injected_context():
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "# AGENTS.md instructions\npolicy"},
                    {
                        "type": "input_text",
                        "text": "<environment_context>cwd</environment_context>",
                    },
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "resume Codex sessions"}],
            },
        },
    ]
    assert rs.codex_first_prompt(records) == "resume Codex sessions"


# --- parsing one session -----------------------------------------------------


def test_parse_session_reads_the_id_cwd_and_prompt(tmp_path):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    path = write_transcript(store, "abc-123", cwd=cwd, prompt="add the task", mtime=1000.0)
    parsed = rs.parse_claude_session(path)
    assert parsed is not None
    assert (parsed.session_id, parsed.cwd, parsed.prompt, parsed.mtime) == (
        "abc-123",
        cwd,
        "add the task",
        1000.0,
    )


def test_the_id_comes_from_the_filename_not_the_records(tmp_path):
    """The filename is the key `--resume` looks up; a copied transcript disagrees."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    path = write_transcript(store, "recorded-id", cwd=cwd)
    renamed = path.with_name("filename-id.jsonl")
    path.rename(renamed)
    assert rs.parse_claude_session(renamed).session_id == "filename-id"


def test_a_sidechain_transcript_is_not_resumable(tmp_path):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    path = write_transcript(store, "sub", cwd=cwd, sidechain=True)
    assert rs.parse_claude_session(path) is None


def test_a_session_opened_and_abandoned_is_not_resumable(tmp_path):
    """It is recent enough to displace a real session, and there is nothing in it."""
    store = tmp_path / "store"
    (store / "proj").mkdir(parents=True)
    path = store / "proj" / "empty.jsonl"
    path.write_text(json.dumps({"type": "mode", "cwd": str(tmp_path)}) + "\n", encoding="utf-8")
    assert rs.parse_claude_session(path) is None


def test_a_transcript_with_no_cwd_is_not_resumable(tmp_path):
    store = tmp_path / "store"
    (store / "proj").mkdir(parents=True)
    path = store / "proj" / "nowhere.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    assert rs.parse_claude_session(path) is None


def test_collect_walks_every_project_directory(tmp_path):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "one", cwd=cwd, slug="proj-a")
    write_transcript(store, "two", cwd=cwd, slug="proj-b")
    write_transcript(store, "sub", cwd=cwd, slug="proj-b", sidechain=True)
    assert {s.session_id for s in rs.collect(store, "claude")} == {"one", "two"}


def test_a_fixer_session_is_not_collected(tmp_path):
    """The fix pass opens a batch a run; resuming them would crowd out the person's own."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "mine", cwd=cwd, prompt="add the task")
    write_transcript(store, "fixer", cwd=cwd, prompt=fix_prompts.ROLE + " Fix PR #12.")
    write_codex_rollout(tmp_path / "codex", "codex-fixer", cwd=cwd, prompt=fix_prompts.ROLE)
    assert [s.session_id for s in rs.collect(store, "claude")] == ["mine"]
    assert rs.collect(tmp_path / "codex", "codex") == []


def test_a_fixer_is_known_by_its_role_sentence_alone(tmp_path):
    """A transcript from before `ROLE`'s later clauses were reworded is still a fixer."""
    reworded = "You are a fixer session, dispatched by the fix pass. Something else now."
    assert rs.is_fixer(session("old", 1.0, tmp_path, prompt=reworded))


def test_a_person_talking_about_fixers_is_not_one(tmp_path):
    for prompt in ("how frequently does scheduled fixer run?", "resume my fixer session"):
        assert not rs.is_fixer(session("mine", 1.0, tmp_path, prompt=prompt))


def test_every_prompt_the_fix_pass_sends_opens_as_a_fixer(tmp_path):
    """Pinned to the real prompt builders, so a reworded opening cannot slip past."""
    prompts = [fix_prompts._framed("Fix the thing.")]
    prompts.append(watchdog.rescue_prompt("crashed", "a traceback", "agent/fix-pass-rescue-1"))
    for prompt in prompts:
        first_line = prompt.splitlines()[0].strip()
        assert rs.is_fixer(session("fixer", 1.0, tmp_path, prompt=first_line)), prompt[:80]


def test_collect_on_a_machine_with_no_store_is_empty(tmp_path):
    assert rs.collect(tmp_path / "absent", "claude") == []


def test_parse_codex_session_reads_metadata_and_human_prompt(tmp_path):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    path = write_codex_rollout(store, "codex-id", cwd=cwd, prompt="fix the task", mtime=42.0)
    parsed = rs.parse_codex_session(path)
    assert parsed is not None
    assert (parsed.session_id, parsed.cwd, parsed.prompt, parsed.mtime) == (
        "codex-id",
        cwd,
        "fix the task",
        42.0,
    )


def test_collect_codex_walks_the_dated_rollout_tree(tmp_path):
    cwd = tmp_path / "repo"
    cwd.mkdir()
    write_codex_rollout(tmp_path, "one", cwd=cwd)
    write_codex_rollout(tmp_path, "two", cwd=cwd)
    assert {s.session_id for s in rs.collect(tmp_path, "codex")} == {"one", "two"}


# --- choosing which to reopen ------------------------------------------------


def test_select_takes_the_most_recent_and_returns_them_oldest_first(tmp_path):
    sessions = [session(f"s{i}", float(i), tmp_path) for i in range(6)]
    assert [s.session_id for s in rs.select(sessions, 4)] == ["s2", "s3", "s4", "s5"]


def test_select_returns_everything_when_there_are_fewer_than_asked(tmp_path):
    sessions = [session("a", 2.0, tmp_path), session("b", 1.0, tmp_path)]
    assert [s.session_id for s in rs.select(sessions, 4)] == ["b", "a"]


def test_select_any_takes_one_global_recency_slice_across_agents(tmp_path):
    sessions = [
        session("claude-old", 1.0, tmp_path, agent="claude"),
        session("claude-new", 4.0, tmp_path, agent="claude"),
        session("codex-middle", 2.0, tmp_path, agent="codex"),
        session("codex-new", 3.0, tmp_path, agent="codex"),
    ]
    assert [(s.agent, s.session_id) for s in rs.select(sessions, 3)] == [
        ("codex", "codex-middle"),
        ("codex", "codex-new"),
        ("claude", "claude-new"),
    ]


def test_a_reaped_box_is_partitioned_out(tmp_path):
    """`--resume` is keyed to a directory; a reaped box has nothing to reopen."""
    live_dir = tmp_path / "checkout"
    live_dir.mkdir()
    live, orphaned = rs.partition(
        [session("live", 2.0, live_dir), session("gone", 1.0, tmp_path / "reaped-box")]
    )
    assert [s.session_id for s in live] == ["live"]
    assert [s.session_id for s in orphaned] == ["gone"]


# --- the checklist -----------------------------------------------------------


def menu_store(tmp_path: Path) -> tuple[Path, Path]:
    """A transcript store and a working directory for it."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    return store, cwd


def draw(tmp_path: Path, store: Path, *, seen=None, codex: Path | None = None, registry=None):
    """The checklist as the first stage writes it, parsed back."""
    path, ledger = tmp_path / "logs" / "menu.json", tmp_path / "open.json"
    rs.closed_sessions.save_seen(ledger, seen or {})
    registry = registry or tmp_path / "no-registry"
    roots = {"claude": store, "codex": codex or tmp_path / "no-codex"}
    agents = rs.draw_menu(path, roots, registry, ledger)
    return json.loads(path.read_text(encoding="utf-8")), agents


def rows_of(groups: list[dict]) -> list[tuple[str, bool]]:
    return [(option["value"], option["picked"]) for group in groups for option in group["options"]]


def test_what_closed_together_opens_ticked_and_the_rest_do_not(tmp_path):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "closed-a", cwd=cwd, mtime=10.0)
    write_transcript(store, "closed-b", cwd=cwd, mtime=20.0)
    write_transcript(store, "other", cwd=cwd, mtime=30.0)
    groups, _agents = draw(tmp_path, store, seen={"closed-a": 500.0, "closed-b": 500.0})
    assert rows_of(groups) == [
        ("claude:closed-b", True),
        ("claude:closed-a", True),
        ("claude:other", False),
    ]
    assert groups[0]["label"] == "Open when you last closed"
    assert groups[1]["label"] == "Other recent sessions"


def test_a_session_idle_for_a_month_still_comes_back_ticked(tmp_path):
    """Recency could never have answered this, and it is the reason for the record: an
    idle tab that stayed open is as much a part of the desk as the busy one, however far
    down the store its transcript has sunk."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "idle", cwd=cwd, mtime=1.0)
    for index in range(rs.MENU_SCAN + 5):
        write_transcript(store, f"newer-{index}", cwd=cwd, mtime=1000.0 + index)
    groups, _agents = draw(tmp_path, store, seen={"idle": 500.0})
    assert ("claude:idle", True) in rows_of(groups)


def test_with_no_record_the_newest_few_are_ticked(tmp_path):
    """A machine the tray never watched draws what the task always opened, not an empty
    tick list that a person would have to fill in by hand."""
    store, cwd = menu_store(tmp_path)
    for index in range(6):
        write_transcript(store, f"s{index}", cwd=cwd, mtime=float(index + 1))
    groups, _agents = draw(tmp_path, store)
    assert "no record" in groups[0]["label"]
    assert [value for value, picked in rows_of(groups) if picked] == [
        "claude:s5",
        "claude:s4",
        "claude:s3",
        "claude:s2",
    ]
    assert [value for value, picked in rows_of(groups) if not picked] == [
        "claude:s1",
        "claude:s0",
    ]


def test_a_running_session_is_not_offered_ticked_or_otherwise(tmp_path):
    """Resuming one opens a second window on it, and a box checked by default is the worst
    place for that. Registered here as running, so the record's stale stamp is overruled."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "closed", cwd=cwd, mtime=10.0)
    write_transcript(store, "open", cwd=cwd, mtime=20.0)
    registry = tmp_path / "sessions"
    registry.mkdir()
    entry = {"pid": os.getpid(), "sessionId": "open"}
    (registry / "1.json").write_text(json.dumps(entry), encoding="utf-8")
    groups, _agents = draw(
        tmp_path, store, seen={"closed": 500.0, "open": 500.0}, registry=registry
    )
    assert rows_of(groups) == [("claude:closed", True)]


def test_a_closed_session_whose_directory_went_says_so_and_is_not_ticked(tmp_path):
    """A merged PR's tree is reaped whether or not you closed its session. Dropping the
    row would make a session you remember look forgotten."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "alive", cwd=cwd, mtime=10.0)
    write_transcript(store, "reaped", cwd=tmp_path / "gone", mtime=20.0)
    groups, _agents = draw(tmp_path, store, seen={"alive": 500.0, "reaped": 500.0})
    assert rows_of(groups) == [("claude:alive", True), ("claude:reaped", False)]
    assert groups[1]["options"][0]["description"] == "its directory is gone"


def test_a_fixer_in_the_record_is_not_reopened(tmp_path):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "mine", cwd=cwd, mtime=10.0)
    write_transcript(store, "fixer", cwd=cwd, prompt=fix_prompts.ROLE, mtime=20.0)
    groups, _agents = draw(tmp_path, store, seen={"mine": 500.0, "fixer": 500.0})
    assert rows_of(groups) == [("claude:mine", True)]


def test_a_transcript_that_was_deleted_costs_only_its_row(tmp_path):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "here", cwd=cwd, mtime=10.0)
    groups, _agents = draw(tmp_path, store, seen={"here": 500.0, "deleted": 500.0})
    assert rows_of(groups) == [("claude:here", True)]


def test_codex_sessions_are_listed_for_adding_and_never_ticked_over_a_record(tmp_path):
    store, cwd = menu_store(tmp_path)
    codex = tmp_path / "codex"
    write_transcript(store, "closed", cwd=cwd, mtime=10.0)
    write_codex_rollout(codex, "cx", cwd=cwd, mtime=20.0)
    groups, agents = draw(tmp_path, store, seen={"closed": 500.0}, codex=codex)
    assert rows_of(groups) == [("claude:closed", True), ("codex:cx", False)]
    assert agents == ["claude", "codex"]


def test_the_stage_names_only_the_agents_on_the_list(tmp_path):
    """Its answer scopes the model question, so a Codex with no sessions asks nothing."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "one", cwd=cwd, mtime=10.0)
    assert draw(tmp_path, store)[1] == ["claude"]


def test_an_empty_store_draws_a_row_saying_so(tmp_path):
    """An empty quick-pick cannot be told apart from a command that failed to run, and the
    row's value has to read as nothing ticked rather than as a session."""
    groups, agents = draw(tmp_path, tmp_path / "absent")
    assert rows_of(groups) == [("none", False)]
    assert rs.picked_ids("none") == []
    assert agents == ["claude"]


def test_the_scan_stops_at_the_rows_it_needs(tmp_path, monkeypatch):
    """Every parse is a person watching an empty box, so the newest `limit` are enough."""
    store, cwd = menu_store(tmp_path)
    for index in range(10):
        write_transcript(store, f"s{index}", cwd=cwd, mtime=float(index + 1))
    parsed: list[str] = []
    real = rs.parse_session

    def counting(path, agent):
        parsed.append(path.stem)
        return real(path, agent)

    monkeypatch.setattr(rs, "parse_session", counting)
    found = rs.recent_sessions({"claude": store}, set(), limit=2)
    assert [s.session_id for s in found] == ["s9", "s8"]
    assert parsed == ["s9", "s8"]


def test_the_scan_is_bounded_when_nothing_it_reads_qualifies(tmp_path):
    store, cwd = menu_store(tmp_path)
    for index in range(5):
        write_transcript(store, f"f{index}", cwd=cwd, prompt=fix_prompts.ROLE, mtime=float(index))
    write_transcript(store, "older", cwd=cwd, mtime=0.5)
    assert rs.recent_sessions({"claude": store}, set(), scan=3) == []


def test_transcripts_narrows_to_one_session_without_walking_the_rest(tmp_path):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "one", cwd=cwd)
    write_transcript(store, "two", cwd=cwd, slug="other")
    assert [path.stem for path in rs.transcripts(store, "claude", "two")] == ["two"]
    assert len(rs.transcripts(store, "claude")) == 2
    assert rs.transcripts(tmp_path / "absent", "claude") == []


def test_write_menu_answers_with_the_agents_on_the_list(tmp_path, capsys, monkeypatch):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "one", cwd=cwd, mtime=10.0)
    monkeypatch.setattr(rs, "draw_menu", lambda _path, _roots: ["claude", "codex"])
    assert rs.write_menu(tmp_path / "menu.json", store) == 0
    assert capsys.readouterr().out.split("|")[0] == "claude,codex"


def test_menu_groups_leaves_out_an_empty_second_group(tmp_path):
    groups = rs.menu_groups([session("a", 1.0, tmp_path)], [])
    assert [group["label"] for group in groups] == ["Open when you last closed"]


def test_choose_names_only_orphans_recent_enough_to_have_been_candidates(tmp_path):
    """The `--count` half. Every reaped box in the store's history is an orphan."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "live", cwd=cwd, mtime=100.0)
    write_transcript(store, "newer", cwd=tmp_path / "gone", mtime=200.0)
    write_transcript(store, "ancient", cwd=tmp_path / "gone", mtime=1.0)
    args = rs.build_parser().parse_args([])
    selected, stale = rs.choose(args, {"claude": store})
    assert [s.session_id for s in selected] == ["live"]
    assert [s.session_id for s in stale] == ["newer"]


def test_a_prompt_cannot_reach_the_extensions_variable_resolver(tmp_path):
    """It resolves `${...}` in every string it displays, and a prompt is free text."""
    row = rs.menu_row(session("a", 1.0, tmp_path, prompt="use ${input:project} here"), False)
    assert "${" not in str(row["label"])


def test_two_sessions_with_one_title_get_distinct_labels(tmp_path):
    """The extension requires it, and the same prompt in the same repo is an ordinary
    afternoon of restarting a session."""
    rows = [
        rs.menu_row(session("aaaaaaaaaa", 1.0, tmp_path), True),
        rs.menu_row(session("bbbbbbbbbb", 2.0, tmp_path), False),
    ]
    first, second = rs.distinct_labels(rows)
    assert first["label"] != second["label"]
    assert str(second["label"]).endswith("[bbbbbbbb]")


def test_a_row_says_which_agent_and_when_and_carries_the_directory(tmp_path):
    row = rs.menu_row(session("abc", 1.0, tmp_path, agent="codex"), True)
    assert row["value"] == "codex:abc"
    assert str(row["description"]).startswith("Codex, last active ")
    assert row["detail"] == str(tmp_path)
    assert row["picked"] is True


def test_the_stage_prints_one_row_and_no_report(tmp_path, capsys, monkeypatch):
    """stdout is the quick-pick. `write_menu` printing a second line would be a second
    row, and the extension would stop to ask a question nobody could answer."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "one", cwd=cwd, mtime=10.0)
    monkeypatch.setattr(rs.closed_sessions, "running_ids", lambda _registry=None: set())
    monkeypatch.setattr(rs.closed_sessions, "load_seen", lambda _path: {})
    menu = tmp_path / "logs" / "menu.json"
    # Both CLIs read one directory here, so a Claude transcript is what the Codex half scans.
    assert rs.main(["--sessions-dir", str(store), "--write-menu", str(menu)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].split("|")[0] == "claude"
    assert menu.is_file()


# --- what the checklist hands back ---------------------------------------------


def test_picks_split_into_agent_and_id():
    assert rs.picked_ids("claude:a,codex:b") == [("claude", "a"), ("codex", "b")]


@pytest.mark.parametrize("value", ["", "none"])
def test_a_value_naming_no_session_is_no_picks(value):
    assert rs.picked_ids(value) == []


def test_exactly_what_was_ticked_opens_oldest_first(tmp_path, capsys):
    """Not "the N most recent": an unticked newer session must stay shut."""
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "older", cwd=cwd, prompt="older task", mtime=10.0)
    write_transcript(store, "newer", cwd=cwd, prompt="newer task", mtime=20.0)
    write_transcript(store, "unticked", cwd=cwd, prompt="unticked task", mtime=30.0)
    picks = "--sessions=claude:newer,claude:older"
    assert rs.main(["--sessions-dir", str(store), picks, "--list"]) == 0
    out = capsys.readouterr().out
    assert "unticked task" not in out
    assert out.index("older task") < out.index("newer task")


def test_ticking_nothing_opens_nothing_and_is_not_a_failure(tmp_path, capsys, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("nothing was ticked")

    monkeypatch.setattr(rs.subprocess, "run", refuse)
    assert rs.main(["--sessions-dir", str(tmp_path), "--sessions="]) == 0
    assert "nothing was ticked" in capsys.readouterr().out


def test_a_tick_whose_directory_is_gone_is_named_and_the_rest_still_open(tmp_path, capsys):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "alive", cwd=cwd, prompt="still here", mtime=10.0)
    write_transcript(store, "reaped", cwd=tmp_path / "gone", prompt="in a box", mtime=20.0)
    picks = "--sessions=claude:alive,claude:reaped"
    assert rs.main(["--sessions-dir", str(store), picks, "--list"]) == 0
    out = capsys.readouterr().out
    assert "still here" in out
    assert "in a box" in out and "directory is gone" in out


def test_ticks_that_all_vanished_fail_loudly(tmp_path, capsys):
    store = tmp_path / "store"
    store.mkdir()
    assert rs.main(["--sessions-dir", str(store), "--sessions=claude:gone", "--list"]) == 1
    assert "no resumable sessions" in capsys.readouterr().err


def test_a_tick_for_an_agent_the_run_was_not_scoped_to_is_ignored(tmp_path, capsys):
    store, cwd = menu_store(tmp_path)
    write_transcript(store, "mine", cwd=cwd, prompt="my task", mtime=10.0)
    picks = "--sessions=claude:mine,codex:stray"
    assert rs.main(["--sessions-dir", str(store), picks, "--list"]) == 0
    assert "my task" in capsys.readouterr().out


def test_a_codex_tick_is_found_by_the_id_in_its_filename(tmp_path):
    cwd = tmp_path / "repo"
    cwd.mkdir()
    write_codex_rollout(tmp_path / "codex", "cx-id", cwd=cwd)
    assert rs.find_session(tmp_path / "codex", "codex", "cx-id").session_id == "cx-id"


# --- the launch command ------------------------------------------------------


def commands(args: list[str]) -> list[str]:
    """Each tab's command line. One token per tab since the tabs became
    `agent_tabs.tab_argv`, which takes the whole command as a string -- everything after
    `-Command` was concatenated by pwsh into one line anyway."""
    return [args[i + 1] for i, token in enumerate(args) if token == "-Command"]


def test_wt_args_opens_one_tab_per_session_in_its_own_directory(tmp_path):
    sessions = [session("aaa", 1.0, tmp_path / "one"), session("bbb", 2.0, tmp_path / "two")]
    args = rs.wt_args(sessions)
    assert args[:2] == ["-w", "0"]  # the window already open, as every agent task does
    assert args.count("new-tab") == 2
    assert args.count(";") == 1  # one separator between the two tabs, and no more
    assert commands(args) == ["claude --resume aaa", "claude --resume bbb"]
    for directory in ("one", "two"):
        assert str(tmp_path / directory) in args


def test_tabs_join_the_current_window_and_claim_no_absolute_tab_index(tmp_path):
    """The regression the `-w -1` -> `-w 0` change must not introduce.

    `focus-tab -t 0` is an absolute index. Appended to a window that already had tabs it
    would steal focus to a stranger's tab rather than to the oldest resumed session, and
    wt cannot name "the first tab this command line opened" -- so the trailer went with
    the forced new window, and wt leaves focus on the last tab it made.
    """
    args = rs.wt_args([session("aaa", 1.0, tmp_path), session("bbb", 2.0, tmp_path)])
    assert "focus-tab" not in args
    assert args[-1].endswith("bbb")  # the newest session's tab is the one wt focuses


def test_every_tab_in_the_window_opens_under_the_agent_profile(tmp_path):
    """A window of resumed sessions is a window of paid agents; drawing it as a window of
    shells is the same defect `agent_tabs.wt_argv` fixes, one tab at a time."""
    sessions = [session("aaa", 1.0, tmp_path / "one"), session("bbb", 2.0, tmp_path / "two")]
    args = rs.wt_args(sessions, profile="Agent")
    assert args.count("-p") == args.count("new-tab") == 2
    for index, token in enumerate(args):
        if token == "new-tab":
            assert args[index + 1 : index + 3] == ["-p", "Agent"]


def test_a_machine_without_the_profile_opens_the_window_it_always_did(tmp_path):
    assert "-p" not in rs.wt_args([session("aaa", 1.0, tmp_path)])


def test_wt_args_lays_the_tabs_out_in_the_order_given(tmp_path):
    sessions = [session("first", 1.0, tmp_path), session("second", 2.0, tmp_path)]
    assert commands(rs.wt_args(sessions)) == [
        "claude --resume first",
        "claude --resume second",
    ]


def test_each_agent_uses_its_own_resume_syntax(tmp_path):
    claude = rs.wt_args([session("a", 1.0, tmp_path)], agent="claude")
    codex = rs.wt_args([session("a", 1.0, tmp_path)], agent="codex")
    assert commands(claude) == ["claude --resume a"]
    assert commands(codex) == ["codex resume a"]


def test_a_mixed_window_uses_each_sessions_own_resume_syntax(tmp_path):
    args = rs.wt_args(
        [
            session("claude-id", 1.0, tmp_path, agent="claude"),
            session("codex-id", 2.0, tmp_path, agent="codex"),
        ]
    )
    assert commands(args) == ["claude --resume claude-id", "codex resume codex-id"]


def test_a_model_pick_reaches_only_the_tabs_of_the_cli_it_was_picked_for(tmp_path):
    """One click can reopen both CLIs' sessions, and `-m claude-opus-5` would fail the
    Codex half. The effort is agent-neutral and does reach both; `Launch.model_for` owns
    the reading, and this is where a regression in it would be felt."""
    launch = rs.Launch.parse("", "claude:claude-opus-5", "high")
    args = rs.wt_args(
        [
            session("claude-id", 1.0, tmp_path, agent="claude"),
            session("codex-id", 2.0, tmp_path, agent="codex"),
        ],
        launch=launch,
    )
    assert commands(args) == [
        "claude --resume claude-id --model claude-opus-5 --effort high",
        'codex resume codex-id -c model_reasoning_effort="high"',
    ]


def test_no_pick_reopens_exactly_what_it_reopened_before_the_pickers_existed(tmp_path):
    """The half a regression reaches first: `default` in both dropdowns must add no flag,
    because passing the configured value and passing nothing differ the moment the
    configuration changes between the click and the tab."""
    launch = rs.Launch.parse("", agent_models.DEFAULT, agent_models.DEFAULT)
    args = rs.wt_args([session("a", 1.0, tmp_path)], launch=launch)
    assert commands(args) == ["claude --resume a"]


def test_a_prompt_cannot_rearrange_the_window(tmp_path):
    """wt treats `;` as its tab separator, so a prompt containing one would split a tab."""
    hostile = session("a", 1.0, tmp_path, prompt='drop; new-tab --title "x"')
    title = rs.tab_title(hostile)
    assert ";" not in title
    assert '"' not in title


def test_a_long_prompt_is_trimmed_to_fit_a_tab(tmp_path):
    title = rs.tab_title(session("a", 1.0, tmp_path / "repo", prompt="word " * 40))
    assert title.startswith("repo - ")
    assert len(title) <= len("repo - ") + rs.TITLE_MAX


def test_shell_lines_are_the_no_windows_terminal_fallback(tmp_path):
    selected = [session("abc", 1.0, tmp_path)]
    assert rs.shell_lines(selected, "claude") == [f'cd "{tmp_path}" && claude --resume abc']
    assert rs.shell_lines(selected, "codex") == [f'cd "{tmp_path}" && codex resume abc']


# --- the entrypoint ----------------------------------------------------------


class StubPass:
    """An `agent_clis.run_pass` that spawns nothing and remembers how it was called."""

    def __init__(self, lines=("  updated claude 1.0.0 -> 1.1.0",)):
        self.calls: list[tuple] = []
        self.report = rs.agent_clis.Report((), tuple(lines))

    def __call__(self, agents=(), **kwargs):
        self.calls.append((tuple(agent.name for agent in agents), kwargs))
        return self.report


@pytest.fixture(autouse=True)
def no_real_agent_pass(monkeypatch):
    """No test in this file may reach this machine's real updaters.

    Autouse rather than per-test because the launch path runs the pass whether or not a
    test thought about it, and the failure mode of forgetting is `claude update` running
    against the developer's own install in the middle of a unit test.
    """

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test reached the real agent-CLI updater")

    monkeypatch.setattr(rs.agent_clis, "run_pass", refuse)


def test_list_reports_the_four_most_recent_and_launches_nothing(tmp_path, capsys, monkeypatch):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    for index in range(6):
        write_transcript(
            store, f"sess-{index}", cwd=cwd, prompt=f"task {index}", mtime=1000.0 + index
        )

    def refuse(*_args, **_kwargs):
        raise AssertionError("--list must not launch anything")

    monkeypatch.setattr(rs.subprocess, "run", refuse)
    assert rs.main(["--sessions-dir", str(store), "--list"]) == 0

    out = capsys.readouterr().out
    assert "task 1" not in out  # the two oldest of the six are out of scope
    assert [out.index(f"task {i}") for i in (2, 3, 4, 5)] == sorted(
        out.index(f"task {i}") for i in (2, 3, 4, 5)
    )


def test_an_orphaned_session_recent_enough_to_matter_is_named(tmp_path, capsys):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "live", cwd=cwd, prompt="still here", mtime=1000.0)
    write_transcript(store, "gone", cwd=tmp_path / "reaped", prompt="in a box", mtime=1001.0)
    assert rs.main(["--sessions-dir", str(store), "--list"]) == 0
    out = capsys.readouterr().out
    assert "still here" in out
    assert "in a box" in out and "directory is gone" in out


def test_an_ancient_orphan_is_not_reported(tmp_path, capsys):
    """Every box ever reaped is in the store; only the ones that were candidates matter."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "live", cwd=cwd, prompt="still here", mtime=1000.0)
    write_transcript(store, "ancient", cwd=tmp_path / "reaped", prompt="last year", mtime=1.0)
    rs.main(["--sessions-dir", str(store), "--list"])
    assert "last year" not in capsys.readouterr().out


def test_an_empty_store_fails_loudly_and_names_the_path(tmp_path, capsys):
    assert rs.main(["--sessions-dir", str(tmp_path / "nothing"), "--list"]) == 1
    assert str(tmp_path / "nothing") in capsys.readouterr().err


def test_a_zero_count_is_rejected_rather_than_opening_no_tabs(tmp_path):
    assert rs.main(["--sessions-dir", str(tmp_path), "--count", "0"]) == 2


def test_dry_run_prints_the_command_line_and_launches_nothing(tmp_path, capsys, monkeypatch):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "sess", cwd=cwd, prompt="a task", mtime=1000.0)
    monkeypatch.setattr(rs.agent_tabs, "find_terminal", lambda: r"C:\wt.exe")

    def refuse(*_args, **_kwargs):
        raise AssertionError("--dry-run must not launch anything")

    monkeypatch.setattr(rs.subprocess, "run", refuse)
    assert rs.main(["--sessions-dir", str(store), "--dry-run"]) == 0
    assert "--resume sess" in capsys.readouterr().out


def test_codex_list_reads_rollouts_instead_of_claude_transcripts(tmp_path, capsys):
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_codex_rollout(store, "codex-session", cwd=cwd, prompt="Codex topic")
    assert rs.main(["--agent", "codex", "--sessions-dir", str(store), "--list"]) == 0
    out = capsys.readouterr().out
    assert "Codex session" in out
    assert "Codex topic" in out


def test_any_list_merges_both_stores_before_applying_the_count(tmp_path, capsys, monkeypatch):
    claude_root = tmp_path / "claude"
    codex_root = tmp_path / "codex"
    cwd = tmp_path / "repo"
    cwd.mkdir()
    write_transcript(claude_root, "claude-old", cwd=cwd, prompt="claude-old", mtime=1.0)
    write_transcript(claude_root, "claude-new", cwd=cwd, prompt="claude-new", mtime=4.0)
    write_codex_rollout(codex_root, "codex-middle", cwd=cwd, prompt="codex-middle", mtime=2.0)
    write_codex_rollout(codex_root, "codex-new", cwd=cwd, prompt="codex-new", mtime=3.0)
    monkeypatch.setattr(
        rs,
        "sessions_root",
        lambda agent: claude_root if agent == "claude" else codex_root,
    )

    assert rs.main(["--agent", "claude,codex", "--count", "3", "--list"]) == 0
    out = capsys.readouterr().out
    assert "claude-old" not in out
    assert out.index("codex-middle") < out.index("codex-new") < out.index("claude-new")


def test_any_is_the_cli_alias_for_both_agents():
    assert rs._parse_agents("any") == ("claude", "codex")
    assert rs._parse_agents("codex,claude") == ("claude", "codex")


def test_an_unknown_agent_selection_is_rejected():
    with pytest.raises(rs.argparse.ArgumentTypeError, match="choose one of"):
        rs._parse_agents("claude,other")


def test_without_windows_terminal_it_prints_the_commands_and_fails(tmp_path, capsys, monkeypatch):
    """A launcher that could not launch must not report success."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "sess", cwd=cwd, prompt="a task", mtime=1000.0)
    monkeypatch.setattr(rs.agent_tabs, "find_terminal", lambda: "")
    assert rs.main(["--sessions-dir", str(store)]) == 1
    assert "claude --resume sess" in capsys.readouterr().err


# --- updating the CLIs in the gap before the tabs open -------------------------


def launchable(tmp_path, monkeypatch, calls: list):
    """A store with one session and a wt.exe that records rather than launches."""
    store, cwd = tmp_path / "store", tmp_path / "repo"
    cwd.mkdir()
    write_transcript(store, "sess", cwd=cwd, prompt="a task", mtime=1000.0)
    monkeypatch.setattr(rs.agent_tabs, "find_terminal", lambda: r"C:\wt.exe")

    class Result:
        returncode = 0

    def record(argv, **_kwargs):
        calls.append(argv)
        return Result()

    monkeypatch.setattr(rs.subprocess, "run", record)
    return store


def test_the_task_reaches_wt_asking_for_the_window_already_open(tmp_path, capsys, monkeypatch):
    """End to end, because `wt_args`'s default is only half of it: `main` has to pass the
    flag through and say which window it used, or the console line contradicts the tabs."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    assert rs.main(["--sessions-dir", str(store), "--no-update"]) == 0
    assert launched[0][1:3] == ["-w", "0"]
    assert "the current window" in capsys.readouterr().out


def test_tabs_that_cannot_join_that_window_say_why_instead(tmp_path, capsys, monkeypatch):
    """`-w 0` is refused across the elevation split, and silence there is what made the
    same defect get reported twice. `wt_profile.py` owns the mismatch; this pins that
    `main` prints it beside the line claiming the current window."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    monkeypatch.setattr(rs.wt_profile, "launch_note", lambda: rs.wt_profile.ELEVATION_NOTE)
    assert rs.main(["--sessions-dir", str(store), "--no-update"]) == 0
    assert "elevate" in capsys.readouterr().out


def test_the_clis_are_updated_before_the_tabs_open(tmp_path, capsys, monkeypatch):
    """Order is the whole point: launching first hands the new tabs the old binary and
    then rewrites it underneath them."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass()
    assert rs.main(["--sessions-dir", str(store)], agent_pass=stub) == 0
    assert stub.calls and launched
    out = capsys.readouterr().out
    assert out.index("updated claude") < out.index("Opening 1 tab")


def test_only_the_agents_being_resumed_are_updated(tmp_path, monkeypatch):
    """`--agent codex` is a statement about what you are about to run. Moving `claude`
    on the strength of it would update a CLI whose sessions are still open."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    write_codex_rollout(store, "codex-sess", cwd=tmp_path / "repo", prompt="a codex task")
    stub = StubPass()
    rs.main(["--agent", "codex", "--sessions-dir", str(store)], agent_pass=stub)
    assert stub.calls[0][0] == ("codex",)


def test_a_cli_with_nothing_ticked_is_not_updated(tmp_path, monkeypatch):
    """The task names every agent on its list, and a tick can leave one out. Moving a CLI
    nobody is about to open is the same defect as moving it on `--agent codex`."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass()
    rs.main(
        ["--agent", "any", "--sessions-dir", str(store), "--sessions=claude:sess"], agent_pass=stub
    )
    assert stub.calls[0][0] == ("claude",)


def test_the_update_pass_is_asked_to_actually_install(tmp_path, monkeypatch):
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass()
    rs.main(["--sessions-dir", str(store)], agent_pass=stub)
    assert stub.calls[0][1] == {"yes": True}


def test_no_update_opts_out_and_still_opens_the_tabs(tmp_path, monkeypatch):
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass()
    assert rs.main(["--sessions-dir", str(store), "--no-update"], agent_pass=stub) == 0
    assert stub.calls == []
    assert launched


def test_a_read_only_run_updates_nothing(tmp_path, monkeypatch):
    """`--list` and `--dry-run` promise to launch nothing; replacing two binaries on the
    way past would be the largest side effect in the script."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass()
    rs.main(["--sessions-dir", str(store), "--list"], agent_pass=stub)
    rs.main(["--sessions-dir", str(store), "--dry-run"], agent_pass=stub)
    assert stub.calls == []


def test_a_failed_update_does_not_withhold_the_sessions(tmp_path, capsys, monkeypatch):
    """The exit code belongs to wt.exe. A stale CLI is worth a line, not a lost window."""
    launched: list = []
    store = launchable(tmp_path, monkeypatch, launched)
    stub = StubPass(lines=("  FAILED  claude 1.0.0: EACCES",))
    assert rs.main(["--sessions-dir", str(store)], agent_pass=stub) == 0
    assert "FAILED  claude" in capsys.readouterr().out
    assert launched


def test_update_clis_prints_every_line_the_pass_produced(capsys):
    stub = StubPass(lines=("  one", "  two"))
    rs.update_clis(("claude",), stub)
    out = capsys.readouterr().out
    assert "  one" in out and "  two" in out


def test_each_agent_store_honours_its_config_home(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert rs.sessions_root("claude") == tmp_path / "elsewhere" / "projects"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert rs.sessions_root("claude") == Path.home() / ".claude" / "projects"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    assert rs.sessions_root("codex") == tmp_path / "codex-home" / "sessions"
    monkeypatch.delenv("CODEX_HOME")
    assert rs.sessions_root("codex") == Path.home() / ".codex" / "sessions"


# --- the harness contract ----------------------------------------------------


def test_the_script_is_stdlib_only():
    """devkit ships no runtime dependencies, and this runs from a VS Code task.

    `agent_clis`, `agent_models`, `agent_tabs`, `closed_sessions`, `fix_prompts`,
    `picker_rows`, `task_input` and `wt_profile` are the only non-stdlib names allowed, and
    none is a dependency: all are sibling scripts in the same directory, reached through the
    `sys.path` insert above them, and each is stdlib-only itself. Naming them here rather
    than widening the rule keeps a real third-party import from slipping in behind the
    exception.
    """
    source = (REPO_ROOT / "scripts" / "resume-sessions.py").read_text(encoding="utf-8")
    for line in source.splitlines():
        if line.startswith(("import ", "from ")) and "support" not in line:
            module = line.split()[1].split(".")[0]
            assert module in {
                "__future__",
                "agent_clis",
                "agent_models",
                "argparse",
                "closed_sessions",
                "collections",
                "fix_prompts",
                "json",
                "os",
                "picker_rows",
                "re",
                "shutil",
                "subprocess",
                "sys",
                "agent_tabs",
                "task_input",
                "time",
                "wt_profile",
                "dataclasses",
                "pathlib",
            }, f"non-stdlib import: {line}"


def resume_inputs() -> dict[str, dict]:
    inputs = devkit_project.canonical_tasks()["inputs"]
    return {spec["id"]: spec for spec in inputs if str(spec["id"]).startswith("resume")}


def test_the_first_stage_writes_the_checklist_without_asking_anything():
    """It has to be a `shellCommand.execute` input for two reasons at once: that is the
    only thing that can run a command before the list draws, and the only place the
    extension records an answer for `resumeModel` to read. `useSingleResult` is what stops
    it being a question with one possible answer."""
    args = resume_inputs()["resumeAgents"]["args"]
    assert "--write-menu logs/resume-menu.json" in args["command"]
    assert args["useSingleResult"] is True
    assert not args.get("multiselect")


def test_the_checklist_reads_that_file_and_opens_with_its_ticks():
    """`clearStorage` is the line this feature rests on. Without it the extension replaces
    each row's `picked` with what was ticked last time, so the list would open correctly
    once and never again, and no error would say so."""
    spec = resume_inputs()["resumeSessions"]
    assert spec["command"] == "extension.commandvariable.pickStringRemember"
    args = spec["args"]
    assert args["multiPick"] is True
    assert args["clearStorage"] is True
    assert args["separator"] == ","
    assert args["optionGroups"]["fileFormat"] == "load"
    assert args["optionGroups"]["fileName"].endswith("/logs/resume-menu.json")


def test_the_checklist_is_the_last_thing_asked():
    """Escaping a `command` input does not stop VS Code resolving the rest, so anything
    after the list would still be asked once it had been cancelled, and the file it reads
    has to exist before it draws."""
    task = next(
        t
        for t in devkit_project.canonical_tasks()["tasks"]
        if t["label"] == "Agents: Resume Recent Sessions"
    )
    args = [str(arg) for arg in task["args"]]
    assert args[-1] == "--sessions=${input:resumeSessions}"
    assert args.index("${input:resumeAgents}") < len(args) - 1


def test_the_resume_task_asks_for_the_model_after_the_agent_and_the_effort_after_that():
    """The chain's order, on the one task that is not a dispatch.

    `augustocdias.tasks-shell-input` resolves a later input's `${input:<id>}` against
    the value it recorded when that input last ran, and VS Code resolves inputs in the
    order they appear in the arguments. Out of order, both stages draw a list from some
    earlier click rather than failing -- which on this task means resuming sessions at a
    model nobody picked this time. `tests/test_devkit_project.py` holds the same
    property for every task; this one pins the spelling the script actually parses.
    """
    source = devkit_project.canonical_tasks_text()
    task = source[source.index('"label": "Agents: Resume Recent Sessions"') :]
    task = task[: task.index('"problemMatcher"')]
    assert task.index("${input:resumeAgents}") < task.index("${input:resumeModel}")
    assert task.index("${input:resumeModel}") < task.index("${input:resumeEffort}")
    # `=`-joined, not two tokens: nothing strips an empty argument on this task's way to
    # the script, so a lone `--model` would swallow the flag after it.
    assert '"--model=${input:resumeModel}"' in task
    assert '"--effort=${input:resumeEffort}"' in task


@pytest.mark.parametrize(
    "argv",
    [
        ["--agent", "${input:resumeAgents}", "--sessions=claude:a"],
        ["--agent", "claude", "--sessions=${input:resumeSessions}"],
    ],
)
def test_a_dismissed_picker_opens_no_tabs(monkeypatch, capsys, argv):
    """Escaping must reopen nothing, and say so as a cancel.

    This is the one picker task with no `notify-wrap.py` in front of it, and `log-wrap.py`
    passes the literal through untouched, so the guard lives in `main` — and ahead of
    `argparse`, because `--agent` carries a `type=` that would
    reject the literal `${input:resumeAgents}` as a usage error rather than recognise it
    as the dismissal it is. The checklist's literal would otherwise read as no picks, a
    "nothing was ticked" that is at least honest, but is not what happened.
    """

    def refuse(*args, **kwargs):
        raise AssertionError("a cancelled task must not launch a terminal")

    monkeypatch.setattr(rs.subprocess, "run", refuse)
    assert rs.main(argv) == 0
    assert "cancelled" in capsys.readouterr().out


def test_the_parser_is_its_own_function_and_still_carries_every_flag_the_task_passes():
    """Out of `main` for `structure_check`'s `function_lines`; what must not change is
    what it accepts, because the workspace task spells them by hand."""
    args = rs.build_parser().parse_args(
        ["--agent", "claude,codex", "--sessions=claude:a", "--model=claude:x", "--effort=max"]
    )
    assert args.agents == ("claude", "codex")
    assert (args.sessions, args.model, args.effort) == ("claude:a", "claude:x", "max")
    bare = rs.build_parser().parse_args(["--count", "7"])
    assert (bare.agents, bare.count, bare.sessions) == (("claude",), 7, None)
