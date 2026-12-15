"""Tests for the installer that puts the agent-shell environment in the user tier.

The file it edits is Claude Code's own user settings, holding the operator's permissions
and the hooks switch beside `env`, so what is asserted here is what makes a rewrite of it
safe: only missing keys are added, a value the operator set is never touched, a file it
cannot read is refused rather than replaced, and the default mode writes nothing.

The regression it exists for is 5769209d: a session started at the workspace root loaded
no project's settings, so its Git Bash rewrote `origin/main:<path>` into a Windows path
list and `git show` called it an ambiguous argument.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from support import load_script

installer = load_script("scripts/install-agent-env.py")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A `~/.claude` holding a settings file with the operator's own keys and no agent env."""
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"env": {"DEVKIT_HOOKS_OFF": "1"}, "permissions": {"allow": ["Bash"]}}),
        encoding="utf-8",
    )
    return path


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- the answer `installers.py` reads ----------------------------------------------


def test_the_path_conversion_switch_is_among_the_keys_installed():
    assert installer.AGENT_ENV["MSYS2_ARG_CONV_EXCL"].split(";")[0] == "origin/"


def test_a_missing_key_needs_installing(home, capsys):
    assert installer.run_check(home) == 1
    assert "MSYS2_ARG_CONV_EXCL" in capsys.readouterr().err


def test_every_key_present_is_current_whatever_its_value(home):
    home.write_text(
        json.dumps({"env": {key: "mine" for key in installer.AGENT_ENV}, "outputStyle": "mine"}),
        encoding="utf-8",
    )
    assert installer.run_check(home) == 0


def test_a_machine_without_claude_code_is_left_alone(tmp_path):
    assert installer.run_check(tmp_path / "absent" / "settings.json") == 2


def test_an_unreadable_file_is_left_alone_rather_than_replaced(home):
    home.write_text("{ not json", encoding="utf-8")
    assert installer.run_check(home) == 2
    assert installer.main(["--settings", str(home), "--yes"]) == 2
    assert home.read_text(encoding="utf-8") == "{ not json"


def test_an_env_that_is_not_an_object_is_left_alone(home):
    home.write_text(json.dumps({"env": ["PY_COLORS=0"]}), encoding="utf-8")
    assert installer.read_settings(home) is None


def test_no_settings_file_yet_reads_as_empty(tmp_path):
    assert installer.read_settings(tmp_path / "settings.json") == {}


# --- --yes ---------------------------------------------------------------------------


def test_the_default_mode_writes_nothing(home):
    before = home.read_text(encoding="utf-8")
    assert installer.main(["--settings", str(home)]) == 0
    assert home.read_text(encoding="utf-8") == before


def test_yes_adds_every_missing_key_and_keeps_the_rest(home):
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    written = read(home)
    assert written["env"] == {"DEVKIT_HOOKS_OFF": "1", **installer.AGENT_ENV}
    assert written["permissions"] == {"allow": ["Bash"]}
    assert installer.run_check(home) == 0


def test_yes_never_overwrites_a_value_the_operator_set(home):
    home.write_text(json.dumps({"env": {"MSYS2_ARG_CONV_EXCL": "*"}}), encoding="utf-8")
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    assert read(home)["env"]["MSYS2_ARG_CONV_EXCL"] == "*"


def test_a_second_yes_does_not_rewrite_the_file(home, capsys):
    installer.main(["--settings", str(home), "--yes"])
    before = home.read_text(encoding="utf-8")
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    assert "nothing to change" in capsys.readouterr().out
    assert home.read_text(encoding="utf-8") == before


def test_yes_creates_the_file_when_claude_code_has_not_yet(tmp_path):
    path = tmp_path / "settings.json"
    assert installer.main(["--settings", str(path), "--yes"]) == 0
    assert read(path) == {"env": installer.AGENT_ENV, "outputStyle": "devkit"}


# --- the output style carrying the file-writes rule -------------------------------------


def test_yes_puts_the_file_writes_rule_in_every_sessions_system_prompt(home):
    """76873694: a session a person started loaded engineering.md's ban and still patched a
    test through a heredoc, because bypass mode's own prompt recommends one."""
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    assert read(home)["outputStyle"] == installer.STYLE_NAME
    text = (home.parent / "output-styles" / "devkit.md").read_text(encoding="utf-8")
    assert installer.agent_tabs.FILE_WRITES in text
    # without it a custom style drops Claude Code's own coding instructions
    assert "\nkeep-coding-instructions: true\n" in text
    assert installer.run_check(home) == 0


def test_a_missing_or_outdated_style_file_is_owed_and_rewritten(home, capsys):
    installer.main(["--settings", str(home), "--yes"])
    style = installer.style_file(home)
    style.write_text("old", encoding="utf-8")
    assert installer.run_check(home) == 1
    assert "output style" in capsys.readouterr().err
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    assert style.read_text(encoding="utf-8") == installer.STYLE_TEXT
    style.unlink()
    assert installer.style_stale(home, read(home))


def test_a_style_the_operator_chose_is_kept(home):
    home.write_text(json.dumps({"outputStyle": "Explanatory"}), encoding="utf-8")
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    assert read(home)["outputStyle"] == "Explanatory"
    assert not installer.style_file(home).exists()
    assert installer.run_check(home) == 0
    assert installer.without_output_style(read(home)) == (read(home), [])


def test_uninstall_takes_the_style_out_too(home):
    installer.main(["--settings", str(home), "--yes"])
    assert installer.main(["--settings", str(home), "--uninstall", "--yes"]) == 0
    assert "outputStyle" not in read(home)
    assert not installer.style_file(home).exists()


# --- devkit hooks left in the user tier -------------------------------------------------

STALE = {
    "SessionStart": [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": 'python "C:/Users/A/vs-code/devkit/scripts/workspace-status.py"',
                },
                {"type": "command", "command": "notify-me.cmd"},
            ]
        }
    ],
    "UserPromptSubmit": [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": r'python "C:\Users\A\vs-code\devkit\scripts\task_slug.py"',
                }
            ]
        }
    ],
}


def test_a_devkit_hook_left_in_the_user_tier_needs_installing(home, capsys):
    """2026-12-01: a hook naming another account's devkit checkout blocked every prompt."""
    home.write_text(
        json.dumps({"env": dict(installer.AGENT_ENV), "hooks": STALE}), encoding="utf-8"
    )
    assert installer.run_check(home) == 1
    assert "task_slug.py" in capsys.readouterr().err


def test_devkit_hooks_are_found_by_their_scripts_directory_in_either_slash():
    found = installer.devkit_hooks({"hooks": STALE})
    assert [command.rsplit("scripts", 1)[1][1:-1] for command in found] == [
        "workspace-status.py",
        "task_slug.py",
    ]


def test_yes_removes_devkit_hooks_and_keeps_the_operators_own(home):
    home.write_text(json.dumps({"hooks": STALE, "model": "opus"}), encoding="utf-8")
    assert installer.main(["--settings", str(home), "--yes"]) == 0
    written = read(home)
    assert written["hooks"] == {
        "SessionStart": [{"hooks": [{"type": "command", "command": "notify-me.cmd"}]}]
    }
    assert written["model"] == "opus"
    assert installer.run_check(home) == 0


def test_a_hooks_block_left_empty_is_dropped():
    only_devkit = {"UserPromptSubmit": STALE["UserPromptSubmit"]}
    cleaned, removed = installer.without_devkit_hooks({"hooks": only_devkit, "model": "x"})
    assert cleaned == {"model": "x"} and len(removed) == 1


def test_settings_with_no_devkit_hook_are_returned_untouched():
    settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "beep"}]}]}}
    assert installer.without_devkit_hooks(settings) == (settings, [])
    assert installer.devkit_hooks({"hooks": "not a table"}) == []


def test_installed_adds_the_keys_and_removes_the_hooks_in_one_pass():
    settings, changed = installer.installed({"hooks": STALE})
    assert settings["env"] == installer.AGENT_ENV
    assert installer.devkit_hooks(settings) == []
    assert changed[: len(installer.AGENT_ENV)] == list(installer.AGENT_ENV)
    assert [entry for entry in changed if entry.startswith("hook ")] == [
        f"hook {command}" for command in installer.devkit_hooks({"hooks": STALE})
    ]
    assert installer.installed(settings) == (settings, [])


def test_the_missing_keys_are_named_in_agent_env_order():
    assert installer.missing_keys({"env": {"PY_COLORS": "1"}}) == [
        key for key in installer.AGENT_ENV if key != "PY_COLORS"
    ]


# --- --uninstall ---------------------------------------------------------------------


def test_uninstall_removes_only_keys_still_holding_devkits_value(home):
    installer.main(["--settings", str(home), "--yes"])
    payload = read(home)
    payload["env"]["PY_COLORS"] = "1"
    home.write_text(json.dumps(payload), encoding="utf-8")
    assert installer.main(["--settings", str(home), "--uninstall", "--yes"]) == 0
    assert read(home)["env"] == {"DEVKIT_HOOKS_OFF": "1", "PY_COLORS": "1"}


def test_uninstall_is_a_dry_run_without_yes(home):
    installer.main(["--settings", str(home), "--yes"])
    before = home.read_text(encoding="utf-8")
    assert installer.main(["--settings", str(home), "--uninstall"]) == 0
    assert home.read_text(encoding="utf-8") == before


def test_uninstall_drops_an_env_it_empties():
    settings, removed = installer.without_agent_env({"env": dict(installer.AGENT_ENV), "x": 1})
    assert settings == {"x": 1}
    assert removed == list(installer.AGENT_ENV)


def test_the_parser_defaults_to_a_dry_run_on_the_user_settings():
    args = installer.build_parser().parse_args([])
    assert args.dry_run is True
    assert args.settings == installer.USER_SETTINGS
    assert installer.USER_SETTINGS.parts[-2:] == (".claude", "settings.json")


def test_write_settings_ends_in_one_newline(tmp_path):
    path = tmp_path / "settings.json"
    installer.write_settings(path, {"env": {}})
    assert path.read_bytes() == b'{\n  "env": {}\n}\n'
