"""checks/fixers_on_token.py: the measure for "is there no way to automate claude login?"."""

from __future__ import annotations

import json
import os
from pathlib import Path

import acceptance as ac
import fixer_token
from support import load_script

measure = load_script("checks/fixers_on_token.py")

CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "fixers-run-on-token.toml"
ANSWERED = {"type": "assistant", "message": {}}
REFUSED = {"type": "assistant", "isApiErrorMessage": True, "error": measure.REFUSED}
SAVED = 1_798_000_000


def launch(root: Path, name: str, rows: list[dict], *, token: bool = True, at: int = 60, code=0):
    home, projects = root / "home", root / "code"
    record = projects / "radio" / ".claude" / "worktrees" / name / "logs" / "fix-launch.json"
    record.parent.mkdir(parents=True)
    argv = ["claude", "--bg", *(["--settings", str(home / measure.TOKEN)] if token else [])]
    record.write_text(json.dumps({"argv": argv, "returncode": code, "session": name}), "utf-8")
    os.utime(record, (SAVED + at, SAVED + at))
    log = home / ".claude" / "projects" / "radio" / f"{name}-full-id.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(row) + "\n" for row in rows) + "not json\n", "utf-8")


def read(root: Path) -> tuple[int, int, int]:
    said = measure.readings(root / "code", root / "home")
    return said["sessions_on_token"], said["sessions_without_token"], said["token_refusals"]


def test_only_sessions_sent_after_the_token_are_counted(tmp_path):
    launch(tmp_path, "aaaa", [ANSWERED])
    assert read(tmp_path) == (0, 0, 0), "no token yet: the check waits"
    token = tmp_path / "home" / measure.TOKEN
    token.parent.mkdir(parents=True)
    token.write_text("{}", encoding="utf-8")
    os.utime(token, (SAVED, SAVED))
    launch(tmp_path, "bbbb", [ANSWERED], token=False, at=-60)
    launch(tmp_path, "cccc", [], code=1)
    assert read(tmp_path) == (1, 0, 0)
    launch(tmp_path, "dddd", [ANSWERED], token=False)
    launch(tmp_path, "eeee", [ANSWERED, REFUSED])
    launch(tmp_path, "ffff", [])
    assert read(tmp_path) == (1, 1, 1), "one that has not spoken yet counts nowhere"


def test_the_check_reads_the_file_the_launcher_hands_over(monkeypatch):
    monkeypatch.delenv(fixer_token.FILE_ENV)
    assert fixer_token.path() == Path.home() / measure.TOKEN
    check = CHECK.read_text(encoding="utf-8")
    assert "fixers_on_token.py" in check and 'case = "sessions_on_token"' in check


def test_main_prints_every_measure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(measure.Path, "home", lambda: tmp_path)
    assert measure.main([str(tmp_path / "devkit")]) == 0
    assert capsys.readouterr().out.count(" = 0\n") == 3
