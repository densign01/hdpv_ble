"""Test the config flow home key entry."""

from custom_components.hunterdouglas_powerview_ble.const import DOMAIN
from custom_components.hunterdouglas_powerview_ble.key_store import async_get_home_key
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

KEY_HEX = "000102030405060708090a0b0c0d0e0f"


async def test_enter_key(hass: HomeAssistant) -> None:
    """A pasted key is validated and stored."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert "enter_key" in result["menu_options"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "enter_key"}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"home_key": "not a key"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_home_key"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"home_key": KEY_HEX}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "home_key_saved"
    assert await async_get_home_key(hass) == bytes.fromhex(KEY_HEX)
