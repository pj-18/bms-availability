import pytest

import checker
import seat_map
import showtimes_api


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """No test reaches BookMyShow or sees another test's show list."""

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(showtimes_api.curl, "get", refuse)
    monkeypatch.setattr(seat_map.curl, "post", refuse)
    monkeypatch.setattr(showtimes_api, "SPACING", 0)
    monkeypatch.setattr(checker, "_listings", {})
    monkeypatch.setattr(checker, "_wanted_maps", {})
