"""BLE4 transport, clock and parser checks. All frames except BATTERY are synthetic."""

from __future__ import annotations

import importlib
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_sample_frames import _load_parser_module

# Public screenshot in Zen3515/homeassistant-kawasaki-rideology-ble#1.
BATTERY = bytes.fromhex("520e004d6400dcd70fb40fac46454444")
INVERTER = bytes.fromhex("23 10 00 00 00 00 00 00 15 e0 16 12 50 4b 46 00 00 00")
POWERTRAIN = bytes.fromhex(
    "11 12 16 f3 00 00 ff 85 f9 00 ff 06 01 2c 00 00 00 00 00 00"
)
MOTION = bytes.fromhex("31 12 00 00 0c 80 fa 24 10 00 fe 80 40 00 00 00 00 00 70 83")
INFO = bytes.fromhex("02120008e500007b000141000000000000140a00")
COOLANT = bytes.fromhex("030c00000008e500a00000840000")
ICE_ID = b"\x08\x0aE7FE0-0227"
HEV_ID = b"\x08\x0a69CF0-0324"


HEV_GENERAL = bytes.fromhex("160a 44 1f 0c 1a 0c 01 02 00 15 23")
ICE_GENERAL = bytes.fromhex("0609 44 1f 0c 1a 0c 01 00 15 20")
SERVICE = bytes.fromhex("070c 5f 0c 1a 00 27 10 4a 0b 1b 14 40 28")
EMC = bytes.fromhex("420b 80 db e0 00 00 00 00 00 50 00 1e")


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

    def client(self, profile, *, model=None, clock_test=False, **features):
        self.rx = []
        c = self.m.KawiBle5Client(
            config={
                "auto_detect": model is None,
                "ble4_model": model,
                "clock_sync": self.b.CLOCK_BLE4_TEST if clock_test else "off",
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
                "traction_battery_cell_voltage_max": 4.020,
                "traction_battery_cell_voltage_min": 4.012,
                "traction_battery_temperature_max": 20,
                "traction_battery_temperature_min": 19,
                "traction_battery_fet_temperature_max": 18,
                "traction_battery_fet_temperature_min": 18,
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
                "average_fuel_mileage": 0,
                "range": 10,
            },
        )
        self.assertEqual(
            parse(COOLANT),
            {
                "water_temperature": 80,
                "meter_battery12V": 13.2,
                "instant_fuel_consumption": 0,
            },
        )
        self.assertEqual(
            parse(bytes.fromhex("420b7b") + b"\x00" * 10)["meter_battery12V"], 12.3
        )
        self.assertEqual(
            parse(bytes.fromhex("35024840")),
            {
                "transmission_mode": "AT",
                "hybrid_mode": "HEV Range",
                "walk_status": "Off",
                "low_mode_switch": 0,
            },
        )
        self.assertEqual(
            parse(INVERTER),
            {
                "instant_electric_consumption": None,
                "drive_ready_status": 0,
                "motor_drive": 0,
                "power_limited": 0,
                "e_boost_quantity": 0,
                "e_boost_status": 0,
                "inverter_1_dc_voltage": 56.0,
                "inverter_2_dc_voltage": 56.5,
                "inverter_coil_temperature": 30,
                "inverter_capacitor_temperature": 25,
                "inverter_mosfet_temperature": 20,
            },
        )
        self.assertEqual(
            parse(POWERTRAIN, True),
            {
                "traction_battery_current": -12.5,
                "inverter_1_current": -12.3,
                "inverter_2_current": -7,
                "motor_torque_actual": -25.0,
                "motor_torque_request": 30.0,
                "engine_torque_actual": 0,
                "engine_torque_request": 0,
                "fuel_injection_quantity": 0,
            },
        )
        self.assertEqual(
            parse(MOTION, True),
            {
                "rpm": 3200,
                "motor_rpm": -1500,
                "gear": 3,
                "wheel_kph": 50,
                "throttle": 50,
                "lean_deg": 25,
                "accel_g": 0.25,
            },
        )
        self.assertNotIn("oil_temperature", parse(COOLANT))

    def test_hybrid_fuel_bars_do_not_include_range_bits(self):
        b = self.b
        for bars in range(8):
            packet = INFO[:17] + bytes([0xE2 | (bars << 2)]) + INFO[18:]
            fields = b.parse_telemetry(b.MODEL_HYBRID, packet, stream=False)
            self.assertEqual(fields["fuel_gauge"], bars if bars < 7 else None)
            self.assertEqual(fields["range"], 522)

    def test_hybrid_channels_and_lengths(self):
        b = self.b
        for packet, stream in (
            (BATTERY, False),
            (INVERTER, False),
            (POWERTRAIN, True),
            (MOTION, True),
        ):
            with self.subTest(frame=packet[0]):
                self.assertFalse(
                    b.parse_telemetry(b.MODEL_HYBRID, packet, stream=not stream)
                )
                for model in (b.MODEL_Z900, b.MODEL_Z900_23):
                    self.assertFalse(b.parse_telemetry(model, packet, stream=stream))
                short = bytes([packet[0], packet[1] - 1]) + packet[2:-1]
                for truncated in (packet[:-1], short):
                    self.assertFalse(
                        b.parse_telemetry(b.MODEL_HYBRID, truncated, stream=stream)
                    )
                if stream:
                    filled = packet[:2] + b"\xff" * packet[1]
                    self.assertFalse(
                        b.parse_telemetry(b.MODEL_HYBRID, filled, stream=True)
                    )

    def test_hybrid_invalid_fields_do_not_discard_valid_neighbors(self):
        b = self.b
        for packet, stream, offset, raw, key, expected in (
            (BATTERY, False, 8, "1389", "traction_battery_cell_voltage_max", None),
            (BATTERY, False, 10, "1388", "traction_battery_cell_voltage_min", 5.0),
            (BATTERY, False, 14, "fa", "traction_battery_fet_temperature_max", 200),
            (INVERTER, False, 8, "2710", "inverter_1_dc_voltage", 100.0),
            (INVERTER, False, 10, "2711", "inverter_2_dc_voltage", None),
            (INVERTER, False, 14, "fb", "inverter_mosfet_temperature", None),
            (POWERTRAIN, True, 2, "2ee1", "traction_battery_current", None),
            (POWERTRAIN, True, 6, "ec77", "inverter_1_current", None),
            (POWERTRAIN, True, 8, "7e", "inverter_2_current", None),
            (POWERTRAIN, True, 10, "fe00", "motor_torque_actual", -51.2),
            (POWERTRAIN, True, 12, "0200", "motor_torque_request", None),
            (MOTION, True, 6, "9e58", "motor_rpm", -25000),
            (MOTION, True, 6, "61a9", "motor_rpm", None),
            (MOTION, True, 8, "0400", "wheel_kph", 13),
            (MOTION, True, 10, "03fe", "lean_deg", None),
            (MOTION, True, 18, "c883", "accel_g", None),
        ):
            with self.subTest(key=key, raw=raw):
                updated = bytearray(packet)
                value = bytes.fromhex(raw)
                updated[offset : offset + len(value)] = value
                original = b.parse_telemetry(b.MODEL_HYBRID, packet, stream=stream)
                self.assertEqual(
                    b.parse_telemetry(b.MODEL_HYBRID, bytes(updated), stream=stream),
                    {**original, key: expected},
                )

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
            2: COOLANT,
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
        self.assertEqual(sent, ["0700", "0900", "0100", "0600", "0800", "0200"])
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
            self.rx[-1][1],
            {
                "rpm": 3000,
                "wheel_kph": 100,
                "gear": 2,
                "throttle": 50,
                "abs_front_status": 0,
                "abs_rear_status": 0,
            },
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
        self.assertEqual(len(sent), 6)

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
            ["0700", "1900", "0100", "0600", "0200", "0800", "310100", "4100", "2100"],
        )
        c.async_send.reset_mock()
        await c.async_request_mc_info()
        self.assertEqual(
            [c.args[0].hex() for c in c.async_send.await_args_list],
            ["1900", "0100", "0600", "0200", "0800", "310100", "4100", "2100"],
        )

    async def test_unknown_meters_fail_closed(self):
        for profile, selected, reply in [
            (self.b.EVHEV, None, None),
            (self.b.ICE, self.b.MODEL_Z900, HEV_ID),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x0a" + b"\xff" * 10),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x03E7F"),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08"),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x00"),
            (self.b.ICE, self.b.MODEL_Z900, b"\x08\x0bE7FD0-0328"),
            (self.b.EVHEV, None, b"\x08\x0a69870-0999"),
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

    async def test_manual_fallback_rejects_settings_or_flags_alone(self):
        b = self.b
        for profile, model, request, payload in (
            (b.ICE, b.MODEL_Z900, b.SETTINGS, bytes.fromhex("050713000020000000")),
            (b.EVHEV, b.MODEL_HYBRID, b.SETTINGS, bytes.fromhex("35024a40")),
            (
                b.EVHEV,
                b.MODEL_HYBRID,
                b.BATTERY_FLAGS,
                bytes.fromhex("320780000000000000"),
            ),
        ):
            with self.subTest(model=model, request=request):
                c = self.client(profile, model=model)

                async def send(p):
                    if p == request:
                        c._handle_notify(1, bytearray(payload))

                c.async_send = send
                with self.assertRaisesRegex(TimeoutError, "No usable BLE4 telemetry"):
                    await c.async_startup_sequence()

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

    async def test_optional_stream_pairing_failure_keeps_working_subscription(self):
        for failure in (NotImplementedError(), self.m.BleakError("pair failed"), False):
            with self.subTest(failure=type(failure).__name__):
                client = self.client(self.b.ICE)
                client.pair_before_startup = True
                backend = client._client
                backend.services = gatt(self.b.ICE)
                backend.pair = AsyncMock(side_effect=[failure])
                backend.stop_notify = AsyncMock()
                backend.start_notify.side_effect = [
                    None,
                    self.m.BleakError("Insufficient authentication"),
                ]
                with self.assertLogs(self.m.__name__, level="WARNING"):
                    await client._async_start_notifications(allow_pair_fallback=True)
                backend.pair.assert_awaited_once()
                backend.stop_notify.assert_not_awaited()
                self.assertEqual(backend.start_notify.await_count, 2)
                self.assertEqual(
                    [t.uuid for t in client._notify_targets], [self.b.ICE.notify]
                )

    async def test_optional_stream_pairing_success_refreshes_handles(self):
        client = self.client(self.b.ICE)
        client.pair_before_startup = True
        backend = client._client
        original = client._notify_targets[0]
        backend.services = gatt(self.b.ICE)
        backend.pair = AsyncMock(return_value=None)
        backend.stop_notify = AsyncMock()
        backend.start_notify.side_effect = [
            None,
            self.m.BleakError("Insufficient authorization"),
            None,
            None,
        ]
        await client._async_start_notifications(allow_pair_fallback=True)
        backend.pair.assert_awaited_once()
        backend.stop_notify.assert_awaited_once_with(original)
        self.assertEqual(backend.start_notify.await_count, 4)
        self.assertIsNot(original, client._notify_targets[0])
        self.assertIs(
            backend.start_notify.await_args.args[0], client._notify_targets[1]
        )

    async def test_reconnect_during_failed_stream_pairing_requires_new_primary(self):
        client = self.client(self.b.ICE)
        client.pair_before_startup = True
        backend = client._client
        backend.services = gatt(self.b.ICE)

        async def failed_pair():
            backend.is_connected = False
            raise self.m.BleakError("pair failed")

        backend.pair = failed_pair
        backend.connect = AsyncMock(
            side_effect=lambda: setattr(backend, "is_connected", True)
        )
        backend.start_notify.side_effect = [
            None,
            self.m.BleakError("Insufficient authorization"),
            self.m.BleakError("primary unavailable"),
        ]
        with self.assertRaisesRegex(self.m.BleakError, "primary unavailable"):
            await client._async_start_notifications(allow_pair_fallback=True)
        backend.connect.assert_awaited_once()
        self.assertEqual(backend.start_notify.await_count, 3)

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

    async def test_supported_meters_have_distinct_ids_and_expected_service(self):
        b = self.b
        all_ids = set()
        for model, ids in b.METERS.items():
            self.assertIn(model, b.MODEL_NAMES)
            self.assertFalse(all_ids & ids)
            all_ids.update(ids)
            for meter in ids:
                self.assertEqual(len(meter), 10)
                profile = b.MODEL_PROFILES[model]
                session = b.Ble4Session(profile, None, timeout=0.01)

                async def send(data):
                    self.assertTrue(session.allows(data))
                    if data == b.IDENTIFY:
                        session.receive(profile.notify, b"\x08\x0a" + meter.encode())
                    else:
                        packet = {
                            b.INFO: INFO,
                            b.ICE_GENERAL: ICE_GENERAL,
                            b.EV_GENERAL: HEV_GENERAL,
                        }.get(data, bytes([session._reads[data], 1, 0]))
                        session.receive(profile.notify, packet)

                await session.startup(send)
                self.assertEqual(session.model, model)
        self.assertEqual(len(all_ids), 52)

    def test_maintenance_and_units(self):
        b = self.b
        c = b.Ble4Session(b.EVHEV, b.MODEL_HYBRID)
        c.model = b.MODEL_HYBRID

        def feed(p):
            return c.receive(c.profile.notify, p)

        general = bytearray(HEV_GENERAL)
        general[9] = 0x34
        settings = feed(general)
        self.assertEqual(settings["dashboard_distance_unit"], "mi")
        self.assertEqual(settings["dashboard_temperature_unit"], "°F")
        self.assertEqual(settings["dashboard_mileage_unit"], "mpg US")
        self.assertEqual(settings["meter_time"], "2026-12-31T12:01:02")
        self.assertEqual(settings["meter_auto_sync_code"], 1)
        self.assertEqual(settings["meter_shift_lamp_code"], 21)
        self.assertEqual(
            (settings["logging_rate"], settings["normal_logging_rate"]), (2, 3)
        )
        self.assertAlmostEqual(feed(COOLANT)["water_temperature"], 26.67)
        self.assertEqual(feed(BATTERY)["traction_battery_temperature_max"], 20)
        self.assertEqual(feed(INFO)["range"], 16.093)
        self.assertEqual(feed(EMC)["combined_range"], 46.093)
        feed(HEV_GENERAL)
        self.assertEqual(feed(INFO)["range"], 10)
        self.assertEqual(feed(EMC)["combined_range"], 40)
        self.assertEqual(feed(EMC)["electric_efficiency"], 8)
        self.assertIsNone(feed(EMC[:-2] + b"\xff\xff")["combined_range"])
        service = feed(SERVICE)
        self.assertEqual(service["kawasaki_service_date"], "2026-12-31")
        self.assertEqual(service["kawasaki_service_distance"], 10000)
        self.assertEqual(service["oil_change_date"], "2027-11-10")
        self.assertEqual(service["oil_change_distance"], 1000)
        self.assertEqual(service["rider_setting_distance"], 2000)
        self.assertIsNone(
            feed(SERVICE[:2] + b"\x3f" + SERVICE[3:])["kawasaki_service_distance"]
        )
        self.assertIsNone(
            feed(SERVICE[:3] + b"\x02" + SERVICE[4:])["kawasaki_service_date"]
        )

    def test_dashboard_units_and_missing_codes(self):
        b = self.b
        c = b.Ble4Session(b.ICE, b.MODEL_Z900)
        c.model = b.MODEL_Z900

        def feed(p):
            return c.receive(b.ICE.notify, p)

        # No mileage or distance unit has been received yet.
        unknown = feed(INFO)
        self.assertIsNone(unknown["odometer"])
        self.assertIsNone(unknown["average_fuel_mileage"])
        self.assertEqual(unknown["fuel_gauge"], 5)
        settings = feed(ICE_GENERAL[:-3] + bytes((4, 127, 255)))
        self.assertIsNone(settings["meter_shift_lamp_code"])
        self.assertIsNone(settings["logging_rate"])
        self.assertEqual(settings["meter_time"], "2026-12-31T12:01")
        self.assertIsNone(feed(INFO)["average_fuel_mileage"])
        packet = INFO[:11] + bytes((0, 50)) + INFO[13:]
        self.assertEqual(feed(packet)["average_fuel_mileage"], 20)
        for units, expected in ((8, 2.126), (12, 1.77)):
            feed(ICE_GENERAL[:-3] + bytes((units, 12, 16)))
            self.assertAlmostEqual(
                feed(packet)["average_fuel_mileage"], expected, places=3
            )

    def test_latest_raw_snapshot_only_is_replayed_when_units_arrive(self):
        b = self.b
        c = b.Ble4Session(b.ICE, b.MODEL_Z900)
        c.model = b.MODEL_Z900

        def feed(packet):
            return c.receive(b.ICE.notify, packet)

        self.assertIsNone(feed(COOLANT)["water_temperature"])
        self.assertIsNone(feed(INFO)["odometer"])
        # An unavailable reading must cancel the previous pending value.
        feed(COOLANT[:7] + b"\x03\xff" + COOLANT[9:])
        feed(INFO[:3] + b"\x00\x64" + INFO[5:])
        self.assertIsNone(feed(ICE_GENERAL[:-3] + b"\xff\x00\x10")["odometer"])
        imperial = ICE_GENERAL[:-3] + b"\x12\x00\x10"
        readings = feed(imperial)
        self.assertEqual(readings["odometer"], 160.934)
        self.assertNotIn("water_temperature", readings)
        self.assertNotIn("odometer", feed(imperial))

    def test_extra_hybrid_fields(self):
        b = self.b

        def parse(p, stream=False):
            return b.parse_telemetry(b.MODEL_HYBRID, p, stream=stream)

        for value, label in enumerate((None, "Off", "Forward", "Reverse")):
            self.assertEqual(
                parse(bytes([0x35, 2, 0x4A, value << 6]))["walk_status"], label
            )
        inv = parse(INVERTER[:15] + bytes.fromhex("4b 69 70"))
        self.assertEqual(inv["e_boost_quantity"], 75)
        self.assertEqual(inv["drive_ready_status"], 1)
        self.assertEqual(inv["motor_drive"], 1)
        self.assertEqual(inv["power_limited"], 1)
        engine = parse(POWERTRAIN[:14] + bytes.fromhex("ff9c 012c 04d2"), True)
        self.assertEqual(engine["engine_torque_actual"], -10)
        self.assertEqual(engine["engine_torque_request"], 30)
        self.assertEqual(engine["fuel_injection_quantity"], 0.1234)
        flags = bytes.fromhex("3207 80 20 00 00 80 00 00")
        readings = parse(flags)
        self.assertTrue(readings["bms_cell_voltage_sensor_failure"])
        self.assertTrue(readings["bms_fuse_blown"])
        self.assertFalse(readings["bms_charge_fet"])
        self.assertTrue(all(v is None for v in parse(flags[:2] + b"\xff" * 7).values()))
        self.assertFalse(b.parse_telemetry(b.MODEL_EV, flags, stream=False))

    def test_empty_e1_slot_has_no_temperatures(self):
        b = self.b
        for slot in (0, 1):
            packet = bytes((0x62, 18, slot)) + b"\xff" * 17
            fields = b.parse_telemetry(b.MODEL_EV, packet, stream=False)
            self.assertTrue(fields)
            self.assertTrue(all(v is None for v in fields.values()))
            valid = packet[:3] + bytes([80]) + packet[4:]
            data = b.parse_telemetry(b.MODEL_EV, valid, stream=False)
            self.assertEqual(data[f"ev_{slot + 1}_temperature_1"], -1)

    async def test_e1_reads_only_reported_batteries(self):
        b = self.b
        for mask, expected in ((0x80, [0]), (0x40, [1]), (0xC0, [0, 1]), (0, [])):
            c = self.client(b.EVHEV)
            slots = []

            async def send(data):
                if data == b.IDENTIFY:
                    packet = b"\x08\x0a69870-0354"
                elif data == b.EV_SYSTEM:
                    packet = bytes((17, 9, 0x21, 0, mask)) + bytes(6)
                elif data[0] == 49:
                    slots.append(data[2])
                    packet = bytes((98, 18, data[2], 91, 99)) + bytes(15)
                elif data == b.EV_GENERAL:
                    packet = HEV_GENERAL
                elif data == b.INFO:
                    packet = INFO
                else:
                    packet = bytes((b.EV_READS[data], 1, 0))
                c._handle_notify(1, bytearray(packet))

            c.async_send = send
            await c.async_startup_sequence()
            self.assertEqual(slots, expected)
            c._handle_notify(2, bytearray(POWERTRAIN))
            fields = {key for _, v, _ in self.rx for key in v}
            self.assertNotIn("fuel_gauge", fields)
            self.assertNotIn("engine_torque_actual", fields)
            self.assertNotIn("inverter_2_current", fields)
            for slot in (0, 1):
                prefix = f"ev_{slot + 1}_"
                for key in ("soc", "current"):
                    self.assertEqual(prefix + key in fields, slot in expected)
            removed = c.ble4.receive(b.EVHEV.notify, bytes((17, 9)) + bytes(9))
            for slot in expected:
                self.assertIsNone(removed[f"ev_{slot + 1}_soc"])
                self.assertIsNone(removed[f"ev_{slot + 1}_current"])
            self.assertFalse(
                c.ble4.receive(b.EVHEV.notify, bytes((98, 18)) + bytes(18))
            )

    async def test_early_replies_survive_timeouts_only_in_the_same_refresh(self):
        b = self.b
        c = self.client(b.ICE, model=b.MODEL_Z900)
        early = [INFO, ICE_GENERAL]

        async def send(request):
            if request == b.ICE_GENERAL:
                for packet in early:
                    c._handle_notify(1, packet)

        def odometer():
            return [
                fields["odometer"] for _, fields, _ in self.rx if "odometer" in fields
            ][-1]

        c.async_send = send
        await c.async_startup_sequence()
        self.assertEqual(odometer(), 2277)
        # Alternate ICE reply, received before the explicit vehicle information read.
        early[:] = [ICE_GENERAL, b"\x12" + INFO[1:]]
        self.assertTrue(await c.async_refresh_snapshot())
        self.assertEqual(odometer(), 2277)
        early[:] = [ICE_GENERAL]
        self.assertFalse(await c.async_refresh_snapshot())
        self.assertIsNone(odometer())
        # An explicit replacement containing sentinels revokes that cycle's values.
        early.extend([INFO, INFO[:2] + b"\xff" * 18])
        self.assertFalse(await c.async_refresh_snapshot())
        self.assertIsNone(odometer())

    async def test_e1_early_pack_reply_does_not_keep_the_other_slot_alive(self):
        b = self.b
        c = self.client(b.EVHEV)
        slot1 = bytes((98, 18, 0, 91, 99)) + bytes(15)
        slot2 = bytes((98, 18, 1, 76, 98)) + bytes(15)
        early = [slot1, slot2]

        async def send(request):
            if request == b.IDENTIFY:
                c._handle_notify(1, b"\x08\x0a69870-0354")
            elif request == b.EV_SYSTEM:
                c._handle_notify(1, bytes((17, 9, 2, 0, 192)) + bytes(6))
                for packet in early:
                    c._handle_notify(1, packet)

        c.async_send = send
        await c.async_startup_sequence()
        early.remove(slot2)
        self.assertTrue(await c.async_refresh_snapshot())
        data = {key: value for _, fields, _ in self.rx for key, value in fields.items()}
        self.assertEqual(data["ev_1_soc"], 91)
        self.assertIsNone(data["ev_2_soc"])

    async def test_e1_out_of_order_detail_does_not_complete_the_other_slot_read(self):
        b = self.b
        c = self.client(b.EVHEV)
        slots = [
            bytes((98, 18, slot, charge, 99)) + bytes(15)
            for slot, charge in enumerate((91, 76))
        ]

        async def send(request):
            if request == b.IDENTIFY:
                c._handle_notify(1, b"\x08\x0a69870-0354")
            elif request == b.EV_SYSTEM:
                c._handle_notify(1, bytes((17, 9, 2, 0, 192)) + bytes(6))
            elif request == burst:
                slot = request[2]
                c._handle_notify(1, slots[1 - slot])
                self.assertFalse(c.ble4._ready.is_set())
                c._handle_notify(1, slots[slot])
                self.assertTrue(c.ble4._ready.is_set())

        c.async_send = send
        for burst in (b.BATTERY, b.EV_SECOND):
            self.rx.clear()
            await c.async_startup_sequence()
            data = {
                key: value for _, fields, _ in self.rx for key, value in fields.items()
            }
            self.assertEqual(data.get("ev_1_soc"), 91)
            self.assertEqual(data.get("ev_2_soc"), 76)

    async def test_e1_missing_pack_detail_expires_only_that_slot(self):
        b = self.b
        c = self.client(b.EVHEV)
        replies = {
            b.IDENTIFY: b"\x08\x0a69870-0354",
            b.EV_GENERAL: HEV_GENERAL,
            b.INFO: INFO,
            b.EV_SYSTEM: bytes((17, 9, 2, 0, 192)) + bytes(6),
            b.EMC: EMC,
            b.BATTERY: bytes((98, 18, 0, 91, 99)) + bytes(15),
            b.EV_SECOND: bytes((98, 18, 1, 76, 98)) + bytes(15),
        }

        async def send(request):
            if reply := replies.get(request):
                c._handle_notify(1, bytearray(reply))

        c.async_send = send
        await c.async_startup_sequence()
        del replies[b.BATTERY]
        await c.async_request_mc_info()
        data = {key: value for _, fields, _ in self.rx for key, value in fields.items()}
        self.assertIsNone(data["ev_1_soc"])
        self.assertEqual(data["ev_1_voltage"], 56.288)
        self.assertEqual(data["ev_2_soc"], 76)
        self.assertEqual(data["ev_packs_in_use"], 2)
        replies[b.EMC] = bytes((0x42, 1, 0))
        await c.async_request_mc_info()
        data = {key: value for _, fields, _ in self.rx for key, value in fields.items()}
        self.assertIsNone(data["ev_1_voltage"])
        self.assertEqual(data["ev_2_soc"], 76)
        c._handle_notify(1, bytearray((17, 1, 0)))
        self.assertIsNone(self.rx[-1][1]["ev_packs_in_use"])
        self.assertIsNone(self.rx[-1][1]["ev_2_soc"])

    async def test_ble4_clock_single_use_preserves_settings(self):
        b = self.b
        for profile, identifier, general, request, write, stream in (
            (b.ICE, ICE_ID, ICE_GENERAL, b.ICE_GENERAL, 5, 1),
            (b.EVHEV, HEV_ID, HEV_GENERAL, b.EV_GENERAL, 21, 49),
        ):
            c = self.client(profile, clock_test=True)
            session = c.ble4
            session.receive(profile.notify, identifier)
            session.model = session._detected
            stationary = bytes((stream, 18)) + bytes(18)

            def now():
                return datetime(2026, 12, 31, 13, 59, 19)

            sent = []
            reply = general

            async def respond(target, data, *, response):
                nonlocal reply
                sent.append(data)
                if data == request:
                    session.receive(profile.notify, reply)
                else:
                    self.assertFalse(session.consume_clock_write(data))
                    self.assertEqual(data[0], write)
                    self.assertEqual(data[1:3], general[1:3])
                    self.assertEqual(data[-3:], general[-3:])
                    self.assertEqual(data[3:8], bytes((31, 12, 26, 13, 59)))
                    if profile == b.EVHEV:
                        self.assertEqual(data[8], 19)
                    reply = general[:1] + data[1:]

            c._client.write_gatt_char.side_effect = respond
            self.assertEqual(
                await session.sync_clock(c.async_send, now), "park_required"
            )
            session.receive(profile.stream, stationary)
            self.assertEqual(await session.sync_clock(c.async_send, now), "verified")
            self.assertEqual([p[0] for p in sent], [request[0], write, request[0]])
            self.assertEqual(
                await session.sync_clock(c.async_send, now), "already_current"
            )
            with self.assertRaises(ValueError):
                await c.async_send(sent[1])

    async def test_clock_conflicting_settings_cancel_write_or_verification(self):
        b = self.b
        for profile, identifier, settings, query, stream in (
            (b.ICE, ICE_ID, ICE_GENERAL, b.ICE_GENERAL, 1),
            (b.EVHEV, HEV_ID, HEV_GENERAL, b.EV_GENERAL, 49),
        ):
            session = self.client(profile, clock_test=True).ble4
            session.receive(profile.notify, identifier)
            session.model = session._detected
            for conflict in (settings[:-1], settings[:-1] + b"\x10"):
                session.receive(profile.stream, bytes((stream, 18)) + bytes(18))
                sent = []

                async def send(packet):
                    sent.append(packet)
                    if packet == query:
                        for reply in (settings, conflict, settings):
                            session.receive(profile.notify, reply)

                result = await session.sync_clock(
                    send, lambda: datetime(2026, 12, 31, 13, 59, 19)
                )
                self.assertEqual(result, "unexpected_settings")
                self.assertEqual(sent, [query])

            # Identical reads are fine, but a conflicting readback cannot verify a write.
            sent = []
            session.receive(profile.stream, bytes((stream, 18)) + bytes(18))

            async def verify(packet):
                sent.append(packet)
                if packet != query:
                    self.assertTrue(session.consume_clock_write(packet))
                elif len(sent) == 1:
                    session.receive(profile.notify, settings)
                    session.receive(profile.notify, settings)
                else:
                    session.receive(profile.notify, settings)
                    session.receive(profile.notify, settings[:1] + sent[1][1:])

            result = await session.sync_clock(
                verify, lambda: datetime(2026, 12, 31, 13, 59, 19)
            )
            self.assertEqual(result, "unverified")
            self.assertEqual(len(sent), 3)

    async def test_clock_authorization_error_never_replays_write(self):
        b = self.b
        c = self.client(b.ICE, clock_test=True)
        c.ble4.receive(b.ICE.notify, ICE_ID)
        c.ble4.model = b.MODEL_Z900
        c.ble4.receive(b.ICE.stream, bytes((1, 18)) + bytes(18))
        c.async_pair = AsyncMock()

        async def respond(target, data, *, response):
            if data == b.ICE_GENERAL:
                c.ble4.receive(b.ICE.notify, ICE_GENERAL)
            else:
                raise self.m.BleakError("Insufficient authorization")

        c._client.write_gatt_char.side_effect = respond
        with self.assertRaises(self.m.BleakError):
            await c.ble4.sync_clock(c.async_send, lambda: datetime(2026, 12, 31, 18))
        c.async_pair.assert_not_awaited()
        self.assertEqual(c._client.write_gatt_char.await_count, 2)

    async def test_ble4_clock_fails_closed(self):
        b = self.b

        def now():
            return datetime(2026, 12, 31, 18, 5, 3)

        for scenario, expected, writes in (
            ("missing_id", "unsupported", 0),
            ("off", "unsupported", 0),
            ("moving", "park_required", 0),
            ("stale", "park_required", 0),
            ("blank", "unexpected_settings", 0),
            ("silent", "read_timeout", 0),
            ("changed", "check_settings", 1),
            ("reserved_readback", "unverified", 1),
            ("no_readback", "unverified", 1),
        ):
            with self.subTest(scenario=scenario):
                c = self.client(b.EVHEV, clock_test=scenario != "off")
                session = c.ble4
                session.model = b.MODEL_HYBRID
                if scenario != "missing_id":
                    session.receive(b.EVHEV.notify, HEV_ID)
                stationary = bytes((49, 18)) + bytes(18)
                session.receive(b.EVHEV.stream, stationary)
                if scenario == "stale":
                    session._parked_at -= 3
                sent = []

                async def send(p):
                    if p != b.EV_GENERAL:
                        sent.append(p)
                        return
                    if scenario == "moving":
                        # Still rounds to 0 km/h. Raw speed forbids the write.
                        session.receive(
                            b.EVHEV.stream, stationary[:9] + b"\x01" + stationary[10:]
                        )
                    if scenario == "silent" or (scenario == "no_readback" and sent):
                        return
                    reply = HEV_GENERAL
                    if scenario == "blank":
                        reply = reply[:2] + b"\xff" * 10
                    if scenario == "reserved_readback" and sent:
                        reply = (
                            bytes([0x16])
                            + sent[0][1:3]
                            + bytes([sent[0][3] | 128])
                            + sent[0][4:]
                        )
                    if scenario == "changed" and sent:
                        reply = reply[:-1] + b"\x11"
                    session.receive(b.EVHEV.notify, reply)

                self.assertEqual(await session.sync_clock(send, now), expected)
                self.assertEqual(len(sent), writes)
