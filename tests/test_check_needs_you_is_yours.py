"""checks/needs_you_is_yours.py: the measure of whether the tab asks only for what is the owner's."""

from __future__ import annotations

import threading
from http.server import ThreadingHTTPServer

import pytest
from support import load_script, local

dash = load_script("scripts/devkit_dashboard.py")
measure = load_script("checks/needs_you_is_yours.py")

HOW = "On pc-b, run `claude auth login`."
STEP = {"step": "x", "ask": {"title": "Sign in to Claude on pc-b", "how": HOW}}
TABS = "Overview\nNeeds you (1)\nResources\n"
ASKED = f"{TABS}\nNeeds you\nintro\nSign in to Claude on pc-b\nWhat to do: {HOW}\n\nHistory: 9\n"


def state(steps=(), notices=()) -> dict:
    return {"passes": {"person": list(steps)}, "notices": {"notices": list(notices)}}


def test_a_tab_with_the_owners_step_measures_clean():
    values = measure.measured(ASKED, state([STEP]))
    assert values == {"tab_read": 1, "chores_shown": 0, "steps_not_shown": 0, "count_off_by": 0}


def test_an_empty_tab_that_says_so_measures_clean():
    text = f"Overview\nNeeds you\nResources\n\nNeeds you\n{measure.NOTHING}.\n\nHistory: 9\n"
    values = measure.measured(text, state())
    assert values.pop("tab_read") == 1 and set(values.values()) == {0}


def test_a_step_the_tab_leaves_out_counts():
    text = f"Needs you\nx\n\nNeeds you\n{measure.NOTHING}.\nHistory: 9\n"
    assert measure.measured(text, state([STEP]))["steps_not_shown"] == 1
    assert measure.measured(ASKED, state([{"step": "x"}]))["steps_not_shown"] == 1


def test_a_failed_check_shown_or_flagged_as_the_owners_counts():
    chore = "\nNeeds you\ntv: fix failed its check 2 times\nWhat to do: ?\nHistory: 9\n"
    flagged = {"source": "acceptance", "attention": True}
    assert measure.measured(chore, state())["chores_shown"] == 1
    assert measure.measured(ASKED, state([STEP], [flagged]))["chores_shown"] == 1
    kept = {"source": "acceptance", "attention": False}
    alert = {"source": "outcome", "attention": True}
    assert measure.measured(ASKED, state([STEP], [kept, alert]))["chores_shown"] == 0


def test_a_failed_check_in_the_history_is_no_chore():
    assert measure.measured(f"{ASKED}tv: failed its check", state([STEP]))["chores_shown"] == 0


def test_a_number_on_the_tab_that_is_not_what_it_shows_counts():
    assert measure.measured(ASKED.replace("(1)", "(20)"), state([STEP]))["count_off_by"] == 19


def _page(steps: list[dict]) -> dict:
    """The page's state as two PCs' answers make it: `steps`, and a history of a failed
    check on a PC still sending its flag, with an alert both PCs raised where steps are."""
    at = "2026-12-30T12:00:00+00:00"
    title = "tv: fix failed its check 2 times (x)"
    check = {"at": at, "source": "acceptance", "title": title, "message": "", "attention": True}
    alert = {**check, "source": "outcome", "key": "nobody-sent", "title": "3 broken for a day"}
    told = {"notices": [check, alert] if steps else [check]}
    state = {
        "generated": at,
        "host": "pc-a",
        "partial": False,
        "passes": {
            "state": "ok",
            "person": dash.merged_person_steps([("pc-b", {"person": steps})]),
        },
        "fixers": {"sessions": [], "days": []},
        "ledger": {"open_count": 0, "days": []},
        "jobs": [],
        "dashboards": {"dashboards": [], "notes": []},
        "qa": {"projects": [], "reports": []},
        "changes": {"projects": [], "changes": [], "attention": 0},
        "machines": [{"host": "pc-a", "here": True, "state": "ok"}],
        "notices": dash.merge_notices([("pc-a", told), ("pc-b", told)]),
        "collectors": {"collectors": [], "hosts": ["pc-a"], "blind": [], "notes": []},
    }
    return {**state, "overall": dash.overall(state)}


LOGIN = {"step": "run `claude auth login` on this machine", "count": 1}
BILL = {
    "step": "settle the GitHub account's Actions billing",
    "then": "python scripts/harness_triage.py --resolve-like 1a2b",
    "count": 1,
}


@local  # this PC's own Edge or Chrome runs the page's script
@pytest.mark.dashboard_e2e
@pytest.mark.parametrize(("steps", "shown"), [([LOGIN, BILL], 3), ([], 0)])
def test_the_drawn_tab_asks_for_the_owners_steps_above_the_history(tmp_path, steps, shown):
    said = _page(steps)
    state = dash.State(lambda: said, quick=lambda: said)
    state.prime()
    server = ThreadingHTTPServer(("127.0.0.1", 0), dash.handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with measure.browser_tab.Browser(tmp_path / "profile") as browser:
            url = f"http://127.0.0.1:{server.server_port}/#notices"
            text = browser.look(url, measure.drawn, 20).text
    finally:
        server.shutdown()
        server.server_close()
    values = measure.measured(text, said)
    assert values == {
        "tab_read": 1,
        "chores_shown": 0,
        "steps_not_shown": 0,
        "count_off_by": 0,
    }, text
    # A closed fold's words are still in the page's text, so only what is above it counts.
    asked, _, history = text.partition(f"\n{measure.HISTORY}")
    assert asked.count(measure.TODO) == shown
    assert "failed its check" not in asked and "failed its check" in history
    if steps:
        assert "Sign in to Claude on pc-b" in asked and "harness_triage" not in asked
        assert asked.count("tell Claude in devkit that you did it") == 1


def test_a_page_never_drawn_is_not_read():
    assert measure.measured("", {})["tab_read"] == 0
    assert not measure.drawn(measure.browser_tab.Page("devkit", "reading…"))
    assert measure.drawn(measure.browser_tab.Page("devkit", ASKED))
