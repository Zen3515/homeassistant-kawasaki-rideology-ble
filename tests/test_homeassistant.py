"""Coordinator, entity setup and reconfiguration tests against Home Assistant Core."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_ble5_session import GENERAL, HIGH, INFO, MID, NOW, SETTINGS, supported_clock

if find_spec("homeassistant"):
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.kawasaki import (
        button,
        config,
        config_flow,
        diagnostics,
        sensor,
    )
    from custom_components.kawasaki.coordinator import KawasakiCoordinator
    from custom_components.kawasaki.kawi_ble5_client import KawiBle5Client


class TestPlatformFiles(unittest.TestCase):
    def test_platforms_are_shipped_without_importing_home_assistant(self):
        """Run on the tag export even when the HA integration tests are skipped."""
        component = (
            Path(__file__).resolve().parents[1] / "custom_components" / "kawasaki"
        )
        for name in ("sensor.py", "binary_sensor.py", "button.py", "diagnostics.py"):
            with self.subTest(platform=name):
                self.assertTrue((component / name).read_bytes().strip())


@unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
class TestCoordinator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hass = HomeAssistant(tmp.name)
        self.hass.config_entries = Mock()
        self.enterContext(
            patch("custom_components.kawasaki.coordinator.async_register_callback")
        )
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
        self.assertEqual(len(entities), 3)
        self.feed(INFO, GENERAL, INFO, MID, HIGH)
        self.assertEqual(len(entities), 11)
        self.assertEqual(len({e.unique_id for e in entities}), 11)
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
        self.assertEqual(len(entities), 15)
        self.assertEqual(self.coord.data["rr_suspension_stroke"], 34 / 64)

    async def test_auto_scaling_changes_persist_and_apply_before_reconnect_info(self):
        self.setup_client("auto")
        update = self.hass.config_entries.async_update_entry
        update.side_effect = lambda entry, data: setattr(entry, "data", data)
        self.feed(INFO, MID)
        self.coord._save_capabilities()
        self.coord._set_available(True)
        self.assertEqual(self.coord.data["rpm"], 2096)
        quarter = bytearray(INFO)
        quarter[9] = 0xD5  # Same supported signals, different RPM scale.
        self.feed(quarter, quarter)
        self.assertIsNone(self.coord.data["rpm"])
        self.assertEqual(self.coord.data["wheel_kph"], 0)
        self.assertEqual(update.call_count, 2)
        self.assertEqual(
            self.entry.data["ble5_capabilities"]["info_config_flags"]["engine_speed"], 1
        )
        self.feed(MID)
        self.assertEqual(self.coord.data["rpm"], 524)

        self.coord._set_available(False)
        self.coord._reset_session()
        self.coord._async_resolve_ble_device = Mock(
            return_value=(SimpleNamespace(name="Kawasaki"), None)
        )
        self.client = self.coord._client = self.coord._create_client()
        self.assertIsNone(self.client.last_general_setting_capability)
        self.feed(MID)
        self.assertEqual(self.coord.data["rpm"], 524)
        self.feed(quarter)
        self.assertEqual(self.coord.data["rpm"], 524)
        self.assertEqual(update.call_count, 2)

    async def test_failed_startup_does_not_disable_early_reconnect_readings(self):
        for model in ("z500", "auto"):
            with self.subTest(model=model):
                self.setup_client(model)
                coord = self.coord
                coord._async_resolve_ble_device = Mock(
                    return_value=(SimpleNamespace(name="Kawasaki"), None)
                )
                self.feed(INFO, MID)
                coord._save_capabilities()

                def reconnect():
                    coord._connection_attempt += 1
                    self.client = coord._client = coord._create_client()
                    coord._reset_session()

                # The next attempt reports different capabilities, then drops
                # out before startup finishes and the profile can be saved.
                reconnect()
                disabled = bytearray(INFO)
                disabled[9] |= 3
                self.feed(disabled)
                self.assertFalse(coord.supported["rpm"])
                reconnect()
                self.assertIsNone(coord.data.get("rpm"))
                self.feed(MID, INFO)
                self.assertEqual(coord.data["rpm"], 2096)
                self.assertEqual(coord.data["wheel_kph"], 0)
                self.assertIsNone(self.client.last_general_setting_capability)

    def test_damaged_capability_cache_does_not_break_setup(self):
        for cached in (
            None,
            [],
            {"info_config_flags": [1]},
            {"info_config_flags": {"wheel_speed": [], "engine_speed": True}},
        ):
            with self.subTest(cached=cached):
                cfg = config.load_model_config("auto")
                config.restore_capabilities(cfg, cached)
                self.assertEqual(cfg["supported_fields"], {})
        for optional in (None, "rpm", [[], "kqs", "unknown"]):
            with self.subTest(optional=optional):
                cfg = config.load_model_config("auto")
                config.restore_capabilities(
                    cfg,
                    {
                        "info_config_flags": {"wheel_speed": 1, "engine_speed": -1},
                        "optional_fields": optional,
                        "tuning_config_flags": "garbage",
                        "general_setting_capability": {"clock_sync_supported": True},
                    },
                )
                self.assertTrue(cfg["supported_fields"]["wheel_kph"])
                self.assertFalse(cfg["supported_fields"]["rpm"])
                self.assertNotIn("unknown", cfg["supported_fields"])
                self.assertNotIn("general_setting_capability", cfg)
                self.assertNotIn("tuning_config_flags", cfg)
                self.assertEqual(cfg["info_config_flags"], {"wheel_speed": 1})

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

    async def test_auto_reconnect_uses_refreshed_ha_history_for_unchanged_adverts(self):
        from custom_components.kawasaki import coordinator as module

        self.setup_client("auto", connectable_freshness_s=20)
        device = SimpleNamespace(name="Kawasaki")
        now = time.monotonic()

        def advert(source, age, connectable=True):
            return SimpleNamespace(
                source=source, time=now - age, device=device, connectable=connectable
            )

        self.coord._async_track_connectable_event(advert("a", 60), None)
        with (
            patch.object(module, "async_ble_device_from_address", return_value=device),
            patch.object(
                module, "async_last_service_info", return_value=advert("a", 1)
            ) as latest,
        ):
            self.assertEqual(self.coord._async_resolve_ble_device(), (device, None))
            latest.return_value = advert("a", 60)
            self.coord._async_track_connectable_event(advert("passive", 1, False), None)
            self.assertIsNone(self.coord._async_resolve_ble_device()[0])
            self.coord._async_track_connectable_event(advert("a", 1), None)
            self.coord._async_track_connectable_event(advert("a", 70), None)
            self.assertEqual(self.coord._async_resolve_ble_device(), (device, None))

    async def test_pinned_proxy_ignores_passive_and_other_sources(self):
        from custom_components.kawasaki import coordinator as module

        self.setup_client("auto", connectable_freshness_s=20)
        self.coord.preferred_proxy_source = "phone"
        device = SimpleNamespace(name="bike")
        passive = SimpleNamespace(
            source="phone",
            time=time.monotonic(),
            device=device,
            name="bike",
            connectable=False,
        )
        other = SimpleNamespace(
            source="other",
            time=time.monotonic(),
            device=device,
            name="bike",
            connectable=True,
        )
        self.coord._async_track_connectable_event(passive, None)
        with (
            patch.object(
                module, "async_last_service_info", return_value=passive
            ) as latest,
            patch.object(
                module, "async_scanner_devices_by_address", return_value=[]
            ) as scanners,
        ):
            self.assertIsNone(self.coord._async_resolve_ble_device()[0])
            latest.return_value = other
            scanners.return_value = [
                SimpleNamespace(
                    scanner=SimpleNamespace(source="other"), ble_device=device
                )
            ]
            self.assertIsNone(self.coord._async_resolve_ble_device()[0])
            scanners.return_value.append(
                SimpleNamespace(
                    scanner=SimpleNamespace(source="phone"), ble_device=device
                )
            )
            self.assertEqual(self.coord._async_resolve_ble_device(), (device, None))
            scanners.assert_called_with(self.hass, self.coord.address, connectable=True)

    async def test_scanner_failure_retries_until_stop_and_unsubscribes_once(self):
        from custom_components.kawasaki import coordinator as module

        self.setup_client("auto")
        self.coord._client = None
        retried = asyncio.Event()
        unsubscribe = Mock()

        def resolve():
            if self.coord._connection_attempt == 1:
                raise RuntimeError("scanner restarting")
            retried.set()
            return None, "waiting"

        self.coord._async_resolve_ble_device = resolve
        with (
            patch.object(
                module, "async_register_callback", return_value=unsubscribe
            ) as register,
            patch.object(module, "RECONNECT_DELAY", 0.005),
        ):
            await self.coord.async_start()
            try:
                task = self.coord._task
                await self.coord.async_start()
                self.assertIs(task, self.coord._task)
                await asyncio.wait_for(retried.wait(), 1)
                self.assertFalse(task.done())
            finally:
                await self.coord.async_stop()
            await self.coord.async_stop()
            self.assertTrue(task.done())
            register.assert_called_once()
            unsubscribe.assert_called_once()
            self.assertIsNone(self.coord._task)

    async def test_registration_recovers_and_ha_cancellation_removes_callback(self):
        from custom_components.kawasaki import coordinator as module

        self.setup_client("auto")
        self.coord._client = None
        ready = asyncio.Event()
        unsubscribe = Mock()

        def resolve():
            ready.set()
            return None, "waiting"

        self.coord._async_resolve_ble_device = resolve
        with (
            patch.object(
                module,
                "async_register_callback",
                side_effect=[RuntimeError("scanner restarting"), unsubscribe],
            ) as register,
            patch.object(module, "RECONNECT_DELAY", 0.005),
        ):
            await self.coord.async_start()
            try:
                await asyncio.wait_for(ready.wait(), 1)
                self.assertEqual(register.call_count, 2)
                # HA cancels background tasks directly on shutdown.
                task = self.coord._task
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                unsubscribe.assert_called_once()
            finally:
                await self.coord.async_stop()
            unsubscribe.assert_called_once()

    async def test_backend_cancelled_future_retries_without_cancelling_coordinator(
        self,
    ):
        from custom_components.kawasaki import coordinator as module

        async def interrupted():
            future = asyncio.get_running_loop().create_future()
            future.cancel()
            await future

        for stage in ("connect", "request", "disconnect"):
            with self.subTest(stage=stage):
                self.setup_client()
                client = self.client
                client.async_start = AsyncMock()
                client.async_stop = AsyncMock()
                client.async_startup_sequence = AsyncMock()
                if stage == "connect":
                    client.async_start.side_effect = interrupted
                elif stage == "request":
                    self.coord.clock_mode = "on_connect"
                    self.coord.async_sync_clock = AsyncMock(side_effect=interrupted)
                else:
                    client.async_stop.side_effect = interrupted
                    client._client.is_connected = False

                def resolve():
                    if self.coord._connection_attempt == 1:
                        return client
                    self.coord._stop_event.set()
                    return None

                self.coord._create_client = resolve
                with (
                    patch.object(
                        module,
                        "close_stale_connections_by_address",
                        new_callable=AsyncMock,
                    ),
                    patch.object(module, "RECONNECT_DELAY", 0.005),
                ):
                    async with asyncio.timeout(1):
                        await self.coord._run()
                self.assertEqual(self.coord._connection_attempt, 2)
                self.assertFalse(self.coord.available)
                client.async_stop.assert_awaited_once()
                self.assertIsNone(self.coord._client)

    async def test_scanner_already_removed_does_not_block_shutdown(self):
        self.setup_client()
        self.coord._bluetooth_unsub = unsubscribe = Mock(side_effect=KeyError("gone"))
        started = asyncio.Event()

        async def stream():
            started.set()
            await asyncio.Event().wait()

        task = self.coord._task = asyncio.create_task(stream())
        await started.wait()
        async with asyncio.timeout(1):
            await self.coord.async_stop()
            await self.coord.async_stop()
        unsubscribe.assert_called_once()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.coord._task)

    async def test_first_notification_during_subscription_is_preserved(self):
        self.setup_client("auto")
        self.client.async_start = AsyncMock(side_effect=lambda: self.feed(INFO, MID))
        self.client.async_startup_sequence = AsyncMock(
            side_effect=self.coord._stop_event.set
        )
        with patch(
            "custom_components.kawasaki.coordinator.close_stale_connections_by_address",
            new_callable=AsyncMock,
        ):
            await self.coord._stream_session(self.client)
        self.assertEqual(self.coord.data.get("rpm"), 2096)
        self.assertEqual(self.coord._received_frame_count, 2)
        self.assertEqual(self.coord.connection_health, "connected")

    async def test_battery_interval_is_independent_and_rate_limited(self):
        self.setup_client(battery_refresh_interval=30)
        self.client.async_refresh_snapshot = probe = AsyncMock(return_value=False)
        self.coord._session_start = 100
        self.coord._last_mc_info = 105
        self.coord._last_telemetry_monotonic = 134
        self.coord._received_frame_count = 200
        await self.coord._async_check_snapshot(self.client, 134)
        probe.assert_not_awaited()
        await self.coord._async_check_snapshot(self.client, 135)
        await self.coord._async_check_snapshot(self.client, 136)
        probe.assert_awaited_once()
        self.coord._last_telemetry_monotonic = 165
        async with self.coord._control_lock:
            await self.coord._async_check_snapshot(self.client, 166)
        probe.assert_awaited_once()
        self.setup_client()
        self.client.async_refresh_snapshot = probe = AsyncMock(return_value=False)
        self.feed(HIGH)
        now = self.coord._session_start = self.coord._last_frame_monotonic
        await self.coord._async_check_snapshot(self.client, now)
        probe.assert_not_awaited()
        await self.coord._async_check_snapshot(self.client, now + 21)
        probe.assert_awaited_once()

    async def test_scheduled_snapshot_without_voltage_sensors(self):
        self.setup_client("auto", battery_refresh_interval=30)
        caps = bytearray(INFO)
        caps[7] = 0xFF
        caps[27] = 0x3F  # Meter supports odometer but neither 12 V sensor.
        self.feed(caps, MID)
        self.assertTrue(self.coord.supported["odometer"])
        self.assertFalse(self.coord.supported["meter_battery12V"])
        self.assertFalse(self.coord.supported["ecu_battery12V"])
        now = self.coord._last_telemetry_monotonic
        self.coord._session_start = now - 30
        snapshot = bytearray.fromhex("4152014100" + "ff" * 80)
        snapshot[25:30] = bytes.fromhex("05340003e8")
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(snapshot))
        await self.coord._async_check_snapshot(self.client, now)
        await self.coord._async_check_snapshot(self.client, now + 1)
        self.client.async_send.assert_awaited_once_with(bytes.fromhex("410000"))
        self.assertEqual(self.coord.data["odometer"], 1000)

    async def test_silent_ble5_reconnects_despite_acks_and_blank_logs(self):
        self.setup_client(startup_wait_timeout_s=0.005)
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        fields = {e.entity_description.key: e for e in entities}
        health, last = fields["connection_health"], fields["last_telemetry"]
        self.assertTrue(health.available)
        self.assertEqual(health.native_value, "disconnected")
        self.assertIsNone(last.native_value)
        self.coord._set_available(True)
        self.assertEqual(health.native_value, "waiting")
        self.feed(INFO, MID)
        self.assertEqual(health.native_value, "connected")
        self.assertEqual(self.coord.data["rpm"], 2096)
        seen = last.native_value
        self.assertIsNotNone(seen.tzinfo)
        start = self.coord._last_telemetry_monotonic
        ack = bytes.fromhex("2002014100")
        empty = bytes.fromhex("4152024100" + "ff" * 80)
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(ack, HIGH, empty)
        )
        await self.coord._async_check_snapshot(self.client, start + 21)
        self.assertEqual(health.native_value, "recovering")
        self.assertIsNone(self.coord.data["rpm"])
        self.assertTrue(self.coord.available)
        await self.coord._async_check_snapshot(self.client, start + 22)
        self.client.async_send.assert_awaited_once()
        with self.assertRaisesRegex(RuntimeError, "stopped responding"):
            await self.coord._async_check_snapshot(self.client, start + 42)
        self.assertEqual(self.client.async_send.await_count, 2)
        self.assertEqual(health.native_value, "disconnected")
        self.assertFalse(self.coord.available)
        self.assertTrue(last.available)
        self.assertEqual(last.native_value, seen)
        self.assertIsNone(self.client._response)

    async def test_watchdog_reenters_connection_loop_with_clean_session(self):
        from custom_components.kawasaki import coordinator as module

        self.setup_client(startup_wait_timeout_s=0.005)
        first = self.client
        first.async_start = AsyncMock()
        first.async_stop = AsyncMock()
        first.async_startup_sequence = AsyncMock(
            side_effect=lambda: self.feed(INFO, MID)
        )
        first.async_send = AsyncMock()
        second = KawiBle5Client(
            config=self.coord.config, on_frame=self.coord._handle_frame
        )
        second.async_start = AsyncMock()
        second.async_stop = AsyncMock()
        second._client = SimpleNamespace(is_connected=True)

        def startup():
            self.assertEqual(self.coord._missed_probes, 0)
            self.assertEqual(self.coord.expired_fields, set())
            self.assertNotIn("rpm", self.coord.data)
            self.assertFalse(self.coord.available)
            second._handle_notify(1, bytearray(INFO))
            second._handle_notify(1, bytearray(MID))
            self.coord._stop_event.set()

        second.async_startup_sequence = AsyncMock(side_effect=startup)
        self.coord._async_resolve_ble_device = Mock(
            return_value=(SimpleNamespace(name="Z500"), None)
        )
        with (
            patch.object(module, "KawiBle5Client", side_effect=[first, second]),
            patch.object(
                module, "close_stale_connections_by_address", new_callable=AsyncMock
            ),
            patch.object(module, "RECONNECT_DELAY", 0),
            patch.object(module, "time") as clock,
            patch.object(module, "asyncio", wraps=asyncio) as monitor,
        ):
            clock.monotonic.return_value = 100

            def advance(_):
                clock.monotonic.return_value += 21

            monitor.sleep = AsyncMock(side_effect=advance)
            await asyncio.wait_for(self.coord._run(), 1)
        first.async_stop.assert_awaited_once()
        self.assertEqual(first.async_send.await_count, 2)
        second.async_start.assert_awaited_once()
        self.assertEqual(self.coord.data["rpm"], 2096)
        self.assertEqual(self.coord._connection_attempt, 2)

    async def test_repeated_readings_reset_health_without_reviving_other_streams(self):
        self.setup_client(startup_wait_timeout_s=0.005)
        self.coord._set_available(True)
        self.client.async_send = AsyncMock()
        with patch("custom_components.kawasaki.coordinator.time") as clock:
            clock.monotonic.return_value = 100
            self.feed(INFO, MID)
            clock.monotonic.return_value = 118
            self.feed(MID)
            await self.coord._async_check_snapshot(self.client, 121)
            self.client.async_send.assert_not_awaited()
            self.assertEqual(self.coord.data["rpm"], 2096)
            await self.coord._async_check_snapshot(self.client, 139)
            self.assertEqual(self.coord.connection_health, "recovering")
            clock.monotonic.return_value = 140
            snapshot = bytes.fromhex("415201410005140000000000000090" + "ff" * 70)
            self.feed(snapshot)
            self.assertEqual(self.coord.connection_health, "connected")
            self.assertIsNone(self.coord.data["rpm"])
            updates = Mock()
            self.coord.async_add_listener(updates)
            await self.coord._async_check_snapshot(self.client, 161)
            self.assertEqual(self.coord.connection_health, "recovering")
            clock.monotonic.return_value = 162
            self.feed(snapshot)
            self.assertEqual(self.coord.connection_health, "connected")
            self.assertTrue(updates.called)

    async def test_refresh_button_requires_snapshot_and_never_writes_settings(self):
        self.setup_client("auto", startup_wait_timeout_s=0.005)
        buttons = []
        await button.async_setup_entry(self.hass, self.entry, buttons.extend)
        (refresh,) = buttons
        self.assertFalse(refresh.available)
        with self.assertRaisesRegex(HomeAssistantError, "disconnected"):
            await refresh.async_press()
        self.coord._set_available(True)
        self.feed(
            bytes.fromhex(
                "40200140000511fc77c400003fffff" + "ff" * 10 + "053100030cfff3ff019f"
            )
        )
        snapshot = bytearray.fromhex("4152034100" + "ff" * 80)
        snapshot[25:35] = bytes.fromhex("05340003e805ff008c80")
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(snapshot))
        async with self.coord._control_lock:
            with self.assertRaisesRegex(HomeAssistantError, "already in progress"):
                await refresh.async_press()
        self.client.async_send.assert_not_awaited()
        self.assertTrue(refresh.available)
        await refresh.async_press()
        self.assertEqual(self.coord.data["meter_battery12V"], 12.8)
        self.client.async_send.assert_awaited_once_with(bytes.fromhex("410000"))
        self.client.async_send.side_effect = lambda _: self.feed(
            bytes.fromhex("2002044100")
        )
        with self.assertRaisesRegex(HomeAssistantError, "usable snapshot"):
            await refresh.async_press()
        self.assertIsNone(self.coord.data["meter_battery12V"])
        self.assertIsNone(self.client._response)
        self.assertEqual(self.coord.clock_mode, "off")
        self.assertEqual(self.client.async_send.await_count, 2)

    async def test_ble4_late_units_can_complete_an_odometer_only_refresh(self):
        from test_ble4 import ICE_GENERAL, SERVICE, gatt

        from custom_components.kawasaki import ble4

        self.setup_client(ble4.MODEL_Z900, startup_delay_s=0, ble4_timeout_s=0.003)
        client = self.client
        client._services_cache = gatt(ble4.ICE)
        client._resolve_gatt_targets()
        # No meter ID or stream. The dashboard units arrive after the odometer.
        reading = bytes.fromhex("0210000064" + "ff" * 13)

        async def send(request):
            if request == ble4.INFO:
                self.feed(reading)
            elif request == ble4.SETTINGS:
                self.feed(ICE_GENERAL)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        self.assertEqual(self.coord.data["odometer"], 100)
        self.assertEqual(self.coord.connection_health, "connected")
        self.assertEqual(self.coord.frame_counts, {2: 1, 6: 1})
        self.coord._missed_probes = 1
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.assertEqual(self.coord._missed_probes, 0)
        last = self.coord.last_telemetry
        # Neither duplicate settings nor a delayed service reminder are telemetry.
        self.feed(ICE_GENERAL)
        reading = SERVICE
        self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
        self.assertEqual(self.coord.data["kawasaki_service_distance"], 10000)
        self.assertIsNone(self.coord.data["odometer"])
        self.assertEqual(self.coord.last_telemetry, last)

    async def test_ble4_missing_voltage_in_another_block_keeps_current_reading(self):
        from test_ble4 import COOLANT, EMC, HEV_ID, gatt

        from custom_components.kawasaki import ble4

        self.setup_client("auto", startup_delay_s=0, ble4_timeout_s=0.003)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        replies = {
            ble4.IDENTIFY: HEV_ID,
            ble4.SNAPSHOT: COOLANT,
            ble4.STATUS: bytes.fromhex("240500000000ff"),
            ble4.EMC: EMC[:2] + b"\xff" + EMC[3:],
        }

        async def send(request):
            if packet := replies.get(request):
                self.feed(packet)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        self.assertEqual(self.coord.data["meter_battery12V"], 13.2)
        self.assertEqual(self.coord.data["electric_range"], 30)
        del replies[ble4.SNAPSHOT]
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.assertIsNone(self.coord.data["meter_battery12V"])
        self.assertIn("meter_battery12V", self.coord.expired_fields)
        self.feed(COOLANT, EMC)
        self.assertEqual(self.coord.data["meter_battery12V"], 12.8)
        self.assertNotIn("meter_battery12V", self.coord.expired_fields)
        self.feed(replies[ble4.EMC])
        self.assertIsNone(self.coord.data["meter_battery12V"])

    async def test_hybrid_partial_refresh_expires_only_missing_blocks(self):
        from test_ble4 import BATTERY, HEV_GENERAL, HEV_ID, MOTION, POWERTRAIN, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client("auto", startup_delay_s=0, ble4_timeout_s=0.005)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        replies = {
            ble4.IDENTIFY: HEV_ID,
            ble4.EV_GENERAL: HEV_GENERAL,
            ble4.INFO: SNAPSHOT,
            ble4.BATTERY: BATTERY,
        }

        async def send(packet):
            if packet in replies:
                self.feed(replies[packet])

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        client._handle_notify(2, bytearray(MOTION))
        client._handle_notify(2, bytearray(POWERTRAIN))
        start = self.coord._last_telemetry_monotonic
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        fields = {e.entity_description.key: e for e in entities}
        self.assertTrue(fields["wheel_kph"].available)
        self.assertTrue(fields["traction_battery_soc"].available)
        self.assertEqual(self.coord.data["wheel_kph"], 50)
        self.assertEqual(self.coord.data["traction_battery_soc"], 77)
        del replies[ble4.BATTERY]
        with patch("custom_components.kawasaki.coordinator.time") as clock:
            clock.monotonic.return_value = start + 15
            client._handle_notify(2, bytearray(POWERTRAIN))
            self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
            self.assertIsNone(self.coord.data["traction_battery_soc"])
            self.assertEqual(self.coord.data["wheel_kph"], 50)
            await self.coord._async_check_snapshot(client, start + 21)
            self.assertIsNone(self.coord.data["wheel_kph"])
            self.assertFalse(fields["wheel_kph"].available)
            self.assertFalse(fields["traction_battery_soc"].available)
            self.assertTrue(fields["traction_battery_current"].available)
            self.assertEqual(self.coord.data["traction_battery_current"], -12.5)
            self.assertEqual(self.coord.data["fuel_gauge"], 5)
            self.assertEqual(self.coord.connection_health, "connected")
            replies[ble4.BATTERY] = BATTERY
            self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
            self.assertEqual(self.coord.data["traction_battery_soc"], 77)
            self.assertTrue(fields["traction_battery_soc"].available)
            self.assertFalse(fields["wheel_kph"].available)
            replies.clear()
            replies[ble4.EV_GENERAL] = HEV_GENERAL
            self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
            self.assertIsNone(self.coord.data["fuel_gauge"])

    async def test_z500_only_unrounded_fresh_motion_can_allow_a_write(self):
        model = (
            bytes.fromhex("03207a03000271")
            + b"ML5ER500\x02\x72FADA5555\x02\x738"
            + b"\xff" * 7
        )
        parked = bytearray(MID)
        parked[9:15] = bytes(6)
        for scenario in (
            "speed",
            "rpm",
            "truncated",
            "empty",
            "invalid block",
            "throttle",
        ):
            with self.subTest(scenario=scenario):
                self.setup_client(clock_sync="z500_test", startup_wait_timeout_s=0.005)
                self.coord._set_available(True)
                caps = bytearray(INFO)
                caps[9] = 0xD1
                self.feed(model, GENERAL, caps, parked)
                self.assertTrue(self.coord._parked())
                next_frame = parked.copy()
                if scenario == "speed":
                    next_frame[10] = 80
                elif scenario == "rpm":
                    next_frame[12] = 3
                elif scenario == "truncated":
                    next_frame = MID[:-1]
                elif scenario == "empty":
                    next_frame[7:] = b"\xff" * (len(next_frame) - 7)
                elif scenario == "invalid block":
                    next_frame[5:7] = b"\xff\xff"
                else:
                    next_frame[14] = 2

                async def send(packet):
                    self.feed(next_frame, SETTINGS)

                self.client.async_send = AsyncMock(side_effect=send)
                self.assertEqual(await self.coord.async_sync_clock(), "park_required")
                self.client.async_send.assert_awaited_once()
                self.assertEqual(
                    self.client.async_send.await_args.args[0][5:8], b"\x05\x0a\x00"
                )

    async def test_repeated_manual_refresh_cannot_hide_silent_session(self):
        self.setup_client(startup_wait_timeout_s=0.005)
        self.coord._set_available(True)
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(MID[:7] + b"\xff" * 78)
        )
        with patch("custom_components.kawasaki.coordinator.time") as clock:
            clock.monotonic.return_value = 100
            self.feed(INFO, MID)
            last = self.coord.last_telemetry
            for now in (110, 120, 130, 140):
                clock.monotonic.return_value = now
                self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
                self.assertEqual(self.coord.last_telemetry, last)
                if now == 140:
                    with self.assertRaisesRegex(RuntimeError, "stopped responding"):
                        await self.coord._async_check_snapshot(self.client, now + 1)
                else:
                    await self.coord._async_check_snapshot(self.client, now + 1)
                    self.assertTrue(self.coord.available)
            self.assertEqual(self.client.async_send.await_count, 4)
            self.assertIsNone(self.coord.data["rpm"])
            self.assertEqual(self.coord.connection_health, "disconnected")

    async def test_short_snapshot_does_not_retain_range_from_prior_cycle(self):
        from test_ble4 import EMC, HEV_GENERAL, HEV_ID, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client("auto", ble4_timeout_s=0.002, startup_delay_s=0)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        replies = {
            ble4.IDENTIFY: HEV_ID,
            ble4.EV_GENERAL: HEV_GENERAL,
            ble4.INFO: SNAPSHOT,
            ble4.EMC: EMC,
        }

        async def send(request):
            if packet := replies.get(request):
                self.feed(packet)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        self.assertEqual(self.coord.data["combined_range"], 40)
        replies[ble4.INFO] = bytes([2, 16]) + SNAPSHOT[2:18]
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.assertIsNone(self.coord.data["range"])
        self.assertIsNone(self.coord.data["combined_range"])
        self.assertEqual(self.coord.data["electric_range"], 30)
        self.assertEqual(self.coord.data["fuel_gauge"], 5)
        replies[ble4.INFO] = SNAPSHOT
        await self.coord.async_refresh_snapshot()
        self.assertEqual(self.coord.data["combined_range"], 40)

    async def test_short_ble5_snapshot_clears_omitted_meter_fields(self):
        self.setup_client("auto")
        self.coord._set_available(True)
        caps = bytearray(INFO)
        caps[31:33] = bytes.fromhex("fc0f")
        full = bytearray.fromhex("41520141000514" + "ff" * 78)
        full[14] = 144
        full[31] = 1
        full[53:55] = bytes([40, 41])
        self.feed(caps, full)
        keys = ("max_lean_left", "max_lean_right", "fuel_notification")
        self.assertEqual([self.coord.data[k] for k in keys], [40, 41, 1])
        short = full[:15]
        short[1] = 12
        short[14] = 150
        self.client.async_send = AsyncMock(side_effect=lambda _: self.feed(short))
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.71875)
        for key in keys:
            self.assertIsNone(self.coord.data[key])
        self.feed(full)
        self.assertEqual([self.coord.data[k] for k in keys], [40, 41, 1])

    async def test_ble4_refresh_expires_lost_settings_separately_from_telemetry(self):
        from test_ble4 import HEV_GENERAL, HEV_ID, ICE_GENERAL, ICE_ID, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        for profile, meter, query, general, settings, mode in (
            (
                ble4.EVHEV,
                HEV_ID,
                ble4.EV_GENERAL,
                HEV_GENERAL,
                bytes.fromhex("35024440"),
                "hybrid_mode",
            ),
            (
                ble4.ICE,
                ICE_ID,
                ble4.ICE_GENERAL,
                ICE_GENERAL,
                bytes.fromhex("050421000008"),
                "riding_mode",
            ),
        ):
            with self.subTest(mode=mode):
                self.setup_client("auto", ble4_timeout_s=0.003, startup_delay_s=0)
                client = self.client
                client._services_cache = gatt(profile)
                client._resolve_gatt_targets()
                replies = {
                    ble4.IDENTIFY: meter,
                    query: general,
                    ble4.SETTINGS: settings,
                    ble4.INFO: SNAPSHOT,
                }

                async def send(request):
                    if packet := replies.get(request):
                        self.feed(packet)

                client.async_send = send
                await client.async_startup_sequence()
                self.coord._set_available(True)
                keys = ("meter_time", "dashboard_distance_unit", mode)
                initial = {key: self.coord.data[key] for key in keys}
                self.assertTrue(all(initial.values()))
                for missing in (True, False):
                    if missing:
                        del replies[query], replies[ble4.SETTINGS]
                    else:
                        replies[query] = general[:2] + bytes([255]) * (len(general) - 2)
                        replies[ble4.SETTINGS] = bytes([settings[0], 1, 255])
                    self.assertEqual(
                        await self.coord.async_refresh_snapshot(), "refreshed"
                    )
                    for key in keys:
                        self.assertIsNone(self.coord.data[key])
                    self.assertIsNone(self.coord.data["odometer"])
                    self.assertEqual(self.coord.data["fuel_gauge"], 5)
                    replies[query] = general
                    replies[ble4.SETTINGS] = settings
                    await self.coord.async_refresh_snapshot()
                    for key, value in initial.items():
                        self.assertEqual(self.coord.data[key], value)
                        self.assertNotIn(key, self.coord.expired_fields)
                    self.assertEqual(self.coord.data["odometer"], 2277)

    async def test_empty_snapshot_with_header_expires_battery_and_recovers(self):
        self.setup_client(startup_wait_timeout_s=0.005)
        self.coord._set_available(True)
        full = bytes.fromhex("415201410005140000000000000090" + "ff" * 70)
        self.feed(INFO, full)
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.25)
        self.client.async_send = AsyncMock(
            side_effect=lambda _: self.feed(full[:7] + b"\xff" * 78)
        )
        self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
        self.assertIsNone(self.coord.data["ecu_battery12V"])
        self.assertIn("ecu_battery12V", self.coord.expired_fields)
        self.feed(full)
        self.assertNotIn("ecu_battery12V", self.coord.expired_fields)
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.25)

    async def test_aborted_hybrid_refresh_invalidates_remaining_blocks(self):
        from test_ble4 import BATTERY, HEV_GENERAL, HEV_ID, MOTION, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import binary_sensor, ble4

        self.setup_client("auto", ble4_timeout_s=0.002, startup_delay_s=0)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        replies = {
            ble4.IDENTIFY: HEV_ID,
            ble4.EV_GENERAL: HEV_GENERAL,
            ble4.INFO: SNAPSHOT,
            ble4.BATTERY: BATTERY,
            ble4.BATTERY_FLAGS: bytes.fromhex("320780000000000000"),
        }
        fail = False

        async def send(request):
            if fail and request == ble4.SNAPSHOT:
                raise OSError("read interrupted")
            if packet := replies.get(request):
                self.feed(packet)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        flags, entities = [], []
        await binary_sensor.async_setup_entry(self.hass, self.entry, flags.extend)
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        soc = next(
            e for e in entities if e.entity_description.key == "traction_battery_soc"
        )
        self.assertEqual(soc.native_value, 77)
        self.assertTrue(flags[0].available)
        fail = True
        for _ in range(3):
            client._handle_notify(2, bytearray(MOTION))
            self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
            self.assertFalse(soc.available)
            self.assertIsNone(soc.native_value)
            self.assertFalse(flags[0].available)
            self.assertEqual(self.coord.data["fuel_gauge"], 5)
            self.assertEqual(self.coord.data["wheel_kph"], 50)
        fail = False
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.assertTrue(soc.available)
        self.assertEqual(soc.native_value, 77)
        self.assertTrue(flags[0].available)
        del replies[ble4.BATTERY_FLAGS]
        await self.coord.async_refresh_snapshot()
        self.assertFalse(flags[0].available)

    async def test_cancelled_control_requests_clear_status_and_old_snapshots(self):
        self.setup_client("auto", clock_sync="manual")
        self.coord._set_available(True)
        full = bytes.fromhex("415201410005140000000000000090" + "ff" * 70)
        self.feed(INFO, MID, full, supported_clock())
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.25)

        async def stall(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.client._client.write_gatt_char = AsyncMock(side_effect=stall)
        for operation in (
            self.coord.async_sync_clock,
            self.coord.async_refresh_snapshot,
        ):
            started = asyncio.Event()
            async with asyncio.timeout(1):
                task = asyncio.create_task(operation())
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertIsNone(self.client._response)
            self.assertFalse(self.coord._control_lock.locked())
        self.assertEqual(self.coord.data["clock_sync_status"], "unverified")
        self.assertIsNone(self.coord.data["ecu_battery12V"])
        self.assertIn("ecu_battery12V", self.coord.expired_fields)
        self.assertEqual(self.coord.data["rpm"], 2096)
        self.assertEqual(self.coord._missed_probes, 0)
        self.feed(full)
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.25)

    async def test_stalled_manual_request_cannot_block_or_expire_new_session(self):
        self.setup_client()
        self.coord._set_available(True)
        full = bytes.fromhex("415201410005140000000000000090" + "ff" * 70)
        self.feed(INFO, full)
        started = asyncio.Event()
        release = asyncio.Event()

        async def stall(*args, **kwargs):
            started.set()
            await release.wait()

        backend = self.client._client
        backend.write_gatt_char = AsyncMock(side_effect=stall)
        backend.stop_notify = AsyncMock()
        backend.disconnect = AsyncMock()
        async with asyncio.timeout(1):
            pending = asyncio.create_task(self.coord.async_refresh_snapshot())
            try:
                await started.wait()
                self.coord._set_available(False)
                await self.client.async_stop()
                self.coord._reset_session()
                self.client = self.coord._client = KawiBle5Client(
                    config=self.coord.config, on_frame=self.coord._handle_frame
                )
                self.client._client = SimpleNamespace(is_connected=True)
                self.client.async_send = AsyncMock(
                    side_effect=lambda _: self.feed(full)
                )
                self.coord._set_available(True)
                self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
            finally:
                release.set()
                await pending
        self.assertEqual(self.coord.data["ecu_battery12V"], 11.25)
        self.assertNotIn("ecu_battery12V", self.coord.expired_fields)

    async def test_slow_startup_expires_motion_before_marking_available(self):
        self.setup_client()
        client = self.client
        with (
            patch(
                "custom_components.kawasaki.coordinator.close_stale_connections_by_address",
                new_callable=AsyncMock,
            ),
            patch("custom_components.kawasaki.coordinator.time") as clock,
        ):
            clock.monotonic.return_value = 100
            client.async_start = AsyncMock(side_effect=lambda: self.feed(INFO, MID))

            def finish():
                clock.monotonic.return_value = 125
                self.coord._stop_event.set()

            client.async_startup_sequence = AsyncMock(side_effect=finish)
            await self.coord._stream_session(client)
        self.assertTrue(self.coord.available)
        self.assertIsNone(self.coord.data["rpm"])
        self.assertIn("rpm", self.coord.expired_fields)

    async def test_stalled_automatic_reads_do_not_freeze_live_sensors(self):
        from custom_components.kawasaki import coordinator as module

        for mode in ("on_connect", "off"):
            with self.subTest(mode=mode):
                self.setup_client("auto", clock_sync=mode, battery_refresh_interval=30)
                client = self.client
                started = asyncio.Event()
                expired = asyncio.Event()
                stopped = asyncio.Event()

                async def stall(*args):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                def startup():
                    self.feed(INFO, MID, supported_clock())
                    self.coord._session_start = 60

                def update():
                    if "rpm" in self.coord.expired_fields:
                        expired.set()

                self.coord.async_add_listener(update)
                client.async_start = AsyncMock()
                client.async_startup_sequence = AsyncMock(side_effect=startup)
                client.async_general_exchange = AsyncMock(side_effect=stall)
                client.async_refresh_snapshot = AsyncMock(side_effect=stall)
                with (
                    patch.object(
                        module,
                        "close_stale_connections_by_address",
                        new_callable=AsyncMock,
                    ),
                    patch.object(module, "time") as clock,
                    patch.object(module, "MONITOR_INTERVAL_S", 0.005),
                ):
                    clock.monotonic.return_value = 100
                    task = asyncio.create_task(self.coord._stream_session(client))
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        clock.monotonic.return_value = 125
                        await asyncio.wait_for(expired.wait(), 0.5)
                        self.assertIsNone(self.coord.data["rpm"])
                        self.assertTrue(self.coord.available)
                        self.assertFalse(stopped.is_set())
                        client._client.is_connected = False
                        with self.assertRaisesRegex(RuntimeError, "disconnect"):
                            await asyncio.wait_for(task, 0.5)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    self.assertTrue(stopped.is_set())
                    self.assertFalse(self.coord._control_lock.locked())

    async def test_shutdown_during_settings_read_cannot_issue_clock_write(self):
        from test_ble4 import HEV_GENERAL, HEV_ID, gatt

        from custom_components.kawasaki import ble4

        for mode in ("manual", "ble4_test"):
            with self.subTest(mode=mode):
                self.setup_client("auto", clock_sync=mode, startup_wait_timeout_s=0.01)
                client = self.client
                if mode == "ble4_test":
                    client._services_cache = gatt(ble4.EVHEV)
                    client._resolve_gatt_targets()
                    client.ble4.model = ble4.MODEL_HYBRID
                    self.feed(HEV_ID)
                    client._handle_notify(2, bytearray([49, 18]) + bytearray(18))
                    response = HEV_GENERAL
                else:
                    self.feed(supported_clock())
                    response = SETTINGS[:7] + bytes.fromhex("00961f0c1a0a1430")
                self.coord._set_available(True)
                backend = client._client
                read = asyncio.Event()
                closing = asyncio.Event()
                release = asyncio.Event()

                async def stop_notify(_):
                    closing.set()
                    await release.wait()

                async def write(*args, **kwargs):
                    if read.is_set():
                        raise AssertionError("Write started during shutdown")
                    # The device replies before the proxy completes the GATT write.
                    self.feed(response)
                    read.set()
                    await closing.wait()

                backend.write_gatt_char = AsyncMock(side_effect=write)
                backend.stop_notify = AsyncMock(side_effect=stop_notify)
                backend.disconnect = AsyncMock()
                with (
                    patch(
                        "custom_components.kawasaki.coordinator.dt_util.now",
                        return_value=NOW,
                    ),
                    patch("custom_components.kawasaki.coordinator._LOGGER"),
                ):
                    async with asyncio.timeout(1):
                        operation = asyncio.create_task(self.coord.async_sync_clock())
                        await read.wait()
                        cleanup = asyncio.create_task(client.async_stop())
                        try:
                            await operation
                            self.assertFalse(client.connected)
                            backend.write_gatt_char.assert_awaited_once()
                            with self.assertRaises(RuntimeError):
                                await client.async_send(ble4.INFO)
                        finally:
                            release.set()
                            await cleanup
                backend.disconnect.assert_awaited_once()

    async def test_cancellation_during_notify_cleanup_still_disconnects(self):
        self.setup_client()
        backend = self.client._client
        stopping = asyncio.Event()

        async def stalled_notify(_):
            stopping.set()
            await asyncio.Event().wait()

        backend.stop_notify = AsyncMock(side_effect=stalled_notify)
        backend.disconnect = AsyncMock()
        async with asyncio.timeout(1):
            task = asyncio.create_task(self.client.async_stop())
            await stopping.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        backend.disconnect.assert_awaited_once()
        self.assertIsNone(self.client._client)

    async def test_proxy_write_and_disconnect_timeouts_release_locks(self):
        self.setup_client()
        self.coord._set_available(True)
        self.client.gatt_timeout_s = 0.005

        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        backend = self.client._client
        backend.write_gatt_char = AsyncMock(side_effect=stall)
        backend.stop_notify = AsyncMock(side_effect=stall)
        backend.disconnect = AsyncMock(side_effect=stall)
        async with asyncio.timeout(1):
            self.assertEqual(await self.coord.async_refresh_snapshot(), "no_data")
            self.assertFalse(self.coord._control_lock.locked())
            self.assertIsNone(self.client._response)
            backend.write_gatt_char.assert_awaited_once()
            with self.assertRaises(TimeoutError):
                await self.client.async_stop()
            self.assertIsNone(self.client._client)

    async def test_clock_sensor_tracks_invalidated_live_capability(self):
        self.setup_client("auto", clock_sync="manual")
        self.coord._set_available(True)
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        clock = next(
            e for e in entities if e.entity_description.key == "clock_sync_status"
        )
        caps = supported_clock()
        self.client.async_send = AsyncMock()
        for invalid in (
            caps[:-1],
            caps[:-1] + bytes([0]),
            caps[:4] + b"\x01" + caps[5:],
            b"\x1a\x17" + caps[2:] + b"\xff" * 11,
        ):
            self.feed(caps)
            self.assertTrue(clock.extra_state_attributes["clock_sync_supported"])
            updated = Mock()
            remove_listener = self.coord.async_add_listener(updated)
            self.feed(invalid)
            remove_listener()
            updated.assert_called_once()
            self.assertIsNone(clock.extra_state_attributes["clock_sync_supported"])
            self.assertNotIn(
                "general_setting_capability",
                clock.extra_state_attributes["supported_flags"],
            )
            self.assertEqual(await self.coord.async_sync_clock(), "no_capability")
        self.client.async_send.assert_not_awaited()

    async def test_late_ble4_meter_updates_device_then_conflict_ends_session(self):
        from test_ble4 import ICE_GENERAL, ICE_ID, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client(
            ble4.MODEL_Z900,
            clock_sync="ble4_test",
            startup_delay_s=0,
            ble4_timeout_s=0.003,
        )
        client = self.client
        client._services_cache = gatt(ble4.ICE)
        client._resolve_gatt_targets()
        client.async_start = AsyncMock()

        async def send(request):
            if request == ble4.INFO:
                self.feed(SNAPSHOT)
            if request == ble4.ICE_GENERAL:
                self.feed(ICE_GENERAL)

        client.async_send = send
        self.coord._stop_event.set()
        with patch(
            "custom_components.kawasaki.coordinator.close_stale_connections_by_address",
            new_callable=AsyncMock,
        ):
            await self.coord._stream_session(client)
        controls = []
        await button.async_setup_entry(self.hass, self.entry, controls.extend)
        self.assertTrue(self.coord.available)
        self.assertFalse(controls[0].available)
        self.assertIsNone(self.coord.data["meter_id"])
        self.feed(ICE_ID)
        await self.coord._async_check_snapshot(client, time.monotonic())
        self.assertEqual(self.coord.data["meter_id"], "E7FE0-0227")
        self.assertEqual(self.coord.device_metadata["model_id"], "E7FE0-0227")
        self.assertTrue(controls[0].available)
        self.assertEqual(await self.coord.async_sync_clock(), "park_required")
        self.feed(bytes([8, 10]) + b"E7FD0-0328")
        with self.assertRaisesRegex(RuntimeError, "meter"):
            await self.coord._async_check_snapshot(client, time.monotonic())
        self.assertFalse(self.coord.available)
        self.assertFalse(controls[0].available)
        self.assertEqual(self.coord.connection_health, "disconnected")

    async def test_button_opt_in_and_capability(self):
        self.setup_client()
        entities = []
        await button.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertEqual(len(entities), 1)
        self.assertIsInstance(entities[0], button.KawasakiRefreshButton)
        entities.clear()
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

    async def test_downloads_exclude_identifiers_and_raw_values(self):
        self.setup_client("auto")
        self.coord._set_available(True)
        self.feed(INFO, MID)
        self.client.optional_timeouts.add(0x48)
        self.entry.data["secret"] = "SecretEntry"
        self.coord.data.update(vin="SecretVIN", meter_id="SecretMeter", raw="SecretRaw")
        self.coord.preferred_proxy_source = "SecretProxy"
        self.coord.config["phone_model"] = "SecretPhone"
        self.coord.supported["SecretCustomKey"] = True
        self.coord.device_metadata = {"sw_version": "SecretFirmware"}
        self.coord.clock_mode = "SecretOption"
        result = await diagnostics.async_get_config_entry_diagnostics(
            self.hass, self.entry
        )
        self.assertEqual(
            result,
            await diagnostics.async_get_device_diagnostics(
                self.hass, self.entry, SimpleNamespace(name="SecretDevice")
            ),
        )
        self.assertEqual(result["connection_health"], "connected")
        self.assertIn("rpm", result["supported_fields"])
        self.assertEqual(result["frame_counts"], {"0x40": 1, "0x4A": 1})
        self.assertEqual(result["optional_startup_timeouts"], ["0x48"])
        encoded = json.dumps(result)
        for private in (
            "Secret",
            self.entry.unique_id,
            self.entry.title,
            "2096",
            MID.hex(),
        ):
            self.assertNotIn(private, encoded)
        self.assertEqual(
            await diagnostics.async_get_config_entry_diagnostics(
                self.hass, SimpleNamespace()
            ),
            {"connection_health": "disconnected"},
        )

    async def test_device_information_only_reads_optional_model_and_firmware(self):
        self.setup_client("auto")
        chars = {}
        for number in ("2a24", "2a25", "2a26"):
            uuid = f"0000{number}-0000-1000-8000-00805f9b34fb"
            chars[uuid] = SimpleNamespace(uuid=uuid, properties=["read"])
        service = SimpleNamespace(
            uuid="0000180a-0000-1000-8000-00805f9b34fb", get_characteristic=chars.get
        )
        self.client._services_cache = SimpleNamespace(services={1: service})
        read = self.client._client.read_gatt_char = AsyncMock(
            side_effect=[b"V1.2\x00", b"Z123"]
        )
        self.coord.device_metadata = await self.client.async_device_info()
        self.assertEqual(
            self.coord.device_metadata, {"sw_version": "V1.2", "model_id": "Z123"}
        )
        self.assertEqual(
            [c.args[0].uuid[4:8] for c in read.await_args_list], ["2a26", "2a24"]
        )
        sensors = []
        await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        info = sensors[0].device_info
        # DeviceInfo was a TypedDict before Core switched to dataclasses.
        self.assertEqual(
            info["sw_version"] if isinstance(info, dict) else info.sw_version, "V1.2"
        )
        self.assertEqual(
            info["model_id"] if isinstance(info, dict) else info.model_id, "Z123"
        )
        read.side_effect = [TimeoutError, b"JKAXXXXXXXXXXXXXX"]
        self.assertEqual(await self.client.async_device_info(), {})
        read.side_effect = [b"AA:BB:CC:DD:EE:FF", b"\xff"]
        self.assertEqual(await self.client.async_device_info(), {})
        self.client.ble4 = SimpleNamespace(meter_id="69CF0-0324")
        read.side_effect = [b"V1.3"]
        self.assertEqual(
            await self.client.async_device_info(),
            {"sw_version": "V1.3", "model_id": "69CF0-0324"},
        )

    async def test_meter_info_updates_device_registered_before_connection(self):
        from custom_components import kawasaki

        self.setup_client("auto")
        self.entry.data["model"] = "auto"
        self.entry.entry_id = "test"
        registry = Mock()
        other = SimpleNamespace(id="other", identifiers={("kawasaki", "OTHER")})
        bike = SimpleNamespace(
            id="motorcycle", identifiers={("kawasaki", self.entry.unique_id)}
        )
        self.coord.async_start = AsyncMock()
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        with (
            patch.object(kawasaki, "KawasakiCoordinator", return_value=self.coord),
            patch.object(
                kawasaki, "async_load_model_config", return_value=self.coord.config
            ),
            patch.object(kawasaki.dr, "async_get", return_value=registry),
            patch.object(
                kawasaki.dr, "async_entries_for_config_entry", return_value=[other]
            ) as devices,
        ):
            await kawasaki.async_setup_entry(self.hass, self.entry)
            registry.async_update_device.assert_not_called()
            self.coord.device_metadata = {"model_id": "69CF0-0324"}
            self.coord.async_update_listeners()
            devices.assert_called_once_with(registry, self.entry.entry_id)
            registry.async_update_device.assert_not_called()
            devices.return_value.append(bike)
            self.coord.async_update_listeners()
            self.coord.async_update_listeners()
            registry.async_update_device.assert_called_once_with(
                "motorcycle", model_id="69CF0-0324"
            )
            self.entry.async_on_unload.call_args.args[0]()
            self.coord.device_metadata = {"sw_version": "2.0"}
            self.coord.async_update_listeners()
            registry.async_update_device.assert_called_once()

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
            side_effect=[original, synced, synced[:2] + b"\x8b" + synced[3:]]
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

    async def test_empty_extended_meter_payload_preserves_snapshot(self):
        self.setup_client("auto")
        info = bytes.fromhex(
            "40200140000511fc77c400003fffff" + "ff" * 10 + "053100030cfff3ff019f"
        )
        full = bytearray.fromhex("4152034100" + "ff" * 80)
        full[25:35] = bytes.fromhex("05340003e805ff008c80")
        self.feed(info, full)
        snapshot = self.coord._snapshot_fields.copy()
        extended = bytearray.fromhex("453e04" + "ff" * 62)
        extended[15:18] = bytes.fromhex("051678")
        extended[55:57] = bytes.fromhex("0534")
        self.feed(extended)
        self.assertEqual(self.coord.data["water_temperature"], 80)
        self.assertEqual(self.coord.data["odometer"], 1000)
        self.assertEqual(self.coord.data["fuel_gauge"], 5)
        self.assertAlmostEqual(self.coord.data["average_fuel_mileage"], 14)
        self.assertAlmostEqual(self.coord.data["meter_battery12V"], 12.8)
        self.assertEqual(self.coord._snapshot_fields, snapshot)

    async def test_experimental_button_has_its_own_identity(self):
        entities = []
        for mode in ("manual", "z500_test"):
            self.setup_client(clock_sync=mode)
            await button.async_setup_entry(self.hass, self.entry, entities.extend)
        clocks = [e for e in entities if isinstance(e, button.KawasakiClockButton)]
        self.assertEqual(len(clocks), 2)
        self.assertNotEqual(clocks[0].unique_id, clocks[1].unique_id)

    async def test_ble4_discovery_and_refresh_in_home_assistant(self):
        from test_ble4 import (
            BATTERY,
            COOLANT,
            HEV_GENERAL,
            HEV_ID,
            INVERTER,
            MOTION,
            POWERTRAIN,
            gatt,
        )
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
            if p := {7: HEV_ID, 25: HEV_GENERAL, 1: SNAPSHOT, 49: BATTERY}.get(data[0]):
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
                # A primary 0x11 describes the EV battery system, even if the bytes look like live current.
                self.feed(COOLANT, COOLANT, BATTERY, POWERTRAIN)
                initial = {s.entity_description.key for s in entities}
                self.assertNotIn("traction_battery_current", initial)
                self.assertNotIn("inverter_coil_temperature", initial)
                self.assertNotIn("lean_deg", initial)
                invalid = INVERTER[:2] + b"\xff" * INVERTER[1]
                self.feed(invalid)
                self.assertEqual({s.entity_description.key for s in entities}, initial)
                for _ in range(2):
                    self.feed(INVERTER)
                    client._handle_notify(2, bytearray(POWERTRAIN))
                    client._handle_notify(2, bytearray(MOTION))
                fields = {s.entity_description.key: s for s in entities}
                self.assertEqual(len(entities), len(fields))
                self.assertEqual(len(entities), len({s.unique_id for s in entities}))
                for key, value, unit in (
                    ("traction_battery_cell_voltage_max", 4.020, "V"),
                    ("traction_battery_cell_voltage_min", 4.012, "V"),
                    ("traction_battery_fet_temperature_max", 18, "°C"),
                    ("traction_battery_fet_temperature_min", 18, "°C"),
                    ("traction_battery_current", -12.5, "A"),
                    ("inverter_1_dc_voltage", 56, "V"),
                    ("inverter_2_dc_voltage", 56.5, "V"),
                    ("inverter_1_current", -12.3, "A"),
                    ("inverter_2_current", -7, "A"),
                    ("inverter_coil_temperature", 30, "°C"),
                    ("inverter_capacitor_temperature", 25, "°C"),
                    ("inverter_mosfet_temperature", 20, "°C"),
                    ("motor_rpm", -1500, "rpm"),
                    ("motor_torque_actual", -25, "N·m"),
                    ("motor_torque_request", 30, "N·m"),
                    ("lean_deg", 25, "°"),
                    ("accel_g", 0.25, "g"),
                ):
                    with self.subTest(sensor=key):
                        self.assertTrue(fields[key].available)
                        self.assertEqual(fields[key].native_value, value)
                        self.assertEqual(fields[key].native_unit_of_measurement, unit)
                self.feed(invalid)
                self.assertIsNone(fields["inverter_1_dc_voltage"].native_value)
                self.assertNotIn("side_stand", fields)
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
                self.assertEqual(self.coord.device_metadata, {"model_id": "69CF0-0324"})
                self.assertEqual(await self.coord.async_sync_clock(), "unsupported")
                self.assertTrue(all(client.ble4.allows(p) for p in requests))
                requests.clear()
                await self.coord._async_check_snapshot(client, time.monotonic() + 31)
                self.assertEqual(requests, list(ble4.HEV_READS))
            finally:
                await self.coord.async_stop()

    async def test_delayed_dashboard_units_replay_snapshot_in_home_assistant(self):
        from test_ble4 import BATTERY, COOLANT, EMC, HEV_GENERAL, HEV_ID, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client("auto", ble4_timeout_s=0.005, startup_delay_s=0)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        coolant = COOLANT[:7] + (352).to_bytes(2, "big") + COOLANT[9:]
        replies = {
            ble4.IDENTIFY: HEV_ID,
            ble4.INFO: SNAPSHOT,
            ble4.SNAPSHOT: coolant,
            ble4.BATTERY: BATTERY,
            ble4.EMC: EMC,
        }

        async def send(request):
            if packet := replies.get(request):
                self.feed(packet)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        self.assertIsNone(self.coord.data.get("water_temperature"))
        self.assertIsNone(self.coord.data.get("odometer"))
        self.assertEqual(self.coord.data["traction_battery_temperature_max"], 20)
        self.assertEqual(self.coord.data["fuel_gauge"], 5)
        fahrenheit = bytearray(HEV_GENERAL)
        fahrenheit[9] = 4
        self.feed(fahrenheit)
        sensors = {s.entity_description.key: s for s in entities}
        self.assertEqual(sensors["water_temperature"].native_value, 80)
        self.assertEqual(sensors["odometer"].native_value, 2277)
        self.assertEqual(sensors["combined_range"].native_value, 40)

        # A new refresh must not silently reuse the previous dashboard units.
        replies[ble4.SNAPSHOT] = COOLANT
        await client.async_request_mc_info()
        self.assertIsNone(sensors["water_temperature"].native_value)
        self.assertIsNone(sensors["odometer"].native_value)
        self.feed(HEV_GENERAL)
        self.assertEqual(sensors["water_temperature"].native_value, 80)
        self.assertEqual(sensors["odometer"].native_value, 2277)

    async def test_early_ev_readings_require_confirmation_in_the_same_cycle(self):
        from test_ble4 import EMC, HEV_GENERAL, gatt

        from custom_components.kawasaki import ble4

        self.setup_client("auto", ble4_timeout_s=0.003, startup_delay_s=0)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        both = bytes((17, 9, 2, 0, 192)) + bytes(6)
        first = bytes((17, 9, 1, 0, 128)) + bytes(6)
        replies = {
            ble4.IDENTIFY: [b"\x08\x0a69870-0354"],
            ble4.EV_GENERAL: [HEV_GENERAL],
            ble4.EV_SYSTEM: [both],
            ble4.EMC: [EMC],
        }

        async def send(request):
            self.feed(*replies.get(request, ()))

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        self.assertEqual(self.coord.data["ev_1_voltage"], 56.288)

        voltage = EMC[:3] + bytes.fromhex("c350c738") + EMC[7:]
        slot1 = bytes((98, 18, 0, 91, 99)) + bytes(15)
        slot2 = bytes((98, 18, 1, 76, 98)) + bytes(15)
        del replies[ble4.EMC]
        replies[ble4.EV_GENERAL] = [HEV_GENERAL, voltage, slot2, slot1]
        self.assertEqual(await self.coord.async_refresh_snapshot(), "refreshed")
        self.coord._expire_live_readings(time.monotonic() + 60)
        for key, value in (
            ("ev_1_voltage", 50),
            ("ev_2_voltage", 51),
            ("ev_1_soc", 91),
            ("ev_2_soc", 76),
        ):
            self.assertEqual(self.coord.data[key], value, key)
            self.assertNotIn(key, self.coord.expired_fields)

        replies[ble4.EV_SYSTEM] = [first]
        await self.coord.async_refresh_snapshot()
        self.assertIsNone(self.coord.data["ev_2_soc"])
        self.assertIsNone(self.coord.data["ev_2_voltage"])
        self.assertEqual(self.coord.data["ev_1_soc"], 91)

        del replies[ble4.EV_SYSTEM]
        await self.coord.async_refresh_snapshot()
        self.feed(both)
        for key in ("ev_1_soc", "ev_2_soc", "ev_1_voltage", "ev_2_voltage"):
            self.assertIsNone(self.coord.data[key], key)
        self.assertEqual(self.coord.data["electric_range"], 30)

    async def test_missing_ev_system_reply_clears_both_slots_without_faking_traffic(
        self,
    ):
        from test_ble4 import HEV_GENERAL, POWERTRAIN, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import ble4

        self.setup_client("auto", ble4_timeout_s=0.005, startup_delay_s=0)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        replies = {
            ble4.IDENTIFY: b"\x08\x0a69870-0354",
            ble4.EV_GENERAL: HEV_GENERAL,
            ble4.INFO: SNAPSHOT,
            ble4.EV_SYSTEM: bytes((17, 9, 2, 0, 192)) + bytes(6),
            ble4.BATTERY: bytes((98, 18, 0, 91, 99)) + bytes(15),
            ble4.EV_SECOND: bytes((98, 18, 1, 76, 98)) + bytes(15),
        }
        sent = []

        async def send(request):
            sent.append(request)
            if reply := replies.get(request):
                self.feed(reply)

        client.async_send = send
        await client.async_startup_sequence()
        self.coord._set_available(True)
        client._handle_notify(2, bytearray(POWERTRAIN))
        self.assertEqual(self.coord.data["ev_1_soc"], 91)
        self.assertEqual(self.coord.data["ev_2_soc"], 76)
        self.assertIsNotNone(self.coord.data["ev_1_current"])
        count = self.coord._received_frame_count
        last = self.coord._last_frame_monotonic
        saved = replies.copy()
        replies.clear()
        sent.clear()
        await client.async_request_mc_info()
        self.assertEqual(self.coord._received_frame_count, count)
        self.assertEqual(self.coord._last_frame_monotonic, last)
        self.assertNotIn(ble4.BATTERY, sent)
        self.assertNotIn(ble4.EV_SECOND, sent)
        self.feed(saved[ble4.BATTERY])
        client._handle_notify(2, bytearray(POWERTRAIN))
        for key in ("ev_1_soc", "ev_2_soc", "ev_1_current", "ev_packs_in_use"):
            self.assertIsNone(self.coord.data[key])
        replies.update(saved)
        await client.async_request_mc_info()
        self.assertEqual(self.coord.data["ev_1_soc"], 91)
        self.assertEqual(self.coord.data["ev_2_soc"], 76)

        async def failed_read(request):
            if request == ble4.EV_SYSTEM:
                raise OSError("transport unavailable")
            await send(request)

        client.async_send = failed_read
        with self.assertRaises(OSError):
            await client.async_request_mc_info()
        self.assertIsNone(self.coord.data["ev_1_soc"])
        self.assertIsNone(self.coord.data["ev_2_soc"])
        self.assertIsNone(self.coord.data["ev_packs_in_use"])

    async def test_hybrid_diagnostics_and_button(self):
        from test_ble4 import EMC, HEV_GENERAL, HEV_ID, SERVICE, gatt
        from test_ble4 import INFO as SNAPSHOT

        from custom_components.kawasaki import binary_sensor, ble4

        self.setup_client("auto", clock_sync="ble4_test", ble4_timeout_s=0.005)
        client = self.client
        client._services_cache = gatt(ble4.EVHEV)
        client._resolve_gatt_targets()
        sensors, flags, buttons = [], [], []
        await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        await binary_sensor.async_setup_entry(self.hass, self.entry, flags.extend)
        await button.async_setup_entry(self.hass, self.entry, buttons.extend)
        self.assertFalse(buttons[0].available)
        session = client.ble4
        self.feed(HEV_ID)
        session.model = ble4.MODEL_HYBRID
        self.coord.data.update(ble4_profile=session.model, meter_id=session.meter_id)
        self.coord._set_available(True)
        self.feed(HEV_GENERAL, SNAPSHOT, EMC, SERVICE)
        self.assertTrue(buttons[0].available)
        self.assertTrue(buttons[0].unique_id.endswith("test_ble4_clock"))
        self.assertEqual(await self.coord.async_sync_clock(), "park_required")
        fields = {s.entity_description.key: s for s in sensors}
        self.assertEqual(fields["combined_range"].native_value, 40)
        self.assertEqual(
            fields["average_fuel_mileage"].native_unit_of_measurement, "km/L"
        )
        self.assertEqual(
            fields["kawasaki_service_date"].native_value.isoformat(), "2026-12-31"
        )
        attributes = fields["clock_sync_status"].extra_state_attributes
        for key, expected in (
            ("logging_rate", 2),
            ("normal_logging_rate", 3),
            ("meter_shift_lamp_code", 21),
            ("meter_auto_sync_code", 1),
        ):
            self.assertEqual(attributes[key], expected)
            self.assertEqual(fields[key].native_value, expected)
        self.assertFalse(flags)
        bits = bytes.fromhex("320780200000800000")
        self.feed(bits, bits)
        self.assertEqual(len(flags), len(ble4.BATTERY_FLAGS_BY_KEY))
        self.assertTrue(all(not f.entity_registry_enabled_default for f in flags))
        fuse = next(f for f in flags if f.unique_id.endswith("bms_fuse_blown"))
        self.assertTrue(fuse.is_on)
        self.feed(bits[:2] + bytes(7))
        self.assertFalse(fuse.is_on)
        self.feed(bits[:2] + b"\xff" * 7)
        self.assertIsNone(fuse.is_on)
        for model in [ble4.MODEL_Z900, ble4.MODEL_HYBRID, "auto"]:
            self.assertFalse(
                config_flow.KawasakiConfigFlow._validate_options(
                    {"model": model, "clock_sync": "ble4_test"}
                )
            )
        for model in ["z500", ble4.MODEL_EV, "ninja_zx4r"]:
            self.assertTrue(
                config_flow.KawasakiConfigFlow._validate_options(
                    {"model": model, "clock_sync": "ble4_test"}
                )
            )

    async def test_ble5_optional_brakes_cruise_and_maintenance(self):
        self.setup_client("auto")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        mid = bytearray(MID) + bytearray(b"\xff" * 10)
        mid[1] = len(mid) - 3
        mid[35:42] = bytes.fromhex("05190010802030")
        mid[75:79] = bytes.fromhex("051a0503")
        mid[85:89] = bytes.fromhex("051b0350")
        config_frame = bytes.fromhex("1d0c021d0005410000000000000001")
        service = bytearray.fromhex("1e2a031e00" + "ff" * 40)
        service[5:15] = bytes.fromhex("050c002c1f1aff002710")
        self.feed(INFO, MID, config_frame, service)
        self.assertNotIn("cruise_set_speed", self.coord.data)
        self.feed(mid, mid)
        fields = {s.entity_description.key: s for s in entities}
        self.assertEqual(fields["cruise_set_speed"].native_value, 80)
        self.assertEqual(fields["abs_front_status"].native_value, 0)
        self.assertEqual(fields["front_brake_pressure"].native_value, 25)
        self.assertEqual(fields["rear_brake_master"].native_value, 32)
        self.assertEqual(fields["steering_damping"].native_value, 5)
        self.assertEqual(fields["kawasaki_service_distance"].native_value, 10000)
        self.assertEqual(
            str(fields["kawasaki_service_date"].native_value), "2026-12-31"
        )
        self.assertNotIn("oil_change_date", fields)
        self.assertEqual(len(entities), len(fields))
        service[8] = 2
        self.feed(service)
        self.assertIsNone(fields["kawasaki_service_date"].native_value)
        service[8:15] = bytes.fromhex("2c1f7fff0fffff")
        self.feed(service)
        self.assertIsNone(fields["kawasaki_service_date"].native_value)
        self.assertIsNone(fields["kawasaki_service_distance"].native_value)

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
        client.async_refresh_snapshot = AsyncMock(return_value=False)
        self.coord._last_telemetry_monotonic = 100
        await self.coord._async_check_snapshot(client, 121)
        await self.coord._async_check_snapshot(client, 122)
        client.async_refresh_snapshot.assert_awaited_once()
        # A reply between probes restarts the silence window.
        with patch("custom_components.kawasaki.coordinator.time") as clock:
            clock.monotonic.return_value = 125
            self.coord._handle_frame(1, {"rpm": 1500}, b"sample")
        await self.coord._async_check_snapshot(client, 146)
        with self.assertRaisesRegex(RuntimeError, "stopped responding"):
            await self.coord._async_check_snapshot(client, 167)
        self.assertEqual(client.async_refresh_snapshot.await_count, 3)

    async def test_ble5_revised_capabilities_retire_only_affected_readings(self):
        self.setup_client("auto")
        self.coord._set_available(True)
        self.hass.config_entries.async_update_entry.side_effect = lambda entry, data: (
            setattr(entry, "data", data)
        )
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        tuning = bytes.fromhex("47168247000512000000" + "ff" * 15)
        settings = bytearray.fromhex("482a924800" + "ff" * 40)
        settings[15:20] = bytes.fromhex("0509005441")
        common = bytes.fromhex("1d0c021d0005410000000000000001")
        service = bytearray.fromhex("1e2a031e00" + "ff" * 40)
        service[5:15] = bytes.fromhex("050c002c1f1aff002710")
        self.feed(INFO, MID, tuning, settings, common, service, tuning, common)
        fields = {entity.entity_description.key: entity for entity in entities}
        self.assertEqual(fields["riding_mode"].native_value, "Rider")
        self.assertEqual(fields["kqs"].native_value, "On")
        self.assertEqual(
            str(fields["kawasaki_service_date"].native_value), "2026-12-31"
        )

        # The same code now means Rider 1. KQS and service dates were withdrawn.
        revised = tuning[:8] + b"\x1c" + tuning[9:]
        distance_only = common[:8] + b"\x3f" + common[9:]
        self.feed(revised, distance_only)
        self.assertIsNone(fields["riding_mode"].native_value)
        self.assertFalse(fields["kqs"].available)
        self.assertFalse(fields["kawasaki_service_date"].available)
        self.assertEqual(fields["kawasaki_service_distance"].native_value, 10000)
        self.assertEqual(fields["power_mode"].native_value, "Full")
        self.assertEqual(fields["rpm"].native_value, 2096)
        self.feed(settings, service)
        self.assertEqual(fields["riding_mode"].native_value, "Rider 1")
        self.assertIsNone(fields["kqs"].native_value)
        self.assertIsNone(fields["kawasaki_service_date"].native_value)

        # A repeated info packet and a subsequent read cannot revive disabled fields.
        self.feed(
            bytes.fromhex("4716824700051260" + "ff" * 17),
            bytes.fromhex("1d0c801d00" + "ff" * 10),
            INFO,
            settings,
            service,
        )
        for key in (
            "kqs",
            "power_mode",
            "riding_mode",
            "ktrc",
            "kawasaki_service_date",
            "kawasaki_service_distance",
            "kawasaki_service_notify",
        ):
            self.assertFalse(fields[key].available, key)
            self.assertIsNone(fields[key].native_value, key)
            self.assertNotIn(
                key, self.entry.data["ble5_capabilities"]["optional_fields"]
            )
        self.feed(tuning, settings, common, service)
        self.assertTrue(fields["kqs"].available)
        self.assertTrue(fields["kawasaki_service_date"].available)
        self.assertEqual(fields["kawasaki_service_distance"].native_value, 10000)
        self.assertEqual(len(fields), len(entities))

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

    async def test_passive_discovery_does_not_pin_an_unusable_proxy(self):
        for connectable, expected in ((False, "__auto__"), (True, "phone")):
            flow = config_flow.KawasakiConfigFlow()
            flow.hass = self.hass
            flow.context = {"source": "bluetooth"}
            device = SimpleNamespace(
                address=self.entry.unique_id,
                name="Kawasaki-ER500F",
                service_uuids=[],
                source="phone",
                connectable=connectable,
            )
            with (
                patch.object(flow, "async_set_unique_id", new_callable=AsyncMock),
                patch.object(flow, "_abort_if_unique_id_configured"),
                patch.object(
                    flow,
                    "_proxy_choices",
                    return_value={"__auto__": "Automatic", "phone": "Phone"},
                ),
            ):
                await flow.async_step_bluetooth(device)
                form = await flow.async_step_bluetooth_confirm({})
                self.assertEqual(
                    form["data_schema"]({})["preferred_proxy_source"], expected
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
