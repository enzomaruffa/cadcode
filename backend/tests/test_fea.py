"""Static FEA vs closed-form beam theory, materials, the snap-fit helper and the DSL."""

import math

import pytest
from build123d import Align, Axis, Box

from app.kernel.fea import _MEM_CACHE, Displace, Force, _canonical, simulate
from app.kernel.runner import run_source
from lib.design import MATERIALS, PETG, PLA
from lib.snapfit import cantilever_snap, cantilever_tip_deflection, cantilever_tip_stress, wedge_factor

L, B, H = 20.0, 6.0, 1.5


@pytest.fixture(autouse=True)
def _private_cache(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("CAD_FEA_CACHE", str(tmp_path_factory.getbasetemp() / "fea"))


def beam():
    part = Box(L, B, H, align=(Align.MIN, Align.CENTER, Align.MIN))
    return part, part.faces().sort_by(Axis.X)[0], part.faces().sort_by(Axis.X)[-1]


def test_cantilever_end_force_matches_beam_theory():
    part, root, tip = beam()
    f = 2.0
    sim = simulate(part, fix=root, load=Force(tip, f, "-Z"), material=PETG, label="beam")
    assert sim.ok, sim.error
    defl = cantilever_tip_deflection(L, H, B, f, PETG.youngs_modulus)
    stress = cantilever_tip_stress(L, H, B, f)
    assert sim.max_displacement == pytest.approx(defl, rel=0.10)
    assert sim.max_von_mises == pytest.approx(stress, rel=0.10)
    assert sim.reaction[2] == pytest.approx(f, rel=0.01)
    assert sim.governing == "XY"


def test_cantilever_displacement_force_and_strain():
    part, root, tip = beam()
    sim = simulate(part, fix=root, load=Displace(tip, 1.0, Axis.Z), material=PETG)
    assert sim.ok, sim.error
    snap = cantilever_snap(L, H, B, 1.0, material=PETG)
    assert sim.reaction_force == pytest.approx(snap.deflection_force, rel=0.10)
    assert sim.max_strain == pytest.approx(snap.strain, rel=0.10)
    assert sim.max_strain_derated == pytest.approx(snap.strain, rel=0.10)


def test_displace_at_a_point_and_rigid_pusher():
    part, root, tip = beam()
    mid = (L / 2, 0.0, H)
    at = simulate(part, fix=root, load=Displace(tip, 0.5, "Z", at=mid), material=PETG)
    assert at.ok, at.error
    assert at.displacement_at(mid)[2] == pytest.approx(0.5, rel=0.02)
    # tip force for a mid-span deflection: d(L/2) = F (L/2)^2 (3L - L/2) / (6 E I)
    inertia = B * H**3 / 12
    f = 0.5 * 6 * PETG.youngs_modulus * inertia / ((L / 2) ** 2 * (2.5 * L))
    assert at.reaction_force == pytest.approx(f, rel=0.15)  # mid-span feels the clamped root more
    rigid = simulate(part, fix=root, load=Displace(tip, 1.0, "Z", rigid=True), material=PETG)
    soft = simulate(part, fix=root, load=Displace(tip, 1.0, "Z"), material=PETG)
    assert rigid.reaction_force > soft.reaction_force  # a clamped face cannot tilt


def test_bending_across_layers_is_derated():
    """Same beam printed standing up: bending stress now crosses the layers."""
    part, root, tip = beam()
    flat = simulate(part, fix=root, load=Force(tip, 2.0, "-Z"), material=PETG)
    up = simulate(part, fix=root, load=Force(tip, 2.0, "-Z"), material=PETG, print_up=(1, 0, 0))
    assert up.governing == "Z"
    assert up.safety_factor == pytest.approx(flat.safety_factor * PETG.layer_factor, rel=0.10)
    # transverse shear on the layer planes adds a little on top of pure bending
    assert up.max_strain_derated == pytest.approx(flat.max_strain_derated / PETG.layer_factor, rel=0.15)


def test_bad_load_case_fails_soft():
    part, root, _tip = beam()
    other = Box(5, 5, 5).faces()[0]
    sim = simulate(part, fix=root, load=Force(other, 1.0, "Z"))
    assert not sim.ok and math.isnan(sim.max_strain)
    sim = simulate(part, fix=root, load=Displace(root, 1.0, (1, 1, 0), rigid=True))
    assert not sim.ok and "axis-aligned" in (sim.error or "")


def test_materials():
    assert MATERIALS["PETG"] is PETG
    assert PETG.z_strength == pytest.approx(PETG.yield_strength * 0.5)
    assert PETG.strength("Z") == PETG.z_strength and PETG.strength("XY") == PETG.yield_strength
    assert PLA.youngs_modulus > PETG.youngs_modulus
    for m in MATERIALS.values():
        assert 0 < m.poisson < 0.5 and 0 < m.layer_factor <= 1 and m.yield_strain > 0


def test_snapfit_formulas():
    s = cantilever_snap(18.0, 1.4, 12.0, 1.35, lead_angle=45, retention_angle=90, mu=0.3, material=PETG)
    assert s.strain == pytest.approx(1.5 * 1.4 * 1.35 / 18.0**2)
    assert s.deflection_force == pytest.approx(12 * 1.4**2 / 6 * 2000 * s.strain / 18.0)
    assert s.mating_force == pytest.approx(s.deflection_force * 1.3 / 0.7)
    assert s.self_locking and math.isinf(s.retention_force)
    assert wedge_factor(0, 0.3) == pytest.approx(0.3)
    assert s.strain_ok


def test_dsl_records_and_feeds_require():
    src = """
from build123d import Align, Axis, Box
from lib.design import PETG
beam = Box(20, 6, 1.5, align=(Align.MIN, Align.CENTER, Align.MIN))
sim = simulate(beam, fix=beam.faces().sort_by(Axis.X)[0],
               load=Displace(beam.faces().sort_by(Axis.X)[-1], 1.0, Axis.Z), material=PETG, label="lift")
require(sim.max_strain_derated < 0.03, "strain ok")
require(sim.reaction_force < 0.5, "too stiff on purpose")
show(beam)
"""
    r = run_source(src, sandbox=True).as_dict()
    assert r["ok"], r["error"]
    assert [s["passed"] for s in r["specs"]] == [True, False]
    (rec,) = r["fea"]
    assert rec["label"] == "lift" and rec["ok"]
    mesh = rec["mesh"]
    assert len(mesh["vertices"]) == len(mesh["strain"]) == len(mesh["von_mises"]) == len(mesh["displacement"])
    assert max(max(t) for t in mesh["triangles"]) < len(mesh["vertices"])


def test_cache_ignores_last_digit_noise():
    a = b"1 0.019999997772844468 0 0 -1 \n2 12.5 1e-17\n"
    b = b"1 0.019999997772844523 0 0 -1 \n2 12.5 -3e-18\n"
    assert _canonical(a) == _canonical(b)
    part, root, tip = beam()
    first = simulate(part, fix=root, load=Force(tip, 1.0, "Z"))
    _MEM_CACHE.clear()
    again = simulate(Box(L, B, H, align=(Align.MIN, Align.CENTER, Align.MIN)), fix=root, load=Force(tip, 1.0, "Z"))
    assert first.ok and again.cached and again.max_von_mises == first.max_von_mises
