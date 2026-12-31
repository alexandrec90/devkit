#!/usr/bin/env python3
"""Install devkit's machine-wide skills, `user-skills/`, into `~/.claude/skills` on every PC.

A skill in a project's `.claude/skills/` reaches sessions in that project. One a person
types anywhere, `/new-project` say, has to be in the user tier, and nothing carries that
tier between machines: `/new-project` was written on one PC of four, and was missing the
first time it was wanted on another (2026-12-29). `installers.py` runs every installer on
every PC each day, so this makes devkit's copy the one they all have.

**devkit's copy wins.** A file here that differs from the checkout's is rewritten, since
keeping an edit made on one PC is how the copies came apart. Skills devkit does not ship,
the operator's own and the ones claude.ai syncs, are never looked at.

`user-skills/` is outside `.claude/skills/` on purpose: Claude Code would load a skill
from there a second time in devkit's own sessions, and the vendored contract and the
Codex mirror read that directory as the project's.

**Exit codes**, matching every other installer: 0 current, 1 needs installing, 2 left
alone -- no `~/.claude` here, so no Claude Code to configure.

No `TASK_NAME`/`GROUP`: this registers no scheduled job, like `install-agent-env.py`.
Stdlib only, every decision an importable function, tested in
`tests/test_install_user_skills.py`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "user-skills"
USER_SKILLS = Path.home() / ".claude" / "skills"


def _text(path: Path) -> str | None:
    """A file's text whatever its line endings, or None when it is absent or unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def shipped(source: Path) -> dict[Path, str]:
    """Every file devkit ships, by its path under the skills folder. A folder with no
    `SKILL.md` is no skill, and nothing in it is shipped."""
    return {
        path.relative_to(source): path.read_text(encoding="utf-8")
        for skill in sorted(source.glob("*/SKILL.md"))
        for path in sorted(skill.parent.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def owed(files: dict[Path, str], target: Path) -> list[Path]:
    """The shipped files that are missing from `target`, or differ there."""
    return [name for name, text in files.items() if _text(target / name) != text]


def ours(files: dict[Path, str], target: Path) -> list[Path]:
    """The shipped files `target` still holds unchanged: all that `--uninstall` removes."""
    return [name for name, text in files.items() if _text(target / name) == text]


def install(files: dict[Path, str], names: list[Path], target: Path) -> None:
    for name in names:
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[name], encoding="utf-8", newline="\n")


def remove(names: list[Path], target: Path) -> None:
    """Delete `names`, and each folder that leaves empty, never `target` itself."""
    for name in names:
        (target / name).unlink(missing_ok=True)
        for folder in list(name.parents)[:-1]:
            if any((target / folder).iterdir()):
                break
            (target / folder).rmdir()


def _listed(names: list[Path]) -> str:
    return ", ".join(name.as_posix() for name in names)


def run_check(files: dict[Path, str], target: Path) -> int:
    """`--check`: 0 current, 1 something owed, 2 no Claude Code here."""
    if not target.parent.is_dir():
        print(f"install-user-skills: no {target.parent} -- no Claude Code to configure here")
        return 2
    stale = owed(files, target)
    if not stale:
        print(f"install-user-skills: up to date ({len(files)} file(s) in {target})")
        return 0
    print(
        f"install-user-skills: missing or out of date in {target}: {_listed(stale)}\n"
        "Re-run: python scripts/install-user-skills.py --yes",
        file=sys.stderr,
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    """The CLI, shaped like every installer's: `--yes` outside the verbs' exclusive group,
    so `--uninstall --yes` can be spelled."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target",
        type=Path,
        default=USER_SKILLS,
        help=f"the user skills folder (default: {USER_SKILLS})",
    )
    mode = parser.add_mutually_exclusive_group()
    parser.add_argument(
        "--yes",
        action="store_true",
        help="apply: write what is owed, or confirm an --uninstall (default: print the plan)",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether every shipped skill is installed; exit 1 when one is not",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the files still holding devkit's text (dry run unless --yes)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target: Path = args.target
    files = shipped(SOURCE)
    if args.check or not target.parent.is_dir():
        return run_check(files, target)
    names = ours(files, target) if args.uninstall else owed(files, target)
    verb = "remove" if args.uninstall else "write"
    if not names:
        print(f"install-user-skills: nothing to {verb} in {target}")
        return 0
    print(f"Would {verb} in {target}: {_listed(names)}")
    if not args.yes:
        print("\nDry run -- nothing changed. Re-run with --yes.")
        return 0
    try:
        if args.uninstall:
            remove(names, target)
        else:
            install(files, names, target)
    except OSError as error:
        print(f"\ninstall-user-skills: REFUSED -- {error}", file=sys.stderr)
        return 2
    print(f"\ninstall-user-skills: {len(names)} file(s) done in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
