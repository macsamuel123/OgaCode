"""Minimal OpenAI-compatible chat call used by the training scripts (teacher model only)."""
import os

import httpx


def chat(messages: list[dict], *, temperature: float = 0.2, timeout: float = 120.0) -> str:
    base = os.environ.get("TEACHER_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    key = os.environ["TEACHER_API_KEY"]
    model = os.environ.get("TEACHER_MODEL", "deepseek-chat")
    resp = httpx.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": messages, "temperature": temperature},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"] or ""
