"""Ask the user to log in at Meebook, which it wants once per guardian."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, MEEBOOK_URL

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry


def _issue_id(entry_id: str) -> str:
    return f"meebook_login_{entry_id}"


@callback
def async_create_meebook_login_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Raise the repair issue for the entry's account."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry.entry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        learn_more_url=MEEBOOK_URL,
        translation_key="meebook_login",
        translation_placeholders={"account": entry.title},
    )


@callback
def async_delete_meebook_login_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the entry's repair issue, if it has one."""
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id))
