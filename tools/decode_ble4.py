#!/usr/bin/env python3
"""Decode Rideology BLE4 notification hex locally, without Bluetooth or Home Assistant."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "kawasaki")
)
from ble4 import MODEL_PROFILES, parse_telemetry  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=MODEL_PROFILES)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--hex", help="One complete notification including its two-byte header"
    )
    source.add_argument(
        "--csv", type=Path, help="UTF-8 CSV with channel and hex columns"
    )
    parser.add_argument(
        "--channel",
        choices=("primary", "stream"),
        default="primary",
        help="Characteristic for --hex",
    )
    args = parser.parse_args()
    profile = MODEL_PROFILES[args.model]
    channels = {
        "primary": False,
        "stream": True,
        profile.notify: False,
        profile.stream: True,
    }

    def emit(line: int, channel: str, raw: str) -> bool:
        key = channel.strip().lower()
        if key not in channels:
            parser.error(
                f"Unknown channel on line {line}. Use primary, stream or a matching notification UUID."
            )
        try:
            data = bytes.fromhex(raw.strip().removeprefix("0x").replace(":", ""))
        except ValueError:
            parser.error(f"Invalid hex on line {line}")
        if len(data) < 2 or data[1] + 2 != len(data):
            parser.error(f"Invalid BLE4 length on line {line}")
        values = parse_telemetry(args.model, data, stream=channels[key])
        if not values:
            return False
        print(
            json.dumps(
                {"line": line, "frame": f"0x{data[0]:02X}", **values}, sort_keys=True
            )
        )
        return True

    if args.csv:
        with args.csv.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not {"channel", "hex"}.issubset(reader.fieldnames or ()):
                parser.error("Expected a CSV header containing channel,hex")
            count = sum(
                emit(reader.line_num, row["channel"] or "", row["hex"] or "")
                for row in reader
            )
    else:
        count = int(emit(1, args.channel, args.hex))
    if count == 0:
        print(
            "No supported telemetry found. Check the model and notification channel.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
