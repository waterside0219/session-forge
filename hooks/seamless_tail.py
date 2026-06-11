#!/usr/bin/env python3
"""seamless_tail — print the last N turns of your chat history for injection.

This is the half of "seamless session switching" that carries the *current
thread*: when a brand-new session starts, the SessionStart hook runs this and
injects the most recent raw conversation, so the fresh model picks up exactly
where the user left off — even though its context window is empty.

Reads a JSONL chat history file where each line is:
  {"ts": "...", "role": "user"|"assistant", "text": "...", "source": "..."}

Configure via env:
  TAIL_HISTORY   path to chat history jsonl (required)
  TAIL_TURNS     how many recent messages to keep (default 10)
  TAIL_USER      display name for the user (default "User")
  TAIL_AGENT     display name for the assistant (default "Assistant")

Fails silent (prints nothing, exit 0) — never block a session start.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

TAIL_BYTES = 256 * 1024
MAX_LEN = 200


def tail_lines(path: Path, nbytes: int) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(max(0, size - nbytes))
        chunk = f.read()
    lines = chunk.decode("utf-8", errors="ignore").split("\n")
    if size > nbytes and lines:
        lines = lines[1:]  # drop the half line at the seek point
    return [ln for ln in lines if ln.strip()]


def main() -> int:
    history = os.environ.get("TAIL_HISTORY", "")
    if not history:
        return 0
    path = Path(history).expanduser()
    if not path.exists():
        return 0
    turns = int(os.environ.get("TAIL_TURNS", "10"))
    user_name = os.environ.get("TAIL_USER", "User")
    agent_name = os.environ.get("TAIL_AGENT", "Assistant")

    rows: list[tuple[str, str]] = []
    for raw in tail_lines(path, TAIL_BYTES):
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        role = rec.get("role")
        text = (rec.get("text") or "").strip()
        if role not in ("user", "assistant") or not text:
            continue
        text = " ".join(text.split())[:MAX_LEN]
        # drop adjacent exact duplicates
        if rows and rows[-1] == (role, text):
            continue
        rows.append((role, text))

    rows = rows[-turns:]
    if not rows:
        return 0

    print("[recent conversation — continue from here, do not greet from scratch]")
    for role, text in rows:
        name = user_name if role == "user" else agent_name
        print(f"{name}: {text}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
