"""The after-merge tests' world: real git against bare repositories standing in for GitHub.

The queue's promises are about refs -- what is read from where, what is pushed, what is
left behind -- so its tests drive real git, and `gh`, the session launch, the session's
end and the clock are the seams. A module rather than a `conftest.py`, for the reason
`support.py` gives.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import project_registry
from support import load_script

after_merge_pass = load_script("scripts/after-merge-pass.py")
am = after_merge_pass.after_merge
jc = after_merge_pass.job_claims
triage = after_merge_pass.triage
fix_reports = after_merge_pass.fix_reports

PLENTY = 32 * 1024
PLENTY_DISK = jc.DISK_FLOOR_MB * 8
DAY = 86_400.0
TOUCH = 'run = "echo ran>> ran.txt"\nwhen = "merged"\n'


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def out(cwd: Path, *args: str) -> str:
    return git(cwd, *args).stdout.strip()


# Where a pytest process keeps the projects its worlds are copied from, beside the tests'
# own temp folders.
TEMPLATES = "after-merge-templates"


def commit_file(seed: Path, path: str, text: str) -> None:
    target = seed / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "--no-verify", "-m", f"write {path}")


def project_template(where: Path, name: str) -> Path:
    """`where`, holding `name`'s remote, seed and clone, built on the first call.

    A git call costs a tenth of a second on Windows and a push half of one, and these two
    test files made up a third of a medium tier run that had passed its 45-minute ceiling
    ten times in nine days (2026-12-23). So the projects are built once and copied, and
    the seed is the remote's own work tree: a commit there is on the remote's `main` with
    no push.
    """
    if where.is_dir():
        return where
    remote, seed = where / f"{name}.git", where / f"{name}-seed"
    seed.mkdir(parents=True)
    git(where, "init", "-q", "--bare", "-b", "main", str(remote))
    # A bare repository refuses a work tree, and one that is not refuses a push to the
    # branch it has checked out, which the passes under test may make.
    git(remote, "config", "core.bare", "false")
    git(remote, "config", "receive.denyCurrentBranch", "ignore")
    (seed / ".git").write_text(f"gitdir: ../{name}.git\n", encoding="utf-8", newline="\n")
    commit_file(seed, "README.md", "hello\n")
    git(where, "clone", "-q", remote.as_posix(), str(where / "checkout"))
    return where


class World:
    """One project on a remote, its static checkout, and what the seams were told."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.ws = base / "ws"
        self.ws.mkdir()
        self.launches: list[tuple[str, str]] = []
        self.trees: list[Path] = []
        self.launch_code = 0
        self.free_mb: int | None = PLENTY
        # The drive is a seam like memory: read for real, every heavy task in the suite
        # was held for disk on a PC under the floor, and 47 tests went red with it.
        self.free_disk_mb: int | None = PLENTY_DISK
        self.docker = False
        self.slept: list[float] = []
        self.merged_prs: set[tuple[str, int]] = set()
        self.merged_branches: set[str] = set()
        self.pr_states: dict[str, str] = {}
        self.host = "pc-a"
        self.spool = base / "spool"
        self.mode = "dispatch"
        self.session = fix_reports.WORKING
        # The trees the pass asked to stop an idle session in (`Seams.stop_in`).
        self.stopped: list[Path] = []
        self.clock: float | None = None
        self.projects: list[str] = []
        # What the SSH join was handed and answers: the real one writes `~/.ssh`.
        self.joins: list[Path] = []
        self.joined = after_merge_pass.fleet_ssh.Joined()
        # The devkit checkouts the ledger mirror was handed: the real one SSHes to peers.
        self.mirrored: list[Path] = []
        # And those the outcome watch looked at: the real one SSHes too, and tells the owner.
        self.watched: list[Path] = []
        # What `tailscale status --json` says, and how often it was read: the real one
        # asks this machine's Tailscale. "" is unreadable, so every host is unknown.
        self.tailnet_status = ""
        self.tailnet_reads = 0
        self.add_project("carameli")

    @property
    def devkit(self) -> Path:
        """This machine's own `logs/`: two PCs share nothing but the remote."""
        root = self.base / f"devkit-root-{self.host}"
        root.mkdir(exist_ok=True)
        return root

    def add_project(self, name: str) -> None:
        """`name` on a remote with one commit, and its static checkout, copied from the
        one this pytest process built (`project_template`)."""
        made = project_template(self.base.parent / TEMPLATES / name, name)
        shutil.copytree(made / f"{name}.git", self.base / f"{name}.git")
        shutil.copytree(made / f"{name}-seed", self.base / f"{name}-seed")
        shutil.copytree(made / "checkout", self.ws / name)
        config = self.ws / name / ".git" / "config"
        origin = (self.base / f"{name}.git").as_posix()
        told = config.read_text(encoding="utf-8")
        there = (made / f"{name}.git").as_posix()
        assert there in told, "the clone names its origin some other way: it would be shared"
        config.write_text(told.replace(there, origin), encoding="utf-8", newline="\n")
        self.projects.append(name)

    def write(self, project: str, path: str, text: str) -> None:
        """Commit `path` to `main` on the remote, as a merged PR would."""
        commit_file(self.base / f"{project}-seed", path, text)

    def remove(self, project: str, path: str) -> None:
        seed = self.base / f"{project}-seed"
        (seed / path).unlink()
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "--no-verify", "-m", f"revert {path}")

    def identity(self, path: str, project: str = "carameli") -> str:
        """The id the queue gives `path`: its path and the commit that added it."""
        seed = self.base / f"{project}-seed"
        added = out(seed, "log", "--diff-filter=A", "-1", "--format=%H", "--", path)
        return am.task_id(path, added)

    def queue(self, text: str, name: str = "job", project: str = "carameli") -> str:
        path = f"{am.QUEUE_DIR}/{name}.toml"
        self.write(project, path, text)
        return self.identity(path, project)

    def launch(self, task, board, prompt):
        """A launch that cuts a stamped tree, as the real one does."""
        self.launches.append((task.name, prompt))
        if self.launch_code:
            return self.launch_code, "the launcher said no"
        tree = self.base / "trees" / f"{task.name}-{len(self.trees)}"
        (tree / "logs").mkdir(parents=True)
        key = f"{am.SESSION_KEY}{am.seen_key(task)}"
        fix_reports.stamp(tree, key, "after-merge", problem=key, agent="claude-bg")
        self.trees.append(tree)
        return 0, "", str(tree), f"agent/after-merge-{task.name}-{len(self.trees)}"

    def stop_in(self, tree: Path) -> list[str]:
        """What stopping the idle session in `tree` would say: one stopped, by its tree."""
        self.stopped.append(tree)
        return [f"bg-{tree.name} in {tree}"]

    def ship_from(self, tree: Path) -> None:
        """What a session finishing does: an intent in its tree."""
        (tree / "logs" / "ship-intent.md").write_text("Subject\n\nBody\n", encoding="utf-8")

    def gh_for(self, path: Path):
        def gh(*args):
            if args[:1] == ("api",):
                number = int(args[1].rsplit("/", 1)[1])
                repo = args[1].split("/")[2]
                answer = "true" if (repo, number) in self.merged_prs else "false"
                return subprocess.CompletedProcess(args, 0, f"{answer}\n", "")
            if args[:2] == ("pr", "view"):
                state = self.pr_states.get(args[2], "")
                return subprocess.CompletedProcess(
                    args, 0 if state else 1, json.dumps({"state": state}), ""
                )
            if args[:2] == ("pr", "list") and "--head" in args:
                merged = args[args.index("--head") + 1] in self.merged_branches
                return subprocess.CompletedProcess(
                    args, 0, '[{"number": 1}]' if merged else "[]", ""
                )
            return subprocess.CompletedProcess(args, 0, "[]\n", "")

        return gh

    def join(self, devkit: Path, git) -> object:
        self.joins.append(devkit)
        return self.joined

    def mirror(self, devkit: Path) -> list[str]:
        self.mirrored.append(devkit)
        return [f"ledger-mirror: {devkit.name} read"]

    def watch(self, devkit: Path) -> list[str]:
        self.watched.append(devkit)
        return [f"outcome: {devkit.name} looked at"]

    def tailnet(self) -> str:
        self.tailnet_reads += 1
        return self.tailnet_status

    def now(self) -> float:
        return time.time() if self.clock is None else self.clock

    def advance(self, days: float) -> None:
        self.clock = self.now() + days * DAY

    def seams(self, **changes):
        base = after_merge_pass.Seams(
            root=self.devkit,
            host=self.host,
            now=self.now,
            sleep=self.slept.append,
            gh_for=self.gh_for,
            free_mb=lambda: self.free_mb,
            disk=lambda: self.free_disk_mb,
            docker=lambda: self.docker,
            env=lambda _name: False,
            launch=self.launch,
            session_of=lambda tree, now: self.session,
            stop_in=self.stop_in,
            provision=lambda tree: [],
            spool=self.spool,
            fleet=self.join,
            sessions=lambda devkit, git: after_merge_pass.session_sync.Watched(),
            mirror=self.mirror,
            watch=self.watch,
            tailnet=self.tailnet,
            over_budget=lambda _devkit, _pinned: "",
        )
        return replace(base, **changes)

    def run(self, **changes) -> int:
        seams = self.seams(**changes)
        code = after_merge_pass.run_pass(self.ws, [], seams)
        assert not [
            item for item in triage.load(seams.root) if "pass-step-crashed" in str(item.fields)
        ], "a step of the pass raised"
        return code

    def remote(self, project: str = "carameli") -> Path:
        return self.base / f"{project}.git"

    def on_remote(self, ref: str, project: str = "carameli") -> bool:
        return bool(out(self.remote(project), "rev-parse", "--verify", "--quiet", ref))

    def done(self, task_id: str, host: str = "", project: str = "carameli") -> bool:
        return self.on_remote(jc.done_ref(task_id, host), project)

    def claimed(self, task_id: str) -> bool:
        return self.on_remote(jc.claim_ref(task_id))

    def result(self, task_id: str, name: str = "job") -> dict:
        path = self.devkit / after_merge_pass.OUTPUT_DIR / f"carameli-{name}-{task_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def findings(self) -> list[str]:
        return [str(item.fields.get("detail", "")) for item in triage.load(self.devkit)]

    def ran(self) -> int:
        """How many times `TOUCH` has run, on any host: they share this checkout."""
        marks = self.checkout / "ran.txt"
        return len(marks.read_text(encoding="utf-8").splitlines()) if marks.exists() else 0

    @property
    def checkout(self) -> Path:
        return self.ws / "carameli"


def refusing_push(world: World):
    """A `git_for` whose every push fails as a network failure does."""
    real = world.seams().git_for

    def git_for(path):
        call = real(path)

        def fake(*args, env=None):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 128, "", "fatal: unable to access")
            return call(*args, env=env)

        return fake

    return git_for


def make_world(tmp_path: Path, monkeypatch) -> World:
    """A world whose git sees neither this machine's global hooks nor its identity, and
    whose checkouts Claude Code trusts, whatever this machine's own `.claude.json` says."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = t\n\temail = t@example.com\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setattr(after_merge_pass.fix_reports, "trust", lambda _checkout: True)
    world = World(tmp_path)
    # The pass reads its projects off the registry, so the registry is the world's list,
    # read live: a project a test adds or appends is registered from then on.
    monkeypatch.setattr(project_registry, "all_projects", lambda *_a, **_k: list(world.projects))
    return world
