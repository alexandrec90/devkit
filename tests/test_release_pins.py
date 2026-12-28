"""`scripts/release_pins.py`: the libraries and tools pinned outside a lock.

On 2026-12-28 four projects ran `setup-uv@v7` with v10 out and four a ruff hook two releases
old, and every one of them read as current.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_pins as rel
from library_age import CRATES, GITHUB, NPM, NUGET, UV, Library

WORKFLOW = ".github/workflows/ci.yml"
SHA = "a1" * 20
JOB = f"""steps:
  - uses: actions/checkout@v5
  - uses: o/commented@{SHA} # v3.2.1
  - uses: o/bare@{SHA}
  - uses: o/branch@main
  - uses: ./.github/actions/setup
  - uses: o/devkit/.github/workflows/x.yml@v1
  - uses: astral-sh/setup-uv@v7
    with:
      version: "0.9.1"
"""
HOOKS = """repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.16.0
    hooks:
      - id: ruff
        additional_dependencies: [tomli==2.0.1]
  - repo: https://github.com/o/devkit
    rev: v0.1.0
  - repo: local
  - repo: https://gitlab.com/x/y
    rev: v1.0
"""


def test_an_action_is_read_by_its_tag_or_the_comment_beside_its_commit():
    assert rel.pins(WORKFLOW, JOB) == [
        (GITHUB, "actions/checkout", "5"),
        (GITHUB, "o/commented", "3.2.1"),
        (GITHUB, "o/bare", ""),
        (GITHUB, "astral-sh/setup-uv", "7"),
        (UV, "uv", "0.9.1"),
    ], "a branch follows the newest, and devkit's own rev is the adoption's"


def test_a_hook_is_read_by_its_rev():
    for path in (rel.PRE_COMMIT, "templates/core/dot-pre-commit-config.yaml.tmpl"):
        assert rel.pins(path, HOOKS) == [
            (GITHUB, "astral-sh/ruff-pre-commit", "0.16.0"),
            (GITHUB, "https://gitlab.com/x/y", ""),
            (UV, "tomli", "2.0.1"),
        ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("uvx ruff@0.16.0 check .", [(UV, "ruff", "0.16.0")]),
        ("pip install Requests==2.1 \\\n    b==3", [(UV, "requests", "2.1"), (UV, "b", "3")]),
        ("npx @scope/y@2 && npm ci", [(NPM, "@scope/y", "2")]),
        ("pip install z==$Z", [(UV, "z", "")]),
        ("pip install -U pip", []),
        ("git clone git@1.example", []),
    ],
)
def test_a_command_that_installs_a_version_pins_it(command, expected):
    assert rel.pins(WORKFLOW, f"  - run: {command}\n") == expected
    assert rel.pins("setup.sh", f"{command}\n") == expected


def test_an_image_of_a_tool_pins_the_tool():
    copied = "COPY --from=ghcr.io/astral-sh/uv:0.9.1 /uv /bin/\n"
    assert rel.pins("Dockerfile", copied) == [(UV, "uv", "0.9.1")]


def test_requirements_have_no_lock_so_their_pins_are_the_versions():
    text = "numpy==2.1.0\npandas>=2\nflask<3  # why\n-r other.txt\nx[y]===1.2 ; a<'4'\n"
    assert rel.pins("api/requirements-dev.txt", text) == [
        (UV, "numpy", "2.1.0"),
        (UV, "flask", ""),
        (UV, "x", "1.2"),
    ]


def test_a_dotnet_projects_packages_are_read_where_they_are_named():
    text = (
        '<PackageReference Include="xunit" Version="2.9.3" />\n'
        '<PackageReference Include="Velopack" Version="[0.0.1298]" />\n'
        '<PackageReference Include="Var" Version="$(V)" />\n'
        '<PackageReference Include="Central" />\n'
    )
    assert rel.pins("src/App.csproj", text) == [
        (NUGET, "xunit", "2.9.3"),
        (NUGET, "Velopack", "0.0.1298"),
        (NUGET, "Var", ""),
    ]
    assert rel.holds("Directory.Packages.props")


def test_a_package_is_read_however_its_version_is_written():
    text = (
        '<PackageReference Version="1.0" Include="First" />\n'
        '<PackageReference Include="Child"><PrivateAssets>all</PrivateAssets>\n'
        "  <Version>2.0</Version></PackageReference>\n"
        '<PackageReference Include="None"><PrivateAssets>all</PrivateAssets></PackageReference>\n'
    )
    assert rel.pins("src/App.csproj", text) == [
        (NUGET, "First", "1.0"),
        (NUGET, "Child", "2.0"),
    ]


def test_a_tag_that_is_no_plain_version_is_unread_and_no_branch():
    """`v4.1.0-rc1` passed for a branch that follows the newest (2026-12-28)."""
    for ref in ("v4.1.0-rc1", "a1b2c3d"):
        assert rel.pins(WORKFLOW, f"  - uses: o/a@{ref}\n") == [(GITHUB, "o/a", "")]
        hook = f"repos:\n  - repo: https://github.com/o/h\n    rev: {ref}\n"
        assert rel.pins(rel.PRE_COMMIT, hook) == [(GITHUB, "o/h", "")]
    assert rel.pins(WORKFLOW, "  - uses: o/a@main\n") == []


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("npm@11.11.1", (NPM, "npm", "11.11.1")),
        ("pnpm@10.0.0+sha512.ab", (NPM, "pnpm", "10.0.0")),
        ("yarn@4.1.0", (NPM, "@yarnpkg/cli-dist", "4.1.0")),
        ("yarn@1.22.0", (NPM, "yarn", "1.22.0")),
    ],
)
def test_the_package_manager_a_manifest_names_is_a_pin(said, expected):
    """roguelike's npm 11 with npm 12 out (2026-12-28)."""
    assert rel.pins("web/package.json", f'{{"packageManager": "{said}"}}') == [expected]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "cargo install dotenv-linter --version 4.0.0 --locked",
            (CRATES, "dotenv-linter", "4.0.0"),
        ),
        ("cargo install --locked just@1.2.3", (CRATES, "just", "1.2.3")),
        ("go install github.com/x/y/cmd/z@v1.7.0", ("", "github.com/x/y/cmd/z", "")),
        ("winget install --id A.B --version 1.2", ("", "A.B", "")),
        ("dotnet tool install -g vpk --version 1.2.0", (NUGET, "vpk", "1.2.0")),
    ],
)
def test_a_tool_another_installer_pins_is_read_or_said_to_be_unread(command, expected):
    assert rel.pins(WORKFLOW, f"  - run: {command}\n") == [expected]
    assert rel.pins(WORKFLOW, "  - run: go install x/y@latest\n") == []


def test_a_templates_package_json_has_no_lock_so_its_ranges_are_read():
    text = '{"version": "1.2.3", "devDependencies": {"@types/node": "^24.0.0", "a": "~0.4.1"}}'
    template = "templates/features/frontend/package.json"
    assert rel.pins(template, text) == [(NPM, "@types/node", "24"), (NPM, "a", "0.4")]
    assert rel.pins("package.json", text) == [], "a project's own has a lock"


def test_every_pin_is_a_library_and_one_with_no_version_is_unread():
    found, unread = rel.libraries({WORKFLOW: JOB + JOB, "README.md": "uvx ruff@1"})
    assert found[0] == Library(GITHUB, "actions/checkout", "5", WORKFLOW, partial=True)
    assert len(found) == 4 and unread == [f"the version of o/bare in {WORKFLOW}"]


def test_only_a_file_that_can_pin_a_release_is_asked_for():
    for path in (WORKFLOW, "Dockerfile", "compose.yaml", "requirements.txt", "x/run.sh"):
        assert rel.holds(path)
    assert not rel.holds("src/app.py") and not rel.holds("package.json")


def test_a_library_copied_into_the_tree_is_found_unless_a_lock_names_it():
    """agent-terminal's terminal, 2026-12-28: as old as the day it was copied, unsaid."""
    paths = [
        "app/vendor/xterm.js",
        "app/vendor/xterm.css",
        "static/jquery.min.js",
        "web/node_modules/a.min.js",
        "tests/vendor/b.js",
        "src/app.js",
    ]
    jquery = Library(NPM, "jquery", "4.0.0", "package-lock.json")
    assert rel.vendored(paths, [jquery]) == {
        "/app/vendor": ["app/vendor/xterm.css", "app/vendor/xterm.js"]
    }
    assert rel.vendored(paths, [jquery, Library(NPM, "@xterm/xterm", "6", "p")]) == {}
