#!/usr/bin/env python3
"""forge — compress a running Claude Code session's brain without losing the thread.

Given a tmux session running Claude Code, forge:
  1. locates its live transcript (~/.claude/projects/<cwd-slug>/<sessionId>.jsonl)
  2. keeps roughly the last N tokens of real conversation (user/assistant events),
     always starting from a real user message
  3. rewrites the kept events into a brand-new session file (fresh sessionId,
     fresh uuids, relinked parentUuid chain)
  4. verifies the rewritten transcript line by line
  5. optionally respawns the tmux pane with `claude --resume <new-sid>`

The model wakes up in the new session remembering the recent conversation,
with everything older dropped — same chat window, smaller brain.

Usage:
  python3 forge.py --session my-claude --retain-tokens 100000
  python3 forge.py --session my-claude --no-restart        # rewrite only
  python3 forge.py --session my-claude --dry-run           # report, touch nothing

Requirements: tmux, Claude Code >= a version that writes ~/.claude/sessions/<pid>.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HISTORY_PATH = Path(os.environ.get("FORGE_HISTORY", str(Path.home() / ".forge" / "history.json")))


# ---------- locating the live transcript ----------

def tmux_session_cwd(session: str) -> Path:
    res = subprocess.run(
        ["tmux", "display-message", "-p", "-t", session, "#{pane_current_path}"],
        capture_output=True, text=True, timeout=3,
    )
    if res.returncode != 0:
        raise RuntimeError(f"tmux session not found: {session}")
    return Path((res.stdout or "").strip() or str(Path.home()))


def claude_project_dir(cwd: Path) -> Path:
    slug = str(cwd).replace("/", "-")
    project_dir = Path.home() / ".claude" / "projects" / slug
    if not project_dir.exists():
        raise RuntimeError(f"Claude project dir not found for {cwd}: {project_dir}")
    return project_dir


def pane_descendants(session: str) -> set[int]:
    pane_res = subprocess.run(
        ["tmux", "list-panes", "-t", session, "-F", "#{pane_pid}"],
        capture_output=True, text=True, timeout=3,
    )
    if pane_res.returncode != 0:
        raise RuntimeError(f"tmux session not found: {session}")
    pane_pid = int((pane_res.stdout.strip().splitlines() or ["0"])[0].strip() or 0)
    if not pane_pid:
        raise RuntimeError(f"no pane pid for tmux session: {session}")

    ps_res = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5)
    children: dict[int, list[int]] = {}
    for line in ps_res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)

    descendants = {pane_pid}
    stack = [pane_pid]
    while stack:
        pid = stack.pop()
        for child in children.get(pid, []):
            if child not in descendants:
                descendants.add(child)
                stack.append(child)
    return descendants


def live_session_info(session: str) -> dict[str, Any]:
    """Find the freshest ~/.claude/sessions/<pid>.json belonging to this pane."""
    descendants = pane_descendants(session)
    session_dir = Path.home() / ".claude" / "sessions"
    candidates: list[tuple[int, dict[str, Any]]] = []
    for path in session_dir.glob("*.json"):
        try:
            pid = int(path.stem)
        except ValueError:
            continue
        if pid not in descendants:
            continue
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if info.get("sessionId"):
            candidates.append((int(info.get("updatedAt") or 0), info))
    if not candidates:
        raise RuntimeError(f"Claude session info not found for tmux session: {session}")
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def transcript_path(session: str, project_dir: Path) -> Path:
    info = live_session_info(session)
    sid = str(info.get("sessionId") or "").strip()
    if not sid:
        raise RuntimeError(f"Claude sessionId missing for tmux session: {session}")
    path = project_dir / f"{sid}.jsonl"
    if not path.exists():
        raise RuntimeError(f"transcript not found for {session} sessionId={sid}: {path}")
    return path


# ---------- selecting what to keep ----------

def load_jsonl(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except Exception as e:
            raise RuntimeError(f"invalid jsonl at {path}:{line_no}: {e}") from e
        if isinstance(item, dict):
            events.append(item)
    return events


def estimate_tokens(value: Any) -> int:
    """Cheap token estimate: ~3 chars/token, base64 blobs and images flattened."""
    if value is None:
        return 0
    if isinstance(value, str):
        if len(value) > 4096 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", value):
            return 2_000
        return max(1, len(value) // 3)
    if isinstance(value, list):
        return sum(estimate_tokens(item) for item in value)
    if isinstance(value, dict):
        block_type = str(value.get("type") or "").lower()
        source = value.get("source") if isinstance(value.get("source"), dict) else {}
        media_type = str(value.get("media_type") or source.get("media_type") or "").lower()
        if "image" in block_type or "image" in media_type:
            width = int(value.get("width") or source.get("width") or 0)
            height = int(value.get("height") or source.get("height") or 0)
            if width and height:
                return max(500, min(20_000, (width * height) // 750))
            return 2_000
        total = 4
        for key, item in value.items():
            if key in {"data", "base64"} and isinstance(item, str) and len(item) > 4096:
                total += 2_000
            else:
                total += estimate_tokens(item)
        return max(1, total)
    return max(1, len(str(value)) // 3)


def is_real_user_event(ev: dict[str, Any]) -> bool:
    if ev.get("type") != "user":
        return False
    message = ev.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                if item.get("type") not in {"tool_result", "server_tool_result"} and not item.get("isMeta"):
                    return True
            elif str(item).strip():
                return True
    return False


def kept_events(events: list[dict[str, Any]], retain_tokens: int) -> list[dict[str, Any]]:
    conversation = [ev for ev in events if ev.get("type") in {"user", "assistant"}]
    if not conversation:
        return []

    accumulated = 0
    cut = 0
    for i in range(len(conversation) - 1, -1, -1):
        accumulated += estimate_tokens(conversation[i])
        if accumulated > retain_tokens:
            cut = i + 1
            break

    keep_start = None
    for i in range(cut, len(conversation)):
        if is_real_user_event(conversation[i]):
            keep_start = i
            break
    if keep_start is None:
        for i in range(len(conversation)):
            if is_real_user_event(conversation[i]):
                keep_start = i
                break
    return conversation[keep_start:] if keep_start is not None else []


# ---------- rewriting + verifying ----------

def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".forge-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rewrite(kept: list[dict[str, Any]], new_sid: str) -> list[dict[str, Any]]:
    prev_uuid: str | None = None
    rewritten: list[dict[str, Any]] = []
    for original in kept:
        ev = json.loads(json.dumps(original, ensure_ascii=False))
        new_uuid = str(uuid.uuid4())
        ev["uuid"] = new_uuid
        ev["parentUuid"] = prev_uuid
        ev["sessionId"] = new_sid
        if "promptId" in ev and ev.get("type") == "user":
            ev["promptId"] = str(uuid.uuid4())
        prev_uuid = new_uuid
        rewritten.append(ev)
    return rewritten


def verify(path: Path, sid: str, expected_count: int, old_uuids: set[str]) -> dict[str, Any]:
    events = load_jsonl(path)
    if len(events) != expected_count:
        raise RuntimeError(f"verify failed: expected {expected_count} events, got {len(events)}")
    if not events:
        raise RuntimeError("verify failed: empty transcript")
    if not is_real_user_event(events[0]):
        raise RuntimeError("verify failed: first event is not a real user message")

    seen: set[str] = set()
    previous_uuid: str | None = None
    for index, ev in enumerate(events):
        if ev.get("type") not in {"user", "assistant"}:
            raise RuntimeError(f"verify failed: non conversation event at {index}")
        ev_uuid = str(ev.get("uuid") or "")
        if not ev_uuid:
            raise RuntimeError(f"verify failed: missing uuid at {index}")
        if ev_uuid in seen:
            raise RuntimeError(f"verify failed: duplicate uuid {ev_uuid}")
        if ev_uuid in old_uuids:
            raise RuntimeError(f"verify failed: uuid was not regenerated at {index}")
        if ev.get("sessionId") != sid:
            raise RuntimeError(f"verify failed: wrong sessionId at {index}")
        if ev.get("parentUuid") != previous_uuid:
            raise RuntimeError(f"verify failed: broken parentUuid at {index}")
        seen.add(ev_uuid)
        previous_uuid = ev_uuid
    return {"ok": True, "events": len(events)}


def record_history(entry: dict[str, Any]) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {"history": []}
    history = data.get("history") if isinstance(data.get("history"), list) else []
    history.append(entry)
    data["history"] = history[-100:]
    atomic_write(HISTORY_PATH, json.dumps(data, ensure_ascii=False, indent=2))


# ---------- restart ----------

def respawn(session: str, cwd: Path, sid: str, extra_args: list[str]) -> None:
    args = ["claude", "--resume", sid, "--dangerously-skip-permissions", *extra_args]
    command = " ".join(shlex.quote(a) for a in args)
    res = subprocess.run(
        ["tmux", "respawn-pane", "-k", "-t", session, "-c", str(cwd), command],
        capture_output=True, text=True, timeout=5,
    )
    if res.returncode != 0:
        raise RuntimeError(f"tmux respawn-pane failed: {res.stderr.strip()}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Compress a Claude Code session, keep the recent thread.")
    ap.add_argument("--session", required=True, help="tmux session name running Claude Code")
    ap.add_argument("--retain-tokens", type=int, default=100_000, help="approx tokens of recent conversation to keep (20k-300k)")
    ap.add_argument("--no-restart", action="store_true", help="rewrite transcript only, do not respawn the pane")
    ap.add_argument("--dry-run", action="store_true", help="report what would be kept, write nothing")
    ap.add_argument("--claude-arg", action="append", default=[], help="extra arg passed to claude on respawn (repeatable)")
    args = ap.parse_args()

    retain = max(20_000, min(300_000, args.retain_tokens))
    cwd = tmux_session_cwd(args.session)
    project_dir = claude_project_dir(cwd)
    source = transcript_path(args.session, project_dir)
    events = load_jsonl(source)
    kept = kept_events(events, retain)
    if not kept:
        print("nothing to forge: no user/assistant events", file=sys.stderr)
        return 1

    if args.dry_run:
        print(json.dumps({
            "session": args.session, "source": str(source),
            "events_total": len(events), "events_kept": len(kept),
            "retain_tokens": retain, "dry_run": True,
        }, indent=2))
        return 0

    new_sid = str(uuid.uuid4())
    old_uuids = {str(ev.get("uuid") or "") for ev in kept if ev.get("uuid")}
    rewritten = rewrite(kept, new_sid)
    new_path = project_dir / f"{new_sid}.jsonl"
    body = "".join(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n" for ev in rewritten)
    atomic_write(new_path, body)
    verification = verify(new_path, new_sid, len(rewritten), old_uuids)
    record_history({
        "ts": datetime.now(timezone.utc).isoformat(),
        "session": args.session,
        "old_sid": source.stem,
        "new_sid": new_sid,
        "events_kept": len(rewritten),
        "events_total": len(events),
        "retain_tokens": retain,
    })
    if not args.no_restart:
        respawn(args.session, cwd, new_sid, args.claude_arg)

    print(json.dumps({
        "session": args.session, "new_sid": new_sid,
        "transcript": str(new_path),
        "events_kept": len(rewritten), "events_total": len(events),
        "verification": verification, "restarted": not args.no_restart,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
