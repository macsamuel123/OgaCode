"""Plan-then-build: read-only exploration, plans built from it, and the plan reaching the agent."""
import asyncio
import json
from pathlib import Path

import pytest

from ogacode.agent import explore as explore_mod
from ogacode.agent import loop as loop_mod
from ogacode.agent.explore import LookShellTool, explore, is_read_only_command


@pytest.mark.parametrize("cmd", [
    "ls", "ls -la src", "cat main.py", "cat main.py | head -20", "git status", "git log --oneline -5",
    "Get-ChildItem src", "python --version", "find . -name '*.py'",
])
def test_looking_commands_are_allowed(cmd):
    assert is_read_only_command(cmd)


@pytest.mark.parametrize("cmd", [
    "rm -rf .", "echo hi > a.txt", "cat a >> b", "git commit -m x", "git push", "python script.py",
    "pip install requests", "ls; rm main.py", "ls && del main.py", "cat $(whoami)", "Remove-Item x",
    "Set-Content a.txt hi", "mv a b", "", "npm install",
])
def test_changing_commands_are_refused(cmd):
    assert not is_read_only_command(cmd)


def test_look_tool_never_runs_a_refused_command(tmp_path: Path):
    target = tmp_path / "keep.txt"
    target.write_text("important")
    result = LookShellTool(tmp_path).execute(cmd="rm keep.txt")
    assert not result.success and "read-only" in result.error
    assert target.read_text() == "important"


def _tool_call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _reply(message: dict) -> dict:
    return {"choices": [{"message": {"role": "assistant", **message}}]}


def test_explore_reads_files_refuses_writes_and_returns_notes(tmp_path: Path, monkeypatch):
    (tmp_path / "app.py").write_text("def handler():\n    return 'ok'\n")
    seen_tool_results: list[str] = []

    async def fake_llm(messages, tools=None, **_):
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        if not tool_msgs:
            return _reply({"content": None, "tool_calls": [
                _tool_call("read_file", {"path": "app.py"}, "a"),
                _tool_call("look", {"cmd": "rm app.py"}, "b"),
                _tool_call("file_edit", {"action": "create", "path": "x.py"}, "c"),
            ]})
        seen_tool_results.extend(m["content"] for m in tool_msgs)
        return _reply({"content": "NOTES: app.py has handler(); no tests yet."})

    monkeypatch.setattr(explore_mod, "call_llm", fake_llm)
    notes = asyncio.run(explore("add a test for handler", tmp_path))

    assert notes == "app.py has handler(); no tests yet."
    assert (tmp_path / "app.py").exists() and not (tmp_path / "x.py").exists()
    assert any("def handler" in r for r in seen_tool_results)
    assert any("read-only" in r for r in seen_tool_results)
    assert any("Not available in planning mode: file_edit" in r for r in seen_tool_results)


def test_explore_forces_notes_on_the_last_round(tmp_path: Path, monkeypatch):
    calls: list[bool] = []

    async def endless_looker(messages, tools=None, **_):
        calls.append(tools is None)
        if tools is None:
            return _reply({"content": "NOTES: ran out of rounds"})
        return _reply({"content": None, "tool_calls": [_tool_call("look", {"cmd": "ls"})]})

    monkeypatch.setattr(explore_mod, "call_llm", endless_looker)
    assert asyncio.run(explore("anything", tmp_path, max_steps=3)) == "ran out of rounds"
    assert calls == [False, False, True]


def test_create_plan_uses_exploration_notes(tmp_path: Path, monkeypatch):
    async def fake_explore(task, cwd, max_steps=8):
        return "uses FastAPI in api/main.py; tests run with pytest"

    planner_inputs: list[str] = []

    async def fake_planner(messages, tools=None, **_):
        planner_inputs.append(messages[-1]["content"])
        return _reply({"content": json.dumps({
            "summary": "Add /health", "components": [],
            "steps": [{"number": 1, "action": "Add /health route", "files": ["api/main.py"],
                       "verification": "pytest -q"}],
        })})

    monkeypatch.setattr(explore_mod, "explore", fake_explore)
    monkeypatch.setattr(loop_mod, "call_llm", fake_planner)
    plan = asyncio.run(loop_mod.create_plan("add a health endpoint", tmp_path))

    assert "PROJECT NOTES" in planner_inputs[0] and "api/main.py" in planner_inputs[0]
    assert plan.notes.startswith("uses FastAPI")
    assert plan.step_details[0].files == ["api/main.py"]


def test_create_plan_without_cwd_does_not_explore(monkeypatch):
    async def must_not_run(*a, **k):
        raise AssertionError("explored without a project directory")

    async def fake_planner(messages, tools=None, **_):
        return _reply({"content": json.dumps({"summary": "s", "steps": ["one"]})})

    monkeypatch.setattr(explore_mod, "explore", must_not_run)
    monkeypatch.setattr(loop_mod, "call_llm", fake_planner)
    plan = asyncio.run(loop_mod.create_plan("task"))
    assert plan.steps == ["one"] and plan.notes == ""


def test_approved_plan_reaches_the_build_agent(tmp_path: Path, monkeypatch):
    first_user_message: list[str] = []

    async def fake_agent_llm(messages, tools=None, **_):
        if not first_user_message:
            first_user_message.append(messages[1]["content"])
        return _reply({"content": "DONE: nothing to do"})

    monkeypatch.setattr(loop_mod, "call_llm", fake_agent_llm)
    plan = loop_mod.Plan(
        steps=["Add /health route"], summary="Add a health endpoint",
        step_details=[loop_mod.PlanStepDetail(action="Add /health route", files=["api/main.py"],
                                              verification="pytest -q")],
        notes="FastAPI app lives in api/main.py",
    )
    asyncio.run(loop_mod.agent_loop("add a health endpoint", tmp_path, use_supervisor=False, plan=plan))

    msg = first_user_message[0]
    assert "APPROVED PLAN" in msg
    assert "1. Add /health route [files: api/main.py] -> verify: pytest -q" in msg
    assert "FastAPI app lives in api/main.py" in msg
    assert msg.index("APPROVED PLAN") < msg.index("Task: add a health endpoint")
