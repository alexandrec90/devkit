"""checks/timed_out_send_claim.py: the measure of a send the pass's clock ended."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import e2e_results
import fix_send
import ship_intent
import sweep

probe = load_script("checks/timed_out_send_claim.py")

# What the probe replaces for its own process, which here is the suite's.
REPLACED = (
    (fix_send.fix_claims.job_claims, "claim"),
    (fix_send.fix_claims.job_claims, "wait_turn"),
    (fix_send.fix_claims.job_claims, "free_disk_mb"),
    (fix_send.host_memory, "available_mb"),
    (fix_send, "dispatch"),
    (fix_send, "passed_since"),
    (fix_send, "SEND_GRACE_SECONDS"),
)


@pytest.fixture
def checkout(tmp_path, monkeypatch) -> Path:
    """A devkit checkout with an origin of its own, and a clock that ends every dispatch."""
    for module, name in REPLACED:
        monkeypatch.setattr(module, name, getattr(module, name))
    monkeypatch.setattr(sys, "path", list(sys.path))
    ended = subprocess.CompletedProcess((), sweep.TIMED_OUT, "", "")
    monkeypatch.setattr(ship_intent, "run_quiet", lambda *_a, **_k: ended)
    monkeypatch.setattr(sweep, "past_until", lambda: True)
    path = tmp_path / "projects" / "devkit"
    path.mkdir(parents=True)
    origin = tmp_path / "devkit.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    add = ["git", "remote", "add", "origin", origin.as_posix()]
    subprocess.run(add, cwd=path, check=True)
    return path


@pytest.mark.parametrize("status", [e2e_results.PASSED, e2e_results.FAILED])
def test_the_send_is_measured_whatever_the_last_health_run_said(checkout, status):
    """The probe's red is a runtime health one, so the run after a passed health check read
    it as "passed since the plan": nothing was dispatched, and the check failed itself."""
    last = e2e_results.Result("devkit", status, "236dad0", "main", signature=("x",))
    e2e_results.write(last, checkout, e2e_results.HEALTH)
    assert probe.probe(checkout, checkout.parent) == (1, 1, 0)


def test_a_claim_the_send_keeps_is_counted_and_then_removed(checkout, monkeypatch):
    monkeypatch.setattr(fix_send.fix_claims.Turn, "failed", lambda self, decision: None)
    assert probe.probe(checkout, checkout.parent) == (1, 1, 1)
    held = ["git", "ls-remote", "origin", "refs/devkit/claim/*"]
    assert subprocess.run(held, cwd=checkout, capture_output=True, check=True).stdout == b""
