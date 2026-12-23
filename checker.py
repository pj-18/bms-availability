"""Checks BookMyShow for the watches in watches.json and emails on:
  1. a new show that has seats,
  2. a known show going from sold out to available,
  3. seats being released in a known show (a price category's status or
     available count going up, e.g. blocked seats unblocked).

Single pass by default (fits a cron job). Set LOOP_INTERVAL_SECONDS and
LOOP_MAX_SECONDS to keep one process refreshing in a loop instead — see
.github/workflows/check.yml. `--dry-run` prints every show it read and what it
would email, and neither sends nor saves state; `--checks N` repeats that N
times to measure how often BookMyShow can be read."""

import argparse
import logging
import os
import signal
import sys
import time

from bms_client import Show, extract_shows, fetch_raw_showtimes
from config import Watch, load_watches
from notifier import is_configured, send_email
from state import load_state, save_state
from venue_page import FatalFetchError, fetch_venue_shows, page_counts

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bms-checker")

# Seat-count increase in a category needed to alert (decreases never alert).
MIN_SEAT_INCREASE = 1
MAX_CONSECUTIVE_FAILURES = 10


def _status(code: str) -> str:
    # What the codes above 0 mean is unconfirmed, so show them as they are.
    return "sold out" if code == "0" else f"open (status {code})"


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


def _fetch_shows(watch: Watch, capture: bool) -> tuple[list[Show], bool]:
    if watch.venue_code:
        return fetch_venue_shows(watch, capture)
    data = fetch_raw_showtimes(watch.event_code, watch.region_code)
    return extract_shows(data, watch.theatres), True


def _check_watch(watch: Watch, state: dict, capture: bool = False) -> tuple[bool, list[str]]:
    """Returns (fetch_ok, alert_lines). Mutates `state` with current values."""
    try:
        shows, ok = _fetch_shows(watch, capture)
    except FatalFetchError:
        raise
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
    # A dry run ignores saved state so it lists everything it can read.
    state = {} if dry_run else load_state()
    ok = True
    sections = []

    for watch in watches:
        fetched, alerts = _check_watch(watch, state, capture=dry_run)
        ok = ok and fetched
        if alerts:
            sections.append(f"{watch.movie} ({watch.city}):\n" + "\n".join(alerts))

    if dry_run:
        for show in state.values():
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
    return ok


def run_loop(interval: float, max_runtime: float, run=run_once, sleep=time.sleep, clock=time.monotonic) -> int:
    """Starts `run` every `interval` seconds until `max_runtime` has elapsed.
    Transient failures are logged and tolerated; MAX_CONSECUTIVE_FAILURES in
    a row, or a FatalFetchError, returns 1 so the workflow run shows red."""
    start = clock()
    iteration = 0
    failures = 0
    code = 0
    reason = "max_runtime"

    try:
        while clock() - start < max_runtime:
            iteration += 1
            began = clock()
            try:
                ok = run()
            except FatalFetchError as exc:
                log.error("Stopping: %s", exc)
                reason, code = str(exc), 1
                break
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
    log.info(summary)
    _write_job_summary(summary)
    return code


def run_dry(checks: int, interval: float, sleep=time.sleep, clock=time.monotonic) -> int:
    """Repeats a dry run and reports how often everything could be read.
    Returns 0 if at least half the checks read every page."""
    complete = 0
    for i in range(checks):
        began = clock()
        complete += run_once(dry_run=True)
        if i < checks - 1:
            sleep(max(0, interval - (clock() - began)))
    summary = (
        f"{complete} of {checks} check(s) read everything. Pages: {page_counts['read']} read, "
        f"{page_counts['blocked']} blocked, {page_counts['failed']} failed."
    )
    log.info(summary)
    _write_job_summary(summary)
    return 0 if complete * 2 >= checks else 1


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
    try:
        if dry_run:
            return run_dry(checks, float(interval or 30))
        return 0 if run_once() else 1
    except FatalFetchError as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--checks", type=int, default=1, help="with --dry-run: how many checks to make")
    args = parser.parse_args()
    sys.exit(_cli(args.dry_run, args.checks))
