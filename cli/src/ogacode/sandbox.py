"""
Run the agent's shell commands inside Linux's own isolation instead of trusting a blocklist.

Backends (OGACODE_SANDBOX = auto | bwrap | wsl | off):
- bwrap: bubblewrap, the same kernel features containers use. The whole system is
  mounted read-only; only the project folder (and a private /tmp) is writable; secret
  folders in your home (SSH keys, cloud credentials, Genja's own config) are hidden;
  processes can't see or signal anything outside. Network stays on so installs work
  (OGACODE_SANDBOX_NET=off cuts it).
- wsl: on Windows, run commands in WSL's real Linux shell for consistent behaviour
  (no PowerShell quirks). Experimental, and not isolation by itself.
- guard: no sandbox available; only the command blocklist in bash_exec applies.

`auto` picks bwrap on Linux when it actually works (it's probed once; some machines
disable the user namespaces it needs), otherwise guard.
"""
import os
import platform
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

_SECRET_DIRS = (".ssh", ".aws", ".gnupg", ".config/gh", ".config/gcloud", ".azure",
                ".kube", ".docker", ".ogacode", ".netrc")


@lru_cache(maxsize=1)
def _bwrap_works() -> bool:
    exe = shutil.which("bwrap")
    if not exe:
        return False
    try:
        probe = subprocess.run([exe, "--ro-bind", "/", "/", "--unshare-pid", "true"],
                               capture_output=True, timeout=10)
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def select_backend() -> str:
    wanted = os.getenv("OGACODE_SANDBOX", "auto").strip().lower()
    system = platform.system()
    if wanted == "off":
        return "guard"
    if wanted == "wsl":
        return "wsl" if system == "Windows" and shutil.which("wsl") else "guard"
    if wanted in ("auto", "bwrap") and system == "Linux" and _bwrap_works():
        return "bwrap"
    return "guard"


def bwrap_argv(cmd: str, cwd: Path, home: Path | None = None, network: bool | None = None) -> list[str]:
    home = home if home is not None else Path.home()
    if network is None:
        network = os.getenv("OGACODE_SANDBOX_NET", "on").strip().lower() != "off"
    cwd = cwd.resolve()
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for name in _SECRET_DIRS:
        secret = home / name
        if secret.exists() and not _is_within(cwd, secret):
            argv += (["--tmpfs", str(secret)] if secret.is_dir()
                     else ["--ro-bind", "/dev/null", str(secret)])
    argv += ["--bind", str(cwd), str(cwd), "--chdir", str(cwd),
             "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--new-session"]
    if not network:
        argv.append("--unshare-net")
    return argv + ["bash", "-c", cmd]


def wsl_argv(cmd: str, cwd: Path) -> list[str]:
    return ["wsl", "--cd", str(cwd), "--", "bash", "-lc", cmd]


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def looks_like_sandbox_setup_failure(stderr: str) -> bool:
    """bwrap failed before running the command (e.g. namespaces disabled), not the command itself."""
    return stderr.lstrip().startswith("bwrap:")
