"""Loads what to track from watches.json.

Tracking a different movie/theatre/city means editing watches.json only —
no code changes. Each entry is one movie in one city; `theatres` is
optional (omit or leave empty to watch every venue returned for that city).

To watch one cinema's own page instead, add `venue_code`, `venue_slug` and
`dates` (YYYY-MM-DD), and optionally `screen` and `times` (["17:00", "23:30"],
the earliest and latest start). With `seats_together` it also
reads each show's seat map and names the rows where that many seats side by side
open up, except in `skip_sections` (exact names).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

WATCHES_FILE = Path(__file__).parent / "watches.json"
PLACEHOLDER = "TODO_FILL_ME_IN"


@dataclass
class Watch:
    movie: str
    event_code: str
    region_code: str
    city: str
    theatres: list[str] = field(default_factory=list)
    venue_code: str = ""
    venue_slug: str = ""
    screen: str = ""
    dates: list[str] = field(default_factory=list)  # YYYYMMDD
    times: list[str] = field(default_factory=list)  # [from, to] as HH:MM
    seats_together: int = 0
    skip_sections: list[str] = field(default_factory=list)


def load_watches(path: Path = WATCHES_FILE) -> list[Watch]:
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{path} must contain a non-empty JSON list of watches")

    watches = []
    for i, entry in enumerate(raw):
        try:
            watch = Watch(
                movie=entry["movie"],
                event_code=entry["event_code"],
                region_code=entry["region_code"],
                city=entry["city"],
                theatres=list(entry.get("theatres") or []),
                venue_code=entry.get("venue_code", ""),
                venue_slug=entry.get("venue_slug", ""),
                screen=str(entry.get("screen", "")),
                dates=[datetime.strptime(d, "%Y-%m-%d").strftime("%Y%m%d") for d in entry.get("dates") or []],
                times=[datetime.strptime(t, "%H:%M").strftime("%H:%M") for t in entry.get("times") or []],
                seats_together=int(entry.get("seats_together", 0)),
                skip_sections=list(entry.get("skip_sections") or []),
            )
        except KeyError as exc:
            raise ValueError(f"{path} entry #{i + 1} is missing {exc}") from exc
        if watch.venue_code and not (watch.venue_slug and watch.dates):
            raise ValueError(f"{path} entry #{i + 1} is missing venue_slug or dates (needed with venue_code)")
        if (watch.seats_together or watch.skip_sections or watch.times) and not watch.venue_code:
            raise ValueError(f"{path} entry #{i + 1}: seats_together, skip_sections and times need venue_code")
        if len(watch.times) not in (0, 2):
            raise ValueError(f"{path} entry #{i + 1}: times needs an earliest and a latest start")
        if PLACEHOLDER in (watch.event_code, watch.region_code):
            raise ValueError(
                f"{path} entry #{i + 1} ({watch.movie!r}) still has a placeholder "
                "event_code/region_code — see README 'Finding event_code and region_code'."
            )
        watches.append(watch)
    return watches
