"""Checks BookMyShow for the watches in watches.json and emails on:
  1. a new show that has seats,
  2. a known show going from sold out to available,
  3. seats being released in a known show (a price category's status or
     available count going up, e.g. blocked seats unblocked).

Single pass by default (fits a cron job). Set LOOP_INTERVAL_SECONDS and
LOOP_MAX_SECONDS to keep one process refreshing in a loop instead — see
.github/workflows/check.yml. `--dry-run` prints every show it read and what it
would email, and neither sends nor saves what it saw; `--checks N` repeats that
N times to measure how often BookMyShow can be read. `--test-email` only sends a
test email.

If BookMyShow says "too many requests", the wait it asks for is saved in
state.json and nothing is sent until it is over, not even by a later run."""

import argparse
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone

from bms_client import Show, extract_shows, fetch_raw_showtimes
from config import Watch, load_watches
from notifier import is_configured, send_email
from state import load_state, save_state
from showtimes_api import RateLimited, counts_summary, fetch_api_shows

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bms-checker")

# Seat-count increase in a category needed to alert (decreases never alert).
MIN_SEAT_INCREASE = 1
MAX_CONSECUTIVE_FAILURES = 10
DEFAULT_INTERVAL = 300
PAUSE_KEY = "_paused"
# BookMyShow's own labels, checked against a real reply on 2026-12-23.
STATUS_NAMES = {"0": "sold out", "1": "almost full", "2": "filling fast", "3": "available"}


def _status(code: str) -> str:
    return STATUS_NAMES.get(code, f"open (status {code})")


def _describe(show: Show) -> str:
    if show.statuses:
        return ", ".join(f"{n}: {_status(c)}" for n, c in show.statuses.items())
    return ", ".join(f"{n}: {c}" for n, c in show.categories.items())


def _released(prev: dict, show: Show) -> list[str]:
    changes = {}
    if "statuses" in prev:
        for name, code in show.statuses.items():
            old = prev["statuses"].get(name, "0")
            if old == "0" and code != "0":
                changes[name] = f"{name}: {_status(old)} -> {_status(code)}"
    if "categories" in prev:
        for name, count in show.categories.items():
            old_count = prev["categories"].get(name, 0)
            if count - old_count >= MIN_SEAT_INCREASE:
                changes[name] = f"{name}: {old_count} -> {count}"
    return list(changes.values())


def _paused_until(state: dict) -> datetime | None:
    pause = state.get(PAUSE_KEY)
    until = datetime.fromisoformat(pause["until"]) if pause else None
    return until if until and until > datetime.now(timezone.utc) else None


def _announce_pause() -> None:
    """Emails once per pause; if that fails, the next pass tries again."""
    state = load_state()
    if state[PAUSE_KEY]["emailed"]:
        return
    try:
        send_email("BMS alerts paused", f"{state[PAUSE_KEY]['reason']}. No seat alerts until then.")
    except Exception:
        log.exception("Failed to send the pause email; will retry next pass")
        return
    state[PAUSE_KEY]["emailed"] = True
    save_state(state)


def _fetch_shows(watch: Watch) -> tuple[list[Show], bool]:
    if watch.venue_code:
        return fetch_api_shows(watch)
    data = fetch_raw_showtimes(watch.event_code, watch.region_code)
    return extract_shows(data, watch.theatres), True


def _check_watch(watch: Watch, state: dict) -> tuple[bool, list[str]]:
    """Returns (fetch_ok, alert_lines). Mutates `state` with current values."""
    try:
        shows, ok = _fetch_shows(watch)
    except RateLimited as exc:
        log.error("%s", exc)
        shows, ok = exc.shows, False
        state[PAUSE_KEY] = {"until": exc.until.isoformat(), "reason": str(exc), "emailed": False}
        # Saved right away: the wait must hold even if this pass fails later.
        save_state({**load_state(), PAUSE_KEY: state[PAUSE_KEY]})
    except Exception:
        log.exception("Failed to fetch showtimes for %s (%s)", watch.movie, watch.city)
        return False, []

    if not shows:
        if ok:
            log.info("No shows found yet for %s in %s", watch.movie, watch.city)
        else:
            log.error("Couldn't read any shows for %s in %s", watch.movie, watch.city)
        return ok, []

    alerts = []
    for show in shows:
        key = f"{watch.event_code}|{show.id}"
        prev = state.get(key)
        label = f"{show.venue_name} — {show.date} {show.show_time}" + (f" {show.screen}" if show.screen else "")
        link = f"\n  {show.url}" if show.url else ""

        if show.available and not (prev or {}).get("available", False):
            kind = "NEW" if prev is None else "AVAILABLE AGAIN"
            seats = _describe(show)
            alerts.append(f"[{kind}] {label}" + (f" ({seats})" if seats else "") + link)
        elif prev is not None:
            released = _released(prev, show)
            if released:
                alerts.append(f"[SEATS RELEASED] {label} — " + "; ".join(released) + link)

        state[key] = {
            "available": show.available,
            "venue": show.venue_name,
            "date": show.date,
            "time": show.show_time,
            "categories": show.categories,
            "statuses": show.statuses,
        }

    log.info("Checked %d show(s) for %s in %s, %d alert(s)", len(shows), watch.movie, watch.city, len(alerts))
    return ok, alerts


def run_once(watches: list[Watch] | None = None, dry_run: bool = False) -> bool:
    """One pass over every watch. Returns False if any fetch failed or the
    email couldn't be sent (state is then not saved, so the alert is
    retried next pass)."""
    watches = watches if watches is not None else load_watches()
    state = load_state()
    if until := _paused_until(state):
        log.info("Not checking: BookMyShow asked us to wait until %s", until.isoformat(timespec="minutes"))
        if not dry_run:
            _announce_pause()
        return True
    state.pop(PAUSE_KEY, None)
    if dry_run:
        state = {}  # so it lists everything it can read
    ok = True
    sections = []

    for watch in watches:
        fetched, alerts = _check_watch(watch, state)
        ok = ok and fetched
        if alerts:
            sections.append(f"{watch.movie} ({watch.city}):\n" + "\n".join(alerts))
        if PAUSE_KEY in state:
            break

    if dry_run:
        for key, show in state.items():
            if key != PAUSE_KEY:
                log.info("Read: %s", show)
        log.info("Dry run, nothing sent. The email would be:\n%s", "\n\n".join(sections) or "(none)")
        return ok

    if sections:
        try:
            send_email("BMS alert: seats available", "\n\n".join(sections))
        except Exception:
            log.exception("Failed to send notification email; will retry next pass")
            return False
        log.info("Sent notification email (%d movie section(s))", len(sections))

    save_state(state)
    if PAUSE_KEY in state:
        _announce_pause()
    return ok


def run_loop(interval: float, max_runtime: float, run=run_once, sleep=time.sleep, clock=time.monotonic) -> int:
    """Starts `run` every `interval` seconds until `max_runtime` has elapsed.
    Transient failures are logged and tolerated; MAX_CONSECUTIVE_FAILURES in
    a row return 1 so the workflow run shows red."""
    start = clock()
    iteration = 0
    failures = 0
    code = 0
    reason = "max_runtime"

    try:
        while clock() - start < max_runtime:
            iteration += 1
            began = clock()
            ok = run()
            failures = 0 if ok else failures + 1
            took = clock() - began
            uptime = clock() - start
            log.info(
                "uptime=%dh%02dm iteration=%d ok=%s took=%.0fs",
                uptime // 3600, uptime % 3600 // 60, iteration, ok, took,
            )
            if failures >= MAX_CONSECUTIVE_FAILURES:
                reason, code = f"{failures} consecutive failures", 1
                break
            sleep(max(0, interval - took))
    except KeyboardInterrupt:
        reason = "interrupted (SIGTERM/SIGINT — runner stopped or cancelled)"

    uptime = clock() - start
    summary = f"Ran {int(uptime // 3600)}h{int(uptime % 3600 // 60):02d}m, {iteration} check(s). Stopped: {reason}."
    summary += f" BookMyShow requests: {counts_summary()}."
    log.info(summary)
    _write_job_summary(summary)
    return code


def run_dry(checks: int, interval: float, sleep=time.sleep, clock=time.monotonic) -> int:
    """Repeats a dry run and reports how often everything could be read.
    Returns 0 if at least half the checks went well and none was rate-limited."""
    complete = 0
    for i in range(checks):
        began = clock()
        complete += run_once(dry_run=True)
        if paused := _paused_until(load_state()) is not None:
            break
        if i < checks - 1:
            sleep(max(0, interval - (clock() - began)))
    summary = f"{complete} of {checks} check(s) went well. BookMyShow requests: {counts_summary()}."
    if paused:
        summary += f" {load_state()[PAUSE_KEY]['reason']}."
    log.info(summary)
    _write_job_summary(summary)
    return 0 if complete * 2 >= checks and not paused else 1


def _write_job_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(f"### BMS checker\n\n{text}\n")


def _on_sigterm(signum, frame):
    raise KeyboardInterrupt


def _cli(dry_run: bool = False, checks: int = 1) -> int:
    """Loop mode if LOOP_INTERVAL_SECONDS is set, else a single pass that
    exits non-zero on failure (so a failed run shows red on Actions)."""
    if not dry_run and not is_configured():
        # Fail now, not hours later when the first alert can't be sent.
        log.error("SMTP_USER / SMTP_PASSWORD are empty: add them as repo secrets (README, Setup)")
        return 1
    interval = os.environ.get("LOOP_INTERVAL_SECONDS")
    if interval and not dry_run:
        signal.signal(signal.SIGTERM, _on_sigterm)
        return run_loop(float(interval), float(os.environ.get("LOOP_MAX_SECONDS", "21000")))
    if dry_run:
        return run_dry(checks, float(interval or DEFAULT_INTERVAL))
    return 0 if run_once() else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--checks", type=int, default=1, help="with --dry-run: how many checks to make")
    parser.add_argument("--test-email", action="store_true", help="only send a test email")
    args = parser.parse_args()
    if args.test_email:
        send_email("[TEST] BMS alerts", "Email from the BookMyShow checker works.")
        log.info("Test email sent")
        sys.exit(0)
    sys.exit(_cli(args.dry_run, args.checks))
