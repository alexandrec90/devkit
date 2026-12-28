"""`scripts/runtime_pins.py`: every spelling of a pinned Node, Python or .NET.

The first cases are what the checker of `checks/runtimes-stay-current.toml` wrote on
2026-12-28, each of which read as current.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import runtime_pins as rp

WORKFLOW = ".github/workflows/ci.yml"
MATRIX = (
    "  matrix:\n    node: {}\n  steps:\n    - with:\n        node-version: ${{{{ matrix.node }}}}\n"
)


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("Dockerfile", "FROM --platform=linux/amd64 node:18\n", [("node", "18")]),
        (WORKFLOW, MATRIX.format("[16, 18]"), [("node", "18")]),
        (WORKFLOW, MATRIX.format("[18, 26]"), [("node", "26")]),
        (
            "App.csproj",
            "<TargetFrameworks>netstandard2.0;net8.0</TargetFrameworks>\n"
            "<TargetFramework>net10.0-windows</TargetFramework>",
            [("dotnet", "8"), ("dotnet", "10")],
        ),
        (".nvmrc", "lts/hydrogen\n", [("node", "")]),
        ("App.csproj", "<TargetFramework>$(Common)</TargetFramework>", [("dotnet", "")]),
        (WORKFLOW, "  python-version: |\n    3.12\n    3.13\n", [("python", "3.13")]),
        (WORKFLOW, "  - run: uv python install 3.12\n", [("python", "3.12")]),
        ("Dockerfile", "FROM ghcr.io/astral-sh/uv:python3.12-trixie\n", [("python", "3.12")]),
        ("Dockerfile", "ARG V=3.12\nFROM python:$V\n", [("python", "3.12")]),
        ("web/.python-version", "cpython-3.13.1\n", [("python", "3.13")]),
        ("scripts/new-project.py", '"--python-version", default="3.12"', [("python", "3.12")]),
        ("templates/a/dot-nvmrc", "22\n", [("node", "22")]),
        (
            "templates/core/dot-github/workflows/x.yml.tmpl",
            "  node-version: 22\n",
            [("node", "22")],
        ),
    ],
)
def test_a_pin_is_read_however_it_is_spelled(path, text, expected):
    assert rp.holds(path)
    assert rp.pins(path, text) == expected


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (".nvmrc", "lts/*\n"),
        (".nvmrc", ""),
        (WORKFLOW, "  python-version: '3.x'\n"),
        (WORKFLOW, "  python-version: ${{ inputs.python }}\n"),
        ("templates/core/dot-github/workflows/x.yml.tmpl", "  python-version: '{{ python }}'\n"),
        ("App.csproj", "<TargetFramework>netstandard2.0</TargetFramework>"),
        ("Dockerfile", "FROM node:lts-slim\n"),
        ("Dockerfile", "FROM postgres:16\n"),
    ],
)
def test_what_follows_the_newest_or_is_no_runtime_pins_nothing(path, text):
    assert rp.pins(path, text) == []


def test_a_pin_that_cannot_be_read_is_said():
    files = {".nvmrc": "lts/hydrogen", "a/.nvmrc": "24", WORKFLOW: MATRIX.format("${{ x }}")}
    assert rp.unread(files) == [f"the node {WORKFLOW} pins", "the node .nvmrc pins"]
    assert not rp.holds("README.md")
