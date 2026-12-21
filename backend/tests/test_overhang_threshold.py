"""Support heuristics: 45° flanks self-support, and thin parts never get a split hint."""

import math

import numpy as np

from app.kernel.print_time import support_area
from app.printplan import split_hint


def _strip(angle_from_horizontal: float, wobble: float = 0.0):
    """One 10x10 mm downward-facing quad tilted `angle_from_horizontal` degrees, lifted off the bed."""
    a = math.radians(angle_from_horizontal + wobble)
    run, rise = 10 * math.cos(a), 10 * math.sin(a)
    verts = np.array(
        [[0, 0, 5], [0, 10, 5], [run, 0, 5 + rise], [run, 10, 5 + rise], [-1, -1, 0], [-1, 11, 0], [12, -1, 0]],
        dtype=float,
    )
    tris = np.array([[0, 1, 2], [1, 3, 2], [4, 6, 5]])
    return verts, tris


def test_exact_45_degree_flank_needs_no_support():
    for wobble in (0.0, -0.3, 0.3):
        v, t = _strip(45.0, wobble)
        assert support_area(v, t) < 1e-6, wobble


def test_steeper_overhang_still_counts():
    v, t = _strip(30.0)
    assert support_area(v, t) > 90.0


def test_no_split_hint_for_thin_parts():
    plate = np.array([[0, 0, 0], [120, 60, 3]], dtype=float)
    assert split_hint(1000.0, plate) is None
    block = np.array([[0, 0, 0], [60, 60, 40]], dtype=float)
    assert split_hint(1000.0, block) is not None
    assert split_hint(100.0, block) is None
