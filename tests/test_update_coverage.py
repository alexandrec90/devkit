"""`scripts/update_coverage.py`: what no updater moves, as one failure per project.

The feeds are endoflife.date's on 2026-12-23, cut down, and the trees the shapes the
registered projects had that day.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance
import fix_plan
import update_coverage as uc

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = _dt.datetime(2026, 12, 23, 12, 0, tzinfo=_dt.UTC)
NODE_FEED = [
    {"cycle": "26", "releaseDate": "2026-05-05", "lts": "2026-10-28"},
    {"cycle": "25", "releaseDate": "2025-10-15", "lts": False},
    {"cycle": "24", "releaseDate": "2025-05-06", "lts": "2025-10-28"},
]
PYTHON_FEED = [
    {"cycle": "3.15", "releaseDate": "2026-10-09", "lts": False},
    {"cycle": "3.14", "releaseDate": "2025-10-07", "lts": False},
    {"cycle": "3.9", "releaseDate": "2020-10-05", "lts": False},
]
LATEST = {"node": "26", "python": "3.14"}
CONFIG = "version: 2\nupdates:\n" + "".join(
    f"  - package-ecosystem: {name}\n    directory: /\n"
    for name in ("uv", "github-actions", "pre-commit")
)


def feed(url: str) -> bytes:
    return json.dumps(NODE_FEED if "nodejs" in url else PYTHON_FEED).encode()


def offline(*_asked: object) -> NoReturn:
    """Either kind of fetch, a feed's or a registry's, with no network."""
    raise OSError("offline")


def tree(files: dict[str, str], asked: list | None = None):
    """A `git` whose `origin/main` holds `files`."""

    def git(*args):
        if asked is not None:
            asked.append(args[0])
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, "\n".join(files) + "\n", "")
        if args[0] == "show":
            path = args[1].removeprefix("origin/main:")
            return subprocess.CompletedProcess(args, 0, files[path], "")
        return subprocess.CompletedProcess(args, 0, "", "")

    return git


def entries(gaps) -> list[str]:
    return [gap.entry for gap in gaps]


# --- what is out ---------------------------------------------------------------------


def test_a_release_counts_once_it_has_settled():
    today = NOW.date()
    assert uc.newest(NODE_FEED, "node", today) == "26"
    assert uc.newest(NODE_FEED, "node", _dt.date(2026, 11, 1)) == "24", "four days into LTS"
    assert uc.newest(PYTHON_FEED, "python", today) == "3.14", "3.15 is ten weeks old"
    assert uc.newest(PYTHON_FEED, "python", _dt.date(2027, 5, 1)) == "3.15"


@pytest.mark.parametrize("rows", [None, {}, [], ["x"], [{"cycle": "26", "lts": "soon"}]])
def test_a_feed_that_says_nothing_offers_nothing(rows):
    assert uc.newest(rows, "node", NOW.date()) == ""


def test_the_feeds_are_asked_once_a_day_and_an_outage_keeps_the_last_answer():
    state: dict = {}
    assert uc.releases(state, NOW, feed) == LATEST
    assert uc.releases(state, NOW + _dt.timedelta(hours=1), offline) == LATEST
    later = NOW + uc.FEED_EVERY
    assert uc.releases(state, later, offline) == LATEST
    assert state["asked"] == NOW.isoformat(), "an outage is asked again next pass"
    assert uc.releases({}, NOW, offline) == {}


def test_versions_compare_as_numbers():
    assert uc.version("3.9") < uc.version("3.14") and uc.version("v24") == (24,)


def test_a_feed_is_fetched_with_a_bound_and_a_generic_name(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b"[]"

    def urlopen(request, timeout):
        seen.update(url=request.full_url, timeout=timeout, agent=request.get_header("User-agent"))
        return Response()

    monkeypatch.setattr(uc.urllib.request, "urlopen", urlopen)
    assert uc.fetch(uc.FEED.format("nodejs")) == b"[]"
    assert seen == {
        "url": "https://endoflife.date/api/nodejs.json",
        "timeout": uc.FEED_TIMEOUT,
        "agent": "devkit-update-coverage",
    }


# --- pinned runtimes -----------------------------------------------------------------


def test_a_file_pinning_two_versions_is_read_by_its_oldest():
    text = "FROM python:3.13 AS a\nFROM python:3.9 AS b\nFROM python:3.14 AS c\n"
    assert uc.old_pins({"Dockerfile": text}, "python", "3.14") == {"Dockerfile": "3.9"}


@pytest.mark.parametrize(
    ("path", "text", "entry"),
    [
        (".nvmrc", "24\n", "runtime node 24 -> 26"),
        ("frontend/.nvmrc", "v22.1.0\n", "runtime node 22 -> 26"),
        ("Dockerfile", "FROM node:20-slim AS web\n", "runtime node 20 -> 26"),
        (".github/workflows/ci.yml", "  node-version: '24'\n", "runtime node 24 -> 26"),
        (".python-version", "3.12\n", "runtime python 3.12 -> 3.14"),
        (".devkit.toml", '[python]\nversion = "3.12"\n', "runtime python 3.12 -> 3.14"),
        ("Dockerfile", "FROM python:3.9-slim\n", "runtime python 3.9 -> 3.14"),
        ("docker-compose.yml", "    image: node:22-alpine\n", "runtime node 22 -> 26"),
    ],
)
def test_a_pin_behind_is_found_wherever_it_is(path, text, entry):
    assert entries(uc.behind({path: text}, LATEST)) == [entry]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (".nvmrc", "26\n"),
        (".nvmrc", "lts/*\n"),
        (".python-version", "3.14\n"),
        (".python-version", "3.15\n"),
        (".devkit.toml", '[desktop]\nversion = "3.1"\n'),
        ("tests/fixtures/.nvmrc", "18\n"),
        ("templates/core/.python-version", "3.12\n"),
    ],
)
def test_a_current_pin_or_one_not_ours_is_no_gap(path, text):
    assert uc.behind({path: text}, LATEST) == []


def test_one_runtime_is_one_gap_naming_its_oldest_pin_and_every_file():
    (gap,) = uc.behind({".python-version": "3.13", "Dockerfile": "FROM python:3.12\n"}, LATEST)
    assert gap.entry == "runtime python 3.12 -> 3.14"
    assert gap.where == (".python-version", "Dockerfile")
    assert uc.behind({".python-version": "3.12"}, {}) == [], "nothing known to be newer"


# --- manifests no entry reads --------------------------------------------------------

PACKAGE = '{"dependencies": {"vite": "^7"}}'


def test_a_manifest_the_config_does_not_name_is_a_gap():
    """roguelike, 2026-12-23: a root `package.json` and no npm entry."""
    files = {"package.json": PACKAGE, "pyproject.toml": "[project]\n"}
    (gap,) = uc.uncovered(files, CONFIG)
    assert gap.entry == "uncovered npm in /" and gap.where == ("package.json",)
    npm = CONFIG + "  - package-ecosystem: npm\n    directory: /\n"
    assert uc.uncovered(files, npm) == []


def test_a_config_that_is_absent_covers_nothing_and_an_unreadable_one_says_nothing():
    files = {"pyproject.toml": "[project]\n"}
    assert entries(uc.uncovered(files, None)) == ["uncovered uv in /"]
    assert uc.uncovered(files, "updates:\n  - {package-ecosystem: uv}\n") == []


def test_only_a_remote_hook_that_is_not_devkits_needs_an_updater():
    config = CONFIG.replace("pre-commit", "npm")
    ruff = "repos:\n  - repo: https://github.com/astral-sh/ruff-pre-commit\n    rev: v0.16.0\n"
    own = "repos:\n  - repo: local\n  - repo: https://github.com/o/devkit\n    rev: v0.11.1\n"
    assert entries(uc.uncovered({uc.PRE_COMMIT: ruff}, config)) == ["uncovered pre-commit in /"]
    assert uc.uncovered({uc.PRE_COMMIT: own}, config) == []


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("npm", '{"scripts": {"x": "y"}}', False),
        ("npm", "not json", False),
        ("npm", '{"devDependencies": {"a": "1"}}', True),
        ("docker", "FROM scratch\n", False),
        ("docker", "FROM postgres:18\n", True),
        ("uv", "", True),
    ],
)
def test_a_manifest_with_nothing_to_move_needs_no_entry(name, text, expected):
    assert uc.declares(name, text) is expected


def test_a_parent_entry_covers_a_workspace_but_not_another_dockerfile():
    npm, docker = frozenset({"npm"}), frozenset({"docker"})
    assert uc.covered("/apps/web", npm, True, [("npm", "/")])
    assert not uc.covered("/backup", docker, False, [("docker", "/")])
    assert uc.covered("/backup", docker, False, [("docker", "")]), "`directories:` may name it"
    assert not uc.covered("/", npm, True, [("npm", "/frontend"), ("uv", "/")])


def test_only_the_files_a_gap_is_read_from_are_shown():
    assert uc.wanted("package.json") and uc.wanted("frontend/.nvmrc")
    assert not uc.wanted("src/app.py") and not uc.wanted("tests/driver/package.json")


# --- the project's tree --------------------------------------------------------------


def test_a_gap_is_read_again_after_a_fetch_and_a_current_project_is_not_fetched():
    asked: list = []
    old = {".python-version": "3.12\n", ".github/dependabot.yml": CONFIG}
    gaps = uc.current_gaps(tree(old, asked), "main", LATEST)
    assert gaps is not None and entries(gaps) == ["runtime python 3.12 -> 3.14"]
    assert "fetch" in asked
    asked.clear()
    assert uc.current_gaps(tree({**old, ".python-version": "3.14"}, asked), "main", LATEST) == []
    assert "fetch" not in asked


def test_a_tree_git_cannot_show_is_unknown_not_current():
    def broken(*args):
        return subprocess.CompletedProcess(args, 128, "", "bad revision")

    assert uc.read_gaps(broken, "main", LATEST) is None

    def half(*args):
        return tree({".nvmrc": "24"})(*args) if args[0] == "ls-tree" else broken(*args)

    assert uc.read_gaps(half, "main", LATEST) is None


# --- a service's major ---------------------------------------------------------------

DATABASES = "services:\n  a:\n    image: postgres:16\n  b:\n    image: redis:7\n"


def known(**newer: str) -> uc.service_majors.Majors:
    """Answers already read today, so no registry is asked."""
    images = {
        ref.replace("_", ":"): {"asked": NOW.isoformat(), "newer": tag}
        for ref, tag in newer.items()
    }
    return uc.service_majors.Majors({"images": images}, NOW)


def test_one_service_is_moved_at_a_time():
    """The owner, 2026-12-23: a database major left to a person is one nobody does."""
    files = {"compose.yaml": DATABASES}
    (gap,) = uc.service_gaps(files, None, known(postgres_16="18", redis_7="8"))
    assert gap.entry == "service postgres 16 -> 18" and gap.key == "service postgres"
    assert "compose.yaml: postgres:16, and 18 is out" in gap.where
    (then,) = uc.service_gaps(files, None, known(postgres_16="", redis_7="8"))
    assert then.entry == "service redis 7 -> 8"
    assert uc.service_gaps(files, None, known(postgres_16="", redis_7="")) == []
    assert uc.service_gaps({"tests/compose.yaml": DATABASES}, None, known()) == []


def test_a_service_waits_until_nothing_else_is_behind():
    majors = known(postgres_16="18", redis_7="")
    config = CONFIG + "  - package-ecosystem: docker-compose\n    directory: /\n"
    files = {"compose.yaml": DATABASES, ".nvmrc": "24", ".github/dependabot.yml": config}
    assert entries(uc.read_gaps(tree(files), "main", LATEST, majors) or []) == [
        "runtime node 24 -> 26"
    ]
    files[".nvmrc"] = "26"
    assert entries(uc.read_gaps(tree(files), "main", LATEST, majors) or []) == [
        "service postgres 16 -> 18"
    ]
    assert uc.read_gaps(tree(files), "main", LATEST) == [], "no registry to ask"


def test_a_compose_file_with_a_versioned_service_needs_an_entry():
    assert entries(uc.uncovered({"compose.yaml": DATABASES}, CONFIG)) == [
        "uncovered docker-compose in /"
    ]
    assert not uc.declares("docker-compose", "services:\n  a:\n    build: .\n")


def test_a_pr_answers_a_service_by_its_image_and_target():
    gap = uc.Gap("k", "service timescale/timescaledb 2-pg16 -> 2-pg18", ())
    assert uc.names(gap, {"title": "Move timescale/timescaledb to 2-pg18", "body": ""})
    assert not uc.names(gap, {"title": "Move timescale/timescaledb to 2-pg17", "body": ""})


# --- one failure ---------------------------------------------------------------------


def made(tmp_path: Path, files: dict[str, str], prs=(), state: dict | None = None):
    state = {"newest": LATEST} if state is None else state
    listed = None if prs is None else list(prs)
    source = uc.Source("roguelike", "main", tree(files), lambda: listed)
    return uc.failure(source, tmp_path, state, NOW)


def test_the_gaps_are_one_failure_with_the_files_on_disk(tmp_path):
    files = {".nvmrc": "24", "package.json": PACKAGE, ".github/dependabot.yml": CONFIG}
    failure = made(tmp_path, files)
    assert failure is not None and fix_plan.is_coverage(failure)
    assert failure.signature == ("runtime node 24 -> 26", "uncovered npm in /")
    text = (Path(failure.evidence) / fix_plan.DEPENDABOT_EVIDENCE).read_text(encoding="utf-8")
    assert "- runtime node 24 -> 26\n  - .nvmrc" in text and "  - package.json" in text
    assert uc.evidence_text("p", []) == "# What no updater moves in p\n\n"


def test_an_open_pr_that_says_so_answers_its_gap_alone(tmp_path):
    files = {".nvmrc": "24", "package.json": PACKAGE, ".github/dependabot.yml": CONFIG}
    pr = {"title": "Move Node to 26", "body": ""}
    failure = made(tmp_path, files, [pr])
    assert failure is not None and failure.signature == ("uncovered npm in /",)
    both = {"title": "Move Node to 26", "body": "Adds a Dependabot npm entry."}
    assert made(tmp_path, files, [both]) is None
    assert made(tmp_path, files, None) is None, "unread PRs hold it for the next pass"


def test_a_pr_naming_another_version_answers_nothing():
    gap = uc.Gap("python", "runtime python 3.12 -> 3.14", ())
    assert uc.names(gap, {"title": "Python 3.14 everywhere", "body": None})
    assert not uc.names(gap, {"title": "Python 3.14.2 wheels", "body": ""})
    assert not uc.names(gap, {"title": "Python 3.13", "body": ""})
    assert not uc.names(uc.Gap("x", "nothing known", ()), {"title": "x", "body": ""})


def test_alerts_and_runs_are_never_taken_for_coverage():
    alert = fix_plan.Failure(
        kind=fix_plan.DEPENDABOT, project="p", number=0, title="", url="", base="main"
    )
    assert not fix_plan.is_coverage(alert)


# --- the record and the check --------------------------------------------------------


def test_a_gap_keeps_its_first_day_through_a_newer_release_and_leaves_when_closed():
    state: dict = {}
    first = [uc.Gap("python", "runtime python 3.12 -> 3.14", ())]
    uc.record(state, "p", first, NOW)
    uc.record(state, "p", [uc.Gap("python", "runtime python 3.12 -> 3.15", ())], NOW + DAY)
    assert state["projects"] == {"p": {"python": NOW.isoformat()}}
    uc.record(state, "p", [], NOW + DAY)
    assert state["projects"] == {}


DAY = _dt.timedelta(days=1)


def test_the_check_reads_this_pcs_node_and_the_longest_wait():
    state = {
        "newest": LATEST,
        "read": NOW.isoformat(),
        "projects": {"a": {"python": (NOW - 5 * DAY).isoformat()}, "b": {"node": NOW.isoformat()}},
    }
    lines = uc.measure(state, "18.20.8", NOW)
    assert "node_majors_behind = 8" in lines and "days_behind = 5.0" in lines
    assert "node_majors_behind = 0" in uc.measure(state, "26.15.1", NOW)
    assert "projects_all_current = 0" in lines
    current = uc.measure({**state, "projects": {}}, "26.15.1", NOW)
    assert "days_behind = 0.0" in current and "projects_all_current = 1" in current
    assert "images_unread = 0" in lines
    silent = {"asked": NOW.isoformat(), "read": (NOW - 8 * DAY).isoformat()}
    said = uc.measure({**state, "images": {"postgres:16": silent}}, "26.15.1", NOW)
    assert "images_unread = 1" in said


@pytest.mark.parametrize("read", [None, (NOW - uc.STALE_AFTER - DAY).isoformat()])
def test_a_reading_that_cannot_be_taken_is_missing_not_zero(read):
    said = "\n".join(uc.measure({"read": read, "projects": {}}, "", NOW))
    assert "days_behind" not in said and "node_majors_behind" not in said


def repo(name: str, pushed: _dt.datetime, **over) -> dict:
    said = {"name": name, "isArchived": False, "isFork": False, "pushedAt": pushed.isoformat()}
    return {**said, "defaultBranchRef": {"name": "main"}, **over}


def hosted(repos: list[dict], files: dict[str, dict[str, str]], asked: list | None = None):
    """A `gh` for an owner of `repos`, each holding `files[name]` on its default branch."""

    def ask(argv) -> str:
        if argv[:3] == ("gh", "repo", "list"):
            assert argv[3] == "someone"
            return json.dumps(repos)
        name, _, rest = argv[-1].removeprefix("repos/someone/").partition("/")
        if asked is not None:
            asked.append(name)
        if rest == "git/trees/main?recursive=1":
            tree = [{"path": path, "type": "blob"} for path in files[name]]
            return json.dumps({"truncated": name == "huge", "tree": tree})
        return files[name][rest.removeprefix("contents/").removesuffix("?ref=main")]

    return ask


def every(state: dict, ask, registered=()) -> list[str]:
    majors = uc.EveryMajor(state, NOW, offline)
    return uc.every_project(state, uc.Hub("someone", ask), registered, majors)


def test_a_project_this_pc_has_no_checkout_of_is_read_off_github():
    """radio had no checkout on the one PC the check runs on: two gaps behind and never
    named, so the check could pass with it still on Python 3.12."""
    state = {"newest": LATEST, "read": NOW.isoformat(), "projects": {}}
    ask = hosted([repo("radio", NOW)], {"radio": {".python-version": "3.12\n"}})
    unread = every(state, ask)
    lines = uc.measure(state, "26.15.1", NOW, unread)
    assert unread == [] and "projects_all_current = 0" in lines
    assert any("radio: python" in line for line in lines)


def test_a_project_read_lately_is_not_read_again_and_a_retired_one_is_dropped():
    recorded = {"python": (NOW - 5 * DAY).isoformat()}
    state = {
        "newest": LATEST,
        "projects": {"here": recorded, "retired": recorded, "gone": recorded},
        "checked": {"here": NOW.isoformat(), "stale": (NOW - uc.STALE_AFTER - DAY).isoformat()},
    }
    long_ago = NOW - uc.ACTIVE_WITHIN - DAY
    repos = [
        repo("here", NOW),
        repo("stale", NOW),
        repo("retired", NOW, isArchived=True),
        repo("gone", long_ago),
        repo("copy", NOW, isFork=True),
        repo("quiet", long_ago),
    ]
    asked: list[str] = []
    files = {name: {".python-version": "3.14\n"} for name in ("stale", "quiet")}
    assert every(state, hosted(repos, files, asked), ["quiet", "retired"]) == []
    assert set(asked) == {"stale", "quiet"}
    assert state["projects"] == {"here": recorded}


def test_live_projects_are_the_registered_and_the_active_with_their_branch():
    long_ago = NOW - uc.ACTIVE_WITHIN - DAY
    repos = [
        repo("active", NOW, defaultBranchRef={"name": "master"}),
        repo("old", long_ago),
        repo("quiet", long_ago),
        repo("retired", NOW, isArchived=True),
    ]
    found = uc.live(repos, ["quiet", "retired", "missing"], NOW)
    assert found == {"active": "master", "quiet": "main", "missing": ""}


def test_a_project_that_could_not_be_read_is_never_current():
    repos = [
        repo("empty", NOW, defaultBranchRef=None),
        repo("huge", NOW),
        repo("served", NOW),
    ]
    compose = "services:\n  db:\n    image: postgres:16\n"
    config = CONFIG + "  - package-ecosystem: docker-compose\n    directory: /\n"
    files = {
        "huge": {"README.md": ""},
        "served": {"docker-compose.yml": compose, ".github/dependabot.yml": config},
    }
    state = {"newest": LATEST, "read": NOW.isoformat(), "projects": {}}
    unread = every(state, hosted(repos, files), ["missing"])
    assert unread == ["empty", "huge", "missing", "served"]
    lines = uc.measure(state, "26.15.1", NOW, unread)
    assert "projects_all_current = 0" in lines
    assert "  missing: could not be read" in lines


def test_the_fix_pass_records_a_project_with_no_gap_as_read(tmp_path):
    state: dict = {}
    assert made(tmp_path, {"README.md": ""}, state=state) is None
    assert list(state["checked"].values()) == [NOW.isoformat()]


def github(argv) -> str:
    """git and gh, for an owner with two updates merged and one open for nine days."""
    if argv[0] == "git":
        return "https://github.com/someone/devkit.git\n"
    if argv[:3] == ("gh", "repo", "list"):
        return "[]"
    assert argv[argv.index("--owner") + 1] == "someone"
    opened = _dt.datetime.now(_dt.UTC) - 9 * DAY
    pulls = [{"url": "u/1", "createdAt": opened.strftime("%Y-%m-%dT%H:%M:%SZ")}]
    return json.dumps(pulls if "open" in argv else pulls * 2)


@pytest.mark.parametrize(
    "url", ["https://github.com/someone/devkit", "git@github.com:someone/d.git"]
)
def test_the_owner_is_read_off_this_repositorys_origin(url):
    assert uc.owner(lambda _argv: url + "\n") == "someone"


def test_library_updates_are_read_as_landed_or_still_waiting():
    """The owner asked for every library too, and an update that breaks a project stays
    open until a fixer repairs it; the check read neither."""
    lines = uc.landing(_dt.datetime.now(_dt.UTC), github)
    assert lines == ["  u/1: open 9.0 day(s)", "updates_landed = 2", "updates_waiting_days = 9.0"]
    none = uc.landing(NOW, lambda argv: github(argv) if argv[0] == "git" else "[]")
    assert none == ["updates_landed = 0", "updates_waiting_days = 0.0"]


def test_a_github_that_refuses_is_a_failed_step_in_its_own_words(tmp_path, capsys):
    def refused(_argv):
        raise RuntimeError("gh search prs: API rate limit exceeded")

    path = tmp_path / "coverage.json"
    assert uc.main(["--measure"], path, lambda: "26.15.1", feed, refused) == 1
    assert acceptance.RATE_LIMITED.search(capsys.readouterr().out)
    with pytest.raises(RuntimeError, match="git nonsense"):
        uc.command_output(("git", "nonsense"))
    assert uc.command_output(("git", "--version")).startswith("git version")


def test_measure_prints_the_readings_and_leaves_the_record_alone(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(uc.project_registry, "all_projects", lambda _root: [])
    path = tmp_path / "logs" / "coverage.json"
    now = _dt.datetime.now(_dt.UTC).isoformat()
    uc.save(path, {"read": now, "asked": now, "projects": {}})
    before = path.read_bytes()
    elsewhere = tmp_path / "absent.json"
    argv = ["--measure", "--state", str(path)]
    assert uc.main(argv, elsewhere, lambda: "26.15.1", feed, github) == 0
    readings = acceptance.readings(capsys.readouterr().out)
    check = REPO_ROOT / acceptance.CHECKS_DIR / "runtimes-stay-current.toml"
    parsed = acceptance.parse(check.stem, check.read_text(encoding="utf-8"))
    assert set(readings) == {bound.name for bound in parsed.bounds}
    assert parsed.case in readings
    assert path.read_bytes() == before
    assert uc.load(tmp_path / "absent.json") == {}
    assert uc.main([], path, lambda: "", offline) == 0
