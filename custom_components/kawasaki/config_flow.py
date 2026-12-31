"""Config flow for Kawasaki BLE integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_current_scanners,
    async_discovered_service_info,
    async_scanner_by_source,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS

from .ble4 import CLOCK_MODELS, MODEL_PROFILES, PROFILES
from .const import (
    CLOCK_BLE4_TEST,
    CLOCK_OFF,
    CLOCK_OPTIONS,
    CLOCK_TEST,
    CONF_BATTERY_INTERVAL,
    CONF_CAPABILITIES,
    CONF_CLOCK_SYNC,
    CONF_MODEL,
    CONF_PREFERRED_PROXY_SOURCE,
    DOMAIN,
    MODEL_AUTO,
    MODEL_NAMES,
    MODEL_Z500,
    NAME_PREFIXES,
)
from .kawi_ble5_client import SERVICE_UUID

AUTO_PROXY_SOURCE = "__auto__"
AUTO_PROXY_LABEL = "Automatic (any available proxy)"


class KawasakiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Kawasaki BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, str] = {}
        self._suggested_models: dict[str, str] = {}
        self._address: str | None = None
        self._name: str | None = None
        self._preferred_proxy_source: str | None = None

    @staticmethod
    def _matches_name(name: str | None) -> bool:
        if not name:
            return False
        lower = name.lower()
        return any(lower.startswith(prefix.lower()) for prefix in NAME_PREFIXES)

    def _match_device(self, info: BluetoothServiceInfoBleak, name: str | None) -> bool:
        """Keep the ER500F preset for known Z500s and detect other meters on connect."""
        services = {uuid.lower() for uuid in info.service_uuids}
        if not services.isdisjoint(PROFILES):
            model = MODEL_AUTO
        elif (name or "").casefold() in ("kawasaki-er500f", "kawasaki-z500"):
            model = MODEL_Z500
        elif SERVICE_UUID in services or self._matches_name(name):
            model = MODEL_AUTO
        else:
            return False
        self._suggested_models[info.address] = model
        return True

    @staticmethod
    def _proxy_choice_label(source: str, scanner_name: str | None) -> str:
        if scanner_name and scanner_name != source:
            return f"{scanner_name} ({source})"
        return source

    def _proxy_choices(
        self, address: str, current_source: str | None = None
    ) -> dict[str, str]:
        del address
        choices = {AUTO_PROXY_SOURCE: AUTO_PROXY_LABEL}
        by_source: dict[str, str] = {}

        for scanner in async_current_scanners(self.hass):
            if not getattr(scanner, "connectable", False):
                continue
            source = scanner.source
            if source in by_source:
                continue
            by_source[source] = self._proxy_choice_label(
                source, getattr(scanner, "name", None)
            )

        if current_source and current_source not in by_source:
            scanner = async_scanner_by_source(self.hass, current_source)
            by_source[current_source] = (
                f"{self._proxy_choice_label(current_source, getattr(scanner, 'name', None) if scanner else None)}"
                " (saved)"
            )

        for source, label in sorted(
            by_source.items(), key=lambda item: item[1].lower()
        ):
            choices[source] = label

        return choices

    def _model_schema(
        self,
        *,
        address: str,
        model: str | None = None,
        clock_sync: str = CLOCK_OFF,
        battery_interval: int = 0,
        preferred_proxy_source: str | None = None,
    ) -> vol.Schema:
        proxy_choices = self._proxy_choices(address, preferred_proxy_source)
        return vol.Schema(
            {
                vol.Required(
                    CONF_MODEL,
                    default=model or next(iter(MODEL_NAMES)),
                ): vol.In(MODEL_NAMES),
                vol.Required(
                    CONF_PREFERRED_PROXY_SOURCE,
                    default=preferred_proxy_source or AUTO_PROXY_SOURCE,
                ): vol.In(proxy_choices),
                vol.Required(CONF_CLOCK_SYNC, default=clock_sync): vol.In(
                    CLOCK_OPTIONS
                ),
                vol.Required(
                    CONF_BATTERY_INTERVAL, default=str(battery_interval)
                ): vol.In(
                    {
                        "0": "Off",
                        "30": "30 seconds",
                        "60": "1 minute",
                        "300": "5 minutes",
                    }
                ),
            }
        )

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle the bluetooth discovery step."""
        name = discovery_info.name or discovery_info.device.name
        if not self._match_device(discovery_info, name):
            return self.async_abort(reason="not_supported")

        self._discovery_info = discovery_info
        self._address = discovery_info.address
        self._name = name or discovery_info.address
        # A passive scanner can discover the bike but cannot host a GATT session.
        self._preferred_proxy_source = (
            discovery_info.source
            if getattr(discovery_info, "connectable", False)
            else None
        )
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm discovery."""
        if user_input is not None:
            return await self.async_step_model()

        name = self._name or "Kawasaki"
        self.context["title_placeholders"] = {"name": name}
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": name},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the user step to pick discovered device."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._address = address
            self._name = self._discovered_devices.get(address, address)
            self._preferred_proxy_source = None
            return await self.async_step_model()

        current_addresses = self._async_current_ids(include_ignore=False)
        for discovery_info in async_discovered_service_info(self.hass, False):
            address = discovery_info.address
            if address in current_addresses or address in self._discovered_devices:
                continue
            name = discovery_info.name or discovery_info.device.name
            if not self._match_device(discovery_info, name):
                continue
            self._discovered_devices[address] = name or address

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(self._discovered_devices)}
            ),
        )

    async def async_step_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the model and optional preferred proxy."""
        address = self._address
        if address is None:
            return self.async_abort(reason="no_devices_found")

        errors = self._validate_options(user_input)
        if user_input is not None and not errors:
            model = user_input[CONF_MODEL]
            preferred_proxy_source = user_input[CONF_PREFERRED_PROXY_SOURCE]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            name = self._name or MODEL_NAMES.get(model, model)
            data: dict[str, Any] = {
                CONF_ADDRESS: address,
                CONF_MODEL: model,
                CONF_CLOCK_SYNC: user_input.get(CONF_CLOCK_SYNC, CLOCK_OFF),
                CONF_BATTERY_INTERVAL: int(user_input.get(CONF_BATTERY_INTERVAL, 0)),
            }
            if preferred_proxy_source != AUTO_PROXY_SOURCE:
                data[CONF_PREFERRED_PROXY_SOURCE] = preferred_proxy_source
            return self.async_create_entry(title=name, data=data)

        return self.async_show_form(
            step_id="model",
            errors=errors,
            data_schema=self._model_schema(
                address=address,
                preferred_proxy_source=self._preferred_proxy_source,
                model=self._suggested_models.get(address, MODEL_AUTO),
            ),
        )

    @staticmethod
    def _validate_options(user_input: dict[str, Any] | None) -> dict[str, str]:
        if (
            user_input
            and user_input.get(CONF_CLOCK_SYNC) == CLOCK_TEST
            and user_input[CONF_MODEL] != MODEL_Z500
        ):
            return {CONF_CLOCK_SYNC: "test_requires_z500"}
        if user_input and user_input.get(CONF_CLOCK_SYNC) == CLOCK_BLE4_TEST:
            if user_input[CONF_MODEL] not in CLOCK_MODELS | {MODEL_AUTO}:
                return {CONF_CLOCK_SYNC: "ble4_test_requires_meter"}
            return {}
        if (
            user_input
            and user_input[CONF_MODEL] in MODEL_PROFILES
            and user_input.get(CONF_CLOCK_SYNC, CLOCK_OFF) != CLOCK_OFF
        ):
            return {CONF_CLOCK_SYNC: "ble4_clock_unsupported"}
        return {}

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration for model/proxy selection."""
        entry = self._get_reconfigure_entry()
        address = entry.unique_id or entry.data.get(CONF_ADDRESS)
        if address is None:
            return self.async_abort(reason="no_devices_found")

        current_proxy_source = entry.data.get(CONF_PREFERRED_PROXY_SOURCE)
        errors = self._validate_options(user_input)
        if user_input is not None and not errors:
            updated_data: dict[str, Any] = {
                **entry.data,
                CONF_MODEL: user_input[CONF_MODEL],
                CONF_CLOCK_SYNC: user_input.get(CONF_CLOCK_SYNC, CLOCK_OFF),
                CONF_BATTERY_INTERVAL: int(user_input.get(CONF_BATTERY_INTERVAL, 0)),
            }
            if entry.data.get(CONF_MODEL) != user_input[CONF_MODEL]:
                updated_data.pop(CONF_CAPABILITIES, None)
            preferred_proxy_source = user_input[CONF_PREFERRED_PROXY_SOURCE]
            if preferred_proxy_source == AUTO_PROXY_SOURCE:
                updated_data.pop(CONF_PREFERRED_PROXY_SOURCE, None)
            else:
                updated_data[CONF_PREFERRED_PROXY_SOURCE] = preferred_proxy_source
            return self.async_update_reload_and_abort(entry, data=updated_data)

        return self.async_show_form(
            step_id="reconfigure",
            errors=errors,
            data_schema=self._model_schema(
                address=address,
                model=entry.data.get(CONF_MODEL),
                clock_sync=entry.data.get(CONF_CLOCK_SYNC, CLOCK_OFF),
                battery_interval=entry.data.get(CONF_BATTERY_INTERVAL, 0),
                preferred_proxy_source=current_proxy_source,
            ),
            description_placeholders={"name": entry.title},
        )
