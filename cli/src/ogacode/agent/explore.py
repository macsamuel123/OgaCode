"""
Read-only exploration that runs before planning.

A plan written from the task text alone guesses at file names, frameworks and test
commands. Here the model first looks at the project with tools that cannot change
anything, then hands its findings to the planner.
"""
import json
import re
from pathlib import Path
from typing import Any

from ogacode.providers.router import call_llm
from ogacode.tools.base import Tool, ToolResult
from ogacode.tools.bash_exec import BashExecTool
from ogacode.tools.file_edit import FileEditTool
from ogacode.tools.ripgrep_search import RipgrepSearchTool

MAX_EXPLORE_STEPS = 8
MAX_NOTES_CHARS = 4000

# Commands that only look. Anything else, and any redirection, is refused.
_READ_ONLY_COMMANDS = {
    "ls", "dir", "cat", "type", "head", "tail", "wc", "find", "tree", "pwd", "file",
    "get-childitem", "get-content", "gci", "gc", "select-string", "where", "which",
    "git", "python", "py", "node", "npm", "pip",
}
_READ_ONLY_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch", "ls-files"},
    "python": {"--version", "-V"},
    "py": {"--version", "-V"},
    "node": {"--version", "-v"},
    "npm": {"--version", "-v", "ls", "list"},
    "pip": {"list", "show", "--version"},
}
_FORBIDDEN = re.compile(r"(>|`|\$\(|\brm\b|\bdel\b|remove-item|set-content|out-file|\bmv\b|\bcp\b)", re.I)
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\|")


def is_read_only_command(cmd: str) -> bool:
    """True only if every segment of the command is on the look-don't-touch list."""
    if not cmd.strip() or _FORBIDDEN.search(cmd):
        return False
    for segment in _SEGMENT_SPLIT.split(cmd):
        words = segment.strip().split()
        if not words:
            return False
        head = words[0].lower()
        if head not in _READ_ONLY_COMMANDS:
            return False
        allowed = _READ_ONLY_SUBCOMMANDS.get(head)
        if allowed is not None and (len(words) < 2 or words[1] not in allowed):
            return False
    return True


class ReadFileTool(Tool):
    name = "read_file"
    description = "Read a file in the project (8000 characters at a time; use offset for more)."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path relative to the project root"},
            "offset": {"type": "integer", "description": "Character offset to start from", "default": 0},
        },
        "required": ["path"],
    }

    def __init__(self, cwd: Path) -> None:
        self._files = FileEditTool(cwd)

    def execute(self, path: str = "", offset: int = 0, **_: Any) -> ToolResult:
        return self._files.execute(action="read", path=path, offset=offset)


class LookShellTool(Tool):
    name = "look"
    description = ("Run a read-only shell command to inspect the project, e.g. listing files, "
                   "`git status`, `git log`, `python --version`. Commands that change anything are refused.")
    parameters = {
        "type": "object",
        "properties": {"cmd": {"type": "string", "description": "Read-only shell command"}},
        "required": ["cmd"],
    }

    def __init__(self, cwd: Path) -> None:
        self._shell = BashExecTool(cwd)

    def execute(self, cmd: str = "", **_: Any) -> ToolResult:
        if not is_read_only_command(cmd):
            return ToolResult(success=False, output="",
                              error="Planning mode is read-only: that command could change something. "
                                    "Use read_file, ripgrep_search, or a listing command instead.")
        return self._shell.execute(cmd=cmd)


def read_only_tools(cwd: Path) -> list[Tool]:
    return [ReadFileTool(cwd), RipgrepSearchTool(cwd), LookShellTool(cwd)]


_EXPLORE_SYSTEM = """\
You are Genja in PLANNING MODE. You can look at the project but you cannot change anything.

Goal: understand just enough of the project to plan the task well. Look at the file layout,
open the files the task touches, find existing patterns to follow, and work out how the
project is run and tested. Use several tool calls at once where you can. Don't read files
the task doesn't need: every read costs the user data.

When you know enough (at most {max_steps} rounds), reply with no tool calls and start your
message with NOTES: then give, briefly:
- relevant files and what each does
- existing patterns or conventions to follow
- how to run and test the project
- anything that could go wrong
If the project is empty or new, say so in one line.
"""


async def explore(task: str, cwd: Path, max_steps: int = MAX_EXPLORE_STEPS) -> str:
    """Return the model's findings about the project, or "" if exploration fails."""
    tools = read_only_tools(cwd)
    tool_map = {t.name: t for t in tools}
    schemas = [t.to_openai_schema() for t in tools]
    messages: list[dict] = [
        {"role": "system", "content": _EXPLORE_SYSTEM.format(max_steps=max_steps)},
        {"role": "user", "content": f"Task to plan:\n{task}"},
    ]

    for step in range(max_steps):
        last_round = step == max_steps - 1
        if last_round:
            messages.append({"role": "user", "content": "Stop exploring now and reply with NOTES:."})
        resp = await call_llm(messages, tools=None if last_round else schemas)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            text = (msg.get("content") or "").strip()
            return text.removeprefix("NOTES:").strip()[:MAX_NOTES_CHARS]

        messages.append({"role": "assistant", "content": msg.get("content"), "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            tool = tool_map.get(name)
            if tool is None:
                result = ToolResult(success=False, output="", error=f"Not available in planning mode: {name}")
            else:
                result = tool.execute(**args)
            content = result.output if result.success else f"ERROR: {result.error}\n{result.output}".strip()
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content[:6000]})
    return ""
