"""checks/carried_sessions_fit.py: the measure for sessions carried between PCs."""

from __future__ import annotations

import json
from pathlib import Path

import acceptance as ac
import session_trees
from support import load_script

measure = load_script("checks/carried_sessions_fit.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "carried-sessions-fit.toml"


def test_the_check_parses_and_bounds_every_value_the_measure_prints():
    text = CHECK.read_text(encoding="utf-8")
    source = Path(measure.__file__).read_text(encoding="utf-8")
    for name in (
        "sync_host_set",
        "older_copies_offered",
        "carry_refs_on_origin",
        "hours_since_look",
    ):
        assert f"[measure.{name}]" in text and f"{name} = " in source


def test_the_reports_two_offers_are_read_with_their_paths():
    report = "\n".join(
        (
            f"session tree p:a: {session_trees.STRANDED_SAID}: C:\\t\\a",
            f"session tree p:b: {session_trees.UNSAVED_SAID}: C:\\t\\b",
            "session tree p:c: pc went on with its session -- left to agent-terminal",
        )
    )
    assert measure.OFFERED.findall(report) == ["C:\\t\\a", "C:\\t\\b"]


def test_a_tree_is_older_when_another_pcs_version_follows_it(tmp_path):
    mine = {"session_id": "s", "version": "v2", "ancestry": ["v1"], "tab": {"cwd": str(tmp_path)}}
    (tmp_path / "carry.json").write_text(json.dumps({"s": {"entry": mine}}), encoding="utf-8")
    newer = {"entries": [{"session_id": "s", "version": "v3", "ancestry": ["v1", "v2"]}]}
    same = {"entries": [{"session_id": "s", "version": "v2", "ancestry": ["v1"]}]}
    assert len(measure.older_trees(tmp_path, [newer])) == 1
    assert measure.older_trees(tmp_path, [same]) == set()
    assert measure.older_trees(tmp_path / "none", [newer]) == set()


def test_refs_are_counted_over_the_origins_that_answered(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name / ".git").mkdir(parents=True)
    run = lambda argv: (0, "sha ref\n") if str(tmp_path / "a") in argv else (128, "")
    assert measure.refs_on_origin(tmp_path, ["a", "b", "absent"], run) == 1
    assert measure.refs_on_origin(tmp_path, ["b"], run) is None


def test_the_last_look_is_none_until_there_is_one(tmp_path):
    assert measure.last_look(tmp_path) is None
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "session-sync.json").write_text('{"checked": 5}', encoding="utf-8")
    assert measure.last_look(tmp_path) == 5.0


def test_the_host_is_read_from_agent_terminals_file(tmp_path):
    assert measure.sync_host(tmp_path) == ""
    (tmp_path / "sync-host.txt").write_text("pc\n", encoding="utf-8")
    assert measure.sync_host(tmp_path) == "pc"
