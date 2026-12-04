"""Test PowerView gateway helpers."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.hunterdouglas_powerview_ble.gateway import (
    GatewayError,
    _frame,
    _normalize_host,
    extract_home_key,
    probe_gateway,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("powerview-g3.local", "http://powerview-g3.local"),
        ("192.168.1.50/", "http://192.168.1.50"),
        ("https://gw.example.com/", "https://gw.example.com"),
    ],
)
def test_normalize_host_valid(raw: str, expected: str) -> None:
    """Accept bare hostnames, IPs, and HTTP(S) URLs."""
    assert _normalize_host(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "ftp://powerview-g3.local", "javascript:alert(1)", "http://"],
)
def test_normalize_host_invalid(raw: str) -> None:
    """Reject empty hosts, non-HTTP schemes, and URLs without a hostname."""
    with pytest.raises(GatewayError):
        _normalize_host(raw)


def _mock_response(payload: object) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(return_value=payload)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


async def test_probe_gateway_uses_shared_session() -> None:
    """probe_gateway uses the provided aiohttp session."""
    session = MagicMock()
    session.get.return_value = _mock_response(
        [{"bleName": "SHADE1", "name": "TGl2aW5nIFJvb20="}]
    )
    info = await probe_gateway("powerview-g3.local", session=session)
    assert info == {
        "host": "http://powerview-g3.local",
        "shade_count": 1,
        "sample_name": "Living Room",
    }
    session.get.assert_called_once()


async def test_extract_home_key_uses_params_and_shared_session() -> None:
    """extract_home_key encodes bleName via params= and uses the provided session."""
    key = bytes(range(16))
    reply = _frame(251, 18, 1, b"\x00" + key).hex()
    session = MagicMock()
    session.get.return_value = _mock_response([{"bleName": "SHADE&1"}])
    session.post.return_value = _mock_response(
        {"err": 0, "responses": [{"hex": reply}]}
    )

    result = await extract_home_key("http://powerview-g3.local", session=session)
    assert result == key.hex()
    _, kwargs = session.post.call_args
    assert kwargs["params"] == {"shades": "SHADE&1"}
