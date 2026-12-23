"""Everything devkit and its projects write all day stays inside Defender's exclusions.

`elevated_worker.DEFENDER_FOLDERS` is a list of constants, relative to a profile, because
the elevated worker trusts nothing an unelevated process says. So nothing makes it follow
a new folder: these tests fail instead, when a folder devkit's own code writes to, or the
projects root a new project lands in, falls outside it (2026-12-22, when uv's interpreters
under `AppData\\Roaming\\uv` were missed and Defender held 15% of a PC's CPU).
"""

from __future__ import annotations

from pathlib import Path, PurePath

import pytest
from support import load_script

worker = load_script("scripts/elevated_worker.py")
reclaim = load_script("scripts/reclaim.py")
git_policy_installer = load_script("scripts/install-git-policy.py")
workspace_status = load_script("scripts/workspace-status.py")
secrets_sync = load_script("scripts/secrets_sync.py")
new_project = load_script("scripts/new-project.py")
project_registry = load_script("scripts/project_registry.py")


def covered(relative: PurePath) -> bool:
    """Whether a path relative to a profile is inside a listed folder, case ignored."""
    parts = tuple(part.casefold() for part in relative.parts)
    return any(
        parts[: len(folder)] == tuple(part.casefold() for part in folder)
        for folder in worker.DEFENDER_FOLDERS
    )


def under_home(path: Path, home: Path) -> PurePath:
    return path.relative_to(home)


def test_covered_reads_a_prefix_and_ignores_case():
    assert covered(PurePath("vs-code", "anything", "deep"))
    assert covered(PurePath("APPDATA", "local", "UV", "cache"))
    assert not covered(PurePath("AppData", "Local", "Temp"))
    assert not covered(PurePath("vs"))


@pytest.mark.parametrize(
    "where",
    [
        under_home(reclaim.uv_cache(Path.home()), Path.home()),
        under_home(git_policy_installer.DEFAULT_TARGET, Path.home()),
        under_home(workspace_status.POLICY_TARGET, Path.home()),
        secrets_sync.STORE,
    ],
    ids=["uv-cache", "git-policy", "workspace-policy", "secrets"],
)
def test_every_folder_devkit_writes_in_a_profile_is_excluded(where):
    assert covered(where), f"{where} is outside elevated_worker.DEFENDER_FOLDERS"


def test_a_new_project_lands_in_the_projects_root():
    """So covering the projects root covers every project, new ones included."""
    assert new_project.projects_root() == project_registry.projects_root(new_project.DEVKIT_ROOT)


@pytest.mark.local
def test_this_workstations_projects_root_is_excluded():
    """The local tier: on a runner the checkout is in no profile."""
    root = new_project.projects_root().resolve()
    home = Path.home().resolve()
    if not root.is_relative_to(home):
        pytest.fail(f"the projects root {root} is not under {home}, so no profile folder covers it")
    assert covered(root.relative_to(home)), (
        f"the projects root {root} is outside elevated_worker.DEFENDER_FOLDERS"
    )
