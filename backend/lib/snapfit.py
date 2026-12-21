"""Closed-form cantilever snap-fit numbers (Bayer / BASF snap-fit design guides).

Instant answers for slider dragging and a cross-check for ``simulate``. Model: a
straight cantilever of constant rectangular section, fixed at its root, loaded at
its tip. Units: mm, N, MPa.

    strain            e = 1.5 * h * y / l**2
    deflection force  P = (b * h**2 / 6) * E * e / l
    mating force      W = P * (mu + tan(a)) / (1 - mu * tan(a))

The retention (pull-out) force uses the same formula with the retention face
angle; when ``mu * tan(a) >= 1`` the joint is self-locking and cannot be pulled
apart without lifting the arm (retention force is reported as infinity).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from lib.design import Material


@dataclass(frozen=True)
class SnapFit:
    strain: float  # peak bending strain at the root for the full deflection
    deflection_force: float  # N, tip force to bend the arm by the deflection
    mating_force: float  # N, push needed to ride the hook over the lead-in
    retention_force: float  # N, pull needed to force it apart (inf = self-locking)
    self_locking: bool
    permissible_strain: float  # material yield strain, inf when no material given

    @property
    def strain_ok(self) -> bool:
        return self.strain <= self.permissible_strain


def wedge_factor(angle_deg: float, mu: float) -> float:
    """Push (along the sliding direction) over arm force (across it) for a wedge
    face at ``angle_deg`` from the sliding direction (0 = flat, 45 = the usual
    lead-in, 90 = a square wall) with friction ``mu``.
    Returns inf when the face is self-locking."""
    t = math.tan(math.radians(angle_deg))
    den = 1.0 - mu * t
    if den <= 1e-9:
        return math.inf
    return (mu + t) / den


def cantilever_snap(
    length: float,
    thickness: float,
    width: float,
    deflection: float,
    lead_angle: float = 30.0,
    retention_angle: float = 90.0,
    mu: float = 0.3,
    material: Material | None = None,
    modulus: float | None = None,
) -> SnapFit:
    """Snap-fit numbers for a constant-section cantilever. ``length`` root to the
    load point, ``thickness`` in the bending direction, ``width`` across it,
    ``deflection`` the tip travel needed to clear the catch. Angles are measured
    from the arm's sliding direction (45 = the usual lead-in, 90 = a square
    catch). ``modulus`` overrides the material's Young's modulus (pass a secant
    modulus for large strains)."""
    if length <= 0 or thickness <= 0 or width <= 0:
        raise ValueError("length, thickness and width must be positive")
    e_mod = modulus if modulus is not None else (material.youngs_modulus if material else 2000.0)
    strain = 1.5 * thickness * deflection / length**2
    p = (width * thickness**2 / 6.0) * e_mod * strain / length
    lead = wedge_factor(lead_angle, mu)
    keep = wedge_factor(retention_angle, mu)
    return SnapFit(
        strain=strain,
        deflection_force=p,
        mating_force=p * lead,
        retention_force=p * keep,
        self_locking=math.isinf(keep),
        permissible_strain=material.yield_strain if material else math.inf,
    )


def cantilever_tip_stress(length: float, thickness: float, width: float, force: float) -> float:
    """Root bending stress (MPa) for a tip ``force`` (N): 6 F l / (b h^2)."""
    return 6.0 * force * length / (width * thickness**2)


def cantilever_tip_deflection(length: float, thickness: float, width: float, force: float, modulus: float) -> float:
    """Tip deflection (mm) for a tip ``force``: F l^3 / (3 E I), I = b h^3 / 12."""
    inertia = width * thickness**3 / 12.0
    return force * length**3 / (3.0 * modulus * inertia)
