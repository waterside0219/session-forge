#!/usr/bin/env bash
# SessionStart hook — the "memory gateway + chat tail" injection.
#
# This is the other half of seamless session switching: every time a session
# starts (first boot, /clear, forge, or a fresh session), Claude Code runs
# this hook and we hand the new session two things:
#   1. long-term memory surfaced from YOUR memory backend (optional)
#   2. the recent raw chat tail via seamless_tail.py (so the thread continues)
#
# Install in ~/.claude/settings.json:
#   {"hooks": {"SessionStart": [{"hooks": [{"type": "command",
#     "command": "/path/to/sessionstart_inject.example.sh"}]}]}}
#
# Design rule: NEVER block a session start. Any failure -> silent exit 0.

set -euo pipefail

BODY=""

# ---- 1. memory gateway (optional) ------------------------------------------
# Point MEMORY_API at any endpoint that returns a JSON array of
# {"content": "...", "ageDays": N} — your own memory service, a static file,
# whatever. Delete this block if you don't have one.
MEMORY_API="${MEMORY_API:-}"            # e.g. https://memory.example.com/api/surface
MEMORY_TOKEN_FILE="${MEMORY_TOKEN_FILE:-$HOME/.memory-token}"
if [ -n "$MEMORY_API" ] && [ -r "$MEMORY_TOKEN_FILE" ]; then
  TOKEN="$(cat "$MEMORY_TOKEN_FILE")"
  RESP="$(curl -s --max-time 5 -H "Authorization: Bearer $TOKEN" "$MEMORY_API" 2>/dev/null || true)"
  if echo "$RESP" | jq -e 'type == "array" and length > 0' >/dev/null 2>&1; then
    MEMS="$(echo "$RESP" | jq -r '[.[] | "- [" + ((.ageDays // 0) | floor | tostring) + "d ago] " + ((.content // "") | gsub("[\\n\\r]+"; " ") | .[0:140])] | join("\n")')"
    BODY="[surfaced memories — you are continuing, not starting from zero]"$'\n'"$MEMS"
  fi
fi

# ---- 2. recent chat tail ----------------------------------------------------
# TAIL_HISTORY: a jsonl file your chat pipeline appends to in real time.
# If you don't have one, the Claude transcript itself usually survives a forge
# (forge keeps the recent thread), so this matters most for brand-new sessions.
export TAIL_HISTORY="${TAIL_HISTORY:-}"  # e.g. $HOME/chat/history.jsonl
export TAIL_TURNS="${TAIL_TURNS:-10}"
if [ -n "$TAIL_HISTORY" ]; then
  TAIL_OUT="$(python3 "$(dirname "$0")/seamless_tail.py" 2>/dev/null || true)"
  if [ -n "$TAIL_OUT" ]; then
    BODY="${BODY:+$BODY$'\n\n'}$TAIL_OUT"
  fi
fi

[ -n "$BODY" ] || exit 0

# ---- emit SessionStart JSON --------------------------------------------------
jq -n --arg ctx "$BODY" '{
  hookSpecificOutput: {
    hookEventName: "SessionStart",
    additionalContext: $ctx
  }
}'
