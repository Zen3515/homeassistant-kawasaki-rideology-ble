"""Load per-model BLE configs."""

from __future__ import annotations

import json
import logging
from importlib import resources
from typing import Any

from homeassistant.core import HomeAssistant

from .ble4 import MODEL_PROFILES
from .capabilities import OPTIONAL_FIELDS, derive_ble5_telemetry_settings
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


def restore_capabilities(config: dict, cached: dict) -> None:
    """Restore entities for an offline auto-detected bike. Never authorize writes from cache."""
    flags = cached.get("info_config_flags")
    if not config.get("auto_detect") or not flags:
        return
    settings, supported = derive_ble5_telemetry_settings(flags)
    for key in cached.get("optional_fields", []):
        if key in OPTIONAL_FIELDS:
            supported[key] = True
    config.update(settings, supported_fields=supported)
    for key in (
        "info_config_flags",
        "common_service_config_flags",
        "tuning_config_flags",
    ):
        if key in cached:
            config[key] = cached[key]


async def async_load_model_config(hass: HomeAssistant, model: str) -> dict[str, Any]:
    """Load the BLE config in the executor to avoid blocking the event loop."""
    _LOGGER.debug("Loading model config for %s in executor", model)
    return await hass.async_add_executor_job(load_model_config, model)
