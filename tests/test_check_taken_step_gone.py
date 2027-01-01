"""checks/taken_step_gone.py: no step stays on the dashboard once it is taken."""

from __future__ import annotations

import http.client
import socket
from pathlib import Path

import acceptance as ac
import harness_triage
import pytest
from support import load_script

measure = load_script("checks/taken_step_gone.py")

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ac.CHECKS_DIR / "taken-step-gone.toml"
LOGIN = "run `claude auth login` on this machine"


def page(*steps: tuple[str, list[str]], off: str = "") -> dict:
    machines: list[dict] = [{"host": "PC-A"}, {"host": "pc-b"}]
    machines += [{"host": off, "offline": True}] if off else []
    return {
        "passes": {"person": [{"step": step, "hosts": hosts} for step, hosts in steps]},
        "machines": machines,
    }


def read(monkeypatch, state: dict, owed: dict) -> dict[str, int]:
    monkeypatch.setattr(measure, "awaited", lambda host, _checkout: owed[host])
    return measure.readings(state, ROOT)


def test_the_page_of_2026_12_31_is_counted(monkeypatch):
    state = page((LOGIN, ["pc-a", "pc-b"]))
    found = read(monkeypatch, state, {"pc-a": set(), "pc-b": set()})
    assert found == {
        "page_answers": 1,
        "steps_shown": 1,
        "pcs_read": 2,
        "steps_nobody_awaits": 1,
    }


def test_a_step_one_of_its_two_pcs_no_longer_awaits_is_counted(monkeypatch):
    state = page((LOGIN, ["pc-a", "pc-b"]))
    owed = {"pc-a": {LOGIN}, "pc-b": set()}
    assert read(monkeypatch, state, owed)["steps_nobody_awaits"] == 1


def test_an_awaited_step_and_a_page_with_none_count_nothing(monkeypatch):
    owed = {"pc-a": {LOGIN}, "pc-b": set()}
    assert read(monkeypatch, page((LOGIN, ["PC-A"])), owed)["steps_nobody_awaits"] == 0
    assert read(monkeypatch, page(), owed)["steps_nobody_awaits"] == 0


def test_a_step_owed_on_a_pc_that_is_off_is_not_judged(monkeypatch):
    owed: dict = {"pc-a": set(), "pc-b": set()}
    state = page((LOGIN, ["pc-c"]), ("power on pc-c", []), off="pc-c")
    assert read(monkeypatch, state, owed)["steps_nobody_awaits"] == 0


def test_a_step_naming_no_pc_is_any_pcs(monkeypatch):
    state = page(("power on pc-c", []))
    none: dict = {"pc-a": set(), "pc-b": set()}
    assert read(monkeypatch, state, none)["steps_nobody_awaits"] == 1
    some = {"pc-a": set(), "pc-b": {"power on pc-c"}}
    assert read(monkeypatch, state, some)["steps_nobody_awaits"] == 0


def test_a_pc_that_could_not_be_asked_leaves_the_reading_out(monkeypatch):
    found = read(monkeypatch, page(), {"pc-a": set(), "pc-b": None})
    assert "steps_nobody_awaits" not in found and found["pcs_read"] == 1


@pytest.mark.parametrize(
    "others", [[], [{"host": "pc-b", "pending": True}]], ids=["alone", "asked"]
)
def test_a_page_that_has_not_heard_from_every_pc_is_not_judged(monkeypatch, others):
    state = {**page(), "machines": [{"host": "pc-a"}, *others]}
    assert not measure.complete(state)
    assert "steps_nobody_awaits" not in read(monkeypatch, state, {"pc-a": set()})


def test_no_page_is_a_missing_reading(monkeypatch):
    found = read(monkeypatch, {}, {})
    assert found["page_answers"] == 0 and "steps_nobody_awaits" not in found


def test_a_pc_says_what_its_own_open_rows_await(monkeypatch):
    """The real program, run here the way it runs on each PC."""
    monkeypatch.setenv("DEVKIT_HOST", "pc-a")
    step = f"{harness_triage.PERSON_STEP} {LOGIN}"
    line = "2026-12-22T00:00:00+00:00\tevent=fix-pass-finding\tproject=devkit"
    rows = [f"{line}\thost={host}\tdetail=x-{host}: y -- {step}" for host in ("pc-a", "pc-b")]
    monkeypatch.setattr(measure, "ASK", measure.ASK.replace("triage.load(root)", "ROWS"))
    monkeypatch.setattr(
        measure,
        "ASK",
        measure.ASK.replace("own =", f"ROWS = triage.read_items({rows[0]!r})\nown ="),
    )
    here = socket.gethostname().lower()
    assert measure.awaited(here, ROOT) == {LOGIN}
    monkeypatch.setattr(measure, "ASK", measure.ASK.replace(repr(rows[0]), repr(rows[1])))
    assert measure.awaited(here, ROOT) == set()
    monkeypatch.setattr(measure, "ASK", "print('junk')")
    assert measure.awaited(here, ROOT) is None


def test_another_pc_is_asked_over_ssh_from_its_own_checkout(monkeypatch):
    import fleet

    monkeypatch.setattr(fleet, "known_here", lambda _root: None)
    monkeypatch.setattr(
        fleet, "remote_for", lambda host, *_a, **_k: ["ssh", host, "py", "code/devkit/scripts/x.py"]
    )
    assert measure.argv_for("pc-z", ROOT) == (["ssh", "pc-z", "py", "-"], "code/devkit")


def test_a_step_just_taken_is_read_again(monkeypatch, capsys):
    pages = [page((LOGIN, ["pc-a"])), page()]
    monkeypatch.setattr(measure, "page_state", lambda: pages.pop(0))
    monkeypatch.setattr(measure, "awaited", lambda *_a: set())
    monkeypatch.setattr(measure.time, "sleep", lambda _seconds: None)
    assert measure.main(["x", str(ROOT)]) == 0
    assert "steps_nobody_awaits = 0" in capsys.readouterr().out and not pages


def test_an_unreadable_page_is_empty(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(http.client.HTTPConnection, "request", refuse)
    assert measure.page_state() == {}


@pytest.mark.parametrize("name", ["page_answers", "steps_nobody_awaits"])
def test_the_check_bounds_what_the_measure_prints(name):
    assert f"[measure.{name}]" in CHECK.read_text(encoding="utf-8")
