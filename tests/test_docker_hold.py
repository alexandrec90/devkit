"""`docker_hold.py`: a Docker stopped on purpose stays stopped, and never for good."""

from __future__ import annotations

import pytest
from support import load_script

docker_hold = load_script("scripts/docker_hold.py")


def test_a_hold_says_why_until_it_ends(tmp_path):
    logs = tmp_path / "logs"
    docker_hold.hold(logs, "machine-apps.py is upgrading it", 100.0)
    assert docker_hold.held(logs, 99.0) == "machine-apps.py is upgrading it"
    assert docker_hold.held(logs, 100.0) == "", "a job that died cannot keep Docker down"


def test_release_ends_it_and_is_safe_with_no_hold(tmp_path):
    docker_hold.hold(tmp_path, "why", 100.0)
    docker_hold.release(tmp_path)
    assert docker_hold.held(tmp_path, 1.0) == ""
    docker_hold.release(tmp_path)


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}", '{"until": "soon"}'])
def test_a_file_that_will_not_read_holds_nothing(tmp_path, text):
    (tmp_path / docker_hold.NAME).write_text(text, encoding="utf-8")
    assert docker_hold.held(tmp_path, 1.0) == ""


def test_a_hold_with_no_reason_still_says_something(tmp_path):
    (tmp_path / docker_hold.NAME).write_text('{"until": 5}', encoding="utf-8")
    assert docker_hold.held(tmp_path, 1.0)
