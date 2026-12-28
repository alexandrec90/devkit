"""`scripts/download_pins.py`: the programs a project downloads by a URL with a version in it.

The URLs are data-lake's, offline-ai's, skinamp's and sports_betting's of 2026-12-28, when
every one of them read as current.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import download_pins as dp
from library_age import DOWNLOAD, GITHUB, RUNTIME, Library

HUB = "https://github.com"
STORAGE = (
    'VERSION = "4.48"\n'
    f'URL = f"{HUB}/seaweedfs/seaweedfs/releases/download/{{VERSION}}/{{ASSET}}"\n'
)
JOB = (
    'version="$(sed -n s/x/y/p scripts/storage-node.py)"\n'
    f'curl -sSfL "{HUB}/seaweedfs/seaweedfs/releases/download/${{version}}/linux.tar.gz"\n'
)


def pins(text: str, path: str = "supplies.toml", **others: str) -> list[tuple[str, str, str]]:
    found, unread = dp.libraries({path: text, **others})
    assert all(library.partial and library.path == path for library in found)
    return [(lib.ecosystem, lib.name, lib.version) for lib in found] + [
        ("unread", said, "") for said in unread
    ]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{HUB}/o/r/releases/download/v4.0.0/r.tar.gz", (GITHUB, "o/r", "4.0.0")),
        (f"{HUB}/o/r/archive/refs/tags/v1.2.tar.gz", (GITHUB, "o/r", "1.2")),
        ("https://raw.githubusercontent.com/o/r/v1.2.3/install.sh", (GITHUB, "o/r", "1.2.3")),
        (
            f"{HUB}/o/git/releases/download/v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe",
            (DOWNLOAD, "o/git", "v2.56.1.windows.2"),
        ),
        (f"{HUB}/o/llama/releases/download/b13269/l.zip", (DOWNLOAD, "o/llama", "b13269")),
        ("https://nodejs.org/dist/v26.15.0/node-x64.msi", (RUNTIME, "node", "26.15.0")),
        (
            "https://vscode.download.prss.microsoft.com/a/stable/b0a8/VSCodeSetup-x64-1.151.0.exe",
            (GITHUB, "microsoft/vscode", "1.151.0"),
        ),
        (
            "https://pkgs.tailscale.com/stable/tailscale-setup-1.106.6-amd64.msi",
            (GITHUB, "tailscale/tailscale", "1.106.6"),
        ),
        (
            "https://download.kiwix.org/release/kiwix-tools/kiwix-tools_win-x86_64-3.8.1.zip",
            (GITHUB, "kiwix/kiwix-tools", "3.8.1"),
        ),
    ],
)
def test_a_download_names_what_it_is_a_release_of(url, expected):
    assert pins(f'url = "{url}"\n') == [expected]
    assert re.search(dp.PATTERN, url), "or git would never hand the file over"


def test_a_program_from_a_host_nothing_here_knows_is_unread():
    url = "https://example.com/tool-1.2.3-x64.exe"
    assert pins(f"{url}\n") == [("unread", f"the download of {url} in supplies.toml", "")]
    commit = "https://raw.githubusercontent.com/o/r/" + "a1" * 20 + "/x.sh"
    assert pins(f"{commit}\n") == [("unread", "the download of o/r in supplies.toml", "")]


@pytest.mark.parametrize(
    "text",
    [
        f"{HUB}/nflverse/nflverse-data/releases/download/pbp/play_{{season}}.parquet",
        f"{HUB}/o/r/releases/latest/download/x.zip",
        "https://raw.githubusercontent.com/o/r/master/install.sh",
        "https://huggingface.co/a/Qwen3.6-GGUF/resolve/a483/Qwen3.6.gguf",
        f"{HUB}/{{repo}}/releases/download/{{tag}}/x.zip",
        f"{HUB}/o/r/releases/download/${{{{ needs.x.outputs.tag }}}}/x.zip",
    ],
)
def test_data_a_branch_and_what_is_only_known_as_it_runs_are_no_pins(text):
    assert pins(text) == []


def test_the_newest_of_a_runtimes_downloads_in_one_file_is_the_one_read():
    base = "https://www.python.org/ftp/python"
    text = f"{base}/3.12.10/python-3.12.10.exe\n{base}/3.15.3/python-3.15.3.exe\n"
    assert pins(text) == [(RUNTIME, "python", "3.15.3")]


def test_a_version_in_a_variable_is_read_where_it_is_assigned():
    assert pins(STORAGE, "scripts/storage-node.py") == [(GITHUB, "seaweedfs/seaweedfs", "4.48")]
    for inputs in ("", 'python-version: "3.14"\n', 'version: "0.9.1"\n'):
        assert pins(inputs + JOB, "ci.sh") == [], "computed: what it is read from is the pin"
    env = JOB.replace(JOB.splitlines()[0], "  version: 4.48")
    assert pins(env, "ci.sh") == [(GITHUB, "seaweedfs/seaweedfs", "4.48")]
    split = (
        f'URL = (\n    f"{HUB}/d/RetroBar/releases/download/v{{taskbar.RETROBAR}}/"\n'
        '    f"RetroBar.{x}.zip"\n)\n'
    )
    given = {"system/taskbar.py": 'RETROBAR = "1.22.122"\n'}
    assert pins(split, "retrobar.py", **given) == [(GITHUB, "d/RetroBar", "1.22.122")]
    assert pins(split, "retrobar.py") == [
        ("unread", "the download of d/RetroBar in retrobar.py", "")
    ]


def checkout(files: dict[str, str], code: int = 0):
    """A `git` whose `origin/main` holds `files`, its grep read by `re`."""

    def git(*args):
        if args[0] == "show":
            text = files[args[1].removeprefix("origin/main:")]
            return subprocess.CompletedProcess(args, 0, text, "")
        hits = [path for path, text in files.items() if re.search(args[-2], text, re.M)]
        listed = "".join(f"origin/main:{path}\n" for path in hits)
        return subprocess.CompletedProcess(args, code or int(not hits), listed, "")

    return git


def test_git_says_which_files_download_and_which_give_the_version():
    files = {
        "retrobar.py": f'f"{HUB}/d/R/releases/download/v{{taskbar.RETROBAR}}/x.zip"',
        "taskbar.py": 'RETROBAR = "1.22.122"\n',
        "other.py": "print()\n",
        "tests/test_x.py": STORAGE,
        "README.md": STORAGE,
    }
    read = dp.found(checkout(files), "main", files)
    assert read == {path: files[path] for path in ("retrobar.py", "taskbar.py")}
    assert dp.libraries(read)[0] == [
        Library(GITHUB, "d/R", "1.22.122", "retrobar.py", partial=True)
    ]
    vendored = dp.found(checkout(files), "main", ["other.py"])
    assert vendored == {}, "a file not asked about is another project's"


def test_a_grep_that_fails_is_unknown_and_one_with_no_match_is_not():
    assert dp.found(checkout({"a.py": "x"}), "main", ["a.py"]) == {}
    assert dp.found(checkout({"a.py": "x"}, code=128), "main", ["a.py"]) is None


def test_what_is_no_code_of_the_projects_is_not_searched():
    for path in ("supplies.toml", ".github/workflows/ci.yml", "x/setup.ps1"):
        assert dp.searchable(path)
    for path in ("uv.lock", "package-lock.json", "docs/a.py", "test_a.py", "a/README.md"):
        assert not dp.searchable(path)
