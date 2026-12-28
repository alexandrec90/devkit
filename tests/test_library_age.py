"""`scripts/library_age.py`: the libraries a project's locks hold behind their registries.

The locks and answers are ibkr_trader's, PyPI's and npm's of 2026-12-27, cut down.
"""

from __future__ import annotations

import datetime as _dt
import gzip
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import library_age as la

NOW = _dt.datetime(2026, 12, 27, 12, 0, tzinfo=_dt.UTC)
REGISTRY = 'source = { registry = "https://pypi.org/simple" }'
UV_LOCK = f"""
version = 1
[[package]]
name = "ibkr-trader"
source = {{ editable = "." }}
dependencies = [{{ name = "numpy" }}, {{ name = "pandas" }}, {{ name = "data-lake" }}]
[package.optional-dependencies]
ml = [{{ name = "lightgbm" }}]
[package.dev-dependencies]
dev = [{{ name = "ruff" }}]
[[package]]
name = "data-lake"
source = {{ editable = "../data-lake" }}
dependencies = [{{ name = "boto3" }}]
[[package]]
name = "boto3"
version = "1.0.0"
{REGISTRY}
[[package]]
name = "numpy"
version = "2.4.6"
{REGISTRY}
[[package]]
name = "numpy"
version = "2.5.1"
{REGISTRY}
[[package]]
name = "pandas"
version = "2.3.3"
{REGISTRY}
dependencies = [{{ name = "numpy" }}]
[[package]]
name = "lightgbm"
version = "4.6.0"
{REGISTRY}
[package.optional-dependencies]
arrow = [{{ name = "pandas" }}]
[[package]]
name = "ruff"
version = "0.17.8"
{REGISTRY}
"""
NPM_LOCK = json.dumps(
    {
        "packages": {
            "": {"dependencies": {"react": "^19"}, "devDependencies": {"vite": "^8", "own": "*"}},
            "packages/web": {"dependencies": {"zod": "^4"}},
            "node_modules/own": {"link": True, "resolved": "packages/own"},
            "node_modules/react": {"version": "19.3.1"},
            "node_modules/vite": {"version": "8.3.5"},
            "node_modules/zod": {"version": "4.0.0"},
            "node_modules/plugin": {
                "version": "6.1.2",
                "peerDependencies": {"vite": "^8", "react": "*"},
                "peerDependenciesMeta": {"react": {"optional": True}},
            },
        }
    }
)


def pypi(releases: dict[str, str], requires=(), floor: str = "") -> dict:
    uploads = {
        version: [{"upload_time_iso_8601": f"{day}T10:00:00Z", "requires_python": floor}]
        for version, day in releases.items()
    }
    return {"info": {"requires_dist": list(requires)}, "releases": uploads}


def registry(answers: dict[str, dict], asked: list[str] | None = None):
    """A `get` over `answers`, keyed by package; a name it lacks is a 404."""

    def get(url, _headers):
        name = url.removesuffix("/json").rpartition("/")[2]
        if asked is not None:
            asked.append(name)
        if name not in answers:
            return 404, {}, b""
        return 200, {}, gzip.compress(json.dumps(answers[name]).encode())

    return get


def standing(answers: dict, *found: la.Library, state: dict | None = None):
    reader = la.Libraries({} if state is None else state, NOW, registry(answers))
    return [standing for _, standing in reader.standings(found)]


# --- versions ------------------------------------------------------------------------


def test_versions_sort_as_their_registries_do():
    ordered = ["0.9", "1.0b2", "1.0", "1.0.post1", "1.0.1", "1.10", "2.13.0+cpu"]
    assert sorted(reversed(ordered), key=la.key) == ordered
    assert la.key("1.0") == la.key("1.0.0") == la.key("v1")
    assert la.key("nonsense")[0] == ()
    assert la.normal("Pydantic_Settings.x") == "pydantic-settings-x"


@pytest.mark.parametrize(
    ("spec", "version", "expected"),
    [
        ("<3,>=2.2", "3.1.2", False),
        ("<3,>=2.2", "2.4", True),
        ("<=2.4", "2.4.0", True),
        (">2,!=2.5", "2.5", False),
        ("==2.*", "2.9", True),
        ("==2.*", "3.0", False),
        ("!=3.*", "3.1", False),
        ("==2.4", "2.4.1", False),
        ("===2.4", "2.4", True),
        ("~=2.2", "2.9", True),
        ("~=2.2", "3.0", False),
        ("~=2.2.1", "2.3", False),
        ("", "9", True),
        ("whatever", "9", True),
    ],
)
def test_a_python_requirement_admits_or_refuses(spec, version, expected):
    assert la.allows(la.UV, spec, version) is expected


def test_an_npm_range_admits_or_refuses_and_an_unread_one_admits():
    assert la.allows(la.NPM, "^18 || ^19", "19.3.1")
    assert not la.allows(la.NPM, "^18 || ^19", "20.0.0")
    assert la.allows(la.NPM, "workspace:*", "20.0.0")


def test_a_requirement_is_read_for_its_name_and_its_extra():
    requires = [
        "Pandas<3; python_version < '3.12'",
        "pandas (>=3)",
        'pandas[x]>=1.3; extra == "all_of-it"',
        "pandas-stubs",
        "???",
    ]
    assert la.specs_on(requires, "pandas", "") == ["<3", ">=3"]
    assert la.specs_on(requires, "pandas", "all-of-it") == ["<3", ">=3", ">=1.3"]


# --- locks ---------------------------------------------------------------------------


def test_a_uv_lock_gives_the_projects_own_dependencies_at_their_newest():
    found = la.uv_libraries("uv.lock", UV_LOCK)
    assert [(lib.name, lib.version) for lib in found] == [
        ("lightgbm", "4.6.0"),
        ("numpy", "2.5.1"),
        ("pandas", "2.3.3"),
        ("ruff", "0.17.8"),
    ], "boto3 is data-lake's to move"
    holders = {lib.name: lib.holders for lib in found}
    assert holders["numpy"] == (("pandas", ""),)
    assert holders["pandas"] == (("lightgbm", "arrow"),)


def test_an_npm_lock_gives_each_workspaces_dependencies():
    found = la.npm_libraries("package-lock.json", NPM_LOCK)
    assert [(lib.name, lib.version) for lib in found] == [
        ("react", "19.3.1"),
        ("vite", "8.3.5"),
        ("zod", "4.0.0"),
    ], "a linked workspace is no release"
    assert {lib.name: lib.holders for lib in found} == {
        "react": (),
        "vite": (("plugin", ""),),
        "zod": (),
    }, "an optional peer holds nothing back"


def test_every_lock_is_read_and_nothing_else():
    files = {"uv.lock": UV_LOCK, "web/package-lock.json": NPM_LOCK, "README.md": "x"}
    assert {lib.path for lib in la.libraries(files)} == {"uv.lock", "web/package-lock.json"}
    assert la.is_lock("web/package-lock.json") and not la.is_lock("package.json")
    with pytest.raises(ValueError, match=r"."):
        la.libraries({"uv.lock": "not toml ["})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[tool.ruff]\n", False),
        ('[project]\ndependencies = ["a"]\n', True),
        ("[project]\ndependencies = []\n", False),
        ('[dependency-groups]\ndev = ["a"]\n', True),
        ('[project.optional-dependencies]\ndev = ["a"]\n', True),
    ],
)
def test_a_pyproject_with_no_dependency_needs_no_lock(text, expected):
    assert la.declares("pyproject.toml", text) is expected
    assert la.declares("package.json", text)


# --- the registries ------------------------------------------------------------------


def test_a_release_not_installable_here_is_not_out():
    document = pypi({"1.0": "2026-01-01", "2.0rc1": "2026-02-01"})
    document["releases"]["3.0"] = [{"upload_time_iso_8601": "2026-03-01", "yanked": True}]
    document["releases"]["4.0"] = [
        {"upload_time_iso_8601": "2026-03-01", "requires_python": ">=3.15"}
    ]
    document["releases"]["5.0"] = []
    answer = la.ask(la.UV, "a", "3.14", registry({"a": document}))
    assert answer is not None and answer["releases"] == {"1.0": "2026-01-01"}


def test_npms_answer_stops_at_its_latest_tag():
    versions: dict = {v: {} for v in ("1.0.0", "1.1.0", "2.0.0", "2.0.0-rc.1")}
    versions["1.0.5"] = {"deprecated": "broken"}
    versions["1.1.0"] = {"peerDependencies": {"react": "^19"}}
    document = {
        "dist-tags": {"latest": "1.1.0"},
        "time": dict.fromkeys(versions, "2026-01-01T00:00:00Z"),
        "versions": versions,
    }
    urls = []

    def get(url, _headers):
        urls.append(url)
        return 200, {}, json.dumps(document).encode()

    answer = la.ask(la.NPM, "@types/node", "3.14", get)
    assert answer == {
        "releases": {"1.1.0": "2026-01-01", "1.0.0": "2026-01-01"},
        "requires": {"react": "^19"},
    }
    assert urls == ["https://registry.npmjs.org/@types%2Fnode"]


def test_a_registry_that_will_not_say_is_unknown_never_current():
    def broken(_url, _headers):
        raise OSError("offline")

    assert la.ask(la.UV, "a", "", broken) is None
    assert la.ask(la.UV, "a", "", registry({})) is None
    assert la.ask(la.UV, "a", "", registry({"a": {"info": None}})) is None
    assert standing({}, la.Library(la.UV, "a", "1", "uv.lock")) == [None]


# --- how far behind ------------------------------------------------------------------

LIGHTGBM = la.Library(la.UV, "lightgbm", "4.6.0", "uv.lock")
PANDAS = la.Library(la.UV, "pandas", "2.3.3", "uv.lock", (("mlflow", ""),))


def test_a_library_is_behind_since_the_first_release_it_lacks():
    """ibkr_trader's lightgbm, 2026-12-27: five months behind with an open alert, while no
    PR existed for the check to see."""
    releases = {"4.6.0": "2025-02-15", "4.7.0": "2026-07-18", "4.8.0": "2026-10-01"}
    (behind,) = standing({"lightgbm": pypi(releases)}, LIGHTGBM)
    assert behind == la.Standing("4.8.0", "2026-07-18")


def test_a_release_under_three_weeks_old_is_not_waited_for():
    releases = {"4.6.0": "2025-02-15", "4.7.0": "2026-12-07"}
    assert standing({"lightgbm": pypi(releases)}, LIGHTGBM) == [la.Standing()]
    releases["4.7.0"] = "2026-12-06"
    assert standing({"lightgbm": pypi(releases)}, LIGHTGBM) == [la.Standing("4.7.0", "2026-12-06")]


def test_a_library_another_packages_newest_release_refuses_is_held_by_it():
    releases = {"2.3.3": "2025-09-29", "3.0.0": "2026-08-21", "3.1.0": "2026-10-01"}
    answers = {"pandas": pypi(releases), "mlflow": pypi({"3.9": "2026-12-01"}, ["pandas<3"])}
    (held,) = standing(answers, PANDAS)
    assert held == la.Standing("3.1.0", "2026-08-21", "mlflow")
    answers["mlflow"] = pypi({"3.9": "2026-12-01"}, ["pandas<3.1"])
    (free,) = standing(answers, PANDAS)
    assert free == la.Standing("3.0.0", "2026-08-21"), "as far as it lets it"
    answers["mlflow"] = pypi({"3.9": "2026-12-01"}, ["numpy"])
    assert standing(answers, PANDAS) == [la.Standing("3.1.0", "2026-08-21")]
    del answers["mlflow"]
    assert standing(answers, PANDAS) == [None], "nobody can say whether it is held"


def test_an_npm_library_is_held_by_a_peer():
    vite = la.Library(la.NPM, "vite", "8.0.0", "package-lock.json", (("plugin", ""),))

    def document(versions: dict) -> dict:
        times = dict.fromkeys(versions, "2026-10-01T00:00:00Z")
        return {"dist-tags": {"latest": max(versions)}, "time": times, "versions": versions}

    answers = {
        "vite": document({"8.0.0": {}, "9.0.0": {}}),
        "plugin": document({"6.0.0": {"peerDependencies": {"vite": "^8"}}}),
    }
    assert standing(answers, vite) == [la.Standing("9.0.0", "2026-10-01", "plugin")]


def test_a_hold_is_overdue_after_half_a_year():
    reader = la.Libraries({}, NOW, registry({}))
    assert not reader.overdue(la.Standing("2", "2026-06-30", "x"))
    assert reader.overdue(la.Standing("2", "2026-06-29", "x"))


def test_a_package_is_asked_once_a_day_and_an_outage_keeps_the_answer():
    state: dict = {}
    asked: list[str] = []
    answers = {"lightgbm": pypi({"4.7.0": "2026-07-18"})}
    for hours, reply in ((0, answers), (23, answers), (24, {})):
        when = NOW + _dt.timedelta(hours=hours)
        ((_, said),) = la.Libraries(state, when, registry(reply, asked)).standings([LIGHTGBM])
        assert said is not None and said.target == "4.7.0"
    assert asked == ["lightgbm", "lightgbm"]


def test_a_pass_asks_about_a_bounded_number_of_packages():
    asked: list[str] = []
    found = [la.Library(la.UV, f"p{n}", "1", "uv.lock") for n in range(5)]
    reader = la.Libraries({}, NOW, registry({}, asked), lookups=2)
    assert [said for _, said in reader.standings(found)] == [None] * 5
    assert len(asked) == 2


def test_an_answer_a_week_old_no_longer_says_a_library_is_current():
    state: dict = {}
    answers = {"lightgbm": pypi({"4.6.0": "2025-02-15"})}
    assert standing(answers, LIGHTGBM, state=state) == [la.Standing()]
    for days, expected in ((6, la.Standing()), (7, None)):
        when = NOW + _dt.timedelta(days=days)
        ((_, said),) = la.Libraries(state, when, registry({})).standings([LIGHTGBM])
        assert said == expected


def test_a_pin_by_hand_is_compared_as_precisely_as_it_is_written():
    seven = la.Library(la.GITHUB, "a/b", "7", "ci.yml", partial=True)
    assert not la.newer("v7.9.0", seven) and la.newer("v8.0.0", seven)
    exact = la.Library(la.GITHUB, "a/b", "7.1", "ci.yml", partial=True)
    assert not la.newer("v7", exact) and la.newer("v7.2.0", exact)
    assert la.newer("7.9", la.Library(la.UV, "a", "7", "uv.lock"))


def test_an_actions_releases_are_its_repositorys():
    """setup-uv v7 with v10 out, in four projects (2026-12-28)."""

    def release(tag: str, **over) -> dict:
        return {"tag_name": tag, "published_at": "2026-10-01T00:00:00Z", **over}

    said = [
        release("v10.0.0"),
        release("v11.0.0", prerelease=True),
        release("v12.0.0", draft=True),
        release("cli-v9"),
    ]
    urls = []

    def get(url, _headers):
        urls.append(url)
        return 200, {}, json.dumps(said).encode()

    pin = la.Library(la.GITHUB, "astral-sh/setup-uv", "7", "ci.yml", partial=True)
    ((_, found),) = la.Libraries({}, NOW, get).standings([pin])
    assert found == la.Standing("v10.0.0", "2026-10-01")
    assert urls == ["https://api.github.com/repos/astral-sh/setup-uv/releases?per_page=100"]
    said[:] = [release("nightly")]
    assert la.ask(la.GITHUB, "a/b", "", get) is None, "tags with no version say nothing"


def test_nugets_releases_are_read_a_page_at_a_time_less_the_unlisted():
    def entry(version: str, **over) -> dict:
        about = {"version": version, "published": "2026-10-01T00:00:00Z", **over}
        return {"catalogEntry": about}

    page = "https://api.nuget.org/page"
    urls = []

    def get(url, _headers):
        urls.append(url)
        inline = {"items": [entry("3.0.0"), entry("3.1.0", listed=False), entry("4.0.0-pre")]}
        said = {"items": [entry("2.0.0")]} if url == page else {"items": [{"@id": page}, inline]}
        return 200, {}, gzip.compress(json.dumps(said).encode())

    answer = la.ask(la.NUGET, "Xunit.V3", "", get)
    assert answer == {"releases": dict.fromkeys(("3.0.0", "2.0.0"), "2026-10-01"), "requires": []}
    assert urls[0].endswith("/xunit.v3/index.json") and urls[1:] == [page]


def serving(answers: dict[str, object], urls: list[str] | None = None):
    """A `get` that answers each url in `answers`, and 404 for any other."""

    def get(url, _headers):
        if urls is not None:
            urls.append(url)
        said = answers.get(url)
        return (200, {}, json.dumps(said).encode()) if said is not None else (404, {}, b"")

    return get


def test_a_download_is_compared_with_the_tags_of_its_own_shape():
    """offline-ai's `v2.56.1.windows.2` and `b13269` are no version `_STABLE` reads."""
    url = "https://api.github.com/repos/a/b/releases?per_page=100"

    def release(tag: str, day: str, **over) -> dict:
        return {"tag_name": tag, "published_at": f"{day}T00:00:00Z", **over}

    said = [
        release("v2.98.0-rc1.windows.1", "2026-10-09", prerelease=True),
        release("v2.57.0.windows.1", "2026-10-03", prerelease=True),
        release("v2.57.0.windows.2", "2026-10-03"),
        release("v2.58.0.windows.1", "2026-10-04", draft=True),
        release("v2.56.1.windows.2", "2026-10-01"),
    ]
    get = serving({url: said})
    old = la.Library(la.DOWNLOAD, "a/b", "v2.56.1.windows.1", "supplies.toml")
    odd = la.Library(la.DOWNLOAD, "a/b", "build-7", "supplies.toml")
    found = dict(la.Libraries({}, NOW, get).standings([old, odd]))
    assert found[old] == la.Standing("v2.57.0.windows.2", "2026-10-01")
    assert found[odd] is None, "nothing it can be compared with is not current"


def test_a_repository_that_releases_daily_is_read_past_its_first_page():
    """llama.cpp fills a page in five days, all of it too new to count."""
    url = "https://api.github.com/repos/a/b/releases?per_page=100"
    day = NOW.date()

    def page(n: int) -> list[dict]:
        first = day - _dt.timedelta(days=5 * n)
        tags = [f"b{9999 - 100 * n - i}" for i in range(100)]
        return [{"tag_name": t, "published_at": f"{first}T00:00:00Z"} for t in tags]

    urls: list[str] = []
    pages = {url if n == 0 else f"{url}&page={n + 1}": page(n) for n in range(20)}
    answer = la.ask(la.DOWNLOAD, "a/b", "", serving(dict(pages), urls))
    assert answer is not None and len(urls) == 8, "until a page is DOWNLOADS_BACK old"
    assert answer["releases"]["b9999"] == day.isoformat() and "b9998" not in answer["releases"]
    ((_, found),) = la.Libraries({}, NOW, serving(dict(pages))).standings(
        [la.Library(la.DOWNLOAD, "a/b", "b13", "models.toml")]
    )
    assert found is not None and found.target == "b9499"


def test_a_runtimes_own_releases_and_a_crates_are_read():
    node = [
        {"version": "v27.0.0", "date": "2026-10-20", "lts": False},
        {"version": "v26.15.1", "date": "2026-11-20", "lts": "K"},
    ]
    python = [{"cycle": "3.15", "latest": "3.15.3", "latestReleaseDate": "2026-12-08"}]
    versions = [
        {"num": "4.0.0", "created_at": "2025-10-18T00:00:00Z", "yanked": False},
        {"num": "4.1.0", "created_at": "2025-11-18T00:00:00Z", "yanked": True},
    ]
    get = serving(
        {
            "https://nodejs.org/dist/index.json": node,
            "https://endoflife.date/api/python.json": python,
            "https://crates.io/api/v1/crates/x": {"versions": versions},
        }
    )

    def releases(ecosystem: str, name: str) -> dict:
        answer = la.ask(ecosystem, name, "", get)
        assert answer is not None
        return answer["releases"]

    assert releases(la.RUNTIME, "node") == {"26.15.1": "2026-11-20"}
    assert releases(la.RUNTIME, "python") == {"3.15.3": "2026-12-08"}
    assert releases(la.CRATES, "x") == {"4.0.0": "2025-10-18"}


def test_a_lock_answers_for_the_directories_it_lists():
    assert la.uv_members(UV_LOCK) == ["."], "../data-lake is another project's"
    assert la.members("uv.lock", UV_LOCK) == ["."]
    assert la.members("web/package-lock.json", NPM_LOCK) == [".", "packages/web"]


def test_only_so_many_releases_are_kept():
    releases = {f"1.{n}": "2026-01-01" for n in range(la.KEPT + 5)}
    answer = la.ask(la.UV, "a", "", registry({"a": pypi(releases)}))
    assert answer is not None and len(answer["releases"]) == la.KEPT
    assert "1.44" in answer["releases"] and "1.0" not in answer["releases"]
