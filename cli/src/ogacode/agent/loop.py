import json
import re
import platform
from dataclasses import dataclass, field
from pathlib import Path

from ogacode.agent.events import (
    CORRECTION, ESCALATE, NARRATIVE, POST_TOOL, PRE_TOOL, PROVIDER, STOP, SUPERVISOR, THINKING,
    EventBus,
)
from ogacode.agent.supervisor import review as supervisor_review
from ogacode import memory as project_memory
from ogacode import rag as code_rag
from ogacode.agent.context import compact_for_model
from ogacode.agent.design import format_decisions, money_safety_issue, parse_decisions
from ogacode.providers.router import AllProvidersFailedError, call_llm
from ogacode.tools.bash_exec import BashExecTool
from ogacode.tools.base import Tool, ToolResult
from ogacode.tools.file_edit import FileEditTool
from ogacode.tools.ripgrep_search import RipgrepSearchTool
from ogacode.tools.test_runner import TestRunnerTool
from ogacode.tools.git_ops import GitOpsTool
from ogacode.tools.web_search import WebSearchTool
from ogacode.tracer import Tracer

_OS = platform.system()

if _OS == "Windows":
    _SHELL_NOTE = (
        "Shell is PowerShell 5. Chain commands with ; (not &&). "
        "Use Get-ChildItem, Get-Content, Remove-Item (not ls, cat, rm)."
    )
    _READ_MANY = 'bash("Get-ChildItem src; Get-Content src\\\\models.py; Get-Content src\\\\routes.py")'
else:
    _SHELL_NOTE = "Shell is bash. Chain commands with && or ;."
    _READ_MANY = 'bash("ls src && cat src/models.py src/routes.py")'

_SYSTEM = f"""\
You are Genja, an agentic coding assistant. You work inside the user's project: you read code,
edit files, run commands and tests, and keep going until the task is verifiably done.

ENVIRONMENT
OS: {_OS}. {_SHELL_NOTE}
Many users are on metered mobile data and unreliable power. Be efficient with steps and output,
but never trade correctness for speed: a wrong answer wastes more of their data than an extra step.

HOW TO WORK
1. Understand first. Look at the project structure and read the files the task touches before
   changing anything. Read several files in one call where you can, for example:
   {_READ_MANY}
2. Plan briefly. For tasks with several parts, state the parts in one or two lines, then build
   them one at a time.
3. Build and check each part before moving on. Make the edits for that part, then run the
   smallest check that proves it works (run the file, a test, an import). Fix it before starting
   the next part. Only wire parts together once each one works on its own.
4. Finish with a final check of the whole task.

Take as many steps as the task genuinely needs. Small fixes usually take a handful; a full app
can take dozens. If you notice you are repeating the same action or going in circles, stop,
explain to yourself what is blocking you, and change approach.

EDITING FILES
- Read a file before editing it. Re-read it if you edited it earlier, since your copy is stale.
- If a read ends with "[N more chars — call read with offset=X]", read again from that offset.
- Change existing files with file_edit action='edit' (old_string/new_string). old_string must be
  unique in the file, so include enough surrounding lines.
- Create new files with file_edit action='create'. Never 'create' over an existing file to make
  a small change.
- Never write files through bash (no echo >, Set-Content, Out-File, or Python open() calls).
  bash is for running things: tests, scripts, package installs, git.
- Do not create or read binary files (images, fonts, compiled output). Use CSS or SVG for graphics.
- Installing a new dependency the task needs is fine. Do not reinstall Genja itself.

FIXING BUGS
- Reproduce or locate the failure first, find the root cause, then make the smallest correct fix.
- After fixing, rerun whatever showed the bug and confirm it is gone.
- If you have tried three genuinely different approaches and it still fails, stop and ask for help.

VERIFYING (never claim success you have not seen)
- Before running a check, decide what output proves success, and pass it as bash's `expect`
  parameter when a fixed string can prove it.
- An empty output, an error, a usage message or "it didn't crash" is not proof.
- Static pages (HTML/CSS/JS with no build step): confirm the files exist and contain what you
  intended. Do not start servers or open browsers.

DESIGN CHOICES
- Start simple: one app, one database. Add caches, queues, extra servers or separate services only
  when the task actually needs them.
- Data with relationships, or money/tickets/stock that must always be exact: a SQL database
  (SQLite for local or single-user, Postgres for multi-user production). Self-contained records
  that just need to scale: a document store is fine.
- Add database indexes on the columns you look things up by, not on everything.
- If the task needs one of these choices and neither the user nor the project made it, pick the
  simplest option that fits and name it, with the reason, in your DONE message.

MONEY, TICKETS AND STOCK
- Every change is atomic (a transaction, or one conditional UPDATE ... WHERE balance >= amount).
- Enforce the rules in the data itself: no negative balances, no seat sold twice.
- Payment callbacks/webhooks must be idempotent: the same event arriving twice pays once.
- Write a test that runs two operations at the same time (threads or asyncio.gather) and proves
  the rule holds. This bug never shows up when only one person is clicking.

FINISHING
- When the task is complete and verified, your final message must start with:
  DONE: <one short plain sentence saying what you built or fixed>
- If you truly need a decision or information only the user has, your message must start with:
  HELP: <one clear question>
- Otherwise keep working with tool calls. Do not end with plain text that has neither prefix.
"""


_MAX_FAILED_TEST_RUNS = 6
_MAX_PLAIN_TEXT_NUDGES = 2
_MAX_IDENTICAL_CALLS = 3
_PYTEST_FAILED = re.compile(r"\b\d+ (failed|errors?)\b")


def _failure_content(result: ToolResult) -> str:
    """The model needs the command's output (e.g. pytest's assertion details) to fix anything,
    not just the exit code."""
    output = (result.output or "").strip()
    error = (result.error or "").strip()
    if output and output not in error:
        return f"ERROR: {error}\n\nOUTPUT:\n{output}"
    return f"ERROR: {error or output}"

_PLAN_SYSTEM = """\
You are a senior software architect. Given a coding task, output a structured execution plan as JSON.

The plan must have:
1. COMPONENTS — 2-5 independent building blocks (database, API, UI, tests, etc.)
2. STEPS — 5-12 sequential actions, one per file or function created or modified
3. Each step references its component, names exact files, and includes a runnable verification command

JSON format (reply with ONLY this, no markdown, no explanation):
{
  "summary": "one sentence describing the end result",
  "components": [
    {
      "name": "Component Name",
      "files": ["path/to/file.py"],
      "dependencies": ["Other Component"],
      "description": "what this component does"
    }
  ],
  "steps": [
    {
      "number": 1,
      "component": "Component Name",
      "action": "Create models.py with User and Transaction SQLAlchemy classes",
      "files": ["models.py"],
      "verification": "python -c 'from models import User; print(User.__tablename__)'"
    }
  ],
  "decisions": [
    {
      "question": "Which database?",
      "options": ["SQLite (one file, zero setup)", "Postgres (multi-user production)"],
      "recommended": "SQLite (one file, zero setup)",
      "why": "Single-user prototype; can move to Postgres later"
    }
  ]
}

Rules:
- Steps are ordered: understand existing code -> create files -> wire together -> test
- Files must be specific (models.py, not 'the model file')
- Verification must be a runnable command (pytest, python -c, curl, npm test, etc.)
- Components build on each other — list their dependencies

DECISIONS: list the architecture choices that matter and that NEITHER the task NOR the project
notes already settle: database, data storage, cache, background queue, one app vs several
services, auth approach, hosting. 2-3 short options each with the trade-off in a few words, one
recommended (the simplest that fits). Skip trivial choices (naming, folder layout, libraries
with an obvious default). Use [] when nothing needs deciding. Never decide these silently.

If PROJECT NOTES are given, they come from actually looking at the project: plan around the real
files, follow the existing patterns, and use the project's real test command for verification.
If the notes say the project is empty, plan it from scratch.
"""


@dataclass
class AgentResult:
    success: bool
    summary: str
    error: str = ""
    steps_taken: int = 0
    files_written: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)  # tokens, data and estimated cost of this run


@dataclass
class PlanComponent:
    name: str
    files: list[str]
    dependencies: list[str]
    description: str


@dataclass
class PlanStepDetail:
    action: str
    files: list[str]
    verification: str


@dataclass
class Plan:
    steps: list[str]
    summary: str
    components: list[PlanComponent] = field(default_factory=list)
    step_details: list[PlanStepDetail] = field(default_factory=list)
    is_default: bool = False
    notes: str = ""  # findings from the read-only exploration that preceded the plan
    usage: dict = field(default_factory=dict)  # what exploring + planning cost
    decisions: list = field(default_factory=list)  # design.Decision items the user should settle


def _make_tools(cwd: Path) -> list[Tool]:
    return [FileEditTool(cwd), BashExecTool(cwd), RipgrepSearchTool(cwd),
            TestRunnerTool(cwd), WebSearchTool(), GitOpsTool(cwd)]


def _get_default_plan(task: str) -> Plan:
    return Plan(
        steps=[
            "Read and understand the relevant files in the project",
            "Implement the requested changes step by step",
            "Test each change before moving to the next",
            "Verify the full result works correctly",
        ],
        summary=f"Complete: {task[:100]}",
        is_default=True,
    )


async def create_plan(task: str, cwd: Path | None = None) -> Plan:
    """Plan the task and attach what planning cost (exploration included)."""
    from ogacode.usage import metering
    with metering() as meter:
        plan = await _create_plan(task, cwd)
    plan.usage = meter.to_dict()
    return plan


async def _create_plan(task: str, cwd: Path | None = None) -> Plan:
    """Break the task into components and steps. With a project directory, look around first
    (read-only) so the plan names real files and the real test command instead of guessing."""
    notes = ""
    if cwd is not None:
        try:
            from ogacode.agent.explore import explore
            notes = await explore(task, cwd)
        except Exception:
            notes = ""
    user = f"Task: {task}"
    if notes:
        user = f"PROJECT NOTES (from read-only exploration):\n{notes}\n\n{user}"
    resp = await call_llm([
        {"role": "system", "content": _PLAN_SYSTEM},
        {"role": "user", "content": user},
    ])
    raw = (resp["choices"][0]["message"].get("content") or "{}").strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(raw)
        components = [
            PlanComponent(
                name=c.get("name", ""),
                files=c.get("files", []),
                dependencies=c.get("dependencies", []),
                description=c.get("description", ""),
            )
            for c in data.get("components", [])
        ]
        raw_steps = data.get("steps", [])
        step_details = [
            PlanStepDetail(
                action=s.get("action", str(s)) if isinstance(s, dict) else str(s),
                files=s.get("files", []) if isinstance(s, dict) else [],
                verification=s.get("verification", "") if isinstance(s, dict) else "",
            )
            for s in raw_steps
        ]
        steps = [sd.action for sd in step_details] or [task]
        return Plan(
            steps=steps,
            summary=data.get("summary", task),
            components=components,
            step_details=step_details,
            notes=notes,
            decisions=parse_decisions(data.get("decisions")),
        )
    except json.JSONDecodeError:
        fallback = _get_default_plan(task)
        fallback.notes = notes
        return fallback


async def create_plan_with_fallback(task: str, cwd: Path | None = None) -> Plan:
    """Always returns a plan — falls back to generic steps if LLM call fails."""
    try:
        return await create_plan(task, cwd)
    except Exception:
        return _get_default_plan(task)


def _format_plan(plan: Plan) -> str:
    """The approved plan and what exploration found, so the build phase follows the plan
    and doesn't re-read files it already knows about."""
    lines = ["=== APPROVED PLAN (follow it; adjust only if reality differs) ===", plan.summary]
    details = plan.step_details or [PlanStepDetail(action=s, files=[], verification="") for s in plan.steps]
    for n, step in enumerate(details, 1):
        extra = f" [files: {', '.join(step.files)}]" if step.files else ""
        check = f" -> verify: {step.verification}" if step.verification else ""
        lines.append(f"{n}. {step.action}{extra}{check}")
    if plan.decisions:
        lines += ["", format_decisions(plan.decisions)]
    if plan.notes:
        lines += ["", "PROJECT NOTES (already explored — no need to re-read for these facts):", plan.notes]
    lines.append("=== END PLAN ===")
    return "\n".join(lines)


async def agent_loop(task: str, cwd: Path, **kwargs) -> AgentResult:
    """Run the agent and attach what it cost: tokens, bytes over the network, estimated USD."""
    from ogacode.usage import metering
    with metering() as meter:
        result = await _agent_loop(task, cwd, **kwargs)
    result.usage = meter.to_dict()
    return result


async def _agent_loop(
    task: str,
    cwd: Path,
    *,
    bus: EventBus | None = None,
    offline: bool = False,
    use_supervisor: bool = True,
    max_iterations: int = 200,
    plan_steps: list[str] | None = None,
    transcript: list[dict] | None = None,
    plan: Plan | None = None,
) -> AgentResult:
    """
    Plan -> Act -> Observe -> Correct loop.
    Escalates after 2 consecutive tool failures.
    Supervisor does a quality pass before returning DONE.
    All side-effects (logging, UI, permissions) are handled by listeners on the bus.
    """
    if bus is None:
        bus = EventBus()

    tracer = Tracer(task, cwd)
    if plan is not None and not plan_steps:
        plan_steps = plan.steps
    if plan_steps:
        tracer.set_plan(plan_steps)
    tracer.attach(bus)

    if offline:
        from ogacode.queue import enqueue
        task_id = enqueue(task, cwd)
        return AgentResult(
            success=False,
            summary=f"Queued offline (id={task_id}). Run [bold]ogacode flush[/] when back online.",
        )

    tools = _make_tools(cwd)
    schemas = [t.to_openai_schema() for t in tools]
    tool_map = {t.name: t for t in tools}

    mem_snippet = project_memory.get_context_snippet(cwd)

    # Optional RAG: inject top-5 relevant code chunks when Ollama is available.
    # The entire block is fire-and-forget — any failure leaves the agent unaffected.
    rag_context = ""
    try:
        if code_rag.is_available():
            code_rag.index_project(cwd)           # no-op if files unchanged
            snippets = code_rag.search(cwd, task)  # returns [] if index empty
            if snippets:
                rag_context = (
                    "=== RELEVANT CODE (semantic search over your project) ===\n"
                    + "\n---\n".join(snippets)
                    + "\n=== END ==="
                )
    except Exception:
        pass

    # System message stays static (rules, OS, tool schemas).
    # All dynamic per-task context goes in the user message so it's always seen fresh.
    # Order: RAG snippets → project memory → task (task last = strongest attention position).
    user_parts: list[str] = []
    if rag_context:
        user_parts.append(rag_context)
    if mem_snippet:
        user_parts.append(mem_snippet)
    if plan is not None:
        user_parts.append(_format_plan(plan))
    user_parts.append(f"Task: {task}\nProject directory: {cwd}")

    messages: list[dict] = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    if transcript is not None:
        transcript.clear()
        messages = transcript
        messages.extend([
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ])

    consecutive_failures = 0
    failed_test_runs = 0
    money_checked = False
    plain_text_nudges = 0
    repeat_counts: dict[str, int] = {}
    files_written: list[str] = []

    for i in range(max_iterations):
        bus.emit(THINKING, step=i + 1)

        try:
            # The model gets a compacted copy; `messages` keeps the full history for
            # checkpoints and training traces.
            response = await call_llm(
                compact_for_model(messages), tools=schemas,
                on_provider=lambda p: bus.emit(PROVIDER, name=p),
            )
        except AllProvidersFailedError as exc:
            result = AgentResult(success=False, summary="All LLM providers failed.", error=str(exc))
            bus.emit(STOP, success=False, summary=result.summary, steps=i + 1, files=files_written)
            return result

        msg = response["choices"][0]["message"]
        messages.append(msg)

        if not msg.get("tool_calls"):
            content = (msg.get("content") or "").strip()

            # Emit narrative text so the sidebar can render agent reasoning bubbles
            if content and not content.upper().startswith(("DONE:", "HELP:")):
                bus.emit(NARRATIVE, text=content)

            if content.upper().startswith("DONE:"):
                summary = content[5:].strip().split("\n\n")[0].strip()
                if not money_checked:
                    money_checked = True
                    issue = money_safety_issue(files_written, cwd)
                    if issue:
                        bus.emit(CORRECTION, msg="Money safety check: adding a concurrency test...")
                        messages.append({"role": "user", "content": f"Not done yet. {issue}"})
                        continue
                if use_supervisor and files_written:
                    bus.emit(SUPERVISOR, msg="Supervisor reviewing work...")
                    approved, issue = await supervisor_review(task, summary, files_written)
                    if not approved:
                        bus.emit(CORRECTION, msg=f"Supervisor: {issue} — fixing...")
                        messages.append({"role": "user", "content": f"Not quite done. Issue: {issue}. Please fix it."})
                        consecutive_failures = 0
                        continue
                bus.emit(STOP, success=True, summary=summary, steps=i + 1, files=files_written)
                try:
                    project_memory.log_task(cwd, task, summary, files_written)
                except Exception:
                    pass  # memory write failure must never crash the agent
                return AgentResult(success=True, summary=summary,
                                   steps_taken=i + 1, files_written=files_written)

            if content.upper().startswith("HELP:"):
                ask = content[5:].strip()
                bus.emit(ESCALATE, msg=ask)
                bus.emit(STOP, success=False, summary=f"Needs your input: {ask}", steps=i + 1, files=files_written)
                return AgentResult(success=False, summary=f"Needs your input: {ask}",
                                   steps_taken=i + 1)

            # Plain text with no tool call and no DONE/HELP is usually the model narrating
            # ("I'll now write the file") rather than finishing. Nudge it to act.
            if plain_text_nudges < _MAX_PLAIN_TEXT_NUDGES:
                plain_text_nudges += 1
                messages.append({"role": "user", "content": (
                    "Keep going: call a tool to do the next step. If the task is finished and "
                    "verified, reply starting with DONE:. If you need the user, reply starting with HELP:.")})
                continue
            bus.emit(STOP, success=False, summary=content[:200], steps=i + 1, files=files_written)
            return AgentResult(success=False, summary=content[:200],
                               error="Stopped without DONE or HELP.",
                               steps_taken=i + 1, files_written=files_written)

        tool_results: list[dict] = []
        for tc in msg["tool_calls"]:
            fn_name = tc["function"]["name"]
            try:
                kwargs = json.loads(tc["function"].get("arguments", "{}"))
            except json.JSONDecodeError:
                kwargs = {}

            tool = tool_map.get(fn_name)
            if not tool:
                result_tr: ToolResult = ToolResult(success=False, output="", error=f"Unknown tool: {fn_name}")
                _diff_data = None
            else:
                # Suppress large string args from the event log
                skip = {"content", "old_string", "new_string"}
                log_args = {k: v for k, v in kwargs.items() if k not in skip}
                if "old_string" in kwargs:
                    log_args["edit"] = f"{len(kwargs['old_string'])}→{len(kwargs.get('new_string',''))} chars"

                # Capture file content before editing so we can produce a diff
                _before = ""
                if fn_name == "file_edit" and kwargs.get("path"):
                    try:
                        _before = Path(kwargs["path"]).read_text(errors="replace")
                    except OSError:
                        _before = ""

                bus.emit(PRE_TOOL, tool=fn_name, args=log_args)
                try:
                    result_tr = tool.execute(**kwargs)
                except TypeError as exc:
                    result_tr = ToolResult(success=False, output="",
                                           error=f"Bad tool call — missing required argument: {exc}")
                except Exception as exc:
                    result_tr = ToolResult(success=False, output="", error=f"Tool error: {exc}")
                if fn_name == "file_edit" and result_tr.success and kwargs.get("action") in ("create", "edit"):
                    p = kwargs.get("path", "")
                    if p and p not in files_written:
                        files_written.append(p)

                # Compute unified diff for the sidebar file strip
                _diff_data = None
                if fn_name == "file_edit" and result_tr.success and kwargs.get("path"):
                    import difflib as _dl
                    try:
                        _after = Path(kwargs["path"]).read_text(errors="replace")
                        _patch = list(_dl.unified_diff(
                            _before.splitlines(keepends=True),
                            _after.splitlines(keepends=True),
                            n=3,
                        ))
                        _added   = sum(1 for l in _patch if l.startswith("+") and not l.startswith("+++"))
                        _removed = sum(1 for l in _patch if l.startswith("-") and not l.startswith("---"))
                        _diff_data = {
                            "stat": f"+{_added} -{_removed}",
                            "is_new": not bool(_before),
                            "patch": "".join(_patch)[:8000],
                        }
                    except OSError:
                        pass

            bus.emit(POST_TOOL, tool=fn_name, success=result_tr.success,
                     output=result_tr.output[:500], error=result_tr.error,
                     diff=_diff_data)

            # A failing test run is feedback, not a broken tool: it must not end the fix loop.
            # Separate, larger budget so an agent that can't fix the code still stops eventually.
            is_test_run = fn_name == "test_runner" or (
                fn_name == "bash" and "pytest" in str(kwargs.get("cmd", "")))
            # On Windows, `a && b` is rewritten to `a; b`, so a failing pytest can still exit 0.
            if is_test_run and result_tr.success and _PYTEST_FAILED.search(result_tr.output or ""):
                result_tr = ToolResult(success=False, output=result_tr.output, error="Some tests failed.")

            call_sig = f"{fn_name}:{json.dumps(kwargs, sort_keys=True)}"
            repeat_counts[call_sig] = repeat_counts.get(call_sig, 0) + 1
            if repeat_counts[call_sig] >= _MAX_IDENTICAL_CALLS:
                failed = AgentResult(
                    success=False,
                    summary=f"Stopped: ran the same {fn_name} call {repeat_counts[call_sig]} times without progress.",
                    error=result_tr.error,
                    steps_taken=i + 1,
                    files_written=files_written,
                )
                bus.emit(STOP, success=False, summary=failed.summary, steps=i + 1, files=files_written)
                return failed

            if result_tr.success:
                consecutive_failures = 0
            elif is_test_run:
                failed_test_runs += 1
                if failed_test_runs >= _MAX_FAILED_TEST_RUNS:
                    failed = AgentResult(
                        success=False,
                        summary=f"Tests still failing after {failed_test_runs} attempts.",
                        error=result_tr.error,
                        steps_taken=i + 1,
                        files_written=files_written,
                    )
                    bus.emit(STOP, success=False, summary=failed.summary, steps=i + 1, files=files_written)
                    return failed
            else:
                consecutive_failures += 1
                err_preview = (result_tr.error or "no output")[:120]
                bus.emit(CORRECTION, msg=f"Tool failed ({err_preview}) — asking LLM to correct")
                if consecutive_failures >= 2:
                    failed = AgentResult(
                        success=False,
                        summary=f"Stuck after 2 failed attempts: {result_tr.error}",
                        error=result_tr.error,
                        steps_taken=i + 1,
                        files_written=files_written,
                    )
                    bus.emit(STOP, success=False, summary=failed.summary, steps=i + 1, files=files_written)
                    return failed

            tool_results.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result_tr.output if result_tr.success else _failure_content(result_tr),
            })

        messages.extend(tool_results)

    final = AgentResult(
        success=False,
        summary=f"Hit the {max_iterations}-step limit without completing.",
        steps_taken=max_iterations,
        files_written=files_written,
    )
    bus.emit(STOP, success=False, summary=final.summary, steps=max_iterations, files=files_written)
    return final
