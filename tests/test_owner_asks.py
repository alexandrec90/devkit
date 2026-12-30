"""`scripts/owner_asks.py`: the owner's steps, in words they can act on."""

from __future__ import annotations

import harness_triage
import owner_asks
import pytest

LOGIN = "run `claude auth login` on this machine"
STEPS = (
    LOGIN,
    "run `gh auth login`",
    "run `uv run social-scraper login x` and clear what x.com asks (a captcha or a code)",
    "power on pc-b",
    "settle the GitHub account's Actions billing",
    "make alexa/tools public",
)


def test_a_sign_in_names_the_pc_and_the_command():
    said = owner_asks.ask(LOGIN, ["pc-b"])
    assert said["title"] == "Sign in to Claude on pc-b"
    assert said["how"] == "Run `claude auth login` on pc-b"
    assert "fixes nothing" in said["why"]


def test_two_and_three_pcs_are_listed_as_a_person_would():
    assert owner_asks.ask(LOGIN, ["a", "b"])["how"].endswith("on a and b")
    assert owner_asks.ask(LOGIN, ["a", "b", "c"])["how"].endswith("on a, b and c")


@pytest.mark.parametrize("step", STEPS)
def test_each_kind_of_step_says_what_and_why(step):
    assert harness_triage.person_only(step)
    said = owner_asks.ask(step)
    assert said["title"] != "A step only you can take" and said["why"] and said["how"]


def test_every_kind_only_the_owner_can_take_has_a_step_above():
    for kind in harness_triage.PERSON_ONLY:
        assert any(kind.search(step) for step in STEPS), kind.pattern


def test_a_step_of_no_known_kind_is_shown_in_its_own_words():
    said = owner_asks.ask("reboot")
    assert (said["how"], said["why"]) == ("Reboot", "")
    assert owner_asks.ask("")["how"] == ""
