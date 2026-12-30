"""`scripts/notices.py`: what devkit has to tell the owner, kept for the dashboard."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

from support import load_script

notices = load_script("scripts/notices.py")

NOW = _dt.datetime(2026, 12, 19, 9, 0, tzinfo=_dt.UTC)


def test_a_notice_is_kept_and_shown(tmp_path):
    assert notices.record("acceptance", "t", "m", attention=True, root=tmp_path, now=NOW)
    seen = notices.view(tmp_path, NOW)
    assert seen == {
        "notices": [
            {
                "at": NOW.isoformat(timespec="seconds"),
                "source": "acceptance",
                "title": "t",
                "message": "m",
                "attention": True,
            }
        ],
        "attention": 1,
    }


def test_newest_first_and_only_the_window(tmp_path):
    old = NOW - _dt.timedelta(days=notices.DAYS + 1)
    notices.record("workspace", "old", "", root=tmp_path, now=old)
    notices.record("workspace", "first", "", root=tmp_path, now=NOW - _dt.timedelta(hours=2))
    notices.record("robo-qa", "second", "", root=tmp_path, now=NOW)
    seen = notices.view(tmp_path, NOW)
    assert [row["title"] for row in seen["notices"]] == ["second", "first"]
    assert seen["attention"] == 0


def test_no_file_is_no_notice(tmp_path):
    assert notices.view(tmp_path, NOW) == {"notices": [], "attention": 0}


def test_a_broken_line_or_stamp_costs_only_itself(tmp_path):
    path = tmp_path / notices.NOTICES
    path.parent.mkdir(parents=True)
    good = {"at": NOW.isoformat(), "source": "s", "title": "kept", "message": ""}
    lines = ["not json", json.dumps(["a list"]), json.dumps({"at": "never"}), json.dumps(good)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert [row["title"] for row in notices.view(tmp_path, NOW)["notices"]] == ["kept"]


def test_the_file_keeps_only_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(notices, "KEPT", 3)
    for i in range(5):
        notices.record("s", f"n{i}", "", root=tmp_path, now=NOW)
    lines = (tmp_path / notices.NOTICES).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["title"] for line in lines] == ["n2", "n3", "n4"]


def test_long_text_is_cut(tmp_path):
    notices.record("s", "t" * 9000, "m" * 9000, root=tmp_path, now=NOW)
    [row] = notices.view(tmp_path, NOW)["notices"]
    assert len(row["title"]) == len(row["message"]) == notices.TEXT_LIMIT


def test_a_notice_that_cannot_be_written_never_raises(tmp_path, capsys):
    (tmp_path / "logs").write_text("a file where the folder should be", encoding="utf-8")
    assert notices.record("s", "lost", "", root=tmp_path, now=NOW) is False
    assert "notices: not kept" in capsys.readouterr().err


def test_a_naive_stamp_is_read_as_utc(tmp_path):
    path = tmp_path / notices.NOTICES
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"at": "2026-12-19T08:00:00", "title": "n"}) + "\n", "utf-8")
    assert [row["title"] for row in notices.view(tmp_path, NOW)["notices"]] == ["n"]


def test_show_prints_this_pcs_notices(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(notices, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(notices.view, "__defaults__", (tmp_path, None))
    notices.record("s", "shown", "", root=tmp_path)
    assert notices.main(["show"]) == 0
    assert json.loads(capsys.readouterr().out)["notices"][0]["title"] == "shown"


def test_devkits_own_jobs_send_nothing_to_a_device():
    """2026-12-19: the owner turned every devkit notification off; the dashboard has it all.
    The project-facing sender (`devkit_notify.py`) and the listener stay, for projects."""
    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("acceptance.py", "robo_qa.py", "workspace-status.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "import devkit_notify" not in text, name
        assert "import notify" not in text, name
        assert "import notices" in text, name
