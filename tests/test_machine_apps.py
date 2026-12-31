"""What the nightly machine-apps pass has to keep true.

The properties that carry the weight, each a way this job could be worse than none:

1. **Docker is never stopped under someone**: only on an idle PC, its running containers
   stopped with it and started again after, on the first night (the owner's call,
   2026-12-14).
2. **A Docker it stopped is started again**, and one the worker may still be upgrading is not.
3. **Every app winget lists, new majors too** (the owner's call, 2026-12-14): the per-user
   ones here, the rest asked of the worker, which reads its own listing.
4. **Every move leaves a rollback line**, kept across runs.

Nothing here spawns winget or docker, and nothing asks the real worker: every test drives
the pass through a `Host` whose every callable is fake.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
from pathlib import Path

import pytest
from support import load_script

apps = load_script("scripts/machine-apps.py")
worker = apps.worker

WINGET = r"C:\Users\me\AppData\Local\Microsoft\WindowsApps\winget.exe"
DOCKER = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
UV = r"C:\Users\me\.local\bin\uv.exe"
LISTING = (
    "Name            Id                    Version   Available  Source\r\n"
    "----------------------------------------------------------------\r\n"
    "Docker Desktop  Docker.DockerDesktop  4.98.0    4.100.1    winget\r\n"
    "GitHub CLI      GitHub.cli            2.101.0   2.106.0    winget\r\n"
    "Node.js         OpenJS.NodeJS.18      18.15.0   19.0.1     winget\r\n"
    "uv              astral-sh.uv          0.12.18   0.13.10    winget\r\n"
    "7-Zip           7zip.7zip             22.01     26.06      winget\r\n"
)
# What `--scope user` lists of the same machine: the per-user installs alone.
USER_LISTING = (
    "Name            Id                    Version   Available\r\n"
    "----------------------------------------------------------------\r\n"
    "uv              astral-sh.uv          0.12.18   0.13.10\r\n"
)
NOTHING = "No installed package found matching input criteria.\r\n"
NOW = 1_800_000_000.0


def machine_plan(listing: str = LISTING, mine: str = USER_LISTING):
    """The plan `run_pass` hands the worker: what is not a per-user install."""
    return worker.plan_apps(listing, leave=tuple(worker.parse_listing(mine)))


class Machine:
    """The fake world: what winget lists, whether Docker is up and busy, and a worker that
    answers into its log when asked."""

    # Where the pass keeps its hold on Docker; `own_logs` points it at the test's folder.
    logs = Path("unset")
    # winget's portables, in the test's folder too.
    packages = Path("unset")

    def __init__(
        self,
        *,
        listing: str = LISTING,
        user_listing: str = USER_LISTING,
        listing_code: int = 0,
        engine: bool = True,
        containers: int | None = 0,
        idle: float | None = 3600.0,
        worker_says: tuple[str, ...] = ("upgraded GitHub.cli 2.101.0 -> 2.106.0",),
        request: str = "upgrade-machine-apps requested: the worker takes it within five minutes",
        codes: dict[str, int] | None = None,
        online: bool = True,
        processes: str | None = "python.exe|C:\\Python\\python.exe\r\n",
        pwsh: bool = True,
        pythons: tuple[str, ...] | None = ("3.14.7",),
        pythons_after: tuple[str, ...] | None = None,
    ):
        self.processes = processes
        self.on_path = {"winget": WINGET, "docker": DOCKER}
        if pwsh:
            self.on_path["pwsh"] = r"C:\Program Files\PowerShell\7\pwsh.exe"
        # The Pythons uv manages, before and after its upgrade; None is no uv at all.
        if pythons is not None:
            self.on_path["uv"] = UV
        self.pythons = list(pythons or ())
        self.pythons_after = list(pythons_after if pythons_after is not None else self.pythons)
        # What else uv lists as installable, beside `pythons_after`.
        self.uv_offers: list[str] = []
        self.said: dict[str, str] = {}
        # What `docker_hold` said while Docker was being stopped, and while the worker ran.
        self.holds: list[str] = []
        self.listing, self.listing_code = listing, listing_code
        self.user_listing = user_listing
        self.engine, self.containers, self.idle_for = engine, containers, idle
        self.worker_says, self.request, self.codes = worker_says, request, codes or {}
        self.is_online = online
        self.calls: list[list[str]] = []
        self.asks: list[str] = []
        self.clock = NOW
        self.log = "2020-01-01T00:00:00Z upgrade-machine-apps: upgraded Git.Git 1.0 -> 1.1\n"

    def run(self, argv, _timeout):
        argv = list(argv)
        self.calls.append(argv)
        if tuple(argv) == worker.DOCKER_RUNNING:
            out = '"com.docker.backend.exe","1","Console","1","1 K"' if self.engine else "INFO:"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if tuple(argv) == apps.RUNNING:
            code = 1 if self.processes is None else 0
            return subprocess.CompletedProcess(argv, code, self.processes or "", "")
        if argv[1:3] == ["self", "update"]:
            step = "uv-newer" if "--dry-run" in argv else "uv-self"
            code = self.codes.get(step, 0)
            return subprocess.CompletedProcess(argv, code, "", self.said.get(step, ""))
        if argv[:3] == [UV, "python", "list"]:
            known = [*self.pythons]
            if tuple(argv[1:]) == apps.UV_AVAILABLE:
                known += [*self.pythons_after, *self.uv_offers]
            rows = [{"key": f"cpython-{v}", "version": v} for v in known]
            code = self.codes.get("uv-list", 0)
            return subprocess.CompletedProcess(argv, code, json.dumps(rows), "")
        if argv[:3] == [UV, "python", "upgrade"]:
            code = self.codes.get("uv-upgrade", 0)
            if code == 0:
                self.pythons = self.pythons_after
            return subprocess.CompletedProcess(argv, code, "", "error: failed to fetch")
        if argv[1:] == [str(apps.SSH_PYTHON), "--yes"]:
            code = self.codes.get("ssh-python", 0)
            return subprocess.CompletedProcess(argv, code, "install-ssh-python: said\n", "")
        if argv[1:] == ["ps", "--quiet"]:
            if self.containers is None:
                return subprocess.CompletedProcess(argv, 1, "", "error during connect")
            return subprocess.CompletedProcess(argv, 0, "abc\n" * self.containers, "")
        if argv[1:3] == ["desktop", "stop"]:
            self.holds.append(self.held())
            self.engine = False
            return subprocess.CompletedProcess(argv, self.codes.get("stop", 0), "", "")
        if argv[1:3] == ["desktop", "start"]:
            return subprocess.CompletedProcess(argv, self.codes.get("start", 0), "", "nope")
        if "--id" in argv:
            app = argv[argv.index("--id") + 1]
            out = self.said.get(app, "")
            return subprocess.CompletedProcess(
                argv, self.codes.get(app, 0), out, "installer failed"
            )
        if "--scope" in argv and argv[argv.index("--scope") + 1] == worker.USER_SCOPE:
            return subprocess.CompletedProcess(argv, self.listing_code, self.user_listing, "")
        return subprocess.CompletedProcess(argv, self.listing_code, self.listing, "")

    def held(self) -> str:
        return apps.docker_hold.held(self.logs, self.clock)

    def ask(self, verb):
        self.asks.append(verb)
        self.holds.append(self.held())
        stamp = apps.stamp(self.clock + 300)
        self.log += "".join(f"{stamp}Z {verb}: {line}\n" for line in self.worker_says)
        return self.request

    def sleep(self, seconds):
        self.clock += seconds

    @property
    def host(self):
        return apps.Host(
            run=self.run,
            which=self.on_path.get,
            idle=lambda: self.idle_for,
            ask=self.ask,
            read_log=lambda: self.log,
            clock=lambda: self.clock,
            sleep=self.sleep,
            online=lambda: self.is_online,
            logs=self.logs,
            packages=self.packages,
            uv_receipt=self.packages.parent / "uv-receipt.json",
        )

    def ran(self, *words) -> bool:
        return any(call[1 : 1 + len(words)] == list(words) for call in self.calls)

    @property
    def upgraded(self) -> list[str]:
        acts = ("upgrade", "install")
        return [
            call[call.index("--id") + 1]
            for call in self.calls
            if "--id" in call and call[1] in acts
        ]


@pytest.fixture(autouse=True)
def own_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(Machine, "logs", tmp_path / "hold")
    monkeypatch.setattr(Machine, "packages", tmp_path / "Packages")


def run(machine: Machine, yes: bool = True):
    return apps.run_pass(yes, machine.host, windows=True)


def test_a_dry_run_upgrades_nothing_and_asks_nobody():
    machine = Machine()
    report = run(machine, yes=False)
    assert machine.upgraded == [] and machine.asks == []
    assert not machine.ran("desktop", "stop")
    assert "  would upgrade astral-sh.uv 0.12.18 -> 0.13.10" in report.lines
    assert "  would upgrade Docker.DockerDesktop 4.98.0 -> 4.100.1" in report.lines
    assert "  would upgrade OpenJS.NodeJS.18 18.15.0 -> 19.0.1" in report.lines
    assert not report.failed


def test_the_user_apps_are_upgraded_here_and_the_rest_asked_of_the_worker():
    machine = Machine()
    report = run(machine)
    assert machine.upgraded == ["astral-sh.uv"]
    assert machine.asks == ["upgrade-machine-apps"]
    assert "  upgraded astral-sh.uv 0.12.18 -> 0.13.10" in report.lines
    assert (
        "    roll back with: winget install --id astral-sh.uv --exact --version 0.12.18 --force"
        in report.lines
    )
    assert not report.failed


def test_every_app_winget_lists_is_planned_and_split_by_scope():
    """2026-12-14: 7-Zip, Tailscale, VS Code and the .NET runtimes sat behind on every PC
    because they were on no list; and a held major (WSL 2 to 3) waited for nobody."""
    machine = Machine()
    report = run(machine, yes=False)
    assert "  would upgrade 7zip.7zip 22.01 -> 26.06" in report.lines
    plan = machine_plan()
    assert [app for app, *_ in plan.upgrades] == [
        "Docker.DockerDesktop",
        "GitHub.cli",
        "OpenJS.NodeJS.18",
        "7zip.7zip",
    ]
    assert worker.plan_apps(USER_LISTING).upgrades == (("astral-sh.uv", "0.12.18", "0.13.10"),)
    run(machine)
    assert machine.upgraded == ["astral-sh.uv"], "the per-machine apps are the worker's"
    upgrade = next(call for call in machine.calls if "--id" in call and call[1] == "upgrade")
    assert upgrade[upgrade.index("--scope") + 1] == worker.USER_SCOPE


def test_a_node_winget_calls_current_in_its_own_major_is_still_asked_for():
    """2026-12-23: with nothing listed behind, the pass said every app was current over a
    Node 18 out of support, and never asked the worker."""
    machine = Machine(
        listing=NOTHING,
        user_listing=NOTHING,
        engine=False,
        worker_says=("upgraded OpenJS.NodeJS.LTS 18.20.8 -> 26.15.1",),
    )
    machine.said = {
        "OpenJS.NodeJS.": "Node.js OpenJS.NodeJS.18 18.20.8\r\n",
        "OpenJS.NodeJS.LTS": "Version: 26.15.1\r\n",
    }
    assert "  would upgrade OpenJS.NodeJS.LTS 18.20.8 -> 26.15.1" in run(machine, yes=False).lines
    report = run(machine)
    assert machine.asks == ["upgrade-machine-apps"]
    assert (
        "    roll back with: uninstall it, then winget install --id OpenJS.NodeJS.18 "
        "--exact --version 18.20.8" in report.lines
    )


def test_both_listings_are_read_and_a_failed_user_listing_leaves_the_rest_to_the_worker():
    machine = Machine()
    run(machine)
    scopes = [
        call[call.index("--scope") + 1] if "--scope" in call else ""
        for call in machine.calls
        if call[1:2] == ["upgrade"] and "--id" not in call
    ]
    assert scopes == ["", worker.USER_SCOPE]
    machine = Machine(user_listing="")
    report = run(machine)
    assert report.failed
    assert "  FAILED: winget's user listing: exit 0" in report.lines
    assert machine.upgraded == [] and machine.asks == ["upgrade-machine-apps"]


def test_the_per_user_stage_stops_starting_upgrades_once_its_budget_is_gone():
    machine = Machine(
        user_listing=USER_LISTING + "Signal  OpenWhisperSystems.Signal  8.36.0  8.38.0\r\n"
    )
    clock = iter([NOW, NOW, NOW + apps.USER_BUDGET + 1])
    host = machine.host
    host.clock = lambda: next(clock, NOW + apps.USER_BUDGET + 1)
    report = apps.Report()
    plan = worker.plan_apps(machine.user_listing)
    apps.upgrade_user_apps(WINGET, plan, report, host)
    assert machine.upgraded == ["astral-sh.uv"]
    assert (
        "  held OpenWhisperSystems.Signal 8.36.0 -> 8.38.0: out of time, left for the next night"
        in report.lines
    )


def test_an_idle_docker_is_stopped_for_the_worker_and_started_again():
    machine = Machine()
    report = run(machine)
    stop = next(i for i, c in enumerate(machine.calls) if c[1:3] == ["desktop", "stop"])
    start = next(i for i, c in enumerate(machine.calls) if c[1:3] == ["desktop", "start"])
    assert stop < start
    assert "  started Docker Desktop again" in report.lines
    assert "  upgraded GitHub.cli 2.101.0 -> 2.106.0" in report.lines
    assert (
        "    roll back with: winget install --id GitHub.cli --exact --version 2.101.0 --force"
        in report.lines
    )


def test_docker_is_started_at_normal_priority_and_nothing_before_it_is(monkeypatch):
    """2026-12-25: two PCs' Docker ran below normal from this job's start of it on. The
    upgrades before it stay behind whoever is at the PC."""
    machine = Machine()
    raised: list[int] = []
    monkeypatch.setattr(apps.low_priority, "normal", lambda: raised.append(len(machine.calls)))
    run(machine)
    start = next(i for i, c in enumerate(machine.calls) if c[1:3] == ["desktop", "start"])
    assert raised == [start], "raised once, right before the start"


def test_docker_is_held_from_before_its_stop_until_it_is_started_again():
    """0b86b5c0, desktop-b9fc8vp: stopped at 05:15, revived by the collectors pass at
    05:17, and held by the worker at 05:20 as running."""
    machine = Machine()
    run(machine)
    assert machine.holds == [apps.HOLD_WHY, apps.HOLD_WHY], "at the stop, and at the worker"
    assert machine.held() == "", "released once Docker is back"


@pytest.mark.parametrize("codes", [{"stop": 1}, {"start": 1}])
def test_a_docker_that_would_not_stop_or_start_is_left_to_the_collectors_pass(codes):
    machine = Machine(codes=codes)
    run(machine)
    assert machine.held() == ""


def test_an_unanswered_worker_keeps_the_hold_which_ends_by_itself():
    machine = Machine(worker_says=())
    run(machine)
    assert machine.held() == apps.HOLD_WHY
    machine.clock = NOW + apps.HOLD_FOR
    assert machine.held() == ""


def test_an_app_only_an_administrator_may_update_is_the_workers_not_a_failure():
    """Claude on both PCs, 2026-12-15: an MSIX with a service in it, refused 0x80073d28."""
    machine = Machine(listing=USER_LISTING, codes={"astral-sh.uv": 1})
    machine.said["astral-sh.uv"] = "Installer failed with exit code: 0x80073D28\n"
    report = run(machine)
    line = "held astral-sh.uv 0.12.18 -> 0.13.10: only an administrator may update it"
    assert f"  {line}" in report.lines and not report.failed
    assert machine.asks == ["upgrade-machine-apps"], "asked though nothing else is behind"


def test_an_app_the_worker_upgraded_after_the_hold_is_not_behind():
    held = "  held Anthropic.Claude 1.4 -> 19.9: only an administrator may update it\n"
    assert apps.behind_in(held) == {"Anthropic.Claude"}
    assert apps.behind_in(held + "  upgraded Anthropic.Claude 1.4.0 -> 19.9\n") == set()


def test_only_the_worker_lines_of_this_request_are_reported():
    report = run(Machine())
    assert not any("Git.Git" in line for line in report.lines)


@pytest.mark.parametrize(
    ("idle", "containers", "why"),
    [
        (60.0, 0, "someone is using this PC"),
        (None, 0, "someone is using this PC"),
        (60.0, 2, "someone is using this PC"),
        (3600.0, None, "Docker does not answer"),
    ],
)
def test_a_busy_docker_is_never_stopped_but_the_rest_still_upgrades(idle, containers, why):
    machine = Machine(idle=idle, containers=containers)
    report = run(machine)
    assert not machine.ran("desktop", "stop") and not machine.ran("desktop", "start")
    assert f"  held Docker and WSL for another night: {why}" in report.lines
    assert machine.asks == ["upgrade-machine-apps"]
    assert not report.failed


def test_running_containers_do_not_hold_docker_on_an_idle_pc_even_on_the_first_night(tmp_path):
    """The owner's call, 2026-12-14: three nights of waiting bought nothing, since the
    fourth stopped them anyway, and left Docker three days behind each release."""
    machine = Machine(containers=2)
    assert apps.main(["--yes"], machine.host, tmp_path, windows=True) == 0
    stop = next(i for i, c in enumerate(machine.calls) if c[1:3] == ["desktop", "stop"])
    start = next(i for i, c in enumerate(machine.calls) if c[1:3] == ["desktop", "start"])
    again = next(i for i, c in enumerate(machine.calls) if c[1:2] == ["start"])
    assert stop < start < again
    assert machine.calls[again] == [DOCKER, "start", "abc", "abc"]
    text = (tmp_path / apps.ARTIFACT).read_text(encoding="utf-8")
    assert "  stopped 2 running container(s) with it: each is started again after" in text
    assert "  started 2 container(s) again" in text


def test_a_docker_that_is_not_running_is_neither_stopped_nor_started():
    machine = Machine(engine=False)
    run(machine)
    assert not machine.ran("desktop", "stop") and not machine.ran("desktop", "start")
    assert not machine.ran("ps", "--quiet")
    assert machine.asks == ["upgrade-machine-apps"]


def test_docker_is_not_stopped_when_neither_docker_nor_wsl_is_behind():
    machine = Machine(listing=LISTING.replace("4.98.0", "4.100.1"))
    run(machine)
    assert not machine.ran("desktop", "stop")


def test_a_worker_that_never_answers_leaves_docker_stopped_and_says_so():
    """It may be mid-install: starting Docker under its own installer is the worse failure."""
    machine = Machine(worker_says=())
    report = run(machine)
    assert not machine.ran("desktop", "start")
    assert report.failed
    assert f"  the worker did not answer within {apps.WAIT_FOR // 60} minutes" in report.lines
    assert machine.clock >= NOW + apps.WAIT_FOR


def test_a_worker_that_is_not_installed_is_reported_not_failed():
    """`elevated_request` notes it for `fix_elevated.py`, which makes it a person's step."""
    machine = Machine(request="the elevated worker is not installed on this PC: ...")
    report = run(machine)
    assert not report.failed
    assert machine.clock == NOW, "nothing is waited for"
    assert machine.ran("desktop", "start"), "a Docker it stopped is started again"


DROPPED = f"a machine app is behind; {worker.DROPPED}"
WSL_BEHIND = LISTING + "WSL             Microsoft.WSL         2.6.3.0   3.0.5      winget\r\n"


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ({"worker_says": (DROPPED,)}, "the worker's rate limit dropped the request"),
        ({"worker_says": ()}, "the worker did not answer"),
        (
            {"request": "the elevated worker is not installed on this PC"},
            "the worker was not asked",
        ),
    ],
)
def test_a_request_that_moved_nothing_names_every_app_it_left_behind(said, why):
    """desktop-ml5f3pj, 2026-12-25: three nights of dropped requests, and `--measure`
    read 0, since no line named Docker or WSL."""
    report = run(Machine(listing=WSL_BEHIND, **said))
    assert f"  held Docker.DockerDesktop 4.98.0 -> 4.100.1: {why}" in report.lines
    assert f"  held Microsoft.WSL: {why}" in report.lines
    assert {"Docker.DockerDesktop", "Microsoft.WSL"} <= apps.behind_in("\n".join(report.lines))


def test_every_planned_app_the_worker_says_nothing_of_is_named():
    """desktop-b9fc8vp, 2026-12: qBittorrent was in the job's listing and not in the
    worker's, so night after night neither upgraded it nor wrote a line about it."""
    plan = machine_plan(WSL_BEHIND)
    assert len(plan.upgrades) > 1
    assert apps.left_behind(plan, True, [worker.LEFT_ALONE]) == [
        *(
            f"held {app} {old} -> {new}: the worker found nothing behind"
            for app, old, new in plan.upgrades
        ),
        "held Microsoft.WSL: the worker found nothing behind",
    ]
    said = [f"upgraded {app} {old} -> {new}" for app, old, new in plan.upgrades[1:]]
    said.append("held Microsoft.WSL: Docker is running")
    app, old, new = plan.upgrades[0]
    assert apps.left_behind(plan, True, said) == [
        f"held {app} {old} -> {new}: the worker did not name it"
    ]
    everything = [*said, f"FAILED (exit 0x1) {app} {old} -> {new}"]
    assert apps.left_behind(plan, True, everything) == []


def test_a_docker_that_will_not_stop_holds_and_is_not_started():
    machine = Machine(codes={"stop": 1})
    machine.engine = True
    report = run(machine)
    assert not machine.ran("desktop", "start")
    assert any("would not stop" in line for line in report.lines)


def test_a_docker_that_will_not_start_again_is_a_failure():
    report = run(Machine(codes={"start": 1}))
    assert report.failed
    assert "  Docker Desktop did not start again: nope" in report.lines


def test_a_failed_user_upgrade_is_a_failure_and_the_rest_still_runs():
    machine = Machine(codes={"astral-sh.uv": 1})
    report = run(machine)
    assert report.failed
    assert machine.asks == ["upgrade-machine-apps"]
    assert "  FAILED astral-sh.uv 0.12.18 -> 0.13.10: installer failed" in report.lines


def slow_machine(needs: int) -> tuple[Machine, list[int]]:
    """A machine whose uv upgrade takes `needs` seconds, and the bound each try was given."""
    bounds: list[int] = []

    class Slow(Machine):
        def run(self, argv, timeout):
            done = super().run(argv, timeout)
            if "--id" not in argv or argv[1] in ("list", "show"):
                return done
            bounds.append(timeout)
            self.clock += min(needs, timeout)
            if needs <= timeout:
                return done
            return subprocess.CompletedProcess(argv, 1, "", f"{apps.TIMED_OUT} {timeout}s")

    return Slow(), bounds


def test_an_upgrade_too_slow_for_its_turn_is_finished_last_with_the_time_left():
    """beebcac6: Ollama's 2 GB took longer than half an hour to download, so every night
    killed it midway and the next began again from nothing."""
    machine, bounds = slow_machine(70 * 60)
    report = run(machine)
    assert not report.failed, report.lines
    assert machine.upgraded == ["astral-sh.uv", "astral-sh.uv"]
    assert bounds[0] == worker.UPGRADE_TIMEOUT < 70 * 60 < bounds[1] < apps.PASS_BUDGET
    done = report.lines.index("  upgraded astral-sh.uv 0.12.18 -> 0.13.10")
    assert done > report.lines.index("  started Docker Desktop again"), "Docker never waits"
    assert "astral-sh.uv" not in apps.behind_in("\n".join(report.lines))


def held_machine(held: int) -> tuple[Machine, list[int]]:
    """A machine whose first uv upgrade outlasts its turn, and whose installer then keeps
    its files open for `held` more seconds; and the clock at each try after it."""
    tries: list[int] = []

    class Held(Machine):
        let_go = 0

        def run(self, argv, timeout):
            done = super().run(argv, timeout)
            if "--id" not in argv or argv[1] in ("list", "show"):
                return done
            if not self.let_go:
                self.clock += timeout
                self.let_go = self.clock + held
                return subprocess.CompletedProcess(argv, 1, "", f"{apps.TIMED_OUT} {timeout}s")
            tries.append(self.clock)
            if self.clock < self.let_go:
                said = f"{apps.IN_USE} : The process cannot access the file"
                return subprocess.CompletedProcess(argv, 1, said, "")
            return subprocess.CompletedProcess(argv, worker.WINGET_NO_UPDATE, "", "")

    return Held(), tries


def test_the_second_try_waits_out_the_installer_the_first_left_running():
    """3283fa48: ending winget left Ollama's setup running, so the second try found its
    files open and failed, three minutes before that setup finished the upgrade."""
    machine, tries = held_machine(12 * 60)
    report = run(machine)
    assert not report.failed, report.lines
    assert "  upgraded astral-sh.uv 0.12.18 -> 0.13.10" in report.lines
    assert len(tries) > 1


def test_files_nothing_lets_go_of_are_a_failure_with_the_pass_over_in_time():
    machine, tries = held_machine(10**6)
    report = run(machine)
    assert report.causes == ["astral-sh.uv did not upgrade"]
    assert tries[-1] - tries[0] <= apps.INSTALLER_WAIT


def test_an_upgrade_slower_than_the_whole_pass_is_a_failure():
    machine, bounds = slow_machine(10**6)
    report = run(machine)
    assert report.failed and report.causes == ["astral-sh.uv did not upgrade"]
    assert sum(bounds) <= apps.PASS_BUDGET
    assert "astral-sh.uv" in apps.behind_in("\n".join(report.lines))


def test_a_slow_upgrade_with_no_time_left_fails_without_a_second_try():
    machine, report = Machine(), apps.Report()
    slow = [("A.App", "1", "2")]
    apps.finish_slow_apps(WINGET, slow, NOW + worker.UPGRADE_TIMEOUT, report, machine.host)
    assert machine.upgraded == [] and report.failed
    assert "no time was left to try again" in report.lines[0]


def test_report_upgrade_says_how_each_one_ended():
    def ended(code, said=""):
        report = apps.Report()
        done = subprocess.CompletedProcess([], code, "", said)
        return apps.report_upgrade(("A.App", "1", "2"), done, report), report

    assert ended(0)[0] is False and not ended(0)[1].failed
    refused, report = ended(1, f"exit code: {apps.NEEDS_ADMIN}")
    assert refused and not report.failed
    refused, report = ended(1, "boom")
    assert not refused and report.lines == ["  FAILED A.App 1 -> 2: boom"]
    # 234d3473: alex-pc's Windows App Runtime frameworks, every night from 2026-12-16.
    said = "No applicable installer found; see logs for more details."
    refused, report = ended(0x8A150010, said)
    assert not refused and not report.failed
    assert report.lines == ["  skipped A.App 1 -> 2: winget has no installer for it here"]


@pytest.mark.parametrize(
    ("processes", "why"),
    [
        ("uv.exe|\r\n", "uv.exe is running"),
        ("UVX.EXE|\r\n", "uvx.exe is running"),
        (None, "the running processes could not be listed"),
    ],
)
def test_a_running_uv_holds_its_upgrade_rather_than_failing_it(processes, why):
    # 2026-12-01: winget's portable install deleted uv.exe under a running `uv run` and
    # got `Access is denied`, which failed the whole night.
    machine = Machine(processes=processes)
    report = run(machine)
    assert "astral-sh.uv" not in machine.upgraded
    assert f"  held astral-sh.uv 0.12.18 -> 0.13.10: {why}" in report.lines
    assert machine.asks == ["upgrade-machine-apps"]
    assert not report.failed


def test_processes_are_listed_only_when_an_upgrade_could_be_blocked():
    machine = Machine(user_listing=USER_LISTING.replace("0.13.10", "0.12.18"))
    run(machine)
    assert apps.RUNNING not in [tuple(call) for call in machine.calls]


@pytest.mark.parametrize(
    ("runs", "held"),
    [
        ("Packages/Syncthing.Sy_x/syncthing.exe", True),
        ("Links/syncthing.exe", True),
        ("", True),  # Windows would not say where it runs from
        ("../syncthing.exe", False),  # alex-pc's second Claude Code, which held winget's
        (None, False),
    ],
)
def test_a_portable_is_held_while_a_program_of_its_package_runs(runs, held):
    """9b3bc281: Syncthing runs all day, and winget deleted the link it is started by
    before failing on the running program."""
    listing = USER_LISTING.replace("astral-sh.uv", "Syncthing.Sy")
    machine = Machine(user_listing=listing)
    if runs is not None:
        path = (machine.packages.parent / runs).resolve() if runs else ""
        machine.processes = f"Syncthing.exe|{path}\r\n"
    folder = machine.packages / "Syncthing.Sy_Microsoft.Winget.Source_8wekyb3d8bbwe" / "v2.1.7"
    folder.mkdir(parents=True)
    (folder / "syncthing.exe").write_bytes(b"")
    report = run(machine)
    line = "  held Syncthing.Sy 0.12.18 -> 0.13.10: syncthing.exe is running"
    assert (line in report.lines) is held, report.lines
    assert ("Syncthing.Sy" in machine.upgraded) is not held
    assert not report.failed


def test_portable_images_are_the_programs_in_the_apps_own_package(tmp_path):
    for name in ("A.App_src/bin/Tool.EXE", "A.App_src/readme.txt", "A.AppTwo_src/other.exe"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"")
    assert apps.portable_images("A.App", tmp_path) == frozenset({"tool.exe"})
    assert apps.portable_images("GitHub.cli", tmp_path / "none") == frozenset()
    assert "uv.exe" in apps.portable_images("astral-sh.uv", tmp_path)


def test_the_busy_questions_answer_directly(tmp_path):
    uv = apps.USER_APP_IMAGES["astral-sh.uv"]
    assert apps.app_busy(frozenset(), None, tmp_path) == ""
    assert apps.app_busy(uv, {"python.exe": {""}}, tmp_path) == ""
    both = {"uv.exe": {""}, "uvw.exe": {str(tmp_path / "a" / "uvw.exe")}}
    assert apps.app_busy(uv, both, tmp_path) == "uv.exe, uvw.exe is running"
    assert apps.running_images(Machine(processes="").run) is None
    assert apps.running_images(Machine(processes="A.exe|x\r\na.EXE|\r\n\r\n").run) == {
        "a.exe": {"x", ""}
    }
    assert apps.runs_from("", tmp_path)
    assert apps.runs_from(str(tmp_path / "a" / "b.exe"), tmp_path)
    assert not apps.runs_from(str(tmp_path / "b.exe"), tmp_path / "a")


def standalone(machine: Machine, newer: str = "Would update uv from v0.13.14 to v0.14.0") -> Path:
    """`machine` with a uv its own installer put there, saying `newer` of itself."""
    folder = machine.packages.parent / "bin"
    machine.on_path["uv"] = str(folder / "uv.exe")
    machine.said["uv-newer"] = f"info: Checking for updates...\n{newer}\n"
    receipt = machine.host.uv_receipt
    receipt.write_text(json.dumps({"install_prefix": str(folder)}), encoding="utf-8")
    return folder


def uv_night(machine: Machine, yes: bool = True):
    report = apps.Report()
    apps.upgrade_uv(yes, report, machine.host)
    return report, [call[1:] for call in machine.calls if call[1:3] == ["self", "update"]]


def test_a_uv_its_own_installer_put_here_updates_itself():
    """alex-pc's uv is not winget's, so its listing never named it and nothing moved it."""
    machine = Machine()
    standalone(machine)
    report, asked = uv_night(machine)
    assert asked == [["self", "update", "--dry-run"], ["self", "update", "0.14.0"]]
    assert report.lines == [
        "  upgraded uv 0.13.14 -> 0.14.0",
        "    roll back with: uv self update 0.13.14",
    ]
    report, asked = uv_night(machine, yes=False)
    assert report.lines == ["  would upgrade uv 0.13.14 -> 0.14.0"]


def test_a_uv_that_is_current_or_somebody_elses_is_left_alone():
    machine = Machine()
    standalone(machine, "You're already on version v0.14.0 of uv (the latest version).")
    assert uv_night(machine)[0].lines == []
    machine = Machine()
    standalone(machine)
    machine.on_path["uv"] = UV
    assert uv_night(machine) == (apps.Report(), [])
    machine.host.uv_receipt.write_text("[]", encoding="utf-8")
    assert not apps.self_installed(UV, machine.host.uv_receipt)
    assert not apps.self_installed(UV, machine.packages / "absent.json")


@pytest.mark.parametrize(("where", "held"), [("bin", True), ("other", False)])
def test_a_uv_that_runs_holds_its_own_update_and_no_other_uv_does(where, held):
    machine = Machine()
    path = standalone(machine).parent / where / "uv.exe"
    machine.processes = f"uv.exe|{path}\r\n"
    report, asked = uv_night(machine)
    line = "  held uv 0.13.14 -> 0.14.0: uv.exe is running"
    assert (line in report.lines) is held and not report.failed
    assert len(asked) == (1 if held else 2)


@pytest.mark.parametrize("step", ["uv-newer", "uv-self"])
@pytest.mark.parametrize(("online", "said"), [(True, "FAILED"), (False, "offline")])
def test_a_uv_update_that_fails_is_a_failure_unless_offline(step, online, said):
    machine = Machine(codes={step: 1}, online=online)
    standalone(machine)
    machine.said[step] = machine.said.get(step, "") + "error: no route"
    report, _asked = uv_night(machine)
    assert report.lines == [f"  {said}: uv self update: error: no route"]
    assert report.failed is online


def test_winget_saying_no_update_after_all_is_not_a_failure():
    assert not run(Machine(codes={"astral-sh.uv": worker.WINGET_NO_UPDATE})).failed


@pytest.mark.parametrize(("online", "failed"), [(False, False), (True, True)])
def test_a_listing_that_fails_offline_is_an_ordinary_night(online, failed):
    machine = Machine(listing="", listing_code=1, online=online)
    report = run(machine)
    assert report.failed is failed
    assert machine.asks == []


def test_no_winget_is_a_failure_that_says_how_to_fix_it():
    machine = Machine()
    host = machine.host
    host.which = lambda _name: None
    report = apps.run_pass(True, host, windows=True)
    assert report.failed and "App Installer" in report.lines[0]


def test_off_windows_it_does_nothing():
    machine = Machine()
    report = apps.run_pass(True, machine.host, windows=False)
    assert machine.calls == [] and not report.failed


def test_nothing_behind_asks_nobody_and_says_so():
    machine = Machine(listing="Name  Id  Version  Available  Source\r\n", user_listing=NOTHING)
    report = run(machine)
    assert machine.asks == [] and machine.upgraded == []
    assert report.lines == [f"  {apps.CURRENT}"]


def test_a_missing_pwsh_is_installed_per_user_from_the_store():
    """7745458d: a PC without PowerShell 7 ran none of agent-terminal's tab tests, and
    nothing installed it."""
    machine = Machine(pwsh=False)
    report = run(machine)
    store = [call for call in machine.calls if "install" in call]
    assert store == [list(apps.install_argv(WINGET, "9MZ1SNWT0N5D", "msstore"))]
    assert "  installed 9MZ1SNWT0N5D: pwsh was not on PATH" in report.lines
    assert not report.failed


def test_a_pwsh_already_on_path_is_left_alone():
    machine = Machine()
    run(machine)
    assert not any("install" in call for call in machine.calls)


def test_a_dry_run_says_it_would_install_pwsh_and_installs_nothing():
    machine = Machine(pwsh=False)
    report = run(machine, yes=False)
    assert not any("install" in call for call in machine.calls)
    assert "  would install 9MZ1SNWT0N5D: pwsh is not on PATH" in report.lines


def test_a_failed_pwsh_install_is_a_failure_that_names_it():
    machine = Machine(pwsh=False, codes={"9MZ1SNWT0N5D": 1})
    report = run(machine)
    assert report.failed
    assert "  FAILED to install 9MZ1SNWT0N5D for pwsh: installer failed" in report.lines


def test_install_missing_installs_only_what_is_absent_and_says_each():
    machine = Machine(pwsh=False)
    report = apps.Report()
    apps.install_missing(WINGET, True, report, machine.host)
    assert report.lines == ["  installed 9MZ1SNWT0N5D: pwsh was not on PATH"]
    report = apps.Report()
    apps.install_missing(WINGET, True, report, Machine().host)
    assert report.lines == []


def test_the_install_is_unattended_and_names_its_source():
    argv = apps.install_argv("winget.exe", "9MZ1SNWT0N5D", "msstore")
    assert argv[:7] == (
        "winget.exe",
        "install",
        "--id",
        "9MZ1SNWT0N5D",
        "--exact",
        "--source",
        "msstore",
    )
    assert "--silent" in argv and "--accept-package-agreements" in argv
    assert "--disable-interactivity" in argv


def test_worker_lines_are_this_verbs_since_the_request():
    log = (
        "2026-11-30T04:59:59Z upgrade-machine-apps: before\n"
        "2026-11-30T05:01:00Z restart-wsl-service: other verb\n"
        "2026-11-30T05:01:00Z upgrade-machine-apps: after\n"
    )
    assert apps.worker_lines(log, "2026-11-30T05:00:00") == ["after"]


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("upgraded GitHub.cli 2.101.0 -> 2.106.0", ("GitHub.cli", "2.101.0")),
        (
            "upgraded Zoom.Zoom.EXE 7.1.9 (48550) -> 7.3.0 (55624)",
            ("Zoom.Zoom.EXE", "7.1.9 (48550)"),
        ),
        ("held GitHub.cli 2.101.0 -> 2.106.0: Docker is running", None),
        ("FAILED (exit 0x1) GitHub.cli 2.101.0 -> 2.106.0", None),
    ],
)
def test_only_an_upgraded_line_gets_a_rollback(line, found):
    assert apps.moved(line) == found


def test_the_artifact_keeps_earlier_runs_newest_first(tmp_path):
    def clock(hour):
        return lambda: _dt.datetime(2026, 11, 30, hour, 0)

    for hour in (5, 6):
        machine = Machine()
        assert apps.main(["--yes"], machine.host, tmp_path, clock(hour), windows=True) == 0
    text = (tmp_path / apps.ARTIFACT).read_text(encoding="utf-8")
    assert text.index("2026-11-30 06:00") < text.index("2026-11-30 05:00")


def test_a_failed_run_exits_one_and_says_what_failed(tmp_path, capsys):
    """50679cf8: `machine-apps: FAILED; see ...` alone filed every cause as one group, and
    named none. `log-wrap` reads the `error:` line, which carries no version."""
    codes = {"astral-sh.uv": 1, "uv-upgrade": 2}
    machine = Machine(codes=codes, pythons_after=("3.14.8",))
    assert apps.main(["--yes"], machine.host, tmp_path, windows=True) == 1
    out = capsys.readouterr().out
    said = out.splitlines()[-1]
    assert said == "error: astral-sh.uv did not upgrade, uv python upgrade"
    assert "|  FAILED astral-sh.uv 0.12.18 -> 0.13.10: installer failed" in out.splitlines()
    assert load_script("scripts/log-wrap.py").cause_said(out) == said


def test_the_small_pieces_answer_directly(tmp_path):
    assert apps.read_worker_log(str(tmp_path / "missing.log")) == ""
    (tmp_path / "w.log").write_text("x\n", encoding="utf-8")
    assert apps.read_worker_log(str(tmp_path / "w.log")) == "x\n"
    assert apps.run_command(["definitely-not-a-program-here"]).returncode == 1
    assert apps.stamp(0) == "1970-01-01T00:00:00"
    assert apps.asked("upgrade-machine-apps requested: soon")
    assert not apps.asked("the elevated worker is not installed")
    assert apps.rollback("GitHub.cli", "2.1") == (
        "winget install --id GitHub.cli --exact --version 2.1 --force"
    )
    assert '--version "7.1.9 (48550)" --force' in apps.rollback("Zoom.Zoom.EXE", "7.1.9 (48550)")
    done = subprocess.CompletedProcess([], 3, "", "")
    assert apps.last_line(done) == "exit 3"
    plan = worker.plan_apps(USER_LISTING)
    assert apps.describe_plan(plan, "upgrade") == ["  upgrade astral-sh.uv 0.12.18 -> 0.13.10"]


def test_docker_questions_answer_directly():
    machine = Machine(containers=3)
    assert apps.engine_running(machine.run)
    assert apps.containers(DOCKER, machine.run) == 3
    assert apps.docker_busy(None, machine.host) == "Docker's CLI is not on PATH"
    assert apps.docker_busy(DOCKER, machine.host) == "", "containers are no reason"
    assert apps.docker_busy(DOCKER, Machine(containers=None).host) == "Docker does not answer"


def test_the_elevated_stage_and_wait_answer_directly():
    machine = Machine()
    report = apps.Report()
    plan = machine_plan()
    apps.elevated_stage(plan, report, machine.host)
    assert machine.asks == ["upgrade-machine-apps"]
    assert apps.wait_for_worker("2099-01-01T00:00:00", machine.host, wait=60) == []
    report = apps.Report()
    apps.upgrade_user_apps(WINGET, worker.plan_apps(USER_LISTING), report, machine.host)
    assert machine.upgraded[-1] == "astral-sh.uv"


def test_docker_is_stopped_only_when_the_plan_needs_it_and_nobody_uses_it():
    machines = machine_plan()
    report = apps.Report()
    assert apps.stop_docker(machines, DOCKER, report, Machine().host) == []
    assert report.lines == ["  stopped Docker Desktop for its upgrade"]
    users = worker.plan_apps(USER_LISTING)
    assert apps.stop_docker(users, DOCKER, apps.Report(), Machine().host) is None
    report = apps.Report()
    assert apps.stop_docker(machines, None, report, Machine().host) is None
    assert report.lines == ["  held Docker and WSL for another night: Docker's CLI is not on PATH"]


def test_someone_at_the_pc_holds_docker_whatever_runs_in_it():
    plan = machine_plan()
    busy = Machine(containers=2, idle=60.0)
    report = apps.Report()
    assert apps.stop_docker(plan, DOCKER, report, busy.host) is None
    assert report.lines == ["  held Docker and WSL for another night: someone is using this PC"]
    assert not busy.ran("desktop", "stop")
    assert apps.stop_docker(plan, DOCKER, apps.Report(), Machine(containers=2).host) == [
        "abc",
        "abc",
    ]


# --- uv's Pythons ---------------------------------------------------------------


def test_uvs_pythons_are_upgraded_each_with_its_rollback():
    machine = Machine(pythons=("3.14.7", "3.12.14"), pythons_after=("3.14.7", "3.14.8", "3.12.14"))
    report = run(machine)
    assert machine.ran("python", "upgrade")
    assert "  upgraded Python 3.14.7 -> 3.14.8 (uv)" in report.lines
    assert "    roll back with: uv python uninstall 3.14.8" in report.lines
    assert not report.failed


@pytest.mark.parametrize("code", [0, 2])
def test_a_moved_python_is_made_startable_over_ssh_again_after_the_upgrade(code):
    """uv makes the junction afresh, unelevated, so an SSH login is refused it once more."""
    machine = Machine(
        pythons=("3.14.7",), pythons_after=("3.14.7", "3.14.8"), codes={"ssh-python": code}
    )
    report = run(machine)
    ran = [call[1:3] for call in machine.calls]
    assert ran.index(["python", "upgrade"]) < ran.index([str(apps.SSH_PYTHON), "--yes"])
    assert apps.SSH_PYTHON.is_file()
    assert "  install-ssh-python: said" in report.lines
    assert not report.failed, "installers.py files its failure, daily"


@pytest.mark.parametrize("over", [{}, {"pythons_after": ("3.14.8",), "codes": {"uv-upgrade": 2}}])
def test_no_moved_python_leaves_uvs_junctions_alone(over):
    machine = Machine(pythons=("3.14.7",), **over)
    run(machine)
    assert not machine.ran(str(apps.SSH_PYTHON))


def test_uv_with_nothing_newer_says_nothing():
    report = run(Machine(listing="Name  Id  Version  Available\r\n", user_listing=NOTHING))
    assert report.lines == [f"  {apps.CURRENT}"]


def test_a_dry_run_says_it_would_upgrade_uvs_pythons_and_does_not():
    machine = Machine(pythons=("3.14.7", "3.12.14"), pythons_after=("3.14.8", "3.12.15"))
    report = run(machine, yes=False)
    assert "  would run uv python upgrade 3.12 3.14" in report.lines
    assert not machine.ran("python", "upgrade")


def test_a_python_already_at_its_newest_patch_is_never_touched():
    """dd60d3f3: `uv python upgrade` re-pointed 3.12's folder with nothing to install, and
    social-scraper, starting that second, had no standard library."""
    machine = Machine(pythons=("3.12.16", "3.14.10"), pythons_after=("3.12.16", "3.14.11"))
    machine.uv_offers = ["3.12.15", "3.14.12a1", "3.15.3"]
    assert apps.pythons_behind(UV, {"3.12.16", "3.14.10"}, machine.host) == ["3.14"]
    run(machine)
    [upgrade] = [call for call in machine.calls if call[1:3] == ["python", "upgrade"]]
    assert upgrade[3:] == ["3.14"]
    current = Machine()
    run(current)
    assert not current.ran("python", "upgrade")
    unread = Machine(codes={"uv-list": 1})
    assert apps.pythons_behind(UV, {"3.14.7"}, unread.host) is None


@pytest.mark.parametrize("pythons", [None, ()])
def test_no_uv_or_no_uv_python_is_nothing_to_do(pythons):
    machine = Machine(pythons=pythons)
    run(machine)
    assert not machine.ran("python", "upgrade")


@pytest.mark.parametrize(("online", "failed"), [(False, False), (True, True)])
def test_a_failed_uv_upgrade_fails_unless_offline_and_winget_still_runs(online, failed):
    machine = Machine(codes={"uv-upgrade": 2}, online=online, pythons_after=("3.14.8",))
    report = run(machine)
    word = "offline" if not online else "FAILED"
    assert f"  {word}: uv python upgrade: error: failed to fetch" in report.lines
    assert report.failed is failed
    assert machine.upgraded == ["astral-sh.uv"]


def test_an_unreadable_uv_listing_is_a_failure():
    report = run(Machine(codes={"uv-list": 1}))
    assert report.failed
    assert "  FAILED: uv's list of its Pythons could not be read" in report.lines


def test_python_moves_pair_each_new_patch_with_its_minors_newest():
    assert apps.python_moves({"3.14.7", "3.14.6", "3.12.14"}, {"3.14.10", "3.14.7"}) == [
        ("3.14.7", "3.14.10")
    ]
    assert apps.python_moves({"3.12.14"}, {"3.13.1"}) == [], "a new minor is no move"
    assert apps.version_key("3.14.10") > apps.version_key("3.14.9")
    assert apps.minor_of("3.14.7") == "3.14"


def test_containers_that_will_not_start_again_are_a_failure_and_a_left_docker_keeps_them():
    machine = Machine(containers=1)
    report = apps.Report()
    apps.start_containers(DOCKER, [], report, machine.host)
    assert report.lines == [] and not machine.ran("start")
    machine.listing_code, machine.containers = 1, 0
    apps.start_containers(DOCKER, ["abc"], report, machine.host)
    assert report.failed and report.lines[0].startswith("  containers did not start again")
    silent = Machine(containers=1, worker_says=())
    plan = machine_plan()
    report = apps.Report()
    apps.elevated_stage(plan, report, silent.host)
    assert not silent.ran("start") and report.failed


def test_a_container_its_restart_policy_started_first_is_started_not_a_failure():
    """2026-12-11: `unless-stopped` had the engine start a container as Docker Desktop came
    up, `docker start` failed on it, and the night was filed though all three ran."""
    machine = Machine(containers=2)
    machine.listing_code = 1
    report = apps.Report()
    apps.start_containers(DOCKER, ["abc", "abc"], report, machine.host)
    assert report.lines == ["  started 2 container(s) again"] and not report.failed
    gone = Machine(containers=None)
    gone.listing_code = 1
    apps.start_containers(DOCKER, ["abc"], report, gone.host)
    assert report.failed
    assert apps.still_down(DOCKER, ["abc", "def"], Machine(containers=1).host) == ["def"]


def test_a_listing_is_read_or_the_report_says_why_not():
    report = apps.Report()
    assert apps.read_listing(WINGET, report, Machine().host) == LISTING
    assert report.lines == []
    machine = Machine(listing="", listing_code=1, online=False)
    assert apps.read_listing(WINGET, report, machine.host) == ""
    assert report.lines[0].startswith("  offline: winget's listing:") and not report.failed


def test_the_artifact_is_written_under_logs(tmp_path):
    path = apps.write_artifact("=== x\n", tmp_path)
    assert path == tmp_path / apps.ARTIFACT


def test_the_wait_outlasts_a_whole_worker_run():
    """The worker fires every five minutes and may run for its whole time limit."""
    installer = load_script("scripts/install-elevated-worker.py")
    limit = int(installer.TIME_LIMIT.removeprefix("PT").removesuffix("M")) * 60
    assert apps.WAIT_FOR > installer.INTERVAL_MINUTES * 60 + limit


def test_container_ids_lists_the_running_ids_and_none_when_docker_does_not_answer():
    def answering(argv, _timeout):
        return subprocess.CompletedProcess(argv, 0, "abc\n\ndef \n", "")

    def refusing(argv, _timeout):
        return subprocess.CompletedProcess(argv, 1, "", "error during connect")

    assert apps.container_ids("docker", answering) == ["abc", "def"]
    assert apps.container_ids("docker", refusing) is None


BEHIND_RUNS = (
    "=== 2026-12-14 05:05\n"
    "  held astral-sh.uv 0.13.14 -> 0.13.15: uv.exe is running\n"
    "  held Docker and WSL for another night: 4 containers running\n"
    "  held Docker.DockerDesktop 4.98.0 -> 4.102.0: Docker is running\n"
    "  held Microsoft.WSL: Docker is running\n"
    "=== 2026-12-13 05:05\n"
    "  FAILED (exit 0x7c) Docker.DockerDesktop 4.98.0 -> 4.102.0\n"
    "  held Microsoft.WSL: out of time, left for the next request\n"
    "  FAILED: winget's listing: exit 1\n"
    "=== 2026-12-12 05:05\n"
    "  held Docker.DockerDesktop 4.98.0 -> 4.102.0: Docker is running\n"
    "  upgraded GitHub.cli 2.101.0 -> 2.106.0\n"
)


def test_a_run_names_the_apps_it_left_behind_held_or_failed():
    first = BEHIND_RUNS.split("=== 2026-12-13")[0]
    assert apps.behind_in(first) == {"astral-sh.uv", "Docker.DockerDesktop", "Microsoft.WSL"}
    assert apps.behind_in("  upgraded GitHub.cli 1 -> 2\n  FAILED to install x for y\n") == set()


def test_nights_behind_counts_each_apps_newest_streak():
    """The check's reading: an app left behind night after night is the failure the owner
    named, whatever held it."""
    assert apps.nights_behind(BEHIND_RUNS) == {
        "Docker.DockerDesktop": 3,
        "Microsoft.WSL": 2,
        "astral-sh.uv": 1,
    }
    assert apps.nights_behind("") == {}
    assert apps.nights_behind(f"=== 2026-12-15 05:05\n  {apps.CURRENT}\n" + BEHIND_RUNS) == {}


def test_measure_prints_the_readings_the_check_bounds(tmp_path, capsys):
    assert apps.measure("")[-2:] == ["nights_behind = 0", "apps_behind = 0"]
    (tmp_path / apps.ARTIFACT).parent.mkdir(parents=True)
    (tmp_path / apps.ARTIFACT).write_text(BEHIND_RUNS, encoding="utf-8")
    assert apps.main(["--measure"], Machine().host, tmp_path, windows=True) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2:] == ["nights_behind = 3", "apps_behind = 3"]
    assert "  Docker.DockerDesktop: 3 night(s)" in out


def test_a_retry_the_same_day_is_not_another_night():
    """An idle retry (`due`) writes a second run for the day; the check counts days."""
    retried = (
        "=== 2026-12-15 13:30\n"
        "  held Docker.DockerDesktop 4.98.0 -> 4.103.0: Docker is running\n"
        "=== 2026-12-15 09:10\n"
        "  held Docker.DockerDesktop 4.98.0 -> 4.103.0: Docker is running\n"
    )
    assert apps.nights_behind(retried + BEHIND_RUNS)["Docker.DockerDesktop"] == 4
    # Before 05:00 is still the day before's pass.
    early = "=== 2026-12-15 03:00\n  held Docker.DockerDesktop 1 -> 2: Docker is running\n"
    assert apps.nights_behind(early + BEHIND_RUNS)["Docker.DockerDesktop"] == 3


SHUT_DOWN_AT_NIGHT = (
    "=== 2026-12-18 12:48\n"
    f"  {apps.HELD_FOR}someone is using this PC\n"
    "  held Docker.DockerDesktop 4.98.0 -> 4.103.0: Docker is running\n"
    "=== 2026-12-17 12:05\n"
    f"  {apps.HELD_FOR}someone is using this PC\n"
)


@pytest.mark.parametrize(
    ("previous", "moment", "idle", "runs"),
    [
        # The owner's desk: the catch-up held Docker at boot; a half-hour away lets it go.
        (SHUT_DOWN_AT_NIGHT, (2026, 12, 18, 15, 0), apps.IDLE_FOR, True),
        (SHUT_DOWN_AT_NIGHT, (2026, 12, 18, 15, 0), apps.IDLE_FOR - 1, False),
        (SHUT_DOWN_AT_NIGHT, (2026, 12, 18, 15, 0), None, False),
        # A new day is due whoever is at the PC.
        (SHUT_DOWN_AT_NIGHT, (2026, 12, 19, 5, 0), 0.0, True),
        # 04:45 is still the 18th's pass day, already run.
        (SHUT_DOWN_AT_NIGHT, (2026, 12, 19, 4, 45), 0.0, False),
        ("", (2026, 12, 19, 9, 0), 0.0, True),
        # Run today, nothing held for use: every other fire leaves it.
        (f"=== 2026-12-18 05:00\n  {apps.CURRENT}\n", (2026, 12, 18, 15, 0), 9999.0, False),
        # The day's pass ran earlier, so a Docker hold in yesterday's run is not retried.
        (
            f"=== 2026-12-18 05:00\n  {apps.CURRENT}\n"
            + SHUT_DOWN_AT_NIGHT[SHUT_DOWN_AT_NIGHT.index("=== 2026-12-17") :],
            (2026, 12, 18, 15, 0),
            9999.0,
            False,
        ),
    ],
)
def test_a_fire_runs_the_pass_once_a_day_and_again_only_for_docker_held_for_use(
    previous, moment, idle, runs
):
    assert bool(apps.due(previous, _dt.datetime(*moment), idle)) is runs


def test_a_fire_that_is_not_due_writes_nothing_and_touches_nothing(tmp_path, capsys):
    """A no-op fire written as a run would count toward `nights_behind`, and run winget."""
    (tmp_path / apps.ARTIFACT).parent.mkdir(parents=True)
    (tmp_path / apps.ARTIFACT).write_text(SHUT_DOWN_AT_NIGHT, encoding="utf-8")
    machine = Machine(idle=60.0)
    at = lambda: _dt.datetime(2026, 12, 18, 15, 0)
    assert apps.main(["--yes", "--when-due"], machine.host, tmp_path, at, windows=True) == 0
    assert (tmp_path / apps.ARTIFACT).read_text(encoding="utf-8") == SHUT_DOWN_AT_NIGHT
    assert machine.calls == []
    assert capsys.readouterr().out.strip() == "machine-apps: not due"


def test_an_idle_retry_stops_docker_for_its_upgrade(tmp_path):
    (tmp_path / apps.ARTIFACT).parent.mkdir(parents=True)
    (tmp_path / apps.ARTIFACT).write_text(SHUT_DOWN_AT_NIGHT, encoding="utf-8")
    machine = Machine()
    at = lambda: _dt.datetime(2026, 12, 18, 15, 0)
    assert apps.main(["--yes", "--when-due"], machine.host, tmp_path, at, windows=True) == 0
    text = (tmp_path / apps.ARTIFACT).read_text(encoding="utf-8")
    assert text.startswith("=== 2026-12-18 15:00")
    assert apps.HELD_FOR_USE not in apps.last_run(text)[1]
    assert apps.due(text, at(), 9999.0) == ""


def test_day_start_is_five_today_or_five_yesterday():
    assert apps.day_start(_dt.datetime(2026, 12, 18, 5, 0)) == _dt.datetime(2026, 12, 18, 5)
    assert apps.day_start(_dt.datetime(2026, 12, 18, 4, 59)) == _dt.datetime(2026, 12, 17, 5)


def test_last_run_is_the_newest_block_and_none_before_any():
    when, body = apps.last_run(SHUT_DOWN_AT_NIGHT)
    assert when == _dt.datetime(2026, 12, 18, 12, 48)
    assert "4.103.0" in body and "2026-12-17" not in body
    assert apps.last_run("") is None


def test_read_artifact_is_empty_before_any_run_and_the_last_block_after(tmp_path):
    assert apps.read_artifact(tmp_path) == ""
    apps.write_artifact("block one\n", tmp_path)
    assert apps.read_artifact(tmp_path).startswith("block one\n")


def test_uv_pythons_reads_the_versions_and_none_for_an_unreadable_listing():
    machine = Machine(pythons=("3.14.7", "3.12.14"))
    assert apps.uv_pythons(UV, machine.host) == {"3.14.7", "3.12.14"}
    assert apps.uv_pythons(UV, Machine(codes={"uv-list": 1}).host) is None


def test_upgrade_pythons_says_each_move_with_its_rollback_and_a_dry_run_moves_nothing():
    machine = Machine(pythons=("3.14.7",), pythons_after=("3.14.7", "3.14.8"))
    report = apps.Report()
    apps.upgrade_pythons(True, report, machine.host)
    assert "  upgraded Python 3.14.7 -> 3.14.8 (uv)" in report.lines and not report.failed
    assert "    roll back with: uv python uninstall 3.14.8" in report.lines
    dry = Machine(pythons=("3.14.7",), pythons_after=("3.14.8",))
    quiet = apps.Report()
    apps.upgrade_pythons(False, quiet, dry.host)
    assert quiet.lines == ["  would run uv python upgrade 3.14"]
    assert not dry.ran("python", "upgrade")
    nothing = apps.Report()
    apps.upgrade_pythons(True, nothing, Machine(pythons=None).host)
    assert nothing.lines == []
