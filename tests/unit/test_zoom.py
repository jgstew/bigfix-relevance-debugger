"""Page zoom (issue 50): the native window has no zoom of its own on macOS."""

from __future__ import annotations

import pytest

from bigfix_relevance_debugger.zoom import (
    DEFAULT_ZOOM,
    ZOOM_LEVELS,
    zoom_key,
    zoom_label,
    zoom_step,
)


def test_levels_are_ascending_and_include_the_default():
    assert list(ZOOM_LEVELS) == sorted(ZOOM_LEVELS)
    assert DEFAULT_ZOOM == 1.0
    assert DEFAULT_ZOOM in ZOOM_LEVELS


def test_step_moves_one_level():
    i = ZOOM_LEVELS.index(DEFAULT_ZOOM)
    assert zoom_step(DEFAULT_ZOOM, 1) == ZOOM_LEVELS[i + 1]
    assert zoom_step(DEFAULT_ZOOM, -1) == ZOOM_LEVELS[i - 1]


def test_step_stops_at_the_ends():
    assert zoom_step(ZOOM_LEVELS[-1], 1) == ZOOM_LEVELS[-1]
    assert zoom_step(ZOOM_LEVELS[0], -1) == ZOOM_LEVELS[0]


def test_step_zero_resets():
    assert zoom_step(ZOOM_LEVELS[-1], 0) == DEFAULT_ZOOM


def test_step_from_a_level_between_two_goes_to_the_next_one():
    assert zoom_step(1.05, 1) == 1.1
    assert zoom_step(1.05, -1) == 1.0


def test_label_is_a_whole_percentage():
    assert zoom_label(1.0) == "100%"
    assert zoom_label(0.67) == "67%"
    assert zoom_label(1.25) == "125%"


@pytest.mark.parametrize(
    ("key", "meta", "ctrl", "mac", "wanted"),
    [
        ("=", True, False, True, 1),
        ("+", True, False, True, 1),
        ("-", True, False, True, -1),
        ("0", True, False, True, 0),
        ("=", False, True, False, 1),
        ("-", False, True, False, -1),
        ("0", False, True, False, 0),
        # The other platform's modifier is not a zoom shortcut.
        ("=", False, True, True, None),
        ("=", True, False, False, None),
        # Neither, or another key.
        ("=", False, False, True, None),
        ("a", True, False, True, None),
    ],
)
def test_zoom_key(key, meta, ctrl, mac, wanted):
    assert zoom_key(key, meta=meta, ctrl=ctrl, mac=mac) == wanted
