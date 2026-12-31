"""Sensors for Kawasaki BLE streaming."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ADDRESS,
    DEGREE,
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfLength,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ble4 import CLOCK_MODELS, MODEL_PROFILES
from .capabilities import SERVICE_KEYS
from .const import CONF_MODEL, DOMAIN, MODEL_AUTO, MODEL_NAMES
from .coordinator import KawasakiCoordinator


def _measurement(
    key: str, name: str, unit: str, *, precision: int | None = None
) -> SensorEntityDescription:
    """Describe a numeric reading in the units reported by the decoder."""
    return SensorEntityDescription(
        key=key,
        name=name,
        native_unit_of_measurement=unit,
        device_class={
            UnitOfElectricCurrent.AMPERE: SensorDeviceClass.CURRENT,
            UnitOfElectricPotential.VOLT: SensorDeviceClass.VOLTAGE,
            UnitOfTemperature.CELSIUS: SensorDeviceClass.TEMPERATURE,
        }.get(unit),
        suggested_display_precision=precision,
        state_class=SensorStateClass.MEASUREMENT,
    )


def _service_descriptions():
    for key in SERVICE_KEYS:
        name = {
            "kawasaki_service": "Kawasaki Service",
            "oil_change": "Oil Change",
            "rider_setting": "Rider Reminder",
        }[key]
        yield SensorEntityDescription(
            key=key + "_date", name=name + " Date", device_class=SensorDeviceClass.DATE
        )
        yield _measurement(
            key + "_distance", name + " Distance", UnitOfLength.KILOMETERS
        )
        yield SensorEntityDescription(
            key=key + "_notify",
            name=name + " Notification Code",
            entity_category=EntityCategory.DIAGNOSTIC,
        )


def _pack_descriptions():
    for slot in (1, 2):
        for field, label, unit in (
            ("current", "Current", UnitOfElectricCurrent.AMPERE),
            ("voltage", "Voltage", UnitOfElectricPotential.VOLT),
            ("soc", "Charge", PERCENTAGE),
            ("soh", "Health", PERCENTAGE),
            ("cycles", "Charge Cycles", "cycles"),
            ("cell_voltage_min", "Minimum Cell Voltage", UnitOfElectricPotential.VOLT),
            ("cell_voltage_max", "Maximum Cell Voltage", UnitOfElectricPotential.VOLT),
            *(
                (f"temperature_{i}", f"Temperature {i}", UnitOfTemperature.CELSIUS)
                for i in range(1, 6)
            ),
        ):
            yield _measurement(f"ev_{slot}_{field}", f"Battery {slot} {label}", unit)


SENSOR_DESCRIPTIONS = (
    *_service_descriptions(),
    *_pack_descriptions(),
    _measurement("electric_range", "Electric Range", UnitOfLength.KILOMETERS),
    _measurement("combined_range", "Combined Range", UnitOfLength.KILOMETERS),
    _measurement("electric_efficiency", "Average Electric Efficiency", "km/kWh"),
    _measurement("max_lean_left", "Maximum Left Lean", DEGREE),
    _measurement("max_lean_right", "Maximum Right Lean", DEGREE),
    _measurement("e_boost_quantity", "E-Boost Remaining", PERCENTAGE),
    SensorEntityDescription(key="walk_status", name="Walk Mode"),
    SensorEntityDescription(key="ev_packs_in_use", name="Batteries In Use"),
    SensorEntityDescription(
        key="fuel_injection_quantity", name="Fuel Injection Quantity"
    ),
    SensorEntityDescription(
        key="instant_electric_consumption", name="Instant Electric Consumption"
    ),
    *(
        SensorEntityDescription(
            key=key, name=name, entity_category=EntityCategory.DIAGNOSTIC
        )
        for key, name in (
            ("meter_time", "Dashboard Clock at Last Read"),
            ("meter_auto_sync_code", "Dashboard Auto Sync Code"),
            ("meter_shift_lamp_code", "Dashboard Shift Lamp Code"),
            ("dashboard_distance_unit", "Dashboard Distance Unit"),
            ("dashboard_mileage_unit", "Dashboard Mileage Unit"),
            ("dashboard_temperature_unit", "Dashboard Temperature Unit"),
            ("electric_mileage_unit", "Electric Mileage Unit"),
            ("logging_rate", "Riding Log Rate Code"),
            ("normal_logging_rate", "Normal Riding Log Rate Code"),
            ("fuel_notification", "Fuel Notification Code"),
            ("low_mode_switch", "Low Mode Switch"),
            ("e_boost_status", "E-Boost Status"),
            ("drive_ready_status", "Drive Ready Status"),
            ("motor_drive", "Motor Drive Flag"),
            ("power_limited", "Power Limitation Flag"),
            ("abs_front_status", "Front ABS Status"),
            ("abs_rear_status", "Rear ABS Status"),
            ("abs_system_error", "ABS Error Code"),
            ("abs_indicator", "ABS Indicator"),
            ("front_brake_pressure", "Front Brake Caliper Pressure"),
            ("front_brake_master", "Front Brake Master Pressure Code"),
            ("rear_brake_master", "Rear Brake Master Pressure Code"),
            ("rear_brake_caliper", "Rear Brake Caliper Pressure Code"),
            ("steering_damping", "Steering Damping Value"),
            ("steering_damper_ecu", "Steering Damper ECU Status"),
            ("steering_damper_calibration", "Steering Damper Calibration"),
            ("steering_damper_status", "Steering Damper Status"),
            ("cruise_operation", "Cruise Control Operation"),
            ("cruise_mode", "Cruise Control Mode"),
            ("cruise_set_speed", "Cruise Set Speed Code"),
        )
    ),
    SensorEntityDescription(key="riding_mode", name="Riding Mode"),
    SensorEntityDescription(key="power_mode", name="Power Mode"),
    SensorEntityDescription(key="ktrc", name="KTRC"),
    SensorEntityDescription(key="kqs", name="KQS"),
    SensorEntityDescription(key="hybrid_mode", name="Hybrid Mode"),
    SensorEntityDescription(key="transmission_mode", name="Transmission Mode"),
    SensorEntityDescription(
        key="traction_battery_soc",
        name="Traction Battery Charge",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="traction_battery_soh",
        name="Traction Battery Health",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="traction_battery_voltage",
        name="Traction Battery Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="traction_battery_temperature_max",
        name="Traction Battery Maximum Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="traction_battery_temperature_min",
        name="Traction Battery Minimum Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _measurement(
        "traction_battery_cell_voltage_max",
        "Traction Battery Maximum Cell Voltage",
        UnitOfElectricPotential.VOLT,
        precision=3,
    ),
    _measurement(
        "traction_battery_cell_voltage_min",
        "Traction Battery Minimum Cell Voltage",
        UnitOfElectricPotential.VOLT,
        precision=3,
    ),
    _measurement(
        "traction_battery_fet_temperature_max",
        "Traction Battery Maximum FET Temperature",
        UnitOfTemperature.CELSIUS,
    ),
    _measurement(
        "traction_battery_fet_temperature_min",
        "Traction Battery Minimum FET Temperature",
        UnitOfTemperature.CELSIUS,
    ),
    _measurement(
        "traction_battery_current",
        "Traction Battery Current",
        UnitOfElectricCurrent.AMPERE,
    ),
    _measurement(
        "inverter_1_dc_voltage", "Inverter 1 DC Voltage", UnitOfElectricPotential.VOLT
    ),
    _measurement(
        "inverter_2_dc_voltage", "Inverter 2 DC Voltage", UnitOfElectricPotential.VOLT
    ),
    _measurement(
        "inverter_1_current", "Inverter 1 Current", UnitOfElectricCurrent.AMPERE
    ),
    _measurement(
        "inverter_2_current", "Inverter 2 Current", UnitOfElectricCurrent.AMPERE
    ),
    _measurement(
        "inverter_coil_temperature",
        "Inverter Coil Temperature",
        UnitOfTemperature.CELSIUS,
    ),
    _measurement(
        "inverter_capacitor_temperature",
        "Inverter Capacitor Temperature",
        UnitOfTemperature.CELSIUS,
    ),
    _measurement(
        "inverter_mosfet_temperature",
        "Inverter MOSFET Temperature",
        UnitOfTemperature.CELSIUS,
    ),
    _measurement("motor_rpm", "Electric Motor RPM", REVOLUTIONS_PER_MINUTE),
    _measurement("motor_torque_actual", "Actual Motor Torque", "N·m"),
    _measurement("motor_torque_request", "Requested Motor Torque", "N·m"),
    SensorEntityDescription(
        key="status_fuel_injection",
        name="Fuel Injection Status",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="rpm",
        name="Engine RPM",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="wheel_kph",
        name="Wheel Speed",
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="gear",
        name="Gear",
    ),
    SensorEntityDescription(
        key="throttle",
        name="Throttle",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="lean_deg",
        name="Lean Angle",
        native_unit_of_measurement=DEGREE,
        state_class=SensorStateClass.MEASUREMENT_ANGLE,
    ),
    SensorEntityDescription(
        key="accel_g",
        name="Acceleration",
        native_unit_of_measurement="g",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(key="wheelie_flag", name="Wheelie Flag"),
    SensorEntityDescription(
        key="wheelie_angle",
        name="Wheelie Angle",
        native_unit_of_measurement=DEGREE,
        state_class=SensorStateClass.MEASUREMENT_ANGLE,
    ),
    SensorEntityDescription(key="tcs_level_hb", name="TCS Level HB"),
    SensorEntityDescription(key="tcs_level_lb", name="TCS Level LB"),
    SensorEntityDescription(key="rider_torque_request", name="Rider Torque Request"),
    SensorEntityDescription(key="engine_torque_request", name="Engine Torque Request"),
    SensorEntityDescription(key="engine_torque_actual", name="Actual Engine Torque"),
    SensorEntityDescription(
        key="total_distance_traveled",
        name="Total Distance Traveled",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ecu_battery12V",
        name="ECU Battery 12V",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="meter_battery12V",
        name="Meter Battery 12V",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="total_fuel_consumed",
        name="Total Fuel Consumed",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="fuel_gauge",
        name="Fuel Gauge Level",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="average_fuel_mileage",
        name="Average Fuel Mileage",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tripA",
        name="Trip A",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tripB",
        name="Trip B",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="average_speed",
        name="Average Speed",
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="outer_air_temperature",
        name="Outer Air Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="range_symbol",
        name="Range Symbol",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="range",
        name="Range",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="fuel_consumption",
        name="Fuel Consumption",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="total_time",
        name="Total Time",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="engine_fuel_rate",
        name="Engine Fuel Rate",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="water_temperature",
        name="Water Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="oil_temperature",
        name="Oil Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="inlet_air_temperature",
        name="Inlet Air Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="instant_fuel_consumption",
        name="Instant Fuel Consumption",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tire_pressure_fr",
        name="Front Tire Pressure",
        native_unit_of_measurement=UnitOfPressure.KPA,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tire_pressure_rr",
        name="Rear Tire Pressure",
        native_unit_of_measurement=UnitOfPressure.KPA,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="air_pressure_drop_fr",
        name="Front Tire Pressure Drop Alert",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="air_pressure_drop_rr",
        name="Rear Tire Pressure Drop Alert",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="low_battery_voltage_fr",
        name="Front TPMS Battery Low",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="low_battery_voltage_rr",
        name="Rear TPMS Battery Low",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="rr_suspension_stroke",
        name="Rear Suspension Stroke",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="fr_suspension_stroke",
        name="Front Suspension Stroke",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="rr_suspension_stroke_vp",
        name="Rear Suspension Stroke VP",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="fr_suspension_stroke_vp",
        name="Front Suspension Stroke VP",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ay_psip1",
        name="AY PSIP1",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ay",
        name="AY",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ax_psip3",
        name="AX PSIP3",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ax",
        name="AX",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="az_psip2",
        name="AZ PSIP2",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="az",
        name="AZ",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="odometer",
        name="Odometer",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kawasaki sensors from a config entry."""
    del hass
    coordinator: KawasakiCoordinator = entry.runtime_data
    address = entry.unique_id or entry.data.get(CONF_ADDRESS) or coordinator.address
    if not isinstance(address, str) or not address:
        address = coordinator.address

    model = entry.data.get(CONF_MODEL, coordinator.model)
    if not isinstance(model, str) or not model:
        model = coordinator.model
    model_name = entry.title if model == MODEL_AUTO else MODEL_NAMES.get(model, model)
    created: set[str] = set()
    previous_support: dict[str, bool] | None = None
    diagnostics = (
        SensorEntityDescription(
            key="clock_sync_status",
            name="Clock sync status",
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:clock-check-outline",
        ),
        SensorEntityDescription(
            key="connection_health",
            name="Connection health",
            device_class=SensorDeviceClass.ENUM,
            options=["disconnected", "waiting", "connected", "recovering"],
            entity_category=EntityCategory.DIAGNOSTIC,
            icon="mdi:bluetooth-connect",
        ),
        SensorEntityDescription(
            key="last_telemetry",
            name="Last telemetry",
            device_class=SensorDeviceClass.TIMESTAMP,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    )

    @callback
    def add_supported() -> None:
        """Add newly discovered entities once, including optional runtime signals."""
        nonlocal previous_support
        if previous_support == coordinator.supported:
            return
        previous_support = coordinator.supported.copy()
        entities = []
        for description in (*SENSOR_DESCRIPTIONS, *diagnostics):
            key = description.key
            if key in created or (
                not coordinator.supported.get(key) and description not in diagnostics
            ):
                continue
            entities.append(
                KawasakiSensor(
                    coordinator=coordinator,
                    description=description,
                    unique_id=f"{address}-{key}",
                    address=address,
                    name_prefix=model_name,
                    model_name=model_name,
                )
            )
            created.add(key)
        if entities:
            async_add_entities(entities)

    add_supported()
    if model == MODEL_AUTO or model in MODEL_PROFILES:
        entry.async_on_unload(coordinator.async_add_listener(add_supported))


class KawasakiSensor(CoordinatorEntity[KawasakiCoordinator], SensorEntity):
    """Representation of a Kawasaki sensor."""

    def __init__(
        self,
        *,
        coordinator: KawasakiCoordinator,
        description: SensorEntityDescription,
        unique_id: str,
        address: str,
        name_prefix: str,
        model_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        if description.key in ("average_fuel_mileage", "instant_fuel_consumption") and (
            coordinator.model in MODEL_PROFILES
            or coordinator.data.get("ble4_profile")
            or coordinator.data.get("dashboard_mileage_unit")
        ):
            self._attr_native_unit_of_measurement = "km/L"
        self._attr_unique_id = unique_id
        self._address = address
        self._model_name = model_name
        self._attr_name = f"{name_prefix} {description.name}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return dynamic device info aligned with HA device registry guidance."""
        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, self._address)},
            "connections": {(CONNECTION_BLUETOOTH, self._address)},
            "manufacturer": "Kawasaki",
            "model": self._model_name,
            "model_id": self.coordinator.model,
            "name": self._model_name
            if self._model_name.lower().startswith("kawasaki")
            else f"Kawasaki {self._model_name}",
        }
        info.update(self.coordinator.device_metadata)
        return DeviceInfo(**info)

    @property
    def native_value(self) -> int | float | str | date | None:
        """Return the current value."""
        key = self.entity_description.key
        if key == "connection_health":
            return self.coordinator.connection_health
        if key == "last_telemetry":
            return (
                self.coordinator.data.get(key, self.coordinator.last_telemetry)
                if self.coordinator.available
                else self.coordinator.last_telemetry
            )
        value = self.coordinator.data.get(key)
        if (
            value is not None
            and self.entity_description.device_class == SensorDeviceClass.DATE
        ):
            return date.fromisoformat(value)
        return value

    @property
    def available(self) -> bool:
        """Return True if the device is available."""
        key = self.entity_description.key
        if key in ("last_telemetry", "connection_health"):
            return True
        return self.coordinator.available and (
            key == "clock_sync_status"
            or (
                self.coordinator.supported.get(key, False)
                and key not in self.coordinator.expired_fields
            )
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Keep session diagnostics on one entity, off high-rate telemetry."""
        if self.entity_description.key != "clock_sync_status":
            return None
        attrs: dict[str, Any] = {}
        data = self.coordinator.data

        attrs["mode"] = self.coordinator.clock_mode
        attrs["clock_sync_supported"] = data.get("general_setting_capability", {}).get(
            "clock_sync_supported"
        )

        if data.get("ble4_profile"):
            attrs["ble4_profile"] = data["ble4_profile"]
            attrs["meter_id"] = data.get("meter_id")
            attrs["clock_sync_supported"] = bool(
                data["ble4_profile"] in CLOCK_MODELS
                and data.get("meter_id")
                and data.get("meter_time")
            )
            attrs["clock_experimental"] = True
            for key in (
                "meter_time",
                "meter_auto_sync_code",
                "meter_shift_lamp_code",
                "logging_rate",
                "normal_logging_rate",
                "dashboard_distance_unit",
                "dashboard_mileage_unit",
                "dashboard_temperature_unit",
                "electric_mileage_unit",
            ):
                if key in data:
                    attrs[key] = data[key]
        if "service_maintenance" in data:
            attrs["service_maintenance"] = data["service_maintenance"]
        attrs["supported_flags"] = {
            **{
                key: data[key]
                for key in (
                    "general_setting_capability",
                    "common_service_config",
                    "mc_info_config",
                    "vehicle_setting_config",
                )
                if key in data
            },
            "telemetry_supported_fields": self.coordinator.supported.copy(),
        }
        return attrs
