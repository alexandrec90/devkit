#!/usr/bin/env python3
"""Put the agent-shell environment in the user tier, so a session started anywhere has it.

`project_settings.AGENT_ENV` reaches a session through its project's
`.claude/settings.json`, which the settings pass fills in on every `--pull`. That covers a
session Claude Code started *in* a project, and nothing else. A session started at the
workspace root -- the folder holding every checkout, which is no project and which
nothing in devkit writes -- loads only the user tier, and then `cd`s into a checkout
where its Git Bash still rewrites `git show origin/main:.claude/x` into
`origin\\main;.claude\\x`, the "ambiguous argument" `MSYS2_ARG_CONV_EXCL` exists to stop
(5769209d). The user tier is the one settings file every session loads, wherever it
started, so that is where this puts the same keys.

**Missing keys only, never a value.** A key already in the user `env` is the operator's
decision and is kept whatever it says -- the same rule the settings pass keeps for a
project's file, and the same function (`project_settings.with_agent_env`). `--uninstall`
is the mirror: it removes only a key still holding devkit's own value.

**And no devkit hook left in the user tier.** #385 unwired every agent hook, and `--pull`
strips a project's; nothing took out the ones a machine had registered here, so they
lingered, each naming a script in that machine's devkit checkout. Copied to a second
account whose user cannot read that checkout, `task_slug.py` on `UserPromptSubmit` failed
to open and blocked every prompt: each queued session on the worker went idle with its
task never sent, every attempt "ended without an outcome" (2026-12-01). So a hook whose
command runs a script under a `devkit/scripts/` directory is removed (`devkit_hooks`); an
operator's own hook is kept.

**And the file-writes rule, as an output style.** Bypass mode's own prompt recommends
heredocs for file changes, and it won over `engineering.md`'s ban in a session a person
started with a plain `claude` (76873694). devkit's launchers answer that with
`--append-system-prompt`; nothing launches a person's session, and an output style is the
one settings-file way into the system prompt. `output-styles/devkit.md` beside the
settings carries `agent_tabs.FILE_WRITES` and keeps Claude Code's own coding
instructions. A style the operator chose is theirs and is kept.

**Exit codes**, matching every other installer: 0 current, 1 needs installing, 2 left
alone -- no `~/.claude` here (no Claude Code to configure), or a settings file this will
not rewrite because it cannot read it as a JSON object. Refusing is the point of 2:
Claude Code keeps permissions and the hooks switch in the same file, and a rewrite from a
failed parse would drop them all.

No `TASK_NAME`/`GROUP`: this registers no scheduled job. `installers.py` runs it on every
maintenance pass, which is what puts a key `AGENT_ENV` gains on this machine without a
person -- see `tests/test_installer_contract.py`, which holds the count of installers that
schedule nothing.

Stdlib only, every decision is an importable function, tested in
`tests/test_install_agent_env.py`.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_tabs
import project_settings

USER_SETTINGS = Path.home() / ".claude" / "settings.json"
AGENT_ENV = project_settings.AGENT_ENV

STYLE_KEY = "outputStyle"
STYLE_NAME = "devkit"
# Without `keep-coding-instructions` a custom style replaces Claude Code's own section.
STYLE_TEXT = f"""---
name: {STYLE_NAME}
description: Claude Code's defaults, plus devkit's rule on how files are written
keep-coding-instructions: true
---

{agent_tabs.FILE_WRITES}
"""


def read_settings(path: Path) -> dict | None:
    """The user settings as a dict, `{}` when the file does not exist yet, None when it
    cannot be read as a JSON object -- a shape this refuses to rewrite."""
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("env", {}), dict):
        return None
    return payload


def missing_keys(settings: dict) -> list[str]:
    """The `AGENT_ENV` keys the user `env` does not set, in `AGENT_ENV` order."""
    return project_settings.with_agent_env(settings)[1]


def _is_devkit_hook(hook: object) -> bool:
    """Whether one hook entry runs a script from a devkit checkout."""
    command = hook.get("command", "") if isinstance(hook, dict) else ""
    return isinstance(command, str) and "devkit/scripts/" in command.replace("\\", "/")


def devkit_hooks(settings: dict) -> list[str]:
    """The command of every hook in `settings` that runs a devkit script, in file order."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return []
    return [
        str(hook["command"])
        for groups in hooks.values()
        if isinstance(groups, list)
        for group in groups
        if isinstance(group, dict) and isinstance(group.get("hooks"), list)
        for hook in group["hooks"]
        if _is_devkit_hook(hook)
    ]


def without_devkit_hooks(settings: dict) -> tuple[dict, list[str]]:
    """`(settings, commands removed)`: every devkit hook taken out, and a group, an event or
    the whole `hooks` block left empty by that dropped. Anything else is kept as it was."""
    removed = devkit_hooks(settings)
    if not removed:
        return settings, []
    kept_events = {}
    for event, groups in settings["hooks"].items():
        if not isinstance(groups, list):
            kept_events[event] = groups
            continue
        kept_groups = []
        for group in groups:
            if not (isinstance(group, dict) and isinstance(group.get("hooks"), list)):
                kept_groups.append(group)
                continue
            left = [hook for hook in group["hooks"] if not _is_devkit_hook(hook)]
            if left:
                kept_groups.append({**group, "hooks": left})
        if kept_groups:
            kept_events[event] = kept_groups
    rest = {key: value for key, value in settings.items() if key != "hooks"}
    return ({**rest, "hooks": kept_events} if kept_events else rest), removed


def style_file(settings_path: Path) -> Path:
    """Where Claude Code reads devkit's output style: beside the settings that select it."""
    return settings_path.parent / "output-styles" / f"{STYLE_NAME}.md"


def style_stale(settings_path: Path, settings: dict) -> bool:
    """devkit's style is the one selected, or about to be, and its file is missing or old."""
    if settings.get(STYLE_KEY, STYLE_NAME) != STYLE_NAME:
        return False
    try:
        return style_file(settings_path).read_text(encoding="utf-8") != STYLE_TEXT
    except (OSError, UnicodeDecodeError):
        return True


def installed(settings: dict) -> tuple[dict, list[str]]:
    """`(settings, what changed)`: the missing `AGENT_ENV` keys added, devkit's output style
    selected where none is, and every devkit hook removed -- what `--yes` writes."""
    with_env, added = project_settings.with_agent_env(settings)
    cleaned, removed = without_devkit_hooks(with_env)
    if STYLE_KEY not in cleaned:
        cleaned = {**cleaned, STYLE_KEY: STYLE_NAME}
        added = [*added, STYLE_KEY]
    return cleaned, [*added, *(f"hook {command}" for command in removed)]


def without_output_style(settings: dict) -> tuple[dict, list[str]]:
    """`(settings, keys removed)`: the style selection taken out while it names devkit's."""
    if settings.get(STYLE_KEY) != STYLE_NAME:
        return settings, []
    return {key: value for key, value in settings.items() if key != STYLE_KEY}, [STYLE_KEY]


def without_agent_env(settings: dict) -> tuple[dict, list[str]]:
    """`(settings, keys removed)`: every `AGENT_ENV` key still holding devkit's value
    taken out, and an `env` left empty dropped. A key the operator changed is theirs."""
    env = settings.get("env", {})
    ours = [key for key, value in AGENT_ENV.items() if env.get(key) == value]
    if not ours:
        return settings, []
    kept = {key: value for key, value in env.items() if key not in ours}
    rest = {key: value for key, value in settings.items() if key != "env"}
    return ({**rest, "env": kept} if kept else rest), ours


def write_settings(path: Path, settings: object) -> None:
    """Two-space JSON with a trailing newline: the shape Claude Code writes the file in,
    and the one `harness-switch.py` writes it in when it sets `DEVKIT_HOOKS_OFF`."""
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n")


def run_check(path: Path) -> int:
    """`--check`: 0 current, 1 something owed, 2 no Claude Code here or an unreadable file."""
    if not path.parent.is_dir():
        print(f"install-agent-env: no {path.parent} -- no Claude Code to configure here")
        return 2
    settings = read_settings(path)
    if settings is None:
        print(f"install-agent-env: {path} is not a JSON object -- left alone", file=sys.stderr)
        return 2
    missing = missing_keys(settings)
    stale = devkit_hooks(settings)
    style_owed = STYLE_KEY not in settings or style_stale(path, settings)
    if not missing and not stale and not style_owed:
        print(f"install-agent-env: up to date ({len(AGENT_ENV)} keys in {path})")
        return 0
    if style_owed:
        print(
            f"install-agent-env: the {STYLE_NAME} output style is not installed or is out of "
            "date. A session a person starts is then told by bypass mode to write files "
            "through heredocs.",
            file=sys.stderr,
        )
    if missing:
        print(
            f"install-agent-env: {', '.join(missing)} missing from {path}. A session started "
            "outside a project runs without them.",
            file=sys.stderr,
        )
    if stale:
        print(
            f"install-agent-env: {len(stale)} devkit hook(s) still registered in {path}, which "
            f"devkit no longer wires: {'; '.join(stale)}",
            file=sys.stderr,
        )
    print("Re-run: python scripts/install-agent-env.py --yes", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    """The CLI, shaped like every installer's: the verbs in one exclusive group, and
    `--yes` / `--dry-run` in another so `--uninstall --yes` can be spelled."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings",
        type=Path,
        default=USER_SETTINGS,
        help=f"the user settings file (default: {USER_SETTINGS})",
    )
    mode = parser.add_mutually_exclusive_group()
    apply_mode = parser.add_mutually_exclusive_group()
    apply_mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="print the plan without changing anything (default)",
    )
    apply_mode.add_argument(
        "--yes",
        dest="dry_run",
        action="store_false",
        help="apply: add the missing keys, or confirm an --uninstall",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="report whether every agent-env key is set; exit 1 when one is missing",
    )
    mode.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the keys still holding devkit's value (dry run unless --yes)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    path: Path = args.settings
    if args.check:
        return run_check(path)
    settings = read_settings(path) if path.parent.is_dir() else None
    if settings is None:
        print(f"install-agent-env: nothing to edit at {path} -- left alone", file=sys.stderr)
        return 2
    updated: object
    if args.uninstall:
        without_env, env_keys = without_agent_env(settings)
        updated, style_keys = without_output_style(without_env)
        keys = [*env_keys, *style_keys]
        verb, done = "remove", "removed"
    else:
        updated, keys = installed(settings)
        if style_stale(path, settings):
            keys = [*keys, f"output style {style_file(path)}"]
        verb, done = "change", "changed"
    if not keys:
        print(f"install-agent-env: nothing to {verb} in {path}")
        return 0
    print(f"Would {verb} in {path}: {', '.join(keys)}")
    if args.dry_run:
        print("\nDry run -- nothing changed. Re-run with --yes.")
        return 0
    try:
        if args.uninstall:
            style_file(path).unlink(missing_ok=True)
        elif style_stale(path, settings):
            style_file(path).parent.mkdir(exist_ok=True)
            style_file(path).write_text(STYLE_TEXT, encoding="utf-8", newline="\n")
        write_settings(path, updated)
    except OSError as error:
        print(f"\ninstall-agent-env: REFUSED -- {error}", file=sys.stderr)
        return 2
    print(
        f"\ninstall-agent-env: {done} {len(keys)} entr{'y' if len(keys) == 1 else 'ies'} in {path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
