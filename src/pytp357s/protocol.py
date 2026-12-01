"""
Low-level BLE protocol implementation for ThermoPro TP357S sensors.

Reverse-engineered June 2026. See PROTOCOL.md in the repository for full
documentation of the wire format, including open questions and limitations.
"""

from __future__ import annotations

import asyncio
import datetime

from bleak import BleakClient, BleakScanner
from datetime import timezone

# ── BLE characteristic UUIDs ────────────────────────────────────────────────
UUID_NOTIFY = "00010203-0405-0607-0809-0a0b0c0d2b10"
UUID_WRITE = "00010203-0405-0607-0809-0a0b0c0d2b11"


# ── Device discovery ─────────────────────────────────────────────────────────


def mac_to_name_suffix(mac: str) -> str:
    """
    Compute the expected TP357S advertisement name suffix from a MAC address.

    The device advertises as "TP357S (XXXX)" where XXXX is the last two
    bytes of the MAC address, uppercase hex, no separator.

    >>> mac_to_name_suffix("F9:84:14:CB:2A:AA")
    '2AAA'
    """
    parts = mac.upper().split(":")
    return "".join(parts[-2:])


def _device_match_maps(
    addresses: list[str],
    uuid_map: dict[str, str] | None,
    match_names: bool,
) -> tuple[set[str], dict[str, str], dict[str, str]]:
    addresses_upper = {address.upper() for address in addresses}
    suffix_to_addr = (
        {mac_to_name_suffix(address): address.upper() for address in addresses}
        if match_names
        else {}
    )
    uuid_to_addr: dict[str, str] = {}
    if uuid_map:
        for mac in addresses_upper:
            uuid = uuid_map.get(mac)
            if uuid:
                uuid_to_addr[uuid.upper()] = mac
    return addresses_upper, uuid_to_addr, suffix_to_addr


def _match_device_address(
    device,
    addresses_upper: set[str],
    uuid_to_addr: dict[str, str],
    suffix_to_addr: dict[str, str],
) -> str | None:
    address = device.address.upper()
    if address in addresses_upper:
        return address
    if address in uuid_to_addr:
        return uuid_to_addr[address]
    if (
        device.name
        and device.name.startswith("TP357S (")
        and device.name.endswith(")")
    ):
        return suffix_to_addr.get(device.name[8:-1])
    return None


async def find_devices(
    addresses: list[str],
    scan_timeout: float = 20,
    verbose: bool = False,
    labels: dict[str, str] | None = None,
    uuid_map: dict[str, str] | None = None,
    match_names: bool = True,
    ble_scanner: BleakScanner | None = None,
) -> dict[str, object]:
    """
    Scan for multiple TP357S devices simultaneously.

    Runs a single BLE scan and matches each discovered device against the
    requested addresses by MAC address (Linux/Windows), by cached platform
    address from ``uuid_map`` (macOS CoreBluetooth UUIDs), or by TP357S name
    suffix (all platforms, required on macOS when no UUID is cached, since
    CoreBluetooth replaces MACs with UUIDs). Returns as soon as all requested
    devices are found, or after scan_timeout seconds.

    Args:
        uuid_map: optional mapping of uppercase MAC to the per-machine BLE
            address (see ``pytp357s.uuid_cache``); a cached address matches
            on the first advertising packet, without waiting for the device
            name to appear in a scan response.
        match_names: set to False to disable the TP357S name-suffix fallback
            and match only by MAC / cached address.
        ble_scanner: optional existing scanner; when provided, only its
            discovered-device cache is polled until all requested devices are
            found or ``scan_timeout`` expires; the scanner is not managed.

    Returns a dict mapping uppercase MAC address to the discovered BLEDevice.
    Addresses not found within the timeout are absent from the result.
    """
    addresses_upper, uuid_to_addr, suffix_to_addr = _device_match_maps(
        addresses, uuid_map, match_names
    )
    if ble_scanner is not None:
        found: dict[str, object] = {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + scan_timeout
        while True:
            for device in ble_scanner.discovered_devices:
                matched = _match_device_address(
                    device, addresses_upper, uuid_to_addr, suffix_to_addr
                )
                if matched and matched not in found:
                    found[matched] = device
                    if verbose:
                        remaining = len(addresses_upper) - len(found)
                        label = labels.get(matched, matched) if labels else matched
                        missing_note = f" ({remaining} still missing)" if remaining else ""
                        print(f"  [{label}] Found{missing_note}: {matched} - {device.name}")
            if len(found) == len(addresses_upper):
                return found
            remaining_time = deadline - loop.time()
            if remaining_time <= 0:
                return found
            await asyncio.sleep(min(0.1, remaining_time))

    found: dict[str, object] = {}
    all_found = asyncio.Event()

    def callback(device, _advertisement_data) -> None:
        if all_found.is_set():
            return
        matched = _match_device_address(
            device, addresses_upper, uuid_to_addr, suffix_to_addr
        )
        if matched and matched not in found:
            found[matched] = device
            if verbose:
                remaining = len(addresses_upper) - len(found)
                label = labels.get(matched, matched) if labels else matched
                missing_note = f" ({remaining} still missing)" if remaining else ""
                print(f"  [{label}] Found{missing_note}: {matched} - {device.name}")
            if len(found) == len(addresses_upper):
                all_found.set()

    async with BleakScanner(callback):
        try:
            await asyncio.wait_for(all_found.wait(), timeout=scan_timeout)
        except asyncio.TimeoutError:
            pass

    return found


# ── Command builders ─────────────────────────────────────────────────────────


def make_datetime_cmd(now: datetime.datetime | None = None) -> bytes:
    """
    Build the datetime-sync command (0xa5).

    This is a required handshake: the device will not respond to history
    requests until it has received a datetime sync on the current connection.
    """
    if now is None:
        now = datetime.datetime.now(timezone.utc)
    p = bytes(
        [
            0xA5,
            now.year % 100,
            now.month,
            now.day,
            now.hour,
            now.minute,
            now.second,
            now.weekday() + 1,
        ]
    )
    return p + bytes([sum(p) & 0xFF])


def make_history_cmds(count: int, now: datetime.datetime | None = None) -> tuple[bytes, bytes, bytes]:
    """
    Build the three-command sequence used to request history records.

    Args:
        count: number of records to request (16-bit, max 65535). The device
            returns however many records it actually has, up to ``count``.
        now: current datetime to embed in the request (defaults to now).

    Returns:
        (cmd1, cmd2, cmd3) — write these in order, ~200ms apart.
    """
    if now is None:
        now = datetime.datetime.now(timezone.utc)
    lo, hi = count & 0xFF, (count >> 8) & 0xFF
    cmd1 = bytes.fromhex("cccc0201000001046666")
    cmd2 = bytes.fromhex("cccc04000000046666")
    body = bytes(
        [
            0x01,
            0x09,
            0x00,
            0x00,
            0x00,
            now.year % 100,
            now.month,
            now.day,
            now.hour,
            now.minute,
            now.second,
            lo,
            hi,
        ]
    )
    cs = sum(body) & 0xFF
    cmd3 = b"\xcc\xcc" + body + bytes([cs]) + b"\x66\x66"
    return cmd1, cmd2, cmd3


# ── Response decoding ────────────────────────────────────────────────────────


def decode_history_response(chunks: list[bytes]) -> list[tuple[float, int]]:
    """
    Decode reassembled BLE notification chunks into a list of
    (temperature_celsius, humidity_percent) tuples, most-recent record first.
    """
    buf = b"".join(chunks)
    if buf[:2] != b"\xcc\xcc":
        return []
    buf = buf[2:]
    if buf[-2:] == b"\x66\x66":
        buf = buf[:-2]
    pairs_raw = buf[5:-1]  # skip 5-byte header and trailing checksum
    readings = []
    for i in range(len(pairs_raw) // 3):
        raw = pairs_raw[i * 3 : i * 3 + 3]
        temp = int.from_bytes(raw[0:2], "little", signed=True) / 10
        hum = raw[2]
        readings.append((temp, hum))
    return readings


def decode_live_response(data: bytes) -> tuple[float, int]:
    """
    Decode a live-reading notification (0xc2 packet) into
    (temperature_celsius, humidity_percent).

    Packet format: c2 00 00 TL TH HH XX
    """
    temp = int.from_bytes(data[3:5], "little", signed=True) / 10
    hum = data[5]
    return temp, hum


def assign_timestamps(
    readings: list[tuple[float, int]],
    fetch_time: datetime.datetime | None = None,
    interval_minutes: int = 1,
) -> list[tuple[datetime.datetime, float, int]]:
    """
    Assign timestamps to readings.

    Readings arrive most-recent-first, one record per ``interval_minutes``.
    Returns a list of (datetime, temp, hum) tuples, oldest first.
    """
    if fetch_time is None:
        fetch_time = datetime.datetime.now(timezone.utc).replace(second=0, microsecond=0)
    timestamped = [
        (fetch_time - datetime.timedelta(minutes=i * interval_minutes), t, h)
        for i, (t, h) in enumerate(readings)
    ]
    timestamped.reverse()
    return timestamped


# ── BLE communication ────────────────────────────────────────────────────────


async def ble_fetch_history(
    devices_info: list[dict],
    count: int | None,
    last_ts_map: dict[str, datetime.datetime | None],
    overlap: int,
    max_fetch_count: int,
    parallelism: int = 1,
    timeout: float = 120,
    scan_timeout: float = 20,
    verbose: bool = False,
    uuid_map: dict[str, str] | None = None,
    direct: bool = False,
    on_devices_found=None,
    ble_scanner: BleakScanner | None = None,
) -> dict[str, tuple[list[tuple[float, int]], datetime.datetime] | BaseException]:
    """
    Scan for and fetch history from multiple TP357S devices in parallel.

    Runs a single BLE scan for all requested addresses, then connects to each
    found device concurrently (up to ``parallelism`` simultaneous connections,
    enforced by a semaphore placed around BleakClient). The fetch count is
    computed inside the established connection, right before the first BLE
    write, so the elapsed-time calculation reflects the actual protocol start.

    Args:
        devices_info: list of dicts with keys ``address`` and ``label``.
        count: explicit record count override (None = derive from last_ts).
        last_ts_map: per-device last stored timestamp, keyed by uppercase address.
        overlap: extra records beyond elapsed time, for overlap verification.
        max_fetch_count: max records to request when no prior timestamp is known.
        parallelism: max simultaneous BLE connections.
        timeout: per-device BLE response timeout in seconds.
        scan_timeout: BLE discovery timeout in seconds.
        verbose: print per-device progress lines.
        uuid_map: optional uppercase-MAC → per-machine BLE address mapping
            (see ``pytp357s.uuid_cache``), used to match devices without
            waiting for their advertisement name.
        direct: don't wait for the scan to locate every device before
            connecting. A scan still runs, but each device's fetch starts as
            soon as that device is seen advertising at its cached address
            (or MAC), while discovery of the others continues in the
            background — an out-of-range device only fails its own fetch
            instead of delaying everyone by ``scan_timeout``. Matching is by
            address only (no TP357S name fallback), so on macOS every device
            must have an entry in ``uuid_map``.
        on_devices_found: optional callback receiving the dict of discovered
            devices (uppercase MAC → BLEDevice) after the collective scan;
            not called in ``direct`` mode.
        ble_scanner: optional existing scanner whose discovered-device cache
            is used instead of starting another discovery session.

    Returns:
        Dict mapping uppercase address to (readings, fetch_time) or an Exception.
    """
    addresses = [d["address"].upper() for d in devices_info]
    label_map = {d["address"].upper(): d.get("label", d["address"]) for d in devices_info}

    semaphore = asyncio.Semaphore(parallelism)
    results: dict[str, tuple | BaseException] = {}
    found_devices: dict[str, object] = {}

    if not direct:
        if verbose:
            if ble_scanner is None:
                print(f"Scanning for {len(addresses)} device(s)...")
            else:
                print(f"Checking provided scanner for {len(addresses)} device(s)...")

        found_devices.update(await find_devices(
            [d["address"] for d in devices_info],
            scan_timeout=scan_timeout,
            verbose=verbose,
            labels=label_map,
            uuid_map=uuid_map,
            match_names=True,
            ble_scanner=ble_scanner,
        ))
        if on_devices_found is not None:
            on_devices_found(found_devices)

        if verbose:
            missing = [a for a in addresses if a not in found_devices]
            if missing:
                missing_labels = [label_map.get(a, a) for a in missing]
                print(f"Found {len(found_devices)}/{len(addresses)}; not in range: {', '.join(missing_labels)}")
            else:
                print(f"All {len(addresses)} device(s) found.")

    async def _connect_and_fetch(address: str) -> None:
        label = label_map.get(address, address)
        prefix = f"[{label}] " if label else ""
        dev = found_devices.get(address)
        if dev is None:
            results[address] = RuntimeError("Device not found (not in range?)")
            return

        chunks: list[bytes] = []
        done = asyncio.Event()

        def on_notify(_sender, data: bytearray) -> None:
            d = bytes(data)
            if d[:2] == b"\xcc\xcc":
                chunks.clear()
                chunks.append(d)
            elif chunks:
                chunks.append(d)
            if chunks and chunks[-1][-2:] == b"\x66\x66":
                done.set()

        try:
            async with semaphore:
                async with BleakClient(dev, timeout=20) as client:
                    if verbose:
                        print(f"{prefix}Connected. Sending datetime sync...")
                    await client.write_gatt_char(UUID_WRITE, make_datetime_cmd(), response=False)
                    await asyncio.sleep(1)

                    await client.start_notify(UUID_NOTIFY, on_notify)

                    # Compute fetch count now, inside the established connection,
                    # so `now` accurately reflects the start of the protocol exchange.
                    now = datetime.datetime.now(timezone.utc)
                    fetch_time = now.replace(second=0, microsecond=0)
                    last_ts = last_ts_map.get(address)
                    interval_minutes = 1
                    if count is not None:
                        fetch_count = count
                    elif last_ts is not None:
                        elapsed = max(1, int((fetch_time - last_ts).total_seconds() / 60 / interval_minutes))
                        fetch_count = elapsed + overlap
                    else:
                        fetch_count = max_fetch_count

                    if verbose:
                        print(f"{prefix}Requesting {fetch_count} records...")

                    for cmd in make_history_cmds(fetch_count, now=now):
                        await client.write_gatt_char(UUID_WRITE, cmd, response=False)
                        await asyncio.sleep(0.2)

                    try:
                        await asyncio.wait_for(done.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        raise RuntimeError(
                            f"Response timed out after {timeout}s "
                            f"({len(chunks)} chunks received). "
                            f"Try a larger --timeout."
                        )
                    finally:
                        await client.stop_notify(UUID_NOTIFY)

            readings = decode_history_response(chunks)
            if not readings:
                raise RuntimeError("Response received but contained no valid readings.")
            if verbose:
                print(f"{prefix}Received {len(readings)} records.")
            results[address] = (readings, fetch_time)
        except Exception as e:  # noqa: BLE001
            results[address] = e

    if not direct:
        tasks = [asyncio.create_task(_connect_and_fetch(addr)) for addr in addresses]
        await asyncio.gather(*tasks)
        return results

    if ble_scanner is not None:
        async def _wait_cached_device_and_fetch(address: str) -> None:
            found = await find_devices(
                [address],
                scan_timeout=scan_timeout,
                verbose=verbose,
                labels=label_map,
                uuid_map=uuid_map,
                match_names=False,
                ble_scanner=ble_scanner,
            )
            device = found.get(address.upper())
            if device is None:
                results[address] = RuntimeError(
                    f"Not seen advertising within {scan_timeout:.0f}s. The device "
                    f"may be out of range, or its cached UUID may be stale — "
                    f"re-run without --direct-from-cache (with --uuid-cache) to "
                    f"rescan and refresh the cache."
                )
                return
            found_devices[address] = device
            await _connect_and_fetch(address)

        await asyncio.gather(
            *[
                asyncio.create_task(_wait_cached_device_and_fetch(address))
                for address in addresses
            ]
        )
        return results

    # ── Direct mode: dispatch each fetch as soon as its device is seen ──────
    scan_addr_to_mac = {(uuid_map or {}).get(a, a).upper(): a for a in addresses}
    seen_events = {a: asyncio.Event() for a in addresses}
    all_found = asyncio.Event()

    def scan_callback(device, _advertisement_data) -> None:
        mac = scan_addr_to_mac.get(device.address.upper())
        if mac is None or mac in found_devices:
            return
        found_devices[mac] = device
        if verbose:
            label = label_map.get(mac, mac)
            print(f"  [{label}] Seen advertising: {device.address}")
        seen_events[mac].set()
        if len(found_devices) == len(seen_events):
            all_found.set()

    async def _wait_and_fetch(address: str) -> None:
        try:
            await asyncio.wait_for(seen_events[address].wait(), timeout=scan_timeout)
        except asyncio.TimeoutError:
            results[address] = RuntimeError(
                f"Not seen advertising within {scan_timeout:.0f}s. The device "
                f"may be out of range, or its cached UUID may be stale — "
                f"re-run without --direct-from-cache (with --uuid-cache) to "
                f"rescan and refresh the cache."
            )
            return
        await _connect_and_fetch(address)

    async with BleakScanner(scan_callback):
        tasks = [asyncio.create_task(_wait_and_fetch(addr)) for addr in addresses]
        # Keep scanning until every device has been seen (or the timeout
        # elapses); fetches for already-seen devices proceed concurrently.
        try:
            await asyncio.wait_for(all_found.wait(), timeout=scan_timeout)
        except asyncio.TimeoutError:
            pass
    await asyncio.gather(*tasks)

    return results


async def ble_fetch_live(
    address: str,
    timeout: float = 10,
    scan_timeout: float = 20,
    uuid_map: dict[str, str] | None = None,
    direct: bool = False,
    on_devices_found=None,
) -> tuple[float, int]:
    """
    Connect to a TP357S device and fetch a single live reading.

    Args:
        uuid_map: optional uppercase-MAC → per-machine BLE address mapping
            (see ``pytp357s.uuid_cache``).
        direct: match only by MAC / cached address (no TP357S name fallback);
            on macOS this requires an entry in ``uuid_map``.
        on_devices_found: optional callback receiving the scan result
            (uppercase MAC → BLEDevice); not called in ``direct`` mode.

    Returns:
        (temperature_celsius, humidity_percent)

    Raises:
        RuntimeError if the device cannot be found or no reading arrives.
    """
    received: list[bytes] = []
    done = asyncio.Event()

    def on_notify(_sender, data: bytearray) -> None:
        d = bytes(data)
        if d[0] == 0xC2 and len(d) >= 6:
            received.append(d)
            done.set()

    found = await find_devices(
        [address],
        scan_timeout=scan_timeout,
        uuid_map=uuid_map,
        match_names=not direct,
    )
    if not direct and on_devices_found is not None:
        on_devices_found(found)
    dev = found.get(address.upper())
    if not dev:
        if direct:
            raise RuntimeError(
                f"Not seen advertising within {scan_timeout:.0f}s. The device "
                f"may be out of range, or its cached UUID may be stale — "
                f"re-run without --direct-from-cache (with --uuid-cache) to "
                f"rescan and refresh the cache."
            )
        raise RuntimeError("Device not found (not in range?)")

    async with BleakClient(dev, timeout=20) as client:
        await client.start_notify(UUID_NOTIFY, on_notify)
        await client.write_gatt_char(UUID_WRITE, make_datetime_cmd(), response=False)
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("No live reading received within timeout.")
        finally:
            await client.stop_notify(UUID_NOTIFY)

    return decode_live_response(received[0])
