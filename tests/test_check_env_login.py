"""checks/env_keeps_database_login.py: the measure robo QA wrote when devkit #1300 failed.

Docker is the faked half: each `docker` call is recorded and answered.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import acceptance as ac
import pytest
from support import load_script

span = load_script("checks/env_keeps_database_login.py")
CHECK = Path(__file__).resolve().parents[1] / ac.CHECKS_DIR / "env-keeps-database-login.toml"
URL = "DATABASE_URL=postgresql://app:example_pw@localhost/app\n"  # pragma: allowlist secret
EXAMPLE = f"POSTGRES_USER=app\nPOSTGRES_PASSWORD=example_pw\n{URL}"


@pytest.fixture
def docker(monkeypatch):
    """A Docker that works, whose database takes only `OWN`; `up=False` for one stopped."""

    def install(up: bool = True) -> list[tuple[str, ...]]:
        calls: list[tuple[str, ...]] = []

        def answer(*args: str) -> bool:
            calls.append(args)
            return up and (args[0] != "exec" or f"PGPASSWORD={span.OWN}" in args)

        monkeypatch.setattr(span, "docker", answer)
        return calls

    return install


def says(monkeypatch, *answers: str) -> None:
    """The fill's own question to the database, answered in turn."""
    left = list(answers)
    monkeypatch.setattr(span.secrets_sync.database_login, "ask", lambda *_: left.pop(0))


def test_a_fill_that_guesses_loses_the_password_and_is_locked_out(tmp_path, monkeypatch, docker):
    calls = docker()
    says(monkeypatch, "absent")
    assert span.measure(EXAMPLE, tmp_path) == (1, 1)
    assert calls[-1][-2:] == ("down", "-v"), "the database it made is removed"


def test_a_fill_that_waits_for_the_database_keeps_its_login(tmp_path, monkeypatch, docker):
    docker()
    says(monkeypatch, "unknown", "refused")
    assert span.measure(EXAMPLE, tmp_path) == (0, 0)


def test_with_docker_stopped_only_the_kept_password_is_measured(tmp_path, monkeypatch, docker):
    calls = docker(up=False)
    says(monkeypatch, "unknown")
    assert span.measure(EXAMPLE, tmp_path) == (0, 0)
    assert calls == [("version",)]


def test_a_database_that_cannot_be_made_is_no_measurement(tmp_path, monkeypatch):
    monkeypatch.setattr(span, "docker", lambda *args: args[0] == "version")
    with pytest.raises(RuntimeError, match="could not be made"):
        span.measure(EXAMPLE, tmp_path)


def test_docker_is_whether_the_call_succeeded(monkeypatch):
    for done, expected in (
        (subprocess.CompletedProcess([], 0), True),
        (subprocess.CompletedProcess([], 1), False),
        (FileNotFoundError("docker"), False),
        (subprocess.TimeoutExpired("docker", 1), False),
    ):

        def run(*_, done=done, **__):
            if isinstance(done, Exception):
                raise done
            return done

        monkeypatch.setattr(span.subprocess, "run", run)
        assert span.docker("version") is expected


def test_the_login_is_read_from_the_url_unquoted():
    url = "DATABASE_URL=postgresql://a:p%40s@h/d\n"  # pragma: allowlist secret - made up
    assert span.url_login(url) == ("a", "p@s")
    assert span.url_login("X=1\n") == ("", "")
    assert span.setting("A=1\nB= 2 \n", "B") == "2" and span.setting("", "B") == ""


def test_main_prints_every_value_the_check_bounds(tmp_path, monkeypatch, capsys):
    (tmp_path / span.EXAMPLE_OF).mkdir()
    (tmp_path / span.EXAMPLE_OF / ".env.example").write_text(EXAMPLE, encoding="utf-8")
    monkeypatch.setattr(span.projects_root, "projects_root", lambda: tmp_path)
    monkeypatch.setattr(span, "measure", lambda *_: (0, 1))
    assert span.main() == 0
    printed = {line.split(" = ")[0] for line in capsys.readouterr().out.splitlines()}
    text = CHECK.read_text(encoding="utf-8")
    assert printed == {"passwords_lost", "locked_out"}
    assert all(f"[measure.{name}]" in text for name in printed)
