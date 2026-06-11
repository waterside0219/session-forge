#!/usr/bin/env python3
"""Minimal HTTP server exposing the session-forge toolkit to a UI.

Endpoints (all require X-Auth-Token when ~/.forge/token exists):
  GET  /session/context?session=<tmux>   -> live context usage of the Claude pane
  POST /chat/forge      {"session": "...", "retain_tokens": 100000}
  POST /session/new     {"session": "..."}   -> fresh session in-place (hooks re-inject)

Run:  python3 server.py --port 8799 --session my-claude
The iOS/SwiftUI example in ui/ talks to exactly these three endpoints.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import uuid as uuidlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import forge

TOKEN_PATH = Path.home() / ".forge" / "token"
# Context window of YOUR model. The transcript does not reliably expose it
# (e.g. 1M-window model ids may serialize without their suffix), so set it
# explicitly: FORGE_MAX_TOKENS=1000000 python3 server.py ...
DEFAULT_MAX_TOKENS = int(os.environ.get("FORGE_MAX_TOKENS", "200000"))


def auth_token() -> str:
    try:
        return TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def session_context(session: str) -> dict[str, Any]:
    project_dir = forge.claude_project_dir(forge.tmux_session_cwd(session))
    transcript = forge.transcript_path(session, project_dir)
    events = forge.load_jsonl(transcript)

    usage = None
    model = ""
    for ev in reversed(events):
        if ev.get("type") != "assistant":
            continue
        message = ev.get("message")
        if isinstance(message, dict) and isinstance(message.get("usage"), dict):
            usage = message["usage"]
            model = str(message.get("model") or "")
            break
    if not usage:
        return {"ok": True, "available": False, "session_name": session}

    current = (
        int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0)
    )
    max_tokens = DEFAULT_MAX_TOKENS
    # match "[1m]", "(1M)", "-1m", bare "1M", and 1M-window model families
    if re.search(r"\b1m\b|opus-4-[78]", model, re.IGNORECASE):
        max_tokens = 1_000_000
    updated_at = int(transcript.stat().st_mtime)
    return {
        "ok": True,
        "available": True,
        "stale": (time.time() - updated_at) > 1800,
        "updated_at": updated_at,
        "session_id": transcript.stem,
        "session_name": session,
        "model": model,
        "current_tokens": current,
        "max_tokens": max_tokens,
        "used_percentage": current / max_tokens * 100.0,
        "current_usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
        },
    }


def do_forge(session: str, retain_tokens: int) -> dict[str, Any]:
    retain = max(20_000, min(300_000, retain_tokens))
    cwd = forge.tmux_session_cwd(session)
    project_dir = forge.claude_project_dir(cwd)
    source = forge.transcript_path(session, project_dir)
    events = forge.load_jsonl(source)
    kept = forge.kept_events(events, retain)
    if not kept:
        raise RuntimeError("no user/assistant events available to forge")

    new_sid = str(uuidlib.uuid4())
    old_uuids = {str(ev.get("uuid") or "") for ev in kept if ev.get("uuid")}
    rewritten = forge.rewrite(kept, new_sid)
    new_path = project_dir / f"{new_sid}.jsonl"
    body = "".join(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n" for ev in rewritten)
    forge.atomic_write(new_path, body)
    verification = forge.verify(new_path, new_sid, len(rewritten), old_uuids)
    forge.record_history({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "session": session,
        "old_sid": source.stem,
        "new_sid": new_sid,
        "events_kept": len(rewritten),
        "events_total": len(events),
        "retain_tokens": retain,
    })
    forge.respawn(session, cwd, new_sid, [])
    return {
        "session": session, "action": "forge_reload", "sid": new_sid,
        "events_kept": len(rewritten), "events_total": len(events),
        "retain_tokens": retain, "verification": verification,
    }


def new_session(session: str) -> dict[str, Any]:
    """Respawn the pane with a bare `claude` — a brand-new session.

    Continuity comes from your SessionStart hooks (see hooks/): they inject the
    memory gateway and the recent chat tail, so the fresh session picks the
    thread back up with an empty context window.
    """
    cwd = forge.tmux_session_cwd(session)
    res = subprocess.run(
        ["tmux", "respawn-pane", "-k", "-t", session, "-c", str(cwd),
         "claude --dangerously-skip-permissions"],
        capture_output=True, text=True, timeout=5,
    )
    if res.returncode != 0:
        raise RuntimeError(f"tmux respawn-pane failed: {res.stderr.strip()}")
    return {"ok": True, "session": session, "action": "renew_in_place"}


class Handler(BaseHTTPRequestHandler):
    allowed_session = "claude"

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        token = auth_token()
        if not token:
            return True  # no token file -> open (bind to localhost only!)
        return self.headers.get("X-Auth-Token", "") == token

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):  # noqa: N802
        if not self._authed():
            return self._json(401, {"ok": False, "error": "bad token"})
        parsed = urlparse(self.path)
        if parsed.path == "/session/context":
            session = (parse_qs(parsed.query).get("session") or [self.allowed_session])[0]
            try:
                return self._json(200, session_context(session))
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._authed():
            return self._json(401, {"ok": False, "error": "bad token"})
        body = self._body()
        session = str(body.get("session") or self.allowed_session)
        try:
            if self.path == "/chat/forge":
                retain = int(body.get("retain_tokens") or 100_000)
                return self._json(200, {"ok": True, **do_forge(session, retain)})
            if self.path == "/session/new":
                return self._json(200, new_session(session))
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})
        return self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt, *args):  # quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--session", default="claude", help="default tmux session name")
    args = ap.parse_args()
    Handler.allowed_session = args.session
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"session-forge server on {args.bind}:{args.port}, default session: {args.session}")
    server.serve_forever()


if __name__ == "__main__":
    main()
