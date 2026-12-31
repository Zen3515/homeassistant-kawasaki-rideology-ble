<img src="img/title.svg" alt="Kawasaki Rideology BLE" width="100%" />

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![License](https://img.shields.io/github/license/zen3515/homeassistant-kawasaki-rideology-ble.svg?style=for-the-badge&color=yellow)](LICENSE)
![GitHub all releases](https://img.shields.io/github/downloads/zen3515/homeassistant-kawasaki-rideology-ble/total?style=for-the-badge&logo=appveyor)

# Kawasaki Rideology BLE

A Home Assistant custom integration that connects to Kawasaki motorcycles over Rideology BLE to expose telemetry and status sensors.

## Demo

[![video preview](img/z500-demo-img.png)](https://youtube.com/shorts/_mNGgsVcCUY?feature=share)

https://github.com/user-attachments/assets/c89cda65-68b4-4e1a-b93b-2c30b7aaf9d6

Watch demo [Youtube](https://youtube.com/shorts/_mNGgsVcCUY?feature=share) [(mp4)](https://github.com/Zen3515/homeassistant-kawasaki-rideology-ble/raw/refs/heads/main/img/z500-demo.mp4)

## Installation

HACS:
1. Add this repository to HACS as a custom repository (Integration).
2. Install `Kawasaki Rideology BLE`.
3. Restart Home Assistant.

Manual:
1. Copy `custom_components/kawasaki` to `/config/custom_components/kawasaki`.
2. Restart Home Assistant.

## Building and publishing releases

The [Release workflow](https://github.com/Zen3515/homeassistant-kawasaki-rideology-ble/actions/workflows/release.yml) runs only when a push creates a new `v202x.M.P` tag, such as `v2026.12.1`. Branch pushes, tag updates and deletions skip the build. The workflow runs the standalone tests, checks the ZIP for every declared Home Assistant platform and tests the extracted integration with Home Assistant Core 2026.12.2. After those checks pass, it publishes `kawasaki.zip` and `kawasaki.zip.sha256` on GitHub. HACS reads the version from the packaged manifest, which uses the tag without its leading `v`.

Run `./build.sh` to package your working tree or `./build.sh v2026.12.1` to test and package a local tag. Both write `kawasaki.zip` in the repository root. Tagged builds use Git, Python 3.12+, jq, tar, zip and unzip.

## Configuration

You can add `Kawasaki Rideology BLE` from the Home Assistant UI.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=kawasaki)

Notes:
- Bluetooth must be enabled in Home Assistant.
- This integration can work with `bluetooth_proxy`; see [Bluetooth Proxy Integration](#bluetooth-proxy-integration).

## Model selection and telemetry

Existing entries keep their model and proxy. To change settings, go to **Settings → Devices & services → Kawasaki Rideology BLE** and choose **Reconfigure** on the entry.

| Model | Behavior |
| --- | --- |
| Z500 (ER500F) | Uses the tested [profile](custom_components/kawasaki/configs/z500_er500f_config.json). The bike supplies live scaling and capability flags. |
| Auto detect (BLE4 / BLE5) | Checks GATT services after connection. Reads the meter part number on BLE4 or capabilities on BLE5. |
| Z900 (2020, BLE4) | Experimental. Includes Sport, Road, Rain and Rider presets, power and KTRC. Kawasaki lists no KQS support for this profile. |
| Z900 (2023, BLE4) | Experimental. The separate E7FD0-0328 profile advertises KTRC only among the riding settings. |
| Ninja 7 Hybrid / Z7 Hybrid (BLE4) | Experimental. Includes fuel bars, 12 V, coolant, electric and combined range, walk mode, e-boost, traction battery and inverter readings. The optional stream adds currents, motor RPM, torque, lean angle and acceleration. See [Hybrid sensor coverage](docs/ble4.md#ninja-7-hybrid-and-z7-hybrid). |
| Ninja e-1 / Z e-1 (BLE4) | Experimental. Identifies each battery slot separately and reads charge, health, temperature, cycle count and cell voltage for reported packs. |
| Z650 / Ninja 650, Z650S, Versys 650, Eliminator (BLE4) | Experimental. Basic telemetry and service information. Some 650 meters also report KTRC. |
| Ninja ZX-4R, ZX-6R, 1000SX and 1100SX (BLE4) | Experimental. Basic telemetry and service information. The SX profiles also decode lean readings. |

For **Kawasaki-ZR900S**, use **Auto detect (BLE4 / BLE5)**. The recorded ZR900S session uses BLE5. The Z900 year labels above refer to specific BLE4 meters. For new entries the integration suggests Auto unless it recognizes a Z500 by name. Existing entries keep their selection.

BLE4 uses **read requests only by default**. Rideology 2.12 lists 52 meter IDs across these 14 profiles. The integration creates entities as readings arrive. It reads the dashboard units before converting distances and fuel economy. No Kawasaki account or API values are needed. See [testing and packet examples](docs/ble4.md) for exact meter IDs and the offline decoder.

Auto detection on BLE5 caches capabilities across restarts. The ZR900S capture confirms odometer, trips, fuel gauge, voltage and temperature decoding. Its `0x47` reply advertises riding mode, power, KTRC and KQS. Values require a `0x48` settings reply. RPM, speed, gear and lean angle require `0x4A` telemetry. Neither frame appeared in this capture. Once the bike has supplied usable telemetry, Auto can finish startup even if the general settings, vehicle settings or service reminder read times out. Auto mode also discovers tire pressure, suspension, IMU, ABS, brake, steering damper and cruise control readings when their data blocks arrive. Some diagnostic readings are raw codes. The Z500 has recorded startup and telemetry coverage. If a proxy drops the acknowledgement for the BLE5 extended log request (`0x45`), a usable reading from that log also completes the request. The new profiles still need complete on-bike testing.

On BLE5 the integration accepts the grouped capability replies seen on the ZR900S. Clock writes still require a direct capability reply. Meter validity flags can suppress individual readings while leaving neighboring values intact. Both protocols expose service dates, distances and notification codes when available. Service reminders are read-only. If the bike withdraws support for a riding setting or service reminder, Home Assistant marks the affected sensors unavailable until the bike reports them again.

### Refresh and connection health

Press **Refresh snapshot** on the device page to read the dashboard once. BLE4 requests vehicle information, settings and battery snapshots. BLE5 requests the vehicle snapshot (`0x41`). The button works with clock sync off. It does not change settings. A refresh can return partial data. If another request is in progress, wait for it to finish before pressing again.

**Snapshot refresh while streaming** optionally requests readings every 30 seconds, 1 minute or 5 minutes. It defaults to off. A missed snapshot clears readings from that block. On BLE4 this includes dashboard units, clock and riding settings. Readings that need unit conversion stay unknown until the dashboard reports its units again. Live values such as RPM and speed expire individually after 20 seconds by default, even while other readings keep arriving.

- **Connection health** shows `waiting` until telemetry arrives, `connected` while receiving readings, `recovering` after a failed probe and `disconnected` when offline. After 20 seconds without usable telemetry the integration requests a snapshot. Two unanswered probes trigger a reconnect. A manual refresh can count as a probe when one is due. Acknowledgements and empty packets do not reset the timer.
- **Last telemetry** shows when the most recent usable reading arrived. It updates at most every 30 seconds during continuous streaming and catches up when streaming pauses or the bike disconnects. It resets on integration reload.
- The device page shows the recognized BLE4 meter number or a model number and firmware revision when the bike supplies them through the Bluetooth Device Information Service.

### Sharing diagnostics

On the Kawasaki integration entry or device page, open the menu and select **Download diagnostics**. The Kawasaki section includes frame counts, missing optional replies, connection health and supported sensor names. It omits Bluetooth addresses, VINs, proxy names, meter identifiers, firmware strings, raw frames and sensor values. Review the file before posting it on GitHub. Home Assistant adds system and installed integration information to the download.

The **Clock sync status** diagnostic sensor holds the support flags and service information. If an automation reads these attributes from a telemetry sensor, point it at this diagnostic sensor instead. The integration no longer includes the VIN in entity attributes or frame logs.

## Clock synchronization

Clock sync is **off by default**. Home Assistant uses its configured local time zone. Check it before enabling clock sync. On both protocols, conflicting replies to a settings read stop the write. Conflicting replies during verification leave the result unverified.

| Clock sync mode | What happens |
| --- | --- |
| Off | Reads telemetry without issuing a clock write. |
| Manual (supported bikes) | Adds a **Sync clock** button. The live capability must permit a clock update. |
| On connection (supported bikes) | Checks the clock after startup and syncs if needed. The button remains available. |
| Experimental BLE4 clock test (manual only) | Adds **Test BLE4 clock sync** for a live, recognized Z900 or Ninja 7 / Z7 Hybrid meter. No automatic writes. |
| Experimental Z500 test (manual only) | Adds a **Test clock sync** button for the Z500 profile. No automatic clock writes. |

On BLE5, Rideology 2.12.0 checks the top two bits of byte 7 of the bike’s general settings capability response (`0x1A`). Only mode 0 enables its clock write. The captured Z500 reports mode 3 and returns blank settings. This explains why the app skips synchronization. Whether the meter firmware accepts a write is unknown.

The clock and shift lamp share the same `0x1B` settings packet. Normal BLE5 sync requires a direct mode 0 response advertising all six date and time fields and a complete, valid clock reading. The integration ignores exact duplicates of the preceding settings packet and skips the write if the clock is already current. A reply with extra fields or unexpected bits in the clock values cannot authorize a write. Otherwise it preserves the shift-lamp byte, sends at most one clock write and requests a separate readback. Verification requires a separate read reply with a fresh sequence number and a complete date and time within five seconds of Home Assistant's local time. A repeated write reply alone leaves the status `unverified`.

### Experimental BLE4 clock test

Only try this if you accept an unverified settings write. First record the dashboard time, units, shift lamp and logging settings. Park in neutral with the ignition on, engine and motor stopped, and throttle closed. Confirm the correct meter ID in **Clock sync status**. Select **Experimental BLE4 clock test (manual only)** in **Reconfigure** and press **Test BLE4 clock sync** once.

The test requires live identification and stationary stream data less than two seconds old. It reads the current settings, rechecks motion, changes the time and date in a copy and checks a separate readback. It preserves both logging rates where present. Check the dashboard and other settings afterward. See [BLE4 clock packets](docs/ble4.md#clock-and-logging-settings) for details.

### Experimental Z500 test

This is an unverified vehicle settings write. The captured meter returns `FF` in the shift-lamp byte. The test sends that byte back unchanged. Its effect on this firmware is unknown. Leave the feature off if you do not want to try this write.

1. Note the dashboard time and shift-lamp settings. Park in neutral with ignition on and the engine off.
2. Reconfigure the **Z500 (ER500F)** profile and select **Experimental Z500 test (manual only)**.
3. Close the throttle and wait for fresh zero RPM, zero speed and neutral gear. The test checks the unrounded readings. An incomplete motion update blocks the write until a valid stationary sample arrives. Press **Test clock sync** once.
4. Check the dashboard time and shift-lamp settings directly. Check the **Clock sync status** sensor before considering another attempt.

The override requires a complete, direct ER500F identity reply and the observed blank capability and settings layout. A partial identifier cannot enable the test. It checks stationary telemetry again after reading settings. It never runs on reconnect or from cached permissions.

### Clock sync status

| Status | Meaning |
| --- | --- |
| `verified` / `already_current` | A settings read matched Home Assistant time after the write / before any write. |
| `unsupported` / `no_capability` | The current session does not permit this operation. |
| `park_required` | Fresh stationary, engine-off, neutral telemetry is required. |
| `unknown_shift_lamp` / `unexpected_settings` / `read_failed` / `read_timeout` | The pre-write check failed. No clock write was sent. |
| `rejected` | The bike returned a negative settings result. |
| `unverified` | The integration could not confirm the change. Check the dashboard, especially if the meter returns blank settings. |
| `check_settings` | The BLE4 readback changed outside the clock fields. Check dashboard units, shift lamp and logging settings. |
| `check_shift_lamp` | The returned shift-lamp byte changed. Check the dashboard settings. |

## Bluetooth Proxy Integration

This integration was designed to work through Home Assistant `bluetooth_proxy`.

### Recommended: Home Assistant Mobile BLE Proxy App

For motorcycles that require PIN/passkey pairing, the recommended setup is now the Android app:
`https://github.com/Zen3515/homeassistant-mobile-ble-proxy`

This has been more stable in practice than the temporary custom ESPHome patch because Android handles the pairing dialog and keeps the bond for reconnects.

Recommended flow:

1. Install the `Home Assistant Mobile BLE Proxy` app on an Android phone that stays near the bike.
2. Pair the bike in Android and complete the system passkey dialog there.
3. Start the proxy in the app.
4. Add the app to Home Assistant through the ESPHome integration.
5. Then add/configure `Kawasaki Rideology BLE` normally in Home Assistant.

If you need screen-off scanning, configure the app's `Managed Target Devices` and lock-screen scanning options as described in that repository.

### Notes / Requirements
- The Android app above is the recommended way.
- The ESPHome patch below is kept as an older workaround if you still want dedicated ESP32 hardware.

- Using **Wi-Fi + BLE on the same device** may lead to BLE supervision timeouts and unstable connections (due to radio coexistence under load). For reliable operation, prefer:
  - **Ethernet-based ESP32** deployments, or
  - **ESP32-C5** on a **5 GHz-only** SSID, or
  - **`esp32_hosted`** as an alternative (experimental).

### Older Workaround: Patched ESPHome `bluetooth_proxy`

BLE devices that require passkey pairing are not fully supported by upstream ESPHome at the moment, so this repository previously relied on a temporary patched `bluetooth_proxy` component from:
`https://github.com/Zen3515/esphome/tree/z500_bluetooth_proxy_w_passcode`

- This patch is compatible with **ESPHome v2026.1.3** only.

This includes the following changes:

1. Target-specific behavior is hard-coded for the bike address `0xAABBCCDDEEFF` and passkey `833454`, so special logic applies only to that device.  
2. The connect flow now forces rebonding on every target connect request (removing the stored bond first), with a 2s reconnect cooldown after close to avoid immediate re-pair races.  
3. Unpair flow for the target is now safer: if unpairing is requested while connected, it disconnects first, then removes the bond after close (deferred unpair).  
4. During target sessions, the scanner is paused to reduce radio contention; on close, it restores scan behavior. Wi-Fi power save is also forced to `NONE` during the session and restored afterward (when Wi-Fi is enabled).  
5. Pairing/auth is automated for the target: it accepts security requests, auto-replies with the passkey, auto-confirms numeric comparison, and forces MITM encryption.  
6. “Connected” signaling was gated for the target so connection is exposed only when both GATT readiness and auth readiness are satisfied (more deterministic startup).  
7. Connection parameter handling was added for GAP update events; target params are relaxed to safer bounds (20–40 ms interval, >=8 s supervision timeout) when peer requests aggressive values.  
8. GATT auth level now uses MITM for target read/write/descriptor operations instead of always `NONE`.  
9. Writes to target handle `0x002C` are now serialized with in-flight tracking, queueing (limit 8), drain-on-complete, and queue reset on failure/disconnect.  
10. Observability was expanded: congestion events, notify forwarding failures, payload previews, disconnect activity timing, plus BLE core plumbing to forward `ESP_GAP_BLE_UPDATE_CONN_PARAMS_EVT` and `ESP_GAP_BLE_KEY_EVT`.  
11. Base BLE client now allows derived classes to skip default pre-/post-connect parameter settings; `BluetoothConnection` uses this to bypass default params for the target.  
12. Minor tracker coexistence tweak: coex preference is only flipped back when continuous scanning is actually enabled, matching your “scan paused while target connected” behavior.  


### Temporary ESPHome Setup (Passkey Support)

1. Clone the patched ESPHome repository branch:
   ```bash
   git clone --depth 1 --branch z500_bluetooth_proxy_w_passcode https://github.com/Zen3515/esphome.git
   ```
2. Edit the target Bluetooth MAC address and enter your passkey in `esphome/components/bluetooth_proxy/bluetooth_connection.cpp` and `esphome/components/bluetooth_proxy/bluetooth_proxy.cpp`.
3. In your ESPHome config directory, create `external_components/z500_patches`.
4. Copy `esphome/components/bluetooth_proxy` `esphome/components/esp32_ble` `esphome/components/esp32_ble_tracker` `esphome/components/esp32_ble_client` from the cloned repo into `external_components/z500_patches`.
5. Add this to your ESPHome node YAML:

```yaml
esp32:
  board: ...
  framework:
    # type: arduino
    type: esp-idf
    sdkconfig_options: # esp-idf specific flag
      CONFIG_BT_BLUEDROID_PINNED_TO_CORE_CHOICE: "0"
      CONFIG_BT_CTRL_PINNED_TO_CORE_CHOICE: "0"      # IDF 5.x
      CONFIG_BTDM_CTRL_PINNED_TO_CORE_CHOICE: "0"  # IDF 4.x
      CONFIG_ESP32_WIFI_TASK_CORE_ID: "1"

external_components:
  - source:
      type: local
      path: external_components/z500_patches/
    components:
      - bluetooth_proxy
      - esp32_ble
      - esp32_ble_tracker
      - esp32_ble_client

esp32_ble_tracker:
  scan_parameters:
    active: true

bluetooth_proxy:
  active: true
  connection_slots: 3

esp32_ble:
  io_capability: keyboard_only
  max_connections: 4
  connection_timeout:
    seconds: 30

```

This is a temporary workaround. When passkey pairing support is fully available upstream, this integration will be updated.

## How to Add Support for a New Bike Model

For each bike, Bluetooth should appear as `Kawasaki-XXXX`, where `XXXX` is the model identifier.

Try **Auto detect (BLE4 / BLE5)** first. The JSON generator below applies only to BLE5. For a bike that needs custom startup or explicit sensor overrides, create a model config file.
For example, for a Z500:
`custom_components/kawasaki/configs/z500_er500f_config.json`

This file defines:
- The startup sequence
- Telemetry capability flags and related configuration

If the bike has an IMU, configure it in this file.

The integration obtains the configuration directly from complete BLE notifications. The three inputs for the offline generator are `0x40` (information), `0x47` (tuning) and `0x1D` (common service). Use the full notification bytes including the header. The generator shares its layouts and telemetry mapping with the integration.

### Model Config Generation

After you obtain these three configs:
- `tuning_config`
- `common_service_config`
- `info_config`

Use `tools/make_ble5_config.py` to generate a starter model config:

```bash
python3 tools/make_ble5_config.py \
  --info-config 4020F640000511FC77D417FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF \
  --tuning-config 4716FC4700051260FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF \
  --common-service-config 1D0CFA1D00FFFFFFFFFFFFFFFFFFFF \
  --model "Kawasaki-ER500F" \
  --out z500_er500f_config.json
```

### Startup Frame and Profile

Start with the built-in BLE5 sequence. A different sequence may require a capture.

On Android, you can use the Bluetooth HCI log from Developer Options.  
Open the log in Wireshark, identify the frame ID/profile data, and update your model config.

### Final Tuning

There are several parameters you may need to tune, such as:
- `control_write_with_response`
- `debug_frames`
- `log_all_frames`
- `require_startup_responses`
- `startup_no_wait_frames`

Keep raw logging off during normal use. For `0x40`, `0x1A`, `0x1D` and `0x47`, startup waits for the actual capability data. Incomplete responses are retried up to five times at 500 ms intervals. A short ACK cannot complete a capability read.

### Tests

Run `python3 -m unittest discover -s tests` from the repository root. The BLE tests simulate notifications without connecting to a motorcycle. The coordinator and entity tests skip when Home Assistant Core is absent. To run the full suite, use Python 3.14 in a clean environment with the dependencies pinned in the [release workflow](.github/workflows/release.yml) and run the same command.

## Disclaimer

This integration is highly experimental. Interacting with vehicle systems can be risky and may cause accidents or damage.  
The main purpose of this repository is to access data for education and telemetry. It is **not** intended to modify vehicle behavior.

By using this integration, you acknowledge that it is provided "as is" and at your own risk. To the fullest extent permitted by applicable law, the developer and contributors disclaim all liability for any loss, damage, injury, or other consequences arising from the use or misuse of this code.

`Kawasaki` and the Kawasaki logo are trademarks of Kawasaki Motors, Ltd. (or its affiliates). This project is unofficial and is not affiliated with, authorized, sponsored, or endorsed by Kawasaki Motors, Ltd. All trademarks, service marks, and logos are the property of their respective owners.

## Support

If you have discovered a problem or want to request a feature, please open an issue.

Pull requests are welcome.
