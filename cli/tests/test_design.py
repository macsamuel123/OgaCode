"""Design judgment: architecture decisions, money safety check, and the plain-text nudge."""
import asyncio
import json
from pathlib import Path

from ogacode.agent import loop as loop_mod
from ogacode.agent.design import (Decision, has_concurrency_test, money_files,
                                  money_safety_issue, parse_decisions)

WALLET = "def withdraw(db, user_id, amount):\n    bal = db.balance(user_id)\n    db.set(user_id, bal - amount)\n"
RACE_TEST = ("import threading\nfrom wallet import withdraw\n\ndef test_two_at_once():\n"
             "    ts = [threading.Thread(target=withdraw) for _ in range(2)]\n")


def test_money_code_is_detected_but_tests_and_docs_are_not(tmp_path: Path):
    (tmp_path / "wallet.py").write_text(WALLET)
    (tmp_path / "test_wallet.py").write_text("def test_balance(): pass\n")
    (tmp_path / "README.md").write_text("check your balance")
    (tmp_path / "util.py").write_text("def add(a, b): return a + b\n")
    assert money_files(["wallet.py", "test_wallet.py", "README.md", "util.py"], tmp_path) == ["wallet.py"]


def test_concurrency_test_is_found_in_tests_but_not_in_node_modules(tmp_path: Path):
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "test_x.py").write_text("import threading\n")
    assert not has_concurrency_test(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_wallet.py").write_text(RACE_TEST)
    assert has_concurrency_test(tmp_path)


def test_money_issue_only_when_no_concurrency_test(tmp_path: Path):
    (tmp_path / "wallet.py").write_text(WALLET)
    issue = money_safety_issue(["wallet.py"], tmp_path)
    assert issue and "AT THE SAME TIME" in issue and "idempotent" in issue
    (tmp_path / "test_race.py").write_text(RACE_TEST)
    assert money_safety_issue(["wallet.py"], tmp_path) is None
    assert money_safety_issue(["util.py"], tmp_path) is None


def test_decision_choice_by_number_text_or_default():
    d = Decision("Which database?", ["SQLite", "Postgres"], "SQLite")
    d.choose("2")
    assert (d.chosen, d.chosen_by) == ("Postgres", "user")
    d.choose("MongoDB because the team knows it")
    assert d.chosen.startswith("MongoDB") and d.chosen_by == "user"
    d.choose("")
    assert (d.chosen, d.chosen_by) == ("SQLite", "default")
    d.choose("9")  # out of range is kept as free text, not silently mapped
    assert d.chosen == "9"


def test_parse_decisions_rejects_junk_and_fixes_recommendation():
    raw = [
        {"question": "DB?", "options": ["SQLite", "Postgres"], "recommended": "Oracle"},
        {"question": "Cache?", "options": ["None"]},            # one option: not a choice
        {"options": ["a", "b"]},                                 # no question
        "garbage",
    ] + [{"question": f"Q{n}", "options": ["x", "y"]} for n in range(5)]
    out = parse_decisions(raw)
    assert out[0].recommended == "SQLite"                        # not in options -> first option
    assert [d.question for d in out] == ["DB?", "Q0", "Q1", "Q2"]  # capped at 4
    assert parse_decisions(None) == [] and parse_decisions({"a": 1}) == []


def _reply(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def _create(path, content):
    return [{"id": f"c-{path}", "type": "function", "function": {
        "name": "file_edit", "arguments": json.dumps({"action": "create", "path": path, "content": content})}}]


def test_planner_decisions_reach_the_build_phase(tmp_path: Path, monkeypatch):
    async def fake_planner(messages, tools=None, **_):
        return _reply(json.dumps({
            "summary": "Wallet API", "steps": ["Create wallet.py"],
            "decisions": [{"question": "Which database?", "options": ["SQLite", "Postgres"],
                           "recommended": "SQLite", "why": "prototype"}]}))

    monkeypatch.setattr(loop_mod, "call_llm", fake_planner)
    plan = asyncio.run(loop_mod.create_plan("build a wallet API"))
    assert plan.decisions[0].question == "Which database?"
    plan.decisions[0].choose("2")
    text = loop_mod._format_plan(plan)
    assert "Which database? -> Postgres (chosen by the user)" in text


def _run(tmp_path, monkeypatch, replies):
    sent: list[list[dict]] = []

    async def fake_llm(messages, tools=None, **_):
        sent.append([dict(m) for m in messages])
        return replies[min(len(sent), len(replies)) - 1]

    monkeypatch.setattr(loop_mod, "call_llm", fake_llm)
    result = asyncio.run(loop_mod.agent_loop(task="t", cwd=tmp_path, use_supervisor=False))
    return result, sent


def test_money_code_without_race_test_gets_sent_back_once(tmp_path: Path, monkeypatch):
    result, sent = _run(tmp_path, monkeypatch, [
        _reply(tool_calls=_create("wallet.py", WALLET)),
        _reply("DONE: wallet works"),
        _reply(tool_calls=_create("test_race.py", RACE_TEST)),
        _reply("DONE: wallet works, with a concurrency test"),
    ])
    assert result.success and "concurrency" in result.summary
    pushback = [m["content"] for m in sent[2] if m["role"] == "user" and "Not done yet" in m["content"]]
    assert pushback and "AT THE SAME TIME" in pushback[0]


def test_money_check_never_blocks_twice(tmp_path: Path, monkeypatch):
    result, sent = _run(tmp_path, monkeypatch, [
        _reply(tool_calls=_create("wallet.py", WALLET)),
        _reply("DONE: first try"),
        _reply("DONE: I insist"),
    ])
    assert result.success and len(sent) == 3


def test_non_money_code_finishes_without_pushback(tmp_path: Path, monkeypatch):
    result, sent = _run(tmp_path, monkeypatch, [
        _reply(tool_calls=_create("util.py", "def add(a, b):\n    return a + b\n")),
        _reply("DONE: added add()"),
    ])
    assert result.success and len(sent) == 2


def test_narration_without_a_tool_call_gets_nudged_not_accepted(tmp_path: Path, monkeypatch):
    result, sent = _run(tmp_path, monkeypatch, [
        _reply("I'll now write the solution file."),
        _reply(tool_calls=_create("util.py", "x = 1\n")),
        _reply("DONE: wrote util.py"),
    ])
    assert result.success and (tmp_path / "util.py").exists()
    assert any("Keep going" in m.get("content", "") for m in sent[1] if m["role"] == "user")


def test_endless_narration_stops_as_a_failure(tmp_path: Path, monkeypatch):
    result, sent = _run(tmp_path, monkeypatch, [_reply("Thinking about it...")])
    assert not result.success and result.error == "Stopped without DONE or HELP."
    assert len(sent) == 3  # first reply + 2 nudges
