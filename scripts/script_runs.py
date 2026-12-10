#!/usr/bin/env python3
"""The scripts page the dashboard gateway serves on every project's dashboard port.

A project lists the scripts it keeps under `[[scripts.run]]` in its `.devkit.toml`
(`scripts/hooks/script_index.py` says how, and its vendored test fails a project that
leaves one out). `dashboards.py` answers `SCRIPTS_PATH` itself on the project's port,
asleep or awake, and hands each request here:

| Request | Answer |
| --- | --- |
| `GET  SCRIPTS_PATH` | the page: one card per script, its inputs as fields, a Run button |
| `GET  SCRIPTS_PATH/state` | every script and its latest run, as JSON |
| `GET  SCRIPTS_PATH/output?name=N&offset=B` | run N's output from byte B |
| `POST SCRIPTS_PATH/run` | `{"name", "values"}`: start it; 409 while it already runs |
| `POST SCRIPTS_PATH/stop` | `{"name"}`: stop it and everything it started |

**A request starts a run and returns; it never waits on one** (`.claude/rules/dashboards.md`).
The run is a windowless child of the gateway, in the project's checkout, its output in
`logs/scripts/<project>/<name>.log` under devkit's home, which the page polls. One run of
a script at a time; different scripts run side by side. A run is a child of the gateway's
job object, so it ends with the gateway, and `Gateway.retiring` waits for it.

**Anything on the machine can reach 127.0.0.1, including a web page in the same
browser**, so every request is held to `refused`: the `Host` must be this port on
loopback (a DNS-rebound name is not), an `Origin`, where sent, the same, and a POST must
carry `TOKEN_HEADER` with the token this gateway put in the page. A custom header makes a
cross-site `fetch` preflight, which nothing here answers. What runs is only ever a listed
command with declared inputs (`script_index.build_argv`), never a command the request names.

Tested in `tests/test_script_runs.py`.
"""

from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
import harness_config
import script_index

SCRIPTS_PATH = "/.devkit-gateway/scripts"
TOKEN_HEADER = "x-devkit-token"  # noqa: S105 - the header's name, not a credential
OUTPUT_DIR = Path("logs/scripts")
# The most of a run's output one poll hands back.
OUTPUT_CHUNK = 64 * 1024
LOOPBACK = ("127.0.0.1", "localhost")

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOWS = os.name == "nt"

# `(status line, content type, body)`: what `dashboards.respond` sends.
Answer = tuple[str, str, bytes]


def spawn_run(argv: list[str], cwd: Path, output: Path) -> subprocess.Popen:
    """One run, windowless, its output in `output` (this run's only)."""
    output.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "DEVKIT_SCRIPT_RUN": "1"}
    with output.open("wb") as sink:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
            start_new_session=not WINDOWS,
        )


@dataclass
class Run:
    """One run of a script: what it ran, when, and how it ended."""

    argv: list[str]
    started: float
    process: subprocess.Popen | None
    code: int | None = None
    ended: float = 0.0
    stopped: bool = False

    def running(self, clock: Callable[[], float]) -> bool:
        if self.process is not None and self.code is None:
            code = self.process.poll()
            if code is not None:
                self.code, self.ended = code, clock()
        return self.process is not None and self.code is None

    def view(self, clock: Callable[[], float]) -> dict[str, Any]:
        running = self.running(clock)
        until = clock() if running else self.ended
        return {
            "argv": self.argv,
            "running": running,
            "started": self.started,
            "seconds": int(max(0.0, until - self.started)),
            "code": self.code,
            "stopped": self.stopped,
        }


@dataclass
class Manifest:
    """The checkout's `.devkit.toml` as last read, reread when its bytes move."""

    stamp: tuple[float, int] = (-1.0, -1)
    config: harness_config.Config = field(default_factory=harness_config.Config)
    problems: list[str] = field(default_factory=list)


def _json(status: str, payload: object) -> Answer:
    return status, "application/json", json.dumps(payload).encode()


def _error(status: str, message: str) -> Answer:
    return _json(status, {"error": message})


def refused(method: str, headers: Mapping[str, str], port: int, token: str) -> str:
    """Why a request may not reach the runner, "" when it may (module docstring)."""
    hosts = {f"{name}:{port}" for name in LOOPBACK}
    if headers.get("host", "") not in hosts:
        return "the scripts page answers only on 127.0.0.1"
    origin = headers.get("origin")
    if origin and origin not in {f"http://{host}" for host in hosts}:
        return f"a request from {origin} may not run scripts"
    if method == "POST" and headers.get(TOKEN_HEADER, "") != token:
        return "reload the scripts page: its token is not this gateway's"
    return ""


@dataclass(frozen=True)
class Place:
    """Whose scripts, run where, asked for on which port, their output kept where."""

    project: str
    checkout: Path
    port: int
    output_dir: Path


def kill(process: subprocess.Popen) -> None:
    """The plain stop; the gateway hands `dashboards.kill_tree`, which takes children too."""
    process.kill()


@dataclass(frozen=True)
class RunMachinery:
    """What a runner asks of the machine, so a test can stand in for any of it."""

    start: Callable[[list[str], Path, Path], subprocess.Popen] = spawn_run
    stop: Callable[[subprocess.Popen], None] = kill
    clock: Callable[[], float] = time.time


class ScriptRunner:
    """One project's scripts: what is listed, and the run of each."""

    def __init__(
        self, place: Place, *, python: str, token: str, machinery: RunMachinery | None = None
    ):
        machinery = machinery or RunMachinery()
        self.project = place.project
        self.checkout = place.checkout
        self.port = place.port
        self.output_dir = place.output_dir
        self.python = python
        self.token = token
        self.stop_process = machinery.stop
        self.start_process = machinery.start
        self.clock = machinery.clock
        self.lock = threading.Lock()
        self.runs: dict[str, Run] = {}
        self.manifest = Manifest()

    # --- what is listed ---

    def config(self) -> Manifest:
        """The manifest, read again only when the file's mtime or size moved."""
        path = self.checkout / harness_config.MANIFEST_NAME
        try:
            info = path.stat()
            stamp = (info.st_mtime, info.st_size)
        except OSError:
            stamp = (0.0, 0)
        if stamp != self.manifest.stamp:
            config = harness_config.load(self.checkout)
            problems = script_index.entry_problems(self.checkout, config)
            self.manifest = Manifest(stamp, config, problems)
        return self.manifest

    def busy(self) -> bool:
        """Whether any run is still going: the gateway does not retire under one."""
        with self.lock:
            return any(run.running(self.clock) for run in self.runs.values())

    def state(self) -> dict[str, Any]:
        manifest = self.config()
        with self.lock:
            entries = [self._card(entry) for entry in manifest.config.scripts.run]
        return {"project": self.project, "scripts": entries, "problems": manifest.problems}

    def _card(self, entry: harness_config.ScriptEntry) -> dict[str, Any]:
        run = self.runs.get(entry.name)
        return {
            "name": entry.name,
            "description": entry.description,
            "command": list(entry.command),
            "args": [
                {
                    "name": arg.name,
                    "kind": arg.kind,
                    "flag": arg.flag,
                    "choices": list(arg.choices),
                    "default": arg.default,
                    "required": arg.required,
                }
                for arg in entry.args
            ],
            "run": run.view(self.clock) if run else None,
        }

    def log_of(self, name: str) -> Path:
        return self.output_dir / f"{name}.log"

    # --- runs ---

    def start(self, name: str, values: Mapping[str, object]) -> Answer:
        entry = script_index.find(self.config().config, name)
        if entry is None:
            return _error("404 Not Found", f"{self.project} lists no script named {name!r}")
        argv, why = script_index.build_argv(entry, values, self.python)
        if why:
            return _error("400 Bad Request", why)
        with self.lock:
            current = self.runs.get(name)
            if current is not None and current.running(self.clock):
                return _error("409 Conflict", f"{name} is already running")
            try:
                process = self.start_process(argv, self.checkout, self.log_of(name))
            except OSError as exc:
                return _error("500 Internal Server Error", f"could not run {argv[0]}: {exc}")
            run = Run(argv, self.clock(), process)
            self.runs[name] = run
            return _json("202 Accepted", run.view(self.clock))

    def stop(self, name: str) -> Answer:
        with self.lock:
            run = self.runs.get(name)
            if run is None or not run.running(self.clock):
                return _error("409 Conflict", f"{name} is not running")
            run.stopped = True
            process = run.process
        if process is not None:
            self.stop_process(process)
        with self.lock:
            return _json("200 OK", run.view(self.clock))

    def output(self, name: str, offset: int) -> Answer:
        """Run `name`'s output from byte `offset`; from 0 again when the log is newer."""
        with self.lock:
            run = self.runs.get(name)
            view = run.view(self.clock) if run else None
        text, after = "", 0
        try:
            with self.log_of(name).open("rb") as source:
                size = source.seek(0, os.SEEK_END)
                start = offset if 0 <= offset <= size else 0
                source.seek(start)
                chunk = source.read(OUTPUT_CHUNK)
                text, after = chunk.decode("utf-8", errors="replace"), start + len(chunk)
        except OSError:
            pass
        return _json("200 OK", {"text": text, "offset": after, "run": view})

    # --- HTTP ---

    def handle(
        self, method: str, path: str, query: str, headers: Mapping[str, str], body: bytes
    ) -> Answer:
        """The answer to one request under `SCRIPTS_PATH`."""
        why = refused(method, headers, self.port, self.token)
        if why:
            return _error("403 Forbidden", why)
        route = (method, path[len(SCRIPTS_PATH) :].rstrip("/"))
        if route == ("GET", ""):
            return "200 OK", "text/html; charset=utf-8", self.page()
        if route == ("GET", "/state"):
            return _json("200 OK", self.state())
        if route == ("GET", "/output"):
            fields = urllib.parse.parse_qs(query)
            offset = (fields.get("offset") or ["0"])[0]
            name = (fields.get("name") or [""])[0]
            return self.output(name, int(offset) if offset.isdigit() else 0)
        if method == "POST" and route[1] in ("/run", "/stop"):
            return self._post(route[1], body)
        return _error("404 Not Found", f"no {method} {path}")

    def _post(self, action: str, body: bytes) -> Answer:
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error("400 Bad Request", "the body must be JSON")
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
            return _error("400 Bad Request", 'the body must be {"name": ...}')
        if action == "/stop":
            return self.stop(payload["name"])
        values = payload.get("values") or {}
        if not isinstance(values, dict):
            return _error("400 Bad Request", "`values` must be an object")
        return self.start(payload["name"], values)

    def page(self) -> bytes:
        settings = json.dumps({"base": SCRIPTS_PATH, "token": self.token, "header": TOKEN_HEADER})
        return (
            PAGE.replace("$PROJECT", html.escape(self.project))
            .replace("$SETTINGS", settings.replace("</", "<\\/"))
            .encode()
        )


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$PROJECT scripts</title>
<style>
:root { color-scheme: light dark; --muted: #6b6b6b; --bad: #b42318; --good: #067647;
  --line: #d9d9d9; --card: rgba(127,127,127,.06); }
@media (prefers-color-scheme: dark) {
  :root { --muted: #a3a3a3; --bad: #f97066; --good: #47cd89; --line: #3a3a3a; } }
body { font: 15px/1.5 system-ui, sans-serif; max-width: 920px; margin: 5vh auto; padding: 0 20px; }
h1 { font-size: 20px; margin: 0 0 4px; }
h2 { font-size: 16px; margin: 0; }
.muted { color: var(--muted); font-size: 13px; }
.bad { color: var(--bad); }
.good { color: var(--good); }
#filter { font: inherit; width: 100%; box-sizing: border-box; padding: 6px 10px; margin: 14px 0; }
.card { border: 1px solid var(--line); border-radius: 8px; padding: 12px 14px; margin: 0 0 12px;
  background: var(--card); }
.card code { font: 12px ui-monospace, Consolas, monospace; color: var(--muted); }
.inputs { display: flex; flex-wrap: wrap; gap: 8px 14px; margin: 10px 0 0; }
.inputs label { font-size: 13px; display: flex; flex-direction: column; gap: 2px; }
.inputs label.check { flex-direction: row; align-items: center; gap: 6px; }
input, select, button { font: inherit; }
input[type=text], select { padding: 3px 6px; min-width: 140px; }
.actions { display: flex; align-items: center; gap: 10px; margin-top: 10px; }
button { padding: 4px 14px; cursor: pointer; }
pre { font: 12px/1.45 ui-monospace, Consolas, monospace; border: 1px solid var(--line);
  border-radius: 6px; padding: 8px 10px; max-height: 360px; overflow: auto; white-space: pre-wrap;
  margin: 10px 0 0; }
pre:empty { display: none; }
</style>
</head>
<body>
<h1>$PROJECT scripts</h1>
<p class="muted">Every script this project keeps, from its <code>.devkit.toml</code>. A run
goes on in the background; leaving this page does not stop it.</p>
<div id="problems" class="bad"></div>
<input id="filter" type="search" placeholder="Filter scripts" aria-label="Filter scripts">
<div id="list"><p class="muted">Loading…</p></div>
<script>
"use strict";
const S = $SETTINGS;
const cards = new Map();
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...kids);
  return node;
};
async function call(path, body) {
  const init = body === undefined ? {cache: "no-store"} : {
    method: "POST", body: JSON.stringify(body),
    headers: {"Content-Type": "application/json", [S.header]: S.token},
  };
  const res = await fetch(S.base + path, init);
  return [res.ok, await res.json()];
}
function field(arg) {
  const label = el("label", {}, arg.name + (arg.required ? " *" : ""));
  let input;
  if (arg.kind === "flag") {
    input = el("input", {type: "checkbox", checked: ["1", "true", "on", "yes"].includes(arg.default)});
    label.className = "check";
    label.prepend(input);
  } else if (arg.kind === "choice") {
    input = el("select", {}, ...(arg.required ? [] : [el("option", {value: ""}, "")]),
      ...arg.choices.map((c) => el("option", {value: c, selected: c === arg.default}, c)));
    label.append(input);
  } else {
    input = el("input", {type: "text", value: arg.default, placeholder: arg.flag || ""});
    label.append(input);
  }
  input.dataset.name = arg.name;
  return label;
}
function card(s) {
  const status = el("span", {className: "muted", role: "status"});
  const run = el("button", {type: "button"}, "Run");
  const stop = el("button", {type: "button", hidden: true}, "Stop");
  const out = el("pre");
  const inputs = el("div", {className: "inputs"}, ...s.args.map(field));
  const node = el("section", {className: "card"},
    el("h2", {}, s.name), el("div", {}, s.description), el("code", {}, s.command.join(" ")),
    inputs, el("div", {className: "actions"}, run, stop, status), out);
  const c = {node, status, run, stop, out, offset: 0, polling: false, text: s.name + " " + s.description};
  run.onclick = async () => {
    const values = {};
    for (const i of inputs.querySelectorAll("[data-name]")) {
      values[i.dataset.name] = i.type === "checkbox" ? i.checked : i.value;
    }
    const [ok, body] = await call("/run", {name: s.name, values});
    if (!ok) { status.className = "bad"; status.textContent = body.error; return; }
    out.textContent = ""; c.offset = 0; show(c, body); follow(s.name, c);
  };
  stop.onclick = async () => { const [, body] = await call("/stop", {name: s.name}); show(c, body.error ? null : body); };
  cards.set(s.name, c);
  return c;
}
function show(c, r) {
  if (!r) return;
  c.run.disabled = r.running; c.stop.hidden = !r.running;
  if (r.running) { c.status.className = "muted"; c.status.textContent = `running ${r.seconds}s`; return; }
  const good = r.code === 0;
  c.status.className = good ? "good" : "bad";
  c.status.textContent = r.stopped ? `stopped after ${r.seconds}s`
    : `${good ? "finished" : "failed (exit " + r.code + ")"} after ${r.seconds}s`;
}
async function follow(name, c) {
  if (c.polling) return;
  c.polling = true;
  try {
    for (;;) {
      const [, body] = await call(`/output?name=${encodeURIComponent(name)}&offset=${c.offset}`);
      if (body.text) { c.out.textContent += body.text; c.out.scrollTop = c.out.scrollHeight; }
      c.offset = body.offset; show(c, body.run);
      if (!body.run || !body.run.running) break;
      await new Promise((r) => setTimeout(r, 1000));
    }
  } finally { c.polling = false; }
}
async function load() {
  let ok, state;
  try { [ok, state] = await call("/state"); } catch (e) { ok = false; state = {error: String(e)}; }
  const list = document.getElementById("list");
  if (!ok) { list.textContent = state.error || "could not read the scripts"; return; }
  document.getElementById("problems").textContent = state.problems.join("\\n");
  list.replaceChildren();
  if (!state.scripts.length) {
    list.append(el("p", {className: "muted"}, "No scripts listed under [[scripts.run]] in .devkit.toml."));
  }
  for (const s of state.scripts) {
    const c = card(s);
    list.append(c.node);
    if (s.run) { show(c, s.run); follow(s.name, c); }
  }
}
document.getElementById("filter").oninput = (e) => {
  const words = e.target.value.toLowerCase().split(/\\s+/).filter(Boolean);
  for (const c of cards.values()) {
    c.node.hidden = !words.every((w) => c.text.toLowerCase().includes(w));
  }
};
load();
</script>
</body>
</html>
"""
