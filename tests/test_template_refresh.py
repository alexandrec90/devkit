"""An untouched copy of a devkit template is brought up to the current one; an edited
copy is left alone (114da279)."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest
from support import REPO_ROOT, load_script

refresh = load_script("scripts/template_refresh.py")

TARGET = "scripts/run-tests.py"
TEMPLATE = refresh.REFRESHED[TARGET]
OLD = "print('the whole suite')\n"
NEW = "print('the tests for what changed')\n"


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def devkit(tmp_path: Path) -> Path:
    """A devkit whose template was `OLD` and is now `NEW`."""
    root = tmp_path / "devkit"
    (root / TEMPLATE).parent.mkdir(parents=True)
    git(root, "init", "-q")
    for text in (OLD, NEW):
        (root / TEMPLATE).write_text(text, encoding="utf-8", newline="\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", text.strip())
    return root


def project(tmp_path: Path, data: bytes | None) -> Path:
    root = tmp_path / "project"
    (root / "scripts").mkdir(parents=True)
    if data is not None:
        (root / TARGET).write_bytes(data)
    return root


def no_reconcile(project: Path, rewritten: tuple[str, ...]) -> None:
    raise AssertionError(f"reconciled {project} though nothing was rewritten: {rewritten}")


def test_an_untouched_earlier_template_is_refreshed(tmp_path):
    """roguelike, social-scraper and sports_betting held `run-tests.py.tmpl` as it stood
    at e9eb759, which runs the whole suite bare, weeks after #391 changed the default."""
    source, root = devkit(tmp_path), project(tmp_path, OLD.encode())
    seen: list[tuple[Path, tuple[str, ...]]] = []

    def reconcile(project: Path, rewritten: tuple[str, ...]) -> tuple[int, int]:
        seen.append((project, rewritten))
        return 0, 2

    line, *_, ratchet = refresh.refresh(root, source, reconcile=reconcile)
    assert "refreshed" in line
    assert (root / TARGET).read_text(encoding="utf-8") == NEW
    assert seen == [(root, (TARGET,))]
    assert ratchet == refresh.ratchet_line((0, 2))
    assert "recorded 2 gap(s)" in ratchet


def test_the_ratchet_line_says_when_nothing_was_reconciled(tmp_path):
    assert "not reconciled" in refresh.ratchet_line(None)
    assert "dropped 1 line(s)" in refresh.ratchet_line((1, 0))
    # A project with no baseline has adopted no ratchet, so there is nothing to carry.
    assert refresh.reconcile_untested(project(tmp_path, OLD.encode()), (TARGET,)) is None


def committed_project(tmp_path: Path, runner: str, baseline: str) -> Path:
    """A consumer with the vendored scanner, its baseline and `runner` committed."""
    root = project(tmp_path, runner.encode())
    hooks = root / "scripts" / "hooks"
    hooks.mkdir()
    for name in ("untested_symbols.py", "harness_config.py", "code_text.py"):
        (hooks / name).write_bytes((REPO_ROOT / "scripts" / "hooks" / name).read_bytes())
    (root / ".devkit-untested.txt").write_text(baseline, encoding="utf-8", newline="\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "generated")
    return root


def test_a_refresh_records_the_gaps_the_newer_template_added(tmp_path):
    """roguelike #48: the pull reconciled the baseline, then the refresh brought in
    `run-tests.py`'s `changed_paths`, `default_branch`, `tests_for` and `with_basetemp`,
    and the vendored gate read devkit's four functions as debt the project wrote."""
    old, new = "def alpha():\n    pass\n", "def alpha():\n    pass\n\n\ndef beta():\n    pass\n"
    source = tmp_path / "devkit"
    (source / TEMPLATE).parent.mkdir(parents=True)
    git(source, "init", "-q")
    for text in (old, new):
        (source / TEMPLATE).write_text(text, encoding="utf-8", newline="\n")
        git(source, "add", "-A")
        git(source, "commit", "-q", "-m", "template")
    us = load_script("scripts/hooks/untested_symbols.py")
    root = committed_project(tmp_path, old, "")
    # Seeded as a generated project's is: every gap the tree holds, the runner's included.
    seeded = us.render_baseline(us.gaps(root, us.harness_config.load(root)))
    (root / ".devkit-untested.txt").write_text(seeded, encoding="utf-8", newline="\n")
    git(root, "commit", "-q", "-am", "seed")

    lines = refresh.refresh(root, source)

    assert (root / TARGET).read_text(encoding="utf-8") == new
    assert lines[-1] == refresh.ratchet_line((0, 1))
    recorded = (root / ".devkit-untested.txt").read_text(encoding="utf-8")
    assert f"{TARGET}::beta" in recorded.splitlines()
    assert us.verdict(root, us.harness_config.load(root)) == ([], [])


def test_a_copy_checked_out_with_crlf_is_still_the_template_and_keeps_its_endings(tmp_path):
    source = devkit(tmp_path)
    root = project(tmp_path, OLD.replace("\n", "\r\n").encode())
    assert "refreshed" in refresh.refresh_one(root, TARGET, source)
    assert (root / TARGET).read_bytes() == NEW.replace("\n", "\r\n").encode()


def test_the_projects_own_runner_is_left_alone(tmp_path):
    """carameli's runs in a container and ibkr_trader's delegates to its own artifact
    runner: what they chose instead of the template is theirs."""
    source, root = devkit(tmp_path), project(tmp_path, b"print('in the container')\n")
    line, *_ = refresh.refresh(root, source)
    assert "the project's own" in line
    assert (root / TARGET).read_bytes() == b"print('in the container')\n"


def test_a_current_copy_and_a_missing_one_are_said_and_not_written(tmp_path):
    source = devkit(tmp_path)
    current = project(tmp_path, NEW.encode())
    assert "already" in refresh.refresh(current, source)[0]
    (current / TARGET).unlink()
    assert "not there" in refresh.refresh(current, source)[0]
    assert not (current / TARGET).exists()


def test_a_devkit_git_cannot_read_refreshes_nothing(tmp_path):
    """No history is no evidence the copy is untouched, so nothing is replaced."""
    source = tmp_path / "devkit"
    (source / TEMPLATE).parent.mkdir(parents=True)
    (source / TEMPLATE).write_text(NEW, encoding="utf-8")
    root = project(tmp_path, OLD.encode())
    assert refresh.past_versions(source, TEMPLATE) == set()
    assert "the project's own" in refresh.refresh(root, source)[0]


def test_only_templates_whose_every_substitution_is_a_named_line_are_refreshed():
    """A rendered copy differs per project and nothing records what it was rendered with,
    so a `{{ }}` can match a past version only on a line `RENDERED_LINES` takes from the
    project's own copy. A substitution anywhere else would never match, silently."""
    for target, template in refresh.REFRESHED.items():
        text = (REPO_ROOT / template).read_text(encoding="utf-8")
        assert "{{" not in refresh.without_rendered(target, text), template
        assert not target.startswith("templates/")


def test_an_untouched_end_to_end_runner_is_refreshed(tmp_path):
    """dc257698: `--capture=sys` in the `e2e.py` template would have reached no project
    already generated; offline-ai and pathswitch hold the template untouched."""
    target = "scripts/e2e.py"
    source = tmp_path / "devkit"
    template = source / refresh.REFRESHED[target]
    template.parent.mkdir(parents=True)
    git(source, "init", "-q")
    for text in (OLD, NEW):
        template.write_text(text, encoding="utf-8", newline="\n")
        git(source, "add", "-A")
        git(source, "commit", "-q", "-m", text.strip())
    root = project(tmp_path, None)
    (root / target).write_bytes(OLD.encode())
    assert refresh.refresh_one(root, target, source).endswith(refresh.REFRESHED_LINE)
    assert (root / target).read_text(encoding="utf-8") == NEW


LINT_TARGET = "scripts/lint-all.py"
LINT_TEMPLATE = refresh.REFRESHED[LINT_TARGET]
LINT_OLD = 'MYPY_SCOPE = ["{{ app_dir }}", "{{ tests_dir }}"]\nprint("no secrets pass")\n'
LINT_NEW = 'MYPY_SCOPE = ["{{ app_dir }}", "{{ tests_dir }}"]\nprint("scans for secrets")\n'


def lint_devkit(tmp_path: Path, *versions: str) -> Path:
    """A devkit whose lint template went through `versions`, the last one current."""
    root = tmp_path / "devkit"
    (root / LINT_TEMPLATE).parent.mkdir(parents=True)
    git(root, "init", "-q")
    for text in versions:
        (root / LINT_TEMPLATE).write_text(text, encoding="utf-8", newline="\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "template")
    return root


def rendered(text: str) -> str:
    return text.replace("{{ app_dir }}", "homelab/").replace("{{ tests_dir }}", "tests/")


def test_a_rendered_copy_is_refreshed_and_keeps_the_values_it_was_rendered_with(tmp_path):
    """05000136: homelab, photolab and three others hold `lint-all.py` as the template stood
    at 62b4aa95, whose only difference from it is `MYPY_SCOPE`. Their commit's secrets
    hook refused what their lint had just passed, and a template fix alone reaches none."""
    source = lint_devkit(tmp_path, LINT_OLD, LINT_NEW)
    root = project(tmp_path, rendered(LINT_OLD).encode())
    (root / LINT_TARGET).write_bytes(rendered(LINT_OLD).encode())
    assert refresh.refresh_one(root, LINT_TARGET, source).endswith(refresh.REFRESHED_LINE)
    assert (root / LINT_TARGET).read_text(encoding="utf-8") == rendered(LINT_NEW)
    assert "already" in refresh.refresh_one(root, LINT_TARGET, source)


def test_rendered_as_carries_the_projects_line_and_nothing_else():
    held = 'MYPY_SCOPE = ["homelab/"]\n'
    assert refresh.rendered_as(LINT_TARGET, LINT_NEW, held).startswith(held)
    assert refresh.rendered_as(LINT_TARGET, LINT_NEW, "no scope line\n") == LINT_NEW
    assert refresh.rendered_as(TARGET, NEW, held) == NEW, "no rendered line for this target"


def test_a_rendered_copy_edited_off_its_named_line_is_the_projects_own(tmp_path):
    """The named line is the only one a project's copy may differ on and still be devkit's."""
    source = lint_devkit(tmp_path, LINT_OLD, LINT_NEW)
    root = project(tmp_path, None)
    edited = rendered(LINT_OLD) + "print('a pass this project added')\n"
    (root / LINT_TARGET).write_bytes(edited.encode())
    assert "the project's own" in refresh.refresh_one(root, LINT_TARGET, source)
    assert (root / LINT_TARGET).read_bytes() == edited.encode()


def test_a_copy_with_no_line_to_keep_is_never_written_with_a_bare_substitution(tmp_path):
    """The template before its rendered line existed: a match, and nothing to render with."""
    bare = 'print("no scope line yet")\n'
    source = lint_devkit(tmp_path, bare, LINT_NEW)
    root = project(tmp_path, None)
    (root / LINT_TARGET).write_bytes(bare.encode())
    assert "the project's own" in refresh.refresh_one(root, LINT_TARGET, source)
    assert (root / LINT_TARGET).read_bytes() == bare.encode()


TASKS = ".vscode/tasks.json"
WRAP = "scripts/notify-wrap.py"
TOAST = "scripts/notify.py"
TASKS_V1 = '{\n  // tasks live in the workspace file\n  "tasks": []\n}\n'
TASKS_V2 = '{\n  // tasks live in the workspace file, hoisted\n  "tasks": []\n}\n'
WRAP_V1 = "from notify import notify\nnotify('t', 'm')\n"
TOAST_V1 = "def notify(title, message):\n    return False\n"


def retired_devkit(tmp_path: Path, toast: str = TOAST_V1) -> Path:
    """A devkit that shipped the VS Code templates, edited one, then deleted all three."""
    root = tmp_path / "devkit"
    for target in (TASKS, WRAP, TOAST):
        (root / refresh.RETIRED[target]).parent.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    history = ((TASKS, TASKS_V1), (WRAP, WRAP_V1), (TOAST, toast), (TASKS, TASKS_V2))
    for target, text in history:
        (root / refresh.RETIRED[target]).write_text(text, encoding="utf-8", newline="\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", target)
    git(root, "rm", "-q", *(refresh.RETIRED[t] for t in (TASKS, WRAP, TOAST)))
    git(root, "commit", "-q", "-m", "retire VS Code")
    return root


def consumer(tmp_path: Path, files: dict[str, str]) -> Path:
    root = project(tmp_path, None)
    for target, text in files.items():
        (root / target).parent.mkdir(parents=True, exist_ok=True)
        (root / target).write_bytes(text.encode())
    return root


def test_untouched_copies_of_the_retired_vs_code_templates_are_deleted(tmp_path):
    """VS Code is retired: every consumer held a `.vscode/tasks.json` of comments and empty
    lists, and a `notify-wrap.py` toasting tasks nothing clicks. Any committed version
    counts, an earlier one or a CRLF checkout included."""
    source = retired_devkit(tmp_path)
    root = consumer(
        tmp_path,
        {TASKS: TASKS_V1.replace("\n", "\r\n"), WRAP: WRAP_V1, TOAST: TOAST_V1},
    )
    seen: list[tuple[str, ...]] = []
    tightened: list[Path] = []

    def reconcile(project: Path, rewritten: tuple[str, ...]) -> tuple[int, int]:
        seen.append(rewritten)
        return 1, 0

    def tighten(project: Path) -> tuple[int, int]:
        tightened.append(project)
        return 2, 0

    lines = refresh.refresh(root, source, reconcile=reconcile, tighten=tighten)

    for target in (TASKS, WRAP, TOAST):
        assert not (root / target).exists(), target
        assert f"{target}: {refresh.REMOVED_LINE}" in lines
    assert seen == [(TASKS, WRAP, TOAST)], "a deleted file's baseline lines are reconciled"
    assert tightened == [root], "and its structure baseline lines dropped"
    assert lines[-2:] == [refresh.structure_line((2, 0)), refresh.ratchet_line((1, 0))]


def test_the_structure_line_says_what_the_tighten_did(tmp_path):
    assert "not tightened" in refresh.structure_line(None)
    assert "dropped 2 line(s) and lowered 1" in refresh.structure_line((2, 1))
    # A project with no baseline has adopted no structure ratchet: nothing to tighten.
    assert refresh.tighten_structure(consumer(tmp_path, {})) is None


def test_a_retired_template_s_structure_baseline_lines_go_with_it(tmp_path):
    """homelab #39 and skinamp #27, adopting v0.11.104: the pull tightened the structure
    baseline, then the refresh deleted `notify.py` and `notify-wrap.py`, and their
    `swallowed_errors`/`suppressions` lines stayed behind to redden the vendored
    `test_the_baseline_holds_only_what_the_code_still_earns` on the adoption PR."""
    swallowing = "def notify(title, message):\n    try:\n        return show(title)\n"
    swallowing += "    except Exception:\n        pass\n"
    source = retired_devkit(tmp_path, toast=swallowing)
    root = consumer(tmp_path, {WRAP: WRAP_V1, TOAST: swallowing})
    hooks = root / "scripts" / "hooks"
    hooks.mkdir()
    for module in (REPO_ROOT / "scripts" / "hooks").glob("*.py"):
        (hooks / module.name).write_bytes(module.read_bytes())
    sc = load_script("scripts/hooks/structure_check.py")
    sc.seed(root, sc.harness_config.load(root))
    baseline = root / ".devkit-structure.txt"
    key = f"swallowed_errors::{TOAST}"
    assert key in baseline.read_text(encoding="utf-8"), "the fixture must seed the line"

    lines = refresh.refresh(root, source, reconcile=lambda p, r: (0, 0))

    assert not (root / TOAST).exists()
    assert key not in baseline.read_text(encoding="utf-8")
    assert refresh.structure_line((1, 0)) in lines


def test_a_retired_copy_the_project_edited_is_kept_and_named(tmp_path):
    source = retired_devkit(tmp_path)
    edited = TASKS_V2.replace('"tasks": []', '"tasks": [{"label": "npm: build"}]')
    root = consumer(tmp_path, {TASKS: edited})
    line = refresh.retire_one(root, TASKS, source)
    assert line is not None and "the project's own" in line and "by hand" in line
    assert (root / TASKS).read_bytes() == edited.encode()


def test_a_retired_module_the_project_still_imports_is_kept(tmp_path):
    """The project's own wrapper still imports `notify`, so deleting it breaks that wrapper;
    the untouched `notify-wrap.py` beside it goes, and is not counted as an importer."""
    source = retired_devkit(tmp_path)
    own = "import notify\nnotify.notify('done', 'ok')\n"
    root = consumer(tmp_path, {WRAP: WRAP_V1, TOAST: TOAST_V1, "scripts/album.py": own})
    lines = refresh.refresh(root, source, reconcile=lambda p, r: (0, 0))
    assert not (root / WRAP).exists()
    assert (root / TOAST).is_file()
    assert any("still imported by scripts/album.py" in line for line in lines)


WRAP_TEST = (
    'from pathlib import Path\nWRAP = Path(__file__).parents[1] / "scripts" / "notify-wrap.py"\n'
)


def test_a_retired_script_the_projects_own_tests_still_run_is_kept(tmp_path):
    """**The regression test.** The v0.11.104 adoptions deleted an untouched
    `notify-wrap.py` from five projects whose own `tests/test_notify_wrap.py` still ran it
    by path, and every adoption PR went red on `FileNotFoundError`."""
    source = retired_devkit(tmp_path)
    root = consumer(
        tmp_path, {WRAP: WRAP_V1, TOAST: TOAST_V1, "tests/test_notify_wrap.py": WRAP_TEST}
    )
    lines = refresh.refresh(root, source, reconcile=lambda p, r: (0, 0))
    assert (root / WRAP).is_file()
    assert (
        f"{WRAP}: retired, but still named by tests/test_notify_wrap.py -- left as it is" in lines
    )
    assert (root / TOAST).is_file(), "the kept wrapper still imports it"


def test_a_vendored_file_naming_a_retired_path_does_not_keep_it(tmp_path):
    """`test_sync_devkit.py` is vendored and names `scripts/notify.py`; counting it would
    keep that file in every consumer."""
    vendored = "scripts/hooks/tests/test_sync_devkit.py"
    assert vendored in refresh.devkit_manifest.MANIFEST
    source = retired_devkit(tmp_path)
    root = consumer(tmp_path, {TOAST: TOAST_V1, vendored: 'X = "scripts/notify.py"\n'})
    assert refresh.retire_one(root, TOAST, source) == f"{TOAST}: {refresh.REMOVED_LINE}"


def test_retired_copies_naming_each_other_do_not_hold_each_other(tmp_path):
    """host-scripts' v0.11.108 adoption kept all three: `tasks.json` named by
    `notify-wrap.py`, which was named by `notify.py`, which it imports. Old templates are
    not the project's code; only `importers` still holds `notify.py` behind a kept wrapper."""
    root = consumer(
        tmp_path,
        {
            TASKS: TASKS_V1,
            WRAP: '"""Wraps a .vscode/tasks.json task."""\n' + WRAP_V1,
            TOAST: '"""Called by notify-wrap.py."""\n' + TOAST_V1,
        },
    )
    assert refresh.namers(root, TASKS) == []
    assert refresh.namers(root, WRAP) == []


def test_namers_finds_the_name_at_any_depth_and_skips_lookalikes_and_installs(tmp_path):
    files = {
        "tests/test_wrap.py": 'P = "scripts/notify-wrap.py"\n',
        "src/app/tests/test_deep.py": "run(['python', 'notify-wrap.py'])\n",
        "tests/test_other.py": 'P = "scripts/my-notify-wrap.py"\nQ = "notify-wrap.pyc"\n',
        "tests/notes.txt": "notify-wrap.py\n",
        ".venv/lib/site.py": "notify-wrap.py\n",
        "node_modules/x/y.py": "notify-wrap.py\n",
        "scripts/notify-wrap.py": "# notify-wrap.py names itself\n",
    }
    root = consumer(tmp_path, files)
    assert refresh.namers(root, WRAP) == ["src/app/tests/test_deep.py", "tests/test_wrap.py"]


def test_namers_does_not_read_a_test_of_a_longer_name_as_the_module(tmp_path):
    root = consumer(tmp_path, {"tests/test_notify.py": 'P = "scripts/test_notify.py"\n'})
    assert refresh.namers(root, TOAST) == []


def scripts_dir(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "project"
    for name, text in files.items():
        path = root / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_importers_names_each_script_importing_the_module_sorted(tmp_path):
    root = scripts_dir(
        tmp_path,
        {
            "zeta.py": "from notify import notify\n",
            "alpha.py": "import sys\nimport notify\n",
            "aliased.py": "import notify as n\n",
            "nested.py": "def f():\n    import notify\n",
            "plain.py": "import sys\n",
        },
    )
    assert refresh.importers(root, "notify") == [
        "scripts/aliased.py",
        "scripts/alpha.py",
        "scripts/nested.py",
        "scripts/zeta.py",
    ]


def test_importers_skips_the_module_itself_lookalikes_comments_and_subdirectories(tmp_path):
    root = scripts_dir(
        tmp_path,
        {
            "notify.py": "import notify\n",
            "longer.py": "import notifyx\nfrom notify_extra import y\n",
            "commented.py": "# import notify\nx = 'import notify'\n",
            "sub/deep.py": "import notify\n",
            "notes.txt": "import notify\n",
        },
    )
    assert refresh.importers(root, "notify") == []


def test_importers_of_a_project_with_no_scripts_is_empty(tmp_path):
    assert refresh.importers(tmp_path, "notify") == []


def test_a_project_holding_no_retired_copy_hears_nothing_about_them(tmp_path):
    source = retired_devkit(tmp_path)
    root = consumer(tmp_path, {})
    assert refresh.retire_one(root, TASKS, source) is None
    assert refresh.refresh(root, source, reconcile=no_reconcile) == [
        f"{target}: not there, or no {template} to compare it with"
        for target, template in refresh.REFRESHED.items()
    ]


def test_the_retired_templates_are_gone_from_devkit_and_refreshed_no_more():
    for target, template in refresh.RETIRED.items():
        assert not (REPO_ROOT / template).exists(), template
        assert target not in refresh.REFRESHED


def test_the_cli_refreshes_the_named_project(tmp_path, capsys):
    source, root = devkit(tmp_path), project(tmp_path, OLD.encode())
    assert refresh.main([str(root), "--devkit", str(source)]) == 0
    assert "refreshed" in capsys.readouterr().out
    assert (root / TARGET).read_text(encoding="utf-8") == NEW


# --- a manifest that never chose a delivery flow ----------------------------------------


def manifest(tmp_path: Path, data: bytes) -> Path:
    root = tmp_path / "flow"
    root.mkdir(parents=True)
    (root / refresh.MANIFEST).write_bytes(data)
    return root


def flow_of(root: Path) -> object:
    text = (root / refresh.MANIFEST).read_text(encoding="utf-8")
    return tomllib.loads(text).get("delivery", {}).get("flow")


def test_a_delivery_table_with_no_flow_gains_the_templates_under_its_header(tmp_path):
    """homelab's shape: `[delivery]` holding `e2e` alone read as gated on origin."""
    text = '[project]\nname = "p"\n\n[delivery]\n# ci\ne2e = "ci"\n\n[python]\nversion = "3"\n'
    root = manifest(tmp_path, text.encode())
    assert refresh.adopt_flow(root) == f"{refresh.MANIFEST}: {refresh.ADOPTED_FLOW_LINE}"
    written = (root / refresh.MANIFEST).read_text(encoding="utf-8")
    assert written == text.replace("[delivery]\n", '[delivery]\nflow = "direct"\n')
    assert flow_of(root) == "direct"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("guarded = []\n", 'guarded = ["*"]\n'),
        ("guarded = [ ]  # none\n", 'guarded = ["*"]  # none\n'),
        # ibkr_trader's shape: the money stays named, which is what a revert waits on.
        ('guarded = ["src/pay/", "a.py"]\n', 'guarded = ["*", "src/pay/", "a.py"]\n'),
        ('guarded = [\n  "a/",\n]\n', 'guarded = ["*", \n  "a/",\n]\n'),
        ('e2e = "ci"\n', 'guarded = ["*"]\ne2e = "ci"\n'),
    ],
)
def test_every_pr_of_a_direct_project_is_made_to_wait_for_ci(tmp_path, before, after):
    start = '[delivery]\nflow = "direct"\n'
    if "guarded" not in before:
        after = after.replace('guarded = ["*"]\n', "")
        wanted = f'[delivery]\nguarded = ["*"]\nflow = "direct"\n{after}\n[x]\nguarded = []\n'
    else:
        wanted = f"{start}{after}\n[x]\nguarded = []\n"
    root = manifest(tmp_path, f"{start}{before}\n[x]\nguarded = []\n".encode())
    assert refresh.adopt_checks(root) == f"{refresh.MANIFEST}: {refresh.ADOPTED_CHECKS_LINE}"
    assert (root / refresh.MANIFEST).read_text(encoding="utf-8") == wanted
    assert refresh.delivery.is_checked(root)
    assert refresh.adopt_checks(root) is None, "done once"


def test_a_gated_project_and_one_with_no_manifest_are_left_alone(tmp_path):
    root = manifest(tmp_path, b'[delivery]\nflow = "gated"\nguarded = []\n')
    assert refresh.adopt_checks(root) is None
    assert refresh.adopt_checks(tmp_path / "none") is None
    assert refresh.with_checks("a = 1\n") == "a = 1\n"


def test_a_guarded_list_the_edit_cannot_open_is_said_not_broken(tmp_path):
    text = b'delivery = { flow = "direct", guarded = [] }\n'
    root = manifest(tmp_path, text)
    assert "add it by hand" in (refresh.adopt_checks(root) or "")
    assert (root / refresh.MANIFEST).read_bytes() == text


def test_a_manifest_with_no_delivery_table_gains_one_at_its_end(tmp_path):
    """productivity-tracker's shape: no `[delivery]` at all, and no final newline."""
    root = manifest(tmp_path, b'[project]\nname = "p"')
    assert refresh.adopt_flow(root) is not None
    written = (root / refresh.MANIFEST).read_text(encoding="utf-8")
    assert written == '[project]\nname = "p"\n\n[delivery]\nflow = "direct"\n'


def test_a_crlf_manifest_keeps_its_endings_and_a_commented_header_its_comment(tmp_path):
    text = "[delivery]  # how work lands\r\nguarded = []\r\n"
    root = manifest(tmp_path, text.encode())
    refresh.adopt_flow(root)
    assert (root / refresh.MANIFEST).read_bytes() == (
        b'[delivery]  # how work lands\r\nflow = "direct"\r\nguarded = []\r\n'
    )


def test_a_header_on_the_last_line_with_no_newline_still_parses(tmp_path):
    root = manifest(tmp_path, b"[delivery]")
    refresh.adopt_flow(root)
    assert flow_of(root) == "direct"


def test_a_flow_the_project_wrote_is_its_own_whatever_it_says(tmp_path):
    for value in ("gated", "direct", "drect"):
        data = f'[delivery]\nflow = "{value}"\n'.encode()
        root = manifest(tmp_path / value, data)
        assert refresh.adopt_flow(root) is None
        assert (root / refresh.MANIFEST).read_bytes() == data


def test_no_manifest_is_nothing_to_say(tmp_path):
    assert refresh.adopt_flow(tmp_path) is None


def test_an_unreadable_manifest_or_table_is_named_and_left_as_it_is(tmp_path):
    for name, data in (("broken", b"[delivery\n"), ("scalar", b'delivery = "direct"\n')):
        root = manifest(tmp_path / name, data)
        assert "set it by hand" in refresh.adopt_flow(root)
        assert (root / refresh.MANIFEST).read_bytes() == data


def test_an_edit_that_would_not_parse_is_refused_and_named(tmp_path):
    """Dotted keys make `delivery` a table with no header to write under; appending a
    second `[delivery]` would redefine it."""
    data = b'delivery.e2e = "ci"\n'
    root = manifest(tmp_path, data)
    assert "add it by hand" in refresh.adopt_flow(root)
    assert (root / refresh.MANIFEST).read_bytes() == data


def test_the_refresh_adopts_the_flow_and_says_so_last(tmp_path):
    root = manifest(tmp_path, b'[project]\nname = "p"\n')
    lines = refresh.refresh(root, devkit(tmp_path), reconcile=no_reconcile)
    assert lines[-2:] == [
        f"{refresh.MANIFEST}: {refresh.ADOPTED_FLOW_LINE}",
        f"{refresh.MANIFEST}: {refresh.ADOPTED_CHECKS_LINE}",
    ]
    assert flow_of(root) == "direct" and refresh.delivery.is_checked(root)


def test_the_flow_adopted_is_the_one_the_template_writes():
    template = (REPO_ROOT / "templates/core/dot-devkit.toml.tmpl").read_text(encoding="utf-8")
    assert f"[delivery]\n{refresh.FLOW_LINE}\n" in template


def test_with_flow_writes_under_the_header_or_appends_a_table():
    line = refresh.FLOW_LINE
    assert refresh.with_flow("[delivery]\nx = 1\n") == f"[delivery]\n{line}\nx = 1\n"
    assert refresh.with_flow("") == f"\n[delivery]\n{line}\n"
    assert refresh.with_flow("a = 1\r\n") == f"a = 1\r\n\r\n[delivery]\r\n{line}\r\n"
    # A table whose name only starts with `delivery` is not the header.
    assert refresh.with_flow("[delivery_x]\n").startswith("[delivery_x]\n\n[delivery]\n")
