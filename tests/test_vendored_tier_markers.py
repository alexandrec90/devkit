"""No vendored file spells a tier marker, applied or in a string.

`scripts/e2e.py` runs a consumer's `tests/` only, so a `local` or `ci_e2e` test in the
vendored `scripts/hooks/tests/` would run nowhere -- and consumers check that by text.
productivity-tracker's `test_the_tier_holds_the_stack_test_and_nothing_outside_the_suite`
greps every `scripts/hooks/tests/test_*.py` for the marker's name, so v0.11.120's
`test_dashboard_tests.py`, which held it inside a string, turned the adoption PR (#43)
red. A grep is the weakest check a consumer may have written, so this holds every
vendored file to it.
"""

import re

from support import REPO_ROOT, load_script

TIER_MARKER = re.compile(r"\bmark\.(local|ci_e2e)\b")


def tier_marker_files(paths: list[str]) -> list[str]:
    """The vendored `paths` whose text names a tier marker."""
    found = []
    for rel in paths:
        path = REPO_ROOT / rel
        if path.suffix == ".py" and path.is_file():
            if TIER_MARKER.search(path.read_text(encoding="utf-8")):
                found.append(rel)
    return found


def test_no_vendored_python_file_names_a_tier_marker():
    manifest = load_script("scripts/sync-devkit.py").MANIFEST
    assert [rel for rel in manifest if rel.endswith(".py")], "the MANIFEST lists no Python"
    assert tier_marker_files(list(manifest)) == []


def test_the_pattern_finds_the_spelling_that_broke_the_adoption():
    assert TIER_MARKER.search('"import pytest\\n@pytest.mark.local\\ndef test_x(): pass\\n"')
    assert TIER_MARKER.search("pytestmark = pytest.mark.ci_e2e")
    assert not TIER_MARKER.search("@pytest.mark.localish")
    assert not TIER_MARKER.search("@pytest.mark.slow")
