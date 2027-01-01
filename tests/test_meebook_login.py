"""Tests for the repair issue that asks the user to log in at Meebook."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from aula import ProviderLoginRequiredError, ProviderRejectedError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hass_aula.const import CONF_WIDGETS, DOMAIN, WIDGET_MEEBOOK

from .conftest import make_widget_config_entry

LOGIN_REQUIRED = ProviderLoginRequiredError(
    "Meebook asks the guardian to log in there once",
    400,
    widget_id=WIDGET_MEEBOOK,
    provider_message='unilogin "guardian-1", skal du først logge ind på Meebook',
)


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"meebook_login_{entry.entry_id}")


async def _set_up(
    hass: HomeAssistant, client: AsyncMock, error: Exception
) -> MockConfigEntry:
    client.widgets.get_meebook_weekplan.side_effect = error
    entry = make_widget_config_entry([WIDGET_MEEBOOK])
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def test_the_issue_goes_away_once_meebook_answers(
    hass: HomeAssistant, mock_aula_client: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _set_up(hass, mock_aula_client, LOGIN_REQUIRED)

    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "meebook_login"
    assert issue.translation_placeholders == {"account": entry.title}
    assert "Meebook asks the guardian to log in there once" in caplog.text
    assert "Error communicating with Aula API" not in caplog.text
    assert "guardian-1" not in caplog.text

    mock_aula_client.widgets.get_meebook_weekplan.side_effect = None
    await entry.runtime_data.meebook_coordinator.async_refresh()

    assert _issue(hass, entry) is None


async def test_another_rejection_raises_no_issue(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    error = ProviderRejectedError("HTTP 400", 400, widget_id=WIDGET_MEEBOOK)
    entry = await _set_up(hass, mock_aula_client, error)

    assert _issue(hass, entry) is None


async def test_deselecting_meebook_deletes_the_issue(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    entry = await _set_up(hass, mock_aula_client, LOGIN_REQUIRED)

    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_WIDGETS: []})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None


async def test_removing_the_entry_deletes_the_issue(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    entry = await _set_up(hass, mock_aula_client, LOGIN_REQUIRED)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None
