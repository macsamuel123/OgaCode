"""
Context compaction: what the model sees each step, kept small.

Without this, every step resends the whole history and cost grows with every step.
Two layers, cheapest first:

1. Hide old tool outputs. File reads and command output are most of the bulk; only the
   newest few are kept whole, older ones shrink to a one-line stub (pass/fail survives).
   Hiding happens in batches so the start of the conversation stays byte-identical between
   steps, which keeps provider-side prompt caching working.
2. If still over budget, replace the middle of the conversation with a work log, keeping
   the system prompt, the task (and plan), and the latest steps whole.

Only the copy sent to the model is compacted; the caller's full history is never modified.
"""
import json
import os

DEFAULT_BUDGET_TOKENS = 32_000
KEEP_RECENT_TOOL_RESULTS = 6
MASK_BATCH = 4
_STUB_HEAD_CHARS = 160


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "")) or default
    except ValueError:
        return default


def estimate_tokens(messages: list[dict]) -> int:
    """Rough count (~4 characters per token); good enough to decide when to compact."""
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 4


def _first_line(text: str) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:_STUB_HEAD_CHARS]


def _stub(content: str) -> str:
    return (f"[older output hidden to save data ({len(content):,} chars). First line: "
            f"{_first_line(content)!r}. Re-run the command or re-read the file if you need it.]")


def mask_old_tool_results(messages: list[dict], keep_recent: int = KEEP_RECENT_TOOL_RESULTS,
                          batch: int = MASK_BATCH) -> list[dict]:
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    hide = max(0, (len(tool_idx) - keep_recent) // batch * batch)
    if not hide:
        return list(messages)
    hidden = set(tool_idx[:hide])
    out = []
    for i, m in enumerate(messages):
        if i in hidden and not str(m.get("content", "")).startswith("[older output hidden"):
            m = {**m, "content": _stub(str(m.get("content", "")))}
        out.append(m)
    return out


def _work_log(middle: list[dict]) -> str:
    results = {m.get("tool_call_id"): m for m in middle if m.get("role") == "tool"}
    lines = []
    for m in middle:
        if m.get("role") == "assistant":
            for call in m.get("tool_calls") or []:
                fn = call.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                brief = ", ".join(f"{k}={str(v)[:60]!r}" for k, v in args.items() if k != "content")
                res = results.get(call.get("id"), {})
                text = str(res.get("content", ""))
                status = "FAILED" if text.startswith("ERROR") else "ok"
                lines.append(f"- {fn.get('name')}({brief}) -> {status}: {_first_line(text)}")
            if m.get("content") and not m.get("tool_calls"):
                lines.append(f"- you said: {_first_line(m['content'])}")
        elif m.get("role") == "user":
            lines.append(f"- user/system note: {_first_line(m.get('content', ''))}")
    return "\n".join(lines) or "- (no actions)"


def _tail_start(messages: list[dict], head: int, tail_budget: int) -> int:
    """Earliest index after the head where the kept tail fits the budget and doesn't begin
    with a tool result (which would be orphaned from the call that produced it)."""
    start = len(messages)
    for i in range(len(messages) - 1, head - 1, -1):
        if estimate_tokens(messages[i:]) > tail_budget:
            break
        if messages[i].get("role") != "tool":
            start = i
    return start


def compact_for_model(messages: list[dict], budget_tokens: int | None = None) -> list[dict]:
    budget = budget_tokens or _env_int("OGACODE_CONTEXT_BUDGET", DEFAULT_BUDGET_TOKENS)
    view = mask_old_tool_results(messages)
    if estimate_tokens(view) <= budget or len(view) <= 4:
        return view

    head = 2 if len(view) > 1 and view[1].get("role") == "user" else 1  # system + task/plan
    start = _tail_start(view, head, budget // 2)
    if start <= head:
        return view
    if start >= len(view):  # even the last message alone is too big; keep the newest turn anyway
        start = max(head, max(i for i in range(len(view)) if view[i].get("role") != "tool"))
        if start <= head:
            return view
    summary = {"role": "user", "content": (
        "=== EARLIER STEPS (summarized to save data; full outputs removed) ===\n"
        f"{_work_log(view[head:start])}\n=== END EARLIER STEPS ===")}
    return view[:head] + [summary] + view[start:]
