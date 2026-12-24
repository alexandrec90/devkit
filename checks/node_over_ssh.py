"""Measure for checks/node-runs-over-ssh.toml: can an SSH login use this PC's Node?

`uv_over_ssh.py` says what the SSH server's link policy is and how a process puts itself
under it. nvm for Windows puts Node on PATH through a folder that is a junction, so under
the policy the whole folder reads as empty: `node` is then not found, rather than found and
broken. `installed` therefore looks where the link points, which the policy allows.

Prints four `name = value` lines: `policy_enforced`, `node_installed`, and `node_unusable`
and `npm_unusable`, each 1 when the program is not found or `--version` fails.

Shares no code with the installer it judges. Stdlib only.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import uv_over_ssh as ssh

# nvm's shims are programs; the Node installer's npm is a script.
NAMES = {"node": ("node.exe",), "npm": ("npm.exe", "npm.cmd")}


def installed(path: str) -> bool:
    """A folder on `path`, or the one a linked folder there points to, holds Node."""
    for raw in path.split(";"):
        folder = raw.strip().strip('"')
        if not folder:
            continue
        try:
            folder = os.path.join(folder, os.readlink(folder))
        except (OSError, ValueError):
            pass  # not a link: the folder itself is the one to look in
        if os.path.isfile(os.path.join(folder, "node.exe")):
            return True
    return False


def unusable(tool: str, path: str, cwd: str, env: dict[str, str]) -> bool:
    found = next((at for name in NAMES[tool] if (at := ssh.first_on(path, name))), "")
    return not (found and ssh.works([found, "--version"], cwd, env))


def main() -> int:
    print(f"policy_enforced = {int(ssh.enforce())}")
    path = ssh.login_path()
    print(f"node_installed = {int(installed(path))}")
    env = {**os.environ, "PATH": path}
    with tempfile.TemporaryDirectory(prefix="node-over-ssh-") as empty:
        for tool in NAMES:
            print(f"{tool}_unusable = {int(unusable(tool, path, empty, env))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
