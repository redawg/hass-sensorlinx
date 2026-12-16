"""Forecast daily plan with actual-temp execution and hourly adjustments."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)

from .const import DOMAIN

OUTDOOR_TEMP_ENTITY = "sensor.quail_creek_ames_lake_279th_ct_ne_temperature"

if TYPE_CHECKING:
    from .outdoor_reset import OutdoorResetController

_LOGGER = logging.getLogger(__name__)

ORCHESTRATOR_INTERVAL = timedelta(hours=1)
# Once heat / cool starts, do not stop or switch for this long.
# 20 min (was 5): 2026-12-16 the furnace short-cycled heat 8-12 min /
# circulate ~30 min all afternoon as main hovered at the supplement line.
ORCHESTRATOR_MIN_RUN = timedelta(minutes=20)
# After heat supplement stops, do not restart it for this long unless the
# house is truly cold (1°F below the supplement threshold).
ORCHESTRATOR_HEAT_MIN_OFF = timedelta(minutes=45)
# Fan circulate must run much longer — Ecobee drops fan→auto; rapid re-assert
# is what short-cycles the Bryant blower.
ORCHESTRATOR_CIRCULATE_MIN_RUN = timedelta(minutes=30)
ORCHESTRATOR_CIRCULATE_MIN_OFF = timedelta(minutes=20)
ORCHESTRATOR_FAN_REASSERT_COOLDOWN = timedelta(minutes=2)
ORCHESTRATOR_WATCHDOG_INTERVAL = timedelta(minutes=15)
ORCHESTRATOR_STALE_AFTER = timedelta(minutes=75)
ORCHESTRATOR_STARTUP_RETRY = timedelta(seconds=60)
OUTDOOR_REALTIME_DEBOUNCE = timedelta(minutes=5)
PLAN_ACTUAL_DIVERGENCE = 6.0  # °F — cancel hot-day plan if actual peak lags forecast

DEFAULT_ORCHESTRATOR_ENABLED = True
DEFAULT_ORCHESTRATOR_HEAT_SETPOINT = 72.0
DEFAULT_ORCHESTRATOR_COOL_SETPOINT = 74.0  # hot-day whole-house average target (°F)
DEFAULT_RADIANT_FIRST_ENABLED = True
DEFAULT_HEAT_SUPPLEMENT_INDOOR_MARGIN = 2.0  # supplement forced air when main is this far below target
# Forced-air supplement RESTORED per user request 2026-11-18: with the
# supplement killed (2026-10-28, v0.1.80) the radiant floors alone could
# not hold the house in cold weather — main floor fell to 62-63F with
# outdoor lows near 32F. The furnace may again supplement the floors
# when the main floor falls below the supplement threshold.
HEAT_SUPPLEMENT_ENABLED = True
# Weekend mornings — no furnace heat before 9:00 AM Sat/Sun (user 2026-11-21:
# the 9 AM weekend wake is about the furnace heat, not just the floors).
# The radiant floors keep working; only the forced-air supplement is gated.
WEEKEND_HEAT_BLOCK_HOUR = 9
WEEKEND_HEAT_BLOCK_MINUTE = 0
DEFAULT_EVENING_COOL_CUTOFF_HOUR = 19  # fallback if sun.sun unavailable
DEFAULT_EVENING_COOL_CUTOFF_OFFSET_MIN = -120  # minutes relative to sunset (neg = before)
DEFAULT_EVENING_COAST_HOT_OVERRIDE = 8.0  # keep cool after cutoff only if outdoor >= cool_limit + this
SUN_ENTITY = "sun.sun"
DEFAULT_PRECOOL_LEAD_MINUTES = 60
DEFAULT_COOL_OFF_OUTDOOR_MARGIN = 3.0
DEFAULT_HEAT_ON_OUTDOOR_MARGIN = 2.0
DEFAULT_INDOOR_COOL_MARGIN = 1.0
DEFAULT_FORECAST_HIGH_MARGIN = 2.0
DEFAULT_FORECAST_LOW_HEAT_MARGIN = 5.0
DEFAULT_ZONE_THERMAL_LAG = 20.0
MIN_VALID_HEAT_SETPOINT = 60.0


def _fmt_hour(dt: datetime) -> str:
    return dt.strftime("%I %p").lstrip("0")


def _fmt_hour_min(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _weekend_heat_blocked(now: datetime) -> bool:
    """True on Sat/Sun before 9:00 AM — furnace heat stays off."""
    return now.weekday() >= 5 and (now.hour, now.minute) < (
        WEEKEND_HEAT_BLOCK_HOUR,
        WEEKEND_HEAT_BLOCK_MINUTE,
    )


@dataclass
class DailyHvacPlan:
    """Morning outlook from forecast; execution adjusted by actual temps."""

    plan_date: date
    forecast_high: float | None = None
    forecast_low: float | None = None
    forecast_high_at: datetime | None = None
    hot_day_planned: bool = False
    cold_night_planned: bool = False
    planned_precool_at: datetime | None = None
    planned_heat_at: datetime | None = None
    summary: str = ""
    plan_adjustment: str | None = None
    built_at: datetime | None = None


class HvacOrchestratorParams:
    """Runtime configuration for forecast plan + actual-temp execution."""

    def __init__(self) -> None:
        self.enabled: bool = DEFAULT_ORCHESTRATOR_ENABLED
        self.heat_setpoint: float = DEFAULT_ORCHESTRATOR_HEAT_SETPOINT
        self.cool_setpoint: float = DEFAULT_ORCHESTRATOR_COOL_SETPOINT
        self.radiant_first_enabled: bool = DEFAULT_RADIANT_FIRST_ENABLED
        self.heat_supplement_indoor_margin: float = DEFAULT_HEAT_SUPPLEMENT_INDOOR_MARGIN
        self.evening_cool_cutoff_hour: int = DEFAULT_EVENING_COOL_CUTOFF_HOUR
        self.evening_cool_cutoff_offset_min: int = DEFAULT_EVENING_COOL_CUTOFF_OFFSET_MIN
        self.evening_coast_hot_override: float = DEFAULT_EVENING_COAST_HOT_OVERRIDE
        self.precool_lead_minutes: int = DEFAULT_PRECOOL_LEAD_MINUTES
        self.cool_off_outdoor_margin: float = DEFAULT_COOL_OFF_OUTDOOR_MARGIN
        self.heat_on_outdoor_margin: float = DEFAULT_HEAT_ON_OUTDOOR_MARGIN
        self.indoor_cool_margin: float = DEFAULT_INDOOR_COOL_MARGIN
        self.forecast_high_margin: float = DEFAULT_FORECAST_HIGH_MARGIN
        self.forecast_low_heat_margin: float = DEFAULT_FORECAST_LOW_HEAT_MARGIN
        self.zone_thermal_lag: dict[str, float] = {}


class HvacOrchestratorMixin:
    """Mixin — daily forecast plan with actual-temp overrides."""

    params: Any
    hass: Any
    coordinator: Any
    _orchestrator_active_mode: str | None
    _orchestrator_mode_started_at: datetime | None
    _orchestrator_last_fan_command_at: datetime | None
    _orchestrator_circulate_stopped_at: datetime | None
    _orchestrator_heat_stopped_at: datetime | None
    _orchestrator_last_reason: str
    _orchestrator_last_decision: str
    _orchestrator_saved_hvac: dict[str, Any] | None
    _orchestrator_day_high: float | None
    _orchestrator_day_date: date | None
    _orchestrator_last_run: datetime | None
    _orchestrator_last_outdoor_trigger: datetime | None
    _orchestrator_last_error: str | None
    _orchestrator_consecutive_failures: int
    _daily_plan: DailyHvacPlan | None
    _unsub_orch_interval: Any
    _unsub_orch_outdoor: Any
    _unsub_orch_watchdog: Any
    _unsub_orch_startup_retry: Any
    _unsub_orch_sun: Any

    def _orchestrator_params(self) -> HvacOrchestratorParams:
        return self.params.orchestrator

    def _init_orchestrator_state(self) -> None:
        self._orchestrator_active_mode = None
        self._orchestrator_mode_started_at: datetime | None = None
        self._orchestrator_last_fan_command_at: datetime | None = None
        self._orchestrator_circulate_stopped_at: datetime | None = None
        self._orchestrator_heat_stopped_at: datetime | None = None
        self._orchestrator_last_reason = "startup"
        self._orchestrator_last_decision = "none"
        self._orchestrator_saved_hvac = None
        self._orchestrator_day_high = None
        self._orchestrator_day_date = None
        self._orchestrator_last_run = None
        self._orchestrator_last_outdoor_trigger = None
        self._orchestrator_last_error = None
        self._orchestrator_consecutive_failures = 0
        self._daily_plan = None
        self._unsub_orch_interval = None
        self._unsub_orch_outdoor = None
        self._unsub_orch_watchdog = None
        self._unsub_orch_startup_retry = None
        self._unsub_orch_sun = None

    def _orchestrator_note_mode_start(self, mode: str) -> None:
        """Stamp min-run timer only when entering a new equipment mode."""
        if self._orchestrator_active_mode != mode:
            self._orchestrator_mode_started_at = datetime.now()

    def _orchestrator_min_run_for(self, mode: str | None) -> timedelta:
        if mode == "circulate":
            return ORCHESTRATOR_CIRCULATE_MIN_RUN
        return ORCHESTRATOR_MIN_RUN

    def _orchestrator_min_run_remaining(self) -> timedelta | None:
        """Time left on min-run for heat/cool/circulate, or None if free to switch."""
        active = self._orchestrator_active_mode
        if active not in ("heat", "cool", "circulate"):
            return None
        started = self._orchestrator_mode_started_at
        if started is None:
            return None
        elapsed = datetime.now() - started
        min_run = self._orchestrator_min_run_for(active)
        if elapsed >= min_run:
            return None
        return min_run - elapsed

    def _orchestrator_circulate_off_remaining(self) -> timedelta | None:
        """Block re-starting circulate until min-off has elapsed."""
        stopped = self._orchestrator_circulate_stopped_at
        if stopped is None:
            return None
        elapsed = datetime.now() - stopped
        if elapsed >= ORCHESTRATOR_CIRCULATE_MIN_OFF:
            return None
        return ORCHESTRATOR_CIRCULATE_MIN_OFF - elapsed

    def _orchestrator_heat_off_remaining(self) -> timedelta | None:
        """Block re-starting heat supplement until min-off has elapsed."""
        stopped = self._orchestrator_heat_stopped_at
        if stopped is None:
            return None
        elapsed = datetime.now() - stopped
        if elapsed >= ORCHESTRATOR_HEAT_MIN_OFF:
            return None
        return ORCHESTRATOR_HEAT_MIN_OFF - elapsed

    def _orchestrator_today_sunset(self, now: datetime | None = None) -> datetime | None:
        """Return today's sunset as naive local datetime (HA sun.sun next_setting)."""
        now = now or datetime.now()
        state = self.hass.states.get(SUN_ENTITY)
        if state is None:
            return None
        raw = state.attributes.get("next_setting")
        if not raw:
            return None
        try:
            setting = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if setting.tzinfo is not None:
            setting = setting.astimezone().replace(tzinfo=None)
        # After sunset, next_setting is tomorrow — walk back to today's event.
        while setting.date() > now.date():
            setting -= timedelta(days=1)
        return setting

    def _evening_cool_cutoff_at(self, now: datetime | None = None) -> datetime:
        """Sunset + offset, or fixed-hour fallback if sun unavailable."""
        now = now or datetime.now()
        oc = self._orchestrator_params()
        sunset = self._orchestrator_today_sunset(now)
        if sunset is not None:
            return sunset + timedelta(minutes=oc.evening_cool_cutoff_offset_min)
        return now.replace(
            hour=oc.evening_cool_cutoff_hour, minute=0, second=0, microsecond=0
        )

    def _evening_cool_cutoff_reached(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        return now >= self._evening_cool_cutoff_at(now)

    def _orchestrator_mark_skip(self, reason: str, *, decision: str = "skipped") -> None:
        """Record why orchestration did not apply a mode (never leave stuck at startup)."""
        self._orchestrator_last_decision = decision
        self._orchestrator_last_reason = reason
        self._orchestrator_last_run = datetime.now()
        _LOGGER.debug("Orchestrator skipped: %s", reason)

    async def _setup_hvac_orchestrator(self) -> None:
        """Hourly mode review plus realtime outdoor threshold crossings."""
        self._unsub_orch_interval = async_track_time_interval(
            self.hass, self._async_orchestrator_hourly_tick, ORCHESTRATOR_INTERVAL
        )
        self._unsub_orch_outdoor = async_track_state_change_event(
            self.hass,
            [OUTDOOR_TEMP_ENTITY],
            self._async_on_orchestrator_outdoor_change,
        )
        self._unsub_orch_watchdog = async_track_time_interval(
            self.hass, self._async_orchestrator_watchdog, ORCHESTRATOR_WATCHDOG_INTERVAL
        )
        self._unsub_orch_sun = async_track_state_change_event(
            self.hass,
            [SUN_ENTITY],
            self._async_on_orchestrator_sun_change,
        )
        outdoor = self.outdoor_temp
        if outdoor is not None:
            self._orchestrator_update_day_high(outdoor)
            self._record_outdoor_temp(outdoor)
        await self._async_refresh_daily_plan(force=True)
        await self._async_orchestrate_hvac_mode(force=True, trigger="startup")

        @callback
        def _startup_retry(_now) -> None:
            self.hass.async_create_task(
                self._async_orchestrate_hvac_mode(force=True, trigger="startup_retry")
            )

        self._unsub_orch_startup_retry = async_call_later(
            self.hass, ORCHESTRATOR_STARTUP_RETRY.total_seconds(), _startup_retry
        )

    def _unload_hvac_orchestrator(self) -> None:
        for attr in (
            "_unsub_orch_interval",
            "_unsub_orch_outdoor",
            "_unsub_orch_watchdog",
            "_unsub_orch_startup_retry",
            "_unsub_orch_sun",
        ):
            unsub = getattr(self, attr, None)
            if unsub:
                unsub()
                setattr(self, attr, None)

    @callback
    def _async_on_orchestrator_sun_change(self, event) -> None:
        """Re-evaluate when sun crosses horizon (sunset-based cool cutoff)."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state in ("unavailable", "unknown"):
            return
        if old_state and old_state.state == new_state.state:
            # still re-check near cutoff when next_setting attribute updates
            pass
        self.hass.async_create_task(
            self._async_orchestrate_hvac_mode(force=False, trigger="sun")
        )

    def zone_thermal_lag(self, zone_name: str) -> float:
        lag = self._orchestrator_params().zone_thermal_lag.get(zone_name)
        if lag is not None:
            return lag
        return self.params.thermal_lag

    def _orchestrator_update_day_high(self, outdoor: float | None) -> None:
        if outdoor is None:
            return
        today = date.today()
        if self._orchestrator_day_date != today:
            self._orchestrator_day_date = today
            self._orchestrator_day_high = outdoor
        elif (
            self._orchestrator_day_high is None
            or outdoor > self._orchestrator_day_high
        ):
            self._orchestrator_day_high = outdoor

    def _orchestrator_outdoor_trend(self) -> float | None:
        """Return outdoor change rate in °F per minute (negative = cooling)."""
        if len(self._temp_history) < 3:
            return None
        oldest_time, oldest_temp = self._temp_history[0]
        newest_time, newest_temp = self._temp_history[-1]
        minutes = (newest_time - oldest_time).total_seconds() / 60.0
        if minutes < 10:
            return None
        return (newest_temp - oldest_temp) / minutes

    def _outdoor_crossed_orchestrator_threshold(
        self, old_temp: float | None, new_temp: float | None
    ) -> bool:
        if old_temp is None or new_temp is None:
            return new_temp is not None
        cc = self._cooling_params()
        cool_limit = cc.max_outdoor_for_cooling
        cool_off = cool_limit - self._orchestrator_params().cool_off_outdoor_margin
        heat_on = self.params.shutdown - self._orchestrator_params().heat_on_outdoor_margin
        shutdown = self.params.shutdown
        thresholds = (cool_limit, cool_off, heat_on, shutdown)
        for threshold in thresholds:
            if (old_temp < threshold <= new_temp) or (old_temp >= threshold > new_temp):
                return True
        return abs(new_temp - old_temp) >= 2.0

    @callback
    def _async_on_orchestrator_outdoor_change(self, event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state in ("unavailable", "unknown"):
            return
        try:
            new_temp = float(new_state.state)
        except (TypeError, ValueError):
            return
        old_temp = None
        if old_state and old_state.state not in ("unavailable", "unknown"):
            try:
                old_temp = float(old_state.state)
            except (TypeError, ValueError):
                pass

        self._orchestrator_update_day_high(new_temp)
        self._record_outdoor_temp(new_temp)

        now = datetime.now()
        if self._orchestrator_last_outdoor_trigger is not None:
            if now - self._orchestrator_last_outdoor_trigger < OUTDOOR_REALTIME_DEBOUNCE:
                return
        if not self._outdoor_crossed_orchestrator_threshold(old_temp, new_temp):
            return

        self._orchestrator_last_outdoor_trigger = now
        self.hass.async_create_task(
            self._async_orchestrate_hvac_mode(force=True, trigger="outdoor")
        )

    async def _async_orchestrator_hourly_tick(self, _now=None) -> None:
        await self._async_refresh_daily_plan(force=True)
        await self._async_orchestrate_hvac_mode(force=True, trigger="hourly")

    async def _async_orchestrator_watchdog(self, _now=None) -> None:
        """Recover if orchestration stalled after startup, crash, or cooling pause."""
        oc = self._orchestrator_params()
        if not self.enabled or not oc.enabled:
            return

        now = datetime.now()
        last_run = self._orchestrator_last_run
        stuck_startup = (
            last_run is None
            and self._orchestrator_last_decision in ("none", "skipped")
            and self._orchestrator_last_reason.startswith("startup")
        )
        stale = last_run is not None and (now - last_run) > ORCHESTRATOR_STALE_AFTER
        failed = self._orchestrator_consecutive_failures >= 2

        if not (stuck_startup or stale or failed):
            return

        why = (
            "stuck at startup"
            if stuck_startup
            else (
                f"stale ({int((now - last_run).total_seconds() / 60)} min)"
                if stale and last_run
                else f"{self._orchestrator_consecutive_failures} consecutive failures"
            )
        )
        _LOGGER.warning("Orchestrator watchdog recovery: %s", why)
        await self._async_orchestrate_hvac_mode(force=True, trigger=f"watchdog:{why}")

    async def _async_orchestrate_hvac_mode(
        self, *, force: bool = False, trigger: str = "scheduled"
    ) -> None:
        """Execute from actual temps; day plan sets expectations and arms pre-cool."""
        try:
            await self._async_orchestrate_hvac_mode_safe(force=force, trigger=trigger)
            self._orchestrator_last_error = None
            self._orchestrator_consecutive_failures = 0
        except Exception as err:  # noqa: BLE001 — must never leave orchestrator dead
            self._orchestrator_consecutive_failures += 1
            self._orchestrator_last_error = f"{type(err).__name__}: {err}"
            self._orchestrator_mark_skip(
                f"error on {trigger}: {self._orchestrator_last_error}",
                decision="error",
            )
            _LOGGER.exception(
                "Orchestrator failed (%s consecutive): %s",
                self._orchestrator_consecutive_failures,
                err,
            )

    async def _async_orchestrate_hvac_mode_safe(
        self, *, force: bool = False, trigger: str = "scheduled"
    ) -> None:
        """Core orchestration — exceptions bubble to the protected wrapper."""
        if not self.enabled:
            self._orchestrator_mark_skip("outdoor reset disabled")
            return
        oc = self._orchestrator_params()
        if not oc.enabled:
            self._orchestrator_mark_skip("orchestrator disabled")
            return

        blower = getattr(self, "blower_fan_speed", None)
        if blower is not None and blower.is_hold_active:
            self._orchestrator_mark_skip(
                "blower fan-speed programming hold — orchestrator paused"
            )
            return
        if getattr(self, "night_air_mix_blocks_orchestrator", lambda: False)():
            self._orchestrator_mark_skip("night air mix active — orchestrator paused")
            return

        await self._async_refresh_daily_plan(force=(trigger in ("hourly", "startup", "startup_retry") or trigger.startswith("watchdog") or force))
        plan = self._daily_plan

        hvac_entity = self.params.main_hvac_climate_entity_id
        if not hvac_entity:
            self._orchestrator_mark_skip("no main HVAC climate entity configured")
            return
        state = self.hass.states.get(hvac_entity)
        if state is None or state.state in ("unavailable", "unknown"):
            self._orchestrator_mark_skip(f"HVAC entity unavailable: {hvac_entity}")
            return

        cc = self._cooling_params()
        outdoor = self.outdoor_temp
        main = self.main_floor_temp
        now = datetime.now()
        self._orchestrator_update_day_high(outdoor)
        if outdoor is not None:
            self._record_outdoor_temp(outdoor)

        self._adjust_plan_for_actuals(plan, outdoor, now)
        self._arm_plan_cooling_features(plan, now)

        cool_limit = cc.max_outdoor_for_cooling
        cool_off_limit = cool_limit - oc.cool_off_outdoor_margin
        heat_on_limit = self.params.shutdown - oc.heat_on_outdoor_margin
        shutdown = self.params.shutdown
        trend = self._orchestrator_outdoor_trend()
        current_mode = state.state

        want_cool = False
        want_heat = False
        want_circulate = False
        want_off = False
        reason = ""
        evening = self._evening_cool_cutoff_reached(now)
        cutoff_at = self._evening_cool_cutoff_at(now)
        evening_heat_window = now >= (cutoff_at - timedelta(hours=2))
        comfort_target = oc.heat_setpoint
        supplement_below = comfort_target - oc.heat_supplement_indoor_margin
        need_heat_supplement = (
            HEAT_SUPPLEMENT_ENABLED
            and oc.radiant_first_enabled
            and main is not None
            and main < supplement_below
            and not _weekend_heat_blocked(now)
        )

        # --- Actual-temp execution (always wins over plan) ---
        if outdoor is not None and outdoor >= cool_limit and not evening:
            want_cool = True
            reason = f"actual outdoor {outdoor:.0f}°F >= {cool_limit:.0f}°F"
        elif (
            self._orchestrator_active_mode == "cool"
            and outdoor is not None
            and outdoor >= cool_off_limit
            and not evening
        ):
            want_cool = True
            reason = f"holding cool (actual outdoor {outdoor:.0f}°F)"

        if (
            not want_cool
            and outdoor is not None
            and outdoor < heat_on_limit
        ):
            if oc.radiant_first_enabled:
                if need_heat_supplement:
                    want_heat = True
                    reason = (
                        f"forced-air supplement: main {main:.0f}°F "
                        f"< {supplement_below:.0f}°F (outdoor {outdoor:.1f}°F)"
                    )
                else:
                    want_circulate = True
                    main_note = f"{main:.0f}°F" if main is not None else "n/a"
                    reason = (
                        f"radiant-first: circulate air "
                        f"(main {main_note}, outdoor {outdoor:.0f}°F)"
                    )
            else:
                want_heat = True
                want_off = False
                reason = f"actual outdoor {outdoor:.1f}°F < {heat_on_limit:.1f}°F"
        elif (
            self._orchestrator_active_mode == "heat"
            and outdoor is not None
            and outdoor < shutdown
        ):
            if oc.radiant_first_enabled:
                if need_heat_supplement:
                    want_heat = True
                    reason = (
                        f"holding forced-air supplement "
                        f"(main {main:.0f}°F, outdoor {outdoor:.0f}°F)"
                    )
                elif main is not None and main >= comfort_target:
                    want_circulate = True
                    reason = (
                        f"radiant holding main {main:.0f}°F — "
                        f"returning to fan circulation"
                    )
                elif _weekend_heat_blocked(now):
                    want_circulate = True
                    main_note = f"{main:.0f}°F" if main is not None else "n/a"
                    reason = (
                        f"weekend: no furnace heat before 9:00 AM "
                        f"(main {main_note}, outdoor {outdoor:.0f}°F)"
                    )
            else:
                want_heat = True
                reason = f"holding heat (actual outdoor {outdoor:.0f}°F < {shutdown:.0f}°F)"
        elif (
            not want_cool
            and outdoor is not None
            and outdoor < shutdown + 3
            and evening_heat_window
            and trend is not None
            and trend < -0.02
        ):
            if oc.radiant_first_enabled:
                if need_heat_supplement:
                    want_heat = True
                    reason = (
                        f"evening supplement: main {main:.0f}°F, outdoor {outdoor:.0f}°F "
                        f"(trend {trend:.2f}°F/min)"
                    )
                else:
                    want_circulate = True
                    reason = (
                        f"evening circulate: outdoor {outdoor:.0f}°F "
                        f"(trend {trend:.2f}°F/min)"
                    )
            else:
                want_heat = True
                want_off = False
                reason = (
                    f"actual evening cool-down: outdoor {outdoor:.0f}°F "
                    f"(trend {trend:.2f}°F/min)"
                )

        # Plan-informed supplement when forecast cold night and main is still cold
        if (
            not want_cool
            and not want_heat
            and not want_circulate
            and plan
            and plan.cold_night_planned
            and plan.planned_heat_at
            and now >= plan.planned_heat_at
            and outdoor is not None
            and outdoor < shutdown + 5
            and (trend is None or trend <= 0)
        ):
            if oc.radiant_first_enabled:
                if need_heat_supplement:
                    want_heat = True
                    reason = (
                        f"plan + actual supplement: main {main:.0f}°F, "
                        f"forecast low {plan.forecast_low:.0f}°F, outdoor {outdoor:.0f}°F"
                    )
                else:
                    want_circulate = True
                    reason = (
                        f"plan cold night — radiant holding main "
                        f"({main:.0f}°F if known), circulating air"
                    )
            else:
                want_heat = True
                want_off = False
                reason = (
                    f"plan + actual: cold night (forecast low {plan.forecast_low:.0f}°F, "
                    f"outdoor {outdoor:.0f}°F)"
                )

        if (
            not want_heat
            and not want_cool
            and outdoor is not None
            and outdoor >= cool_limit
            and main is not None
            and main > oc.cool_setpoint + oc.indoor_cool_margin
        ):
            want_cool = True
            reason = (
                f"actual indoor {main:.0f}°F warm with outdoor {outdoor:.0f}°F"
            )

        if want_cool and want_heat:
            if outdoor is not None and outdoor >= cool_limit:
                want_heat = False
            else:
                want_cool = False

        # Evening window coast: stop AC so windows can cool the house, unless
        # outdoor is still truly hot (cool_limit + override, e.g. 80°F).
        if (
            evening
            and outdoor is not None
            and not want_heat
            and outdoor < cool_limit + oc.evening_coast_hot_override
            and (
                want_cool
                or self._orchestrator_active_mode == "cool"
                or current_mode == "cool"
            )
        ):
            want_cool = False
            want_off = True
            hot_keep = cool_limit + oc.evening_coast_hot_override
            reason = (
                f"evening window coast: outdoor {outdoor:.0f}°F "
                f"(after {_fmt_hour_min(cutoff_at)}; "
                f"keep AC only if outdoor>={hot_keep:.0f}°F)"
            )

        if not want_cool and not want_heat:
            if (
                current_mode == "cool"
                and outdoor is not None
                and outdoor < cool_off_limit
            ):
                want_off = True
                reason = (
                    f"actual outdoor {outdoor:.0f}°F below cool release "
                    f"{cool_off_limit:.0f}°F"
                )
            elif (
                outdoor is not None
                and shutdown <= outdoor < cool_off_limit
                and (
                    current_mode in ("cool", "heat")
                    or self._orchestrator_active_mode in ("cool", "heat")
                )
            ):
                if oc.radiant_first_enabled:
                    want_circulate = True
                    reason = (
                        f"mild outdoor {outdoor:.0f}°F — radiant-first fan circulation "
                        f"({shutdown:.0f}–{cool_off_limit:.0f}°F band)"
                    )
                else:
                    want_off = True
                    reason = (
                        f"mild actual outdoor {outdoor:.0f}°F "
                        f"({shutdown:.0f}–{cool_off_limit:.0f}°F band)"
                    )
            elif (
                evening
                and self._orchestrator_active_mode == "cool"
                and outdoor is not None
                and outdoor < cool_limit
            ):
                want_off = True
                reason = f"evening: actual outdoor {outdoor:.0f}°F below {cool_limit:.0f}°F"

        if want_cool:
            desired = "cool"
        elif want_heat:
            desired = "heat"
        elif want_circulate:
            desired = "circulate"
        elif want_off:
            desired = "off"
        else:
            desired = "standby"

        # Anti short-cycle latch: once circulating for radiant-first, do not drop
        # to standby on flicker (trend/sun ticks). Hold until weather clearly exits
        # the circulate band, heat supplement is needed, or cool/heat wins.
        if (
            self._orchestrator_active_mode == "circulate"
            and desired == "standby"
            and oc.radiant_first_enabled
            and outdoor is not None
            and outdoor < cool_off_limit
            and not need_heat_supplement
        ):
            desired = "circulate"
            want_circulate = True
            reason = (
                f"holding radiant-first circulate "
                f"(outdoor {outdoor:.0f}°F < {cool_off_limit:.0f}°F)"
            )

        # Heat latch: once supplementing, hold heat until main reaches the
        # comfort target — dropping to circulate at the supplement line is
        # what short-cycled the furnace (2026-12-16).
        if (
            self._orchestrator_active_mode == "heat"
            and desired == "circulate"
            and oc.radiant_first_enabled
            and main is not None
            and main < comfort_target
            and not _weekend_heat_blocked(now)
        ):
            desired = "heat"
            want_heat = True
            want_circulate = False
            reason = (
                f"holding heat supplement until main reaches "
                f"{comfort_target:.0f}°F (main {main:.1f}°F)"
            )

        # Heat min-off: no restart for 45 min after stopping, unless truly
        # cold (1°F below supplement threshold) — circulate meanwhile.
        if desired == "heat" and self._orchestrator_active_mode != "heat":
            off_left = self._orchestrator_heat_off_remaining()
            truly_cold = main is not None and main < supplement_below - 1.0
            if off_left is not None and not truly_cold:
                desired = "circulate"
                want_heat = False
                want_circulate = True
                reason = (
                    f"heat min-off ({int(off_left.total_seconds())}s left); "
                    f"circulating instead: {reason}"
                )

        # Do not restart circulate until min-off has elapsed (prevents bounce).
        if desired == "circulate" and self._orchestrator_active_mode != "circulate":
            off_left = self._orchestrator_circulate_off_remaining()
            if off_left is not None:
                desired = "standby"
                want_circulate = False
                reason = (
                    f"circulate min-off "
                    f"({int(off_left.total_seconds())}s left); {reason}"
                )

        remaining = self._orchestrator_min_run_remaining()
        if (
            remaining is not None
            and self._orchestrator_active_mode in ("heat", "cool", "circulate")
            and desired != self._orchestrator_active_mode
        ):
            hold_mode = self._orchestrator_active_mode
            hold_reason = (
                f"min-run hold {hold_mode} "
                f"({int(remaining.total_seconds())}s left); wanted {desired}: {reason}"
            )
            _LOGGER.info("Orchestrator %s", hold_reason)
            if hold_mode == "cool":
                await self._orchestrator_apply_cool(hvac_entity, oc, cc, hold_reason)
            elif hold_mode == "heat":
                await self._orchestrator_apply_heat(hvac_entity, oc, hold_reason)
            else:
                await self._orchestrator_apply_circulate(hvac_entity, hold_reason)
            self._orchestrator_last_run = now
            return

        if want_cool:
            await self._orchestrator_apply_cool(hvac_entity, oc, cc, reason)
        elif want_heat:
            await self._orchestrator_apply_heat(hvac_entity, oc, reason)
        elif want_circulate:
            await self._orchestrator_apply_circulate(hvac_entity, reason)
        elif want_off:
            await self._orchestrator_apply_off(hvac_entity, reason)
        elif (
            desired == "standby"
            and self._orchestrator_active_mode == "circulate"
        ):
            # Clean stop after latch/min-run — do not leave fan half-asserted.
            await self._orchestrator_apply_off(
                hvac_entity,
                f"standby after circulate: {reason or 'weather left circulate band'}",
            )
        else:
            self._orchestrator_last_decision = "planned" if plan and plan.hot_day_planned else "standby"
            self._orchestrator_last_reason = (
                f"plan: {self._plan_standby_note(plan, outdoor)} | "
                f"actual outdoor={outdoor}, main={main}, "
                f"day_high={self._orchestrator_day_high}, trigger={trigger}"
            )

        self._orchestrator_last_run = now

    async def _async_refresh_daily_plan(self, *, force: bool = False) -> None:
        """Build or refresh today's forecast plan (morning outlook + hourly update)."""
        today = date.today()
        now = datetime.now()
        if (
            not force
            and self._daily_plan is not None
            and self._daily_plan.plan_date == today
            and self._daily_plan.built_at is not None
            and now - self._daily_plan.built_at < ORCHESTRATOR_INTERVAL
        ):
            return

        plan = await self._async_build_daily_plan(today)
        if plan is not None:
            self._daily_plan = plan
            _LOGGER.info("Daily HVAC plan: %s", plan.summary)

    async def _async_build_daily_plan(self, plan_date: date) -> DailyHvacPlan | None:
        """Parse hourly forecast into a day plan for pre-cool / pre-heat timing."""
        hourly = await self._fetch_rest_of_day_hourly_forecast()
        if not hourly:
            return DailyHvacPlan(
                plan_date=plan_date,
                summary="Forecast unavailable — using actual temps only",
                built_at=datetime.now(),
            )

        cc = self._cooling_params()
        oc = self._orchestrator_params()
        cool_limit = cc.max_outdoor_for_cooling
        shutdown = self.params.shutdown
        hot_threshold = cc.precool_threshold - oc.forecast_high_margin
        cold_threshold = shutdown - oc.forecast_low_heat_margin

        forecast_high: float | None = None
        forecast_low: float | None = None
        high_at: datetime | None = None
        precool_at: datetime | None = None
        heat_at: datetime | None = None
        evening_cutoff = self._evening_cool_cutoff_at(datetime.now())
        heat_plan_start = evening_cutoff - timedelta(hours=2)

        for fc_time, temp in hourly:
            if forecast_high is None or temp > forecast_high:
                forecast_high = temp
                high_at = fc_time
            if forecast_low is None or temp < forecast_low:
                forecast_low = temp
            if precool_at is None and temp >= cool_limit:
                lead = timedelta(minutes=oc.precool_lead_minutes)
                precool_at = max(datetime.now(), fc_time - lead)
            if (
                heat_at is None
                and fc_time >= heat_plan_start
                and temp < shutdown
            ):
                heat_at = fc_time

        hot_day = forecast_high is not None and forecast_high >= hot_threshold
        cold_night = forecast_low is not None and forecast_low < cold_threshold

        summary_parts = []
        if hot_day and forecast_high is not None:
            peak = _fmt_hour(high_at) if high_at else "afternoon"
            precool_str = (
                _fmt_hour_min(precool_at) if precool_at else "when outdoor warms"
            )
            summary_parts.append(
                f"Warm day planned: peak {forecast_high:.0f}°F ~{peak}, "
                f"pre-cool armed ~{precool_str} (actual outdoor must reach {cool_limit:.0f}°F)"
            )
        else:
            summary_parts.append(
                f"Mild day planned: peak {forecast_high:.0f}°F"
                if forecast_high is not None
                else "Mild day planned"
            )

        if cold_night and forecast_low is not None:
            heat_str = _fmt_hour(heat_at) if heat_at else "evening"
            summary_parts.append(
                f"Cold night planned: low {forecast_low:.0f}°F, heat ~{heat_str}"
            )

        return DailyHvacPlan(
            plan_date=plan_date,
            forecast_high=forecast_high,
            forecast_low=forecast_low,
            forecast_high_at=high_at,
            hot_day_planned=hot_day,
            cold_night_planned=cold_night,
            planned_precool_at=precool_at,
            planned_heat_at=heat_at,
            summary="; ".join(summary_parts),
            built_at=datetime.now(),
        )

    async def _fetch_rest_of_day_hourly_forecast(self) -> list[tuple[datetime, float]]:
        """Return (local time, °F) pairs from now through end of today."""
        entities: list[str] = []
        if self.params.forecast_entity_id:
            entities.append(self.params.forecast_entity_id)
        for st in self.hass.states.async_all("weather"):
            if st.entity_id not in entities:
                entities.append(st.entity_id)

        now = datetime.now()
        end = now.replace(hour=23, minute=59, second=59)
        rows: list[tuple[datetime, float]] = []

        for entity_id in entities:
            forecast = await self._fetch_hourly_forecast_list(entity_id)
            if not forecast:
                continue
            for entry in forecast:
                fc_time_str = entry.get("datetime")
                fc_temp = entry.get("temperature")
                if fc_time_str is None or fc_temp is None:
                    continue
                try:
                    fc_time = datetime.fromisoformat(
                        fc_time_str.replace("Z", "+00:00")
                    ).astimezone().replace(tzinfo=None)
                    temp = float(fc_temp)
                except (ValueError, TypeError):
                    continue
                if now <= fc_time <= end:
                    rows.append((fc_time, temp))
            if rows:
                break

        rows.sort(key=lambda r: r[0])
        return rows

    def _adjust_plan_for_actuals(
        self, plan: DailyHvacPlan | None, outdoor: float | None, now: datetime
    ) -> None:
        """Revise the forecast plan when actual temps diverge."""
        if plan is None or outdoor is None:
            return

        cc = self._cooling_params()
        cool_limit = cc.max_outdoor_for_cooling

        if plan.hot_day_planned and now.hour >= 14:
            actual_peak = self._orchestrator_day_high or outdoor
            if (
                plan.forecast_high is not None
                and actual_peak < plan.forecast_high - PLAN_ACTUAL_DIVERGENCE
            ):
                plan.hot_day_planned = False
                plan.plan_adjustment = (
                    f"Actual peak {actual_peak:.0f}°F vs forecast "
                    f"{plan.forecast_high:.0f}°F — pre-cool cancelled"
                )
                _LOGGER.info("Plan adjusted: %s", plan.plan_adjustment)

        if (
            plan.hot_day_planned
            and outdoor >= cool_limit
            and plan.planned_precool_at
            and now < plan.planned_precool_at
        ):
            plan.plan_adjustment = (
                f"Ahead of plan: outdoor {outdoor:.0f}°F already at "
                f"{cool_limit:.0f}°F before {plan.planned_precool_at.strftime('%H:%M')}"
            )

        if plan.cold_night_planned and outdoor < self.params.shutdown:
            if not plan.plan_adjustment:
                plan.plan_adjustment = (
                    f"Actual outdoor {outdoor:.0f}°F confirms cold-night plan"
                )

    def _arm_plan_cooling_features(
        self, plan: DailyHvacPlan | None, now: datetime
    ) -> None:
        """Enable pre-cool / bias switches when the day plan expects warmth."""
        if plan is None or not plan.hot_day_planned:
            return
        cc = self._cooling_params()
        if cc.precool_start_hour <= now.hour < cc.precool_end_hour:
            cc.precool_enabled = True
            cc.upstairs_bias_enabled = True

    def _plan_standby_note(self, plan: DailyHvacPlan | None, outdoor: float | None) -> str:
        if plan is None:
            return "no forecast plan"
        note = plan.summary
        if plan.plan_adjustment:
            note += f" | {plan.plan_adjustment}"
        if (
            plan.hot_day_planned
            and plan.planned_precool_at
            and outdoor is not None
            and outdoor < self._cooling_params().max_outdoor_for_cooling
        ):
            note += (
                f" | waiting for actual outdoor "
                f"{self._cooling_params().max_outdoor_for_cooling:.0f}°F"
            )
        return note

    def daily_plan_dict(self) -> dict[str, Any]:
        """Serialize today's plan for status sensors."""
        plan = self._daily_plan
        if plan is None:
            return {"plan_date": str(date.today()), "summary": "Plan not built yet"}
        return {
            "plan_date": str(plan.plan_date),
            "forecast_high": plan.forecast_high,
            "forecast_low": plan.forecast_low,
            "forecast_high_at": (
                plan.forecast_high_at.isoformat() if plan.forecast_high_at else None
            ),
            "hot_day_planned": plan.hot_day_planned,
            "cold_night_planned": plan.cold_night_planned,
            "planned_precool_at": (
                plan.planned_precool_at.isoformat() if plan.planned_precool_at else None
            ),
            "planned_heat_at": (
                plan.planned_heat_at.isoformat() if plan.planned_heat_at else None
            ),
            "summary": plan.summary,
            "plan_adjustment": plan.plan_adjustment,
            "actual_day_high": self._orchestrator_day_high,
            "built_at": plan.built_at.isoformat() if plan.built_at else None,
        }

    async def _orchestrator_apply_cool(
        self, hvac_entity: str, oc: HvacOrchestratorParams, cc: Any, reason: str
    ) -> None:
        cc.precool_enabled = True
        cc.upstairs_bias_enabled = True
        state = self.hass.states.get(hvac_entity)
        current = state.state if state else None
        outdoor = self.outdoor_temp
        target = oc.cool_setpoint

        now = datetime.now()
        if (
            cc.precool_start_hour <= now.hour < cc.precool_end_hour
            and outdoor is not None
            and outdoor >= cc.max_outdoor_for_cooling
        ):
            target = cc.precool_target

        if self._orchestrator_active_mode != "cool":
            self._orchestrator_save_hvac_state(state)

        if current != "cool":
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": hvac_entity, "hvac_mode": "cool"},
                blocking=True,
            )
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": hvac_entity, "temperature": target, "hvac_mode": "cool"},
            blocking=True,
        )
        self._user_cool_setpoint = oc.cool_setpoint
        self._orchestrator_note_mode_start("cool")
        self._orchestrator_active_mode = "cool"
        self._orchestrator_last_decision = "cool"
        self._orchestrator_last_reason = reason
        # Only mark pre-cool when we actually used the pre-cool window target,
        # not whenever cool_setpoint happens to equal precool_target (that made
        # outdoor-limit enforcement fight the orchestrator every few minutes).
        if (
            target == cc.precool_target
            and cc.precool_start_hour <= now.hour < cc.precool_end_hour
        ):
            self._precool_triggered_date = date.today()
        _LOGGER.info(
            "Orchestrator → COOL @ %.0f°F (house avg target %.0f°F): %s",
            target,
            oc.cool_setpoint,
            reason,
        )

    async def _orchestrator_apply_heat(
        self, hvac_entity: str, oc: HvacOrchestratorParams, reason: str
    ) -> None:
        cc = self._cooling_params()
        cc.precool_enabled = False
        cc.upstairs_bias_enabled = False
        self._upstairs_bias_active = False
        self._precool_triggered_date = None
        self._last_cool_adjustment = 0.0
        await self._async_turn_off_cooling_fans()
        await self._async_stop_furnace_circulation_fan()

        state = self.hass.states.get(hvac_entity)
        current = state.state if state else None
        target = max(
            MIN_VALID_HEAT_SETPOINT,
            round(oc.heat_setpoint or self.calculated_target, 0),
        )

        if self._orchestrator_active_mode != "heat":
            self._orchestrator_save_hvac_state(state)

        if current != "heat":
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": hvac_entity, "hvac_mode": "heat"},
                blocking=True,
            )
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": hvac_entity, "temperature": target, "hvac_mode": "heat"},
            blocking=True,
        )
        self._orchestrator_note_mode_start("heat")
        self._orchestrator_active_mode = "heat"
        self._orchestrator_last_decision = "heat"
        self._orchestrator_last_reason = reason
        _LOGGER.info("Orchestrator → HEAT SUPPLEMENT @ %.0f°F: %s", target, reason)
        await self._apply_setpoints()

    async def _orchestrator_apply_circulate(self, hvac_entity: str, reason: str) -> None:
        """Move air with the blower; radiant floors own heat."""
        cc = self._cooling_params()
        cc.precool_enabled = False
        cc.upstairs_bias_enabled = False
        self._upstairs_bias_active = False
        self._precool_triggered_date = None
        self._last_cool_adjustment = 0.0
        await self._async_turn_off_cooling_fans()

        state = self.hass.states.get(hvac_entity)
        current = state.state if state else None
        fan_mode = state.attributes.get("fan_mode") if state else None
        entering = self._orchestrator_active_mode != "circulate"
        if entering and self._orchestrator_active_mode == "heat":
            self._orchestrator_heat_stopped_at = datetime.now()
        now = datetime.now()

        if entering:
            self._orchestrator_save_hvac_state(state)
            self._orchestrator_circulate_stopped_at = None

        if current in ("heat", "cool"):
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": hvac_entity, "hvac_mode": "off"},
                blocking=True,
            )
        # Debounce fan re-assert — Ecobee often echoes auto briefly; spamming
        # set_fan_mode is what short-cycles the Bryant continuous fan.
        if fan_mode != "on":
            last = self._orchestrator_last_fan_command_at
            if (
                last is None
                or entering
                or now - last >= ORCHESTRATOR_FAN_REASSERT_COOLDOWN
            ):
                await self.hass.services.async_call(
                    "climate",
                    "set_fan_mode",
                    {"entity_id": hvac_entity, "fan_mode": "on"},
                    blocking=True,
                )
                self._orchestrator_last_fan_command_at = now
        self._furnace_fan_circulation_active = True
        if entering or self._furnace_fan_circ_changed_at is None:
            self._furnace_fan_circ_changed_at = now
        self._orchestrator_note_mode_start("circulate")
        self._orchestrator_active_mode = "circulate"
        self._orchestrator_last_decision = "circulate"
        self._orchestrator_last_reason = reason
        if entering:
            _LOGGER.info("Orchestrator → CIRCULATE: %s", reason)
        else:
            _LOGGER.debug("Orchestrator hold CIRCULATE: %s", reason)

    async def _orchestrator_apply_off(self, hvac_entity: str, reason: str) -> None:
        cc = self._cooling_params()
        cc.precool_enabled = False
        cc.upstairs_bias_enabled = False
        self._upstairs_bias_active = False
        self._precool_triggered_date = None
        await self._async_turn_off_cooling_fans()
        # Min-run already enforced by the decision gate; allow fan stop now.
        was_circulate = self._orchestrator_active_mode == "circulate"
        if self._orchestrator_active_mode == "heat":
            self._orchestrator_heat_stopped_at = datetime.now()
        self._orchestrator_mode_started_at = None
        await self._async_stop_furnace_circulation_fan()

        state = self.hass.states.get(hvac_entity)
        if state and state.state not in ("off", "unavailable", "unknown"):
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": hvac_entity, "hvac_mode": "off"},
                blocking=True,
            )
        # Always leave fan auto when stopping circulate/equipment.
        if state and state.attributes.get("fan_mode") == "on":
            await self.hass.services.async_call(
                "climate",
                "set_fan_mode",
                {"entity_id": hvac_entity, "fan_mode": "auto"},
                blocking=True,
            )
            self._orchestrator_last_fan_command_at = datetime.now()
        self._user_cool_setpoint = None
        self._orchestrator_note_mode_start("off")
        self._orchestrator_active_mode = "off"
        if was_circulate:
            self._orchestrator_circulate_stopped_at = datetime.now()
        self._orchestrator_last_decision = "off"
        self._orchestrator_last_reason = reason
        _LOGGER.info("Orchestrator → OFF: %s", reason)
        await self._apply_setpoints()

    def _orchestrator_save_hvac_state(self, state: Any) -> None:
        if state is None:
            return
        temp = state.attributes.get("temperature")
        self._orchestrator_saved_hvac = {
            "mode": state.state,
            "temperature": float(temp) if temp is not None else None,
        }

    def orchestrator_status(self) -> dict[str, Any]:
        oc = self._orchestrator_params()
        status = {
            "enabled": oc.enabled,
            "active_mode": self._orchestrator_active_mode,
            "last_decision": self._orchestrator_last_decision,
            "last_reason": self._orchestrator_last_reason,
            "min_run_minutes": ORCHESTRATOR_MIN_RUN.total_seconds() / 60,
            "circulate_min_run_minutes": ORCHESTRATOR_CIRCULATE_MIN_RUN.total_seconds()
            / 60,
            "circulate_min_off_minutes": ORCHESTRATOR_CIRCULATE_MIN_OFF.total_seconds()
            / 60,
            "min_run_remaining_sec": (
                int(remaining.total_seconds())
                if (remaining := self._orchestrator_min_run_remaining()) is not None
                else 0
            ),
            "mode_started_at": (
                self._orchestrator_mode_started_at.isoformat()
                if self._orchestrator_mode_started_at
                else None
            ),
            "decision_source": "plan+actual",
            "heat_setpoint": oc.heat_setpoint,
            "cool_setpoint": oc.cool_setpoint,
            "radiant_first_enabled": oc.radiant_first_enabled,
            "heat_supplement_indoor_margin": oc.heat_supplement_indoor_margin,
            "main_floor_temp": self.main_floor_temp,
            "comfort_target": oc.heat_setpoint,
            "evening_cool_cutoff_hour_fallback": oc.evening_cool_cutoff_hour,
            "evening_cool_cutoff_offset_min": oc.evening_cool_cutoff_offset_min,
            "evening_cool_cutoff_at": self._evening_cool_cutoff_at().isoformat(),
            "today_sunset": (
                sunset.isoformat()
                if (sunset := self._orchestrator_today_sunset()) is not None
                else None
            ),
            "evening_coast_hot_override": oc.evening_coast_hot_override,
            "actual_day_high": self._orchestrator_day_high,
            "outdoor_trend_f_per_min": self._orchestrator_outdoor_trend(),
            "cooling_paused": bool(self.is_cooling_paused),
            "cooling_pause_reason": getattr(self, "_cooling_pause_reason", None),
            "manual_fans_held": sorted(getattr(self, "_manual_fan_entities", set())),
            "blower_fan_speed": (
                self.blower_fan_speed.status_dict()
                if getattr(self, "blower_fan_speed", None) is not None
                else None
            ),
            "night_air_mix": (
                self.night_air_mix_status()
                if hasattr(self, "night_air_mix_status")
                else None
            ),
            "last_error": self._orchestrator_last_error,
            "consecutive_failures": self._orchestrator_consecutive_failures,
            "last_run": (
                self._orchestrator_last_run.isoformat()
                if self._orchestrator_last_run
                else None
            ),
            "next_hourly_check": (
                (self._orchestrator_last_run + ORCHESTRATOR_INTERVAL).isoformat()
                if self._orchestrator_last_run
                else None
            ),
            "watchdog_interval_min": ORCHESTRATOR_WATCHDOG_INTERVAL.total_seconds() / 60,
        }
        status.update(self.daily_plan_dict())
        return status


def get_orchestrator_switch_entities(coordinator, controller: OutdoorResetController) -> list:
    return [HvacOrchestratorEnableSwitch(coordinator, controller)]


def get_orchestrator_number_entities(coordinator, controller: OutdoorResetController) -> list:
    oc = controller.params.orchestrator
    entities: list[NumberEntity] = [
        OrchestratorHeatSetpointNumber(coordinator, controller, oc.heat_setpoint),
        OrchestratorHeatSupplementMarginNumber(
            coordinator, controller, oc.heat_supplement_indoor_margin
        ),
        OrchestratorCoolSetpointNumber(coordinator, controller, oc.cool_setpoint),
        OrchestratorPrecoolLeadNumber(coordinator, controller, oc.precool_lead_minutes),
        OrchestratorEveningCutoffNumber(
            coordinator, controller, oc.evening_cool_cutoff_offset_min
        ),
    ]
    for thm in coordinator.get_thm_devices():
        zone_name = thm.name.lower().replace(" ", "_")
        default_lag = controller.zone_thermal_lag(zone_name)
        entities.append(
            ZoneThermalLagNumberEntity(
                coordinator, controller, zone_name, thm.name, default_lag
            )
        )
    for zone in controller.get_heating_zones():
        if zone.direct_floor_thermostat:
            default_lag = controller.zone_thermal_lag(zone.zone_key)
            entities.append(
                ZoneThermalLagNumberEntity(
                    coordinator, controller, zone.zone_key, zone.label, default_lag
                )
            )
    return entities


def get_orchestrator_sensor_entities(coordinator, controller: OutdoorResetController) -> list:
    return [
        HvacOrchestratorStatusSensor(coordinator, controller),
        DailyHvacPlanSensor(coordinator, controller),
    ]


class HvacOrchestratorEnableSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "HVAC Mode Orchestration"
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator, controller: OutdoorResetController) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_hvac_orchestrator_enabled"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    @property
    def is_on(self) -> bool:
        return self._controller.params.orchestrator.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._controller.params.orchestrator.enabled = True
        self.async_write_ha_state()
        await self._controller._async_orchestrate_hvac_mode(force=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._controller.params.orchestrator.enabled = False
        self._controller._orchestrator_active_mode = None
        self.async_write_ha_state()


class OrchestratorHeatSetpointNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_name = "Orchestrator Heat Setpoint"
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, controller, initial: float) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_orchestrator_heat_setpoint"
        self._attr_native_min_value = 60
        self._attr_native_max_value = 78
        self._attr_native_step = 1
        self._attr_native_value = initial

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                self._attr_native_value = float(last.state)
                self._controller.params.orchestrator.heat_setpoint = float(last.state)
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.heat_setpoint = float(value)
        self.async_write_ha_state()


class OrchestratorHeatSupplementMarginNumber(RestoreNumber):
    """How far below the heat setpoint the main floor must fall before the
    forced-air furnace supplements the radiant floors.

    NOTE: the supplement was disabled in v0.1.80 (HEAT_SUPPLEMENT_ENABLED =
    False, per user request 2026-10-28) and restored in v0.1.81 (per user
    request 2026-11-18, house too cold on radiant alone). With the
    supplement enabled, this slider sets the threshold live again.

    Live slider: changing it updates the orchestrator immediately and
    re-runs orchestration so the new threshold takes effect right away.
    Restored across restarts via RestoreNumber (same pattern as the
    orchestrator heat setpoint).
    """

    _attr_has_entity_name = True
    _attr_name = "Heat Supplement Margin"
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:thermometer-minus"

    def __init__(self, coordinator, controller, initial: float) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_orchestrator_heat_supplement_margin"
        self._attr_native_min_value = 0
        self._attr_native_max_value = 5
        self._attr_native_step = 0.5
        self._attr_native_value = initial

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        oc = self._controller.params.orchestrator
        return {
            "heat_setpoint": oc.heat_setpoint,
            "supplement_below": oc.heat_setpoint - oc.heat_supplement_indoor_margin,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                self._attr_native_value = float(last.state)
                self._controller.params.orchestrator.heat_supplement_indoor_margin = float(
                    last.state
                )
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.heat_supplement_indoor_margin = float(value)
        self.async_write_ha_state()
        await self._controller._async_orchestrate_hvac_mode(
            force=True, trigger="heat_supplement_margin_change"
        )


class OrchestratorCoolSetpointNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_name = "Orchestrator Cool Setpoint"
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, controller, initial: float) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_orchestrator_cool_setpoint"
        self._attr_native_min_value = 68
        self._attr_native_max_value = 80
        self._attr_native_step = 1
        self._attr_native_value = initial

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                self._attr_native_value = float(last.state)
                self._controller.params.orchestrator.cool_setpoint = float(last.state)
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.cool_setpoint = float(value)
        self.async_write_ha_state()


class OrchestratorPrecoolLeadNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_name = "Pre-Cool Lead Time (min)"
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, controller, initial: float) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_orchestrator_precool_lead"
        self._attr_native_min_value = 15
        self._attr_native_max_value = 180
        self._attr_native_step = 15
        self._attr_native_value = initial

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                self._attr_native_value = float(last.state)
                self._controller.params.orchestrator.precool_lead_minutes = int(
                    float(last.state)
                )
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.precool_lead_minutes = int(value)
        self.async_write_ha_state()


class OrchestratorEveningCutoffNumber(RestoreNumber):
    """Minutes relative to sunset when AC coasts for open-window evening cooling.

    Negative = before sunset (e.g. -90 ≈ window time). Falls back to fixed hour
    if sun.sun is unavailable.
    """

    _attr_has_entity_name = True
    _attr_name = "Evening Cool Cutoff vs Sunset (min)"
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:weather-sunset"

    def __init__(self, coordinator, controller, initial: float) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_orchestrator_evening_cool_cutoff_sunset_offset"
        self._attr_native_min_value = -180
        self._attr_native_max_value = 60
        self._attr_native_step = 15
        self._attr_native_value = initial

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ctrl = self._controller
        sunset = ctrl._orchestrator_today_sunset()
        cutoff = ctrl._evening_cool_cutoff_at()
        return {
            "today_sunset": sunset.isoformat() if sunset else None,
            "cutoff_at": cutoff.isoformat(),
            "fallback_hour": ctrl.params.orchestrator.evening_cool_cutoff_hour,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                value = float(last.state)
                # Ignore legacy hour entity values (16-22) restored by mistake.
                if 16 <= value <= 22 and value == int(value):
                    value = float(DEFAULT_EVENING_COOL_CUTOFF_OFFSET_MIN)
                self._attr_native_value = value
                self._controller.params.orchestrator.evening_cool_cutoff_offset_min = int(
                    value
                )
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.evening_cool_cutoff_offset_min = int(value)
        self.async_write_ha_state()
        await self._controller._async_orchestrate_hvac_mode(
            force=True, trigger="evening_cutoff_change"
        )


class ZoneThermalLagNumberEntity(RestoreNumber):
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "min/°F"
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator,
        controller: OutdoorResetController,
        zone_name: str,
        zone_label: str,
        initial: float,
    ) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._zone_name = zone_name
        self._attr_name = f"Preheat Lag: {zone_label}"
        self._attr_unique_id = f"sensorlinx_zone_thermal_lag_{zone_name}"
        self._attr_icon = "mdi:clock-fast"
        self._attr_native_min_value = 5
        self._attr_native_max_value = 60
        self._attr_native_step = 5
        self._attr_native_value = initial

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
        if (last := await self.async_get_last_state()) and last.state not in (
            "unknown",
            "unavailable",
        ):
            try:
                val = float(last.state)
                self._attr_native_value = val
                self._controller.params.orchestrator.zone_thermal_lag[
                    self._zone_name
                ] = val
            except (TypeError, ValueError):
                pass

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._controller.params.orchestrator.zone_thermal_lag[self._zone_name] = float(
            value
        )
        self.async_write_ha_state()


class HvacOrchestratorStatusSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "HVAC Orchestrator Status"
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator, controller: OutdoorResetController) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_hvac_orchestrator_status"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Actual-Temp Mode Control",
        }

    @property
    def native_value(self) -> str:
        st = self._controller.orchestrator_status()
        if not st["enabled"]:
            return "disabled"
        return st.get("last_decision") or "standby"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(self._controller.orchestrator_status())
        attrs["outdoor_temp"] = self._controller.outdoor_temp
        attrs["main_floor_temp"] = self._controller.main_floor_temp
        attrs["outdoor_allows_cooling"] = self._controller._outdoor_allows_cooling()
        attrs["preheat_active"] = self._controller.preheat_active
        attrs["precool_triggered_today"] = self._controller.precool_active_today
        return attrs


class DailyHvacPlanSensor(SensorEntity):
    """Today's forecast-based HVAC plan (execution follows actual temps)."""

    _attr_has_entity_name = True
    _attr_name = "Daily HVAC Plan"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator, controller: OutdoorResetController) -> None:
        self._coordinator = coordinator
        self._controller = controller
        self._attr_unique_id = "sensorlinx_daily_hvac_plan"

    @property
    def device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, "hvac_orchestrator")},
            "name": "SensorLinx HVAC Orchestrator",
            "manufacturer": "HBX Controls",
            "model": "Plan + Actual Mode Control",
        }

    @property
    def native_value(self) -> str:
        plan = self._controller._daily_plan
        if plan is None:
            return "building"
        if plan.hot_day_planned and plan.cold_night_planned:
            return "warm_day_cold_night"
        if plan.hot_day_planned:
            return "warm_day"
        if plan.cold_night_planned:
            return "cold_night"
        return "mild"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._controller.daily_plan_dict()
