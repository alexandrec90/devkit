"""`utf8_console.pin`, and that every script relaying somebody else's text calls it."""

import ast
import io
import os
import subprocess
import sys

import pytest
from support import REPO_ROOT, load_script

utf8_console = load_script("scripts/utf8_console.py")

ARROW = "a \u2192 b"

# What prints a ledger row, a transcript or a CI log, none of whose text is this repo's to
# keep inside a code page. A script that is one of these, or imports one, relays it.
RELAYED = {"harness_triage", "session_transcripts", "gate_evidence"}

# A relaying script that is safe another way, with the reason.
SAFE_ELSEWHERE = {"fix-pass": "`in_utf8_mode` reruns the whole pass under `-X utf8`"}


def _in_a_code_page(argv, **extra):
    """Run a script as Windows does over ssh: a piped stdout encoded in cp1252."""
    env = {**os.environ, **extra, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"}
    return subprocess.run(
        [sys.executable, *argv], cwd=REPO_ROOT, env=env, capture_output=True, check=False
    )


def test_a_piped_transcript_prints_an_arrow(tmp_path):
    transcript = tmp_path / "t.jsonl"
    row = '{"type": "user", "message": {"role": "user", "content": "a \\u2192 b"}}\n'
    transcript.write_text(row, encoding="utf-8")
    done = _in_a_code_page(["scripts/session_transcripts.py", str(transcript)])
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert ARROW in done.stdout.decode("utf-8")


def test_a_pinned_stream_writes_utf8_and_never_raises(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))
    utf8_console.pin()
    print(ARROW, "\udc9d", end="")  # a lone surrogate, which UTF-8 itself refuses
    sys.stdout.flush()
    assert raw.getvalue().decode("utf-8") == f"{ARROW} ?"
    assert sys.stderr.encoding == "utf-8"


@pytest.mark.parametrize("stream", [None, io.StringIO()])
def test_a_stream_that_cannot_be_pinned_is_left_alone(monkeypatch, stream):
    """`pythonw.exe` leaves both streams None, and a capture need not be a text wrapper."""
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    utf8_console.pin()
    assert sys.stdout is stream


def _imports(tree: ast.AST) -> set[str]:
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    return names | {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}


def _entry(tree: ast.Module) -> ast.If | None:
    """The `if __name__ == "__main__":` block, or None for a module nobody runs."""
    for node in tree.body:
        if isinstance(node, ast.If) and "__name__" in ast.unparse(node.test):
            return node
    return None


def relaying_scripts() -> dict[str, ast.If]:
    found = {}
    for path in sorted((REPO_ROOT / "scripts").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        entry = _entry(tree)
        if entry is not None and (path.stem in RELAYED or _imports(tree) & RELAYED):
            found[path.stem] = entry
    return found


def test_every_script_that_relays_foreign_text_pins_its_streams_first():
    """`harness_triage.py --all` piped over ssh died on an arrow in a ledger row
    (7c42623f), with the backlog it was printing nowhere in the output."""
    scripts = relaying_scripts()
    assert scripts.keys() >= RELAYED | SAFE_ELSEWHERE.keys()
    unpinned = [
        name
        for name, entry in scripts.items()
        if name not in SAFE_ELSEWHERE and ast.unparse(entry.body[0]) != "utf8_console.pin()"
    ]
    assert not unpinned, (
        f"{unpinned} print text devkit did not write and die on a cp1252 pipe. Make "
        f"`utf8_console.pin()` the first line under `if __name__ == '__main__':`."
    )
