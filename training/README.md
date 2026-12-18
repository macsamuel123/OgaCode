# Genja training pipeline

Goal: collect verified examples of Genja building agents, so a small Qwen model can later be
fine-tuned to do the same work cheaply.

Everything a student model learns from is written by the open-weight teacher (DeepSeek):
the task, its tests and the solution. `topics.txt` only holds short topic names.

## Steps

```bash
pip install -e cli pytest
export TEACHER_API_KEY=sk-...          # your DeepSeek key (never commit it)
# optional: TEACHER_MODEL (default deepseek-chat), TEACHER_BASE_URL (default DeepSeek)

python training/make_tasks.py --per-topic 3     # topics -> data/tasks.jsonl (~90 tasks)
python training/generate.py --limit 5           # try 5 first, check data/runs.jsonl
python training/generate.py                     # then the rest
```

- `data/runs.jsonl` logs every run (pass or fail, steps, time).
- `make_tasks.py` also asks for a reference solution and drops any task whose tests fail on it
  (broken tests); reasons go to `data/rejects.jsonl`.
- `data/traces.jsonl` keeps only runs whose tests passed: chat messages + tool schemas,
  the format most fine-tuning services accept.
- Both scripts resume where they stopped, so a power cut or Ctrl-C loses at most one task.

## Switching production to Qwen

Set these on the server (Railway) and restart. The CLI and VS Code need no change:

```
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=sk-or-...
LLM_MODEL=qwen/qwen3-coder-next
```

Remove the three variables to fall back to DeepSeek. `/health` shows which model is active.

## Try to break it (predict each result before you run it)

1. Run `generate.py` twice in a row. Does the second run redo any task?
2. Copy a line in `data/tasks.jsonl` so a task appears twice. How many runs does it log?
3. Press Ctrl-C halfway through `generate.py`, then run it again. Which task does it restart from?
4. Add a new topic to `topics.txt` after tasks exist, rerun `make_tasks.py`. Does it only make the new one?
5. Hand-edit a task's `test_code` so it can never pass. Does that run end up in `traces.jsonl`?
