"""Offline tests for Rideology session setup, telemetry and clock transactions."""

from __future__ import annotations

import asyncio
import importlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from test_sample_frames import _load_parser_module

INFO = bytes.fromhex("40207c40000511fc77d417" + "ff" * 24)
GENERAL = bytes.fromhex("1a0c7e1a00" + "ff" * 10)
SETTINGS = bytes.fromhex("1b0c891b00" + "ff" * 10)
MID = bytes.fromhex("4a52aaffff05180197000008300000" + "ff" * 70)
HIGH = bytes.fromhex("4b2aab" + "ff" * 42)
NOW = datetime(2026, 12, 31, 23, 58, 42, tzinfo=timezone(timedelta(hours=7)))


def supported_clock() -> bytes:
    data = bytearray(GENERAL)
    data[5:12] = bytes.fromhex("050a003d010000")
    return bytes(data)


class TestBle5Session(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.m = _load_parser_module()
        cls.clock = importlib.import_module("kawasaki_test.clock_sync")

    def setUp(self) -> None:
        self.rx = []
        self.client = self.m.KawiBle5Client(
            config={
                "auto_detect": True,
                "startup_wait_timeout_s": 0.02,
                "startup_frames": [0x40],
                "startup_inter_frame_delay_s": 0,
            },
            on_frame=lambda *args: self.rx.append(args),
        )

    def feed(self, *frames: bytes) -> None:
        for frame in frames:
            self.client._handle_notify(1, bytearray(frame))

    def test_live_modes_and_empty_frames(self) -> None:
        self.feed(INFO, MID)
        self.assertEqual(self.client.last_riding_log["rpm"], 2096)
        self.assertEqual(self.client.last_riding_log["gear"], 0)
        self.assertEqual(sum(self.client.config["supported_fields"].values()), 8)
        self.feed(HIGH, MID[:3] + b"\xff" * 82)
        self.assertIsNone(self.rx[-1][1])
        self.assertIsNone(self.rx[-2][1])
        self.assertEqual(self.client.last_riding_log["rpm"], 2096)
        self.feed(MID[:-1], b"", b"\x4a")
        self.assertEqual(len(self.rx), 4)
        other = bytearray(INFO)
        other[9] = 0xD9  # wheel mode 2, quarter RPM
        other[27] = 0xDF  # fuel gauge mode 1
        self.feed(other, MID)
        self.assertEqual(self.client.wheel_mode, "raw1")
        self.assertTrue(self.client.config["supported_fields"]["fuel_gauge"])
        self.assertEqual(self.client.last_riding_log["rpm"], 524)

    def test_config_group_validation(self) -> None:
        config = (
            GENERAL[:1] + b"\x16" + GENERAL[2:] + b"\x05\x11" + b"\xff" * 7 + b"\x00"
        )
        tuning = bytes.fromhex("4716824700051260" + "ff" * 16 + "ff")
        self.feed(GENERAL, tuning)
        self.assertTrue(self.m.parse_tuning_config_flags(tuning)["config_valid"])
        self.assertFalse(
            self.m.parse_general_setting_capability(config)["config_valid"]
        )
        self.assertFalse(
            self.m.parse_tuning_config_flags(tuning[:14] + b"\x00" + tuning[15:])[
                "config_valid"
            ]
        )
        self.assertEqual(
            self.m.parse_tuning_config_flags(tuning[:-1])["error"], "short"
        )
        self.feed(config, tuning[:7] + b"\x00" * 18)
        self.assertTrue(self.client.last_general_setting_capability["config_valid"])
        self.assertEqual(
            self.client.last_tuning_config_flags["tuning_capability_fiEcu"], 2
        )

    async def test_incomplete_then_valid_reply_and_immediate_ack(self) -> None:
        self.feed(INFO)
        invalid = bytearray(INFO)
        invalid[7] |= 3
        invalid[14] = 0
        calls = []

        async def send(payload):
            calls.append(payload)
            self.feed(bytes.fromhex("20027b4000"))
            self.assertFalse(self.client._response[1].done())
            self.feed(invalid if len(calls) == 1 else INFO)
            self.assertEqual(self.client.last_info_config_flags["ecu_battery12V"], 0)

        self.client.async_send = send
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await self.client.async_startup_sequence()
            sleep.assert_awaited_once_with(0.5)
        self.assertEqual(calls, [b"\x40\0\0"] * 2)
        self.assertIsNone(self.client._response)
        self.assertFalse(
            self.m._startup_response_matcher(11)[0](bytes.fromhex("20027b4000"))
        )

    async def test_bounded_retries_and_timeout_cleanup(self) -> None:
        incomplete = INFO[:14] + b"\x00" + INFO[15:]
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(incomplete))
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(TimeoutError, "5 retries"):
                await self.client.async_startup_sequence()
        self.assertEqual(self.client.async_send.await_count, 6)
        self.assertIsNone(self.client.last_info_config_flags)
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(bytes.fromhex("20027b4000"))
        )
        with self.assertRaises(TimeoutError):
            await self.client.async_startup_sequence()
        self.assertIsNone(self.client._response)

    async def test_clock_preserves_settings_and_verifies_readback(self) -> None:
        self.feed(supported_clock())
        read = self.m._build_general_settings_request_frame()
        current = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        updated = SETTINGS[:7] + bytes.fromhex("00961f0c1a173a2a")
        replies = iter([current, updated, updated])
        writes = []

        async def send(payload):
            writes.append(payload)
            self.feed(bytes.fromhex("200c871b00054a01ffffffffffffff"))
            self.assertFalse(self.client._response[1].done())
            self.feed(next(replies))

        self.client.async_send = send
        result = await self.clock.async_sync_clock(self.client, lambda: NOW)
        self.assertEqual(result, "verified")
        self.assertEqual(
            writes, [read, bytes.fromhex("1b0c00ffff054a01961f0c1a173a2a"), read]
        )

    async def test_clock_cannot_write_without_fresh_settings(self) -> None:
        exchange = self.client.async_general_exchange = AsyncMock()
        sync = self.clock.async_sync_clock
        self.assertEqual(await sync(self.client, lambda: NOW), "no_capability")
        self.feed(GENERAL)
        self.assertEqual(await sync(self.client, lambda: NOW), "unsupported")
        self.assertEqual(
            await sync(self.client, lambda: NOW, z500_test=True, parked=lambda: True),
            "unsupported",
        )
        exchange.assert_not_awaited()
        self.feed(supported_clock())
        exchange.return_value = SETTINGS
        self.assertEqual(await sync(self.client, lambda: NOW), "unknown_shift_lamp")
        exchange.side_effect = TimeoutError
        self.assertEqual(await sync(self.client, lambda: NOW), "read_timeout")
        self.assertEqual(exchange.await_count, 2)

    async def test_experimental_clock_checks_parked_twice_and_never_retries(
        self,
    ) -> None:
        model = (
            bytes.fromhex("03207a03000271")
            + b"ML5ER500\x02\x72FADA5555\x02\x738"
            + b"\xff" * 7
        )
        self.feed(model, GENERAL)
        sync = self.clock.async_sync_clock
        exchange = self.client.async_general_exchange = AsyncMock(return_value=SETTINGS)
        stationary = iter([True, False])
        self.assertEqual(
            await sync(
                self.client,
                lambda: NOW,
                z500_test=True,
                parked=lambda: next(stationary),
            ),
            "park_required",
        )
        exchange.assert_awaited_once_with(
            self.m._build_general_settings_request_frame()
        )
        exchange.reset_mock()
        exchange.side_effect = [SETTINGS, TimeoutError]
        self.assertEqual(
            await sync(self.client, lambda: NOW, z500_test=True, parked=lambda: True),
            "unverified",
        )
        self.assertEqual(exchange.await_count, 2)
        self.assertEqual(exchange.await_args.args[0][8], 0xFF)

    async def test_rejected_and_echo_only_clock_are_not_success(self) -> None:
        self.feed(supported_clock())
        current = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        rejected = current[:7] + bytes([1]) + current[8:]
        exchange = self.client.async_general_exchange = AsyncMock(
            side_effect=[current, rejected]
        )
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW), "rejected"
        )
        self.assertEqual(exchange.await_count, 2)
        exchange.side_effect = [current, current, current]
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW), "unverified"
        )

    async def test_clock_skips_current_time_and_reports_changed_shift_byte(self):
        self.feed(supported_clock())
        current = SETTINGS[:7] + bytes.fromhex("00961f0c1a173a2a")
        old = SETTINGS[:7] + bytes.fromhex("00961f0c1a103a2a")
        changed_shift = SETTINGS[:7] + bytes.fromhex("00801f0c1a173a2a")
        exchange = self.client.async_general_exchange = AsyncMock(return_value=current)
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW),
            "already_current",
        )
        self.assertEqual(exchange.await_count, 1)
        exchange.side_effect = [old, current, changed_shift]
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW),
            "check_shift_lamp",
        )

    async def test_clock_permission_separate_from_shift_lamp(self):
        general = bytearray(supported_clock())
        general[7] = 0x40
        self.feed(general)
        self.assertTrue(
            self.client.last_general_setting_capability["shift_lamp_level_supported"]
        )
        self.assertFalse(
            self.client.last_general_setting_capability["clock_sync_supported"]
        )
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW), "unsupported"
        )
        general[7:10] = bytes.fromhex("03ffff")
        self.feed(general)
        self.assertFalse(
            self.client.last_general_setting_capability["shift_lamp_level_supported"]
        )
        self.assertTrue(
            self.client.last_general_setting_capability["clock_sync_supported"]
        )

    async def test_clock_permission_change_during_read_aborts_write(self):
        self.feed(supported_clock())

        async def read(_request):
            self.feed(GENERAL)
            return SETTINGS[:7] + bytes.fromhex("00961f0c1a103a2a")

        self.client.async_general_exchange = exchange = AsyncMock(side_effect=read)
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW), "unsupported"
        )
        exchange.assert_awaited_once_with(
            self.m._build_general_settings_request_frame()
        )

    async def test_clock_does_not_retry_authorization_failure(self):
        from types import SimpleNamespace

        write = AsyncMock(side_effect=self.m.BleakError("Insufficient authorization"))
        self.client._client = SimpleNamespace(is_connected=True, write_gatt_char=write)
        self.client.async_pair = AsyncMock()
        with self.assertRaises(self.m.BleakError):
            await self.client.async_send(self.clock._clock_write(NOW, 0x96))
        self.client.async_pair.assert_not_awaited()
        write.assert_awaited_once()

    async def test_experimental_blank_readback_is_unverified(self):
        self.feed(GENERAL)
        self.client.is_er500 = True
        exchange = self.client.async_general_exchange = AsyncMock(return_value=SETTINGS)
        result = await self.clock.async_sync_clock(
            self.client, lambda: NOW, z500_test=True, parked=lambda: True
        )
        self.assertEqual(result, "unverified")
        self.assertEqual(
            [call.args[0][7] for call in exchange.await_args_list], [0, 1, 0]
        )
        self.assertEqual(exchange.await_args_list[1].args[0][8], 0xFF)
