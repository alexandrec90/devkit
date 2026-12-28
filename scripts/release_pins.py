#!/usr/bin/env python3
"""The libraries and tools a project pins outside a lock, for `library_age` to compare.

A lock holds what a project imports. What its workflows and hooks run was read by nobody:
four projects used `astral-sh/setup-uv@v7` with v10 out, four ran a ruff hook two releases
older than the rest, and devkit's own gate ran a third version of it (the checker of
`checks/runtimes-stay-current.toml`, 2026-12-28). `libraries` finds:

- a GitHub Action, by its tag or the version in the comment beside a commit;
- a pre-commit hook, by its rev;
- a version a command installs (`uvx ruff@0.16.0`, `pip install x==1`, `npx y@2`), and one
  a setup action is told to;
- an exact pin in a `requirements.txt`, which has no lock;
- a NuGet package a `.csproj` references, and what the `package.json` of one of devkit's
  templates allows: neither has a lock, and every new project starts on the second.

What names no version follows the newest by itself. What names one this cannot read is
returned as unread. `vendored` finds the libraries copied into the tree, whose version
nothing says at all. Tested in `tests/test_release_pins.py`.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pinned_files as pf
from library_age import GITHUB, NPM, NUGET, UV, Library

PRE_COMMIT = ".pre-commit-config.yaml"
_USES = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*['\"]?([^\s'\"#]+)['\"]?[ \t]*(#.*)?$", re.M)
_REPO = re.compile(r"^[ \t]*-[ \t]*repo:[ \t]*['\"]?([^\s'\"#]+)", re.M)
_REV = re.compile(r"^[ \t]*rev:[ \t]*['\"]?([^\s'\"#]+)['\"]?[ \t]*(#.*)?$", re.M)
_COMMIT = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"(?:.*/)?v?(\d+(?:\.\d+)*)")
_REQUIREMENTS = re.compile(r"requirements[\w.-]*\.txt")
_NUGET = re.compile(r".+\.csproj|Directory\.Packages\.props")
_PACKAGE = re.compile(
    r"<Package(?:Reference|Version)\s[^>]*?\b(?:Include|Update)=\"([^\"]+)\""
    r"[^>]*?\bVersion=\"\[?([^\"\],]+)"
)
# An npm range: what it holds back is everything past its first number, or, before a 1.0,
# past its second.
_RANGE = re.compile(r"\"((?:@[\w.-]+/)?[\w.-]+)\":\s*\"[\^~]?(0\.\d+|\d+)[\w.-]*\"")
_DEPENDENCIES = re.compile(r"\"(?:dev|optional)?[dD]ependencies\":\s*\{([^}]*)\}")
_NAMED = r"(?<![\w./@-])([A-Za-z][\w.-]*)(?:\[[^\]]*\])?"
_EXACT = re.compile(_NAMED + r"\s*==\s*['\"]?(\$(?!\{\{)|\d+(?:\.\d+)*)")
_AT = re.compile(_NAMED + r"@['\"]?(\$(?!\{\{)|\d+(?:\.\d+)*)")
_NPM_AT = re.compile(
    r"(?<![\w./-])((?:@[\w.-]+/)?[A-Za-z][\w.-]*)@[\^~v]?(\$(?!\{\{)|\d+(?:\.\d+)*)"
)
_UV_RUN = re.compile(r"\b(?:uvx|uv tool (?:run|install))\b")
_PIP = re.compile(r"\b(?:uvx|uv (?:tool|run)|pipx|pip3?)\b")
_NPX = re.compile(
    r"\b(?:npx|npm (?:i|install|add|exec|x)|pnpm (?:dlx|add)|yarn (?:dlx|add)|bunx)\b"
)
# The tool a setup action installs, and the `version:` it is given.
_SETUP = re.compile(
    r"uses:[ \t]*['\"]?(astral-sh/setup-uv|pnpm/action-setup)@[^\n]*"
    r"(?:\n(?![ \t]*-[ \t])[^\n]*)*?\n[ \t]*version:[ \t]*['\"]?v?(\d+(?:\.\d+)*)"
)
SETS_UP = {"astral-sh/setup-uv": (UV, "uv"), "pnpm/action-setup": (NPM, "pnpm")}
_COPIED = re.compile(r".+\.(?:js|mjs|css)")
_MINIFIED = re.compile(r".+\.min\.(?:js|css)")
COPIES = frozenset({"vendor", "third_party"})
NOT_SHIPPED = frozenset({"node_modules", "tests", "test", "fixtures", "templates", "dist"})

# `(ecosystem, name, version)`: "" is a version that is there and cannot be read.
Pin = tuple[str, str, str]


def holds(path: str) -> bool:
    """Whether a file can pin a release outside a lock."""
    at = pf.rendered(path)
    kinds = (pf.is_workflow, pf.is_action, pf.is_dockerfile, pf.is_compose)
    name = PurePosixPath(at).name
    return (
        any(kind(at) for kind in kinds)
        or name == PRE_COMMIT
        or name.endswith(".sh")
        or _REQUIREMENTS.fullmatch(name) is not None
        or _NUGET.fullmatch(name) is not None
        or _is_template_package(path)
    )


def _is_template_package(path: str) -> bool:
    at = pf.rendered(path)
    return at != path and PurePosixPath(at).name == "package.json"


def _nuget(text: str) -> Iterator[Pin]:
    for name, said in _PACKAGE.findall(text):
        yield NUGET, name, said if re.fullmatch(r"\d+(?:\.\d+)*", said) else ""


def _ranges(text: str) -> Iterator[Pin]:
    for block in _DEPENDENCIES.findall(text):
        for name, version in _RANGE.findall(block):
            yield NPM, name, version


def _tagged(ref: str, comment: str) -> str | None:
    """The version a git ref names, "" for a commit whose comment says none, and None for a
    branch, which follows the newest."""
    if _COMMIT.fullmatch(ref):
        said = re.search(r"(?<![\w.])v?(\d+(?:\.\d+)*)(?![\w-])", comment)
        return said[1] if said else ""
    tag = _TAG.fullmatch(ref)
    return tag[1] if tag else None


def _is_devkit(repository: str) -> bool:
    """devkit's own rev is moved by the adoption of its release."""
    return repository.rstrip("/").removesuffix(".git").endswith("/devkit")


def _actions(text: str) -> Iterator[Pin]:
    for ref, comment in _USES.findall(text):
        where, at, tag = ref.partition("@")
        repository = "/".join(where.split("/")[:2])
        if not at or ref.startswith((".", "docker://")) or _is_devkit(repository):
            continue
        version = _tagged(tag, comment)
        if version is not None:
            yield GITHUB, repository, version
    for action, version in _SETUP.findall(text):
        yield *SETS_UP[action], version


def _hooks(text: str) -> Iterator[Pin]:
    for block in re.split(r"(?m)^(?=[ \t]*-[ \t]*repo:)", text):
        repo, rev = _REPO.search(block), _REV.search(block)
        if repo is None or rev is None or _is_devkit(repo[1]):
            continue
        hosted = re.fullmatch(r"https?://github\.com/([^/]+/[^/]+?)(?:\.git)?/?", repo[1])
        version = _tagged(rev[1], rev[2] or "")
        yield (GITHUB, hosted[1], version or "") if hosted else (GITHUB, repo[1], "")
    for name, version in _EXACT.findall(re.sub(r"(?m)(?:^|\s)#.*", "", text)):
        yield UV, name.lower(), version.strip("$")


def _commands(text: str) -> Iterator[Pin]:
    """The versions the commands in `text` install, a variable nothing fills in as unread."""
    lines = re.sub(r"(?m)^[ \t]*#.*\n?", "", text).replace("\\\n", " ")
    for command in re.split(r"\n|&&|\|\||[;|]", lines):
        found = _EXACT.findall(command) if _PIP.search(command) else []
        if _UV_RUN.search(command):
            found += _AT.findall(command)
        for name, version in found:
            yield UV, name.lower(), version.strip("$")
        for name, version in _NPM_AT.findall(command) if _NPX.search(command) else ():
            yield NPM, name, version.strip("$")


def _requirements(text: str) -> Iterator[Pin]:
    """The exact pins, and as unread a range with a ceiling, which nothing lifts."""
    for line in text.replace("\\\n", " ").splitlines():
        asked = line.partition("#")[0].partition(";")[0].partition(" --")[0].strip()
        named = re.match(r"([A-Za-z][\w.-]*)(?:\[[^\]]*\])?\s*(.*)", asked)
        if named is None:
            continue
        exact = re.fullmatch(r"={2,3}\s*(\d+(?:\.\d+)*)(?:\.post\d+)?", named[2])
        if exact or re.search(r"<|~=|==", named[2]):
            yield UV, named[1].lower(), exact[1] if exact else ""


def pins(path: str, text: str) -> list[Pin]:
    """Every release `path` pins."""
    at, text = pf.rendered(path), pf.filled(path, text)
    name = PurePosixPath(at).name
    found: list[Pin] = []
    if pf.is_workflow(at) or pf.is_action(at):
        found += _actions(text)
    if name == PRE_COMMIT:
        return list(_hooks(text))
    if _REQUIREMENTS.fullmatch(name):
        return list(_requirements(text))
    if _NUGET.fullmatch(name):
        return list(_nuget(text))
    if _is_template_package(path):
        return list(_ranges(text))
    if pf.is_workflow(at) or pf.is_action(at) or pf.is_dockerfile(at) or name.endswith(".sh"):
        found += _commands(text)
    for ref in pf.images(path, text):
        image = re.search(r"(?:^|/)uv:(\d+(?:\.\d+)*)", ref)
        found += [(UV, "uv", image[1])] if image else []
    return found


def libraries(files: Mapping[str, str]) -> tuple[list[Library], list[str]]:
    """Every pinned release as a `Library`, compared only as precisely as it is written,
    and those that cannot be read."""
    found, unread = [], []
    for path in sorted(files):
        for ecosystem, name, version in dict.fromkeys(pins(path, files[path])):
            if version:
                found.append(Library(ecosystem, name, version, path, partial=True))
            else:
                unread.append(f"the version of {name} in {path}")
    return found, unread


def vendored(paths: Iterable[str], locked: Iterable[Library]) -> dict[str, list[str]]:
    """`directory -> the library files copied into it` that no locked npm dependency
    answers for. A copy beside its lock is moved with it; one alone is as old as the day it
    was made, and says so nowhere (agent-terminal's terminal, 2026-12-28)."""
    known = {lib.name.rpartition("/")[2].lower() for lib in locked if lib.ecosystem == NPM}
    found: dict[str, list[str]] = {}
    for path in sorted(paths):
        *folders, name = PurePosixPath(path).parts
        copied = (_COPIED.fullmatch(name) and COPIES & set(folders)) or _MINIFIED.fullmatch(name)
        stem = re.sub(r"(?:\.min)?\.(?:js|mjs|css)$", "", name).lower()
        if copied and not NOT_SHIPPED & set(folders) and stem not in known:
            found.setdefault("/" + "/".join(folders), []).append(path)
    return found
