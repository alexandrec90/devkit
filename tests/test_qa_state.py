"""`scripts/qa_state.py`: robo QA's per-project state file, and the dashboard's view."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import qa_state  # noqa: E402 - after the sys.path insert, as every script test


def test_no_file_and_a_broken_one_both_read_as_a_fresh_state(tmp_path):
    assert qa_state.load("tv", tmp_path) == qa_state.State()
    path = qa_state.project_dir("tv", tmp_path) / qa_state.STATE_FILE
    path.parent.mkdir(parents=True)
    for text in ("not json", "[]", '{"round": "x", "bogus": 1, "status": "qa"}'):
        path.write_text(text, encoding="utf-8")
        loaded = qa_state.load("tv", tmp_path)
        assert isinstance(loaded, qa_state.State)


def test_an_unknown_status_reads_as_idle_and_unknown_keys_are_dropped(tmp_path):
    path = qa_state.project_dir("tv", tmp_path) / qa_state.STATE_FILE
    path.parent.mkdir(parents=True)
    path.write_text('{"status": "lost", "qa_through": "abc", "newer": 1}', encoding="utf-8")
    assert qa_state.load("tv", tmp_path) == qa_state.State(qa_through="abc")


def test_a_saved_state_reads_back_with_its_history_trimmed(tmp_path):
    history = [{"round": n} for n in range(qa_state.HISTORY_KEPT + 5)]
    state = qa_state.State(qa_through="abc", status=qa_state.FIXING, round=1, history=history)
    qa_state.save("tv", state, tmp_path)
    loaded = qa_state.load("tv", tmp_path)
    assert loaded.status == qa_state.FIXING and loaded.round == 1
    assert loaded.history == history[-qa_state.HISTORY_KEPT :]


def test_the_verdict_file_round_trips_and_reads_empty_when_absent(tmp_path):
    assert qa_state.read_verdict("tv", tmp_path) == {}
    qa_state.write_verdict("tv", {"result": "pass"}, tmp_path)
    assert qa_state.read_verdict("tv", tmp_path) == {"result": "pass"}


def test_projects_are_the_folders_holding_a_state_file_by_name(tmp_path):
    assert qa_state.projects(tmp_path) == [], "no logs/qa folder at all"
    qa_state.save("tv", qa_state.State(), tmp_path)
    qa_state.save("photolab", qa_state.State(), tmp_path)
    qa_state.write_verdict("verdict-only", {"result": "pass"}, tmp_path)
    assert qa_state.projects(tmp_path) == ["photolab", "tv"], "a verdict alone is no state"


def test_the_view_has_a_row_per_project_and_every_report_newest_first(tmp_path):
    assert qa_state.view(tmp_path) == {"projects": [], "reports": []}
    qa_state.save(
        "tv",
        qa_state.State(
            qa_through="a" * 40,
            status=qa_state.QA,
            target="b" * 40,
            prs=[{"number": 4}],
            history=[{"result": "fail", "at": "2026-12-12T10:00:00"}],
            reports=[{"at": "2026-12-11T10:00:00", "why": "old"}],
        ),
        tmp_path,
    )
    qa_state.save(
        "photolab", qa_state.State(reports=[{"at": "2026-12-12T10:00:00", "why": "new"}]), tmp_path
    )
    seen = qa_state.view(tmp_path)
    assert [row["project"] for row in seen["projects"]] == ["photolab", "tv"]
    tv = seen["projects"][1]
    assert tv["qa_through"] == "a" * 12 and tv["target"] == "b" * 12 and tv["prs"] == [4]
    assert tv["last"]["result"] == "fail"
    assert [(r["project"], r["why"]) for r in seen["reports"]] == [
        ("photolab", "new"),
        ("tv", "old"),
    ]
    assert tv["deferred"] == [] and seen["projects"][0]["deferred"] == []


def test_a_deferred_batch_survives_a_save_and_is_on_the_page(tmp_path):
    entry = {
        "target": "c" * 40,
        "prs": [{"number": 4, "title": "x"}, {"number": 5, "title": "y"}],
        "checks": ["nightly-rows"],
        "since": "2026-12-17T10:00:00",
        "why": "rows appear after the 03:00 run",
    }
    qa_state.save("tv", qa_state.State(qa_through="c" * 40, deferred=[entry]), tmp_path)
    assert qa_state.load("tv", tmp_path).deferred == [entry]
    [row] = qa_state.view(tmp_path)["projects"]
    assert row["deferred"] == [
        {
            "target": "c" * 12,
            "prs": [4, 5],
            "checks": ["nightly-rows"],
            "since": "2026-12-17T10:00:00",
        }
    ]
