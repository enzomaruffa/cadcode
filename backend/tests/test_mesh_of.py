"""mesh_of meshes a part where it sits: a part flipped into print orientation
with ``Pos * Rot * shape`` carries that flip as its Location."""

import numpy as np
from build123d import Align, Box, Cylinder, Pos, Rot

from app.kernel.print_time import bed_contact_area, mesh_of

UP = (Align.CENTER, Align.CENTER, Align.MIN)


def _plate_with_peg():
    return Box(10, 20, 2, align=UP) + Pos(0, 0, 2) * Cylinder(1, 3, align=UP)


def _contact(obj):
    v, t = mesh_of(obj)
    return bed_contact_area(v - [0.0, 0.0, float(v[:, 2].min())], t)


def test_plate_down_has_full_contact():
    assert abs(_contact(_plate_with_peg()) - 200.0) < 1.0


def test_flipped_part_stands_on_its_peg():
    flipped = Pos(0, 0, 5) * Rot(180, 0, 0) * _plate_with_peg()
    assert _contact(flipped) < 5.0


def test_mesh_matches_the_bounding_box():
    part = Pos(7, -3, 11) * Rot(0, 90, 0) * _plate_with_peg()
    v, _ = mesh_of(part)
    bb = part.bounding_box()
    assert np.allclose(v.min(axis=0), [bb.min.X, bb.min.Y, bb.min.Z], atol=0.05)
    assert np.allclose(v.max(axis=0), [bb.max.X, bb.max.Y, bb.max.Z], atol=0.05)
