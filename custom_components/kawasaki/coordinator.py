"""Coordinator for Kawasaki BLE streaming."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Coroutine
from datetime import date, datetime
from typing import Any

from bleak import BleakError
from bleak_retry_connector import close_stale_connections_by_address
from habluetooth import BluetoothScanningMode
from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_get_fallback_availability_interval,
    async_get_learned_advertising_interval,
    async_last_service_info,
    async_register_callback,
    async_scanner_devices_by_address,
)
from homeassistant.components.bluetooth.match import BluetoothCallbackMatcher
from homeassistant.components.bluetooth.models import (
    BluetoothChange,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.core import callback as hass_callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .ble4 import carries_telemetry as ble4_carries_telemetry
from .capabilities import OPTIONAL_FIELDS, SERVICE_KEYS, riding_settings
from .clock_sync import async_sync_clock
from .config import restore_capabilities
from .const import (
    CLOCK_AUTO,
    CLOCK_BLE4_TEST,
    CLOCK_MANUAL,
    CLOCK_OFF,
    CLOCK_TEST,
    CONF_BATTERY_INTERVAL,
    CONF_CAPABILITIES,
    CONF_CLOCK_SYNC,
    DOMAIN,
    MODEL_AUTO,
    MODEL_Z500,
)
from .kawi_ble5_client import (
    CONFIG_FRAMES,
    FRAME_COMMON_SERVICE,
    FRAME_GENERAL_SETTING_CAPABILITY,
    FRAME_MC_INFO,
    FRAME_MC_INFO_CONFIG,
    FRAME_RIDING_LOG_EXT,
    FRAME_RIDING_LOG_HIGH,
    FRAME_RIDING_LOG_MID,
    FRAME_SERVICE_INDICATOR,
    FRAME_VEHICLE_SETTING_CONFIG,
    FRAME_VEHICLE_SETTINGS,
    KawiBle5Client,
)

_LOGGER = logging.getLogger(__name__)
RECONNECT_DELAY = 10.0
MONITOR_INTERVAL_S = 1.0
MIN_CONNECTABLE_FRESHNESS_S = 5.0
DEFAULT_CONNECTABLE_FRESHNESS_S = 20.0
MAX_CONNECTABLE_FRESHNESS_S = 60.0
STREAM_FRAMES = frozenset(
    {
        FRAME_MC_INFO,
        FRAME_RIDING_LOG_MID,
        FRAME_RIDING_LOG_EXT,
        FRAME_RIDING_LOG_HIGH,
    }
)
# Most telemetry keys match their capability flag. These use HA sensor names.
_SIGNAL_KEYS = {
    "engine_speed": "rpm",
    "wheel_speed": "wheel_kph",
    "gear_position": "gear",
    "throttle_position": "throttle",
    "fuel_injection": "status_fuel_injection",
    "acceleration": "accel_g",
    "lean_angle": "lean_deg",
    "engine_water_temperature": "water_temperature",
    "engine_oil_temperature": "oil_temperature",
}
METADATA = {
    FRAME_GENERAL_SETTING_CAPABILITY: "general_setting_capability",
    FRAME_MC_INFO_CONFIG: "mc_info_config",
    FRAME_COMMON_SERVICE: "common_service_config",
    FRAME_VEHICLE_SETTING_CONFIG: "vehicle_setting_config",
    FRAME_SERVICE_INDICATOR: "service_maintenance",
}


def _optional_permissions(frame_id: int, parsed: dict) -> dict[str, bool]:
    """Map live tuning and service flags to the readings they can revoke."""
    if frame_id == FRAME_VEHICLE_SETTING_CONFIG:
        return {
            "power_mode": parsed["power_supported"],
            "riding_mode": parsed["riding_mode_supported"],
            "ktrc": parsed["ktrc_supported"],
            "kqs": parsed["kqs_supported"],
        }
    permissions = {}
    for key in SERVICE_KEYS:
        prefix = "user_setting" if key == "rider_setting" else key
        capability = prefix if key == "rider_setting" else f"{prefix}_setting"
        enabled = (
            parsed[f"{capability}_capability_supported"]
            and parsed[f"{prefix}_notify_supported"]
        )
        permissions[f"{key}_notify"] = enabled
        permissions[f"{key}_distance"] = (
            enabled and parsed[f"{prefix}_distance_supported"]
        )
        permissions[f"{key}_date"] = enabled and all(
            parsed[f"{prefix}_{part}_supported"] for part in ("year", "month", "day")
        )
    return permissions


def _maintenance(parsed: dict) -> dict:
    """Turn individually gated BLE5 service components into HA entity values."""
    fields = {}
    for key in SERVICE_KEYS:
        if not parsed.get(f"{key}_supported"):
            continue
        for kind in ("distance", "notify"):
            fields[f"{key}_{kind}"] = parsed.get(f"{key}_{kind}")
        parts = [parsed.get(f"{key}_{kind}") for kind in ("year", "month", "day")]
        try:
            fields[f"{key}_date"] = date(*parts).isoformat()
        except (TypeError, ValueError):
            fields[f"{key}_date"] = None
    return fields


class KawasakiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Maintain a long-lived BLE connection and stream frames."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        address: str,
        model: str,
        config: dict,
        preferred_proxy_source: str | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=config_entry)
        self.address = address
        self.model = model
        self.config = config
        self.preferred_proxy_source = preferred_proxy_source
        self.data: dict[str, Any] = {}
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._client: KawiBle5Client | None = None
        self._available = False
        self._control_lock = asyncio.Lock()
        self.clock_mode = config.get(CONF_CLOCK_SYNC, CLOCK_OFF)
        self._battery_interval = int(config.get(CONF_BATTERY_INTERVAL, 0))
        self.device_metadata: dict[str, str] = {}
        self.last_telemetry: datetime | None = None
        self.frame_counts: Counter[int] = Counter()
        self._last_telemetry_monotonic = 0.0
        self._missed_probes = 0
        self.expired_fields: set[str] = set()
        self._live_updates: dict[str, float] = {}
        self._snapshot_fields: dict[str, float] = {}
        self._last_mc_info = 0.0
        self._last_mid = 0.0
        self._session_start = 0.0
        self.supported = dict(config.get("supported_fields", {}))
        self._unavailable_logged = False
        self._connection_attempt = 0
        self._frame_count = 0
        self._received_frame_count = 0
        self._last_frame_monotonic = 0.0
        self._last_mc_info_probe_monotonic = 0.0
        self._mc_info_probe_on_stale = bool(
            self.config.get("mc_info_probe_on_stale", True)
        )
        self._mc_info_stale_after_s = max(
            1.0, float(self.config.get("mc_info_stale_after_s", 20.0))
        )
        self._mc_info_probe_interval_s = max(
            1.0, float(self.config.get("mc_info_probe_interval_s", 20.0))
        )
        self._preferred_proxy_unavailable_logged = False
        self._bluetooth_unsub: CALLBACK_TYPE | None = None
        self._last_service_info_by_source: dict[str, BluetoothServiceInfoBleak] = {}

    @property
    def available(self) -> bool:
        """Return True if the device is available."""
        return self._available

    @property
    def connection_health(self) -> str:
        """Report transport health separately from the age of each reading."""
        if not self.available:
            return "disconnected"
        if self._missed_probes:
            return "recovering"
        return "connected" if self._last_telemetry_monotonic else "waiting"

    def session_statistics(self) -> dict[str, Any]:
        """Summarize the session without identifiers, payloads or absolute times."""
        client = self._client
        last = self._last_telemetry_monotonic
        return {
            "connection_health": self.connection_health,
            "connection_attempts": self._connection_attempt,
            "missed_probes": self._missed_probes,
            "last_telemetry_age_s": max(0, int(time.monotonic() - last))
            if last
            else None,
            "snapshot_interval_s": self._battery_interval,
            "expired_field_count": len(self.expired_fields),
            "stale_after_s": self._mc_info_stale_after_s,
            "frame_counts": {
                f"0x{k:02X}": v for k, v in sorted(self.frame_counts.items())
            },
            "optional_startup_timeouts": [
                f"0x{k:02X}" for k in sorted(client.optional_timeouts)
            ]
            if client
            else [],
        }

    @hass_callback
    def _async_track_connectable_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Track the last time each scanner source saw this bike."""
        if not service_info.connectable:
            return
        previous = self._last_service_info_by_source.get(service_info.source)
        if previous is not None and previous.time > service_info.time:
            return
        self._last_service_info_by_source[service_info.source] = service_info
        if self.preferred_proxy_source == service_info.source:
            self._preferred_proxy_unavailable_logged = False

    def _connectable_freshness_window_s(self) -> float:
        """Return how old a connectable advertisement may be before it is ignored."""
        configured = self.config.get("connectable_freshness_s")
        if configured is not None:
            with contextlib.suppress(TypeError, ValueError):
                return min(
                    MAX_CONNECTABLE_FRESHNESS_S,
                    max(MIN_CONNECTABLE_FRESHNESS_S, float(configured)),
                )

        learned_interval = async_get_learned_advertising_interval(
            self.hass, self.address
        )
        if isinstance(learned_interval, (int, float)) and learned_interval > 0:
            return min(
                MAX_CONNECTABLE_FRESHNESS_S,
                max(DEFAULT_CONNECTABLE_FRESHNESS_S, learned_interval * 3.0),
            )

        fallback_interval = async_get_fallback_availability_interval(
            self.hass, self.address
        )
        if isinstance(fallback_interval, (int, float)) and fallback_interval > 0:
            return min(
                MAX_CONNECTABLE_FRESHNESS_S,
                max(DEFAULT_CONNECTABLE_FRESHNESS_S, fallback_interval / 2.0),
            )

        return DEFAULT_CONNECTABLE_FRESHNESS_S

    def _last_seen_age_s(self, source: str | None = None) -> float | None:
        """Use HA's current connectable history, including identical advertisements."""
        # HA updates its history even when it suppresses a duplicate callback.
        # A sighting through another source must not update a pinned proxy's age.
        latest = async_last_service_info(self.hass, self.address, connectable=True)
        if (
            latest is not None
            and latest.connectable
            and (source is None or latest.source == source)
        ):
            source = latest.source
            last_seen = latest.time
        else:
            last_seen = None
        cached = self._last_service_info_by_source
        if source is not None:
            if (info := cached.get(source)) and (
                last_seen is None or info.time > last_seen
            ):
                last_seen = info.time
        elif cached:
            last_seen = max(info.time for info in cached.values())
        if last_seen is None:
            return None
        return max(0.0, time.monotonic() - last_seen)

    def _set_available(
        self,
        available: bool,
        *,
        reason: str | None = None,
    ) -> None:
        """Update availability and log state transitions once."""
        if available == self._available:
            return

        self._available = available
        self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
        if available:
            if self._unavailable_logged:
                _LOGGER.info("Device is back online: %s", self.address)
                self._unavailable_logged = False
            else:
                _LOGGER.info("Connected to %s", self.address)
            return

        if self._unavailable_logged:
            return
        if reason:
            _LOGGER.info("Device is unavailable: %s (%s)", self.address, reason)
        else:
            _LOGGER.info("Device is unavailable: %s", self.address)
        self._unavailable_logged = True

    def _async_resolve_ble_device(self) -> tuple[Any | None, str | None]:
        """Resolve the BLE device, honoring a configured proxy source."""
        if not self.preferred_proxy_source:
            ble_device = async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if not ble_device:
                return None, "no connectable device found"

            age_s = self._last_seen_age_s()
            freshness_window_s = self._connectable_freshness_window_s()
            if age_s is not None and age_s > freshness_window_s:
                _LOGGER.debug(
                    "Skipping connect for %s because the last advertisement is stale: age=%.1fs threshold=%.1fs",
                    self.address,
                    age_s,
                    freshness_window_s,
                )
                return (
                    None,
                    f"last advertisement is stale ({age_s:.1f}s > {freshness_window_s:.1f}s)",
                )
            return ble_device, None

        freshness_window_s = self._connectable_freshness_window_s()
        latest_service_info = async_last_service_info(
            self.hass, self.address, connectable=True
        )
        tracked_service_info = self._last_service_info_by_source.get(
            self.preferred_proxy_source
        )

        preferred_candidates: list[tuple[str, BluetoothServiceInfoBleak]] = []
        if (
            latest_service_info is not None
            and latest_service_info.connectable
            and latest_service_info.source == self.preferred_proxy_source
        ):
            preferred_candidates.append(("latest HA service info", latest_service_info))
        if tracked_service_info is not None:
            preferred_candidates.append(
                ("live advertisement cache", tracked_service_info)
            )

        freshest_candidate: tuple[str, BluetoothServiceInfoBleak] | None = None
        for origin, service_info in preferred_candidates:
            ble_device = service_info.device
            if ble_device is None:
                continue
            if (
                freshest_candidate is None
                or service_info.time > freshest_candidate[1].time
            ):
                freshest_candidate = (origin, service_info)

        stale_preferred_reason: str | None = None
        if freshest_candidate is not None:
            origin, service_info = freshest_candidate
            ble_device = service_info.device
            assert ble_device is not None
            age_s = max(0.0, time.monotonic() - service_info.time)
            if age_s > freshness_window_s:
                _LOGGER.debug(
                    "Skipping connect for %s via preferred proxy %s because the last advertisement is stale: age=%.1fs threshold=%.1fs origin=%s",
                    self.address,
                    self.preferred_proxy_source,
                    age_s,
                    freshness_window_s,
                    origin,
                )
                stale_preferred_reason = (
                    f"preferred proxy {self.preferred_proxy_source} last seen {age_s:.1f}s ago "
                    f"exceeds freshness window {freshness_window_s:.1f}s"
                )
            else:
                self._preferred_proxy_unavailable_logged = False
                if origin == "latest HA service info":
                    _LOGGER.debug(
                        "Using preferred proxy source %s (%s) for %s from latest HA service info (connectable=%s)",
                        service_info.source,
                        service_info.name,
                        self.address,
                        service_info.connectable,
                    )
                else:
                    _LOGGER.debug(
                        "Using preferred proxy source %s (%s) for %s from live advertisement cache (connectable=%s)",
                        service_info.source,
                        service_info.name,
                        self.address,
                        service_info.connectable,
                    )
                return ble_device, None

        if stale_preferred_reason is not None:
            _LOGGER.debug(
                "Preferred proxy %s has a stale cached sighting for %s; checking fresh connectable lookup before giving up",
                self.preferred_proxy_source,
                self.address,
            )

        scanner_devices = async_scanner_devices_by_address(
            self.hass, self.address, connectable=True
        )
        for scanner_device in scanner_devices:
            scanner = scanner_device.scanner
            if scanner.source != self.preferred_proxy_source:
                continue
            ble_device = scanner_device.ble_device
            if ble_device is None:
                return (
                    None,
                    f"preferred proxy {self.preferred_proxy_source} has no connectable device",
                )

            self._preferred_proxy_unavailable_logged = False
            age_s = self._last_seen_age_s(source=scanner.source)
            if age_s is not None and age_s > freshness_window_s:
                _LOGGER.debug(
                    "Using preferred proxy source %s (%s) for %s from connectable lookup despite stale cached age=%.1fs threshold=%.1fs",
                    scanner.source,
                    getattr(scanner, "name", scanner.source),
                    self.address,
                    age_s,
                    freshness_window_s,
                )
            else:
                _LOGGER.debug(
                    "Using preferred proxy source %s (%s) for %s from connectable lookup",
                    scanner.source,
                    getattr(scanner, "name", scanner.source),
                    self.address,
                )
            return ble_device, None

        if stale_preferred_reason is not None:
            return None, stale_preferred_reason

        if not self._preferred_proxy_unavailable_logged:
            available_sources = (
                ", ".join(
                    f"{getattr(scanner_device.scanner, 'name', scanner_device.scanner.source)} [{scanner_device.scanner.source}]"
                    for scanner_device in scanner_devices
                )
                or "none"
            )
            _LOGGER.debug(
                "Preferred proxy source %s is not currently available for %s; available sources=%s",
                self.preferred_proxy_source,
                self.address,
                available_sources,
            )
            self._preferred_proxy_unavailable_logged = True
        return None, f"preferred proxy {self.preferred_proxy_source} not available"

    async def async_start(self) -> None:
        """Start the background BLE task."""
        if self._task and not self._task.done():
            _LOGGER.debug("Background task already running for %s", self.address)
            return
        _LOGGER.debug("Starting background BLE task for %s", self.address)
        self._stop_event.clear()
        self._task = self.hass.async_create_background_task(
            self._run(), f"{DOMAIN}_{self.address}", eager_start=False
        )

    @hass_callback
    def _unregister_scanner(self) -> None:
        """Release the scanner once on either unload or HA shutdown."""
        if self._bluetooth_unsub is not None:
            unsubscribe = self._bluetooth_unsub
            self._bluetooth_unsub = None
            try:
                unsubscribe()
            except (KeyError, ValueError, RuntimeError, BleakError, OSError) as exc:
                # The Bluetooth manager may already have removed our listener.
                _LOGGER.debug("Bluetooth callback already unavailable: %s", exc)

    async def async_stop(self) -> None:
        """Stop the background BLE task."""
        _LOGGER.debug("Stopping background BLE task for %s", self.address)
        self._stop_event.set()
        self._unregister_scanner()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        _LOGGER.debug("Stopped background BLE task for %s", self.address)

    @hass_callback
    def _handle_frame(self, frame_id: int, parsed: dict | None, raw: bytes) -> None:
        """Merge notifications on the HA loop, including back-to-back proxy bursts."""
        # A BLE4 timeout may clear entities. Only real packets reset the watchdog.
        if raw:
            self.frame_counts[frame_id] += 1
            self._received_frame_count += 1
            self._last_frame_monotonic = time.monotonic()
        if not parsed:
            if (
                frame_id == FRAME_GENERAL_SETTING_CAPABILITY
                and "general_setting_capability" in self.data
            ):
                data = self.data.copy()
                del data["general_setting_capability"]
                self.async_set_updated_data(data)
                if self.available:
                    self._save_capabilities()
            return
        changes = {}
        support_changed = False
        ble4 = self._client.ble4 if self._client else None
        if ble4:
            if raw:
                self._frame_count += 1
            for key, value in parsed.items():
                if value is not None and not self.supported.get(key):
                    self.supported[key] = True
                    support_changed = True
                if self.supported.get(key):
                    changes[key] = value
        elif frame_id in STREAM_FRAMES or frame_id == FRAME_VEHICLE_SETTINGS:
            if frame_id == FRAME_VEHICLE_SETTINGS:
                if (
                    not self._client
                    or not self._client.last_tuning_config_flags
                    or len(raw) < 20
                ):
                    return
                parsed = riding_settings(parsed, self._client.last_tuning_config_flags)
            self._frame_count += 1
            if self.model == MODEL_AUTO:
                for key in OPTIONAL_FIELDS:
                    if parsed.get(key) is not None and not self.supported.get(key):
                        self.supported[key] = True
                        support_changed = True
            changes = {k: v for k, v in parsed.items() if self.supported.get(k)}
        elif frame_id in METADATA:
            if parsed.get("error"):
                return
            if frame_id in (FRAME_VEHICLE_SETTING_CONFIG, FRAME_COMMON_SERVICE):
                # Only a real reading creates an optional entity. A later
                # capability can withdraw it before another reading arrives.
                for key, allowed in _optional_permissions(frame_id, parsed).items():
                    if not allowed and self.supported.get(key):
                        self.supported[key] = False
                        support_changed = True
                if frame_id == FRAME_VEHICLE_SETTING_CONFIG:
                    previous = self.data.get("vehicle_setting_config", {})
                    if (
                        previous.get("riding_mode") != parsed["riding_mode"]
                        and self.data.get("riding_mode") is not None
                    ):
                        changes["riding_mode"] = None
            if frame_id == FRAME_MC_INFO_CONFIG and self._client:
                # A capability can change scale or validity without changing
                # entity support. Drop only readings decoded under the old rules.
                previous = self.data.get(
                    "mc_info_config", self.config.get("info_config_flags", {})
                )
                for flag, value in (self._client.last_info_config_flags or {}).items():
                    if previous.get(flag) == value:
                        continue
                    signal = flag.removeprefix("flag_")
                    key = _SIGNAL_KEYS.get(signal, signal)
                    if self.data.get(key) is not None:
                        changes[key] = None
                        self._live_updates.pop(key, None)
                        self._snapshot_fields.pop(key, None)
                fields = self._client.config["supported_fields"].copy()
                if self.model == MODEL_AUTO:
                    for key in OPTIONAL_FIELDS:
                        if key in fields or self.supported.get(key):
                            fields[key] = self.supported.get(key, False)
                support_changed = fields != self.supported
                self.supported = fields
            if (
                frame_id == FRAME_SERVICE_INDICATOR
                and self._client
                and self._client.last_common_service_config_flags
            ):
                for key, value in _maintenance(parsed).items():
                    if value is not None and not self.supported.get(key):
                        self.supported[key] = True
                        support_changed = True
                    if self.supported.get(key):
                        changes[key] = value
            changes[METADATA[frame_id]] = {
                k: v
                for k, v in parsed.items()
                if k not in ("frame", "payload_len", "sequence", "related_command")
            }
            if (
                frame_id == FRAME_COMMON_SERVICE
                and self.data.get("service_maintenance")
                and self.data.get("common_service_config")
                != changes["common_service_config"]
            ):
                changes["service_maintenance"] = {}
        # An invalid reading can transition between unknown and unavailable
        # without changing its underlying None value.
        availability_changed = (
            not self.expired_fields.isdisjoint(changes)
            if raw
            else not self.expired_fields.issuperset(changes)
        )
        recovered = self._track_telemetry(
            frame_id, changes, ble4=bool(ble4), received=bool(raw)
        )
        if support_changed:
            changes["supported_fields"] = self.supported.copy()
            for key in self.data:
                if key in self.supported and not self.supported[key]:
                    changes[key] = None
        if (
            self.available
            and not ble4
            and (support_changed or frame_id in CONFIG_FRAMES)
        ):
            self._save_capabilities()
        if changes and any(self.data.get(k) != v for k, v in changes.items()):
            self.async_set_updated_data({**self.data, **changes})
        elif recovered or availability_changed:
            self.async_update_listeners()

    def _track_telemetry(
        self, frame_id: int, changes: dict, *, ble4: bool, received: bool
    ) -> bool:
        """Record per-field freshness even when readings have identical values."""
        if not received:
            # Timeout callbacks carry cleared fields only, never new observations.
            self.expired_fields.update(changes)
            for key in changes:
                self._live_updates.pop(key, None)
            return False

        self.expired_fields.difference_update(changes)
        if ble4:
            if not ble4_carries_telemetry(frame_id, changes):
                return False
        elif frame_id not in STREAM_FRAMES:
            return False

        now = self._last_frame_monotonic
        for key, value in changes.items():
            if ble4:
                # Primary 0x11 can release early pack snapshots. Only stream
                # 0x11 (without the pack count) carries live powertrain data.
                live = (
                    frame_id in (0x01, 0x23, 0x31)
                    or (frame_id == 0x11 and "ev_packs_in_use" not in changes)
                    or (frame_id == 0x04 and key != "meter_battery12V")
                )
            else:
                # Longer 0x45 riding logs also carry a partial 0x41 snapshot.
                live = frame_id != FRAME_MC_INFO and key not in (
                    "odometer",
                    "fuel_gauge",
                    "average_fuel_mileage",
                    "meter_battery12V",
                )
                if not live and value is not None:
                    self._snapshot_fields[key] = now
                else:
                    self._snapshot_fields.pop(key, None)
            if live and value is not None:
                self._live_updates[key] = now
            else:
                self._live_updates.pop(key, None)

        if not any(value is not None for value in changes.values()):
            return False
        recovered = bool(self._missed_probes)
        self._missed_probes = 0
        self._last_telemetry_monotonic = now
        self.last_telemetry = dt_util.utcnow()
        # Avoid recording a new timestamp for every packet in a riding log.
        shown = self.data.get("last_telemetry")
        if not shown or (self.last_telemetry - shown).total_seconds() >= 30:
            changes["last_telemetry"] = self.last_telemetry
        if not ble4 and frame_id == FRAME_MC_INFO:
            self._last_mc_info = now
        if not ble4 and frame_id == FRAME_RIDING_LOG_MID:
            self._last_mid = now
        return recovered

    def _save_capabilities(self) -> None:
        """Save a validated profile only when it changes, excluding identifiers."""
        entry = self.config_entry
        client = self._client
        if (
            self.model != MODEL_AUTO
            or not entry
            or not client
            or not client.last_info_config_flags
        ):
            return
        profile = {
            "info_config_flags": client.last_info_config_flags,
            "tuning_config_flags": client.last_tuning_config_flags or {},
            "common_service_config_flags": client.last_common_service_config_flags
            or {},
            "general_setting_capability": client.last_general_setting_capability or {},
            "optional_fields": sorted(
                k for k in OPTIONAL_FIELDS if self.supported.get(k)
            ),
        }
        if entry.data.get(CONF_CAPABILITIES) != profile:
            # A reconnect constructs a fresh client before HA reloads the entry.
            # Keep the in-memory decoding rules in sync with the persisted copy.
            restore_capabilities(self.config, profile)
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_CAPABILITIES: profile}
            )

    def _parked(self) -> bool:
        """Require fresh, stationary telemetry before the experimental Z500 write."""
        return bool(
            self._client
            and self._client.stationary_mid
            and self._last_mid
            and time.monotonic() - self._last_mid < 2
            and all(self.data.get(k) == 0 for k in ("wheel_kph", "rpm", "gear"))
        )

    async def async_sync_clock(self) -> str:
        """Serialize clock exchanges with periodic snapshot requests."""
        client = self._client
        if self.clock_mode not in (
            CLOCK_MANUAL,
            CLOCK_AUTO,
            CLOCK_TEST,
            CLOCK_BLE4_TEST,
        ):
            return "disabled"
        if not self.available or not client or not client.connected:
            return "disconnected"
        if bool(client.ble4) != (self.clock_mode == CLOCK_BLE4_TEST):
            return "unsupported"
        if self._control_lock.locked():
            return "busy"
        async with self._control_lock:
            self.async_set_updated_data({**self.data, "clock_sync_status": "checking"})
            # Cancellation can arrive after the meter accepted a write.
            result = "unverified"
            try:
                if client.ble4:
                    result = await client.ble4.sync_clock(
                        client.async_send, dt_util.now
                    )
                else:
                    result = await async_sync_clock(
                        client,
                        dt_util.now,
                        z500_test=self.clock_mode == CLOCK_TEST
                        and self.model == MODEL_Z500,
                        parked=self._parked,
                    )
            except (OSError, BleakError, RuntimeError, ValueError) as exc:
                _LOGGER.warning("Clock sync could not be verified: %s", exc)
            finally:
                if self._client is client:
                    self.async_set_updated_data(
                        {**self.data, "clock_sync_status": result}
                    )
            return result

    def _expire_live_readings(self, now: float) -> None:
        """Expire each silent stream even if a different block keeps arriving."""
        changes = {}
        for key, updated in tuple(self._live_updates.items()):
            if now - updated >= self._mc_info_stale_after_s:
                del self._live_updates[key]
                self.expired_fields.add(key)
                changes[key] = None
        if (
            self.last_telemetry
            and now - self._last_telemetry_monotonic >= 1
            and self.data.get("last_telemetry") != self.last_telemetry
        ):
            changes["last_telemetry"] = self.last_telemetry
        if changes:
            self.async_set_updated_data({**self.data, **changes})

    def _probe_due(self, now: float) -> bool:
        """A failed manual read must never push back the next recovery probe."""
        reference = self._last_telemetry_monotonic or self._session_start
        last_probe = self._last_mc_info_probe_monotonic
        return bool(
            self._mc_info_probe_on_stale
            and reference
            and now - reference >= self._mc_info_stale_after_s
            and (not last_probe or now - last_probe >= self._mc_info_probe_interval_s)
        )

    async def _request_snapshot(
        self, client: KawiBle5Client, now: float, *, manual: bool = False
    ) -> bool:
        """Share the same reply checks for scheduled and manual refreshes."""
        probe = self._probe_due(now)
        before = self._last_telemetry_monotonic
        previous = self._snapshot_fields.copy()
        success = False
        try:
            success = await client.async_refresh_snapshot()
        except (BleakError, OSError, RuntimeError) as exc:
            _LOGGER.debug("Snapshot refresh failed: %s", exc)
        finally:
            # Also expire an interrupted read, without counting a cancellation
            # as a failed probe or clearing data from a newer connection.
            if not success and not client.ble4 and self._client is client:
                self._expire_missed_snapshot(previous)
        if client is not self._client:
            return False
        if probe or not manual or success:
            self._last_mc_info_probe_monotonic = now
        # An incoming stream during the request also proves the session is alive.
        if probe and self._last_telemetry_monotonic == before:
            self._missed_probes += 1
            self.async_update_listeners()
        return success

    def _expire_missed_snapshot(self, previous: dict[str, float]) -> None:
        """Keep readings updated independently during an unanswered BLE5 read."""
        expired = {
            k
            for k, stamp in previous.items()
            if self._snapshot_fields.get(k, stamp) == stamp
        }
        if expired:
            self.expired_fields.update(expired)
            for key in expired:
                self._snapshot_fields.pop(key, None)
            self.async_set_updated_data({**self.data, **dict.fromkeys(expired)})

    async def async_refresh_snapshot(self) -> str:
        """Read the dashboard once without changing settings or starting a session."""
        client = self._client
        if not self.available or not client or not client.connected:
            return "disconnected"
        if self._control_lock.locked():
            return "busy"
        async with self._control_lock:
            success = await self._request_snapshot(
                client, time.monotonic(), manual=True
            )
            return "refreshed" if success else "no_data"

    def _check_meter_identity(self, client: KawiBle5Client) -> None:
        """Handle a late identification after startup with a manual BLE4 profile."""
        session = client.ble4
        if not session:
            return
        if session.meter_rejected:
            self._set_available(False, reason="invalid or conflicting BLE4 meter")
            raise RuntimeError("Invalid or conflicting BLE4 meter")
        if session.meter_id and self.data.get("meter_id") != session.meter_id:
            self.device_metadata["model_id"] = session.meter_id
            self.async_set_updated_data({**self.data, "meter_id": session.meter_id})

    async def _monitor_request(
        self, client: KawiBle5Client, request: Coroutine[Any, Any, object]
    ) -> None:
        """Keep monitoring the bike while the connection loop awaits a slow proxy."""
        task = asyncio.create_task(request)
        try:
            while not task.done():
                done, _ = await asyncio.wait((task,), timeout=MONITOR_INTERVAL_S)
                if done:
                    break
                if not client.connected:
                    raise RuntimeError("Bike disconnected during dashboard request")
                self._check_meter_identity(client)
                self._expire_live_readings(time.monotonic())
            task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _async_check_snapshot(self, client: KawiBle5Client, now: float) -> None:
        """Probe silent sessions and refresh snapshots even while streaming."""
        self._check_meter_identity(client)
        self._expire_live_readings(now)
        if not client.connected:
            return
        last_probe = self._last_mc_info_probe_monotonic
        # The configured interval covers all dashboard data, including bikes
        # that expose mileage or fuel but no 12 V reading.
        due = (
            self._battery_interval > 0
            and now - max(self._last_mc_info, self._session_start, last_probe)
            >= self._battery_interval
        )
        if (
            self._missed_probes < 2
            and not self._control_lock.locked()
            and (self._probe_due(now) or due)
        ):
            async with self._control_lock:
                await self._monitor_request(client, self._request_snapshot(client, now))
        # Only the connection loop changes availability and tears down the
        # session. A late valid reply before this check can still recover it.
        if self._missed_probes >= 2:
            self._set_available(False, reason="telemetry stopped responding")
            raise RuntimeError("BLE telemetry stopped responding")

    def _create_client(self) -> KawiBle5Client | None:
        """Resolve the current scanner and bind notifications to this attempt."""
        ble_device, unavailable_reason = self._async_resolve_ble_device()
        if not ble_device:
            self._set_available(False, reason=unavailable_reason)
            _LOGGER.debug(
                "No connectable device for %s (%s)", self.address, unavailable_reason
            )
            return None

        _LOGGER.debug(
            "Found connectable device for %s with name %s",
            self.address,
            ble_device.name,
        )

        def handle_frame(
            frame_id: int,
            parsed: dict | None,
            raw: bytes,
            session: int = self._connection_attempt,
        ) -> None:
            if session == self._connection_attempt and self._client is not None:
                self._handle_frame(frame_id, parsed, raw)

        return KawiBle5Client(
            address=self.address,
            ble_device=ble_device,
            config=self.config,
            debug=bool(self.config.get("debug_frames", False)),
            log_1b=bool(self.config.get("log_1b", False)),
            on_frame=handle_frame,
        )

    def _reset_session(self) -> None:
        """Clear the previous stream before the first notification can arrive."""
        # A manual request may still be unwinding on the previous proxy.
        # Its lock and finalizers must not affect this connection.
        self._control_lock = asyncio.Lock()
        # Use the same baseline as the new client. A failed startup may have
        # changed the active sensor list without saving a new profile.
        self.supported = dict(self.config.get("supported_fields", {}))
        self.frame_counts.clear()
        self.expired_fields.clear()
        self._live_updates.clear()
        self._snapshot_fields.clear()
        self._missed_probes = 0
        self._last_telemetry_monotonic = 0.0
        self._frame_count = 0
        self._received_frame_count = 0
        self._last_frame_monotonic = 0.0
        self._last_mc_info_probe_monotonic = 0.0
        self._last_mc_info = self._last_mid = 0.0
        self.data = {
            "clock_sync_status": "disabled" if self.clock_mode == CLOCK_OFF else "idle"
        }

    async def _stream_session(self, client: KawiBle5Client) -> None:
        """Start a single connection and monitor it until disconnect or shutdown."""
        _LOGGER.debug("Closing stale connections for %s", self.address)
        # Also cover backends that stall during service discovery or
        # notification subscription. Allow time for interactive pairing.
        async with asyncio.timeout(180):
            await close_stale_connections_by_address(self.address)
            _LOGGER.debug("Connecting BLE client for %s", self.address)
            self._reset_session()
            await client.async_start()
        self._session_start = time.monotonic()
        if client.ble4:
            if self.clock_mode != CLOCK_BLE4_TEST:
                self.data["clock_sync_status"] = "unsupported"
            self.supported = {}
        await client.async_startup_sequence()
        if client.ble4:
            self.data = {
                **self.data,
                "ble4_profile": client.ble4.model,
                "meter_id": client.ble4.meter_id,
            }
        self.device_metadata = await client.async_device_info()
        if not client.connected:
            raise RuntimeError("Bike disconnected during startup")
        self._check_meter_identity(client)
        self._save_capabilities()
        # The earliest motion sample may already be stale after pairing.
        self._expire_live_readings(time.monotonic())
        self._set_available(True)
        if self.clock_mode == CLOCK_AUTO and not client.ble4:
            await self._monitor_request(client, self.async_sync_clock())

        monitor_count = 0
        while client.connected and not self._stop_event.is_set():
            await asyncio.sleep(MONITOR_INTERVAL_S)
            monitor_count += 1
            now_monotonic = time.monotonic()
            frame_age_s = (
                now_monotonic - self._last_frame_monotonic
                if self._last_frame_monotonic > 0
                else float("inf")
            )

            if monitor_count % 15 == 0:
                _LOGGER.debug(
                    (
                        "Connection monitor for %s connected=%s frames=%s "
                        "received_frames=%s frame_age_s=%.1f stale_after_s=%.1f "
                        "stale_probe_enabled=%s"
                    ),
                    self.address,
                    client.connected,
                    self._frame_count,
                    self._received_frame_count,
                    frame_age_s,
                    self._mc_info_stale_after_s,
                    self._mc_info_probe_on_stale,
                )

            await self._async_check_snapshot(client, now_monotonic)

    async def _run(self) -> None:
        """Own the listener even when HA cancels the task without unloading."""
        try:
            await self._connection_loop()
        finally:
            self._unregister_scanner()

    async def _connect_once(self) -> None:
        """Release the client before handling an interrupted connection attempt."""
        client = None
        try:
            # HA's Bluetooth manager may be temporarily unavailable during
            # a scanner restart, before a BLE client can even be constructed.
            if self._bluetooth_unsub is None:
                self._bluetooth_unsub = async_register_callback(
                    self.hass,
                    self._async_track_connectable_event,
                    BluetoothCallbackMatcher(address=self.address),
                    BluetoothScanningMode.ACTIVE,
                )
            client = self._create_client()
            if client is not None:
                self._client = client
                await self._stream_session(client)
        finally:
            self._client = None
            self._set_available(False, reason="connection closed")
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.async_stop()

    async def _connection_loop(self) -> None:
        """Retry scanner registration, lookups and connections together."""
        while not self._stop_event.is_set():
            self._connection_attempt += 1
            try:
                await self._connect_once()
            except TimeoutError as exc:
                _LOGGER.warning(
                    "BLE timeout for %s; reconnecting: %s", self.address, exc
                )
            except (BleakError, OSError, RuntimeError) as exc:
                _LOGGER.debug("BLE error for %s: %s", self.address, exc)
            except asyncio.CancelledError:
                # A cancelled backend Future raises CancelledError in the
                # awaiting task even when HA never cancelled that task.
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                _LOGGER.debug("BLE backend cancelled an operation for %s", self.address)
            except Exception:
                _LOGGER.exception(
                    "Unexpected error while connecting or streaming from %s",
                    self.address,
                )

            if not self._stop_event.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=RECONNECT_DELAY
                    )
