"""Token and data metering: cost maths, nesting, and real agent runs through the router."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from ogacode.providers import router
from ogacode.usage import Usage, metering, record


def test_cost_uses_cached_price_for_cached_tokens(monkeypatch):
    for k in ("IN", "OUT", "CACHED"):
        monkeypatch.delenv(f"OGACODE_PRICE_{k}", raising=False)
    u = Usage()
    u.add_response({"prompt_tokens": 1_000_000, "completion_tokens": 100_000,
                    "prompt_tokens_details": {"cached_tokens": 400_000}})
    # 600k uncached * 0.11 + 400k cached * 0.07 + 100k out * 0.80, per million
    assert u.cost_usd == pytest.approx(0.066 + 0.028 + 0.08)


def test_deepseek_style_cache_field_is_understood():
    u = Usage()
    u.add_response({"prompt_tokens": 1000, "completion_tokens": 10, "prompt_cache_hit_tokens": 800})
    assert u.cached_tokens == 800


def test_prices_can_be_overridden_per_model(monkeypatch):
    monkeypatch.setenv("OGACODE_PRICE_IN", "1")
    monkeypatch.setenv("OGACODE_PRICE_OUT", "2")
    u = Usage()
    u.add_response({"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000})
    assert u.cost_usd == pytest.approx(3.0)


def test_missing_usage_is_counted_not_hidden():
    u = Usage()
    u.add_response(None, bytes_sent=100, bytes_received=50)
    assert (u.calls, u.calls_without_usage, u.bytes_sent, u.bytes_received) == (1, 1, 100, 50)


def test_record_outside_a_meter_is_a_no_op():
    record({"prompt_tokens": 5})  # must not raise


def test_nested_meters_roll_up_into_the_outer_one():
    with metering() as outer:
        record({"prompt_tokens": 10, "completion_tokens": 1})
        with metering() as inner:
            record({"prompt_tokens": 100, "completion_tokens": 2})
        assert inner.prompt_tokens == 100
    assert outer.prompt_tokens == 110 and outer.calls == 2


def test_concurrent_tasks_keep_separate_meters():
    async def task(n: int) -> int:
        with metering() as m:
            for _ in range(n):
                record({"prompt_tokens": 1})
                await asyncio.sleep(0)
            return m.prompt_tokens

    async def both():
        return await asyncio.gather(task(3), task(7))

    assert asyncio.run(both()) == [3, 7]


def _fake_network(monkeypatch, replies: list[dict]) -> list[dict]:
    """Route the router's HTTP calls to canned replies; return the requests it sent."""
    sent: list[dict] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=replies[min(len(sent), len(replies)) - 1])

    monkeypatch.setattr(router.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("OGACODE_SERVER_URL", "http://fake")
    monkeypatch.setenv("OGACODE_TOKEN", "t")
    return sent


def test_agent_run_reports_its_tokens_and_data(tmp_path: Path, monkeypatch):
    from ogacode.agent.loop import agent_loop

    tool_call = {"id": "c1", "type": "function", "function": {
        "name": "file_edit", "arguments": json.dumps({"action": "create", "path": "a.py", "content": "x = 1\n"})}}
    sent = _fake_network(monkeypatch, [
        {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tool_call]}}],
         "usage": {"prompt_tokens": 1200, "completion_tokens": 40}},
        {"choices": [{"message": {"role": "assistant", "content": "DONE: wrote a.py"}}],
         "usage": {"prompt_tokens": 1500, "completion_tokens": 10,
                   "prompt_tokens_details": {"cached_tokens": 1200}}},
    ])
    result = asyncio.run(agent_loop(task="make a.py", cwd=tmp_path, use_supervisor=False))

    assert result.success and len(sent) == 2
    u = result.usage
    assert (u["calls"], u["prompt_tokens"], u["completion_tokens"], u["cached_tokens"]) == (2, 2700, 50, 1200)
    assert u["bytes_sent"] > 0 and u["bytes_received"] > 0 and u["cost_usd"] > 0


def test_two_runs_do_not_leak_usage_into_each_other(tmp_path: Path, monkeypatch):
    from ogacode.agent.loop import agent_loop

    _fake_network(monkeypatch, [{"choices": [{"message": {"role": "assistant", "content": "DONE: ok"}}],
                                 "usage": {"prompt_tokens": 100, "completion_tokens": 5}}])
    first = asyncio.run(agent_loop(task="one", cwd=tmp_path, use_supervisor=False))
    second = asyncio.run(agent_loop(task="two", cwd=tmp_path, use_supervisor=False))
    assert first.usage["prompt_tokens"] == second.usage["prompt_tokens"] == 100
