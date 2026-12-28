#!/usr/bin/env python3
"""Which files of a project pin a version outside its manifests, and the pins as they run.

`runtime_pins`, `release_pins` and `service_majors` each look for one kind of pin, and all
three need the same three answers first:

- **What a file is once rendered** (`rendered`). devkit's templates become a new project's
  workflows and compose files, and nothing read them: every project generated in the autumn
  of 2026 started on Redis 7 and Node 22.
- **What its variables come to** (`filled`): `FROM python:${VERSION}` and
  `node-version: ${{ matrix.node }}` pin a version one line away, and read as no pin.
- **Which images it starts from** (`images`).

Only text that is there is used. What still holds a variable afterwards is the caller's to
say (`unfilled`), never to skip. Tested in `tests/test_pinned_files.py`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import PurePosixPath

COMPOSE = re.compile(r"(?:docker-)?compose[\w.-]*\.ya?ml")
DOCKERFILE = re.compile(r"Dockerfile(?:\.(?!dockerignore)[\w-]+)?|.+\.Dockerfile")
WORKFLOWS = ".github/workflows/"
_ACTION = re.compile(r"action\.ya?ml")
_IMAGE = re.compile(r"^([ \t]*)(?:-[ \t]+)?(?:image|container):[ \t]*['\"]?([^\s'\"#]+)", re.M)
_DOCKER_ACTION = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*['\"]?docker://([^\s'\"#]+)", re.M)
_FROM = re.compile(
    r"^[ \t]*(?:FROM[ \t]+(?:--platform=\S+[ \t]+)?|COPY[ \t]+(?:--\S+[ \t]+)*?--from=)(\S+)",
    re.M | re.I,
)
_ARG = re.compile(r"^[ \t]*ARG[ \t]+(\w+)=['\"]?([^\s'\"]+)", re.M | re.I)
_VARIABLE = re.compile(r"\$\{(\w+)(?::?-([^{}]*))?\}|\$(\w+)")
_EXPRESSION = re.compile(r"\$\{\{[ \t]*(?:matrix|env)\.([\w-]+)[ \t]*\}\}")
_VERSION = re.compile(r"v?\d[\w.-]*")


def rendered(path: str) -> str:
    """Where a template lands in the project it is rendered into; any other path as it is."""
    parts = PurePosixPath(path).parts
    if "templates" not in parts[:-1]:
        return path
    names = [re.sub(r"^dot-", ".", part) for part in parts[parts.index("templates") + 1 :]]
    if ".github" in names:
        names = names[names.index(".github") :]
    return "/".join(names).removesuffix(".tmpl")


def is_compose(path: str) -> bool:
    return COMPOSE.fullmatch(PurePosixPath(path).name) is not None


def is_dockerfile(path: str) -> bool:
    return DOCKERFILE.fullmatch(PurePosixPath(path).name) is not None


def is_workflow(path: str) -> bool:
    return path.startswith(WORKFLOWS) and path.endswith((".yml", ".yaml"))


def is_action(path: str) -> bool:
    """Whether this defines an action of the project's own, whose steps pin what a
    workflow's do."""
    return _ACTION.fullmatch(PurePosixPath(path).name) is not None


def numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def newest_of(text: str, key: str) -> str:
    """The newest version `key` is given anywhere in a workflow, in a list or alone: a
    matrix that tests an old runtime beside the current one is not behind. "" for none."""
    shape = rf"^[ \t]*(?:-[ \t]+)?{re.escape(key)}:[ \t]*(\S.*)?((?:\n[ \t]*-[ \t]+[^\n:]+$)*)"
    tokens: list[str] = []
    for inline, block in re.findall(shape, text, re.M):
        said = re.sub(r"\s#.*", "", f"{inline}\n{block}", flags=re.M)
        if "${{" not in said:
            tokens += [t for t in re.split(r"[\s,\[\]'\"]+", said) if t and t != "-"]
    versions = [token for token in tokens if _VERSION.fullmatch(token)]
    return max(versions, key=numbers) if versions else next(iter(tokens), "")


def filled(path: str, text: str) -> str:
    """`text` with each variable whose value or default stands in the same file."""
    at = rendered(path)
    if is_workflow(at):
        return _EXPRESSION.sub(lambda m: newest_of(text, m[1]) or m[0], text)
    if not (is_dockerfile(at) or is_compose(at)):
        return text
    given = dict(_ARG.findall(text)) if is_dockerfile(at) else {}
    return _VARIABLE.sub(lambda m: given.get(m[1] or m[3]) or m[2] or m[0], text)


def _built_here(text: str, at: int, indent: str) -> bool:
    """Whether the compose service whose `image:` starts at `at` has a `build:` too, which
    makes that name the project's own to give."""
    before = text[:at].splitlines()[::-1]
    after = text[at:].splitlines()[1:]
    for lines in (before, after):
        for line in lines:
            if line.strip() and len(line) - len(line.lstrip()) < len(indent):
                break
            if line.startswith(f"{indent}build:"):
                return True
    return False


def images(path: str, text: str) -> list[str]:
    """Every image reference a compose file, a workflow or a Dockerfile pulls, filled in."""
    at, text = rendered(path), filled(path, text)
    if is_dockerfile(at):
        return _FROM.findall(text)
    if not (is_compose(at) or is_workflow(at)):
        return []
    found = [m[2] for m in _IMAGE.finditer(text) if not _built_here(text, m.start(), m[1])]
    return found + _DOCKER_ACTION.findall(text)


def unfilled(files: Mapping[str, str]) -> list[str]:
    """The images whose version is a variable nothing in the file gives, or a bare digest.
    One a workflow computes as it runs (`${{ needs.x }}`) names no pin, so there is none to
    read."""
    return [
        f"the image {ref} in {path}"
        for path in sorted(files)
        for ref in images(path, files[path])
        if ("$" in ref and "${{" not in ref)
        or ("@sha256" in ref and ":" not in ref.partition("@")[0].rpartition("/")[2])
    ]
