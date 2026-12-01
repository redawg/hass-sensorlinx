"""Outdoor Reset and floor-zone control for HBX SensorLinx radiant floors.

Outdoor reset primarily adjusts tankless supply-water temperature from
outdoor conditions. Floor-mode zones are commanded to their configured
floor targets (no drive-gain overshoot). In cold weather, if room air
lags comfort, the floor target may rise by at most +2F.

Legacy room-mode heating curve (when floor control is off):
  target = base + overshoot * ((shutdown - T_outdoor) / (shutdown - design_outdoor))
  Clamped to [base, base + overshoot]
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .night_setback import (
    NightSetbackMixin,
    NightSetbackParams,
    get_night_setback_number_entities,
    get_night_setback_switch_entities,
)
from .cooling_control import (
    CoolingControlMixin,
    CoolingControlParams,
    get_cooling_control_number_entities,
    get_cooling_control_sensor_entities,
    get_cooling_control_switch_entities,
)
from .hvac_orchestrator import (
    HvacOrchestratorMixin,
    HvacOrchestratorParams,
    get_orchestrator_number_entities,
    get_orchestrator_sensor_entities,
    get_orchestrator_switch_entities,
)
from .const import (
    CONF_MAIN_FLOOR_TEMP_SENSOR,
    CONF_MAIN_HVAC_CLIMATE,
    CONF_UPSTAIRS_TEMP_SENSOR,
    DEFAULT_MAIN_FLOOR_TEMP_SENSOR,
    DEFAULT_MAIN_HVAC_CLIMATE,
    DEFAULT_UPSTAIRS_TEMP_SENSOR,
    DOMAIN,
)
from .blower_fan_speed import async_register_blower_fan_speed_services
from .coordinator import SensorlinxCoordinator, SensorlinxDeviceData
from .heating_zones import (
    DEFAULT_EXTERNAL_ZONES,
    HeatingZone,
    get_heating_zones,
    zone_for_key,
)
from .helpers import thm_device_info, zon_device_info
from .night_air_mix import NightAirMixEnableSwitch, NightAirMixMixin, NightAirMixParams
from .or_policy import lerp_supply_water, supply_tracking_error, wwsd_latch_step

_LOGGER = logging.getLogger(__name__)

OUTDOOR_TEMP_ENTITY = "sensor.quail_creek_ames_lake_279th_ct_ne_temperature"
UPDATE_INTERVAL = timedelta(minutes=15)

DEFAULT_BASE = 69.0
DEFAULT_OVERSHOOT = 6.0
DEFAULT_SHUTDOWN = 65.0
DEFAULT_DESIGN_OUTDOOR = 25.0
DEFAULT_FLOOR_MAX = 80.0  # wood floor safety cap
DEFAULT_TILE_FLOOR_MAX = 88.0  # tile zones (e.g. laundry) may run hotter
TILE_FLOOR_ZONES = frozenset({"laundry"})
DEFAULT_FLOOR_TARGET = 72.0
DEFAULT_ZONE_FLOOR_TARGETS: dict[str, float] = {
    "laundry": 74.0,
}


def default_floor_target(zone_key: str) -> float:
    """Per-zone default floor target (72F wood zones, 74F tile)."""
    return DEFAULT_ZONE_FLOOR_TARGETS.get(zone_key, DEFAULT_FLOOR_TARGET)


def default_zone_floor_max(zone_key: str, wood_default: float = DEFAULT_FLOOR_MAX) -> float:
    """Default per-zone floor safety cap."""
    if zone_key in TILE_FLOOR_ZONES:
        return DEFAULT_TILE_FLOOR_MAX
    return wood_default


# Negative bias = sensor reads hot (e.g. probe at loop supply/manifold).
DEFAULT_ZONE_FLOOR_SENSOR_BIAS: dict[str, float] = {
    "living_room": -5.0,
}

DEFAULT_FLOOR_BOOST = 2.0  # max floor-target nudge at design outdoor when room lags
MAX_FLOOR_BOOST = 2.0  # hard cap: outdoor reset may raise floor target at most 2F
DEFAULT_FLOOR_CONTROL_GAIN = 0.0  # unused: zone SP stays at floor target (no drive overshoot)
MIN_VALID_HEAT_SETPOINT = 60.0  # THM may report ~41F after turn_off; always re-command

# Ecobee room-temp sensors: detect lag (slow to reach comfort) for cold-weather
# floor-target boost, and allow a small negative trim when rooms run hot.
ROOM_TRIM_SENSOR_ENTITIES: dict[str, str] = {
    "living_room": "sensor.living_room_temperature",
    "main_area": "sensor.family_room_temperature",
    "main_office": "sensor.office_temperature",
}
ROOM_TRIM_LOW = 71.0  # room avg below this in cold weather -> allow floor-target boost
ROOM_TRIM_HIGH = 75.0  # room avg above this -> nudge setpoint down
ROOM_TRIM_STEP = 0.5  # degrees per control cycle (negative trim only)
ROOM_TRIM_MIN = -2.0  # trim bounds (degrees) — never raise SP via trim
ROOM_TRIM_MAX = 0.0
ROOM_LAG_FULL_BOOST_DELTA = 2.0  # F below ROOM_TRIM_LOW for full available boost

# Supply water temperature reset defaults
DEFAULT_SUPPLY_TEMP_MIN = 80.0  # mild weather supply (tankless hardware floor)
DEFAULT_SUPPLY_TEMP_MAX = 140.0  # cold weather supply water temp
DEFAULT_SUPPLY_ENTITY = "water_heater.main_water_heater"
TANKLESS_MIN_TEMP = 80.0  # physical minimum the Optimal Tankless accepts
TANKLESS_MAX_TEMP = 140.0  # physical maximum the Optimal Tankless can produce
SUPPLY_DEADBAND = 2.0  # don't re-command if within this range
SUPPLY_TRACK_TOLERANCE = 5.0  # °F — off-curve threshold for force/auto-enable
SUPPLY_OFF_CURVE_FORCE_CYCLES = 3  # consecutive apply cycles before force/auto-enable
# Supply boost: fast heat-up without holding max temp longer than needed
BOOST_TARGET_DELTA_T = 10.0  # ideal loop extraction (F) — step down when sustained
BOOST_EFFICIENT_DELTA_T = 8.0  # minimum meaningful extraction during warm-up
BOOST_HIGH_DELTA_T = 18.0  # step down early if over-extracting (saves power)
BOOST_STABLE_CHECKS = 2  # consecutive monitor ticks at target delta-T
BOOST_HEADROOM_F = 15.0  # boost setpoint = optimal + headroom (not always max)
BOOST_MAX_DURATION = timedelta(minutes=25)
BOOST_COOLDOWN = timedelta(minutes=20)
TANKLESS_FAST_SCAN_INTERVAL = 15  # seconds during supply boost
TANKLESS_NORMAL_SCAN_INTERVAL = 60  # seconds during normal operation
BOOST_MONITOR_INTERVAL = timedelta(seconds=15)

# Preheat defaults
DEFAULT_THERMAL_LAG = 20.0  # minutes per degree F of floor temp rise
PREHEAT_CHECK_INTERVAL = timedelta(minutes=15)
TREND_WINDOW_MINUTES = 120  # use last 2 hours of outdoor temp for trend prediction

# Hydronic loop monitoring
DEFAULT_VALVE_COUNT = 1  # valves per zone (for flow estimation)
DEFAULT_FLOW_RATE_PER_VALVE = 0.5  # GPM per valve (typical 1/2" zone valve)
DEFAULT_ELECTRICITY_COST = 0.105  # $/kWh (10.5 cents)
WATER_BTU_FACTOR = 500  # BTU/hr per GPM per degree F delta-T

# WWSD shutdown deadband: once shut off at threshold, don't restart until
# outdoor drops this many degrees below the shutdown temp (prevents cycling
# when outdoor rides 64–66F around a 65F WWSD). Latch is also persisted so
# reloads cannot clear hysteresis mid-bounce.
SHUTDOWN_DEADBAND = 4.0  # degrees F hysteresis (restart only below WWSD-4); kept in sync with or_policy

SIGNAL_FLOOR_MODE_CHANGED = f"{DOMAIN}_floor_mode_changed"


def compute_target(outdoor: float, base: float, overshoot: float,
                   shutdown: float, design_outdoor: float) -> float:
    """Calculate the heating curve target setpoint."""
    temp_range = shutdown - design_outdoor
    if temp_range <= 0:
        return base
    if outdoor >= shutdown:
        return base
    if outdoor <= design_outdoor:
        return base + overshoot
    return round(base + overshoot * ((shutdown - outdoor) / temp_range), 1)


class OutdoorResetController(HvacOrchestratorMixin, CoolingControlMixin, NightSetbackMixin, NightAirMixMixin):
    """Manages the outdoor reset logic and periodically updates zone setpoints."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: SensorlinxCoordinator,
        params: OutdoorResetParams,
        entry_id: str | None = None,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.params = params
        self._entry_id = entry_id
        self._config_entry = None
        self.blower_fan_speed = None
        self._unsub_interval = None
        self._unsub_state = None
        self._unsub_zone_boost = None
        self._unsub_inlet_boost = None
        self._unsub_boost_monitor = None
        # Preheat: track outdoor temp history for trend prediction
        self._temp_history: deque[tuple[datetime, float]] = deque(maxlen=24)
        self._preheat_active: bool = False
        # Supply water fast heat-up boost
        self._supply_boost_active: bool = False
        self._supply_boost_optimal: float | None = None
        self._supply_boost_target: float | None = None
        self._boost_start_inlet: float | None = None
        self._boost_start_time: datetime | None = None
        self._boost_stable_count: int = 0
        self._boost_last_end: datetime | None = None
        self._tankless_scan_interval: int | None = None
        self._unsub_evening_schedule = None
        self._unsub_night_schedule = None
        self._unsub_night_motion = None
        self._unsub_day_restore = None
        self._unsub_morning_check = None
        self._last_commanded_setpoints: dict[str, float] = {}
        self._last_command_at: dict[str, datetime] = {}
        self._manual_raise_learned_at: dict[str, datetime] = {}
        self._unsub_hvac_cool = None
        self._unsub_cool_interval = None
        self._unsub_cool_sensors = None
        self._unsub_hvac_setpoint = None
        self._user_cool_setpoint: float | None = None
        self._upstairs_bias_active: bool = False
        self._precool_triggered_date = None
        self._last_cool_adjustment: float = 0.0
        self._cooling_fans_active: set[str] = set()
        self._furnace_fan_circulation_active: bool = False
        self._furnace_fan_circ_changed_at = None
        self._last_fan_roi: dict[str, Any] = {}
        self._cooling_paused_until = None
        self._cooling_pause_reason = None
        self._init_orchestrator_state()
        self._init_night_air_mix_state()
        self._programmatic_fan_change = False
        self._unsub_cool_fans = None
        self._unsub_cooling_pause = None
        # Per-zone WWSD state: tracks whether each zone is currently in shutdown
        self._zone_in_shutdown: dict[str, bool] = {}
        # Supply tracking: consecutive off-curve apply cycles
        self._supply_off_curve_cycles: int = 0

    @property
    def enabled(self) -> bool:
        return self.params.enabled

    @property
    def outdoor_temp(self) -> float | None:
        state = self.hass.states.get(OUTDOOR_TEMP_ENTITY)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    @property
    def calculated_target(self) -> float:
        outdoor = self.outdoor_temp
        if outdoor is None:
            return self.params.base
        return compute_target(
            outdoor, self.params.base, self.params.overshoot,
            self.params.shutdown, self.params.design_outdoor,
        )

    def zone_target(self, zone_offset: float) -> float:
        return round(self.calculated_target + zone_offset, 1)

    def zone_shutdown_temp(self, zone_name: str) -> float:
        """Effective WWSD shutdown temp for a zone (per-zone override or system-wide)."""
        return self.params.zone_shutdown_temps.get(zone_name, self.params.shutdown)

    def wwsd_restart_temp(self, zone_name: str) -> float:
        """Outdoor temp that must be reached before a latched WWSD zone restarts."""
        return self.zone_shutdown_temp(zone_name) - SHUTDOWN_DEADBAND

    def is_zone_shutdown(self, zone_name: str, outdoor: float) -> bool:
        """Determine if zone should be in shutdown with deadband hysteresis.

        Once a zone shuts down (outdoor >= threshold), it stays off until
        outdoor drops SHUTDOWN_DEADBAND degrees below threshold. Latch is
        persisted so HA reloads cannot re-arm heat during a shoulder-season
        bounce around WWSD. Latch math lives in or_policy.wwsd_latch_step.
        """
        threshold = self.zone_shutdown_temp(zone_name)
        was_shutdown = self._zone_in_shutdown.get(zone_name, False)
        decision = wwsd_latch_step(
            outdoor,
            was_latched=was_shutdown,
            shutdown_temp=threshold,
            deadband=SHUTDOWN_DEADBAND,
        )

        if was_shutdown and not decision.latched:
            self._zone_in_shutdown[zone_name] = False
            self._persist_wwsd_latch(zone_name, False)
            _LOGGER.info(
                "WWSD latch cleared %s: outdoor %.1fF < restart %.1fF "
                "(WWSD %.1fF, deadband %.1fF)",
                zone_name, outdoor, decision.restart_below, threshold, SHUTDOWN_DEADBAND,
            )
            return False

        if not was_shutdown and decision.latched:
            self._zone_in_shutdown[zone_name] = True
            self._persist_wwsd_latch(zone_name, True)
            return True

        return decision.shutdown

    def _persist_wwsd_latch(self, zone_name: str, latched: bool) -> None:
        """Persist per-zone WWSD latch across reloads (skip config-entry reload)."""
        entry = getattr(self, "_config_entry", None)
        if entry is None:
            return
        try:
            key = f"wwsd_latched_{zone_name}"
            new_options = dict(entry.options)
            if latched:
                if new_options.get(key) is True:
                    return
                new_options[key] = True
            else:
                if key not in new_options:
                    return
                new_options.pop(key, None)
            self.hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
            self.hass.config_entries.async_update_entry(entry, options=new_options)
        except Exception:  # noqa: BLE001 - persistence is best-effort
            _LOGGER.debug("Failed to persist WWSD latch for %s", zone_name)

    def _restore_wwsd_latches(self) -> None:
        """Restore WWSD latch from options and current outdoor (startup harden)."""
        entry = getattr(self, "_config_entry", None)
        outdoor = self.outdoor_temp
        for zone in self.get_heating_zones():
            zone_name = zone.zone_key
            threshold = self.zone_shutdown_temp(zone_name)
            restart = self.wwsd_restart_temp(zone_name)
            saved = False
            if entry is not None:
                saved = bool(entry.options.get(f"wwsd_latched_{zone_name}", False))

            climate = self.hass.states.get(zone.climate_entity_id)
            climate_off = climate is not None and climate.state == "off"

            if outdoor is not None and outdoor >= threshold:
                # Still at/above WWSD — force latch on
                self._zone_in_shutdown[zone_name] = True
                if not saved:
                    self._persist_wwsd_latch(zone_name, True)
            elif outdoor is not None and outdoor < restart:
                self._zone_in_shutdown[zone_name] = False
                if saved:
                    self._persist_wwsd_latch(zone_name, False)
            elif saved:
                # In deadband with persisted latch — stay off
                self._zone_in_shutdown[zone_name] = True
            elif outdoor is not None and climate_off:
                # In deadband, latch lost (reload), zone already off — re-latch
                # so shoulder-season bounce cannot flap heat back on.
                self._zone_in_shutdown[zone_name] = True
                self._persist_wwsd_latch(zone_name, True)
            else:
                self._zone_in_shutdown[zone_name] = False

            if self._zone_in_shutdown.get(zone_name):
                _LOGGER.info(
                    "WWSD latch restored %s: outdoor=%s WWSD=%.1f restart=%.1f",
                    zone_name,
                    f"{outdoor:.1f}F" if outdoor is not None else "?",
                    threshold,
                    restart,
                )

    def zone_floor_max(self, zone_name: str) -> float:
        """Per-zone floor safety cap (wood default 80F, tile zones higher)."""
        if zone_name in self.params.zone_floor_max:
            return self.params.zone_floor_max[zone_name]
        return default_zone_floor_max(zone_name, self.params.floor_max)

    def floor_sensor_bias(self, zone_name: str) -> float:
        """Per-zone correction added to raw floor sensor (negative if probe runs hot)."""
        if zone_name in self.params.zone_floor_sensor_bias:
            return self.params.zone_floor_sensor_bias[zone_name]
        return DEFAULT_ZONE_FLOOR_SENSOR_BIAS.get(zone_name, 0.0)

    def effective_floor_temp(self, zone_name: str, raw_floor_temp: float | None) -> float | None:
        """Estimate true slab temp from a misplaced or biased floor probe."""
        if raw_floor_temp is None:
            return None
        return round(raw_floor_temp + self.floor_sensor_bias(zone_name), 1)

    def _is_floor_mode_zone(self, zone_name: str) -> bool:
        zone = zone_for_key(zone_name, self.coordinator, self.params.external_zones)
        if zone is not None and zone.direct_floor_thermostat:
            return True
        return bool(self.params.floor_control_enabled.get(zone_name, False))

    def get_heating_zones(self) -> list[HeatingZone]:
        """All THM and external zones available in Home Assistant."""
        return get_heating_zones(
            self.hass, self.coordinator, self.params.external_zones
        )

    def is_schedule_managed_zone(self, zone_name: str) -> bool:
        """Zones whose setpoints are owned by an on-device schedule (e.g. Watts Home)."""
        zone = zone_for_key(zone_name, self.coordinator, self.params.external_zones)
        if zone is not None and zone.schedule_managed:
            return True
        return bool(self.params.schedule_managed_zones.get(zone_name, False))

    async def _ensure_zone_ready_for_heat(self, zone_name: str) -> None:
        """Clear THM away mode so commanded setpoints can call for heat."""
        # Leave Away alone while openings guard has doors/windows open.
        openings = self.hass.states.get(
            "binary_sensor.sensorlinx_openings_guard_openings_open"
        )
        if openings is not None and openings.state == "on":
            return
        zone = zone_for_key(zone_name, self.coordinator, self.params.external_zones)
        if zone is not None and zone.direct_floor_thermostat:
            return
        away_entity = f"switch.{zone_name}_away_mode"
        state = self.hass.states.get(away_entity)
        if state is not None and state.state == "on":
            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": away_entity}, blocking=True
            )

    def _climate_needs_setpoint_update(
        self, climate_state, zone_target: float
    ) -> bool:
        """Return True when the THM climate entity should be re-commanded."""
        if climate_state is None:
            return True
        if climate_state.state not in ("heat",):
            return True
        current_setpoint = climate_state.attributes.get("temperature")
        if current_setpoint is None:
            return True
        try:
            current = float(current_setpoint)
        except (TypeError, ValueError):
            return True
        if current < MIN_VALID_HEAT_SETPOINT:
            return True
        return abs(current - zone_target) >= 0.5

    def _read_zone_floor_temp(self, zone_name: str) -> float | None:
        """Read raw floor sensor from HA."""
        zone = zone_for_key(zone_name, self.coordinator, self.params.external_zones)
        if zone is not None and zone.direct_floor_thermostat:
            climate_state = self.hass.states.get(zone.climate_entity_id)
            if climate_state is not None:
                current = climate_state.attributes.get("current_temperature")
                if current is not None:
                    try:
                        return float(current)
                    except (TypeError, ValueError):
                        pass
            for sensor_id in (zone.floor_temp_sensor, zone.room_temp_sensor):
                if not sensor_id:
                    continue
                state = self.hass.states.get(sensor_id)
                if state and state.state not in ("unavailable", "unknown"):
                    try:
                        return float(state.state)
                    except (ValueError, TypeError):
                        pass
            return None
        floor_state = self.hass.states.get(f"sensor.{zone_name}_floor_temperature")
        if floor_state and floor_state.state not in ("unavailable", "unknown"):
            try:
                return float(floor_state.state)
            except (ValueError, TypeError):
                pass
        return None

    def _main_hvac_entity(self) -> str | None:
        """Return the linked main HVAC climate entity, if configured and present."""
        entity_id = self.params.main_hvac_climate_entity_id
        if not entity_id:
            return None
        if self.hass.states.get(entity_id) is None:
            return None
        return entity_id

    def _main_hvac_cooling(self) -> bool:
        """True when the main forced-air HVAC is in cool mode."""
        entity_id = self._main_hvac_entity()
        if entity_id is None:
            return False
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return False
        return state.state == "cool"

    async def _async_suppress_floor_heating_for_hvac_cool(
        self, reason: str = "HVAC cool mode"
    ) -> None:
        """Turn off radiant zones and cancel supply boost while HVAC is cooling."""
        changed = False
        if self._supply_boost_active:
            await self._async_end_supply_boost(cancelled=True, reason=reason)
            changed = True
        for entity_id in self._zone_climate_entities():
            climate_state = self.hass.states.get(entity_id)
            if climate_state and climate_state.state not in (
                "off",
                "unavailable",
                "unknown",
            ):
                await self.hass.services.async_call(
                    "climate",
                    "turn_off",
                    {"entity_id": entity_id},
                    blocking=True,
                )
                changed = True
        if changed:
            _LOGGER.info("Floor heating suppressed: %s", reason)

    async def async_setup(self) -> None:
        """Start periodic updates."""
        self._unsub_interval = async_track_time_interval(
            self.hass, self._async_update, UPDATE_INTERVAL
        )
        self._unsub_state = async_track_state_change_event(
            self.hass, [OUTDOOR_TEMP_ENTITY], self._async_on_outdoor_change
        )
        zone_entities = self._zone_climate_entities()
        if zone_entities:
            self._unsub_zone_boost = async_track_state_change_event(
                self.hass, zone_entities, self._async_on_zone_heating_change
            )
        inlet_entity = self.params.return_temp_sensor
        if inlet_entity:
            self._unsub_inlet_boost = async_track_state_change_event(
                self.hass, [inlet_entity], self._async_on_inlet_temp_change
            )
        hvac_entity = self.params.main_hvac_climate_entity_id
        if hvac_entity:
            self._unsub_hvac_cool = async_track_state_change_event(
                self.hass, [hvac_entity], self._async_on_hvac_mode_change
            )
        await self._setup_night_setback()
        await self._setup_cooling_control()
        await self._setup_night_air_mix()
        self._restore_wwsd_latches()
        # Zones may not be ready at first setup — re-sync latch shortly after.
        self.hass.loop.call_later(
            30, lambda: self.hass.async_create_task(self._async_resync_wwsd_latches())
        )
        if self._main_hvac_cooling():
            await self._async_suppress_floor_heating_for_hvac_cool(
                "HVAC already in cool mode"
            )
        # Apply immediately so WWSD / floor targets take effect after restart
        # without waiting for the first outdoor change or 15-minute interval.
        if self.enabled:
            await self._apply_setpoints()

    async def _async_resync_wwsd_latches(self) -> None:
        """Re-apply WWSD latch after climates are available; enforce shutdown."""
        self._restore_wwsd_latches()
        if self.enabled:
            await self._apply_setpoints()

    @callback
    def async_unload(self) -> None:
        """Remove listeners."""
        self._unload_night_setback()
        self._unload_cooling_control()
        self._unload_night_air_mix()
        if self._unsub_interval:
            self._unsub_interval()
        if self._unsub_state:
            self._unsub_state()
        if self._unsub_zone_boost:
            self._unsub_zone_boost()
        if self._unsub_inlet_boost:
            self._unsub_inlet_boost()
        if self._unsub_hvac_cool:
            self._unsub_hvac_cool()
        self._stop_boost_monitor()

    @callback
    def _async_on_hvac_mode_change(self, event) -> None:
        """React immediately when main HVAC enters or leaves cool mode."""
        self.hass.async_create_task(self._handle_hvac_mode_change(event))

    async def _handle_hvac_mode_change(self, event) -> None:
        if not self.enabled:
            return
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        old_state = event.data.get("old_state")
        if new_state.state == "cool":
            await self._async_suppress_floor_heating_for_hvac_cool(
                "HVAC switched to cool mode"
            )
            await self._on_hvac_entered_cool_mode()
        elif old_state and old_state.state == "cool":
            _LOGGER.info("HVAC left cool mode — resuming outdoor reset")
            await self._on_hvac_left_cool_mode()
            await self._async_restore_schedule_managed_zones()
            await self._apply_setpoints()

    async def _async_restore_schedule_managed_zones(self) -> None:
        """Re-arm Watts Home schedules after cool suppression (heat mode only, no setpoint)."""
        for zone in self.get_heating_zones():
            if not self.is_schedule_managed_zone(zone.zone_key):
                continue
            state = self.hass.states.get(zone.climate_entity_id)
            if state is None or state.state not in ("off",):
                continue
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": zone.climate_entity_id, "hvac_mode": "heat"},
                blocking=True,
            )
            _LOGGER.info(
                "Schedule-managed %s: restored heat mode (Watts Home schedule owns setpoint)",
                zone.zone_key,
            )

    async def _async_update(self, _now=None) -> None:
        """Apply setpoints to all THM zones."""
        if not self.enabled:
            return
        await self._apply_setpoints()

    async def _async_on_outdoor_change(self, event) -> None:
        """React to outdoor temperature changes."""
        if not self.enabled:
            return
        await self._apply_setpoints()

    async def _apply_setpoints(self) -> None:
        """Set temperature on each climate entity based on the curve."""
        if self._main_hvac_cooling():
            await self._async_suppress_floor_heating_for_hvac_cool()
            return

        openings = self.hass.states.get(
            "binary_sensor.sensorlinx_openings_guard_openings_open"
        )
        if openings is not None and openings.state == "on":
            _LOGGER.debug(
                "Openings open — skipping outdoor-reset setpoints (away owned by openings guard)"
            )
            return

        # Keep WWSD hysteresis in sync (survives lost in-memory latch / late zones)
        self._restore_wwsd_latches()

        outdoor = self.outdoor_temp
        if outdoor is None:
            _LOGGER.debug("Outdoor temp unavailable, skipping reset update")
            return

        # Adjust supply water temperature alongside zone setpoints
        await self._apply_supply_water_temp(outdoor)

        # Check preheat before shutdown logic
        await self._check_preheat(outdoor)

        target = self.calculated_target

        # Preheat override: skip shutdown logic while pre-warming
        if outdoor >= self.params.shutdown and self._preheat_active:
            _LOGGER.info(
                "Preheat active: outdoor %.1f°F >= shutdown %.1f°F but pre-warming floors",
                outdoor, self.params.shutdown,
            )

        # Ecobee room-temp trim adapts setpoints to actual room comfort.
        self._update_room_trims(outdoor)

        for zone in self.get_heating_zones():
            zone_name = zone.zone_key
            entity_id = zone.climate_entity_id
            schedule_managed = self.is_schedule_managed_zone(zone_name)

            # Schedule-managed zones: WWSD off + safety cap only;
            # day/night setpoints come from the device schedule.
            if schedule_managed:
                zone_shutdown = (
                    self.is_zone_shutdown(zone_name, outdoor)
                    and not self._preheat_active
                )
                if zone_shutdown:
                    zone_sd = self.zone_shutdown_temp(zone_name)
                    _LOGGER.info(
                        "WWSD: outdoor %.1f°F, schedule-managed %s shutdown at %.1f°F "
                        "(restart below %.1f°F)",
                        outdoor,
                        zone_name,
                        zone_sd,
                        self.wwsd_restart_temp(zone_name),
                    )
                    await self.hass.services.async_call(
                        "climate",
                        "turn_off",
                        {"entity_id": entity_id},
                        blocking=True,
                    )
                    continue
                raw_floor_temp = self._read_zone_floor_temp(zone_name)
                floor_temp = self.effective_floor_temp(zone_name, raw_floor_temp)
                zone_cap = self.zone_floor_max(zone_name)
                if floor_temp is not None and floor_temp >= zone_cap:
                    _LOGGER.warning(
                        "Schedule-managed %s: floor %.1f°F >= max %.1f°F, safety off",
                        zone_name, floor_temp, zone_cap,
                    )
                    await self.hass.services.async_call(
                        "climate", "turn_off",
                        {"entity_id": entity_id},
                        blocking=True,
                    )
                else:
                    _LOGGER.debug(
                        "Schedule-managed %s: Watts Home schedule controls setpoints",
                        zone_name,
                    )
                continue

            # Per-zone shutdown with deadband hysteresis to prevent cycling.
            # Floor-mode zones honor WWSD too — holding a warm slab above the
            # outdoor shutdown temp overheats the house in shoulder season.
            zone_shutdown = self.is_zone_shutdown(zone_name, outdoor) and not self._preheat_active

            if zone_shutdown:
                zone_sd = self.zone_shutdown_temp(zone_name)
                mode = "floor" if self._is_floor_mode_zone(zone_name) else "room"
                _LOGGER.info(
                    "WWSD: outdoor %.1f°F, zone %s (%s mode) shutdown at %.1f°F "
                    "(restart below %.1f°F)",
                    outdoor, zone_name, mode, zone_sd, self.wwsd_restart_temp(zone_name),
                )
                await self.hass.services.async_call(
                    "climate", "turn_off",
                    {"entity_id": entity_id},
                    blocking=True,
                )
                continue

            raw_floor_temp = self._read_zone_floor_temp(zone_name)
            floor_temp = self.effective_floor_temp(zone_name, raw_floor_temp)

            # Safety cap: turn off if corrected floor exceeds zone max
            zone_cap = self.zone_floor_max(zone_name)
            if floor_temp is not None and floor_temp >= zone_cap:
                bias = self.floor_sensor_bias(zone_name)
                if bias and raw_floor_temp is not None:
                    _LOGGER.warning(
                        "Floor temp %.1f°F (sensor %.1f°F, bias %+.1f°F) >= max %.1f°F "
                        "for %s, turning off",
                        floor_temp, raw_floor_temp, bias, zone_cap, zone_name,
                    )
                else:
                    _LOGGER.warning(
                        "Floor temp %.1f°F >= max %.1f°F for %s, turning off",
                        floor_temp, zone_cap, zone_name,
                    )
                await self.hass.services.async_call(
                    "climate", "turn_off",
                    {"entity_id": entity_id},
                    blocking=True,
                )
                continue

            # Manual setpoint hold: leave the zone's setpoint alone.
            # Safety logic above (WWSD shutdown, floor-max cap) still applies.
            if self.params.setpoint_hold.get(zone_name, False):
                _LOGGER.debug("Skipping %s - manual setpoint hold is on", zone_name)
                continue

            zone_target = self._resolve_zone_target(
                zone, zone_name, floor_temp, outdoor
            )

            climate_state = self.hass.states.get(entity_id)
            if not self._climate_needs_setpoint_update(climate_state, zone_target):
                _LOGGER.debug("Skipping %s - already at %.1f°F", zone_name, zone_target)
                continue

            floor_mode = self._is_floor_mode_zone(zone_name)
            _LOGGER.debug(
                "Setting %s to %.1f°F (mode=%s, outdoor=%.1f)",
                zone_name, zone_target, "floor" if floor_mode else "room", outdoor,
            )
            await self._ensure_zone_ready_for_heat(zone_name)
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": entity_id, "temperature": zone_target, "hvac_mode": "heat"},
                blocking=True,
            )
            self._last_commanded_setpoints[zone_name] = float(zone_target)
            self._last_command_at[zone_name] = datetime.now()

    def _resolve_zone_target(
        self,
        zone: HeatingZone,
        zone_name: str,
        floor_temp: float | None,
        outdoor: float,
    ) -> float:
        """Compute commanded setpoint for a zone from curve, floor mode, or night setback."""
        floor_mode = self._is_floor_mode_zone(zone_name)

        if self.params.night_setback.active:
            return self._zone_night_target(zone_name, floor_mode, floor_temp, outdoor, zone)

        if floor_mode:
            # Base floor target + optional cold-weather lag boost (max +2F).
            # Outdoor reset still drives tankless supply water; zone SP is the
            # floor target itself — never an extra drive-gain overshoot.
            base_floor_target = self.params.floor_targets.get(
                zone_name, default_floor_target(zone_name)
            )
            floor_target = round(
                base_floor_target
                + self._cold_weather_floor_boost(zone_name, outdoor),
                1,
            )
            if zone is not None and zone.thm_floor_mode:
                # Thermostat's own sensor is its floor probe: it holds the
                # (possibly biased) probe at the setpoint, so command the
                # floor target directly with probe-bias compensation.
                setpoint = self._device_floor_setpoint(zone_name, floor_target)
            elif zone.direct_floor_thermostat:
                setpoint = self._compute_direct_floor_setpoint(
                    floor_temp, floor_target, zone_name
                )
            else:
                setpoint = self._compute_floor_mode_setpoint(
                    floor_temp, floor_target, zone_name
                )
            # Ecobee comfort trim (daytime only): only allow backing off when
            # rooms run hot. Upward correction uses floor-target boost above.
            if not self.params.night_setback.active:
                trim = self.params.zone_room_trim.get(zone_name, 0.0)
                if trim < 0:
                    setpoint = round(max(65.0, setpoint + trim), 1)
            return setpoint

        offset = self.params.zone_offsets.get(zone_name, 0.0)
        return self.zone_target(offset)

    def _device_floor_setpoint(self, zone_name: str, floor_target: float) -> float:
        """Setpoint for a thermostat already in floor-sensor mode.

        The device drives its own (possibly biased) probe to the setpoint, so
        compensate the known probe bias: a probe reading N degrees high needs
        the setpoint raised N degrees for the true slab to hit the target.
        """
        bias = self.floor_sensor_bias(zone_name)
        setpoint = floor_target - bias
        cap = self.zone_floor_max(zone_name)
        return round(max(65.0, min(setpoint, cap)), 1)

    def _room_average(self, zone_name: str) -> float | None:
        """Average room air temp: ecobee sensor + bias-corrected thermostat sensor."""
        vals: list[float] = []
        ecobee_entity = ROOM_TRIM_SENSOR_ENTITIES.get(zone_name)
        if ecobee_entity:
            st = self.hass.states.get(ecobee_entity)
            if st is not None and st.state not in (
                "unavailable", "unknown", "none",
            ):
                try:
                    vals.append(float(st.state))
                except (ValueError, TypeError):
                    pass
        th = self.hass.states.get(f"sensor.{zone_name}_room_temperature")
        if th is not None and th.state not in ("unavailable", "unknown", "none"):
            try:
                vals.append(float(th.state) + self.floor_sensor_bias(zone_name))
            except (ValueError, TypeError):
                pass
        if not vals:
            return None
        return round(sum(vals) / len(vals), 1)

    def _update_room_trims(self, outdoor: float) -> None:
        """Slow negative-only trim when floor-mode rooms run hot.

        Cold-weather lag is handled by ``_cold_weather_floor_boost`` (max +2F
        on the floor target), not by raising zone setpoints via trim.
        """
        if self.params.night_setback.active:
            return
        for zone_name in ROOM_TRIM_SENSOR_ENTITIES:
            if not self._is_floor_mode_zone(zone_name):
                continue
            if self.is_zone_shutdown(zone_name, outdoor):
                continue
            if self.params.setpoint_hold.get(zone_name, False):
                continue
            avg = self._room_average(zone_name)
            if avg is None:
                continue
            trim = self.params.zone_room_trim.get(zone_name, 0.0)
            # Decay any legacy positive trim toward 0; only accumulate negative.
            new_trim = trim
            if trim > ROOM_TRIM_MAX:
                new_trim = max(ROOM_TRIM_MAX, trim - ROOM_TRIM_STEP)
            elif avg > ROOM_TRIM_HIGH:
                new_trim = max(ROOM_TRIM_MIN, trim - ROOM_TRIM_STEP)
            elif avg < ROOM_TRIM_HIGH and trim < 0:
                # Rooms cooled back into band — release negative trim slowly
                new_trim = min(0.0, trim + ROOM_TRIM_STEP)
            if new_trim == trim:
                continue
            new_trim = round(new_trim, 2)
            self.params.zone_room_trim[zone_name] = new_trim
            self._persist_room_trim(zone_name, new_trim)
            _LOGGER.info(
                "Room trim %s: room avg %.1fF -> trim %+.2fF",
                zone_name, avg, new_trim,
            )

    def _persist_room_trim(self, zone_name: str, value: float) -> None:
        """Persist a trim value to the config entry options."""
        entry = getattr(self, "_config_entry", None)
        if entry is None:
            return
        try:
            new_options = dict(entry.options)
            new_options[f"room_trim_{zone_name}"] = value
            # Skip the config-entry reload: a trim step must not tear down and
            # rebuild the integration (every other options persist sets this).
            self.hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
            self.hass.config_entries.async_update_entry(entry, options=new_options)
        except Exception:  # noqa: BLE001 - persistence is best-effort
            _LOGGER.debug("Failed to persist room trim for %s", zone_name)

    def planned_zone_target(self, zone: HeatingZone) -> float | None:
        """Reference target from the heating curve (not applied for schedule-managed zones)."""
        outdoor = self.outdoor_temp
        if outdoor is None:
            return None
        floor_temp = self.effective_floor_temp(
            zone.zone_key, self._read_zone_floor_temp(zone.zone_key)
        )
        return self._resolve_zone_target(zone, zone.zone_key, floor_temp, outdoor)

    def _outdoor_boost_fraction(self, outdoor: float) -> float:
        """0 at WWSD shutdown (mild), 1 at design outdoor (cold / OR max)."""
        temp_range = self.params.shutdown - self.params.design_outdoor
        if temp_range <= 0:
            return 0.0
        if outdoor >= self.params.shutdown:
            return 0.0
        if outdoor <= self.params.design_outdoor:
            return 1.0
        return (self.params.shutdown - outdoor) / temp_range

    def _cold_weather_floor_boost(self, zone_name: str, outdoor: float) -> float:
        """Raise floor target up to +2F when cold outdoors and room air lags.

        Outdoor reset still sets tankless supply water. This only nudges the
        configured floor target when ecobee room air stays below comfort —
        i.e. the room is taking longer to get to temp in cold weather.
        """
        max_boost = min(float(self.params.floor_boost), MAX_FLOOR_BOOST)
        if max_boost <= 0:
            return 0.0
        outdoor_frac = self._outdoor_boost_fraction(outdoor)
        if outdoor_frac <= 0:
            return 0.0
        avg = self._room_average(zone_name)
        if avg is None or avg >= ROOM_TRIM_LOW:
            return 0.0
        lag = ROOM_TRIM_LOW - avg
        lag_frac = min(1.0, lag / ROOM_LAG_FULL_BOOST_DELTA)
        boost = round(max_boost * outdoor_frac * lag_frac, 1)
        if boost > 0:
            _LOGGER.debug(
                "Cold-weather floor boost %s: +%.1fF (outdoor_frac=%.2f lag=%.1fF room=%.1fF)",
                zone_name, boost, outdoor_frac, lag, avg,
            )
        return boost

    def _dynamic_floor_target(self, base_target: float, outdoor: float) -> float:
        """Reference floor target vs outdoor (display / planning).

        Full configured boost at design outdoor; actual commanded boost also
        requires room lag via ``_cold_weather_floor_boost``.
        """
        max_boost = min(float(self.params.floor_boost), MAX_FLOOR_BOOST)
        return round(base_target + max_boost * self._outdoor_boost_fraction(outdoor), 1)

    def _compute_floor_mode_setpoint(
        self, floor_temp: float | None, floor_target: float, zone_name: str
    ) -> float:
        """Command the configured floor target as the THM setpoint.

        Hydronic capacity in cold weather comes from outdoor-reset supply
        water temperature, not from raising the zone setpoint above the
        floor target. When the slab is already warm, drop the setpoint so
        the valve releases and the floor can coast down.

        ``floor_temp`` is bias-corrected (true slab). If the zone probe runs
        hot (negative bias), translate the commanded setpoint so the device
        holds the probe at target - bias (e.g. true 73F -> probe SP 78F).
        """
        cap = self.zone_floor_max(zone_name)
        bias = self.floor_sensor_bias(zone_name)

        def command_for_true(true_target: float) -> float:
            if bias:
                return self._device_floor_setpoint(zone_name, true_target)
            return round(max(65.0, min(true_target, cap)), 1)

        if floor_temp is None:
            return command_for_true(floor_target)

        if floor_temp > floor_target + 1.0:
            true_backoff = min(floor_target - 2.0, floor_temp - 1.0)
            return command_for_true(true_backoff)
        return command_for_true(floor_target)

    def _compute_direct_floor_setpoint(
        self, floor_temp: float | None, floor_target: float, zone_name: str
    ) -> float:
        """Setpoint for direct floor thermostats (e.g. Watts Home Sunstat)."""
        cap = self.zone_floor_max(zone_name)
        target = round(max(65.0, min(floor_target, cap)), 1)
        if floor_temp is None:
            return target

        if floor_temp > floor_target + 1.0:
            return round(max(65.0, min(floor_target - 2.0, floor_temp - 1.0)), 1)
        return target

    @property
    def supply_boost_active(self) -> bool:
        """Whether supply water fast heat-up boost is active."""
        return self._supply_boost_active

    def _zone_climate_entities(self) -> list[str]:
        return [zone.climate_entity_id for zone in self.get_heating_zones()]

    def _climate_is_heating(self, state) -> bool:
        if state is None or state.state in ("unavailable", "unknown"):
            return False
        if state.attributes.get("hvac_action") == "heating":
            return True
        return state.state == "heat"

    def _any_zone_heating(self) -> bool:
        for entity_id in self._zone_climate_entities():
            if self._climate_is_heating(self.hass.states.get(entity_id)):
                return True
        return False

    @callback
    def _async_on_zone_heating_change(self, event) -> None:
        """Start boost when a zone first calls for heat."""
        self.hass.async_create_task(self._handle_zone_heating_change(event))

    async def _handle_zone_heating_change(self, event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        was_heating = self._climate_is_heating(old_state)
        is_heating = self._climate_is_heating(new_state)
        if is_heating and not was_heating:
            await self._async_start_supply_boost()
        elif was_heating and not is_heating and not self._any_zone_heating():
            await self._async_end_supply_boost(cancelled=True)
        await self._maybe_learn_manual_setpoint_raise(event)

    async def _maybe_learn_manual_setpoint_raise(self, event) -> None:
        """If HA/app raises a zone SP while cold, bump floor target (max +2F).

        Manual raises mean the slab/comfort wasn't warm enough — fold that into
        the persisted floor target so outdoor-reset / morning recovery learn.
        """
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not entity_id or new_state is None or old_state is None:
            return
        try:
            new_sp = float(new_state.attributes.get("temperature"))
            old_sp = float(old_state.attributes.get("temperature"))
        except (TypeError, ValueError):
            return
        if new_sp < old_sp + 0.9:
            return

        zone_key = None
        for zone in self.get_heating_zones():
            if zone.climate_entity_id == entity_id:
                zone_key = zone.zone_key
                break
        if zone_key is None or self.is_schedule_managed_zone(zone_key):
            return

        commanded = self._last_commanded_setpoints.get(zone_key)
        commanded_at = self._last_command_at.get(zone_key)
        if commanded is not None and abs(new_sp - commanded) < 0.6:
            return
        if commanded_at is not None and datetime.now() - commanded_at < timedelta(seconds=45):
            return

        outdoor = self.outdoor_temp
        if outdoor is None or outdoor >= self.params.shutdown:
            return

        last_learn = self._manual_raise_learned_at.get(zone_key)
        if last_learn is not None and datetime.now() - last_learn < timedelta(minutes=30):
            return

        base = default_floor_target(zone_key)
        current = float(
            self.params.floor_targets.get(zone_key, base)
        )
        cap = base + MAX_FLOOR_BOOST
        new_target = round(min(cap, max(current, current + 0.5), new_sp), 1)
        if new_target <= current:
            return

        self.params.floor_targets[zone_key] = new_target
        self._manual_raise_learned_at[zone_key] = datetime.now()
        self._last_commanded_setpoints[zone_key] = new_sp
        self._persist_floor_target_option(zone_key, new_target)
        _LOGGER.info(
            "Manual raise learned %s: SP %.1f→%.1fF outdoor=%.1fF "
            "floor_target %.1f→%.1fF (cap %.1f)",
            zone_key, old_sp, new_sp, outdoor, current, new_target, cap,
        )

    def _persist_floor_target_option(self, zone_key: str, value: float) -> None:
        """Persist a learned floor target without reloading the integration."""
        entry = getattr(self, "_config_entry", None)
        if entry is None:
            return
        try:
            new_options = dict(entry.options)
            new_options[f"floor_target_{zone_key}"] = value
            self.hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
            self.hass.config_entries.async_update_entry(entry, options=new_options)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Failed to persist learned floor target for %s", zone_key)

    @callback
    def _async_on_inlet_temp_change(self, event) -> None:
        """Check boost completion when inlet temperature updates."""
        if self._supply_boost_active:
            self.hass.async_create_task(self._async_check_boost_progress())

    def _start_boost_monitor(self) -> None:
        if self._unsub_boost_monitor:
            return
        self._unsub_boost_monitor = async_track_time_interval(
            self.hass, self._async_check_boost_progress, BOOST_MONITOR_INTERVAL
        )

    def _stop_boost_monitor(self) -> None:
        if self._unsub_boost_monitor:
            self._unsub_boost_monitor()
            self._unsub_boost_monitor = None

    def _effective_supply_max(self) -> float:
        """Configured max capped at tankless hardware limit."""
        return min(self.params.supply_temp_max, TANKLESS_MAX_TEMP)

    def _clamp_supply_temp(self, temp: float) -> float:
        """Clamp to tankless hardware range [80, 140] and configured max."""
        return round(
            max(TANKLESS_MIN_TEMP, min(temp, self._effective_supply_max())),
            1,
        )

    def _compute_boost_target(self, optimal: float) -> float:
        """Boost only as hot as needed — optimal + headroom, capped at tankless max."""
        return self._clamp_supply_temp(optimal + BOOST_HEADROOM_F)

    def _boost_cooldown_active(self) -> bool:
        if self._boost_last_end is None:
            return False
        return datetime.now() - self._boost_last_end < BOOST_COOLDOWN

    async def _async_start_supply_boost(self) -> None:
        """Raise supply temp briefly when a zone calls for heat and loop dT is low."""
        if self._main_hvac_cooling():
            return
        if not self.params.supply_control_enabled or not self.params.supply_boost_enabled:
            return
        if self._supply_boost_active or not self.params.supply_entity_id:
            return
        if self._boost_cooldown_active():
            _LOGGER.debug("Supply boost skipped: cooldown active")
            return

        outdoor = self.outdoor_temp
        if outdoor is None:
            return

        optimal = self._compute_supply_water_temp(outdoor)
        boost_target = self._compute_boost_target(optimal)
        if boost_target <= optimal + SUPPLY_DEADBAND:
            return

        dt = self.delta_t
        if dt is not None and dt >= BOOST_TARGET_DELTA_T:
            _LOGGER.debug(
                "Supply boost skipped: delta-T %.1fF already at target", dt,
            )
            return

        inlet = self.return_water_actual
        if (
            dt is not None
            and dt >= BOOST_EFFICIENT_DELTA_T
            and inlet is not None
            and self.supply_water_actual is not None
            and abs(self.supply_water_actual - optimal) < SUPPLY_DEADBAND * 3
        ):
            _LOGGER.debug("Supply boost skipped: loop already efficient")
            return

        self._supply_boost_active = True
        self._supply_boost_optimal = optimal
        self._supply_boost_target = boost_target
        self._boost_start_inlet = inlet
        self._boost_start_time = datetime.now()
        self._boost_stable_count = 0
        _LOGGER.info(
            "Supply boost START: inlet=%s, dT=%s, boost=%.1fF, optimal=%.1fF",
            f"{inlet:.1f}F" if inlet is not None else "unknown",
            f"{dt:.1f}F" if dt is not None else "unknown",
            boost_target,
            optimal,
        )
        await self._async_set_supply_temperature(boost_target, force=True)
        await self._async_set_tankless_scan_interval(TANKLESS_FAST_SCAN_INTERVAL)
        self._start_boost_monitor()

    async def _async_end_supply_boost(
        self, *, cancelled: bool = False, reason: str = "complete",
    ) -> None:
        """Restore optimal supply temp and normal tankless polling."""
        if not self._supply_boost_active:
            return

        optimal = self._supply_boost_optimal
        inlet = self.return_water_actual
        dt = self.delta_t
        self._supply_boost_active = False
        self._supply_boost_optimal = None
        self._supply_boost_target = None
        self._boost_start_inlet = None
        self._boost_start_time = None
        self._boost_stable_count = 0
        self._boost_last_end = datetime.now()
        self._stop_boost_monitor()

        if cancelled:
            _LOGGER.info("Supply boost CANCELLED (%s)", reason)
        else:
            _LOGGER.info(
                "Supply boost DONE (%s): inlet=%s, dT=%s, restoring optimal %.1fF",
                reason,
                f"{inlet:.1f}F" if inlet is not None else "unknown",
                f"{dt:.1f}F" if dt is not None else "unknown",
                optimal or 0,
            )

        if optimal is not None:
            await self._async_set_supply_temperature(optimal, force=True)
        await self._async_set_tankless_scan_interval(TANKLESS_NORMAL_SCAN_INTERVAL)

    async def _async_check_boost_progress(self, _now=None) -> None:
        """End boost when delta-T shows efficient heat transfer (power-optimal)."""
        if not self._supply_boost_active:
            return
        if not self._any_zone_heating():
            await self._async_end_supply_boost(cancelled=True, reason="no_zone_demand")
            return

        if (
            self._boost_start_time is not None
            and datetime.now() - self._boost_start_time >= BOOST_MAX_DURATION
        ):
            await self._async_end_supply_boost(reason="max_duration")
            return

        dt = self.delta_t
        if dt is None:
            return

        if dt >= BOOST_HIGH_DELTA_T:
            await self._async_end_supply_boost(reason="high_delta_t")
            return

        if dt >= BOOST_TARGET_DELTA_T:
            self._boost_stable_count += 1
            if self._boost_stable_count >= BOOST_STABLE_CHECKS:
                await self._async_end_supply_boost(reason="delta_t_stable")
        else:
            self._boost_stable_count = 0

    async def _async_set_tankless_scan_interval(self, seconds: int) -> None:
        """Change Optimal Tankless cloud polling interval."""
        if self._tankless_scan_interval == seconds:
            return
        if not self.hass.services.has_service("optimaltankless", "set_scan_interval"):
            _LOGGER.debug("optimaltankless.set_scan_interval not available")
            return
        await self.hass.services.async_call(
            "optimaltankless",
            "set_scan_interval",
            {"scan_interval": seconds},
            blocking=True,
        )
        self._tankless_scan_interval = seconds
        _LOGGER.info("Tankless scan interval set to %ds", seconds)

    async def _async_set_supply_temperature(self, target: float, *, force: bool = False) -> bool:
        """Command the supply water heater entity to a target temperature."""
        entity_id = self.params.supply_entity_id
        if not entity_id:
            return False

        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            _LOGGER.debug("Supply entity %s unavailable", entity_id)
            return False

        try:
            if entity_id.startswith("climate.") or entity_id.startswith("water_heater."):
                current = float(state.attributes.get("temperature", 0) or 0)
            else:
                current = float(state.state)
        except (ValueError, TypeError):
            current = 0.0

        target = self._clamp_supply_temp(target)
        if not force and abs(current - target) < SUPPLY_DEADBAND:
            return False

        set_value = round(target) if entity_id.startswith("water_heater.") else target
        if entity_id.startswith("water_heater."):
            set_value = max(TANKLESS_MIN_TEMP, min(set_value, TANKLESS_MAX_TEMP))
        _LOGGER.info("Setting supply %s to %sF (was %.1fF)", entity_id, set_value, current)

        if entity_id.startswith("climate."):
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": entity_id, "temperature": set_value},
                blocking=True,
            )
        elif entity_id.startswith("number."):
            await self.hass.services.async_call(
                "number", "set_value",
                {"entity_id": entity_id, "value": set_value},
                blocking=True,
            )
        elif entity_id.startswith("water_heater."):
            await self.hass.services.async_call(
                "water_heater", "set_temperature",
                {"entity_id": entity_id, "temperature": set_value},
                blocking=True,
            )
        else:
            _LOGGER.warning("Unsupported entity type for supply control: %s", entity_id)
            return False
        return True

    def _compute_supply_water_temp(self, outdoor: float) -> float:
        """Compute target supply water temperature based on outdoor temp.

        Linear interpolation across the tankless range (or_policy.lerp_supply_water):
        - At shutdown (65F outdoor): supply = supply_temp_min (80F)
        - At design outdoor (25F): supply = supply_temp_max (140F)
        """
        return self._clamp_supply_temp(
            lerp_supply_water(
                outdoor,
                shutdown=self.params.shutdown,
                design_outdoor=self.params.design_outdoor,
                supply_min=self.params.supply_temp_min,
                supply_max=self._effective_supply_max(),
            )
        )

    def _ensure_supply_entity(self) -> str | None:
        """Guarantee a tankless entity id for supply control."""
        if not self.params.supply_entity_id:
            self.params.supply_entity_id = DEFAULT_SUPPLY_ENTITY
        return self.params.supply_entity_id

    def _persist_supply_control_enabled(self, enabled: bool) -> None:
        """Persist supply-reset switch so reloads keep the user's choice."""
        entry = getattr(self, "_config_entry", None)
        if entry is None and self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        new_options = dict(entry.options)
        if new_options.get("supply_control_enabled") == enabled:
            return
        new_options["supply_control_enabled"] = enabled
        if self.params.supply_entity_id:
            new_options.setdefault("supply_entity_id", self.params.supply_entity_id)
        self.hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)
        self._config_entry = entry

    async def _async_notify_supply_off_curve(
        self, *, actual: float | None, target: float, enabled: bool, auto_enabled: bool,
    ) -> None:
        """Surface a sticky HA notification when tankless drifts off the curve."""
        if not self.hass.services.has_service("persistent_notification", "create"):
            return
        verb = "auto-enabled supply reset" if auto_enabled else (
            "forcing tankless setpoint" if enabled else "supply reset is off"
        )
        message = (
            f"SensorLinx {verb}: tankless {actual}°F vs curve {target}°F "
            f"(tolerance ±{SUPPLY_TRACK_TOLERANCE}°F)."
        )
        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "SensorLinx supply water off curve",
                "message": message,
                "notification_id": "sensorlinx_supply_off_curve",
            },
            blocking=False,
        )

    async def _apply_supply_water_temp(self, outdoor: float) -> None:
        """Adjust the water heater setpoint based on outdoor temperature.

        When outdoor reset is on but supply reset is off and tankless is far
        from the curve for several cycles, auto-enable supply reset. When
        supply reset is on but the tankless ignores soft commands, force
        re-command after the same streak.
        """
        if self._supply_boost_active:
            return

        self._ensure_supply_entity()
        target_supply = self._compute_supply_water_temp(outdoor)
        actual = self.supply_water_actual
        track = supply_tracking_error(
            actual, target_supply, tolerance=SUPPLY_TRACK_TOLERANCE,
        )

        if not track["ok"]:
            self._supply_off_curve_cycles += 1
        else:
            self._supply_off_curve_cycles = 0

        auto_enabled = False
        if (
            self.params.enabled
            and not self.params.supply_control_enabled
            and self._supply_off_curve_cycles >= SUPPLY_OFF_CURVE_FORCE_CYCLES
        ):
            _LOGGER.warning(
                "Supply reset OFF while outdoor reset ON and tankless off-curve "
                "(actual=%s target=%.1f err=%s for %d cycles) — auto-enabling",
                actual, target_supply, track.get("error"), self._supply_off_curve_cycles,
            )
            self.params.supply_control_enabled = True
            self._persist_supply_control_enabled(True)
            auto_enabled = True
            await self._async_notify_supply_off_curve(
                actual=actual,
                target=target_supply,
                enabled=True,
                auto_enabled=True,
            )

        if not self.params.supply_control_enabled:
            if (
                self.params.enabled
                and not track["ok"]
                and self._supply_off_curve_cycles == 1
            ):
                _LOGGER.warning(
                    "Supply water reset disabled; tankless %.1fF vs curve %.1fF",
                    actual if actual is not None else float("nan"),
                    target_supply,
                )
            return

        force = auto_enabled or (
            not track["ok"]
            and self._supply_off_curve_cycles >= SUPPLY_OFF_CURVE_FORCE_CYCLES
        )
        changed = await self._async_set_supply_temperature(
            target_supply, force=force,
        )
        if force:
            _LOGGER.warning(
                "Forced supply setpoint to %.1fF after %d off-curve cycles "
                "(actual=%s, changed=%s, auto_enabled=%s)",
                target_supply,
                self._supply_off_curve_cycles,
                actual,
                changed,
                auto_enabled,
            )
            if not auto_enabled:
                await self._async_notify_supply_off_curve(
                    actual=actual,
                    target=target_supply,
                    enabled=True,
                    auto_enabled=False,
                )
            self._supply_off_curve_cycles = 0
        elif track["ok"]:
            self._supply_off_curve_cycles = 0

        if self._tankless_scan_interval != TANKLESS_NORMAL_SCAN_INTERVAL:
            await self._async_set_tankless_scan_interval(TANKLESS_NORMAL_SCAN_INTERVAL)

    # ------------------------------------------------------------------
    # Preheat: start heating before outdoor drops below shutdown
    # ------------------------------------------------------------------

    def _record_outdoor_temp(self, outdoor: float) -> None:
        """Record outdoor temp reading for trend analysis."""
        self._temp_history.append((datetime.now(), outdoor))

    async def _estimate_minutes_to_shutdown_async(self, outdoor: float) -> float | None:
        """Estimate time to WWSD shutdown from actual outdoor trend."""
        shutdown = self.params.shutdown
        if outdoor < shutdown:
            return 0.0

        if not self.params.orchestrator.enabled:
            minutes_from_forecast = await self._check_forecast_for_shutdown()
            if minutes_from_forecast is not None:
                return minutes_from_forecast
        elif getattr(self, "_daily_plan", None) and self._daily_plan.planned_heat_at:
            plan = self._daily_plan
            if plan.cold_night_planned and plan.planned_heat_at:
                minutes = (plan.planned_heat_at - datetime.now()).total_seconds() / 60.0
                if minutes > 0:
                    return minutes

        return self._estimate_minutes_to_shutdown_trend(outdoor)

    def _estimate_minutes_to_shutdown(self, outdoor: float) -> float | None:
        """Sync trend-only estimate (used by sensor for attributes)."""
        if outdoor < self.params.shutdown:
            return 0.0
        return self._estimate_minutes_to_shutdown_trend(outdoor)

    def _estimate_minutes_to_shutdown_trend(self, outdoor: float) -> float | None:
        """Estimate using trend analysis on recent outdoor temp history.

        Returns None if temp is not dropping toward shutdown.
        """
        shutdown = self.params.shutdown

        # Fallback: trend-based using temp history
        if len(self._temp_history) < 4:
            return None

        # Get readings from last TREND_WINDOW_MINUTES
        now = datetime.now()
        cutoff = now - timedelta(minutes=TREND_WINDOW_MINUTES)
        recent = [(t, temp) for t, temp in self._temp_history if t >= cutoff]

        if len(recent) < 3:
            return None

        # Calculate rate of change (degrees per minute)
        first_time, first_temp = recent[0]
        last_time, last_temp = recent[-1]
        elapsed_min = (last_time - first_time).total_seconds() / 60.0

        if elapsed_min < 15:
            return None

        rate = (last_temp - first_temp) / elapsed_min  # deg/min (negative = cooling)

        if rate >= 0:
            # Temp is rising or stable — no preheat needed
            return None

        # How many minutes until we hit shutdown?
        degrees_to_go = outdoor - shutdown
        minutes_to_shutdown = degrees_to_go / abs(rate)

        _LOGGER.debug(
            "Preheat trend: rate=%.3f deg/min, degrees_to_go=%.1f, ETA=%.0f min",
            rate, degrees_to_go, minutes_to_shutdown,
        )
        return minutes_to_shutdown

    async def _check_forecast_for_shutdown(self) -> float | None:
        """Check weather forecast for when temp will cross shutdown.

        Uses HA's weather.get_forecasts service (2024+) with fallback to
        entity attributes. Tries forecast_entity_id first, then any available
        weather entity.
        """
        forecast_entities = []
        if self.params.forecast_entity_id:
            forecast_entities.append(self.params.forecast_entity_id)

        # Auto-discover weather entities as fallback
        for state in self.hass.states.async_all("weather"):
            if state.entity_id not in forecast_entities:
                forecast_entities.append(state.entity_id)

        if not forecast_entities:
            return None

        for entity_id in forecast_entities:
            result = await self._get_hourly_forecast(entity_id)
            if result is not None:
                return result

        return None

    async def _get_hourly_forecast(self, entity_id: str) -> float | None:
        """Get hourly forecast from a weather entity and find shutdown crossing."""
        shutdown = self.params.shutdown
        now = datetime.now()

        # Try HA 2024+ service call (weather.get_forecasts)
        try:
            response = await self.hass.services.async_call(
                "weather", "get_forecasts",
                {"entity_id": entity_id, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            if response and entity_id in response:
                forecast = response[entity_id].get("forecast", [])
                if forecast:
                    return self._find_shutdown_crossing(forecast, shutdown, now)
        except Exception as exc:
            _LOGGER.debug("Forecast service call failed for %s: %s", entity_id, exc)

        # Fallback: check entity attributes (older HA)
        state = self.hass.states.get(entity_id)
        if state and state.attributes.get("forecast"):
            forecast = state.attributes["forecast"]
            return self._find_shutdown_crossing(forecast, shutdown, now)

        return None

    def _find_shutdown_crossing(
        self, forecast: list[dict], shutdown: float, now: datetime
    ) -> float | None:
        """Scan forecast entries to find when temp first drops below shutdown."""
        for entry in forecast:
            fc_time_str = entry.get("datetime")
            fc_temp = entry.get("temperature")
            if fc_time_str is None or fc_temp is None:
                continue

            # Convert forecast temp to F if needed (check unit)
            try:
                fc_temp_f = float(fc_temp)
            except (ValueError, TypeError):
                continue

            if fc_temp_f < shutdown:
                try:
                    fc_time = datetime.fromisoformat(
                        fc_time_str.replace("Z", "+00:00")
                    )
                    # Strip timezone for comparison with local now
                    fc_time_naive = fc_time.replace(tzinfo=None)
                    minutes_away = (fc_time_naive - now).total_seconds() / 60.0
                except (ValueError, TypeError):
                    continue

                if minutes_away > 0:
                    _LOGGER.debug(
                        "Preheat forecast: %.1f°F < shutdown %.1f°F at %s (%.0f min)",
                        fc_temp_f, shutdown, fc_time_str, minutes_away,
                    )
                    return minutes_away

        return None

    def _compute_preheat_lead_time(self) -> float:
        """Minutes before shutdown needed — worst case across zones."""
        lead_minutes = 0.0
        for zone in self.get_heating_zones():
            zone_name = zone.zone_key
            if self.is_schedule_managed_zone(zone_name):
                continue
            raw_floor = self._read_zone_floor_temp(zone_name)
            floor_temp = self.effective_floor_temp(zone_name, raw_floor)
            deficit = 0.0
            if floor_temp is not None:
                floor_target = self.params.floor_targets.get(
                    zone_name, DEFAULT_FLOOR_TARGET
                )
                deficit = max(0, floor_target - floor_temp)
            lag = self.zone_thermal_lag(zone_name)
            lead_minutes = max(lead_minutes, lag * max(deficit, 2.0))
        return lead_minutes

    async def _check_preheat(self, outdoor: float) -> None:
        """Check if preheat should be activated based on forecast/trend."""
        if not self.params.preheat_enabled:
            self._preheat_active = False
            return

        # Only relevant when outdoor is ABOVE shutdown (system would normally be off)
        if outdoor < self.params.shutdown:
            self._preheat_active = False
            return

        self._record_outdoor_temp(outdoor)

        minutes_to_shutdown = await self._estimate_minutes_to_shutdown_async(outdoor)
        if minutes_to_shutdown is None:
            # Can't estimate — not cooling, no preheat needed
            if self._preheat_active:
                _LOGGER.info("Preheat: trend reversed, deactivating")
                self._preheat_active = False
            return

        lead_time = self._compute_preheat_lead_time()

        if minutes_to_shutdown <= lead_time:
            if not self._preheat_active:
                _LOGGER.info(
                    "PREHEAT ACTIVATED: outdoor=%.1f, ETA to shutdown=%.0f min, "
                    "lead_time=%.0f min — starting floor heating now",
                    outdoor, minutes_to_shutdown, lead_time,
                )
                self._preheat_active = True
        else:
            if self._preheat_active:
                _LOGGER.info("Preheat: no longer needed (ETA=%.0f > lead=%.0f), deactivating",
                             minutes_to_shutdown, lead_time)
            self._preheat_active = False

    @property
    def preheat_active(self) -> bool:
        """Whether preheat mode is currently active."""
        return self._preheat_active

    # ------------------------------------------------------------------
    # Hydronic loop monitoring: supply/return temps, delta-T, BTU output
    # ------------------------------------------------------------------

    @property
    def supply_water_actual(self) -> float | None:
        """Read actual supply (input) water temperature from sensor."""
        entity_id = self.params.supply_temp_sensor
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    @property
    def return_water_actual(self) -> float | None:
        """Read actual return (output) water temperature from sensor."""
        entity_id = self.params.return_temp_sensor
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    @property
    def delta_t(self) -> float | None:
        """Temperature drop across the floor loop (supply - return)."""
        supply = self.supply_water_actual
        ret = self.return_water_actual
        if supply is None or ret is None:
            return None
        return round(supply - ret, 1)

    @property
    def actual_flow_rate(self) -> float | None:
        """Read actual system flow rate from configured sensor (GPM)."""
        entity_id = self.params.flow_rate_sensor
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def zone_flow_rate(self, zone_name: str) -> float:
        """Estimated flow rate for a zone based on valve count (GPM)."""
        valves = self.params.zone_valve_counts.get(zone_name, DEFAULT_VALVE_COUNT)
        return valves * self.params.flow_rate_per_valve

    def zone_btu_output(self, zone_name: str) -> float | None:
        """Estimated BTU/hr heat delivery for a zone.

        Formula: BTU/hr = 500 * GPM * delta-T
        (500 factor = 60 min/hr * 8.33 lb/gal * 1 BTU/lb/°F)
        """
        dt = self.delta_t
        if dt is None or dt <= 0:
            return None
        flow = self.zone_flow_rate(zone_name)
        return round(WATER_BTU_FACTOR * flow * dt, 0)

    def total_system_btu(self) -> float | None:
        """Total BTU/hr across all zones currently heating.

        Uses actual flow sensor from tankless if available, otherwise
        sums estimated per-zone flows for active zones.
        """
        dt = self.delta_t
        if dt is None or dt <= 0:
            return None
        actual_flow = self.actual_flow_rate
        if actual_flow is not None:
            if actual_flow <= 0:
                return None
            return round(WATER_BTU_FACTOR * actual_flow * dt, 0)
        total_flow = 0.0
        for zone in self.get_heating_zones():
            zone_name = zone.zone_key
            entity_id = zone.climate_entity_id
            state = self.hass.states.get(entity_id)
            if state and state.state == "heat":
                total_flow += self.zone_flow_rate(zone_name)
        if total_flow == 0:
            return None
        return round(WATER_BTU_FACTOR * total_flow * dt, 0)


class OutdoorResetParams:
    """Stores mutable outdoor reset parameters, updated by number entities."""

    def __init__(self) -> None:
        self.enabled: bool = True
        self.base: float = DEFAULT_BASE
        self.overshoot: float = DEFAULT_OVERSHOOT
        self.shutdown: float = DEFAULT_SHUTDOWN
        self.design_outdoor: float = DEFAULT_DESIGN_OUTDOOR
        self.floor_max: float = DEFAULT_FLOOR_MAX
        self.zone_floor_max: dict[str, float] = {}
        self.zone_floor_sensor_bias: dict[str, float] = {}
        self.zone_room_trim: dict[str, float] = {}  # ecobee comfort trim per zone
        self.zone_offsets: dict[str, float] = {}
        self.floor_control_enabled: dict[str, bool] = {}
        self.setpoint_hold: dict[str, bool] = {}  # zone_key -> True skips commanded setpoints
        self.floor_targets: dict[str, float] = {}
        self.floor_boost: float = DEFAULT_FLOOR_BOOST
        self.floor_control_gain: float = DEFAULT_FLOOR_CONTROL_GAIN  # legacy; zone SP no longer overshoots
        # Supply water temperature reset
        self.supply_temp_min: float = DEFAULT_SUPPLY_TEMP_MIN
        self.supply_temp_max: float = DEFAULT_SUPPLY_TEMP_MAX
        self.supply_entity_id: str | None = DEFAULT_SUPPLY_ENTITY
        # Default ON: outdoor reset owns tankless supply; switch persists via options.
        self.supply_control_enabled: bool = True
        self.supply_boost_enabled: bool = True
        # Preheat
        self.preheat_enabled: bool = True
        self.thermal_lag: float = DEFAULT_THERMAL_LAG  # min per degree F
        self.forecast_entity_id: str | None = None  # weather.X entity for hourly forecast
        # Hydronic loop monitoring
        self.supply_temp_sensor: str | None = None  # sensor for water input temp
        self.return_temp_sensor: str | None = None  # sensor for water output temp
        self.flow_rate_sensor: str | None = None  # actual GPM sensor (e.g. from tankless)
        self.zone_valve_counts: dict[str, int] = {}  # zone_name -> number of valves
        self.flow_rate_per_valve: float = DEFAULT_FLOW_RATE_PER_VALVE
        self.electricity_cost_per_kwh: float = DEFAULT_ELECTRICITY_COST
        self.zone_shutdown_temps: dict[str, float] = {}  # per-zone override (None = use system)
        self.main_hvac_climate_entity_id: str | None = DEFAULT_MAIN_HVAC_CLIMATE
        self.night_setback: NightSetbackParams = NightSetbackParams()
        self.cooling_control: CoolingControlParams = CoolingControlParams()
        self.orchestrator: HvacOrchestratorParams = HvacOrchestratorParams()
        self.night_air_mix: NightAirMixParams = NightAirMixParams()
        self.external_zones: tuple[HeatingZone, ...] = DEFAULT_EXTERNAL_ZONES
        self.schedule_managed_zones: dict[str, bool] = {}


# ---------------------------------------------------------------------------
# Entity setup (called from __init__.py)
# ---------------------------------------------------------------------------

async def async_setup_outdoor_reset(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: SensorlinxCoordinator,
) -> OutdoorResetController:
    """Create the outdoor reset controller and register it."""
    params = OutdoorResetParams()

    # Restore persisted options
    supply_entity = entry.options.get("supply_entity_id")
    if supply_entity:
        params.supply_entity_id = supply_entity
    elif not params.supply_entity_id:
        params.supply_entity_id = DEFAULT_SUPPLY_ENTITY
    if "supply_control_enabled" in entry.options:
        params.supply_control_enabled = bool(entry.options["supply_control_enabled"])
    forecast_entity = entry.options.get("forecast_entity_id")
    if forecast_entity:
        params.forecast_entity_id = forecast_entity
    supply_temp_sensor = entry.options.get("supply_temp_sensor")
    if supply_temp_sensor:
        params.supply_temp_sensor = supply_temp_sensor
    return_temp_sensor = entry.options.get("return_temp_sensor")
    if return_temp_sensor:
        params.return_temp_sensor = return_temp_sensor
    flow_rate_sensor = entry.options.get("flow_rate_sensor")
    if flow_rate_sensor:
        params.flow_rate_sensor = flow_rate_sensor
    electricity_cost = entry.options.get("electricity_cost_per_kwh")
    if electricity_cost is not None:
        try:
            params.electricity_cost_per_kwh = float(electricity_cost)
        except (ValueError, TypeError):
            pass
    params.main_hvac_climate_entity_id = entry.options.get(
        CONF_MAIN_HVAC_CLIMATE, DEFAULT_MAIN_HVAC_CLIMATE
    )
    params.cooling_control.upstairs_sensor = entry.options.get(
        CONF_UPSTAIRS_TEMP_SENSOR, DEFAULT_UPSTAIRS_TEMP_SENSOR
    )
    params.cooling_control.main_floor_sensor = entry.options.get(
        CONF_MAIN_FLOOR_TEMP_SENSOR, DEFAULT_MAIN_FLOOR_TEMP_SENSOR
    )
    # Hunter/Sidney bedroom fans are not automated.
    params.cooling_control.hunter_fan = ""
    params.cooling_control.sidney_fan = ""
    params.cooling_control.bedroom_fans_enabled = False

    # Restore per-zone valve counts and floor mode from options
    for key, value in entry.options.items():
        if key.startswith("zone_valves_"):
            zone_key = key[len("zone_valves_"):]
            try:
                params.zone_valve_counts[zone_key] = int(value)
            except (ValueError, TypeError):
                pass
        elif key.startswith("floor_mode_"):
            zone_key = key[len("floor_mode_"):]
            params.floor_control_enabled[zone_key] = bool(value)
        elif key.startswith("floor_max_"):
            zone_key = key[len("floor_max_"):]
            try:
                params.zone_floor_max[zone_key] = float(value)
            except (ValueError, TypeError):
                pass
        elif key.startswith("floor_bias_"):
            zone_key = key[len("floor_bias_"):]
            try:
                params.zone_floor_sensor_bias[zone_key] = float(value)
            except (ValueError, TypeError):
                pass
        elif key.startswith("room_trim_"):
            zone_key = key[len("room_trim_"):]
            try:
                params.zone_room_trim[zone_key] = float(value)
            except (ValueError, TypeError):
                pass
        elif key.startswith("thermal_lag_"):
            zone_key = key[len("thermal_lag_"):]
            try:
                params.orchestrator.zone_thermal_lag[zone_key] = float(value)
            except (ValueError, TypeError):
                pass
        elif key.startswith("zone_shutdown_"):
            zone_key = key[len("zone_shutdown_"):]
            try:
                params.zone_shutdown_temps[zone_key] = float(value)
            except (ValueError, TypeError):
                pass

    controller = OutdoorResetController(hass, coordinator, params, entry.entry_id)
    controller._config_entry = entry

    # Blower services must exist before async_setup — night air mix programs speed_3 on start.
    async_register_blower_fan_speed_services(hass, controller)

    for zone in params.external_zones:
        if hass.states.get(zone.climate_entity_id) is None:
            continue
        if zone.schedule_managed:
            params.schedule_managed_zones[zone.zone_key] = True
        elif zone.direct_floor_thermostat:
            params.floor_control_enabled.setdefault(zone.zone_key, True)
        if not zone.schedule_managed:
            params.floor_targets.setdefault(
                zone.zone_key, default_floor_target(zone.zone_key)
            )
        if zone.zone_key in TILE_FLOOR_ZONES:
            params.zone_floor_max.setdefault(
                zone.zone_key, default_zone_floor_max(zone.zone_key, params.floor_max)
            )

    await controller.async_setup()

    # Register services for configuring external entity links
    async def handle_set_supply_entity(call):
        entity_id = call.data.get("entity_id")
        controller.params.supply_entity_id = entity_id
        live_entry = hass.config_entries.async_get_entry(entry.entry_id)
        if live_entry is None:
            _LOGGER.error("Cannot find config entry for options update")
            return
        new_options = dict(live_entry.options)
        new_options["supply_entity_id"] = entity_id
        hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
        hass.config_entries.async_update_entry(live_entry, options=new_options)
        _LOGGER.info("Supply water entity set to: %s", entity_id)

    async def handle_set_forecast_entity(call):
        entity_id = call.data.get("entity_id")
        controller.params.forecast_entity_id = entity_id
        live_entry = hass.config_entries.async_get_entry(entry.entry_id)
        if live_entry is None:
            _LOGGER.error("Cannot find config entry for options update")
            return
        new_options = dict(live_entry.options)
        new_options["forecast_entity_id"] = entity_id
        hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
        hass.config_entries.async_update_entry(live_entry, options=new_options)
        _LOGGER.info("Forecast entity set to: %s", entity_id)

    async def handle_set_hydronic_sensors(call):
        supply_sensor = call.data.get("supply_temp_sensor")
        return_sensor = call.data.get("return_temp_sensor")
        flow_sensor = call.data.get("flow_rate_sensor")
        live_entry = hass.config_entries.async_get_entry(entry.entry_id)
        if live_entry is None:
            _LOGGER.error("Cannot find config entry %s for options update", entry.entry_id)
            return
        new_options = dict(live_entry.options)
        if supply_sensor:
            controller.params.supply_temp_sensor = supply_sensor
            new_options["supply_temp_sensor"] = supply_sensor
        if return_sensor:
            controller.params.return_temp_sensor = return_sensor
            new_options["return_temp_sensor"] = return_sensor
        if flow_sensor:
            controller.params.flow_rate_sensor = flow_sensor
            new_options["flow_rate_sensor"] = flow_sensor
        hass.data.setdefault(DOMAIN, {})[f"{entry.entry_id}_skip_reload"] = True
        hass.config_entries.async_update_entry(live_entry, options=new_options)
        _LOGGER.info(
            "Hydronic sensors set: supply=%s, return=%s, flow=%s",
            supply_sensor, return_sensor, flow_sensor,
        )

    hass.services.async_register(
        DOMAIN, "set_supply_entity", handle_set_supply_entity,
    )
    hass.services.async_register(
        DOMAIN, "set_forecast_entity", handle_set_forecast_entity,
    )
    hass.services.async_register(
        DOMAIN, "set_hydronic_sensors", handle_set_hydronic_sensors,
    )

    async def handle_apply_night_setback(_call):
        await controller._async_apply_night_setback("service call")

    async def handle_restore_day_setback(_call):
        await controller._async_restore_day_setback("service call")

    hass.services.async_register(DOMAIN, "apply_night_setback", handle_apply_night_setback)
    hass.services.async_register(DOMAIN, "restore_day_setback", handle_restore_day_setback)

    async def handle_run_hvac_orchestrator(_call):
        await controller._async_orchestrate_hvac_mode(force=True, trigger="service")

    async def handle_clear_cooling_pause(_call):
        await controller._clear_cooling_pause()
        await controller._async_orchestrate_hvac_mode(
            force=True, trigger="clear_cooling_pause"
        )

    hass.services.async_register(
        DOMAIN, "run_hvac_orchestrator", handle_run_hvac_orchestrator
    )
    hass.services.async_register(
        DOMAIN, "clear_cooling_pause", handle_clear_cooling_pause
    )

    return controller


def get_number_entities(
    coordinator: SensorlinxCoordinator,
    controller: OutdoorResetController,
    entry_id: str | None = None,
) -> list[NumberEntity]:
    """Return number entities for outdoor reset parameters."""
    entities: list[NumberEntity] = [
        OutdoorResetNumberEntity(
            coordinator, controller, "heating_curve_base",
            "Heating Curve: Base Temp", DEFAULT_BASE, 65, 75, 0.5,
            "mdi:thermometer-low",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "heating_curve_overshoot",
            "Heating Curve: Overshoot", DEFAULT_OVERSHOOT, 0, 12, 0.5,
            "mdi:thermometer-chevron-up",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "heating_curve_shutdown",
            "Heating Curve: Shutdown Temp", DEFAULT_SHUTDOWN, 55, 75, 1,
            "mdi:weather-sunny",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "heating_curve_design_outdoor",
            "Heating Curve: Design Outdoor", DEFAULT_DESIGN_OUTDOOR, 0, 40, 1,
            "mdi:snowflake",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "floor_temp_max",
            "Max Floor Temp (Wood Default)", DEFAULT_FLOOR_MAX, 75, 85, 1,
            "mdi:alert-octagon",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "floor_boost",
            "Floor Boost (Cold Weather, max)", DEFAULT_FLOOR_BOOST, 0, MAX_FLOOR_BOOST, 0.5,
            "mdi:thermometer-chevron-up",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "floor_control_gain",
            "Floor Control: Drive Gain (unused)", DEFAULT_FLOOR_CONTROL_GAIN, 0, 6, 0.5,
            "mdi:thermometer-chevron-up",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "supply_temp_min",
            "Supply Water: Min Temp (Mild)", DEFAULT_SUPPLY_TEMP_MIN, TANKLESS_MIN_TEMP, 130, 5,
            "mdi:water-thermometer-outline",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "supply_temp_max",
            "Supply Water: Max Temp (Cold)", DEFAULT_SUPPLY_TEMP_MAX, 110, 140, 5,
            "mdi:water-thermometer",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "thermal_lag",
            "Preheat: Thermal Lag (min/°F)", DEFAULT_THERMAL_LAG, 5, 60, 5,
            "mdi:clock-fast",
        ),
        OutdoorResetNumberEntity(
            coordinator, controller, "flow_rate_per_valve",
            "Hydronic: Flow Rate per Valve (GPM)", DEFAULT_FLOW_RATE_PER_VALVE, 0.25, 2.0, 0.25,
            "mdi:pipe-valve",
        ),
        ElectricityCostNumberEntity(coordinator, controller),
    ]
    entities.extend(get_night_setback_number_entities(coordinator, controller))
    entities.extend(get_cooling_control_number_entities(coordinator, controller))
    entities.extend(get_orchestrator_number_entities(coordinator, controller))

    for thm in coordinator.get_thm_devices():
        zone_name = thm.name.lower().replace(" ", "_")
        entities.append(
            OutdoorResetZoneOffsetEntity(
                coordinator, controller, zone_name,
                f"Zone Offset: {thm.name}", 0, -5, 5, 0.5,
            )
        )
        entities.append(
            ZoneValveCountEntity(
                coordinator, controller, zone_name,
                f"Valve Count: {thm.name}", thm, entry_id,
            )
        )
        zone_cap = default_zone_floor_max(zone_name, controller.params.floor_max)
        cap_slider_max = 95 if zone_name in TILE_FLOOR_ZONES else 85
        entities.append(
            OutdoorResetZoneFloorMaxEntity(
                coordinator, controller, zone_name,
                f"Floor Max (Safety): {thm.name}", zone_cap, 70, cap_slider_max, 1,
                thm, entry_id,
            )
        )
        bias_default = DEFAULT_ZONE_FLOOR_SENSOR_BIAS.get(zone_name, 0.0)
        entities.append(
            OutdoorResetZoneFloorBiasEntity(
                coordinator, controller, zone_name,
                f"Floor Sensor Bias: {thm.name}", bias_default, -15, 5, 0.5,
                thm, entry_id,
            )
        )
        entities.append(
            OutdoorResetFloorTargetEntity(
                coordinator, controller, zone_name,
                f"Floor Target: {thm.name}", default_floor_target(zone_name), 65, zone_cap, 0.5,
                thm, entry_id,
            )
        )
        entities.append(
            ZoneShutdownTempEntity(
                coordinator, controller, zone_name,
                f"WWSD Shutdown: {thm.name}", thm, entry_id,
            )
        )

    for zone in controller.get_heating_zones():
        if not zone.direct_floor_thermostat:
            continue
        zone_name = zone.zone_key
        zone_cap = default_zone_floor_max(zone_name, controller.params.floor_max)
        cap_slider_max = 95 if zone_name in TILE_FLOOR_ZONES else 85
        common = [
            OutdoorResetZoneFloorMaxEntity(
                coordinator, controller, zone_name,
                f"Floor Max (Safety): {zone.label}", zone_cap, 70, cap_slider_max, 1,
                None, entry_id,
            ),
            OutdoorResetZoneFloorBiasEntity(
                coordinator, controller, zone_name,
                f"Floor Sensor Bias: {zone.label}", 0.0, -15, 5, 0.5,
                None, entry_id,
            ),
        ]
        if zone.schedule_managed:
            entities.extend(
                common
                + [
                    ZoneShutdownTempEntity(
                        coordinator,
                        controller,
                        zone_name,
                        f"WWSD Shutdown: {zone.label}",
                        None,
                        entry_id,
                    ),
                ]
            )
            continue
        entities.extend(common + [
            OutdoorResetFloorTargetEntity(
                coordinator, controller, zone_name,
                f"Floor Target: {zone.label}", default_floor_target(zone_name), 65, zone_cap, 0.5,
                None, entry_id,
            ),
            ZoneShutdownTempEntity(
                coordinator, controller, zone_name,
                f"WWSD Shutdown: {zone.label}", None, entry_id,
            ),
        ])

    return entities


def get_sensor_entities(
    coordinator: SensorlinxCoordinator,
    controller: OutdoorResetController,
) -> list[SensorEntity]:
    """Return sensor entities that report the calculated targets."""
    entities: list[SensorEntity] = [
        OutdoorResetTargetSensor(coordinator, controller, "target_setpoint", "Heating Curve Target"),
        SupplyWaterTargetSensor(coordinator, controller),
        PreheatStatusSensor(coordinator, controller),
        HydronicDeltaTSensor(coordinator, controller),
        HydronicBtuSensor(coordinator, controller),
    ]
    entities.extend(get_cooling_control_sensor_entities(coordinator, controller))
    entities.extend(get_orchestrator_sensor_entities(coordinator, controller))
    for thm in coordinator.get_thm_devices():
        zone_name = thm.name.lower().replace(" ", "_")
        entities.append(
            OutdoorResetZoneTargetSensor(
                coordinator, controller, zone_name, f"Target: {thm.name}",
            )
        )
    for zone in controller.get_heating_zones():
        if zone.direct_floor_thermostat:
            entities.append(
                OutdoorResetZoneTargetSensor(
                    coordinator, controller, zone.zone_key, f"Target: {zone.label}",
                )
            )
    # WWSD sensor reads raw device data from ZON and THM devices
    for zon in coordinator.get_zon_devices():
        entities.append(WwsdDeviceSensor(coordinator, controller, zon))
    for thm in coordinator.get_thm_devices():
        entities.append(WwsdDeviceSensor(coordinator, controller, thm))
    return entities


def get_switch_entities(
    coordinator: SensorlinxCoordinator,
    controller: OutdoorResetController,
    entry_id: str | None = None,
) -> list[SwitchEntity]:
    """Return the enable/disable switch and per-zone floor mode switches."""
    entities: list[SwitchEntity] = [
        OutdoorResetEnableSwitch(coordinator, controller),
        SupplyWaterControlSwitch(coordinator, controller),
        SupplyWaterBoostSwitch(coordinator, controller),
        PreheatEnableSwitch(coordinator, controller),
    ]
    entities.extend(get_night_setback_switch_entities(coordinator, controller))
    entities.extend(get_cooling_control_switch_entities(coordinator, controller))
    entities.extend(get_orchestrator_switch_entities(coordinator, controller))
    entities.append(NightAirMixEnableSwitch(coordinator, controller))
    for thm in coordinator.get_thm_devices():
        zone_name = thm.name.lower().replace(" ", "_")
        entities.append(
            OutdoorResetFloorModeSwitch(
                coordinator, controller, zone_name, thm.name, thm, entry_id,
            )
        )
        entities.append(
            ZoneSetpointHoldSwitch(
                coordinator, controller, zone_name, thm.name, thm, entry_id,
            )
        )
    return entities


# ---------------------------------------------------------------------------
# Number entities for configurable parameters
# ---------------------------------------------------------------------------

class OutdoorResetNumberEntity(RestoreNumber):
    """Configurable number for outdoor reset parameters."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        key: str,
        name: str,
        default: float,
        min_val: float,
        max_val: float,
        step: float,
        icon: str = "mdi:tune-vertical",
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._key = key
        self._default = default
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step
        self._attr_icon = icon
        self._attr_unique_id = f"sensorlinx_outdoor_reset_{key}"
        self._attr_native_value = default

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        """Restore last known value."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self._attr_native_value = last.native_value
        self._sync_to_params()

    async def async_set_native_value(self, value: float) -> None:
        """Update the value."""
        self._attr_native_value = value
        self._sync_to_params()
        self.async_write_ha_state()

    def _sync_to_params(self) -> None:
        """Push current value to the controller params."""
        params = self._controller.params
        if self._key == "heating_curve_base":
            params.base = self._attr_native_value
        elif self._key == "heating_curve_overshoot":
            params.overshoot = self._attr_native_value
        elif self._key == "heating_curve_shutdown":
            params.shutdown = self._attr_native_value
        elif self._key == "heating_curve_design_outdoor":
            params.design_outdoor = self._attr_native_value
        elif self._key == "floor_temp_max":
            params.floor_max = self._attr_native_value
        elif self._key == "floor_boost":
            params.floor_boost = min(float(self._attr_native_value), MAX_FLOOR_BOOST)
        elif self._key == "floor_control_gain":
            params.floor_control_gain = self._attr_native_value
        elif self._key == "supply_temp_min":
            params.supply_temp_min = max(
                TANKLESS_MIN_TEMP, min(float(self._attr_native_value), TANKLESS_MAX_TEMP)
            )
        elif self._key == "supply_temp_max":
            params.supply_temp_max = self._attr_native_value
        elif self._key == "thermal_lag":
            params.thermal_lag = self._attr_native_value
        elif self._key == "flow_rate_per_valve":
            params.flow_rate_per_valve = self._attr_native_value


class ElectricityCostNumberEntity(RestoreNumber):
    """Configurable electricity rate for tankless energy cost reporting."""

    _attr_has_entity_name = True
    _attr_name = "Electricity Cost per kWh"
    _attr_native_unit_of_measurement = "$/kWh"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:currency-usd"
    _attr_native_min_value = 0.01
    _attr_native_max_value = 2.0
    _attr_native_step = 0.001

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_outdoor_reset_electricity_cost_per_kwh"
        self._attr_native_value = controller.params.electricity_cost_per_kwh

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        """Restore last known value."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self._attr_native_value = last.native_value
        self._controller.params.electricity_cost_per_kwh = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        """Update the electricity rate."""
        self._attr_native_value = value
        self._controller.params.electricity_cost_per_kwh = value
        self.async_write_ha_state()


class OutdoorResetZoneOffsetEntity(RestoreNumber):
    """Per-zone offset number entity."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        default: float,
        min_val: float,
        max_val: float,
        step: float,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._default = default
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step
        self._attr_icon = "mdi:tune-vertical"
        self._attr_unique_id = f"sensorlinx_outdoor_reset_offset_{zone_key}"
        self._attr_native_value = default

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self._attr_native_value = last.native_value
        self._controller.params.zone_offsets[self._zone_key] = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.zone_offsets[self._zone_key] = value
        self.async_write_ha_state()


class OutdoorResetZoneFloorMaxEntity(RestoreNumber):
    """Per-zone floor temperature safety cap (wood vs tile)."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:alert-octagon"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        default: float,
        min_val: float,
        max_val: float,
        step: float,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._default = default
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step
        self._attr_unique_id = f"sensorlinx_outdoor_reset_floor_max_{zone_key}"
        self._attr_native_value = default

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"floor_max_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    self._attr_native_value = float(saved)
        if self._attr_native_value == self._default:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = last.native_value
        self._controller.params.zone_floor_max[self._zone_key] = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.zone_floor_max[self._zone_key] = value
        self.async_write_ha_state()
        self._persist_to_options(value)

    @callback
    def _persist_to_options(self, value: float) -> None:
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"floor_max_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = value
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


class OutdoorResetZoneFloorBiasEntity(RestoreNumber):
    """Per-zone floor sensor correction (negative if probe is near loop supply)."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:thermometer-minus"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        default: float,
        min_val: float,
        max_val: float,
        step: float,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._default = default
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step
        self._attr_unique_id = f"sensorlinx_outdoor_reset_floor_bias_{zone_key}"
        self._attr_native_value = default

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"floor_bias_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    self._attr_native_value = float(saved)
        if self._attr_native_value == self._default:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = last.native_value
        self._controller.params.zone_floor_sensor_bias[self._zone_key] = (
            self._attr_native_value
        )

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.zone_floor_sensor_bias[self._zone_key] = value
        self.async_write_ha_state()
        self._persist_to_options(value)

    @callback
    def _persist_to_options(self, value: float) -> None:
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"floor_bias_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = value
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


# ---------------------------------------------------------------------------
# Sensor entities for computed targets
# ---------------------------------------------------------------------------

class OutdoorResetTargetSensor(SensorEntity):
    """Displays the calculated heating curve target setpoint."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = "measurement"
    _attr_icon = "mdi:thermostat"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        key: str,
        name: str,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_name = name
        self._attr_unique_id = f"sensorlinx_outdoor_reset_{key}"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> float:
        return self._controller.calculated_target

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "outdoor_temp": self._controller.outdoor_temp,
            "base": self._controller.params.base,
            "overshoot": self._controller.params.overshoot,
            "shutdown": self._controller.params.shutdown,
            "design_outdoor": self._controller.params.design_outdoor,
        }


class OutdoorResetZoneTargetSensor(SensorEntity):
    """Displays the per-zone target setpoint (base + offset)."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = "measurement"
    _attr_icon = "mdi:thermostat"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._attr_name = name
        self._attr_unique_id = f"sensorlinx_outdoor_reset_target_{zone_key}"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> float:
        if self._controller._is_floor_mode_zone(self._zone_key):
            base = self._controller.params.floor_targets.get(
                self._zone_key, default_floor_target(self._zone_key)
            )
            outdoor = self._controller.outdoor_temp
            if outdoor is None:
                return base
            # Show commanded target: base + lag-gated cold boost (≤ +2F)
            return round(
                base + self._controller._cold_weather_floor_boost(self._zone_key, outdoor),
                1,
            )
        offset = self._controller.params.zone_offsets.get(self._zone_key, 0.0)
        return self._controller.zone_target(offset)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._controller.is_schedule_managed_zone(self._zone_key):
            attrs["schedule_managed"] = True
            attrs["setpoint_owner"] = "watts_home"
            attrs["planned_reference"] = self.native_value
            zone = zone_for_key(
                self._zone_key,
                self._controller.coordinator,
                self._controller.params.external_zones,
            )
            if zone is not None:
                state = self.hass.states.get(zone.climate_entity_id)
                if state is not None:
                    attrs["device_mode"] = state.state
                    attrs["device_setpoint"] = state.attributes.get("temperature")
                    attrs["device_action"] = state.attributes.get("hvac_action")
                    attrs["device_temperature"] = state.attributes.get("current_temperature")
        return attrs

class OutdoorResetEnableSwitch(SwitchEntity):
    """Enable or disable the outdoor reset system."""

    _attr_has_entity_name = True
    _attr_name = "Outdoor Reset Enabled"
    _attr_icon = "mdi:thermostat-auto"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_outdoor_reset_enabled"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.enabled = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.enabled = False
        self.async_write_ha_state()


class OutdoorResetFloorModeSwitch(SwitchEntity, RestoreEntity):
    """Per-zone switch: when ON, targets floor temperature instead of room temperature."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:heat-wave"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        zone_name: str,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._attr_name = f"Floor Control Mode: {zone_name}"
        self._attr_unique_id = f"sensorlinx_outdoor_reset_floor_mode_{zone_key}"

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.floor_control_enabled.get(self._zone_key, False)

    async def async_added_to_hass(self) -> None:
        """Restore floor mode state from config entry options."""
        await super().async_added_to_hass()
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"floor_mode_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    self._controller.params.floor_control_enabled[self._zone_key] = bool(saved)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.floor_control_enabled[self._zone_key] = True
        self.async_write_ha_state()
        async_dispatcher_send(self.hass, SIGNAL_FLOOR_MODE_CHANGED, self._zone_key)
        self._persist_to_options(True)
        await self._controller._apply_setpoints()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.floor_control_enabled[self._zone_key] = False
        self.async_write_ha_state()
        async_dispatcher_send(self.hass, SIGNAL_FLOOR_MODE_CHANGED, self._zone_key)
        self._persist_to_options(False)
        await self._controller._apply_setpoints()

    @callback
    def _persist_to_options(self, enabled: bool) -> None:
        """Save floor mode state to config entry options."""
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"floor_mode_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = enabled
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


class ZoneSetpointHoldSwitch(SwitchEntity, RestoreEntity):
    """Per-zone switch: when ON, the outdoor reset stops commanding this zone's
    setpoint, so a manually chosen temperature (via HA or the thermostat) sticks.
    Safety logic (WWSD shutdown, floor-max cap) still applies while held.
    The hold auto-releases at the next 3:00 AM local time."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:hand-back-right"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        zone_name: str,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._attr_name = f"Setpoint Hold: {zone_name}"
        self._attr_unique_id = f"sensorlinx_outdoor_reset_setpoint_hold_{zone_key}"
        self._release_unsub = None

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.setpoint_hold.get(self._zone_key, False)

    async def async_added_to_hass(self) -> None:
        """Restore hold state from config entry options."""
        await super().async_added_to_hass()
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"setpoint_hold_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    self._controller.params.setpoint_hold[self._zone_key] = bool(saved)
        if self.is_on:
            self._schedule_release()

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.setpoint_hold[self._zone_key] = True
        self.async_write_ha_state()
        self._persist_to_options(True)
        self._schedule_release()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._cancel_release()
        self._controller.params.setpoint_hold[self._zone_key] = False
        self.async_write_ha_state()
        self._persist_to_options(False)
        await self._controller._apply_setpoints()

    def _schedule_release(self) -> None:
        """Schedule the hold to auto-release at the next 3:00 AM local time."""
        self._cancel_release()
        now = dt_util.now()
        release_at = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if release_at <= now:
            release_at += timedelta(days=1)
        self._release_unsub = async_track_point_in_time(
            self.hass, self._auto_release, release_at
        )
        _LOGGER.debug(
            "Setpoint hold for %s will auto-release at %s",
            self._zone_key, release_at,
        )

    def _cancel_release(self) -> None:
        """Cancel a pending auto-release, if any."""
        if self._release_unsub is not None:
            self._release_unsub()
            self._release_unsub = None

    async def _auto_release(self, _now: datetime) -> None:
        """Release the hold at 3 AM and hand control back to the reset curve."""
        self._release_unsub = None
        _LOGGER.info(
            "Auto-releasing setpoint hold for %s at 3 AM", self._zone_key
        )
        await self.async_turn_off()

    @callback
    def _persist_to_options(self, enabled: bool) -> None:
        """Save hold state to config entry options."""
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"setpoint_hold_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = enabled
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


class OutdoorResetFloorTargetEntity(RestoreNumber):
    """Per-zone floor temperature target (used when floor control mode is ON)."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:heat-wave"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        default: float,
        min_val: float,
        max_val: float,
        step: float,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._default = default
        self._attr_name = name
        self._attr_native_min_value = min_val
        self._attr_native_max_value = max_val
        self._attr_native_step = step
        self._attr_unique_id = f"sensorlinx_outdoor_reset_floor_target_{zone_key}"
        self._attr_native_value = default

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def available(self) -> bool:
        """Only available when floor control mode is enabled for this zone."""
        return self._controller.params.floor_control_enabled.get(self._zone_key, False)

    @callback
    def _handle_floor_mode_changed(self, zone_key: str) -> None:
        """Refresh state when floor mode toggles for this zone."""
        if zone_key == self._zone_key:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Prioritize config entry options (survives unavailable state)
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"floor_target_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    self._attr_native_value = float(saved)
        if self._attr_native_value == self._default:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = last.native_value
        self._controller.params.floor_targets[self._zone_key] = self._attr_native_value
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_FLOOR_MODE_CHANGED, self._handle_floor_mode_changed
            )
        )

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.floor_targets[self._zone_key] = value
        self.async_write_ha_state()
        self._persist_to_options(value)
        await self._controller._apply_setpoints()

    @callback
    def _persist_to_options(self, value: float) -> None:
        """Save floor target to config entry options."""
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"floor_target_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = value
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


# ---------------------------------------------------------------------------
# Supply water temperature reset entities
# ---------------------------------------------------------------------------

class SupplyWaterControlSwitch(SwitchEntity, RestoreEntity):
    """Enable/disable automatic supply water temperature adjustment.

    State is restored from config-entry options (preferred) then last HA state,
    so reloads/restarts cannot silently leave tankless stuck off the curve.
    """

    _attr_has_entity_name = True
    _attr_name = "Supply Water Reset Enabled"
    _attr_icon = "mdi:water-boiler"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_supply_water_control_enabled"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.supply_control_enabled

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "supply_entity_id": self._controller.params.supply_entity_id or "not configured",
            "off_curve_cycles": self._controller._supply_off_curve_cycles,
            "track_tolerance_f": SUPPLY_TRACK_TOLERANCE,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Options win over entity restore (written on every toggle / auto-enable).
        entry = None
        if self._controller._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._controller._entry_id)
        if entry is not None and "supply_control_enabled" in entry.options:
            self._controller.params.supply_control_enabled = bool(
                entry.options["supply_control_enabled"]
            )
        else:
            last = await self.async_get_last_state()
            if last is not None and last.state in ("on", "off"):
                self._controller.params.supply_control_enabled = last.state == "on"
        self._controller._ensure_supply_entity()
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.supply_control_enabled = True
        self._controller._ensure_supply_entity()
        self._controller._persist_supply_control_enabled(True)
        self._controller._supply_off_curve_cycles = 0
        self.async_write_ha_state()
        outdoor = self._controller.outdoor_temp
        if outdoor is not None:
            # Force immediate curve command when manually enabling.
            target = self._controller._compute_supply_water_temp(outdoor)
            await self._controller._async_set_supply_temperature(target, force=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.supply_control_enabled = False
        self._controller._persist_supply_control_enabled(False)
        self._controller._supply_off_curve_cycles = 0
        self.async_write_ha_state()


class SupplyWaterBoostSwitch(SwitchEntity):
    """Enable fast heat-up boost when a zone first calls for heat."""

    _attr_has_entity_name = True
    _attr_name = "Supply Water Boost Enabled"
    _attr_icon = "mdi:rocket-launch"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_supply_water_boost_enabled"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.supply_boost_enabled

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ctrl = self._controller
        return {
            "boost_active": ctrl.supply_boost_active,
            "boost_optimal_target": ctrl._supply_boost_optimal,
            "boost_setpoint": ctrl._supply_boost_target,
            "delta_t": ctrl.delta_t,
            "target_delta_t": BOOST_TARGET_DELTA_T,
            "fast_scan_seconds": TANKLESS_FAST_SCAN_INTERVAL,
            "normal_scan_seconds": TANKLESS_NORMAL_SCAN_INTERVAL,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.supply_boost_enabled = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.supply_boost_enabled = False
        if self._controller.supply_boost_active:
            await self._controller._async_end_supply_boost(cancelled=True)
        self.async_write_ha_state()


class SupplyWaterTargetSensor(SensorEntity):
    """Displays the calculated supply water temperature target."""

    _attr_has_entity_name = True
    _attr_name = "Supply Water Target"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = "measurement"
    _attr_icon = "mdi:water-thermometer"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_supply_water_target"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> float | None:
        outdoor = self._controller.outdoor_temp
        if outdoor is None:
            return None
        return self._controller._compute_supply_water_temp(outdoor)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "supply_min": self._controller.params.supply_temp_min,
            "tankless_min": TANKLESS_MIN_TEMP,
            "supply_max": self._controller._effective_supply_max(),
            "tankless_max": TANKLESS_MAX_TEMP,
            "supply_entity_id": self._controller.params.supply_entity_id or "not configured",
            "supply_control_enabled": self._controller.params.supply_control_enabled,
            "supply_boost_enabled": self._controller.params.supply_boost_enabled,
            "supply_boost_active": self._controller.supply_boost_active,
            "boost_optimal_target": self._controller._supply_boost_optimal,
            "boost_setpoint": self._controller._supply_boost_target,
            "inlet_temp": self._controller.return_water_actual,
            "delta_t": self._controller.delta_t,
            "target_delta_t": BOOST_TARGET_DELTA_T,
        }


# ---------------------------------------------------------------------------
# Preheat entities
# ---------------------------------------------------------------------------

class PreheatEnableSwitch(SwitchEntity):
    """Enable/disable predictive preheat."""

    _attr_has_entity_name = True
    _attr_name = "Preheat Enabled"
    _attr_icon = "mdi:clock-start"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_preheat_enabled"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.preheat_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.preheat_enabled = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.preheat_enabled = False
        self.async_write_ha_state()


class PreheatStatusSensor(SensorEntity):
    """Shows preheat status and estimated time to shutdown."""

    _attr_has_entity_name = True
    _attr_name = "Preheat Status"
    _attr_icon = "mdi:clock-fast"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_preheat_status"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> str:
        if not self._controller.params.preheat_enabled:
            return "disabled"
        if self._controller.preheat_active:
            return "active"
        outdoor = self._controller.outdoor_temp
        if outdoor is None:
            return "unknown"
        if outdoor < self._controller.params.shutdown:
            return "heating"
        return "standby"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        outdoor = self._controller.outdoor_temp
        attrs: dict[str, Any] = {
            "preheat_active": self._controller.preheat_active,
            "thermal_lag_min_per_deg": self._controller.params.thermal_lag,
            "temp_history_points": len(self._controller._temp_history),
        }
        if outdoor is not None and outdoor >= self._controller.params.shutdown:
            eta = self._controller._estimate_minutes_to_shutdown(outdoor)
            lead = self._controller._compute_preheat_lead_time()
            attrs["eta_to_shutdown_min"] = round(eta, 0) if eta is not None else None
            attrs["preheat_lead_time_min"] = round(lead, 0)
        return attrs


# ---------------------------------------------------------------------------
# Hydronic loop monitoring entities
# ---------------------------------------------------------------------------

class ZoneValveCountEntity(RestoreNumber):
    """Per-zone valve count for flow rate estimation (visible when floor mode is ON)."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:pipe-valve"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_native_min_value = 1
        self._attr_native_max_value = 6
        self._attr_native_step = 1
        self._attr_unique_id = f"sensorlinx_zone_valve_count_{zone_key}"
        self._attr_native_value = DEFAULT_VALVE_COUNT

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def available(self) -> bool:
        """Only available when floor control mode is enabled for this zone."""
        return self._controller.params.floor_control_enabled.get(self._zone_key, False)

    @callback
    def _handle_floor_mode_changed(self, zone_key: str) -> None:
        """Refresh state when floor mode toggles for this zone."""
        if zone_key == self._zone_key:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Prioritize config entry options (survives unavailable state)
        options_value = self._controller.params.zone_valve_counts.get(self._zone_key)
        if options_value is not None and options_value != DEFAULT_VALVE_COUNT:
            self._attr_native_value = float(options_value)
        else:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = last.native_value
        self._controller.params.zone_valve_counts[self._zone_key] = int(self._attr_native_value)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_FLOOR_MODE_CHANGED, self._handle_floor_mode_changed
            )
        )

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.zone_valve_counts[self._zone_key] = int(value)
        self.async_write_ha_state()
        self._persist_to_options(int(value))

    @callback
    def _persist_to_options(self, value: int) -> None:
        """Save valve count to config entry options for reliable persistence."""
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"zone_valves_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = value
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)


class HydronicDeltaTSensor(SensorEntity):
    """Shows the supply-return temperature differential (delta-T)."""

    _attr_has_entity_name = True
    _attr_name = "Hydronic Delta-T"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = "measurement"
    _attr_icon = "mdi:thermometer-water"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_hydronic_delta_t"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> float | None:
        return self._controller.delta_t

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "supply_temp": self._controller.supply_water_actual,
            "return_temp": self._controller.return_water_actual,
            "supply_sensor": self._controller.params.supply_temp_sensor or "not configured",
            "return_sensor": self._controller.params.return_temp_sensor or "not configured",
            "flow_rate_sensor": self._controller.params.flow_rate_sensor or "not configured",
            "actual_flow_gpm": self._controller.actual_flow_rate,
        }


class HydronicBtuSensor(SensorEntity):
    """Shows estimated total BTU/hr heat delivery across active zones."""

    _attr_has_entity_name = True
    _attr_name = "Hydronic Heat Output"
    _attr_native_unit_of_measurement = "BTU/hr"
    _attr_state_class = "measurement"
    _attr_icon = "mdi:fire"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_hydronic_btu_output"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    @property
    def native_value(self) -> float | None:
        return self._controller.total_system_btu()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        actual_flow = self._controller.actual_flow_rate
        using_actual = actual_flow is not None
        attrs: dict[str, Any] = {
            "delta_t": self._controller.delta_t,
            "flow_source": "actual (tankless sensor)" if using_actual else "estimated (valve count)",
            "actual_flow_gpm": actual_flow,
            "flow_rate_per_valve_gpm": self._controller.params.flow_rate_per_valve,
        }
        for zone in self._controller.get_heating_zones():
            zone_name = zone.zone_key
            valves = self._controller.params.zone_valve_counts.get(zone_name, DEFAULT_VALVE_COUNT)
            flow = self._controller.zone_flow_rate(zone_name)
            btu = self._controller.zone_btu_output(zone_name)
            attrs[f"{zone_name}_valves"] = valves
            attrs[f"{zone_name}_flow_gpm"] = flow
            attrs[f"{zone_name}_btu_hr"] = btu
        return attrs


# ---------------------------------------------------------------------------
# WWSD (Warm Weather Shutdown) entities
# ---------------------------------------------------------------------------

class WwsdDeviceSensor(CoordinatorEntity[SensorlinxCoordinator], SensorEntity):
    """Reads the raw 'wwsd' field from a ZON or THM device's API response."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = "measurement"
    _attr_icon = "mdi:weather-sunny-alert"

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        device_data: SensorlinxDeviceData,
    ) -> None:
        super().__init__(coordinator)
        self._device_data = device_data
        self._controller = controller
        dtype = device_data.device_type
        self._attr_name = f"WWSD Setting ({device_data.name})"
        self._attr_unique_id = f"sensorlinx_wwsd_{device_data.device_id}"

    @property
    def device_info(self) -> dict[str, Any]:
        if self._device_data.device_type == "ZON":
            return zon_device_info(self._device_data)
        return thm_device_info(self.coordinator, self._device_data)

    @property
    def native_value(self) -> float | None:
        raw = self.coordinator.data.get(self._device_data.device_id)
        if raw is None:
            return None
        wwsd = raw.raw.get("wwsd")
        if wwsd is None:
            return None
        if wwsd == 32:
            return None  # 32 = disabled
        try:
            return float(wwsd)
        except (ValueError, TypeError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        raw = self.coordinator.data.get(self._device_data.device_id)
        if raw is None:
            return {}
        wwsd = raw.raw.get("wwsd")
        cwsd = raw.raw.get("cwsd")
        ws_lag = raw.raw.get("wsLag")
        return {
            "wwsd_raw": wwsd,
            "cwsd_raw": cwsd,
            "shutdown_lag_hours": ws_lag,
            "wwsd_disabled": wwsd == 32 if wwsd is not None else None,
            "device_type": self._device_data.device_type,
        }


class ZoneShutdownTempEntity(RestoreNumber):
    """Per-zone WWSD shutdown temperature override.

    Defaults to the system-wide shutdown temp. Setting a different value
    allows individual zones to shut down at different outdoor temperatures.
    """

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:weather-sunny-alert"
    _attr_native_min_value = 50.0
    _attr_native_max_value = 80.0
    _attr_native_step = 1.0

    def __init__(
        self,
        coordinator: SensorlinxCoordinator,
        controller: OutdoorResetController,
        zone_key: str,
        name: str,
        thm_device: SensorlinxDeviceData | None = None,
        entry_id: str | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_key = zone_key
        self._thm_device = thm_device
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_unique_id = f"sensorlinx_zone_shutdown_{zone_key}"
        self._attr_native_value = controller.params.shutdown

    @property
    def device_info(self) -> dict[str, Any]:
        if self._thm_device:
            return thm_device_info(self._coordinator, self._thm_device)
        return {
            "identifiers": {(DOMAIN, "outdoor_reset")},
            "name": "SensorLinx Outdoor Reset",
            "manufacturer": "HBX Controls",
            "model": "Heating Curve Controller",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry:
                key = f"zone_shutdown_{self._zone_key}"
                saved = entry.options.get(key)
                if saved is not None:
                    try:
                        self._attr_native_value = float(saved)
                    except (ValueError, TypeError):
                        pass
        if self._attr_native_value == self._controller.params.shutdown:
            last = await self.async_get_last_number_data()
            if last and last.native_value is not None:
                self._attr_native_value = last.native_value
        self._controller.params.zone_shutdown_temps[self._zone_key] = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.zone_shutdown_temps[self._zone_key] = value
        self.async_write_ha_state()
        self._persist_to_options(value)
        if self._controller.enabled:
            await self._controller._apply_setpoints()

    @callback
    def _persist_to_options(self, value: float) -> None:
        """Save zone shutdown temp to config entry options."""
        if not self._entry_id:
            return
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return
        key = f"zone_shutdown_{self._zone_key}"
        new_options = dict(entry.options)
        new_options[key] = value
        self.hass.data.setdefault(DOMAIN, {})[f"{self._entry_id}_skip_reload"] = True
        self.hass.config_entries.async_update_entry(entry, options=new_options)
