"""Manual clock synchronization for opted-in Kawasaki entries."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CLOCK_OFF, CLOCK_TEST, DOMAIN
from .coordinator import KawasakiCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create a clock button only when explicitly enabled."""
    coordinator: KawasakiCoordinator = entry.runtime_data
    if coordinator.clock_mode != CLOCK_OFF:
        async_add_entities([KawasakiClockButton(coordinator)])


class KawasakiClockButton(CoordinatorEntity[KawasakiCoordinator], ButtonEntity):
    """Request one clock sync and leave the readback result on the status sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-sync-outline"

    def __init__(self, coordinator: KawasakiCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_name = (
            "Test clock sync" if coordinator.clock_mode == CLOCK_TEST else "Sync clock"
        )
        # Keep a normal sync automation from accidentally selecting the experimental write.
        key = (
            "test_sync_clock" if coordinator.clock_mode == CLOCK_TEST else "sync_clock"
        )
        self._attr_unique_id = f"{coordinator.address}-{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.address)})

    @property
    def available(self) -> bool:
        return self.coordinator.available and not self.coordinator.data.get(
            "ble4_profile"
        )

    async def async_press(self) -> None:
        """Sync the dashboard clock once."""
        result = await self.coordinator.async_sync_clock()
        if result not in {"verified", "already_current"}:
            messages = {
                "unsupported": "The bike does not advertise clock sync.",
                "park_required": "Park in neutral with the engine off and wait for fresh telemetry.",
                "unverified": "Could not verify the time. Check the dashboard before trying again.",
                "check_shift_lamp": "The returned shift-lamp setting changed. Check the dashboard.",
                "unknown_shift_lamp": "The bike did not report its shift-lamp setting. No clock update sent.",
                "read_failed": "The bike did not return current settings. No clock update sent.",
                "read_timeout": "Timed out reading current settings. No clock update sent.",
            }
            raise HomeAssistantError(
                messages.get(result, f"Clock sync failed ({result.replace('_', ' ')}).")
            )
