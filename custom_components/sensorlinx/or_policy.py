"""Pure outdoor-reset / floor-policy math for unit tests and shared use.

Keep this module free of Home Assistant imports so `tests/` and the live
healthcheck can import it without spinning up HA.
"""

from __future__ import annotations

from dataclasses import dataclass


# Defaults aligned with outdoor_reset.py / night_setback.py (0.1.86+)
DEFAULT_WWSD = 65.0
DEFAULT_DESIGN_OUTDOOR = 25.0
DEFAULT_SHUTDOWN_DEADBAND = 4.0
DEFAULT_SUPPLY_MIN = 80.0
DEFAULT_SUPPLY_MAX = 140.0
DEFAULT_FLOOR_MAX = 80.0
DEFAULT_COLD_LAG_BOOST_MAX = 2.0
DEFAULT_DRIVE_GAIN = 0.0


def lerp_supply_water(
    outdoor: float,
    *,
    shutdown: float = DEFAULT_WWSD,
    design_outdoor: float = DEFAULT_DESIGN_OUTDOOR,
    supply_min: float = DEFAULT_SUPPLY_MIN,
    supply_max: float = DEFAULT_SUPPLY_MAX,
) -> float:
    """Outdoor-reset supply water: shutdown→min, design→max, linear between."""
    if outdoor >= shutdown:
        return round(supply_min, 1)
    if outdoor <= design_outdoor:
        return round(supply_max, 1)
    span = shutdown - design_outdoor
    if span <= 0:
        return round(supply_min, 1)
    frac = (shutdown - outdoor) / span
    return round(supply_min + (supply_max - supply_min) * frac, 1)


@dataclass(frozen=True)
class WwsdLatchDecision:
    """Result of one WWSD latch evaluation."""

    latched: bool
    shutdown: bool
    restart_below: float


def wwsd_latch_step(
    outdoor: float,
    was_latched: bool,
    *,
    shutdown_temp: float = DEFAULT_WWSD,
    deadband: float = DEFAULT_SHUTDOWN_DEADBAND,
) -> WwsdLatchDecision:
    """Hysteresis latch: enter at >= WWSD, leave only below WWSD-deadband."""
    restart_below = shutdown_temp - deadband
    if was_latched:
        latched = outdoor >= restart_below
    else:
        latched = outdoor >= shutdown_temp
    return WwsdLatchDecision(
        latched=latched,
        shutdown=latched,
        restart_below=restart_below,
    )


def effective_floor_temp(raw: float | None, bias: float = 0.0) -> float | None:
    """Corrected floor temp = sensor + bias (bias is typically negative)."""
    if raw is None:
        return None
    return round(raw + bias, 1)


def probe_setpoint_for_true_target(
    true_target: float,
    bias: float = 0.0,
    *,
    floor_max: float = DEFAULT_FLOOR_MAX,
) -> float:
    """Device setpoint so bias-corrected floor tracks true_target, capped."""
    # true = probe + bias  =>  probe_sp = true_target - bias
    probe_sp = true_target - bias
    return round(min(probe_sp, floor_max), 1)


def floor_safety_trip(
    raw: float | None,
    bias: float = 0.0,
    *,
    floor_max: float = DEFAULT_FLOOR_MAX,
) -> bool:
    """True when corrected floor is at/above the safety cap."""
    eff = effective_floor_temp(raw, bias)
    return eff is not None and eff >= floor_max


def cold_lag_boost(
    deficit: float,
    *,
    max_boost: float = DEFAULT_COLD_LAG_BOOST_MAX,
) -> float:
    """Floor-target bump for cold lag; never above max_boost."""
    if deficit <= 0:
        return 0.0
    return round(min(deficit, max_boost), 1)


def supply_tracking_error(
    actual: float | None,
    target: float | None,
    *,
    tolerance: float = 5.0,
) -> dict:
    """Compare tankless actual vs outdoor-reset target."""
    if actual is None or target is None:
        return {
            "ok": False,
            "error": None,
            "reason": "missing_actual_or_target",
        }
    err = round(actual - target, 1)
    return {
        "ok": abs(err) <= tolerance,
        "error": err,
        "reason": "within_tolerance" if abs(err) <= tolerance else "off_curve",
    }
