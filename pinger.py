#!/usr/bin/env python3
"""
claude-pinger — anchor your Claude 5-hour usage windows.

A long-running bot (meant to live in a tmux session) that fires a cheap "ping"
to Claude at configured local times so that your 5-hour rate-limit window
*starts* when you want it to (e.g. 08:00 every morning).

How the windows work, and what this bot can/can't do:
  * A window starts with your first message and lasts `window.hours` (5h today).
  * You cannot force a *new* window open while the previous one is still active.
  * So at each scheduled time the bot sends a ping and inspects the result:
      - ping failed (network/login/transient)  -> retry with backoff
      - ping succeeded, gap since last window >= window length
            -> this ping STARTED a fresh window, anchored at the ping time
      - ping succeeded but we're still inside an earlier window
            -> it did NOT start a new window. If `schedule.realign` is on,
               schedule a one-shot ping for the instant that window expires so
               the *next* window re-anchors as close to your target as possible.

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
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    # ping
    model: str = "claude-haiku-4-5-20251001"
    prompt: str = "Reply with exactly: pong"
    timeout_seconds: int = 120
    extra_args: list[str] = field(default_factory=list)
    claude_bin: str = "claude"
    # retry
    max_attempts: int = 3
    backoff_seconds: int = 60
    # window
    window_hours: float = 5.0
    # schedule
    times: list[str] = field(default_factory=lambda: ["08:00"])
    timezone: str | None = None  # IANA name, e.g. "Europe/Berlin"; None = server local
    tz: tzinfo | None = None     # resolved tzinfo (None = server local time)
    realign: bool = True
    realign_buffer_seconds: int = 30
    # paths
    state_file: Path = HERE / "state.json"
    log_file: Path = HERE / "pinger.log"

    @staticmethod
    def load(path: Path) -> "Config":
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
        ping = raw.get("ping", {})
        retry = raw.get("retry", {})
        window = raw.get("window", {})
        sched = raw.get("schedule", {})
        paths = raw.get("paths", {})

        def resolve(p: str | None, default: Path) -> Path:
            if not p:
                return default
            pp = Path(os.path.expanduser(p))
            return pp if pp.is_absolute() else (path.parent / pp)

        cfg = Config(
            model=ping.get("model", Config.model),
            prompt=ping.get("prompt", Config.prompt),
            timeout_seconds=int(ping.get("timeout_seconds", Config.timeout_seconds)),
            extra_args=list(ping.get("extra_args", [])),
            claude_bin=ping.get("claude_bin", Config.claude_bin),
            max_attempts=int(retry.get("max_attempts", Config.max_attempts)),
            backoff_seconds=int(retry.get("backoff_seconds", Config.backoff_seconds)),
            window_hours=float(window.get("hours", Config.window_hours)),
            times=list(sched.get("times", ["08:00"])),
            timezone=sched.get("timezone") or None,
            realign=bool(sched.get("realign", True)),
            realign_buffer_seconds=int(sched.get("realign_buffer_seconds", 30)),
            state_file=resolve(paths.get("state_file"), HERE / "state.json"),
            log_file=resolve(paths.get("log_file"), HERE / "pinger.log"),
        )
        cfg._validate()
        return cfg

    def _validate(self) -> None:
        for t in self.times:
            parse_hhmm(t)  # raises on bad format
        if self.timezone:
            try:
                self.tz = ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(
                    f"unknown schedule.timezone {self.timezone!r} "
                    "(use an IANA name like 'Europe/Berlin')"
                ) from exc
        else:
            self.tz = None  # naive/local server time
        if self.window_hours <= 0:
            raise ValueError("window.hours must be > 0")
        if self.max_attempts < 1:
            raise ValueError("retry.max_attempts must be >= 1")

    @property
    def tz_label(self) -> str:
        if self.tz is not None:
            return self.timezone or str(self.tz)
        return f"server local ({datetime.now().astimezone().strftime('%Z')})"


def parse_hhmm(s: str) -> dtime:
    try:
        hh, mm = s.strip().split(":")
        return dtime(int(hh), int(mm))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"bad time {s!r}, expected 'HH:MM'") from exc


# --------------------------------------------------------------------------- #
# State (persisted across restarts)
# --------------------------------------------------------------------------- #
@dataclass
class State:
    path: Path
    window_start: float | None = None  # epoch seconds of current window's first ping
    last_ping: float | None = None
    last_ping_ok: bool | None = None
    pings_sent: int = 0

    @staticmethod
    def load(path: Path) -> "State":
        st = State(path=path)
        if path.exists():
            try:
                data = json.loads(path.read_text())
                st.window_start = data.get("window_start")
                st.last_ping = data.get("last_ping")
                st.last_ping_ok = data.get("last_ping_ok")
                st.pings_sent = data.get("pings_sent", 0)
            except (json.JSONDecodeError, OSError) as exc:
                logging.warning("could not read state file (%s); starting fresh", exc)
        return st

    def save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "window_start": self.window_start,
                    "last_ping": self.last_ping,
                    "last_ping_ok": self.last_ping_ok,
                    "pings_sent": self.pings_sent,
                },
                indent=2,
            )
        )
        tmp.replace(self.path)


# --------------------------------------------------------------------------- #
# Pinging
# --------------------------------------------------------------------------- #
@dataclass
class PingResult:
    ok: bool
    result_text: str = ""
    cost_usd: float | None = None
    session_id: str | None = None
    error: str = ""


def send_ping(cfg: Config, dry_run: bool = False) -> PingResult:
    cmd = [
        cfg.claude_bin,
        "-p",
        cfg.prompt,
        "--model",
        cfg.model,
        "--output-format",
        "json",
        *cfg.extra_args,
    ]
    if dry_run:
        logging.info("[dry-run] would run: %s", " ".join(cmd))
        return PingResult(ok=True, result_text="(dry-run)")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=cfg.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return PingResult(ok=False, error=f"timeout after {cfg.timeout_seconds}s")
    except FileNotFoundError:
        return PingResult(ok=False, error=f"binary not found: {cfg.claude_bin!r}")

    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        return PingResult(ok=False, error=f"exit {proc.returncode}: {msg[:400]}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return PingResult(ok=False, error=f"unparseable output: {proc.stdout[:400]}")

    ok = (not data.get("is_error", False)) and data.get("subtype") == "success"
    return PingResult(
        ok=ok,
        result_text=str(data.get("result", "")).strip(),
        cost_usd=data.get("total_cost_usd"),
        session_id=data.get("session_id"),
        error="" if ok else f"api error: {data.get('api_error_status')}",
    )


def ping_with_retries(cfg: Config, stop: "ShutdownFlag", dry_run: bool) -> PingResult:
    """Send a ping; retry on failure up to max_attempts. This is the
    'check it worked, if not ping again' behavior."""
    last = PingResult(ok=False, error="no attempt made")
    for attempt in range(1, cfg.max_attempts + 1):
        logging.info("ping attempt %d/%d ...", attempt, cfg.max_attempts)
        last = send_ping(cfg, dry_run=dry_run)
        if last.ok:
            cost = f"${last.cost_usd:.5f}" if last.cost_usd is not None else "n/a"
            logging.info(
                "ping OK (reply=%r, cost=%s, session=%s)",
                last.result_text[:60],
                cost,
                last.session_id,
            )
            return last
        logging.warning("ping FAILED: %s", last.error)
        if attempt < cfg.max_attempts:
            if stop.sleep(cfg.backoff_seconds):
                break  # shutdown during backoff
    return last


# --------------------------------------------------------------------------- #
# Window bookkeeping
# --------------------------------------------------------------------------- #
def record_ping(
    cfg: Config, state: State, res: PingResult, now: float, dry_run: bool = False
) -> float | None:
    """Update window state after a successful ping. Returns the epoch time at
    which a realign ping should fire, or None. A dry run computes/logs the same
    decisions but never persists state."""
    if dry_run:
        window_len = cfg.window_hours * 3600
        inside = state.window_start is not None and now < state.window_start + window_len
        if res.ok and inside and cfg.realign:
            return state.window_start + window_len + cfg.realign_buffer_seconds
        return None

    state.last_ping = now
    state.last_ping_ok = res.ok
    if not res.ok:
        state.save()
        return None

    state.pings_sent += 1
    window_len = cfg.window_hours * 3600
    inside_existing = (
        state.window_start is not None and now < state.window_start + window_len
    )

    realign_at: float | None = None
    if inside_existing:
        expires = state.window_start + window_len
        logging.info(
            "ping landed INSIDE an active window (started %s, expires %s) "
            "-> it did not open a new window.",
            fmt(state.window_start),
            fmt(expires),
        )
        if cfg.realign:
            realign_at = expires + cfg.realign_buffer_seconds
            logging.info("realign scheduled for %s (window expiry).", fmt(realign_at))
    else:
        state.window_start = now
        logging.info(
            "NEW window started, anchored at %s, expires %s.",
            fmt(now),
            fmt(now + window_len),
        )

    state.save()
    return realign_at


_DISPLAY_TZ: tzinfo | None = None  # set once at startup from config


def fmt(epoch: float | None) -> str:
    if epoch is None:
        return "never"
    return datetime.fromtimestamp(epoch, _DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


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


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run_loop(cfg: Config, dry_run: bool) -> None:
    state = State.load(cfg.state_file)
    stop = ShutdownFlag()
    realign_at: float | None = None

    logging.info("claude-pinger started.")
    logging.info("  scheduled times : %s  [%s]", ", ".join(cfg.times), cfg.tz_label)
    logging.info("  window length   : %.2f h", cfg.window_hours)
    logging.info("  model / prompt  : %s / %r", cfg.model, cfg.prompt)
    logging.info("  realign         : %s", cfg.realign)
    logging.info("  state file      : %s", cfg.state_file)
    if state.window_start:
        logging.info(
            "  resuming: current window %s -> %s",
            fmt(state.window_start),
            fmt(state.window_start + cfg.window_hours * 3600),
        )

    while not stop.stopped:
        next_daily = next_daily_fire(cfg.times, cfg.tz)
        next_daily_epoch = next_daily.timestamp()

        # Pick the earliest of the next daily fire and a pending realign.
        if realign_at is not None and realign_at < next_daily_epoch:
            target, kind = realign_at, "realign"
        else:
            target, kind = next_daily_epoch, "scheduled"

        wait = target - time.time()
        logging.info("next %s ping at %s (in %s).", kind, fmt(target), human(wait))
        if stop.sleep(max(0.0, wait)):
            break

        logging.info("=== firing %s ping ===", kind)
        res = ping_with_retries(cfg, stop, dry_run)
        new_realign = record_ping(cfg, state, res, time.time(), dry_run=dry_run)

        if kind == "realign":
            realign_at = None  # consumed
        if new_realign is not None:
            realign_at = new_realign

    logging.info("claude-pinger stopped. total pings sent: %d", state.pings_sent)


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


def cmd_status(cfg: Config) -> None:
    state = State.load(cfg.state_file)
    window_len = cfg.window_hours * 3600
    now = time.time()
    print(f"pings sent        : {state.pings_sent}")
    print(f"last ping         : {fmt(state.last_ping)} (ok={state.last_ping_ok})")
    if state.window_start and now < state.window_start + window_len:
        print(f"current window    : {fmt(state.window_start)} -> "
              f"{fmt(state.window_start + window_len)}")
        print(f"  expires in      : {human(state.window_start + window_len - now)}")
    else:
        print("current window    : none active")
    print(f"timezone          : {cfg.tz_label}")
    nd = next_daily_fire(cfg.times, cfg.tz)
    print(f"next scheduled    : {fmt(nd.timestamp())} (in {human(nd.timestamp() - now)})")


def main() -> int:
    ap = argparse.ArgumentParser(description="Anchor Claude 5-hour usage windows.")
    ap.add_argument("-c", "--config", default=str(HERE / "config.toml"),
                    help="path to config.toml")
    ap.add_argument("--once", action="store_true",
                    help="fire a single ping now (with retries) and exit")
    ap.add_argument("--status", action="store_true",
                    help="print window/schedule status and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="don't actually call claude; log what would happen")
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

    if args.status:
        cmd_status(cfg)
        return 0

    if args.once:
        stop = ShutdownFlag()
        res = ping_with_retries(cfg, stop, args.dry_run)
        state = State.load(cfg.state_file)
        record_ping(cfg, state, res, time.time(), dry_run=args.dry_run)
        return 0 if res.ok else 1

    run_loop(cfg, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
