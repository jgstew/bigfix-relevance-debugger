"""Page zoom for the native window, which has none of its own on macOS (issue 50).

Pure and sync, like ``analysis.py``: the page only applies the level.
"""

from __future__ import annotations

import bisect

ZOOM_LEVELS = (0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
"""The steps a browser zooms through, so the native window feels the same."""

DEFAULT_ZOOM = 1.0


def zoom_step(level: float, direction: int) -> float:
    """The level one step in ``direction`` (1 in, -1 out), or the default for 0.

    A level between two steps goes to the next one that way; the ends stay put.
    """
    if direction == 0:
        return DEFAULT_ZOOM
    if direction > 0:
        i = bisect.bisect_right(ZOOM_LEVELS, level)
        return ZOOM_LEVELS[min(i, len(ZOOM_LEVELS) - 1)]
    i = bisect.bisect_left(ZOOM_LEVELS, level) - 1
    return ZOOM_LEVELS[max(i, 0)]


def zoom_label(level: float) -> str:
    return f"{round(level * 100)}%"


_KEY_DIRECTIONS = {"=": 1, "+": 1, "-": -1, "0": 0}


def zoom_key(key: str, *, meta: bool, ctrl: bool, mac: bool) -> int | None:
    """The ``zoom_step`` direction for a key press, or None if it isn't a zoom shortcut.

    Cmd on macOS and Ctrl elsewhere, as a browser has them.
    """
    if (meta if mac else ctrl) and not (ctrl if mac else meta):
        return _KEY_DIRECTIONS.get(key)
    return None
