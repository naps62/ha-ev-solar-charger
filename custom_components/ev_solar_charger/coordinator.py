"""DataUpdateCoordinator for the EV Solar Charger integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .algorithm import (
    Decision,
    GridLimiter,
    Mode,
    Snapshot,
    SubMode,
    SunState,
    WriteAction,
    apply_grid_cap,
    compute_decision,
    grid_cap_amps,
    safety_fallback_decision,
)
from .const import (
    CONF_EV_CABLE_SENSOR,
    CONF_EV_CHARGE_CURRENT_NUMBER,
    CONF_EV_CHARGE_SWITCH,
    CONF_EV_CONSUMPTION_SENSOR,
    CONF_EV_HOME_ZONE,
    CONF_EV_LOCATION_TRACKER,
    CONF_EV_SOC_SENSOR,
    CONF_EV_WAKE_BUTTON,
    CONF_GRID_EXPORT_SENSOR,
    CONF_GRID_IMPORT_SENSOR,
    CONF_GRID_LIMIT_ENTITY,
    CONF_GRID_LIMIT_W,
    CONF_GRID_MARGIN_W,
    CONF_GRID_NEAR_LIMIT_SENSOR,
    CONF_GRID_RESUME_DELAY_SECONDS,
    CONF_GRID_USAGE_SENSOR,
    CONF_NET_GRID_SENSOR,
    DEFAULT_GRID_MARGIN_W,
    DEFAULT_GRID_RESUME_DELAY_SECONDS,
    DEFAULT_TICK_SECONDS,
    DOMAIN,
    MAX_RETRY_SKIP_TICKS,
    STALE_SENSOR_THRESHOLD_SECONDS,
    WAKE_WAIT_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

# Error text fragments (lower case) from the EV integration.
_ASLEEP_MARKERS = ("not 'online'", 'not "online"', "not online", "asleep", "offline")
# A command that fails because the car is already in the requested state is a success.
_ALREADY_DONE = {("switch", "turn_on"): "is_charging", ("switch", "turn_off"): "not_charging"}


class EVSolarChargerCoordinator(DataUpdateCoordinator[Decision | None]):
    """Owns the periodic decision loop and applies writes to the EV."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_data: dict[str, Any],
        options: dict[str, Any],
    ) -> None:
        self.entry_data = entry_data
        self.options = options
        self._last_desired_amps: int | None = None
        self._first_bad_sensor_ts: datetime | None = None
        # Retry state for failed EV commands (see _apply_decision).
        self._failed_target: int | None = None
        self._fail_count = 0
        self._skip_ticks = 0
        self._last_call_error = ""
        self.grid_limiter = GridLimiter(
            resume_delay=timedelta(
                seconds=float(
                    options.get(CONF_GRID_RESUME_DELAY_SECONDS, DEFAULT_GRID_RESUME_DELAY_SECONDS)
                )
            )
        )
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_TICK_SECONDS),
        )

    def _read_float(self, entity_id: str | None) -> float | None:
        """Read a float from a sensor; return None if unavailable/unknown/missing."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _read_power_w(self, entity_id: str | None) -> float | None:
        """Read a power sensor and return its value in watts.

        Auto-converts based on the sensor's `unit_of_measurement` attribute:
        kW / kilowatt(s) → multiplied by 1000; W / watt(s) / missing → unchanged.
        This lets the integration work with any HA power sensor regardless of
        whether it natively reports in W or kW.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = str(state.attributes.get("unit_of_measurement", "W")).lower()
        if unit in ("kw", "kilowatt", "kilowatts"):
            value *= 1000.0
        return value

    def _read_bool(self, entity_id: str | None, on_state: str = "on") -> bool | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        return state.state == on_state

    def _read_at_home(self) -> bool | None:
        tracker = self.entry_data.get(CONF_EV_LOCATION_TRACKER)
        if not tracker:
            return None
        state = self.hass.states.get(tracker)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        home_zone: str = self.entry_data.get(CONF_EV_HOME_ZONE, "home")
        return state.state == home_zone

    def _read_sun_state(self) -> SunState:
        state = self.hass.states.get("sun.sun")
        if state is None or state.state != "above_horizon":
            return SunState.BELOW
        return SunState.ABOVE

    def _read_net_grid(self) -> float | None:
        """Return signed net grid power in watts: + import, - export."""
        net = self._read_power_w(self.entry_data.get(CONF_NET_GRID_SENSOR))
        if net is not None:
            return net
        imp = self._read_power_w(self.entry_data.get(CONF_GRID_IMPORT_SENSOR))
        exp = self._read_power_w(self.entry_data.get(CONF_GRID_EXPORT_SENSOR))
        if imp is None or exp is None:
            return None
        return imp - exp

    def _read_grid_cap(self) -> int | None:
        """Instantaneous grid cap from the optional grid-limit inputs (None = no limit).

        Unavailable grid-limit inputs are treated as "no limit" so a broken
        helper never stops charging on its own.
        """
        near_limit = bool(self._read_bool(self.options.get(CONF_GRID_NEAR_LIMIT_SENSOR)))
        limit_w = self._read_float(self.options.get(CONF_GRID_LIMIT_ENTITY))
        if limit_w is None and self.options.get(CONF_GRID_LIMIT_W):
            limit_w = float(self.options[CONF_GRID_LIMIT_W])
        return grid_cap_amps(
            near_limit=near_limit,
            usage_w=self._read_power_w(self.options.get(CONF_GRID_USAGE_SENSOR)),
            limit_w=limit_w,
            margin_w=float(self.options.get(CONF_GRID_MARGIN_W, DEFAULT_GRID_MARGIN_W)),
            ev_consumption_w=self._read_power_w(self.entry_data.get(CONF_EV_CONSUMPTION_SENSOR))
            or 0.0,
        )

    def grid_refresh_needed(self) -> bool:
        """Whether a grid-usage change warrants an early tick.

        Usage changes often; only tick early when it would tighten the cap
        below what the EV is set to, or when a cap is being held.
        """
        if self.grid_limiter.held_cap is not None:
            return True
        cap = self._read_grid_cap()
        return cap is not None and (self._last_desired_amps or 0) > cap

    async def _build_snapshot(
        self,
        *,
        mode: Mode,
        enabled: bool,
        target_day_soc: float,
        target_night_soc: float,
        dinner_start: time,
        night_start: time,
    ) -> Snapshot:
        return Snapshot(
            now=dt_util.now(),
            sun_state=self._read_sun_state(),
            net_grid_w=self._read_net_grid() or 0.0,
            ev_consumption_w=self._read_power_w(self.entry_data.get(CONF_EV_CONSUMPTION_SENSOR))
            or 0.0,
            ev_soc=self._read_float(self.entry_data.get(CONF_EV_SOC_SENSOR)) or 0.0,
            cable_connected=self._read_bool(self.entry_data.get(CONF_EV_CABLE_SENSOR)) or False,
            at_home=self._read_at_home() or False,
            enabled=enabled,
            mode=mode,
            target_day_soc=target_day_soc,
            target_night_soc=target_night_soc,
            dinner_start=dinner_start,
            night_start=night_start,
            last_desired_amps=self._last_desired_amps,
        )

    async def _safe_service_call(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, object] | None = None,
        *,
        quiet: bool = False,
    ) -> bool:
        """Call a service, returning False on failure instead of raising.

        Failures must not propagate: they would mark the whole tick as failed
        and the integration as setup_retry. Callers use the result to keep the
        command pending so it is retried on a later tick.

        A switch.turn_on rejected with "is_charging" (or turn_off with
        "not_charging") means the car is already in the requested state, which
        counts as success.
        """
        call_data: dict[str, object] = {"entity_id": entity_id}
        if data:
            call_data.update(data)
        try:
            await self.hass.services.async_call(domain, service, call_data, blocking=True)
            return True
        except Exception as err:
            marker = _ALREADY_DONE.get((domain, service))
            if marker and marker in str(err).lower():
                _LOGGER.debug(
                    "EV Solar Charger: %s.%s on %s already satisfied: %s",
                    domain,
                    service,
                    entity_id,
                    err,
                )
                return True
            if not quiet:
                _LOGGER.warning(
                    "EV Solar Charger: %s.%s on %s failed: %s",
                    domain,
                    service,
                    entity_id,
                    err,
                )
            self._last_call_error = str(err).lower()
            return False

    async def _command(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, object] | None = None,
    ) -> bool:
        """Send one EV command; if the car is asleep, wake it and retry once."""
        wake_eid = self.options.get(CONF_EV_WAKE_BUTTON)
        if not wake_eid:
            return await self._safe_service_call(domain, service, entity_id, data)
        self._last_call_error = ""
        if await self._safe_service_call(domain, service, entity_id, data, quiet=True):
            return True
        if not any(m in self._last_call_error for m in _ASLEEP_MARKERS):
            _LOGGER.warning(
                "EV Solar Charger: %s.%s on %s failed: %s",
                domain,
                service,
                entity_id,
                self._last_call_error,
            )
            return False
        _LOGGER.info("EV Solar Charger: car not online, pressing %s to wake it", wake_eid)
        await self._safe_service_call("button", "press", wake_eid)
        await asyncio.sleep(WAKE_WAIT_SECONDS)
        return await self._safe_service_call(domain, service, entity_id, data)

    async def _apply_decision(self, decision: Decision) -> None:
        """Execute the decision's WriteAction against HA.

        Service-call failures are logged but never raised. When a write fails
        (car asleep, API error) _last_desired_amps is NOT advanced, so the next
        tick recomputes the same write and retries it. Retries back off by
        skipping ticks (1, 2, 3 ... up to MAX_RETRY_SKIP_TICKS), and the backoff
        resets as soon as the desired target changes.
        """
        number_eid = self.entry_data.get(CONF_EV_CHARGE_CURRENT_NUMBER)
        switch_eid = self.entry_data.get(CONF_EV_CHARGE_SWITCH)

        if decision.write_action is WriteAction.NONE:
            return

        if decision.desired_amps != self._failed_target:
            self._fail_count = 0
            self._skip_ticks = 0
        if self._skip_ticks > 0:
            self._skip_ticks -= 1
            _LOGGER.debug("EV Solar Charger: backing off a failed command (%s)", decision.reason)
            return

        ok = True
        if decision.write_action is WriteAction.TURN_OFF and switch_eid:
            ok = await self._command("switch", "turn_off", switch_eid)

        elif decision.write_action is WriteAction.TURN_ON_AND_SET:
            if switch_eid:
                ok = await self._command("switch", "turn_on", switch_eid)
            if ok and number_eid and decision.desired_amps is not None:
                ok = await self._command(
                    "number",
                    "set_value",
                    number_eid,
                    data={"value": decision.desired_amps},
                )

        elif (
            decision.write_action is WriteAction.SET_AMPS
            and number_eid
            and decision.desired_amps is not None
        ):
            ok = await self._command(
                "number",
                "set_value",
                number_eid,
                data={"value": decision.desired_amps},
            )

        if ok:
            self._failed_target = None
            self._fail_count = 0
            self._skip_ticks = 0
            self._last_desired_amps = decision.desired_amps
        else:
            self._failed_target = decision.desired_amps
            self._fail_count += 1
            self._skip_ticks = min(self._fail_count - 1, MAX_RETRY_SKIP_TICKS)

    async def _async_update_data(self) -> Decision | None:
        """Periodic tick: build snapshot, compute decision, apply."""
        mode, enabled, target_day, target_night, dinner_start, night_start = (
            self._read_user_controls()
        )

        # Check for required-sensor freshness
        bad_sensor_reason = self._check_required_sensors()
        now = dt_util.now()
        if bad_sensor_reason:
            if self._first_bad_sensor_ts is None:
                self._first_bad_sensor_ts = now
            grid_cap = self.grid_limiter.update(now, self._read_grid_cap())
            elapsed = (now - self._first_bad_sensor_ts).total_seconds()
            if elapsed >= STALE_SENSOR_THRESHOLD_SECONDS:
                decision = safety_fallback_decision(
                    reason=bad_sensor_reason,
                    last_desired_amps=self._last_desired_amps,
                )
                decision = apply_grid_cap(decision, grid_cap, self._last_desired_amps)
                await self._apply_decision(decision)
                return decision
            # Hold last-known good for now, unless that would break the grid limit.
            if self._last_desired_amps is not None:
                hold = Decision(
                    desired_amps=self._last_desired_amps,
                    write_action=WriteAction.NONE,
                    sub_mode=SubMode.SAFETY_FALLBACK,
                    reason=f"holding: {bad_sensor_reason}",
                    leftover_w=None,
                )
                capped = apply_grid_cap(hold, grid_cap, self._last_desired_amps)
                if capped is not hold:
                    await self._apply_decision(capped)
                    return capped
            return None
        else:
            self._first_bad_sensor_ts = None

        snapshot = await self._build_snapshot(
            mode=mode,
            enabled=enabled,
            target_day_soc=target_day,
            target_night_soc=target_night,
            dinner_start=dinner_start,
            night_start=night_start,
        )
        decision = compute_decision(snapshot)
        grid_cap = self.grid_limiter.update(now, self._read_grid_cap())
        decision = apply_grid_cap(decision, grid_cap, self._last_desired_amps)

        # State reset on gate transitions: if the gate is closed (no-op),
        # forget last_desired_amps so the next tick after re-open writes.
        # Use desired_amps is None as the discriminator — true gate closure
        # (cable off, not home, disabled) returns None; Mode.OFF returns 0.
        if decision.desired_amps is None:  # true gate closure (cable off, not home, disabled)
            self._last_desired_amps = None
        else:
            await self._apply_decision(decision)

        return decision

    def _check_required_sensors(self) -> str | None:
        """Return a human-readable reason if any required sensor is bad, else None."""
        net = self._read_net_grid()
        if net is None:
            return "grid sensor(s) unavailable"
        if self._read_power_w(self.entry_data.get(CONF_EV_CONSUMPTION_SENSOR)) is None:
            return "ev consumption sensor unavailable"
        if self._read_float(self.entry_data.get(CONF_EV_SOC_SENSOR)) is None:
            return "ev soc sensor unavailable"
        return None

    def _read_user_controls(self) -> tuple[Mode, bool, float, float, time, time]:
        """Read the integration's own user-facing helper entities."""
        mode_state = self.hass.states.get(f"select.{DOMAIN}_mode")
        mode = Mode.AUTO
        if mode_state is not None and mode_state.state in {m.value for m in Mode}:
            mode = Mode(mode_state.state)

        enabled_state = self.hass.states.get(f"switch.{DOMAIN}_enabled")
        enabled = True
        if enabled_state is not None:
            enabled = enabled_state.state == "on"

        target_day = self._read_float(f"number.{DOMAIN}_target_day_soc") or 80.0
        target_night = self._read_float(f"number.{DOMAIN}_target_night_soc") or 80.0

        dinner = self._read_time(f"time.{DOMAIN}_dinner_start") or time(16, 0)
        night = self._read_time(f"time.{DOMAIN}_night_start") or time(22, 0)
        return mode, enabled, target_day, target_night, dinner, night

    def _read_time(self, entity_id: str) -> time | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            h, m, *_ = state.state.split(":")
            return time(int(h), int(m))
        except (ValueError, IndexError):
            return None
