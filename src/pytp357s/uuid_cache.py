"""
Per-machine MAC → BLE-address cache.

On macOS, CoreBluetooth hides Bluetooth MAC addresses and identifies
peripherals by a locally generated UUID instead. Discovering which UUID
corresponds to which configured MAC requires scanning until the TP357S
advertisement name is seen. This module persists that mapping so later runs
can match devices by UUID on the first advertising packet, without waiting
for the name (or, with direct-from-cache mode, start fetching each device
as soon as it is seen instead of waiting for the scan to locate all of them).

The cache is deliberately a separate file from devices.yaml: the device list
is global and can be shared between all machines monitoring the same sensors
(e.g. via git), while the UUIDs are specific to the Bluetooth stack of one
monitoring machine and would be wrong on any other.

Format: a JSON object mapping uppercase MAC to the platform BLE address,
e.g. {"AA:BB:CC:11:22:33": "0E67A1B2-..."}. On Linux/Windows the platform
address equals the MAC, so nothing ever needs to be stored there.
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import USER_CONFIG_DIR, ConfigError

DEFAULT_UUID_CACHE_PATH = USER_CONFIG_DIR / "uuid_cache.json"


def load_uuid_cache(path: str | Path) -> dict[str, str]:
    """Load the MAC→UUID cache. A missing file is an empty cache."""
    p = Path(path).expanduser()
    if not p.exists():
        return {}
    try:
        with open(p) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return {str(k).upper(): str(v).upper() for k, v in data.items()}
    except ValueError as e:
        raise ConfigError(
            f"UUID cache file {p} is not a valid MAC->UUID JSON mapping: {e}"
        )


def save_uuid_cache(path: str | Path, mapping: dict[str, str]) -> None:
    """Write the cache, creating parent directories if needed."""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump(dict(sorted(mapping.items())), f, indent=2)
        f.write("\n")


def learned_uuids(found_devices: dict[str, object]) -> dict[str, str]:
    """
    Extract cache-worthy entries from a scan result (uppercase MAC →
    BLEDevice). Only devices whose platform address differs from the MAC
    (i.e. macOS CoreBluetooth UUIDs) are returned.
    """
    return {
        mac: dev.address.upper()
        for mac, dev in found_devices.items()
        if dev.address.upper() != mac
    }
