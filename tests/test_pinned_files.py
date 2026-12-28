"""`scripts/pinned_files.py`: which files pin a version outside a manifest, as they run."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pinned_files as pf

WORKFLOW = ".github/workflows/ci.yml"


def test_a_template_is_the_file_it_renders_to():
    """Every project generated in the autumn of 2026 started on an old Redis and Node."""
    gate = "templates/core/dot-github/workflows/pr-gate.yml.tmpl"
    assert pf.rendered(gate) == ".github/workflows/pr-gate.yml"
    assert pf.is_compose(pf.rendered("templates/features/docker/docker-compose.yml.tmpl"))
    assert pf.rendered("web/Dockerfile") == "web/Dockerfile"
    assert pf.rendered("docs/templates") == "docs/templates", "a file of that name is none"


def test_each_kind_of_file_is_known_by_its_path():
    assert pf.is_compose("a/compose.prod.yaml") and not pf.is_compose("composer.json")
    assert pf.is_dockerfile("Dockerfile.web") and pf.is_dockerfile("web.Dockerfile")
    assert not pf.is_dockerfile("Dockerfile.dockerignore")
    assert pf.is_workflow(WORKFLOW) and not pf.is_workflow("docs/ci.yml")
    assert pf.is_action(".github/actions/setup/action.yml") and not pf.is_action("reaction.yml")


def test_a_matrix_is_its_newest_version():
    assert pf.numbers("v3.14.2") == (3, 14, 2)
    assert pf.newest_of("  node: [18, '26', 9]  # old ones too\n", "node") == "26"
    assert pf.newest_of("  python:\n    - '3.9'\n    - '3.14'\n", "python") == "3.14"
    assert pf.newest_of("  os: [ubuntu-latest]\n", "os") == "ubuntu-latest"
    assert pf.newest_of("  node: ${{ inputs.node }}\n", "node") == ""
    assert pf.newest_of("", "node") == ""


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("Dockerfile", "ARG V=3.12\nFROM python:${V}-slim\n", ["python:3.12-slim"]),
        ("Dockerfile", "FROM --platform=linux/amd64 node:18 AS web\n", ["node:18"]),
        ("Dockerfile", "COPY --from=ghcr.io/x/uv:0.9.1 /uv /bin/\n", ["ghcr.io/x/uv:0.9.1"]),
        ("compose.yaml", "  a:\n    image: ${IMAGE:-redis:7}\n", ["redis:7"]),
        (WORKFLOW, "    container: node:18\n", ["node:18"]),
        (WORKFLOW, "  - uses: docker://alpine:3.20\n", ["alpine:3.20"]),
        (WORKFLOW, "  env:\n    PG: 16\n    image: postgres:${{ env.PG }}\n", ["postgres:16"]),
        ("notes.yml", "    image: redis:7\n", []),
    ],
)
def test_the_images_a_file_pulls_are_read_with_their_variables(path, text, expected):
    assert pf.images(path, text) == expected


def test_an_image_the_project_builds_is_its_own():
    text = (
        "services:\n  mine:\n    build: .\n    image: app:1\n"
        "  other:\n    image: tool:2\n    build:\n      context: x\n"
        "  db:\n    image: postgres:18\n"
    )
    assert pf.images("compose.yaml", text) == ["postgres:18"]


def test_a_variable_nothing_gives_is_unread_and_never_skipped():
    files = {
        "Dockerfile": "FROM python:${V}\n",
        "a/compose.yaml": "  a:\n    image: game@sha256:ab12\n  b:\n    image: db:1@sha256:cd\n",
        WORKFLOW: "    container: ${{ needs.build.outputs.image }}\n",
    }
    assert pf.filled("Dockerfile", files["Dockerfile"]) == files["Dockerfile"]
    assert pf.unfilled(files) == [
        "the image python:${V} in Dockerfile",
        "the image game@sha256:ab12 in a/compose.yaml",
    ]
