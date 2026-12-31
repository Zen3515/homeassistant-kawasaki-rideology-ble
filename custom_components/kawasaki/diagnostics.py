"""Downloadable troubleshooting data for the Kawasaki integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import KawasakiConfigEntry
from .ble4 import BATTERY_FLAGS_BY_KEY, MODEL_PROFILES
from .const import CLOCK_OPTIONS, MODEL_NAMES
from .sensor import SENSOR_DESCRIPTIONS

_SENSOR_KEYS = {item.key for item in SENSOR_DESCRIPTIONS} | set(BATTERY_FLAGS_BY_KEY)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: KawasakiConfigEntry
) -> dict[str, Any]:
    """Export only known options, counters and supported sensor names."""
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return {"connection_health": "disconnected"}

    profile = coordinator.data.get("ble4_profile")
    model = coordinator.model
    mode = coordinator.clock_mode
    return {
        **coordinator.session_statistics(),
        "model": model if model in MODEL_NAMES else None,
        "ble4_profile": profile if profile in MODEL_PROFILES else None,
        "clock_mode": mode if mode in CLOCK_OPTIONS else None,
        "meter_identified": bool(coordinator.data.get("meter_id")),
        "firmware_reported": bool(coordinator.device_metadata.get("sw_version")),
        "supported_fields": sorted(
            key for key in _SENSOR_KEYS if coordinator.supported.get(key)
        ),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: KawasakiConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Each config entry contains a single motorcycle."""
    return await async_get_config_entry_diagnostics(hass, entry)
