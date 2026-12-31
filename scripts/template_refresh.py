#!/usr/bin/env python3
"""Bring a consumer's untouched copy of a devkit template up to the current template.

`templates/` is a one-shot copy (`scripts/CLAUDE.md`): `sync-devkit.py --pull` never
looks at a template again, so a fix made to one after a project was generated stays in
devkit. #391 made `run-tests.py.tmpl` run the tests for what changed by default, a
sweep retired six full-suite groups on the strength of it, and none of the six
consumers had it (114da279): three of them held the template byte for byte as it stood
at `e9eb759`, which runs the whole suite bare.

A copy that is byte-identical to some earlier version of its template is one the
project never made its own, so devkit's current version is what the project would
have been generated with today. Only such a copy is replaced; a project that edited
its runner (carameli's, which runs in a container, or ibkr_trader's, which delegates to
its own artifact runner) is left alone and named, because what it chose instead is its
own. `upgrade-project.py` runs `refresh` in every adoption box, after the pull and
before the commit, so the refresh reaches the project through its own gate.

A rendered copy differs per project and nothing records the values it was rendered with,
so a template with a `{{ }}` is listed only when every substitution sits on a line
`RENDERED_LINES` names: that line is left out of the comparison, and the refreshed copy
keeps the project's own. `lint-all.py.tmpl` gained that when its secrets pass reached five
projects no other way (05000136); those whose copy differs anywhere else keep their own.
`tests/test_template_refresh.py` holds `REFRESHED` to that.

**A template devkit stopped shipping is deleted the same way** (`RETIRED`): the copy goes
only when it is byte for byte some committed version of that template, and a project's
own edit keeps it, named. VS Code's retirement left every consumer holding a
`.vscode/tasks.json` of comments and empty lists, and a `notify-wrap.py` toasting tasks
nothing clicks. A retired module the project's own scripts still import stays
(`IMPORTED_AS`), and so does a retired file any of the project's own `.py` files names by
path (`namers`): its tests, which deleting it would turn red on the adoption PR.

**A refresh that rewrote a file re-reconciles the untested-symbol ratchet.** The pull's
own reconcile ran before the refresh, so the functions the newer template added --
devkit's code, tested in devkit -- read to the project's vendored gate as debt the
project wrote: roguelike's v0.11.34 adoption went red naming `run-tests.py`'s
`changed_paths`, `default_branch`, `tests_for` and `with_basetemp`. The reconcile is
`sync-devkit.reconcile_untested_baseline`, with the refreshed paths counted among the
files devkit wrote, so they are not held back as the project's own uncommitted edits.

**A manifest that never chose a delivery flow is given the template's** (`adopt_flow`).
`direct` is every project's flow by the owner's decision, and `.devkit.toml` is rendered,
so a project generated before the template wrote `flow` read as `gated` forever:
productivity-tracker, skinamp, photolab and homelab sat outside the direct flow on origin
and reddened devkit's `test_every_project_is_direct_on_its_default_branch`. Only an
absent key is written, as one line under the project's own `[delivery]`; any value the
project wrote, `gated` or a misspelling, is its choice and stays. A direct project's
`guarded` is given `"*"` the same way (`adopt_checks`).

**A lint allowance the `ruff.toml` template gained is added to the project's own**
(`ruff_allowances.adopt`, which says why), and so is a rule code it switched off or made
report-only (`adopt_codes` there). So is the ignoring of every copy of `.env`, to its
`.gitignore` (`env_ignores.adopt`).

`python scripts/template_refresh.py <project>` does the same by hand.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

import delivery
import devkit_manifest
import env_ignores
import ruff_allowances
import sweep

REPO_ROOT = Path(__file__).resolve().parents[1]

# Project path -> the template it was rendered from, relative to the devkit checkout.
REFRESHED: dict[str, str] = {
    "scripts/run-tests.py": "templates/core/scripts/run-tests.py.tmpl",
    "scripts/lint-all.py": "templates/core/scripts/lint-all.py.tmpl",
    "scripts/e2e.py": "templates/core/scripts/e2e.py",
}
# Project path -> the template devkit no longer ships, whose untouched copy is deleted.
# In order: `notify.py` is judged after the wrapper that imported it is gone.
RETIRED: dict[str, str] = {
    # VS Code is retired; the file held only a policy comment and empty lists.
    ".vscode/tasks.json": "templates/core/dot-vscode/tasks.json.tmpl",
    # The completion toast for a clicked VS Code task; nothing clicks one now.
    "scripts/notify-wrap.py": "templates/core/scripts/notify-wrap.py",
    # Imported by `notify-wrap.py` alone in a generated project.
    "scripts/notify.py": "templates/core/scripts/notify.py",
}
# A retired module the project's own scripts may still import, by target.
IMPORTED_AS: dict[str, str] = {"scripts/notify.py": "notify"}

REMOVED_LINE = "an untouched copy of a template devkit retired, deleted"
# The line of a project's copy that holds what it was rendered with, by target.
RENDERED_LINES: dict[str, re.Pattern[str]] = {
    "scripts/lint-all.py": re.compile(r"^MYPY_SCOPE = .*$", re.M),
}

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
# `(project, paths devkit wrote)` -> `(dropped, recorded)`, or None when not run.
Reconciler = Callable[[Path, tuple[str, ...]], "tuple[int, int] | None"]
# `project` -> `(dropped, lowered)` in its structure baseline, or None when not run.
Tightener = Callable[[Path], "tuple[int, int] | None"]

REFRESHED_LINE = "an untouched earlier template, refreshed to devkit's current one"

MANIFEST = ".devkit.toml"
# The flow the template writes, and the one a manifest that names none is given.
TEMPLATE_FLOW = "direct"
FLOW_LINE = f'flow = "{TEMPLATE_FLOW}"'
DELIVERY_HEADER = re.compile(r"^\[delivery\][ \t]*(#[^\r\n]*)?(\r?\n|$)", re.M)
ADOPTED_FLOW_LINE = f"[delivery] {FLOW_LINE} written: the manifest named no flow"


def _delivery(text: str) -> dict | None:
    """The `[delivery]` table of manifest `text`, `{}` when it has none, None when the
    text is not TOML or `delivery` is not a table."""
    try:
        table = tomllib.loads(text).get("delivery", {})
    except tomllib.TOMLDecodeError:
        return None
    return table if isinstance(table, dict) else None


def with_flow(text: str) -> str:
    """Manifest `text` with `FLOW_LINE` under its `[delivery]` header, or a `[delivery]`
    table appended carrying it where there is no header, in the file's own line ending."""
    newline = "\r\n" if "\r\n" in text else "\n"
    header = DELIVERY_HEADER.search(text)
    if header is None:
        tail = "" if not text or text.endswith("\n") else newline
        return f"{text}{tail}{newline}[delivery]{newline}{FLOW_LINE}{newline}"
    end = header.end()
    sep = "" if header.group(2) else newline
    return f"{text[:end]}{sep}{FLOW_LINE}{newline}{text[end:]}"


def adopt_flow(project: Path) -> str | None:
    """Write `FLOW_LINE` into `project`'s manifest when its `[delivery]` names no flow.

    None when there is nothing to say: no manifest, or a flow it already names. A
    manifest that does not parse, or one the edit would not leave reading `direct`
    (a `delivery` spelt with dotted keys, say), is left as it is and named.
    """
    path = project / MANIFEST
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    table = _delivery(text)
    if table is None:
        return f"{MANIFEST}: no `[delivery]` table readable -- flow left unset, set it by hand"
    if "flow" in table:
        return None
    edited = with_flow(text)
    if (_delivery(edited) or {}).get("flow") != TEMPLATE_FLOW:
        return f"{MANIFEST}: {FLOW_LINE} would not parse in place -- add it by hand"
    path.write_bytes(edited.encode("utf-8"))
    return f"{MANIFEST}: {ADOPTED_FLOW_LINE}"


GUARDED_LIST = re.compile(r"^(guarded[ \t]*=[ \t]*\[)([ \t]*\]?)", re.M)
ADOPTED_CHECKS_LINE = '[delivery] guarded covers "*": every PR now waits for CI before it merges'


def with_checks(text: str) -> str:
    """Manifest `text` with `delivery.EVERYTHING` first in `[delivery] guarded`, the paths
    it names kept: the list is opened in place, or written under the header."""
    header = DELIVERY_HEADER.search(text)
    if header is None:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    end = header.end()
    after = re.search(r"^\[", text[end:], re.M)
    stop = end + after.start() if after else len(text)
    entry = f'"{delivery.EVERYTHING}"'
    table, found = GUARDED_LIST.subn(
        lambda m: f"{m[1]}{entry}{']' if m[2].endswith(']') else ', '}", text[end:stop], count=1
    )
    if not found:
        sep = "" if header.group(2) else newline
        table = f"{sep}guarded = [{entry}]{newline}{text[end:stop]}"
    return text[:end] + table + text[stop:]


def adopt_checks(project: Path) -> str | None:
    """Make every PR of a direct project wait for CI: the owner's decision of 2026-12-30
    for all of them, brought with the release whose `land.py` formats first. A project
    that takes the entry out gets it back at its next adoption, so undo it here.

    None when it already does, or is not in the direct flow. An edit that would not leave
    the manifest saying it, with every path it named, is not written, and is said."""
    path = project / MANIFEST
    if not delivery.is_direct(project) or delivery.is_checked(project):
        return None
    text = path.read_bytes().decode("utf-8", errors="replace")
    before = (_delivery(text) or {}).get("guarded") or []
    edited = with_checks(text)
    if (_delivery(edited) or {}).get("guarded") != [delivery.EVERYTHING, *before]:
        return f'{MANIFEST}: `guarded` could not be given "*" in place -- add it by hand'
    path.write_bytes(edited.encode("utf-8"))
    return f"{MANIFEST}: {ADOPTED_CHECKS_LINE}"


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def without_rendered(target: str, text: str) -> str:
    """`text` less the line `target` was rendered on: what two copies are compared by."""
    line = RENDERED_LINES.get(target)
    return line.sub("", text) if line else text


def rendered_as(target: str, template: str, held: str) -> str:
    """`template` carrying the line `held` was rendered with, where `target` has one."""
    line = RENDERED_LINES.get(target)
    found = line.search(held) if line else None
    return line.sub(lambda _: found.group(), template) if line and found else template


def past_versions(devkit: Path, template: str, runner: Runner = sweep.run_windowless) -> set[str]:
    """Every committed text of `template` in `devkit`'s history, with LF line endings.

    Empty where git cannot answer: no repository, or a template with no history.
    """

    def git(*args: str) -> str:
        try:
            done = runner(
                ["git", *args],
                cwd=devkit,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError:
            return ""
        return done.stdout if done.returncode == 0 else ""

    shas = git("log", "--format=%H", "--", template).split()
    return {_lf(text) for text in (git("show", f"{sha}:{template}") for sha in shas) if text}


def refresh_one(
    project: Path, target: str, devkit: Path, runner: Runner = sweep.run_windowless
) -> str:
    """Replace `project`'s `target` with its current template when it is an untouched
    earlier one. Returns what was found, as one line."""
    path = project / target
    template = REFRESHED[target]
    try:
        held = path.read_bytes()
        current = _lf((devkit / template).read_text(encoding="utf-8"))
    except OSError:
        return f"{target}: not there, or no {template} to compare it with"
    text = _lf(held.decode("utf-8", errors="replace"))
    compared = without_rendered(target, text)
    if compared == without_rendered(target, current):
        return f"{target}: already devkit's current template"
    past = {
        without_rendered(target, version) for version in past_versions(devkit, template, runner)
    }
    body = rendered_as(target, current, text)
    # A copy with no rendered line to carry over would be written with its `{{ }}` bare.
    if compared not in past or "{{" in body:
        return f"{target}: the project's own, left as it is"
    body = body.replace("\n", "\r\n") if b"\r\n" in held else body
    path.write_bytes(body.encode("utf-8"))
    return f"{target}: {REFRESHED_LINE}"


def importers(project: Path, module: str) -> list[str]:
    """The project's `scripts/*.py` that import `module`, as paths relative to it."""
    found = re.compile(rf"^\s*(?:import {module}\b|from {module} import\b)", re.M)
    hits = []
    for script in sorted((project / "scripts").glob("*.py")):
        if script.stem == module:
            continue
        try:
            text = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if found.search(text):
            hits.append(script.relative_to(project).as_posix())
    return hits


# Directories a project's own code never lives in: installs, caches and VCS state.
NOT_THE_PROJECTS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}
)


def namers(project: Path, target: str) -> list[str]:
    """The project's `.py` files, at any depth, that name `target`'s file by its name.

    A hyphenated script is never imported: its tests load or spawn it by path. The v0.11.104
    adoptions deleted an untouched `notify-wrap.py` from five projects whose own
    `tests/test_notify_wrap.py` (`tests/test_project_scripts.py` in one) still ran it,
    and every one of those PRs went red on `FileNotFoundError`.

    devkit's vendored files (`MANIFEST`) are not the project's and are passed over: a
    vendored test naming `scripts/notify.py` would otherwise keep it in every consumer.
    So are the other `RETIRED` copies, devkit's old templates: they name each other, and
    host-scripts' v0.11.108 adoption kept all three, each held by another (`import` still
    holds `notify.py` while its wrapper stays, through `importers`).
    """
    name = Path(target).name
    found = re.compile(rf"(?<![\w.-]){re.escape(name)}\b")
    vendored = set(devkit_manifest.MANIFEST) | set(RETIRED)
    hits = []
    for path in sorted(project.rglob("*.py")):
        rel = path.relative_to(project)
        posix = rel.as_posix()
        if posix == target or posix in vendored:
            continue
        if NOT_THE_PROJECTS.intersection(rel.parts[:-1]):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if found.search(text):
            hits.append(posix)
    return hits


def retire_one(
    project: Path, target: str, devkit: Path, runner: Runner = sweep.run_windowless
) -> str | None:
    """Delete `project`'s `target` when it is an untouched copy of the retired template.
    Returns what was found, as one line, or None when the project holds no copy."""
    path = project / target
    if not path.is_file():
        return None
    template = RETIRED[target]
    module = IMPORTED_AS.get(target)
    still = importers(project, module) if module else []
    if still:
        return f"{target}: retired, but still imported by {', '.join(still)} -- left as it is"
    named = namers(project, target)
    if named:
        return f"{target}: retired, but still named by {', '.join(named)} -- left as it is"
    try:
        text = _lf(path.read_bytes().decode("utf-8", errors="replace"))
    except OSError:
        return f"{target}: unreadable, left as it is"
    if text not in past_versions(devkit, template, runner):
        return f"{target}: retired, but the project's own -- left as it is, delete it by hand"
    path.unlink()
    return f"{target}: {REMOVED_LINE}"


def reconcile_untested(project: Path, rewritten: tuple[str, ...]) -> tuple[int, int] | None:
    """devkit's `sync-devkit.reconcile_untested_baseline` on `project`, with `rewritten`
    counted among the paths devkit wrote alongside the MANIFEST."""
    loader_dir = Path(__file__).resolve().parent / "precommit"
    if str(loader_dir) not in sys.path:
        sys.path.insert(0, str(loader_dir))
    # Resolved by the insert above; `scripts/precommit/` is not an importable package.
    from _loader import load_by_path

    sync = load_by_path("_sync_devkit", loader_dir.parent / "sync-devkit.py")
    return sync.reconcile_untested_baseline(project, (*sync.MANIFEST, *rewritten))


def tighten_structure(project: Path) -> tuple[int, int] | None:
    """devkit's `sync-devkit.tighten_structure_baseline` on `project`, run again after a
    refresh: the pull tightened before this rewrote or deleted anything, so a retired
    `notify.py` left its `swallowed_errors` line behind and the vendored
    `test_the_baseline_holds_only_what_the_code_still_earns` reddened every adoption."""
    loader_dir = Path(__file__).resolve().parent / "precommit"
    if str(loader_dir) not in sys.path:
        sys.path.insert(0, str(loader_dir))
    # Resolved by the insert above; `scripts/precommit/` is not an importable package.
    from _loader import load_by_path

    sync = load_by_path("_sync_devkit", loader_dir.parent / "sync-devkit.py")
    return sync.tighten_structure_baseline(project)


def structure_line(counts: tuple[int, int] | None) -> str:
    """What the post-refresh tighten did, as one line."""
    if counts is None:
        return "structure ratchet: not tightened -- no baseline, or no checker to say"
    dropped, lowered = counts
    return (
        f"structure ratchet: dropped {dropped} line(s) and lowered {lowered} "
        "the refreshed templates no longer earn"
    )


def ratchet_line(counts: tuple[int, int] | None) -> str:
    """What the post-refresh reconcile did, as one line."""
    if counts is None:
        return "untested-symbol ratchet: not reconciled -- no baseline, or no scanner to say"
    dropped, recorded = counts
    return (
        f"untested-symbol ratchet: dropped {dropped} line(s) now covered, "
        f"recorded {recorded} gap(s) the refreshed template added"
    )


def refresh(
    project: Path,
    devkit: Path = REPO_ROOT,
    runner: Runner = sweep.run_windowless,
    reconcile: Reconciler = reconcile_untested,
    tighten: Tightener = tighten_structure,
) -> list[str]:
    """`refresh_one` for every entry of `REFRESHED` and `retire_one` for every entry of
    `RETIRED`, then both ratchets carried when any file was rewritten or deleted: the
    structure baseline tightened, and the untested-symbol baseline reconciled, last.
    The template's lint allowances (`ruff_allowances.adopt`), its ignoring of `.env` copies
    (`env_ignores.adopt`) and the manifest's flow (`adopt_flow`) are adopted after them;
    none moves a ratchet."""
    lines = [refresh_one(project, target, devkit, runner) for target in REFRESHED]
    done = zip(REFRESHED, lines, strict=True)
    rewritten = tuple(target for target, line in done if line.endswith(REFRESHED_LINE))
    for target in RETIRED:
        line = retire_one(project, target, devkit, runner)
        if line is None:
            continue
        lines.append(line)
        if line.endswith(REMOVED_LINE):
            rewritten += (target,)
    if rewritten:
        lines.append(structure_line(tighten(project)))
        lines.append(ratchet_line(reconcile(project, rewritten)))
    adopted = (
        ruff_allowances.adopt(project, devkit),
        ruff_allowances.adopt_codes(project, devkit),
        env_ignores.adopt(project),
        adopt_flow(project),
        adopt_checks(project),
    )
    lines.extend(line for line in adopted if line is not None)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("project", type=Path, help="the consumer checkout to refresh")
    parser.add_argument("--devkit", type=Path, default=REPO_ROOT, help="devkit checkout")
    args = parser.parse_args(argv)
    for line in refresh(args.project, args.devkit):
        print(f"template-refresh: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
