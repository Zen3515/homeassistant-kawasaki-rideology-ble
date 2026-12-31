"""Rideology BLE4 sessions. Frame numbers overlap across channels and BLE5."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

CLOCK_BLE4_TEST = "ble4_test"
MODEL_EV = "ninja_z_e1"
MODEL_Z900 = "z900_2020"
MODEL_Z900_23 = "z900_2023"
MODEL_HYBRID = "ninja_z_7_hybrid"

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Profile:
    service: str
    notify: str
    stream: str
    control: str


ICE = Profile(
    "5d0994f1-26c6-4af0-9b30-a691d0f19ee1",
    "399aafb7-4ed7-4334-8a9b-4075d9160fe3",
    "160c5a35-ee8c-4141-87a3-a4632fa62b84",
    "40e288bd-b367-4c4a-a5f7-b4dff69f09e7",
)
EVHEV = Profile(
    "8c541dd9-7faa-4045-a1b9-749e25dd7114",
    "e138cf59-18d2-4ef9-9f0e-70efdb54163d",
    "c4612e9f-7db9-4b1e-acea-c972189d2c5e",
    "71260af2-5f9d-4f9e-9e0e-55a3ab0d23cf",
)
PROFILES = {p.service: p for p in (ICE, EVHEV)}
# Exact meter families from the Rideology 2.12 vehicle settings. The service
# alone cannot identify a meter, especially on the shared EV/HEV service.
_FAMILIES = {
    MODEL_Z900: (
        "Z900 (2020)",
        "E7FE0-0227 E7FE0-0228 E7FE0-0229 E7FE1-0227 E7FE2-0227 E7FE1-0228 E7FE1-0229",
    ),
    MODEL_Z900_23: ("Z900 (2023)", "E7FD0-0328"),
    MODEL_HYBRID: ("Ninja 7 Hybrid / Z7 Hybrid", "69CF0-0324 69CF0-0325"),
    "z650_ninja650_2020": (
        "Z650 / Ninja 650 (2020)",
        "9AE60-0237 9AE60-0238 9AE60-0239 9AE61-0237 9AE62-0237 9AE61-0238 9AE61-0239",
    ),
    "z650_ninja650_2023": (
        "Z650 / Ninja 650 (2023)",
        "9AE61-0310 9AE61-0311 9AE61-0312",
    ),
    "versys650": (
        "Versys 650",
        "9F6D0-0297 9F6D0-0298 9F6D1-0297 9F6D2-0297 9F6D1-0298",
    ),
    "eliminator": ("Eliminator", "A6EA0-0326 A6EA0-0327 A6EA0-0353 A6EA0-0390"),
    "z650s": ("Z650S", "9AE80-0430 9AE80-0431 9AE80-0432"),
    "ninja650_2027": ("Ninja 650 (2027)", "9AE81-0430 9AE81-0431"),
    "ninja_zx4r": ("Ninja ZX-4R", "AA660-0347 AA660-0348 AA660-0349"),
    "ninja_zx6r": ("Ninja ZX-6R", "EEFD0-0355 EEFD0-0356 EEFD0-0357 EEFD0-0358"),
    "ninja_1000sx": (
        "Ninja 1000SX",
        "89EF0-0240 89EF0-0241 89EF0-0242 89EF1-0240 89EF2-0240 89EF1-0241 89EF1-0242",
    ),
    "ninja_1100sx": ("Ninja 1100SX", "89F60-0391 89F60-0392 89F60-0393"),
    MODEL_EV: ("Ninja e-1 / Z e-1", "69870-0354"),
}
MODEL_NAMES = {key: f"{name} (BLE4)" for key, (name, _) in _FAMILIES.items()}
METERS = {key: frozenset(ids.split()) for key, (_, ids) in _FAMILIES.items()}
MODEL_PROFILES = {k: EVHEV if k in (MODEL_EV, MODEL_HYBRID) else ICE for k in METERS}
CLOCK_MODELS = frozenset({MODEL_Z900, MODEL_Z900_23, MODEL_HYBRID})
LEAN_MODELS = frozenset({"ninja_1000sx", "ninja_1100sx"})

# Request -> expected notification on the primary characteristic. No clock,
# riding settings, pairing reset, trip reset, or service writes.
IDENTIFY = bytes.fromhex("0700")
INFO = bytes.fromhex("0100")
STATUS = bytes.fromhex("0800")
SETTINGS = bytes.fromhex("0600")
BATTERY = bytes.fromhex("310100")
EMC = bytes.fromhex("2100")
SNAPSHOT = bytes.fromhex("0200")
ICE_GENERAL = bytes.fromhex("0900")
EV_GENERAL = bytes.fromhex("1900")
BATTERY_FLAGS = bytes.fromhex("4100")
EV_SYSTEM = bytes.fromhex("0b00")
EV_SECOND = bytes.fromhex("310101")
ICE_READS = {
    ICE_GENERAL: 0x06,
    INFO: 0x02,
    SETTINGS: 0x05,
    STATUS: 0x04,
    SNAPSHOT: 0x03,
}
HEV_READS = {
    EV_GENERAL: 0x16,
    INFO: 0x02,
    SETTINGS: 0x35,
    SNAPSHOT: 0x03,
    STATUS: 0x24,
    BATTERY: 0x52,
    BATTERY_FLAGS: 0x32,
    EMC: 0x42,
}


EV_READS = {
    EV_GENERAL: 0x16,
    INFO: 0x02,
    SETTINGS: 0x35,
    STATUS: 0x24,
    EV_SYSTEM: 0x11,
    EMC: 0x42,
    BATTERY: 0x62,
    EV_SECOND: 0x62,
}


# Primary EV 0x11 reports pack presence. On the stream it carries drive data.
SNAPSHOT_REPLIES = frozenset({0x02, 0x03, 0x04, 0x12, 0x24, 0x42, 0x52, 0x62})
TELEMETRY_FRAMES = SNAPSHOT_REPLIES | {0x01, 0x11, 0x23, 0x31}


def _u16(packet: bytes, pos: int) -> int:
    return (packet[pos] << 8) | packet[pos + 1]


def _z900_settings(data: bytes, model: str) -> dict:
    """0x05 contains the selected preset plus the customizable Rider values."""
    traction = data[2] >> 4
    fields = {}
    if model == MODEL_Z900 and len(data) >= 6:
        mode = (data[5] >> 3) & 7
        power = data[2] & 15
        fields["riding_mode"] = {1: "Sport", 2: "Road", 3: "Rain", 4: "Rider"}.get(mode)
        # Rideology substitutes the preset values. Only Rider uses both nibbles as-is.
        if mode in (1, 2, 3):
            traction = mode + 1
            power = 3 if mode == 3 else 1
        elif mode != 4:
            return {}
        fields["power_mode"] = {1: "Full", 3: "Low"}.get(power)
    # Neither Z900 BLE4 profile advertises KQS.
    fields["ktrc"] = {1: "Off", 2: "1", 3: "2", 4: "3"}.get(traction)
    return fields


def _temperature(raw: int) -> int | None:
    return raw - 50 if raw <= 250 else None


def _electric_stream(p: bytes, ev: bool) -> dict:
    """High-rate HEV frames. Primary 0x11 describes the EV battery system."""
    # An all-ones payload would otherwise produce plausible signed values of -1.
    if len(p) < 20 or p[2:20] == b"\xff" * 18:
        return {}
    if p[0] == 0x11:
        pack = _u16(p, 2)
        current_1 = int.from_bytes(p[6:8], "big", signed=True)
        # The second inverter reports whole amps in just one signed byte.
        current_2 = int.from_bytes(p[8:9], "big", signed=True)
        actual = int.from_bytes(p[10:12], "big", signed=True)
        requested = int.from_bytes(p[12:14], "big", signed=True)
        fields = {
            "traction_battery_current": (pack - 6000) / 10 if pack <= 12000 else None,
            "inverter_1_current": current_1 / 10
            if -5000 <= current_1 <= 5000
            else None,
            "inverter_2_current": current_2 if current_2 <= 125 else None,
            "motor_torque_actual": actual / 10 if -512 <= actual <= 511 else None,
            "motor_torque_request": requested / 10
            if -512 <= requested <= 511
            else None,
        }
        if ev:
            fields["ev_1_current"] = fields.pop("traction_battery_current")
            pack2 = _u16(p, 4)
            fields["ev_2_current"] = (pack2 - 6000) / 10 if pack2 <= 12000 else None
            del fields["inverter_2_current"]
        else:
            for key, index in (
                ("engine_torque_actual", 14),
                ("engine_torque_request", 16),
            ):
                torque = int.from_bytes(p[index : index + 2], "big", signed=True)
                fields[key] = torque / 10 if -500 <= torque <= 3000 else None
            injection = _u16(p, 18)
            fields["fuel_injection_quantity"] = (
                injection / 10000 if injection < 65535 else None
            )
        return fields
    if p[0] == 0x31:
        rpm = _u16(p, 4)
        motor = int.from_bytes(p[6:8], "big", signed=True)
        # Rideology rounds speeds to the nearest km/h, rounding ties up.
        wheel = _u16(p, 8)
        lean = _u16(p, 10) & 0x3FF
        # Acceleration ends at the high bit of the gear byte.
        accel = (p[18] << 1) | (p[19] >> 7)
        gear = p[19] & 15
        fields = {
            "rpm": rpm if rpm <= 20000 else None,
            "motor_rpm": motor if -25000 <= motor <= 25000 else None,
            "wheel_kph": (wheel * 400 + 16384) // 32768 if wheel <= 32765 else None,
            "lean_deg": lean * 200 // 1024 - 100 if lean <= 1021 else None,
            "accel_g": (accel - 200) / 100 if accel <= 400 else None,
            "gear": gear if gear <= 6 else None,
            "throttle": p[12] * 100 / 128 if p[12] <= 128 else None,
        }
        if ev:
            for key in ("rpm", "lean_deg", "accel_g"):
                del fields[key]
        return fields
    return {}


# HEV 0x32. Names describe raw, set bits only. Keep these diagnostics opt-in.
BATTERY_BITS = {
    2: ("pre_discharge_fet", "charge_fet", "discharge_fet", "precharge"),
    3: (
        "overdischarge",
        "current_sensor_failure",
        "cell_voltage_sensor_failure",
        "thermistor_ground_fault",
        "thermistor_open_fault",
        "pre_discharge_fault",
        "discharge_current_fault_1",
        "discharge_current_fault_2",
    ),
    4: (
        "discharge_current_fault_3",
        None,
        "discharge_overtemperature",
        "fet_overtemperature",
        "discharge_undertemperature",
        "overcharge",
        "charge_current_fault",
        "charge_overtemperature",
    ),
    5: (
        "charge_undertemperature",
        "charge_fet_off_failure",
        "overdischarge_2",
        "discharge_fet_off_failure",
        "pre_discharge_fault_2",
        "charge_short_circuit",
        "discharge_short_circuit",
        None,
    ),
    6: (
        "fuse_blown",
        "overcharge_protection",
        "cell_balance_fault",
        "high_soc",
        "low_soc",
        None,
        "adc_error",
        "hardware_error",
    ),
    7: (
        None,
        None,
        None,
        "high_cell_voltage",
        "low_cell_voltage",
        "high_charge_current",
        "high_discharge_current_1",
        "high_discharge_current_2",
    ),
    # The app repeats a byte-7 bit for one byte-8 signal. Leave that signal out.
    8: (
        "high_discharge_current_3",
        None,
        "high_temperature",
        "high_fet_temperature",
        None,
        "low_discharge_temperature",
        "ecu_undervoltage_shutdown",
        "can_failure",
    ),
}
BATTERY_FLAGS_BY_KEY = {
    f"bms_{name}": (index, 128 >> bit)
    for index, names in BATTERY_BITS.items()
    for bit, name in enumerate(names)
    if name
}


def _ev_pack(p: bytes) -> dict:
    if len(p) < 20 or p[2] not in (0, 1):
        return {}
    prefix = f"ev_{p[2] + 1}_"
    fields = {
        "soc": p[3] if p[3] <= 100 else None,
        "soh": p[4] if p[4] <= 100 else None,
    }
    cycles = _u16(p, 14)
    fields["cycles"] = cycles if cycles <= 65533 else None
    for key, offset in (("cell_voltage_max", 16), ("cell_voltage_min", 18)):
        mv = _u16(p, offset)
        fields[key] = mv / 1000 if mv <= 5000 else None
    # An empty pack block is all ones except for the slot. Preserve signed
    # -1 degree readings when the rest of the block contains real data.
    empty = p[3:20] == b"\xff" * 17
    for i in range(5):
        raw = int.from_bytes(p[5 + i : 6 + i], "big", signed=True)
        fields[f"temperature_{i + 1}"] = raw if not empty and raw <= 125 else None
    return {prefix + k: v for k, v in fields.items()}


def _electric_data(p: bytes, ev: bool) -> dict:
    """HEV readings from the primary notification characteristic."""
    if ev and p[0] == 0x62:
        return _ev_pack(p)
    if ev and p[0] == 0x11 and len(p) >= 11 and p[2] != 255:
        return {"ev_packs_in_use": p[2] & 15 if (p[2] & 15) <= 2 else None}
    if not ev and p[0] == 0x32 and len(p) >= 9:
        # Bit 0 of byte 5 marks an unavailable block.
        invalid = bool(p[5] & 1)
        return {
            key: None if invalid else bool(p[index] & mask)
            for key, (index, mask) in BATTERY_FLAGS_BY_KEY.items()
        }
    if not ev and p[0] == 0x52 and len(p) >= 16:
        pack = _u16(p, 6)
        cell_max = _u16(p, 8)
        cell_min = _u16(p, 10)
        return {
            "traction_battery_soc": p[3] if p[3] <= 100 else None,
            "traction_battery_soh": p[4] if p[4] <= 100 else None,
            "traction_battery_voltage": pack / 1000 if pack <= 65533 else None,
            "traction_battery_cell_voltage_max": cell_max / 1000
            if cell_max <= 5000
            else None,
            "traction_battery_cell_voltage_min": cell_min / 1000
            if cell_min <= 5000
            else None,
            "traction_battery_temperature_max": _temperature(p[12]),
            "traction_battery_temperature_min": _temperature(p[13]),
            "traction_battery_fet_temperature_max": _temperature(p[14]),
            "traction_battery_fet_temperature_min": _temperature(p[15]),
        }
    if p[0] == 0x23 and len(p) >= 18:
        dc_1 = _u16(p, 8)
        dc_2 = _u16(p, 10)
        consumption = _u16(p, 2) & 0x7FF
        fields = {
            "instant_electric_consumption": consumption / 10
            if 10 <= consumption <= 999
            else None,
            "drive_ready_status": p[16] >> 6 if p[16] != 255 else None,
            "motor_drive": (p[16] >> 5) & 1 if p[16] != 255 else None,
            "power_limited": p[16] & 1 if p[16] != 255 else None,
            "inverter_1_dc_voltage": dc_1 / 100 if dc_1 <= 10000 else None,
            "inverter_2_dc_voltage": dc_2 / 100 if dc_2 <= 10000 else None,
            "inverter_coil_temperature": _temperature(p[12]),
            "inverter_capacitor_temperature": _temperature(p[13]),
            "inverter_mosfet_temperature": _temperature(p[14]),
        }
        if ev:
            del fields["inverter_2_dc_voltage"]
        else:
            fields["e_boost_quantity"] = p[15] if p[15] <= 100 else None
            fields["e_boost_status"] = (p[16] >> 1) & 3 if p[16] != 255 else None
        return fields
    if p[0] == 0x42 and len(p) >= 13:
        distance = _u16(p, 11) & 0x3FF
        mileage = _u16(p, 9) & 0x7FF
        fields = {
            "meter_battery12V": p[2] / 10 if p[2] <= 200 else None,
            "electric_range": distance if distance <= 999 else None,
            "electric_efficiency": mileage / 10 if 10 <= mileage <= 999 else None,
        }
        if ev:
            for slot, index in ((1, 3), (2, 5)):
                voltage = _u16(p, index)
                fields[f"ev_{slot}_voltage"] = (
                    voltage / 1000 if 0 < voltage <= 65533 else None
                )
        return fields
    if p[0] == 0x24 and len(p) >= 7:
        return {"meter_battery12V": p[6] / 10 if p[6] <= 200 else None}
    if p[0] == 0x35 and len(p) >= 4:
        fields = {
            "walk_status": {1: "Off", 2: "Forward", 3: "Reverse"}.get(p[3] >> 6)
            if p[3] != 255
            else None,
            "low_mode_switch": p[2] & 3 if p[2] != 255 else None,
            "hybrid_mode": {
                1: "HEV Road",
                2: "HEV Range",
                3: "EV",
                4: "EV Low",
                5: "Warm up",
                6: "Walk",
                7: "Road",
                8: "Eco",
            }.get((p[2] >> 2) & 15),
        }
        if not ev:
            fields["transmission_mode"] = {1: "AT", 2: "MT"}.get(p[2] >> 6)
        return fields
    return {}


def _settings(p: bytes, electric: bool) -> dict:
    """Decode one complete general settings block including both logging rates."""
    if len(p) != (12 if electric else 11) or all(x == 255 for x in p[2:]):
        return {}
    units = p[9 if electric else 8]
    rates = p[-1]
    shift_lamp = p[-2] & 127
    out = {
        "meter_auto_sync_code": p[2] >> 6 if p[2] != 255 else None,
        "meter_shift_lamp_code": shift_lamp if shift_lamp != 127 else None,
        "dashboard_distance_unit": ("mi" if units & (32 if electric else 16) else "km")
        if units != 255
        else None,
        "dashboard_temperature_unit": ("°F" if units & (4 if electric else 2) else "°C")
        if units != 255
        else None,
        "dashboard_mileage_unit": ("km/L", "L/100 km", "mpg US", "mpg UK")[
            (units >> (3 if electric else 2)) & 3
        ]
        if units != 255
        else None,
        "logging_rate": rates >> 4 if rates >> 4 != 15 else None,
        "meter_time": None,
    }
    if electric:
        out["electric_mileage_unit"] = (
            ("km/kWh", "kWh/100 km", "mi/kWh", "kWh/100 mi")[units >> 6]
            if units != 255
            else None
        )
        out["normal_logging_rate"] = rates & 15 if rates & 15 != 15 else None
    try:
        when = datetime(
            2000 + (p[5] & 127),
            p[4] & 15,
            p[3] & (63 if electric else 31),
            p[6] & 31,
            p[7] & 63,
            p[8] & 63 if electric else 0,
        )
        if p[5] & 127 != 127:
            out["meter_time"] = when.isoformat(
                timespec="seconds" if electric else "minutes"
            )
    except ValueError:
        pass
    return out


def _service(p: bytes, model: str) -> dict:
    fields = {}
    for key, start in (
        ("kawasaki_service", 2),
        ("oil_change", 8),
        ("rider_setting", 12),
    ):
        if (
            start == 8
            and model in (MODEL_EV, "eliminator")
            or start == 12
            and model == "eliminator"
        ):
            continue
        notify = p[start] >> 5 & 3
        fields[key + "_notify"] = notify if notify != 3 else None
        enabled = notify not in (1, 3)
        if start != 12:
            year = p[start + 2] & 127
            value = None
            if enabled and year != 127:
                try:
                    value = date(
                        2000 + year, p[start + 1] & 15, p[start] & 31
                    ).isoformat()
                except ValueError:
                    pass
            fields[key + "_date"] = value
        if start == 2:
            distance = ((p[5] & 15) << 16) | _u16(p, 6)
            fields[key + "_distance"] = (
                distance if enabled and distance != 0xFFFFF else None
            )
        else:
            raw = p[11 if start == 8 else 13]
            fields[key + "_distance"] = raw * 50 if enabled and raw != 255 else None
    return fields


def parse_telemetry(model: str, p: bytes, *, stream: bool) -> dict:
    """Decode a complete notification using its model and characteristic."""
    if model not in MODEL_PROFILES or len(p) < 3 or len(p) != p[1] + 2:
        return {}
    electric = MODEL_PROFILES[model] == EVHEV
    if not stream:
        if p[0] == (0x16 if electric else 0x06):
            return _settings(p, electric)
        if p[0] == 7 and len(p) >= 14:
            return _service(p, model)
    if electric:
        if stream:
            return _electric_stream(p, model == MODEL_EV)
        if fields := _electric_data(p, model == MODEL_EV):
            return fields
    if stream:
        if p[0] != 1 or len(p) < 19:
            return {}
        rpm = _u16(p, 2)
        speed = _u16(p, 4) & 0x7FFF
        gear = p[18] & 7
        fields = {
            "rpm": rpm if rpm != 0xFFFF else None,
            "wheel_kph": speed * 400 // 32768 if speed != 0x7FFF else None,
            "gear": gear if gear < 7 else None,
            "throttle": p[16] * 100 // 128 if p[16] <= 128 else None,
        }
        if model in LEAN_MODELS:
            lean = _u16(p, 8) & 1023
            accel = _u16(p, 6) & 511
            fields["lean_deg"] = lean * 200 // 1024 - 100 if lean <= 1021 else None
            fields["accel_g"] = (accel - 200) / 100 if accel <= 400 else None
        if len(p) >= 20 and p[19] != 255:
            fields["abs_front_status"] = (p[19] >> 1) & 1
            fields["abs_rear_status"] = p[19] & 1
        return fields
    # Rideology registers both 0x02 and 0x12 for ICE vehicle information.
    if (p[0] == 0x02 or (p[0] == 0x12 and not electric)) and len(p) >= 18:
        odometer = ((p[2] & 15) << 16) | _u16(p, 3)
        trip_a = ((p[5] & 1) << 16) | _u16(p, 6)
        trip_b = ((p[8] & 1) << 16) | _u16(p, 9)
        gauge = (p[17] >> 2) & 7
        fields = {
            "odometer": odometer if odometer != 0xFFFFF else None,
            "tripA": trip_a / 10 if trip_a != 0x1FFFF else None,
            "tripB": trip_b / 10 if trip_b != 0x1FFFF else None,
            "fuel_gauge": gauge if gauge < 7 else None,
        }
        if model == MODEL_EV:
            del fields["fuel_gauge"]
        else:
            mileage = _u16(p, 11) & 4095
            fields["average_fuel_mileage"] = mileage / 10 if mileage <= 2800 else None
        if not electric and model != "eliminator":
            total = _u16(p, 15) & 8191
            fields["total_time"] = total if total != 8191 else None
            if len(p) >= 20:
                fields["average_speed"] = p[19] if p[19] != 255 else None
        if model in LEAN_MODELS:
            for side, raw in (("left", p[13] & 127), ("right", p[14] & 127)):
                fields["max_lean_" + side] = raw if raw != 127 else None
        if len(p) >= 19 and model != MODEL_EV:
            distance = _u16(p, 17) & 0x3FF
            fields["range"] = distance if distance <= 999 else None
        return fields
    if p[0] == 0x03 and len(p) >= 14 and model != MODEL_EV:
        instant = _u16(p, 2) & 4095
        temp = _u16(p, 7) & 0x3FF
        return {
            "instant_fuel_consumption": instant / 10 if instant <= 999 else None,
            "water_temperature": temp * 0.5 if temp != 1023 else None,
            "meter_battery12V": p[11] / 10 if p[11] <= 200 else None,
        }
    if p[0] == 0x04 and len(p) >= 7 and not electric:
        fields = {"meter_battery12V": p[6] / 10 if p[6] <= 200 else None}
        if not p[4] & 8:
            speed = _u16(p, 2) & 32767
            fields.update(
                wheel_kph=speed * 400 // 32768 if speed != 32767 else None,
                gear=p[4] & 7 if p[4] & 7 < 7 else None,
                throttle=p[5] * 100 // 128 if p[5] <= 128 else None,
            )
        return fields
    if p[0] == 0x05 and len(p) >= 6:
        if model in (MODEL_Z900, MODEL_Z900_23):
            return _z900_settings(p, model)
        if model in ("z650_ninja650_2023", "versys650", "z650s", "ninja650_2027"):
            return {"ktrc": {1: "Off", 2: "1", 3: "2"}.get(p[2] >> 4)}
    return {}


# Only these readings depend on the unit flags in the general settings block.
# Stream speeds and battery temperatures have independent encodings.
_SNAPSHOT_UNITS = {
    **dict.fromkeys(
        (
            "odometer",
            "tripA",
            "tripB",
            "average_speed",
            "range",
            "kawasaki_service_distance",
            "oil_change_distance",
            "rider_setting_distance",
        ),
        "dashboard_distance_unit",
    ),
    "water_temperature": "dashboard_temperature_unit",
    "average_fuel_mileage": "dashboard_mileage_unit",
    "instant_fuel_consumption": "dashboard_mileage_unit",
    "electric_efficiency": "electric_mileage_unit",
}
_DEFERRED_TELEMETRY = _SNAPSHOT_UNITS.keys() - {
    "kawasaki_service_distance",
    "oil_change_distance",
    "rider_setting_distance",
}


def _released_readings(fields: dict) -> set[str]:
    """Exclude unit settings and service reminders from delayed telemetry."""
    return {key for key in _DEFERRED_TELEMETRY if fields.get(key) is not None}


def carries_telemetry(frame_id: int, fields: dict) -> bool:
    """Settings only carry telemetry when they release a usable pending reading."""
    return frame_id in TELEMETRY_FRAMES or (
        frame_id in (0x06, 0x16) and bool(_released_readings(fields))
    )


class Ble4Session:
    """Handle only BLE4 requests, replies and live telemetry for one connection."""

    def __init__(
        self,
        profile: Profile,
        model: str | None,
        timeout: float = 1.0,
        *,
        clock_test: bool = False,
        on_frame: Callable[[int, dict, bytes], None] | None = None,
    ):
        if model is not None and MODEL_PROFILES.get(model) != profile:
            raise ValueError("BLE4 model and service do not match")
        self.profile = profile
        self.model = None
        self._selected = model
        self.clock_test = clock_test
        self._on_frame = on_frame
        self.timeout = timeout
        self.meter_id: str | None = None
        self._detected: str | None = None
        self._meter_rejected = False
        self.received_data = False
        self._expected: int | None = None
        self._ready = asyncio.Event()
        self._reads = HEV_READS if profile == EVHEV else ICE_READS
        self._reply: bytes | None = None
        self._settings_conflict = False
        self._clock_packet: bytes | None = None
        self._parked_at = 0.0
        self._packs: set[int] = set()
        # Remember the source of each published reading so a lost reply only
        # invalidates measurements from that block and slot.
        self._pack_fields: tuple[dict[str, int], dict[str, int]] = ({}, {})
        # Only active until this refresh's pack presence reply or its timeout.
        self._pending_packs: (
            dict[tuple[int, int], dict[str, float | int | None]] | None
        ) = None
        self._expected_pack: int | None = None
        self._units: dict = {}
        self._pending_readings: dict[str, float | int] = {}
        self._snapshot_sources: dict[str, int] = {}
        # A proxy can deliver several blocks together before their individual
        # reads. Track replies by block and pack, and usable readings by name.
        self._cycle_replies: set[tuple[int, int | None]] = set()
        self._fresh_snapshot_fields: set[str] = set()
        self._fuel_range: float | None = None
        self._electric_range: int | None = None

    def resolve(self, service: Any) -> tuple[Any, list[Any]]:
        """Require the matching service and primary characteristic. Stream is optional."""
        control = service.get_characteristic(self.profile.control)
        primary = service.get_characteristic(self.profile.notify)
        stream = service.get_characteristic(self.profile.stream)
        if control is None or primary is None:
            raise RuntimeError(
                "Incomplete BLE4 service, missing control or notification characteristic"
            )
        return control, [primary] if stream is None else [primary, stream]

    @property
    def meter_rejected(self) -> bool:
        """Whether this connection reported an invalid or conflicting meter."""
        return self._meter_rejected

    def allows(self, request: bytes) -> bool:
        return not self._meter_rejected and (
            request == IDENTIFY or (self.model is not None and request in self._reads)
        )

    def cancel_pending(self) -> None:
        """Revoke a pending clock write and wake a reader during disconnect."""
        self._clock_packet = None
        self._parked_at = 0.0
        self._reply = None
        self._ready.set()

    def consume_clock_write(self, request: bytes) -> bool:
        """Only the exact one-shot packet armed by sync_clock can pass."""
        if (
            not self.clock_test
            or request is not self._clock_packet
            or not self._parked()
        ):
            return False
        self._clock_packet = None
        return True

    def _parked(self) -> bool:
        return bool(
            self._parked_at
            and time.monotonic() - self._parked_at < 2
            and not self._meter_rejected
            and self.model in CLOCK_MODELS
            and self.model == self._detected
            and self.meter_id
        )

    def _track_motion(self, stream: bool, p: bytes, fields: dict) -> None:
        hybrid = self.model == MODEL_HYBRID
        if stream and p[0] == (0x31 if hybrid else 1):
            # Use unrounded wheel speed. Even a sub-km/h frame revokes permission.
            stopped = (
                bool(fields)
                and _u16(p, 8 if hybrid else 4) == 0
                and p[12 if hybrid else 16] == 0
                and all(fields.get(key) == 0 for key in ("gear", "rpm", "throttle"))
            )
            if hybrid:
                stopped = stopped and fields.get("motor_rpm") == 0
            self._parked_at = time.monotonic() if stopped else 0.0
        elif not stream and p[0] == (0x24 if hybrid else 4):
            if len(p) < 7 or _u16(p, 2) or p[4] & (31 if hybrid else 15) or p[5]:
                self._parked_at = 0.0

    def _normalize(self, fields: dict) -> None:
        """Use meter units for BLE4 snapshots. Stream wheel speeds are always km/h."""
        for key, setting in _SNAPSHOT_UNITS.items():
            if key not in fields:
                continue
            value = fields[key]
            if value is None:
                self._pending_readings.pop(key, None)
                continue
            unit = self._units.get(setting)
            if unit is None:
                # Hold at most one raw sample per field until the units arrive.
                self._pending_readings[key] = value
                fields[key] = None
            elif unit == "mi":
                fields[key] = round(value * 1.609344, 3)
            elif unit == "°F":
                fields[key] = round((value - 32) / 1.8, 2)
            elif unit in ("L/100 km", "kWh/100 km", "kWh/100 mi"):
                fields[key] = (
                    round((160.9344 if unit == "kWh/100 mi" else 100) / value, 3)
                    if value
                    else None
                )
            elif unit in ("mpg US", "mpg UK", "mi/kWh"):
                liters = {"mpg US": 3.785411784, "mpg UK": 4.54609, "mi/kWh": 1}[unit]
                fields[key] = round(value * 1.609344 / liters, 3)
        if self.model == MODEL_HYBRID:
            if "range" in fields:
                self._fuel_range = fields["range"]
            if "electric_range" in fields:
                self._electric_range = fields["electric_range"]
            if "range" in fields or "electric_range" in fields:
                fields["combined_range"] = (
                    self._fuel_range + self._electric_range
                    if self._fuel_range is not None and self._electric_range is not None
                    else None
                )

    def _update_ev_packs(self, p: bytes, stream: bool, fields: dict) -> None:
        """A slot removed between refreshes must not keep its last measurements."""
        if not stream and p[0] == 0x11:
            if fields.get("ev_packs_in_use") is None or p[4] == 255:
                self._packs.clear()
                fields["ev_packs_in_use"] = None
            else:
                self._packs = {i for i in (0, 1) if p[4] & (128 >> i)}
                self._cycle_replies.add((0x11, None))
            for slot, keys in enumerate(self._pack_fields):
                if slot not in self._packs:
                    self._fresh_snapshot_fields.difference_update(keys)
                    fields.update(dict.fromkeys(keys))
                    keys.clear()
            # Release only snapshots from this cycle for confirmed slots.
            pending, self._pending_packs = self._pending_packs, None
            if not pending:
                return
            for (block, slot), readings in pending.items():
                if slot not in self._packs:
                    continue
                fields.update(readings)
                self._pack_fields[slot].update(dict.fromkeys(readings, block))
                if block == 0x62:
                    self._cycle_replies.add((block, slot))
                self._fresh_snapshot_fields.update(
                    key for key, value in readings.items() if value is not None
                )
        elif (stream and p[0] == 0x11) or (not stream and p[0] in (0x42, 0x62)):
            for key in tuple(fields):
                if key.startswith(("ev_1_", "ev_2_")):
                    slot = int(key[3]) - 1
                    if slot in self._packs:
                        self._pack_fields[slot][key] = p[0]
                    else:
                        # Never buffer live currents or data for a removed pack.
                        if not stream and self._pending_packs is not None:
                            readings = self._pending_packs.setdefault((p[0], slot), {})
                            readings[key] = fields[key]
                        del fields[key]

    def _expire_ev_reply(self, request: bytes, reply: int) -> None:
        """Clear stale pack data on timeout without reporting a live notification."""
        fields = {}
        if request == EV_SYSTEM:
            self._packs.clear()
            self._pending_packs = None
            fields["ev_packs_in_use"] = None
        for slot, sources in enumerate(self._pack_fields):
            if reply == 0x62 and request[2] != slot:
                continue
            for key, frame in list(sources.items()):
                if request == EV_SYSTEM or frame == reply:
                    fields[key] = None
                    del sources[key]
        if fields and self._on_frame:
            self._on_frame(reply, fields, b"")

    def _expire_snapshot(self, reply: int) -> None:
        """Expire a missed block without erasing readings supplied by another source."""
        if reply in (0x06, 0x16):
            self._units.clear()
        expired = {
            key: None
            for key, source in self._snapshot_sources.items()
            if source == reply
        }
        for key in expired:
            del self._snapshot_sources[key]
            self._pending_readings.pop(key, None)
        if self.model == MODEL_HYBRID and (
            "range" in expired or "electric_range" in expired
        ):
            if reply == 0x02:
                self._fuel_range = None
            else:
                self._electric_range = None
            expired["combined_range"] = None
        if expired and self._on_frame:
            self._on_frame(reply, expired, b"")

    def receive(self, source: str, p: bytes) -> dict:
        """Publish decoded readings and retain the synchronous parser interface."""
        fields = self._decode(source, p)
        if fields and self._on_frame:
            self._on_frame(p[0], fields, p)
        return fields

    def _decode(self, source: str, p: bytes) -> dict:
        if source not in (self.profile.notify, self.profile.stream):
            return {}
        if (
            source == self.profile.notify
            and self._expected in (0x06, 0x16)
            and p
            and p[0] == self._expected
            and self._reply is not None
            and p != self._reply
        ):
            # BLE4 has no sequence number to disambiguate two settings replies.
            self._settings_conflict = True
        if len(p) < 3 or len(p) != p[1] + 2:
            if source == self.profile.notify and p[:1] == b"\x08":
                # A corrupt identity is different from a meter that never replies.
                self._meter_rejected = True
                self.cancel_pending()
            if source == self.profile.stream or p[:1] in (b"\x04", b"\x24"):
                self._parked_at = 0.0
            return {}
        stream = source == self.profile.stream
        if not stream and p[0] == 8:
            # Only an absent reply permits manual fallback. Never accept an
            # unknown, malformed or changing identity on the same connection.
            meter = p[2:12].decode("ascii", errors="replace")
            detected = next((k for k, ids in METERS.items() if meter in ids), None)
            if (
                detected is None
                or MODEL_PROFILES[detected] != self.profile
                or (self._selected and self._selected != detected)
                or (self.meter_id and self.meter_id != meter)
            ):
                self._meter_rejected = True
                self.cancel_pending()
                return {}
            else:
                self.meter_id = meter
                self._detected = detected
        if not stream and self.model == MODEL_EV and p[0] == 0x42 and len(p) < 13:
            return {}
        # A burst can contain both battery replies. Decode each for its own
        # slot, but wake the waiting request only for the requested slot.
        matches_pack = self._expected_pack is None or (
            len(p) >= 20 and p[2] == self._expected_pack
        )
        if not stream and (
            (p[0] == self._expected and matches_pack)
            or (self.profile == ICE and self._expected == 0x02 and p[0] == 0x12)
        ):
            _LOGGER.debug("Received BLE4 reply 0x%02X (%d bytes)", p[0], len(p))
            self._reply = bytes(p)
            self._ready.set()
        if not self.model or self._meter_rejected:
            return {}
        fields = parse_telemetry(self.model, p, stream=stream)
        self._track_motion(stream, p, fields)
        if not stream and p[0] == (0x06 if self.profile == ICE else 0x16):
            if self.model == MODEL_EV:
                fields.pop("dashboard_mileage_unit", None)
            if self.model == "eliminator":
                fields.pop("dashboard_temperature_unit", None)
            if not fields:
                # Keep the actual reply for clock validation, but invalidate the
                # old settings even when the replacement block is unusable.
                self._expire_snapshot(p[0])
                return {}
            self._units = fields.copy()
            # Only the settings belong to this packet. Delayed readings below
            # still belong to their original vehicle information blocks.
            self._snapshot_sources.update(dict.fromkeys(fields, p[0]))
            if self._pending_readings:
                pending, self._pending_readings = self._pending_readings, {}
                self._normalize(pending)
                if released := _released_readings(pending):
                    self._fresh_snapshot_fields.update(released)
                    self.received_data = True
                fields.update(pending)
            return fields
        if self.model == MODEL_EV:
            self._update_ev_packs(p, stream, fields)
        if stream:
            for key in fields:
                self._snapshot_sources.pop(key, None)
        snapshot = not stream and p[0] in SNAPSHOT_REPLIES
        if snapshot or (not stream and p[0] in (0x05, 0x32, 0x35)):
            self._track_primary_block(p, fields)
        if fields and not stream:
            self._normalize(fields)
        if snapshot:
            self._fresh_snapshot_fields.difference_update(fields)
            self._fresh_snapshot_fields.update(
                key for key, value in fields.items() if value is not None
            )
        if any(v is not None for v in fields.values()):
            # A manually selected service is shared by many meters. Without an
            # ID, settings or diagnostic flags alone cannot confirm the profile.
            if self.meter_id or p[0] in TELEMETRY_FRAMES:
                self.received_data = True
        return fields

    def _track_primary_block(self, p: bytes, fields: dict) -> None:
        """Track which primary readings this reply updates or replaces."""
        block = 0x02 if p[0] == 0x12 else p[0]
        # Several blocks can supply 12 V. A placeholder from another block
        # must not take ownership or prevent the original source expiring.
        voltage = "meter_battery12V"
        if fields.get(voltage) is None and self._snapshot_sources.get(voltage) != block:
            fields.pop(voltage, None)
        if not fields and self._expected == block:
            self._reply = None
        if fields:
            self._cycle_replies.add((block, p[2] if block == 0x62 else None))
            # Shorter replies can omit range, average speed or motion.
            # Only replace fields last supplied by this same block.
            for key, source in self._snapshot_sources.items():
                if source == block:
                    fields.setdefault(key, None)
        for key in fields:
            if not key.startswith("ev_"):
                self._snapshot_sources[key] = block

    def _expire_reply(self, request: bytes, reply: int) -> None:
        """Invalidate the fields supplied by an unanswered dashboard request."""
        if (reply, request[2] if reply == 0x62 else None) in self._cycle_replies:
            return
        if self.model == MODEL_EV and reply in (0x11, 0x42, 0x62):
            self._expire_ev_reply(request, reply)
        self._expire_snapshot(reply)

    async def _request(
        self, send: Callable[[bytes], Awaitable[None]], request: bytes, reply: int
    ) -> bytes | None:
        if self._meter_rejected:
            raise RuntimeError("Unsupported or mismatched BLE4 meter")
        self._reply = None
        self._settings_conflict = False
        self._ready.clear()
        self._expected = reply
        self._expected_pack = request[2] if reply == 0x62 else None
        try:
            await send(request)
            try:
                await asyncio.wait_for(self._ready.wait(), self.timeout)
            except TimeoutError:
                # Optional blocks are absent on some meters. Never retry in a tight loop.
                _LOGGER.debug(
                    "No BLE4 response 0x%02X to query 0x%02X", reply, request[0]
                )
        finally:
            self._expected = self._expected_pack = None
            # Lost notifications and failed requests both invalidate the old block.
            if self._reply is None:
                self._expire_reply(request, reply)
        if self._meter_rejected:
            raise RuntimeError("Unsupported or mismatched BLE4 meter")

        return self._reply

    async def sync_clock(
        self, send: Callable[[bytes], Awaitable[None]], now: Callable[[], datetime]
    ) -> str:
        """Manual BLE4 operation. Never change logging, units or shift-lamp bits."""
        if (
            not self.clock_test
            or self.model not in CLOCK_MODELS
            or not self.meter_id
            or self._meter_rejected
        ):
            return "unsupported"
        if not self._parked():
            return "park_required"
        hybrid = self.model == MODEL_HYBRID
        query = EV_GENERAL if hybrid else ICE_GENERAL
        reply = self._reads[query]
        raw = await self._request(send, query, reply)
        if self._settings_conflict:
            return "unexpected_settings"
        if raw is None:
            return "read_timeout"
        settings = _settings(raw, hybrid)
        end = 9 if hybrid else 8

        def valid_clock_bits(packet: bytes) -> bool:
            masks = (63 if hybrid else 31, 15, 127, 31, 63, 63)
            return all(not value & ~mask for value, mask in zip(packet[3:end], masks))

        if (
            not settings.get("meter_time")
            or 255 in raw[2:]
            or not valid_clock_bits(raw)
        ):
            return "unexpected_settings"
        when = now()
        if not 2000 <= when.year <= 2126:
            return "unexpected_settings"

        def matches(block: dict, reference: datetime) -> bool:
            if not block.get("meter_time"):
                return False
            readback = datetime.fromisoformat(block["meter_time"])
            local = reference.replace(tzinfo=None, microsecond=0)
            if not hybrid:
                return readback == local.replace(second=0)
            return abs((readback - local).total_seconds()) <= 5

        if matches(settings, when):
            return "already_current"
        packet = bytearray(raw)
        packet[0] = 0x15 if hybrid else 0x05
        packet[3:8] = bytes(
            (when.day, when.month, when.year - 2000, when.hour, when.minute)
        )
        if hybrid:
            packet[8] = when.second
        if not self._parked():
            return "park_required"
        self._clock_packet = bytes(packet)
        try:
            await send(self._clock_packet)
        finally:
            self._clock_packet = None
        await asyncio.sleep(0.2)
        check = await self._request(send, query, reply)
        if self._settings_conflict or not check or len(check) != len(raw):
            return "unverified"
        if check[2] != raw[2] or check[end:] != raw[end:]:
            return "check_settings"
        if not valid_clock_bits(check):
            return "unverified"
        return "verified" if matches(_settings(check, hybrid), now()) else "unverified"

    async def startup(self, send: Callable[[bytes], Awaitable[None]]) -> None:
        await self._request(send, IDENTIFY, 8)
        self.model = self._detected or self._selected
        if not self.model:
            raise RuntimeError(
                "No BLE4 meter identifier. Select a matching BLE4 profile manually"
            )
        _LOGGER.debug(
            "Using BLE4 model %s, meter %s", self.model, self.meter_id or "unreported"
        )
        if self.model == MODEL_EV:
            self._reads = EV_READS
        await self.refresh(send)
        if not self.received_data:
            raise TimeoutError("No usable BLE4 telemetry during startup")

    async def refresh(self, send: Callable[[bytes], Awaitable[None]]) -> bool:
        # General settings precede distance-bearing snapshots. Battery slot
        # reads on e-1 are selected by the live battery system notification.
        self._cycle_replies.clear()
        self._fresh_snapshot_fields.clear()
        self._fuel_range = self._electric_range = None
        self._units.clear()
        self._pending_readings.clear()
        self._packs.clear()
        if self.model == MODEL_EV:
            self._pending_packs = {}
        remaining = iter(self._reads.items())
        try:
            for request, reply in remaining:
                if (
                    self.model == MODEL_EV
                    and request in (BATTERY, EV_SECOND)
                    and request[2] not in self._packs
                ):
                    continue
                await self._request(send, request, reply)
        finally:
            # A transport error may abort the cycle before the battery queries.
            # The current request cleans itself up. Expire only unvisited blocks.
            for request, reply in remaining:
                self._expire_reply(request, reply)
        return bool(self._fresh_snapshot_fields)
