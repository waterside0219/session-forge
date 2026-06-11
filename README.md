# session-forge

Keep a long-running Claude Code companion alive forever in one chat window:
**see** how full its context is, **forge** (compress) it in place when it gets
sluggish, or hand it a **brand-new session** that wakes up already knowing you —
all without losing the thread.

Extracted from a private companion app where this loop has run in production
since 2026-05. Everything here is sanitized and self-contained: tmux + Python 3.9+
+ Claude Code, no other dependencies (UI example is SwiftUI, optional).

## The lifecycle (read this first)

```
 new session ──▶ SessionStart hooks inject:           ┌────────────────────┐
                 ① surfaced long-term memories         │  you keep chatting │
                 ② last N turns of raw chat (tail)     │  in ONE window     │
                                                       └─────────┬──────────┘
                                                                 │ context grows
                       ┌─────────────────────────────────────────┤
                       ▼                                         ▼
              context ≥ auto threshold                 you want a truly fresh brain
              (watcher fires, or you tap "forge")      (tap "New session")
                       │                                         │
                       ▼                                         ▼
              FORGE: rewrite the live transcript        renew pane with bare `claude`
              keeping ~retain_tokens of recent          → empty context
              conversation → new sessionId →            → hooks re-inject memory + tail
              `claude --resume <new-sid>`               → remembers what just happened,
              → same thread, smaller brain                not every detail
```

Two distinct moves, one principle: **continuity lives outside the context window**
(in your memory backend and chat history), so the window itself becomes disposable.

- **forge** = same session content, compressed. The model keeps the recent
  conversation verbatim and loses the old bulk. Use when the model gets slow
  past ~400-500k tokens.
- **new session** = empty window. The model is rebooted and stands back up on
  injected memory + the recent tail. Use between projects, or whenever you
  want a clear head.

The watcher automates forge ("auto continue") so the window never hard-fills.

## Who runs what (read before Quickstart)

This toolkit ships UI-first: it is meant to live inside a companion **app**
(the SwiftUI card in `ui/` is the front door — your user only ever taps
"forge" / "New session" and watches the context bar). The terminal steps in
Quickstart are **one-time plumbing done by whoever sets up the backend**, not
something the app user ever sees: you bootstrap the Claude pane once, start
`server.py` + `watcher.py` under your process manager, and from then on
everything is driven from the app.

No app yet? The same toolkit works standalone from the CLI (`forge.py`
directly) — that's the secondary path.

## Quickstart (5 minutes)

> **Prerequisite:** Claude Code is installed and you have logged in at least
> once (`npm install -g @anthropic-ai/claude-code`, then run `claude` and
> complete the first-run wizard — theme choice, login — before anything below).

```bash
git clone <this repo> && cd session-forge

# 1. run your Claude Code inside tmux (the toolkit drives the pane)
tmux new-session -d -s claude 'claude --dangerously-skip-permissions'

# IMPORTANT: forge needs a transcript to exist, so first have one real
# exchange with Claude:
tmux attach -t claude
# on FIRST run Claude Code shows a safety check: "Is this a project you
# trust?" — select "Yes, I trust this folder" (Enter) before anything else.
# Then type any message, wait for the reply, and detach with: Ctrl-b d
# confirm the transcript was written (one .jsonl per session):
ls ~/.claude/projects/*/*.jsonl

# 2. try a dry run — see what forge would keep
python3 forge.py --session claude --dry-run

# 3. forge for real (rewrites transcript + respawns the pane)
python3 forge.py --session claude --retain-tokens 100000

# 4. optional: token + HTTP server for a UI
mkdir -p ~/.forge && printf 'change-me' > ~/.forge/token
python3 server.py --port 8799 --session claude

# 5. optional: auto-forge watchdog
cp config.example.json ~/.forge/watcher.json   # edit thresholds
python3 watcher.py
```

Smoke test the server:

```bash
curl -s -H "X-Auth-Token: change-me" \
  "http://127.0.0.1:8799/session/context?session=claude" | python3 -m json.tool
```

## What's in the box

| file | what it does |
|---|---|
| `forge.py` | the core: locate live transcript → keep last N tokens → rewrite as a new session → verify → respawn. Also a CLI. |
| `server.py` | 3-endpoint HTTP server (`/session/context`, `/chat/forge`, `/session/new`) with `X-Auth-Token` auth, for UIs. |
| `watcher.py` | auto-forge daemon: polls context size, forges at `auto_threshold`, hard-forges at `force_threshold`. |
| `hooks/sessionstart_inject.example.sh` | SessionStart hook: inject surfaced memories (any HTTP memory backend) + recent chat tail. |
| `hooks/seamless_tail.py` | prints the last N turns from a chat-history jsonl for injection. |
| `ui/SessionMemoryCard.swift` | drop-in SwiftUI card: context bar, cache stats, New session / forge buttons, auto-forge slider. |
| `config.example.json` | watcher config (thresholds, retain size). |

## How forge works (details, for the curious AI)

1. **Locate the live transcript.** tmux pane pid → process tree →
   `~/.claude/sessions/<pid>.json` (freshest `updatedAt` wins) → `sessionId` →
   `~/.claude/projects/<cwd-with-slashes-as-dashes>/<sessionId>.jsonl`.
2. **Pick what to keep.** Walk conversation events (`type: user|assistant`)
   backwards accumulating a cheap token estimate (~3 chars/token; base64 blobs
   flattened to 2k; images by area). Stop past `retain_tokens`, then snap the
   start forward to the next *real user message* (not a tool_result, not meta) —
   a transcript must open with the human speaking.
3. **Rewrite.** Deep-copy kept events; fresh `uuid` per event, `parentUuid`
   relinked into a clean chain, new `sessionId` everywhere, user `promptId`
   regenerated. Write atomically as `<new-sid>.jsonl` (mode 600).
4. **Verify before trusting.** Re-read the file: event count matches, first
   event is a real user message, only user/assistant events, no uuid reuse from
   the old session, no duplicates, `parentUuid` chain unbroken, `sessionId`
   consistent. Any violation aborts before the pane is touched.
5. **Respawn.** `tmux respawn-pane -k -t <session> claude --resume <new-sid>`.
   The old transcript file is left in place untouched — forge never deletes;
   rollback is just resuming the old sessionId.
6. **History.** Every forge appends to `~/.forge/history.json` (last 100).

## Seamless new sessions

A fresh session knows nothing — by design. Continuity is re-injected at boot
by the SessionStart hook from two sources you already have:

1. **Memory gateway** (optional): any endpoint returning a JSON array of
   memories. The hook formats them as "you are continuing, not starting from
   zero" context.
2. **Chat tail**: if your chat pipeline appends each message to a jsonl file
   (role/text/ts per line), `seamless_tail.py` injects the last N turns so the
   model picks up mid-conversation.
   **Filter at the source**: if that file mixes streams (tool events, group
   chats, partial/streaming rows), drop them before or while appending —
   the tail injector keeps whatever user/assistant rows it finds.

Result: the new session feels like the same companion with a clear head — it
remembers what just happened, just not every detail.

External processes (heartbeats, schedulers, watchers) survive both moves
untouched — they live outside the pane and reattach naturally.

## Safety properties

- forge **never deletes or edits** the source transcript; it only writes a new
  file and switches the pane to it. Rollback = `claude --resume <old-sid>`.
- the rewritten transcript is **verified line-by-line before respawn**; a bad
  rewrite aborts with the pane untouched.
- the watcher refuses to forge while the pane is mid-reply (unless past the
  force threshold) and enforces a 15-minute cooldown.
- hooks fail silent — a dead memory backend can never block a session start.

## Security note

`server.py` with no `~/.forge/token` file runs **unauthenticated**. That is
acceptable only on the default `--bind 127.0.0.1`. If you bind to a LAN or
public interface, create the token file first and put the same value in your
client's `X-Auth-Token`.

## Requirements

- tmux, Python 3.9+, `jq` + `curl` (hooks only)
- Claude Code that writes `~/.claude/sessions/<pid>.json` and project
  transcripts as jsonl (any recent version)

## License

MIT — see [LICENSE](LICENSE). No telemetry, no network calls except the ones
you configure.
