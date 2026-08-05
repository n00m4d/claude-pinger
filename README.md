# claude-pinger

A small bot that runs **scheduled Claude tasks** at times you choose. It started
as a way to **anchor your Claude 5-hour usage windows** (fire a cheap "ping" so
your window *starts* when you want it), and now runs any number of configurable
tasks — including a **research task** that runs a prompt and commits the answer
to a git repo.

Pure Python 3.11+ standard library — no `pip install` needed. Meant to run in a
`tmux` session on your server.

## Tasks

The bot runs a list of `[[task]]`s defined in `config.toml`. Each task has a
`type`, its own schedule (`times` + `timezone`), and type-specific options. Two
types ship today:

### `type = "ping"` — anchor the 5-hour window

A Claude usage window **starts with your first message** and lasts 5 hours. You
**cannot** force a brand-new window open while the previous one is still active.
So at each scheduled time a ping task:

1. Sends a ping via `claude -p "..." --output-format json` (cheapest model, so
   it costs fractions of a cent).
2. **Checks the result.** If the ping failed (network/login/transient), it
   retries (`max_attempts`). This is the "if it didn't work, ping again".
3. Inspects window state:
   - If enough time passed since the last window, this ping **started a fresh
     window**, anchored at the ping time.
   - If the ping landed **inside** a still-active window (so it did *not* open a
     new one) and `realign = true`, it schedules a one-shot ping for the moment
     that window expires — re-anchoring the next window as close to your target
     time as possible.

### `type = "research"` — run a prompt, commit to a repo

At each scheduled time the research task:

1. Runs your `prompt` through Claude (usually a stronger model + longer timeout),
   retrying on failure like the ping task.
2. Writes the answer into `repo_path/output_file` (the filename supports
   `{date}` / `{datetime}` / `{time}` / `{task}` placeholders). `append = true`
   grows a single file instead of writing one per run.
3. `git add` + `git commit` (skipping cleanly if nothing changed), and
   `git push` if `git_push = true`.

To let the research run browse the web, allow the tools via `extra_args`, e.g.
`["--allowed-tools", "WebSearch WebFetch", "--permission-mode", "acceptEdits"]`
(check `claude --help` for the exact flags on your version).

Any successful Claude call (ping **or** research) counts as window activity, so
the shared window state stays accurate across all tasks. State (current window,
per-task run counts) is persisted in `state.json`, so the bot survives restarts.

## Configure

Copy `config.example.toml` to `config.toml` and edit. Shared settings live in
`[defaults]`; each task can override them. A minimal two-task setup:

```toml
[defaults]
timezone   = "Europe/Berlin"   # task `times` are read in THIS zone
claude_bin = "claude"          # absolute path if PATH isn't set in tmux
model      = "claude-haiku-4-5-20251001"

[window]
hours = 5

[[task]]
name = "anchor-ping"
type = "ping"
enabled = true
times = ["06:30", "11:30", "16:30"]   # ~back-to-back 5h windows
prompt = "Reply with exactly: pong"
realign = true

[[task]]
name = "daily-research"
type = "research"
enabled = true
times = ["07:00"]
model = "claude-sonnet-4-6"
timeout_seconds = 900
prompt = "Research today's most important AI news and write a markdown briefing."
extra_args = ["--allowed-tools", "WebSearch WebFetch", "--permission-mode", "acceptEdits"]
repo_path = "~/research-journal"      # a git clone you can push to
output_file = "briefings/{date}.md"
commit_message = "research briefing {date}"
git_push = true
git_remote = "origin"
git_branch = ""                        # empty = push current branch (HEAD)
```

**Timezone:** set `defaults.timezone` (or per-task `timezone`) to an IANA name
(`Europe/Berlin`, `America/New_York`, `Asia/Tbilisi`, …) so times mean *your*
local time, not the server's. DST is handled automatically. Leave it `""` to use
the server clock — which on this box is **UTC**.

> If `claude` isn't on `PATH` inside tmux, set an absolute path:
> `claude_bin = "/home/dev/.nvm/versions/node/v24.13.1/bin/claude"`

The old single-ping config layout (`[ping]` / `[schedule]` / `[retry]`) is still
read for backward compatibility — it's treated as one ping task named `ping`.

## Run

Quick test first (no waiting, no API calls, no git writes):

```bash
python3 pinger.py --list                  # show configured tasks
python3 pinger.py --status                # window + per-task status / next fire
python3 pinger.py --once --dry-run        # show what every enabled task would do
python3 pinger.py --run daily-research    # fire one named task now (for real)
```

Run for real in tmux:

```bash
./run.sh                               # creates/attaches tmux session 'claude-pinger'
# detach without stopping it:  Ctrl-b  then  d
# reattach later:              tmux attach -t claude-pinger
# stop it:                     tmux attach, then Ctrl-c  (graceful)
```

## CLI

| Command | Effect |
|---|---|
| `python3 pinger.py` | Run the scheduling loop (the normal mode). |
| `python3 pinger.py --list` | List configured tasks and exit. |
| `python3 pinger.py --status` | Print window state and per-task next fire. |
| `python3 pinger.py --once` | Run every enabled task once now and exit. |
| `python3 pinger.py --run NAME` | Run the named task once now (repeatable). |
| `python3 pinger.py --dry-run` | Don't call Claude / touch git; log what would happen. |
| `python3 pinger.py -c other.toml` | Use a different config file. |
| `python3 pinger.py -v` | Verbose logging. |

Logs stream to stdout (visible in the tmux pane) and to `pinger.log`.

## Notes

- Pings use the cheapest model and a 1-word prompt purely to *start the shared
  window* — they barely touch your token budget.
- The research task commits real files to a real repo and can `git push`. Point
  it at a repo you own; test with `--run <task> --dry-run` first.
- This automates **your own** account doing **your own** usage. Keep an eye on
  Anthropic's usage policies for your plan.
