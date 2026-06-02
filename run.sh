#!/usr/bin/env bash
# Convenience launcher. Starts the pinger in a dedicated tmux session named
# "claude-pinger" (creating it if needed, attaching if it already exists).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="claude-pinger"

if tmux has-session -t "$SESSION" 2>/dev/null; then
  echo "Session '$SESSION' already running. Attaching..."
  exec tmux attach -t "$SESSION"
fi

echo "Starting '$SESSION' in tmux..."
tmux new-session -d -s "$SESSION" "cd '$DIR' && exec python3 pinger.py"
echo "Done. Attach with:  tmux attach -t $SESSION"
echo "Detach inside tmux with:  Ctrl-b then d"
