"""`checks/secrets_in_step.py`: a PC whose keys drifted, or that stopped syncing, is seen."""

from __future__ import annotations

import pytest
from support import load_script

measure = load_script("checks/secrets_in_step.py")
NOW = 1_000_000.0
OLD = NOW - 2 * measure.LATE
KEYS = dict.fromkeys(measure.LOGINS, "v") | {"FMP_KEY": "k", "POSTGRES_PASSWORD": "a"}


def env(mtime: float = OLD, **keys: str) -> dict:
    return {"ibkr_trader": {"mtime": mtime, "keys": {**KEYS, **keys}}}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """`answer(verb, answers, lines)` sets what the PCs say; the store holds `KEYS`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    folder = tmp_path / measure.secrets_sync.STORE
    folder.mkdir(parents=True)
    path = folder / "ibkr_trader.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in KEYS.items()), encoding="utf-8")
    measure.secrets_sync.os.utime(path, (OLD, OLD))
    monkeypatch.setattr(
        measure.secrets_sync, "rotating", lambda _: {"ibkr_trader": frozenset({"QUESTRADE_TOKEN"})}
    )
    said = {
        "envs": [({"a": env(), "b": env()}, [])],
        "edits": [({"a": {"at": NOW - 60}, "b": {"at": NOW - 60}}, [])],
    }

    def gather(_root, verb):
        return said[verb].pop(0) if said[verb][1:] else said[verb][0]

    monkeypatch.setattr(measure.secrets_sync, "gather", gather)
    said["path"] = path
    return said


def test_pcs_in_step_measure_clean(fleet):
    assert measure.measured(NOW) == {
        "pcs_read": 2,
        "pcs_unread": 0,
        "pcs_late": 0,
        "keys_apart": 0,
        "logins_missing": 0,
    }


def test_a_key_that_differs_for_an_hour_is_apart_and_a_fresh_one_is_not(fleet):
    fleet["envs"] = [({"a": env(), "b": env(FMP_KEY="stale")}, [])]
    assert measure.measured(NOW)["keys_apart"] == 1
    fleet["envs"] = [({"a": env(), "b": env(NOW - 60, FMP_KEY="just-changed")}, [])]
    assert measure.measured(NOW)["keys_apart"] == 0


def test_a_pcs_own_database_password_and_token_are_not_apart(fleet):
    fleet["envs"] = [({"a": env(), "b": env(POSTGRES_PASSWORD="b", QUESTRADE_TOKEN="q")}, [])]
    assert measure.measured(NOW)["keys_apart"] == 0


def test_a_pc_that_stopped_syncing_or_never_did_is_late(fleet):
    fleet["edits"] = [({"a": {"at": OLD}, "b": {"at": 0.0}}, [])]
    assert measure.measured(NOW)["pcs_late"] == 2


def test_a_pc_that_answers_the_second_time_is_read(fleet):
    line = "secrets: b not read (exit 124), its .env files left out"
    fleet["envs"] = [({"a": env()}, [line]), ({"a": env(), "b": env()}, [])]
    assert measure.measured(NOW)["pcs_unread"] == 0
    fleet["envs"] = [({"a": env()}, [line])]
    assert measure.measured(NOW)["pcs_unread"] == 1


def test_an_offline_pc_is_not_unread(fleet):
    fleet["envs"] = [({"a": env()}, ["secrets: b is offline, its .env files not read"])]
    assert measure.measured(NOW)["pcs_unread"] == 0


def test_a_login_name_the_store_lacks_is_missing(fleet, capsys, monkeypatch):
    fleet["path"].write_text("TWS_PASSWORD=x\nTWS_USERID=\n", encoding="utf-8")
    monkeypatch.setattr(measure.time, "time", lambda: NOW)
    assert measure.main() == 0
    assert "logins_missing = 3" in capsys.readouterr().out
