"""`/create-dashboard`: a project's dashboard on devkit's rigging, not from scratch.

The skill runs in projects, and names files in devkit that nothing there can check. So
this checks them here: a renamed reference, a registry entry the gateway refuses or a
queue task the queue refuses would send every project's session into a dead end.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from support import load_script

ROOT = Path(__file__).resolve().parents[1]
REL = ".claude/skills/create-dashboard/SKILL.md"
SKILL = ROOT / REL

manifest = load_script("scripts/devkit_manifest.py")
after_merge = load_script("scripts/after_merge.py")
dashboards = load_script("scripts/dashboards.py")
devkit_dashboard = load_script("scripts/devkit_dashboard.py")
script_runs = load_script("scripts/script_runs.py")


def _text() -> str:
    return SKILL.read_text(encoding="utf-8")


def _task_text() -> str:
    example = re.search(r"```toml\n(.*?)```", _text(), re.S)
    assert example is not None
    return example.group(1)


def test_the_skill_is_vendored_and_the_rule_points_at_it():
    assert REL in manifest.MANIFEST
    rule = (ROOT / ".claude" / "rules" / "dashboards.md").read_text(encoding="utf-8")
    assert "`create-dashboard` skill" in rule


def test_a_session_asked_for_a_dashboard_reaches_it_on_its_own():
    head = _text().split("---", 2)[1]
    assert "name: create-dashboard\n" in head
    assert "disable-model-invocation: false" in head
    assert "$ARGUMENTS" in _text()


def test_every_command_it_gives_exists_in_a_consumer():
    """The vendored contract checks this repo's files, and devkit has scripts no project
    does, so a devkit-only command would pass here and redden every consumer."""
    commands = re.findall(r"\bpython3?\s+([.\w/-]+\.py)\b", _text())
    assert commands
    assert [c for c in commands if c not in manifest.MANIFEST] == []


def test_the_reference_it_sends_a_session_to_is_there():
    for name in ("State", "handler", "watch_parent", "main"):
        assert f"`{name}`" in _text()
        assert callable(getattr(devkit_dashboard, name))
    for rel in ("scripts/devkit_dashboard.html", "tests/test_devkit_dashboard_served.py"):
        assert f"`{rel}`" in _text()
        assert (ROOT / rel).is_file()
    served = (ROOT / "tests" / "test_devkit_dashboard_served.py").read_text(encoding="utf-8")
    assert "def served(" in served


def test_the_scripts_page_is_where_it_says():
    assert f"`{script_runs.SCRIPTS_PATH}`" in _text()


def test_the_registration_is_a_task_the_queue_accepts():
    path = f"{after_merge.QUEUE_DIR}/register-radio-dashboard.toml"
    task = after_merge.parse("radio", path, "a" * 40, _task_text())
    assert not task.malformed, task.malformed
    assert (task.when, task.on) == ("merged", after_merge.ANY)
    assert "projects.toml" in task.agent


def test_the_entry_in_the_task_is_one_the_gateway_accepts():
    prompt = tomllib.loads(_task_text())["agent"].replace("<project>", "radio")
    block = "\n".join(line.strip() for line in prompt.splitlines() if line.startswith("    "))
    entry = tomllib.loads(block)["settings"][dashboards.SETTING]["radio"]
    dashboard, why = dashboards.parse_entry("radio", entry, lambda _project: 8012)
    assert why == ""
    assert dashboard.port == 8012 and dashboard.command[-1] == dashboards.PORT_SLOT


def test_the_optional_keys_and_default_it_names_are_the_gateways():
    entry = {
        "service": "app",
        "backendPort": 18012,
        "port": 8012,
        "startSeconds": 300,
        "idleMinutes": 5,
        "path": "/home",
        "host": "some-pc",
    }
    for key in entry:
        assert f"`{key}`" in _text(), key
    dashboard, why = dashboards.parse_entry("radio", entry, lambda _project: None)
    assert why == ""
    assert (dashboard.start_seconds, dashboard.idle_minutes) == (300, 5)
    assert (dashboard.path, dashboard.host) == ("/home", "some-pc")
    assert f"(default {dashboards.DEFAULT_START_SECONDS})" in _text()
    assert f"`{dashboards.HOST_SETTING}`" in _text()
