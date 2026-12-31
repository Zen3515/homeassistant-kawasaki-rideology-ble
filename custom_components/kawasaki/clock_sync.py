"""Opt-in Rideology clock synchronization using the shared settings frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime

from .kawi_ble5_client import (
    KawiBle5Client,
    _build_general_settings_request_frame,
    parse_general_settings,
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


def _matches_clock(raw: bytes, when: datetime) -> bool:
    """Verify a fresh read, including the date and seconds when present."""
    fields = parse_general_settings(raw)
    if fields["hour"] is None or fields["minute"] is None:
        return False
    for key in ("day", "month", "year"):
        if fields[key] is not None and fields[key] != getattr(when, key):
            return False
    seconds = fields["second"]
    actual = fields["hour"] * 3600 + fields["minute"] * 60 + (seconds or 0)
    expected = when.hour * 3600 + when.minute * 60 + when.second
    if seconds is None:
        return actual // 60 == expected // 60
    return abs(actual - expected) <= 5


async def async_sync_clock(
    client: KawiBle5Client,
    now: Callable[[], datetime],
    *,
    z500_test: bool = False,
    parked: Callable[[], bool] | None = None,
) -> str:
    """Read, optionally write once, then verify with a separate settings read."""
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
        return "read_timeout"
    if client.last_general_setting_capability != capability or (
        z500_test and not client.is_er500
    ):
        return "unsupported"
    if current[3] != 0x1B or current[7] not in (0, 0xFF):
        return "read_failed"
    if not capability["clock_sync_supported"] and current[5:] != b"\xff" * 10:
        return "unexpected_settings"
    shift_byte = current[8]
    if capability["shift_lamp_level_supported"] and shift_byte == 0xFF:
        return "unknown_shift_lamp"
    if z500_test and (parked is None or not parked()):
        return "park_required"

    local_time = now()
    if _matches_clock(current, local_time):
        return "already_current"
    try:
        response = await client.async_general_exchange(
            _clock_write(local_time, shift_byte)
        )
        if response[7] not in (0, 0xFF):
            return "rejected"
        # A 0x20 echo or even a 0x1B write response is not proof of a changed clock.
        await asyncio.sleep(0.2)
        result = await client.async_general_exchange(read)
    except TimeoutError:
        return "unverified"
    if result[3] != 0x1B or result[7] not in (0, 0xFF):
        return "unverified"
    if result[8] != shift_byte:
        return "check_shift_lamp"
    return "verified" if _matches_clock(result, now()) else "unverified"
