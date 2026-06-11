# Disclaimer

This toolkit rewrites Claude Code transcript files and respawns tmux panes.
It never deletes source transcripts, and verifies every rewrite before
switching — but you are driving a live coding agent's memory. Read forge.py
before pointing it at a session you care about, keep `--dry-run` as a habit,
and note that `--dangerously-skip-permissions` in the respawn command carries
exactly the risk its name says. Use at your own risk.
