"""Unit tests for outdoor-reset / floor policy math.

Run:
  python -m pytest tests/test_or_policy.py -q
or:
  python tests/test_or_policy.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "sensorlinx"))

from or_policy import (  # noqa: E402
    cold_lag_boost,
    effective_floor_temp,
    floor_safety_trip,
    lerp_supply_water,
    probe_setpoint_for_true_target,
    supply_tracking_error,
    wwsd_latch_step,
)


class TestSupplyCurve(unittest.TestCase):
    def test_at_wwsd_is_min(self) -> None:
        self.assertEqual(lerp_supply_water(65), 80.0)

    def test_at_design_is_max(self) -> None:
        self.assertEqual(lerp_supply_water(25), 140.0)

    def test_midpoint(self) -> None:
        # (65+25)/2 = 45 → halfway → 110
        self.assertEqual(lerp_supply_water(45), 110.0)

    def test_above_wwsd_stays_min(self) -> None:
        self.assertEqual(lerp_supply_water(70), 80.0)

    def test_live_snapshot_48f(self) -> None:
        # outdoor 48.2 ≈ frac (65-48.2)/(65-25) = 16.8/40 = 0.42 → 80+25.2=105.2
        self.assertAlmostEqual(lerp_supply_water(48.2), 105.2, places=1)

    def test_custom_bounds_match_controller_params(self) -> None:
        self.assertEqual(
            lerp_supply_water(
                45,
                shutdown=65,
                design_outdoor=25,
                supply_min=90,
                supply_max=130,
            ),
            110.0,
        )


class TestWwsdLatch(unittest.TestCase):
    def test_enter_at_threshold(self) -> None:
        d = wwsd_latch_step(65.0, was_latched=False)
        self.assertTrue(d.latched)
        self.assertTrue(d.shutdown)
        self.assertEqual(d.restart_below, 61.0)

    def test_does_not_enter_just_below(self) -> None:
        d = wwsd_latch_step(64.9, was_latched=False)
        self.assertFalse(d.latched)

    def test_holds_inside_deadband(self) -> None:
        # Was latched at WWSD; outdoor drops to 63 — still latched until <61
        d = wwsd_latch_step(63.0, was_latched=True)
        self.assertTrue(d.latched)

    def test_clears_below_restart(self) -> None:
        d = wwsd_latch_step(60.9, was_latched=True)
        self.assertFalse(d.latched)

    def test_flapping_band_stays_latched(self) -> None:
        latched = False
        sequence = [64.5, 65.2, 64.8, 65.1, 63.0, 62.0, 61.5]
        for outdoor in sequence:
            d = wwsd_latch_step(outdoor, was_latched=latched)
            latched = d.latched
        self.assertTrue(latched)  # never went below 61


class TestFloorBias(unittest.TestCase):
    def test_effective_with_negative_bias(self) -> None:
        self.assertEqual(effective_floor_temp(81.4, -9.0), 72.4)

    def test_probe_setpoint_hits_cap(self) -> None:
        # true 75 with bias -9 → probe wants 84, capped at 80
        self.assertEqual(probe_setpoint_for_true_target(75.0, -9.0), 80.0)

    def test_probe_setpoint_uncapped(self) -> None:
        self.assertEqual(probe_setpoint_for_true_target(73.0, -5.0), 78.0)

    def test_safety_uses_corrected_not_raw(self) -> None:
        # Raw 81 would trip if uncorrected; with -9 bias it must NOT trip
        self.assertFalse(floor_safety_trip(81.4, -9.0))
        self.assertTrue(floor_safety_trip(89.0, -9.0))  # corrected 80.0


class TestColdLagAndTracking(unittest.TestCase):
    def test_boost_caps_at_two(self) -> None:
        self.assertEqual(cold_lag_boost(5.0), 2.0)
        self.assertEqual(cold_lag_boost(1.5), 1.5)
        self.assertEqual(cold_lag_boost(0.0), 0.0)

    def test_supply_tracking(self) -> None:
        ok = supply_tracking_error(105.0, 105.2, tolerance=5.0)
        self.assertTrue(ok["ok"])
        bad = supply_tracking_error(132.0, 105.2, tolerance=5.0)
        self.assertFalse(bad["ok"])
        self.assertAlmostEqual(bad["error"], 26.8, places=1)


if __name__ == "__main__":
    unittest.main()
