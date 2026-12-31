"""Read-only Rideology BLE4 sessions. Frame numbers overlap across channels and BLE5."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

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
MODEL_PROFILES = {MODEL_Z900: ICE, MODEL_Z900_23: ICE, MODEL_HYBRID: EVHEV}
# Rideology 2.12 vehicle_settings profiles. Service alone cannot distinguish
# an HEV from an EV, or a 2020 Z900 from other combustion models.
METERS = {
    MODEL_Z900: frozenset(
        {
            "E7FE0-0227",
            "E7FE0-0228",
            "E7FE0-0229",
            "E7FE1-0227",
            "E7FE2-0227",
            "E7FE1-0228",
            "E7FE1-0229",
        }
    ),
    MODEL_Z900_23: frozenset({"E7FD0-0328"}),
    MODEL_HYBRID: frozenset({"69CF0-0324", "69CF0-0325"}),
}

# Request -> expected notification on the primary characteristic. No clock,
# riding settings, pairing reset, trip reset, or service writes.
IDENTIFY = bytes.fromhex("0700")
INFO = bytes.fromhex("0100")
STATUS = bytes.fromhex("0800")
SETTINGS = bytes.fromhex("0600")
BATTERY = bytes.fromhex("310100")
EMC = bytes.fromhex("2100")
ICE_READS = {INFO: 0x02, SETTINGS: 0x05, bytes.fromhex("0900"): 0x06, STATUS: 0x04}
HEV_READS = {
    INFO: 0x02,
    SETTINGS: 0x35,
    bytes.fromhex("1900"): 0x16,
    STATUS: 0x24,
    BATTERY: 0x52,
    bytes.fromhex("4100"): 0x32,
    EMC: 0x42,
}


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


def _hybrid_data(p: bytes) -> dict:
    if p[0] == 0x52 and len(p) >= 16:
        pack = _u16(p, 6)
        return {
            "traction_battery_soc": p[3] if p[3] <= 100 else None,
            "traction_battery_soh": p[4] if p[4] <= 100 else None,
            "traction_battery_voltage": pack / 1000 if pack <= 65533 else None,
            "traction_battery_temperature_max": p[12] - 50 if p[12] <= 250 else None,
            "traction_battery_temperature_min": p[13] - 50 if p[13] <= 250 else None,
        }
    if p[0] == 0x42 and len(p) >= 13:
        return {"meter_battery12V": p[2] / 10 if p[2] <= 200 else None}
    if p[0] == 0x24 and len(p) >= 7:
        return {"meter_battery12V": p[6] / 10 if p[6] <= 200 else None}
    if p[0] == 0x35 and len(p) >= 4:
        return {
            "transmission_mode": {1: "AT", 2: "MT"}.get(p[2] >> 6),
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
    if p[0] == 0x31 and len(p) >= 20:
        rpm = _u16(p, 4)
        wheel = _u16(p, 8)
        gear = p[19] & 15
        return {
            "rpm": rpm if rpm <= 20000 else None,
            "wheel_kph": round(wheel * 400 / 32768) if wheel <= 32765 else None,
            "gear": gear if gear <= 6 else None,
            "throttle": p[12] * 100 / 128 if p[12] <= 128 else None,
        }
    return {}


def parse_telemetry(model: str, p: bytes, *, stream: bool) -> dict:
    """Decode a complete notification. Use the characteristic to disambiguate 0x02."""
    if model not in MODEL_PROFILES or len(p) < 3 or len(p) != p[1] + 2:
        return {}
    if model == MODEL_HYBRID and p[0] in (0x24, 0x31, 0x35, 0x42, 0x52):
        return _hybrid_data(p)
    if stream:
        if p[0] != 1 or len(p) < 19 or model == MODEL_HYBRID:
            return {}
        rpm = _u16(p, 2)
        speed = _u16(p, 4) & 0x7FFF
        gear = p[18] & 7
        return {
            "rpm": rpm if rpm != 0xFFFF else None,
            "wheel_kph": speed * 400 // 32768 if speed != 0x7FFF else None,
            "gear": gear if gear < 7 else None,
            "throttle": p[16] * 100 // 128 if p[16] <= 128 else None,
        }
    # Rideology registers both 0x02 and 0x12 for ICE vehicle information.
    if (p[0] == 0x02 or (p[0] == 0x12 and model != MODEL_HYBRID)) and len(p) >= 18:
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
        if len(p) >= 19:
            distance = _u16(p, 17) & 0x3FF
            fields["range"] = distance if distance <= 999 else None
        return fields
    if p[0] == 0x03 and len(p) >= 14:
        temp = _u16(p, 7) & 0x3FF
        return {
            "water_temperature": temp * 0.5 if temp != 1023 else None,
            "meter_battery12V": p[11] / 10 if p[11] <= 200 else None,
        }
    if p[0] == 0x04 and len(p) >= 7 and model != MODEL_HYBRID:
        return {"meter_battery12V": p[6] / 10 if p[6] <= 200 else None}
    if p[0] == 0x05 and len(p) >= 6 and model != MODEL_HYBRID:
        return _z900_settings(p, model)
    return {}


class Ble4Session:
    """Handle only BLE4 requests, replies and live telemetry for one connection."""

    def __init__(self, profile: Profile, model: str | None, timeout: float = 1.0):
        if model is not None and MODEL_PROFILES.get(model) != profile:
            raise ValueError("BLE4 model and service do not match")
        self.profile = profile
        self.model = None
        self._selected = model
        self.timeout = timeout
        self.meter_id: str | None = None
        self._detected: str | None = None
        self._meter_rejected = False
        self.received_data = False
        self._expected: int | None = None
        self._ready = asyncio.Event()
        self._reads = HEV_READS if profile == EVHEV else ICE_READS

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

    def allows(self, request: bytes) -> bool:
        return not self._meter_rejected and (
            request == IDENTIFY or (self.model is not None and request in self._reads)
        )

    def receive(self, source: str, p: bytes) -> dict:
        if source not in (self.profile.notify, self.profile.stream):
            return {}
        if len(p) < 3 or len(p) != p[1] + 2:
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
            else:
                self.meter_id = meter
                self._detected = detected
        if not stream and (
            p[0] == self._expected
            or (self.profile == ICE and self._expected == 0x02 and p[0] == 0x12)
        ):
            _LOGGER.debug("Received BLE4 reply 0x%02X (%d bytes)", p[0], len(p))
            self._ready.set()
        if not self.model or self._meter_rejected:
            return {}
        fields = parse_telemetry(self.model, p, stream=stream)
        if any(v is not None for v in fields.values()):
            self.received_data = True
        return fields

    async def _request(
        self, send: Callable[[bytes], Awaitable[None]], request: bytes, reply: int
    ) -> None:
        if self._meter_rejected:
            raise RuntimeError("Unsupported or mismatched BLE4 meter")
        self._ready.clear()
        self._expected = reply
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
            self._expected = None
        if self._meter_rejected:
            raise RuntimeError("Unsupported or mismatched BLE4 meter")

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
        for request, reply in self._reads.items():
            await self._request(send, request, reply)
        if not self.received_data:
            raise TimeoutError("No usable BLE4 telemetry during startup")

    async def refresh(self, send: Callable[[bytes], Awaitable[None]]) -> None:
        for request in (
            (INFO, SETTINGS, BATTERY, EMC)
            if self.profile == EVHEV
            else (INFO, SETTINGS, STATUS)
        ):
            await self._request(send, request, self._reads[request])
