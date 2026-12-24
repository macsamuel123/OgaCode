"""Context compaction: hide old outputs, summarize the middle, never break tool-call pairing."""
import asyncio
import json
from pathlib import Path

import httpx

from ogacode.agent.context import compact_for_model, estimate_tokens, mask_old_tool_results
from ogacode.providers import router


def _history(steps: int, output_size: int = 2000) -> list[dict]:
    msgs = [{"role": "system", "content": "rules"}, {"role": "user", "content": "Task: build it"}]
    for n in range(steps):
        msgs.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": f"c{n}", "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"cmd": f"step {n}"})}}]})
        body = ("ERROR: boom\n" if n % 5 == 4 else "ok line\n") + "x" * output_size
        msgs.append({"role": "tool", "tool_call_id": f"c{n}", "content": body})
    return msgs


def _assert_valid(view: list[dict]) -> None:
    """Every tool result must follow an assistant message that made that exact call."""
    open_calls: set[str] = set()
    for m in view:
        if m["role"] == "assistant":
            open_calls = {c["id"] for c in m.get("tool_calls") or []}
        elif m["role"] == "tool":
            assert m["tool_call_id"] in open_calls, f"orphaned tool result {m['tool_call_id']}"
        else:
            open_calls = set()


def test_short_history_is_sent_unchanged():
    msgs = _history(3)
    assert compact_for_model(msgs, budget_tokens=100_000) == msgs


def test_old_outputs_are_hidden_newest_kept_whole():
    msgs = _history(12)
    view = mask_old_tool_results(msgs, keep_recent=6, batch=4)
    tools = [m for m in view if m["role"] == "tool"]
    hidden = [t for t in tools if t["content"].startswith("[older output hidden")]
    assert len(hidden) == 4                                    # (12 - 6) // 4 * 4
    assert all(t["content"].startswith("[older") for t in tools[:4])
    assert all("x" * 2000 in t["content"] for t in tools[4:])
    assert "'ok line'" in hidden[0]["content"]                 # first line survives


def test_failures_stay_visible_in_stubs():
    msgs = _history(12)
    view = mask_old_tool_results(msgs, keep_recent=6, batch=4)
    fourth = [m for m in view if m["role"] == "tool"][4]  # step 4 failed, but it's still recent here
    assert fourth["content"].startswith("ERROR")
    view = mask_old_tool_results(_history(20), keep_recent=6, batch=4)
    assert "'ERROR: boom'" in [m for m in view if m["role"] == "tool"][4]["content"]


def test_caller_history_is_never_modified():
    msgs = _history(30)
    snapshot = json.dumps(msgs)
    compact_for_model(msgs, budget_tokens=3_000)
    assert json.dumps(msgs) == snapshot


def test_hiding_happens_in_batches_so_the_prefix_stays_cacheable():
    # Between batch boundaries, new steps only append; earlier messages stay byte-identical.
    for start in (10, 14, 18):
        views = [mask_old_tool_results(_history(n), keep_recent=6, batch=4) for n in range(start, start + 4)]
        for later in views[1:]:
            assert later[:len(views[0])] == views[0]
    # Crossing a boundary hides the next batch of 4 at once (one cache miss per 4 steps, not every step).
    hidden = lambda n: sum(m["content"].startswith("[older") for m in
                           mask_old_tool_results(_history(n), 6, 4) if m["role"] == "tool")
    assert [hidden(n) for n in (13, 14, 17, 18)] == [4, 8, 8, 12]


def test_over_budget_history_gets_a_work_log_and_stays_valid():
    msgs = _history(40)
    view = compact_for_model(msgs, budget_tokens=4_000)
    assert view[0]["content"] == "rules" and view[1]["content"] == "Task: build it"
    assert view[2]["content"].startswith("=== EARLIER STEPS")
    assert "bash(cmd='step 0') -> ok" in view[2]["content"]
    assert "-> FAILED: ERROR: boom" in view[2]["content"]
    assert view[3]["role"] == "assistant"
    assert estimate_tokens(view) < estimate_tokens(msgs) // 5
    _assert_valid(view)


def test_compaction_holds_for_every_history_length():
    for steps in range(0, 60, 3):
        view = compact_for_model(_history(steps, output_size=900), budget_tokens=3_000)
        _assert_valid(view)
        assert view[-1] == _history(steps, output_size=900)[-1] or steps == 0 or \
            view[-1]["content"].startswith("[older")


def test_agent_sends_compacted_context_but_keeps_full_transcript(tmp_path: Path, monkeypatch):
    from ogacode.agent.loop import agent_loop

    sizes: list[int] = []
    real_client = httpx.AsyncClient
    step = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        _assert_valid(body["messages"])
        sizes.append(estimate_tokens(body["messages"]))
        step["n"] += 1
        if step["n"] > 25:
            msg = {"role": "assistant", "content": "DONE: finished"}
        else:
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"c{step['n']}", "type": "function", "function": {
                    "name": "file_edit",
                    "arguments": json.dumps({"action": "create", "path": f"f{step['n']}.txt",
                                             "content": "y" * 4000})}}]}
        return httpx.Response(200, json={"choices": [{"message": msg}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    monkeypatch.setattr(router.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("OGACODE_SERVER_URL", "http://fake")
    monkeypatch.setenv("OGACODE_TOKEN", "t")
    monkeypatch.setenv("OGACODE_CONTEXT_BUDGET", "6000")

    transcript: list[dict] = []
    result = asyncio.run(agent_loop(task="make files", cwd=tmp_path, use_supervisor=False,
                                    transcript=transcript))

    assert result.success
    assert max(sizes) <= 6000 + 1500            # stays near the budget instead of growing every step
    assert estimate_tokens(transcript) > 25_000  # full history kept for checkpoints and training
    assert sum(1 for m in transcript if m["role"] == "tool") == 25
