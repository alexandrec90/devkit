"""`dashboard_switch.py`: the adoption turns a served project's dashboard switch on."""

from __future__ import annotations

import tomllib

from support import REPO_ROOT, load_script

switch = load_script("scripts/dashboard_switch.py")
harness_config = load_script("scripts/hooks/harness_config.py")


def enabled(text: str) -> bool:
    return harness_config.from_dict(tomllib.loads(text)).dashboard.enabled


# --- the text edit ----------------------------------------------------------------------


def test_a_manifest_with_no_dashboard_table_gets_one_appended():
    text = '[paths]\ntests = "tests"\n'
    new, why = switch.switched_on(text)
    assert not why and new.startswith(text) and new.endswith(switch.BLOCK)
    assert enabled(new) and tomllib.loads(new)["paths"] == {"tests": "tests"}


def test_an_empty_or_unterminated_manifest_still_parses():
    assert switch.switched_on("") == (switch.BLOCK, "")
    new, why = switch.switched_on('[paths]\ntests = "t"')
    assert not why and enabled(new)


def test_an_existing_table_keeps_its_other_keys_and_the_tables_after_it():
    text = "[dashboard]\nbudget_ms = 500\n\n[frontend]\nenabled = false\n"
    new, why = switch.switched_on(text)
    parsed = tomllib.loads(new)
    assert not why and parsed["dashboard"] == {"enabled": True, "budget_ms": 500}
    assert parsed["frontend"] == {"enabled": False}


def test_an_enabled_false_is_replaced_not_duplicated():
    text = "# kept\n[dashboard] # mine\nenabled = false  # not yet\nbudget_ms = 800\n"
    new, why = switch.switched_on(text)
    assert not why and new.count("enabled") == 1 and new.startswith("# kept\n")
    assert tomllib.loads(new)["dashboard"] == {"enabled": True, "budget_ms": 800}


def test_a_header_with_no_newline_after_it_is_edited_in_place():
    new, why = switch.switched_on("[dashboard]")
    assert not why and tomllib.loads(new) == {"dashboard": {"enabled": True}}


def test_a_shape_it_cannot_edit_is_refused_not_guessed():
    """A dotted key outside the table: appending the table would define it twice."""
    text = "dashboard.budget_ms = 500\n"
    new, why = switch.switched_on(text)
    assert new == text and "does not parse" in why


# --- in a checkout ----------------------------------------------------------------------


def test_a_served_project_is_turned_on_and_keeps_its_line_endings(tmp_path):
    manifest = tmp_path / ".devkit.toml"
    manifest.write_bytes(b'[paths]\r\ntests = "tests"\r\n')
    assert switch.turn_on(tmp_path, "lake", {"lake"}) == switch.TURNED_ON
    raw = manifest.read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert harness_config.load(tmp_path).dashboard.enabled
    assert switch.turn_on(tmp_path, "lake", {"lake"}) == switch.ALREADY
    assert manifest.read_bytes() == raw


def test_a_project_with_no_manifest_gets_one(tmp_path):
    assert switch.turn_on(tmp_path, "lake", ["lake"]) == switch.TURNED_ON
    assert harness_config.load(tmp_path).dashboard.enabled


def test_a_project_devkit_does_not_serve_is_left_alone(tmp_path):
    assert switch.turn_on(tmp_path, "lake", {"other"}) == switch.NOT_SERVED
    assert not (tmp_path / ".devkit.toml").exists()


def test_a_manifest_that_does_not_parse_is_left_as_it_was(tmp_path):
    manifest = tmp_path / ".devkit.toml"
    manifest.write_text("[paths\n", encoding="utf-8")
    said = switch.turn_on(tmp_path, "lake", {"lake"})
    assert said.startswith("left off: .devkit.toml does not parse")
    assert manifest.read_text(encoding="utf-8") == "[paths\n"


# --- the registry -----------------------------------------------------------------------


def test_served_is_what_the_registry_declares(tmp_path):
    (tmp_path / "projects.toml").write_text(
        '[settings."devkit.dashboards".lake]\ncommand = ["x", "{port}"]\nport = 9000\n',
        encoding="utf-8",
    )
    assert switch.served(tmp_path) == {"lake"}
    assert switch.served(tmp_path / "missing") == set()


def test_devkit_serves_its_own_dashboard_and_already_has_the_switch_on():
    """devkit is the one project the adoption never reaches, so its own manifest must
    already say what its registry does."""
    assert "devkit" in switch.served(REPO_ROOT)
    assert switch.turn_on(REPO_ROOT, "devkit", switch.served(REPO_ROOT)) == switch.ALREADY


def test_the_block_points_at_a_rule_that_exists():
    assert (REPO_ROOT / ".claude" / "rules" / "dashboards.md").is_file()
    assert ".claude/rules/dashboards.md" in switch.BLOCK
