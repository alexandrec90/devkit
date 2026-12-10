"""`scripts/tree_database.py`: a fixer's tree gets the database its `DATABASE_URL` names."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import tree_database

URL = "postgresql+psycopg://d2_trader@127.0.0.1:5442/d2_trader"
CONFIG = {
    "services": {
        "app": {"ports": [{"target": 8000, "published": "8010"}]},
        "db": {"ports": [{"mode": "ingress", "target": 5432, "published": "5442"}]},
        "worker": {},
    }
}


def fake_runner(config: tuple[int, str] = (0, json.dumps(CONFIG)), up: tuple[int, str] = (0, "")):
    calls = []

    def run(argv, timeout, cwd=None):
        calls.append((tuple(argv), cwd))
        code, out = config if argv[2] == "config" else up
        return subprocess.CompletedProcess(argv, code, out, "" if code == 0 else "engine down")

    return run, calls


def tree_with(tmp_path: Path, monkeypatch, env: str, checkout_compose: bool = True) -> Path:
    checkout = tmp_path / "d2-trader"
    checkout.mkdir()
    if checkout_compose:
        (checkout / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".env").write_text(env, encoding="utf-8")
    monkeypatch.setattr(tree_database.worktree_env, "checkout_of", lambda _t: checkout)
    return tree


def test_a_silent_local_port_starts_the_checkouts_service_that_publishes_it(tmp_path, monkeypatch):
    """f9ad1eed: d2-trader's fixer found nothing on 5442 and started a throwaway Postgres
    by hand. The checkout's own `db` is what the copied `.env` points at."""
    tree = tree_with(tmp_path, monkeypatch, f"# local\nDATABASE_URL={URL}\n")
    run, calls = fake_runner()
    notes = tree_database.ensure(tree, runner=run, probe=lambda host, port: False)
    checkout = str(tmp_path / "d2-trader")
    assert calls == [
        (("docker", "compose", "config", "--format", "json"), checkout),
        (("docker", "compose", "up", "-d", "--wait", "db"), checkout),
    ]
    assert notes == [
        "started d2-trader's compose service `db`: nothing answers at 127.0.0.1:5442, "
        "the tree's DATABASE_URL"
    ]


def test_a_port_that_answers_is_left_alone(tmp_path, monkeypatch):
    tree = tree_with(tmp_path, monkeypatch, f"DATABASE_URL={URL}\n")
    run, calls = fake_runner()
    assert tree_database.ensure(tree, runner=run, probe=lambda host, port: True) == []
    assert calls == []


def test_a_remote_url_or_no_env_does_nothing(tmp_path, monkeypatch):
    remote = URL.replace("127.0.0.1", "db.example.com")
    tree = tree_with(tmp_path, monkeypatch, f'DATABASE_URL="{remote}"\n')
    run, calls = fake_runner()

    def never(host, port):
        raise AssertionError("probed")

    assert tree_database.ensure(tree, runner=run, probe=never) == []
    assert tree_database.ensure(tmp_path / "absent", runner=run, probe=never) == []
    assert calls == []


def test_a_failed_start_is_a_note_naming_what_docker_said(tmp_path, monkeypatch):
    tree = tree_with(tmp_path, monkeypatch, f"DATABASE_URL={URL}\n")
    run, _ = fake_runner(up=(1, ""))
    (note,) = tree_database.ensure(tree, runner=run, probe=lambda host, port: False)
    assert note.startswith("could not start d2-trader's compose service `db`")
    assert note.endswith(": engine down")


def test_no_service_publishing_the_port_is_said_and_nothing_is_started(tmp_path, monkeypatch):
    tree = tree_with(tmp_path, monkeypatch, f"DATABASE_URL={URL.replace('5442', '5999')}\n")
    run, calls = fake_runner()
    (note,) = tree_database.ensure(tree, runner=run, probe=lambda host, port: False)
    assert "publishes no service on 5999" in note
    assert [argv[2] for argv, _ in calls] == ["config"]
    run, _ = fake_runner(config=(1, ""))
    (note,) = tree_database.ensure(tree, runner=run, probe=lambda host, port: False)
    assert note.endswith("publishes no service on 5999: engine down")


def test_a_checkout_with_no_stack_is_told_to_the_fixer(tmp_path, monkeypatch):
    tree = tree_with(tmp_path, monkeypatch, f"DATABASE_URL={URL}\n", checkout_compose=False)
    run, calls = fake_runner()
    (note,) = tree_database.ensure(tree, runner=run, probe=lambda host, port: False)
    assert "no checkout stack publishes it" in note
    assert calls == []


def test_dotenv_value_reads_the_last_unquoted_assignment():
    text = "# DATABASE_URL=commented\nexport DATABASE_URL='first'\nDATABASE_URL = \"second\"\n"
    assert tree_database.dotenv_value(text, "DATABASE_URL") == "second"
    assert tree_database.dotenv_value("OTHER=1\n", "DATABASE_URL") == ""


def test_local_port_takes_only_this_pcs_hosts_with_a_port():
    assert tree_database.local_port(URL) == ("127.0.0.1", 5442)
    assert tree_database.local_port("postgresql://u@localhost:5433/x") == ("localhost", 5433)
    assert tree_database.local_port("postgresql://u@localhost/x") is None
    assert tree_database.local_port("postgresql://u@db:5432/x") is None
    assert tree_database.local_port("postgresql://u@localhost:notaport/x") is None
    assert tree_database.local_port("") is None


def test_publishing_service_matches_the_published_port_only():
    assert tree_database.publishing_service(CONFIG, 5442) == "db"
    assert tree_database.publishing_service(CONFIG, 5432) == "", "a container port is not published"
    assert tree_database.publishing_service({"services": []}, 5442) == ""
    assert tree_database.publishing_service({}, 5442) == ""


def test_answers_is_true_for_a_listening_socket_and_false_once_closed():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(8)  # neither probe is accepted, so each holds a backlog slot
        port = server.getsockname()[1]
        assert tree_database.answers("127.0.0.1", port)
        assert tree_database.answers(tree_database.ANY_ADDRESS, port), "probed as loopback"
    assert not tree_database.answers("127.0.0.1", port, timeout=0.5)
