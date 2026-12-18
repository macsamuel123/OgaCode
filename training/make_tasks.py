"""
Step 1: turn each topic in topics.txt into a concrete coding task with a pytest file.

The teacher model writes both the task and its tests, so all training content
comes from the open-weight teacher. Tasks whose tests don't even parse are dropped.

Usage: python training/make_tasks.py [--per-topic 3] [--out training/data/tasks.jsonl]
"""
import argparse
import ast
import json
from pathlib import Path

from _llm import chat

HERE = Path(__file__).parent

_INSTRUCTIONS = """\
You design coding exercises for training an AI coding agent.
Topic: {topic}
Variation #{n}: make this one meaningfully different from other variations (different API, scenario or difficulty).

Write ONE self-contained Python task. Rules:
- The solution must live in a single file named solution.py.
- Standard library only. No network, no API keys, no real LLM calls. If the task involves an LLM,
  the tests must pass in a fake LLM (a function or class) as an argument.
- The task description must state every function/class name, signature and behaviour the tests rely on.
- Tests use pytest, import from solution, and are deterministic. 4 to 8 tests, including edge cases.
- Difficulty: one of easy, medium, hard.

Reply with ONLY a JSON object, no markdown:
{{"difficulty": "easy|medium|hard", "prompt": "<task description>", "test_code": "<full contents of test_solution.py>"}}
"""


def _parse(raw: str) -> tuple[dict | None, str]:
    """Return (task, "") or (None, reason). Tolerates code fences, chatter and raw newlines in strings."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None, "no JSON object in reply"
    try:
        task = json.loads(raw[start:end + 1], strict=False)
    except json.JSONDecodeError as exc:
        return None, f"bad JSON: {exc}"
    if not isinstance(task, dict) or not all(k in task for k in ("prompt", "test_code")):
        return None, "missing prompt or test_code"
    try:
        ast.parse(task["test_code"])
    except SyntaxError as exc:
        return None, f"test_code is not valid Python: {exc}"
    if "from solution import" not in task["test_code"] and "import solution" not in task["test_code"]:
        return None, "tests never import solution.py"
    task.setdefault("difficulty", "medium")
    return task, ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-topic", type=int, default=3)
    ap.add_argument("--out", default=str(HERE / "data" / "tasks.jsonl"))
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {json.loads(l)["id"] for l in out.read_text().splitlines()} if out.exists() else set()

    topics = [t.strip() for t in (HERE / "topics.txt").read_text().splitlines()
              if t.strip() and not t.startswith("#")]
    rejects = out.parent / "rejects.jsonl"
    made = skipped = failed = 0
    with out.open("a") as f:
        for ti, topic in enumerate(topics):
            for n in range(1, args.per_topic + 1):
                task_id = f"t{ti:03d}-v{n}"
                if task_id in done:
                    skipped += 1
                    continue
                task, reason = None, ""
                for _attempt in range(2):
                    raw = chat([{"role": "user", "content": _INSTRUCTIONS.format(topic=topic, n=n)}],
                               temperature=0.7)
                    task, reason = _parse(raw)
                    if task:
                        break
                if task is None:
                    failed += 1
                    print(f"  x {task_id}: dropped ({reason})")
                    with rejects.open("a") as rf:
                        rf.write(json.dumps({"id": task_id, "reason": reason, "raw": raw[:4000]}) + "\n")
                    continue
                task.update(id=task_id, topic=topic)
                f.write(json.dumps(task) + "\n")
                f.flush()
                made += 1
                print(f"  + {task_id} [{task['difficulty']}] {topic}")
    print(f"made {made}, already had {skipped}, dropped {failed} -> {out}")


if __name__ == "__main__":
    main()
