"""Opt-in Rideology clock synchronization using the shared settings frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime

from .kawi_ble5_client import (
    KawiBle5Client,
    _build_general_settings_request_frame,
)


def _clock_write(when: datetime, shift_byte: int) -> bytes:
    """Preserve the complete shift-lamp byte, including model-specific bits."""
    if not 2000 <= when.year <= 2254:
        raise ValueError("Clock year outside BLE5 range")
    return bytes(
        (
            0x1B,
            0x0C,
            0x00,
            0xFF,
            0xFF,
            0x05,
            0x4A,
            0x01,
            shift_byte,
            when.day,
            when.month,
            when.year - 2000,
            when.hour,
            when.minute,
            when.second,
        )
    )


def _meter_time(raw: bytes) -> datetime | None:
    """Require a complete, valid local date and time for all six written fields."""
    # The display parser masks unused bits. A write would erase those bits,
    # so require the exact layout the writer understands for both reads.
    if len(raw) != 15 or raw[11] == 0xFF:
        return None
    day, month, year, hour, minute, second = raw[9:]
    try:
        return datetime(2000 + year, month, day, hour, minute, second)
    except ValueError:
        return None


def _matches_clock(meter: datetime | None, when: datetime) -> bool:
    """Allow five seconds of drift, including across midnight."""
    local = when.replace(tzinfo=None, microsecond=0)
    return meter is not None and abs((meter - local).total_seconds()) <= 5


async def async_sync_clock(
    client: KawiBle5Client,
    now: Callable[[], datetime],
    *,
    z500_test: bool = False,
    parked: Callable[[], bool] | None = None,
) -> str:
    """Read, optionally write once, then verify with a separate settings read."""
    if not await client.async_confirm_clock_capability():
        return "no_capability"
    capability = client.last_general_setting_capability
    if not capability or not capability.get("config_valid"):
        return "no_capability"
    if z500_test and not client.is_er500:
        return "unsupported"
    if not capability["clock_sync_supported"]:
        # Only the explicitly selected ER500F test may try the observed blank
        # capability block. Never guess how to change a read-only (mode 1) meter.
        if not (z500_test and client.blank_general_capability):
            return "unsupported"
    if z500_test and (parked is None or not parked()):
        return "park_required"

    read = _build_general_settings_request_frame()
    try:
        current = await client.async_general_exchange(read)
    except TimeoutError:
        current = None
    # Revoked permission takes precedence even if the only settings reply
    # was a duplicate and the wait for a fresh reading timed out.
    if client.last_general_setting_capability != capability or (
        z500_test and not client.is_er500
    ):
        return "unsupported"
    if current is None:
        return "read_timeout"
    if current[3] != 0x1B or current[7] not in (0, 0xFF):
        return "read_failed"
    if not capability["clock_sync_supported"] and current[5:] != b"\xff" * 10:
        return "unexpected_settings"
    shift_byte = current[8]
    if capability["shift_lamp_level_supported"] and shift_byte == 0xFF:
        return "unknown_shift_lamp"
    meter = _meter_time(current)
    if capability["clock_sync_supported"] and meter is None:
        return "unexpected_settings"
    if z500_test and (parked is None or not parked()):
        return "park_required"

    local_time = now()
    if _matches_clock(meter, local_time):
        return "already_current"
    try:
        response = await client.async_general_exchange(
            _clock_write(local_time, shift_byte), previous_sequences=(current[2],)
        )
        if len(response) != 15:
            return "unverified"
        if response[7] not in (0, 0xFF):
            return "rejected"
        # A 0x20 echo or even a 0x1B write response is not proof of a changed clock.
        await asyncio.sleep(0.2)
        result = await client.async_general_exchange(
            read, previous_sequences=(current[2], response[2])
        )
    except TimeoutError:
        return "unverified"
    if result[3] != 0x1B or result[7] not in (0, 0xFF) or result in (current, response):
        return "unverified"
    if result[8] != shift_byte:
        return "check_shift_lamp"
    if client.last_general_setting_capability != capability:
        return "unverified"
    return "verified" if _matches_clock(_meter_time(result), now()) else "unverified"
