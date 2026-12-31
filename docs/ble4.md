# Testing the BLE4 profiles

These experimental profiles use read requests and notifications. They do not set riding modes, change KTRC or KQS, or synchronize the clock. The three BLE5 configuration blobs are unnecessary.

**Kawasaki-ZR900S uses BLE5 in the [issue #3](https://github.com/Zen3515/homeassistant-mobile-ble-proxy/issues/3#issuecomment-4642748374) capture.** Select Auto for that bike. The BLE4 profiles and offline decoder below apply only to bikes exposing a matching BLE4 service.

1. Install the integration, restart Home Assistant and turn the ignition on while parked. Disconnect Rideology and other clients so the integration can connect.
2. Add or reconfigure **Kawasaki Rideology BLE**. Choose **Auto detect (BLE4 / BLE5)**, leave clock sync off and select the usual proxy. If the meter does not reply to identification, select the matching BLE4 profile manually. A conflicting reported ID blocks startup.
3. Check **Clock sync status** for the BLE4 profile and meter ID. A status of `unsupported` refers to clock synchronization. Sensors appear as readings arrive.
4. Compare the readings with the dashboard. Settings reflect the last response. Enable **Snapshot refresh while streaming** for periodic updates or reconnect to request fresh values.

## What to expect

| Model in Rideology 2.12 | Meter identifiers | Settings / battery coverage |
| --- | --- | --- |
| Z900 2020 | E7FE0-0227, E7FE0-0228, E7FE0-0229, E7FE1-0227, E7FE1-0228, E7FE1-0229, E7FE2-0227 | Riding preset, power and KTRC. KQS is absent from the model's valid settings. |
| Z900 2023 | E7FD0-0328 | KTRC. This profile does not advertise selectable power, preset or KQS. |
| Ninja 7 Hybrid and Z7 Hybrid | 69CF0-0324, 69CF0-0325 | Hybrid and transmission modes, traction battery state of charge and health, voltage, minimum and maximum temperature. |

Model years are Rideology profile names. The meter ID is more specific. A shared service UUID alone does not establish compatibility. Auto detection stops at unknown BLE4 IDs, including the electric e-1 profile. When the meter returns no ID at all, a manual selection still requires the correct service and usable telemetry.

All three profiles decode odometer, trips, fuel gauge bars, range, coolant and 12 V voltage when available. The optional second notification channel carries live data such as RPM, speed, gear and throttle. Availability varies. No verified engine oil temperature field was found on these profiles.

## Reading a capture

Offsets start at zero and include the two-byte header. A BLE4 packet has a frame ID, payload length and the payload. Preserve the notification characteristic because the same frame number can mean different things on different channels.

| BLE4 service | Primary notifications | Stream notifications | Control |
| --- | --- | --- | --- |
| Z900 `5d0994f1…` | `399aafb7…` | `160c5a35…` | `40e288bd…` |
| Hybrid `8c541dd9…` | `e138cf59…` | `c4612e9f…` | `71260af2…` |

The complete identifiers are in [ble4.py](../custom_components/kawasaki/ble4.py). On the Z900 the primary characteristic can report vehicle information as either `0x02` or `0x12`. The stream's `0x02` has a different layout.

For a Z900 with the `5d0994f1` BLE4 service and a 2020-profile meter, the settings read `06 00` on the control characteristic requests a primary `0x05` notification. Its preset is `(p[5] >> 3) & 7`. Rideology shows the following effective settings.

| Preset code | Mode | KTRC | Power |
| --- | --- | --- | --- |
| 1 | Sport | 1 | Full |
| 2 | Road | 2 | Full |
| 3 | Rain | 3 | Low |
| 4 | Rider | High nibble of byte 2, with 1 for Off and 2–4 for levels 1–3 | Low nibble of byte 2, with 1 for Full and 3 for Low |

If the service begins with `92faec07`, use BLE5 auto detection instead. On that protocol the integration reads `0x47` capabilities and uses the `0x48` response. Byte 18 holds riding mode and KTRC. Byte 19 holds power and KQS. Unsupported fields stay hidden.

For [the 7 Hybrid request](https://github.com/Zen3515/homeassistant-kawasaki-rideology-ble/issues/1), the owner's screenshot contains a complete `0x52` notification. Byte 3 gives the traction battery charge of 77%, byte 4 gives 100% health and bytes 6–7 give 56.535 V. The maximum and minimum battery temperatures are 20°C and 19°C. Fuel bars come from primary `0x02`, coolant from `0x03`, and the auxiliary battery from `0x03`, `0x24` or `0x42`. The pack voltage is separate from the auxiliary 12 V reading.

## Local decoder

Python 3.10+ is sufficient. The decoder never connects to a motorcycle. Run these from the repository root. The Z900 example is synthetic. The Hybrid example comes from the issue screenshot.

```sh
python3 tools/decode_ble4.py z900_2020 --hex 050713000020000000
python3 tools/decode_ble4.py ninja_z_7_hybrid --hex 520e004d6400dcd70fb40fac46454444
python3 tools/decode_ble4.py z900_2023 --csv readings.csv
```

Use `--channel stream` for a stream frame. CSV files need a `channel,hex` header, one notification per row. The channel can be `primary`, `stream` or the full notification UUID. Additional columns are ignored. The decoder prints JSON lines for supported packets.

```csv
channel,hex
primary,050713000020000000
stream,01120bb820000000000000000000000040000200
```

## Useful feedback

The session tests use simulated GATT replies. The screenshot verifies one Hybrid payload. Neither owner has confirmed a complete connection with this build. For a missing reading, report the model year, meter part number if known, service and characteristic, the observed frame and the dashboard reading at the same time. For a connection failure, include the sequence of request and response IDs and any missing replies. Remove VIN, Bluetooth addresses, locations and phone content. Keep complete HCI logs private.
