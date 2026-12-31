"""Manual dashboard refresh and opt-in clock synchronization."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ble4 import CLOCK_MODELS
from .const import CLOCK_BLE4_TEST, CLOCK_OFF, CLOCK_TEST, DOMAIN
from .coordinator import KawasakiCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Offer a read-only refresh on every bike and clock control on opt-in."""
    coordinator: KawasakiCoordinator = entry.runtime_data
    if coordinator.clock_mode != CLOCK_OFF:
        async_add_entities([KawasakiClockButton(coordinator)])
    async_add_entities([KawasakiRefreshButton(coordinator)])


class KawasakiRefreshButton(CoordinatorEntity[KawasakiCoordinator], ButtonEntity):
    """Read the current dashboard snapshot."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Refresh snapshot"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: KawasakiCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}-refresh_snapshot"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.address)})

    @property
    def available(self) -> bool:
        return self.coordinator.available

    async def async_press(self) -> None:
        """Read once without changing the refresh interval."""
        result = await self.coordinator.async_refresh_snapshot()
        if result != "refreshed":
            raise HomeAssistantError(
                {
                    "busy": "A dashboard request is already in progress.",
                    "disconnected": "The bike is disconnected.",
                    "no_data": "The bike did not return a usable snapshot.",
                }[result]
            )


class KawasakiClockButton(CoordinatorEntity[KawasakiCoordinator], ButtonEntity):
    """Request one clock sync and leave the readback result on the status sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-sync-outline"

    def __init__(self, coordinator: KawasakiCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_name, key = {
            CLOCK_TEST: ("Test clock sync", "test_sync_clock"),
            CLOCK_BLE4_TEST: ("Test BLE4 clock sync", "test_ble4_clock"),
        }.get(coordinator.clock_mode, ("Sync clock", "sync_clock"))
        self._attr_unique_id = f"{coordinator.address}-{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.address)})

    @property
    def available(self) -> bool:
        if self.coordinator.clock_mode == CLOCK_BLE4_TEST:
            data = self.coordinator.data
            return bool(
                self.coordinator.available
                and data.get("ble4_profile") in CLOCK_MODELS
                and data.get("meter_id")
            )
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
                "check_settings": "The meter reported different settings. Check the dashboard and logging rates.",
                "unexpected_settings": "The meter settings could not be preserved. No clock update sent.",
                "check_shift_lamp": "The returned shift-lamp setting changed. Check the dashboard.",
                "unknown_shift_lamp": "The bike did not report its shift-lamp setting. No clock update sent.",
                "read_failed": "The bike did not return current settings. No clock update sent.",
                "read_timeout": "Timed out reading current settings. No clock update sent.",
            }
            raise HomeAssistantError(
                messages.get(result, f"Clock sync failed ({result.replace('_', ' ')}).")
            )
