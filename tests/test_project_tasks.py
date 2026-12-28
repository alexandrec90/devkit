"""Which project owns which scheduled task, and which hand-made task nobody owns."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "hooks"))

import project_tasks

HEADER = ["HostName", "TaskName", "Author", "Last Result"]


def _csv(*rows: tuple[str, str]) -> str:
    """`schtasks /Query /FO CSV /V`, cut to the columns read, header repeated as it is."""
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    writer.writerow(HEADER)
    for name, author in rows:
        writer.writerow(["PC", name, author, "0"])
    writer.writerow(HEADER)
    return out.getvalue()


MACHINE = _csv(
    ("\\D2R Net Logger", "N/A"),
    ("\\Hardware Health Check", ""),
    ("\\SeaweedFS data-lake pool", "N/A"),
    ("\\devkit-tray", "devkit"),
    ("\\devkit-scratch", "N/A"),
    ("\\NvDriverUpdateCheckDaily_{B2FE}", "NVIDIA Corporation"),
    ("\\Microsoft\\Windows\\Maps\\MapsUpdateTask", "N/A"),
    ("\\Hardware Health Check", ""),
)


@pytest.fixture(autouse=True)
def _no_remote_projects(monkeypatch):
    """The CLI asks GitHub about each registered project this PC carries no checkout of;
    the real registry and origin are this machine's, so none is asked here."""
    import fix_verify

    monkeypatch.setattr(fix_verify, "elsewhere", lambda devkit_dir: {})


def test_a_project_with_no_checkout_here_claims_off_its_default_branch():
    """5782fe75, c58105a0: alex-pc runs data-lake's pool and offline-ai's router with no
    checkout of either, so both were filed as nobody's tasks."""
    manifests = {
        "o/data-lake": '[schedule]\ntasks = ["SeaweedFS data-lake pool"]\n',
        "o/offline-ai": '[schedule]\ntasks = ["offline-ai-router"]\n',
        "o/broken": "[schedule\n",
        "o/none": "",
    }
    remote = {"data-lake": "o/data-lake", "offline-ai": "o/offline-ai", "broken": "o/broken"}
    remote["none"] = "o/none"
    assert project_tasks.declared_remotely(remote, manifests.get) == {
        "SeaweedFS data-lake pool": "data-lake",
        "offline-ai-router": "offline-ai",
    }
    assert project_tasks.declared_remotely({}, lambda slug: 1 / 0) == {}, "nothing asked"


def test_a_project_github_could_not_answer_for_leaves_ownership_unknown():
    """830c2de3, e4b99995: a pass running the fix above still filed both tasks as
    nobody's, because a `gh` that failed read as a project claiming nothing."""
    manifests = {"o/data-lake": '[schedule]\ntasks = ["SeaweedFS data-lake pool"]\n'}
    remote = {"data-lake": "o/data-lake", "offline-ai": "o/offline-ai"}
    assert project_tasks.declared_remotely(remote, manifests.get) is None


def test_github_manifest_is_the_raw_file_or_none(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        code = 0 if "o/has" in argv[2] else 1
        stderr = "gh: Not Found (HTTP 404)" if "o/none" in argv[2] else "gh: timeout"
        return subprocess.CompletedProcess(
            argv, code, "[schedule]\n" if code == 0 else "", "" if code == 0 else stderr
        )

    monkeypatch.setattr(project_tasks.subprocess, "run", run)
    assert project_tasks.github_manifest("o/has") == "[schedule]\n"
    assert project_tasks.github_manifest("o/none") == "", "GitHub says it has none"
    assert project_tasks.github_manifest("o/down") is None, "gh could not answer"
    assert calls[0][:3] == ["gh", "api", "repos/o/has/contents/.devkit.toml"]
    monkeypatch.setattr(
        project_tasks.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    assert project_tasks.github_manifest("o/has") is None


def _project(root: Path, name: str, manifest: str | None) -> None:
    (root / name).mkdir()
    if manifest is not None:
        (root / name / ".devkit.toml").write_text(manifest, encoding="utf-8")


def test_a_project_claims_the_tasks_its_manifest_names(tmp_path):
    _project(tmp_path, "data-lake", '[schedule]\ntasks = ["SeaweedFS data-lake pool"]\n')
    _project(tmp_path, "host-scripts", '[schedule]\ntasks = ["D2R Net Logger", " "]\n')
    _project(tmp_path, "roguelike", "[python]\nversion = '3.12'\n")
    _project(tmp_path, "bare", None)
    owners = project_tasks.declared(tmp_path, ["data-lake", "host-scripts", "roguelike", "bare"])
    assert owners == {
        "SeaweedFS data-lake pool": "data-lake",
        "D2R Net Logger": "host-scripts",
    }, "a blank name claims nothing, and a project with no [schedule] claims nothing"


def test_a_task_two_projects_claim_stays_with_the_first(tmp_path):
    _project(tmp_path, "a", '[schedule]\ntasks = ["Pool"]\n')
    _project(tmp_path, "b", '[schedule]\ntasks = ["Pool"]\n')
    assert project_tasks.declared(tmp_path, ["b", "a"]) == {"Pool": "b"}


def test_a_registered_project_missing_from_disk_claims_nothing(tmp_path):
    assert project_tasks.declared(tmp_path, ["not-cloned-here"]) == {}


def test_a_malformed_claim_is_the_neutral_default(tmp_path):
    _project(tmp_path, "x", '[schedule]\ntasks = "Pool"\n')
    assert project_tasks.declared(tmp_path, ["x"]) == {}


def test_a_merged_claim_the_checkout_has_not_pulled_still_claims(tmp_path):
    # 002f2388: host-scripts' claim merged, its checkout stayed behind, and the next pass
    # filed "Dell Idle Blank" as unowned again.
    _project(tmp_path, "host-scripts", '[schedule]\ntasks = ["D2R Net Logger"]\n')
    merged = '[schedule]\ntasks = ["D2R Net Logger", "Dell Idle Blank"]\n'
    owners = project_tasks.declared(tmp_path, ["host-scripts"], committed=lambda _: merged)
    assert owners == {"D2R Net Logger": "host-scripts", "Dell Idle Blank": "host-scripts"}


def test_a_claim_only_the_working_tree_has_still_claims(tmp_path):
    _project(tmp_path, "x", '[schedule]\ntasks = ["Local"]\n')
    owners = project_tasks.declared(tmp_path, ["x"], committed=lambda _: "[python]\n")
    assert owners == {"Local": "x"}


def test_an_unparseable_committed_manifest_claims_nothing(tmp_path):
    _project(tmp_path, "x", None)
    assert project_tasks.declared(tmp_path, ["x"], committed=lambda _: "[schedule\n") == {}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_committed_manifest_reads_the_default_branch_not_the_working_tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".devkit.toml").write_text('[schedule]\ntasks = ["Merged"]\n', encoding="utf-8")
    _git(repo, "add", ".devkit.toml")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "claim")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / ".devkit.toml").write_text("[python]\n", encoding="utf-8")
    assert project_tasks.committed_manifest(repo) == '[schedule]\ntasks = ["Merged"]\n'


def test_committed_manifest_is_none_with_no_remote_branch(tmp_path):
    _git(tmp_path, "init", "-q")
    assert project_tasks.committed_manifest(tmp_path) is None


def test_hand_made_is_the_root_tasks_with_no_author():
    assert project_tasks.hand_made(MACHINE) == [
        "D2R Net Logger",
        "Hardware Health Check",
        "SeaweedFS data-lake pool",
        "devkit-scratch",
    ], "vendors' tasks, Windows' subfolders and the repeated header are not a person's"


def test_unowned_leaves_out_devkits_jobs_and_every_claimed_task():
    assert project_tasks.unowned(MACHINE, ["SeaweedFS data-lake pool"]) == [
        "D2R Net Logger",
        "Hardware Health Check",
    ]


def test_the_cli_prints_each_claim_then_what_is_unowned(tmp_path, monkeypatch, capsys):
    """Off the project registry and the projects root: no workspace file is read."""
    import project_registry

    _project(tmp_path, "data-lake", '[schedule]\ntasks = ["SeaweedFS data-lake pool"]\n')
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: ["data-lake"])
    monkeypatch.setattr(project_registry, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: MACHINE)
    assert project_tasks.main([]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "data-lake: SeaweedFS data-lake pool",
        "UNOWNED: D2R Net Logger",
        "UNOWNED: Hardware Health Check",
    ]
    monkeypatch.setattr(project_registry, "projects_root", lambda root: tmp_path / "absent")
    assert project_tasks.main([]) == 2


def test_gits_own_updater_is_a_vendors_task_not_a_persons():
    """a7f49a45: Git for Windows' installer registers its updater with no Author."""
    machine = _csv(("\\Git for Windows Updater", "N/A"), ("\\RDP Jiggler", "N/A"))
    assert project_tasks.unowned(machine, []) == ["RDP Jiggler"]


EDGE_HELPER = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\PlatformExperiencesHelper"
    r"\platform_experiences_helper.exe"
)


def test_a_task_running_only_an_installed_program_is_not_asked_about():
    """b3186f30, 941ed96f, 4e316065: Edge's own tasks, registered with no Author."""
    stdout = io.StringIO()
    rows = csv.writer(stdout)
    rows.writerow(["TaskName", "Author", "Task To Run"])
    rows.writerow(["\\PlatformExperiencesHelper_Daily", "N/A", EDGE_HELPER])
    rows.writerow(["\\PlatformExperiencesHelper_Metrics", "N/A", f"{EDGE_HELPER} --edge-upload"])
    rows.writerow(["\\Mine", "N/A", r"C:\Program Files\PowerShell\7\pwsh.exe -File C:\me\x.ps1"])
    assert project_tasks.unowned(stdout.getvalue(), []) == ["Mine"]


def test_a_task_with_no_trigger_is_not_asked_about():
    """d5a4346c: an SSH session registered `as-alexa-once` with no trigger, to run one
    command in the desktop session, and removed it when the command ended."""
    stdout = io.StringIO()
    rows = csv.writer(stdout)
    rows.writerow(["TaskName", "Author", "Schedule Type"])
    rows.writerow(["\\as-alexa-once", "N/A", "On demand only"])
    rows.writerow(["\\Mine", "N/A", "Daily"])
    rows.writerow(["\\Watcher", "N/A", "When an event occurs"])
    assert project_tasks.unowned(stdout.getvalue(), []) == ["Mine", "Watcher"]


def test_standing_names_a_task_only_once_it_has_been_unowned_long_enough(tmp_path):
    wait = project_tasks.UNOWNED_AFTER
    assert project_tasks.standing(["Probe", "Kept"], tmp_path, 1000.0) == []
    assert project_tasks.standing(["Kept"], tmp_path, 1000.0 + wait - 1) == []
    assert project_tasks.standing(["Probe", "Kept"], tmp_path, 1000.0 + wait) == ["Kept"], (
        "one missing from a pass starts again"
    )
    held = json.loads((tmp_path / project_tasks.UNOWNED_SEEN).read_text(encoding="utf-8"))
    assert held == {"Kept": 1000.0, "Probe": 1000.0 + wait}
    assert project_tasks.standing([], tmp_path, 1000.0 + wait) == []
    assert project_tasks.standing(["Kept"], tmp_path, 1000.0 + wait) == []


@pytest.mark.parametrize("held", ["not json", "[]", '{"A": "soon"}', '{"A": 9e9}'])
def test_standing_waits_on_a_record_it_cannot_use(tmp_path, held):
    path = tmp_path / project_tasks.UNOWNED_SEEN
    path.parent.mkdir()
    path.write_text(held, encoding="utf-8")
    wait = project_tasks.UNOWNED_AFTER
    assert project_tasks.standing(["A"], tmp_path, 1000.0, write=False) == []
    assert path.read_text(encoding="utf-8") == held, "a read-only pass writes nothing"
    assert project_tasks.standing(["A"], tmp_path, 1000.0) == []
    assert project_tasks.standing(["A"], tmp_path, 1000.0 + wait) == ["A"]


def test_standing_survives_a_folder_it_cannot_write(tmp_path):
    (tmp_path / "logs").write_text("a file where the folder goes", encoding="utf-8")
    assert project_tasks.standing(["A"], tmp_path, 1000.0) == []


JOBS = r"C:\Users\me\.claude\jobs"


def _jobs(monkeypatch, **ages: float) -> None:
    """The job folders under `JOBS`, by how many seconds ago each session was last heard.

    The scheduler's paths are Windows' on every OS the suite runs on. A folder under
    `tmp_path` has no drive letter in CI, which no real task's path lacks."""
    heard = {f"{JOBS}\\{name}": time.time() - age for name, age in ages.items()}
    monkeypatch.setattr(
        project_tasks, "session_heard", lambda folder: heard.get(folder.replace("/", "\\"))
    )


def test_session_heard_is_when_the_jobs_state_was_last_written(tmp_path):
    assert project_tasks.session_heard(str(tmp_path)) is None
    assert project_tasks.session_heard(str(tmp_path / "gone")) is None
    state = tmp_path / "state.json"
    state.write_text("{}", encoding="utf-8")
    os.utime(state, (1_000_000, 1_000_000))
    assert project_tasks.session_heard(str(tmp_path)) == 1_000_000


def test_a_live_sessions_scratch_task_is_not_asked_about(monkeypatch):
    """ef8e8156 and five more: a QA session timed six tasks running a script in its job
    folder for nine minutes, and a pass in between filed each as nobody's."""
    _jobs(monkeypatch, ac2627de=60, bd3738ef=project_tasks.SESSION_GRACE + 60)
    live, left, gone = (rf"{JOBS}\{name}" for name in ("ac2627de", "bd3738ef", "deleted0"))
    python = r"C:\Python314\pythonw.exe"
    stdout = io.StringIO()
    rows = csv.writer(stdout)
    rows.writerow(["TaskName", "Author", "Task To Run"])
    rows.writerow(["\\qa-race", "N/A", rf"{python} {live}\tmp\hang.py child"])
    rows.writerow(["\\left-behind", "N/A", rf"{python} {left}\tmp\hang.py child"])
    rows.writerow(["\\job-deleted", "N/A", rf"{python} {gone}\tmp\hang.py child"])
    several = {
        "two-live": [rf"{python} {live}\tmp\hang.py", rf"{python} {live}\tmp\next.py"],
        "two-mixed": [rf"{python} {live}\tmp\hang.py", rf"{python} C:\me\x.py"],
        "two-unread": [],
    }
    for name in several:  # what the scheduler prints for one, 2026-12-28
        rows.writerow([f"\\{name}", "N/A", project_tasks.SEVERAL_ACTIONS])
    monkeypatch.setattr(project_tasks, "commands_of", several.__getitem__)
    assert project_tasks.unowned(stdout.getvalue(), []) == [
        "job-deleted",
        "left-behind",
        "two-mixed",
        "two-unread",
    ], "one its session left behind is still a finding"


@pytest.mark.parametrize(
    "script",
    [
        rf"{JOBS}\ac2627de\tmp\x.py",
        rf'"{JOBS}\ac2627de\tmp\x.py"',
        "C:/Users/me/.claude/jobs/ac2627de/tmp/x.py",
    ],
    ids=["bare", "quoted", "slashes"],
)
def test_a_session_scratch_action_is_read_however_its_path_is_spelled(monkeypatch, script):
    _jobs(monkeypatch, ac2627de=60)
    assert project_tasks.runs_session_scratch(rf"C:\Python314\python.exe {script} --a")
    assert not project_tasks.runs_session_scratch("")
    assert not project_tasks.runs_session_scratch(r"C:\me\x.py")


@pytest.mark.parametrize(
    ("action", "installed"),
    [
        (EDGE_HELPER, True),
        (f'"{EDGE_HELPER}" --edge-upload-metrics', True),
        (f"{EDGE_HELPER} ; {EDGE_HELPER} /ua", True),
        (f"{EDGE_HELPER} ; C:\\me\\x.exe", False),
        (r"C:\Program Files\PowerShell\7\pwsh.exe -Command C:\me\x.exe", False),
        (r"C:\Program Files\PowerShell\7\pwsh.exe -Command Restart-Service", False),
        (r"C:\Program Files\Python\python.exe tools\x.exe", False),
        (r"C:\ProgramData\netlog\netlog.exe", False),
        ("COM handler", False),
        ("", False),
    ],
)
def test_runs_only_installed_needs_a_program_and_bare_flags(action, installed):
    assert project_tasks.runs_only_installed(action) is installed


def _machine_file(root: Path, values: object) -> None:
    import project_registry

    (root / project_registry.MACHINE_FILE_NAME).write_text(
        values if isinstance(values, str) else json.dumps(values), encoding="utf-8"
    )


def test_a_pcs_own_tasks_are_read_off_its_machine_file(tmp_path):
    """23b96228: a work VM's keep-alive script has no place in a public repository."""
    assert project_tasks.personal(tmp_path) == frozenset(), "no machine file, none"
    _machine_file(tmp_path, {project_tasks.PERSONAL_SETTING: ["RDP Jiggler", 3]})
    assert project_tasks.personal(tmp_path) == {"RDP Jiggler"}
    _machine_file(tmp_path, {project_tasks.PERSONAL_SETTING: "RDP Jiggler"})
    assert project_tasks.personal(tmp_path) == frozenset(), "not a list: none"
    _machine_file(tmp_path, "{")
    assert project_tasks.personal(tmp_path) == frozenset(), "unreadable: every task is asked"


def test_the_cli_names_a_pcs_own_tasks_and_leaves_them_out(tmp_path, monkeypatch, capsys):
    import project_registry

    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: [])
    monkeypatch.setattr(project_registry, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: MACHINE)
    _machine_file(tmp_path, {project_tasks.PERSONAL_SETTING: ["D2R Net Logger"]})
    assert project_tasks.main([]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "personal: D2R Net Logger",
        "UNOWNED: Hardware Health Check",
        "UNOWNED: SeaweedFS data-lake pool",
    ]


def _with_actions(*rows: tuple[str, str]) -> str:
    """`schtasks /Query /FO CSV /V` cut to a task's name and its `Task To Run`."""
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL)
    writer.writerow(["TaskName", "Task To Run"])
    for name, action in rows:
        writer.writerow([name, action])
    writer.writerow(["TaskName", "Task To Run"])
    return out.getvalue()


IDLE_OFF = r"powershell.exe -File C:\ProgramData\monitor-idle\off.ps1"


def test_actions_names_what_each_root_task_runs(monkeypatch):
    """d8acaabd: the unowned row named only the task, so its script was found by hand. The
    scheduler prints a row per trigger, and no command of a task that has several."""
    asked: list[str] = []
    several = {"Two Step": ["a.exe", "b.exe", "a.exe"], "Unread": []}
    monkeypatch.setattr(
        project_tasks, "commands_of", lambda name: asked.append(name) or several[name]
    )
    stdout = _with_actions(
        ("\\Monitor Idle Off", IDLE_OFF),
        ("\\Monitor Idle Off", IDLE_OFF),
        ("\\Two Step", project_tasks.SEVERAL_ACTIONS),
        ("\\Two Step", project_tasks.SEVERAL_ACTIONS),
        ("\\Unread", project_tasks.SEVERAL_ACTIONS),
        ("\\Microsoft\\Windows\\Maps\\MapsUpdateTask", "maps.exe"),
        ("\\COM Handler", "N/A"),
        ("\\Blank", ""),
    )
    assert project_tasks.actions(stdout) == {
        "Monitor Idle Off": IDLE_OFF,
        "Two Step": "a.exe ; b.exe",
        "Unread": project_tasks.SEVERAL_ACTIONS,
    }
    assert asked == ["Two Step", "Unread"], "each asked about once"
    assert project_tasks.actions("") == {}


def test_commands_of_reads_the_tasks_document(monkeypatch):
    said = subprocess.CompletedProcess(
        [], 0, "<Exec><Command>a.exe</Command></Exec>\n<Exec><Command>b.exe</Command></Exec>", ""
    )
    asked: list[list[str]] = []
    monkeypatch.setattr(
        project_tasks.subprocess, "run", lambda argv, **_k: asked.append(argv) or said
    )
    assert project_tasks.commands_of("Two Step") == ["a.exe", "b.exe"]
    assert asked == [["schtasks", "/Query", "/TN", "Two Step", "/XML"]]
    said.returncode = 1
    assert project_tasks.commands_of("Two Step") == [], "deleted since it was listed"

    def absent(*_a, **_k):
        raise FileNotFoundError("schtasks")

    monkeypatch.setattr(project_tasks.subprocess, "run", absent)
    assert project_tasks.commands_of("Two Step") == []


def test_actions_on_machine_is_empty_when_the_scheduler_cannot_be_asked(monkeypatch):
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: None)
    assert project_tasks.actions_on_machine() == {}
    stdout = _with_actions(("\\Monitor Idle Off", IDLE_OFF))
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: stdout)
    assert project_tasks.actions_on_machine() == {"Monitor Idle Off": IDLE_OFF}


def test_the_cli_says_what_an_unowned_task_runs(tmp_path, monkeypatch, capsys):
    import project_registry

    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: [])
    monkeypatch.setattr(project_registry, "projects_root", lambda root: tmp_path)
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: MACHINE)
    monkeypatch.setattr(project_tasks, "actions_on_machine", lambda: {"D2R Net Logger": "x.exe"})
    _machine_file(tmp_path, {project_tasks.PERSONAL_SETTING: []})
    assert project_tasks.main([]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "UNOWNED: D2R Net Logger -- runs: x.exe",
        "UNOWNED: Hardware Health Check",
        "UNOWNED: SeaweedFS data-lake pool",
    ]


def test_a_scheduler_that_cannot_be_asked_reports_nothing_unowned(monkeypatch):
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: None)
    assert project_tasks.unowned_on_machine([]) == []
    monkeypatch.setattr(project_tasks.schedule_health, "scheduler_csv", lambda: MACHINE)
    assert project_tasks.unowned_on_machine(["D2R Net Logger", "SeaweedFS data-lake pool"]) == [
        "Hardware Health Check"
    ]
