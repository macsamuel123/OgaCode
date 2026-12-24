"""
Step 2: run Genja's own agent loop on every task with the teacher model,
run the task's tests, and keep only the runs whose tests pass.

Each kept run is saved as one training example in OpenAI chat format
(messages + tools), ready for fine-tuning a Qwen model later.

Usage: python training/generate.py [--tasks training/data/tasks.jsonl] [--limit 10]
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "cli" / "src"))


def _point_cli_at_teacher() -> None:
    """The CLI router speaks OpenAI format, so it can call the teacher directly with no server."""
    base = os.environ.get("TEACHER_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    os.environ["OGACODE_SERVER_URL"] = base.removesuffix("/v1")
    os.environ["OGACODE_TOKEN"] = os.environ["TEACHER_API_KEY"]
    os.environ["OGACODE_MODEL"] = os.environ.get("TEACHER_MODEL", "deepseek-chat")
    # Fast edit-test loops can reuse a stale .pyc when a rewrite has the same size in the same second.
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _tests_pass(workdir: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_solution.py"],
        cwd=workdir, capture_output=True, text=True, timeout=120,
    )
    return proc.returncode == 0, proc.stdout[-400:]


async def _run_one(task: dict, max_steps: int) -> dict:
    from ogacode.agent.loop import _make_tools, agent_loop

    with tempfile.TemporaryDirectory(prefix=f"genja-{task['id']}-") as tmp:
        workdir = Path(tmp)
        (workdir / "test_solution.py").write_text(task["test_code"])
        prompt = (f"{task['prompt']}\n\nWrite your solution in solution.py. "
                  "Tests are in test_solution.py; do not edit them. "
                  "Before saying DONE you must run the tests with test_runner "
                  "(pytest test_solution.py) and see them all pass. If any fail, read the "
                  "failure, fix solution.py and run them again.")
        transcript: list[dict] = []
        started = time.time()
        try:
            result = await agent_loop(prompt, workdir, use_supervisor=False,
                                      max_iterations=max_steps, transcript=transcript)
            agent_ok = result.success
        except Exception as exc:
            agent_ok, result = False, None
            print(f"    agent crashed: {exc}")
        # The test file is restored before grading so an agent can't pass by weakening the tests.
        (workdir / "test_solution.py").write_text(task["test_code"])
        passed, tail = _tests_pass(workdir) if (workdir / "solution.py").exists() else (False, "no solution.py")
        tools = [t.to_openai_schema() for t in _make_tools(workdir)]
        tools_used = [c["function"]["name"] for m in transcript if m.get("role") == "assistant"
                      for c in (m.get("tool_calls") or [])]
        return {
            "id": task["id"], "difficulty": task.get("difficulty"), "agent_ok": agent_ok,
            "tools_used": tools_used,
            "usage": result.usage if result else {},
            "agent_error": (result.error or result.summary)[:300] if result and not passed else "",
            "passed": passed, "steps": result.steps_taken if result else 0,
            "seconds": round(time.time() - started, 1), "test_tail": tail,
            "messages": transcript, "tools": tools,
        }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default=str(HERE / "data" / "tasks.jsonl"))
    ap.add_argument("--out", default=str(HERE / "data" / "traces.jsonl"))
    ap.add_argument("--log", default=str(HERE / "data" / "runs.jsonl"))
    ap.add_argument("--limit", type=int, default=0, help="only run the first N new tasks")
    ap.add_argument("--max-steps", type=int, default=60)
    ap.add_argument("--retry-failed", action="store_true",
                    help="rerun tasks whose latest run failed (passing ones are never redone)")
    args = ap.parse_args()

    _point_cli_at_teacher()
    tasks = [json.loads(l) for l in Path(args.tasks).read_text().splitlines() if l.strip()]
    log = Path(args.log)
    latest: dict[str, bool] = {}
    if log.exists():
        for line in log.read_text().splitlines():
            r = json.loads(line)
            latest[r["id"]] = r["passed"]
    if args.retry_failed:
        todo = [t for t in tasks if latest.get(t["id"]) is False]
    else:
        todo = [t for t in tasks if t["id"] not in latest]
    if args.limit:
        todo = todo[: args.limit]

    from ogacode.usage import Usage
    totals, passed_cost = Usage(), []
    kept = 0
    for i, task in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {task['id']} ({task.get('difficulty')}) {task['topic']}")
        run = asyncio.run(_run_one(task, args.max_steps))
        ran_tests = "test_runner" in run["tools_used"] or any(
            "pytest" in json.dumps(m.get("tool_calls") or "") for m in run["messages"])
        u = run["usage"] or {}
        if u:
            totals.merge(Usage(**{k: v for k, v in u.items() if k != "cost_usd"}))
            if run["passed"]:
                passed_cost.append(u.get("cost_usd", 0))
        print(f"    {'PASS' if run['passed'] else 'fail'} in {run['steps']} steps, {run['seconds']}s"
              f", {u.get('prompt_tokens', 0):,} in / {u.get('completion_tokens', 0):,} out tokens"
              f", ~${u.get('cost_usd', 0):.4f}"
              f"{'' if ran_tests else '  (never ran the tests)'}")
        if run["steps"] == 0 and run["agent_error"]:
            print(f"    model call failed: {run['agent_error']}")
            if i == 1:
                print("    Stopping: the model can't be reached, so every task would fail the same way.")
                break
        with log.open("a") as f:
            f.write(json.dumps({k: v for k, v in run.items() if k not in ("messages", "tools")}) + "\n")
        if run["passed"]:
            kept += 1
            with Path(args.out).open("a") as f:
                f.write(json.dumps({"id": run["id"], "messages": run["messages"], "tools": run["tools"]}) + "\n")
    print(f"kept {kept}/{len(todo)} passing runs -> {args.out}")
    if totals.calls:
        avg = sum(passed_cost) / len(passed_cost) if passed_cost else 0
        print(f"tokens: {totals.prompt_tokens:,} in ({totals.cached_tokens:,} cached) / "
              f"{totals.completion_tokens:,} out · est. ${totals.cost_usd:.4f} total"
              f" · ${avg:.4f} per passing task (prices: OGACODE_PRICE_IN/OUT/CACHED)")
        if totals.calls_without_usage:
            print(f"note: {totals.calls_without_usage} calls reported no token counts, so cost is an undercount")


if __name__ == "__main__":
    main()
