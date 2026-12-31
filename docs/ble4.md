# Testing the BLE4 profiles

These experimental profiles use read requests and notifications. Leave clock sync **Off** for read-only use. A separate manual clock test is available for a few meters. The integration never changes riding modes, KTRC, KQS, service reminders or logging rates. BLE4 setup needs no BLE5 configuration blobs.

**Kawasaki-ZR900S uses BLE5 in the [issue #3](https://github.com/Zen3515/homeassistant-mobile-ble-proxy/issues/3#issuecomment-4642748374) capture.** Select Auto for that bike. The BLE4 profiles and offline decoder below apply only to bikes exposing a matching BLE4 service.

1. Install the integration, restart Home Assistant and turn the ignition on while parked. Disconnect Rideology and other clients so the integration can connect.
2. Add or reconfigure **Kawasaki Rideology BLE**. Choose **Auto detect (BLE4 / BLE5)**, leave clock sync off and select the usual proxy. If the meter does not reply to identification, select the matching BLE4 profile manually. A malformed, unknown or conflicting ID blocks startup even with manual selection.
3. Check **Clock sync status** for the BLE4 profile and meter ID. A status of `unsupported` refers to clock synchronization. Sensors appear as readings arrive.
4. Compare the readings with the dashboard. Settings reflect the last response. Press **Refresh snapshot** to read once or enable **Snapshot refresh while streaming** for periodic updates.

## What to expect

| Model in Rideology 2.12 | Meter identifiers | Settings / battery coverage |
| --- | --- | --- |
| Z900 (2020) | E7FE0-0227, E7FE0-0228, E7FE0-0229, E7FE1-0227, E7FE1-0228, E7FE1-0229, E7FE2-0227 | Sport, Road, Rain and Rider presets, power and KTRC. No KQS. |
| Z900 (2023) | E7FD0-0328 | KTRC only among the riding settings. |
| Ninja 7 Hybrid / Z7 Hybrid | 69CF0-0324, 69CF0-0325 | [Hybrid modes, traction battery, inverter and stream](#ninja-7-hybrid-and-z7-hybrid). |
| Z650 / Ninja 650 (2020) | 9AE60-0237, 9AE60-0238, 9AE60-0239, 9AE61-0237, 9AE61-0238, 9AE61-0239, 9AE62-0237 | Basic telemetry and service reminders. |
| Z650 / Ninja 650 (2023) | 9AE61-0310, 9AE61-0311, 9AE61-0312 | Basic telemetry and KTRC (Off, 1 or 2). |
| Versys 650 | 9F6D0-0297, 9F6D0-0298, 9F6D1-0297, 9F6D1-0298, 9F6D2-0297 | Basic telemetry and KTRC (Off, 1 or 2). |
| Eliminator | A6EA0-0326, A6EA0-0327, A6EA0-0353, A6EA0-0390 | Basic telemetry and Kawasaki service reminder. No oil or rider reminder. |
| Z650S | 9AE80-0430, 9AE80-0431, 9AE80-0432 | Basic telemetry and KTRC (Off, 1 or 2). |
| Ninja 650 (2027) | 9AE81-0430, 9AE81-0431 | Basic telemetry and KTRC (Off, 1 or 2). |
| Ninja ZX-4R | AA660-0347, AA660-0348, AA660-0349 | Basic telemetry and service reminders. |
| Ninja ZX-6R | EEFD0-0355, EEFD0-0356, EEFD0-0357, EEFD0-0358 | Basic telemetry and service reminders. |
| Ninja 1000SX | 89EF0-0240, 89EF0-0241, 89EF0-0242, 89EF1-0240, 89EF1-0241, 89EF1-0242, 89EF2-0240 | Basic telemetry, maximum lean angles, live lean and acceleration. |
| Ninja 1100SX | 89F60-0391, 89F60-0392, 89F60-0393 | Basic telemetry, maximum lean angles, live lean and acceleration. |
| Ninja e-1 / Z e-1 | 69870-0354 | [Separate battery slots and electric drive](#ninja-e-1-and-z-e-1). |

Rideology 2.12 defines these 14 profiles and 52 meter identifiers. Model years are app labels. Check the meter identifier and service before assuming compatibility. Auto stops at an unknown ID. Manual selection can handle an absent ID only when the service matches and usable telemetry arrives. Settings and diagnostic flags alone cannot confirm a profile.

Basic telemetry includes odometer, trips and 12 V voltage. Combustion bikes can report fuel bars, range, fuel economy and coolant. The optional stream can add RPM, speed, gear, throttle and ABS status. If the Bluetooth adapter cannot pair for this stream, the integration keeps the primary subscription as long as it stays connected. No verified engine oil temperature field was found on these BLE4 profiles.

Each live reading expires independently after 20 seconds of silence by default. The bike can send several replies together. A reply received early in a refresh counts for that cycle, even if the bike stays silent when asked for that block again. A missed snapshot marks the affected readings unavailable until a fresh reply arrives. If a Bluetooth error interrupts a refresh, the integration keeps readings already updated in that cycle and clears readings from the remaining snapshot requests. For example, if the Hybrid stops sending `0x52`, a refresh clears traction battery charge even if the fuel gauge keeps updating. A lost motion stream clears speed independently of current and torque.

The integration requests general settings before snapshots. It uses the reported units to convert distances to km, average speed to km/h, coolant to °C and average efficiency to km/L or km/kWh. If a units reply is late, the integration holds the latest reading for each affected field, including coolant. Those fields stay unknown until the units arrive, then update without waiting for another snapshot. A new refresh discards any pending readings from the previous refresh. Battery temperatures use their own Celsius encoding. When present, primary `0x07` carries service dates, distances and notification codes. An invalid date leaves the distance usable.

## Reading a capture

Offsets start at zero and include the two-byte header. A BLE4 packet has a frame ID, payload length and the payload. Preserve the notification characteristic because the same frame number can mean different things on different channels.

| BLE4 service | Primary notifications | Stream notifications | Control |
| --- | --- | --- | --- |
| Combustion `5d0994f1…` | `399aafb7…` | `160c5a35…` | `40e288bd…` |
| Hybrid and e-1 `8c541dd9…` | `e138cf59…` | `c4612e9f…` | `71260af2…` |

The complete identifiers are in [ble4.py](../custom_components/kawasaki/ble4.py). On the Z900 the primary characteristic can report vehicle information as either `0x02` or `0x12`. The stream's `0x02` has a different layout.

For a Z900 with the `5d0994f1` BLE4 service and a 2020-profile meter, the settings read `06 00` on the control characteristic requests a primary `0x05` notification. Its preset is `(p[5] >> 3) & 7`. Rideology shows the following effective settings.

| Preset code | Mode | KTRC | Power |
| --- | --- | --- | --- |
| 1 | Sport | 1 | Full |
| 2 | Road | 2 | Full |
| 3 | Rain | 3 | Low |
| 4 | Rider | High nibble of byte 2, with 1 for Off and 2–4 for levels 1–3 | Low nibble of byte 2, with 1 for Full and 3 for Low |

If the service begins with `92faec07`, use BLE5 auto detection instead. On that protocol the integration reads `0x47` capabilities and uses the `0x48` response. Byte 18 holds riding mode and KTRC. Byte 19 holds power and KQS. Unsupported fields stay hidden.

## Clock and logging settings

| Profile | Read → primary reply | Clock resolution | Experimental write |
| --- | --- | --- | --- |
| Combustion | `09 00` → `0x06` | Minute | `0x05` on the two Z900 profiles only |
| Hybrid | `19 00` → `0x16` | Second | `0x15` on the two Hybrid meter IDs only |
| e-1 | `19 00` → `0x16` | Second | Disabled |

The **Dashboard Clock at Last Read** is a snapshot. **Dashboard Auto Sync Code** and **Dashboard Shift Lamp Code** show the meter's values. They do not enable clock sync in Home Assistant.

Rideology 2.12 sets both Hybrid logging codes to `1` in its clock routine. The integration preserves the original values, including when they differ. **Riding Log Rate Code** reports the high nibble of the last settings byte. Hybrid and e-1 also have a **Normal Riding Log Rate Code** in the low nibble. The effect of these codes on stream delivery still needs a capture with both notification channels.

The [manual clock test](../README.md#experimental-ble4-clock-test) requires an eligible ID on this connection and a fresh stream reporting zero wheel speed, neutral gear, closed throttle, zero engine RPM and, on the Hybrid, zero motor RPM. It rejects blank, incomplete and invalid clock blocks. It copies all non-clock payload bytes, sends at most one write per press and requests a separate readback. A change outside the clock fields produces `check_settings`. There is no automatic BLE4 clock sync.

## Ninja 7 Hybrid and Z7 Hybrid

Look for **Fuel Gauge Level** in Home Assistant. Connecting or refreshing snapshots sends `01 00`. In the primary `0x02` reply, `(packet[17] >> 2) & 7` gives the fuel level in bars from 0 to 6. A value of 7 means unavailable. Bits 0 and 1 of the same byte belong to the range reading. For example, byte `0x14` gives five bars.

| Channel | Frame | Readings |
| --- | --- | --- |
| Primary | `0x52` | Traction battery charge and health, pack voltage, minimum and maximum cell voltage, battery temperature and FET temperature |
| Primary | `0x03` | Coolant, instantaneous fuel reading and 12 V voltage |
| Primary | `0x23` | Inverter voltages and temperatures, e-boost amount and status, ready, drive and power limitation codes, instantaneous electric reading |
| Primary | `0x32` | 44 optional battery management system (BMS) bits |
| Primary | `0x35` | Hybrid and transmission modes, low mode switch and walk direction |
| Primary | `0x42` | 12 V voltage, electric range and average electric efficiency when available |
| Stream | `0x11` | Traction battery current, current for each inverter, actual and requested engine and motor torque, fuel injection quantity |
| Stream | `0x31` | Engine RPM, electric motor RPM, wheel speed, throttle, gear, lean angle and acceleration |

The [owner's battery capture in issue #1](https://github.com/Zen3515/homeassistant-kawasaki-rideology-ble/issues/1) gives 77% charge, 100% health and 56.535 V across the pack. The highest and lowest cell voltages are 4.020 V and 4.012 V. Battery temperatures range from 19°C to 20°C and both FET readings are 18°C. The separate 12 V reading comes from `0x03`, `0x24` or `0x42`. The latest valid voltage takes precedence. A missing voltage in another block leaves that reading intact. If the source stops reporting it, the reading clears. Coolant comes from `0x03`.

The integration requests `0x03` with `02 00` and `0x32` with `41 00`. BMS binary sensors are disabled by default. On means the received bit was set. Its diagnostic meaning and polarity still need validation. **Combined Range** adds available fuel and electric ranges from the same refresh. The integration listens for `0x23` and the optional stream without changing the logging rates.

The torque scale follows the app and the N·m unit is provisional. The instantaneous electric reading and fuel injection quantity have no confirmed units. A side-stand sensor needs paired stand-up and stand-down frames to verify the signal.

## Ninja e-1 and Z e-1

The e-1 shares the Hybrid service but uses different battery frames. Primary `0x11` reports the battery system in response to `0B 00`. Only the stream's `0x11` supplies currents and torque. The integration requests `31 01 00` or `31 01 01` only for slots flagged by the meter. Primary `0x62` identifies the slot and supplies state of charge, health, five temperature readings, cycle count and cell voltage extremes. Primary `0x42` supplies pack voltages and electric range. If a voltage or charge reading arrives early, the integration holds it until the meter confirms that slot in the same refresh. The two packs can reply in either order. When a pack disappears from the reported slots, its readings clear. If the battery system reply times out, both slots and the pack count become unknown. If only one pack's `0x62` reply times out, the other pack and independent current and voltage readings remain available.

## Local decoder

Python 3.10+ is sufficient. The decoder never connects to a motorcycle. Run these from the repository root. The Hybrid `0x52` example comes from the issue screenshot. The other hex examples are synthetic.

```sh
python3 tools/decode_ble4.py z900_2020 --hex 050713000020000000
python3 tools/decode_ble4.py ninja_z_7_hybrid --hex 520e004d6400dcd70fb40fac46454444
python3 tools/decode_ble4.py ninja_z_7_hybrid --hex 02120008e500007b000141000000000000140a00
python3 tools/decode_ble4.py ninja_z_7_hybrid --channel stream --hex 311200000c80fa241000fe804000000000007083
python3 tools/decode_ble4.py z900_2023 --csv readings.csv
python3 tools/decode_ble4.py ninja_z_7_hybrid --csv hybrid.csv --summary
```

Use `--channel stream` for a stream frame. CSV files need a `channel,hex` header, one notification per row. The channel can be `primary`, `stream` or the full notification UUID. Additional columns are ignored. The decoder prints each supported packet as JSON in the meter's units. Home Assistant applies unit conversion and combines readings across packets.

Use `--summary` to count all frames, including unknown IDs, by channel and last observed logging codes. A missing code appears as `null`. The summary omits packet contents and sensor values. Compare captures of equal duration to investigate which settings coincide with stream traffic.

```csv
channel,hex
primary,050713000020000000
stream,01120bb820000000000000000000000040000200
```

## Useful feedback

The session tests use simulated GATT replies. The screenshot verifies one Hybrid payload. Complete sessions on real motorcycles still need confirmation. For a missing reading, report the model year, meter part number if known, service and characteristic, the observed frame and the dashboard reading at the same time. For a connection failure, include the sequence of request and response IDs and any missing replies. Remove VIN, Bluetooth addresses, locations and phone content. Keep complete HCI logs private.
