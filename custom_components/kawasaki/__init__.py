"""The Kawasaki BLE integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .config import async_load_model_config, restore_capabilities
from .const import (
    CLOCK_AUTO,
    CLOCK_OFF,
    CONF_BATTERY_INTERVAL,
    CONF_CAPABILITIES,
    CONF_CLOCK_SYNC,
    CONF_MODEL,
    CONF_PREFERRED_PROXY_SOURCE,
    DOMAIN,
)
from .coordinator import KawasakiCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]

type KawasakiConfigEntry = ConfigEntry[KawasakiCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: KawasakiConfigEntry) -> bool:
    """Set up Kawasaki from a config entry."""
    address = entry.unique_id or entry.data.get(CONF_ADDRESS)
    model = entry.data.get(CONF_MODEL)
    preferred_proxy_source = entry.data.get(CONF_PREFERRED_PROXY_SOURCE)
    _LOGGER.debug(
        "Setting up config entry %s for address %s, model %s, preferred_proxy_source=%s",
        entry.entry_id,
        address,
        model,
        preferred_proxy_source,
    )
    if not address or not model:
        _LOGGER.error(
            "Missing required config values for entry %s: address=%s model=%s",
            entry.entry_id,
            address,
            model,
        )
        return False

    config = await async_load_model_config(hass, model)
    restore_capabilities(config, entry.data.get(CONF_CAPABILITIES, {}))
    fallback = CLOCK_AUTO if config.get("startup_time_sync") else CLOCK_OFF
    config[CONF_CLOCK_SYNC] = entry.data.get(CONF_CLOCK_SYNC, fallback)
    config[CONF_BATTERY_INTERVAL] = entry.data.get(CONF_BATTERY_INTERVAL, 0)
    coordinator = KawasakiCoordinator(
        hass,
        address=address,
        model=model,
        config=config,
        preferred_proxy_source=preferred_proxy_source,
        config_entry=entry,
    )
    entry.runtime_data = coordinator
    # Register entities before connecting. A platform setup failure must not
    # leave a background Bluetooth session running for a failed entry.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Entities can register before the first Bluetooth session finishes.
    applied: dict[str, str] = {}

    @callback
    def update_device() -> None:
        metadata = coordinator.device_metadata
        if not metadata or applied == metadata:
            return
        registry = dr.async_get(hass)
        # Device identifiers can be shared across config entries.
        device = next(
            (
                item
                for item in dr.async_entries_for_config_entry(registry, entry.entry_id)
                if (DOMAIN, address) in item.identifiers
            ),
            None,
        )
        if device:
            registry.async_update_device(device.id, **metadata)
            applied.clear()
            applied.update(metadata)

    entry.async_on_unload(coordinator.async_add_listener(update_device))
    update_device()
    await coordinator.async_start()
    _LOGGER.debug("Finished setup for entry %s", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KawasakiConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading config entry %s", entry.entry_id)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and entry.runtime_data:
        await entry.runtime_data.async_stop()
    _LOGGER.debug(
        "Finished unload for entry %s with unload_ok=%s", entry.entry_id, unload_ok
    )
    return unload_ok
