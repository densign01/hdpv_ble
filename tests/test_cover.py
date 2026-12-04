"""Test the cover position jump filter."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from custom_components.hunterdouglas_powerview_ble.cover import PowerViewCover
from homeassistant.components.bluetooth.passive_update_coordinator import (
    PassiveBluetoothCoordinatorEntity,
)


def _cover(*, data_available: bool = True) -> tuple[PowerViewCover, AsyncMock]:
    cover = PowerViewCover.__new__(PowerViewCover)
    open_mock = AsyncMock()
    cover._coord = SimpleNamespace(
        data={},
        data_available=data_available,
        api=SimpleNamespace(
            open=open_mock,
            close=AsyncMock(),
            set_position=AsyncMock(),
        ),
    )  # type: ignore[assignment]
    cover.entity_id = "cover.test"
    cover._target_position = None
    cover._target_set_at = None
    cover._pinned_direction = None
    cover._last_position = None
    cover._last_position_change_ts = None
    cover._last_accepted_ts = None
    cover._rejected_position = None
    return cover, open_mock


def _advert(cover: PowerViewCover, pos: float, now: float) -> None:
    cover._coord.data["current_position"] = pos
    with (
        patch(
            "custom_components.hunterdouglas_powerview_ble.cover.time.monotonic",
            return_value=now,
        ),
        patch.object(PassiveBluetoothCoordinatorEntity, "_handle_coordinator_update"),
    ):
        cover._handle_coordinator_update()


def test_single_spurious_jump_rejected() -> None:
    """One outlier advert mid-move is dropped and does not leak via current_cover_position."""
    cover, _ = _cover()
    _advert(cover, 100, 0.0)
    _advert(cover, 0, 1.0)
    assert cover._last_position == 100
    assert cover.current_cover_position == 100
    _advert(cover, 95, 2.0)
    assert cover._last_position == 95
    assert cover.current_cover_position == 95


def test_real_large_move_accepted() -> None:
    """A real 0 -> 100 move with missed adverts must not freeze the state."""
    cover, _ = _cover()
    _advert(cover, 0, 0.0)
    _advert(cover, 100, 1.0)
    assert cover._last_position == 0
    assert cover.current_cover_position == 0
    _advert(cover, 100, 2.0)
    assert cover._last_position == 100
    assert cover.current_cover_position == 100


def test_unrelated_consecutive_outliers_rejected() -> None:
    """Two consecutive jumps that disagree with each other are not accepted."""
    cover, _ = _cover()
    _advert(cover, 100, 0.0)
    _advert(cover, 0, 1.0)
    assert cover._last_position == 100
    _advert(cover, 45, 2.0)
    assert cover._last_position == 100
    assert cover.current_cover_position == 100


def test_large_move_after_quiet_period_accepted() -> None:
    """A jump after a long advert gap is accepted immediately."""
    cover, _ = _cover()
    _advert(cover, 0, 0.0)
    _advert(cover, 100, 60.0)
    assert cover._last_position == 100
    assert cover.current_cover_position == 100


async def test_stale_position_does_not_skip_command() -> None:
    """When assumed_state is True, open/close/set_position still send BLE commands."""
    stale, stale_open = _cover(data_available=False)
    stale._last_position = 100
    with patch.object(stale, "async_write_ha_state"):
        await stale.async_open_cover()
    stale_open.assert_awaited_once()

    fresh, fresh_open = _cover(data_available=True)
    fresh._last_position = 100
    with patch.object(fresh, "async_write_ha_state"):
        await fresh.async_open_cover()
    fresh_open.assert_not_awaited()
