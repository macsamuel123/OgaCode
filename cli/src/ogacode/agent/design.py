"""
Design judgment: ask before picking architecture, and check money code for race conditions.

Two failure modes this guards against:
1. The agent silently picks a database, cache or service layout the user never chose,
   and those choices decide whether the app survives real users.
2. Money, ticket or stock code that works for one user and breaks with two at once
   (two withdrawals both see the old balance). That bug never shows up in solo testing,
   so the agent must write a test that runs operations at the same time.
"""
import re
from dataclasses import dataclass
from pathlib import Path

_MONEY = re.compile(
    r"\b(balance|wallet|withdraw\w*|deposit\w*|payment\w*|paystack|flutterwave|refund\w*|"
    r"payout\w*|ledger|invoice\w*|ticket\w*|seat\w*|inventory|stock_?(level|count|qty)?|"
    r"transfer_?(funds|money)|charge\w*|debit\w*)\b", re.I)
_CONCURRENT = re.compile(
    r"threading|Thread\(|ThreadPoolExecutor|ProcessPoolExecutor|multiprocessing|asyncio\.gather|"
    r"asyncio\.TaskGroup|concurrent\.futures|Promise\.all|Barrier\(|simultaneous|concurrent",
    re.I)
_CODE_SUFFIXES = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rb", ".php", ".java", ".kt", ".cs", ".sql"}
_SKIP_DIRS = {"node_modules", ".venv", "venv", ".git", "__pycache__", "dist", "build", ".next"}


def _is_test_file(path: Path) -> bool:
    name = path.name.lower()
    return (name.startswith("test_") or name.endswith(("_test.py", ".test.js", ".test.ts",
            ".spec.js", ".spec.ts", "_test.go")) or "tests" in {p.lower() for p in path.parts})


def money_files(files_written: list[str], cwd: Path) -> list[str]:
    """Source files the agent wrote that handle money, tickets or stock."""
    hits = []
    for rel in files_written:
        path = cwd / rel
        if path.suffix not in _CODE_SUFFIXES or _is_test_file(path) or not path.is_file():
            continue
        try:
            if _MONEY.search(path.read_text(encoding="utf-8", errors="ignore")):
                hits.append(rel)
        except OSError:
            continue
    return hits


def has_concurrency_test(cwd: Path) -> bool:
    for path in cwd.rglob("*"):
        if any(part in _SKIP_DIRS for part in path.parts) or not path.is_file():
            continue
        if path.suffix in _CODE_SUFFIXES and _is_test_file(path.relative_to(cwd)):
            try:
                if _CONCURRENT.search(path.read_text(encoding="utf-8", errors="ignore")):
                    return True
            except OSError:
                continue
    return False


def money_safety_issue(files_written: list[str], cwd: Path) -> str | None:
    touched = money_files(files_written, cwd)
    if not touched or has_concurrency_test(cwd):
        return None
    return (
        f"These files handle money, tickets or stock: {', '.join(touched[:5])}. Before finishing: "
        "(1) make each change atomic: a database transaction, or a single conditional update like "
        "UPDATE ... SET balance = balance - ? WHERE id = ? AND balance >= ?; "
        "(2) enforce the rule in the data itself (no negative balance, no double-sold seat); "
        "(3) make payment callbacks/webhooks idempotent (the same event twice must not pay twice); "
        "(4) add a test that runs two operations AT THE SAME TIME (threads or asyncio.gather) and "
        "proves the rule still holds, then run it. Reply DONE only when that test passes."
    )


@dataclass
class Decision:
    question: str
    options: list[str]
    recommended: str
    why: str = ""
    chosen: str = ""
    chosen_by: str = ""  # "user" or "default"

    def choose(self, answer: str | None) -> None:
        if answer and answer.strip():
            pick = answer.strip()
            if pick.isdigit() and 1 <= int(pick) <= len(self.options):
                pick = self.options[int(pick) - 1]
            self.chosen, self.chosen_by = pick, "user"
        else:
            self.chosen, self.chosen_by = self.recommended, "default"


def parse_decisions(raw: object) -> list[Decision]:
    out: list[Decision] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if len(out) == 4:  # count only valid decisions, so junk entries can't crowd real ones out
            break
        if not isinstance(item, dict):
            continue
        options = [str(o).strip() for o in item.get("options") or [] if str(o).strip()]
        question = str(item.get("question") or "").strip()
        if not question or len(options) < 2:
            continue
        recommended = str(item.get("recommended") or options[0]).strip()
        if recommended not in options:
            recommended = options[0]
        out.append(Decision(question=question, options=options[:4], recommended=recommended,
                            why=str(item.get("why") or "").strip()))
    return out


def format_decisions(decisions: list[Decision]) -> str:
    if not decisions:
        return ""
    lines = ["DESIGN DECISIONS (follow these; don't switch them silently):"]
    for d in decisions:
        who = "chosen by the user" if d.chosen_by == "user" else "recommended default, user didn't object"
        lines.append(f"- {d.question} -> {d.chosen or d.recommended} ({who})")
    return "\n".join(lines)

