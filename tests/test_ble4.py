"""Read-only BLE4 transport and parser checks. All frames except BATTERY are synthetic."""

from __future__ import annotations

import importlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_sample_frames import _load_parser_module

# Public screenshot in Zen3515/homeassistant-kawasaki-rideology-ble#1.
BATTERY = bytes.fromhex("520e004d6400dcd70fb40fac46454444")
INFO = bytes.fromhex("02120008e500007b000141000000000000140a00")
COOLANT = bytes.fromhex("030c00000008e500a00000840000")
ICE_ID = b"\x08\x0aE7FE0-0227"
HEV_ID = b"\x08\x0a69CF0-0324"


def gatt(profile, *, primary=True, stream=True, control=True):
    targets = {}
    for i, (uuid, present) in enumerate(
        (
            (profile.notify, primary),
            (profile.stream, stream),
            (profile.control, control),
        ),
        1,
    ):
        if present:
            targets[uuid] = SimpleNamespace(
                uuid=uuid,
                handle=i,
                properties=["write-without-response"] if i == 3 else ["notify"],
            )
    return SimpleNamespace(
        services={
            1: SimpleNamespace(
                uuid=profile.service,
                characteristics=list(targets.values()),
                get_characteristic=targets.get,
            )
        }
    )


class TestBle4(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = _load_parser_module()
        cls.b = importlib.import_module("kawasaki_test.ble4")

    def client(self, profile, *, model=None, **features):
        self.rx = []
        c = self.m.KawiBle5Client(
            config={
                "auto_detect": model is None,
                "ble4_model": model,
                "ble4_timeout_s": 0.005,
            },
            on_frame=lambda *args: self.rx.append(args),
        )
        c._services_cache = gatt(profile, **features)
        c._resolve_gatt_targets()
        c._client = SimpleNamespace(
            is_connected=True, write_gatt_char=AsyncMock(), start_notify=AsyncMock()
        )
        return c

    async def test_start_uses_current_connections_services_property(self):
        """Bleak 2.x only provides services through a property after connect."""
        for profile, selected, identifier in (
            (self.b.ICE, None, ICE_ID),
            (self.b.EVHEV, self.b.MODEL_HYBRID, HEV_ID),
        ):
            with self.subTest(profile=profile.service):
                device = SimpleNamespace(address="AA:BB:CC:DD:EE:FF")
                c = self.m.KawiBle5Client(
                    ble_device=device,
                    config={
                        "auto_detect": selected is None,
                        "ble4_model": selected,
                        "ble4_timeout_s": 0.005,
                    },
                )
                incoming = {}

                async def subscribe(target, callback, **kwargs):
                    incoming[target.uuid] = callback

                async def write(target, payload, *, response):
                    self.assertEqual(target.uuid, profile.control)
                    if reply := {7: identifier, 1: INFO}.get(payload[0]):
                        incoming[profile.notify](1, bytearray(reply))

                backend = SimpleNamespace(
                    is_connected=True,
                    services=gatt(profile),
                    start_notify=subscribe,
                    write_gatt_char=write,
                    stop_notify=AsyncMock(),
                    disconnect=AsyncMock(),
                )
                with patch.object(self.m, "establish_connection", return_value=backend):
                    await c.async_start()
                    self.assertEqual(set(incoming), {profile.notify, profile.stream})
                    await c.async_startup_sequence()
                    self.assertEqual(c.ble4.meter_id, identifier[2:].decode())
                    self.assertTrue(c.ble4.received_data)
                    await c.async_stop()
                    self.assertEqual(backend.stop_notify.await_count, 2)
                    backend.disconnect.assert_awaited_once()

    def test_ninja7_owner_packet(self):
        d = self.b.parse_telemetry(self.b.MODEL_HYBRID, BATTERY, stream=False)
        self.assertEqual(
            d,
            {
                "traction_battery_soc": 77,
                "traction_battery_soh": 100,
                "traction_battery_voltage": 56.535,
                "traction_battery_temperature_max": 20,
                "traction_battery_temperature_min": 19,
            },
        )
        self.assertFalse(
            self.b.parse_telemetry(self.b.MODEL_Z900, BATTERY, stream=False)
        )
        invalid = self.b.parse_telemetry(
            self.b.MODEL_HYBRID, BATTERY[:2] + b"\xff" * 14, stream=False
        )
        self.assertTrue(all(value is None for value in invalid.values()))

    def test_readonly_hybrid_fields(self):
        def parse(p, stream=False):
            return self.b.parse_telemetry(self.b.MODEL_HYBRID, p, stream=stream)

        self.assertEqual(
            parse(INFO),
            {
                "odometer": 2277,
                "tripA": 12.3,
                "tripB": 32.1,
                "fuel_gauge": 5,
                "range": 10,
            },
        )
        self.assertEqual(
            parse(COOLANT), {"water_temperature": 80, "meter_battery12V": 13.2}
        )
        self.assertEqual(
            parse(bytes.fromhex("420b7b") + b"\x00" * 10)["meter_battery12V"], 12.3
        )
        self.assertEqual(
            parse(bytes.fromhex("35024840")),
            {"transmission_mode": "AT", "hybrid_mode": "HEV Range"},
        )
        stream = bytes.fromhex("311200000c800000100000004000000000000003")
        self.assertEqual(
            parse(stream, True),
            {"rpm": 3200, "gear": 3, "wheel_kph": 50, "throttle": 50},
        )
        self.assertNotIn("oil_temperature", parse(COOLANT))

    def test_z900_mode_and_traction(self):
        def settings(code, mode, model=self.b.MODEL_Z900):
            return self.b.parse_telemetry(
                model, bytes((5, 7, code, 0x30, 0, mode << 3, 0, 0, 0)), stream=False
            )

        for mode, name, ktrc, power in [
            (1, "Sport", "1", "Full"),
            (2, "Road", "2", "Full"),
            (3, "Rain", "3", "Low"),
            (4, "Rider", "Off", "Low"),
        ]:
            self.assertEqual(
                settings(0x13, mode),
                {"riding_mode": name, "power_mode": power, "ktrc": ktrc},
            )
        self.assertEqual(settings(0x31, 4)["ktrc"], "2")
        self.assertEqual(settings(0x31, 4, self.b.MODEL_Z900_23), {"ktrc": "2"})
        self.assertFalse(settings(0x31, 4, self.b.MODEL_HYBRID))

    def test_alternate_ice_info_and_unavailable_range(self):
        b = self.b
        alternate = bytes([0x12]) + INFO[1:]
        expected = b.parse_telemetry(b.MODEL_Z900, INFO, stream=False)
        self.assertEqual(expected["range"], 10)
        self.assertEqual(
            b.parse_telemetry(b.MODEL_Z900, alternate, stream=False), expected
        )
        self.assertFalse(b.parse_telemetry(b.MODEL_Z900, alternate, stream=True))
        self.assertFalse(b.parse_telemetry(b.MODEL_HYBRID, alternate, stream=False))
        missing = INFO[:17] + bytes.fromhex("17e800")
        fields = b.parse_telemetry(b.MODEL_Z900, missing, stream=False)
        self.assertIsNone(fields["range"])
        self.assertEqual(fields["fuel_gauge"], 5)

    def test_malformed_and_ambiguous_packets(self):
        b = self.b
        for model in b.MODEL_PROFILES:
            for stream in (True, False):
                for packet in (
                    b"",
                    b"\x02",
                    INFO[:-1],
                    BATTERY + b"\0",
                    bytes.fromhex("520100"),
                    bytes.fromhex("310100"),
                ):
                    self.assertEqual(
                        b.parse_telemetry(model, packet, stream=stream), {}
                    )
        self.assertEqual(b.parse_telemetry(b.MODEL_Z900, INFO, stream=True), {})
        self.assertEqual(b.parse_telemetry(b.MODEL_Z900, COOLANT, stream=True), {})

    async def test_z900_gatt_and_rapid_replies(self):
        c = self.client(self.b.ICE)
        await c._async_start_notifications(allow_pair_fallback=False)
        self.assertEqual(c._client.start_notify.await_count, 2)
        sent = []
        replies = {
            7: ICE_ID,
            1: INFO,
            6: bytes.fromhex("050731000020000000"),
            9: b"\x06\x01\0",
            8: bytes.fromhex("0405000000007d"),
        }

        async def respond(target, payload, *, response):
            self.assertFalse(response)
            self.assertEqual(target.uuid, self.b.ICE.control)
            sent.append(payload.hex())
            c._handle_notify(1, bytearray(replies[payload[0]]))

        c._client.write_gatt_char.side_effect = respond
        await c.async_startup_sequence()
        self.assertEqual(sent, ["0700", "0100", "0600", "0900", "0800"])
        self.assertEqual(c.ble4.model, self.b.MODEL_Z900)
        self.assertEqual(self.rx[1][1]["riding_mode"], "Rider")
        self.assertEqual(self.rx[1][1]["ktrc"], "2")
        before = len(self.rx)
        c._handle_notify(2, bytearray(INFO))
        c._handle_notify(111, bytearray(INFO))
        self.assertEqual(len(self.rx), before)
        stream = bytearray.fromhex("01120bb820000000000000000000000040000200")
        c._handle_notify(c._notify_targets[1], stream)
        self.assertEqual(
            self.rx[-1][1], {"rpm": 3000, "wheel_kph": 100, "gear": 2, "throttle": 50}
        )
        for command in (
            "0400",
            "0500",
            "1b0c00ffff054a01961f0c1a173a2a",
            "0300",
            "4100",
        ):
            with self.assertRaises(ValueError):
                await c.async_send(bytes.fromhex(command))
        self.assertEqual(len(sent), 5)

    async def test_ninja7_identification_and_missing_optional_replies(self):
        c = self.client(self.b.EVHEV, stream=False)
        self.assertEqual(len(c._notify_targets), 1)

        async def reply(payload):
            if packet := {7: HEV_ID, 49: BATTERY}.get(payload[0]):
                c._handle_notify(1, bytearray(packet))

        c.async_send = AsyncMock(side_effect=reply)
        await c.async_startup_sequence()
        self.assertEqual(c.ble4.model, self.b.MODEL_HYBRID)
        self.assertEqual(self.rx[-1][1]["traction_battery_soc"], 77)
        self.assertEqual(
            [c.args[0].hex() for c in c.async_send.await_args_list],
            ["0700", "0100", "0600", "1900", "0800", "310100", "4100", "2100"],
        )
        c.async_send.reset_mock()
        await c.async_request_mc_info()
        self.assertEqual(
            [c.args[0].hex() for c in c.async_send.await_args_list],
            ["0100", "0600", "310100", "2100"],
        )

    async def test_unknown_meters_fail_closed(self):
        for profile, selected, reply in [
            (self.b.EVHEV, None, None),
            (self.b.ICE, self.b.MODEL_Z900, HEV_ID),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x0a" + b"\xff" * 10),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x03E7F"),
            (self.b.EVHEV, None, b"\x08\x0a69870-0354"),
        ]:
            c = self.client(profile, model=selected)
            c.async_send = AsyncMock(
                side_effect=lambda req: c._handle_notify(1, reply) if reply else None
            )
            with self.assertRaises(RuntimeError):
                await c.async_startup_sequence()
            c.async_send.assert_awaited_once_with(bytes.fromhex("0700"))
            self.assertFalse(c.ble4.allows(self.b.SETTINGS))
        with self.assertRaises(RuntimeError):
            self.client(self.b.ICE, model=self.b.MODEL_HYBRID)
        with self.assertRaises(RuntimeError):
            self.client(self.b.ICE, control=False)

    async def test_conflicting_meter_blocks_further_reads_and_updates(self):
        c = self.client(self.b.ICE)

        async def reply(data):
            if data == self.b.IDENTIFY:
                c._handle_notify(1, ICE_ID)
            elif data == self.b.INFO:
                c._handle_notify(1, INFO)

        c.async_send = AsyncMock(side_effect=reply)
        await c.async_startup_sequence()
        c.async_send.reset_mock()
        c._handle_notify(1, b"\x08\x0aE7FD0-0328")
        c._handle_notify(1, ICE_ID)
        c._handle_notify(1, INFO)
        self.assertEqual(len(self.rx), 1)
        self.assertFalse(c.ble4.allows(self.b.SETTINGS))
        with self.assertRaises(RuntimeError):
            await c.async_request_mc_info()
        c.async_send.assert_not_awaited()

    async def test_manual_profile_without_meter_id_needs_real_telemetry(self):
        c = self.client(self.b.ICE, model=self.b.MODEL_Z900)
        c.async_send = AsyncMock()
        with self.assertRaises(TimeoutError):
            await c.async_startup_sequence()
        c.async_send = AsyncMock(
            side_effect=lambda p: (
                c._handle_notify(1, INFO) if p == self.b.INFO else None
            )
        )
        await c.async_startup_sequence()
        self.assertEqual(self.rx[-1][1]["fuel_gauge"], 5)

    async def test_secondary_notify_failure_keeps_primary_only(self):
        client = self.client(self.b.ICE)
        client._client.start_notify.side_effect = [None, self.m.BleakError("failed")]
        with self.assertLogs(self.m.__name__, level="WARNING"):
            await client._async_start_notifications(allow_pair_fallback=False)
        self.assertEqual([t.uuid for t in client._notify_targets], [self.b.ICE.notify])
        client = self.client(self.b.ICE)
        client._client.start_notify.side_effect = self.m.BleakError("failed")
        with self.assertRaises(self.m.BleakError):
            await client._async_start_notifications(allow_pair_fallback=False)

    async def test_2023_profile_uses_ktrc_only(self):
        client = self.client(self.b.ICE)

        def respond(data):
            if data == self.b.IDENTIFY:
                client._handle_notify(1, b"\x08\x0aE7FD0-0328")
            elif data == self.b.SETTINGS:
                client._handle_notify(1, bytes.fromhex("050731300008000000"))

        client.async_send = AsyncMock(side_effect=respond)
        await client.async_startup_sequence()
        self.assertEqual(client.ble4.model, self.b.MODEL_Z900_23)
        self.assertEqual(self.rx[-1][1], {"ktrc": "2"})
