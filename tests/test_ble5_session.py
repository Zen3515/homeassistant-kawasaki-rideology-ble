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

    async def test_zr900s_grouped_capabilities_and_ack(self):
        # Only the capability blocks and ACK from the issue #3 recording.
        general = bytes.fromhex("1a0c05420d05423f21050000003fff")
        service = bytes.fromhex("1d0c07420d05414300c3fc00cfffff")
        ack = bytes.fromhex("200204420d")
        info = bytes.fromhex(
            "40200a420d0511fc77c400003fffff" + "ff" * 10 + "053100030cfff3ff019f"
        )
        self.feed(
            general[:5] + b"\x05\x41" + general[7:], general[:3] + b"\x41" + general[4:]
        )
        self.assertIsNone(self.client.last_general_setting_capability)
        self.rx.clear()
        self.feed(ack, general, service, info)
        self.assertEqual(self.rx[0][1]["transaction"], 13)
        self.assertNotIn("result_code", self.rx[0][1])
        self.assertTrue(
            self.client.last_general_setting_capability["clock_sync_supported"]
        )
        self.assertTrue(self.client.last_general_setting_capability["grouped"])
        self.assertIsNotNone(self.client.last_common_service_config_flags)
        self.assertEqual(self.client.last_info_config_flags["flag_tripA"], 0)
        self.assertTrue(self.m._startup_response_matcher(0x1A)[0](general))
        self.assertFalse(self.m._startup_response_matcher(0x1A)[0](service))
        # A grouped response cannot satisfy a fresh direct clock permission check.
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(general))
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: NOW), "no_capability"
        )
        self.client.async_send.assert_awaited_once_with(bytes.fromhex("1a0000"))
        direct = general[:3] + bytes.fromhex("1a00") + general[5:]
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(direct))
        self.assertTrue(await self.client.async_confirm_clock_capability())
        self.assertNotIn("grouped", self.client.last_general_setting_capability)

    async def test_grouped_fallback_uses_one_read_retry(self):
        sent = []

        async def send(data):
            sent.append(data.hex())
            if data[0] == 0x42:
                self.feed(bytes.fromhex("1a0c05420d05423f21050000003fff"))

        self.client.async_send = send
        self.client.startup_retries = 1
        self.client.startup_retry_delay_s = 0
        await self.client._async_startup_step(0x1A)
        self.assertEqual(sent, ["1a0000", "420001"])

    def test_meter_flags_and_sentinels(self):
        caps = bytearray(INFO)
        caps[27:35] = bytes.fromhex("0000000000000001")
        self.feed(caps)
        snapshot = bytearray.fromhex("4152014100" + "00" * 80)
        snapshot[27:35] = bytes.fromhex("4001020502001480")
        snapshot[37:45] = bytes.fromhex("80001e00000a0100")
        snapshot[47:55] = bytes.fromhex("80100000000a0c0f")
        self.feed(snapshot)
        vals = self.client.last_mc_info
        self.assertIsNone(vals["odometer"])
        self.assertIsNone(vals["tripA"])
        self.assertEqual(vals["tripB"], 1)
        self.assertIsNone(vals["range"])
        self.assertEqual(vals["max_lean_left"], 12)
        self.assertEqual(vals["max_lean_right"], 15)
        self.assertEqual(vals["fuel_notification"], 2)
        instant = bytearray.fromhex("453e04" + "ff" * 62)
        instant[25:29] = bytes.fromhex("0537104d")
        instant[55:65] = bytes.fromhex("05342003e904ff008c90")
        self.feed(instant)
        vals = self.client.last_riding_log_ext
        self.assertIsNone(vals["instant_fuel_consumption"])
        self.assertIsNone(vals["meter_battery12V"])
        self.assertEqual(vals["odometer"], 1001)
        caps[33:35] = b"\xff\xff"
        self.feed(caps, instant, snapshot)
        self.assertAlmostEqual(
            self.client.last_riding_log_ext["instant_fuel_consumption"], 7.7
        )
        self.assertEqual(self.client.last_mc_info["tripA"], 3)
        self.assertEqual(self.client.last_mc_info["range"], 16)
        snapshot[37:40] = b"\x01\xff\xff"
        snapshot[53] = 127
        self.feed(snapshot)
        self.assertIsNone(self.client.last_mc_info["tripA"])
        self.assertIsNone(self.client.last_mc_info["max_lean_left"])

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

    def test_empty_motion_block_and_partial_sentinels(self):
        self.feed(INFO, MID)
        self.feed(MID[:7] + b"\xff" * (len(MID) - 7))
        self.assertIsNone(self.rx[-1][1])
        self.assertFalse(self.client.stationary_mid)
        self.assertEqual(self.client.last_riding_log["rpm"], 2096)
        for start, end, key in (
            (7, 9, "status_fuel_injection"),
            (9, 11, "wheel_kph"),
            (11, 13, "rpm"),
            (13, 14, "gear"),
        ):
            with self.subTest(key=key):
                packet = bytearray(MID)
                packet[start:end] = b"\xff" * (end - start)
                self.feed(packet)
                sample = self.client.last_riding_log
                self.assertIsNone(sample[key])
                if key != "rpm":
                    self.assertEqual(sample["rpm"], 2096)
        # A valid secondary block can still be used independently.
        packet = bytearray(MID[:7] + b"\xff" * (len(MID) - 7))
        packet[35:42] = bytes.fromhex("05190010802030")
        self.feed(packet)
        sample = self.client.last_riding_log
        self.assertEqual(sample["front_brake_pressure"], 25)
        for key in (
            "wheel_kph",
            "rpm",
            "gear",
            "throttle",
            "lean_deg",
            "accel_g",
            "engine_torque_actual",
        ):
            self.assertIsNone(sample[key], key)

    def test_empty_dynamics_blocks_do_not_create_imu_or_suspension(self):
        packet = bytearray(HIGH)
        for offset in range(5, 45, 10):
            packet[offset : offset + 2] = bytes.fromhex("0518")
        self.feed(packet)
        self.assertFalse(self.m._has_readings(self.client.last_riding_log_high))
        packet[7:9] = bytes.fromhex("0022")
        packet[21:23] = bytes.fromhex("0080")
        self.feed(packet)
        data = self.client.last_riding_log_high
        self.assertEqual(data["rr_suspension_stroke"], 34 / 64)
        self.assertEqual(data["ay"], 0)
        self.assertIsNone(data["fr_suspension_stroke"])
        self.assertIsNone(data["az"])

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
        # No incomplete announcement may leave a prior clock permission in force.
        self.assertIsNone(self.client.last_general_setting_capability)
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
        write_reply = bytes.fromhex("1b0c8a1b00054a") + updated[7:]
        readback = bytes.fromhex("1b0c8b1b00050a") + updated[7:]
        replies = iter([current, write_reply, readback])
        writes = []

        async def send(payload):
            writes.append(payload)
            self.feed(bytes.fromhex("200c871b00054a01ffffffffffffff"))
            self.assertFalse(self.client._response[1].done())
            if len(writes) == 3:
                # Delayed write responses and unrelated settings must not end the read.
                self.feed(
                    write_reply,
                    write_reply[:2] + b"\x8b" + write_reply[3:],
                    readback[:3] + b"\x48" + readback[4:],
                )
                self.assertFalse(self.client._response[1].done())
            self.feed(next(replies))

        self.client.async_send = send
        result = await self.clock.async_sync_clock(self.client, lambda: NOW)
        self.assertEqual(result, "verified")
        self.assertEqual(
            writes, [read, bytes.fromhex("1b0c00ffff054a01961f0c1a173a2a"), read]
        )

    async def test_clock_ignores_duplicate_startup_settings_before_writing(self):
        previous = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        # A live reading has a different shift-lamp byte and is already current.
        fresh = bytes.fromhex("1b0c8b1b00050a00981f0c1a173a2a")
        self.feed(supported_clock(), previous)
        for replies, status in (
            ((previous,), "read_timeout"),
            ((previous, fresh), "already_current"),
        ):
            with self.subTest(status=status):
                self.client.async_send = AsyncMock(
                    side_effect=lambda _: self.feed(*replies)
                )
                self.assertEqual(
                    await self.clock.async_sync_clock(self.client, lambda: NOW),
                    status,
                )
                self.client.async_send.assert_awaited_once_with(
                    self.m._build_general_settings_request_frame()
                )

    async def test_clock_aborts_on_conflicting_settings_during_proxy_write(self):
        self.feed(supported_clock())
        first = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        changed = bytes.fromhex("1b0c8b1b00050a00981f0c1a0a1430")
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(first, changed)
        )
        with self.assertRaisesRegex(self.m.BleakError, "Conflicting"):
            await self.clock.async_sync_clock(self.client, lambda: NOW)
        self.client.async_send.assert_awaited_once()

    async def test_clock_rejects_a_damaged_replacement_even_after_a_duplicate(self):
        old = bytes.fromhex("1b0c011b00050a00961f0c1a0a1430")
        self.feed(supported_clock())
        for sequence, damaged in enumerate(
            (old[:-1], bytes.fromhex("1b06021b00050a0098")), start=2
        ):
            current = old[:2] + bytes([sequence]) + old[3:]
            self.client.async_send = AsyncMock(
                side_effect=lambda _: self.feed(current, damaged, current)
            )
            with self.assertRaisesRegex(self.m.BleakError, "Conflicting"):
                await self.clock.async_sync_clock(self.client, lambda: NOW)
            self.client.async_send.assert_awaited_once_with(
                self.m._build_general_settings_request_frame()
            )

    async def test_duplicate_write_reply_does_not_verify_clock(self):
        self.feed(supported_clock())
        old = bytes.fromhex("1b0c011b00050a00961f0c1a0a1430")
        # Some meters return an unspecified block type. The duplicate sequence
        # must still be rejected even with a matching clock.
        written = bytes.fromhex("1b0c021b00ffff00961f0c1a173a2a")
        replies = iter((old, written, written))
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(next(replies))
        )
        result = await self.clock.async_sync_clock(self.client, lambda: NOW)
        self.assertEqual(result, "unverified")
        self.assertEqual(
            [call.args[0][7] for call in self.client.async_send.await_args_list],
            [0, 1, 0],
        )

    async def test_auto_startup_continues_without_optional_settings_only_with_telemetry(
        self,
    ):
        c = self.client
        c.config["startup_frames"] = [0x40, 0x41, 0x1B, 0x48, 0x1E, 0x45]
        c.startup_retries = 0
        samples = {
            0x40: INFO,
            0x41: bytes.fromhex("415201410005140000000000000090" + "ff" * 70),
            0x45: bytes.fromhex("2002034500"),
        }

        async def send(p):
            if p[0] in samples:
                self.feed(samples[p[0]])

        c.async_send = AsyncMock(side_effect=send)
        await c.async_startup_sequence()
        self.assertEqual(c.optional_timeouts, {0x1B, 0x48, 0x1E})
        self.assertEqual(c.async_send.await_args.args[0][0], 0x45)
        self.assertIsNone(c.last_vehicle_settings)
        with self.assertRaises(TimeoutError):
            await c._async_startup_step(0x47)
        c.last_mc_info = None
        with self.assertRaises(TimeoutError):
            await c._async_startup_step(0x48)

    async def test_clock_requires_each_field_written_by_the_packet(self):
        self.client.async_general_exchange = AsyncMock()
        for byte, shift in ((10, 6), (10, 4), (10, 2), (10, 0), (11, 6), (11, 4)):
            for mode in (1, 2, 3):
                with self.subTest(byte=byte, shift=shift, mode=mode):
                    caps = bytearray(supported_clock())
                    caps[byte] |= mode << shift
                    self.feed(caps)
                    self.assertFalse(
                        self.client.last_general_setting_capability[
                            "clock_sync_supported"
                        ]
                    )
                    self.assertEqual(
                        await self.clock.async_sync_clock(self.client, lambda: NOW),
                        "unsupported",
                    )
        self.client.async_general_exchange.assert_not_awaited()

    async def test_clock_requires_complete_valid_read_and_readback(self):
        self.feed(supported_clock())
        old = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        synced = SETTINGS[:7] + bytes.fromhex("00961f0c1a173a2a")
        invalid = [synced[:i] + b"\xff" + synced[i + 1 :] for i in range(9, 15)]
        invalid.append(synced[:10] + b"\x02" + synced[11:])  # February 31
        # Unknown bits would be discarded by the clock writer even though
        # the masked calendar value looks valid. Also reject extra fields.
        invalid.extend(
            synced[:i] + bytes([synced[i] | 0x80]) + synced[i + 1 :]
            for i in (9, 10, 12, 13, 14)
        )
        invalid.append(bytes([0x1B, 13]) + synced[2:] + b"\x01")
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            for bad in invalid:
                with self.subTest(clock=bad[9:]):
                    exchange = self.client.async_general_exchange = AsyncMock(
                        return_value=bad
                    )
                    self.assertEqual(
                        await self.clock.async_sync_clock(self.client, lambda: NOW),
                        "unexpected_settings",
                    )
                    exchange.assert_awaited_once_with(
                        self.m._build_general_settings_request_frame()
                    )
                    exchange.side_effect = [old, synced, bad]
                    self.assertEqual(
                        await self.clock.async_sync_clock(self.client, lambda: NOW),
                        "unverified",
                    )

    async def test_clock_allows_small_drift_across_midnight(self):
        self.feed(supported_clock())
        old = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        midnight = SETTINGS[:7] + bytes.fromhex("00961f0c1a173b3b")
        self.client.async_general_exchange = AsyncMock(
            side_effect=[old, midnight, midnight[:2] + b"\x8b" + midnight[3:]]
        )
        times = iter([NOW.replace(minute=59, second=59), NOW + timedelta(seconds=80)])
        self.assertEqual(
            await self.clock.async_sync_clock(self.client, lambda: next(times)),
            "verified",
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

    async def test_z500_override_requires_complete_direct_identity(self):
        model = (
            bytes.fromhex("03207a03000271")
            + b"ML5ER500\x02\x72FADA5555\x02\x738"
            + b"\xff" * 7
        )
        for invalid in (
            model[:3] + b"\x48" + model[4:],
            model[:4] + b"\x01" + model[5:],
            b"\x03\x13" + model[2:22],  # Shortened to a 13-character identifier
            model[:25] + b"\xff" * 10,
            model[:27] + b"\x00" + model[28:],
        ):
            self.feed(GENERAL, model)
            self.assertTrue(self.client.is_er500)
            self.feed(invalid)
            self.client.async_general_exchange = AsyncMock(return_value=SETTINGS)
            self.assertEqual(
                await self.clock.async_sync_clock(
                    self.client, lambda: NOW, z500_test=True, parked=lambda: True
                ),
                "unsupported",
            )
            self.client.async_general_exchange.assert_not_awaited()

    async def test_extended_log_startup_ignores_empty_and_unsupported_packets(self):
        self.feed(INFO)
        empty = bytearray.fromhex("453401" + "ff" * 52)
        empty[15:17] = bytes.fromhex("0517")
        disabled = empty.copy()
        disabled[19] = 100  # No oil temperature on this profile.
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(empty, disabled, MID)
        )
        with self.assertRaises(TimeoutError):
            await self.client._async_startup_step(0x45)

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

    async def test_incomplete_capability_during_read_revokes_permission(self):
        caps = supported_clock()
        for damaged in (
            caps[:-1],
            caps[:-1] + b"\x00",
            caps[:5] + b"\xff\xff" + caps[7:],
            caps[:5] + b"\x05\x41" + caps[7:],
        ):
            with self.subTest(damaged=damaged):
                self.feed(caps)

                async def send(packet):
                    self.feed(damaged, SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430"))

                self.client.async_send = AsyncMock(side_effect=send)
                status = await self.clock.async_sync_clock(self.client, lambda: NOW)
                self.assertEqual(status, "unsupported")
                self.client.async_send.assert_awaited_once_with(
                    self.m._build_general_settings_request_frame()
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
