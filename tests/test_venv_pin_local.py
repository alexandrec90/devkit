"""`scripts/hooks/venv_pin.py` against a real running program. The rest of its tests are
vendored with it; this one needs a Windows PC, and `local` is a mark not every project has."""

from __future__ import annotations

import subprocess
import sys

import pytest
from support import load_script

venv_pin = load_script("scripts/hooks/venv_pin.py")


@pytest.mark.local
def test_a_running_interpreter_is_in_use(tmp_path):
    """Local: only Windows locks a running program's file."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", tmp_path / ".venv"], check=True)
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    wait = "import sys; print('up', flush=True); sys.stdin.read()"
    held = subprocess.Popen(
        [python, "-c", wait], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    with held:
        assert held.stdout.readline().strip() == "up"
        assert venv_pin.in_use(tmp_path / ".venv")
        held.stdin.close()
    assert held.returncode == 0
