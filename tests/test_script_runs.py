"""`script_runs.py`: the scripts page the dashboard gateway answers on each project's port."""

from __future__ import annotations

import json
import os
import sys

import pytest
from support import load_script

script_runs = load_script("scripts/script_runs.py")

PORT = 9100
HOST = {"host": f"127.0.0.1:{PORT}"}
POST = {**HOST, script_runs.TOKEN_HEADER: "t0ken"}

MANIFEST = """
[[scripts.run]]
name = "tool"
description = "says hi"
command = ["{python}", "scripts/tool.py"]
args = [{ name = "venue", kind = "choice", choices = ["a", "b"], required = true }]
"""


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.pid = 4321

    def poll(self):
        return self.returncode


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Harness:
    """A runner over a checkout in `tmp_path`, with its processes and clock stood in."""

    def __init__(self, tmp_path, manifest=MANIFEST):
        self.checkout = tmp_path / "p"
        (self.checkout / "scripts").mkdir(parents=True)
        (self.checkout / "scripts" / "tool.py").write_text("print(1)\n", encoding="utf-8")
        (self.checkout / ".devkit.toml").write_text(manifest, encoding="utf-8")
        self.started: list[list[str]] = []
        self.stopped: list[FakeProcess] = []
        self.process = FakeProcess()
        self.clock = Clock()
        self.runner = script_runs.ScriptRunner(
            script_runs.Place("p", self.checkout, PORT, tmp_path / "out"),
            python="py",
            token="t0ken",
            machinery=script_runs.RunMachinery(start=self.start, stop=self.stop, clock=self.clock),
        )

    def start(self, argv, _cwd, output):
        self.started.append(argv)
        output.parent.mkdir(parents=True, exist_ok=True)
        # Bytes, as a child writes them: `write_text` would make them CRLF on Windows.
        output.write_bytes(b"line one\nline two\n")
        self.process = FakeProcess()
        return self.process

    def stop(self, process):
        self.stopped.append(process)
        process.returncode = 1

    def get(self, path, query=""):
        status, _kind, body = self.runner.handle("GET", path, query, HOST, b"")
        return int(status.split()[0]), body

    def post(self, path, payload, headers=POST):
        body = json.dumps(payload).encode()
        status, _kind, answer = self.runner.handle("POST", path, "", headers, body)
        return int(status.split()[0]), json.loads(answer)


BASE = script_runs.SCRIPTS_PATH


# --- who may ask ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "headers", "says"),
    [
        ("GET", {"host": "127.0.0.1:9100"}, ""),
        ("GET", {"host": "localhost:9100"}, ""),
        ("GET", {"host": "evil.example"}, "answers only on 127.0.0.1"),
        ("GET", {"host": "127.0.0.1:9101"}, "answers only on 127.0.0.1"),
        ("GET", {}, "answers only on 127.0.0.1"),
        ("GET", {"host": "127.0.0.1:9100", "origin": "https://evil.example"}, "may not run"),
        ("GET", {"host": "127.0.0.1:9100", "origin": "http://127.0.0.1:9100"}, ""),
        ("POST", {"host": "127.0.0.1:9100"}, "reload the scripts page"),
        ("POST", {"host": "127.0.0.1:9100", "x-devkit-token": "nope"}, "reload the scripts page"),
        ("POST", {"host": "127.0.0.1:9100", "x-devkit-token": "t0ken"}, ""),
    ],
)
def test_only_this_gateways_own_page_on_loopback_may_ask(method, headers, says):
    said = script_runs.refused(method, headers, 9100, "t0ken")
    assert (says in said) if says else said == ""


def test_a_refused_request_is_a_403_that_runs_nothing(tmp_path):
    h = Harness(tmp_path)
    status, body = h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}}, HOST)
    assert status == 403 and "reload" in body["error"] and h.started == []


# --- the page and its state -------------------------------------------------------------


def test_the_page_carries_the_token_and_escapes_the_project(tmp_path):
    h = Harness(tmp_path)
    h.runner.project = "<p&q>"
    status, page = h.get(BASE)
    text = page.decode()
    assert status == 200 and "&lt;p&amp;q&gt; scripts" in text and "<p&q>" not in text
    assert '"token": "t0ken"' in text and f'"base": "{BASE}"' in text
    assert "$" + "SETTINGS" not in text and "$" + "PROJECT" not in text


def test_the_state_lists_each_script_its_inputs_and_no_run_yet(tmp_path):
    h = Harness(tmp_path)
    status, body = h.get(f"{BASE}/state")
    state = json.loads(body)
    assert status == 200 and state["project"] == "p" and state["problems"] == []
    (card,) = state["scripts"]
    assert card["name"] == "tool" and card["command"] == ["{python}", "scripts/tool.py"]
    assert card["args"][0]["choices"] == ["a", "b"] and card["args"][0]["required"] is True
    assert card["run"] is None


def test_a_malformed_entry_is_shown_as_a_problem(tmp_path):
    h = Harness(tmp_path, '[[scripts.run]]\nname = "x"\ncommand = ["scripts/gone.py"]\n')
    problems = json.loads(h.get(f"{BASE}/state")[1])["problems"]
    assert any("description" in p for p in problems)
    assert any("scripts/gone.py, which does not exist" in p for p in problems)


def test_the_manifest_is_read_again_only_when_it_changes(tmp_path):
    h = Harness(tmp_path)
    first = h.runner.config()
    assert h.runner.config() is first
    manifest = h.checkout / ".devkit.toml"
    manifest.write_text(MANIFEST.replace("says hi", "says hello there"), encoding="utf-8")
    os.utime(manifest, (first.stamp[0] + 5, first.stamp[0] + 5))
    assert h.runner.config().config.scripts.run[0].description == "says hello there"


def test_no_manifest_lists_nothing(tmp_path):
    h = Harness(tmp_path)
    (h.checkout / ".devkit.toml").unlink()
    assert json.loads(h.get(f"{BASE}/state")[1])["scripts"] == []


# --- runs ---------------------------------------------------------------------------------


def test_a_run_starts_its_listed_command_and_answers_at_once(tmp_path):
    h = Harness(tmp_path)
    status, body = h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "b"}})
    assert status == 202 and body["running"] is True and body["seconds"] == 0
    assert h.started == [["py", "scripts/tool.py", "b"]]
    h.clock.now += 7
    card = json.loads(h.get(f"{BASE}/state")[1])["scripts"][0]
    assert card["run"]["running"] is True and card["run"]["seconds"] == 7
    assert h.runner.busy()


def test_a_second_run_while_the_first_goes_is_refused(tmp_path):
    h = Harness(tmp_path)
    h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    status, body = h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    assert status == 409 and "already running" in body["error"] and len(h.started) == 1
    h.process.returncode = 0
    assert h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})[0] == 202


@pytest.mark.parametrize(
    ("payload", "status", "says"),
    [
        ({"name": "nope"}, 404, "lists no script named 'nope'"),
        ({"name": "tool", "values": {"venue": "z"}}, 400, "venue must be one of a, b"),
        ({"name": "tool", "values": {"cmd": "rm"}}, 400, "takes no input named cmd"),
        ({"name": "tool", "values": "x"}, 400, "`values` must be an object"),
        ({"values": {}}, 400, 'the body must be {"name": ...}'),
    ],
)
def test_a_run_that_cannot_be_built_is_refused_with_why(tmp_path, payload, status, says):
    h = Harness(tmp_path)
    got, body = h.post(f"{BASE}/run", payload)
    assert got == status and says in body["error"] and h.started == []


def test_a_body_that_is_not_json_is_a_400(tmp_path):
    h = Harness(tmp_path)
    status, _kind, body = h.runner.handle("POST", f"{BASE}/run", "", POST, b"\xff{")
    assert status.startswith("400") and b"must be JSON" in body


def test_a_command_that_cannot_start_says_so(tmp_path):
    h = Harness(tmp_path)

    def broken(argv, _cwd, _output):
        raise FileNotFoundError("no such file")

    h.runner.start_process = broken
    status, body = h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    assert status == 500 and "could not run py" in body["error"]


def test_stop_ends_a_run_and_says_so(tmp_path):
    h = Harness(tmp_path)
    assert h.post(f"{BASE}/stop", {"name": "tool"})[0] == 409
    h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    status, body = h.post(f"{BASE}/stop", {"name": "tool"})
    assert status == 200 and h.stopped == [h.process]
    assert body["running"] is False and body["stopped"] is True and body["code"] == 1
    assert not h.runner.busy()


def test_output_is_followed_from_an_offset(tmp_path):
    h = Harness(tmp_path)
    h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    status, body = h.get(f"{BASE}/output", "name=tool&offset=0")
    first = json.loads(body)
    assert status == 200 and first["text"] == "line one\nline two\n"
    assert first["offset"] == len("line one\nline two\n") and first["run"]["running"] is True
    rest = json.loads(h.get(f"{BASE}/output", f"name=tool&offset={first['offset']}")[1])
    assert rest["text"] == "" and rest["offset"] == first["offset"]


def test_an_offset_past_the_end_reads_a_new_log_from_the_start(tmp_path):
    h = Harness(tmp_path)
    h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    again = json.loads(h.get(f"{BASE}/output", "name=tool&offset=99999")[1])
    assert again["text"].startswith("line one")
    bad = json.loads(h.get(f"{BASE}/output", "name=tool&offset=-4")[1])
    assert bad["text"].startswith("line one")


def test_output_of_a_script_never_run_is_empty(tmp_path):
    h = Harness(tmp_path)
    body = json.loads(h.get(f"{BASE}/output", "name=tool")[1])
    assert body == {"text": "", "offset": 0, "run": None}


def test_a_finished_run_keeps_its_exit_code_and_time(tmp_path):
    h = Harness(tmp_path)
    h.post(f"{BASE}/run", {"name": "tool", "values": {"venue": "a"}})
    h.clock.now += 3
    h.process.returncode = 2
    h.clock.now += 10
    run = json.loads(h.get(f"{BASE}/state")[1])["scripts"][0]["run"]
    assert run["running"] is False and run["code"] == 2 and run["seconds"] == 13


def test_the_runner_answers_directly_as_it_does_over_http(tmp_path):
    """Each method `handle` routes to, called as the gateway's own code would."""
    h = Harness(tmp_path)
    assert h.runner.log_of("tool") == tmp_path / "out" / "tool.log"
    assert b"<title>p scripts</title>" in h.runner.page()
    assert h.runner.state()["scripts"][0]["run"] is None
    status, _kind, _body = h.runner.start("tool", {"venue": "a"})
    assert status.startswith("202")
    assert json.loads(h.runner.output("tool", 0)[2])["text"].startswith("line one")
    assert h.runner.stop("tool")[0].startswith("200")
    manifest = h.runner.config()
    assert isinstance(manifest, script_runs.Manifest) and manifest.problems == []
    run = h.runner.runs["tool"]
    assert isinstance(run, script_runs.Run) and not run.running(h.clock)
    assert run.view(h.clock)["stopped"] is True


def test_an_unknown_route_is_a_404(tmp_path):
    h = Harness(tmp_path)
    assert h.get(f"{BASE}/elsewhere")[0] == 404
    assert h.post(f"{BASE}/state", {"name": "tool"})[0] == 404


def test_the_default_stop_kills_the_process():
    class Killable:
        killed = False

        def kill(self):
            self.killed = True

    process = Killable()
    script_runs.kill(process)
    assert process.killed and script_runs.RunMachinery().stop is script_runs.kill


def test_spawn_run_writes_the_runs_output_and_marks_its_environment(tmp_path):
    output = tmp_path / "logs" / "x.log"
    code = "import os; print(os.environ['DEVKIT_SCRIPT_RUN'])"
    process = script_runs.spawn_run([sys.executable, "-c", code], tmp_path, output)
    assert process.wait(timeout=30) == 0
    assert output.read_text(encoding="utf-8").strip() == "1"
