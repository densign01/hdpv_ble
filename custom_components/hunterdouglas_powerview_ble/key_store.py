"""Persistent storage for the PowerView AES home key.

The key is the only piece of per-installation configuration the integration
needs that isn't already a config entry, and it must survive HACS updates
(which overwrite const.py and the rest of the integration source tree).

Stored in HA's `.storage/` directory under the integration's domain — a
single JSON document that holds the hex-encoded 16-byte key.
"""

from __future__ import annotations

from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER

STORAGE_VERSION: Final[int] = 1
STORAGE_KEY: Final[str] = DOMAIN  # → .storage/hunterdouglas_powerview_ble
STORAGE_DATA_KEY: Final[str] = f"{DOMAIN}_key_store"
# value reported by the cloud/gateway for a home that has no key
NO_KEY_SENTINEL: Final[bytes] = bytes.fromhex("00112233445566778899AABBCCDDEEFF")


class HomeKeyStore:
    """Async wrapper around an HA Store for the home key."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store."""
        self._store: Store[dict[str, str]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, private=True
        )
        self._cache: bytes | None = None
        self._loaded: bool = False

    async def async_load(self) -> bytes | None:
        """Load the persisted key. Returns None if not set."""
        if self._loaded:
            return self._cache
        data = await self._store.async_load()
        self._loaded = True
        if not data:
            return None
        hex_key = data.get("home_key", "")
        if not hex_key:
            return None
        try:
            key = bytes.fromhex(hex_key)
        except ValueError:
            LOGGER.warning("Stored home key is not valid hex; ignoring")
            return None
        if len(key) != 16:
            LOGGER.warning(
                "Stored home key is %d bytes, expected 16; ignoring", len(key)
            )
            return None
        self._cache = key
        return key

    async def async_save(self, key: bytes) -> None:
        """Persist a 16-byte home key."""
        if len(key) != 16:
            raise ValueError(f"Home key must be 16 bytes, got {len(key)}")
        await self._store.async_save({"home_key": key.hex()})
        self._cache = key
        self._loaded = True
        LOGGER.info("Saved PowerView home key to %s", STORAGE_KEY)

    async def async_clear(self) -> None:
        """Forget the stored key."""
        await self._store.async_remove()
        self._cache = None
        self._loaded = True


def get_key_store(hass: HomeAssistant) -> HomeKeyStore:
    """Return the shared key store, so the file is read only once."""
    store: HomeKeyStore | None = hass.data.get(STORAGE_DATA_KEY)
    if store is None:
        store = hass.data[STORAGE_DATA_KEY] = HomeKeyStore(hass)
    return store


async def async_get_home_key(hass: HomeAssistant) -> bytes | None:
    """One-shot helper: load the key (creating the store if needed)."""
    return await get_key_store(hass).async_load()


def parse_home_key(value: str) -> bytes:
    r"""Parse a home key typed or pasted by the user, raise ValueError if invalid.

    Accepts plain hex as printed by scripts/get_home_key.py as well as the
    escaped form logged by the shade emulator (\xx\xx...), with optional
    whitespace, colon or dash separators.
    """
    cleaned: str = value.strip().lower()
    for sep in ("\\x", "0x", " ", ":", "-"):
        cleaned = cleaned.replace(sep, "")
    key: bytes = bytes.fromhex(cleaned)
    if len(key) != 16:
        raise ValueError(f"Home key must be 16 bytes, got {len(key)}")
    if key == NO_KEY_SENTINEL:
        raise ValueError("Home key is the placeholder value of a home without key")
    return key
