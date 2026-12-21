"""Tests for keeping and reporting what Aula sent in an unconfirmed shape."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from aula import AulaConnectionError, UnconfirmedKind
from aula.models.presence_template import DayTemplate
from aula.models.unconfirmed import report_unconfirmed
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration

from custom_components.hass_aula.const import DOMAIN
from custom_components.hass_aula.coordinator import AulaMeebookCoordinator
from custom_components.hass_aula.data import WidgetContext
from custom_components.hass_aula.diagnostics import async_get_config_entry_diagnostics

from .conftest import (
    make_config_entry,
    mock_daily_overview,
    mock_day_template,
    mock_meebook_student_plan,
    mock_presence_week,
    mock_profile,
)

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


async def test_a_planned_day_with_an_unknown_activity_type_is_reported(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    """The calendar leaves such a day out, so the report is the only trace of it."""
    day = DayTemplate(
        by_date="2024-01-15",
        activity_type=9,
        exit_with="Værge Et",
        _raw={"byDate": "2024-01-15", "activityType": 9, "exitWith": "Værge Et"},
    )
    mock_aula_client.get_presence_templates = AsyncMock(
        return_value=[mock_presence_week(1, [day])]
    )

    entry = await _set_up(hass)

    shapes = entry.runtime_data.unconfirmed.as_dict()["shapes"]
    assert shapes["activity_type"]["sample"] == {
        "activityType": 9,
        "day": {
            "byDate": "<text like 9999-99-99>",
            "activityType": 9,
            "exitWith": "<text, 8 characters>",
        },
    }


async def test_a_known_activity_type_is_not_reported(
    hass: HomeAssistant, mock_aula_client: AsyncMock
) -> None:
    mock_aula_client.get_presence_templates = AsyncMock(
        return_value=[mock_presence_week(1, [mock_day_template()])]
    )

    entry = await _set_up(hass)

    assert "activity_type" not in entry.runtime_data.unconfirmed.as_dict()["shapes"]


async def _meebook_reports(hass: HomeAssistant, *names: str) -> list[Any]:
    """Poll Meebook with a plan per name, and return what the poll reported."""
    client = AsyncMock()
    client.widgets = MagicMock()
    client.widgets.get_meebook_weekplan = AsyncMock(
        return_value=[mock_meebook_student_plan(name=name) for name in names]
    )
    coordinator = AulaMeebookCoordinator(
        hass,
        client,
        mock_profile(),  # one child, "Test Child"
        WidgetContext(child_filter=["1000"], institution_filter=[], session_uuid="s"),
        AsyncMock(),
    )
    coordinator.config_entry = MagicMock()
    coordinator.unconfirmed = MagicMock(async_record=AsyncMock())

    await coordinator._async_update_data()

    return [
        report
        for call in coordinator.unconfirmed.async_record.await_args_list
        for report in call.args[0]
    ]


async def test_an_exact_widget_name_is_not_reported(hass: HomeAssistant) -> None:
    assert await _meebook_reports(hass, "Test Child") == []


async def test_a_widget_name_matching_no_child_is_reported_by_word_lengths(
    hass: HomeAssistant,
) -> None:
    """The row is dropped; the sample says how the names differ, not what they are."""
    reports = await _meebook_reports(hass, "Barn Et")

    # Meebook reads this week and next; the store keeps the first.
    assert reports[0] == (
        "widget_child_match",
        {
            "source": "Aula Meebook",
            "matched": "none",
            "name": {"word_lengths": [4, 2]},
            "child_names": [{"word_lengths": [4, 5]}],
        },
    )


async def test_a_partial_widget_name_match_is_reported(hass: HomeAssistant) -> None:
    """The link is a guess: a longer name that contains the child's."""
    reports = await _meebook_reports(hass, "Test Child Efternavn")

    assert {(kind, sample["matched"]) for kind, sample in reports} == {
        ("widget_child_match", "partial")
    }


async def _integration_version(hass: HomeAssistant) -> str:
    return str((await async_get_integration(hass, DOMAIN)).version)
