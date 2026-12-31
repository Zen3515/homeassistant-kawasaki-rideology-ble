"""Constants for the Kawasaki integration."""

from __future__ import annotations

DOMAIN = "kawasaki"
CONF_MODEL = "model"
CONF_PREFERRED_PROXY_SOURCE = "preferred_proxy_source"

CONF_CAPABILITIES = "ble5_capabilities"
CONF_BATTERY_INTERVAL = "battery_refresh_interval"
CONF_CLOCK_SYNC = "clock_sync"
CLOCK_OFF = "off"
CLOCK_MANUAL = "manual"
CLOCK_AUTO = "on_connect"
CLOCK_TEST = "z500_test"
CLOCK_OPTIONS = {
    CLOCK_OFF: "Off",
    CLOCK_MANUAL: "Manual (supported bikes)",
    CLOCK_AUTO: "On connection (supported bikes)",
    CLOCK_TEST: "Experimental Z500 test (manual only)",
}

MODEL_AUTO = "auto"
MODEL_Z500 = "z500"
MODEL_NAMES = {
    MODEL_Z500: "Z500 (ER500F)",
    MODEL_AUTO: "Auto detect (BLE5)",
}
MODEL_CONFIGS = {
    MODEL_Z500: "z500_er500f_config.json",
}

NAME_PREFIXES = ("Kawasaki-", "Kawasaki")
