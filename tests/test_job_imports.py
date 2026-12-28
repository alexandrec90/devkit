"""A long scheduled job loads its own modules as it starts, never part-way through.

The static checkout is fast-forwarded under running jobs. 7e6d7173: `e2e-pass.py` had
`fix_plan` in memory when a merge landed, then `robo_qa.open_session` imported `fix_send`
for the first time: the new `fix_prompts` asked the old `fix_plan` for a name only the new
one has, and the job died with `ImportError: cannot import name 'HOLD_ENTRY'`.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FOLDERS = (SCRIPTS, SCRIPTS / "hooks", SCRIPTS / "precommit")

# The scheduled jobs that run for minutes and share the fix pass's modules.
LONG_JOBS = ("e2e-pass", "fix-pass", "after-merge-pass", "tier-pass", "release-pipeline")

# `(module, what it imports late)` -> why no long job reaches that line.
EXEMPT = {
    ("ship", "untested_symbols"): "only `ship.py --fix`, a process of its own",
    ("harness_triage", "fix_reports"): "only `harness_triage.main`, a process of its own",
}


@functools.cache
def module_file(name: str) -> Path | None:
    """The devkit script an import of `name` loads, or None for anything else."""
    return next((f for d in FOLDERS if (f := d / f"{name}.py").is_file()), None)


def loaded_by(node: ast.AST) -> set[str]:
    """The devkit modules one node loads: an import, or a `load_by_path` naming a file."""
    names: list[str] = []
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif isinstance(node, ast.ImportFrom) and node.module:
        names = [node.module]
    elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "load_by_path":
        parts = [part for arg in node.args for part in ast.walk(arg)]
        names = [
            part.value.removesuffix(".py")
            for part in parts
            if isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and part.value.endswith(".py")
        ]
    return {name for name in names if module_file(name)}


def imports_of(source: str) -> tuple[set[str], set[str]]:
    """`(loaded with the module, imported by name inside a function)`. A late
    `load_by_path` is not judged: `release-pipeline.upgrade_module`, the one that loads
    many of the job's own modules, has its own test."""
    early: set[str] = set()
    late: set[str] = set()

    def walk(node: ast.AST, inside: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if not inside:
                early.update(loaded_by(child))
            elif isinstance(child, ast.Import | ast.ImportFrom):
                late.update(loaded_by(child))
            function = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
            walk(child, inside or function)

    walk(ast.parse(source), False)
    return early, late


@functools.cache
def imports_in(name: str) -> tuple[set[str], set[str]]:
    path = module_file(name)
    assert path is not None, f"no script {name}.py"
    return imports_of(path.read_text(encoding="utf-8"))


def loaded_at_start(name: str) -> set[str]:
    """`name` and every devkit module importing it loads."""
    seen: set[str] = set()
    todo = [name]
    while todo:
        if (one := todo.pop()) not in seen:
            seen.add(one)
            todo.extend(imports_in(one)[0])
    return seen


def mixed_imports(job: str) -> set[tuple[str, str]]:
    """Each late import in `job` that would load a new module over an old one: its target
    is not loaded at the start, and loads something that is."""
    start = loaded_at_start(job)
    return {
        (module, target)
        for module in start
        for target in imports_in(module)[1] - start
        if loaded_at_start(target) & start
    }


@pytest.mark.parametrize("job", LONG_JOBS)
def test_a_long_job_imports_nothing_part_way_that_its_loaded_modules_must_match(job):
    found = mixed_imports(job) - set(EXEMPT)
    assert not found, (
        f"{job}.py runs while its checkout is fast-forwarded; import these at the top of "
        f"the module: {sorted(found)}"
    )


def test_every_exemption_still_matches_an_import():
    assert set(EXEMPT) <= set().union(*(mixed_imports(job) for job in LONG_JOBS))


def test_an_import_in_a_function_is_late_and_one_in_a_module_level_try_is_not():
    source = (
        "import os\nimport sweep\n"
        "try:\n    import release\nexcept ImportError:\n    release = None\n"
        'fix_prs = load_by_path("fix_prs", ROOT / "fix-prs.py")\n'
        "def f():\n    import json\n    import fix_send\n    from fix_plan import LOCAL\n"
    )
    assert imports_of(source) == ({"sweep", "release", "fix-prs"}, {"fix_send", "fix_plan"})
