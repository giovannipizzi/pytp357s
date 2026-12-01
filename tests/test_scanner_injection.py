import asyncio

import pytest

from pytp357s import fetcher, protocol


ADDRESS = "F9:84:14:CB:2A:AA"


class FakeDevice:
    def __init__(self, address=ADDRESS, name="TP357S (2AAA)"):
        self.address = address
        self.name = name


class FakeScanner:
    def __init__(self, callback=None, devices=None):
        self.callback = callback
        self.discovered_devices = devices or []
        self.started = 0
        self.stopped = 0

    async def __aenter__(self):
        self.started += 1
        if self.callback:
            self.callback(FakeDevice(), None)
        return self

    async def __aexit__(self, *_exc):
        self.stopped += 1


class FakeClient:
    def __init__(self, device, **_kwargs):
        self.device = device

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def write_gatt_char(self, *_args, **_kwargs):
        return None

    async def start_notify(self, _uuid, callback):
        callback(None, bytearray(b"\xcc\xcc\x66\x66"))

    async def stop_notify(self, _uuid):
        return None


def _run_fetch(monkeypatch, ble_scanner=None, direct=False, address=ADDRESS):
    clients = []

    def client_factory(device, **kwargs):
        client = FakeClient(device, **kwargs)
        clients.append(client)
        return client

    async def no_sleep(_delay):
        return None

    monkeypatch.setattr(protocol, "BleakClient", client_factory)
    monkeypatch.setattr(protocol, "decode_history_response", lambda _chunks: [(21.5, 50)])
    monkeypatch.setattr(protocol.asyncio, "sleep", no_sleep)

    results = asyncio.run(
        protocol.ble_fetch_history(
            [{"address": address, "label": "sensor"}],
            count=1,
            last_ts_map={ADDRESS: None},
            overlap=0,
            max_fetch_count=1,
            timeout=0.1,
            scan_timeout=0.1,
            direct=direct,
            ble_scanner=ble_scanner,
        )
    )
    return results, clients


def test_history_fetch_without_scanner_keeps_discovery(monkeypatch):
    scanners = []

    def scanner_factory(callback):
        scanner = FakeScanner(callback=callback)
        scanners.append(scanner)
        return scanner

    monkeypatch.setattr(protocol, "BleakScanner", scanner_factory)

    results, clients = _run_fetch(monkeypatch)

    assert ADDRESS in results
    assert scanners[0].started == 1
    assert scanners[0].stopped == 1
    assert clients[0].device.address == ADDRESS


def test_history_fetch_reuses_supplied_scanner_cache(monkeypatch):
    device = FakeDevice()
    scanner = FakeScanner(devices=[device])

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("A supplied scanner must not trigger another scan")

    monkeypatch.setattr(protocol, "BleakScanner", unexpected_scan)

    results, clients = _run_fetch(monkeypatch, ble_scanner=scanner)

    assert ADDRESS in results
    assert clients[0].device is device
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_history_fetch_with_injected_scanner_bypasses_direct_scan(monkeypatch):
    device = FakeDevice()
    scanner = FakeScanner(devices=[device])

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("A supplied scanner must not trigger another scan")

    monkeypatch.setattr(protocol, "BleakScanner", unexpected_scan)

    results, clients = _run_fetch(monkeypatch, ble_scanner=scanner, direct=True)

    assert ADDRESS in results
    assert clients[0].device is device
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_injected_direct_mode_matches_lowercase_requested_mac(monkeypatch):
    device = FakeDevice(address=ADDRESS.upper())
    scanner = FakeScanner(devices=[device])

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("A supplied scanner must not trigger another scan")

    monkeypatch.setattr(protocol, "BleakScanner", unexpected_scan)

    results, clients = _run_fetch(
        monkeypatch, ble_scanner=scanner, direct=True, address=ADDRESS.lower()
    )

    assert ADDRESS in results
    assert clients[0].device is device
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_direct_mode_without_injected_scanner_keeps_scanning(monkeypatch):
    scanners = []

    def scanner_factory(callback):
        scanner = FakeScanner(callback=callback)
        scanners.append(scanner)
        return scanner

    monkeypatch.setattr(protocol, "BleakScanner", scanner_factory)

    results, clients = _run_fetch(monkeypatch, direct=True)

    assert ADDRESS in results
    assert scanners[0].started == 1
    assert scanners[0].stopped == 1
    assert clients[0].device.address == ADDRESS


def test_injected_scanner_waits_for_delayed_cache_entry():
    device = FakeDevice()
    scanner = FakeScanner()

    async def find_after_advertisement():
        await asyncio.sleep(0.03)
        scanner.discovered_devices.append(device)

    async def run():
        discovery = asyncio.create_task(find_after_advertisement())
        found = await protocol.find_devices(
            [ADDRESS], scan_timeout=0.5, ble_scanner=scanner
        )
        await discovery
        return found

    found = asyncio.run(run())

    assert found[ADDRESS] is device
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_injected_scanner_waits_until_timeout_for_missing_device():
    scanner = FakeScanner()

    found = asyncio.run(
        protocol.find_devices([ADDRESS], scan_timeout=0.02, ble_scanner=scanner)
    )

    assert found == {}
    assert scanner.started == 0
    assert scanner.stopped == 0


@pytest.mark.parametrize("direct", [False, True])
def test_injected_scanner_wait_is_cancellable(monkeypatch, direct):
    scanner = FakeScanner()

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("A supplied scanner must not trigger another scan")

    monkeypatch.setattr(protocol, "BleakScanner", unexpected_scan)

    async def run():
        task = asyncio.create_task(
            protocol.ble_fetch_history(
                [{"address": ADDRESS, "label": "sensor"}],
                count=1,
                last_ts_map={ADDRESS: None},
                overlap=0,
                max_fetch_count=1,
                scan_timeout=10,
                direct=direct,
                ble_scanner=scanner,
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_injected_scanner_preserves_address_uuid_and_name_matching():
    address_device = FakeDevice()
    uuid_device = FakeDevice(address="CB-UUID", name="unmatched")
    named_device = FakeDevice(address="OTHER")

    async def run():
        address_result = await protocol.find_devices(
            [ADDRESS],
            scan_timeout=0.1,
            ble_scanner=FakeScanner(devices=[address_device]),
        )
        uuid_result = await protocol.find_devices(
            [ADDRESS],
            scan_timeout=0.1,
            uuid_map={ADDRESS: "CB-UUID"},
            ble_scanner=FakeScanner(devices=[uuid_device]),
        )
        name_result = await protocol.find_devices(
            [ADDRESS],
            scan_timeout=0.1,
            ble_scanner=FakeScanner(devices=[named_device]),
        )
        no_name_result = await protocol.find_devices(
            [ADDRESS],
            scan_timeout=0.01,
            match_names=False,
            ble_scanner=FakeScanner(devices=[named_device]),
        )
        return address_result, uuid_result, name_result, no_name_result

    address_result, uuid_result, name_result, no_name_result = asyncio.run(run())

    assert address_result[ADDRESS] is address_device
    assert uuid_result[ADDRESS] is uuid_device
    assert name_result[ADDRESS] is named_device
    assert no_name_result == {}


def test_missing_device_in_supplied_scanner_is_controlled_failure(monkeypatch):
    scanner = FakeScanner()

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("A supplied scanner must not trigger another scan")

    monkeypatch.setattr(protocol, "BleakScanner", unexpected_scan)

    results, clients = _run_fetch(monkeypatch, ble_scanner=scanner)

    assert isinstance(results[ADDRESS], RuntimeError)
    assert str(results[ADDRESS]) == "Device not found (not in range?)"
    assert clients == []
    assert scanner.started == 0
    assert scanner.stopped == 0


def test_process_devices_forwards_scanner_to_history(monkeypatch):
    scanner = FakeScanner()
    captured = {}

    async def fake_fetch_history(*_args, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(fetcher.protocol, "ble_fetch_history", fake_fetch_history)

    asyncio.run(
        fetcher.process_devices(
            devices={"sensor": {"mac": ADDRESS}},
            live=False,
            db_path=None,
            incremental=False,
            count=1,
            overlap=0,
            timeout=1,
            scan_timeout=1,
            parallelism=1,
            force=False,
            max_fetch_count=1,
            ble_scanner=scanner,
        )
    )

    assert captured["ble_scanner"] is scanner
