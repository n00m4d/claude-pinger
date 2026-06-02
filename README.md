# claude-pinger

A small bot that **anchors your Claude 5-hour usage windows** by sending a cheap
"ping" to Claude at times you choose (e.g. 08:00 every morning). Start your
window when *you* want it, so the full 5 hours line up with when you actually
work.

Pure Python 3.11+ standard library — no `pip install` needed. Meant to run in a
`tmux` session on your server.

## How it works

A Claude usage window **starts with your first message** and lasts 5 hours. You
**cannot** force a brand-new window open while the previous one is still active.
So at each scheduled time the bot:

1. Sends a ping via `claude -p "..." --output-format json` (cheapest model, so
   it costs fractions of a cent).
2. **Checks the result.** If the ping failed (network/login/transient), it
   retries (`retry.max_attempts`). This is the "if it didn't work, ping again".
3. Inspects window state:
   - If enough time passed since the last window, this ping **started a fresh
     window**, anchored at the ping time.
   - If the ping landed **inside** a still-active window (so it did *not* open a
     new one) and `realign = true`, it schedules a one-shot ping for the moment
     that window expires — re-anchoring the next window as close to your target
     time as possible.

State (current window, last ping, counts) is persisted in `state.json`, so the
bot survives restarts.

## Configure

Edit `config.toml`. The main knob is the schedule:

```toml
[schedule]
timezone = "Europe/Berlin"      # times below are read in THIS zone
times = ["08:00"]               # one ping each morning at 8am Berlin time
# times = ["08:00", "13:00", "18:00", "23:00"]   # ~back-to-back all day
```

**Timezone:** set `schedule.timezone` to an IANA name (`Europe/Berlin`,
`America/New_York`, `Asia/Tbilisi`, …) so your times mean *your* local time, not
the server's. DST is handled automatically. Leave it `""` to use the server
clock — which on this box is **UTC**, so `08:00` would otherwise fire at 08:00
UTC. `python3 pinger.py --status` prints the active timezone and the next fire
time so you can confirm.

> If `claude` isn't on `PATH` inside tmux, set an absolute path:
> `claude_bin = "/home/dev/.nvm/versions/node/v24.13.1/bin/claude"`

## Run

Quick test first (no waiting):

```bash
python3 pinger.py --dry-run --once     # show what it would do, no API call
python3 pinger.py --once               # fire one real ping now
python3 pinger.py --status             # show window + next scheduled ping
```

Run for real in tmux:

```bash
./run.sh                               # creates/attaches tmux session 'claude-pinger'
# detach without stopping it:  Ctrl-b  then  d
# reattach later:              tmux attach -t claude-pinger
# stop it:                     tmux attach, then Ctrl-c  (graceful)
```

Or manually:

```bash
tmux new -s claude-pinger
python3 pinger.py        # then Ctrl-b d to detach
```

## CLI

| Command | Effect |
|---|---|
| `python3 pinger.py` | Run the scheduling loop (the normal mode). |
| `python3 pinger.py --once` | Fire a single ping now (with retries) and exit. |
| `python3 pinger.py --status` | Print window state and next scheduled ping. |
| `python3 pinger.py --dry-run` | Don't call Claude; just log what would happen. |
| `python3 pinger.py -c other.toml` | Use a different config file. |
| `python3 pinger.py -v` | Verbose logging. |

Logs stream to stdout (visible in the tmux pane) and to `pinger.log`.

## Notes

- Pings use the cheapest model and a 1-word prompt purely to *start the shared
  window* — they barely touch your token budget.
- This automates **your own** account doing **your own** usage. Keep an eye on
  Anthropic's usage policies for your plan.
