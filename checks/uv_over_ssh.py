"""Measure for checks/uv-runs-over-ssh.toml: can an SSH login use this PC's uv?

Windows' SSH server runs every login under the redirection-trust policy, which refuses a
link or junction an unelevated user made (WinError 448). The policy is inherited, and any
process may put itself under it, so this does, and then uses the real uv as a session
would: from the PATH a new login gets, in an empty folder, with every Python uv manages.

Prints three `name = value` lines:

- `policy_enforced`: 1 once this process is under the policy;
- `uv_unusable`: 1 when a uv is on PATH and `uv --version` fails; 0 with none installed;
- `pythons_unusable`: the uv-managed minors no working venv could be made from.

Deliberately shares no code with the installers it judges. Stdlib only: `acceptance.py`
runs it with the machine's Python.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REDIRECTION_TRUST = 16
TIMEOUT = 90


def enforce() -> bool:
    """Put this process, and every child it starts, under the SSH server's link policy."""
    if sys.platform != "win32":
        return False
    flags = ctypes.c_uint32(1)
    kernel = ctypes.WinDLL("kernel32")
    return bool(kernel.SetProcessMitigationPolicy(REDIRECTION_TRUST, ctypes.byref(flags), 4))


def login_path() -> str:
    """PATH as the registry gives it to a new login: the machine's, then the user's."""
    if sys.platform != "win32":
        return os.environ.get("PATH", "")
    import winreg

    found = []
    for hive, key in (
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                found.append(os.path.expandvars(str(winreg.QueryValueEx(handle, "Path")[0])))
        except OSError:
            continue
    return ";".join(found)


def first_on(path: str, name: str) -> str:
    """The first `name` on `path`, a link that cannot be followed included: PowerShell, the
    shell an SSH login lands in, takes that one and fails on it."""
    for raw in path.split(";"):
        folder = raw.strip().strip('"')
        if folder and os.path.lexists(os.path.join(folder, name)):
            return os.path.join(folder, name)
    return ""


def minors(names: list[str]) -> list[str]:
    """The minor versions among uv's Python folders, `cpython-3.14.11-windows-...` as 3.14."""
    versions = [name.split("-")[1] for name in names if name.startswith("cpython-")]
    full = [version.split(".") for version in versions if version.replace(".", "").isdigit()]
    return sorted({".".join(parts[:2]) for parts in full if len(parts) == 3})


def works(argv: list[str], cwd: str, env: dict[str, str]) -> bool:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=TIMEOUT, check=False, cwd=cwd, env=env
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"# {' '.join(argv)}: {error}", file=sys.stderr)
        return False
    if done.returncode:
        print(f"# {' '.join(argv)}: {done.stderr.strip()[-400:]}", file=sys.stderr)
    return done.returncode == 0


def main() -> int:
    print(f"policy_enforced = {int(enforce())}")
    path = login_path()
    env = {**os.environ, "PATH": path}
    env.pop("VIRTUAL_ENV", None)
    uv = first_on(path, "uv.exe")
    root = os.environ.get("UV_PYTHON_INSTALL_DIR") or os.path.join(
        os.environ.get("APPDATA", ""), "uv", "python"
    )
    managed = minors(os.listdir(root)) if uv and os.path.isdir(root) else []
    with tempfile.TemporaryDirectory(prefix="uv-over-ssh-") as empty:
        broken = bool(uv) and not works([uv, "--version"], empty, env)
        print(f"uv_unusable = {int(broken)}")
        bad = []
        for minor in managed:
            venv = str(Path(empty) / minor)
            make = [uv, "venv", "--managed-python", "--no-python-downloads", "--python", minor]
            python = str(Path(venv) / "Scripts" / "python.exe")
            if not (
                works([*make, venv], empty, env) and works([python, "-c", "import ssl"], empty, env)
            ):
                bad.append(minor)
    print(f"pythons_unusable = {len(bad)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
