#!/usr/bin/env python3
"""Every version of Node, Python and .NET a project's files pin, however it is spelled.

`update_coverage` compares them with the newest settled release. A pin this read wrongly
or not at all made its project current: `FROM --platform=linux/amd64 node:18`, a matrix, a
second framework in one `.csproj` and `lts/hydrogen` each did (the checker of
`checks/runtimes-stay-current.toml`, 2026-12-28). So a value is one of three things: a
version, one that follows the newest release by itself (`lts/*`, `3.x`), or **unread**,
which leaves the project not known to be current.

A runtime given several versions in one place is read by its newest, since testing an old
one beside the current one is not running on it. Tested in `tests/test_runtime_pins.py`.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pinned_files as pf

NODE, PYTHON, DOTNET = "node", "python", "dotnet"
RUNTIMES = (NODE, PYTHON, DOTNET)
# How many parts of a version make a release of its own: Python's minor is one.
PARTS = {NODE: 1, PYTHON: 2, DOTNET: 1}
FLOATING = frozenset({"lts/*", "lts", "node", "stable", "latest", "current", "3.x", "3", "x", "*"})
# A runtime's `setup-` input: its value, then a list or a block of versions under it.
_INPUT = re.compile(
    r"^[ \t]*(?:-[ \t]+)?([a-z][\w-]*)-version:[ \t]*(\S.*)?"
    r"((?:\n[ \t]*(?:-[ \t]+)?['\"]?v?\d[\w.*-]*['\"]?[ \t]*(?=\n|\Z))*)",
    re.M,
)
_INSTALLED = re.compile(r"(?:uv python install|--python)[ =]+['\"]?(\d+\.\d+)")
_DEVKIT_PYTHON = re.compile(r"^\[python\][^\[]*?^version\s*=\s*['\"]([^'\"]+)", re.M | re.S)
_FRAMEWORKS = re.compile(r"<TargetFrameworks?>([^<]+)<")
_SDK = re.compile(r'"version"\s*:\s*"([^"]+)"')
# What a new project gets when nobody asks for another, in devkit alone.
_GENERATED = re.compile(r"\"--python-version\",\s*default=\"([^\"]+)\"")

# `(runtime, value)`: a version cut to `PARTS`, or "" for one that cannot be read.
Pin = tuple[str, str]


def _newest(tokens: list[str], parts: int) -> str:
    """The newest version among `tokens`, cut to `parts`; "" where none has that many."""
    read = [re.match(r"[v^~]?(\d+(?:\.\d+)*)", token) for token in tokens]
    cut = [tuple(int(n) for n in found[1].split("."))[:parts] for found in read if found]
    whole = [version for version in cut if len(version) == parts]
    return ".".join(str(n) for n in max(whole)) if whole else ""


def _value(runtime: str, said: str) -> list[Pin]:
    """What one written value pins: nothing where it floats, or a workflow or devkit's own
    rendering fills it in."""
    said = re.sub(r"(?:^|\s)#.*", "", said, flags=re.M).strip()
    tokens = [t for t in re.split(r"[\s,\[\]'\"|]+", said) if t and t not in {"-", ">"}]
    computed = "{{" in said and "matrix." not in said and "env." not in said
    if not tokens or computed:
        return []
    newest = _newest(tokens, PARTS[runtime])
    if newest:
        return [(runtime, newest)]
    # `3` and `3.x` are Python's newest, and `>=3.12` is a floor the newest meets.
    floats = all(token.lower() in FLOATING or token.startswith(">=") for token in tokens)
    return [] if floats else [(runtime, "")]


def _node_file(text: str) -> list[Pin]:
    return _value(NODE, (text.strip().splitlines() or [""])[0])


def _python_file(text: str) -> list[Pin]:
    first = (text.strip().splitlines() or [""])[0]
    return _value(PYTHON, re.sub(r"^c?python[-@]", "", first))


def _matched(runtime: str, shape: re.Pattern[str]) -> Callable[[str], list[Pin]]:
    return lambda text: [pin for said in shape.findall(text) for pin in _value(runtime, said)]


def _frameworks(text: str) -> list[Pin]:
    """The newest .NET each project file targets; `netstandard2.0` and `net48` are none."""
    found = []
    for listed in _FRAMEWORKS.findall(text):
        majors = [int(major) for major in re.findall(r"\bnet(\d+)\.\d", listed)]
        found += [(DOTNET, str(max(majors)))] if majors else []
        found += [(DOTNET, "")] if "$(" in listed and not majors else []
    return found


FILES: tuple[tuple[re.Pattern[str], Callable[[str], list[Pin]]], ...] = (
    (re.compile(r"(?:.*/)?\.(?:nvmrc|node-version)"), _node_file),
    (re.compile(r"(?:.*/)?\.python-version"), _python_file),
    (re.compile(r"(?:.*/)?\.devkit\.toml"), _matched(PYTHON, _DEVKIT_PYTHON)),
    (re.compile(r"scripts/new-project\.py"), _matched(PYTHON, _GENERATED)),
    (re.compile(r"(?:.*/)?global\.json"), _matched(DOTNET, _SDK)),
    (re.compile(r".+\.(?:cs|fs|vb)proj|(?:.*/)?Directory\.Build\.props"), _frameworks),
)


def _image(ref: str) -> list[Pin]:
    """The runtime an image is a build of, whatever registry serves it."""
    name, _, tag = ref.partition("@")[0].rpartition(":")
    if not name or "/" in tag:
        return []
    last = name.rpartition("/")[2]
    if last == "uv":  # `ghcr.io/astral-sh/uv:python3.12-bookworm`
        found = re.search(r"python(\d+\.\d+)", tag)
        return [(PYTHON, found[1])] if found else []
    runtime = DOTNET if "/dotnet/" in name else last
    if runtime not in PARTS or not tag[:1].isdigit():
        return []
    return _value(runtime, tag.partition("-")[0])


def holds(path: str) -> bool:
    """Whether a file can pin a runtime."""
    at = pf.rendered(path)
    named = any(shape.fullmatch(at) for shape, _ in FILES)
    kinds = (pf.is_workflow, pf.is_action, pf.is_dockerfile, pf.is_compose)
    return named or any(kind(at) for kind in kinds)


def pins(path: str, text: str) -> list[Pin]:
    """Every runtime `path` pins, in the order it does."""
    at, text = pf.rendered(path), pf.filled(path, text)
    found = [pin for shape, read in FILES if shape.fullmatch(at) for pin in read(text)]
    if pf.is_workflow(at) or pf.is_action(at):
        for runtime, inline, block in _INPUT.findall(text):
            if runtime in PARTS:
                found += _value(runtime, f"{inline}\n{block}")
    if pf.is_workflow(at) or pf.is_action(at) or pf.is_dockerfile(at):
        found += [(PYTHON, version) for version in _INSTALLED.findall(text)]
    return found + [pin for ref in pf.images(path, text) for pin in _image(ref)]


def unread(files: Mapping[str, str]) -> list[str]:
    """The pins of a runtime known here, in a spelling that is not."""
    found = {
        f"the {runtime} {path} pins"
        for path, text in files.items()
        for runtime, version in pins(path, text)
        if not version
    }
    return sorted(found)
