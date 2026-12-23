"""Checks BookMyShow for the watches in watches.json and emails on:
  1. a new show that has seats,
  2. a known show going from sold out to available,
  3. seats being released in a known show (a price category's status or
     available count going up, e.g. blocked seats unblocked),
  4. seats opening side by side in a row, for watches with `seats_together`.
     This replaces 2 and 3 for a show whenever its seat map can be read.

Single pass by default (fits a cron job). Set LOOP_INTERVAL_SECONDS and
LOOP_MAX_SECONDS to keep one process refreshing in a loop instead — see
.github/workflows/check.yml. `--dry-run` prints every show it read and what it
would email, and neither sends nor saves what it saw; `--checks N` repeats that
N times to measure how often BookMyShow can be read. `--test-email` only sends a
test email. `--cinemas EVENT_CODE REGION DATE` lists the cinemas showing a movie,
with what a watches.json entry needs.

If BookMyShow says "too many requests", the wait it asks for is saved in
state.json and nothing is sent until it is over, not even by a later run."""

import argparse
import logging
import math
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from bms_client import Show, extract_shows, fetch_raw_showtimes
from config import Watch, load_watches
from notifier import is_configured, send_email
from state import load_state, save_state
from seat_map import opened, read_seat_maps
from showtimes_api import (
    IST,
    RateLimited,
    ReplyError,
    counts_summary,
    fetch_api_shows,
    fetch_date,
    list_cinemas,
    start_check,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bms-checker")

# Seat-count increase in a category needed to alert (decreases never alert).
MIN_SEAT_INCREASE = 1
MAX_FAILING_TIME = 3000  # seconds of nothing but failed checks before the run stops
DEFAULT_INTERVAL = 60
PAUSE_KEY = "_paused"
# With seat maps, the show list is only read this often (seconds): it is just
# needed for new shows and when a seat map can't be read.
RELIST_AFTER = 1750
# Seconds without any seat map before an email says so.
UNREAD_LIMIT = 1800
# Seat maps read per check, over all watches. With more shows than this, they
# take turns, so a busy opening day can't multiply the requests.
MAX_MAPS = 15
# BookMyShow's own labels, checked against a real reply on 2026-12-23.
STATUS_NAMES = {"0": "sold out", "1": "almost full", "2": "filling fast", "3": "available"}


def _status(code: str) -> str:
    return STATUS_NAMES.get(code, f"open (status {code})")


def _date(text: str) -> str:
    """20261225 or 2026-12-25 -> Fri 25 Dec. Anything else is left as it is."""
    for layout in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return f"{datetime.strptime(text, layout):%a %d %b}"
        except ValueError:
            pass
    return text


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


def _pause(state: dict, exc: RateLimited) -> None:
    log.error("%s", exc)
    state[PAUSE_KEY] = {"until": exc.until.isoformat(), "reason": str(exc), "emailed": False}
    # Saved right away: the wait must hold even if this pass fails later.
    save_state({**load_state(), PAUSE_KEY: state[PAUSE_KEY]})


_listings: dict[str, tuple[float, list[Show]]] = {}
# For taking turns: how many maps each watch wants, and how many are left.
_wanted_maps: dict[str, int] = {}
_turn = {"check": 0, "left": MAX_MAPS}


def _watch_key(watch: Watch) -> str:
    return "|".join([watch.event_code, watch.venue_code, watch.screen, *watch.times, *watch.dates])


def _due(watch: Watch, shows: list[Show]) -> list[Show]:
    """The shows whose seat map is read in this check: all of them, unless the
    watches together want more than MAX_MAPS."""
    _wanted_maps[_watch_key(watch)] = len(shows)
    before = 0
    for key, count in _wanted_maps.items():
        if key == _watch_key(watch):
            break
        before += count
    turns = math.ceil(sum(_wanted_maps.values()) / MAX_MAPS)
    due = [s for i, s in enumerate(shows, before) if (i + _turn["check"]) % turns == 0][: _turn["left"]]
    _turn["left"] -= len(due)
    return due


def _recent_listing(watch: Watch) -> list[Show] | None:
    read_at, shows = _listings.get(_watch_key(watch), (0, None))
    return shows if shows and time.monotonic() - read_at < RELIST_AFTER else None


def _upcoming(show: Show) -> bool:
    start = datetime.strptime(f"{show.date} {show.show_time}", "%Y%m%d %I:%M %p").replace(tzinfo=IST)
    return start > datetime.now(IST)


def _fetch_shows(watch: Watch) -> tuple[list[Show], bool]:
    if watch.venue_code:
        shows, ok = fetch_api_shows(watch)
        for show in shows:
            show.statuses = {n: c for n, c in show.statuses.items() if n not in watch.skip_sections}
            show.available = any(c != "0" for c in show.statuses.values())
        today = datetime.now(IST).strftime("%Y%m%d")
        if watch.seats_together and ok and {s.date for s in shows} >= {d for d in watch.dates if d >= today}:
            _listings[_watch_key(watch)] = time.monotonic(), shows
        else:  # a date is missing, so ask again next time
            _listings.pop(_watch_key(watch), None)
        return shows, ok
    data = fetch_raw_showtimes(watch.event_code, watch.region_code)
    return extract_shows(data, watch.theatres), True


def _venue(watch: Watch) -> str:
    return ", ".join(watch.theatres) or watch.venue_code


def _read_rows(
    watch: Watch, shows: list[Show], due: list[Show], listed: set[str], state: dict
) -> tuple[list[Show], set[str], dict, list[str]]:
    """(shows, ids of those listed in this check, {show id: rows in the watched
    sections}, alert_lines). If a map can't be read, the shows are listed again
    so section alerts can stand in."""
    maps, limited = read_seat_maps(watch, due)
    if limited:
        _pause(state, limited)
    elif len(maps) < len(due) and not listed:
        try:
            newer, _ = _fetch_shows(watch)
            listed = {s.id for s in newer}
            shows = list({s.id: s for s in [*shows, *newer]}.values())
        except RateLimited as exc:
            _pause(state, exc)
        except Exception:
            log.exception("Failed to list the shows again")

    alerts = []
    unread_key = f"_unread|{_watch_key(watch)}"
    if maps or limited:
        state.pop(unread_key, None)
    elif due:
        now = datetime.now(timezone.utc)
        unread = state.setdefault(unread_key, {"since": now.isoformat(), "emailed": False})
        if not unread["emailed"] and now - datetime.fromisoformat(unread["since"]) >= timedelta(seconds=UNREAD_LIMIT):
            unread["emailed"] = True
            alerts.append(
                f"[ROWS UNAVAILABLE] {_venue(watch)}: the seat maps couldn't be read for {UNREAD_LIMIT // 60} minutes. "
                "Alerts name only the section until they can be."
            )
    rows = {i: [r for r in m if r.section not in watch.skip_sections] for i, m in maps.items()}
    return shows, listed, rows, alerts


def _check_watch(watch: Watch, state: dict) -> tuple[bool, list[str]]:
    """Returns (fetch_ok, alert_lines). Mutates `state` with current values."""
    recent = _recent_listing(watch) if watch.seats_together else None
    try:
        shows, ok = (recent, True) if recent else _fetch_shows(watch)
    except RateLimited as exc:
        shows, ok = exc.shows, False
        _pause(state, exc)
    except Exception:
        log.exception("Failed to fetch showtimes for %s (%s)", watch.movie, watch.city)
        return False, []

    if watch.seats_together:
        shows = [s for s in shows if _upcoming(s)]
    if not shows:
        _wanted_maps.pop(_watch_key(watch), None)
        if ok:
            log.info("No shows found yet for %s at %s", watch.movie, _venue(watch) or watch.city)
        else:
            log.error("Couldn't read any shows for %s at %s", watch.movie, _venue(watch) or watch.city)
        return ok, []

    alerts, maps = [], {}
    listed, due = set() if recent else {s.id for s in shows}, shows
    if watch.seats_together and PAUSE_KEY not in state:
        due = _due(watch, shows)
        shows, listed, maps, alerts = _read_rows(watch, shows, due, listed, state)
        ok = ok and PAUSE_KEY not in state

    due_ids = {s.id for s in due}
    for show in shows:
        rows = maps.get(show.id)
        # Session numbers are only unique within a cinema.
        key = "|".join(filter(None, (watch.event_code, watch.venue_code, show.id)))
        prev = state.get(key)
        if prev is not None and rows is None and show.id not in due_ids & listed:
            continue  # nothing newer than what we already know
        label = f"{show.venue_name} — {_date(show.date)}, {show.show_time}" + (f", {show.screen}" if show.screen else "")
        link = f"\n  {show.url}" if show.url else ""
        if watch.seats_together and rows is None:
            link = "\n  (The rows couldn't be read this time.)" + link

        if rows is not None and prev is not None:
            # The first map of a known show is only remembered, not emailed.
            lines = opened(rows, prev["free_seats"], watch.seats_together) if "free_seats" in prev else []
            if lines:
                alerts.append(f"[ROW OPENED] {label}\n  " + "\n  ".join(lines) + link)
        elif show.available and not (prev or {}).get("available", False):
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
        if rows is not None:
            state[key]["free_seats"] = {r.name: r.free for r in rows if r.free}
            # The map is newer than the show list, so a later section alert
            # doesn't repeat what a row alert already said.
            with_seats = {r.section for r in rows if r.free}
            state[key]["statuses"] = {
                n: "0" if n not in with_seats else c if c != "0" else "1" for n, c in show.statuses.items()
            }
            state[key]["available"] = bool(with_seats)
        elif prev and "free_seats" in prev:
            state[key]["free_seats"] = prev["free_seats"]

    log.info(
        "Checked %d show(s) for %s at %s, %d map(s) read, %d alert(s)",
        len(shows), watch.movie, _venue(watch) or watch.city, len(maps), len(alerts),
    )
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
    start_check()
    _turn.update(check=_turn["check"] + 1, left=MAX_MAPS)

    for watch in watches:
        fetched, alerts = _check_watch(watch, state)
        ok = ok and fetched
        if alerts:
            sections.append(f"{watch.movie} ({watch.city}):\n" + "\n".join(alerts))
        if PAUSE_KEY in state:
            break

    if dry_run:
        for key, show in state.items():
            if not key.startswith("_"):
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
    Transient failures are logged and tolerated; nothing but failures for
    MAX_FAILING_TIME returns 1 so the workflow run shows red."""
    start = clock()
    iteration = 0
    failing_since = None
    code = 0
    reason = "max_runtime"

    try:
        while clock() - start < max_runtime:
            iteration += 1
            began = clock()
            ok = run()
            failing_since = None if ok else began if failing_since is None else failing_since
            took = clock() - began
            uptime = clock() - start
            log.info(
                "uptime=%dh%02dm iteration=%d ok=%s took=%.0fs",
                uptime // 3600, uptime % 3600 // 60, iteration, ok, took,
            )
            if failing_since is not None and clock() - failing_since >= MAX_FAILING_TIME:
                reason, code = f"every check failed for {MAX_FAILING_TIME // 60} minutes", 1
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
        log.info("Check %d of %d took %.0fs", i + 1, checks, clock() - began)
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


def show_cinemas(event_code: str, region: str, date: str) -> int:
    if until := _paused_until(load_state()):
        log.error("BookMyShow asked us to wait until %s", until.isoformat(timespec="minutes"))
        return 1
    date_code = datetime.strptime(date, "%Y-%m-%d").strftime("%Y%m%d")
    try:
        lines = list_cinemas(fetch_date(Watch("", event_code, region, ""), date_code))
    except RateLimited as exc:
        _pause({}, exc)
        return 1
    except (ReplyError, KeyError, TypeError) as exc:
        log.error("Couldn't list the cinemas: %s", exc)
        return 1
    print("\n".join(lines) or "No cinemas listed for that date.")
    return 0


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
    parser.add_argument(
        "--cinemas", nargs=3, metavar=("EVENT_CODE", "REGION", "DATE"), help="list the cinemas showing a movie (YYYY-MM-DD)"
    )
    args = parser.parse_args()
    if args.cinemas:
        sys.exit(show_cinemas(*args.cinemas))
    if args.test_email:
        send_email("[TEST] BMS alerts", "Email from the BookMyShow checker works.")
        log.info("Test email sent")
        sys.exit(0)
    sys.exit(_cli(args.dry_run, args.checks))
