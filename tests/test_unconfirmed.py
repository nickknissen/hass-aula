"""Tests for keeping and reporting what Aula sent in an unconfirmed shape."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from aula import AulaConnectionError, UnconfirmedKind
from aula.models.unconfirmed import report_unconfirmed
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration

from custom_components.hass_aula.const import DOMAIN
from custom_components.hass_aula.diagnostics import async_get_config_entry_diagnostics

from .conftest import make_config_entry, mock_daily_overview

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

UNKNOWN_STATUS = {"status": 11}


def _overview_reporting(*samples: dict[str, Any]) -> AsyncMock:
    """Answer like get_daily_overview, reporting ``samples`` as aula would."""

    async def overview(*_args: Any) -> Any:
        for sample in samples:
            report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, sample)
        return mock_daily_overview()

    return AsyncMock(side_effect=overview)


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"unconfirmed_shape_{entry.entry_id}"
    )


def _store_key(entry: MockConfigEntry) -> str:
    return f"{DOMAIN}.{entry.entry_id}.unconfirmed"


async def _set_up(hass: HomeAssistant) -> MockConfigEntry:
    entry = make_config_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_no_issue_without_unconfirmed_shapes(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    """A poll that met nothing unconfirmed raises no issue."""
    del mock_aula_client
    entry = await _set_up(hass)

    assert _issue(hass, entry) is None
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["unconfirmed"]["shapes"] == {}


async def test_a_reported_shape_raises_an_issue_and_reaches_diagnostics(
    hass: HomeAssistant, mock_aula_client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The sample outlives the poll, in the store and in the diagnostics."""
    mock_aula_client.get_daily_overview = _overview_reporting(UNKNOWN_STATUS)

    entry = await _set_up(hass)

    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "unconfirmed_shape"
    assert issue.translation_placeholders == {
        "account": entry.title,
        "kinds": "presence_status",
    }
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    kept = diagnostics["unconfirmed"]["shapes"]["presence_status"]
    assert kept["sample"] == UNKNOWN_STATUS
    assert hass_storage[_store_key(entry)]["data"]["shapes"]["presence_status"] == kept


async def test_only_the_first_sample_of_a_kind_is_kept(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    """One sample per kind is enough to confirm it, and bounds what is kept."""
    mock_aula_client.get_daily_overview = _overview_reporting(
        UNKNOWN_STATUS, {"status": 12}
    )
    entry = await _set_up(hass)

    await entry.runtime_data.presence_coordinator.async_refresh()

    shapes = entry.runtime_data.unconfirmed.as_dict()["shapes"]
    assert shapes["presence_status"]["sample"] == UNKNOWN_STATUS


async def test_a_failed_poll_still_keeps_what_it_met(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    """A shape met before the poll failed is as unconfirmed as one in a good poll."""
    entry = await _set_up(hass)

    async def report_then_fail(*_args: Any) -> Any:
        report_unconfirmed(UnconfirmedKind.PRESENCE_STATUS, UNKNOWN_STATUS)
        msg = "Aula is down"
        raise AulaConnectionError(msg)

    mock_aula_client.get_daily_overview = AsyncMock(side_effect=report_then_fail)
    await entry.runtime_data.presence_coordinator.async_refresh()

    assert _issue(hass, entry) is not None


async def test_samples_survive_a_restart_of_the_same_version(
    hass: HomeAssistant, mock_aula_client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The issue stays up after a restart until the integration is updated."""
    del mock_aula_client
    entry = make_config_entry()
    hass_storage[_store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": _store_key(entry),
        "data": {
            "integration_version": await _integration_version(hass),
            "shapes": {"message_type": {"first_seen": "x", "sample": {"a": 1}}},
        },
    }
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is not None
    assert list(entry.runtime_data.unconfirmed.as_dict()["shapes"]) == ["message_type"]


async def test_samples_from_an_older_version_are_dropped(
    hass: HomeAssistant, mock_aula_client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The version in use may already read the shape, and reports it again if not."""
    del mock_aula_client
    entry = make_config_entry()
    hass_storage[_store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": _store_key(entry),
        "data": {
            "integration_version": "0.0.1",
            "shapes": {"message_type": {"first_seen": "x", "sample": {"a": 1}}},
        },
    }
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None
    assert entry.runtime_data.unconfirmed.as_dict()["shapes"] == {}


async def test_removing_the_entry_deletes_samples_and_issue(
    hass: HomeAssistant, mock_aula_client: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    mock_aula_client.get_daily_overview = _overview_reporting(UNKNOWN_STATUS)
    entry = await _set_up(hass)
    assert _store_key(entry) in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert _issue(hass, entry) is None
    assert _store_key(entry) not in hass_storage


async def _integration_version(hass: HomeAssistant) -> str:
    return str((await async_get_integration(hass, DOMAIN)).version)
