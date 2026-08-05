#!/usr/bin/env python3
"""
claude-pinger — run scheduled Claude tasks (anchor usage windows, and more).

A long-running bot (meant to live in a tmux session) that fires a set of
configurable scheduled *tasks* at chosen local times. Each task is defined in
`config.toml` as a `[[task]]` table with its own `type`, schedule and options.

Two task types ship today:

  * ping     — fire a cheap "ping" to Claude so that your 5-hour rate-limit
               window *starts* when you want it to (e.g. 08:00 every morning).
               This is the original behavior; it also realigns windows.
  * research — run a (usually larger) Claude prompt, write the answer into a
               file inside a git repo, then commit and (optionally) push. Handy
               for a daily research note dropped into a private journal repo.

How the 5-hour windows work, and what the ping task can/can't do:
  * A window starts with your first message and lasts `window.hours` (5h today).
  * You cannot force a *new* window open while the previous one is still active.
  * So at each scheduled time a ping task sends a ping and inspects the result:
      - ping failed (network/login/transient)  -> retry with backoff
      - ping succeeded, gap since last window >= window length
            -> this ping STARTED a fresh window, anchored at the ping time
      - ping succeeded but we're still inside an earlier window
            -> it did NOT start a new window. If the task's `realign` is on,
               schedule a one-shot ping for the instant that window expires so
               the *next* window re-anchors as close to your target as possible.
  Any successful Claude call (ping OR research) counts as window activity, so the
  shared window state stays accurate across all tasks.

Stdlib only (Python 3.11+ for tomllib). No third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def parse_hhmm(s: str) -> dtime:
    try:
        hh, mm = s.strip().split(":")
        return dtime(int(hh), int(mm))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"bad time {s!r}, expected 'HH:MM'") from exc


def resolve_tz(name: str | None) -> tzinfo | None:
    """Resolve an IANA name to a tzinfo. None/"" => server local time."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"unknown timezone {name!r} (use an IANA name like 'Europe/Berlin')"
        ) from exc


def render_template(s: str, task_name: str, now_dt: datetime) -> str:
    """Expand {date}/{datetime}/{time}/{task} placeholders in a string."""
    return s.format(
        date=now_dt.strftime("%Y-%m-%d"),
        datetime=now_dt.strftime("%Y-%m-%d_%H-%M-%S"),
        time=now_dt.strftime("%H-%M"),
        task=task_name,
    )


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Defaults:
    """Shared defaults that individual tasks inherit unless they override."""
    claude_bin: str = "claude"
    timezone: str | None = None
    model: str = "claude-haiku-4-5-20251001"
    timeout_seconds: int = 120
    max_attempts: int = 3
    backoff_seconds: int = 60


@dataclass
class TaskBase:
    # identity / schedule
    name: str = ""
    times: list[str] = field(default_factory=list)
    timezone: str | None = None
    tz: tzinfo | None = None  # resolved
    enabled: bool = True
    # claude invocation
    claude_bin: str = "claude"
    model: str = "claude-haiku-4-5-20251001"
    prompt: str = "Reply with exactly: pong"
    timeout_seconds: int = 120
    extra_args: list[str] = field(default_factory=list)
    # retry
    max_attempts: int = 3
    backoff_seconds: int = 60

    TYPE: str = "base"

    def next_fire(self) -> datetime:
        return next_daily_fire(self.times, self.tz)

    def run(self, ctx: "RunContext") -> "RunOutcome":
        raise NotImplementedError

    def describe(self) -> str:
        return f"{self.name} ({self.TYPE})"


@dataclass
class PingTask(TaskBase):
    realign: bool = True
    realign_buffer_seconds: int = 30
    TYPE: str = "ping"

    def run(self, ctx: "RunContext") -> "RunOutcome":
        res = run_claude_with_retries(self, ctx.stop, ctx.dry_run)
        now = time.time()
        window_len = ctx.cfg.window_hours * 3600

        if ctx.dry_run:
            inside = (
                ctx.state.window_start is not None
                and now < ctx.state.window_start + window_len
            )
            follow = None
            if res.ok and inside and self.realign:
                follow = ctx.state.window_start + window_len + self.realign_buffer_seconds
                logging.info("[dry-run] would schedule realign for %s", fmt(follow))
            return RunOutcome(res.ok, follow)

        ctx.state.record_run(self.name, now, res.ok)
        follow = None
        if res.ok:
            inside, expires = note_activity(ctx.cfg, ctx.state, now)
            if inside:
                logging.info(
                    "ping landed INSIDE an active window (expires %s) "
                    "-> it did not open a new window.",
                    fmt(expires),
                )
                if self.realign:
                    follow = expires + self.realign_buffer_seconds
                    logging.info("realign scheduled for %s (window expiry).", fmt(follow))
            else:
                logging.info(
                    "NEW window started, anchored at %s, expires %s.",
                    fmt(now),
                    fmt(expires),
                )
        ctx.state.save()
        return RunOutcome(res.ok, follow)


@dataclass
class ResearchTask(TaskBase):
    repo_path: Path = HERE
    output_file: str = "reports/{date}.md"
    append: bool = False
    commit_message: str = "research: {date}"
    git_push: bool = True
    git_remote: str = "origin"
    git_branch: str | None = None  # None => current branch (HEAD)
    TYPE: str = "research"

    def run(self, ctx: "RunContext") -> "RunOutcome":
        res = run_claude_with_retries(self, ctx.stop, ctx.dry_run)
        now = time.time()
        now_dt = datetime.now(self.tz)
        out_rel = render_template(self.output_file, self.name, now_dt)
        out_path = self.repo_path / out_rel
        commit_msg = render_template(self.commit_message, self.name, now_dt)

        if not res.ok:
            logging.warning("research task %r failed: %s", self.name, res.error)
            if not ctx.dry_run:
                ctx.state.record_run(self.name, now, False)
                ctx.state.save()
            return RunOutcome(False)

        content = res.result_text
        if ctx.dry_run:
            logging.info(
                "[dry-run] would write %d chars to %s", len(content), out_path
            )
            logging.info(
                "[dry-run] would commit %r%s",
                commit_msg,
                f" and push to {self.git_remote}" if self.git_push else " (no push)",
            )
            return RunOutcome(True)

        try:
            write_output(out_path, content, append=self.append, when=now_dt)
            logging.info("research: wrote %d chars to %s", len(content), out_path)
        except OSError as exc:
            logging.error("research: could not write %s: %s", out_path, exc)
            ctx.state.record_run(self.name, now, False)
            ctx.state.save()
            return RunOutcome(False)

        git_commit_push(self, out_rel, commit_msg)
        note_activity(ctx.cfg, ctx.state, now)  # research also touches the window
        ctx.state.record_run(self.name, now, True)
        ctx.state.save()
        return RunOutcome(True)


@dataclass
class Config:
    defaults: Defaults = field(default_factory=Defaults)
    tasks: list[TaskBase] = field(default_factory=list)
    window_hours: float = 5.0
    state_file: Path = HERE / "state.json"
    log_file: Path = HERE / "pinger.log"
    tz: tzinfo | None = None  # display/default tz

    # --------------------------------------------------------------------- #
    @staticmethod
    def load(path: Path) -> "Config":
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)

        def resolve_path(p: str | None, default: Path) -> Path:
            if not p:
                return default
            pp = Path(os.path.expanduser(p))
            return pp if pp.is_absolute() else (path.parent / pp)

        # ----- shared defaults (new [defaults] table, with legacy fallbacks)
        d = raw.get("defaults", {})
        legacy_ping = raw.get("ping", {})
        legacy_retry = raw.get("retry", {})
        legacy_sched = raw.get("schedule", {})
        defaults = Defaults(
            claude_bin=d.get("claude_bin", legacy_ping.get("claude_bin", Defaults.claude_bin)),
            timezone=d.get("timezone", legacy_sched.get("timezone")) or None,
            model=d.get("model", legacy_ping.get("model", Defaults.model)),
            timeout_seconds=int(d.get("timeout_seconds", legacy_ping.get("timeout_seconds", Defaults.timeout_seconds))),
            max_attempts=int(d.get("max_attempts", legacy_retry.get("max_attempts", Defaults.max_attempts))),
            backoff_seconds=int(d.get("backoff_seconds", legacy_retry.get("backoff_seconds", Defaults.backoff_seconds))),
        )

        window = raw.get("window", {})
        paths = raw.get("paths", {})

        cfg = Config(
            defaults=defaults,
            window_hours=float(window.get("hours", Config.window_hours)),
            state_file=resolve_path(paths.get("state_file"), HERE / "state.json"),
            log_file=resolve_path(paths.get("log_file"), HERE / "pinger.log"),
            tz=resolve_tz(defaults.timezone),
        )

        raw_tasks = raw.get("task", [])
        if raw_tasks:
            cfg.tasks = [_build_task(t, defaults, path.parent) for t in raw_tasks]
        else:
            # Legacy single-ping config: synthesize one ping task.
            cfg.tasks = [_legacy_ping_task(legacy_ping, legacy_sched, defaults)]

        cfg._validate()
        return cfg

    def _validate(self) -> None:
        if self.window_hours <= 0:
            raise ValueError("window.hours must be > 0")
        names = set()
        for t in self.tasks:
            if not t.name:
                raise ValueError("every task needs a non-empty name")
            if t.name in names:
                raise ValueError(f"duplicate task name {t.name!r}")
            names.add(t.name)
            if t.enabled and not t.times:
                raise ValueError(f"enabled task {t.name!r} has no times")
            for hhmm in t.times:
                parse_hhmm(hhmm)
            if t.max_attempts < 1:
                raise ValueError(f"task {t.name!r}: max_attempts must be >= 1")
            if isinstance(t, ResearchTask) and not t.prompt.strip():
                raise ValueError(f"research task {t.name!r} needs a prompt")

    def enabled_tasks(self) -> list[TaskBase]:
        return [t for t in self.tasks if t.enabled]

    def task_by_name(self, name: str) -> TaskBase | None:
        return next((t for t in self.tasks if t.name == name), None)

    @property
    def tz_label(self) -> str:
        if self.tz is not None:
            return self.defaults.timezone or str(self.tz)
        return f"server local ({datetime.now().astimezone().strftime('%Z')})"


def _common_task_kwargs(raw: dict, defaults: Defaults) -> dict:
    tz_name = raw.get("timezone", defaults.timezone) or None
    return dict(
        name=raw.get("name", ""),
        times=list(raw.get("times", [])),
        timezone=tz_name,
        tz=resolve_tz(tz_name),
        enabled=bool(raw.get("enabled", True)),
        claude_bin=raw.get("claude_bin", defaults.claude_bin),
        model=raw.get("model", defaults.model),
        timeout_seconds=int(raw.get("timeout_seconds", defaults.timeout_seconds)),
        extra_args=list(raw.get("extra_args", [])),
        max_attempts=int(raw.get("max_attempts", defaults.max_attempts)),
        backoff_seconds=int(raw.get("backoff_seconds", defaults.backoff_seconds)),
    )


def _build_task(raw: dict, defaults: Defaults, cfg_dir: Path) -> TaskBase:
    ttype = raw.get("type", "ping")
    common = _common_task_kwargs(raw, defaults)

    if ttype == "ping":
        return PingTask(
            **common,
            prompt=raw.get("prompt", "Reply with exactly: pong"),
            realign=bool(raw.get("realign", True)),
            realign_buffer_seconds=int(raw.get("realign_buffer_seconds", 30)),
        )

    if ttype == "research":
        repo_raw = raw.get("repo_path")
        if not repo_raw:
            raise ValueError(f"research task {common['name']!r} needs repo_path")
        repo = Path(os.path.expanduser(repo_raw))
        if not repo.is_absolute():
            repo = cfg_dir / repo
        if "prompt" not in raw:
            raise ValueError(f"research task {common['name']!r} needs a prompt")
        return ResearchTask(
            **common,
            prompt=raw["prompt"],
            repo_path=repo,
            output_file=raw.get("output_file", "reports/{date}.md"),
            append=bool(raw.get("append", False)),
            commit_message=raw.get("commit_message", "research: {date}"),
            git_push=bool(raw.get("git_push", True)),
            git_remote=raw.get("git_remote", "origin"),
            git_branch=(raw.get("git_branch") or None),
        )

    raise ValueError(f"unknown task type {ttype!r} (expected 'ping' or 'research')")


def _legacy_ping_task(ping: dict, sched: dict, defaults: Defaults) -> PingTask:
    """Build a single ping task from the pre-multitask config layout."""
    tz_name = sched.get("timezone") or None
    return PingTask(
        name="ping",
        times=list(sched.get("times", ["08:00"])),
        timezone=tz_name,
        tz=resolve_tz(tz_name),
        enabled=True,
        claude_bin=ping.get("claude_bin", defaults.claude_bin),
        model=ping.get("model", defaults.model),
        prompt=ping.get("prompt", "Reply with exactly: pong"),
        timeout_seconds=int(ping.get("timeout_seconds", defaults.timeout_seconds)),
        extra_args=list(ping.get("extra_args", [])),
        max_attempts=defaults.max_attempts,
        backoff_seconds=defaults.backoff_seconds,
        realign=bool(sched.get("realign", True)),
        realign_buffer_seconds=int(sched.get("realign_buffer_seconds", 30)),
    )


# --------------------------------------------------------------------------- #
# State (persisted across restarts)
# --------------------------------------------------------------------------- #
@dataclass
class State:
    path: Path
    window_start: float | None = None  # epoch of current window's first activity
    tasks: dict[str, dict] = field(default_factory=dict)  # name -> stats

    @staticmethod
    def load(path: Path) -> "State":
        st = State(path=path)
        if path.exists():
            try:
                data = json.loads(path.read_text())
                st.window_start = data.get("window_start")
                st.tasks = data.get("tasks", {}) or {}
            except (json.JSONDecodeError, OSError) as exc:
                logging.warning("could not read state file (%s); starting fresh", exc)
        return st

    def save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {"window_start": self.window_start, "tasks": self.tasks},
                indent=2,
            )
        )
        tmp.replace(self.path)

    def record_run(self, name: str, now: float, ok: bool) -> None:
        stats = self.tasks.setdefault(name, {"runs": 0})
        stats["last_run"] = now
        stats["last_ok"] = ok
        if ok:
            stats["runs"] = stats.get("runs", 0) + 1


def note_activity(cfg: Config, state: State, now: float) -> tuple[bool, float]:
    """Record that a successful Claude call happened at `now`. Opens a new window
    if none is active. Returns (was_inside_existing_window, window_expiry)."""
    window_len = cfg.window_hours * 3600
    inside = state.window_start is not None and now < state.window_start + window_len
    if inside:
        return True, state.window_start + window_len
    state.window_start = now
    return False, now + window_len


# --------------------------------------------------------------------------- #
# Running Claude
# --------------------------------------------------------------------------- #
@dataclass
class ClaudeResult:
    ok: bool
    result_text: str = ""
    cost_usd: float | None = None
    session_id: str | None = None
    error: str = ""
    api_error_status: int | None = None

    @property
    def is_auth_error(self) -> bool:
        """Auth failures don't heal on their own; retrying them is pointless."""
        return self.api_error_status in (401, 403)


def describe_cli_error(raw: str) -> tuple[str, int | None]:
    """Pull a human-readable message and api_error_status out of the CLI's
    output. It normally prints a JSON result object even when it fails, and the
    useful part ("Failed to authenticate...") sits well past the first 400
    characters — so parse it rather than dumping the raw blob."""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw.strip()[:400], None
    if not isinstance(data, dict):
        return raw.strip()[:400], None
    status = data.get("api_error_status")
    msg = str(data.get("result") or data.get("error") or "").strip()
    if status is not None:
        msg = f"{msg} (HTTP {status})" if msg else f"HTTP {status}"
    return (msg or raw.strip())[:400], status


def run_claude(task: TaskBase, dry_run: bool = False) -> ClaudeResult:
    cmd = [
        task.claude_bin,
        "-p",
        task.prompt,
        "--model",
        task.model,
        "--output-format",
        "json",
        *task.extra_args,
    ]
    if dry_run:
        logging.info("[dry-run] would run: %s", " ".join(cmd))
        return ClaudeResult(ok=True, result_text="(dry-run)")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=task.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return ClaudeResult(ok=False, error=f"timeout after {task.timeout_seconds}s")
    except FileNotFoundError:
        return ClaudeResult(ok=False, error=f"binary not found: {task.claude_bin!r}")

    if proc.returncode != 0:
        msg, status = describe_cli_error(proc.stdout or proc.stderr or "")
        return ClaudeResult(
            ok=False,
            error=f"exit {proc.returncode}: {msg}",
            api_error_status=status,
        )

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ClaudeResult(ok=False, error=f"unparseable output: {proc.stdout[:400]}")

    ok = (not data.get("is_error", False)) and data.get("subtype") == "success"
    status = data.get("api_error_status")
    return ClaudeResult(
        ok=ok,
        result_text=str(data.get("result", "")).strip(),
        cost_usd=data.get("total_cost_usd"),
        session_id=data.get("session_id"),
        error="" if ok else describe_cli_error(proc.stdout)[0],
        api_error_status=status,
    )


def run_claude_with_retries(
    task: TaskBase, stop: "ShutdownFlag", dry_run: bool
) -> ClaudeResult:
    """Run the task's Claude call; retry on failure up to max_attempts."""
    last = ClaudeResult(ok=False, error="no attempt made")
    for attempt in range(1, task.max_attempts + 1):
        logging.info("[%s] attempt %d/%d ...", task.name, attempt, task.max_attempts)
        last = run_claude(task, dry_run=dry_run)
        if last.ok:
            cost = f"${last.cost_usd:.5f}" if last.cost_usd is not None else "n/a"
            logging.info(
                "[%s] OK (reply=%r, cost=%s, session=%s)",
                task.name,
                last.result_text[:60],
                cost,
                last.session_id,
            )
            return last
        logging.warning("[%s] FAILED: %s", task.name, last.error)
        if last.is_auth_error:
            logging.error(
                "[%s] AUTHENTICATION FAILED (HTTP %s) — this will not recover on "
                "its own and every future run will fail the same way. Fix it with: "
                "%s /login   (then restart the pinger).",
                task.name,
                last.api_error_status,
                task.claude_bin,
            )
            break  # not transient: don't burn the remaining attempts
        if attempt < task.max_attempts:
            if stop.sleep(task.backoff_seconds):
                break  # shutdown during backoff
    return last


# --------------------------------------------------------------------------- #
# Research output + git
# --------------------------------------------------------------------------- #
def write_output(path: Path, content: str, append: bool, when: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if append and path.exists():
        header = f"\n\n---\n\n## {when.strftime('%Y-%m-%d %H:%M %Z')}\n\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(header + content + "\n")
    else:
        path.write_text(content + "\n", encoding="utf-8")


def run_git(repo: Path, args: list[str]) -> tuple[bool, str]:
    cmd = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logging.warning("git %s failed: %s", args[0] if args else "", exc)
        return False, ""
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        logging.warning("git %s -> exit %d: %s", " ".join(args), proc.returncode, detail[:300])
        return False, proc.stdout
    return True, proc.stdout


def git_commit_push(task: ResearchTask, rel_file: str, message: str) -> None:
    repo = task.repo_path
    if not (repo / ".git").exists():
        logging.error("research: %s is not a git repo; skipping commit", repo)
        return

    if not run_git(repo, ["add", rel_file])[0]:
        return

    ok, staged = run_git(repo, ["diff", "--cached", "--name-only"])
    if ok and not staged.strip():
        logging.info("research: no changes to commit in %s", repo)
        return

    if not run_git(repo, ["commit", "-m", message])[0]:
        return
    logging.info("research: committed %r", message)

    if task.git_push:
        target = [task.git_remote, task.git_branch] if task.git_branch else [task.git_remote, "HEAD"]
        if run_git(repo, ["push", *target])[0]:
            logging.info("research: pushed to %s", task.git_remote)


# --------------------------------------------------------------------------- #
# Time formatting
# --------------------------------------------------------------------------- #
_DISPLAY_TZ: tzinfo | None = None  # set once at startup from config


def fmt(epoch: float | None) -> str:
    if epoch is None:
        return "never"
    return datetime.fromtimestamp(epoch, _DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def human(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #
def next_daily_fire(times: list[str], tz: tzinfo | None) -> datetime:
    """Next occurrence of any scheduled HH:MM, interpreted in `tz`
    (None = server local). Returns a tz-aware datetime."""
    now_dt = datetime.now(tz)
    candidates = []
    for t in times:
        hm = parse_hhmm(t)
        today = now_dt.replace(hour=hm.hour, minute=hm.minute, second=0, microsecond=0)
        if today <= now_dt:
            today += timedelta(days=1)
        candidates.append(today)
    return min(candidates)


class ShutdownFlag:
    def __init__(self) -> None:
        self._stop = False
        signal.signal(signal.SIGINT, self._handle)
        signal.signal(signal.SIGTERM, self._handle)

    def _handle(self, *_a: Any) -> None:
        logging.info("shutdown signal received; will exit after current step.")
        self._stop = True

    @property
    def stopped(self) -> bool:
        return self._stop

    def sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`, waking early on shutdown. Returns True if a
        shutdown was requested."""
        deadline = time.time() + seconds
        while not self._stop and time.time() < deadline:
            time.sleep(min(1.0, deadline - time.time()))
        return self._stop


@dataclass
class RunContext:
    cfg: Config
    state: State
    stop: ShutdownFlag
    dry_run: bool
    kind: str = "scheduled"


@dataclass
class RunOutcome:
    ok: bool
    follow_up_at: float | None = None  # one-shot follow-up (e.g. ping realign)


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run_loop(cfg: Config, dry_run: bool) -> None:
    state = State.load(cfg.state_file)
    stop = ShutdownFlag()
    pending: dict[str, float] = {}  # task name -> one-shot follow-up epoch

    enabled = cfg.enabled_tasks()
    logging.info("claude-pinger started with %d enabled task(s).", len(enabled))
    for t in enabled:
        tz_label = t.timezone or cfg.tz_label
        logging.info("  - %s: times=%s [%s]", t.describe(), ", ".join(t.times), tz_label)
    logging.info("  window length : %.2f h", cfg.window_hours)
    logging.info("  state file    : %s", cfg.state_file)
    if state.window_start:
        logging.info(
            "  resuming: current window %s -> %s",
            fmt(state.window_start),
            fmt(state.window_start + cfg.window_hours * 3600),
        )

    if not enabled:
        logging.warning("no enabled tasks; nothing to do. exiting.")
        return

    while not stop.stopped:
        # Build the full event list: each task's next scheduled fire, plus any
        # pending one-shot follow-ups (realign).
        events: list[tuple[float, TaskBase, str]] = []
        for task in cfg.enabled_tasks():
            events.append((task.next_fire().timestamp(), task, "scheduled"))
        for name, when in pending.items():
            task = cfg.task_by_name(name)
            if task is not None:
                events.append((when, task, "realign"))

        events.sort(key=lambda e: e[0])
        target, task, kind = events[0]

        wait = target - time.time()
        logging.info(
            "next: [%s] %s at %s (in %s).", task.name, kind, fmt(target), human(wait)
        )
        if stop.sleep(max(0.0, wait)):
            break

        logging.info("=== firing [%s] %s ===", task.name, kind)
        outcome = task.run(RunContext(cfg, state, stop, dry_run, kind))

        if kind == "realign":
            pending.pop(task.name, None)  # consumed
        if outcome.follow_up_at is not None:
            pending[task.name] = outcome.follow_up_at

    logging.info("claude-pinger stopped.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def setup_logging(log_file: Path, verbose: bool) -> None:
    fmt_str = "%(asctime)s %(levelname)-7s %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(log_file))
    except OSError as exc:
        print(f"warning: cannot open log file {log_file}: {exc}", file=sys.stderr)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=fmt_str,
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def cmd_list(cfg: Config) -> None:
    print(f"tasks ({len(cfg.tasks)} total, timezone default: {cfg.tz_label}):")
    for t in cfg.tasks:
        flag = "on " if t.enabled else "off"
        tz_label = t.timezone or "(default)"
        line = f"  [{flag}] {t.name:<16} {t.TYPE:<9} times={','.join(t.times) or '-'} tz={tz_label}"
        if isinstance(t, ResearchTask):
            line += f"  -> {t.repo_path}/{t.output_file}"
        print(line)


def cmd_status(cfg: Config) -> None:
    state = State.load(cfg.state_file)
    window_len = cfg.window_hours * 3600
    now = time.time()
    if state.window_start and now < state.window_start + window_len:
        print(f"current window    : {fmt(state.window_start)} -> "
              f"{fmt(state.window_start + window_len)}")
        print(f"  expires in      : {human(state.window_start + window_len - now)}")
    else:
        print("current window    : none active")
    print(f"timezone          : {cfg.tz_label}")
    print("tasks:")
    for t in cfg.tasks:
        stats = state.tasks.get(t.name, {})
        last = fmt(stats.get("last_run"))
        runs = stats.get("runs", 0)
        last_ok = stats.get("last_ok")
        nxt = "-"
        if t.enabled and t.times:
            nf = t.next_fire().timestamp()
            nxt = f"{fmt(nf)} (in {human(nf - now)})"
        status = "off" if not t.enabled else "on"
        print(f"  {t.name} ({t.TYPE}) [{status}]")
        print(f"    runs={runs}  last={last} (ok={last_ok})")
        print(f"    next={nxt}")


def run_tasks_once(cfg: Config, names: list[str], dry_run: bool) -> int:
    state = State.load(cfg.state_file)
    stop = ShutdownFlag()
    if names:
        tasks = []
        for n in names:
            t = cfg.task_by_name(n)
            if t is None:
                print(f"no such task: {n!r}", file=sys.stderr)
                return 2
            tasks.append(t)
    else:
        tasks = cfg.enabled_tasks()

    all_ok = True
    for task in tasks:
        logging.info("=== running [%s] (%s) once ===", task.name, task.TYPE)
        outcome = task.run(RunContext(cfg, state, stop, dry_run, kind="manual"))
        all_ok = all_ok and outcome.ok
        if stop.stopped:
            break
    return 0 if all_ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Run scheduled Claude tasks.")
    ap.add_argument("-c", "--config", default=str(HERE / "config.toml"),
                    help="path to config.toml")
    ap.add_argument("--run", metavar="TASK", action="append", default=[],
                    help="run the named task once now and exit (repeatable)")
    ap.add_argument("--once", action="store_true",
                    help="run every enabled task once now and exit")
    ap.add_argument("--list", action="store_true",
                    help="list configured tasks and exit")
    ap.add_argument("--status", action="store_true",
                    help="print window/task status and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="don't actually call claude / touch git; log what would happen")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"config not found: {cfg_path}", file=sys.stderr)
        return 2
    try:
        cfg = Config.load(cfg_path)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    global _DISPLAY_TZ
    _DISPLAY_TZ = cfg.tz

    setup_logging(cfg.log_file, args.verbose)

    if args.list:
        cmd_list(cfg)
        return 0

    if args.status:
        cmd_status(cfg)
        return 0

    if args.run or args.once:
        return run_tasks_once(cfg, args.run, args.dry_run)

    run_loop(cfg, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
