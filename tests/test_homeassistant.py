"""Coordinator, entity setup and reconfiguration tests against Home Assistant Core."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_ble5_session import GENERAL, HIGH, INFO, MID, NOW, SETTINGS, supported_clock

if find_spec("homeassistant"):
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.kawasaki import button, config, config_flow, sensor
    from custom_components.kawasaki.coordinator import KawasakiCoordinator
    from custom_components.kawasaki.kawi_ble5_client import KawiBle5Client


@unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
class TestCoordinator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hass = HomeAssistant(tmp.name)
        self.hass.config_entries = Mock()
        self.entry = SimpleNamespace(
            data={},
            unique_id="AA:BB:CC:DD:EE:FF",
            title="Kawasaki-ER500F",
            async_on_unload=Mock(),
        )

    def setup_client(self, model="z500", **options):
        cfg = config.load_model_config(model)
        cfg.update(options)
        self.coord = KawasakiCoordinator(
            self.hass,
            address=self.entry.unique_id,
            model=model,
            config=cfg,
            config_entry=self.entry,
        )
        self.entry.runtime_data = self.coord
        self.client = KawiBle5Client(config=cfg, on_frame=self.coord._handle_frame)
        self.coord._client = self.client
        self.client._client = SimpleNamespace(is_connected=True)

    def feed(self, *frames):
        for frame in frames:
            self.client._handle_notify(1, bytearray(frame))

    async def test_auto_discovery_and_reuse_offline(self):
        self.setup_client("auto")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertEqual(len(entities), 1)
        self.feed(INFO, GENERAL, INFO, MID, HIGH)
        self.assertEqual(len(entities), 9)
        self.assertEqual(len({e.unique_id for e in entities}), 9)
        self.assertEqual(self.coord.data["rpm"], 2096)
        self.assertFalse(entities[0].extra_state_attributes["clock_sync_supported"])
        self.assertTrue(all(e.extra_state_attributes is None for e in entities[1:]))
        self.coord._save_capabilities()
        update = self.hass.config_entries.async_update_entry
        saved = update.call_args.kwargs["data"]
        self.assertNotIn("vin", str(saved).lower())
        self.entry.data = saved
        self.coord._save_capabilities()
        update.assert_called_once()
        cached = config.load_model_config("auto")
        config.restore_capabilities(cached, saved["ble5_capabilities"])
        self.assertEqual(cached["supported_fields"], self.coord.supported)
        self.assertIsNone(KawiBle5Client(config=cached).last_general_setting_capability)
        high = bytearray(HIGH)
        high[5:15] = bytes.fromhex("05180022001100120013")
        self.feed(high, high)
        self.assertEqual(len(entities), 13)
        self.assertEqual(self.coord.data["rr_suspension_stroke"], 34 / 64)

    async def test_burst_merge_freshness_and_change_filter(self):
        self.setup_client()
        self.assertFalse(self.client._should_wait_for_startup_frame(0x42))
        self.assertIn("tuning_config_flags", self.coord.config)
        self.assertIn("common_service_config_flags", self.coord.config)
        self.feed(INFO)
        updates = Mock()
        self.coord.async_add_listener(updates)
        older = bytearray(MID)
        older[11:13] = (2204).to_bytes(2)
        self.feed(older, MID, HIGH, MID, HIGH)
        self.assertEqual(self.coord.data["rpm"], 2096)
        self.assertEqual(updates.call_count, 2)
        self.assertEqual(self.coord._received_frame_count, 6)
        self.feed(bytes.fromhex("4a5200" + "ff" * 82))
        self.assertEqual(self.coord.data["rpm"], 2096)

    async def test_battery_interval_is_independent_and_rate_limited(self):
        self.setup_client(battery_refresh_interval=30)
        self.client.async_request_mc_info = probe = AsyncMock()
        self.coord._session_start = 100
        self.coord._last_mc_info = 105
        self.coord._last_frame_monotonic = 134
        self.coord._received_frame_count = 200
        await self.coord._async_check_snapshot(self.client, 134)
        probe.assert_not_awaited()
        await self.coord._async_check_snapshot(self.client, 135)
        await self.coord._async_check_snapshot(self.client, 136)
        probe.assert_awaited_once()
        self.coord._last_frame_monotonic = 165
        async with self.coord._control_lock:
            await self.coord._async_check_snapshot(self.client, 166)
        probe.assert_awaited_once()
        self.setup_client()
        self.client.async_request_mc_info = probe = AsyncMock()
        self.feed(HIGH)
        now = self.coord._last_frame_monotonic
        await self.coord._async_check_snapshot(self.client, now)
        probe.assert_not_awaited()
        await self.coord._async_check_snapshot(self.client, now + 21)
        probe.assert_awaited_once()

    async def test_button_opt_in_and_capability(self):
        self.setup_client()
        entities = []
        await button.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertFalse(entities)
        self.setup_client(clock_sync="on_connect")
        await button.async_setup_entry(self.hass, self.entry, entities.extend)
        self.coord._available = True
        self.feed(GENERAL)
        self.client.async_send = AsyncMock()
        with self.assertRaises(HomeAssistantError):
            await entities[0].async_press()
        self.client.async_send.assert_not_awaited()
        self.assertEqual(self.coord.data["clock_sync_status"], "unsupported")
        self.feed(INFO, MID)
        self.assertFalse(self.coord._parked())
        parked = bytearray(MID)
        parked[11:14] = b"\x00" * 3
        self.feed(parked)
        self.assertTrue(self.coord._parked())
        self.coord._last_mid = time.monotonic() - 3
        self.assertFalse(self.coord._parked())

    async def test_flow_defaults_and_reconfigure(self):
        flow = config_flow.KawasakiConfigFlow()
        flow.hass = self.hass
        with patch.object(
            flow, "_proxy_choices", return_value={"__auto__": "Automatic"}
        ):
            schema = flow._model_schema(address=self.entry.unique_id)
        data = schema({})
        self.assertEqual(data["clock_sync"], "off")
        self.assertEqual(data["battery_refresh_interval"], "0")
        self.assertTrue(
            flow._validate_options({**data, "model": "auto", "clock_sync": "z500_test"})
        )
        self.entry.data = {"model": "auto", "ble5_capabilities": {"foo": 1}}
        with (
            patch.object(flow, "_get_reconfigure_entry", return_value=self.entry),
            patch.object(flow, "async_update_reload_and_abort") as reload,
        ):
            await flow.async_step_reconfigure({**data, "clock_sync": "z500_test"})
        saved = reload.call_args.kwargs["data"]
        self.assertNotIn("ble5_capabilities", saved)
        self.assertEqual(saved["clock_sync"], "z500_test")

    async def test_auto_clock_connection_lifecycle(self):
        """A supported connection syncs once and restores normal monitoring."""
        self.setup_client(clock_sync="on_connect")
        client = self.client
        synced = SETTINGS[:7] + bytes.fromhex("00961f0c1a173a2a")
        original = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
        client.async_general_exchange = AsyncMock(
            side_effect=[original, synced, synced]
        )
        client.async_start = AsyncMock()
        client.async_stop = AsyncMock()
        client.async_startup_sequence = AsyncMock(
            side_effect=lambda: self.feed(INFO, supported_clock())
        )
        finished = asyncio.Event()

        def update():
            if self.coord.data.get("clock_sync_status") == "verified":
                finished.set()

        self.coord.async_add_listener(update)
        self.coord._async_resolve_ble_device = Mock(
            return_value=(SimpleNamespace(name="Z500"), None)
        )
        with (
            patch(
                "custom_components.kawasaki.coordinator.KawiBle5Client",
                return_value=client,
            ),
            patch(
                "custom_components.kawasaki.coordinator.close_stale_connections_by_address",
                new_callable=AsyncMock,
            ),
            patch(
                "custom_components.kawasaki.coordinator.dt_util.now", return_value=NOW
            ),
        ):
            self.coord._task = asyncio.create_task(self.coord._run())
            try:
                await asyncio.wait_for(finished.wait(), timeout=2)
                self.assertTrue(self.coord.available)
                self.assertEqual(client.async_general_exchange.await_count, 3)
                self.assertEqual(
                    client.async_general_exchange.await_args_list[1].args[0][8:],
                    synced[8:],
                )
            finally:
                await self.coord.async_stop()
        self.assertFalse(self.coord.available)
        client.async_stop.assert_awaited_once()

    async def test_auto_detect_another_profile_and_adjust_scaling(self):
        self.setup_client("auto")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        other = bytearray(INFO)
        other[9] = 0xD9
        other[11] = 0x3F
        other[27] = 0x10
        self.feed(other, MID)
        keys = {entity.entity_description.key for entity in entities}
        self.assertIn("lean_deg", keys)
        self.assertIn("fuel_gauge", keys)
        self.assertIn("odometer", keys)
        self.assertEqual(self.coord.data["rpm"], 524)
        extended = bytearray.fromhex("453e01" + "ff" * 62)
        extended[45:50] = bytes.fromhex("0519aabb01")
        extended[55:65] = bytes.fromhex("0517000309020000fa7b")
        self.feed(extended)
        self.assertEqual(self.coord.data["odometer"], 777)
        self.assertEqual(self.coord.data["fuel_gauge"], 2)
        self.assertAlmostEqual(self.coord.data["meter_battery12V"], 12.3)
        self.assertIn("tire_pressure_fr", self.coord.data)
        self.feed(bytes.fromhex("453402") + extended[3:55])
        self.assertEqual(self.coord.data["odometer"], 777)
        self.feed(extended[:55] + b"\xff" * 10)
        self.assertEqual(self.coord.data["odometer"], 777)
        self.assertEqual(self.coord.data["fuel_gauge"], 2)
        self.assertAlmostEqual(self.coord.data["meter_battery12V"], 12.3)

    async def test_experimental_button_has_its_own_identity(self):
        entities = []
        for mode in ("manual", "z500_test"):
            self.setup_client(clock_sync=mode)
            await button.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertEqual(len(entities), 2)
        self.assertNotEqual(entities[0].unique_id, entities[1].unique_id)

    async def test_ble4_discovery_and_refresh_in_home_assistant(self):
        from test_ble4 import BATTERY, COOLANT, HEV_ID, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client(
            "auto",
            clock_sync="on_connect",
            startup_delay_s=0,
            ble4_timeout_s=0.005,
            battery_refresh_interval=30,
        )
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        requests = []

        async def reply(data):
            requests.append(data)
            if p := {7: HEV_ID, 1: SNAPSHOT, 49: BATTERY}.get(data[0]):
                self.feed(p)

        client.async_send = reply
        client.async_start = AsyncMock()
        client.async_stop = AsyncMock()
        self.coord._async_resolve_ble_device = Mock(
            return_value=(SimpleNamespace(name="Kawasaki-Hybrid"), None)
        )
        finished = asyncio.Event()
        self.coord.async_add_listener(
            lambda: finished.set() if self.coord.available else None
        )
        with (
            patch(
                "custom_components.kawasaki.coordinator.KawiBle5Client",
                return_value=client,
            ),
            patch(
                "custom_components.kawasaki.coordinator.close_stale_connections_by_address",
                new_callable=AsyncMock,
            ),
        ):
            self.coord._task = asyncio.create_task(self.coord._run())
            try:
                await asyncio.wait_for(finished.wait(), 1)
                self.feed(COOLANT, COOLANT, BATTERY)
                fields = {s.entity_description.key: s for s in entities}
                self.assertEqual(len(entities), len(fields))
                self.assertEqual(fields["traction_battery_soc"].native_value, 77)
                self.assertEqual(fields["water_temperature"].native_value, 80)
                self.assertEqual(fields["meter_battery12V"].native_value, 13.2)
                self.assertEqual(fields["fuel_gauge"].native_value, 5)
                self.assertNotIn("oil_temperature", fields)
                self.assertNotIn("kqs", fields)
                self.assertEqual(
                    fields["clock_sync_status"].native_value, "unsupported"
                )
                self.assertEqual(
                    fields["clock_sync_status"].extra_state_attributes["meter_id"],
                    "69CF0-0324",
                )
                self.assertEqual(await self.coord.async_sync_clock(), "unsupported")
                self.assertTrue(all(client.ble4.allows(p) for p in requests))
                requests.clear()
                await self.coord._async_check_snapshot(client, time.monotonic() + 31)
                self.assertEqual(
                    requests, [ble4.INFO, ble4.SETTINGS, ble4.BATTERY, ble4.EMC]
                )
            finally:
                await self.coord.async_stop()

    async def test_ble4_config_and_z900_entities(self):
        from test_ble4 import ICE_ID, gatt

        from custom_components.kawasaki import ble4

        self.setup_client(ble4.MODEL_Z900, ble4_timeout_s=0.005, startup_delay_s=0)
        self.assertTrue(
            config_flow.KawasakiConfigFlow._validate_options(
                {"model": ble4.MODEL_Z900, "clock_sync": "on_connect"}
            )
        )
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.client._services_cache = gatt(ble4.ICE)
        self.client._resolve_gatt_targets()

        async def reply(data):
            if data == ble4.IDENTIFY:
                self.feed(ICE_ID)
            if data == ble4.SETTINGS:
                self.feed(bytes.fromhex("050713000020000000"))

        self.client.async_send = reply
        await self.client.async_startup_sequence()
        status = {s.entity_description.key: s.native_value for s in entities}
        self.assertEqual(status["riding_mode"], "Rider")
        self.assertEqual(status["ktrc"], "Off")
        self.assertEqual(status["power_mode"], "Low")
        self.assertNotIn("kqs", status)

    async def test_ble4_recovers_after_two_silent_probes(self):
        from custom_components.kawasaki import ble4

        self.setup_client(ble4.MODEL_Z900)
        client = self.client
        client.ble4 = ble4.Ble4Session(ble4.ICE, ble4.MODEL_Z900)
        client.async_request_mc_info = AsyncMock()
        self.coord._received_frame_count = 1
        self.coord._last_frame_monotonic = 100
        await self.coord._async_check_snapshot(client, 121)
        await self.coord._async_check_snapshot(client, 122)
        client.async_request_mc_info.assert_awaited_once()
        # A reply between probes restarts the silence window.
        self.coord._last_frame_monotonic = 125
        await self.coord._async_check_snapshot(client, 146)
        with self.assertRaisesRegex(RuntimeError, "stopped responding"):
            await self.coord._async_check_snapshot(client, 167)
        self.assertEqual(client.async_request_mc_info.await_count, 3)

    async def test_ble5_settings_are_discovered_only_when_supported(self):
        self.setup_client("auto")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        tuning = bytearray.fromhex("4716824700051260" + "ff" * 17)
        settings = bytearray.fromhex("482a924800" + "ff" * 40)
        settings[15:20] = bytes.fromhex("0509005441")
        self.feed(INFO, tuning, settings)
        self.assertNotIn("riding_mode", self.coord.data)
        tuning[8:10] = bytes.fromhex("0000")
        self.feed(tuning, settings, settings)
        fields = {s.entity_description.key: s.native_value for s in entities}
        self.assertEqual(len(entities), len(fields))
        self.assertEqual(fields["riding_mode"], "Rider")
        self.assertEqual(fields["power_mode"], "Full")
        self.assertEqual(fields["ktrc"], "Off")
        self.assertEqual(fields["kqs"], "On")
        # MyRide's public BLE5 example uses byte 18 = 0A and 19 = 22.
        settings[18:20] = bytes.fromhex("0a22")
        self.feed(settings)
        fields = {s.entity_description.key: s.native_value for s in entities}
        self.assertEqual(
            [fields[k] for k in ("riding_mode", "ktrc", "power_mode", "kqs")],
            ["Road", "1", "Middle", "Off"],
        )

    async def test_zr900s_capabilities_and_snapshots(self):
        """ZR900S block layouts with synthetic counters, distances and readings."""
        self.setup_client("auto")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        info = bytes.fromhex(
            "40200140000511fc77c400003fffff" + "ff" * 10 + "053100030cfff3ff019f"
        )
        tuning = bytes.fromhex("4716024700051210037fffffffffff05323fffffffd3ffffff")
        snapshot = bytearray.fromhex("4152034100" + "ff" * 80)
        snapshot[5:15] = bytes.fromhex("051400000000000000a0")
        snapshot[25:35] = bytes.fromhex("05340003e805ff008c80")
        snapshot[35:45] = bytes.fromhex("053500007b0001c81900")
        snapshot[45:55] = bytes.fromhex("05360078ffff0200ffff")
        extended = bytearray.fromhex("453e04" + "ff" * 62)
        extended[15:25] = bytes.fromhex("05176400004600000000")
        extended[25:35] = bytes.fromhex("05370055ffffffffffff")
        extended[55:65] = bytes.fromhex("05340003e904ff008c90")

        # The logger also prints the payload of each ACK as a second RX line.
        self.feed(info, bytes.fromhex("2002054700"), b"\x47\x00", tuning, snapshot)
        self.assertEqual(self.coord._received_frame_count, 4)
        self.assertEqual(self.coord.data["meter_battery12V"], 12.8)
        self.assertEqual(self.coord.data["fuel_gauge"], 5)
        self.assertEqual(self.client.rpm_mode, "raw")
        self.assertEqual(self.client.wheel_mode, "raw1")
        flags = self.client.last_tuning_config_flags
        self.assertEqual(
            [flags[k] for k in ("riding_mode", "power", "ktrc", "kqs")],
            [0, 1, 0, 0],
        )
        self.feed(extended)
        fields = {s.entity_description.key: s.native_value for s in entities}
        self.assertEqual(fields["odometer"], 1001)
        self.assertEqual(fields["fuel_gauge"], 4)
        self.assertEqual(fields["meter_battery12V"], 14.4)
        self.assertAlmostEqual(fields["tripA"], 12.3)
        self.assertAlmostEqual(fields["tripB"], 45.6)
        self.assertEqual(fields["range"], 120)
        self.assertEqual(fields["water_temperature"], 60)
        self.assertEqual(fields["inlet_air_temperature"], 30)
        for key in (
            "riding_mode",
            "power_mode",
            "ktrc",
            "kqs",
            "rpm",
            "wheel_kph",
            "gear",
            "lean_deg",
        ):
            self.assertNotIn(key, self.coord.data)
        # A settings read uses a 45-byte request distinct from the 0x47 query.
        self.client.async_send = AsyncMock()
        await self.client.async_request_vehicle_settings()
        self.client.async_send.assert_awaited_once_with(
            bytes.fromhex("482a00ffff050900" + "ff" * 37)
        )

    async def test_model_suggestion_by_service_and_bike_name(self):
        from custom_components.kawasaki import ble4
        from custom_components.kawasaki.kawi_ble5_client import SERVICE_UUID

        for name, services, expected in (
            ("Meter", [ble4.EVHEV.service], "auto"),
            ("Meter", [SERVICE_UUID.upper()], "auto"),
            ("Kawasaki-ZR900S", [], "auto"),
            ("Kawasaki-ER500F", [SERVICE_UUID], "z500"),
        ):
            with self.subTest(name=name, services=services):
                await self._check_model_suggestion(name, services, expected)

    async def _check_model_suggestion(self, name, services, expected):
        flow = config_flow.KawasakiConfigFlow()
        flow.hass = self.hass
        flow.context = {"source": "bluetooth"}
        device = SimpleNamespace(
            address=self.entry.unique_id,
            name=name,
            service_uuids=services,
        )
        with (
            patch.object(flow, "async_set_unique_id", new_callable=AsyncMock),
            patch.object(flow, "_abort_if_unique_id_configured"),
            patch.object(
                flow, "_proxy_choices", return_value={"__auto__": "Automatic"}
            ),
        ):
            await flow.async_step_bluetooth(device)
            form = await flow.async_step_model()
        self.assertEqual(form["data_schema"]({})["model"], expected)
