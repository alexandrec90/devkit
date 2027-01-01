"""Suite-wide isolation from this machine's own Claude Code config.

`fix_reports.trust` writes Claude Code's `.claude.json` -- the pass answers its trust
prompt -- and reads where Claude Code does, under `CLAUDE_CONFIG_DIR` when that is set.
A test that reached it through a pass with `trusted` faked would otherwise write the
workstation's real file, so every test gets a config directory of its own.

A plugin, loaded by `addopts`, because this directory cannot hold a `conftest.py`
(`tests/support.py` says why) and not every test module imports `support`.
"""

from __future__ import annotations

import machine_jobs
import pytest


@pytest.fixture(autouse=True)
def _own_claude_config(tmp_path_factory, monkeypatch):
    config = tmp_path_factory.mktemp("claude-config")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    # `fixer_token.FILE_ENV`: a workstation's own token changes every launch, and a test
    # that reached `after_refusal` could set the real one aside.
    monkeypatch.setenv("DEVKIT_FIXER_TOKEN_FILE", str(config / "fixer-login" / "settings.json"))
    # A PC that runs only some jobs (`machine_jobs.py`) would have every installer test
    # register the rest disabled: each test reads a machine file of its own, which is absent.
    monkeypatch.setattr(machine_jobs, "REPO_ROOT", config / "devkit")
