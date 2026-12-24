"""
Token and data metering for model calls.

Every call through the router reports what it used into whichever meter is active,
so a task, a planning phase or a training run can see its true cost per run.
The meter lives in a context variable: concurrent tasks each get their own.
"""
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Iterator

# USD per 1M tokens. Defaults are Qwen3 Coder Next's listed prices; override per model.
_DEFAULT_PRICES = {"in": 0.11, "out": 0.80, "cached": 0.07}


def _price(kind: str) -> float:
    raw = os.getenv(f"OGACODE_PRICE_{kind.upper()}")
    try:
        return float(raw) if raw else _DEFAULT_PRICES[kind]
    except ValueError:
        return _DEFAULT_PRICES[kind]


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    calls_without_usage: int = 0  # provider didn't report tokens; cost is then an undercount

    def add_response(self, usage: dict | None, *, bytes_sent: int = 0, bytes_received: int = 0) -> None:
        self.calls += 1
        self.bytes_sent += bytes_sent
        self.bytes_received += bytes_received
        if not usage:
            self.calls_without_usage += 1
            return
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0
        self.cached_tokens += int(cached)

    def merge(self, other: "Usage") -> None:
        for name, value in asdict(other).items():
            setattr(self, name, getattr(self, name) + value)

    @property
    def cost_usd(self) -> float:
        uncached = max(0, self.prompt_tokens - self.cached_tokens)
        return (uncached * _price("in") + self.cached_tokens * _price("cached")
                + self.completion_tokens * _price("out")) / 1_000_000

    def to_dict(self) -> dict:
        return {**asdict(self), "cost_usd": round(self.cost_usd, 6)}


_current: ContextVar[Usage | None] = ContextVar("ogacode_usage", default=None)


@contextmanager
def metering(usage: Usage | None = None) -> Iterator[Usage]:
    """Count every model call made inside this block. Nested meters each see their own calls,
    and the outer meter also receives the inner totals when the inner block ends."""
    meter = usage if usage is not None else Usage()
    outer = _current.get()
    token = _current.set(meter)
    try:
        yield meter
    finally:
        _current.reset(token)
        if outer is not None and outer is not meter:
            outer.merge(meter)


def record(usage: dict | None, *, bytes_sent: int = 0, bytes_received: int = 0) -> None:
    meter = _current.get()
    if meter is not None:
        meter.add_response(usage, bytes_sent=bytes_sent, bytes_received=bytes_received)
