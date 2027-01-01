import asyncio
import pytest
from pathlib import Path
from ogacode.agent.events import EventBus
from ogacode.agent.loop import agent_loop, AgentResult


async def run(task: str, tmp_path: Path) -> tuple[AgentResult, list[dict]]:
    """Run the agent loop and collect all emitted events."""
    events: list[dict] = []
    bus = EventBus()
    bus.on_any(events.append)
    result = await agent_loop(task=task, cwd=tmp_path, bus=bus, use_supervisor=False)
    return result, events


def event_types(events: list[dict]) -> list[str]:
    return [e["type"] for e in events]


def tools_called(events: list[dict]) -> list[str]:
    return [e["tool"] for e in events if e["type"] == "pre_tool_use"]


def file_exists_with(path: Path, *keywords: str) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8", errors="replace").lower()
    return all(kw.lower() in text for kw in keywords)


def _llm_configured() -> bool:
    """Same lookup the router uses: env vars first, then the OS keychain."""
    import os
    url, token = os.getenv("OGACODE_SERVER_URL", ""), os.getenv("OGACODE_TOKEN", "")
    if not (url and token):
        try:
            import keyring
            url = url or keyring.get_password("ogacode", "server_url") or ""
            token = token or keyring.get_password("ogacode", "token") or ""
        except Exception:
            pass
    return bool(url and token)


def pytest_collection_modifyitems(config, items):
    """Tests marked `slow` call a real model: skip them (instead of failing) when no
    model is configured, so the normal suite shows real breakage only."""
    import pytest
    if _llm_configured():
        return
    skip = pytest.mark.skip(reason="needs a configured model (run `ogacode setup`)")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)
