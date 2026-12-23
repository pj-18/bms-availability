import json

import pytest

from config import load_watches


def _write(tmp_path, data):
    p = tmp_path / "w.json"
    p.write_text(json.dumps(data))
    return p


def test_loads_watches_with_optional_theatres(tmp_path):
    p = _write(tmp_path, [{"movie": "M", "event_code": "E", "region_code": "R", "city": "C"}])
    (w,) = load_watches(p)
    assert w.theatres == [] and w.event_code == "E"


def test_placeholder_codes_are_rejected(tmp_path):
    p = _write(tmp_path, [{"movie": "M", "event_code": "TODO_FILL_ME_IN", "region_code": "R", "city": "C"}])
    with pytest.raises(ValueError, match="placeholder"):
        load_watches(p)


CINEMA = {
    "movie": "M", "event_code": "E", "region_code": "R", "city": "C",
    "venue_code": "V", "venue_slug": "v", "dates": ["2026-12-25"],
}


def test_times(tmp_path):
    (w,) = load_watches(_write(tmp_path, [{**CINEMA, "times": ["9:00", "23:30"]}]))
    assert w.times == ["09:00", "23:30"]


@pytest.mark.parametrize("times", [["17:00"], ["5 PM", "11 PM"]])
def test_bad_times_are_rejected(tmp_path, times):
    with pytest.raises(ValueError):
        load_watches(_write(tmp_path, [{**CINEMA, "times": times}]))


def test_missing_field_is_rejected(tmp_path):
    p = _write(tmp_path, [{"movie": "M"}])
    with pytest.raises(ValueError, match="missing"):
        load_watches(p)
