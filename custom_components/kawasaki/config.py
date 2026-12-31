"""Load per-model BLE configs."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from importlib import resources
from typing import Any

from homeassistant.core import HomeAssistant

from .ble4 import MODEL_PROFILES
from .capabilities import (
    COMMON_SERVICE_CONFIG_LAYOUT,
    INFO_CONFIG_LAYOUT,
    OPTIONAL_FIELDS,
    TUNING_CONFIG_LAYOUT,
    VALIDITY_LAYOUT,
    derive_ble5_telemetry_settings,
)
from .const import MODEL_AUTO, MODEL_CONFIGS

_LOGGER = logging.getLogger(__name__)


def load_model_config(model: str) -> dict[str, Any]:
    """Load the BLE config for the selected model."""
    if model in MODEL_PROFILES:
        return {
            "ble4_model": model,
            "supported_fields": {},
            "pair_before_startup": True,
            "startup_delay_s": 1.0,
        }
    if model == MODEL_AUTO:
        return {
            "auto_detect": True,
            "supported_fields": {},
            "phone_model": "HomeAssistant",
            "pair_before_startup": True,
            "startup_delay_s": 1.0,
            "startup_retries": 3,
            "startup_retry_delay_s": 1.0,
            "startup_no_wait_frames": ["0x42"],
        }
    config_name = MODEL_CONFIGS.get(model)
    if not config_name:
        raise ValueError(f"Unsupported model: {model}")

    config_path = resources.files(__package__).joinpath("configs", config_name)
    with config_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    # Keep every transport option and flag group, with nested telemetry overrides.
    telemetry = data.pop("ble5_telemetry", {})
    return {**data, **telemetry}


# Validate persisted values against the same bit widths as live packets.
_FLAG_LIMITS = {
    group: {key: mask >> shift for key, _, mask, shift in layout}
    for group, layout in (
        ("info_config_flags", INFO_CONFIG_LAYOUT),
        ("common_service_config_flags", COMMON_SERVICE_CONFIG_LAYOUT),
        ("tuning_config_flags", TUNING_CONFIG_LAYOUT),
    )
}
_FLAG_LIMITS["info_config_flags"].update(
    {f"flag_{key}": 1 for key, *_ in VALIDITY_LAYOUT}
)


def restore_capabilities(config: dict, cached: object) -> None:
    """Restore known readings from a partial cache, never clock authorization."""
    if not config.get("auto_detect") or not isinstance(cached, Mapping):
        return
    groups = {}
    for group, limits in _FLAG_LIMITS.items():
        raw = cached.get(group)
        if not isinstance(raw, Mapping):
            continue
        flags = {
            key: value
            for key, maximum in limits.items()
            if type(value := raw.get(key)) is int and 0 <= value <= maximum
        }
        if flags:
            groups[group] = flags
    if "info_config_flags" not in groups:
        return
    settings, supported = derive_ble5_telemetry_settings(groups["info_config_flags"])
    optional = cached.get("optional_fields")
    if isinstance(optional, (list, tuple)):
        for key in optional:
            if isinstance(key, str) and key in OPTIONAL_FIELDS:
                supported[key] = True
    config.update(settings, **groups, supported_fields=supported)


async def async_load_model_config(hass: HomeAssistant, model: str) -> dict[str, Any]:
    """Load the BLE config in the executor to avoid blocking the event loop."""
    _LOGGER.debug("Loading model config for %s in executor", model)
    return await hass.async_add_executor_job(load_model_config, model)
