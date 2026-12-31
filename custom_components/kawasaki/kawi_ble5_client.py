"""BLE5 client and parsers for Kawasaki Rideology."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import re
import time
from collections.abc import Awaitable, Callable

from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection

from .ble4 import CLOCK_BLE4_TEST, MODEL_PROFILES, PROFILES, Ble4Session
from .capabilities import (
    COMMON_SERVICE_CONFIG_LAYOUT as _COMMON_SERVICE_CONFIG_FIELD_LAYOUT,
)
from .capabilities import (
    HIGH_RATE_FIELDS,
    OPTIONAL_FIELDS,
    VALIDITY_LAYOUT,
    derive_ble5_telemetry_settings,
    valid_capability_source,
)
from .capabilities import (
    INFO_CONFIG_LAYOUT as _INFO_CONFIG_FIELD_LAYOUT,
)
from .capabilities import (
    TUNING_CONFIG_LAYOUT as _TUNING_CONFIG_FIELD_LAYOUT,
)
from .capabilities import (
    config_retry_required as needs_config_retry,
)

SERVICE_UUID = "92faec07-c075-4b7c-a6c2-bbd1d1a150f5"
CONTROL_UUID = "acf1b15c-10f9-4942-a32d-f9e019b95402"
NOTIFY_UUIDS = [
    "3aabbb34-eac0-40f5-9d50-3a1ee6787136",
    "02fad1bd-358e-441c-b296-fe874af38a7e",
    "5e119eba-35a7-4463-a7af-7fa40a302350",
]

FRAME_GENERAL_SETTINGS = 0x1B
FRAME_ACK = 0x20
FRAME_MODEL_INFO = 0x03
FRAME_METER_INDICATION_INIT = 0x08
FRAME_OPTIONAL_PROBE_0A = 0x0A
FRAME_PHONE_MODEL = 0x0B
FRAME_GENERAL_SETTING_CAPABILITY = 0x1A
FRAME_MC_INFO_CONFIG = 0x40
FRAME_VEHICLE_SETTING_CONFIG = 0x47
FRAME_MC_INFO = 0x41
FRAME_EMC_INFO = 0x42
FRAME_COMMON_SERVICE = 0x1D
FRAME_SERVICE_INDICATOR = 0x1E
FRAME_RIDING_LOG_EXT = 0x45
FRAME_VEHICLE_SETTINGS = 0x48
FRAME_STATUS_REPORT = 0x30
FRAME_RIDING_LOG_MID = 0x4A
FRAME_RIDING_LOG_HIGH = 0x4B

CONFIG_FRAMES = frozenset(
    {
        FRAME_MC_INFO_CONFIG,
        FRAME_GENERAL_SETTING_CAPABILITY,
        FRAME_VEHICLE_SETTING_CONFIG,
        FRAME_COMMON_SERVICE,
    }
)

DEFAULT_STARTUP_FRAMES = (
    FRAME_MODEL_INFO,
    FRAME_MC_INFO_CONFIG,
    FRAME_GENERAL_SETTING_CAPABILITY,
    FRAME_COMMON_SERVICE,
    FRAME_VEHICLE_SETTING_CONFIG,
    FRAME_PHONE_MODEL,
    FRAME_MC_INFO,
    FRAME_GENERAL_SETTINGS,
    FRAME_VEHICLE_SETTINGS,
    FRAME_SERVICE_INDICATOR,
    FRAME_METER_INDICATION_INIT,
    FRAME_RIDING_LOG_EXT,
    FRAME_EMC_INFO,
)

_LOGGER = logging.getLogger(__name__)

_FRAME_NAME_BY_ID: dict[int, str] = {
    FRAME_MODEL_INFO: "model_info",
    FRAME_METER_INDICATION_INIT: "meter_indication_init",
    FRAME_OPTIONAL_PROBE_0A: "optional_probe_0a",
    FRAME_PHONE_MODEL: "phone_model",
    FRAME_GENERAL_SETTING_CAPABILITY: "general_setting_capability",
    FRAME_GENERAL_SETTINGS: "general_settings",
    FRAME_COMMON_SERVICE: "common_service",
    FRAME_SERVICE_INDICATOR: "service_indicator",
    FRAME_STATUS_REPORT: "status_report",
    FRAME_MC_INFO_CONFIG: "mc_info_config",
    FRAME_MC_INFO: "mc_info",
    FRAME_EMC_INFO: "emc_info",
    FRAME_RIDING_LOG_EXT: "riding_log_ext",
    FRAME_VEHICLE_SETTING_CONFIG: "vehicle_setting_config",
    FRAME_VEHICLE_SETTINGS: "vehicle_settings",
    FRAME_RIDING_LOG_MID: "riding_log_mid",
    FRAME_RIDING_LOG_HIGH: "riding_log_high",
}


def _frame_name(frame_id: int | None) -> str:
    """Return a friendly frame label for logs."""
    if not isinstance(frame_id, int):
        return "unknown"
    return _FRAME_NAME_BY_ID.get(frame_id, f"unknown_0x{frame_id:02X}")


def _parse_frame_id_list(entries: object) -> list[int]:
    """Normalize frame IDs from config values."""
    if entries is None:
        return []

    values: list[object]
    if isinstance(entries, (int, str)):
        values = [entries]
    elif isinstance(entries, (list, tuple, set)):
        values = list(entries)
    else:
        return []

    resolved: list[int] = []
    for entry in values:
        frame_id: int | None = None
        if isinstance(entry, int):
            frame_id = entry
        elif isinstance(entry, str):
            text = entry.strip().lower()
            if not text:
                continue
            with contextlib.suppress(ValueError):
                frame_id = int(text, 16 if text.startswith("0x") else 10)

        if frame_id is None:
            continue
        frame_id &= 0xFF
        # Preserve order and duplicates because app startup sequences can
        # intentionally repeat frame IDs (for example a trailing 0x42).
        resolved.append(frame_id)
    return resolved


def _parse_frame_profiles(entries: object) -> list[list[int]]:
    """Normalize startup frame profiles from config values."""
    if not isinstance(entries, (list, tuple)):
        return []
    if not entries:
        return []

    # Allow a flat list to behave as a single startup profile.
    if all(isinstance(entry, (int, str)) for entry in entries):
        parsed = _parse_frame_id_list(entries)
        return [parsed] if parsed else []

    profiles: list[list[int]] = []
    for entry in entries:
        parsed = _parse_frame_id_list(entry)
        if parsed:
            profiles.append(parsed)
    return profiles


class KawiBle5Client:
    """Stateful BLE5 client intended for HA integration use."""

    def __init__(
        self,
        *,
        address: str | None = None,
        ble_device: BLEDevice | None = None,
        config: dict | None = None,
        rpm_mode: str | None = None,
        wheel_mode: str | None = None,
        mtu: int = 517,
        log_1b: bool = False,
        debug: bool = False,
        control_write_with_response: bool | None = None,
        on_frame: Callable[[int, dict | None, bytes], None] | None = None,
    ) -> None:
        """Initialize the BLE client."""
        self.address = address
        self.ble_device = ble_device
        self.config = dict(config or {})
        self.ble4: Ble4Session | None = None
        self._ble4_model = self.config.get("ble4_model")
        self._target_services = {SERVICE_UUID}
        if self._ble4_model:
            self._target_services = {MODEL_PROFILES[self._ble4_model].service}
        elif self.config.get("auto_detect"):
            self._target_services.update(PROFILES)
        self._profile_fields = self.config.get("supported_fields", {})
        self.rpm_mode = rpm_mode or self.config.get("rpm_mode") or "auto"
        self.wheel_mode = wheel_mode or self.config.get("wheel_mode") or "auto"
        self.mtu = mtu
        self.log_1b = log_1b
        self.debug = debug
        self.log_all_frames = bool(self.config.get("log_all_frames", False))
        self.control_write_with_response = (
            control_write_with_response
            if control_write_with_response is not None
            else bool(self.config.get("control_write_with_response", True))
        )
        self.force_start_notify = bool(self.config.get("force_start_notify", True))
        self.pair_before_startup = bool(self.config.get("pair_before_startup", False))
        self.force_rebond_before_startup = bool(
            self.config.get("force_rebond_before_startup", False)
        )
        self.require_startup_responses = bool(
            self.config.get("require_startup_responses", True)
        )
        self.startup_wait_frames = set(
            _parse_frame_id_list(self.config.get("startup_wait_frames"))
        )
        self.startup_no_wait_frames = set(
            _parse_frame_id_list(self.config.get("startup_no_wait_frames"))
        )
        self.startup_frame_profiles = _parse_frame_profiles(
            self.config.get("startup_frame_profiles")
        )
        self._startup_profile_index = 0
        self.startup_wait_timeout_s = float(
            self.config.get("startup_wait_timeout_s", 3.0)
        )
        self.startup_retries = max(0, int(self.config.get("startup_retries", 0)))
        self.startup_retry_delay_s = max(
            0.0, float(self.config.get("startup_retry_delay_s", 0.5))
        )
        self.force_rebond_on_disconnect = bool(
            self.config.get("force_rebond_on_disconnect", False)
        )
        self.connect_timeout_s = max(
            1.0, float(self.config.get("connect_timeout_s", 12.0))
        )
        self._client: BleakClient | None = None
        self._stopping = False
        self.gatt_timeout_s = self.connect_timeout_s
        self._services_cache = None
        self._control_target: BleakGATTCharacteristic | str = CONTROL_UUID
        self._notify_targets: list[BleakGATTCharacteristic | str] = list(NOTIFY_UUIDS)
        self._notify_handle_to_uuid: dict[int, str] = {}
        self._response: (
            tuple[Callable[[bytes], bool], asyncio.Future[bytes | None]] | None
        ) = None
        self.stationary_mid = False
        self.last_riding_log: dict | None = None
        self.last_riding_log_ext: dict | None = None
        self.last_riding_log_high: dict | None = None
        self.is_er500 = False
        self.blank_general_capability = False
        self.last_general: dict | None = None
        self._last_general_packet: bytes | None = None
        self._settings_conflict = False
        self._grouped_capabilities: set[int] = set()
        self.optional_timeouts: set[int] = set()
        self.last_general_setting_capability: dict | None = None
        self.last_service_indicator: dict | None = None
        self.last_info_config_flags: dict[str, int] | None = None
        self.last_common_service_config_flags: dict[str, int] | None = None
        self.last_tuning_config_flags: dict[str, int] | None = None
        self.last_vehicle_settings: dict | None = None
        self.last_mc_info: dict | None = None
        self.on_frame = on_frame
        _LOGGER.debug(
            (
                "Client policy for %s: control_write_with_response=%s "
                "require_startup_responses=%s startup_wait_timeout_s=%.2f "
                "startup_wait_frames=%s startup_no_wait_frames=%s startup_profiles=%s force_start_notify=%s "
                "force_rebond_before_startup=%s pair_before_startup=%s startup_retries=%s "
                "startup_retry_delay_s=%.2f force_rebond_on_disconnect=%s "
                "connect_timeout_s=%.2f"
            ),
            self.address or (self.ble_device.address if self.ble_device else "unknown"),
            self.control_write_with_response,
            self.require_startup_responses,
            self.startup_wait_timeout_s,
            sorted(self.startup_wait_frames),
            sorted(self.startup_no_wait_frames),
            len(self.startup_frame_profiles),
            self.force_start_notify,
            self.force_rebond_before_startup,
            self.pair_before_startup,
            self.startup_retries,
            self.startup_retry_delay_s,
            self.force_rebond_on_disconnect,
            self.connect_timeout_s,
        )

    @property
    def connected(self) -> bool:
        """Return True if the client is connected."""
        if self._stopping or self._client is None:
            return False
        return bool(self._client.is_connected)

    def _client_label(self) -> str:
        """Return a stable client label for logs."""
        return self.address or (
            self.ble_device.address if self.ble_device else "unknown"
        )

    def _notify_target_id(self, target: BleakGATTCharacteristic | str) -> str:
        """Return a readable notify target label for logs."""
        return (
            str(target.uuid)
            if isinstance(target, BleakGATTCharacteristic)
            else str(target)
        )

    def _services_cache_summary(self) -> str:
        """Summarize the current GATT cache for startup diagnostics."""
        services = self._services_cache
        if not services:
            return "services=none"

        service_dict = getattr(services, "services", {})
        service_values = list(service_dict.values()) if service_dict else []
        if not service_values:
            return "services=empty"

        target_service = None
        for service in service_values:
            if str(getattr(service, "uuid", "")).lower() in self._target_services:
                target_service = service
                break

        target_chars = len(target_service.characteristics) if target_service else 0
        return (
            f"services={len(service_values)} "
            f"target_service={'yes' if target_service else 'no'} "
            f"target_chars={target_chars}"
        )

    def _log_startup_stage(
        self, stage: str, state: str, started: float, **details: object
    ) -> None:
        """Emit a compact startup stage log with elapsed time."""
        elapsed_ms = (time.monotonic() - started) * 1000.0
        detail_parts = [
            f"{key}={value}" for key, value in details.items() if value is not None
        ]
        suffix = f", {', '.join(detail_parts)}" if detail_parts else ""
        _LOGGER.debug(
            "Startup stage %s %s for %s (elapsed=%.0fms%s)",
            stage,
            state,
            self._client_label(),
            elapsed_ms,
            suffix,
        )

    def _is_authorization_error(self, exc: Exception) -> bool:
        """Best-effort check for auth/bond related backend failures."""
        message = str(exc).lower()
        return any(
            token in message
            for token in (
                "insufficient authorization",
                "insufficient authentication",
                "not authorized",
                "not authenticated",
                "authentication",
                "authorize",
                "bond",
                "security",
                "encrypt",
                "encryption",
            )
        )

    async def _async_refresh_startup_services(self, reason: str) -> None:
        """Refresh GATT services with explicit startup-stage logs."""
        started = time.monotonic()
        _LOGGER.debug(
            "Startup stage service_refresh begin for %s: reason=%s",
            self._client_label(),
            reason,
        )
        await self._async_refresh_services_cache(reason=reason)
        self._log_startup_stage(
            "service_refresh",
            "complete",
            started,
            reason=reason,
            cache=self._services_cache_summary(),
        )

    async def _async_request_startup_mtu(self) -> None:
        """Request MTU with explicit startup-stage logs."""
        if not self.mtu or not self._client or not hasattr(self._client, "request_mtu"):
            _LOGGER.debug(
                "Startup stage mtu_request skipped for %s: mtu=%s supported=%s",
                self._client_label(),
                self.mtu,
                bool(self._client and hasattr(self._client, "request_mtu")),
            )
            return

        started = time.monotonic()
        _LOGGER.debug(
            "Startup stage mtu_request begin for %s: requested_mtu=%s",
            self._client_label(),
            self.mtu,
        )
        try:
            await self._client.request_mtu(self.mtu)
        except Exception as exc:
            self._log_startup_stage(
                "mtu_request",
                "failed",
                started,
                requested_mtu=self.mtu,
                error=repr(exc),
            )
        else:
            self._log_startup_stage(
                "mtu_request",
                "complete",
                started,
                requested_mtu=self.mtu,
            )

    async def _async_pair_for_startup(self, reason: str) -> bool:
        """Return whether pairing or reconnecting requires fresh subscriptions."""
        started = time.monotonic()
        _LOGGER.debug(
            "Startup stage pair begin for %s: reason=%s",
            self._client_label(),
            reason,
        )
        if not self._client:
            self._log_startup_stage(
                "pair",
                "skipped",
                started,
                reason=reason,
                error="client_unavailable",
            )
            return False

        reconnected = not self.connected
        if reconnected:
            _LOGGER.debug("Reconnecting before pair for %s", self.address)
            await self._client.connect()

        pair_invoked = await self.async_pair()

        if not self.connected:
            reconnected = True
            _LOGGER.debug("Reconnecting after pair for %s", self.address)
            await self._client.connect()

        self._log_startup_stage(
            "pair",
            "complete",
            started,
            reason=reason,
            pair_invoked=pair_invoked,
            connected=self.connected,
        )
        return pair_invoked or reconnected

    def _log_target_resolution(self, reason: str) -> None:
        """Emit a compact summary of resolved control/notify targets."""
        notify_summary = ", ".join(
            self._notify_target_id(target) for target in self._notify_targets
        )
        _LOGGER.debug(
            "Startup stage target_resolution complete for %s: reason=%s cache=%s control=%s notify_targets=[%s]",
            self._client_label(),
            reason,
            self._services_cache_summary(),
            self._notify_target_id(self._control_target),
            notify_summary,
        )

    async def _async_start_notifications(self, *, allow_pair_fallback: bool) -> None:
        """Enable notifications, optionally pairing on auth-related failure."""
        if not self._client:
            raise RuntimeError("BLE client unavailable during startup notifications")

        started_targets: list[BleakGATTCharacteristic | str] = []
        total_targets = len(self._notify_targets)

        for index, target in enumerate(self._notify_targets, start=1):
            target_id = self._notify_target_id(target)
            started = time.monotonic()
            _LOGGER.debug(
                "Startup stage start_notify begin for %s: target=%s index=%s/%s",
                self._client_label(),
                target_id,
                index,
                total_targets,
            )
            try:
                if self.force_start_notify:
                    try:
                        await self._client.start_notify(
                            target,
                            self._handle_notify,
                            bluez={"use_start_notify": True},
                        )
                    except TypeError:
                        _LOGGER.debug(
                            "Bleak backend does not support bluez use_start_notify; "
                            "falling back to default start_notify"
                        )
                        await self._client.start_notify(target, self._handle_notify)
                else:
                    await self._client.start_notify(target, self._handle_notify)
            except (BleakError, OSError, RuntimeError, TimeoutError) as exc:
                self._log_startup_stage(
                    "start_notify",
                    "failed",
                    started,
                    target=target_id,
                    index=f"{index}/{total_targets}",
                    allow_pair_fallback=allow_pair_fallback,
                    error=repr(exc),
                )
                retry_pair = (
                    allow_pair_fallback
                    and self.pair_before_startup
                    and self._is_authorization_error(exc)
                )
                optional_stream = bool(self.ble4 and started_targets and self.connected)
                reason = f"deferred notify failure target={target_id}"
                if retry_pair:
                    _LOGGER.debug(
                        "Attempting deferred pairing for %s after authorization failure",
                        self._client_label(),
                    )
                if optional_stream:
                    # Keep the primary subscription until we know pairing worked.
                    # A backend without explicit pairing may still read snapshots.
                    if not retry_pair or not await self._async_pair_for_startup(reason):
                        _LOGGER.warning(
                            "BLE4 live stream unavailable, keeping the primary readings: %s",
                            exc,
                        )
                        self._notify_targets = started_targets
                        return
                if retry_pair:
                    for started_target in started_targets:
                        with contextlib.suppress(Exception):
                            await self._client.stop_notify(started_target)
                    if not optional_stream:
                        await self._async_pair_for_startup(reason)
                    await self._async_refresh_startup_services(
                        reason="deferred startup pair"
                    )
                    self._resolve_gatt_targets()
                    self._log_target_resolution(reason="deferred startup pair")
                    await self._async_start_notifications(allow_pair_fallback=False)
                    return
                raise
            else:
                started_targets.append(target)
                self._log_startup_stage(
                    "start_notify",
                    "complete",
                    started,
                    target=target_id,
                    index=f"{index}/{total_targets}",
                )

    async def async_start(self) -> None:
        """Connect and start notifications."""
        if self._client is not None and self.connected:
            _LOGGER.debug("Skipping start because client is already connected")
            return

        if self._stopping and self._client is not None:
            raise RuntimeError("Disconnect in progress")
        self._stopping = False
        target = self.ble_device or self.address
        if not target:
            raise RuntimeError("Device not found. Provide address or ble_device.")

        if self.ble_device:
            target_address = self.address or self.ble_device.address
            _LOGGER.debug(
                "Connecting with retry connector to %s (timeout=%.1fs)",
                target_address,
                self.connect_timeout_s,
            )
            try:
                self._client = await asyncio.wait_for(
                    establish_connection(
                        BleakClient,
                        self.ble_device,
                        target_address,
                    ),
                    timeout=self.connect_timeout_s,
                )
            except TimeoutError:
                _LOGGER.debug(
                    "Connect attempt to %s timed out after %.1fs",
                    target_address,
                    self.connect_timeout_s,
                )
                raise
        else:
            _LOGGER.debug(
                "Connecting directly to %s (timeout=%.1fs)",
                self.address,
                self.connect_timeout_s,
            )
            self._client = BleakClient(target)
            try:
                await asyncio.wait_for(
                    self._client.connect(), timeout=self.connect_timeout_s
                )
            except TimeoutError:
                _LOGGER.debug(
                    "Direct connect attempt to %s timed out after %.1fs",
                    self.address,
                    self.connect_timeout_s,
                )
                with contextlib.suppress(Exception):
                    await self._client.disconnect()
                self._client = None
                raise

        _LOGGER.debug("Connected to %s", self.address or self.ble_device)
        self._services_cache = None
        rebond_succeeded = False
        if self.force_rebond_before_startup:
            rebond_succeeded = await self.async_force_rebond()
        _LOGGER.debug(
            "Startup bootstrap begin for %s: pair_before_startup=%s force_rebond_before_startup=%s",
            self._client_label(),
            self.pair_before_startup,
            self.force_rebond_before_startup,
        )

        try:
            # Keep the first refresh to populate the live session GATT table,
            # but avoid extra pre-notify work on the normal bonded path.
            await self._async_refresh_startup_services(
                reason="startup connection pre-notify"
            )
            await self._async_request_startup_mtu()

            if rebond_succeeded:
                await self._async_pair_for_startup(reason="force rebond completion")
                await self._async_refresh_startup_services(reason="pair completion")
            elif self.pair_before_startup:
                _LOGGER.debug(
                    "Startup pairing deferred for %s until notify or write authorization requires it",
                    self._client_label(),
                )

            self._resolve_gatt_targets()
            self._log_target_resolution(reason="startup bootstrap")
            await self._async_start_notifications(
                allow_pair_fallback=not rebond_succeeded
            )
            _LOGGER.debug(
                "Notifications enabled for %s (cache=%s)",
                self._client_label(),
                self._services_cache_summary(),
            )
        except Exception:
            _LOGGER.exception(
                "Startup bootstrap failed before notifications for %s",
                self._client_label(),
            )
            raise

    async def _async_refresh_services_cache(self, reason: str) -> None:
        """Refresh the Bleak-side GATT service cache before resolving targets."""
        if not self._client:
            return

        self._services_cache = None
        # Bleak 2.x discovers services during connect and only exposes the
        # current connection's services property. Keep explicit discovery
        # on older backends without reusing handles after a failed refresh.
        property_only = not hasattr(self._client, "_get_services") and not hasattr(
            self._client, "get_services"
        )

        if "pair completion" in reason and hasattr(self._client, "clear_cache"):
            try:
                cleared = await self._client.clear_cache()
                self._services_cache = None
                _LOGGER.debug(
                    "Cleared backend GATT cache after %s: %s",
                    reason,
                    cleared,
                )
            except (BleakError, OSError, TimeoutError, AttributeError) as exc:
                _LOGGER.debug(
                    "Failed to clear backend GATT cache after %s: %s",
                    reason,
                    exc,
                )

        refresh_deadline = time.monotonic() + 2.0
        attempt = 0
        while True:
            attempt += 1
            services = None
            origin = "client.services property"

            if hasattr(self._client, "_get_services"):
                try:
                    services = await self._client._get_services(  # type: ignore[attr-defined]
                        dangerous_use_bleak_cache=False
                    )
                    origin = "client._get_services()"
                except TypeError:
                    try:
                        services = await self._client._get_services()  # type: ignore[attr-defined]
                        origin = "client._get_services()"
                    except (BleakError, OSError, TimeoutError, AttributeError) as exc:
                        _LOGGER.debug(
                            "Failed to refresh GATT services after %s on attempt %s via _get_services: %s",
                            reason,
                            attempt,
                            exc,
                        )
                except (BleakError, OSError, TimeoutError, AttributeError) as exc:
                    _LOGGER.debug(
                        "Failed to refresh GATT services after %s on attempt %s via _get_services: %s",
                        reason,
                        attempt,
                        exc,
                    )

            if services is None and hasattr(self._client, "get_services"):
                try:
                    services = await self._client.get_services()
                    origin = "client.get_services()"
                except (BleakError, OSError, TimeoutError, AttributeError) as exc:
                    _LOGGER.debug(
                        "Failed to refresh GATT services after %s on attempt %s via get_services: %s",
                        reason,
                        attempt,
                        exc,
                    )

            if property_only:
                try:
                    services = self._client.services
                except (BleakError, OSError, TimeoutError, AttributeError) as exc:
                    _LOGGER.debug(
                        "GATT services unavailable after %s on attempt %s: %s",
                        reason,
                        attempt,
                        exc,
                    )

            if not services:
                self._services_cache = None
                _LOGGER.debug(
                    "No GATT services available after %s on attempt %s",
                    reason,
                    attempt,
                )
                if time.monotonic() >= refresh_deadline:
                    return
                await asyncio.sleep(0.2)
                continue

            self._services_cache = services
            service_dict = getattr(services, "services", {})
            service_values = list(service_dict.values()) if service_dict else []
            service_uuids = [
                str(getattr(service, "uuid", "?")) for service in service_values
            ]
            has_target_service = any(
                uuid.lower() in self._target_services for uuid in service_uuids
            )
            if service_values:
                _LOGGER.debug(
                    "Refreshed GATT services after %s on attempt %s via %s: %s",
                    reason,
                    attempt,
                    origin,
                    ", ".join(service_uuids),
                )
            else:
                _LOGGER.debug(
                    "Refreshed GATT services after %s on attempt %s via %s but cache is empty",
                    reason,
                    attempt,
                    origin,
                )

            if has_target_service or time.monotonic() >= refresh_deadline:
                if not has_target_service:
                    _LOGGER.debug(
                        "Target service %s still missing after %s attempt(s) for %s",
                        sorted(self._target_services),
                        attempt,
                        reason,
                    )
                return

            await asyncio.sleep(0.2)

    async def async_stop(self) -> None:
        """Stop notifications and disconnect."""
        if self._stopping:
            return
        # The proxy can still report is_connected until unsubscribe completes.
        # Revoke access before the first await, including for manual requests.
        self._stopping = True
        if self.ble4:
            self.ble4.cancel_pending()
        if self._response is not None:
            _, waiter = self._response
            if not waiter.done():
                # The transport itself can still fail before the waiter is awaited.
                waiter.set_result(None)
        if not self._client:
            _LOGGER.debug("Skipping stop because client is not connected")
            return
        _LOGGER.debug("Stopping BLE client for %s", self.address or self.ble_device)
        # Share a deadline across all optional cleanup. A stalled proxy must
        # not delay disconnect by a full timeout for every characteristic.
        try:
            async with asyncio.timeout(self.gatt_timeout_s):
                await self._async_stop_notifications()
        except TimeoutError:
            _LOGGER.debug("Notification cleanup timed out, disconnecting")
        finally:
            await self._async_disconnect()

    async def _async_stop_notifications(self) -> None:
        """Stop subscriptions before disconnecting, where the backend permits."""
        if self.force_rebond_on_disconnect:
            _LOGGER.debug(
                "Force rebond on disconnect enabled; unpairing %s before disconnect",
                self.address or self.ble_device,
            )
            with contextlib.suppress(Exception):
                await self.async_unpair()
        for target in self._notify_targets:
            target_id = (
                target.uuid if isinstance(target, BleakGATTCharacteristic) else target
            )
            with contextlib.suppress(Exception):
                _LOGGER.debug("Stopping notify on %s", target_id)
                await self._client.stop_notify(target)

    async def _async_disconnect(self) -> None:
        """Release the connection even if notification cleanup was cancelled."""
        try:
            async with asyncio.timeout(self.gatt_timeout_s):
                await self._client.disconnect()
        finally:
            _LOGGER.debug(
                "Disconnected BLE client for %s", self.address or self.ble_device
            )
            self._client = None
            self._services_cache = None
            self._control_target = CONTROL_UUID
            self._notify_targets = list(NOTIFY_UUIDS)
            self._notify_handle_to_uuid.clear()

    async def async_send(self, data: bytes) -> None:
        """Send a raw frame to the control characteristic."""
        if not self._client or not self.connected:
            raise RuntimeError("Not connected")
        if self.ble4:
            clock_write = not self.ble4.allows(data)
            if clock_write and not self.ble4.consume_clock_write(data):
                raise ValueError("Unsupported BLE4 request")
        else:
            clock_write = data[5:8] == b"\x05\x4a\x01"
        _LOGGER.debug(
            "Sending frame id=0x%02X len=%s",
            data[0],
            len(data),
        )
        if self.debug:
            _LOGGER.debug("Sending raw frame bytes: %s", data.hex())
        response = self.control_write_with_response
        if self.debug:
            _LOGGER.debug("Control write response=%s", response)
        backend = self._client

        async def write() -> None:
            # Reply deadlines begin after the proxy accepts the write. Bound
            # the transport separately so an unresponsive proxy cannot hang it.
            async with asyncio.timeout(self.gatt_timeout_s):
                await backend.write_gatt_char(
                    self._control_target, data, response=response
                )

        try:
            await write()
        except BleakError as exc:
            # Pairing may take minutes. Never replay a clock write with stale
            # permissions, settings or motion data after an authorization error.
            if (
                "Insufficient authorization" in str(exc)
                and not clock_write
                and self.connected
            ):
                _LOGGER.debug(
                    "Write rejected (authorization). Attempting pair then retry."
                )
                if (
                    not await self.async_pair()
                    or self._client is not backend
                    or not self.connected
                ):
                    raise
                await write()
            else:
                raise

    def _resolve_gatt_targets(self) -> None:
        """Resolve control/notify characteristics in the target service."""
        services = self._services_cache
        service_values = list(getattr(services, "services", {}).values())
        services_by_uuid = {
            str(service.uuid).lower(): service for service in reversed(service_values)
        }
        target_service = services_by_uuid.get(SERVICE_UUID)
        if self._ble4_model or (
            self.config.get("auto_detect") and target_service is None
        ):
            candidates = self._target_services.intersection(services_by_uuid, PROFILES)
            if len(candidates) != 1:
                if self._ble4_model or len(candidates) > 1 or self.ble4:
                    raise RuntimeError(
                        "Expected exactly one matching Kawasaki BLE4 service"
                    )
            else:
                service_uuid = candidates.pop()
                self.ble4 = Ble4Session(
                    PROFILES[service_uuid],
                    self._ble4_model,
                    timeout=self.config.get("ble4_timeout_s", 1.0),
                    clock_test=self.config.get("clock_sync") == CLOCK_BLE4_TEST,
                    on_frame=self.on_frame,
                )
                self._control_target, self._notify_targets = self.ble4.resolve(
                    services_by_uuid[service_uuid]
                )
                props = getattr(self._control_target, "properties", ())
                self.control_write_with_response = (
                    "write" in props or "write-without-response" not in props
                )
                self._notify_handle_to_uuid = {
                    c.handle: str(c.uuid).lower()
                    for c in self._notify_targets
                    if getattr(c, "handle", None) is not None
                }
                return
        if self.ble4:
            raise RuntimeError("Kawasaki service changed during pairing")
        if not service_values:
            _LOGGER.debug("No GATT service cache available; using BLE5 UUIDs")
            return

        if target_service is None:
            _LOGGER.warning(
                "Target service %s not found; discovered services=%s",
                SERVICE_UUID,
                ", ".join(
                    str(getattr(service, "uuid", "?")) for service in service_values
                ),
            )
        else:
            _LOGGER.debug(
                "Using target service %s with %s characteristics",
                target_service.uuid,
                len(target_service.characteristics),
            )

        # Build candidates across all services for diagnostics/fallback.
        control_candidates: list[tuple[str, BleakGATTCharacteristic]] = []
        notify_candidates: dict[str, list[tuple[str, BleakGATTCharacteristic]]] = {
            uuid: [] for uuid in NOTIFY_UUIDS
        }
        for service in service_values:
            service_uuid = str(getattr(service, "uuid", ""))
            for characteristic in service.characteristics:
                char_uuid = str(characteristic.uuid)
                if char_uuid == CONTROL_UUID:
                    control_candidates.append((service_uuid, characteristic))
                if char_uuid in notify_candidates:
                    notify_candidates[char_uuid].append((service_uuid, characteristic))

        # Resolve control characteristic with service-scoped preference.
        selected_control: BleakGATTCharacteristic | None = None
        if target_service is not None:
            selected_control = target_service.get_characteristic(CONTROL_UUID)
        if selected_control is None and control_candidates:
            selected_control = control_candidates[0][1]

        if selected_control is not None:
            self._control_target = selected_control
            _LOGGER.debug(
                "Control target resolved uuid=%s handle=%s properties=%s",
                selected_control.uuid,
                getattr(selected_control, "handle", "?"),
                sorted(getattr(selected_control, "properties", [])),
            )
        else:
            _LOGGER.warning(
                "Control characteristic %s not found; using UUID fallback",
                CONTROL_UUID,
            )
            self._control_target = CONTROL_UUID

        # Resolve notify characteristics with service-scoped preference.
        resolved_notifies: list[BleakGATTCharacteristic | str] = []
        self._notify_handle_to_uuid.clear()
        for notify_uuid in NOTIFY_UUIDS:
            selected_notify: BleakGATTCharacteristic | None = None
            if target_service is not None:
                selected_notify = target_service.get_characteristic(notify_uuid)
            if selected_notify is None and notify_candidates[notify_uuid]:
                selected_notify = notify_candidates[notify_uuid][0][1]

            if selected_notify is not None:
                resolved_notifies.append(selected_notify)
                handle = getattr(selected_notify, "handle", None)
                if isinstance(handle, int):
                    self._notify_handle_to_uuid[handle] = notify_uuid
                _LOGGER.debug(
                    "Notify target resolved uuid=%s handle=%s properties=%s",
                    selected_notify.uuid,
                    getattr(selected_notify, "handle", "?"),
                    sorted(getattr(selected_notify, "properties", [])),
                )
            else:
                _LOGGER.warning(
                    "Notify characteristic %s not found; using UUID fallback",
                    notify_uuid,
                )
                resolved_notifies.append(notify_uuid)

        self._notify_targets = resolved_notifies

    async def async_force_rebond(self) -> bool:
        """Try to clear stale bond state before startup, then reconnect."""
        if not self._client:
            return False

        address = self.address or (
            self.ble_device.address if self.ble_device else "unknown"
        )
        _LOGGER.debug("Force rebond requested for %s", address)

        unpaired = await self.async_unpair()
        if not unpaired:
            _LOGGER.warning(
                "Force rebond skipped for %s because unpair is unavailable or failed",
                address,
            )
            if not self.connected:
                with contextlib.suppress(Exception):
                    await self._client.connect()
                    _LOGGER.debug(
                        "Recovered connection after failed force rebond for %s", address
                    )
            return False

        # Backends often drop the ACL immediately after unpair.
        if self.connected:
            with contextlib.suppress(Exception):
                await self._client.disconnect()
        await asyncio.sleep(0.3)
        await self._client.connect()
        _LOGGER.debug("Reconnected after force rebond for %s", address)
        return True

    async def async_unpair(self) -> bool:
        """Attempt to remove the current bond if backend supports it."""
        if not self._client or not hasattr(self._client, "unpair"):
            return False

        try:
            unpaired = await self._client.unpair()  # type: ignore[func-returns-value]
        except (BleakError, OSError, TimeoutError, NotImplementedError) as exc:
            _LOGGER.debug("Unpair attempt failed: %s", exc)
        else:
            _LOGGER.debug("Unpair result for %s: %s", self.address, unpaired)
            return unpaired is not False
        return False

    async def async_pair(self) -> bool:
        """Attempt to pair/bond if the backend supports it."""
        if not self._client or not hasattr(self._client, "pair"):
            _LOGGER.debug(
                "Pair skipped for %s because backend has no pair()", self.address
            )
            return False
        try:
            async with asyncio.timeout(90):
                paired = await self._client.pair()  # type: ignore[func-returns-value]
            _LOGGER.debug("Pair result for %s: %s", self.address, paired)
            return paired is not False
        except (
            BleakError,
            OSError,
            TimeoutError,
            NotImplementedError,
        ) as exc:  # pragma: no cover - backend specific
            _LOGGER.debug("Pair attempt failed: %s", exc)
            return False

    async def async_device_info(self) -> dict[str, str]:
        """Read optional Device Information Service fields without requesting pairing."""
        info = {}
        if self.ble4 and self.ble4.meter_id:
            info["model_id"] = self.ble4.meter_id
        for service in getattr(self._services_cache, "services", {}).values():
            if str(service.uuid).lower() != "0000180a-0000-1000-8000-00805f9b34fb":
                continue
            for key, number in (("sw_version", "2a26"), ("model_id", "2a24")):
                if key in info:
                    continue
                try:
                    char = service.get_characteristic(
                        f"0000{number}-0000-1000-8000-00805f9b34fb"
                    )
                    if not char or "read" not in char.properties:
                        continue
                    async with asyncio.timeout(1):
                        raw = await self._client.read_gatt_char(char)
                    value = raw.decode("utf-8").strip("\x00 ")
                except (BleakError, OSError, RuntimeError, ValueError):
                    _LOGGER.debug("Optional device information %s unavailable", number)
                    continue
                if not value or not value.isprintable() or len(value) > 64:
                    continue
                # Do not publish a VIN or Bluetooth address as a model or revision.
                if re.fullmatch(
                    r"[A-Za-z0-9]{17}|(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", value
                ):
                    continue
                info[key] = value
        return info

    async def async_request_mc_info(self) -> bool | None:
        """Request MC info (0x41)."""
        if self.ble4:
            return await self.ble4.refresh(self.async_send)
        # App sends a short 0x41 command (3 bytes total in decompiled code).
        _LOGGER.debug("Requesting MC info")
        await self.async_send(_build_simple_frame(FRAME_MC_INFO))

    async def async_refresh_snapshot(self) -> bool:
        """Wait for usable snapshot data. An ACK alone cannot complete a refresh."""
        if self.ble4:
            return bool(await self.async_request_mc_info())
        await self._exchange(
            self.async_request_mc_info,
            lambda p: (
                p[0] == FRAME_MC_INFO
                and len(p) >= 15
                and p.count(0xFF, 5) != len(p) - 5
                and _has_readings(
                    parse_mc_info(p, self.config, self.last_info_config_flags)
                )
            ),
        )
        return True

    async def async_request_model_info(self) -> None:
        """Request model information (0x03)."""
        _LOGGER.debug("Requesting model info frame 0x03")
        await self.async_send(_build_simple_frame(FRAME_MODEL_INFO))

    async def async_request_optional_probe_0a(self) -> None:
        """Request optional startup probe frame 0x0A."""
        _LOGGER.debug("Requesting optional probe frame 0x0A")
        await self.async_send(_build_simple_frame(FRAME_OPTIONAL_PROBE_0A))

    async def async_send_phone_model(self) -> None:
        """Send phone/client model frame (0x0B)."""
        model = (
            self.config.get("phone_model")
            or self.config.get("client_model")
            or platform.node()
            or "HomeAssistant"
        )
        _LOGGER.debug("Sending phone model info: %s", model)
        await self.async_send(_build_phone_model_frame(str(model)))

    async def async_request_general_setting_capability(self) -> None:
        """Request frame 0x1A (general-setting capability)."""
        _LOGGER.debug("Requesting frame 0x1A general-setting capability")
        await self.async_send(_build_simple_frame(FRAME_GENERAL_SETTING_CAPABILITY))

    async def async_request_mc_info_config(self) -> None:
        """Request frame 0x40 (MC info config flags)."""
        _LOGGER.debug("Requesting frame 0x40 MC info config")
        await self.async_send(_build_simple_frame(FRAME_MC_INFO_CONFIG))

    async def async_request_vehicle_setting_config(self) -> None:
        """Request frame 0x47 (vehicle-setting config flags)."""
        _LOGGER.debug("Requesting frame 0x47 vehicle-setting config")
        await self.async_send(_build_simple_frame(FRAME_VEHICLE_SETTING_CONFIG))

    async def async_request_emc_info(self) -> None:
        """Request EMC vehicle info (0x42)."""
        # Decompiled app sends [0x42, 0x00, 0x01].
        _LOGGER.debug("Requesting EMC info")
        await self.async_send(_build_simple_frame(FRAME_EMC_INFO, tail=0x01))

    async def async_request_common_service(self) -> None:
        """Request common service config (0x1D)."""
        _LOGGER.debug("Requesting common service config")
        await self.async_send(_build_simple_frame(FRAME_COMMON_SERVICE))

    async def async_request_service_indicator(self) -> None:
        """Request service indicator config (0x1E)."""
        _LOGGER.debug("Requesting service indicator config")
        await self.async_send(_build_service_indicator_frame())

    async def async_request_frame_0x45(self) -> None:
        """Request frame 0x45 (riding-log extended metrics)."""
        _LOGGER.debug("Requesting frame 0x45")
        await self.async_send(_build_simple_frame(FRAME_RIDING_LOG_EXT))

    async def async_request_vehicle_settings(self) -> None:
        """Request vehicle settings config (0x48)."""
        _LOGGER.debug("Requesting vehicle settings config")
        await self.async_send(_build_vehicle_settings_frame())

    async def async_request_meter_indication_init(self) -> None:
        """Send the app-observed meter indication init frame (0x08)."""
        _LOGGER.debug("Requesting meter indication init")
        await self.async_send(_build_meter_indication_init_frame())

    async def _send_startup_frame(self, frame_id: int) -> None:
        """Send one startup frame by command ID."""
        if frame_id == FRAME_GENERAL_SETTINGS:
            # Always read settings first. Clock writes are separate, opt-in operations.
            await self.async_request_general_settings()
            return

        if frame_id == FRAME_MC_INFO:
            await self.async_request_mc_info()
        elif frame_id == FRAME_MODEL_INFO:
            await self.async_request_model_info()
        elif frame_id == FRAME_PHONE_MODEL:
            await self.async_send_phone_model()
        elif frame_id == FRAME_GENERAL_SETTING_CAPABILITY:
            await self.async_request_general_setting_capability()
        elif frame_id == FRAME_MC_INFO_CONFIG:
            await self.async_request_mc_info_config()
        elif frame_id == FRAME_VEHICLE_SETTING_CONFIG:
            await self.async_request_vehicle_setting_config()
        elif frame_id == FRAME_EMC_INFO:
            await self.async_request_emc_info()
        elif frame_id == FRAME_COMMON_SERVICE:
            await self.async_request_common_service()
        elif frame_id == FRAME_SERVICE_INDICATOR:
            await self.async_request_service_indicator()
        elif frame_id == FRAME_OPTIONAL_PROBE_0A:
            await self.async_request_optional_probe_0a()
        elif frame_id == FRAME_RIDING_LOG_EXT:
            await self.async_request_frame_0x45()
        elif frame_id == FRAME_VEHICLE_SETTINGS:
            await self.async_request_vehicle_settings()
        elif frame_id == FRAME_METER_INDICATION_INIT:
            await self.async_request_meter_indication_init()
        else:
            await self.async_send(_build_simple_frame(frame_id))

    async def async_startup_sequence(self) -> None:
        """Send the startup frames the app typically emits after connect."""
        startup_delay = float(self.config.get("startup_delay_s", 0))
        if startup_delay > 0:
            _LOGGER.debug("Waiting %ss before startup frames", startup_delay)
            await asyncio.sleep(startup_delay)

        if self.ble4:
            await self.ble4.startup(self.async_send)
            return
        if self._ble4_model:
            raise RuntimeError("Missing BLE4 service")
        startup_source = "default startup frames"
        if self.startup_frame_profiles:
            profile_index = min(
                self._startup_profile_index, len(self.startup_frame_profiles) - 1
            )
            resolved = list(self.startup_frame_profiles[profile_index])
            startup_source = (
                f"profile {profile_index + 1}/{len(self.startup_frame_profiles)}"
            )
        else:
            frames = self.config.get("startup_frames")
            if frames:
                startup_source = "configured startup_frames"
            else:
                frames = DEFAULT_STARTUP_FRAMES
            resolved = _parse_frame_id_list(frames)
        if not resolved:
            _LOGGER.debug("Startup frame list resolved to empty; skipping sequence")
            return
        _LOGGER.debug(
            "Startup sequence resolved (%s frames) from %s: %s",
            len(resolved),
            startup_source,
            ", ".join(f"0x{frame_id:02X}" for frame_id in resolved),
        )
        inter_delay = float(self.config.get("startup_inter_frame_delay_s", 0.2))
        for idx, frame_id in enumerate(resolved):
            if self._should_wait_for_startup_frame(frame_id):
                await self._async_startup_step(frame_id)
            else:
                await self._send_startup_frame(frame_id)
            if idx < len(resolved) - 1 and inter_delay > 0:
                await asyncio.sleep(inter_delay)

    async def _async_startup_step(self, frame_id: int) -> None:
        """Retry missing responses separately from incomplete capability groups."""
        matcher, expected = _startup_response_matcher(
            frame_id, self.config, self.last_info_config_flags
        )
        # Prefer a direct read even when discovery already supplied the block.
        timeouts = incomplete = 0
        while True:
            try:
                # A ZR900S may only announce these blocks in response to EMC.
                # Use one existing retry for the grouped read, never for a write.
                grouped_retry = (
                    timeouts == 1
                    and self.config.get("auto_detect")
                    and frame_id
                    in (
                        FRAME_GENERAL_SETTING_CAPABILITY,
                        FRAME_COMMON_SERVICE,
                        FRAME_MC_INFO_CONFIG,
                    )
                )
                request = FRAME_EMC_INFO if grouped_retry else frame_id
                packet = await self._exchange(
                    lambda: self._send_startup_frame(request), matcher
                )
            except TimeoutError:
                if frame_id in self._grouped_capabilities and not incomplete:
                    return
                if (
                    self.config.get("auto_detect")
                    and frame_id
                    in (
                        FRAME_GENERAL_SETTINGS,
                        FRAME_VEHICLE_SETTINGS,
                        FRAME_SERVICE_INDICATOR,
                    )
                    and any(
                        _has_readings(block)
                        for block in (
                            self.last_mc_info,
                            self.last_riding_log_ext,
                            self.last_riding_log,
                            self.last_riding_log_high,
                        )
                    )
                ):
                    self.optional_timeouts.add(frame_id)
                    _LOGGER.debug(
                        "Continuing with telemetry after optional 0x%02X timed out",
                        frame_id,
                    )
                    return
                if timeouts >= self.startup_retries:
                    raise TimeoutError(f"No {expected} for 0x{frame_id:02X}") from None
                timeouts += 1
                delay = self.startup_retry_delay_s
            else:
                if frame_id not in CONFIG_FRAMES or _parse_capability(packet).get(
                    "config_valid"
                ):
                    return
                if incomplete >= 5:
                    raise TimeoutError(
                        f"Incomplete capability 0x{frame_id:02X} after 5 retries"
                    )
                incomplete += 1
                delay = 0.5
            _LOGGER.debug("Retrying startup request 0x%02X in %.2fs", frame_id, delay)
            await asyncio.sleep(delay)

    async def _exchange(
        self,
        send: Callable[[], Awaitable[None]],
        matches: Callable[[bytes], bool],
    ) -> bytes:
        """Arm the reply before writing so even a synchronous notification is seen."""
        if self._response is not None:
            raise RuntimeError("A BLE5 request is already in progress")
        waiter = asyncio.get_running_loop().create_future()
        self._response = matches, waiter
        try:
            await send()
            async with asyncio.timeout(self.startup_wait_timeout_s):
                result = await waiter
            if result is None or self._stopping:
                raise BleakError("Disconnected")
            return result
        finally:
            self._response = None
            waiter.cancel()

    async def async_confirm_clock_capability(self) -> bool:
        """A grouped announcement can prompt a read, but cannot authorize a write."""
        if FRAME_GENERAL_SETTING_CAPABILITY not in self._grouped_capabilities:
            return True
        try:
            await self._exchange(
                self.async_request_general_setting_capability,
                lambda p: (
                    len(p) >= 15
                    and p[0] == p[3] == FRAME_GENERAL_SETTING_CAPABILITY
                    and _parse_capability(p).get("config_valid") is True
                ),
            )
        except TimeoutError:
            return False
        return FRAME_GENERAL_SETTING_CAPABILITY not in self._grouped_capabilities

    async def async_general_exchange(
        self, request: bytes, *, previous_sequences: tuple[int, ...] = ()
    ) -> bytes:
        """Wait for this settings operation, ignoring delayed replies from prior steps."""
        # Startup and manual reads share the same command and transaction byte.
        # Ignore an exact duplicate, allowing the 8-bit sequence to wrap when
        # the contents have changed since the previous settings read.
        previous = self._last_general_packet
        self._settings_conflict = False
        reply = await self._exchange(
            lambda: self.async_send(request),
            lambda p: (
                len(p) >= 15
                and p[0] == p[3] == FRAME_GENERAL_SETTINGS
                and p[4] == request[2]
                and p != previous
                and p[2] not in previous_sequences
                and p[5:7] in (request[5:7], b"\xff\xff")
            ),
        )

        # Notifications can arrive in a burst while the GATT write is pending.
        # Never copy an obsolete shift-lamp setting into a clock write.
        if self._settings_conflict or reply != self._last_general_packet:
            raise BleakError("Conflicting clock settings replies")
        return reply

    def _should_wait_for_startup_frame(self, frame_id: int) -> bool:
        """Return whether startup should block waiting for this frame response."""
        if frame_id in self.startup_no_wait_frames:
            return False
        if self.startup_wait_frames:
            return frame_id in self.startup_wait_frames
        return self.require_startup_responses

    def advance_startup_profile(self) -> bool:
        """Move to the next configured startup profile if available."""
        if not self.startup_frame_profiles:
            return False
        next_index = self._startup_profile_index + 1
        if next_index >= len(self.startup_frame_profiles):
            return False

        self._startup_profile_index = next_index
        profile = self.startup_frame_profiles[next_index]
        _LOGGER.warning(
            "Switching startup frame profile to %s/%s: %s",
            next_index + 1,
            len(self.startup_frame_profiles),
            ", ".join(f"0x{frame_id:02X}" for frame_id in profile),
        )
        return True

    async def async_request_general_settings(self) -> None:
        """Request general settings (0x1B)."""
        _LOGGER.debug("Requesting general settings")
        await self.async_send(_build_general_settings_request_frame())

    def _handle_notify(
        self, sender: BleakGATTCharacteristic | int, data: bytearray
    ) -> None:
        """Handle notify frames emitted by the BLE characteristics."""
        if self._stopping:
            return
        if self.ble4:
            source = (
                self._notify_handle_to_uuid.get(sender, "")
                if isinstance(sender, int)
                else str(sender.uuid).lower()
            )
            self.ble4.receive(source, bytes(data))
            return
        # Invalidate write prerequisites before parsing. Even a malformed
        # replacement must not leave a previous permission or parked sample live.
        if data and data[0] == FRAME_RIDING_LOG_MID:
            self.stationary_mid = False
        if data and data[0] == FRAME_GENERAL_SETTING_CAPABILITY:
            self.last_general_setting_capability = None
            self.blank_general_capability = False
        if data and data[0] == FRAME_MODEL_INFO:
            self.is_er500 = False
        if (
            data
            and data[0] == FRAME_GENERAL_SETTINGS
            and self._response is not None
            and self._response[1].done()
            and data != self._last_general_packet
        ):
            # The matched read is still awaiting the GATT write completion.
            # Even a truncated second reply makes the shift-lamp value uncertain.
            self._settings_conflict = True
        if len(data) < 3 or len(data) != data[1] + 3:
            _LOGGER.debug("Ignoring malformed BLE5 notification, length=%d", len(data))
            if data and data[0] == FRAME_GENERAL_SETTING_CAPABILITY and self.on_frame:
                # The old permission was revoked above. Also clear its HA display.
                self.on_frame(FRAME_GENERAL_SETTING_CAPABILITY, None, b"")
            return
        payload = bytes(data)
        frame_id = payload[0]
        if self._response is not None:
            matches, waiter = self._response
            if not waiter.done() and matches(payload):
                waiter.set_result(payload)
        if (self.log_all_frames or self.debug) and frame_id != FRAME_MODEL_INFO:
            _LOGGER.debug("Notification frame=0x%02X raw=%s", frame_id, payload.hex())

        parsed = self._parse_notification(frame_id, payload)
        if self.on_frame:
            # Count empty notifications for diagnostics, never as telemetry.
            self.on_frame(frame_id, parsed, payload)

    def _parse_notification(self, frame_id: int, payload: bytes) -> dict | None:
        """Decode complete frames and keep only validated configuration for this session."""
        if frame_id in CONFIG_FRAMES:
            parsed = _parse_capability(payload)
            if not parsed.get("config_valid") or not valid_capability_source(payload):
                return None
            if frame_id == FRAME_GENERAL_SETTING_CAPABILITY and (
                len(payload) not in (15, 25)
                or (payload[3] == frame_id and payload[4] != 0)
            ):
                # Only the known complete blocks and our direct transaction
                # can authorize a clock write. Grouped data still needs a read.
                return None
            if payload[3] == frame_id:
                self._grouped_capabilities.discard(frame_id)
            else:
                self._grouped_capabilities.add(frame_id)
                parsed["grouped"] = True
            if frame_id == FRAME_GENERAL_SETTING_CAPABILITY:
                self.last_general_setting_capability = parsed
                self.blank_general_capability = payload[5:] == b"\xff" * 10
            elif frame_id == FRAME_MC_INFO_CONFIG:
                flags = {key: int(parsed[key]) for key, *_ in _INFO_CONFIG_FIELD_LAYOUT}
                flags.update(
                    {
                        f"flag_{key}": int(parsed[f"flag_{key}"])
                        for key, *_ in VALIDITY_LAYOUT
                    }
                )
                self.last_info_config_flags = flags
                modes, fields = derive_ble5_telemetry_settings(flags)
                if self._profile_fields and not self.config.get("auto_detect"):
                    # Keep manual profile exclusions and explicit IMU / TPMS opt-ins.
                    fields = {
                        key: enabled
                        and (key in OPTIONAL_FIELDS or fields.get(key, False))
                        for key, enabled in self._profile_fields.items()
                    }
                self.config.update(modes, supported_fields=fields)
                self.rpm_mode = modes["rpm_mode"]
                self.wheel_mode = modes["wheel_mode"]
            elif frame_id == FRAME_VEHICLE_SETTING_CONFIG:
                self.last_tuning_config_flags = {
                    key: int(parsed[key]) for key, *_ in _TUNING_CONFIG_FIELD_LAYOUT
                }
            else:
                self.last_common_service_config_flags = {
                    key: int(parsed[key])
                    for key, *_ in _COMMON_SERVICE_CONFIG_FIELD_LAYOUT
                }
            return parsed
        if frame_id == FRAME_GENERAL_SETTINGS:
            if len(payload) < 15:
                return None
            self._last_general_packet = payload
            self.last_general = parse_general_settings(
                payload, self.last_general_setting_capability
            )
            if self.log_1b:
                _LOGGER.debug("General settings: %s", self.last_general)
            return self.last_general
        if frame_id == FRAME_MODEL_INFO:
            self.is_er500 = _is_er500_reply(payload)
            return parse_model_info(payload)
        if frame_id == FRAME_METER_INDICATION_INIT:
            return parse_meter_indication_init(payload)
        if frame_id == FRAME_PHONE_MODEL:
            return parse_phone_model(payload)
        if frame_id == FRAME_EMC_INFO:
            return parse_emc_info(payload)
        if frame_id == FRAME_ACK:
            ack = parse_ack(payload)
            _LOGGER.debug(
                "ACK for %s: %s", ack.get("ack_command_name"), ack.get("result_text")
            )
            return ack
        if frame_id == FRAME_SERVICE_INDICATOR:
            self.last_service_indicator = parse_service_indicator(
                payload, self.config, self.last_common_service_config_flags
            )
            return self.last_service_indicator
        if frame_id == FRAME_VEHICLE_SETTINGS:
            self.last_vehicle_settings = parse_vehicle_settings(
                payload, self.config, self.last_tuning_config_flags
            )
            return self.last_vehicle_settings
        if frame_id == FRAME_RIDING_LOG_MID:
            parsed = parse_riding_log_mid(
                payload, self.rpm_mode, self.wheel_mode, self.config
            )
            if not parsed:
                return None
            # Display scaling truncates small nonzero wheel speeds and engine RPM.
            # Only a complete stationary block can authorize the experimental write.
            self.stationary_mid = (
                payload[5:7] == b"\x05\x18"
                and payload[9:13] == bytes(4)
                and payload[14] == 0
                and all(parsed.get(k) == 0 for k in ("wheel_kph", "rpm", "gear"))
            )
            self.last_riding_log = parsed
            return parsed
        if frame_id == FRAME_MC_INFO:
            if len(payload) < 15 or payload.count(0xFF, 5) == len(payload) - 5:
                return None
            self.last_mc_info = parse_mc_info(
                payload, self.config, self.last_info_config_flags
            )
            return self.last_mc_info
        if frame_id == FRAME_RIDING_LOG_EXT:
            if len(payload) < 21 or payload.count(0xFF, 5) == len(payload) - 5:
                return None
            self.last_riding_log_ext = parse_riding_log_ext(
                payload, self.config, self.last_info_config_flags
            )
            return self.last_riding_log_ext
        if frame_id == FRAME_RIDING_LOG_HIGH:
            if len(payload) < 45 or payload.count(0xFF, 3) == len(payload) - 3:
                return None
            if not self.config.get("auto_detect") and not any(
                self.config.get("supported_fields", {}).get(k) for k in HIGH_RATE_FIELDS
            ):
                return None
            self.last_riding_log_high = parse_riding_log_high(
                payload, {} if self.config.get("auto_detect") else self.config
            )
            return self.last_riding_log_high
        if frame_id == FRAME_STATUS_REPORT:
            return parse_status_report(payload)
        return None


def _has_readings(block: dict | None) -> bool:
    """Exclude protocol metadata and empty blocks from telemetry checks."""
    return bool(block) and any(
        value is not None
        and key not in ("frame", "payload_len", "sequence", "related_command")
        for key, value in block.items()
    )


def _parse_capability(payload: bytes) -> dict:
    return {
        FRAME_MC_INFO_CONFIG: parse_info_config_flags,
        FRAME_GENERAL_SETTING_CAPABILITY: parse_general_setting_capability,
        FRAME_COMMON_SERVICE: parse_common_service_config_flags,
        FRAME_VEHICLE_SETTING_CONFIG: parse_tuning_config_flags,
    }[payload[0]](payload)


def _startup_response_matcher(
    command_id: int, cfg: dict | None = None, info_flags: dict[str, int] | None = None
) -> tuple[Callable[[bytes], bool], str]:
    """Return a predicate and description for startup response matching."""

    def matches(payload: bytes) -> bool:
        if len(payload) < 5 or len(payload) != payload[1] + 3:
            return False
        if command_id in CONFIG_FRAMES:
            return payload[0] == command_id and valid_capability_source(payload)
        if payload[0] == FRAME_ACK:
            return payload[3] == command_id
        if command_id == FRAME_RIDING_LOG_EXT:
            # A proxy can lose the ACK while forwarding the requested stream.
            # Only actual readings from this log may substitute for that ACK.
            return (
                payload[0] == command_id
                and len(payload) >= 21
                and _has_readings(parse_riding_log_ext(payload, cfg or {}, info_flags))
            )
        if command_id in {
            FRAME_PHONE_MODEL,
            FRAME_METER_INDICATION_INIT,
            FRAME_EMC_INFO,
        }:
            return False
        return payload[0] == command_id

    expected = "capability data" if command_id in CONFIG_FRAMES else "matching reply"
    return matches, expected


def _auto_choose(raw: int, scaled: int, high: int = 20000, max_ok: int = 15000) -> int:
    """Pick a plausible value between two interpretations."""
    if raw > high and scaled <= max_ok:
        return scaled
    if raw == 0 and scaled > 0:
        return scaled
    return raw


def _build_simple_frame(frame_id: int, *, tail: int = 0x00) -> bytes:
    """Build a simple 3-byte frame used by multiple requests."""
    return bytes([frame_id & 0xFF, 0x00, tail & 0xFF])


def _build_service_indicator_frame() -> bytes:
    """Build the 0x1E service indicator request frame."""
    frame = bytearray([0xFF] * 45)
    frame[0] = FRAME_SERVICE_INDICATOR
    frame[1] = 0x2A
    frame[2] = 0x01
    frame[5] = 0x05
    frame[6] = 0x0C
    frame[7] = 0x00
    frame[15] = 0x05
    frame[16] = 0x0D
    frame[17] = 0x00
    frame[25] = 0x05
    frame[26] = 0x0E
    frame[27] = 0x00
    return bytes(frame)


def _build_vehicle_settings_frame() -> bytes:
    """Build the 0x48 vehicle settings request frame."""
    frame = bytearray([0xFF] * 45)
    frame[0] = FRAME_VEHICLE_SETTINGS
    frame[1] = 0x2A
    frame[2] = 0x00
    frame[5] = 0x05
    frame[6] = 0x09
    frame[7] = 0x00
    return bytes(frame)


def _build_general_settings_request_frame() -> bytes:
    """Build the 0x1B general settings request frame."""
    frame = bytearray([0xFF] * 15)
    frame[0] = FRAME_GENERAL_SETTINGS
    frame[1] = 0x0C
    frame[2] = 0x00
    frame[3] = 0xFF
    frame[4] = 0xFF
    frame[5] = 0x05
    frame[6] = 0x0A
    frame[7] = 0x00
    return bytes(frame)


def _build_meter_indication_init_frame() -> bytes:
    """Build the app-observed 0x08 meter indication init frame."""
    return bytes(
        [
            FRAME_METER_INDICATION_INIT,
            0x0C,
            0x00,
            0xFF,
            0xFF,
            0x0A,
            0x08,
            0x01,
            0x78,
            0x03,
            0xE8,
            0x00,
            0xC8,
            0x00,
            0x64,
        ]
    )


def _build_phone_model_frame(model: str) -> bytes:
    """Build the 0x0B phone/client model frame."""
    # App capture uses 0x00 padding for unused model bytes with 0xFF 0xFF header.
    data = bytearray([0x00] * 35)
    data[0] = FRAME_PHONE_MODEL
    data[1] = 0x20
    data[2] = 0x00
    data[3] = 0xFF
    data[4] = 0xFF

    raw = model.encode("utf-8", errors="ignore")
    max_chunks = 3
    chunk_size = 8
    for chunk_index in range(max_chunks):
        start = chunk_index * chunk_size
        if start >= len(raw):
            break
        chunk = raw[start : start + chunk_size]
        base = 5 + chunk_index * 10
        data[base] = 0x05
        data[base + 1] = chunk_index + 1
        data[base + 2 : base + 2 + len(chunk)] = chunk
    return bytes(data)


def _choose_in_range(
    a: float | None, b: float | None, low: float, high: float
) -> float | None:
    if a is not None and low <= a <= high:
        return a
    if b is not None and low <= b <= high:
        return b
    return a if a is not None else b


def parse_rpm(data: bytes, mode: str) -> int | None:
    """Parse engine RPM from frame data."""
    if len(data) < 13 or data[11:13] == b"\xff\xff":
        return None
    raw0 = ((data[11] & 0x7F) << 8) | (data[12] & 0xFF)
    scaled_quarter = int((((data[11] & 0xFF) << 8) | (data[12] & 0xFF)) * 0.25)

    if mode == "raw":
        return raw0
    if mode == "quarter":
        return scaled_quarter
    return _auto_choose(raw0, scaled_quarter)


def parse_wheel_speed_kph(data: bytes, mode: str) -> int | None:
    """Parse wheel speed in kph from frame data."""
    if len(data) < 11 or data[9:11] == b"\xff\xff":
        return None
    raw = ((data[9] & 0xFF) << 8) | (data[10] & 0xFF)
    scaled = int(raw * 0.01220703125)
    raw1 = ((data[9] & 0x01) << 8) | (data[10] & 0xFF)

    if mode == "raw":
        return raw
    if mode == "scaled":
        return scaled
    if mode == "raw1":
        return raw1
    if 0 <= scaled <= 300:
        return scaled
    if 0 <= raw1 <= 300:
        return raw1
    return scaled


def _u8(data: bytes, idx: int) -> int | None:
    """Return an unsigned byte or None if out of range."""
    if idx >= len(data):
        return None
    return data[idx] & 0xFF


def _parse_status_fuel_injection(
    data: bytes, mode: str
) -> tuple[float | None, float | None, float | None]:
    """Parse fuel injection status and return (value, raw, scaled)."""
    if len(data) <= 8 or data[7:9] == b"\xff\xff":
        return None, None, None
    raw = ((data[7] & 0xFF) << 8) | (data[8] & 0xFF)
    raw_val = raw * 1e-4
    scaled_val = raw_val * 100.0 / 140.0
    if mode == "scale_a":
        return raw_val, raw_val, scaled_val
    if mode == "scale_b":
        return scaled_val, raw_val, scaled_val
    return _choose_in_range(raw_val, scaled_val, 0.0, 1.0), raw_val, scaled_val


def _parse_throttle(
    data: bytes, mode: str
) -> tuple[float | None, float | None, float | None]:
    """Parse throttle and return (value, rider, mechanical)."""
    # Mechanical throttle can legitimately use 255 for a fully open throttle.
    if (
        len(data) <= 14
        or data[7:15] == b"\xff" * 8
        or (mode == "rider" and data[14] > 128)
    ):
        return None, None, None
    rider = (data[14] & 0xFF) * 0.78125
    mecha = (data[14] & 0xFF) * 0.3921568627
    if mode == "rider":
        return rider, rider, mecha
    if mode == "mecha":
        return mecha, rider, mecha
    return _choose_in_range(mecha, rider, 0.0, 100.0), rider, mecha


def _parse_accel(data: bytes, mode: str) -> float | None:
    """Parse acceleration in g."""
    if len(data) <= 18 or data[17:19] == b"\xff\xff":
        return None
    raw = ((data[17] & 0x01) << 8) | (data[18] & 0xFF)
    accel_a = raw * 0.01 - 2.0
    accel_b = raw * 0.01
    if mode == "minus2":
        return accel_a
    if mode == "raw":
        return accel_b
    return _choose_in_range(accel_a, accel_b, -5.0, 5.0)


def _parse_lean(data: bytes, mode: str) -> float | None:
    """Parse lean angle in degrees."""
    if len(data) <= 20 or data[19:21] == b"\xff\xff":
        return None
    raw0 = ((data[19] & 0x07) << 8) | (data[20] & 0xFF)
    raw1 = ((data[19] & 0x0F) << 8) | (data[20] & 0xFF)
    lean_a = raw0 * 0.1953125 - 100.0
    lean_b = raw1 * 0.1
    if mode == "minus100":
        return lean_a
    if mode == "raw":
        return lean_b
    return _choose_in_range(lean_a, lean_b, -90.0, 90.0)


def _parse_wheelie(data: bytes, mode: str) -> tuple[int | None, float | None]:
    """Parse wheelie flag and wheelie angle."""
    wheelie_flag = (data[21] & 0x03) if len(data) > 21 and data[21] != 0xFF else None
    if len(data) <= 23 or data[22:24] == b"\xff\xff":
        return wheelie_flag, None
    raw0 = ((data[22] & 0x07) << 8) | (data[23] & 0xFF)
    raw1 = ((data[22] & 0x0F) << 8) | (data[23] & 0xFF)
    ang_a = raw0 * 0.09765625
    ang_b = raw1 * 0.1
    if mode == "scale09765625":
        return wheelie_flag, ang_a
    if mode == "scale0.1":
        return wheelie_flag, ang_b
    return wheelie_flag, _choose_in_range(ang_a, ang_b, 0.0, 60.0)


def _parse_tcs_levels(data: bytes) -> tuple[int | None, int | None]:
    """Parse TCS high/low nibble levels."""
    if len(data) <= 24 or data[24] == 0xFF:
        return None, None
    return (data[24] & 0xF0) >> 4, data[24] & 0x0F


def _parse_torque_pair(
    data: bytes, idx_hi: int, idx_lo: int, mode: str
) -> tuple[int | None, int | None, int | None]:
    """Parse torque pair values."""
    if len(data) <= idx_lo or data[idx_hi] == data[idx_lo] == 0xFF:
        return None, None, None
    raw0 = ((data[idx_hi] & 0x3F) << 8) | (data[idx_lo] & 0xFF)
    raw1 = ((data[idx_hi] & 0x0F) << 8) | (data[idx_lo] & 0xFF)
    val0 = int(raw0 * 0.2)
    val1 = raw1
    if mode == "scaled":
        return val0, val0, val1
    if mode == "raw":
        return val1, val0, val1
    return _auto_choose(val1, val0, high=5000, max_ok=2000), val0, val1


def _parse_abs_statuses(
    data: bytes,
) -> tuple[int | None, int | None, int | None, int | None]:
    """Parse ABS status flags."""
    if len(data) <= 37:
        return None, None, None, None
    b35 = _u8(data, 35)
    b36 = _u8(data, 36)
    b37 = _u8(data, 37)
    if (
        b35 is None
        or b36 is None
        or b37 is None
        or b35 == 0xFF
        or b36 == 0xFF
        or b37 == 0xFF
    ):
        return None, None, None, None
    abs_cpl_insp_mode = (b37 & 0x10) >> 4
    abs_system_error = (b37 & 0x0C) >> 2
    abs_front_status = b37 & 0x01
    abs_rear_status = (b37 & 0x02) >> 1
    return abs_cpl_insp_mode, abs_system_error, abs_front_status, abs_rear_status


def _parse_front_brake_pressure(data: bytes) -> float | None:
    """Parse front brake pressure."""
    if len(data) <= 39:
        return None
    b35 = _u8(data, 35)
    b36 = _u8(data, 36)
    b39 = _u8(data, 39)
    if (
        b35 is None
        or b36 is None
        or b39 is None
        or b35 == 0xFF
        or b36 == 0xFF
        or b39 == 0xFF
    ):
        return None
    return b39 * 0.1953125


def _parse_abs_target_indicator(
    data: bytes,
) -> tuple[int | None, int | None, int | None]:
    """Parse ABS target/indicator and switching info."""
    if len(data) <= 48:
        return None, None, None
    b45 = _u8(data, 45)
    b46 = _u8(data, 46)
    b47 = _u8(data, 47)
    b48 = _u8(data, 48)
    if b45 is None or b46 is None or b47 is None:
        return None, None, None
    abs_target = None
    abs_indicator = None
    switching_info = None
    if b45 != 0xFF and b46 != 0xFF and b47 != 0xFF:
        abs_target = (b47 & 0xE0) >> 5
        abs_indicator = b47 & 0x07
        if b48 not in (None, 0xFF):
            switching_info = b48 & 0x01
    return abs_target, abs_indicator, switching_info


def parse_riding_log_mid(
    data: bytes, rpm_mode: str, wheel_mode: str, cfg: dict
) -> dict:
    """Parse frame 0x4A (Riding Log Mid)."""
    if len(data) < 15 or 0xFF in data[5:7] or data.count(0xFF, 7) == len(data) - 7:
        return {}
    rpm = parse_rpm(data, rpm_mode)
    wheel_kph = parse_wheel_speed_kph(data, wheel_mode)
    supported = cfg.get("supported_fields", {})
    throttle_mode = cfg.get("throttle_mode", "auto")
    status_mode = cfg.get("status_fuel_injection_mode", "auto")
    accel_mode = cfg.get("accel_mode", "auto")
    lean_mode = cfg.get("lean_mode", "auto")
    wheelie_angle_mode = cfg.get("wheelie_angle_mode", "auto")
    rider_torque_mode = cfg.get("rider_torque_mode", "auto")
    engine_torque_request_mode = cfg.get("engine_torque_request_mode", "auto")
    engine_torque_actual_mode = cfg.get("engine_torque_actual_mode", "auto")

    gear = data[13] & 0x0F
    if gear == 0x0F:
        gear = None

    (
        status_fuel_injection,
        status_fuel_injection_raw,
        status_fuel_injection_scaled,
    ) = _parse_status_fuel_injection(data, status_mode)

    throttle, throttle_rider, throttle_mecha = _parse_throttle(data, throttle_mode)
    accel = _parse_accel(data, accel_mode)
    lean = _parse_lean(data, lean_mode)
    wheelie_flag, wheelie_angle = _parse_wheelie(data, wheelie_angle_mode)
    tcs_level_hb, tcs_level_lb = _parse_tcs_levels(data)

    (
        rider_torque_request,
        rider_torque_request_scaled,
        rider_torque_request_raw,
    ) = _parse_torque_pair(data, 27, 28, rider_torque_mode)
    (
        engine_torque_request,
        engine_torque_request_scaled,
        engine_torque_request_raw,
    ) = _parse_torque_pair(data, 29, 30, engine_torque_request_mode)
    (
        engine_torque_actual,
        engine_torque_actual_scaled,
        engine_torque_actual_raw,
    ) = _parse_torque_pair(data, 31, 32, engine_torque_actual_mode)

    (
        abs_cpl_insp_mode,
        abs_system_error,
        abs_front_status,
        abs_rear_status,
    ) = _parse_abs_statuses(data)

    front_brake_pressure = _parse_front_brake_pressure(data)
    abs_target, abs_indicator, switching_info = _parse_abs_target_indicator(data)

    payload = {
        "frame": "0x4A",
        "status_fuel_injection": status_fuel_injection,
        "status_fuel_injection_raw": status_fuel_injection_raw,
        "status_fuel_injection_scaled": status_fuel_injection_scaled,
        "rpm": rpm,
        "wheel_kph": wheel_kph,
        "gear": gear,
        "throttle": throttle,
        "throttle_rider": throttle_rider,
        "throttle_mecha": throttle_mecha,
        "lean_deg": lean,
        "accel_g": accel,
        "wheelie_flag": wheelie_flag,
        "wheelie_angle": wheelie_angle,
        "tcs_level_hb": tcs_level_hb,
        "tcs_level_lb": tcs_level_lb,
        "rider_torque_request": rider_torque_request,
        "rider_torque_request_scaled": rider_torque_request_scaled,
        "rider_torque_request_raw": rider_torque_request_raw,
        "engine_torque_request": engine_torque_request,
        "engine_torque_request_scaled": engine_torque_request_scaled,
        "engine_torque_request_raw": engine_torque_request_raw,
        "engine_torque_actual": engine_torque_actual,
        "engine_torque_actual_scaled": engine_torque_actual_scaled,
        "engine_torque_actual_raw": engine_torque_actual_raw,
        "abs_cpl_insp_mode": abs_cpl_insp_mode,
        "abs_system_error": abs_system_error,
        "abs_front_status": abs_front_status,
        "abs_rear_status": abs_rear_status,
        "front_brake_pressure": front_brake_pressure,
        "abs_target": abs_target,
        "abs_indicator": abs_indicator,
        "switching_info": switching_info,
    }

    # The application stores all but the front caliper pressure as raw codes.
    if len(data) >= 42 and 0xFF not in data[35:37]:
        for index, name in (
            (38, "front_brake_master"),
            (40, "rear_brake_master"),
            (41, "rear_brake_caliper"),
        ):
            payload[name] = data[index] if data[index] != 0xFF else None
    if len(data) >= 79 and 0xFF not in data[75:77]:
        payload["steering_damping"] = data[77] if data[77] != 0xFF else None
        for bit, key in enumerate(
            (
                "steering_damper_ecu",
                "steering_damper_status",
                "steering_damper_calibration",
            )
        ):
            payload[key] = (data[78] >> bit) & 1 if data[78] != 0xFF else None
    if len(data) >= 88 and 0xFF not in data[85:87]:
        payload["cruise_operation"] = (data[87] >> 1) & 1 if data[87] != 0xFF else None
        payload["cruise_mode"] = data[87] & 1 if data[87] != 0xFF else None
        if len(data) >= 89:
            payload["cruise_set_speed"] = data[88] if data[88] != 0xFF else None

    for key, is_supported in supported.items():
        if not is_supported and key in payload:
            payload[key] = None

    return payload


def parse_info_config_flags(data: bytes) -> dict[str, int | str | bool | None]:
    """Parse frame 0x40 info_config support/scaling flags (Ble5Value.i)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x40"}
    if len(data) < 35:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    for name, index, mask, shift in _INFO_CONFIG_FIELD_LAYOUT:
        mode = (data[index] & mask) >> shift
        out[name] = mode
        out[f"{name}_supported"] = mode in (0, 1) or (
            name == "wheel_speed" and mode == 2
        )

    for key, index, bit, *_ in VALIDITY_LAYOUT:
        out[f"flag_{key}"] = (data[index] >> bit) & 1

    # Check all three configuration groups.
    config_retry_required = needs_config_retry(data, 3)
    out["config_retry_required"] = config_retry_required
    out["config_valid"] = not config_retry_required

    supported_names = [
        name for name, _, _, _ in _INFO_CONFIG_FIELD_LAYOUT if out[f"{name}_supported"]
    ]
    unsupported_names = [
        name
        for name, _, _, _ in _INFO_CONFIG_FIELD_LAYOUT
        if isinstance(out.get(name), int) and out[name] == 3
    ]
    out["supported_count"] = len(supported_names)
    out["unsupported_count"] = len(unsupported_names)
    out["supported_fields"] = ",".join(supported_names) if supported_names else None
    out["unsupported_fields"] = (
        ",".join(unsupported_names) if unsupported_names else None
    )
    return out


def parse_tuning_config_flags(data: bytes) -> dict[str, int | str | bool | None]:
    """Parse frame 0x47 tuning-config support flags (Ble5Value.y)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x47"}
    if len(data) < 25:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    out["config_retry_required"] = needs_config_retry(data, 2)
    out["config_valid"] = not out["config_retry_required"]
    requires_zero = {
        "kqs",
        "kebc",
        "kecs_preload_mode",
        "kecs_mode",
        "kecs_load_adjustment",
        "kecs_damping_frCom",
        "kecs_damping_frTen",
        "kecs_damping_rrCom",
        "kecs_damping_rrTen",
    }
    supports_012 = {"ktrc"}
    supports_01 = {
        "tuning_capability_fiEcu",
        "riding_mode",
        "power",
        "tuning_capability_meter",
    }

    supported_names: list[str] = []
    unsupported_names: list[str] = []
    for name, index, mask, shift in _TUNING_CONFIG_FIELD_LAYOUT:
        mode = (data[index] & mask) >> shift
        out[name] = mode

        if name in requires_zero:
            is_supported = mode == 0
        elif name in supports_012:
            is_supported = mode in (0, 1, 2)
        elif name in supports_01:
            is_supported = mode in (0, 1)
        else:
            is_supported = mode in (0, 1)
        out[f"{name}_supported"] = is_supported

        if is_supported:
            supported_names.append(name)
        else:
            unsupported_names.append(name)

    out["supported_count"] = len(supported_names)
    out["unsupported_count"] = len(unsupported_names)
    out["supported_fields"] = ",".join(supported_names) if supported_names else None
    out["unsupported_fields"] = (
        ",".join(unsupported_names) if unsupported_names else None
    )
    return out


def parse_common_service_config_flags(
    data: bytes,
) -> dict[str, int | str | bool | None]:
    """Parse frame 0x1D common-service config support flags (Ble5Value.u)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x1D"}
    if len(data) < 15:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    capability_fields = {
        "kawasaki_service_setting_capability",
        "user_setting_capability",
        "oil_change_setting_capability",
    }

    supported_names: list[str] = []
    unsupported_names: list[str] = []
    for name, index, mask, shift in _COMMON_SERVICE_CONFIG_FIELD_LAYOUT:
        mode = (data[index] & mask) >> shift
        out[name] = mode
        if name in capability_fields:
            is_supported = mode in (0, 1)
        else:
            is_supported = mode == 0
        out[f"{name}_supported"] = is_supported
        if is_supported:
            supported_names.append(name)
        else:
            unsupported_names.append(name)

    config_retry_required = needs_config_retry(data, 1)
    out["config_retry_required"] = config_retry_required
    out["config_valid"] = not config_retry_required
    out["kawasaki_service_supported"] = (
        (out.get("kawasaki_service_setting_capability") in (0, 1))
        and (out.get("kawasaki_service_notify") == 0)
        and (out.get("kawasaki_service_month") == 0)
        and (out.get("kawasaki_service_day") == 0)
        and (out.get("kawasaki_service_year") == 0)
        and (out.get("kawasaki_service_distance") == 0)
    )
    out["rider_setting_supported"] = (
        (out.get("user_setting_capability") in (0, 1))
        and (out.get("user_setting_notify") == 0)
        and (out.get("user_setting_month") == 0)
        and (out.get("user_setting_day") == 0)
        and (out.get("user_setting_year") == 0)
        and (out.get("user_setting_distance") == 0)
    )
    out["oil_change_supported"] = (
        (out.get("oil_change_setting_capability") in (0, 1))
        and (out.get("oil_change_notify") == 0)
        and (out.get("oil_change_month") == 0)
        and (out.get("oil_change_day") == 0)
        and (out.get("oil_change_year") == 0)
        and (out.get("oil_change_distance") == 0)
    )
    out["supported_count"] = len(supported_names)
    out["unsupported_count"] = len(unsupported_names)
    out["supported_fields"] = ",".join(supported_names) if supported_names else None
    out["unsupported_fields"] = (
        ",".join(unsupported_names) if unsupported_names else None
    )
    return out


def parse_mc_info_flags(data: bytes) -> dict[str, int | str]:
    """Parse frame 0x41 feature flags used to gate optional telemetry fields."""
    out: dict[str, int | str] = {"frame": "0x41"}
    if len(data) <= 31:
        out["error"] = "short"
        return out

    # Mirrors BLE5.Ble5Value.i.b(...) for fields used by frame 0x45 parsing.
    total_distance_flag = (data[7] & 0xC0) >> 6
    instant_fuel_flag = (data[31] & 0x0C) >> 2

    out["total_distance_traveled"] = total_distance_flag
    out["engine_fuel_rate"] = (data[7] & 0x0C) >> 2
    out["engine_water_temperature"] = (data[8] & 0xC0) >> 6
    out["engine_oil_temperature"] = (data[8] & 0x30) >> 4
    out["inlet_air_temperature"] = (data[8] & 0x0C) >> 2
    out["odometer"] = (data[27] & 0xC0) >> 6
    out["instant_fuel_consumption"] = instant_fuel_flag
    return out


def _apply_validity(data: bytes, out: dict, flags: dict, *, extended: bool) -> None:
    """Honor advertised meter flags only. Extended meter data starts 30 bytes later."""
    for key, _, _, index, bit in VALIDITY_LAYOUT:
        if key not in out or flags.get(f"flag_{key}") != 0:
            continue
        if extended and key != "instant_fuel_consumption":
            index += 30
        if len(data) > index and data[index] & (1 << bit):
            out[key] = None


def parse_mc_info(
    data: bytes,
    cfg: dict,
    info_flags: dict[str, int] | None = None,
) -> dict[str, float | int | str | None]:
    """Parse frame 0x41 (MC info / vehicle snapshot)."""
    out: dict[str, float | int | str | None] = {"frame": "0x41"}
    supported = cfg.get("supported_fields", {})
    config_flags = cfg.get("info_config_flags") or {}

    def gate(flag: str, expected: int = 0) -> bool:
        value: int | None = None
        if info_flags and flag in info_flags and isinstance(info_flags[flag], int):
            value = info_flags[flag]
        elif flag in config_flags and isinstance(config_flags[flag], int):
            value = config_flags[flag]
        # If the config gate is unknown, parse opportunistically.
        return value is None or value == expected

    total_fuel_consumed: float | None = None
    if len(data) > 10 and gate("total_fuel_consumed", 0):
        raw = (
            ((data[7] & 0xFF) << 24)
            | ((data[8] & 0xFF) << 16)
            | ((data[9] & 0xFF) << 8)
            | (data[10] & 0xFF)
        )
        total_fuel_consumed = raw * 0.01 if raw != 0xFFFFFFFF else None

    ecu_battery12v: float | None = None
    if len(data) > 14 and data[14] != 0xFF and gate("ecu_battery12V", 0):
        ecu_battery12v = ((data[14] & 0xFF) * 20.0) / 256.0

    odometer: int | None = None
    if len(data) > 29 and data[27:30] != b"\xff" * 3 and gate("odometer", 0):
        odometer = (
            ((data[27] & 0x0F) << 16) | ((data[28] & 0xFF) << 8) | (data[29] & 0xFF)
        )

    fuel_gauge: int | None = None
    if len(data) > 30 and (gate("fuel_gauge", 0) or gate("fuel_gauge", 1)):
        fuel_gauge = data[30] & 0x0F
        if fuel_gauge == 15:
            fuel_gauge = None

    average_fuel_mileage: float | None = None
    if len(data) > 33 and gate("average_fuel_mileage", 0):
        raw = ((data[32] & 0x03) << 8) | (data[33] & 0xFF)
        average_fuel_mileage = raw * 0.1 if raw != 1023 else None

    meter_battery12v: float | None = None
    if len(data) > 34 and data[34] != 0xFF and gate("meter_battery12V", 0):
        meter_battery12v = (data[34] & 0xFF) * 0.1

    trip_a: float | None = None
    if len(data) > 39 and gate("tripA", 0):
        raw = ((data[37] & 0x01) << 16) | ((data[38] & 0xFF) << 8) | (data[39] & 0xFF)
        trip_a = raw * 0.1 if raw != 0x1FFFF else None

    trip_b: float | None = None
    if len(data) > 42 and gate("tripB", 0):
        raw = ((data[40] & 0x01) << 16) | ((data[41] & 0xFF) << 8) | (data[42] & 0xFF)
        trip_b = raw * 0.1 if raw != 0x1FFFF else None

    average_speed: int | None = None
    if len(data) > 43 and gate("average_speed", 0):
        average_speed = data[43] & 0xFF

    outer_air_temperature: int | None = None
    if len(data) > 44 and gate("outer_air_temperature", 0):
        outer_air_temperature = (data[44] & 0xFF) - 60

    range_symbol: int | None = None
    if len(data) > 47 and data[47] != 0xFF and gate("range_symbol", 0):
        range_symbol = (data[47] & 0x30) >> 4

    range_value: int | None = None
    if len(data) > 48 and gate("range", 0):
        range_value = ((data[47] & 0x03) << 8) | (data[48] & 0xFF)
        if range_value == 1023:
            range_value = None

    fuel_consumption: float | None = None
    if len(data) > 50 and gate("fuel_consumption", 0):
        raw = ((data[49] & 0x03) << 8) | (data[50] & 0xFF)
        fuel_consumption = raw * 0.1 if raw != 1023 else None

    total_time: int | None = None
    if len(data) > 52 and gate("total_time", 0):
        total_time = ((data[51] & 0x1F) << 8) | (data[52] & 0xFF)

    out.update(
        {
            "total_fuel_consumed": total_fuel_consumed,
            "ecu_battery12V": ecu_battery12v,
            "odometer": odometer,
            "fuel_gauge": fuel_gauge,
            "average_fuel_mileage": average_fuel_mileage,
            "meter_battery12V": meter_battery12v,
            "tripA": trip_a,
            "tripB": trip_b,
            "average_speed": average_speed,
            "outer_air_temperature": outer_air_temperature,
            "range_symbol": range_symbol,
            "range": range_value,
            "fuel_consumption": fuel_consumption,
            "total_time": total_time,
        }
    )

    flags = info_flags or config_flags
    for key, index, mask in (
        ("max_lean_left", 53, 127),
        ("max_lean_right", 54, 127),
        ("fuel_notification", 31, 15),
    ):
        if flags.get(key) == 0:
            # A shorter 0x41 replaces the previous snapshot. Do not retain
            # optional values just because their bytes were omitted this time.
            raw = data[index] & mask if len(data) > index else mask
            out[key] = raw if raw != mask else None
    _apply_validity(data, out, flags, extended=False)
    for key, sentinel in (
        ("odometer", 0xFFFFF),
        ("average_speed", 255),
        ("outer_air_temperature", 195),
        ("total_time", 8191),
    ):
        if out[key] == sentinel:
            out[key] = None
    for key, is_supported in supported.items():
        if not is_supported and key in out:
            out[key] = None
    return out


def parse_riding_log_ext(
    data: bytes, cfg: dict, info_flags: dict[str, int] | None = None
) -> dict[str, float | int | str | None]:
    """Parse frame 0x45 (riding-log extended metrics)."""
    out: dict[str, float | int | str | None] = {"frame": "0x45"}
    supported = cfg.get("supported_fields", {})
    config_flags = cfg.get("info_config_flags") or {}

    def gate(flag: str | tuple[str, ...], expected: int) -> bool:
        keys = (flag,) if isinstance(flag, str) else flag
        value: int | None = None
        for key in keys:
            if info_flags and key in info_flags and isinstance(info_flags[key], int):
                value = info_flags[key]
                break
        if value is None:
            for key in keys:
                if key in config_flags and isinstance(config_flags[key], int):
                    value = config_flags[key]
                    break
        # If we do not know the gate flag, parse opportunistically.
        return value is None or value == expected

    total_distance_traveled: float | None = None
    if len(data) > 10 and gate("total_distance_traveled", 0):
        raw = (
            ((data[7] & 0xFF) << 24)
            | ((data[8] & 0xFF) << 16)
            | ((data[9] & 0xFF) << 8)
            | (data[10] & 0xFF)
        )
        total_distance_traveled = raw * 0.1 if raw != 0xFFFFFFFF else None

    engine_fuel_rate: float | None = None
    if len(data) > 12 and gate("engine_fuel_rate", 0):
        raw = ((data[11] & 0xFF) << 8) | (data[12] & 0xFF)
        engine_fuel_rate = raw * 0.02 if raw != 65535 else None

    water_temperature: int | None = None
    if len(data) > 17 and gate("engine_water_temperature", 1):
        raw = data[17] & 0xFF
        water_temperature = None if raw == 0xFF else raw - 40

    oil_temperature: int | None = None
    if len(data) > 19 and gate("engine_oil_temperature", 1):
        raw = data[19] & 0xFF
        oil_temperature = None if raw == 0xFF else raw - 60

    inlet_air_temperature: int | None = None
    if len(data) > 20 and gate("inlet_air_temperature", 1):
        raw = data[20] & 0xFF
        inlet_air_temperature = None if raw == 0xFF else raw - 40

    instant_fuel_consumption: float | None = None
    if len(data) > 28 and gate("instant_fuel_consumption", 0):
        raw = ((data[27] & 0x03) << 8) | (data[28] & 0xFF)
        instant_fuel_consumption = raw * 0.1 if raw != 1023 else None

    tire_pressure_fr: float | None = None
    tire_pressure_rr: float | None = None
    air_pressure_drop_fr: int | None = None
    air_pressure_drop_rr: int | None = None
    low_battery_voltage_fr: int | None = None
    low_battery_voltage_rr: int | None = None

    if len(data) > 49:
        tpms_disabled = 0xFF in data[45:47]
        front_raw = data[47] & 0xFF
        rear_raw = data[48] & 0xFF

        if not tpms_disabled and front_raw != 0xFF:
            tire_pressure_fr = (front_raw * 1.373) + 100.0
        if not tpms_disabled and rear_raw != 0xFF:
            tire_pressure_rr = (rear_raw * 1.373) + 100.0

        if not tpms_disabled and data[49] != 0xFF:
            warn = data[49] & 0xFF
            air_pressure_drop_fr = warn & 0x01
            air_pressure_drop_rr = (warn >> 1) & 0x01
            low_battery_voltage_fr = (warn >> 2) & 0x01
            low_battery_voltage_rr = (warn >> 3) & 0x01

    # An omitted or empty meter block must not erase the 0x41 snapshot.
    # The supported fields on the longer 0x45 have different end offsets.
    if len(data) >= 60 and data[55:57] != b"\xff\xff" and data[57:65].strip(b"\xff"):
        if gate("odometer", 0) and data[57:60] != b"\xff" * 3:
            out["odometer"] = ((data[57] & 0x0F) << 16) | (data[58] << 8) | data[59]
        if len(data) >= 61 and (gate("fuel_gauge", 0) or gate("fuel_gauge", 1)):
            gauge = data[60] & 0x0F
            out["fuel_gauge"] = gauge if gauge != 15 else None
        if len(data) >= 64 and gate("average_fuel_mileage", 0):
            mileage = ((data[62] & 3) << 8) | data[63]
            out["average_fuel_mileage"] = mileage * 0.1 if mileage != 1023 else None
        if len(data) >= 65 and gate("meter_battery12V", 0):
            out["meter_battery12V"] = data[64] * 0.1 if data[64] != 0xFF else None

    out.update(
        {
            "total_distance_traveled": total_distance_traveled,
            "engine_fuel_rate": engine_fuel_rate,
            "water_temperature": water_temperature,
            "oil_temperature": oil_temperature,
            "inlet_air_temperature": inlet_air_temperature,
            "instant_fuel_consumption": instant_fuel_consumption,
            "tire_pressure_fr": tire_pressure_fr,
            "tire_pressure_rr": tire_pressure_rr,
            "air_pressure_drop_fr": air_pressure_drop_fr,
            "air_pressure_drop_rr": air_pressure_drop_rr,
            "low_battery_voltage_fr": low_battery_voltage_fr,
            "low_battery_voltage_rr": low_battery_voltage_rr,
        }
    )

    _apply_validity(data, out, info_flags or config_flags, extended=True)
    if out.get("odometer") == 0xFFFFF:
        out["odometer"] = None
    for key, is_supported in supported.items():
        if (
            not is_supported
            and key in out
            and not (cfg.get("auto_detect") and key in OPTIONAL_FIELDS)
        ):
            out[key] = None
    return out


def _decode_u16_scaled_with_gate(
    data: bytes,
    *,
    gate_a: int,
    gate_b: int,
    hi: int,
    lo: int,
    scale: float,
) -> float | None:
    """Decode a big-endian u16 with a simple sentinel gate."""
    if len(data) <= max(gate_a, gate_b, hi, lo):
        return None
    if (data[gate_a] & 0xFF) == 0xFF or (data[gate_b] & 0xFF) == 0xFF:
        return None
    raw = ((data[hi] & 0xFF) << 8) | (data[lo] & 0xFF)
    return raw * scale if raw != 0xFFFF else None


def _decode_centered_axis_with_gate(
    data: bytes,
    *,
    gate_a: int,
    gate_b: int,
    hi: int,
    lo: int,
    span: float,
) -> float | None:
    """Decode a centered axis value using app-matching scaling."""
    if len(data) <= max(gate_a, gate_b, hi, lo):
        return None
    if (data[gate_a] & 0xFF) == 0xFF or (data[gate_b] & 0xFF) == 0xFF:
        return None
    raw = ((data[hi] & 0xFF) << 8) | (data[lo] & 0xFF)
    if raw in (0, 0xFFFF):
        return None
    return (raw * span / 32768.0) - span


def parse_riding_log_high(data: bytes, cfg: dict) -> dict[str, float | str | None]:
    """Parse frame 0x4B (riding-log high-rate dynamics)."""
    out: dict[str, float | str | None] = {"frame": "0x4B"}
    supported = cfg.get("supported_fields", {})

    out.update(
        {
            "rr_suspension_stroke": _decode_u16_scaled_with_gate(
                data, gate_a=5, gate_b=6, hi=7, lo=8, scale=0.015625
            ),
            "fr_suspension_stroke": _decode_u16_scaled_with_gate(
                data, gate_a=5, gate_b=6, hi=9, lo=10, scale=0.015625
            ),
            "rr_suspension_stroke_vp": _decode_u16_scaled_with_gate(
                data, gate_a=5, gate_b=6, hi=11, lo=12, scale=0.001
            ),
            "fr_suspension_stroke_vp": _decode_u16_scaled_with_gate(
                data, gate_a=5, gate_b=6, hi=13, lo=14, scale=0.001
            ),
            "ay_psip1": _decode_centered_axis_with_gate(
                data, gate_a=15, gate_b=16, hi=18, lo=17, span=163.84
            ),
            "ay": _decode_centered_axis_with_gate(
                data, gate_a=15, gate_b=16, hi=22, lo=21, span=4.1768
            ),
            "ax_psip3": _decode_centered_axis_with_gate(
                data, gate_a=25, gate_b=26, hi=28, lo=27, span=163.84
            ),
            "ax": _decode_centered_axis_with_gate(
                data, gate_a=25, gate_b=26, hi=32, lo=31, span=4.1768
            ),
            "az_psip2": _decode_centered_axis_with_gate(
                data, gate_a=35, gate_b=36, hi=38, lo=37, span=163.84
            ),
            "az": _decode_centered_axis_with_gate(
                data, gate_a=35, gate_b=36, hi=42, lo=41, span=4.1768
            ),
        }
    )

    for key, is_supported in supported.items():
        if not is_supported and key in out:
            out[key] = None
    return out


def parse_general_setting_capability(
    data: bytes,
) -> dict[str, int | str | bool | None]:
    """Parse 0x1A, including the second capability group from Rideology 2.12."""
    out: dict[str, int | str | bool | None] = {"frame": "0x1A"}
    if len(data) < 15:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    if 15 < len(data) < 25:
        return {**out, "error": "short", "raw_len": len(data)}
    general_setting_mode = (data[7] & 0xC0) >> 6
    shift_lamp_type = data[7] & 0x03
    shift_lamp_level_max = data[8] & 0xFF
    shift_lamp_level_min = data[9] & 0xFF

    clock_fields = {
        "supports_day_setting": (data[10] & 0xC0) == 0,
        "supports_month_setting": (data[10] & 0x30) == 0,
        "supports_year_setting": (data[10] & 0x0C) == 0,
        "supports_hour_setting": (data[10] & 0x03) == 0,
        "supports_minute_setting": (data[11] & 0xC0) == 0,
        "supports_second_setting": (data[11] & 0x30) == 0,
    }

    meter_indication_capability = data[11] & 0x0F
    navi_control_point_capability = (data[12] & 0xF0) >> 4
    meter_indicator_subcap_1 = (data[12] & 0x0C) >> 2
    meter_indicator_subcap_2 = data[12] & 0x03
    meter_indicator_subcap_3 = (data[13] & 0xC0) >> 6
    meter_indicator_subcap_4 = (data[13] & 0x30) >> 4

    config_retry_required = needs_config_retry(data, 2 if len(data) >= 25 else 1)
    config_valid = not config_retry_required
    shift_lamp_level_supported = config_valid and (
        shift_lamp_type == 0
        or (shift_lamp_type == 3 and 1 <= shift_lamp_level_min <= 61)
    )

    out.update(
        {
            "config_valid": config_valid,
            "config_retry_required": config_retry_required,
            "general_setting_mode": general_setting_mode,
            # The 0x1B writer replaces the entire date and time in one operation.
            "clock_sync_supported": config_valid
            and data[5:7] in (b"\x05\x0a", b"\x05\x42")
            and general_setting_mode == 0
            and all(clock_fields.values()),
            "shift_lamp_type": shift_lamp_type,
            "shift_lamp_level_min": shift_lamp_level_min,
            "shift_lamp_level_max": shift_lamp_level_max,
            "shift_lamp_level_supported": shift_lamp_level_supported,
            **clock_fields,
            "meter_indication_capability": meter_indication_capability,
            "navi_control_point_capability": navi_control_point_capability,
            "meter_indicator_subcap_1": meter_indicator_subcap_1,
            "meter_indicator_subcap_2": meter_indicator_subcap_2,
            "meter_indicator_subcap_3": meter_indicator_subcap_3,
            "meter_indicator_subcap_4": meter_indicator_subcap_4,
        }
    )
    return out


def parse_service_indicator(
    data: bytes, cfg: dict, common_flags: dict[str, int] | None = None
) -> dict[str, int | str | bool | None]:
    """Parse frame 0x1E (service indicator / maintenance status)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x1E"}
    if len(data) < 35:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    config_flags = cfg.get("common_service_config_flags") or {}

    def _flag(name: str) -> int | None:
        if common_flags and isinstance(common_flags.get(name), int):
            return common_flags[name]
        value = config_flags.get(name)
        if isinstance(value, int):
            return value
        return None

    def _gate_zero(flag: str) -> bool:
        value = _flag(flag)
        return value is None or value == 0

    def _gate_capability(flag: str) -> bool:
        value = _flag(flag)
        return value is None or value in (0, 1)

    def _decode_month(byte_val: int) -> int | None:
        month = byte_val & 0x0F
        return month if 1 <= month <= 12 else None

    def _decode_day(byte_val: int) -> int | None:
        day = byte_val & 0x3F
        return day if 1 <= day <= 31 else None

    def _decode_year(byte_val: int) -> int | None:
        year = byte_val & 0x7F
        return None if year == 0x7F else 2000 + year

    def _decode_dist(hi_idx: int, mid_idx: int, lo_idx: int) -> int | None:
        if data[hi_idx] == 0xFF:
            return None
        distance = ((data[hi_idx] & 0x0F) << 16) | (data[mid_idx] << 8) | data[lo_idx]
        return None if distance == 0xFFFFF else distance

    def _decode_notify(byte_val: int) -> int | None:
        return None if byte_val == 0xFF else ((byte_val & 0xF0) >> 4)

    kawasaki_service_setting_capability = (
        (data[7] & 0xFF)
        if _gate_capability("kawasaki_service_setting_capability")
        else None
    )
    kawasaki_service_notify = (
        _decode_notify(data[8]) if _gate_zero("kawasaki_service_notify") else None
    )
    kawasaki_service_month = (
        _decode_month(data[8]) if _gate_zero("kawasaki_service_month") else None
    )
    kawasaki_service_day = (
        _decode_day(data[9]) if _gate_zero("kawasaki_service_day") else None
    )
    kawasaki_service_year = (
        _decode_year(data[10]) if _gate_zero("kawasaki_service_year") else None
    )
    kawasaki_service_distance = (
        _decode_dist(12, 13, 14) if _gate_zero("kawasaki_service_distance") else None
    )

    rider_setting_capability = (
        (data[17] & 0xFF) if _gate_capability("user_setting_capability") else None
    )
    rider_setting_notify = (
        _decode_notify(data[18]) if _gate_zero("user_setting_notify") else None
    )
    rider_setting_month = (
        _decode_month(data[18]) if _gate_zero("user_setting_month") else None
    )
    rider_setting_day = (
        _decode_day(data[19]) if _gate_zero("user_setting_day") else None
    )
    rider_setting_year = (
        _decode_year(data[20]) if _gate_zero("user_setting_year") else None
    )
    rider_setting_distance = (
        _decode_dist(22, 23, 24) if _gate_zero("user_setting_distance") else None
    )

    oil_change_setting_capability = (
        (data[27] & 0xFF) if _gate_capability("oil_change_setting_capability") else None
    )
    oil_change_notify = (
        _decode_notify(data[28]) if _gate_zero("oil_change_notify") else None
    )
    oil_change_month = (
        _decode_month(data[28]) if _gate_zero("oil_change_month") else None
    )
    oil_change_day = _decode_day(data[29]) if _gate_zero("oil_change_day") else None
    oil_change_year = _decode_year(data[30]) if _gate_zero("oil_change_year") else None
    oil_change_distance = (
        _decode_dist(32, 33, 34) if _gate_zero("oil_change_distance") else None
    )

    out.update(
        {
            "kawasaki_service_setting_capability": kawasaki_service_setting_capability,
            "kawasaki_service_notify": kawasaki_service_notify,
            "kawasaki_service_month": kawasaki_service_month,
            "kawasaki_service_day": kawasaki_service_day,
            "kawasaki_service_year": kawasaki_service_year,
            "kawasaki_service_distance": kawasaki_service_distance,
            "rider_setting_capability": rider_setting_capability,
            "rider_setting_notify": rider_setting_notify,
            "rider_setting_month": rider_setting_month,
            "rider_setting_day": rider_setting_day,
            "rider_setting_year": rider_setting_year,
            "rider_setting_distance": rider_setting_distance,
            "oil_change_setting_capability": oil_change_setting_capability,
            "oil_change_notify": oil_change_notify,
            "oil_change_month": oil_change_month,
            "oil_change_day": oil_change_day,
            "oil_change_year": oil_change_year,
            "oil_change_distance": oil_change_distance,
            "kawasaki_service_supported": _gate_capability(
                "kawasaki_service_setting_capability"
            )
            and _gate_zero("kawasaki_service_notify"),
            "rider_setting_supported": _gate_capability("user_setting_capability")
            and _gate_zero("user_setting_notify"),
            "oil_change_supported": _gate_capability("oil_change_setting_capability")
            and _gate_zero("oil_change_notify"),
        }
    )
    return out


def parse_vehicle_settings(
    data: bytes,
    cfg: dict,
    tuning_flags: dict[str, int] | None = None,
) -> dict[str, int | str | None]:
    """Parse frame 0x48 (vehicle settings / tuning status)."""
    out: dict[str, int | str | None] = {"frame": "0x48"}
    if len(data) < 20:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    config_flags = cfg.get("tuning_config_flags") or {}

    def _flag(name: str) -> int | None:
        if tuning_flags and isinstance(tuning_flags.get(name), int):
            return tuning_flags[name]
        value = config_flags.get(name)
        if isinstance(value, int):
            return value
        return None

    def _gate_01(name: str) -> bool:
        value = _flag(name)
        return value is None or value in (0, 1)

    def _gate_012(name: str) -> bool:
        value = _flag(name)
        return value is None or value in (0, 1, 2)

    def _gate_zero(name: str) -> bool:
        value = _flag(name)
        return value is None or value == 0

    meter_tuning_capability: int | None = None
    if len(data) > 7 and _gate_01("tuning_capability_meter"):
        raw = data[7] & 0xFF
        meter_tuning_capability = None if raw == 0xFF else raw

    ecu_tuning_capability: int | None = None
    if len(data) > 17 and _gate_01("tuning_capability_fiEcu"):
        raw = data[17] & 0xFF
        ecu_tuning_capability = None if raw == 0xFF else raw

    ktrc: int | None = None
    riding_mode: int | None = None
    if len(data) > 18 and (data[18] & 0xFF) != 0xFF:
        if _gate_012("ktrc"):
            ktrc = (data[18] & 0x78) >> 3
        if _gate_01("riding_mode"):
            riding_mode = data[18] & 0x07

    kqs: int | None = None
    kebc: int | None = None
    power: int | None = None
    if len(data) > 19 and (data[19] & 0xFF) != 0xFF:
        if _gate_zero("kqs"):
            kqs = (data[19] & 0x60) >> 5
        if _gate_zero("kebc"):
            kebc = (data[19] & 0x0C) >> 2
        if _gate_01("power"):
            power = data[19] & 0x03

    kecs_preload_mode: int | None = None
    kecs_mode: int | None = None
    if len(data) > 10 and (data[10] & 0xFF) != 0xFF:
        if _gate_zero("kecs_preload_mode"):
            kecs_preload_mode = (data[10] & 0x38) >> 3
        if _gate_zero("kecs_mode"):
            kecs_mode = data[10] & 0x07

    kecs_load_adjustment: int | None = None
    if (
        len(data) > 11
        and (data[11] & 0xFF) != 0xFF
        and _gate_zero("kecs_load_adjustment")
    ):
        kecs_load_adjustment = data[11] & 0x0F

    kecs_damping_fr_com: int | None = None
    kecs_damping_fr_ten: int | None = None
    if len(data) > 12 and (data[12] & 0xFF) != 0xFF:
        if _gate_zero("kecs_damping_frCom"):
            kecs_damping_fr_com = (data[12] & 0xF0) >> 4
        if _gate_zero("kecs_damping_frTen"):
            kecs_damping_fr_ten = data[12] & 0x0F

    kecs_damping_rr_com: int | None = None
    kecs_damping_rr_ten: int | None = None
    if len(data) > 13 and (data[13] & 0xFF) != 0xFF:
        if _gate_zero("kecs_damping_rrCom"):
            kecs_damping_rr_com = (data[13] & 0xF0) >> 4
        if _gate_zero("kecs_damping_rrTen"):
            kecs_damping_rr_ten = data[13] & 0x0F

    out.update(
        {
            "meter_tuning_capability": meter_tuning_capability,
            "ecu_tuning_capability": ecu_tuning_capability,
            "ktrc": ktrc,
            "riding_mode": riding_mode,
            "kqs": kqs,
            "kebc": kebc,
            "power": power,
            "kecs_preload_mode": kecs_preload_mode,
            "kecs_mode": kecs_mode,
            "kecs_load_adjustment": kecs_load_adjustment,
            "kecs_damping_frCom": kecs_damping_fr_com,
            "kecs_damping_frTen": kecs_damping_fr_ten,
            "kecs_damping_rrCom": kecs_damping_rr_com,
            "kecs_damping_rrTen": kecs_damping_rr_ten,
        }
    )

    decoded_names = [
        name
        for name in (
            "meter_tuning_capability",
            "ecu_tuning_capability",
            "ktrc",
            "riding_mode",
            "kqs",
            "kebc",
            "power",
            "kecs_preload_mode",
            "kecs_mode",
            "kecs_load_adjustment",
            "kecs_damping_frCom",
            "kecs_damping_frTen",
            "kecs_damping_rrCom",
            "kecs_damping_rrTen",
        )
        if out.get(name) is not None
    ]
    out["decoded_count"] = len(decoded_names)
    out["decoded_fields"] = ",".join(decoded_names) if decoded_names else None
    return out


def parse_general_settings(
    data: bytes, capability: dict[str, int | str | bool | None] | None = None
) -> dict[str, int | str | bool | None]:
    """Parse frame 0x1B (general settings / time sync)."""
    out: dict[str, str | int | None] = {"frame": "0x1B"}
    if len(data) < 15:
        out["error"] = "short"
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["related_command"] = data[3] & 0xFF

    result_code_raw = data[7] & 0xFF
    out["result_code"] = None if result_code_raw == 0xFF else result_code_raw

    shift_status_raw = (data[8] >> 6) & 0x03
    shift_level_raw = data[8] & 0x3F
    if (data[8] & 0xFF) == 0xFF:
        out["shift_lamp_status"] = None
        out["shift_lamp_level"] = None
        out["shift_lamp_rpm"] = None
    else:
        out["shift_lamp_status"] = shift_status_raw
        out["shift_lamp_level"] = (
            shift_level_raw if 1 <= shift_level_raw <= 61 else None
        )
        out["shift_lamp_rpm"] = (
            ((shift_level_raw - 1) * 250 + 3000) if 1 <= shift_level_raw <= 61 else None
        )

    day_raw = data[9] & 0x3F
    month_raw = data[10] & 0x0F
    year_raw = data[11] & 0xFF
    hour_raw = data[12] & 0x1F
    minute_raw = data[13] & 0x3F
    second_raw = data[14] & 0x3F

    out["day"] = day_raw if 1 <= day_raw <= 31 else None
    out["month"] = month_raw if 1 <= month_raw <= 12 else None
    out["year"] = (2000 + year_raw) if year_raw != 0xFF else None
    out["hour"] = hour_raw if hour_raw <= 23 else None
    out["minute"] = minute_raw if minute_raw <= 59 else None
    out["second"] = second_raw if second_raw <= 59 else None

    if capability:
        if capability.get("shift_lamp_level_supported") is False:
            out["shift_lamp_status"] = None
            out["shift_lamp_level"] = None
            out["shift_lamp_rpm"] = None
        if capability.get("supports_day_setting") is False:
            out["day"] = None
        if capability.get("supports_month_setting") is False:
            out["month"] = None
        if capability.get("supports_year_setting") is False:
            out["year"] = None
        if capability.get("supports_hour_setting") is False:
            out["hour"] = None
        if capability.get("supports_minute_setting") is False:
            out["minute"] = None
        if capability.get("supports_second_setting") is False:
            out["second"] = None
    return out


def parse_ack(data: bytes) -> dict[str, int | str | None]:
    """Parse generic ACK frame (0x20)."""
    out: dict[str, int | str | None] = {"frame": "0x20"}
    if len(data) > 1:
        out["payload_len"] = data[1] & 0xFF
    if len(data) > 2:
        out["sequence"] = data[2] & 0xFF
    ack_command = None
    if len(data) > 3:
        ack_command = data[3] & 0xFF
        out["ack_command"] = ack_command
        out["ack_command_name"] = _frame_name(ack_command)
    # Short ACKs repeat the sender's transaction byte, including nonzero IDs.
    # The response carrying settings or telemetry determines operation success.
    if len(data) == 5:
        out["transaction"] = data[4]
        out["result_text"] = "acknowledged"
    elif len(data) > 5:
        out["result_text"] = "echo"

    if ack_command == FRAME_PHONE_MODEL:
        text, chunk_ids = _parse_text_chunks_by_0x05(data, start_index=5)
        out["phone_model_text"] = text
        out["phone_model_chunk_ids"] = chunk_ids

    if ack_command == FRAME_METER_INDICATION_INIT:
        if len(data) > 5:
            out["meter_indication_block_id"] = data[5] & 0xFF
        if len(data) > 6:
            out["meter_indication_command_id"] = data[6] & 0xFF
        if len(data) > 8:
            out["meter_indication_param_1"] = data[8] & 0xFF
        if len(data) > 10:
            out["meter_indication_param_2"] = ((data[9] & 0xFF) << 8) | (
                data[10] & 0xFF
            )
        if len(data) > 12:
            out["meter_indication_param_3"] = ((data[11] & 0xFF) << 8) | (
                data[12] & 0xFF
            )
        if len(data) > 14:
            out["meter_indication_param_4"] = ((data[13] & 0xFF) << 8) | (
                data[14] & 0xFF
            )
    return out


def _parse_text_chunks_by_0x05(
    data: bytes, *, start_index: int = 5
) -> tuple[str | None, str | None]:
    """Parse repeating 0x05 <chunk_id> <8-byte-text> slots used by 0x0B/0x30."""
    chunks: dict[int, str] = {}
    i = start_index
    while i + 1 < len(data):
        if data[i] != 0x05:
            i += 1
            continue

        chunk_id = data[i + 1] & 0xFF
        chunk_end = min(i + 10, len(data))
        chunk_text = (
            bytes(data[i + 2 : chunk_end])
            .decode("utf-8", errors="ignore")
            .replace("\x00", "")
            .replace("\xff", "")
            .strip()
        )
        if chunk_text:
            chunks[chunk_id] = chunk_text
        i += 10

    ordered_ids = sorted(chunks.keys())
    if not ordered_ids:
        return None, None

    chunk_ids = ",".join(f"0x{chunk_id:02X}" for chunk_id in ordered_ids)
    text = "".join(chunks[chunk_id] for chunk_id in ordered_ids)
    return text or None, chunk_ids


def parse_phone_model(data: bytes) -> dict[str, int | str | None]:
    """Parse frame 0x0B (phone/client model text chunks)."""
    out: dict[str, int | str | None] = {"frame": "0x0B"}
    if len(data) > 1:
        out["payload_len"] = data[1] & 0xFF
    if len(data) > 2:
        out["sequence"] = data[2] & 0xFF
    if len(data) > 3:
        out["reserved_3"] = data[3] & 0xFF
    if len(data) > 4:
        out["reserved_4"] = data[4] & 0xFF

    text, chunk_ids = _parse_text_chunks_by_0x05(data, start_index=5)
    out["text"] = text
    out["chunk_ids"] = chunk_ids
    return out


def parse_emc_info(data: bytes) -> dict[str, int | str | bool | None]:
    """Parse frame 0x42 (EMC vehicle information; format varies by model)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x42", "raw_len": len(data)}
    if len(data) == 3 and data[1] == 0x00:
        # App requests 0x42 with [0x42, 0x00, 0x01].
        out["packet_type"] = "request_command"
        out["request_tail"] = data[2] & 0xFF
        return out

    if len(data) > 1:
        out["payload_len"] = data[1] & 0xFF
    if len(data) > 2:
        out["sequence"] = data[2] & 0xFF
    if len(data) > 3:
        out["related_command"] = data[3] & 0xFF

    # On supported EV/HEV models, app parses 0x42 through Ble5Value.u,
    # which uses the same bitfield layout as the 0x1D common-service config.
    if len(data) >= 15 and (data[1] & 0xFF) == 0x0C:
        service_cfg = parse_common_service_config_flags(data)
        service_cfg.pop("frame", None)
        out.update(service_cfg)
        out["packet_type"] = "service_indicator_config_like"
        return out

    if len(data) >= 8 and data[5] == 0x05:
        out["packet_type"] = "block_result"
        out["block_id"] = data[6] & 0xFF
        out["block_value"] = data[7] & 0xFF
        return out

    text, chunk_ids = _parse_text_chunks_by_0x05(data, start_index=5)
    if text or chunk_ids:
        out["packet_type"] = "text_chunks"
        out["text"] = text
        out["chunk_ids"] = chunk_ids
        return out

    out["packet_type"] = "raw_or_unknown"
    return out


def parse_meter_indication_init(data: bytes) -> dict[str, int | str | bool | None]:
    """Parse frame 0x08 (meter indication init/profile command)."""
    out: dict[str, int | str | bool | None] = {"frame": "0x08"}
    if len(data) < 8:
        out["error"] = "short"
        out["raw_len"] = len(data)
        return out

    out["payload_len"] = data[1] & 0xFF
    out["sequence"] = data[2] & 0xFF
    out["reserved_3"] = data[3] & 0xFF
    out["reserved_4"] = data[4] & 0xFF
    out["block_id"] = data[5] & 0xFF
    out["command_id"] = data[6] & 0xFF
    out["enabled"] = (data[7] & 0xFF) == 0x01

    if len(data) > 8:
        out["param_1"] = data[8] & 0xFF
    if len(data) > 10:
        out["param_2"] = ((data[9] & 0xFF) << 8) | (data[10] & 0xFF)
    if len(data) > 12:
        out["param_3"] = ((data[11] & 0xFF) << 8) | (data[12] & 0xFF)
    if len(data) > 14:
        out["param_4"] = ((data[13] & 0xFF) << 8) | (data[14] & 0xFF)

    out["is_default_profile"] = (
        out.get("payload_len") == 0x0C
        and out.get("block_id") == 0x0A
        and out.get("command_id") == 0x08
        and out.get("enabled") is True
        and out.get("param_1") == 120
        and out.get("param_2") == 1000
        and out.get("param_3") == 200
        and out.get("param_4") == 100
    )
    return out


def _is_er500_reply(data: bytes) -> bool:
    """Require the complete Z500 identity layout before enabling its clock test."""
    # The display parser also accepts partial identifiers and reconstructed text.
    # Only a direct 03 00 response with all three original chunks can opt in.
    if (
        len(data) != 35
        or data[3:7] != b"\x03\x00\x02\x71"
        or data[15:17] != b"\x02\x72"
        or data[25:27] != b"\x02\x73"
        or data[28:] != b"\xff" * 7
    ):
        return False
    vin = data[7:15] + data[17:25] + data[27:28]
    return vin[3:9] == b"ER500F" and vin.isalnum() and vin.isupper()


def parse_model_info(data: bytes) -> dict[str, str | int | None]:
    """Parse model info frame (0x03), including VIN-style identity segments."""
    out: dict[str, str | int | None] = {"frame": "0x03"}
    if len(data) < 8:
        out["raw_len"] = len(data)
        return out

    # Parse TLV-like chunks seen in app traffic: 0x02 0x71/0x72/0x73 <ASCII...>.
    tlv_chunks: dict[int, str] = {}
    i = 5
    while i + 2 < len(data):
        if data[i] != 0x02:
            i += 1
            continue
        tag = data[i + 1] & 0xFF
        end = i + 2
        while end < len(data) and data[end] not in (0x02, 0xFF):
            end += 1
        chunk = (
            bytes(data[i + 2 : end])
            .decode("ascii", errors="ignore")
            .replace("\x00", "")
            .strip()
        )
        if chunk:
            tlv_chunks[tag] = chunk
        i = end

    model_code = tlv_chunks.get(0x71)
    serial_code = tlv_chunks.get(0x72)
    suffix_code = tlv_chunks.get(0x73)

    if model_code:
        out["vin_part_71"] = model_code
    if serial_code:
        out["vin_part_72"] = serial_code
    if suffix_code:
        out["vin_part_73"] = suffix_code

    model_name: str | None = model_code
    vin: str | None = None
    if model_code and serial_code:
        candidate = f"{model_code}{serial_code}{suffix_code or ''}".strip()
        if len(candidate) in {13, 17}:
            vin = candidate

    if not model_name and len(data) >= 33:
        stitched = bytearray()
        stitched.extend(data[2:8])
        stitched.extend(data[8:14])
        stitched.extend(data[27:33])
        stitched_ascii = (
            bytes(stitched)
            .decode("ascii", errors="ignore")
            .replace("\x00", "")
            .replace("\xff", "")
            .strip()
        )
        model_name = stitched_ascii or None
        if not vin and len(stitched_ascii) in {13, 17}:
            vin = stitched_ascii

    out["model_name"] = model_name or None
    out["vin"] = vin
    return out


def parse_startup_status(data: bytes) -> dict[str, int | str | None]:
    """Parse generic startup/status frames we currently don't fully decode."""
    out: dict[str, int | str | None] = {"frame": f"0x{data[0]:02X}"}
    if len(data) > 1:
        out["payload_len"] = data[1] & 0xFF
    if len(data) > 2:
        out["sequence"] = data[2] & 0xFF
    if len(data) > 3:
        out["related_command"] = data[3] & 0xFF
    if len(data) > 7 and len(data) >= 8 and data[5] == 0x05:
        out["block_id"] = data[6] & 0xFF
        out["block_value"] = data[7] & 0xFF
    return out


def parse_status_report(data: bytes) -> dict[str, int | str | None]:
    """Parse frame 0x30 status/report blocks and text chunks."""
    out: dict[str, int | str | None] = {"frame": "0x30"}
    if len(data) > 1:
        out["payload_len"] = data[1] & 0xFF
    if len(data) > 2:
        out["sequence"] = data[2] & 0xFF
    if len(data) > 3:
        out["related_command"] = data[3] & 0xFF

    payload_len = data[1] & 0xFF if len(data) > 1 else None

    # 15-byte status/result block format:
    # 30 0C <seq> FF FF 05 <block_id> <result> ...
    if len(data) >= 8 and payload_len == 0x0C and data[5] == 0x05:
        block_id = data[6] & 0xFF
        result_code = data[7] & 0xFF
        out["status_type"] = "block_result"
        out["block_id"] = block_id
        out["block_name"] = _frame_name(block_id)
        out["result_code"] = result_code
        out["result_text"] = {0: "accepted", 1: "rejected_or_unsupported"}.get(
            result_code, f"error_0x{result_code:02X}"
        )
        return out

    # 35-byte text chunk format:
    # 30 20 <seq> FF FF 05 01 <8 bytes> 05 02 <8 bytes> ...
    if len(data) >= 35 and payload_len == 0x20:
        chunks: dict[int, str] = {}
        i = 5
        while i + 9 < len(data):
            if data[i] != 0x05:
                i += 1
                continue
            chunk_id = data[i + 1] & 0xFF
            chunk = (
                bytes(data[i + 2 : i + 10])
                .decode("utf-8", errors="ignore")
                .replace("\x00", "")
                .replace("\xff", "")
                .strip()
            )
            if chunk:
                chunks[chunk_id] = chunk
            i += 10

        ordered_ids = sorted(chunks.keys())
        if ordered_ids:
            out["chunk_ids"] = ",".join(f"0x{chunk_id:02X}" for chunk_id in ordered_ids)
        text = "".join(chunks[chunk_id] for chunk_id in ordered_ids)
        out["status_type"] = "text_chunks"
        out["text"] = text or None
        return out

    out["status_type"] = "generic"
    if len(data) > 7 and data[5] == 0x05:
        out["block_id"] = data[6] & 0xFF
        out["block_value"] = data[7] & 0xFF
    return out
