"""Test the PowerView BLE API."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.backends.device import BLEDevice
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest

from custom_components.hunterdouglas_powerview_ble.api import (
    PowerViewBLE,
    PowerViewCommandError,
    ShadeCmd,
)

KEY = bytes(range(16))


def _api(home_key: bytes = b"", encrypted: bool = False) -> PowerViewBLE:
    with patch(
        "custom_components.hunterdouglas_powerview_ble.api.BleakClient",
        return_value=MagicMock(is_connected=False),
    ):
        api = PowerViewBLE(BLEDevice("AA:BB:CC:DD:EE:FF", "shade", None), home_key)
    api.encrypted = encrypted
    api._connect = AsyncMock()  # type: ignore[method-assign]
    return api


def _ack(api: PowerViewBLE, cipher: Cipher | None = None, error: int = 0):
    """Answer every write with an ACK for the frame just sent."""
    sent: list[bytes] = []

    async def write(_uuid, data, _response) -> None:
        plain = data
        if cipher is not None:
            dec = cipher.decryptor()
            plain = dec.update(data) + dec.finalize()
        sent.append(plain)
        resp = (int.from_bytes(plain[0:2], "little") & 0xFFEF).to_bytes(2, "little")
        resp += bytes([plain[2], 1, error])
        if cipher is not None:
            enc = cipher.encryptor()
            resp = enc.update(resp) + enc.finalize()
        api._notification_handler(None, bytearray(resp))

    api._client.write_gatt_char = write  # type: ignore[method-assign,assignment]
    return sent


async def test_sequence_counter_wraps() -> None:
    """More than 255 commands must not overflow the one-byte sequence id."""
    api = _api()
    sent = _ack(api)
    for _ in range(600):
        await api.stop()
    seq = [frame[2] for frame in sent]
    assert seq[:2] == [1, 2]
    assert seq[254:257] == [255, 1, 2]
    assert 0 not in seq


async def test_encrypted_roundtrip() -> None:
    """Commands are encrypted with the home key and ACKs decrypted."""
    api = _api(KEY, encrypted=True)
    assert api.has_key
    sent = _ack(api, Cipher(algorithms.AES(KEY), modes.CTR(bytes(16))))
    await api.set_position(42)
    assert sent[0][0:2] == ShadeCmd.SET_POSITION.value.to_bytes(2, "little")
    assert int.from_bytes(sent[0][4:6], "little") == 4200


async def test_wrong_key_raises() -> None:
    """A garbage ACK (wrong key) is reported, not swallowed."""
    api = _api(KEY, encrypted=True)
    _ack(api, Cipher(algorithms.AES(bytes(16)), modes.CTR(bytes(16))))
    with pytest.raises(PowerViewCommandError):
        await api.open()


async def test_error_code_raises() -> None:
    """A non-zero error code in the ACK raises."""
    api = _api()
    _ack(api, error=3)
    with pytest.raises(PowerViewCommandError, match="error #3"):
        await api.close()


@pytest.mark.parametrize("data", [b"", b"\xe7\x01\x01\x01"])
def test_short_response_raises(data: bytes) -> None:
    """Short responses raise instead of IndexError."""
    with pytest.raises(PowerViewCommandError, match="too short"):
        _api()._verify_response(data, 1, ShadeCmd.SET_POSITION)


async def test_disconnects_after_open() -> None:
    """open() releases the connection (proxy slot) when done."""
    api = _api()
    _ack(api)
    api.disconnect = AsyncMock()  # type: ignore[method-assign]
    await api.open()
    api.disconnect.assert_awaited()


async def test_dec_manufacturer_data() -> None:
    """Decode a V2 advertisement."""
    data = bytearray.fromhex("3412" + "06" + "a00f" + "00" + "00" + "00" + "c4")
    decoded = dict(PowerViewBLE.dec_manufacturer_data(data))
    assert decoded["current_position"] == 100.0
    assert decoded["home_id"] == 0x1234
    assert decoded["type_id"] == 6
    assert decoded["battery_level"] == 100
    assert decoded["low_power_mode"] is True
    assert PowerViewBLE.dec_manufacturer_data(bytearray(b"\x00")) == []


async def test_queued_caller_sees_failure() -> None:
    """A command queued behind a failing one is not reported as success."""
    api = _api()
    sent = _ack(api, error=1)
    ack = api._client.write_gatt_char

    async def slow_write(*args) -> None:
        await asyncio.sleep(0.01)
        await ack(*args)

    api._client.write_gatt_char = slow_write  # type: ignore[method-assign,assignment]
    first = asyncio.create_task(api.open())
    await asyncio.sleep(0)
    second = asyncio.create_task(api.close())
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(r, PowerViewCommandError) for r in results)
    assert len(sent) == 1


async def test_queued_command_drained() -> None:
    """A command queued while one is in flight is sent on the same link."""
    api = _api()
    sent = _ack(api)
    ack = api._client.write_gatt_char

    async def slow_write(*args) -> None:
        await asyncio.sleep(0.01)
        await ack(*args)

    api._client.write_gatt_char = slow_write  # type: ignore[method-assign,assignment]
    first = asyncio.create_task(api.open())
    await asyncio.sleep(0)
    await asyncio.gather(first, api.close())
    assert [int.from_bytes(f[4:6], "little") for f in sent] == [10000, 0]


async def test_queued_caller_sees_cancellation_error() -> None:
    """If the in-flight caller is cancelled, queued callers do not see success."""
    api = _api()
    started = asyncio.Event()

    async def hanging_write(*_args) -> None:
        started.set()
        await asyncio.Future()

    api._client.write_gatt_char = hanging_write  # type: ignore[method-assign,assignment]
    first = asyncio.create_task(api.open())
    await started.wait()
    second = asyncio.create_task(api.close())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(PowerViewCommandError, match="cancelled"):
        await second


async def test_command_queued_during_disconnect_is_sent() -> None:
    """A command arriving while disconnecting reconnects and runs under the lock."""
    api = _api()
    sent = _ack(api)
    disconnecting = asyncio.Event()
    resume_disconnect = asyncio.Event()

    async def slow_disconnect() -> None:
        if not disconnecting.is_set():
            disconnecting.set()
            await resume_disconnect.wait()

    api.disconnect = slow_disconnect  # type: ignore[method-assign]
    first = asyncio.create_task(api.open())
    await disconnecting.wait()
    second = asyncio.create_task(api.close())
    await asyncio.sleep(0)
    resume_disconnect.set()
    await asyncio.gather(first, second)
    assert [int.from_bytes(f[4:6], "little") for f in sent] == [10000, 0]


async def test_wake_first_aborted_by_stop() -> None:
    """A stop() issued during the wake_first delay cancels the second position send."""
    api = _api()
    sent = _ack(api)
    in_sleep = asyncio.Event()
    resume_sleep = asyncio.Event()

    async def fake_sleep(_delay: float) -> None:
        in_sleep.set()
        await resume_sleep.wait()

    with patch(
        "custom_components.hunterdouglas_powerview_ble.api.asyncio.sleep",
        side_effect=fake_sleep,
    ):
        open_task = asyncio.create_task(api.open(wake_first=True))
        await in_sleep.wait()
        await api.stop()
        resume_sleep.set()
        await open_task

    cmds = [int.from_bytes(f[0:2], "little") for f in sent]
    assert cmds == [ShadeCmd.SET_POSITION.value, ShadeCmd.STOP.value]
