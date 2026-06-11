#!/usr/bin/env python3
"""Auto-forge watchdog — the "auto continue-chat" slider behind the UI.

Polls the live Claude transcript every POLL seconds. When the context crosses
`auto_threshold` tokens (and the pane is not mid-reply), it forges the session
down to `retain_tokens`. A `force_threshold` forges even while busy, as a
last resort before the window hard-fills.

Config: ~/.forge/watcher.json
  {
    "enabled": true,
    "session": "claude",
    "auto_threshold": 500000,
    "force_threshold": 750000,
    "retain_tokens": 100000
  }

Run it under launchd/systemd/pm2 or just `nohup python3 watcher.py &`.
State (cooldown, last action) lives in ~/.forge/watcher-state.json.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import forge
from server import do_forge, session_context

CONFIG_PATH = Path.home() / ".forge" / "watcher.json"
STATE_PATH = Path.home() / ".forge" / "watcher-state.json"
POLL_SECONDS = 30
COOLDOWN_SECONDS = 15 * 60

DEFAULTS = {
    "enabled": True,
    "session": "claude",
    "auto_threshold": 500_000,
    "force_threshold": 750_000,
    "retain_tokens": 100_000,
}


def read_json(path: Path, fallback: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {**fallback, **data} if isinstance(data, dict) else dict(fallback)
    except Exception:
        return dict(fallback)


def write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    forge.atomic_write(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2))


def pane_busy(session: str) -> bool:
    """Heuristic: transcript file written to in the last few seconds = mid-reply."""
    try:
        project_dir = forge.claude_project_dir(forge.tmux_session_cwd(session))
        transcript = forge.transcript_path(session, project_dir)
        return (time.time() - transcript.stat().st_mtime) < 5
    except Exception:
        return False


def tick(state: dict) -> dict:
    config = read_json(CONFIG_PATH, DEFAULTS)
    if not config.get("enabled", True):
        state["last_skip"] = "disabled"
        return state
    session = str(config["session"])

    try:
        ctx = session_context(session)
    except Exception as e:
        state["last_skip"] = f"context error: {e}"
        return state
    if not ctx.get("available"):
        state["last_skip"] = "context unavailable"
        return state

    tokens = int(ctx.get("current_tokens") or 0)
    state["last_tokens"] = tokens
    now = int(time.time())

    if now - int(state.get("last_forge_at") or 0) < COOLDOWN_SECONDS:
        state["last_skip"] = "cooldown"
        return state

    auto = int(config["auto_threshold"])
    force = int(config["force_threshold"])
    busy = pane_busy(session)

    if tokens >= force or (tokens >= auto and not busy):
        level = "force" if tokens >= force else "auto"
        try:
            result = do_forge(session, int(config["retain_tokens"]))
            state.update({
                "last_forge_at": now,
                "last_level": level,
                "last_result": {k: result[k] for k in ("sid", "events_kept", "events_total")},
                "last_skip": "",
            })
            print(f"[watcher] {level} forge at {tokens} tokens -> {result['sid']}")
        except Exception as e:
            state["last_skip"] = f"forge failed: {e}"
            print(f"[watcher] forge failed: {e}")
    else:
        state["last_skip"] = "below threshold" if tokens < auto else "busy"
    return state


def main() -> None:
    state = read_json(STATE_PATH, {})
    print(f"[watcher] watching, config: {CONFIG_PATH}")
    while True:
        state = tick(state)
        state["last_checked_at"] = int(time.time())
        write_state(state)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
