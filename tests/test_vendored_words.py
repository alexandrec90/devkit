"""No vendored file holds a word a consumer's own guard refuses.

The MANIFEST ships byte-identical into every project, and a project cannot reword its
copy: the drift gate rejects the edit. tvshell refuses any file naming a game, publisher
or store (its `tests/test_no_game_names.py`), and a comment in v0.11.156 citing a project
whose name holds such a word turned the adoption PR red (74bdfd2b, 8a44903b). Nothing in
devkit's CI could see it, so the release went out.

Most project names are fine in a vendored comment, as provenance; only these words are not.
"""

import hashlib
import re
from pathlib import Path

from support import load_script

REPO_ROOT = Path(__file__).resolve().parents[1]

# tvshell's `FORBIDDEN`, copied: sha256(word)[:16], lower-cased. A word added there and not
# here is caught by that project's gate, as all of them were before this test.
REFUSED = {
    "3d67304cf9b151d4",  # pragma: allowlist secret
    "8c649a8f85f3d89d",  # pragma: allowlist secret
    "793da17aec26d53f",  # pragma: allowlist secret
    "0e5e4b62e81cd569",  # pragma: allowlist secret
    "bc070508bac240c5",  # pragma: allowlist secret
}


def refused_words(text: str) -> list[str]:
    """The words of `text` the guard refuses, split the way it splits them."""
    found = set()
    for token in re.findall(r"[a-z0-9][a-z0-9.]*", text.lower()):
        found.update([token.strip("."), *token.split(".")])
    return sorted(
        word for word in found if hashlib.sha256(word.encode()).hexdigest()[:16] in REFUSED
    )


def test_the_check_reads_a_refused_word_inside_a_project_name():
    assert refused_words("wrapped as d2r-tools copied it") == ["d2r"]
    assert refused_words("wrapped as roguelike copied it") == []


def test_no_vendored_file_holds_a_word_a_consumer_refuses():
    manifest = load_script("scripts/sync-devkit.py").MANIFEST
    texts = {
        rel: (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace") for rel in manifest
    }
    assert texts, "the MANIFEST is empty -- the test is vacuous"
    assert {rel: words for rel, text in texts.items() if (words := refused_words(text))} == {}
