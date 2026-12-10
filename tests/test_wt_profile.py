"""Tests for the Windows Terminal profile devkit's agent tabs are launched under.

Two properties carry the whole feature, and both are ways it could fail silently on a
desk rather than loudly here:

- **The GUID is derived, not chosen.** A random one regenerated on any edit would make
  every `--yes` append a second `Agent` profile instead of repairing the first, and the
  operator's terminal would fill with duplicates that all look right.
- **Reading is total.** `launch_name` runs on the path that opens a paid agent session.
  A settings file that is missing, half-written by Windows Terminal at that instant, or
  full of comments must degrade to "no profile" -- never to a traceback in place of the
  session.
"""

from __future__ import annotations

import json
import uuid

import pytest

from support import wt_profile as wt


def settings(*profiles: dict) -> dict:
    """A settings.json in the shape Windows Terminal writes it."""
    return {
        "$schema": "https://aka.ms/terminal-profiles-schema",
        "defaultProfile": "{574e775e-4f2a-5b96-ac1e-a2962a402336}",
        "profiles": {"defaults": {}, "list": list(profiles)},
    }


def other(name: str = "PowerShell") -> dict:
    return {"guid": "{574e775e-4f2a-5b96-ac1e-a2962a402336}", "name": name}


# --- the definition ---------------------------------------------------------------


def test_the_guid_is_derived_so_a_reinstall_repairs_rather_than_duplicates():
    """The comment in `wt_profile.py` claims this derivation; if the two ever disagree,
    an existing profile stops being found and `--yes` appends a second one."""
    derived = uuid.uuid5(uuid.NAMESPACE_URL, "https://devkit.invalid/windows-terminal/agent")
    assert wt.PROFILE_GUID == "{" + str(derived) + "}"


def test_the_profile_runs_a_shell_and_never_an_agent():
    """Duplicate Tab replays the profile's command line. If that were `claude`, the
    gesture this whole change exists to fix would spend a session every time."""
    assert "pwsh" in wt.PROFILE["commandline"]
    for agent in ("claude", "codex"):
        assert agent not in wt.PROFILE["commandline"]


def test_the_profile_is_visibly_not_an_ordinary_shell():
    """The other half of the ask: a paid session should not be drawn like a shell."""
    assert wt.PROFILE["name"] == wt.PROFILE_NAME
    assert wt.PROFILE["icon"] and wt.PROFILE["tabColor"] and wt.PROFILE["colorScheme"]


def test_the_profile_does_not_elevate():
    """The workstation's default profile carries `elevate: true`, and Windows Terminal
    cannot host an elevated session as a tab in an unelevated window -- which is why
    agent tabs that inherited it broke out into a separate window with a UAC prompt in
    front of it. A profile that reintroduced that would reintroduce the prompt, and
    would spend every agent session at full admin rights besides.

    It does not follow that the tab then lands in the window `-w 0` names, and this file
    claimed it did until 2026-09-15: an unelevated tab cannot join an elevated *window*
    either. `window_note` below is what devkit can do about that."""
    assert "elevate" not in wt.PROFILE


# --- finding the file -------------------------------------------------------------


def test_settings_candidates_covers_every_install_windows_terminal_has(tmp_path):
    """Store, Preview and unpackaged. `settings_path` picks among these, so a delivery
    missing here is a machine where the profile silently never installs."""
    candidates = wt.settings_candidates(tmp_path)
    assert [path.relative_to(tmp_path) for path in candidates] == list(wt.SETTINGS_RELATIVE)
    assert all(path.name == "settings.json" for path in candidates)


def test_the_store_install_is_preferred_over_an_unpackaged_one(tmp_path):
    for relative in wt.SETTINGS_RELATIVE:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    assert wt.settings_path(tmp_path) == tmp_path / wt.SETTINGS_RELATIVE[0]


def test_an_unpackaged_install_is_found_when_it_is_the_only_one(tmp_path):
    path = tmp_path / wt.SETTINGS_RELATIVE[-1]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    assert wt.settings_path(tmp_path) == path


def test_no_windows_terminal_is_none_rather_than_an_error(tmp_path):
    """Every CI runner and every non-Windows checkout takes this branch."""
    assert wt.settings_path(tmp_path) is None


# --- reading it -------------------------------------------------------------------


def test_a_settings_file_with_comments_still_parses(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{\n  // mine\n  "profiles": {"list": []}\n}', encoding="utf-8")
    assert wt.read_settings(path) == {"profiles": {"list": []}}


def test_every_way_reading_can_fail_answers_empty(tmp_path):
    """`launch_name` is called while opening a paid session; none of these may raise."""
    missing = tmp_path / "nope.json"
    half_written = tmp_path / "half.json"
    half_written.write_text('{"profiles": {"li', encoding="utf-8")
    not_an_object = tmp_path / "list.json"
    not_an_object.write_text("[1, 2]", encoding="utf-8")
    assert wt.read_settings(None) == {}
    assert wt.read_settings(missing) == {}
    assert wt.read_settings(half_written) == {}
    assert wt.read_settings(not_an_object) == {}


def test_both_documented_shapes_of_the_profiles_key_are_read():
    assert wt.profiles_list(settings(other())) == [other()]
    assert wt.profiles_list({"profiles": [other()]}) == [other()]
    assert wt.profiles_list({}) == []
    assert wt.profiles_list({"profiles": {"list": "nonsense"}}) == []
    assert wt.profiles_list({"profiles": {"list": [other(), "nonsense"]}}) == [other()]


# --- recognising devkit's own -----------------------------------------------------


def test_the_profile_is_found_by_guid_not_by_name():
    renamed = {**wt.PROFILE, "name": "Something else"}
    assert wt.installed(settings(other(), renamed)) == renamed
    assert wt.installed(settings(other())) is None


def test_current_means_every_field_devkit_owns_is_the_value_it_owns():
    assert wt.is_current(settings(other(), dict(wt.PROFILE)))
    assert not wt.is_current(settings(other()))
    assert not wt.is_current(settings({**wt.PROFILE, "tabColor": "#000000"}))


def test_an_operators_own_additions_are_not_drift():
    """`--check` must not report 1 forever because somebody set a font on the profile."""
    assert wt.is_current(settings({**wt.PROFILE, "opacity": 80, "font": {"size": 12}}))


# --- installing it ----------------------------------------------------------------


def test_a_missing_profile_is_appended_beside_the_others():
    before = settings(other())
    after = wt.merged(before)
    assert wt.profiles_list(after) == [other(), dict(wt.PROFILE)]
    assert before == settings(other()), "the input must not be mutated"


def test_a_drifted_profile_is_repaired_in_place_keeping_what_devkit_does_not_own():
    drifted = {**wt.PROFILE, "tabColor": "#000000", "opacity": 80}
    after = wt.merged(settings(other(), drifted))
    repaired = wt.installed(after)
    assert wt.profiles_list(after) == [other(), repaired], "repaired, not appended"
    assert repaired["tabColor"] == wt.PROFILE["tabColor"]
    assert repaired["opacity"] == 80


def test_everything_else_in_the_file_survives_the_merge():
    """It is the operator's settings file, not devkit's."""
    before = {**settings(other()), "copyOnSelect": True, "keybindings": [{"id": "x"}]}
    after = wt.merged(before)
    assert after["copyOnSelect"] is True
    assert after["keybindings"] == [{"id": "x"}]
    assert after["profiles"]["defaults"] == {}
    assert after["defaultProfile"] == before["defaultProfile"]


def test_a_bare_list_or_an_empty_file_is_written_back_in_the_documented_shape():
    assert wt.merged({"profiles": [other()]})["profiles"] == {"list": [other(), dict(wt.PROFILE)]}
    assert wt.merged({})["profiles"] == {"list": [dict(wt.PROFILE)]}


def test_merging_twice_installs_one_profile():
    assert wt.profiles_list(wt.merged(wt.merged(settings()))) == [dict(wt.PROFILE)]


# --- what the launchers ask --------------------------------------------------------


def test_the_launchers_get_a_name_only_when_one_is_registered():
    assert wt.profile_name(settings(other(), dict(wt.PROFILE))) == wt.PROFILE_NAME
    assert wt.profile_name(settings(other())) == ""
    assert wt.profile_name({}) == ""


def test_a_renamed_profile_turns_the_flag_off_rather_than_aiming_at_a_stale_name():
    """`-p` resolves by name. An operator who renamed it gets the pre-profile tab back,
    which is a working tab, rather than a `-p` naming something that is not there."""
    assert wt.profile_name(settings({**wt.PROFILE, "name": "Mine"})) == ""


def test_launch_name_reads_this_machines_file(tmp_path):
    path = tmp_path / wt.SETTINGS_RELATIVE[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings(other(), dict(wt.PROFILE))), encoding="utf-8")
    assert wt.launch_name(tmp_path) == wt.PROFILE_NAME


def test_launch_name_on_a_machine_with_no_windows_terminal_is_empty(tmp_path):
    assert wt.launch_name(tmp_path) == ""


# --- the elevation split ------------------------------------------------------------
#
# The defect these cover was reported twice, a month apart, in the same words: "the task
# opens a new terminal window instead of a tab". The first time the tab inherited
# `elevate` and was refused a seat in an unelevated window; the second time it carried
# `-p Agent`, was unelevated, and was refused a seat in the operator's ELEVATED one.
# Neither is fixable from here -- what is fixable is that the second one looked like a
# task ignoring `-w 0` rather than like an elevation mismatch.


def elevating() -> dict:
    """A settings file whose default profile opens elevated windows."""
    return settings({**other(), "elevate": True})


def test_a_launcher_at_the_same_elevation_as_the_windows_says_nothing():
    """The ordinary machine, and the one the operator gets by launching from an elevated
    terminal.
    A note on a tab that is about to land correctly is noise on every single spawn."""
    assert wt.window_note(elevating(), elevated=True) == ""
    assert wt.window_note(settings(other()), elevated=False) == ""
    assert wt.window_note({}, elevated=False) == ""


def test_an_unelevated_launcher_facing_elevated_windows_is_told_why():
    note = wt.window_note(elevating(), elevated=False)
    assert note.startswith("\n"), "it is appended to a line the launcher already prints"
    assert "elevate" in note, "the setting to change is named"
    assert "elevated" in note.lower() and "-w 0" in note
    assert "VS Code" not in note, "retired: the remedy names no editor"


def test_elevate_inherited_from_profiles_defaults_counts(tmp_path):
    """An operator who wants everything elevated writes it once, in `profiles.defaults`,
    and every profile that does not override it is elevated. Reading only the default
    profile's own key would answer "no mismatch" on exactly that machine."""
    inherited = settings(other())
    inherited["profiles"]["defaults"] = {"elevate": True}
    assert wt.default_elevates(inherited)
    overridden = settings({**other(), "elevate": False})
    overridden["profiles"]["defaults"] = {"elevate": True}
    assert not wt.default_elevates(overridden)


def test_the_default_profile_is_resolved_by_guid_or_by_name():
    """Windows Terminal writes a GUID; the schema allows a name and hand-edited files
    use one. A default nothing matches claims nothing rather than guessing at the first
    profile in the list."""
    by_name = settings({**other("Admin"), "elevate": True})
    by_name["defaultProfile"] = "Admin"
    assert wt.default_elevates(by_name)
    missing = settings({**other(), "elevate": True})
    missing["defaultProfile"] = "{00000000-0000-0000-0000-000000000000}"
    assert not wt.default_elevates(missing)
    assert not wt.default_elevates({"profiles": {"list": [{**other(), "elevate": True}]}})


def test_the_elevation_lookup_is_total_and_never_raises():
    """`launch_note` runs on the path that opens a paid session, like `launch_name`."""
    for broken in ({}, {"profiles": "nonsense"}, {"defaultProfile": None}, {"profiles": []}):
        assert wt.default_elevates(broken) is False
    assert isinstance(wt.is_elevated(), bool)


def test_launch_note_reads_this_machines_file(tmp_path, monkeypatch):
    path = tmp_path / wt.SETTINGS_RELATIVE[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(elevating()), encoding="utf-8")
    monkeypatch.setattr(wt, "is_elevated", lambda: False)
    assert wt.launch_note(tmp_path) == wt.ELEVATION_NOTE
    monkeypatch.setattr(wt, "is_elevated", lambda: True)
    assert wt.launch_note(tmp_path) == ""


def test_launch_note_on_a_machine_with_no_windows_terminal_is_empty(tmp_path):
    assert wt.launch_note(tmp_path) == ""


def test_the_status_line_names_an_elevating_default_whoever_is_asking(tmp_path, monkeypatch):
    """1ee03f0f: the launchers' note reaches only a tab devkit opens, so an operator's own
    elevated `claude --worktree` cut Administrators-owned trees with nothing said. The
    daily status reads the file, not this process's token."""
    path = tmp_path / wt.SETTINGS_RELATIVE[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(elevating()), encoding="utf-8")
    for elevated in (True, False):
        monkeypatch.setattr(wt, "is_elevated", lambda elevated=elevated: elevated)
        assert wt.status_lines(local_app_data=tmp_path) == [wt.ELEVATED_DEFAULT_LINE]
    assert '"elevate"' in wt.ELEVATED_DEFAULT_LINE and "fix:" in wt.ELEVATED_DEFAULT_LINE
    path.write_text(json.dumps(settings(other())), encoding="utf-8")
    assert wt.status_lines(local_app_data=tmp_path) == []


def test_the_status_line_on_a_machine_with_no_windows_terminal_is_empty(tmp_path):
    assert wt.status_lines(local_app_data=tmp_path) == []


def test_settings_already_read_go_to_lines_for_and_status_lines_refuses_them():
    """ac2b6b93: a session handed `status_lines` the settings dict and got a `TypeError`
    from inside `pathlib` that named neither the parameter nor what it wanted."""
    assert wt.lines_for(elevating()) == [wt.ELEVATED_DEFAULT_LINE]
    assert wt.lines_for(settings(other())) == []
    with pytest.raises(TypeError, match="positional"):
        wt.status_lines(elevating())


# --- without: the inverse of merged --------------------------------------------


def test_without_drops_only_devkits_profile():
    settings = wt.merged({"profiles": {"list": [{"guid": "{other}", "name": "PowerShell"}]}})
    assert wt.installed(settings) is not None
    stripped = wt.without(settings)
    assert wt.installed(stripped) is None
    assert [entry["guid"] for entry in wt.profiles_list(stripped)] == ["{other}"]


def test_without_leaves_a_same_named_profile_somebody_else_wrote():
    """`merged` finds devkit's entry by GUID, so `without` has to as well -- an operator's
    own profile called Agent is theirs."""
    theirs = {"guid": "{not-devkits}", "name": wt.PROFILE_NAME}
    stripped = wt.without({"profiles": {"list": [theirs]}})
    assert wt.profiles_list(stripped) == [theirs]


def test_without_touches_nothing_else_in_the_file():
    """`profiles.defaults`, the schemes and the keybindings are all somebody else's."""
    settings = wt.merged(
        {
            "profiles": {"defaults": {"font": {"size": 12}}, "list": []},
            "schemes": [{"name": "Campbell"}],
            "keybindings": [{"command": "copy"}],
        }
    )
    stripped = wt.without(settings)
    assert stripped["profiles"]["defaults"] == {"font": {"size": 12}}
    assert stripped["schemes"] == [{"name": "Campbell"}]
    assert stripped["keybindings"] == [{"command": "copy"}]


def test_without_does_not_mutate_its_input():
    settings = wt.merged({"profiles": {"list": []}})
    before = json.dumps(settings, sort_keys=True)
    wt.without(settings)
    assert json.dumps(settings, sort_keys=True) == before


def test_without_is_a_no_op_when_the_profile_was_never_there():
    assert wt.profiles_list(wt.without({"profiles": {"list": []}})) == []
