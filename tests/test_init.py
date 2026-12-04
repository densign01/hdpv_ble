"""Test integration entry lifecycle helpers."""

from types import SimpleNamespace

from custom_components.hunterdouglas_powerview_ble import async_migrate_entry


async def test_migrate_entry_version_handling() -> None:
    """Version 1 succeeds; future versions cannot be downgraded."""
    assert await async_migrate_entry(None, SimpleNamespace(version=1)) is True  # type: ignore[arg-type]
    assert await async_migrate_entry(None, SimpleNamespace(version=2)) is False  # type: ignore[arg-type]
