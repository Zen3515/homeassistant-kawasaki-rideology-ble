"""BLE5 capability layouts shared by the integration and offline profile generator."""

from __future__ import annotations

HIGH_RATE_FIELDS = (
    "rr_suspension_stroke",
    "fr_suspension_stroke",
    "rr_suspension_stroke_vp",
    "fr_suspension_stroke_vp",
    "ay_psip1",
    "ay",
    "ax_psip3",
    "ax",
    "az_psip2",
    "az",
)

SETTING_FIELDS = frozenset({"riding_mode", "power_mode", "ktrc", "kqs"})
OPTIONAL_FIELDS = (
    frozenset(HIGH_RATE_FIELDS)
    | SETTING_FIELDS
    | {
        "air_pressure_drop_fr",
        "air_pressure_drop_rr",
        "tire_pressure_fr",
        "tire_pressure_rr",
        "low_battery_voltage_fr",
        "low_battery_voltage_rr",
    }
)

INFO_CONFIG_LAYOUT: tuple[tuple[str, int, int, int], ...] = (
    ("total_distance_traveled", 7, 0xC0, 6),
    ("total_fuel_consumed", 7, 0x30, 4),
    ("engine_fuel_rate", 7, 0x0C, 2),
    ("ecu_battery12V", 7, 0x03, 0),
    ("engine_water_temperature", 8, 0xC0, 6),
    ("engine_oil_temperature", 8, 0x30, 4),
    ("inlet_air_temperature", 8, 0x0C, 2),
    ("boost_temperature", 8, 0x03, 0),
    ("boost_pressure", 9, 0xC0, 6),
    ("fuel_injection", 9, 0x30, 4),
    ("wheel_speed", 9, 0x0C, 2),
    ("engine_speed", 9, 0x03, 0),
    ("gear_position", 10, 0xF0, 4),
    ("throttle_position", 10, 0x0C, 2),
    ("acceleration", 10, 0x03, 0),
    ("lean_angle", 11, 0xC0, 6),
    ("wheelie_flag", 11, 0x30, 4),
    ("wheelie_angle", 11, 0x0C, 2),
    ("tcs_level_hb", 11, 0x03, 0),
    ("tcs_level_lb", 12, 0xC0, 6),
    ("rider_torque_request", 12, 0x30, 4),
    ("engine_torque_request", 12, 0x0C, 2),
    ("engine_torque_actual", 12, 0x03, 0),
    ("odometer", 27, 0xC0, 6),
    ("fuel_gauge", 27, 0x30, 4),
    ("average_fuel_mileage", 27, 0x0C, 2),
    ("meter_battery12V", 27, 0x03, 0),
    ("tripA", 28, 0xC0, 6),
    ("tripB", 28, 0x30, 4),
    ("average_speed", 28, 0x0C, 2),
    ("outer_air_temperature", 28, 0x03, 0),
    ("range_symbol", 29, 0xC0, 6),
    ("range", 29, 0x30, 4),
    ("fuel_consumption", 29, 0x0C, 2),
    ("total_time", 29, 0x03, 0),
    ("instant_fuel_consumption", 31, 0x0C, 2),
)

TUNING_CONFIG_LAYOUT: tuple[tuple[str, int, int, int], ...] = (
    ("tuning_capability_fiEcu", 7, 0x30, 4),
    ("ktrc", 8, 0xC0, 6),
    ("riding_mode", 8, 0x30, 4),
    ("kqs", 8, 0x0C, 2),
    ("kebc", 8, 0x03, 0),
    ("power", 9, 0xC0, 6),
    ("tuning_capability_meter", 17, 0xC0, 6),
    ("kecs_preload_mode", 19, 0x30, 4),
    ("kecs_mode", 19, 0x0C, 2),
    ("kecs_load_adjustment", 19, 0x03, 0),
    ("kecs_damping_frCom", 20, 0xC0, 6),
    ("kecs_damping_frTen", 20, 0x30, 4),
    ("kecs_damping_rrCom", 20, 0x0C, 2),
    ("kecs_damping_rrTen", 20, 0x03, 0),
)

COMMON_SERVICE_CONFIG_LAYOUT: tuple[tuple[str, int, int, int], ...] = (
    ("kawasaki_service_setting_capability", 7, 0xC0, 6),
    ("user_setting_capability", 7, 0x30, 4),
    ("oil_change_setting_capability", 7, 0x0C, 2),
    ("kawasaki_service_notify", 8, 0xC0, 6),
    ("kawasaki_service_month", 8, 0x30, 4),
    ("kawasaki_service_day", 8, 0x0C, 2),
    ("kawasaki_service_year", 8, 0x03, 0),
    ("kawasaki_service_distance", 9, 0x30, 4),
    ("user_setting_notify", 9, 0x0C, 2),
    ("user_setting_month", 9, 0x03, 0),
    ("user_setting_day", 10, 0xC0, 6),
    ("user_setting_year", 10, 0x30, 4),
    ("user_setting_distance", 10, 0x03, 0),
    ("oil_change_notify", 11, 0xC0, 6),
    ("oil_change_month", 11, 0x30, 4),
    ("oil_change_day", 11, 0x0C, 2),
    ("oil_change_year", 11, 0x03, 0),
    ("oil_change_distance", 12, 0x30, 4),
)


def derive_ble5_telemetry_settings(
    info_flags: dict[str, int],
) -> tuple[dict[str, str], dict[str, bool]]:
    """Translate the BLE5 information flags into parser modes and entity support."""

    def mode_from_flag(flag: int, a: str, b: str) -> str:
        if flag == 0:
            return a
        if flag == 1:
            return b
        return "auto"

    settings = {
        "rpm_mode": mode_from_flag(info_flags.get("engine_speed", 3), "raw", "quarter"),
        "wheel_mode": {0: "scaled", 1: "raw1", 2: "raw1"}.get(
            info_flags.get("wheel_speed", 3), "auto"
        ),
        "throttle_mode": mode_from_flag(
            info_flags.get("throttle_position", 3), "rider", "mecha"
        ),
        "status_fuel_injection_mode": mode_from_flag(
            info_flags.get("fuel_injection", 3), "scale_a", "scale_b"
        ),
        "accel_mode": mode_from_flag(
            info_flags.get("acceleration", 3), "minus2", "raw"
        ),
        "lean_mode": mode_from_flag(info_flags.get("lean_angle", 3), "minus100", "raw"),
        "wheelie_angle_mode": mode_from_flag(
            info_flags.get("wheelie_angle", 3), "scale09765625", "scale0.1"
        ),
        "rider_torque_mode": mode_from_flag(
            info_flags.get("rider_torque_request", 3), "scaled", "raw"
        ),
        "engine_torque_request_mode": mode_from_flag(
            info_flags.get("engine_torque_request", 3), "scaled", "raw"
        ),
        "engine_torque_actual_mode": mode_from_flag(
            info_flags.get("engine_torque_actual", 3), "scaled", "raw"
        ),
    }

    supported = {
        "status_fuel_injection": info_flags.get("fuel_injection", 3) in (0, 1),
        "wheel_kph": info_flags.get("wheel_speed", 3) in (0, 1, 2),
        "rpm": info_flags.get("engine_speed", 3) in (0, 1),
        "gear": info_flags.get("gear_position", 3) in (0, 1),
        "throttle": info_flags.get("throttle_position", 3) in (0, 1),
        "ecu_battery12V": info_flags.get("ecu_battery12V", 3) == 0,
        "meter_battery12V": info_flags.get("meter_battery12V", 3) == 0,
        "total_fuel_consumed": info_flags.get("total_fuel_consumed", 3) == 0,
        "fuel_gauge": info_flags.get("fuel_gauge", 3) in (0, 1),
        "average_fuel_mileage": info_flags.get("average_fuel_mileage", 3) == 0,
        "tripA": info_flags.get("tripA", 3) == 0,
        "tripB": info_flags.get("tripB", 3) == 0,
        "average_speed": info_flags.get("average_speed", 3) == 0,
        "outer_air_temperature": info_flags.get("outer_air_temperature", 3) == 0,
        "range_symbol": info_flags.get("range_symbol", 3) == 0,
        "range": info_flags.get("range", 3) == 0,
        "fuel_consumption": info_flags.get("fuel_consumption", 3) == 0,
        "total_time": info_flags.get("total_time", 3) == 0,
        "odometer": info_flags.get("odometer", 3) == 0,
        "total_distance_traveled": info_flags.get("total_distance_traveled", 3) == 0,
        "engine_fuel_rate": info_flags.get("engine_fuel_rate", 3) == 0,
        "water_temperature": info_flags.get("engine_water_temperature", 3) == 1,
        "oil_temperature": info_flags.get("engine_oil_temperature", 3) == 1,
        "inlet_air_temperature": info_flags.get("inlet_air_temperature", 3) == 1,
        "instant_fuel_consumption": info_flags.get("instant_fuel_consumption", 3) == 0,
        "accel_g": info_flags.get("acceleration", 3) in (0, 1),
        "lean_deg": info_flags.get("lean_angle", 3) in (0, 1),
        "wheelie_flag": info_flags.get("wheelie_flag", 3) == 0,
        "wheelie_angle": info_flags.get("wheelie_angle", 3) in (0, 1),
        "tcs_level_hb": info_flags.get("tcs_level_hb", 3) == 0,
        "tcs_level_lb": info_flags.get("tcs_level_lb", 3) == 0,
        "rider_torque_request": info_flags.get("rider_torque_request", 3) in (0, 1),
        "engine_torque_request": info_flags.get("engine_torque_request", 3) in (0, 1),
        "engine_torque_actual": info_flags.get("engine_torque_actual", 3) in (0, 1),
        # Keep them explicitly disabled unless a model-specific config overrides it.
        "tire_pressure_fr": False,
        "tire_pressure_rr": False,
        "air_pressure_drop_fr": False,
        "air_pressure_drop_rr": False,
        "low_battery_voltage_fr": False,
        "low_battery_voltage_rr": False,
    }

    supported.update(dict.fromkeys(HIGH_RATE_FIELDS, False))
    return settings, supported


def config_retry_required(data: bytes, groups: int) -> bool:
    """A populated ten-byte group with a clear completion bit needs a retry."""
    return any(
        data[i : i + 2] != b"\xff\xff" and not data[i + 9] & 1
        for i in range(5, 5 + 10 * groups, 10)
    )


def riding_settings(settings: dict, flags: dict) -> dict:
    """Translate supported BLE5 settings codes into dashboard values."""
    modes = {1: "Sport", 2: "Road", 3: "Rain", 4: "Rider"}
    if flags.get("riding_mode") == 1:
        modes.update({4: "Rider 1", 5: "Rider 2", 6: "Rider 3", 7: "Rider 4"})
    level = settings.get("ktrc")
    return {
        "riding_mode": modes.get(settings.get("riding_mode")),
        "power_mode": {1: "Full", 2: "Middle", 3: "Low"}.get(settings.get("power")),
        "ktrc": "Off"
        if level == 10
        else str(level)
        if level in (1, 2, 3, 4, 5)
        else None,
        "kqs": {1: "Off", 2: "On"}.get(settings.get("kqs")),
    }
