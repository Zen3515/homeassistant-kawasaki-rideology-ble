"""Raw traction battery flags. Disabled until verified against a real meter."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ble4 import BATTERY_FLAGS_BY_KEY, MODEL_HYBRID
from .const import DOMAIN, MODEL_AUTO
from .coordinator import KawasakiCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Expose only observed flags and keep the raw polarity explicit."""
    coordinator: KawasakiCoordinator = entry.runtime_data
    if coordinator.model not in (MODEL_AUTO, MODEL_HYBRID):
        return
    created: set[str] = set()

    @callback
    def discover() -> None:
        if len(created) == len(BATTERY_FLAGS_BY_KEY):
            return
        entities = []
        for key in BATTERY_FLAGS_BY_KEY:
            if key not in created and coordinator.supported.get(key):
                entities.append(BatteryFlag(coordinator, key))
                created.add(key)
        if entities:
            async_add_entities(entities)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))


class BatteryFlag(CoordinatorEntity[KawasakiCoordinator], BinarySensorEntity):
    """True means the raw bit is set, without inferring a diagnosis."""

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: KawasakiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{coordinator.address}-{key}"
        self._attr_name = "BMS " + key[4:].replace("_", " ") + " bit"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.address)})

    @property
    def available(self) -> bool:
        return (
            self.coordinator.available
            and bool(self.coordinator.supported.get(self._key))
            and self._key not in self.coordinator.expired_fields
        )

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get(self._key)
