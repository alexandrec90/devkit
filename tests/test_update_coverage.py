"""`scripts/update_coverage.py`: what no updater moves, as one failure per project.

The feeds are endoflife.date's on 2026-12-23, cut down, and the trees the shapes the
registered projects had that day.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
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
DOTNET_FEED = [
    {"cycle": "11", "releaseDate": "2026-11-10", "lts": False},
    {"cycle": "10", "releaseDate": "2025-11-11", "lts": True},
    {"cycle": "9", "releaseDate": "2024-11-12", "lts": False},
]
LATEST = {"node": "26", "python": "3.14", "dotnet": "10"}
CONFIG = "version: 2\nupdates:\n" + "".join(
    f"  - package-ecosystem: {name}\n    directory: /\n"
    for name in ("uv", "github-actions", "pre-commit")
)


def feed(url: str) -> bytes:
    rows = NODE_FEED if "nodejs" in url else DOTNET_FEED if "dotnet" in url else PYTHON_FEED
    return json.dumps(rows).encode()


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
    assert uc.newest(DOTNET_FEED, "dotnet", today) == "10", "11 is no long-term release"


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


def test_the_releases_out_of_support_are_kept_beside_the_newest():
    rows = [
        {"cycle": "8", "eol": "2026-11-10"},
        {"cycle": "10", "eol": "2028-11-14"},
        {"cycle": "5", "eol": True},
        {"cycle": "11", "eol": False},
    ]
    assert uc.ended(rows, NOW.date()) == ["8", "5"]
    assert uc.ended("nonsense", NOW.date()) == []
    state: dict = {"newest": dict(LATEST), "asked": NOW.isoformat()}
    uc.releases(state, NOW, feed)
    assert set(state["ended"]) == set(uc.FEEDS), "a record from before it was kept is asked"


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
        # skinamp, 2026-12-27: out of support for six weeks, and current by every reading.
        (
            ".github/workflows/release.yml",
            '          dotnet-version: "9.0.x"\n',
            "runtime dotnet 9 -> 10",
        ),
        ("global.json", '{"sdk": {"version": "8.0.400"}}', "runtime dotnet 8 -> 10"),
        ("App/App.csproj", "<TargetFramework>net9.0-windows</", "runtime dotnet 9 -> 10"),
        (
            "Dockerfile",
            "FROM mcr.microsoft.com/dotnet/sdk:9.0 AS build\n",
            "runtime dotnet 9 -> 10",
        ),
        # devkit's templates are what the next project starts on (2026-12-28).
        ("templates/core/dot-python-version", "3.12\n", "runtime python 3.12 -> 3.14"),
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


def test_a_config_that_is_absent_unreadable_or_opens_no_pr_covers_nothing():
    """One that could not be parsed, or whose entry may open no PR, read as current."""
    files = {"pyproject.toml": "[project]\n"}
    flow = "updates:\n  - {package-ecosystem: uv}\n"
    shut = CONFIG.replace("uv\n    directory: /\n", "uv\n    directory: /\n    LIMIT\n")
    shut = shut.replace("LIMIT", "open-pull-requests-limit: 0")
    for config in (None, flow, shut):
        assert entries(uc.uncovered(files, config)) == ["uncovered uv in /"]
    assert uc.uncovered(files, shut.replace("limit: 0", "limit: 5")) == []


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


def known(libraries: dict[str, dict[str, str]] | None = None, **newer: str) -> uc.Asks:
    """Answers already read today, so no registry is asked: each library's releases, and
    each image's newer major."""
    at = NOW.isoformat()
    images = {ref.replace("_", ":"): {"asked": at, "newer": tag} for ref, tag in newer.items()}
    packages = {
        name: {"asked": at, "releases": releases, "requires": []}
        for name, releases in (libraries or {}).items()
    }
    return uc.asks({"images": images, "libraries": packages}, NOW, offline)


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


def test_an_image_left_behind_within_its_major_is_a_gap_of_its_own():
    """The updater's entry was there, and nothing read whether it had moved the image."""
    asked = known(**{"valkey_9.0.1": ""})
    seen = (NOW - uc.service_majors.SETTLE).isoformat()
    asked.majors.known["valkey:9.0.1"].update(release="9.1.0", since=seen)
    files = {"compose.yaml": "    image: valkey:9.0.1\n"}
    (gap,) = uc.image_gaps(files, None, asked)
    assert gap.entry == "library valkey 9.0.1"
    assert gap.where == ("compose.yaml: valkey:9.0.1, and 9.1.0 is out; behind since 2026-12-02",)
    asked.majors.known["valkey:9.0.1"]["since"] = NOW.isoformat()
    assert uc.image_gaps(files, None, asked) == []
    asked.majors.left = 0
    assert uc.image_gaps({"compose.yaml": "    image: a:1\n"}, None, asked) == []
    assert asked.unanswered == ["a:1"]


def test_a_dotnet_test_projects_packages_are_read_and_no_other_tests_are():
    assert uc.wanted("tests/App.Tests/App.Tests.csproj")
    assert not uc.wanted("tests/fixtures/x.csproj") and not uc.wanted("tests/Dockerfile")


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


# --- libraries, holds and other runtimes ---------------------------------------------

LOCK = """[[package]]
name = "p"
source = { virtual = "." }
dependencies = [{ name = "lightgbm" }, { name = "polars" }]
[[package]]
name = "lightgbm"
version = "4.6.0"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "polars"
version = "2.2.0"
source = { registry = "https://pypi.org/simple" }
"""
PROJECT = '[project]\ndependencies = ["lightgbm", "polars"]\n'
RELEASED = {"uv lightgbm": {"4.7.0": "2026-07-18"}, "uv polars": {"2.2.0": "2026-10-01"}}
LOCKED = {"pyproject.toml": PROJECT, "uv.lock": LOCK, ".github/dependabot.yml": CONFIG}


def held_config(comment: str) -> str:
    ignore = f'    ignore:\n      # {comment}\n      - dependency-name: "lightgbm"\n'
    return CONFIG.replace("uv\n    directory: /\n", "uv\n    directory: /\n" + ignore)


def test_a_library_no_updater_moved_is_a_gap_whatever_the_updater_said():
    """ibkr_trader, 2026-12-27: current by every reading, sixteen dependencies behind."""
    asked = known(RELEASED)
    (gap,) = uc.read_gaps(tree(LOCKED), "main", LATEST, asked) or []
    assert gap.entry == "library lightgbm 4.6.0" and gap.key == "library lightgbm"
    assert gap.where == ("uv.lock: lightgbm 4.6.0, and 4.7.0 is out; behind since 2026-07-18",)
    assert asked.unanswered == [] and asked.held == []
    assert uc.names(gap, {"title": "Bump the group", "body": "Bumps LightGBM to 4.7.0"})
    assert not uc.names(gap, {"title": "Bump polars", "body": None})


def test_a_dated_ignore_holds_a_library_and_an_undated_one_is_a_gap_itself():
    asked = known(RELEASED)
    dated = {**LOCKED, ".github/dependabot.yml": held_config("breaks x. look again 2027-02-01")}
    assert uc.read_gaps(tree(dated), "main", LATEST, asked) == []
    assert any("lightgbm" in line and "held until 2027-02-01" in line for line in asked.held)
    undated = {**LOCKED, ".github/dependabot.yml": held_config("breaks x")}
    gaps = uc.read_gaps(tree(undated), "main", LATEST, asked) or []
    assert entries(gaps) == ["hold lightgbm", "library lightgbm 4.6.0"]
    assert gaps[0].where == (".github/dependabot.yml: no date beside it",)
    assert uc.names(gaps[0], {"title": "Look at lightgbm again", "body": ""})


def test_a_library_another_package_holds_back_is_said_until_it_is_overdue():
    lock = LOCK.replace("dependencies = [{", "dependencies = [{ name = 'mlflow' }, {", 1) + (
        '[[package]]\nname = "mlflow"\nversion = "3.9"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'dependencies = [{ name = "lightgbm" }]\n'
    )
    releases = {**RELEASED, "uv mlflow": {"3.9": "2026-01-01"}}
    for day, overdue in (("2026-07-18", False), ("2026-01-18", True)):
        asked = known({**releases, "uv lightgbm": {"4.7.0": day}})
        asked.libraries.known["uv mlflow"]["requires"] = ["lightgbm<4.7"]
        gaps = uc.library_gaps(uc.library_age.libraries({"uv.lock": lock}), None, asked)
        assert bool(gaps) is overdue
        said = gaps[0].where if overdue else asked.held
        assert "held back by mlflow" in said[0]


def test_what_nothing_here_can_read_is_said_and_never_current():
    asked = known()
    files = {
        "package.json": PACKAGE,
        "pyproject.toml": PROJECT,
        "uv.lock": LOCK,
        "go.mod": "module x\n",
        ".ruby-version": "3.4\n",
        "tests/.ruby-version": "3.4\n",
        ".github/workflows/ci.yml": "      - java-version: '21'\n        node-version: 26\n",
    }
    uc.read_gaps(tree(files), "main", LATEST, asked)
    assert asked.unanswered == [
        "the java .github/workflows/ci.yml pins",
        "the runtime .ruby-version pins",
        "go.mod has no lock to read",
        "package.json has no lock to read",
        "uv lightgbm",
        "uv polars",
    ]
    uc.read_gaps(tree({"uv.lock": "not toml ["}), "main", LATEST, asked)
    (line,) = asked.unanswered
    assert line.startswith("a lock that will not parse")


def test_a_workflows_service_container_is_read_and_a_pin_is_the_compose_files():
    asked = known(postgres_16="18")
    job = {".github/workflows/ci.yml": "  image: mirror.gcr.io/library/postgres:16\n"}
    asked.majors.known["mirror.gcr.io/library/postgres:16"] = asked.majors.known["postgres:16"]
    (gap,) = uc.read_gaps(tree(job), "main", LATEST, asked) or []
    assert gap.entry == "service mirror.gcr.io/library/postgres 16 -> 18"
    assert asked.pins == []
    both = {**job, "compose.yaml": "services:\n  a:\n    image: postgres:16\n"}
    uc.read_gaps(tree(both), "main", LATEST, asked)
    assert asked.pins == ["postgres:16"]


def test_a_floating_tag_is_a_pin_a_pc_is_held_to():
    """ibkr_trader's `ib-gateway:stable` was neither compared nor called unread."""
    text = "    image: g/ib:stable\n  b:\n    image: node:24\n  c:\n    image: x\n"
    files = {"compose.yaml": text, ".github/workflows/ci.yml": "    image: y:1\n"}
    assert uc.compose_pins(files) == ["g/ib:stable", "node:24", "x:latest"]
    assert uc.compose_pins({"compose.yaml": "    image: ${X}\n"}) == []


def searching(files: dict[str, str]):
    """`tree`, whose `grep` answers as git's does."""
    git = tree(files)

    def searched(*args):
        if args[0] != "grep":
            return git(*args)
        hits = [path for path in files if re.search(args[-2], files[path], re.M)]
        listed = "\n".join(f"origin/main:{path}" for path in hits)
        return subprocess.CompletedProcess(args, int(not hits), listed, "")

    return searched


def test_a_program_downloaded_at_an_old_version_is_a_gap():
    """data-lake ran SeaweedFS 4.48 with nine releases since, and read as current."""
    url = "https://github.com/seaweedfs/seaweedfs/releases/download"
    files = {"scripts/node.py": f'VERSION = "4.48"\nURL = f"{url}/{{VERSION}}/x.tar.gz"\n'}
    asked = known({"github seaweedfs/seaweedfs": {"4.49": "2026-10-05"}})
    (gap,) = uc.read_gaps(searching(files), "main", LATEST, asked) or []
    assert gap.entry == "library seaweedfs/seaweedfs 4.48"
    assert "scripts/node.py" in gap.where[0] and "since 2026-10-05" in gap.where[0]
    odd = {"setup.ps1": "irm https://example.com/tool-1.2.exe\n"}
    assert uc.read_gaps(searching(odd), "main", LATEST, asked) == []
    assert asked.unanswered == ["the download of https://example.com/tool-1.2.exe in setup.ps1"]


def test_a_project_not_checked_out_is_searched_for_downloads_too():
    asked: list[tuple[str, ...]] = []
    manifest = uc.devkit_manifest.MANIFEST[0]
    files = {
        "a.py": "https://nodejs.org/dist/v1.0/x",
        "cut.py": "https://nodejs.org/dist/v1.0/x",
        "logo.png": "",
        manifest: "https://nodejs.org/dist/",
    }

    def ask(argv) -> str:
        asked.append(tuple(argv))
        if "graphql" not in argv:
            entries = [{"path": path, "type": "blob", "size": 9} for path in files]
            entries.append({"path": "huge.py", "type": "blob", "size": uc.SEARCHED_BYTES + 1})
            return json.dumps({"truncated": False, "tree": entries})
        paths = re.findall(r'expression: "main:([^"]+)"', argv[-1])
        blobs = {
            f"f{n}": {"text": files[path], "isTruncated": path == "cut.py"}
            for n, path in enumerate(paths)
        }
        return json.dumps({"data": {"repository": blobs}})

    git = uc.Hub("someone", ask).git("p", "main")
    listed = git("ls-tree", "-r", "--name-only", "origin/main").stdout.splitlines()
    assert uc.download_pins.found(git, "main", listed) == {"a.py": files["a.py"]}
    queries = [argv[-1] for argv in asked if "graphql" in argv]
    assert len(queries) == 1 and "a.py" in queries[0], "each file once, in one request"
    assert not any(name in queries[0] for name in ("huge.py", "logo.png", manifest))


def test_a_compose_file_with_a_versioned_service_needs_an_entry():
    assert entries(uc.uncovered({"compose.yaml": DATABASES}, CONFIG)) == [
        "uncovered docker-compose in /"
    ]
    assert not uc.declares("docker-compose", "services:\n  a:\n    build: .\n")


def test_a_pr_answers_a_service_by_its_image_and_target():
    gap = uc.Gap("k", "service timescale/timescaledb 2-pg16 -> 2-pg18", ())
    assert uc.names(gap, {"title": "Move timescale/timescaledb to 2-pg18", "body": ""})
    assert not uc.names(gap, {"title": "Move timescale/timescaledb to 2-pg17", "body": ""})


def test_a_manifest_is_unlocked_only_where_no_lock_answers_for_it():
    files = {"package-lock.json": "{}", "web/package.json": PACKAGE, "pyproject.toml": PROJECT}
    assert uc.unlocked(files) == [
        "pyproject.toml has no lock to read",
        "web/package.json has no lock to read",
    ], "a lock above that does not list it holds none of its libraries"
    files["package-lock.json"] = '{"packages": {"": {}, "web": {}}}'
    assert uc.unlocked(files) == ["pyproject.toml has no lock to read"]
    assert uc.unlocked({"pyproject.toml": "[tool.ruff]\n", "Dockerfile": "FROM a:1\n"}) == []


def test_a_runtime_with_a_feed_is_no_other_runtime():
    job = {".github/workflows/a.yml": "  python-version: '3.14'\n  go-version: ${{ x }}\n"}
    assert uc.other_runtimes(job, job) == []
    assert uc.other_runtimes({}, ["a/rust-toolchain.toml"]) == [
        "the runtime a/rust-toolchain.toml pins"
    ]


def test_an_ignore_is_a_gap_until_it_has_a_day_ahead_of_it():
    held = held_config("breaks x. look again 2027-02-01")
    assert uc.hold_gaps(held, NOW.date()) == []
    (gap,) = uc.hold_gaps(held, _dt.date(2027, 2, 1))
    assert gap.where == (".github/dependabot.yml: 2027-02-01",)
    assert uc.hold_gaps(None, NOW.date()) == []


HOOK = "repos:\n  - repo: https://github.com/a/hook\n    rev: v1.0.0\n"
STEP = "steps:\n  - uses: a/step@v1\n"


def test_an_action_and_a_hook_behind_are_gaps_one_for_each_name():
    """setup-uv v7 with v10 out in four projects, and nothing named it (2026-12-28)."""
    asked = known(
        {"github a/hook": {"v2.0.0": "2026-10-01"}, "github a/step": {"v3.0.0": "2026-10-01"}}
    )
    files = {
        uc.PRE_COMMIT: HOOK,
        ".github/workflows/a.yml": STEP,
        ".github/workflows/b.yml": STEP.replace("v1", "v2"),
        ".github/dependabot.yml": CONFIG,
    }
    gaps = uc.read_gaps(tree(files), "main", LATEST, asked) or []
    assert entries(gaps) == ["library a/step 1", "library a/hook 1.0.0"]
    assert len(gaps[0].where) == 2 and asked.unanswered == []
    assert uc.names(gaps[0], {"title": "Move a/step to v3", "body": ""})


def test_a_workflow_no_entry_reads_is_a_gap_on_the_root():
    files = {".github/workflows/a.yml": STEP, ".github/workflows/b.yml": "on: push\n"}
    (gap,) = uc.uncovered(files, CONFIG.replace("github-actions", "npm"))
    assert gap.entry == "uncovered github-actions in /"
    assert gap.where == (".github/workflows/a.yml",)
    assert uc.uncovered(files, CONFIG) == []


def test_a_file_devkit_vendored_is_devkits_to_move():
    vendored = ".github/workflows/dependabot-automerge.yml"
    assert vendored in uc.devkit_manifest.MANIFEST
    asked = known({"github a/step": {"v3.0.0": "2026-10-01"}})
    files = {vendored: STEP, ".github/dependabot.yml": CONFIG}
    assert uc.read_gaps(tree(files), "main", LATEST, asked) == []
    files[uc.DEVKIT_ONLY] = ""
    assert entries(uc.read_gaps(tree(files), "main", LATEST, asked) or []) == ["library a/step 1"]


def test_libraries_copied_into_the_tree_are_read_by_no_updater():
    (gap,) = uc.copied(["app/vendor/xterm.js"], [])
    assert gap.entry == "uncovered npm in /app/vendor" and gap.where == ("app/vendor/xterm.js",)


def test_an_ignore_renewed_past_half_a_year_is_a_gap_ahead_of_a_services_move():
    asked = known()
    asked.ignored += ["pandas", "vite"]
    stamps = {name: (NOW - days * DAY).isoformat() for name, days in (("pandas", 181), ("old", 9))}
    state = {"holds": {"p": stamps}}
    service = uc.Gap("service redis", "service redis 7 -> 8", ())
    (gap,) = uc.with_old_holds(state, "p", [service], NOW, asked)
    assert gap.entry == "hold pandas" and "however renewed" in gap.where[0]
    assert state["holds"]["p"] == {"pandas": stamps["pandas"], "vite": NOW.isoformat()}
    assert uc.with_old_holds(state, "p", [service], NOW, None) == [service]
    asked.ignored.remove("pandas")
    assert uc.with_old_holds(state, "p", [service], NOW, asked) == [service]


def test_what_is_wrong_keeps_the_day_it_was_first_seen():
    """A project unread for a month looked like one unread for a minute (2026-12-28)."""
    seen: dict = {}
    first = ["pc: node 24, 26 is out", "off: dotnet 8, 10 is out", "radio (uv x)"]
    assert set(uc.first_seen(seen, first, [], NOW).values()) == {0.0}
    later = ["pc: node 24, 28 is out", "radio (uv y)"]
    ages = uc.first_seen(seen, later, ["off"], NOW + 4 * DAY)
    assert ages == dict.fromkeys(later, 4.0), "whatever moved meanwhile"
    assert "off: dotnet" in seen["lines"], "a PC that is off fixed nothing"
    uc.first_seen(seen, [], [], NOW + 5 * DAY)
    assert seen["lines"] == {}


def test_this_pcs_node_is_read_against_the_newest_known():
    assert uc.newest_node({"newest": LATEST}) == "26" and uc.newest_node({}) == ""
    assert uc.node_reading({"newest": LATEST}, "24.1.0")[-1] == "node_majors_behind = 2"
    assert uc.node_reading({}, "24.1.0") == uc.node_reading({"newest": LATEST}, "") == []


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


def test_a_failure_says_how_long_its_oldest_unanswered_gap_has_waited(tmp_path):
    files = {".nvmrc": "24", "package.json": PACKAGE, ".github/dependabot.yml": CONFIG}
    seen = {"node": (NOW - 5 * DAY).isoformat(), "npm /": (NOW - 2 * DAY).isoformat()}
    state = {"newest": LATEST, "projects": {"roguelike": seen}}
    failure = made(tmp_path, files, state=state)
    assert failure is not None and failure.days_waiting == 5.0
    moved = {"title": "Move Node to 26", "body": ""}
    failure = made(tmp_path, files, [moved], state)
    assert failure is not None and failure.days_waiting == 2.0, "the older one has its PR"
    fresh = made(tmp_path, files)
    assert fresh is not None and fresh.days_waiting == 0.0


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
        if "graphql" in argv:
            return json.dumps({"data": {"repository": {}}})
        name, _, rest = argv[-1].removeprefix("repos/someone/").partition("/")
        if asked is not None:
            asked.append(name)
        if rest == "git/trees/main?recursive=1":
            tree = [{"path": path, "type": "blob"} for path in files[name]]
            return json.dumps({"truncated": name == "huge", "tree": tree})
        return files[name][rest.removeprefix("contents/").removesuffix("?ref=main")]

    return ask


def every(state: dict, ask, registered=()) -> list[str]:
    asked = uc.asks(state, NOW, offline)
    return uc.every_project(state, uc.Hub("someone", ask), registered, asked)


def test_a_project_this_pc_has_no_checkout_of_is_read_off_github():
    """radio had no checkout on the one PC the check runs on: two gaps behind and never
    named, so the check could pass with it still on Python 3.12."""
    state = {"newest": LATEST, "read": NOW.isoformat(), "projects": {}}
    ask = hosted([repo("radio", NOW)], {"radio": {".python-version": "3.12\n"}})
    unread = every(state, ask)
    lines = uc.measure(state, "26.15.1", NOW, unread)
    assert unread == [] and "projects_all_current = 0" in lines
    assert any("radio: python" in line for line in lines)


def test_a_gap_read_off_github_keeps_its_first_day_between_measurements():
    """The record is the fix pass's to write, so each measurement saw such a gap as new."""
    ask = hosted([repo("radio", NOW)], {"radio": {".python-version": "3.12\n"}})
    seen: dict = {}
    for days in (0, 9):
        state: dict = {"newest": LATEST, "projects": {}}
        asked = uc.asks(state, NOW + days * DAY, offline)
        assert uc.every_project(state, uc.Hub("someone", ask), (), asked, seen) == []
        assert state["projects"] == {"radio": {"python": NOW.isoformat()}}


def test_a_project_read_lately_is_not_read_again_and_a_retired_one_is_dropped():
    recorded = {"python": (NOW - 5 * DAY).isoformat()}
    state = {
        "newest": LATEST,
        "projects": {"here": recorded, "retired": recorded, "gone": recorded},
        "checked": {
            "here": NOW.isoformat(),
            "before": NOW.isoformat(),
            "stale": (NOW - uc.STALE_AFTER - DAY).isoformat(),
        },
        "pins": {"here": [], "stale": []},
    }
    long_ago = NOW - uc.ACTIVE_WITHIN - DAY
    repos = [
        repo("here", NOW),
        repo("before", NOW),
        repo("stale", NOW),
        repo("retired", NOW, isArchived=True),
        repo("gone", long_ago),
        repo("copy", NOW, isFork=True),
        repo("quiet", long_ago),
    ]
    asked: list[str] = []
    files = {name: {".python-version": "3.14\n"} for name in ("before", "stale", "quiet")}
    assert every(state, hosted(repos, files, asked), ["quiet", "retired"]) == []
    assert set(asked) == {"before", "stale", "quiet"}, "`before` was recorded with no library read"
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
    assert unread == ["empty", "huge", "missing", "served (postgres:16)"]
    lines = uc.measure(state, "26.15.1", NOW, unread)
    assert "projects_all_current = 0" in lines
    assert "  missing: could not be read, 0.0 day(s)" in lines
    seen = {"lines": {"served": (NOW - 15 * DAY).isoformat()}}
    aged = uc.measure(state, "26.15.1", NOW, unread, (), seen)
    assert "days_behind = 15.0" in aged, "unread for two weeks fails the check"


def test_the_fix_pass_records_a_project_with_no_gap_as_read(tmp_path):
    state: dict = {}
    assert made(tmp_path, {"README.md": ""}, state=state) is None
    assert list(state["checked"].values()) == [NOW.isoformat()]


def test_a_project_with_an_unanswered_registry_is_not_recorded_as_read():
    asked = known()
    state: dict = {"checked": {"p": NOW.isoformat()}}
    asked.unanswered.append("uv lightgbm")
    asked.held.append("polars, held until 2027-02-01")
    uc.record(state, "p", [], NOW, asked)
    assert state["checked"] == {} and state["held"] == {"p": asked.held}
    said = uc.measure({**state, "read": NOW.isoformat()}, "", NOW)
    assert "  p: polars, held until 2027-02-01" in said


def test_nothing_is_current_while_a_pc_runs_less_than_the_files_say():
    state = {"newest": LATEST, "read": NOW.isoformat(), "pins": {"p": ["postgres:18"]}}
    current = uc.fleet_versions.Machine("a", "26.15.1", (("p", "postgres:18"),))
    behind = uc.fleet_versions.Machine("b", "26.15.1", (("p", "postgres:16"),))
    assert "projects_all_current = 1" in uc.measure(state, "26.15.1", NOW, (), [current])
    lines = uc.measure(state, "26.15.1", NOW, (), [current, behind])
    assert "projects_all_current = 0" in lines
    assert "  b: p runs postgres:16, its file says postgres:18, 0.0 day(s)" in lines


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
    assert uc.main(argv, elsewhere, lambda: "26.15.1", feed, github, lambda _projects: []) == 0
    readings = acceptance.readings(capsys.readouterr().out)
    check = REPO_ROOT / acceptance.CHECKS_DIR / "runtimes-stay-current.toml"
    parsed = acceptance.parse(check.stem, check.read_text(encoding="utf-8"))
    assert set(readings) == {bound.name for bound in parsed.bounds}
    assert parsed.case in readings
    assert path.read_bytes() == before
    assert uc.load(tmp_path / "absent.json") == {}
    # nvm-node-stays-current.toml's: nothing but this PC's Node, so GitHub is not asked.
    assert uc.main(["--node"], path, lambda: "24.1.0", feed, offline) == 0
    assert acceptance.readings(capsys.readouterr().out) == {"node_majors_behind": 2}
    assert uc.main([], path, lambda: "", offline) == 0
