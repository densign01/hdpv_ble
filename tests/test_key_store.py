"""Test home key parsing and storage."""

import pytest

from custom_components.hunterdouglas_powerview_ble.key_store import (
    async_get_home_key,
    get_key_store,
    parse_home_key,
)
from homeassistant.core import HomeAssistant

KEY_HEX = "000102030405060708090a0b0c0d0e0f"


@pytest.mark.parametrize(
    "value",
    [
        KEY_HEX,
        KEY_HEX.upper(),
        f"  {KEY_HEX}\n",
        ":".join(KEY_HEX[i : i + 2] for i in range(0, 32, 2)),
        "".join(f"\\x{KEY_HEX[i : i + 2]}" for i in range(0, 32, 2)),
    ],
)
def test_parse_home_key(value: str) -> None:
    """Accept the formats printed by the cloud script and the emulator."""
    assert parse_home_key(value) == bytes.fromhex(KEY_HEX)


@pytest.mark.parametrize(
    "value", ["", "abc", KEY_HEX[:-2], KEY_HEX + "00", "00112233445566778899AABBCCDDEEFF"]
)
def test_parse_home_key_invalid(value: str) -> None:
    """Reject wrong lengths, non-hex and the no-key sentinel."""
    with pytest.raises(ValueError, match="."):
        parse_home_key(value)


async def test_store_roundtrip(hass: HomeAssistant) -> None:
    """The key store is shared and persists the key."""
    assert get_key_store(hass) is get_key_store(hass)
    assert await async_get_home_key(hass) is None
    await get_key_store(hass).async_save(bytes.fromhex(KEY_HEX))
    assert await async_get_home_key(hass) == bytes.fromhex(KEY_HEX)
