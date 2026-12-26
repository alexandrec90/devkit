"""checks/change_results_plain.py: the measure of whether the Changes tab reads plainly."""

from __future__ import annotations

import json

import change_log
from support import load_script

measure = load_script("checks/change_results_plain.py")

COLUMNS = [{"key": s, "name": change_log.STAGE_NAMES[s], "about": "x"} for s in change_log.STAGES]


def change(label: str = "passed", status: str = "passed", flags: list | None = None) -> dict:
    stages = {s: {"status": status, "label": label} for s in change_log.STAGES}
    members = [{"key": "#1", "stages": stages}]
    return {"project": "tv", "stages": stages, "members": members, "flags": flags or []}


def test_a_plain_page_measures_clean():
    said = {"text": "Since Dec 24, the full test suite has failed with #1266 included."}
    values = measure.measured({"stages": COLUMNS, "changes": [change(flags=[said])]}, set())
    assert values.pop("changes_listed") == 1 and set(values.values()) == {0}


def test_the_page_as_the_owner_found_it_fails_every_bound():
    old = change(label="", status="n/a")
    old["flags"] = ["#1266: Medium red since 2026-12-24 14:32 at e07868a1d: exited 124"]
    values = measure.measured({"changes": [old]}, {("tv", "#1", "qa")})
    assert values["columns_unexplained"] == 1 and values["results_not_shown"] == 1
    assert values["cells_repeating_their_column"] == 6 and values["flags_in_jargon"] == 1


def test_a_column_called_medium_or_a_cell_repeating_its_column_counts():
    columns = [{"key": "medium", "name": "Medium", "about": "x"}, *COLUMNS[:1]]
    values = measure.measured({"stages": columns, "changes": [change(label="CI")]}, set())
    assert values["columns_unexplained"] == 1 and values["cells_repeating_their_column"] == 1


def test_it_reads_again_only_while_a_pc_could_still_change_the_answer():
    hidden = {"changes_listed": 1, "results_not_shown": 1}
    shown = {"changes_listed": 1, "results_not_shown": 0}
    answered = {"machines": [{}, {}], "changes": {"missing": []}}
    waiting = {"machines": [{}, {}], "changes": {"missing": ["pc-b"]}}
    assert measure.still_reading({}, {"changes_listed": 0, "results_not_shown": 0})
    assert measure.still_reading(waiting, hidden) and measure.still_reading({}, hidden)
    assert not measure.still_reading(answered, hidden)
    assert not measure.still_reading(waiting, shown)


def test_this_pcs_own_results_are_its_deploys_and_qa(tmp_path):
    folder = tmp_path / "logs" / "changes"
    folder.mkdir(parents=True)
    stages = {"qa": {"status": "passed"}, "ci": {"status": "passed"}, "deploy": {"status": "n/a"}}
    trail = {"records": {"#1": {"stages": stages}}}
    (folder / "tv.json").write_text(json.dumps(trail), encoding="utf-8")
    (folder / "broken.json").write_text("no", encoding="utf-8")
    assert measure.own_results(tmp_path) == {("tv", "#1", "qa")}
