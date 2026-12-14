"""`scripts/fix_stranded.py`: a stranded box is a ledger row until it is not."""

from __future__ import annotations

from pathlib import Path

import pytest

import fix_findings
import fix_stranded
import harness_triage as triage
import worktree

BOX = "devkit--fix-pr750-1111"


def _row(box: str, stranded: bool, action: str = worktree.HOLD) -> dict:
    return {
        "box": box,
        "action": action,
        "reason": "ready -- 6 commit(s), never pushed",
        "verdict": "ready",
        "pr": None,
        "pr_url": "",
        "pr_state": "",
        "checks": "",
        "age_days": 33.0,
        "stranded": stranded,
        "notes": ["a note under the box"],
    }


def _report(*rows: dict) -> str:
    """The reconcile report as the scheduled job renders it."""
    return worktree.render_reconcile({"applied": True, "boxes": list(rows), "automerge": True})


def _write(devkit: Path, text: str) -> None:
    path = devkit / fix_stranded.RECONCILE_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# devkit worktree reconcile\n# exit=0\n\n{text}\n", encoding="utf-8")


def test_the_log_path_is_worktrees_own():
    assert fix_stranded.RECONCILE_LOG == Path(worktree.RECONCILE_LOG)


def test_stranded_boxes_reads_only_the_stranded_heading():
    text = _report(
        _row(BOX, True), _row("devkit--other-1111", True), _row("carameli--held-1213", False)
    )
    assert fix_stranded.stranded_boxes(text) == [BOX, "devkit--other-1111"]


def test_stranded_boxes_with_none_stranded_is_empty():
    assert fix_stranded.stranded_boxes(_report(_row("carameli--held-1213", False))) == []
    assert fix_stranded.stranded_boxes("") == []


@pytest.mark.parametrize(("box", "project"), [(BOX, "devkit"), ("plain", "plain")])
def test_project_of_reads_the_box_name(box, project):
    assert fix_stranded.project_of(box) == project


def test_detail_names_the_box_and_the_rescue():
    said = fix_stranded.detail(BOX)
    assert BOX in said
    assert f"worktree.py rescue {BOX} --ship" in said


def test_read_report_with_no_log_is_none(tmp_path):
    assert fix_stranded.read_report(tmp_path) is None


def test_findings_file_a_row_per_stranded_box(tmp_path):
    """The regression (fleet audit 2026-12-14): three devkit boxes on desktop-b9fc8vp sat
    stranded for 33 days in a log nobody read, with no ledger row."""
    _write(tmp_path, _report(_row(BOX, True), _row("carameli--held-1213", False)))
    [found] = fix_stranded.findings(tmp_path)
    assert (found.kind, found.project, found.detail) == (
        fix_stranded.KIND,
        "devkit",
        fix_stranded.detail(BOX),
    )


def test_findings_with_no_log_file_nothing(tmp_path):
    assert fix_stranded.findings(tmp_path) == []


def _seed(devkit: Path, *boxes: str) -> list[str]:
    lines = []
    for box in boxes:
        found = fix_findings.Finding(fix_stranded.KIND, "devkit", fix_stranded.detail(box))
        lines.append(
            fix_findings.harness_events.event_line(
                "2026-12-14T11:00:00+00:00", found.event, found.fields()
            )
        )
    (devkit / "logs").mkdir(parents=True, exist_ok=True)
    (devkit / "logs" / "harness-events.log").write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )
    return lines


def test_retire_unstranded_retires_a_box_no_longer_stranded(tmp_path):
    gone, kept = _seed(tmp_path, "devkit--shipped-1111", BOX)
    _write(tmp_path, _report(_row(BOX, True)))
    [line] = fix_stranded.retire_unstranded(tmp_path)
    assert line.startswith(f"retired [{triage.item_id(gone)}] -- the last reconcile")
    left = triage.open_items(triage.load(tmp_path))
    assert [item.id for item in left] == [triage.item_id(kept)]


def test_retire_unstranded_with_no_report_retires_nothing(tmp_path):
    _seed(tmp_path, BOX)
    assert fix_stranded.retire_unstranded(tmp_path) == []
    assert len(triage.open_items(triage.load(tmp_path))) == 1
