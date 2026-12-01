#!/usr/bin/env python3
"""Live outdoor-reset / radiant-floor healthcheck against Forest Home HA.

Reports PASS/FAIL checks for policy regressions. Does not change setpoints.

Usage:
  set HA_URL=http://172.16.255.250:8123
  set HA_TOKEN=<long-lived-token>
  python .cursor/skills/outdoor-reset-floors/scripts/or_healthcheck.py

Exit code 0 = all required checks pass; 1 = one or more failures.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "custom_components" / "sensorlinx"))

from or_policy import (  # noqa: E402
    DEFAULT_FLOOR_MAX,
    lerp_supply_water,
    probe_setpoint_for_true_target,
    supply_tracking_error,
    wwsd_latch_step,
)

DEFAULT_URL = "http://172.16.255.250:8123"
OUTDOOR_ENTITY = "sensor.quail_creek_ames_lake_279th_ct_ne_temperature"
OR_ENABLED = "switch.sensorlinx_outdoor_reset_outdoor_reset_enabled"
SUPPLY_RESET = "switch.sensorlinx_outdoor_reset_supply_water_reset_enabled"
SUPPLY_TARGET = "sensor.sensorlinx_outdoor_reset_supply_water_target"
TANKLESS = "water_heater.main_water_heater"
NIGHT_MODE = "switch.sensorlinx_outdoor_reset_night_mode_active"
MORNING_WAKE = "number.outside_front_sensorlinx_outdoor_reset_morning_wake_target"

ZONES = ("living_room", "main_area", "main_office", "laundry")
CLIMATE = {
    "living_room": "climate.living_room_living_room",
    "main_area": "climate.main_area_main_area",
    "main_office": "climate.main_office_main_office",
    "laundry": "climate.laundry_laundry",
}
FLOOR_SENSOR = {
    "living_room": "sensor.living_room_floor_temperature",
    "main_area": "sensor.main_area_floor_temperature",
    "main_office": "sensor.main_office_floor_temperature",
    "laundry": "sensor.laundry_floor_temperature",
}
BIAS = {
    "living_room": "number.living_room_floor_sensor_bias_living_room",
    "main_area": "number.main_area_floor_sensor_bias_main_area",
    "main_office": "number.main_office_floor_sensor_bias_main_office",
    "laundry": "number.laundry_floor_sensor_bias_laundry",
}
FLOOR_TARGET = {
    z: f"number.sensorlinx_outdoor_reset_floor_target_{z}" for z in ZONES
}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    severity: str = "fail"  # fail | warn


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str, severity: str = "fail") -> None:
        self.checks.append(Check(name, ok, detail, severity))

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.severity == "fail"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.severity == "warn"]


def ha_get(base: str, token: str, path: str):
    req = urllib.request.Request(
        f"{base.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def state(base: str, token: str, entity_id: str) -> dict:
    return ha_get(base, token, f"/api/states/{entity_id}")


def fnum(val) -> float | None:
    try:
        if val in (None, "", "unavailable", "unknown"):
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def safe_state(base: str, token: str, entity_id: str) -> dict | None:
    try:
        return state(base, token, entity_id)
    except urllib.error.HTTPError:
        return None


def run(base: str, token: str) -> Report:
    report = Report()

    outdoor_st = safe_state(base, token, OUTDOOR_ENTITY)
    outdoor = fnum(outdoor_st["state"]) if outdoor_st else None
    report.add("outdoor_readable", outdoor is not None, f"{OUTDOOR_ENTITY}={outdoor}")

    or_st = safe_state(base, token, OR_ENABLED)
    or_on = bool(or_st and or_st["state"] == "on")
    report.add("outdoor_reset_enabled", or_on, f"{OR_ENABLED}={or_st and or_st['state']}")

    supply_sw = safe_state(base, token, SUPPLY_RESET)
    supply_on = bool(supply_sw and supply_sw["state"] == "on")
    report.add(
        "supply_water_reset_enabled",
        supply_on,
        f"{SUPPLY_RESET}={supply_sw and supply_sw['state']}",
    )

    curve_st = safe_state(base, token, SUPPLY_TARGET)
    curve_target = fnum(curve_st["state"]) if curve_st else None
    if outdoor is not None:
        expected_curve = lerp_supply_water(outdoor)
        if curve_target is not None:
            report.add(
                "supply_target_matches_policy",
                abs(curve_target - expected_curve) <= 0.6,
                f"ha_target={curve_target} policy={expected_curve} outdoor={outdoor}",
            )
        else:
            curve_target = expected_curve

    tankless = safe_state(base, token, TANKLESS)
    tankless_sp = fnum(tankless.get("attributes", {}).get("temperature")) if tankless else None
    track = supply_tracking_error(tankless_sp, curve_target, tolerance=5.0)
    report.add(
        "tankless_tracks_curve",
        bool(supply_on and track["ok"]),
        f"actual={tankless_sp} target={curve_target} err={track.get('error')} "
        f"reason={track.get('reason')} supply_reset={supply_on}",
    )
    if not supply_on and tankless_sp is not None and curve_target is not None:
        if abs(tankless_sp - curve_target) > 5:
            report.add(
                "tankless_far_from_curve_while_reset_off",
                False,
                f"actual={tankless_sp} curve={curve_target} "
                f"delta={round(tankless_sp - curve_target, 1)}",
            )

    if outdoor is not None:
        for was in (False, True):
            d = wwsd_latch_step(outdoor, was_latched=was)
            report.add(
                f"wwsd_latch_preview_was_{was}",
                True,
                f"outdoor={outdoor} latched={d.latched} restart_below={d.restart_below}",
                severity="warn",
            )

    night = safe_state(base, token, NIGHT_MODE)
    report.add(
        "night_mode_readable",
        night is not None,
        f"{NIGHT_MODE}={night and night['state']}",
    )

    wake_st = safe_state(base, token, MORNING_WAKE)
    morning_wake = fnum(wake_st["state"]) if wake_st else None
    report.add(
        "morning_wake_near_72",
        morning_wake is not None and 70.0 <= morning_wake <= 74.0,
        f"morning_wake={morning_wake} (expected ~72)",
        severity="warn",
    )

    for zone in ZONES:
        target_st = safe_state(base, token, FLOOR_TARGET[zone])
        target = fnum(target_st["state"]) if target_st else None
        bias_st = safe_state(base, token, BIAS[zone])
        bias = fnum(bias_st["state"]) if bias_st else 0.0
        if bias is None:
            bias = 0.0

        clim = safe_state(base, token, CLIMATE[zone])
        if not clim:
            report.add(f"{zone}_climate_present", False, f"missing {CLIMATE[zone]}")
            continue
        sp = fnum(clim.get("attributes", {}).get("temperature"))
        mode = clim.get("state")
        cur = fnum(clim.get("attributes", {}).get("current_temperature"))

        floor_st = safe_state(base, token, FLOOR_SENSOR[zone])
        raw = fnum(floor_st["state"]) if floor_st else cur

        expected_probe = (
            probe_setpoint_for_true_target(target, bias, floor_max=DEFAULT_FLOOR_MAX)
            if target is not None
            else None
        )

        report.add(
            f"{zone}_climate_heat_or_off_ok",
            mode in ("heat", "off"),
            f"mode={mode} sp={sp} cur={cur} target={target} bias={bias}",
        )

        if expected_probe is not None and sp is not None and mode == "heat":
            close = abs(sp - expected_probe) <= 1.0
            report.add(
                f"{zone}_sp_matches_bias_policy",
                close,
                f"sp={sp} expected_probe={expected_probe} true_target={target} bias={bias}",
                severity="warn" if zone != "living_room" else "fail",
            )

        if expected_probe is not None and expected_probe >= DEFAULT_FLOOR_MAX - 0.1 and bias < 0:
            report.add(
                f"{zone}_bias_forces_cap",
                False,
                f"bias={bias} true_target={target} → probe capped at {DEFAULT_FLOOR_MAX}; "
                f"thermostat idles when sensor >= {DEFAULT_FLOOR_MAX}",
                severity="warn",
            )

        if raw is not None and target is not None:
            true_floor = round(raw + bias, 1)
            short = true_floor < target - 1.0
            report.add(
                f"{zone}_true_floor_near_target",
                not short,
                f"raw={raw} true={true_floor} target={target}",
                severity="warn",
            )

    return report


def main() -> int:
    base = os.environ.get("HA_URL", DEFAULT_URL)
    token = os.environ.get("HA_TOKEN", "").strip()
    if not token:
        print("HA_TOKEN env var required", file=sys.stderr)
        return 2

    try:
        report = run(base, token)
    except urllib.error.HTTPError as exc:
        print(f"HA HTTP error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"Healthcheck failed: {exc}", file=sys.stderr)
        return 2

    print("=== Outdoor Reset Healthcheck ===")
    print(f"HA: {base}")
    for c in report.checks:
        if c.ok:
            tag = "PASS"
        elif c.severity == "warn":
            tag = "WARN"
        else:
            tag = "FAIL"
        print(f"[{tag}] {c.name}: {c.detail}")

    print("---")
    print(f"failures={len(report.failed)} warnings={len(report.warnings)}")
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
