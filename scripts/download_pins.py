#!/usr/bin/env python3
"""The programs a project downloads at a version written into a URL.

No updater reads one, and neither did `update_coverage`: data-lake's storage ran a SeaweedFS
nine releases old, pinned in a script and downloaded by its workflow, and offline-ai's
`supplies.toml` named a dozen installers that nothing would ever call old (the checker of
`checks/runtimes-stay-current.toml`, 2026-12-28). A URL can stand in any file, so `found`
asks git which files hold one instead of listing the kinds that might.

- **A GitHub release or tag** is compared with the repository's own releases.
- **Node's and Python's own downloads** with theirs, the newest one a file holds: a file that
  mirrors an old one beside the current one is not behind.
- **A vendor's host in `SOURCES`** with the repository that vendor releases from.
- **Any other URL of a program with a version in it is unread**, never current.

A version that is a variable is looked up where it is assigned, in the same file first. One
that is computed as the script runs names no pin, and one assigned nowhere is unread. A
release with no number in its name (`pbp`) is data. Tests and documents download nothing.
Tested in `tests/test_download_pins.py`.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pinned_files as pf
from library_age import DOWNLOAD, GITHUB, RUNTIME, Library

# What a URL ends in when it is a program, and a version in one. Both are read by `git grep
# -E` too, so neither uses anything POSIX lacks.
_PROGRAM = (
    r"\.(zip|exe|msi|msix|msixbundle|tgz|txz|gz|xz|bz2|zst|7z|deb|rpm|dmg|pkg|AppImage|jar"
    r"|whl|nupkg|js|mjs|css|wasm)"
)
PATTERN = (
    r"github\.com/[^ ]+/(releases/download|archive)/"
    r"|raw\.githubusercontent\.com/[^/ ]+/[^/ ]+/(v?[0-9]|[0-9a-f]{40}/)"
    r"|nodejs\.org/dist/|python\.org/ftp/python/"
    rf"|https?://[^ ]*[0-9]\.[0-9][^ ]*{_PROGRAM}"
)
_URL = re.compile(r"https?://[^\s\"'<>`)\\]+")
_RELEASE = re.compile(
    r"https?://(?:www\.)?github\.com/([^/]+/[^/]+)/"
    r"(?:releases/download/([^/]+)|archive/(?:refs/tags/)?(.+?)\.(?:zip|tar\.gz))(?=/|$)"
)
_RAW = re.compile(r"https?://raw\.githubusercontent\.com/([^/]+/[^/]+)/(v?\d[^/]*|[0-9a-f]{40})/")
_RUNTIMES = (
    ("node", re.compile(r"https?://nodejs\.org/dist/v?([^/]+)/")),
    ("python", re.compile(r"https?://(?:www\.)?python\.org/ftp/python/([^/]+)/")),
)
# `(a vendor's download, its version in it; the repository whose releases those are)`.
SOURCES = (
    (re.compile(r"https://vscode\.download\.[^ ]+-(\d+\.\d+\.\d+)\.\w+"), "microsoft/vscode"),
    (re.compile(r"https://pkgs\.tailscale\.com/.+?[-_](\d+\.\d+\.\d+)"), "tailscale/tailscale"),
    (
        re.compile(r"https://download\.kiwix\.org/release/kiwix-tools/.+-(\d+\.\d+\.\d+)"),
        "kiwix/kiwix-tools",
    ),
)
_VERSIONED = re.compile(rf"https?://[^/]+/.*\d\.\d.*{_PROGRAM}(?:[?#].*)?")
_PLAIN = re.compile(r"v?(\d+(?:\.\d+)*)")
_COMMIT = re.compile(r"[0-9a-f]{40}")
# `{VERSION}`, `${version}`, `$VERSION`, `%VERSION%` and `v{taskbar.RETROBAR_VERSION}`.
_FILLED = re.compile(r"\$?\{+([\w.]+)\}+|\$(\w+)|%(\w+)%")
# Two string literals the language joins: a long URL is written over several lines.
_JOINED = re.compile(r"['\"][ \t]*\r?\n[ \t]*[rfb]?['\"]")

NOT_READ = frozenset({"node_modules", "tests", "test", "fixtures", "vendor", "dist", "docs"})
_NO_CODE = re.compile(
    r".+\.(?:md|rst|txt|ipynb|svg|csv|lock|map|min\.js)|.*-lock\.(?:json|yaml)|test_.+|LICENSE.*",
    re.I,
)

Git = Callable[..., object]


def searchable(path: str) -> bool:
    """Whether a URL in this file is one the project downloads from."""
    *folders, name = PurePosixPath(path).parts
    return not NOT_READ & set(folders) and _NO_CODE.fullmatch(name) is None


def _holding(git: Git, base: str, pattern: str, paths: Iterable[str]) -> list[str] | None:
    """Which of `paths` hold `pattern` on `origin/<base>`; None when git cannot say."""
    done = git("grep", "-I", "-l", "-E", pattern, f"origin/{base}")
    code = getattr(done, "returncode", 2)
    if code not in (0, 1):  # 1 is git's word for no match
        return None
    listed = {line.partition(":")[2] for line in str(getattr(done, "stdout", "")).splitlines()}
    return sorted(listed & {path for path in paths if searchable(path)})


def found(git: Git, base: str, paths: Iterable[str]) -> dict[str, str] | None:
    """The files of `paths` that download a program, and those that assign a version one of
    them only names; None when git cannot show them."""
    known = set(paths)
    files: dict[str, str] = {}
    pattern = PATTERN
    for _look in range(2):
        holding = _holding(git, base, pattern, known)
        if holding is None:
            return None
        for path in holding:
            if path not in files:
                shown = git("show", f"origin/{base}:{path}")
                if getattr(shown, "returncode", 1) != 0:
                    return None
                files[path] = str(getattr(shown, "stdout", "") or "")
        names = _elsewhere(files)
        if not names:
            return files
        pattern = rf"(^|[^A-Za-z0-9_])({'|'.join(names)}) *[:=]"
    return files


def _elsewhere(files: Mapping[str, str]) -> list[str]:
    """The variables in a URL's version that its own file does not assign."""
    named = {
        name
        for path, text in files.items()
        for _repo, tag, _url in _releases(pf.filled(path, _whole(text)))
        for name in _variables(tag)
        if _assigned(name, text) is None
    }
    return sorted(named)


def _whole(text: str) -> str:
    return _JOINED.sub("", text)


def _variables(said: str) -> list[str]:
    return [(m[1] or m[2] or m[3]).rpartition(".")[2] for m in _FILLED.finditer(said)]


def _assigned(name: str, text: str) -> str | None:
    """The version `text` gives a variable, "" where it computes one, None where it does not
    name it. An `=` is asked before a `:`, which in a workflow is as often some action's
    input of the same name."""
    shape = rf"(?<![\w.-]){re.escape(name)}(?:[ \t]*:[ \t]*\w+)?[ \t]*{{}}[ \t]*(.*)"
    values = next((v for sign in "=:" if (v := re.findall(shape.format(sign), text))), [])
    said = [value.strip() for value in values]
    literal = [re.match(r"[rf]?['\"]?(v?\d[\w.+-]*)", value) for value in said]
    return next((found[1] for found in literal if found), "" if said else None)


def _fill(said: str, path: str, files: Mapping[str, str]) -> str | None:
    """`said` with its variables given; None where one is computed. One nothing assigns is
    left as it stands."""
    texts = [files[path], *(files[other] for other in sorted(files) if other != path)]
    for match in list(_FILLED.finditer(said)):
        name = _variables(match[0])[0]
        value = next((v for text in texts if (v := _assigned(name, text)) is not None), None)
        if value == "":
            return None
        said = said.replace(match[0], value or match[0])
    return said


def _releases(text: str) -> Iterator[tuple[str, str, str]]:
    """`(repository, tag, url)` for each GitHub download."""
    for url in _URL.findall(text):
        for shape in (_RELEASE, _RAW):
            for match in shape.finditer(url):
                yield match[1], next(part for part in match.groups()[1:] if part), url


def _github(path: str, files: Mapping[str, str], text: str) -> Iterator[tuple[str, str, str]]:
    """`(ecosystem, repository, version)` of each GitHub download, "" for one unread."""
    for repository, said, _url in _releases(text):
        if ("$" in said and "{{" in said) or _FILLED.search(repository):
            continue  # A workflow's own expression, or a program that is only known as it runs.
        tag = _fill(said, path, files)
        if tag is None or not (re.search(r"\d", tag) or _FILLED.search(tag)):
            continue
        plain = _PLAIN.fullmatch(tag)
        if plain:
            yield GITHUB, repository, plain[1]
        else:
            readable = not (_COMMIT.fullmatch(tag) or _FILLED.search(tag))
            yield DOWNLOAD, repository, tag if readable else ""


def _others(text: str) -> Iterator[tuple[str, str, str]]:
    """The same of every download that is not GitHub's."""
    runtimes: dict[str, list[str]] = {}
    for url in _URL.findall(text):
        if _RELEASE.match(url) or _RAW.match(url):
            continue
        runtime = next(((n, m[1]) for n, shape in _RUNTIMES if (m := shape.match(url))), None)
        source = next(((repo, m[1]) for shape, repo in SOURCES if (m := shape.match(url))), None)
        if runtime:
            runtimes.setdefault(runtime[0], []).append(runtime[1])
        elif source:
            yield GITHUB, *source
        elif _VERSIONED.fullmatch(url):
            yield "", url, ""
    for name, versions in runtimes.items():
        read = [version for version in versions if _PLAIN.fullmatch(version)]
        yield RUNTIME, name, max(read, key=pf.numbers) if read else ""


def libraries(files: Mapping[str, str]) -> tuple[list[Library], list[str]]:
    """Every program `files` download as a `Library`, and those that cannot be read."""
    pinned, unread = [], []
    for path in sorted(files):
        text = pf.filled(path, _whole(files[path]))
        for ecosystem, name, version in dict.fromkeys(
            [*_github(path, files, text), *_others(text)]
        ):
            if version:
                pinned.append(Library(ecosystem, name, version, path, partial=True))
            else:
                unread.append(f"the download of {name} in {path}")
    return pinned, unread
