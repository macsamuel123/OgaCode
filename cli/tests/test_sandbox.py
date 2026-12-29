"""Sandbox: backend choice, the isolation flags, wiring into bash, and safe fallback."""
import shutil
import subprocess
from pathlib import Path

import pytest

from ogacode import sandbox
from ogacode.tools.bash_exec import BashExecTool


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    sandbox._bwrap_works.cache_clear()
    for var in ("OGACODE_SANDBOX", "OGACODE_SANDBOX_NET"):
        monkeypatch.delenv(var, raising=False)
    yield
    if hasattr(sandbox._bwrap_works, "cache_clear"):  # may still be monkeypatched at this point
        sandbox._bwrap_works.cache_clear()


def _pretend(monkeypatch, system: str, bwrap_ok: bool = True, wsl: bool = False):
    monkeypatch.setattr(sandbox.platform, "system", lambda: system)
    monkeypatch.setattr(sandbox, "_bwrap_works", lambda: bwrap_ok)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/wsl" if (wsl and name == "wsl") else None)


@pytest.mark.parametrize("system,bwrap_ok,setting,expected", [
    ("Linux", True, None, "bwrap"),
    ("Linux", False, None, "guard"),      # bwrap missing or namespaces disabled
    ("Linux", True, "off", "guard"),
    ("Darwin", True, None, "guard"),
    ("Windows", True, None, "guard"),     # WSL is opt-in for now
])
def test_backend_choice(monkeypatch, system, bwrap_ok, setting, expected):
    _pretend(monkeypatch, system, bwrap_ok)
    if setting:
        monkeypatch.setenv("OGACODE_SANDBOX", setting)
    assert sandbox.select_backend() == expected


def test_wsl_only_when_asked_and_installed(monkeypatch):
    _pretend(monkeypatch, "Windows", wsl=True)
    monkeypatch.setenv("OGACODE_SANDBOX", "wsl")
    assert sandbox.select_backend() == "wsl"
    _pretend(monkeypatch, "Windows", wsl=False)
    assert sandbox.select_backend() == "guard"


def test_bwrap_makes_system_read_only_and_only_project_writable(tmp_path: Path):
    project = tmp_path / "proj"
    project.mkdir()
    argv = sandbox.bwrap_argv("pytest -q", project, home=tmp_path / "home", network=True)
    assert argv[:3] == ["bwrap", "--ro-bind", "/"]
    i = argv.index("--bind")
    assert argv[i + 1] == argv[i + 2] == str(project.resolve())
    assert ["--chdir", str(project.resolve())] == argv[argv.index("--chdir"):argv.index("--chdir") + 2]
    for flag in ("--unshare-pid", "--die-with-parent", "--tmpfs"):
        assert flag in argv
    assert "--unshare-net" not in argv
    assert argv[-3:] == ["bash", "-c", "pytest -q"]


def test_secrets_in_home_are_hidden(tmp_path: Path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".aws").mkdir()
    (home / ".netrc").write_text("machine x password y")
    project = home / "code" / "app"
    project.mkdir(parents=True)
    argv = sandbox.bwrap_argv("ls", project, home=home, network=True)
    joined = " ".join(argv)
    assert f"--tmpfs {home / '.ssh'}" in joined and f"--tmpfs {home / '.aws'}" in joined
    assert f"--ro-bind /dev/null {home / '.netrc'}" in joined
    # hiding happens before the project bind, so the project stays visible and writable
    assert joined.index(".ssh") < joined.index(f"--bind {project.resolve()}")


def test_network_can_be_cut(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OGACODE_SANDBOX_NET", "off")
    assert "--unshare-net" in sandbox.bwrap_argv("ls", tmp_path, home=tmp_path / "h")


def test_bash_tool_runs_commands_through_bwrap(monkeypatch, tmp_path: Path):
    _pretend(monkeypatch, "Linux", bwrap_ok=True)
    seen = {}

    def fake_run(run_cmd, shell, **kw):
        seen.update(cmd=run_cmd, shell=shell)
        return subprocess.CompletedProcess(run_cmd, 0, stdout="hello\n", stderr="")

    monkeypatch.setattr("ogacode.tools.bash_exec.subprocess.run", fake_run)
    result = BashExecTool(tmp_path).execute(cmd="echo hello")
    assert result.success and result.output == "hello"
    assert seen["shell"] is False and seen["cmd"][0] == "bwrap" and seen["cmd"][-1] == "echo hello"


def test_falls_back_safely_when_the_sandbox_cannot_start(monkeypatch, tmp_path: Path):
    _pretend(monkeypatch, "Linux", bwrap_ok=True)
    calls = []

    def fake_run(run_cmd, shell, **kw):
        calls.append(run_cmd)
        if isinstance(run_cmd, list) and run_cmd[0] == "bwrap":
            return subprocess.CompletedProcess(run_cmd, 1, stdout="",
                                               stderr="bwrap: No permissions to creating new namespace")
        return subprocess.CompletedProcess(run_cmd, 0, stdout="hi\n", stderr="")

    monkeypatch.setattr("ogacode.tools.bash_exec.subprocess.run", fake_run)
    first = BashExecTool(tmp_path).execute(cmd="echo hi")
    assert first.success and "sandbox unavailable here" in first.output
    assert sandbox.select_backend() == "guard"            # remembered for the rest of the session
    BashExecTool(tmp_path).execute(cmd="echo again")
    assert calls[-1] == "echo again"


def test_a_failing_command_is_not_mistaken_for_a_sandbox_failure(monkeypatch, tmp_path: Path):
    _pretend(monkeypatch, "Linux", bwrap_ok=True)
    monkeypatch.setattr("ogacode.tools.bash_exec.subprocess.run",
                        lambda run_cmd, shell, **kw: subprocess.CompletedProcess(
                            run_cmd, 1, stdout="", stderr="E   assert 5 == 6"))
    result = BashExecTool(tmp_path).execute(cmd="pytest -q")
    assert not result.success and sandbox.select_backend() == "bwrap"


def test_blocklist_still_applies_inside_the_sandbox(monkeypatch, tmp_path: Path):
    _pretend(monkeypatch, "Linux", bwrap_ok=True)
    assert "blocked" in BashExecTool(tmp_path).execute(cmd="rm -rf /").error


@pytest.mark.skipif(not shutil.which("bwrap") or not sandbox._bwrap_works(),
                    reason="bubblewrap not usable on this machine")
def test_real_bwrap_blocks_writes_outside_the_project(tmp_path: Path):
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "outside.txt"
    ok = subprocess.run(sandbox.bwrap_argv(f"echo x > inside.txt && echo y > {outside}", project),
                        capture_output=True, text=True)
    assert (project / "inside.txt").exists()
    assert not outside.exists() and ok.returncode != 0
