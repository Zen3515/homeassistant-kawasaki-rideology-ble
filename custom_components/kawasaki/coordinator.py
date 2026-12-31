"""Coordinator for Kawasaki BLE streaming."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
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

from .capabilities import OPTIONAL_FIELDS, riding_settings
from .clock_sync import async_sync_clock
from .const import (
    CLOCK_AUTO,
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
METADATA = {
    FRAME_GENERAL_SETTING_CAPABILITY: "general_setting_capability",
    FRAME_MC_INFO_CONFIG: "mc_info_config",
    FRAME_COMMON_SERVICE: "common_service_config",
    FRAME_VEHICLE_SETTING_CONFIG: "vehicle_setting_config",
    FRAME_SERVICE_INDICATOR: "service_maintenance",
}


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
        self._last_seen_by_source: dict[str, float] = {}
        self._last_service_info_by_source: dict[str, BluetoothServiceInfoBleak] = {}

    @property
    def available(self) -> bool:
        """Return True if the device is available."""
        return self._available

    @hass_callback
    def _async_track_connectable_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Track the last time each scanner source saw this bike."""
        self._last_seen_by_source[service_info.source] = service_info.time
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
        """Return the age of the last advertisement, optionally for one source."""
        if source is not None:
            last_seen = self._last_seen_by_source.get(source)
        else:
            if self._last_seen_by_source:
                source, last_seen = max(
                    self._last_seen_by_source.items(), key=lambda item: item[1]
                )
            else:
                last_service_info = async_last_service_info(
                    self.hass, self.address, connectable=True
                )
                if last_service_info is None:
                    last_seen = None
                    source = None
                else:
                    source = last_service_info.source
                    last_seen = last_service_info.time

        if last_seen is None:
            return None

        now_monotonic = time.monotonic()
        age_s = now_monotonic - last_seen
        if age_s < 0:
            _LOGGER.debug(
                "Ignoring future last-seen timestamp for %s via %s: now=%.2f last_seen=%.2f",
                self.address,
                source or "unknown",
                now_monotonic,
                last_seen,
            )
            return None
        return age_s

    def _connectable_is_fresh(
        self, *, source: str | None = None
    ) -> tuple[bool, float | None, float]:
        """Return whether the last advertisement is fresh enough to attempt a connect."""
        freshness_window_s = self._connectable_freshness_window_s()
        age_s = self._last_seen_age_s(source)
        return age_s is None or age_s <= freshness_window_s, age_s, freshness_window_s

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

            is_fresh, age_s, freshness_window_s = self._connectable_is_fresh()
            if not is_fresh:
                assert age_s is not None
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
            self.hass, self.address, connectable=False
        )
        tracked_service_info = self._last_service_info_by_source.get(
            self.preferred_proxy_source
        )

        preferred_candidates: list[tuple[str, BluetoothServiceInfoBleak]] = []
        if (
            latest_service_info is not None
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
        if self._task:
            _LOGGER.debug("Background task already running for %s", self.address)
            return
        _LOGGER.debug("Starting background BLE task for %s", self.address)
        if self._bluetooth_unsub is None:
            self._bluetooth_unsub = async_register_callback(
                self.hass,
                self._async_track_connectable_event,
                BluetoothCallbackMatcher(address=self.address),
                BluetoothScanningMode.ACTIVE,
            )
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name=f"{DOMAIN}_{self.address}")

    async def async_stop(self) -> None:
        """Stop the background BLE task."""
        _LOGGER.debug("Stopping background BLE task for %s", self.address)
        self._stop_event.set()
        if self._bluetooth_unsub is not None:
            self._bluetooth_unsub()
            self._bluetooth_unsub = None
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        _LOGGER.debug("Stopped background BLE task for %s", self.address)

    @hass_callback
    def _handle_frame(self, frame_id: int, parsed: dict | None, raw: bytes) -> None:
        """Merge notifications on the HA loop, including back-to-back proxy bursts."""
        self._received_frame_count += 1
        self._last_frame_monotonic = time.monotonic()
        if not parsed:
            return
        changes = {}
        support_changed = False
        ble4 = self._client.ble4 if self._client else None
        if ble4:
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
            if frame_id == FRAME_MC_INFO:
                self._last_mc_info = self._last_frame_monotonic
            elif frame_id == FRAME_RIDING_LOG_MID:
                self._last_mid = self._last_frame_monotonic
            if self.model == MODEL_AUTO:
                for key in OPTIONAL_FIELDS:
                    if parsed.get(key) is not None and not self.supported.get(key):
                        self.supported[key] = True
                        support_changed = True
            changes = {k: v for k, v in parsed.items() if self.supported.get(k)}
        elif frame_id in METADATA:
            if parsed.get("error"):
                return
            if frame_id == FRAME_MC_INFO_CONFIG and self._client:
                fields = self._client.config["supported_fields"].copy()
                if self.model == MODEL_AUTO:
                    for key in OPTIONAL_FIELDS:
                        if key in fields or self.supported.get(key):
                            fields[key] = self.supported.get(key, False)
                support_changed = fields != self.supported
                self.supported = fields
            changes[METADATA[frame_id]] = {
                k: v
                for k, v in parsed.items()
                if k not in ("frame", "payload_len", "sequence", "related_command")
            }
        if support_changed:
            changes["supported_fields"] = self.supported.copy()
            for key in self.data:
                if key in self.supported and not self.supported[key]:
                    changes[key] = None
            if self.available:
                self._save_capabilities()
        if changes and any(self.data.get(k) != v for k, v in changes.items()):
            self.async_set_updated_data({**self.data, **changes})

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
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_CAPABILITIES: profile}
            )

    def _parked(self) -> bool:
        """Require fresh, stationary telemetry before the experimental Z500 write."""
        return bool(
            self._last_mid
            and time.monotonic() - self._last_mid < 2
            and all(self.data.get(k) == 0 for k in ("wheel_kph", "rpm", "gear"))
        )

    async def async_sync_clock(self) -> str:
        """Serialize clock exchanges with periodic snapshot requests."""
        client = self._client
        if self.clock_mode not in (CLOCK_MANUAL, CLOCK_AUTO, CLOCK_TEST):
            return "disabled"
        if not self.available or not client or not client.connected:
            return "disconnected"
        if client.ble4:
            return "unsupported"
        if self._control_lock.locked():
            return "busy"
        async with self._control_lock:
            self.async_set_updated_data({**self.data, "clock_sync_status": "checking"})
            try:
                result = await async_sync_clock(
                    client,
                    dt_util.now,
                    z500_test=self.clock_mode == CLOCK_TEST
                    and self.model == MODEL_Z500,
                    parked=self._parked,
                )
            except (OSError, BleakError, RuntimeError, ValueError) as exc:
                _LOGGER.warning("Clock sync could not be verified: %s", exc)
                result = "unverified"
            if self._client is client:
                self.async_set_updated_data({**self.data, "clock_sync_status": result})
            return result

    async def _async_check_snapshot(self, client: KawiBle5Client, now: float) -> None:
        """Refresh battery snapshots independently of the transport watchdog."""
        if self._control_lock.locked() or not client.connected:
            return
        last_probe = self._last_mc_info_probe_monotonic
        stale = (
            self._mc_info_probe_on_stale
            and self._received_frame_count
            and now - self._last_frame_monotonic >= self._mc_info_stale_after_s
            and (not last_probe or now - last_probe >= self._mc_info_probe_interval_s)
        )
        due = (
            self._battery_interval > 0
            and (
                client.ble4 is not None
                or self.supported.get("ecu_battery12V")
                or self.supported.get("meter_battery12V")
            )
            and now - max(self._last_mc_info, self._session_start, last_probe)
            >= self._battery_interval
        )
        if stale or due:
            async with self._control_lock:
                self._last_mc_info_probe_monotonic = now
                try:
                    await client.async_request_mc_info()
                except (BleakError, OSError, RuntimeError) as exc:
                    _LOGGER.debug("MC info refresh failed: %s", exc)
                # BLE4 refresh waits for replies. After two silent probes let
                # the connection loop reconnect instead of showing stale data.
                if client.ble4 and stale and last_probe > self._last_frame_monotonic:
                    raise RuntimeError("BLE4 telemetry stopped responding")

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            self._connection_attempt += 1
            _LOGGER.debug(
                "Starting connection attempt %s for %s",
                self._connection_attempt,
                self.address,
            )
            ble_device, unavailable_reason = self._async_resolve_ble_device()
            if not ble_device:
                self._set_available(
                    False,
                    reason=unavailable_reason or "no connectable device found",
                )
                _LOGGER.debug(
                    "No eligible connectable device found for %s (reason=%s), retrying in %s seconds",
                    self.address,
                    unavailable_reason or "no connectable device found",
                    RECONNECT_DELAY,
                )
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=RECONNECT_DELAY
                    )
                except TimeoutError:
                    continue
                break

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

            client = KawiBle5Client(
                address=self.address,
                ble_device=ble_device,
                config=self.config,
                debug=bool(self.config.get("debug_frames", False)),
                log_1b=bool(self.config.get("log_1b", False)),
                on_frame=handle_frame,
            )
            self._client = client
            try:
                _LOGGER.debug("Closing stale connections for %s", self.address)
                await close_stale_connections_by_address(self.address)
                _LOGGER.debug("Connecting BLE client for %s", self.address)
                await client.async_start()
                self._frame_count = 0
                self._received_frame_count = 0
                self._last_frame_monotonic = 0.0
                self._last_mc_info_probe_monotonic = 0.0
                self._last_mc_info = self._last_mid = 0.0
                self._session_start = time.monotonic()
                self.data = {
                    "clock_sync_status": "disabled"
                    if self.clock_mode == CLOCK_OFF
                    else "idle"
                }
                if client.ble4:
                    self.data["clock_sync_status"] = "unsupported"
                    self.supported = {}
                await client.async_startup_sequence()
                if client.ble4:
                    self.data = {
                        **self.data,
                        "ble4_profile": client.ble4.model,
                        "meter_id": client.ble4.meter_id,
                    }
                self._save_capabilities()
                self._set_available(True)
                if self.clock_mode == CLOCK_AUTO and not client.ble4:
                    await self.async_sync_clock()

                monitor_count = 0
                while client.connected and not self._stop_event.is_set():
                    await asyncio.sleep(1)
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
            except TimeoutError as exc:
                _LOGGER.warning(
                    "BLE startup timed out for %s; reconnecting: %s",
                    self.address,
                    exc,
                )
            except (BleakError, OSError, RuntimeError) as exc:
                _LOGGER.debug("BLE error for %s: %s", self.address, exc)
            except Exception:
                _LOGGER.exception(
                    "Unexpected error while streaming from %s", self.address
                )
            finally:
                _LOGGER.debug("Stopping BLE client for %s", self.address)
                with contextlib.suppress(Exception):
                    await client.async_stop()
                self._client = None
                self._set_available(False, reason="connection closed")

            if self._stop_event.is_set():
                break
            _LOGGER.debug(
                "Waiting %s seconds before reconnect attempt for %s",
                RECONNECT_DELAY,
                self.address,
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=RECONNECT_DELAY)
            except TimeoutError:
                continue
