"""`scripts/self_retiring.py`: which person's steps the fix pass retires by itself."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fix_elevated
import fix_findings
import fix_loop
import fix_red
import harness_triage as triage
import self_retiring

STEP = triage.PERSON_STEP


def item(event: str, host: str = "pc-a", **fields: str) -> triage.Item:
    line = triage.harness_events.event_line(
        "2026-12-18T00:00:00+00:00", event, (("project", "devkit"), ("host", host), *fields.items())
    )
    parsed = triage.parse_line(line)
    assert parsed is not None
    return parsed


def finding(kind: str, rest: str = f"held -- {STEP} do it") -> triage.Item:
    return item(fix_findings.FINDING, detail=f"{kind}: {rest}")


def test_each_kind_is_the_constant_its_retirer_files_by():
    """A renamed kind fails here rather than putting the resolve command back silently."""
    assert self_retiring.KINDS == {
        fix_loop.LOGIN_KIND,
        fix_loop.UNTRUSTED_KIND,
        fix_loop.DISK_KIND,
        fix_red.BILLING_KIND,
        fix_elevated.KIND,
    }
    assert self_retiring.FINDING == fix_findings.FINDING
    assert self_retiring.FAILED_RUN_EVENT == fix_loop.FAILED_RUN_EVENT
    assert fix_loop.UNATTENDED_FAILED is self_retiring.UNATTENDED_FAILED


def test_an_owners_step_carries_its_command_unless_the_pass_retires_it():
    login = finding(fix_loop.LOGIN_KIND, f"x -- {STEP} run `claude auth login` on this machine")
    public = finding(fix_loop.HOOK_KIND, f"x -- {STEP} make homelab public")
    assert self_retiring.owner_steps([login], "pc-a") == ["run `claude auth login` on this machine"]
    assert self_retiring.owner_steps([login], "pc-z") == [
        "on pc-a: run `claude auth login` on this machine"
    ]
    [said] = self_retiring.owner_steps([public], "pc-a")
    step, _, command = said.partition(self_retiring.RESOLVE_TAIL)
    assert step == "make homelab public" and f"--resolve-like {public.id} " in command
    assert self_retiring.owner_steps([item("agent-report", message="x")], "pc-a") == []


def test_kind_of_reads_a_findings_head_and_nothing_else():
    assert self_retiring.kind_of(finding("disk-held")) == "disk-held"
    assert self_retiring.kind_of(item("agent-report", detail="disk-held: x")) == ""


def test_a_finding_of_a_retired_kind_retires_itself_and_another_does_not():
    assert self_retiring.retires_itself([finding(fix_loop.LOGIN_KIND)])
    assert not self_retiring.retires_itself([finding(fix_loop.HOOK_KIND)])
    assert not self_retiring.retires_itself([])


def test_a_step_deleting_a_tree_or_powering_a_pc_on_retires_itself():
    rmdir = f'{STEP} from an elevated terminal, run `rmdir /s /q "C:\\Temp\\pytest-of-x"`'
    assert self_retiring.retires_itself([finding("pytest-root-unreadable", f"x -- {rmdir}")])
    power = f"{STEP} power on desktop-b9fc8vp and let it rejoin the tailnet"
    assert self_retiring.retires_itself([item("agent-report", message=f"down -- {power}")])


def test_a_failed_job_retires_itself_only_when_one_pc_filed_every_row():
    """`retire_passed_jobs` reads one PC's artifact, which cannot speak for a peer's runs."""
    said = f"error: hung -- {STEP} reboot"
    message = "unattended task 'Scheduled: x' failed"
    run = self_retiring.FAILED_RUN_EVENT
    a = item(run, "pc-a", message=message, said=said)
    b = item(run, "pc-b", message=message, said=said)
    assert self_retiring.retires_itself([a, a])
    assert not self_retiring.retires_itself([a, b])
    assert not self_retiring.retires_itself([item(run, said=said)]), "no job title, no artifact"
