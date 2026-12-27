"""`collectors.py`: keep a collector up where it is assigned, down where it is not.

Every docker call goes through a fake here. The properties pinned are the ones that
decide whether a machine ingests at all:

- a machine assigned nothing spawns nothing, from the job or the tray;
- `run` starts what is down and never touches what is up;
- `stop` stops only what is running, and only the collector's own container;
- a project's own health verdict is amber, never a failure of this job;
- the assignment written by `run-here` is what the scheduled pass then acts on.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import functools
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest
from support import load_script

collectors = load_script("scripts/collectors.py")
config = collectors.config

RUN, STOP = config.RUN, config.STOP


def box(service="app", state="running", workdir="C:/ws/ibkr_trader", cid="c1", status="Up 2h"):
    return collectors.Container(cid, workdir, service, state, status)


def one_off(workdir="C:/ws/ibkr_trader", cid="r1", state="running", status="Up 3 minutes"):
    """A `docker compose run app ...` container: the service's own labels, and compose's
    `oneoff=True` -- ibkr_trader's `app-run-ca6ee26ce94e` refetching, 2026-10-13."""
    return collectors.Container(cid, workdir, "app", state, status, "True")


class FakeDocker:
    def __init__(
        self, containers=None, up_ok=True, health=(0, "all good"), built=None, started=None
    ):
        self.containers = containers
        self.up_ok = up_ok
        self.health_answer = health
        self.built_at = built
        self.started_at = started
        self.desktop = False
        # Whether the task list says no Desktop process exists; kept out of `calls`.
        self.absent = False
        # Docker Desktop's own reason its engine is down: none, as for a Desktop quit.
        self.stopped = ""
        self.update = False
        # WSL's service as `sc query` names it: running, as on any machine it works on.
        self.service = "RUNNING"
        self.restarts = None
        self.holds = None
        self.restart_answer = (True, "")
        self.reset_answer = (True, "")
        # Whether WSL itself answers; kept out of `calls`, which other tests compare whole.
        self.wsl = True
        self.wsl_asks = 0
        # The memory half: no limit answered for, no VM size, nothing said of a silent VM
        # -- which checks nothing, so a test about something else fails on nothing here.
        self.limits_answer: dict[str, int] | None = {}
        self.vm = None
        self.evidence = ""
        # Kept out of `calls`, which other tests compare whole.
        self.memory_asks: list[tuple] = []
        self.reclaim_answer = (True, "")
        self.reclaims = 0
        self.calls: list[tuple] = []

    def reclaim_cache(self):
        self.reclaims += 1
        return self.reclaim_answer

    def limits(self, ids):
        self.memory_asks.append(("limits", tuple(ids)))
        return self.limits_answer

    def vm_memory(self):
        return self.vm

    def memory_evidence(self, since):
        self.memory_asks.append(("evidence", since))
        return self.evidence

    def desktop_running(self):
        self.calls.append(("desktop",))
        return self.desktop

    def desktop_absent(self):
        return self.absent

    def updating(self):
        return self.update

    def stop_reason(self):
        return self.stopped

    def wsl_service(self):
        return self.service

    def wsl_answers(self):
        self.wsl_asks += 1
        return self.wsl

    def restart_desktop(self):
        self.calls.append(("restart",))
        return self.restart_answer

    def reset_vm(self):
        self.calls.append(("reset",))
        return self.reset_answer

    def built(self, container):
        self.calls.append(("built", container.id))
        return self.built_at

    def started(self, container):
        self.calls.append(("started", container.id))
        return self.started_at

    def absent_volumes(self, checkout, service):
        return getattr(self, "absent_answer", [])  # kept out of `calls`

    def deploy(self, checkout, service, files=()):
        self.calls.append(("deploy", Path(checkout).name, service))
        # What a staged deploy hands compose, read while the staging still exists.
        self.deployed_files = [(Path(f).name, Path(f).read_text(encoding="utf-8")) for f in files]
        return self.up_ok, "" if self.up_ok else "failed to solve: pip install exited 1"

    def ps(self):
        self.calls.append(("ps",))
        return self.containers

    def up(self, checkout, service):
        self.calls.append(("up", Path(checkout).name, service))
        said = getattr(self, "up_said", "")
        return self.up_ok, said if self.up_ok else "Error response from daemon: no space"

    def stop(self, container):
        self.calls.append(("stop", container.id))
        return True, ""

    def health(self, container, argv):
        self.calls.append(("health", container.id, tuple(argv)))
        return self.health_answer


class FakeGit:
    def __init__(self, head=("c8c7b02", 2000.0), held=""):
        self.head_answer = head
        self.held_answer = held
        self.calls: list[str] = []

    def head(self, checkout, rev="HEAD"):
        self.calls.append("head")
        return self.head_answer

    def held(self, checkout, rev="HEAD"):
        self.calls.append("held")
        return self.held_answer

    def pin(self, checkout, sibling):
        return ""


def target(tmp_path, mode=RUN, project="ibkr_trader", service="app", health=("h",)):
    checkout = tmp_path / project
    (checkout / ".git").mkdir(parents=True, exist_ok=True)
    return collectors.Target(config.Collector(project, service, health), mode, checkout)


def ours(tmp_path, **kw):
    return box(workdir=str(tmp_path / "ibkr_trader"), **kw)


# --- reading docker ----------------------------------------------------------------


def test_ps_rows_are_parsed_and_foreign_containers_skipped():
    text = "c1\tC:\\ws\\ibkr_trader\tapp\trunning\tUp 3 hours\nc2\t\t\trunning\tUp\nshort\n"
    assert collectors.parse_ps(text) == [
        collectors.Container("c1", "C:\\ws\\ibkr_trader", "app", "running", "Up 3 hours")
    ]


def test_ps_rows_carry_composes_oneoff_label_and_a_row_without_it_is_a_service():
    """Compose labels a `compose run` container `oneoff=True` and a service's `False`; an
    empty label (a compose that wrote none) and a row with no such column read as a
    service's, as every container did before the label was asked for."""
    text = (
        "c1\tC:\\ws\\ibkr_trader\tapp\trunning\tUp 16 hours\tFalse\n"
        "r1\tC:\\ws\\ibkr_trader\tapp\trunning\tUp 3 minutes\tTrue\n"
        "c2\tC:\\ws\\ibkr_trader\tdb\trunning\tUp 16 hours\t\n"
        "c3\tC:\\ws\\ibkr_trader\tredis\trunning\tUp 16 hours\n"
    )
    parsed = collectors.parse_ps(text)
    assert [(c.id, c.one_off) for c in parsed] == [
        ("c1", False),
        ("r1", True),
        ("c2", False),
        ("c3", False),
    ]
    assert parsed[1] == one_off("C:\\ws\\ibkr_trader")


def test_ps_asks_for_the_oneoff_label_in_the_column_the_parse_reads_it_from():
    columns = collectors.PS_FORMAT.split("\t")
    assert columns[-1] == '{{.Label "com.docker.compose.oneoff"}}'
    row = "\t".join(["c1", "C:/ws/ibkr_trader", "app", "running", "Up 2h", "True"])
    assert len(columns) == len(row.split("\t")) and collectors.parse_ps(row)[0].one_off


def test_find_takes_the_service_over_a_newer_running_one_off():
    """2026-10-13, desktop-ml5f3pj: `status` said ibkr_trader's `app` was "Up 3 minutes",
    the age of a `compose run app` refetch, while `app-1` had been up 16 hours. `docker ps`
    lists newest first, so the run came first and `find` took it."""
    service = box(status="Up 16 hours")
    assert collectors.find([one_off(), service], Path("C:/ws/ibkr_trader"), "app") == service


def test_find_takes_a_stopped_service_over_a_running_one_off_and_never_the_run_alone():
    stopped = box(state="exited", status="Exited (0) 2 hours ago")
    assert collectors.find([one_off(), stopped], Path("C:/ws/ibkr_trader"), "app") == stopped
    assert collectors.find([one_off()], Path("C:/ws/ibkr_trader"), "app") is None


def test_keep_running_judges_the_service_and_never_a_one_off_beside_it(tmp_path):
    """The image whose age decides a redeploy, and the container the health command runs
    in, are the service's: a refetch run is neither the collector's code nor its jobs."""
    run = one_off(str(tmp_path / "ibkr_trader"))
    docker = FakeDocker([run, ours(tmp_path, status="Up 16 hours")], built=1000.0)
    record = collectors.keep_running(
        target(tmp_path), docker.containers, docker, collectors.Report(), {}, FakeGit(("a", 500.0))
    )
    named = {call[1] for call in docker.calls if call[0] in ("built", "started", "health")}
    assert named == {"c1"} and record is not None and record["container"] == "c1"


def test_keep_running_starts_a_service_whose_only_running_container_is_a_one_off(tmp_path):
    run = one_off(str(tmp_path / "ibkr_trader"))
    docker = FakeDocker([run, ours(tmp_path, state="exited", status="Exited (0)")])
    collectors.keep_running(target(tmp_path), docker.containers, docker, collectors.Report())
    assert docker.calls == [("up", "ibkr_trader", "app")]


def test_the_tray_does_not_read_a_one_off_run_as_the_collector_up(tmp_path):
    run = one_off(str(tmp_path / "ibkr_trader"))
    stopped = ours(tmp_path, state="exited", status="Exited (0) 2 hours ago")
    assert collectors.row(target(tmp_path), [run, stopped], {}) == (
        collectors.FAIL,
        "not running (Exited (0) 2 hours ago)",
    )
    assert collectors.row(target(tmp_path, mode=STOP), [run], {})[0] == collectors.OK


def test_keep_stopped_stops_the_service_and_leaves_a_one_off_run_to_whoever_ran_it(tmp_path):
    """A `stop` machine stops the collector; a `compose run` is a person's command, which
    a pass every 15 minutes must not kill mid-refetch in its place."""
    run = one_off(str(tmp_path / "ibkr_trader"))
    docker = FakeDocker([run, ours(tmp_path)])
    collectors.keep_stopped(
        target(tmp_path, mode=STOP), docker.containers, docker, collectors.Report()
    )
    assert docker.calls == [("stop", "c1")]
    docker = FakeDocker([run])
    collectors.keep_stopped(
        target(tmp_path, mode=STOP), docker.containers, docker, collectors.Report()
    )
    assert docker.calls == []


def test_a_container_is_matched_on_its_directory_caselessly_and_across_slashes():
    found = collectors.find(
        [box(workdir="c:\\WS\\ibkr_trader\\")], Path("C:/ws/ibkr_trader"), "app"
    )
    assert found is not None


def test_a_box_of_the_same_project_is_not_the_collector():
    """A box runs its own stack under the same service names; only the checkout's counts."""
    other = box(workdir="C:/ws/.worktrees/ibkr_trader--topic")
    assert collectors.find([other], Path("C:/ws/ibkr_trader"), "app") is None


def test_a_running_container_is_preferred_over_a_stopped_one():
    stale = box(cid="old", state="exited")
    live = box(cid="new")
    assert collectors.find([stale, live], Path("C:/ws/ibkr_trader"), "app").id == "new"


def test_every_spawn_is_captured_and_reports_a_missing_docker_as_a_code(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        raise FileNotFoundError("docker")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    code, out = collectors.Docker().run(["docker", "ps"], 5)
    assert (code, out) == (127, "docker is not on PATH")
    assert seen["capture_output"] is True and seen["creationflags"] == collectors.NO_WINDOW


def test_a_hung_engine_is_a_timeout_not_a_hang(monkeypatch):
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.Docker(ps_timeout=3).ps() is None


def test_up_names_the_service_from_the_checkout(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, cwd=kwargs["cwd"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.Docker().up(tmp_path, "app") == (True, "")
    assert seen == {"argv": ["docker", "compose", "up", "-d", "app"], "cwd": tmp_path}


def test_stop_is_docker_stop_never_down(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    collectors.Docker().stop(box(cid="abc"))
    assert seen["argv"] == ["docker", "stop", "abc"]


# --- the pass ----------------------------------------------------------------------


def test_nothing_assigned_asks_docker_nothing():
    docker, report = FakeDocker([]), collectors.Report()
    collectors.maintain([], docker, report, {})
    assert docker.calls == [] and report.failures == 0


def test_run_starts_a_collector_that_is_down_and_skips_its_health_this_pass(tmp_path):
    docker, report, health = FakeDocker([ours(tmp_path, state="exited")]), collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert not any(call[0] == "health" for call in docker.calls)
    assert report.failures == 0 and set(health["ibkr_trader"]) == {collectors.STARTED_AT}


def test_run_leaves_a_running_collector_alone_and_records_its_health(tmp_path):
    docker, report, health = FakeDocker([ours(tmp_path)]), collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert not any(call[0] in {"up", "stop"} for call in docker.calls)
    assert health["ibkr_trader"] == {"ok": True, "summary": "healthy", "container": "c1"}


def test_a_failing_health_check_is_recorded_but_is_not_a_job_failure(tmp_path):
    docker = FakeDocker([ours(tmp_path)], health=(1, "reddit: stale since 04:00\nmore"))
    report, health = collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert report.failures == 0
    assert health["ibkr_trader"]["ok"] is False
    assert "reddit: stale" in health["ibkr_trader"]["summary"]


def test_a_failing_collector_that_predates_its_compose_config_is_recreated_not_judged(tmp_path):
    """5fd36e0f: sports_betting's `collector` was created before its `.env` reached the PC,
    and ran with every API key empty while `compose config` interpolated them all."""
    docker = FakeDocker([ours(tmp_path)], health=(1, "balldontlie stale\n  API key not set"))
    docker.up_said = (
        " Container ibkr_trader-app-1  Recreate\n Container ibkr_trader-app-1  Recreated"
    )
    report, health = collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert report.failures == 0
    assert set(health["ibkr_trader"]) == {collectors.STARTED_AT}, "seconds old: not judged"
    assert any("recreated `app`" in line for line in report.lines)


def test_a_failing_collector_whose_container_is_current_keeps_its_verdict(tmp_path):
    docker = FakeDocker([ours(tmp_path)], health=(1, "reddit: stale since 04:00"))
    docker.up_said = " Container ibkr_trader-app-1  Running"
    report, health = collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert health["ibkr_trader"]["ok"] is False


def test_a_failing_collector_compose_cannot_bring_up_keeps_its_verdict(tmp_path):
    docker = FakeDocker([ours(tmp_path)], health=(1, "reddit: stale"), up_ok=False)
    report, health = collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health)
    assert health["ibkr_trader"]["ok"] is False and report.failures == 0


def test_reconciled_is_true_only_for_a_container_compose_recreated(tmp_path):
    docker = FakeDocker([ours(tmp_path)])
    docker.up_said = " Container ibkr_trader-app-1  Recreated"
    report = collectors.Report()
    assert collectors.reconciled(target(tmp_path), docker, report)
    docker.up_said = " Container ibkr_trader-app-1  Running"
    assert not collectors.reconciled(target(tmp_path), docker, collectors.Report())
    assert not collectors.reconciled(
        target(tmp_path), FakeDocker([ours(tmp_path)], up_ok=False), collectors.Report()
    )


def test_judged_keeps_a_passing_verdict(tmp_path):
    box = ours(tmp_path)
    docker = FakeDocker([box], health=(0, "ok"))
    record = collectors.judged(target(tmp_path), box, docker, collectors.Report(), {}, 1e7)
    assert record["ok"] is True
    assert not [call for call in docker.calls if call[0] == "up"], "a passing one is left alone"


# --- redeploying onto merged code ---------------------------------------------------------


def test_a_collector_older_than_its_merged_checkout_is_redeployed_and_not_judged(tmp_path):
    """51cca249: ibkr_trader's health fix merged, and its `app` kept running a day-old
    image with the old code baked in, so the group came back after every fix."""
    docker = FakeDocker([ours(tmp_path)], health=(1, "never-run"), built=1000.0)
    git, report, health = FakeGit(), collectors.Report(), {}
    collectors.maintain([target(tmp_path)], docker, report, health, git)
    assert ("deploy", "ibkr_trader", "app") in docker.calls
    assert not any(call[0] == "health" for call in docker.calls), "the container is seconds old"
    assert health["ibkr_trader"][collectors.CODE_AT] == 2000.0
    assert set(health["ibkr_trader"]) == {
        collectors.CODE_AT,
        collectors.BUILT_FROM,
        collectors.STARTED_AT,
    }
    assert report.failures == 0 and any("redeployed `app` onto c8c7b02" in l for l in report.lines)
    containers = [ours(tmp_path, cid="c2")]
    assert collectors.row(target(tmp_path), containers, health)[0] == collectors.OK


def at(monkeypatch, when):
    monkeypatch.setattr(collectors, "_clock", lambda: when)


def test_the_clock_is_now():
    assert abs(collectors._clock() - dt.datetime.now().timestamp()) < 60


def test_a_container_this_job_redeployed_is_not_judged_until_it_has_settled(tmp_path, monkeypatch):
    """221f3b05: the pass after the redeploy that carried ibkr_trader #79 judged
    `reddit`'s 45 failures from before #79 -- its half-hourly job had yet to fire."""
    docker = FakeDocker([ours(tmp_path)], health=(1, "unhealthy: reddit"), built=1000.0)
    health = {"ibkr_trader": {collectors.CODE_AT: 2000.0, collectors.STARTED_AT: 10_000.0}}
    report = collectors.Report()
    at(monkeypatch, 10_000.0 + 15 * 60)  # the pass after the redeploy
    record = collectors.keep_running(
        target(tmp_path), [ours(tmp_path)], docker, report, health["ibkr_trader"], FakeGit()
    )
    assert not any(call[0] == "health" for call in docker.calls)
    assert record == {collectors.CODE_AT: 2000.0, collectors.STARTED_AT: 10_000.0}
    assert any("health check deferred" in line and "15 min ago" in line for line in report.lines)
    assert collectors.row(target(tmp_path), [ours(tmp_path)], {"ibkr_trader": record})[0] == (
        collectors.OK
    )


def test_a_settled_container_is_judged_and_the_start_is_forgotten(tmp_path, monkeypatch):
    docker = FakeDocker([ours(tmp_path)], health=(1, "unhealthy: reddit"), built=1000.0)
    last = {collectors.CODE_AT: 2000.0, collectors.STARTED_AT: 10_000.0}
    at(monkeypatch, 10_000.0 + config.DEFAULT_SETTLE * 60)
    record = collectors.keep_running(
        target(tmp_path), [ours(tmp_path)], docker, collectors.Report(), last, FakeGit()
    )
    assert record is not None and record["ok"] is False
    assert collectors.STARTED_AT not in record


def test_a_settle_of_zero_judges_the_pass_after_the_start(tmp_path, monkeypatch):
    t = collectors.Target(
        config.Collector("ibkr_trader", "app", ("h",), settle=0), RUN, target(tmp_path).checkout
    )
    last = {collectors.CODE_AT: 2000.0, collectors.STARTED_AT: 10_000.0}
    docker = FakeDocker([ours(tmp_path)], built=1000.0)
    at(monkeypatch, 10_001.0)
    record = collectors.keep_running(
        t, [ours(tmp_path)], docker, collectors.Report(), last, FakeGit()
    )
    assert record is not None and record["ok"] is True


def test_a_container_the_engine_restarted_is_not_judged_until_it_has_settled(tmp_path, monkeypatch):
    """3517acbe: Docker Desktop came back from a three-hour wedge and started ibkr_trader's
    `app` itself; the pass three minutes later judged `social` stale by the runs the wedge
    had cost, before its catch-up run could finish. This job had started nothing."""
    docker = FakeDocker(
        [ours(tmp_path)], health=(1, "unhealthy: social"), built=1000.0, started=10_000.0
    )
    report = collectors.Report()
    at(monkeypatch, 10_000.0 + 3 * 60)
    record = collectors.keep_running(
        target(tmp_path), [ours(tmp_path)], docker, report, {collectors.CODE_AT: 2000.0}, FakeGit()
    )
    assert not any(call[0] == "health" for call in docker.calls)
    assert record == {collectors.CODE_AT: 2000.0, collectors.STARTED_AT: 10_000.0}
    assert any("health check deferred" in line and "3 min ago" in line for line in report.lines)


def test_a_container_the_engine_started_long_ago_is_judged(tmp_path, monkeypatch):
    docker = FakeDocker(
        [ours(tmp_path)], health=(1, "unhealthy: social"), built=1000.0, started=10_000.0
    )
    at(monkeypatch, 10_000.0 + config.DEFAULT_SETTLE * 60)
    last = {collectors.CODE_AT: 2000.0}
    record = collectors.keep_running(
        target(tmp_path), [ours(tmp_path)], docker, collectors.Report(), last, FakeGit()
    )
    assert record is not None and record["ok"] is False and record["unhealthy"] == ["social"]
    assert collectors.STARTED_AT not in record


@pytest.mark.parametrize(
    ("recorded", "engine", "expected"),
    [
        (None, None, None),
        (10_000.0, None, 10_000.0),
        (None, 9_000.0, 9_000.0),
        (10_000.0, 12_000.0, 12_000.0),
        (12_000.0, 10_000.0, 12_000.0),
        ("garbage", 9_000.0, 9_000.0),
    ],
)
def test_the_last_start_is_the_later_of_ours_and_the_engines(recorded, engine, expected):
    assert collectors.last_start(recorded, engine) == expected


def test_started_reads_the_engines_start_time(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "2026-10-09T22:24:01.123456789Z\n", "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    when = collectors.Docker().started(box(cid="abc"))
    assert seen["argv"] == ["docker", "inspect", "--format", "{{.State.StartedAt}}", "abc"]
    assert when == dt.datetime(2026, 10, 9, 22, 24, 1, 123456, tzinfo=dt.UTC).timestamp()


def test_started_is_none_when_the_engine_cannot_say(monkeypatch):
    monkeypatch.setattr(
        collectors.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "Error: No such object"),
    )
    assert collectors.Docker().started(box()) is None


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [(0, True), (59 * 60, True), (60 * 60, False), (-5, False)],
)
def test_settling_is_the_window_after_the_start(elapsed, expected):
    assert collectors.settling(10_000.0, 10_000.0 + elapsed, 60) is expected


def test_a_rebuild_that_changed_nothing_is_not_redeployed_again(tmp_path):
    """A docs-only merge leaves every layer cached and the image's own date unmoved; the
    commit this job deployed onto is what says the container is current."""
    docker, git = FakeDocker([ours(tmp_path)], built=1000.0), FakeGit()
    health = {"ibkr_trader": {collectors.CODE_AT: 2000.0}}
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), health, git)
    assert not any(call[0] == "deploy" for call in docker.calls)
    assert health["ibkr_trader"][collectors.CODE_AT] == 2000.0, "carried to the next verdict"
    assert health["ibkr_trader"]["ok"] is True


def test_a_checkout_that_is_not_merged_code_is_not_deployed_and_says_why(tmp_path):
    docker = FakeDocker([ours(tmp_path)], built=1000.0, health=(1, "reddit failing"))
    git, report, health = (
        FakeGit(held="HEAD is not on origin's default branch"),
        collectors.Report(),
        {},
    )
    collectors.maintain([target(tmp_path)], docker, report, health, git)
    assert not any(call[0] == "deploy" for call in docker.calls)
    assert health["ibkr_trader"][collectors.HELD] == "HEAD is not on origin's default branch"
    assert health["ibkr_trader"]["ok"] is False, "the verdict is still taken"
    assert report.failures == 0 and any("not redeployed" in line for line in report.lines)


def test_a_redeploy_that_fails_fails_the_job_and_the_old_container_is_still_judged(tmp_path):
    docker, report, health = (
        FakeDocker([ours(tmp_path)], built=1000.0, up_ok=False),
        collectors.Report(),
        {},
    )
    collectors.maintain([target(tmp_path)], docker, report, health, FakeGit())
    assert report.failures == 1 and any("pip install" in line for line in report.lines)
    assert health["ibkr_trader"][collectors.CODE_AT] == 1000.0
    assert any(call[0] == "health" for call in docker.calls)


def test_a_failed_redeploy_is_named_by_its_error_not_the_builds_first_line(tmp_path):
    """20eb178d: every failed build filed as `#1 [internal] load local bake definitions`."""
    docker, report = FakeDocker([ours(tmp_path)], built=1000.0), collectors.Report()
    said = (
        "#1 [internal] load local bake definitions\n#18 DONE 78.4s\n"
        'external volume "ibkr_trader_pgdata18" not found'
    )
    docker.deploy = lambda *_args: (False, said)
    collectors.redeploy(target(tmp_path), ours(tmp_path), docker, FakeGit(), report, {})
    assert report.failures == 1
    assert report.cause.endswith('-- external volume "ibkr_trader_pgdata18" not found')


def test_a_redeploy_waits_for_an_external_volume_and_fails_once_nobody_makes_it(
    tmp_path, monkeypatch
):
    """20eb178d: ibkr_trader's PostgreSQL 18 merge was built for four minutes and refused
    while the task that moves the database into the new volume had yet to run."""
    docker = FakeDocker([ours(tmp_path)], built=1000.0)
    docker.absent_answer = ["ibkr_trader_pgdata18"]
    health: dict = {}

    def run_at(clock):
        monkeypatch.setattr(collectors, "_clock", lambda: clock)
        report = collectors.Report()
        collectors.maintain([target(tmp_path)], docker, report, health, FakeGit())
        return report

    first = run_at(5000.0)
    assert first.failures == 0 and any("ibkr_trader_pgdata18" in line for line in first.lines)
    record = health["ibkr_trader"]
    assert record[collectors.VOLUME_SINCE] == 5000.0
    assert "ibkr_trader_pgdata18" in record[collectors.HELD]
    assert record[collectors.CODE_AT] == 1000.0, "still owed"

    assert run_at(5000.0 + collectors.VOLUME_GRACE - 1).failures == 0
    late = run_at(5000.0 + collectors.VOLUME_GRACE)
    assert late.failures == 1 and "ibkr_trader_pgdata18" in late.cause
    assert not any(call[0] == "deploy" for call in docker.calls), "never built for a refusal"

    docker.absent_answer = []
    assert run_at(5000.0 + collectors.VOLUME_GRACE + 1).failures == 0
    assert any(call[0] == "deploy" for call in docker.calls)
    assert collectors.VOLUME_SINCE not in health["ibkr_trader"]


CONFIG = json.dumps(
    {
        "services": {"app": {}},
        "volumes": {
            "applogs": {"name": "ibkr_trader_applogs"},
            "pgdata18": {"name": "ibkr_trader_pgdata18", "external": True},
        },
    }
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (CONFIG, ["ibkr_trader_pgdata18"]),
        (f"{CONFIG}\ntime=now level=warning msg=unset", ["ibkr_trader_pgdata18"]),
        ('{"services": {}}', []),
        ('{"volumes": null}', []),
        ("no such service: app", []),
        ("{broken}", []),
    ],
)
def test_external_volumes_are_read_from_composes_own_config(text, expected):
    assert collectors.external_volumes(text) == expected


@pytest.mark.parametrize(
    ("config_said", "volumes_said", "expected"),
    [
        ((0, CONFIG), (0, "ibkr_trader_pgdata\nibkr_trader_applogs"), ["ibkr_trader_pgdata18"]),
        ((0, CONFIG), (0, "ibkr_trader_pgdata18"), []),
        ((1, CONFIG), (0, ""), []),
        ((0, CONFIG), (1, "engine down"), []),
    ],
)
def test_absent_volumes_names_only_what_docker_says_is_missing(
    monkeypatch, tmp_path, config_said, volumes_said, expected
):
    docker = collectors.Docker()
    monkeypatch.setattr(
        docker,
        "run",
        lambda argv, _timeout, _cwd=None: config_said if argv[1] == "compose" else volumes_said,
    )
    assert docker.absent_volumes(tmp_path, "app") == expected


def test_a_container_newer_than_its_checkout_asks_nothing_more(tmp_path):
    docker, git = FakeDocker([ours(tmp_path)], built=3000.0), FakeGit()
    health = {}
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), health, git)
    assert git.calls == ["head"] and health["ibkr_trader"][collectors.CODE_AT] == 3000.0


def test_an_image_the_engine_cannot_date_is_left_alone_and_asks_git_nothing(tmp_path):
    docker, git = FakeDocker([ours(tmp_path)]), FakeGit()
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {}, git)
    assert git.calls == [] and not any(call[0] == "deploy" for call in docker.calls)


def test_a_collector_without_a_health_command_still_records_its_code(tmp_path):
    docker = FakeDocker([ours(tmp_path)], built=1000.0)
    record = collectors.keep_running(
        target(tmp_path, health=()), [ours(tmp_path)], docker, collectors.Report(), {}, FakeGit()
    )
    assert record is not None
    assert record[collectors.CODE_AT] == 2000.0, "or the next pass rebuilds it again"


@pytest.mark.parametrize(
    ("built", "last", "expected"),
    [
        (1000.0, {}, 1000.0),
        (1000.0, {collectors.CODE_AT: 2000.0}, 2000.0),
        (3000.0, {collectors.CODE_AT: 2000.0}, 3000.0),
        (None, {collectors.CODE_AT: 2000.0}, 2000.0),
        (None, {collectors.CODE_AT: "junk"}, None),
    ],
)
def test_code_at_is_the_later_of_the_build_and_the_last_redeploy(built, last, expected):
    assert collectors.code_at(box(), FakeDocker(built=built), last) == expected


def test_redeploy_records_the_commit_it_deployed_onto(tmp_path):
    docker, report = FakeDocker(built=1000.0), collectors.Report()
    got = collectors.redeploy(target(tmp_path), ours(tmp_path), docker, FakeGit(), report, {})
    assert got == deployed(2000.0, ibkr_trader="c8c7b02")


def deployed(at, **commits):
    """`redeploy`'s record of a build at `at` from each checkout's commit."""
    built = {name.replace("data_lake", "data-lake"): sha for name, sha in commits.items()}
    return {collectors.CODE_AT: at, collectors.BUILT_FROM: built, "deployed": True}


ADOPTION = [
    ".claude/rules/local-e2e.md",
    ".github/workflows/pr-gate.yml",
    ".pre-commit-config.yaml",
    "DEVKIT_FILES.json",
    "DEVKIT_VERSION",
]


@pytest.mark.parametrize(
    ("changed", "builds"),
    [
        (ADOPTION, False),
        ([*ADOPTION, "scripts/hooks/runtime_errors.py"], True),
        (["src/app.py"], True),
        (["docs/.github/x.py"], True),
        (None, True),
    ],
)
def test_a_merge_no_image_runs_is_not_worth_a_build(tmp_path, changed, builds):
    """5f801ff5: a devkit adoption that touched only ADOPTION rebuilt ibkr_trader's image
    for 21 minutes, past the next fire. A file an app may import is built, and so is a
    diff git cannot give."""
    docker, git, report = FakeDocker(built=1000.0), FakeGit(), collectors.Report()
    asked = []
    git.changed = lambda root, old, new: asked.append((old, new)) or changed
    last = {collectors.CODE_AT: 1500.0, collectors.BUILT_FROM: {"ibkr_trader": "aaa"}}
    got = collectors.redeploy(target(tmp_path), ours(tmp_path), docker, git, report, last)
    assert asked == [("aaa", "c8c7b02")]
    assert any(call[0] == "deploy" for call in docker.calls) is builds
    if not builds:
        kept = {"ibkr_trader": "aaa"}
        assert got == {collectors.CODE_AT: 2000.0, collectors.BUILT_FROM: kept}


def test_a_pin_moved_in_the_gate_is_built_though_the_gate_itself_is_not_run(tmp_path):
    """data-lake's pin is a line of ibkr_trader's workflow, which no image runs."""
    paths = {"ibkr_trader": [".github/workflows/pr-gate.yml"], "data-lake": ["lake/models.py"]}
    git = FakeGit()
    git.changed = lambda root, _old, _new: paths[root.name]
    sources = [
        collectors.Source(tmp_path / "ibkr_trader", "new", 2.0),
        collectors.Source(tmp_path / "data-lake", "new", 1.0, "new", "v2"),
    ]
    built = {"ibkr_trader": "old", "data-lake": "old"}
    assert not collectors.nothing_to_run(sources, built, git)
    assert collectors.nothing_to_run(sources[:1], built, git)
    assert not collectors.nothing_to_run(sources[:1], {}, git), "no commit to compare with"


def test_git_names_the_paths_between_two_commits(tmp_path):
    asked = []

    class Told(collectors.Git):
        def run(self, checkout, *args):
            asked.append(args)
            return (0, "a.py\nb c.md\n") if "good" in args else (128, "fatal: bad object")

    assert Told().changed(tmp_path, "good", "new") == ["a.py", "b c.md"]
    assert Told().changed(tmp_path, "gone", "new") is None
    assert asked[0] == ("diff", "--name-only", "--no-renames", "good", "new", "--")


def test_redeploy_with_a_checkout_git_cannot_read_records_only_the_build(tmp_path):
    docker, report = FakeDocker(built=1000.0), collectors.Report()
    got = collectors.redeploy(
        target(tmp_path), ours(tmp_path), docker, FakeGit(head=None), report, {}
    )
    assert got == {collectors.CODE_AT: 1000.0} and report.lines == []


class SiblingGit(FakeGit):
    """`FakeGit` answering per checkout, by its directory's name."""

    def __init__(
        self,
        heads: dict,
        held: dict | None = None,
        pins: dict | None = None,
        commits: dict | None = None,
    ):
        super().__init__()
        self.heads, self.helds = heads, held or {}
        # `pins`: sibling -> the ref the consumer's gate names; `commits`: that ref ->
        # `(short sha, time)` in the sibling, absent when the sibling lacks it.
        self.pins, self.commits = pins or {}, commits or {}
        self.exported: list[tuple[str, str]] = []

    def head(self, checkout, rev="HEAD"):
        self.calls.append(f"head {Path(checkout).name}" + ("" if rev == "HEAD" else f" {rev}"))
        return self.heads.get(Path(checkout).name) if rev == "HEAD" else self.commits.get(rev)

    def held(self, checkout, rev="HEAD"):
        self.calls.append(f"held {Path(checkout).name}" + ("" if rev == "HEAD" else f" {rev}"))
        return self.helds.get(Path(checkout).name, "")

    def pin(self, checkout, sibling):
        return self.pins.get(sibling, "")

    def resolve(self, checkout, ref):
        return ref if ref in self.commits else ""

    def export(self, checkout, rev, dest):
        self.exported.append((Path(checkout).name, rev))
        dest.mkdir(parents=True)
        (dest / "REV").write_text(rev, encoding="utf-8")
        return ""


def built_from(tmp_path, *siblings):
    checkout = target(tmp_path).checkout
    collector = config.Collector("ibkr_trader", "app", ("h",), builds_from=siblings)
    return collectors.Target(collector, RUN, checkout)


def test_a_merge_in_a_checkout_the_image_copies_redeploys_it(tmp_path):
    """110defb0: ibkr_trader's image `COPY`s data-lake, whose fix would otherwise have
    reached the container only with ibkr_trader's next unrelated merge."""
    git = SiblingGit({"ibkr_trader": ("aaa", 1500.0), "data-lake": ("bbb", 2500.0)})
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        built_from(tmp_path, "data-lake"), ours(tmp_path), docker, git, report, {}
    )
    assert got == deployed(2500.0, ibkr_trader="aaa", data_lake="bbb")
    assert any("onto data-lake@bbb" in line for line in report.lines)
    unlisted = collectors.redeploy(target(tmp_path), ours(tmp_path), docker, git, report, {})
    assert unlisted == {collectors.CODE_AT: 2000.0}, "not built from it, not redeployed for it"


def test_a_checkout_built_from_that_is_not_merged_code_holds_the_redeploy(tmp_path):
    git = SiblingGit(
        {"ibkr_trader": ("aaa", 1500.0), "data-lake": ("bbb", 2500.0)},
        held={"data-lake": "the checkout has uncommitted edits"},
    )
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        built_from(tmp_path, "data-lake"), ours(tmp_path), docker, git, report, {}
    )
    assert got == {
        collectors.CODE_AT: 2000.0,
        collectors.HELD: "data-lake: the checkout has uncommitted edits",
    }
    assert not any(call[0] == "deploy" for call in docker.calls)


def test_a_checkout_built_from_that_git_cannot_read_is_left_out(tmp_path):
    git = SiblingGit({"ibkr_trader": ("aaa", 2500.0)})
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(built_from(tmp_path, "gone"), ours(tmp_path), docker, git, report, {})
    assert got == deployed(2500.0, ibkr_trader="aaa")
    assert "held gone" not in git.calls


def test_source_heads_is_the_checkout_then_each_it_builds_from_that_git_can_read(tmp_path):
    git = SiblingGit({"ibkr_trader": ("aaa", 1.0), "data-lake": ("bbb", 2.0)})
    t = built_from(tmp_path, "data-lake", "gone")
    assert collectors.source_heads(t, git) == [
        collectors.Source(t.checkout, "aaa", 1.0),
        collectors.Source(t.checkout.parent / "data-lake", "bbb", 2.0),
    ]
    assert collectors.source_heads(target(tmp_path), git) == [
        collectors.Source(t.checkout, "aaa", 1.0)
    ]


# A full sha, as ibkr_trader's gate writes its pin; zero-padded so it reads as no secret.
PIN = "c0aa963" + "0" * 33


def compose(t):
    (t.checkout / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    return t


def test_a_pinned_sibling_is_read_at_the_pin_not_at_its_head(tmp_path):
    """8e3c4a67: data-lake's HEAD ran ahead of the commit ibkr_trader's gate pins."""
    git = SiblingGit(
        {"ibkr_trader": ("aaa", 1.0), "data-lake": ("new", 9.0)},
        pins={"data-lake": PIN},
        commits={PIN: ("c0aa963", 2.0)},
    )
    t = built_from(tmp_path, "data-lake")
    assert collectors.source_heads(t, git) == [
        collectors.Source(t.checkout, "aaa", 1.0),
        collectors.Source(t.checkout.parent / "data-lake", "c0aa963", 2.0, PIN, PIN),
    ]


def test_a_sibling_moving_past_the_pin_does_not_redeploy(tmp_path):
    """The second 8e3c4a67 incident: data-lake #66 merged, ibkr_trader's migration had
    not, and the 01:00Z pass rebuilt the image onto #66. Its pin had not moved."""
    git = SiblingGit(
        {"ibkr_trader": ("aaa", 1500.0), "data-lake": ("c0aa963", 2500.0)},
        pins={"data-lake": PIN},
        commits={PIN: ("730f759", 1800.0)},
    )
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        compose(built_from(tmp_path, "data-lake")), ours(tmp_path), docker, git, report, {}
    )
    assert got == {collectors.CODE_AT: 2000.0}
    assert not any(call[0] == "deploy" for call in docker.calls)


def test_a_redeploy_with_a_pinned_sibling_builds_a_context_staged_at_the_pin(tmp_path):
    git = SiblingGit(
        {"ibkr_trader": ("bbb", 2500.0), "data-lake": ("new", 9000.0)},
        pins={"data-lake": PIN},
        commits={PIN: ("c0aa963", 1800.0)},
    )
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        compose(built_from(tmp_path, "data-lake")), ours(tmp_path), docker, git, report, {}
    )
    assert got == deployed(2500.0, ibkr_trader="bbb", data_lake="c0aa963")
    assert git.exported == [("ibkr_trader", "HEAD"), ("data-lake", PIN)]
    assert "held data-lake " + PIN in git.calls, "the pin, not the checkout, must be merged"
    names = [name for name, _text in docker.deployed_files]
    assert names == ["docker-compose.yml", collectors.collector_build.OVERRIDE_NAME]
    context = json.loads(docker.deployed_files[1][1])["services"]["app"]["build"]["context"]
    assert Path(context).name.startswith("ibkr_trader-build-")
    assert not Path(context).exists(), "the staged context is removed once built"


def test_deploy_sources_builds_from_the_checkouts_when_nothing_is_pinned(tmp_path):
    t = built_from(tmp_path, "data-lake")
    sources = [collectors.Source(t.checkout, "aaa", 1.0)]
    docker, git = FakeDocker(), SiblingGit({})
    assert collectors.deploy_sources(t, sources, docker, git) == (True, "")
    assert docker.calls == [("deploy", "ibkr_trader", "app")]
    assert docker.deployed_files == [] and git.exported == [], "no staging without a pin"


def test_a_pin_the_sibling_does_not_have_holds_the_redeploy(tmp_path):
    git = SiblingGit({"ibkr_trader": ("bbb", 2500.0)}, pins={"data-lake": PIN})
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        compose(built_from(tmp_path, "data-lake")), ours(tmp_path), docker, git, report, {}
    )
    assert got[collectors.HELD] == (
        f"data-lake: ibkr_trader pins {PIN[:12]}, which this checkout does not have"
    )
    assert not any(call[0] == "deploy" for call in docker.calls)


def test_a_staging_that_fails_is_a_failed_redeploy(tmp_path):
    git = SiblingGit(
        {"ibkr_trader": ("bbb", 2500.0)},
        pins={"data-lake": PIN},
        commits={PIN: ("c0aa963", 1800.0)},
    )
    docker, report = FakeDocker(built=2000.0), collectors.Report()
    got = collectors.redeploy(
        built_from(tmp_path, "data-lake"), ours(tmp_path), docker, git, report, {}
    )
    assert got == {collectors.CODE_AT: 2000.0}
    assert report.failures == 1 and "has no compose file to build from" in report.cause
    assert not any(call[0] == "deploy" for call in docker.calls)


def test_held_in_names_only_a_checkout_built_from(tmp_path):
    t = built_from(tmp_path, "data-lake")
    assert collectors._held_in(t, t.checkout, "why") == "why"
    assert collectors._held_in(t, t.checkout.parent / "data-lake", "why") == "data-lake: why"


# What data-lake had merged past the pin when 78b0f147 recurred, in git's order.
PAST_THE_PIN = [
    ".claude/rules/local-e2e.md",
    "pyproject.toml",
    "src/data_lake/ingestion/market/index_membership.py",
    "tests/test_index_membership.py",
]


def pinned_git(changed):
    git = SiblingGit(
        {"ibkr_trader": ("aaa", 1500.0)},
        pins={"data-lake": PIN},
        commits={PIN: ("c0aa963", 1800.0)},
    )
    asked = []
    git.changed = lambda root, old, new: asked.append((root.name, old, new)) or changed
    return git, asked


def test_a_failing_verdict_names_the_merged_sibling_code_the_pin_lacks(tmp_path):
    """78b0f147: data-lake's fix was merged, the pin had not moved, and the finding said
    only that the job still failed."""
    git, asked = pinned_git(PAST_THE_PIN)
    app = ours(tmp_path)
    docker = FakeDocker([app], health=(1, "bad\nunhealthy: index_membership"), built=2000.0)
    report = collectors.Report()
    record = collectors.keep_running(
        built_from(tmp_path, "data-lake"), [app], docker, report, {}, git
    )
    gap = (
        "built from data-lake at its PR gate's pin c0aa963, without merged "
        "src/data_lake/ingestion/market/index_membership.py and 2 more"
    )
    assert record is not None and record["summary"] == f"{gap}; exit 1: bad"
    assert record["unhealthy"] == ["index_membership"], "its group is the job's, as before"
    assert asked == [("data-lake", PIN, "refs/remotes/origin/HEAD")]
    assert any(gap in line for line in report.lines) and report.failures == 0


@pytest.mark.parametrize("changed", [None, [], [".github/workflows/pr-gate.yml"]])
def test_a_pin_that_lacks_nothing_an_image_runs_is_no_gap(tmp_path, changed):
    git, _asked = pinned_git(changed)
    assert collectors.pin_gap(built_from(tmp_path, "data-lake"), git) == ""


def test_a_sibling_with_no_pin_or_a_pin_it_lacks_is_no_gap(tmp_path):
    t = built_from(tmp_path, "data-lake")
    assert collectors.pin_gap(t, SiblingGit({})) == ""
    assert collectors.pin_gap(t, SiblingGit({}, pins={"data-lake": PIN})) == ""


def test_name_pin_gap_asks_git_nothing_of_a_verdict_that_is_not_failing(tmp_path):
    t = built_from(tmp_path, "data-lake")
    for record in ({"ok": True, "summary": "healthy"}, {collectors.STARTED_AT: 1.0}):
        git, asked = pinned_git(PAST_THE_PIN)
        report = collectors.Report()
        assert collectors.name_pin_gap(t, git, report, record) == record
        assert asked == [] and report.lines == []


def test_never_run_is_instructions_ci_and_receipts():
    assert collectors.never_run(".github/workflows/x.yml") and collectors.never_run("CLAUDE.md")
    assert not collectors.never_run("src/app.py")


def test_spawn_names_the_missing_program(monkeypatch):
    def fake_run(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.spawn(["git", "status"], 5) == (127, "git is not on PATH")


def test_dockers_created_is_read_as_collector_tasks_reads_a_restart():
    """One parse of Docker's timestamps: `collector_tasks.restarted_under` reads the same."""
    assert collectors.parse_created is collectors.collector_tasks.parse_created


def test_built_reads_the_containers_image_then_its_date(monkeypatch):
    asked = []

    def fake_run(argv, **kwargs):
        asked.append(argv)
        out = "sha256:abc\n" if argv[1] == "inspect" else "2026-10-03T00:16:05.5Z\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    when = collectors.Docker().built(box(cid="c9"))
    assert when == dt.datetime(2026, 10, 3, 0, 16, 5, 500000, tzinfo=dt.UTC).timestamp()
    assert asked[0][-1] == "c9" and asked[1][-1] == "sha256:abc"


def test_built_is_none_when_the_engine_cannot_say(monkeypatch):
    monkeypatch.setattr(
        collectors.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "No such object"),
    )
    assert collectors.Docker().built(box()) is None


def test_deploy_builds_then_recreates_the_named_service(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, cwd=kwargs["cwd"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.Docker().deploy(tmp_path, "app") == (True, "")
    assert seen == {"argv": ["docker", "compose", "up", "-d", "--build", "app"], "cwd": tmp_path}


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def merged(tmp_path):
    """A checkout at the tip of origin's default branch, as the static checkout sits."""
    repo = tmp_path / "ibkr_trader"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return repo


def test_git_deploys_merged_code_only(merged):
    git = collectors.Git()
    assert git.held(merged) == ""
    sha, when = git.head(merged)
    assert sha and when > 0
    (merged / "a.txt").write_text("edited\n", encoding="utf-8")
    assert git.held(merged) == "the checkout has uncommitted edits"
    _git(merged, "commit", "-q", "-am", "local only")
    assert git.held(merged) == "HEAD is not on origin's default branch"
    _git(merged, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    assert git.held(merged) == "origin's default branch is unknown here"


def test_git_says_nothing_of_a_directory_that_is_not_a_checkout(tmp_path):
    assert collectors.Git().head(tmp_path) is None


def test_deploy_names_the_compose_files_it_is_handed(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    base, extra = tmp_path / "docker-compose.yml", tmp_path / "staged.yaml"
    collectors.Docker().deploy(tmp_path, "app", [base, extra])
    named = ["-f", str(base), "-f", str(extra)]
    assert seen["argv"] == ["docker", "compose", *named, "up", "-d", "--build", "app"]


def test_git_reads_resolves_and_exports_a_pinned_commit(merged, tmp_path):
    git = collectors.Git()

    def sha():
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=merged, capture_output=True, text=True, check=True
        ).stdout.strip()

    pinned = sha()
    (merged / "a.txt").write_text("two\n", encoding="utf-8")
    _git(merged, "commit", "-q", "-am", "two, local only")
    local = sha()
    assert git.resolve(merged, pinned) == pinned
    assert git.resolve(merged, "main") == pinned, "a branch by its remote-tracking ref"
    assert git.resolve(merged, "0" * 40) == ""
    assert git.head(merged, pinned)[0] == pinned[:7]
    (merged / "a.txt").write_text("edited\n", encoding="utf-8")
    assert git.held(merged, pinned) == "", "a pin is built from its commit, not the files"
    assert git.held(merged) == "HEAD is not on origin's default branch"
    assert git.held(merged, local) == f"{local[:7]} is not on origin's default branch"
    dest = tmp_path / "staged" / "ibkr_trader"
    dest.parent.mkdir()
    assert git.export(merged, pinned, dest) == ""
    assert (dest / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert list(dest.parent.iterdir()) == [dest], "the archive is removed once unpacked"
    assert git.export(merged, "0" * 40, tmp_path / "staged" / "gone") != ""


def test_git_pin_is_the_ref_the_checkouts_pr_gate_checks_the_sibling_out_at(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "pr-gate.yml").write_text(
        "jobs:\n  t:\n    steps:\n"
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          repository: alexandrec90/data-lake\n"
        f"          ref: {PIN}\n",
        encoding="utf-8",
    )
    assert collectors.Git().pin(tmp_path, "data-lake") == PIN
    assert collectors.Git().pin(tmp_path, "other") == ""


def test_a_start_that_fails_is_a_failure_with_dockers_words(tmp_path):
    docker, report = FakeDocker([], up_ok=False), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1
    assert any("no space" in line for line in report.lines)


def test_a_missing_checkout_is_a_failure_and_nothing_is_started(tmp_path):
    missing = collectors.Target(config.Collector("gone", "app"), RUN, tmp_path / "gone")
    docker, report = FakeDocker([]), collectors.Report()
    collectors.maintain([missing], docker, report, {})
    assert report.failures == 1 and not any(call[0] == "up" for call in docker.calls)


def test_stop_stops_only_a_running_collector(tmp_path):
    docker, report = FakeDocker([ours(tmp_path)]), collectors.Report()
    collectors.maintain([target(tmp_path, mode=STOP)], docker, report, {})
    assert ("stop", "c1") in docker.calls

    idle = FakeDocker([ours(tmp_path, state="exited")])
    collectors.maintain([target(tmp_path, mode=STOP)], idle, collectors.Report(), {})
    assert not any(call[0] == "stop" for call in idle.calls)


def test_a_silent_engine_fails_a_run_machine_but_not_a_stop_machine(tmp_path):
    report = collectors.Report()
    collectors.maintain([target(tmp_path)], FakeDocker(None), report, {})
    assert report.failures == 1 and "Docker Desktop" in report.lines[0]

    report = collectors.Report()
    collectors.maintain([target(tmp_path, mode=STOP)], FakeDocker(None), report, {})
    assert report.failures == 0


def test_a_scheduled_collectors_needs_make_a_silent_engine_this_passs_to_fail(tmp_path):
    """08ec2a47: the only container collector here was `stop`, so the pass said "nothing
    here can be running" with 0 failures, while every social-scraper fire failed on the
    engine its `needs` run in."""
    scraper = scheduled(tmp_path)
    report = collectors.Report()
    collectors.maintain([target(tmp_path, mode=STOP), scraper], FakeDocker(None), report, {})
    assert report.failures == 1 and "Docker Desktop" in report.lines[0]

    report = collectors.Report()
    collectors.maintain([scraper], FakeDocker(None), report, {})
    assert report.failures == 1, "no container collector at all is no reason to look away"

    report, docker = collectors.Report(), FakeDocker(None)
    collectors.maintain([scheduled(tmp_path, needs=())], docker, report, {})
    assert report.failures == 0 and docker.calls == [], "nothing here needs the engine"


def scheduled(tmp_path, mode=RUN, needs=("db",)):
    collector = config.Collector("social-scraper", command=("uv",), minutes=30, needs=needs)
    return collectors.Target(collector, mode, target(tmp_path).checkout)


def test_needs_engine_counts_a_run_container_or_a_scheduled_runs_needs(tmp_path):
    assert collectors.needs_engine([target(tmp_path)])
    assert collectors.needs_engine([scheduled(tmp_path)])
    assert not collectors.needs_engine([target(tmp_path, mode=STOP)])
    assert not collectors.needs_engine([scheduled(tmp_path, mode=STOP)])
    assert not collectors.needs_engine([scheduled(tmp_path, needs=())])
    assert not collectors.needs_engine([])


def test_reach_engine_fails_a_silent_engine_only_where_it_is_needed(tmp_path):
    report = collectors.Report()
    assert collectors.reach_engine(FakeDocker([]), report, None, True) == []
    assert collectors.reach_engine(FakeDocker(None), report, None, False) is None
    assert report.failures == 0 and "nothing here can be running" in report.lines[-1]
    assert collectors.reach_engine(FakeDocker(None), report, None, True) is None
    assert report.failures == 1


def test_a_docker_another_job_is_keeping_stopped_is_left_stopped(tmp_path, instant):
    """0b86b5c0, desktop-b9fc8vp 2026-12-15: machine-apps stopped Docker at 05:15 for its
    upgrade, this pass restarted it at 05:17, and the worker found it running at 05:20."""
    docker, report = Wedged(tmp_path / "restarts.json"), collectors.Report()
    until = collectors._clock() + 3600
    collectors.docker_hold.hold(tmp_path, "machine-apps.py stopped it for its upgrade", until)
    assert collectors.reach_engine(docker, report, None, True) is None
    assert report.failures == 0 and "machine-apps.py" in report.lines[-1]
    assert not any(call[0] == "restart_desktop" for call in docker.calls)
    collectors.docker_hold.release(tmp_path)
    assert collectors.reach_engine(docker, report, None, True) == [], "revived once it ends"


def test_a_scheduled_collector_is_never_kept_up_as_a_container(tmp_path):
    """`act` hands `maintain` every target, for the engine; only containers are acted on."""
    docker, report = FakeDocker([]), collectors.Report()
    collectors.maintain([scheduled(tmp_path)], docker, report, {})
    assert docker.calls == [("ps",)] and report.failures == 0


def test_act_hands_maintain_the_scheduled_targets_too(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {})
    seen: list[list] = []
    monkeypatch.setattr(collectors, "maintain_scheduled", lambda *a, **k: None)
    monkeypatch.setattr(collectors, "maintain", lambda chosen, *a, **k: seen.append(chosen))
    chosen = [target(tmp_path), scheduled(tmp_path)]
    collectors.act(chosen, root, FakeDocker([]), collectors.Report(), run=lambda *a: None)
    assert seen == [chosen]


WSL_HUNG = (
    r"engine linux/wsl failed to start: getting WSL provisioner: listing WSL distros: "
    r"DockerDesktop/Wsl/CommandTimedOut: c:\windows\system32\wsl.exe -l -v --all: exit status 1"
)


def test_an_engine_docker_desktop_failed_to_start_is_revived_not_left_to_a_person(
    tmp_path, instant
):
    """08ec2a47: Docker Desktop said `stopped`, its reason a hung `wsl.exe`. Nobody had
    quit it, and "start it" would have waited for a person who was not coming."""
    docker, report = Wedged(tmp_path / "restarts.json"), collectors.Report()
    docker.desktop, docker.stopped = False, WSL_HUNG
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) in docker.calls and report.failures == 0
    assert report.lines[0] == f"Docker Desktop says its engine stopped: {WSL_HUNG}"


def test_a_failed_start_that_a_restart_cannot_mend_says_so(tmp_path, instant):
    docker = Wedged(tmp_path / "restarts.json", revives=False)
    docker.desktop, docker.stopped, report = False, WSL_HUNG, collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1
    assert report.lines[-1] == (
        "docker is not answering: Docker Desktop's engine failed to start, "
        "and a restart did not bring its engine back"
    )


@pytest.mark.parametrize("state", collectors.WSL_STUCK)
@pytest.mark.parametrize("desktop", [False, True], ids=["failed-to-start", "wedged"])
def test_a_stuck_wsl_service_restarts_nothing_and_names_the_remedy(
    tmp_path, instant, state, desktop
):
    """9e7dfa6f: `WSLService` sat in STOP_PENDING, so Docker's restart and the VM reset
    both waited on a `wsl.exe` that never answered, and every pass for an hour failed on
    "a restart did not bring its engine back" -- true, and no help to the person who had
    to kill the service."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts), collectors.Report()
    docker.desktop, docker.stopped, docker.service = desktop, WSL_HUNG, state
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) not in docker.calls and ("reset",) not in docker.calls
    assert report.failures == 1
    assert report.lines[-1] == collectors.wsl_stuck_cause(state)
    assert "elevated" in report.lines[-1] and state in report.lines[-1]
    assert collectors.last_restart(restarts) is None, "no restart was made to hold the next"


def test_a_running_wsl_service_leaves_the_revive_as_it_was(tmp_path, instant):
    docker, report = Wedged(tmp_path / "restarts.json"), collectors.Report()
    docker.service = ""
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) in docker.calls and report.failures == 0


def test_not_restarting_answers_none_only_when_a_restart_is_due(tmp_path, instant):
    restarts, report = tmp_path / "restarts.json", collectors.Report()
    docker = Wedged(restarts)
    assert collectors.not_restarting(docker, report, restarts, 10_000.0, "wedged") is None
    docker.service = "STOP_PENDING"
    assert collectors.not_restarting(docker, report, restarts, 10_000.0, "wedged") == (
        None,
        collectors.wsl_stuck_cause("STOP_PENDING"),
    )
    docker.service = "RUNNING"
    restarts.write_text(json.dumps({collectors.STARTED_AT: 9_000.0}), encoding="utf-8")
    instead = collectors.not_restarting(docker, report, restarts, 10_000.0, "wedged")
    assert instead == (None, "wedged, and a restart did not bring its engine back")
    assert ("reset",) in docker.calls, "a restart with no reset since is followed by one"


@pytest.mark.parametrize(
    ("text", "state"),
    [
        (
            "SERVICE_NAME: WSLService \r\n        TYPE               : 10  WIN32_OWN_PROCESS  \r\n"
            "        STATE              : 3  STOP_PENDING \r\n"
            "                                (STOPPABLE, NOT_PAUSABLE, IGNORES_SHUTDOWN)\r\n",
            "STOP_PENDING",
        ),
        ("        STATE              : 4  RUNNING \n", "RUNNING"),
        ("[SC] EnumQueryServicesStatus:OpenService FAILED 1060:\n", ""),
        ("", ""),
    ],
    ids=["stop-pending", "running", "no-such-service", "empty"],
)
def test_service_state_reads_sc_query(text, state):
    assert collectors.collector_tasks.service_state(text) == state


def test_docker_asks_the_service_manager_for_wsl_only_on_windows(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: pytest.fail(f"asked {argv}")
    assert docker.wsl_service() == ""
    monkeypatch.setattr(collectors.os, "name", "nt")
    asked: list[list[str]] = []
    answer = (0, "        STATE              : 3  STOP_PENDING \r\n")
    docker.run = lambda argv, timeout, cwd=None: asked.append(list(argv)) or answer
    assert docker.wsl_service() == "STOP_PENDING"
    assert asked == [["sc.exe", "query", collectors.WSL_SERVICE]]
    answer = (1060, "        STATE              : 3  STOP_PENDING \r\n")
    assert docker.wsl_service() == "", "a query that failed says nothing"


@pytest.mark.parametrize("desktop", [False, True], ids=["failed-to-start", "wedged"])
def test_a_hung_wsl_fails_at_once_without_a_restart_it_cannot_reach(tmp_path, instant, desktop):
    """5b71506f: `WslService` sat in `StopPending`. The 23:45 pass waited out the engine,
    a restart and both `wsl` calls of the VM reset at their full timeouts, ran 35 minutes
    on a 15-minute schedule, skipped the 00:00 fire, and failed on the restart anyway."""
    docker = Wedged(tmp_path / "restarts.json", revives=True, resets=True)
    docker.desktop, docker.stopped, docker.wsl = desktop, "" if desktop else WSL_HUNG, False
    report = collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1 and report.lines[-1] == collectors.WSL_HUNG
    assert ("restart",) not in docker.calls and ("reset",) not in docker.calls
    assert sum(instant.slept) == 0, "no wait for an engine whose WSL cannot start it"
    assert collectors.last_restart(tmp_path / "restarts.json") is None
    assert "elevated" in collectors.WSL_HUNG and "reboot" in collectors.WSL_HUNG


@pytest.mark.parametrize("said", ["WSL_HUNG"])
def test_a_step_only_a_person_can_take_reaches_the_ledger_marked_as_theirs(said):
    """aa6a9022, 28a97046: the fix pass sent a fixer at a hung `WslService`, which its
    unelevated session could not restart. The failure's line, as `log-wrap.py` files it,
    is read by `harness_triage.person_step`, and its group awaits a person instead."""
    triage = load_script("scripts/harness_triage.py")
    assert collectors.PERSON_STEP == triage.PERSON_STEP, "spelled twice, held equal here"
    line = f"error: {getattr(collectors, said)}"
    row = triage.read_items(
        f"2026-10-13T06:01:04+00:00\tevent=scheduled-job-failed\tproject=devkit\tsaid={line}"
    )[0]
    step = triage.person_step(row)
    assert step == collectors.collector_tasks.WSL_REMEDY


def test_engine_down_asks_wsl_only_of_an_engine_a_revival_would_try():
    docker, report = FakeDocker(None), collectors.Report()
    docker.stopped = "user requested"
    assert collectors.engine_down(docker, report, ["social-scraper"]) == (
        collectors.DESKTOP_STOPPED,
        "",
        (),
    ), "a quit Desktop is started again, held for no run: it serves none"
    docker.stopped = WSL_HUNG
    assert collectors.engine_down(docker, report, ["social-scraper"]) == (
        "docker is not answering: Docker Desktop's engine failed to start",
        "",
        (),
    ), "a failed start runs nothing a restart could stop, so is held for no run (930844fd)"
    docker.desktop, docker.wsl = True, False
    assert collectors.engine_down(docker, report, ["social-scraper"]) == (
        "docker is not answering though Docker Desktop says it is running",
        collectors.WSL_HUNG,
        ["social-scraper"],
    )


def test_wsl_is_asked_only_once_the_engine_is_silent(tmp_path, instant):
    docker, report = FakeDocker([]), collectors.Report()
    docker.restarts = tmp_path / "restarts.json"
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert docker.wsl_asks == 0


@pytest.mark.parametrize(
    ("answer", "answers"),
    [
        ((collectors.TIMED_OUT, "timed out after 60s"), False),
        ((1, "Windows Subsystem for Linux has no installed distributions."), True),
        ((collectors.TIMED_OUT, "a wsl that exited 124 itself"), True),
        ((0, "docker-desktop\n"), True),
    ],
    ids=["timed-out", "an-error-is-an-answer", "its-own-124", "listed"],
)
def test_docker_calls_wsl_hung_only_on_a_timeout(monkeypatch, answer, answers):
    monkeypatch.setattr(collectors.os, "name", "nt")
    asked: list = []
    monkeypatch.setattr(
        collectors, "spawn", lambda argv, timeout, cwd=None: asked.append((argv, timeout)) or answer
    )
    assert collectors.Docker().wsl_answers() is answers
    assert asked == [(["wsl", "--list", "--quiet"], collectors.WSL_PROBE_TIMEOUT)]


def test_docker_asks_no_wsl_off_windows(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    monkeypatch.setattr(collectors, "spawn", lambda *a, **k: pytest.fail("spawned"))
    assert collectors.Docker().wsl_answers() is True


def test_wsl_probes_ask_through_dockers_run_and_have_none_of_their_own(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "nt")
    with pytest.raises(NotImplementedError):
        collectors.WslProbes().wsl_answers()
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: (0, "docker-desktop\n")
    assert isinstance(docker, collectors.WslProbes) and docker.wsl_answers() is True


def test_spawn_reports_a_timeout_as_timed_out(monkeypatch):
    def slow(*args, **kwargs):
        raise collectors.subprocess.TimeoutExpired("wsl", 60)

    monkeypatch.setattr(collectors.subprocess, "run", slow)
    assert collectors.spawn(["wsl"], 60) == (collectors.TIMED_OUT, "timed out after 60s")


def test_an_engine_that_failed_to_start_is_not_held_for_the_run_waiting_on_it(tmp_path, instant):
    """930844fd: 2026-10-12 23:30 the pass held the revive "under social-scraper's
    scheduled run" -- a run whose db could not start on the dead engine, failed for it six
    minutes later. A stopped engine runs no services for a restart to stop."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts), collectors.Report()
    docker.desktop, docker.stopped = False, WSL_HUNG
    docker.holds = lambda: ["social-scraper"]
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) in docker.calls and report.failures == 0
    assert not any("scheduled run" in line for line in report.lines)
    assert collectors.HOLD_SINCE not in collectors.restart_record(restarts)


def test_docker_reads_desktops_stop_reason_only_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    assert collectors.Docker().stop_reason() == ""
    monkeypatch.setattr(collectors.os, "name", "nt")
    monkeypatch.setattr(collectors.docker_memory, "log_dir", lambda: tmp_path)
    read: list[Path] = []
    monkeypatch.setattr(
        collectors.collector_tasks, "stop_reason", lambda logs: read.append(logs) or WSL_HUNG
    )
    assert collectors.Docker().stop_reason() == WSL_HUNG and read == [tmp_path]


@pytest.fixture
def instant(monkeypatch):
    """`collectors._time` on a `Clock`: `revive_engine`'s re-asking costs a test nothing."""
    clock = Clock()
    fake = SimpleNamespace(monotonic=clock, sleep=clock.sleep, time=collectors._time.time)
    monkeypatch.setattr(collectors, "_time", fake)
    return clock


class Wedged(FakeDocker):
    """Docker Desktop says `running`, and its engine answers only once restarted -- or,
    where `revives` is False, only once its VM is reset too, where `resets` is True."""

    def __init__(self, restarts, revives=True, resets=False):
        super().__init__(None)
        self.desktop = True
        self.restarts = restarts
        self.revives = revives
        self.resets = resets

    def restart_desktop(self):
        if self.revives:
            self.containers = []
        return super().restart_desktop()

    def reset_vm(self):
        if self.resets:
            self.containers = []
        return super().reset_vm()


def test_a_wedged_engine_is_restarted_once_and_the_pass_then_acts(tmp_path, instant):
    """4436a22a: the engine answered every request with a 500 for six hours behind a
    Docker Desktop that said `running`, and the pass failed every 15 minutes asking
    whether Desktop was running; `docker desktop restart` had it back in minutes."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0
    restart = docker.calls.index(("restart",))
    assert docker.calls[:2] == [("ps",), ("desktop",)]
    assert set(docker.calls[2:restart]) == {("ps",)}, "asked again before it is called wedged"
    assert sum(instant.slept) == collectors.WEDGE_CONFIRM
    assert docker.calls[restart + 1] == ("ps",)
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert "restarted it" in report.lines[0]
    assert collectors.last_restart(restarts) is not None


class Slow(Wedged):
    """An engine that misses the pass's first question and answers its `answers_at`-th."""

    def __init__(self, restarts, answers_at):
        super().__init__(restarts)
        self.answers_at = answers_at
        self.asked = 0

    def ps(self):
        super().ps()
        self.asked += 1
        return [] if self.asked >= self.answers_at else None


def test_an_engine_slow_to_answer_is_not_restarted(tmp_path, instant):
    """6c504c34: at 22:15 UTC one `docker ps` that did not answer on a loaded machine
    restarted Docker Desktop, while the engine was serving the scrape's compose calls;
    the restart shut down social-scraper's db under its scrape mid-run."""
    restarts = tmp_path / "restarts.json"
    docker, report = Slow(restarts, answers_at=4), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) not in docker.calls
    assert report.failures == 0 and "slow to answer, not wedged" in report.lines[0]
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert not restarts.exists()


def test_a_wedged_engine_is_not_restarted_under_a_scheduled_run(tmp_path, instant):
    """The engine's API can be silent while the containers serve: a scrape writing to its
    db is cut short by the restart, not by the wedge. The pass after the run restarts."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts), collectors.Report()

    def in_flight():
        return ["social-scraper"]

    docker.holds = in_flight
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) not in docker.calls
    assert "social-scraper's scheduled run" in report.lines[0]
    assert collectors.last_restart(restarts) is None, "a held restart is not a restart"
    docker.holds = list
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert ("restart",) in docker.calls
    assert collectors.HOLD_SINCE not in collectors.restart_record(restarts)


def test_a_held_restart_is_no_failure(tmp_path, instant):
    """84ad65d7: 2026-10-09 19:15 UTC Docker's VM froze under a scrape; the pass held the
    restart and failed, and by the next pass the engine was back on its own."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts, revives=False), collectors.Report()
    docker.holds = lambda: ["social-scraper"]
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0 and "(held 0 min)" in report.lines[0]
    since = collectors.restart_record(restarts)[collectors.HOLD_SINCE]

    report = collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0, "a second pass inside the hold still waits"
    assert collectors.restart_record(restarts)[collectors.HOLD_SINCE] == since
    assert ("restart",) not in docker.calls


@pytest.mark.parametrize("revives", [True, False], ids=["comes-back", "stays-wedged"])
def test_a_wedge_held_for_a_pass_is_restarted_under_the_run(tmp_path, instant, revives):
    """0c428d0e: 2026-10-09 the engine wedged under the 20:30 UTC scrape and the pass held
    its restart for the run, which blocked on its db until its `FIRE_TIMEOUT`; the next
    fire was running by then, so no pass ever found nothing in flight to restart under."""
    assert collectors.BUSY_HOLD < 15 * 60, "the second pass to find the wedge restarts it"
    assert collectors.BUSY_HOLD < collectors.HOLD_LIMIT
    restarts = tmp_path / "restarts.json"
    old = collectors._clock() - collectors.BUSY_HOLD - 1
    collectors.write_file(restarts, json.dumps({collectors.HOLD_SINCE: old}))
    docker, report = Wedged(restarts, revives=revives), collectors.Report()
    docker.holds = lambda: ["social-scraper"]
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) in docker.calls
    assert report.lines[0] == (
        "restarting Docker Desktop under social-scraper's scheduled run: its engine has "
        f"not answered for {collectors.BUSY_HOLD // 60} min, so the run is not being served either"
    )
    record = collectors.restart_record(restarts)
    assert collectors.HOLD_SINCE not in record and collectors.last_restart(restarts) is not None
    if revives:
        assert report.failures == 0 and ("up", "ibkr_trader", "app") in docker.calls
    else:
        assert report.lines[-1] == (
            "docker is not answering though Docker Desktop says it is running, "
            "and a restart did not bring its engine back"
        )


def test_an_engine_that_answers_again_ends_the_hold(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({"started_at": 5.0, collectors.HOLD_SINCE: 9.0}))
    docker = FakeDocker([])
    docker.restarts = restarts
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert collectors.restart_record(restarts) == {"started_at": 5.0}


def test_release_hold_leaves_a_record_with_no_hold_alone(tmp_path):
    restarts = tmp_path / "restarts.json"
    collectors.release_hold(restarts)
    assert not restarts.exists()
    collectors.write_file(restarts, '{"started_at": 5.0}')
    before = restarts.stat().st_mtime_ns
    collectors.release_hold(restarts)
    assert restarts.stat().st_mtime_ns == before


def test_a_hold_stamped_in_the_future_starts_again_now(tmp_path):
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({collectors.HOLD_SINCE: 2000.0}))
    assert collectors.hold_restart(restarts, 1000.0) == 1000.0
    assert collectors.hold_restart(restarts, 1500.0) == 1000.0


def test_the_scheduled_pass_holds_a_restart_for_a_running_scrape(tmp_path, monkeypatch, instant):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN, "ibkr_trader": RUN})
    built = []

    def make(**kw):
        docker = Wedged(kw["restarts"])
        docker.holds = kw["holds"]
        built.append(docker)
        return docker

    monkeypatch.setattr(collectors, "Docker", make)
    assert collectors.main(["maintain"], run=Running()) == 0, "a young hold fails nothing"
    assert built[0].holds() == ["social-scraper"]
    assert ("restart",) not in built[0].calls


def test_scheduled_in_flight_names_only_a_running_task_this_machine_runs(tmp_path):
    scraper = config.Collector("social-scraper", command=("uv", "run", "x"), minutes=30)
    run_here = collectors.Target(scraper, RUN, tmp_path / "social-scraper")
    assert collectors.scheduled_in_flight([run_here, target(tmp_path)], Running()) == [
        "social-scraper"
    ]
    assert collectors.scheduled_in_flight([run_here], FakeSchtasks()) == []
    stopped = collectors.Target(scraper, STOP, tmp_path / "social-scraper")
    assert collectors.scheduled_in_flight([stopped], Running()) == []


@pytest.mark.parametrize("desktop", [True, False], ids=["app-up", "app-closed"])
def test_an_engine_down_under_a_docker_desktop_update_is_held_not_failed(
    tmp_path, instant, desktop
):
    """3012d246: 2026-10-09 Docker Desktop installed 4.94.0 from 19:55 to 20:28 UTC, 10
    minutes after this pass's restart, and the 20:02 and 20:15 passes failed "a restart
    did not bring its engine back". The engine was down for the installer, not wedged."""
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({"started_at": collectors._clock() - 17 * 60}))
    docker, report = Wedged(restarts, revives=False), collectors.Report()
    docker.update, docker.desktop = True, desktop
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0
    assert "installing an update" in report.lines[0] and "(held 0 min)" in report.lines[0]
    assert ("restart",) not in docker.calls and ("desktop",) not in docker.calls
    assert collectors.HOLD_SINCE in collectors.restart_record(restarts)


def test_an_update_that_outlasts_the_hold_limit_fails_with_a_stable_cause(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    old = collectors._clock() - collectors.HOLD_LIMIT - 1
    collectors.write_file(restarts, json.dumps({collectors.HOLD_SINCE: old}))
    docker, report = Wedged(restarts, revives=False), collectors.Report()
    docker.update = True
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1 and ("restart",) not in docker.calls
    assert report.lines[-1] == ("docker is not answering while Docker Desktop installs an update")


def test_the_engine_answering_after_an_update_ends_its_hold(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    docker = Wedged(restarts, revives=False)
    docker.update = True
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    docker.update, docker.containers = False, []
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert collectors.HOLD_SINCE not in collectors.restart_record(restarts)


def test_a_restart_is_not_repeated_within_the_hour(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({"started_at": collectors._clock() - 60}))
    docker, report = Wedged(restarts), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) not in docker.calls
    assert report.failures == 1 and "restart did not bring" in report.lines[-1]
    assert docker.calls.count(("reset",)) == 1, "the VM is reset once since that restart"
    docker.calls.clear()
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert ("restart",) not in docker.calls and ("reset",) not in docker.calls


def test_a_pass_inside_the_hour_resets_the_vm_a_restart_left_wedged(tmp_path, instant):
    """a70fa348: 2026-10-09 22:45 UTC a pass from a checkout without `reset_vm` restarted
    the wedged engine to no effect; the 23:15 pass had the reset, and the hour hold failed
    it without running it. The 23:45 pass would have failed the same way."""
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({"started_at": collectors._clock() - 30 * 60}))
    docker, report = Wedged(restarts, revives=False, resets=True), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0
    assert ("restart",) not in docker.calls and ("reset",) in docker.calls
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert any("WSL VM was reset" in line for line in report.lines)


def test_a_vm_reset_since_the_restart_is_not_repeated(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    now = collectors._clock()
    record = {collectors.STARTED_AT: now - 30 * 60, collectors.VM_RESET_AT: now - 29 * 60}
    collectors.write_file(restarts, json.dumps(record))
    docker, report = Wedged(restarts, revives=False, resets=True), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1 and ("reset",) not in docker.calls


def test_revive_vm_once_records_the_reset_beside_the_restart_before_it_runs(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    collectors.write_file(restarts, json.dumps({collectors.STARTED_AT: 1000.0}))
    docker = Wedged(restarts, revives=False)
    docker.reset_answer = (False, "error: timed out\n")
    assert collectors.revive_vm_once(docker, collectors.Report(), restarts, 1500.0) is None
    record = collectors.restart_record(restarts)
    assert record == {collectors.STARTED_AT: 1000.0, collectors.VM_RESET_AT: 1500.0}
    assert collectors.vm_reset_since(restarts, 1000.0), "a reset that failed still counts"


def test_a_vm_reset_before_the_last_restart_does_not_count(tmp_path):
    path = tmp_path / "r.json"
    collectors.write_file(path, json.dumps({"started_at": 2000.0, "vm_reset_at": 1000.0}))
    assert not collectors.vm_reset_since(path, 2000.0)
    assert collectors.vm_reset_since(path, 500.0)
    assert not collectors.vm_reset_since(tmp_path / "missing.json", 0.0)


def test_a_restart_older_than_the_hour_is_tried_again(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    old = collectors._clock() - collectors.RESTART_EVERY - 1
    collectors.write_file(restarts, json.dumps({"started_at": old}))
    docker = Wedged(restarts)
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert ("restart",) in docker.calls
    assert collectors.last_restart(restarts) > old


def test_a_restart_that_does_not_help_fails_with_a_stable_cause(tmp_path, instant):
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts, revives=False), collectors.Report()
    docker.restart_answer = (False, "error: timed out waiting for Docker Desktop\n")
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1
    assert report.lines[-1] == (
        "docker is not answering though Docker Desktop says it is running, "
        "and a restart did not bring its engine back"
    )
    assert "timed out waiting" in report.lines[0]
    assert collectors.last_restart(restarts) is not None, "a failed restart still counts"


def test_a_restart_that_leaves_the_engine_silent_resets_its_vm(tmp_path, instant):
    """d0651b43, 4034a9e2: 2026-10-09 21:45 UTC `docker desktop restart` could not shut
    down a frozen VM ("init failed to shutdown the VM"), started the engine on it again,
    and every pass for the next hour failed "a restart did not bring its engine back"."""
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts, revives=False, resets=True), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0
    assert docker.calls.index(("restart",)) < docker.calls.index(("reset",))
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert "WSL VM was reset" in report.lines[1]
    assert collectors.last_restart(restarts) is not None


@pytest.mark.parametrize("answer", [(True, ""), (False, "timed out after 630s")])
def test_a_vm_reset_that_does_not_help_fails_with_the_stable_cause(tmp_path, instant, answer):
    restarts = tmp_path / "restarts.json"
    docker, report = Wedged(restarts, revives=False), collectors.Report()
    docker.reset_answer = answer
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1 and ("reset",) in docker.calls
    assert "reset Docker's WSL VM, and its engine still did not answer" in report.lines[1]
    assert report.lines[-1] == (
        "docker is not answering though Docker Desktop says it is running, "
        "and a restart did not bring its engine back"
    )
    docker.calls.clear()
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert ("reset",) not in docker.calls, "nor is the reset repeated within the hour"


def test_revive_vm_asks_the_engine_only_after_a_start_that_succeeded(tmp_path, instant):
    docker, report = Wedged(tmp_path / "r.json", revives=False, resets=True), collectors.Report()
    assert collectors.revive_vm(docker, report) == []
    docker.containers, docker.calls = None, []
    docker.reset_answer = (False, "error: timed out\n")
    assert collectors.revive_vm(docker, report) is None
    assert docker.calls == [("reset",)], "a failed start is not waited on"
    assert report.lines[-1].endswith("error: timed out")


@pytest.mark.parametrize(
    ("listed", "names"),
    [
        (
            "d\x00o\x00c\x00k\x00e\x00r\x00-\x00d\x00e\x00s\x00k\x00t\x00o\x00p\x00\r\x00\n\x00",
            ["docker-desktop"],
        ),
        ("docker-desktop\r\nUbuntu\r\n\r\n", ["docker-desktop", "Ubuntu"]),
        ("", []),
    ],
)
def test_running_distros_reads_wsls_utf16_listing(listed, names):
    assert collectors.running_distros(listed) == names


@pytest.mark.parametrize(
    ("running", "argv"),
    [
        (["docker-desktop"], ["wsl", "--shutdown"]),
        (["docker-desktop", "docker-desktop-data"], ["wsl", "--shutdown"]),
        ([], ["wsl", "--shutdown"]),
        (["docker-desktop", "Ubuntu"], ["wsl", "--terminate", "docker-desktop"]),
    ],
)
def test_the_vm_is_shut_down_only_when_no_other_distro_is_running(running, argv):
    assert collectors.wsl_stop(running) == argv


def test_reset_vm_stops_desktop_then_its_vm_then_starts_it(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()
    asked: list[list[str]] = []

    def run(argv, timeout, cwd=None):
        asked.append(list(argv))
        if argv[:2] == ["wsl", "--list"]:
            return 0, "docker-desktop\r\nUbuntu\r\n"
        return (0, "Docker Desktop is running") if "start" in argv else (0, "")

    docker.run = run
    assert docker.reset_vm() == (True, "Docker Desktop is running")
    assert [argv[:3] for argv in asked] == [
        ["docker", "desktop", "stop"],
        ["wsl", "--list", "--running"],
        ["wsl", "--terminate", "docker-desktop"],
        ["docker", "desktop", "start"],
    ]


def test_a_wsl_that_does_not_answer_is_shut_down_not_asked_to_terminate(monkeypatch):
    """930844fd: `wsl.exe -l -v` hung for good; the listing's timeout text is no distro
    name, and a hung WSL serves no distro a shutdown could take from anyone."""
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()
    asked: list[list[str]] = []

    def run(argv, timeout, cwd=None):
        asked.append(list(argv))
        if argv[:2] == ["wsl", "--list"]:
            return 124, f"timed out after {timeout}s"
        return 0, ""

    docker.run = run
    docker.reset_vm()
    assert ["wsl", "--shutdown"] in asked
    assert not any("--terminate" in argv for argv in asked)


def test_off_windows_there_is_no_vm_to_reset(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: pytest.fail(f"asked {argv}")
    assert docker.reset_vm()[0] is False


def test_a_docker_desktop_someone_quit_is_started_again_not_relayed(tmp_path, instant):
    """ "start Docker Desktop" stood on the tray as a person's step for 32 passes: the
    machine needs its engine, and a step the pass can take itself is never a person's."""
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    docker.desktop, docker.stopped = False, "user requested"
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert ("restart",) in docker.calls and report.failures == 0
    assert report.lines[0] == collectors.DESKTOP_STOPPED + " (user requested) -- starting it"
    assert sum(instant.slept) == 0, "no wait for an engine a stopped Desktop cannot answer"
    assert collectors.last_restart(tmp_path / "r.json") is not None


def test_a_quit_desktop_that_will_not_start_fails_the_pass_not_a_person(tmp_path, instant):
    docker = Wedged(tmp_path / "r.json", revives=False)
    docker.desktop, report = False, collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1
    assert report.lines[-1].startswith(collectors.DESKTOP_STOPPED)
    assert collectors.PERSON_STEP not in report.lines[-1]


def test_a_stop_machine_never_restarts_docker(tmp_path):
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    collectors.maintain([target(tmp_path, mode=STOP)], docker, report, {})
    assert docker.calls == [("ps",)] and report.failures == 0


def test_revive_engine_answers_the_containers_once_the_restart_brings_them(tmp_path, instant):
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    assert collectors.revive_engine(docker, report, docker.restarts, 1000.0) == ([], "")
    assert collectors.last_restart(docker.restarts) == 1000.0


def test_no_restart_record_means_no_restart(tmp_path):
    """The tray's `Docker` and a test's carry none: only the scheduled pass restarts."""
    docker, report = Wedged(None), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert docker.calls == [("ps",)] and report.failures == 1
    assert collectors.Docker().restarts is None


# --- memory: the VM's budget, and a silent VM that ran out ---------------------------


def test_a_silent_engine_whose_vm_ran_out_of_memory_fails_as_that_before_the_restart(
    tmp_path, instant
):
    """2026-10-09: the VM ran out of memory, froze its engine, and booted eight times; the
    pass restarted it each time and named nothing else. The restart still happens -- it
    is what brings the collectors back -- but the cause the ledger files is memory."""
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    docker.evidence = "the VM holds 3.8 GiB of its 4.0 GiB cap"
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.cause == collectors.SHORT_OF_MEMORY
    said = report.lines.index("  the VM holds 3.8 GiB of its 4.0 GiB cap")
    assert said < report.lines.index(collectors.SHORT_OF_MEMORY)
    assert ("restart",) in docker.calls


def test_a_silent_engine_with_nothing_said_of_memory_fails_nothing_for_it(tmp_path, instant):
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert collectors.SHORT_OF_MEMORY not in report.lines
    assert [ask[0] for ask in docker.memory_asks] == ["evidence"]


def test_memory_evidence_is_read_only_by_the_pass_that_may_restart(tmp_path):
    """The tray's `Docker` carries no restart record and has nothing to file."""
    docker = Wedged(None)
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert docker.memory_asks == []


def test_a_kept_up_container_without_a_memory_limit_fails_the_pass(tmp_path):
    """The unbounded container is what ran the VM out: one with a limit is OOM-killed
    alone and its restart policy brings it back."""
    docker, report = (
        FakeDocker([ours(tmp_path, cid="c1"), ours(tmp_path, service="db", cid="c2")]),
        collectors.Report(),
    )
    docker.limits_answer = {"c1" + "0" * 62: 0, "c2" + "0" * 62: 768 * 2**20}
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1
    assert report.cause.startswith("ibkr_trader: `app` has no memory limit")
    assert docker.memory_asks == [("limits", ("c1", "c2"))]


def test_limits_that_do_not_fit_the_vm_fail_the_pass_with_the_numbers_beside(tmp_path):
    docker, report = (
        FakeDocker([ours(tmp_path, cid="c1"), ours(tmp_path, service="db", cid="c2")]),
        collectors.Report(),
    )
    docker.limits_answer = {"c1": 3 * 2**30, "c2": 2**30}
    docker.vm = 4 * 2**30
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 1 and "do not fit Docker's VM" in report.cause
    assert any("limits total 4.0 GiB" in line for line in report.lines)


def test_limits_that_fit_fail_nothing(tmp_path):
    docker, report = FakeDocker([ours(tmp_path, cid="c1")]), collectors.Report()
    docker.limits_answer, docker.vm = {"c1": 1536 * 2**20}, 4 * 2**30
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0


def test_only_the_containers_of_a_collector_this_machine_runs_are_judged(tmp_path):
    """A box's stack, carameli parked in the next directory, a stopped container: none
    of them is kept up by this pass, so none is its business."""
    foreign = box(workdir=str(tmp_path / "carameli"), cid="f1")
    stopped = ours(tmp_path, service="db", state="exited", cid="s1")
    docker = FakeDocker([ours(tmp_path, cid="c1"), foreign, stopped])
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert docker.memory_asks == [("limits", ("c1",))]


def test_kept_up_pairs_each_running_container_with_its_collectors_project(tmp_path):
    app, db = ours(tmp_path, cid="c1"), ours(tmp_path, service="db", cid="c2")
    other = box(workdir=str(tmp_path / "carameli"), cid="f1")
    assert collectors.kept_up([target(tmp_path)], [app, db, other]) == [
        ("ibkr_trader", app),
        ("ibkr_trader", db),
    ]


def test_a_one_off_run_is_budgeted_though_it_is_not_the_service(tmp_path):
    """`find` skips a `compose run`; the memory budget does not, as it holds the VM's
    memory beside the service it was run from."""
    app, run = ours(tmp_path, cid="c1"), one_off(str(tmp_path / "ibkr_trader"))
    assert collectors.kept_up([target(tmp_path)], [run, app]) == [
        ("ibkr_trader", run),
        ("ibkr_trader", app),
    ]


def test_check_memory_with_nothing_kept_up_asks_nothing(tmp_path):
    docker, report = FakeDocker([]), collectors.Report()
    collectors.check_memory([target(tmp_path)], [], docker, report)
    assert docker.memory_asks == [] and report.lines == []


def test_a_stopped_collector_is_not_budgeted(tmp_path):
    docker = FakeDocker([ours(tmp_path, cid="c1")])
    collectors.maintain([target(tmp_path, mode=STOP)], docker, collectors.Report(), {})
    assert docker.memory_asks == []


def test_limits_the_engine_would_not_say_are_said_not_failed(tmp_path):
    docker, report = FakeDocker([ours(tmp_path, cid="c1")]), collectors.Report()
    docker.limits_answer = None
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert report.failures == 0
    assert any("budget is unchecked" in line for line in report.lines)


def test_the_real_docker_asks_the_engine_for_limits_and_the_vm_size(monkeypatch):
    asked = []

    def fake_run(argv, **kwargs):
        asked.append(argv)
        out = "c1full\t536870912\n" if argv[1] == "inspect" else "4109926400\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    docker = collectors.Docker()
    assert docker.limits(["c1"]) == {"c1full": 512 * 2**20}
    assert docker.vm_memory() == 4109926400
    assert asked[0][:3] == ["docker", "inspect", "--format"] and asked[0][-1] == "c1"


def test_the_scheduled_pass_drops_the_vms_file_cache_once_the_engine_answers(tmp_path):
    """2026-10-10: the VM held 3.81 GB of Windows' memory for containers using 950 MiB,
    and `autoMemoryReclaim` never fired because the VM never idles."""
    docker, report = FakeDocker([ours(tmp_path, cid="c1")]), collectors.Report()
    docker.restarts = tmp_path / "r.json"
    collectors.maintain([target(tmp_path)], docker, report, {})
    assert docker.reclaims == 1 and report.failures == 0


def test_a_drop_that_did_not_run_is_said_not_failed(tmp_path):
    docker, report = FakeDocker([]), collectors.Report()
    docker.reclaim_answer = (False, "Access is denied.\n")
    collectors.reclaim_vm_memory(docker, report)
    assert report.failures == 0
    assert report.lines == ["the VM's file cache was not dropped: Access is denied."]


def test_only_the_scheduled_pass_drops_the_cache(tmp_path):
    """The tray's `Docker` carries no restart record, and a refresh must change nothing."""
    docker = FakeDocker([ours(tmp_path, cid="c1")])
    collectors.maintain([target(tmp_path)], docker, collectors.Report(), {})
    assert docker.reclaims == 0


def test_a_silent_engine_has_no_cache_dropped(tmp_path):
    docker = FakeDocker(None)
    docker.restarts = tmp_path / "r.json"
    collectors.maintain([target(tmp_path, mode=STOP)], docker, collectors.Report(), {})
    assert docker.reclaims == 0


def test_the_real_docker_drops_the_cache_as_root_inside_dockers_distro(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()
    asked = []

    def run(argv, timeout, cwd=None):
        asked.append(list(argv))
        return 1, "n\x00o\x00 \x00s\x00u\x00c\x00h\x00"  # wsl.exe writes UTF-16

    docker.run = run
    assert docker.reclaim_cache() == (False, "no such")
    assert asked == [collectors.docker_memory.reclaim_argv(collectors.DOCKER_DISTRO)]


def test_off_windows_there_is_no_cache_to_drop(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: pytest.fail(f"asked {argv}")
    assert docker.reclaim_cache() == (True, "")


def test_a_silent_vm_is_read_from_windows_alone(tmp_path):
    """Nothing here may ask the engine: this runs exactly when it does not answer."""
    asked = []

    def run(argv):
        asked.append(argv)
        return 0, '"vmmem","11480","Services","0","3,937,576 K"\n'

    (tmp_path / ".wslconfig").write_text("[wsl2]\nmemory=4GB\n", encoding="utf-8")
    said = collectors.docker_memory.read_silent_vm(run, tmp_path, tmp_path / ".wslconfig", 0.0)
    assert said == "the VM holds 3.8 GiB of its 4.0 GiB cap"
    assert [argv[0] for argv in asked] == ["tasklist"]


def test_no_wslconfig_and_no_vm_process_say_nothing(tmp_path):
    said = collectors.docker_memory.read_silent_vm(
        lambda argv: (1, ""), tmp_path, tmp_path / ".wslconfig", 0.0
    )
    assert said == ""


def test_off_windows_a_silent_vm_has_nothing_to_say(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    assert collectors.Docker().memory_evidence(0.0) == ""


def test_the_scheduled_pass_records_its_restarts_beside_its_artifact(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    built = []
    monkeypatch.setattr(collectors, "Docker", lambda **kw: built.append(kw) or FakeDocker([]))
    collectors.main(["maintain"])
    assert [kw["restarts"] for kw in built] == [root / collectors.RESTARTED]
    assert built[0]["holds"]() == [], "no scheduled collector here, so nothing holds it"


STATUS = ["docker", "desktop", "status", "--format", "json"]
DESKTOP_UP = '"Docker Desktop.exe","17592","RDP-Tcp#5","1","79,860 K"'
NO_DESKTOP = "INFO: No tasks are running which match the specified criteria."


@pytest.mark.parametrize(
    ("code", "out", "expected"),
    [
        (0, '{"SessionID": "x", "Status": "running"}', True),
        (0, '{"Status": "stopped"}', False),
        (0, 'request returned 500 Internal Server Error\n{"Status": "running"}', True),
    ],
)
def test_docker_desktop_answers_by_its_own_status_when_it_gives_one(code, out, expected):
    docker = collectors.Docker()
    asked: list[list[str]] = []

    def run(argv, timeout, cwd=None):
        asked.append(list(argv))
        return code, out

    docker.run = run
    assert docker.desktop_running() is expected
    assert asked == [STATUS], "a readable status is the answer: no second question"


@pytest.mark.parametrize(
    ("code", "out"),
    [(0, "not json"), (0, "[]"), (1, '{"Status": "running"}'), (124, "timed out after 30s")],
)
@pytest.mark.parametrize(("tasks", "expected"), [(DESKTOP_UP, True), (NO_DESKTOP, False)])
def test_a_status_that_failed_is_answered_by_desktops_process(
    monkeypatch, code, out, tasks, expected
):
    """2026-10-08 21:31 and 21:46: the status failed while the Desktop the 20:15 revive
    started was up, the pass said "not running -- start it", and stood the revive down."""
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()

    def run(argv, timeout, cwd=None):
        return (code, out) if argv == STATUS else (0, tasks)

    docker.run = run
    assert docker.desktop_running() is expected


def test_desktop_process_asks_the_task_list_only_on_windows(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    assert collectors.desktop_process(lambda argv, timeout: pytest.fail(f"asked {argv}")) is False
    monkeypatch.setattr(collectors.os, "name", "nt")
    asked: list[list[str]] = []
    assert collectors.desktop_process(lambda argv, timeout: asked.append(argv) or (0, DESKTOP_UP))
    assert asked[0][0] == "tasklist" and collectors.DESKTOP_IMAGE in asked[0][2]
    assert not collectors.desktop_process(lambda argv, timeout: (0, NO_DESKTOP))
    assert not collectors.desktop_process(lambda argv, timeout: (1, DESKTOP_UP)), "failed list"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ('{"Status": "running"}', "running"),
        ('warning: context "x" not found\n{\n "Status": "stopped"\n}\n', "stopped"),
        ('{"Status": 3}', None),
        ("[]", None),
        ("", None),
        ("{not json}", None),
    ],
)
def test_desktop_status_reads_the_object_wherever_it_sits(text, status):
    assert collectors.desktop_status(text) == status


INSTALLER = '"Docker Desktop Installer.exe","5120","RDP-Tcp#9","1","61,000 K"'


@pytest.mark.parametrize(
    ("answer", "expected"),
    [((0, f"{DESKTOP_UP}\n{INSTALLER}"), True), ((0, DESKTOP_UP), False), ((1, INSTALLER), False)],
)
def test_docker_reads_an_update_off_the_process_listing(monkeypatch, answer, expected):
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()
    asked: list[tuple] = []

    def run(argv, timeout, cwd=None):
        asked.append(tuple(argv))
        return answer

    docker.run = run
    assert docker.updating() is expected
    assert asked == [collectors.collector_tasks.UPDATE_LISTING]


def test_off_windows_docker_is_never_updating(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: pytest.fail(f"asked {argv}")
    assert docker.updating() is False


def test_off_windows_a_failed_status_is_not_running(monkeypatch):
    monkeypatch.setattr(collectors.os, "name", "posix")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: (
        pytest.fail(f"asked {argv}") if argv != STATUS else (1, "")
    )
    assert docker.desktop_running() is False


def test_the_restart_is_docker_desktops_own_bounded_by_its_timeout():
    docker = collectors.Docker()
    asked: list[tuple] = []

    def run(argv, timeout, cwd=None):
        asked.append((list(argv), timeout))
        return 0, "Restarting Docker Desktop"

    docker.run = run
    assert docker.restart_desktop() == (True, "Restarting Docker Desktop")
    argv, timeout = asked[0]
    assert argv[:3] == ["docker", "desktop", "restart"]
    assert timeout > collectors.RESTART_TIMEOUT


def test_an_unreadable_restart_record_is_no_restart(tmp_path):
    path = tmp_path / "r.json"
    assert collectors.last_restart(path) is None
    path.write_text("[1]", encoding="utf-8")
    assert collectors.last_restart(path) is None


class Starting(FakeDocker):
    """An engine that answers from its `answers_at`-th question on: Docker Desktop
    coming up after a boot."""

    def __init__(self, answers_at):
        super().__init__([])
        self.answers_at = answers_at

    def ps(self):
        super().ps()
        return self.containers if len(self.calls) >= self.answers_at else None


class Clock:
    """A monotonic clock that `sleep` advances, so a wait costs the test nothing."""

    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_the_logon_fire_waits_for_docker_desktop_to_start_and_then_acts(tmp_path, monkeypatch):
    """aea4ccfa: the logon fire ran 108 seconds after boot, found the engine silent and
    failed, and the containers were up on their own a minute later."""
    clock = Clock()
    monkeypatch.setattr(collectors, "_time", SimpleNamespace(monotonic=clock, sleep=clock.sleep))
    docker, report = Starting(answers_at=4), collectors.Report()
    collectors.maintain([target(tmp_path)], docker, report, {}, awake=108.0)
    assert report.failures == 0
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert clock.slept == [collectors.ENGINE_POLL] * 3


def test_an_engine_still_silent_when_the_startup_window_closes_fails(tmp_path):
    clock = Clock()
    awake = collectors.ENGINE_STARTUP - 40.0
    docker = Starting(answers_at=10_000)
    assert collectors.wait_for_engine(docker, awake, clock, clock.sleep) is None
    assert sum(clock.slept) == 40.0, "waits out the window, and not a second past it"
    assert clock.slept[-1] == 40.0 - 2 * collectors.ENGINE_POLL


@pytest.mark.parametrize("awake", [None, collectors.ENGINE_STARTUP, 86_400.0])
def test_a_machine_long_up_or_unable_to_say_asks_once(awake):
    clock = Clock()
    docker = Starting(answers_at=2)
    assert collectors.wait_for_engine(docker, awake, clock, clock.sleep) is None
    assert docker.calls == [("ps",)] and clock.slept == []


def test_an_engine_that_answers_at_once_is_never_waited_on():
    clock = Clock()
    docker = FakeDocker([])
    assert collectors.wait_for_engine(docker, 5.0, clock, clock.sleep) == []
    assert clock.slept == []


def test_a_desktop_nothing_started_after_a_boot_is_started_not_waited_out(tmp_path, instant):
    """2026-12-25: desktop-b9fc8vp came back with Docker Desktop's autostart off, and the
    logon pass spent its whole startup window on an engine nothing was starting, past the
    six minutes social-scraper's own fire waits for one."""
    docker, report = Wedged(tmp_path / "r.json"), collectors.Report()
    docker.desktop, docker.absent = False, True
    collectors.maintain([target(tmp_path)], docker, report, {}, awake=30.0)
    assert ("restart",) in docker.calls and report.failures == 0
    assert sum(instant.slept) == collectors.DESKTOP_APPEARS
    waits = collectors.collector_tasks.ENGINE_WAIT
    assert collectors.DESKTOP_APPEARS < waits, "a fire outlasts it"


def test_only_the_scheduled_pass_goes_back_to_normal_priority(tmp_path, monkeypatch):
    """The scheduler starts it below normal, and Docker Desktop would inherit that."""
    devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    order: list[str] = []
    monkeypatch.setattr(collectors.low_priority, "normal", lambda: order.append("normal"))
    monkeypatch.setattr(collectors, "maintain", lambda *a, **k: order.append("maintain"))
    collectors.main(["maintain"], docker=FakeDocker([]))
    assert order == ["normal", "maintain"]
    order.clear()
    collectors.main(["status"], docker=FakeDocker([]))
    assert order == []


def test_a_desktop_that_is_up_or_updating_is_given_the_whole_window():
    for absent, updating in ((False, False), (True, True)):
        clock, docker = Clock(), Starting(answers_at=10_000)
        docker.absent, docker.update = absent, updating
        assert (
            collectors.wait_for_engine(docker, 0.0, clock, clock.sleep, give_up_absent=True) is None
        )
        assert sum(clock.slept) == collectors.ENGINE_STARTUP


def test_a_pass_that_may_not_start_docker_waits_for_a_person_to(tmp_path, instant):
    """No restart record: only the scheduled pass starts Desktop, so another caller giving
    up early would gain nothing."""
    docker, report = Starting(answers_at=20), collectors.Report()
    docker.absent = True
    collectors.maintain([target(tmp_path)], docker, report, {}, awake=0.0)
    assert report.failures == 0


@pytest.mark.parametrize(
    ("answer", "absent"),
    [((0, NO_DESKTOP), True), ((0, DESKTOP_UP), False), ((1, ""), False), ((124, "late"), False)],
)
def test_desktop_is_absent_only_when_the_task_list_says_so(monkeypatch, answer, absent):
    monkeypatch.setattr(collectors.os, "name", "nt")
    docker = collectors.Docker()
    docker.run = lambda argv, timeout, cwd=None: answer
    assert docker.desktop_absent() is absent
    monkeypatch.setattr(collectors.os, "name", "posix")
    assert collectors.desktop_listed(docker.run) is None, "off Windows nothing says"
    assert docker.desktop_absent() is False


def test_targets_are_only_the_assigned_collectors(tmp_path):
    declared = [config.Collector("a", "s"), config.Collector("b", "s")]
    found = collectors.targets(declared, {"b": STOP}, tmp_path)
    assert [(t.collector.project, t.mode, t.checkout) for t in found] == [
        ("b", STOP, tmp_path / "b")
    ]


# --- the tray's rows -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("containers", "health", "level", "words"),
    [
        (None, {}, collectors.FAIL, "not answering"),
        ([], {}, collectors.FAIL, "no container"),
        ("exited", {}, collectors.FAIL, "not running"),
        ("running", {}, collectors.OK, "running"),
        (
            "running",
            {"ok": False, "summary": "exit 1", "container": "c1"},
            collectors.WARN,
            "health",
        ),
        # A verdict about a container since replaced says nothing about this one.
        (
            "running",
            {"ok": False, "summary": "exit 1", "container": "old"},
            collectors.OK,
            "running",
        ),
    ],
)
def test_a_run_row_says_how_the_collector_is(tmp_path, containers, health, level, words):
    if isinstance(containers, str):
        containers = [ours(tmp_path, state=containers)]
    got_level, detail = collectors.row(target(tmp_path), containers, {"ibkr_trader": health})
    assert got_level == level and words in detail


def test_a_silent_engine_row_is_spelled_exactly_as_the_fix_pass_skips_it(tmp_path):
    """`fix_loop.collector_findings` leaves this row to the collectors job by equality."""
    assert collectors.row(target(tmp_path), None, {}) == (collectors.FAIL, collectors.NOT_ANSWERING)


def test_a_stop_row_is_green_unless_the_collector_is_running_here(tmp_path):
    stop = target(tmp_path, mode=STOP)
    assert collectors.row(stop, None, {})[0] == collectors.OK
    assert collectors.row(stop, [ours(tmp_path, state="exited")], {})[0] == collectors.OK
    assert collectors.row(stop, [ours(tmp_path)], {})[0] == collectors.WARN


def toml_value(value) -> str:
    """`value` as a TOML value: the strings, lists, tables, ints and bools a setting holds."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    return "{" + ", ".join(f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()) + "}"


def devkit_home(tmp_path, monkeypatch, assignment=None, setting=None):
    """A static devkit checkout whose `projects.toml` declares the collectors, as `home`
    resolves it: `collectors_config` reads the setting off that file and nothing else."""
    root = tmp_path / "devkit"
    root.mkdir()
    monkeypatch.setenv("DEVKIT_DIR", str(root))
    value = setting or {
        "ibkr_trader": {"service": "app", "health": ["h"]},
        "sports_betting": {"service": "collector"},
    }
    (root / "projects.toml").write_text(
        f'projects = []\n\n[settings]\n"{config.SETTING}" = {toml_value(value)}\n',
        encoding="utf-8",
    )
    for name in ("ibkr_trader", "sports_betting"):
        (tmp_path / name / ".git").mkdir(parents=True)
    if assignment is not None:
        config.save_assignment(root / config.ASSIGNMENT, assignment)
    return root


def test_the_tray_on_an_unassigned_machine_shows_nothing_and_spawns_nothing(tmp_path, monkeypatch):
    devkit_home(tmp_path, monkeypatch)
    docker = FakeDocker([])
    assert collectors.status_rows(docker=docker) == []
    assert docker.calls == []


def test_the_tray_shows_one_row_per_assigned_collector(tmp_path, monkeypatch):
    devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = FakeDocker([box(workdir=str(tmp_path / "ibkr_trader"))])
    assert collectors.status_rows(docker=docker) == [
        ("collector: ibkr_trader", collectors.OK, "running (Up 2h)")
    ]


def test_a_container_a_pass_is_starting_is_green_and_red_once_the_pass_is_over(
    tmp_path, monkeypatch
):
    """3cc7de43: the fix pass read ibkr_trader's row seven seconds into a redeploy's start,
    compose's new container still `Created`, and filed "not running (Created)" against a
    collector that was up by the time the finding landed."""
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    created = box(workdir=str(tmp_path / "ibkr_trader"), state="created", status="Created")
    docker = FakeDocker([created])
    at(monkeypatch, 10_000.0)
    collectors.write_file(
        root / collectors.IN_PASS,
        json.dumps({collectors.STARTED_AT: 9_900.0, collectors.UNTIL: 12_000.0}),
    )
    assert collectors.status_rows(docker=docker) == [
        ("collector: ibkr_trader", collectors.OK, f"{collectors.STARTING} (Created)")
    ]
    (root / collectors.IN_PASS).unlink()
    assert collectors.status_rows(docker=docker) == [
        ("collector: ibkr_trader", collectors.FAIL, "not running (Created)")
    ]


def test_a_first_start_still_building_has_no_container_yet_and_is_green_meanwhile(tmp_path):
    assert collectors.row(target(tmp_path), [], {}, busy=True) == (
        collectors.OK,
        f"{collectors.STARTING} (no container yet)",
    )


@pytest.mark.parametrize(
    ("container", "busy", "expected"),
    [
        (None, False, (collectors.FAIL, "no container -- see logs/collectors.log")),
        ("exited", False, (collectors.FAIL, "not running (Exited (1))")),
        ("exited", True, (collectors.OK, f"{collectors.STARTING} (Exited (1))")),
        (None, True, (collectors.OK, f"{collectors.STARTING} (no container yet)")),
    ],
)
def test_down_row_is_red_unless_a_pass_is_starting_it(container, busy, expected):
    down = box(state=container, status="Exited (1)") if container else None
    assert collectors.down_row(down, busy) == expected


def test_a_pass_says_nothing_of_a_running_collectors_health_or_a_silent_engine(tmp_path):
    """The marker covers a container being started, never a verdict on one that is up."""
    health = {"ibkr_trader": {"ok": False, "summary": "exit 1", "container": "c1"}}
    level, _detail = collectors.row(target(tmp_path), [ours(tmp_path)], health, busy=True)
    assert level == collectors.WARN
    assert collectors.row(target(tmp_path), None, {}, busy=True)[0] == collectors.FAIL


@pytest.mark.parametrize(
    ("text", "clock", "expected"),
    [
        ('{"started_at": 100, "until": 200}', 150, True),
        ('{"started_at": 100, "until": 200}', 100, True),
        ('{"started_at": 100, "until": 200}', 200, False),  # a killed pass's marker
        ('{"started_at": 100, "until": 200}', 50, False),  # a clock that moved
        ('{"started_at": "x", "until": 200}', 150, False),
        ("[1, 2]", 150, False),
        ("not json", 150, False),
        (None, 150, False),
    ],
)
def test_in_pass_reads_only_a_live_marker(tmp_path, text, clock, expected):
    path = tmp_path / "pass.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert collectors.in_pass(path, clock) is expected


def test_the_marker_is_up_while_the_pass_starts_containers_and_gone_after(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN, "sports_betting": RUN})
    seen = []

    class Watching(FakeDocker):
        def up(self, checkout, service):
            seen.append(json.loads((root / collectors.IN_PASS).read_text(encoding="utf-8")))
            return super().up(checkout, service)

    at(monkeypatch, 10_000.0)
    assert collectors.main(["maintain"], docker=Watching([])) == 0
    assert len(seen) == 2 and seen[0][collectors.STARTED_AT] == 10_000.0
    assert seen[0][collectors.UNTIL] == 10_000.0 + 2 * collectors.TARGET_BOUND + (
        collectors.PS_TIMEOUT
    ), "each run target gets its whole bound"
    assert not (root / collectors.IN_PASS).exists()


def test_the_marker_goes_even_when_the_pass_raises(tmp_path):
    path = tmp_path / "logs" / "pass.json"
    with pytest.raises(RuntimeError), collectors.acting(path, [target(tmp_path)]):
        assert path.is_file()
        raise RuntimeError("boom")
    assert not path.exists()


BAKE_FAILURE = """#0 building with "desktop-linux" instance using docker driver
#1 [internal] load local bake definitions
#1 reading from stdin 512B done
#5 [collector 3/6] RUN pip install -r requirements.txt
#5 ERROR: process "/bin/sh -c pip install -r requirements.txt" did not complete successfully
failed to solve: process "/bin/sh -c pip install -r requirements.txt" did not complete
"""


def test_a_failed_build_is_named_by_its_error_not_its_first_progress_line():
    """777a28c5: sports_betting's start failure was filed as `#1 [internal] load local
    bake definitions`, BuildKit's first progress line, which says nothing about why."""
    said = collectors.start_failure(BAKE_FAILURE)
    assert said.startswith("failed to solve:")
    assert collectors.start_failure("Error response from daemon: no such image\n") == (
        "Error response from daemon: no such image"
    )
    assert collectors.start_failure("just one line\n") == "just one line"
    assert collectors.start_failure("") == ""


def _held_for(monkeypatch, path, refusals):
    """`path.unlink` refused `refusals` times, as Windows refuses a file a reader holds."""
    real = Path.unlink
    left = [refusals]

    def unlink(self, missing_ok=False):
        if self == path and left[0]:
            left[0] -= 1
            raise PermissionError(32, "being used by another process", str(self))
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(collectors._time, "sleep", lambda _s: None)


def test_a_marker_a_reader_holds_for_a_moment_still_goes(tmp_path, monkeypatch):
    """7d71791d: a pass that had done its work went red on WinError 32 removing the marker
    another process was reading."""
    path = tmp_path / "logs" / "pass.json"
    _held_for(monkeypatch, path, collectors.MARKER_TRIES - 1)
    with collectors.acting(path, [target(tmp_path)]):
        pass
    assert not path.exists()


def test_a_marker_held_past_every_try_is_left_to_expire_not_raised(tmp_path, monkeypatch):
    """Left behind, the marker still names its own `until`, so `in_pass` stops honouring
    it then; raising would only turn a finished pass red."""
    path = tmp_path / "logs" / "pass.json"
    _held_for(monkeypatch, path, collectors.MARKER_TRIES + 5)
    with collectors.acting(path, [target(tmp_path)]):
        pass
    assert path.exists()


def test_remove_marker_is_quiet_about_a_marker_already_gone(tmp_path):
    collectors.remove_marker(tmp_path / "never-written.json")


@pytest.mark.parametrize(
    ("text", "clock", "age", "expected"),
    [
        ('{"started_at": 100, "until": 200}', 150, 0, 200),
        ('{"started_at": 100, "until": 200}', 250, 0, None),  # a killed pass's lock
        ('{"until": true}', 150, 2, 158),  # unreadable and young: a holder mid-write
        ("", 150, 0, 160),
        ("not json", 150, collectors.LOCK_WRITING + 1, None),  # unreadable and old: dead
        (None, 150, 0, None),
    ],
)
def test_lock_holder_reads_only_a_live_lock(tmp_path, text, clock, age, expected):
    path = tmp_path / "collectors.lock"
    if text is not None:
        path.write_text(text, encoding="utf-8")
        os.utime(path, (clock - age, clock - age))
    assert collectors.lock_holder(path, clock) == expected


def test_a_held_lock_refuses_a_second_taker_and_a_dead_one_is_broken(tmp_path):
    path = tmp_path / "logs" / "collectors.lock"
    assert collectors.take_lock(path, until=200.0, clock=100.0)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        collectors.STARTED_AT: 100.0,
        collectors.UNTIL: 200.0,
    }
    assert not collectors.take_lock(path, until=300.0, clock=150.0), "a live holder"
    assert collectors.take_lock(path, until=400.0, clock=250.0), "a killed pass's lock"
    assert json.loads(path.read_text(encoding="utf-8"))[collectors.UNTIL] == 400.0


def test_a_waiting_pass_takes_the_lock_once_its_holder_lets_go(tmp_path, monkeypatch, capsys):
    path = tmp_path / "collectors.lock"
    at(monkeypatch, 100.0)
    assert collectors.take_lock(path, until=10_000.0, clock=100.0)
    looks = []

    def sleep(seconds):
        looks.append(seconds)
        if len(looks) == 2:
            path.unlink()

    with collectors.one_pass(path, 50.0, wait=True, sleep=sleep) as had:
        assert had and json.loads(path.read_text(encoding="utf-8"))[collectors.UNTIL] == 150.0
    assert looks == [collectors.LOCK_POLL] * 2
    assert not path.exists(), "released after the pass"
    assert "waiting for the collectors pass" in capsys.readouterr().err


def test_a_pass_that_does_not_wait_leaves_a_held_lock_alone(tmp_path, monkeypatch):
    path = tmp_path / "collectors.lock"
    at(monkeypatch, 100.0)
    assert collectors.take_lock(path, until=10_000.0, clock=100.0)
    with collectors.one_pass(path, 50.0, wait=False, sleep=pytest.fail) as had:
        assert not had
    assert json.loads(path.read_text(encoding="utf-8"))[collectors.UNTIL] == 10_000.0


def test_the_lock_goes_even_when_the_pass_raises(tmp_path, monkeypatch):
    path = tmp_path / "collectors.lock"
    at(monkeypatch, 100.0)
    with pytest.raises(RuntimeError), collectors.one_pass(path, 50.0, wait=False) as had:
        assert had
        raise RuntimeError("boom")
    assert not path.exists()


def test_a_scheduled_pass_stands_down_while_a_run_here_is_acting(tmp_path, monkeypatch):
    """3c3e36f2: `run-here ibkr_trader sports_betting` and the scheduled `maintain` 23s
    later both ran `compose up -d` for the same collectors, and each exited 2 on the
    container name the other had just taken."""
    root = devkit_home(tmp_path, monkeypatch, {"sports_betting": RUN})
    at(monkeypatch, 10_000.0)
    assert collectors.take_lock(root / collectors.PASS_LOCK, until=12_000.0, clock=10_000.0)
    docker = FakeDocker([])
    assert collectors.main(["maintain"], docker=docker) == 0
    assert docker.calls == [], "nothing started under another pass"
    assert collectors.STOOD_DOWN in (root / collectors.ARTIFACT).read_text(encoding="utf-8")
    assert (root / collectors.PASS_LOCK).is_file(), "the holder's lock is the holder's"


def test_act_starts_what_it_is_given_and_records_its_health(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = FakeDocker([])
    report = collectors.Report()
    collectors.act([target(tmp_path)], root, docker, report, run=lambda *a, **k: None)
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert (root / collectors.HEALTH).is_file()
    assert not (root / collectors.IN_PASS).exists()


def test_a_pass_releases_the_lock_it_acted_under(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"sports_betting": RUN})
    seen = []

    class Watching(FakeDocker):
        def up(self, checkout, service):
            seen.append((root / collectors.PASS_LOCK).is_file())
            return super().up(checkout, service)

    assert collectors.main(["run-here", "sports_betting"], docker=Watching([])) == 0
    assert seen == [True]
    assert not (root / collectors.PASS_LOCK).exists()


def test_a_pass_that_only_stops_containers_writes_no_marker(tmp_path):
    path = tmp_path / "pass.json"
    with collectors.acting(path, [target(tmp_path, mode=STOP)]):
        assert not path.exists()
    with collectors.acting(path, []):
        assert not path.exists()


def test_an_assignment_the_workspace_no_longer_declares_is_amber(tmp_path, monkeypatch):
    devkit_home(tmp_path, monkeypatch, {"retired": RUN})
    rows = collectors.status_rows(docker=FakeDocker([]))
    assert (
        rows
        == [
            ("collector: retired", collectors.WARN, rows[0][2]),
        ]
        and "no longer declares" in rows[0][2]
    )


# --- the command line ----------------------------------------------------------------


def test_run_here_assigns_this_machine_and_acts_at_once(tmp_path, monkeypatch, capsys):
    root = devkit_home(tmp_path, monkeypatch)
    docker = FakeDocker([])
    assert collectors.main(["run-here", "ibkr_trader"], docker=docker) == 0
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": RUN}
    assert ("up", "ibkr_trader", "app") in docker.calls
    assert not any(call[1:] == ("sports_betting", "collector") for call in docker.calls)
    assert (root / collectors.ARTIFACT).is_file()


def test_run_here_with_no_names_takes_every_declared_collector(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch)
    collectors.main(["run-here"], docker=FakeDocker([]))
    assert config.load_assignment(root / config.ASSIGNMENT) == {
        "ibkr_trader": RUN,
        "sports_betting": RUN,
    }


def test_the_scheduled_pass_acts_on_what_run_here_recorded(tmp_path, monkeypatch):
    devkit_home(tmp_path, monkeypatch, {"sports_betting": RUN, "ibkr_trader": STOP})
    running_ibkr = box(workdir=str(tmp_path / "ibkr_trader"))
    docker = FakeDocker([running_ibkr])
    assert collectors.main(["maintain"], docker=docker) == 0
    assert ("up", "sports_betting", "collector") in docker.calls
    assert ("stop", "c1") in docker.calls


def test_a_typo_assigns_nothing_and_fails(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch)
    docker = FakeDocker([])
    assert collectors.main(["run-here", "ibkr"], docker=docker) == 2
    assert config.load_assignment(root / config.ASSIGNMENT) == {}
    assert docker.calls == []


def test_release_forgets_without_touching_docker(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = FakeDocker([])
    assert collectors.main(["release", "ibkr_trader"], docker=docker) == 0
    assert config.load_assignment(root / config.ASSIGNMENT) == {}
    assert docker.calls == []


def test_status_is_read_only(tmp_path, monkeypatch, capsys):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = FakeDocker([])
    assert collectors.main([], docker=docker) == 0
    assert docker.calls == [("ps",)]
    out = capsys.readouterr().out
    assert "ibkr_trader: assigned `run`" in out and "sports_betting: not assigned" in out
    assert not (root / collectors.HEALTH).exists()


# --- the helpers, one by one ---------------------------------------------------------


def test_same_dir_ignores_case_separators_and_a_trailing_slash():
    assert collectors.same_dir("C:\\WS\\ibkr_trader\\", Path("c:/ws/ibkr_trader"))
    assert not collectors.same_dir("C:/ws/ibkr_trader", "C:/ws/ibkr_trader2")


def test_first_line_skips_blanks_and_truncates():
    assert collectors.first_line("\n\n  reddit: stale  \nnext") == "reddit: stale"
    assert collectors.first_line("x" * 200, limit=10) == "x" * 9 + "…"
    assert collectors.first_line("") == ""


def test_check_health_keeps_the_projects_words_in_the_log(tmp_path):
    report = collectors.Report()
    record = collectors.check_health(
        target(tmp_path), ours(tmp_path), FakeDocker(health=(1, "a\nb")), report
    )
    assert record is not None and set(record.pop(collectors.FAILING_SINCE)) == {""}
    assert record == {"ok": False, "summary": "exit 1: a", "container": "c1"}
    assert "    a" in report.lines and "    b" in report.lines


def test_each_failing_job_keeps_the_time_it_was_first_seen_failing(tmp_path):
    """dcaa302c: one failed poll read exactly like a job down all day."""

    def verdict(jobs, last, clock):
        docker = FakeDocker(health=(1, f"unhealthy: {jobs}\n"))
        record = collectors.check_health(
            target(tmp_path), ours(tmp_path), docker, collectors.Report(), last, clock
        )
        assert record is not None
        return record

    first = verdict("social", {}, 1000.0)
    assert first[collectors.FAILING_SINCE] == {"social": 1000.0}
    later = verdict("reddit, social", first, 5000.0)
    assert later[collectors.FAILING_SINCE] == {"reddit": 5000.0, "social": 1000.0}
    assert verdict("reddit", later, 9000.0)[collectors.FAILING_SINCE] == {"reddit": 5000.0}
    assert collectors.failing_since(["a"], {collectors.FAILING_SINCE: "junk"}, 7.0) == {"a": 7.0}
    assert collectors.failing_since([], {"ok": True}, 7.0) == {"": 7.0}


def test_a_verdict_failing_on_name_lookups_says_since_when(tmp_path):
    """10e70909, 25193b9f: verdicts from a night without DNS. The verdict carries when it
    first said so, kept while it goes on saying so, so the pass can hold it for a grace."""
    out = "ipo_calendar  failing  ConnectError: [Errno -2] Name or service not known\n"
    docker = FakeDocker(health=(1, out))
    first = collectors.check_health(
        target(tmp_path), ours(tmp_path), docker, collectors.Report(), {}, 1000.0
    )
    assert first[collectors.UNRESOLVED_SINCE] == 1000.0
    later = collectors.check_health(
        target(tmp_path), ours(tmp_path), docker, collectors.Report(), first, 5000.0
    )
    assert later[collectors.UNRESOLVED_SINCE] == 1000.0, "kept from the first"
    other = collectors.check_health(
        target(tmp_path),
        ours(tmp_path),
        FakeDocker(health=(1, "bad key")),
        collectors.Report(),
        later,
        9000.0,
    )
    assert collectors.UNRESOLVED_SINCE not in other, "a different failure starts no grace"


def test_a_failing_verdict_carries_the_step_for_an_offline_tailnet_peer(tmp_path, monkeypatch):
    """30c7c9d5: ibkr_trader's `social` job could not reach desktop-b9fc8vp's S3 endpoint
    while that PC was off. The verdict carries what only a person can do about it, asked
    of the output; a healthy check never asks."""
    out = 'social  failing  EndpointConnectionError: "http://100.76.121.58:9000/raw"\n'
    asked: list[str] = []

    def step(text: str) -> str:
        asked.append(text)
        return "power on desktop-b9fc8vp (100.76.121.58)"

    monkeypatch.setattr(collectors.tailnet_peers, "offline_step", step)
    record = collectors.check_health(
        target(tmp_path), ours(tmp_path), FakeDocker(health=(1, out)), collectors.Report()
    )
    assert record[collectors.OFFLINE_PEER_STEP] == "power on desktop-b9fc8vp (100.76.121.58)"
    assert asked == [out]
    healthy = collectors.check_health(
        target(tmp_path), ours(tmp_path), FakeDocker(), collectors.Report()
    )
    assert collectors.OFFLINE_PEER_STEP not in healthy and asked == [out]
    monkeypatch.setattr(collectors.tailnet_peers, "offline_step", lambda _t: "")
    quiet = collectors.check_health(
        target(tmp_path), ours(tmp_path), FakeDocker(health=(1, out)), collectors.Report()
    )
    assert collectors.OFFLINE_PEER_STEP not in quiet


def test_a_failing_verdict_names_the_jobs_the_project_says_are_unhealthy(tmp_path):
    """6b140f4e: every failing ibkr_trader job was one row, "health check failing", so its
    `social` job missing boto3 read as the fixed `reddit` failure recurring. The project's
    own `unhealthy:` line names which, and the row carries it into the group's key."""
    out = (
        "health artifact: logs/scheduler-health.json (written 2026-10-04T22:16:52+00:00)\n"
        "job     status   last success\nsocial  failing  never\n\nunhealthy: social, reddit\n"
    )
    record = collectors.check_health(
        target(tmp_path), ours(tmp_path), FakeDocker(health=(1, out)), collectors.Report()
    )
    assert record["unhealthy"] == ["reddit", "social"]
    level, detail = collectors.row(target(tmp_path), [ours(tmp_path)], {"ibkr_trader": record})
    assert level == collectors.WARN
    assert detail.startswith("health check failing: reddit, social -- exit 1: health artifact")
    assert collectors.unhealthy_jobs("  Unhealthy:  prices \n") == ["prices"]
    assert collectors.unhealthy_jobs("api-sports  idle  runs 7 fail 1\n") == []


def test_keep_running_records_nothing_for_a_collector_without_a_health_command(tmp_path):
    no_health = target(tmp_path, health=())
    docker = FakeDocker()
    assert collectors.keep_running(no_health, [ours(tmp_path)], docker, collectors.Report()) is None
    assert docker.calls == [("built", "c1")], "only the redeploy's question, never a health check"


def test_keep_stopped_reports_a_stop_docker_refused(tmp_path):
    class Refusing(FakeDocker):
        def stop(self, container):
            return False, "permission denied"

    report = collectors.Report()
    collectors.keep_stopped(target(tmp_path, mode=STOP), [ours(tmp_path)], Refusing(), report)
    assert report.failures == 1 and "permission denied" in report.lines[0]


@pytest.mark.parametrize("body", [None, "{ torn", "[]", '{"p": "not a record"}'])
def test_load_health_reads_only_records(tmp_path, body):
    path = tmp_path / "health.json"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    assert collectors.load_health(path) == {}


def test_load_health_round_trips_what_the_pass_writes(tmp_path):
    path = tmp_path / "logs" / "health.json"
    collectors.write_file(path, json.dumps({"p": {"ok": True}}))
    assert collectors.load_health(path) == {"p": {"ok": True}}


def test_render_heads_the_artifact_with_the_time_and_failure_count():
    when = dt.datetime(2026, 9, 29, 4, 15)
    text = collectors.render(["a", "b"], 1, when)
    assert text == "# collectors 2026-09-29T04:15:00 -- 1 failure(s)\na\nb\n"


def test_a_failed_pass_ends_on_its_cause_not_on_a_healthy_line():
    """f783d741: `log-wrap.py` filed `sports_betting: healthy`, the run's last line, as
    the cause of a pass some earlier line had failed. The first failure is repeated last
    as an `error:` line, which is what `log-wrap.cause_said` reads."""
    report = collectors.Report()
    report.fail("ibkr_trader: could not start `app` -- boom")
    report.fail("social-scraper: second")
    report.say("sports_betting: healthy")
    text = collectors.render(report.lines, report.failures, dt.datetime(2026, 10, 8), report.cause)
    assert text.splitlines()[-1] == "error: ibkr_trader: could not start `app` -- boom"
    wrap = load_script("scripts/log-wrap.py")
    assert wrap.cause_said(text) == "error: ibkr_trader: could not start `app` -- boom"
    clean = collectors.Report()
    clean.say("sports_betting: healthy")
    assert "error:" not in collectors.render(clean.lines, 0, dt.datetime(2026, 10, 8), clean.cause)


def test_parse_args_defaults_to_read_only_status():
    args = collectors.parse_args([])
    assert (args.mode, args.projects) == ("status", [])
    assert collectors.parse_args(["run-here", "a", "b"]).projects == ["a", "b"]


def test_the_pickers_joined_spellings_are_no_longer_modes():
    """`<mode>:<project>` and the `none` row were a VS Code picker's; with the task layer
    gone they are usage errors, never a silent no-op or a guessed split."""
    for argv in (["release:sports_betting"], ["none"]):
        with pytest.raises(SystemExit) as exc:
            collectors.parse_args(argv)
        assert exc.value.code == 2


def test_reassign_refuses_a_typo_without_writing(tmp_path):
    report = collectors.Report()
    args = collectors.parse_args(["stop-here", "nope"])
    assert collectors.reassign(args, tmp_path, [config.Collector("a", "s")], report) is None
    assert report.failures == 1 and not (tmp_path / config.ASSIGNMENT).exists()


def test_run_here_refuses_a_collector_kept_to_another_pc(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors.handoff, "this_host", lambda: "pc-b")
    kept = [config.Collector("a", "s", host="pc-a"), config.Collector("b", "s")]
    report = collectors.Report()
    named = collectors.parse_args(["run-here", "a"])
    assert collectors.reassign(named, tmp_path, kept, report) is None
    assert "a runs only on pc-a" in report.lines[0]
    assert report.failures == 1 and not (tmp_path / config.ASSIGNMENT).exists()
    # Taking "all of them" takes the ones this PC may run, and stopping is always allowed.
    everything = collectors.parse_args(["run-here"])
    assert collectors.reassign(everything, tmp_path, kept, report) == {"b": RUN}
    stop = collectors.parse_args(["stop-here", "a"])
    assert collectors.reassign(stop, tmp_path, kept, report) == {"a": STOP, "b": RUN}


def test_run_here_takes_a_collector_kept_to_this_pc(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors.handoff, "this_host", lambda: "pc-a")
    args = collectors.parse_args(["run-here", "a"])
    kept = [config.Collector("a", "s", host="pc-a")]
    assert collectors.reassign(args, tmp_path, kept, collectors.Report()) == {"a": RUN}


def test_status_names_an_engine_it_could_not_ask(tmp_path):
    chosen = [target(tmp_path)]
    report = collectors.Report()
    collectors.status([chosen[0].collector], chosen, FakeDocker(None), report)
    assert report.lines == ["ibkr_trader: assigned `run` -- `app` docker not answering"]


def test_status_reports_the_services_own_age_not_a_one_off_runs(tmp_path):
    """2026-10-13: "`app` Up 3 minutes" was a refetch's age; `app-1` was up 16 hours."""
    chosen = [target(tmp_path)]
    containers = [one_off(str(tmp_path / "ibkr_trader")), ours(tmp_path, status="Up 16 hours")]
    report = collectors.Report()
    collectors.status([chosen[0].collector], chosen, FakeDocker(containers), report)
    assert report.lines == ["ibkr_trader: assigned `run` -- `app` Up 16 hours"]


def test_status_says_which_machine_holds_a_failover_collectors_claim(tmp_path):
    """2026-12-18, desktop-b9fc8vp: `status` read "assigned `run` -- `collector` Exited
    (137)" while `maintain` said desktop-900mt6f ran it, so a standing-by PC read as a
    collector that had died."""
    shared = collectors.Target(
        config.Collector("sports_betting", "collector", failover=True),
        RUN,
        tmp_path / "sports_betting",
    )
    lease = collectors.lease
    record = {"sports_betting": {lease.HELD: False, lease.HOLDER: "pc-b", lease.AT: 0.0}}
    lease.save(tmp_path / lease.RECORD, record)
    report = collectors.Report()
    collectors.status([shared.collector], [shared], FakeDocker([]), report, tmp_path)
    held = {"sports_betting": {lease.HELD: True, lease.HOLDER: "here", lease.AT: 0.0}}
    no_claim_yet = collectors.container_line(shared, [], {})
    assert [*report.lines, collectors.container_line(shared, [], held), no_claim_yet] == [
        "sports_betting: assigned `run` -- `collector` no container"
        " -- pc-b runs it -- standing by here",
        "sports_betting: assigned `run` -- `collector` no container"
        " -- this machine holds the claim",
        "sports_betting: assigned `run` -- `collector` no container",
    ]


def test_container_line_names_no_claim_without_failover_or_off_run(tmp_path):
    plain = target(tmp_path)
    stopped = collectors.Target(
        config.Collector("sports_betting", "collector", failover=True), STOP, tmp_path / "sb"
    )
    lease = collectors.lease
    record = {lease.HELD: False, lease.HOLDER: "pc-b", lease.AT: 0.0}
    claims = {"ibkr_trader": record, "sports_betting": record}
    assert [collectors.container_line(t, None, claims) for t in (plain, stopped)] == [
        "ibkr_trader: assigned `run` -- `app` docker not answering",
        "sports_betting: assigned `stop` -- `collector` docker not answering",
    ]


def test_status_with_nothing_declared_says_where_to_declare_it():
    report = collectors.Report()
    collectors.status([], [], FakeDocker(), report)
    assert config.SETTING in report.lines[0]


def test_status_reads_the_mode_off_the_targets_and_skips_the_unassigned(tmp_path):
    stopped = target(tmp_path, mode=STOP)
    other = config.Collector("sports_betting", "collector")
    report = collectors.Report()
    collectors.status([stopped.collector, other], [stopped], FakeDocker([]), report)
    assert report.lines == [
        "ibkr_trader: assigned `stop` -- `app` no container",
        "sports_betting: not assigned on this machine (hands off)",
    ]


def test_apply_verb_hands_back_only_what_it_assigned(tmp_path):
    declared = [config.Collector("a", "s"), config.Collector("b", "s")]
    report = collectors.Report()
    args = collectors.parse_args(["stop-here", "a"])
    assert collectors.apply_verb(args, tmp_path, declared, lambda argv: 0 / 0, report) == {
        "a": STOP
    }
    released = collectors.parse_args(["release", "a"])
    assert collectors.apply_verb(released, tmp_path, declared, lambda argv: 0 / 0, report) is None
    assert config.load_assignment(tmp_path / config.ASSIGNMENT) == {}


def test_apply_verb_on_a_typo_is_nothing_to_act_on_and_a_failure(tmp_path):
    report = collectors.Report()
    args = collectors.parse_args(["run-here", "nope"])
    assert collectors.apply_verb(args, tmp_path, [config.Collector("a", "s")], None, report) is None
    assert report.failures == 1


# --- a scheduled collector -------------------------------------------------------------

SCHEDULED = {
    "ibkr_trader": {"service": "app", "health": ["h"]},
    "social-scraper": {"command": ["uv", "run", "social-scraper", "scrape"], "minutes": 30},
}


class FakeSchtasks:
    """Nothing registered until `/Create`; records every call."""

    def __init__(self, registered=False):
        self.registered = registered
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "whoami":
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[1] == "/Query":
            code = 0 if self.registered else 1
            body = "<Exec><Command>x</Command></Exec>" if code == 0 else ""
            return subprocess.CompletedProcess(argv, code, body, "")
        if argv[1] == "/Create":
            self.registered = True
        if argv[1] == "/Delete":
            self.registered = False
        return subprocess.CompletedProcess(argv, 0, "", "")

    def verbs(self):
        return [argv[1] for argv in self.calls if argv[0] == "schtasks"]


def scraper_home(tmp_path, monkeypatch, assignment=None):
    root = devkit_home(tmp_path, monkeypatch, assignment, SCHEDULED)
    (tmp_path / "social-scraper" / ".git").mkdir(parents=True)
    monkeypatch.setattr(collectors.collector_tasks, "interpreter", lambda: r"C:\py\pythonw.exe")
    return root


def test_run_here_registers_a_scheduled_collectors_task_and_asks_docker_nothing(
    tmp_path, monkeypatch
):
    scraper_home(tmp_path, monkeypatch)
    docker, schtasks = FakeDocker([]), FakeSchtasks()
    assert collectors.main(["run-here", "social-scraper"], docker=docker, run=schtasks) == 0
    assert "/Create" in schtasks.verbs()
    assert docker.calls == []


def test_stop_here_removes_a_scheduled_collectors_task(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    schtasks = FakeSchtasks(registered=True)
    assert collectors.main(["stop-here", "social-scraper"], run=schtasks) == 0
    assert "/Delete" in schtasks.verbs()


def test_release_removes_a_scheduled_collectors_task_too(tmp_path, monkeypatch):
    """Unlike a container, the task exists only because this job registered it; left
    behind, it would fire with nobody assigned."""
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    schtasks = FakeSchtasks(registered=True)
    assert collectors.main(["release", "social-scraper"], run=schtasks) == 0
    assert "/Delete" in schtasks.verbs()
    assert config.load_assignment(root / config.ASSIGNMENT) == {}


def test_the_pass_keeps_both_kinds(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN, "ibkr_trader": RUN})
    docker, schtasks = FakeDocker([]), FakeSchtasks()
    assert collectors.main(["maintain"], docker=docker, run=schtasks) == 0
    assert "/Create" in schtasks.verbs()
    assert ("up", "ibkr_trader", "app") in docker.calls


def test_status_reports_a_scheduled_collector_without_registering_it(tmp_path, monkeypatch, capsys):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    docker, schtasks = FakeDocker([]), FakeSchtasks()
    assert collectors.main([], docker=docker, run=schtasks) == 0
    assert "/Create" not in schtasks.verbs() and docker.calls == []
    assert "social-scraper: assigned `run` --" in capsys.readouterr().out


def test_fire_runs_the_command_and_exits_with_its_code(tmp_path, monkeypatch):
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    seen = []

    def spawner(argv, cwd, timeout, env=None):
        seen.append((list(argv), Path(cwd).name))
        return 4, "x: challenge page"

    assert collectors.main(["fire", "social-scraper"], spawner=spawner) == 4
    assert seen[0][1] == "social-scraper"
    log = (root / "logs" / "collector-social-scraper.log").read_text(encoding="utf-8")
    assert "exit 4" in log and "x: challenge page" in log
    assert not (root / collectors.ARTIFACT).exists(), "the pass's log is not the fire's"


@pytest.mark.parametrize("argv", [["fire", "social-scraper"], ["maintain"]])
def test_every_run_can_find_docker_before_it_asks_anything(tmp_path, monkeypatch, argv):
    """7c00ca1a: a run begun while Docker Desktop's installer has its bin directory off the
    machine PATH keeps that PATH for its whole life, and no retry of `docker` could work."""
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN, "ibkr_trader": RUN})
    order = []
    monkeypatch.setattr(
        collectors.collector_tasks, "keep_docker_on_path", lambda: order.append("path")
    )

    def spawner(argv, cwd, timeout, env=None):
        order.append("docker")
        return 0, ""

    class Docker(FakeDocker):
        def ps(self):
            order.append("docker")
            return super().ps()

    collectors.main(argv, docker=Docker([]), run=FakeSchtasks(), spawner=spawner)
    assert order[0] == "path" and "docker" in order


def test_fire_on_a_machine_not_assigned_runs_nothing(tmp_path, monkeypatch):
    """A task the pass has not deleted yet must not become a second writer."""
    scraper_home(tmp_path, monkeypatch, {"social-scraper": STOP})

    def spawner(argv, cwd, timeout, env=None):
        raise AssertionError("ran on a machine set to stop it")

    assert collectors.main(["fire", "social-scraper"], spawner=spawner) == 0


def test_a_fire_never_starts_a_docker_another_job_is_keeping_stopped(tmp_path, monkeypatch):
    """Its `compose up` would start Docker under the upgrade, or fail on the lack of it."""
    monkeypatch.setitem(SCHEDULED["social-scraper"], "needs", ["db"])
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    ran = []

    def spawner(argv, cwd, timeout, env=None):
        ran.append(list(argv))
        return 0, ""

    until = collectors._clock() + 3600
    collectors.docker_hold.hold(root / "logs", "machine-apps.py stopped it", until)
    assert collectors.main(["fire", "social-scraper"], spawner=spawner) == 0
    log = (root / "logs" / "collector-social-scraper.log").read_text(encoding="utf-8")
    assert ran == [] and "machine-apps.py stopped it -- nothing run" in log
    collectors.docker_hold.release(root / "logs")
    assert collectors.main(["fire", "social-scraper"], spawner=spawner) == 0
    assert ran


def test_fire_names_an_undeclared_collector(tmp_path, monkeypatch):
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    assert collectors.main(["fire", "ibkr_trader"]) == 2
    log = (root / "logs" / "collector-ibkr_trader.log").read_text(encoding="utf-8")
    assert "declares no scheduled collector" in log


def test_fire_takes_exactly_one_name(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch)
    assert collectors.main(["fire"]) == 2


class Running(FakeSchtasks):
    """A scheduler whose `/FO CSV` status says the task is mid-run."""

    def __call__(self, argv):
        argv = list(argv)
        if argv[:2] == ["schtasks", "/Query"] and "CSV" in argv:
            self.calls.append(argv)
            row = '"\\social-scraper","10/2/2026 3:00:00 PM","Running"\n'
            return subprocess.CompletedProcess(argv, 0, row, "")
        return super().__call__(argv)


def test_run_once_runs_by_hand_whatever_this_machine_is_set_to(tmp_path, monkeypatch, capsys):
    """Its first run comes before `run-here`, which is the case the task exists for."""
    scraper_home(tmp_path, monkeypatch)
    seen = []

    def streamer(argv, cwd):
        seen.append((list(argv)[1:], Path(cwd).name))
        return 0

    assert (
        collectors.main(["run-once", "social-scraper"], run=FakeSchtasks(), streamer=streamer) == 0
    )
    assert seen == [(["run", "social-scraper", "scrape"], "social-scraper")]
    assert "social-scraper exited 0" in capsys.readouterr().out


def test_run_once_is_refused_while_the_scheduled_run_is_going(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})

    def streamer(argv, cwd):
        raise AssertionError("a second run on one browser profile")

    assert collectors.main(["run-once", "social-scraper"], run=Running(), streamer=streamer) == 2


def test_run_once_names_a_collector_that_is_not_scheduled(tmp_path, monkeypatch, capsys):
    scraper_home(tmp_path, monkeypatch)
    assert collectors.main(["run-once", "ibkr_trader"], run=FakeSchtasks()) == 2
    assert "declares no scheduled collector" in capsys.readouterr().out


def test_the_scheduled_tasks_the_tray_asks_about_are_the_ones_run_here(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN, "ibkr_trader": RUN})
    assert collectors.scheduled_tasks() == {"social-scraper": "logs/collector-social-scraper.log"}


def test_a_scheduled_collector_this_machine_runs_is_not_a_container_row(tmp_path, monkeypatch):
    """Its row is the scheduler's (`devkit_dashboard.jobs_view`); asking docker
    about it would report a container that was never meant to exist."""
    scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    docker = FakeDocker([])
    assert collectors.status_rows(docker=docker) == []
    assert docker.calls == []


def test_a_scheduled_collector_set_to_stop_is_a_green_row(tmp_path, monkeypatch):
    scraper_home(tmp_path, monkeypatch, {"social-scraper": STOP})
    assert collectors.status_rows(docker=FakeDocker([])) == [
        ("collector: social-scraper", collectors.OK, "off on this machine (by choice)")
    ]


# --- the scheduled half, called directly ------------------------------------------------

SCRAPER = config.Collector("social-scraper", command=("uv", "run"), minutes=30)
PYTHONW = r"C:\py\pythonw.exe"


def test_assigned_is_what_is_declared_and_what_this_machine_was_told(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    declared, chosen = collectors.assigned(root)
    assert sorted(c.project for c in declared) == ["ibkr_trader", "sports_betting"]
    assert [(t.collector.project, t.mode) for t in chosen] == [("ibkr_trader", STOP)]
    assert chosen[0].checkout == tmp_path / "ibkr_trader"


def test_assigned_reads_no_workspace_on_a_machine_assigned_nothing(tmp_path, monkeypatch):
    root = devkit_home(tmp_path, monkeypatch)
    monkeypatch.setattr(collectors.config, "declared", lambda base: 0 / 0)
    assert collectors.assigned(root) == ([], [])


def test_maintain_scheduled_registers_on_run_and_removes_on_stop(tmp_path):
    schtasks, report = FakeSchtasks(), collectors.Report()
    here = collectors.Target(SCRAPER, RUN, tmp_path / "social-scraper")
    collectors.maintain_scheduled([here], tmp_path, report, schtasks, python=PYTHONW)
    assert schtasks.verbs()[-1] == "/Create"
    elsewhere = collectors.Target(SCRAPER, STOP, tmp_path / "social-scraper")
    collectors.maintain_scheduled([elsewhere], tmp_path, report, schtasks, python=PYTHONW)
    assert schtasks.verbs()[-1] == "/Delete"
    assert report.failures == 0


def test_maintain_scheduled_with_nothing_to_keep_asks_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors.collector_tasks, "interpreter", lambda: 0 / 0)
    collectors.maintain_scheduled([], tmp_path, collectors.Report(), lambda argv: 0 / 0)


def test_fire_logs_under_its_own_name_and_returns_the_commands_code(tmp_path, monkeypatch):
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    when = dt.datetime(2026, 10, 2, 15, 0)
    envs = []
    code = collectors.fire(
        "social-scraper",
        root,
        when,
        lambda argv, cwd, timeout, env=None: envs.append(env) or (3, "blocked"),
    )
    assert code == 3
    fired_at = collectors.collector_tasks.FIRED_AT
    assert envs[-1][fired_at] == collectors.collector_tasks.fired_env(when)[fired_at], (
        "the pass's own moment"
    )
    log = (root / "logs" / "collector-social-scraper.log").read_text(encoding="utf-8")
    assert log.startswith("# collector social-scraper 2026-10-02T15:00:00 -- exit 3")


def test_fire_keeps_a_passing_run_the_next_fire_overwrites(tmp_path, monkeypatch):
    """ba74527c: a run that exited 0 on a rate-limit notice was overwritten by the next
    fire, whose failure that notice explained, and nothing kept it."""
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    first, second = dt.datetime(2026, 10, 23, 13, 0), dt.datetime(2026, 10, 23, 13, 30)
    collectors.fire("social-scraper", root, first, lambda *a, **k: (0, "notice: rate limited"))
    collectors.fire("social-scraper", root, second, lambda *a, **k: (1, "failed"))
    kept = root / "logs" / collectors.collector_tasks.RUNS_DIR
    earlier = (kept / "social-scraper-20261023-130000.log").read_text(encoding="utf-8")
    assert "notice: rate limited" in earlier
    assert (kept / "social-scraper-20261023-133000.log").exists()


def test_fire_records_when_its_run_began_before_the_command_runs(tmp_path, monkeypatch):
    """4933b284: a run still going when the next fire was skipped had written nothing,
    since the log is written at the end, so the pass judged it by the skipped fire's
    time and called a run begun before its fix merged a fix that did not hold."""
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    when = dt.datetime(2026, 10, 9, 16, 30)
    marker = root / collectors.collector_tasks.start_path("social-scraper")
    seen = []

    def spawner(argv, cwd, timeout, env=None):
        seen.append(collectors.collector_tasks.started_at(marker))
        return 0, "ok"

    assert collectors.fire("social-scraper", root, when, spawner) == 0
    assert seen == [when], "recorded before the command ran, as the scheduler's local time"


def test_a_fire_that_runs_nothing_records_no_start(tmp_path, monkeypatch):
    root = scraper_home(tmp_path, monkeypatch, {"social-scraper": STOP})
    collectors.fire("social-scraper", root, dt.datetime(2026, 10, 9, 16, 30), lambda *a, **k: 0 / 0)
    assert not (root / collectors.collector_tasks.start_path("social-scraper")).exists()


def test_run_once_streams_the_command_and_returns_its_code(tmp_path, monkeypatch, capsys):
    root = scraper_home(tmp_path, monkeypatch)
    assert collectors.run_once("social-scraper", root, FakeSchtasks(), lambda argv, cwd: 5) == 5
    assert "social-scraper exited 5" in capsys.readouterr().out


def test_single_takes_exactly_one_name_and_dispatches_on_the_verb(tmp_path, monkeypatch, capsys):
    root = scraper_home(tmp_path, monkeypatch)
    when = dt.datetime(2026, 10, 2, 15, 0)
    two = collectors.parse_args(["fire", "a", "b"])
    assert collectors.single(two, root, when, FakeSchtasks(), None, None) == 2
    assert "exactly one collector name" in capsys.readouterr().err
    once = collectors.parse_args(["run-once", "social-scraper"])
    assert collectors.single(once, root, when, FakeSchtasks(), None, lambda argv, cwd: 7) == 7


# --- the pass lock, as a move holds it -----------------------------------------------------


def test_a_lock_a_move_takes_names_the_move_and_its_collectors(tmp_path):
    path = tmp_path / "collectors.lock"
    extra = {collectors.HOLDER: "`collectors.py move` to b", collectors.PROJECTS: ["ibkr_trader"]}
    assert collectors.take_lock(path, until=200.0, clock=100.0, extra=extra)
    assert collectors.move_holding(path, 150.0) == {"ibkr_trader": "`collectors.py move` to b"}
    assert collectors.move_holding(path, 200.0) == {}, "a killed move's lock speaks for nothing"


@pytest.mark.parametrize(
    "body",
    [
        None,
        '{"started_at": 100, "until": 200}',  # a pass's: `IN_PASS` speaks for it
        '{"started_at": 100, "until": 200, "holder": "m", "projects": "ibkr_trader"}',
        '{"started_at": 100, "until": 200, "holder": 3, "projects": ["ibkr_trader"]}',
    ],
)
def test_only_a_live_moves_lock_holds_a_collector(tmp_path, body):
    path = tmp_path / "collectors.lock"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    assert collectors.move_holding(path, 150.0) == {}


def test_one_pass_writes_what_it_is_given_into_the_lock(tmp_path, monkeypatch):
    at(monkeypatch, 100.0)
    path = tmp_path / "collectors.lock"
    with collectors.one_pass(path, 50.0, wait=False, extra={collectors.HOLDER: "x"}) as had:
        record = json.loads(path.read_text(encoding="utf-8"))
    assert had and record == {"holder": "x", "started_at": 100.0, "until": 150.0}


def test_a_maintain_pass_holds_the_lock_long_enough_to_restore_a_handoff(tmp_path, monkeypatch):
    """A lock past its `until` is broken, and a second pass would start a second restore."""
    ibkr = config.Collector("ibkr_trader", "app", handoff=("uv",))
    sports = config.Collector("sports_betting", "collector")
    scraper = config.Collector("social-scraper", command=("uv",), minutes=30)
    every = [ibkr, sports, scraper]
    base = collectors.PS_TIMEOUT
    assert collectors.pass_bound(every, {}, picks_up=False) == base + collectors.TARGET_BOUND
    assert collectors.pass_bound(every, {"sports_betting": RUN}, picks_up=True) == (
        base + 2 * collectors.TARGET_BOUND + collectors.PICKUP_BOUND + 120
    ), "a hands-off collector it may take over is a target as well"
    assert collectors.pass_bound(every, {"ibkr_trader": STOP}, picks_up=True) == (
        base + collectors.TARGET_BOUND + collectors.PICKUP_BOUND + 120
    )
    assert collectors.pass_bound(every, {"ibkr_trader": RUN}, picks_up=True) == (
        base + collectors.TARGET_BOUND
    ), "one it runs is never taken over"


def test_the_pass_lock_a_maintain_takes_covers_the_restore_it_may_run(tmp_path, monkeypatch):
    root = devkit_home(
        tmp_path,
        monkeypatch,
        {"ibkr_trader": STOP},
        {"ibkr_trader": {"service": "app", "handoff": ["uv"]}},
    )
    at(monkeypatch, 1_000.0)
    seen = []

    class Watching(collectors.handoff.Handoff):
        def run(self, command, cwd, timeout, echo=False):
            seen.append(json.loads((root / collectors.PASS_LOCK).read_text(encoding="utf-8")))
            return collectors.handoff.Said(0)

    collectors.main(["maintain"], docker=FakeDocker([]), handoffs=Watching())
    assert seen and seen[0][collectors.UNTIL] - 1_000.0 >= collectors.PICKUP_BOUND


# --- move: handing a collector to another machine ------------------------------------------

HANDOFF = ["uv", "run", "--extra", "archive", "python", "scripts/handoff.py"]
THIS, OTHER = "desktop-b9fc8vp", "desktop-ml5f3pj"
Said = collectors.handoff.Said
MARKER = json.dumps({"state": "pending", "from": OTHER, "to": THIS})


# A module loaded by path is opaque to mypy, so its class is a base only through `Any`.
HandoffBase: Any = collectors.handoff.Handoff


class FakeHandoff(HandoffBase):
    """The project's handoff command; logs into `log`, which a test shares with docker's
    calls when the order between the two is the property."""

    def __init__(self, log=None, export=None, pending=None, restore=None):
        self.log = [] if log is None else log
        self.answers = {
            verb: Said(0) if answer is None else answer
            for verb, answer in (("export", export), ("pending", pending), ("import", restore))
        }

    def run(self, command, cwd, timeout, echo=False):
        assert list(command[: len(HANDOFF)]) == HANDOFF
        verb, flags = command[len(HANDOFF)], tuple(command[len(HANDOFF) + 1 :])
        self.log.append(("handoff", verb, flags, Path(cwd).name, timeout, echo))
        answer = self.answers[verb]
        return answer(flags) if callable(answer) else answer


class Moving(FakeDocker):
    """A docker whose `stop` stops the container, so a later `ps` says so."""

    def stop(self, container):
        self.containers = [
            dataclasses.replace(c, state="exited", status="Exited (0)")
            if c.id == container.id
            else c
            for c in self.containers
        ]
        return super().stop(container)


def handoff_home(tmp_path, monkeypatch, assignment=None):
    monkeypatch.setenv("DEVKIT_HOST", THIS.upper())
    return devkit_home(
        tmp_path,
        monkeypatch,
        assignment,
        {
            "ibkr_trader": {"service": "app", "health": ["h"], "handoff": HANDOFF},
            "sports_betting": {"service": "collector"},
        },
    )


def project(tmp_path, cid, service, state="running", name="ibkr_trader"):
    return box(service, state, str(tmp_path / name), cid)


def stack(tmp_path):
    return [
        project(tmp_path, "c1", "app"),
        project(tmp_path, "c2", "db"),
        project(tmp_path, "c3", "collector", name="sports_betting"),
    ]


def artifact(root):
    return (root / collectors.ARTIFACT).read_text(encoding="utf-8")


def test_move_stops_exports_then_assigns_stop_and_stops_the_rest_in_that_order(
    tmp_path, monkeypatch
):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN, "sports_betting": RUN})
    at(monkeypatch, 5_000.0)
    assignments = []

    class Watching(Moving):
        def stop(self, container):
            assignments.append(config.load_assignment(root / config.ASSIGNMENT)["ibkr_trader"])
            return super().stop(container)

    docker = Watching(stack(tmp_path))
    handoffs = FakeHandoff(docker.calls)
    assert (
        collectors.main(["move", "ibkr_trader", "--to", OTHER.upper()], docker, handoffs=handoffs)
        == 0
    )
    assert docker.calls == [
        ("ps",),
        ("stop", "c1"),
        (
            "handoff",
            "export",
            ("--from", THIS, "--to", OTHER),
            "ibkr_trader",
            collectors.handoff.EXPORT_TIMEOUT,
            True,
        ),
        ("ps",),
        ("stop", "c2"),
    ], "the db goes only after the export, and sports_betting is never touched"
    assert assignments == [RUN, STOP]
    assert config.load_assignment(root / config.ASSIGNMENT) == {
        "ibkr_trader": STOP,
        "sports_betting": RUN,
    }
    sent = collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING)
    assert sent == {"ibkr_trader": {"to": OTHER, "at": 5_000.0}}
    assert f"handed off to {OTHER}" in artifact(root)
    assert not (root / collectors.PASS_LOCK).exists()


def test_move_holds_the_pass_lock_for_the_whole_export(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    at(monkeypatch, 5_000.0)
    during = []

    def export(flags):
        lock = root / collectors.PASS_LOCK
        during.append(collectors.move_holding(lock, 5_000.0))
        during.append(json.loads(lock.read_text(encoding="utf-8"))[collectors.UNTIL])
        pass_docker = FakeDocker([project(tmp_path, "c1", "app", "exited")])
        collectors.main(["maintain"], docker=pass_docker)
        during.append(pass_docker.calls)
        return Said(0)

    docker = Moving(stack(tmp_path))
    collectors.main(
        ["move", "ibkr_trader", "--to", OTHER], docker, handoffs=FakeHandoff(export=export)
    )
    assert during[0] == {"ibkr_trader": f"`collectors.py move` to {OTHER}"}
    assert during[1] == 5_000.0 + collectors.MOVE_BOUND
    assert during[2] == [], "the scheduled pass stands down rather than restart it mid-dump"
    assert collectors.STOOD_DOWN not in artifact(root), "the move's own artifact is last"


def test_move_waits_for_a_pass_acting_now(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    at(monkeypatch, 1_000.0)
    lock = root / collectors.PASS_LOCK
    assert collectors.take_lock(lock, until=1_000.0 + 60, clock=1_000.0)
    waited = []

    def sleep(seconds):
        waited.append(seconds)
        lock.unlink()

    monkeypatch.setattr(collectors, "one_pass", functools.partial(collectors.one_pass, sleep=sleep))
    docker = Moving(stack(tmp_path))
    assert (
        collectors.main(["move", "ibkr_trader", "--to", OTHER], docker, handoffs=FakeHandoff()) == 0
    )
    assert waited == [collectors.LOCK_POLL] and ("stop", "c1") in docker.calls


def test_a_failed_export_starts_the_service_again_and_leaves_the_assignment(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = Moving(stack(tmp_path))
    handoffs = FakeHandoff(docker.calls, export=Said(1, "", "upload failed: 403"))
    assert collectors.main(["move", "ibkr_trader", "--to", OTHER], docker, handoffs=handoffs) == 2
    assert [c[0] for c in docker.calls] == ["ps", "stop", "handoff", "up"]
    assert docker.calls[-1] == ("up", "ibkr_trader", "app")
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": RUN}
    assert collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING) == {}
    text = artifact(root)
    assert "export failed (exit 1: upload failed: 403)" in text
    assert str(Path("logs/handoff.json")) in text and "`app` is started again" in text


def test_a_failed_export_whose_restart_fails_says_both(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = Moving(stack(tmp_path), up_ok=False)
    collectors.main(
        ["move", "ibkr_trader", "--to", OTHER], docker, handoffs=FakeHandoff(export=Said(124))
    )
    assert "could NOT be started again (Error response from daemon: no space)" in artifact(root)


def test_move_exports_nothing_when_the_service_cannot_be_stopped(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    handoffs = FakeHandoff()
    assert (
        collectors.main(["move", "ibkr_trader", "--to", OTHER], FakeDocker(None), handoffs=handoffs)
        == 2
    )
    assert handoffs.log == []
    assert "docker is not answering" in artifact(root)


def test_move_of_a_collector_already_stopped_exports_without_stopping_it(tmp_path, monkeypatch):
    handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    docker = Moving([project(tmp_path, "c1", "app", "exited"), project(tmp_path, "c2", "db")])
    handoffs = FakeHandoff(docker.calls)
    assert collectors.main(["move", "ibkr_trader", "--to", OTHER], docker, handoffs=handoffs) == 0
    assert [c[:2] for c in docker.calls] == [
        ("ps",),
        ("handoff", "export"),
        ("ps",),
        ("stop", "c2"),
    ]


def test_a_move_whose_rest_cannot_be_stopped_is_handed_off_and_still_fails(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})

    class Silenced(Moving):
        def ps(self):
            asked = sum(call == ("ps",) for call in self.calls)
            answer = super().ps()
            return answer if asked == 0 else None

    assert (
        collectors.main(
            ["move", "ibkr_trader", "--to", OTHER],
            Silenced(stack(tmp_path)),
            handoffs=FakeHandoff(),
        )
        == 2
    )
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": STOP}
    assert "handed off, but docker did not answer" in artifact(root)


@pytest.mark.parametrize(
    ("assignment", "argv", "words"),
    [
        ({"ibkr_trader": STOP}, ["ibkr_trader", "--to", OTHER], "not set to run it (`stop`)"),
        ({}, ["ibkr_trader", "--to", OTHER], "not set to run it (hands off)"),
        (
            {"sports_betting": RUN},
            ["sports_betting", "--to", OTHER],
            "`collectors.py stop-here sports_betting` here",
        ),
        ({"ibkr_trader": RUN}, ["ibkr_trader", "--to", THIS.upper()], "names this machine"),
        (
            {"ibkr_trader": RUN},
            ["ibkr_trader", "--to", f"{THIS}.tail1.ts.net"],
            "names this machine",
        ),
        ({"ibkr_trader": RUN}, ["ibkr_trader"], "needs `--to HOST`"),
        ({"ibkr_trader": RUN}, ["--to", OTHER], "by name"),
        ({"ibkr_trader": RUN}, ["ibkr", "--to", OTHER], "not declared"),
    ],
)
def test_a_move_that_cannot_happen_is_refused_and_touches_nothing(
    tmp_path, monkeypatch, assignment, argv, words
):
    root = handoff_home(tmp_path, monkeypatch, assignment)
    docker, handoffs = FakeDocker(stack(tmp_path)), FakeHandoff()
    assert collectors.main(["move", *argv], docker, handoffs=handoffs) == 2
    assert docker.calls == [] and handoffs.log == []
    assert config.load_assignment(root / config.ASSIGNMENT) == assignment
    assert words in artifact(root)


def test_a_collector_without_a_handoff_is_told_how_to_move_by_hand(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"sports_betting": RUN})
    collectors.main(
        ["move", "sports_betting", "--to", OTHER], FakeDocker([]), handoffs=FakeHandoff()
    )
    assert "then `collectors.py run-here sports_betting` there" in artifact(root)


def test_a_move_without_a_checkout_is_refused(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    (tmp_path / "ibkr_trader" / ".git").rmdir()
    assert (
        collectors.main(
            ["move", "ibkr_trader", "--to", OTHER], FakeDocker([]), handoffs=FakeHandoff()
        )
        == 2
    )
    assert "no checkout at" in artifact(root)


def test_a_move_that_never_gets_the_lock_moves_nothing(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN}, FakeDocker(stack(tmp_path)))

    @contextlib.contextmanager
    def never(*_args, **_kwargs):
        yield False

    monkeypatch.setattr(collectors, "one_pass", never)
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    collectors.move_one(ibkr, OTHER, here)
    assert here.docker.calls == [] and here.handoffs.log == []
    assert here.report.cause == f"ibkr_trader: not moved -- {collectors.STOOD_DOWN}"


def test_to_belongs_to_move_alone():
    with pytest.raises(SystemExit):
        collectors.parse_args(["run-here", "ibkr_trader", "--to", OTHER])
    assert collectors.parse_args(["move", "ibkr_trader", "--to", OTHER]).to == OTHER


# --- the pass: taking over a handoff, and following one sent ----------------------------


@pytest.mark.parametrize("assignment", [{"ibkr_trader": STOP}, {}])
def test_a_pass_takes_over_a_handoff_addressed_here_and_starts_it(
    tmp_path, monkeypatch, assignment
):
    """Hands off as well as `stop`: a marker addressed to this machine by name is as
    explicit as `run-here` typed here."""
    root = handoff_home(tmp_path, monkeypatch, assignment)
    at(monkeypatch, 1_000.0)
    docker = FakeDocker([project(tmp_path, "c2", "db")])
    seen = []

    def restore(flags):
        lock = json.loads((root / collectors.PASS_LOCK).read_text(encoding="utf-8"))
        seen.append(lock[collectors.UNTIL] - 1_000.0 >= collectors.PICKUP_BOUND)
        return Said(0)

    handoffs = FakeHandoff(docker.calls, pending=Said(0, MARKER + "\n"), restore=restore)
    assert collectors.main(["maintain"], docker=docker, handoffs=handoffs) == 0
    steps = [c[:2] for c in docker.calls]
    assert steps[:3] == [("handoff", "pending"), ("ps",), ("handoff", "import")]
    assert docker.calls[0][2] == ("--host", THIS) and docker.calls[2][2] == ("--host", THIS)
    assert docker.calls[2][4] == collectors.handoff.IMPORT_TIMEOUT
    assert ("up", "ibkr_trader", "app") in docker.calls, "started this pass, as run-here would"
    assert seen == [True], "under a lock no takeover can break mid-restore"
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": RUN}
    health = collectors.load_health(root / collectors.HEALTH)
    assert collectors.STARTED_AT in health["ibkr_trader"], "settles like any start"
    assert f"taken over from {OTHER}" in artifact(root)


def test_the_import_runs_only_once_the_service_is_stopped_here(tmp_path, monkeypatch):
    handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    docker = Moving([project(tmp_path, "c1", "app")])
    handoffs = FakeHandoff(docker.calls, pending=Said(0, MARKER))
    collectors.main(["maintain"], docker=docker, handoffs=handoffs)
    assert [c[:2] for c in docker.calls][:4] == [
        ("handoff", "pending"),
        ("ps",),
        ("stop", "c1"),
        ("handoff", "import"),
    ]


def test_a_handoff_waiting_while_docker_is_silent_is_left_for_the_next_pass(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    handoffs = FakeHandoff(pending=Said(0, MARKER))
    collectors.main(["maintain"], docker=FakeDocker(None), handoffs=handoffs)
    assert [c[1] for c in handoffs.log] == ["pending"]
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": STOP}
    assert "the next pass tries again" in artifact(root)


def test_nothing_addressed_here_imports_nothing_and_assigns_nothing(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    docker = FakeDocker([])
    handoffs = FakeHandoff(pending=Said(0, "", "Installed 40 packages"))
    assert collectors.main(["maintain"], docker=docker, handoffs=handoffs) == 0
    assert [c[1] for c in handoffs.log] == ["pending"]
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": STOP}
    assert ("up", "ibkr_trader", "app") not in docker.calls


@pytest.mark.parametrize("said", [Said(2, "", "R2 unreachable"), Said(124, "", "timed out")])
def test_a_store_that_cannot_be_read_is_silence_not_a_failure(tmp_path, monkeypatch, said):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    assert (
        collectors.main(["maintain"], docker=FakeDocker([]), handoffs=FakeHandoff(pending=said))
        == 0
    )
    assert "handoff" not in artifact(root)


def test_a_broken_pending_is_said_and_imports_nothing(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    handoffs = FakeHandoff(pending=Said(1, "", "ModuleNotFoundError: boto3"))
    assert collectors.main(["maintain"], docker=FakeDocker([]), handoffs=handoffs) == 0
    assert [c[1] for c in handoffs.log] == ["pending"]
    assert "could not ask whether a handoff waits (exit 1: ModuleNotFoundError: boto3)" in artifact(
        root
    )


def test_a_failed_import_fails_the_pass_and_assigns_nothing(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    docker = FakeDocker([])
    handoffs = FakeHandoff(pending=Said(0, MARKER), restore=Said(1, "", "sha256 mismatch\nmore"))
    assert collectors.main(["maintain"], docker=docker, handoffs=handoffs) == 2
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": STOP}
    assert ("up", "ibkr_trader", "app") not in docker.calls
    text = artifact(root)
    assert "its import failed (exit 1: sha256 mismatch)" in text and "    more" in text
    assert text.rstrip().splitlines()[-1].startswith("error: ibkr_trader: handed to this machine")


def test_a_machine_that_runs_it_is_never_asked_about_a_handoff(tmp_path, monkeypatch):
    handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    handoffs = FakeHandoff(pending=Said(0, MARKER))
    collectors.main(
        ["maintain"], docker=FakeDocker([project(tmp_path, "c1", "app")]), handoffs=handoffs
    )
    assert handoffs.log == []


def test_a_machine_without_the_checkout_asks_nothing(tmp_path, monkeypatch):
    handoff_home(tmp_path, monkeypatch)
    (tmp_path / "ibkr_trader" / ".git").rmdir()
    handoffs = FakeHandoff(pending=Said(0, MARKER))
    collectors.main(["maintain"], docker=FakeDocker([]), handoffs=handoffs)
    assert handoffs.log == []


def test_an_import_already_running_is_not_started_again(tmp_path, monkeypatch):
    """The scheduler runs one pass at a time, but a pass killed mid-restore, or one run by
    hand, would otherwise start a second restore into the same database."""
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    at(monkeypatch, 1_000.0)
    handoffs = FakeHandoff(pending=Said(0, MARKER))
    # A pass mid-restore, holding the lock it took for one.
    bound = collectors.pass_bound(config.declared(root)[0], {"ibkr_trader": STOP}, True)
    assert collectors.take_lock(root / collectors.PASS_LOCK, 1_000.0 + bound, 1_000.0)
    at(monkeypatch, 1_000.0 + collectors.PICKUP_BOUND)
    assert collectors.main(["maintain"], docker=FakeDocker([]), handoffs=handoffs) == 0
    assert handoffs.log == []
    assert collectors.STOOD_DOWN in artifact(root)


def test_a_taken_over_collector_forgets_a_handoff_it_once_sent(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    collectors.handoff.record_outgoing(
        root / collectors.handoff.OUTGOING, "ibkr_trader", OTHER, 1.0
    )
    handoffs = FakeHandoff(pending=lambda flags: Said(0, MARKER) if THIS in flags else Said(0))
    collectors.main(["maintain"], docker=FakeDocker([]), handoffs=handoffs)
    assert collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING) == {}


def sent_home(tmp_path, monkeypatch, sent_at, assignment=None):
    root = handoff_home(tmp_path, monkeypatch, assignment or {"ibkr_trader": STOP})
    collectors.handoff.record_outgoing(
        root / collectors.handoff.OUTGOING, "ibkr_trader", OTHER, sent_at
    )
    return root


def test_a_handoff_taken_over_is_forgotten(tmp_path, monkeypatch):
    root = sent_home(tmp_path, monkeypatch, 1_000.0)
    handoffs = FakeHandoff(pending=lambda flags: Said(0))
    assert collectors.main(["maintain"], docker=FakeDocker([]), handoffs=handoffs) == 0
    assert ("handoff", "pending", ("--host", OTHER), "ibkr_trader", 120, False) in handoffs.log
    assert collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING) == {}
    assert f"{OTHER} has taken it over" in artifact(root)


def waiting_there(flags):
    """A marker addressed to the other machine, and none to this one."""
    return Said(0, MARKER) if OTHER in flags else Said(0)


def test_a_handoff_waiting_inside_its_grace_is_said(tmp_path, monkeypatch):
    root = sent_home(tmp_path, monkeypatch, 1_000.0)
    at(monkeypatch, 1_000.0 + collectors.HANDOFF_GRACE - 1)
    assert (
        collectors.main(
            ["maintain"], docker=FakeDocker([]), handoffs=FakeHandoff(pending=waiting_there)
        )
        == 0
    )
    assert "waiting for its next pass" in artifact(root)
    assert "ibkr_trader" in collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING)


def test_a_handoff_nobody_took_over_fails_the_pass_once_overdue(tmp_path, monkeypatch):
    """Until it is taken over nothing runs the collector, and no row on either machine
    says so: here it is `stop` by choice, there not yet `run`."""
    root = sent_home(tmp_path, monkeypatch, 1_000.0)
    at(monkeypatch, 1_000.0 + collectors.HANDOFF_GRACE)
    assert (
        collectors.main(
            ["maintain"], docker=FakeDocker([]), handoffs=FakeHandoff(pending=waiting_there)
        )
        == 2
    )
    last = artifact(root).rstrip().splitlines()[-1]
    assert last == (
        f"error: ibkr_trader: handed off to {OTHER}, which has not taken it over within "
        f"{collectors.HANDOFF_GRACE // 60} minutes. Either {OTHER} is off or its "
        "devkit-collectors is not running, and nothing runs ibkr_trader; or "
        f"{OTHER} already ran it, and a machine that runs a collector imports nothing "
        "(`collectors.py status` there says which)"
    ), "no count in the cause, so recurrences are one ledger group"


def test_a_handoff_whose_store_cannot_be_read_is_said_and_kept(tmp_path, monkeypatch):
    root = sent_home(tmp_path, monkeypatch, 0.0)
    assert (
        collectors.main(["maintain"], docker=FakeDocker([]), handoffs=FakeHandoff(pending=Said(2)))
        == 0
    )
    assert f"could not ask whether {OTHER} has taken it over (exit 2)" in artifact(root)
    assert "ibkr_trader" in collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING)


def test_a_handoff_this_machine_runs_again_is_forgotten_unasked(tmp_path, monkeypatch):
    root = sent_home(tmp_path, monkeypatch, 0.0, {"ibkr_trader": RUN})
    handoffs = FakeHandoff()
    collectors.main(
        ["maintain"], docker=FakeDocker([project(tmp_path, "c1", "app")]), handoffs=handoffs
    )
    assert handoffs.log == []
    assert collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING) == {}


def test_run_here_over_a_handoff_sent_warns_of_two_writers(tmp_path, monkeypatch):
    root = sent_home(tmp_path, monkeypatch, 0.0)
    collectors.main(["run-here", "ibkr_trader"], docker=FakeDocker([]), handoffs=FakeHandoff())
    assert f"warning: it was handed off to {OTHER}" in artifact(root)


# --- status and the tray ---------------------------------------------------------------


def test_status_says_a_handoff_waiting_here_and_one_sent_from_here(tmp_path, monkeypatch, capsys):
    root = sent_home(tmp_path, monkeypatch, 0.0)
    handoffs = FakeHandoff(pending=lambda flags: Said(0, MARKER))
    assert collectors.main([], docker=FakeDocker([]), handoffs=handoffs) == 0
    out = capsys.readouterr().out
    assert f"ibkr_trader: handed off to {OTHER} -- not taken over yet" in out
    assert f"ibkr_trader: handed to this machine by {OTHER} -- the next pass takes it over" in out
    assert config.load_assignment(root / config.ASSIGNMENT) == {"ibkr_trader": STOP}
    assert [c[1] for c in handoffs.log] == ["pending", "pending"], "and nothing imported"


@pytest.mark.parametrize(
    ("said", "words"),
    [
        (Said(0), f"handed off to {OTHER} -- taken over"),
        (Said(2), f"handed off to {OTHER} -- the store could not say"),
    ],
)
def test_status_says_whether_a_handoff_sent_was_taken_over(
    tmp_path, monkeypatch, capsys, said, words
):
    sent_home(tmp_path, monkeypatch, 0.0, {"ibkr_trader": RUN})
    collectors.main([], docker=FakeDocker([]), handoffs=FakeHandoff(pending=said))
    assert words in capsys.readouterr().out


def test_status_says_when_it_could_not_ask_about_a_handoff_here(tmp_path, monkeypatch, capsys):
    handoff_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    collectors.main([], docker=FakeDocker([]), handoffs=FakeHandoff(pending=Said(2, "", "R2 down")))
    assert "could not ask whether a handoff waits here (exit 2: R2 down)" in capsys.readouterr().out


def test_status_asks_nothing_of_a_collector_without_a_handoff(tmp_path, monkeypatch):
    devkit_home(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    handoffs = FakeHandoff()
    collectors.main([], docker=FakeDocker([]), handoffs=handoffs)
    assert handoffs.log == []


def test_the_tray_shows_a_collector_handed_off_from_here(tmp_path, monkeypatch):
    sent_home(tmp_path, monkeypatch, 0.0)
    assert collectors.status_rows(docker=FakeDocker([])) == [
        (
            "collector: ibkr_trader",
            collectors.OK,
            f"handed off to {OTHER} -- it takes it over on its next collectors pass",
        )
    ]


def test_the_tray_keeps_a_collector_being_moved_green(tmp_path, monkeypatch):
    """The fix pass files every row that is not OK, and a move stops the service for an
    hour on purpose."""
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN, "sports_betting": RUN})
    at(monkeypatch, 1_000.0)
    docker = FakeDocker(
        [
            project(tmp_path, "c1", "app", "exited"),
            project(tmp_path, "c3", "collector", "exited", name="sports_betting"),
        ]
    )
    holder = {
        collectors.HOLDER: f"`collectors.py move` to {OTHER}",
        collectors.PROJECTS: ["ibkr_trader"],
    }
    with collectors.one_pass(root / collectors.PASS_LOCK, 600, wait=False, extra=holder):
        rows = dict(
            (name, (level, detail)) for name, level, detail in collectors.status_rows(docker=docker)
        )
    level, detail = rows["collector: ibkr_trader"]
    assert level == collectors.OK and detail.startswith(
        f"`collectors.py move` to {OTHER} is acting on it"
    )
    assert rows["collector: sports_betting"][0] == collectors.FAIL, "only what the move holds"
    assert collectors.status_rows(docker=docker)[0][1] == collectors.FAIL


def test_holding_reads_only_local_files(tmp_path):
    run, stop = target(tmp_path), target(tmp_path, mode=STOP)
    assert collectors.holding(run, {}, {}) == ""
    assert collectors.holding(run, {"ibkr_trader": "m"}, {}) == "m"
    assert collectors.holding(stop, {"ibkr_trader": "m"}, {}) == ""
    sent = {"ibkr_trader": {"to": OTHER, "at": 0.0}}
    assert collectors.holding(stop, {}, sent).startswith(f"handed off to {OTHER}")


def test_down_row_names_whoever_holds_the_collector():
    assert collectors.down_row(None, False, "x") == (
        collectors.OK,
        "x is acting on it (no container)",
    )


# --- the handoff functions, one by one -------------------------------------------------


def here_at(tmp_path, monkeypatch, assignment=None, docker=None, handoffs=None):
    root = handoff_home(tmp_path, monkeypatch, assignment)
    return collectors.Here(
        root,
        tmp_path,
        THIS,
        docker or FakeDocker([]),
        handoffs or FakeHandoff(),
        collectors.Report(),
    )


def declared_here(here):
    return config.declared(here.base)[0]


@pytest.mark.parametrize(
    ("dest", "projects", "unknown", "words"),
    [
        ("", ["p"], [], "needs `--to HOST`"),
        (THIS, ["p"], [], "names this machine"),
        (OTHER, [], [], "by name"),
        (OTHER, ["p", "x"], ["x"], "not declared"),
        (OTHER, ["p"], [], ""),
    ],
)
def test_move_refused_says_why_nothing_moves(dest, projects, unknown, words):
    why = collectors.move_refused(dest, projects, unknown, THIS)
    assert (words in why) if words else why == ""


def test_move_hands_off_what_it_can_and_refuses_the_rest(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN, "sports_betting": RUN})
    here.docker = Moving(stack(tmp_path))
    collectors.move(
        ["sports_betting", "ibkr_trader"],
        OTHER,
        declared_here(here),
        {"ibkr_trader": RUN, "sports_betting": RUN},
        here,
    )
    assert here.report.failures == 1 and "declares no `handoff`" in here.report.cause
    assert config.load_assignment(here.assignment)["ibkr_trader"] == STOP


def test_move_one_restarts_the_service_after_a_failed_export(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN}, Moving(stack(tmp_path)))
    here.handoffs = FakeHandoff(here.docker.calls, export=Said(1))
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    collectors.move_one(ibkr, OTHER, here)
    assert here.docker.calls[-1] == ("up", "ibkr_trader", "app") and here.report.failures == 1


def test_stop_service_stops_only_a_running_collector_and_says_why_it_could_not(
    tmp_path, monkeypatch
):
    here = here_at(tmp_path, monkeypatch)
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    here.docker = FakeDocker([project(tmp_path, "c1", "app", "exited")])
    assert collectors.stop_service(ibkr, here) == "" and here.docker.calls == [("ps",)]

    class Refusing(FakeDocker):
        def stop(self, container):
            return False, "Error: permission denied"

    here.docker = Refusing([project(tmp_path, "c1", "app")])
    assert collectors.stop_service(ibkr, here) == "`docker stop` said Error: permission denied"
    here.docker = FakeDocker(None)
    assert collectors.stop_service(ibkr, here) == "docker is not answering"


def test_handed_off_assigns_stop_records_the_host_and_stops_the_project(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN}, Moving(stack(tmp_path)))
    at(monkeypatch, 7.0)
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    collectors.handed_off(ibkr, OTHER, here)
    assert config.load_assignment(here.assignment) == {"ibkr_trader": STOP}
    assert collectors.handoff.load_outgoing(here.outgoing) == {
        "ibkr_trader": {"to": OTHER, "at": 7.0}
    }
    assert here.docker.calls == [("ps",), ("stop", "c1"), ("stop", "c2")]


def test_move_stops_the_service_for_the_export_not_a_one_off_run_beside_it(tmp_path, monkeypatch):
    """Stopping the refetch run in `app`'s place would leave `app` writing to the db the
    export is dumping. Once handed off, the whole project goes, the run included: this
    machine is giving the project up, and a run left writing here writes to a copy no
    longer the one that is kept."""
    run = one_off(str(tmp_path / "ibkr_trader"))
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN}, Moving([run, *stack(tmp_path)]))
    here.handoffs = FakeHandoff(here.docker.calls)
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    collectors.move_one(ibkr, OTHER, here)
    calls = here.docker.calls
    assert calls[:2] == [("ps",), ("stop", "c1")], "the export runs with `app` stopped"
    assert calls[2][:2] == ("handoff", "export")
    assert calls[3:] == [("ps",), ("stop", "r1"), ("stop", "c2")]
    assert here.report.failures == 0


def test_pick_up_returns_the_assignment_to_act_on(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, handoffs=FakeHandoff(pending=Said(0, MARKER)))
    assert collectors.pick_up(declared_here(here), {}, here) == {"ibkr_trader": RUN}
    here.handoffs = FakeHandoff(pending=Said(0))
    assert collectors.pick_up(declared_here(here), {"ibkr_trader": STOP}, here) == {
        "ibkr_trader": STOP
    }


FAILOVER = config.Collector("ibkr_trader", "app", handoff=tuple(HANDOFF), failover=True)


def claim_record(here, held, holder):
    lease = collectors.lease
    record = {"ibkr_trader": {lease.HELD: held, lease.HOLDER: holder, lease.AT: 1.0}}
    lease.save(here.base / lease.RECORD, record)


def test_a_standby_takes_over_a_handoff_and_the_holder_is_not_asked(tmp_path, monkeypatch):
    """7379605d: a `failover` collector is `run` on several machines, so a move to one of
    them was never imported and the sender's pass failed for ever."""
    here = here_at(tmp_path, monkeypatch, handoffs=FakeHandoff(pending=Said(0, MARKER)))
    claim_record(here, True, THIS)
    assert collectors.pick_up([FAILOVER], {"ibkr_trader": RUN}, here) == {"ibkr_trader": RUN}
    assert here.handoffs.log == [], "it is writing the data an import would restore over"
    claim_record(here, False, OTHER)
    assert collectors.pick_up([FAILOVER], {"ibkr_trader": RUN}, here) == {"ibkr_trader": RUN}
    assert [c[1] for c in here.handoffs.log] == ["pending", "import"]


def test_a_standby_whose_import_failed_does_not_claim_that_pass(tmp_path, monkeypatch):
    """Holding the claim it would never be asked again, so the handoff would be lost."""
    failing = FakeHandoff(pending=Said(0, MARKER), restore=Said(1))
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN}, handoffs=failing)
    assert collectors.pick_up([FAILOVER], {"ibkr_trader": RUN}, here) == {"ibkr_trader": STOP}
    assert config.load_assignment(here.assignment) == {"ibkr_trader": RUN}
    assert here.report.failures == 1
    here.docker = FakeDocker(None)
    assert collectors.take_over(FAILOVER, here) is None, "not stopped, so not imported"
    here.handoffs = FakeHandoff(pending=Said(2))
    assert collectors.pick_up([FAILOVER], {"ibkr_trader": RUN}, here) == {"ibkr_trader": RUN}, (
        "a store that is down must not keep a standby from replacing a dead holder"
    )


def test_status_says_a_handoff_waits_for_a_standby(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, handoffs=FakeHandoff(pending=Said(0, MARKER)))
    claim_record(here, False, OTHER)
    collectors.handoff_status([FAILOVER], {"ibkr_trader": RUN}, here)
    assert "the next pass takes it over" in here.report.lines[0]


def test_a_pass_allows_for_a_restore_on_a_failover_machine_set_to_run():
    plain = dataclasses.replace(FAILOVER, failover=False)
    run = {"ibkr_trader": RUN}
    extra = collectors.pass_bound([FAILOVER], run, True) - collectors.pass_bound([plain], run, True)
    assert extra == (
        collectors.PICKUP_BOUND + collectors.handoff.PENDING_TIMEOUT + collectors.lease.BOUND
    )


def test_a_move_from_a_standby_is_refused(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    asked = []

    def runner(project, record, git, host, now):
        asked.append((project, host))
        return OTHER

    monkeypatch.setattr(collectors.lease, "runner_elsewhere", runner)
    said = collectors.refusal(FAILOVER, {"ibkr_trader": RUN}, here)
    assert f"{OTHER} runs it and this machine stands by" in said
    assert asked == [("ibkr_trader", THIS)]
    plain = dataclasses.replace(FAILOVER, failover=False)
    assert collectors.standing_by(plain, here) == "" and len(asked) == 1
    monkeypatch.setattr(collectors.lease, "runner_elsewhere", lambda *_a: "")
    assert collectors.refusal(FAILOVER, {"ibkr_trader": RUN}, here) == ""


def test_take_over_with_nothing_waiting_does_nothing(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch)
    [ibkr] = [c for c in declared_here(here) if c.project == "ibkr_trader"]
    assert collectors.take_over(ibkr, here) is False
    assert here.docker.calls == [] and here.report.lines == []


def test_follow_handoffs_forgets_one_no_longer_declared_with_a_handoff(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch)
    collectors.handoff.record_outgoing(here.outgoing, "sports_betting", OTHER, 0.0)
    collectors.handoff.record_outgoing(here.outgoing, "retired", OTHER, 0.0)
    collectors.follow_handoffs(declared_here(here), {}, here)
    assert collectors.handoff.load_outgoing(here.outgoing) == {} and here.handoffs.log == []


def test_handoff_status_asks_every_store_at_once_under_the_short_bound(tmp_path, monkeypatch):
    """8f23c801: with the store's PC off, `status` waited each question out in turn and
    printed nothing for a quarter of an hour."""
    met = threading.Barrier(2, timeout=20)

    def down(_flags):
        met.wait()  # raises unless the other question is being asked meanwhile
        return Said(124, "", "timed out")

    here = here_at(tmp_path, monkeypatch, handoffs=FakeHandoff(pending=down))
    collectors.handoff.record_outgoing(here.outgoing, "ibkr_trader", OTHER, 0.0)
    collectors.handoff_status(declared_here(here), {}, here)
    assert here.report.lines == [
        f"ibkr_trader: handed off to {OTHER} -- the store could not say",
        "ibkr_trader: could not ask whether a handoff waits here (exit 124: timed out)",
    ]
    assert {c[4] for c in here.handoffs.log} == {collectors.handoff.STATUS_TIMEOUT}


def test_handoff_line_is_empty_only_for_a_handoff_here_that_does_not_wait():
    pending = collectors.handoff.Pending
    none = pending(collectors.handoff.NONE)
    assert collectors.handoff_line(THIS, none, incoming=True) == ""
    assert collectors.handoff_line(OTHER, none, incoming=False).endswith("-- taken over")


def test_a_maintain_vouches_for_what_this_machine_runs_past_the_lock(tmp_path, monkeypatch):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": RUN})
    seen = []

    def vouch(mine, assignment, path, _claimant):
        seen.append(([c.project for c in mine], assignment, path))
        assert not (root / collectors.PASS_LOCK).exists()

    monkeypatch.setattr(collectors.lease, "vouch", vouch)
    collectors.main(
        ["maintain"],
        docker=FakeDocker([project(tmp_path, "c1", "app")]),
        handoffs=FakeHandoff(),
    )
    assert seen == [
        (
            ["ibkr_trader", "sports_betting"],
            {"ibkr_trader": RUN},
            root / collectors.lease.VOUCHED,
        )
    ]


@pytest.mark.parametrize(("mode", "pushed"), [(RUN, ["ibkr_trader"]), (STOP, [])])
def test_a_maintain_publishes_only_what_this_machine_runs_and_past_the_lock(
    tmp_path, monkeypatch, mode, pushed
):
    root = handoff_home(tmp_path, monkeypatch, {"ibkr_trader": mode})
    seen = []

    def publish(running, path, _report):
        seen.append(([c.project for c, _checkout in running], path))
        assert not (root / collectors.PASS_LOCK).exists()

    monkeypatch.setattr(collectors.lease, "vouch", lambda *_args: None)
    monkeypatch.setattr(collectors.collector_publish, "publish", publish)
    collectors.main(
        ["maintain"],
        docker=FakeDocker([project(tmp_path, "c1", "app")]),
        handoffs=FakeHandoff(),
    )
    assert seen == [(pushed, root / collectors.collector_publish.RECORD)]


def test_handoff_status_says_nothing_when_nothing_waits(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch)
    collectors.handoff_status(declared_here(here), {}, here)
    assert here.report.lines == [] and [c[1] for c in here.handoffs.log] == ["pending"]


def test_run_pass_takes_over_inside_the_lock_or_stands_down_whole(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch, {"ibkr_trader": STOP})
    here.handoffs = FakeHandoff(pending=Said(0, MARKER))
    at(monkeypatch, 1_000.0)
    maintain = collectors.parse_args(["maintain"])
    assert collectors.take_lock(here.base / collectors.PASS_LOCK, 2_000.0, 1_000.0)
    collectors.run_pass(maintain, declared_here(here), {"ibkr_trader": STOP}, here, FakeSchtasks())
    assert here.handoffs.log == [] and here.report.lines == [collectors.STOOD_DOWN]
    (here.base / collectors.PASS_LOCK).unlink()
    collectors.run_pass(maintain, declared_here(here), {"ibkr_trader": STOP}, here, FakeSchtasks())
    assert [c[1] for c in here.handoffs.log] == ["pending", "import"]
    assert ("up", "ibkr_trader", "app") in here.docker.calls
    assert not (here.base / collectors.PASS_LOCK).exists()


def test_run_pass_on_a_typo_takes_no_lock(tmp_path, monkeypatch):
    here = here_at(tmp_path, monkeypatch)
    verb = collectors.parse_args(["run-here", "ibkr"])
    collectors.run_pass(verb, declared_here(here), {}, here, FakeSchtasks())
    assert here.report.failures == 1 and here.docker.calls == []
    assert not (here.base / collectors.PASS_LOCK).exists()


def test_set_mode_keeps_the_rest_of_the_assignment(tmp_path):
    here = collectors.Here(
        tmp_path, tmp_path, THIS, FakeDocker([]), FakeHandoff(), collectors.Report()
    )
    config.save_assignment(here.assignment, {"a": RUN, "b": RUN})
    collectors.set_mode(here, "a", STOP)
    assert config.load_assignment(here.assignment) == {"a": STOP, "b": RUN}


def test_refusal_is_empty_for_a_collector_that_can_move(tmp_path):
    here = collectors.Here(
        tmp_path, tmp_path, THIS, FakeDocker([]), FakeHandoff(), collectors.Report()
    )
    (tmp_path / "ibkr_trader" / ".git").mkdir(parents=True)
    ibkr = config.Collector("ibkr_trader", "app", handoff=tuple(HANDOFF))
    assert collectors.refusal(ibkr, {"ibkr_trader": RUN}, here) == ""


# --- moving a scheduled collector: its task, not a service ------------------------------


class Scheduler(FakeSchtasks):
    """A scheduler whose task is mid-run for its first `runs` status queries. Logs each
    status answer and each `/Create` / `/Delete` into `log`, which a test shares with
    docker's calls when the order between them is the property."""

    def __init__(self, registered=True, runs=0, log=None, create_ok=True):
        super().__init__(registered)
        self.runs = runs
        self.log = [] if log is None else log
        self.create_ok = create_ok

    def __call__(self, argv):
        argv = list(argv)
        if argv[:2] == ["schtasks", "/Query"] and "CSV" in argv:
            self.calls.append(argv)
            going, self.runs = self.runs > 0, self.runs - 1
            self.log.append(("running?", going))
            status = "Running" if going else "Ready"
            return subprocess.CompletedProcess(
                argv, 0, f'"\\social-scraper","N/A","{status}"\n', ""
            )
        if argv[0] == "schtasks" and argv[1] in ("/Create", "/Delete"):
            self.log.append(("task", argv[1]))
            if argv[1] == "/Create" and not self.create_ok:
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "ERROR: Access is denied.")
        return super().__call__(argv)


SCRAPER_SETTING = {
    # No handoff here, so a pass asks the store about social-scraper alone.
    "ibkr_trader": {"service": "app", "health": ["h"]},
    "social-scraper": {
        "command": ["uv", "run", "social-scraper", "scrape"],
        "minutes": 30,
        "needs": ["db"],
        "handoff": HANDOFF,
    },
}


def scraper_handoff_home(tmp_path, monkeypatch, assignment=None):
    monkeypatch.setenv("DEVKIT_HOST", THIS.upper())
    root = devkit_home(tmp_path, monkeypatch, assignment, SCRAPER_SETTING)
    (tmp_path / "social-scraper" / ".git").mkdir(parents=True)
    monkeypatch.setattr(collectors.collector_tasks, "interpreter", lambda: PYTHONW)
    return root


def scraper_db(tmp_path, state="running"):
    return project(tmp_path, "c9", "db", state, name="social-scraper")


def ticking(monkeypatch, start):
    """A clock `sleep` moves on, and the sleeps it was asked for."""
    now, slept = [start], []
    monkeypatch.setattr(collectors, "_clock", lambda: now[0])

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    return sleep, slept


def scraper_here(tmp_path, monkeypatch, assignment, docker, schtasks, handoffs=None):
    root = scraper_handoff_home(tmp_path, monkeypatch, assignment)
    here = collectors.Here(
        root, tmp_path, THIS, docker, handoffs or FakeHandoff(docker.calls), collectors.Report()
    )
    here.tasks = schtasks
    [scraper] = [c for c in declared_here(here) if c.project == "social-scraper"]
    return here, scraper


def test_the_run_wait_is_the_scheduled_tasks_own_time_limit():
    """Past it the scheduler has killed the run itself, so a run still going is not one
    that will end -- the reason `stop_task` refuses rather than waits on."""
    assert collectors.collector_tasks.TIME_LIMIT == f"PT{collectors.RUN_WAIT // 3600}H"
    assert collectors.RUN_WAIT > collectors.collector_tasks.FIRE_TIMEOUT
    assert collectors.SCHEDULED_MOVE_BOUND > collectors.RUN_WAIT + collectors.handoff.EXPORT_TIMEOUT


def test_a_scheduled_move_waits_out_its_run_removes_its_task_and_keeps_its_db_up(
    tmp_path, monkeypatch
):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(runs=2, log=docker.calls)
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    here.sleep, slept = ticking(monkeypatch, 5_000.0)
    locks = []

    def export(flags):
        lock = json.loads((here.base / collectors.PASS_LOCK).read_text(encoding="utf-8"))
        locks.append(lock[collectors.UNTIL])
        return Said(0)

    here.handoffs = FakeHandoff(docker.calls, export=export)
    collectors.move_one(scraper, OTHER, here)
    assert docker.calls == [
        ("running?", True),
        ("running?", True),
        ("running?", False),
        ("task", "/Delete"),
        (
            "handoff",
            "export",
            ("--from", THIS, "--to", OTHER),
            "social-scraper",
            collectors.handoff.EXPORT_TIMEOUT,
            True,
        ),
        ("ps",),
        ("stop", "c9"),
    ], "the run finishes, the task goes, the db is dumped up and only then stopped"
    assert slept == [collectors.TASK_POLL, collectors.TASK_POLL]
    assert locks == [5_000.0 + collectors.SCHEDULED_MOVE_BOUND]
    assert config.load_assignment(here.assignment) == {"social-scraper": STOP}
    assert collectors.handoff.load_outgoing(here.outgoing) == {
        "social-scraper": {"to": OTHER, "at": 5_000.0 + 2 * collectors.TASK_POLL}
    }
    assert here.report.failures == 0 and not schtasks.registered


def test_a_scheduled_run_still_going_at_the_bound_refuses_the_move_and_ends_nothing(
    tmp_path, monkeypatch
):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(runs=10**6)
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    here.sleep, slept = ticking(monkeypatch, 5_000.0)
    collectors.move_one(scraper, OTHER, here)
    assert len(slept) == collectors.RUN_WAIT // collectors.TASK_POLL
    assert here.handoffs.log == [] and docker.calls == [], "no export, and the db untouched"
    assert "/Delete" not in schtasks.verbs() and "/End" not in schtasks.verbs()
    assert schtasks.registered, "the task stays, so the collector goes on running here"
    assert config.load_assignment(here.assignment) == {"social-scraper": RUN}
    assert here.report.cause.startswith(
        "social-scraper: not moved -- its scheduled task `social-scraper` could not be "
        "stopped first: its scheduled run is still going after 60 minutes"
    )


def test_a_failed_scheduled_export_registers_its_task_again_and_starts_nothing(
    tmp_path, monkeypatch
):
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(log=docker.calls)
    handoffs = FakeHandoff(docker.calls, export=Said(1, "", "pg_dump: connection refused"))
    assert (
        collectors.main(
            ["move", "social-scraper", "--to", OTHER], docker, run=schtasks, handoffs=handoffs
        )
        == 2
    )
    assert [c[:2] for c in docker.calls] == [
        ("running?", False),
        ("task", "/Delete"),
        ("handoff", "export"),
        ("task", "/Create"),
    ], "no `docker compose up`: a scheduled collector has no service to start"
    assert schtasks.registered
    assert config.load_assignment(root / config.ASSIGNMENT) == {"social-scraper": RUN}
    assert collectors.handoff.load_outgoing(root / collectors.handoff.OUTGOING) == {}
    text = artifact(root)
    assert "export failed (exit 1: pg_dump: connection refused)" in text
    assert "its scheduled task `social-scraper` is registered again, and this machine" in text


def test_a_failed_scheduled_export_whose_task_will_not_register_says_both(tmp_path, monkeypatch):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(create_ok=False)
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    here.handoffs = FakeHandoff(export=Said(1))
    collectors.move_one(scraper, OTHER, here)
    assert "`social-scraper` could NOT be registered again (could not register" in (
        here.report.cause
    )


def test_a_scheduled_task_that_cannot_be_removed_exports_nothing(tmp_path, monkeypatch):
    class Refusing(Scheduler):
        def __call__(self, argv):
            if list(argv)[:2] == ["schtasks", "/Delete"]:
                return subprocess.CompletedProcess(list(argv), 1, "", "ERROR: Access is denied.")
            return super().__call__(argv)

    docker = Moving([scraper_db(tmp_path)])
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, Refusing())
    collectors.move_one(scraper, OTHER, here)
    assert here.handoffs.log == []
    assert here.report.cause.endswith(
        "could not be stopped first: could not remove its scheduled task -- ERROR: Access is denied."
    )


def test_a_fire_while_a_move_holds_the_collector_runs_nothing(tmp_path, monkeypatch):
    """`stop_task` waits only for the run begun before the move: one the scheduler
    starts behind that wait, before the task is deleted, must not write into the dump."""
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    at(monkeypatch, 1_000.0)
    holder = {
        collectors.HOLDER: f"`collectors.py move` to {OTHER}",
        collectors.PROJECTS: ["social-scraper"],
    }
    assert collectors.take_lock(root / collectors.PASS_LOCK, 2_000.0, 1_000.0, holder)

    def spawner(argv, cwd, timeout, env=None):
        raise AssertionError("ran under a move's export")

    assert collectors.main(["fire", "social-scraper"], spawner=spawner) == 0
    log = (root / collectors.collector_tasks.log_path("social-scraper")).read_text(encoding="utf-8")
    assert "is handing it to another machine -- nothing run" in log

    def streamer(argv, cwd):
        raise AssertionError("ran by hand under a move's export")

    assert collectors.run_once("social-scraper", root, FakeSchtasks(), streamer) == 2


def test_a_fire_beside_a_pass_holding_the_lock_still_runs(tmp_path, monkeypatch):
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    at(monkeypatch, 1_000.0)
    assert collectors.take_lock(root / collectors.PASS_LOCK, 2_000.0, 1_000.0)
    assert collectors.main(["fire", "social-scraper"], spawner=lambda *a, **k: (0, "ok")) == 0


@pytest.mark.parametrize("assignment", [{"social-scraper": STOP}, {}])
def test_a_pass_takes_over_a_scheduled_collector_and_registers_its_task_that_pass(
    tmp_path, monkeypatch, assignment
):
    root = scraper_handoff_home(tmp_path, monkeypatch, assignment)
    docker = FakeDocker([])
    schtasks = Scheduler(registered=False, log=docker.calls)
    handoffs = FakeHandoff(
        docker.calls,
        pending=lambda flags: Said(0, MARKER) if THIS in flags else Said(0),
    )
    assert collectors.main(["maintain"], docker=docker, run=schtasks, handoffs=handoffs) == 0
    steps = [c[:2] for c in docker.calls if c[:2] != ("handoff", "pending")]
    assert steps[:3] == [("running?", False), ("handoff", "import"), ("task", "/Create")]
    assert not any(c[0] == "up" for c in docker.calls), "its fire starts the db it needs"
    assert config.load_assignment(root / config.ASSIGNMENT)["social-scraper"] == RUN
    assert f"social-scraper: taken over from {OTHER}" in artifact(root)


def test_a_scheduled_run_going_on_the_receiver_leaves_the_import_for_the_next_pass(
    tmp_path, monkeypatch
):
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": STOP})
    schtasks = Scheduler(runs=1)
    handoffs = FakeHandoff(pending=lambda flags: Said(0, MARKER) if THIS in flags else Said(0))
    collectors.main(["maintain"], docker=FakeDocker([]), run=schtasks, handoffs=handoffs)
    assert "import" not in [c[1] for c in handoffs.log]
    assert config.load_assignment(root / config.ASSIGNMENT) == {"social-scraper": STOP}
    assert (
        "its scheduled task `social-scraper` could not be stopped for the import: its "
        "scheduled run is still going"
    ) in artifact(root)
    assert "the next pass tries again" in artifact(root)


def test_a_maintain_pass_allows_for_taking_over_a_scheduled_collector(tmp_path):
    scraper = config.Collector("social-scraper", command=("uv",), minutes=30, handoff=("uv",))
    base = collectors.PS_TIMEOUT
    assert collectors.pass_bound([scraper], {}, picks_up=True) == (
        base + collectors.TARGET_BOUND + collectors.PICKUP_BOUND + 120
    )
    assert collectors.pass_bound([scraper], {"social-scraper": RUN}, picks_up=True) == (
        base + collectors.TARGET_BOUND
    )
    assert collectors.PICKUP_BOUND >= (
        collectors.handoff.PENDING_TIMEOUT
        + 3 * collectors.SCHTASKS_TIMEOUT
        + collectors.handoff.IMPORT_TIMEOUT
    )


def test_a_scheduled_collector_a_move_holds_is_no_scheduler_row_but_a_green_one(
    tmp_path, monkeypatch
):
    """Its task is deleted for the export while it is still `run` here: the tray and the
    fix pass (`fix_loop.unscheduled`) would read the missing task as a defect."""
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": RUN})
    at(monkeypatch, 1_000.0)
    assert collectors.scheduled_tasks() == {"social-scraper": "logs/collector-social-scraper.log"}
    assert collectors.status_rows(docker=FakeDocker([])) == []
    holder = {
        collectors.HOLDER: f"`collectors.py move` to {OTHER}",
        collectors.PROJECTS: ["social-scraper"],
    }
    assert collectors.take_lock(root / collectors.PASS_LOCK, 2_000.0, 1_000.0, holder)
    assert collectors.scheduled_tasks() == {}
    [(name, level, detail)] = collectors.status_rows(docker=FakeDocker([]))
    assert (name, level) == ("collector: social-scraper", collectors.OK)
    assert detail.startswith(f"`collectors.py move` to {OTHER} is acting on it")


def test_a_scheduled_collector_handed_off_from_here_says_where_it_went(tmp_path, monkeypatch):
    root = scraper_handoff_home(tmp_path, monkeypatch, {"social-scraper": STOP})
    collectors.handoff.record_outgoing(
        root / collectors.handoff.OUTGOING, "social-scraper", OTHER, 0.0
    )
    [(_name, level, detail)] = collectors.status_rows(docker=FakeDocker([]))
    assert level == collectors.OK and detail.startswith(f"handed off to {OTHER}")


# --- the scheduled-move pieces, each on its own ------------------------------------------

SCRAPER = config.Collector("social-scraper", command=("uv",), minutes=30, handoff=("uv",))
IBKR = config.Collector("ibkr_trader", "app", handoff=tuple(HANDOFF))


def test_move_bound_is_the_scheduled_bound_only_for_a_scheduled_collector():
    assert collectors.move_bound(SCRAPER) == collectors.SCHEDULED_MOVE_BOUND
    assert collectors.move_bound(IBKR) == collectors.MOVE_BOUND
    assert collectors.SCHEDULED_MOVE_BOUND > collectors.MOVE_BOUND


def test_stopped_part_names_the_task_of_a_scheduled_collector_and_the_service_otherwise():
    assert collectors.stopped_part(SCRAPER) == "its scheduled task `social-scraper`"
    assert collectors.stopped_part(IBKR) == "`app`"


def test_stop_task_removes_an_idle_task_without_waiting(tmp_path, monkeypatch):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler()
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    here.sleep, slept = ticking(monkeypatch, 0.0)
    assert collectors.stop_task(scraper, here, collectors.RUN_WAIT) == ""
    assert slept == [] and not schtasks.registered


def test_stop_task_with_no_wait_refuses_a_run_in_flight_at_once(tmp_path, monkeypatch):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(runs=1)
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    here.sleep, slept = ticking(monkeypatch, 0.0)
    said = collectors.stop_task(scraper, here, 0)
    assert said.startswith("its scheduled run is still going, and is not ended")
    assert "after" not in said and "`schtasks /End /TN social-scraper`" in said
    assert slept == [] and schtasks.registered and "/Delete" not in schtasks.verbs()


def test_restart_registers_a_scheduled_collectors_task_again(tmp_path, monkeypatch):
    docker = Moving([scraper_db(tmp_path)])
    schtasks = Scheduler(registered=False)
    here, scraper = scraper_here(tmp_path, monkeypatch, {"social-scraper": RUN}, docker, schtasks)
    assert (
        collectors.restart(scraper, here)
        == "its scheduled task `social-scraper` is registered again"
    )
    assert schtasks.registered and docker.calls == [], "no `docker compose up` for a task"


@pytest.mark.parametrize(
    ("up_ok", "said"),
    [
        (True, "`app` is started again"),
        (False, "`app` could NOT be started again (Error response from daemon: no space)"),
    ],
)
def test_restart_starts_a_services_collector_again(tmp_path, up_ok, said):
    docker = FakeDocker([], up_ok=up_ok)
    here = collectors.Here(
        tmp_path, tmp_path, THIS, docker, FakeHandoff(docker.calls), collectors.Report()
    )
    assert collectors.restart(IBKR, here) == said
    assert docker.calls == [("up", "ibkr_trader", "app")]


def test_scheduled_row_is_green_for_a_stopped_collector_and_one_a_move_holds(tmp_path):
    name = collectors.ROW_PREFIX + "social-scraper"
    stopped = collectors.Target(SCRAPER, STOP, tmp_path)
    assert collectors.scheduled_row(stopped, "") == (
        name,
        collectors.OK,
        "off on this machine (by choice)",
    )
    assert collectors.scheduled_row(stopped, f"handed off to {OTHER}") == (
        name,
        collectors.OK,
        f"handed off to {OTHER}",
    )
    held = collectors.Target(SCRAPER, RUN, tmp_path)
    assert collectors.scheduled_row(held, "`collectors.py move`") == (
        name,
        collectors.OK,
        "`collectors.py move` is acting on it (its scheduled task is removed for the export)",
    )
