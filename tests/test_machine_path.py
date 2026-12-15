"""`scripts/machine_path.py`: a quote left open in the machine PATH, and what it hides."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import machine_path

OPEN = 'C:\\Python314;C:\\Program Files\\WireGuard";C:\\Warp'
CLOSED = OPEN.replace('"', "")


def test_is_open_counts_what_closed_path_counts():
    assert machine_path.is_open(OPEN)
    for whole in (CLOSED, '"C:\\a;b";C:\\c', "", None):
        assert not machine_path.is_open(whole)


def test_hides_only_a_tool_the_pc_has_behind_an_open_quote(monkeypatch):
    monkeypatch.setattr(machine_path.shutil, "which", lambda tool: tool if tool == "uv" else None)
    assert machine_path.hides("uv", lambda: OPEN)
    assert not machine_path.hides("uv", lambda: CLOSED)
    assert not machine_path.hides("gone", lambda: OPEN)
    assert not machine_path.hides("", lambda: OPEN)


def test_the_registry_is_read_where_there_is_one():
    found = machine_path.machine_path()
    assert bool(found) == (sys.platform == "win32")
