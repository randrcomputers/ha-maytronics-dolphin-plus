"""Poll ``system_status`` for power / cleaning state."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .connection import DolphinPlusBleConnection, StatusDeferred
from .const import (
    CONTROL_CONFIRM_ATTEMPTS,
    CONTROL_CONFIRM_DELAY_SEC,
    CONTROL_SETTLE_SEC,
    DOMAIN,
    OPT_STATE_POLL_SEC,
    POWER_CONFIRM_ATTEMPTS,
    POWER_CONFIRM_DELAY_SEC,
    POWER_CONFIRM_INITIAL_DELAY_SEC,
)
from .options import get_integration_options
from .protocol import PowerState, sm_state_implies_power_on, sm_state_to_power_state

_LOGGER = logging.getLogger(__name__)

# Entities go unavailable after this many failed polls in a row.
_FAILED_POLLS_BEFORE_UNAVAILABLE = 3


class DolphinPlusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Periodic ``system_status`` poll over local BLE."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DolphinPlusBleConnection,
        entry: ConfigEntry,
    ) -> None:
        poll_sec = int(get_integration_options(entry)[OPT_STATE_POLL_SEC])
        interval = None if poll_sec <= 0 else timedelta(seconds=poll_sec)
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=interval)
        self._session = session
        self._entry = entry
        self._failed_polls = 0

    async def _async_update_data(self) -> dict[str, Any]:
        prev = self.data or {}

        if self._session.command_active:
            return self._deferred(prev)

        try:
            status = await self._session.async_read_system_status()
        except StatusDeferred:
            return self._deferred(prev)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Dolphin Plus coordinator update failed: %s", err)
            status = None

        if status is None:
            self._failed_polls += 1
            if self._failed_polls >= _FAILED_POLLS_BEFORE_UNAVAILABLE:
                raise UpdateFailed(
                    f"no status from the power supply in {self._failed_polls} polls"
                )
            merged = dict(prev)
            merged["poll_ok"] = False
            return merged

        self._failed_polls = 0

        sm = status.get("sm_state")
        power = sm_state_to_power_state(sm if isinstance(sm, int) else None)
        data: dict[str, Any] = {
            "poll_ok": True,
            **status,
            "sm_state": sm,
            "mu_state": status.get("mu_state"),
            "cleaning_mode": status.get("cleaning_mode"),
            "power_state": power,
            "power_on": sm_state_implies_power_on(sm if isinstance(sm, int) else None),
        }
        return data

    def _deferred(self, prev: dict[str, Any]) -> dict[str, Any]:
        """Skip this poll for a command, without reporting a recovery."""
        _LOGGER.debug("Dolphin Plus: deferring poll (command active)")
        if not self.last_update_success:
            # Still unreachable as far as we know: a skipped poll is not news.
            raise UpdateFailed("poll deferred while the power supply is unreachable")
        return dict(prev)

    def _accept_confirm(self, data: dict[str, Any]) -> None:
        self._failed_polls = 0
        self.async_set_updated_data(data)

    async def async_refresh_until_power(
        self,
        expected_on: bool,
        *,
        attempts: int = POWER_CONFIRM_ATTEMPTS,
        delay_sec: float = POWER_CONFIRM_DELAY_SEC,
    ) -> bool:
        for attempt in range(max(1, attempts)):
            if attempt == 0:
                await asyncio.sleep(POWER_CONFIRM_INITIAL_DELAY_SEC)
            elif attempt > 0:
                await asyncio.sleep(delay_sec)
            try:
                status = await self._session.async_read_system_status(wait=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Dolphin Plus power confirm failed: %s", err)
                status = None
            if not status:
                continue
            sm = status.get("sm_state")
            inferred = sm_state_implies_power_on(sm if isinstance(sm, int) else None)
            if inferred is None:
                continue
            if inferred == expected_on:
                self._accept_confirm(
                    {
                        "poll_ok": True,
                        "sm_state": sm,
                        "mu_state": status.get("mu_state"),
                        "cleaning_mode": status.get("cleaning_mode"),
                        "power_state": PowerState.ON if expected_on else PowerState.OFF,
                        "power_on": expected_on,
                    }
                )
                return True
        return False

    async def async_refresh_until_field(
        self,
        key: str,
        expected: Any,
        *,
        attempts: int = CONTROL_CONFIRM_ATTEMPTS,
        delay_sec: float = CONTROL_CONFIRM_DELAY_SEC,
    ) -> Any:
        """Re-read ``system_status`` until ``key`` reports ``expected``.

        The power supply applies control writes asynchronously, so a single
        read issued straight after a write often still shows the previous
        value. Returns the last value observed, which is ``expected`` once
        the write is confirmed.
        """
        observed: Any = None
        for attempt in range(max(1, attempts)):
            await asyncio.sleep(CONTROL_SETTLE_SEC if attempt == 0 else delay_sec)
            try:
                status = await self._session.async_read_system_status(wait=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Dolphin Plus write confirm failed: %s", err)
                continue
            if not status:
                continue
            observed = status.get(key)
            if observed == expected:
                self._accept_confirm({**(self.data or {}), "poll_ok": True, **status})
                return observed
        return observed
