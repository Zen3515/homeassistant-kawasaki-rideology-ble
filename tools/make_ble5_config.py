#!/usr/bin/env python3
"""Generate a kawi_ble5_client config JSON from Rideology support flags.

Usage:
  python3 make_ble5_config.py \
    --info-config 4020F640000511FC77D417FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF \
    --tuning-config 4716FC4700051260FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF \
    --common-service-config 1D0CFA1D00FFFFFFFFFFFFFFFFFFFF \
    --model "Kawasaki-ER500F" \
    --out z500_er500f_config.json

Use complete BLE notifications in hexadecimal or Base64, including their headers.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict

# Allow running the standalone tool without installing Home Assistant or Bleak.
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "kawasaki")
)
from capabilities import (  # noqa: E402
    COMMON_SERVICE_CONFIG_LAYOUT,
    INFO_CONFIG_LAYOUT,
    TUNING_CONFIG_LAYOUT,
    VALIDITY_LAYOUT,
    config_retry_required,
    derive_ble5_telemetry_settings,
    valid_capability_source,
)

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _decode_blob(value: str) -> bytes:
    value = value.strip()
    if value.startswith("0x") or value.startswith("0X"):
        value = value[2:]
    if HEX_RE.match(value) and len(value) % 2 == 0:
        return bytes.fromhex(value)
    try:
        return base64.b64decode(value)
    except Exception as exc:  # pragma: no cover
        raise ValueError("Input must be hex or base64") from exc


def _validate_frame(blob: bytes, expected: int, groups: int) -> None:
    """Reject ACKs, truncated captures, and incomplete configuration groups."""
    if (
        len(blob) < 5 + 10 * groups
        or len(blob) != blob[1] + 3
        or blob[0] != expected
        or not valid_capability_source(blob)
    ):
        raise ValueError(f"Expected a full 0x{expected:02X} notification")
    if config_retry_required(blob, groups):
        raise ValueError(
            f"Incomplete 0x{expected:02X} configuration, use a later reply"
        )


def parse_info_config(blob: bytes) -> Dict[str, int]:
    _validate_frame(blob, 0x40, 3)
    flags: Dict[str, int] = {}
    for name, index, mask, shift in INFO_CONFIG_LAYOUT:
        flags[name] = (blob[index] & mask) >> shift
    for key, index, bit, *_ in VALIDITY_LAYOUT:
        flags[f"flag_{key}"] = (blob[index] >> bit) & 1
    return flags


def summarize_info_config(blob: bytes, flags: Dict[str, int]) -> Dict[str, Any]:
    """Summarize support and validity semantics from info_config."""

    retry = config_retry_required(blob, 3)
    names = [name for name, _, _, _ in INFO_CONFIG_LAYOUT]
    supported = [
        name
        for name in names
        if flags.get(name, 3) in (0, 1)
        or (name == "wheel_speed" and flags.get(name) == 2)
    ]
    unsupported = [name for name in names if flags.get(name, 3) == 3]
    return {
        "config_valid": not retry,
        "config_retry_required": retry,
        "supported_count": len(supported),
        "unsupported_count": len(unsupported),
        "supported_fields": supported,
        "unsupported_fields": unsupported,
    }


def parse_tuning_config(blob: bytes) -> Dict[str, int]:
    _validate_frame(blob, 0x47, 2)
    return {
        name: (blob[index] & mask) >> shift
        for name, index, mask, shift in TUNING_CONFIG_LAYOUT
    }


def parse_common_service_config(blob: bytes) -> Dict[str, int]:
    _validate_frame(blob, 0x1D, 1)
    return {
        name: (blob[index] & mask) >> shift
        for name, index, mask, shift in COMMON_SERVICE_CONFIG_LAYOUT
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate kawi_ble5_client config JSON from support flags"
    )
    parser.add_argument(
        "--info-config", required=True, help="info_config (hex or base64)"
    )
    parser.add_argument("--tuning-config", help="tuning_config (hex or base64)")
    parser.add_argument(
        "--common-service-config", help="common_service_config (hex or base64)"
    )
    parser.add_argument("--vehicle-id", help="Vehicle ID string")
    parser.add_argument("--model", help="Model display name")
    parser.add_argument("--out", required=True, help="Output JSON file")
    args = parser.parse_args()

    info_blob = _decode_blob(args.info_config)
    info_flags = parse_info_config(info_blob)
    info_summary = summarize_info_config(info_blob, info_flags)
    ble5_settings, supported = derive_ble5_telemetry_settings(info_flags)

    tuning_flags = None
    if args.tuning_config:
        tuning_flags = parse_tuning_config(_decode_blob(args.tuning_config))

    common_flags = None
    if args.common_service_config:
        common_flags = parse_common_service_config(
            _decode_blob(args.common_service_config)
        )

    payload = {
        # "vehicle_id": args.vehicle_id,
        "model": args.model,
        "info_config_hex": args.info_config,
        "tuning_config_hex": args.tuning_config,
        "common_service_config_hex": args.common_service_config,
        "info_config_flags": info_flags,
        "info_config_summary": info_summary,
        "tuning_config_flags": tuning_flags,
        "common_service_config_flags": common_flags,
        "ble5_telemetry": {
            **ble5_settings,
            "supported_fields": supported,
        },
    }

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")

    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
