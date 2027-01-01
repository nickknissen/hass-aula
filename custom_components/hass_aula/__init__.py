"""The Aula integration for Home Assistant."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aula import (
    AulaAuthenticationError,
    HttpRequestError,
    create_client,
)
from aula.const import (
    WIDGET_BIBLIOTEKET,
    WIDGET_EASYIQ_HOMEWORK,
    WIDGET_EASYIQ_WEEKPLAN,
    WIDGET_HUSKELISTEN,
    WIDGET_MIN_UDDANNELSE_SSO,
    WIDGET_MIN_UDDANNELSE_TASKS,
    WIDGET_MIN_UDDANNELSE_UGEPLAN,
)
from aula.http_httpx import HttpxHttpClient
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_TOKEN_DATA,
    CONF_WIDGETS,
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
    LEGACY_WIDGET_EASYIQ,
    LOGGER,
    MEEBOOK_PROVIDER_WIDGETS,
    MU_TASK_WIDGETS,
    MU_UGEPLAN_WIDGETS,
    PLATFORMS,
)
from .coordinator import (
    AulaCalendarCoordinator,
    AulaEasyIQCoordinator,
    AulaHuskelistenCoordinator,
    AulaLibraryCoordinator,
    AulaMeebookCoordinator,
    AulaMessagesCoordinator,
    AulaMUTasksCoordinator,
    AulaMUUgeplanCoordinator,
    AulaNotificationsCoordinator,
    AulaPresenceCoordinator,
    _get_child_widget_id,
)
from .data import AulaRuntimeData, WidgetContext
from .meebook_login import async_delete_meebook_login_issue
from .services import async_setup_services
from .token_manager import AulaTokenManager
from .unconfirmed import UnconfirmedShapes, async_remove_unconfirmed

if TYPE_CHECKING:
    from aula import AulaApiClient, Profile
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

    from .data import AulaConfigEntry

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# All widget/feature IDs that require building a widget context.
_ALL_WIDGET_IDS = (
    WIDGET_BIBLIOTEKET,
    WIDGET_MIN_UDDANNELSE_TASKS,
    WIDGET_MIN_UDDANNELSE_SSO,
    WIDGET_MIN_UDDANNELSE_UGEPLAN,
    WIDGET_EASYIQ_WEEKPLAN,
    WIDGET_EASYIQ_HOMEWORK,
    *MEEBOOK_PROVIDER_WIDGETS,
    WIDGET_HUSKELISTEN,
)


@dataclass
class _WidgetCoordinators:
    """Container for optional widget coordinators."""

    library: AulaLibraryCoordinator | None = None
    mu_tasks: AulaMUTasksCoordinator | None = None
    mu_ugeplan: AulaMUUgeplanCoordinator | None = None
    easyiq: AulaEasyIQCoordinator | None = None
    meebook: AulaMeebookCoordinator | None = None
    huskelisten: AulaHuskelistenCoordinator | None = None


def is_widget_enabled(entry: AulaConfigEntry, widget_id: str) -> bool:
    """Return True if the given widget ID is selected in the config entry."""
    return widget_id in entry.data.get(CONF_WIDGETS, [])


def _first_enabled_widget(
    entry: AulaConfigEntry, candidates: tuple[str, ...]
) -> str | None:
    """
    Return the first of ``candidates`` the user selected, or None.

    For a feature more than one widget can mint tokens for, such as
    MinUddannelse opgaver and ugenoter, where a school may list only the SSO
    widget. ``candidates`` comes from the aula package in preference order,
    so the widget the endpoint belongs to wins when the user selected both.
    """
    return next((w for w in candidates if is_widget_enabled(entry, w)), None)


def _create_http_client(cookies: dict[str, str]) -> HttpxHttpClient:
    """Create HTTP client in a thread to avoid blocking SSL cert loading."""
    return HttpxHttpClient(cookies=cookies)


async def _build_widget_context(
    client: AulaApiClient, profile: Profile
) -> WidgetContext:
    """Build the widget context from profile data, or raise ValueError without one."""
    profile_context = await client.get_profile_context()
    data = profile_context.get("data")
    session_uuid = data.get("userId") if isinstance(data, dict) else None
    if not session_uuid:
        msg = "the profile context does not name the guardian (data.userId)"
        raise ValueError(msg)

    child_filter: list[str] = []
    institution_codes: set[str] = set()

    for child in profile.children:
        child_filter.append(_get_child_widget_id(child))
        if child.institution_code:
            institution_codes.add(child.institution_code)

    return WidgetContext(
        child_filter=child_filter,
        institution_filter=sorted(institution_codes),
        session_uuid=str(session_uuid),
    )


async def _try_build_widget_context(
    entry: AulaConfigEntry,
    client: AulaApiClient,
    profile: Profile,
) -> WidgetContext | None:
    """Build widget context if any widget is enabled, else return None."""
    if not any(is_widget_enabled(entry, w) for w in _ALL_WIDGET_IDS):
        return None

    try:
        return await _build_widget_context(client, profile)
    except (HttpRequestError, ValueError) as err:
        LOGGER.warning("Failed to build widget context, skipping widgets: %s", err)
        return None


def _create_widget_coordinators(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: AulaConfigEntry,
    client: AulaApiClient,
    profile: Profile,
    widget_context: WidgetContext,
    token_manager: AulaTokenManager,
) -> _WidgetCoordinators:
    """Create widget coordinators for enabled widgets."""
    wc = _WidgetCoordinators()

    if is_widget_enabled(entry, WIDGET_BIBLIOTEKET):
        wc.library = AulaLibraryCoordinator(
            hass, client, profile, widget_context, token_manager
        )

    mu_task_widget = _first_enabled_widget(entry, MU_TASK_WIDGETS)
    if mu_task_widget:
        wc.mu_tasks = AulaMUTasksCoordinator(
            hass, client, profile, widget_context, token_manager, mu_task_widget
        )

    mu_ugeplan_widget = _first_enabled_widget(entry, MU_UGEPLAN_WIDGETS)
    if mu_ugeplan_widget:
        wc.mu_ugeplan = AulaMUUgeplanCoordinator(
            hass, client, profile, widget_context, token_manager, mu_ugeplan_widget
        )

    if is_widget_enabled(entry, WIDGET_EASYIQ_WEEKPLAN) or is_widget_enabled(
        entry, WIDGET_EASYIQ_HOMEWORK
    ):
        wc.easyiq = AulaEasyIQCoordinator(
            hass, client, profile, widget_context, token_manager
        )

    if any(is_widget_enabled(entry, w) for w in MEEBOOK_PROVIDER_WIDGETS):
        wc.meebook = AulaMeebookCoordinator(
            hass, client, profile, widget_context, token_manager
        )

    if is_widget_enabled(entry, WIDGET_HUSKELISTEN):
        wc.huskelisten = AulaHuskelistenCoordinator(
            hass, client, profile, widget_context, token_manager
        )

    return wc


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """
    Register the integration's actions.

    Actions are registered here rather than in async_setup_entry so they stay
    available when no entry is loaded, and can report that as a user error.
    """
    async_setup_services(hass)
    return True


async def async_migrate_entry(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
) -> bool:
    """Migrate an older config entry to the current schema."""
    if entry.version == 1 and entry.minor_version < CONFIG_ENTRY_MINOR_VERSION:
        widgets = list(entry.data.get(CONF_WIDGETS, []))
        if LEGACY_WIDGET_EASYIQ in widgets:
            # The combined EasyIQ ID selected both views, so keep both rather
            # than making the user pick again after the upgrade.
            widgets = [w for w in widgets if w != LEGACY_WIDGET_EASYIQ]
            widgets += [
                w
                for w in (WIDGET_EASYIQ_WEEKPLAN, WIDGET_EASYIQ_HOMEWORK)
                if w not in widgets
            ]
            LOGGER.info(
                "Migrated the combined EasyIQ widget to the weekly plan and "
                "homework widgets"
            )
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_WIDGETS: widgets},
            minor_version=CONFIG_ENTRY_MINOR_VERSION,
        )

    return True


async def _async_client_from_stored_tokens(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
    token_manager: AulaTokenManager,
) -> AulaApiClient:
    """Create the client from the stored tokens, refreshing once if Aula refuses."""
    token_data = entry.data[CONF_TOKEN_DATA]
    cookies = token_data.get("cookies", {})

    http_client = await hass.async_add_executor_job(_create_http_client, cookies)
    try:
        client = await create_client(
            copy.deepcopy(token_data),
            http_client=http_client,
            token_storage=token_manager.token_storage,
        )
    except AulaAuthenticationError:
        await http_client.close()
        try:
            client, _new_token_data = await token_manager.async_refresh_token()
        except AulaAuthenticationError as refresh_err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
            ) from refresh_err
        except HttpRequestError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="connection_failed",
            ) from err
    except HttpRequestError as err:
        await http_client.close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="connection_failed",
        ) from err
    return client


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
) -> bool:
    """Set up Aula from a config entry."""
    token_manager = AulaTokenManager(hass, entry)
    client = await _async_client_from_stored_tokens(hass, entry, token_manager)

    try:
        profile = await client.get_profile()
    except AulaAuthenticationError:
        await client.close()
        try:
            client, _new_token_data = await token_manager.async_refresh_token()
            profile = await client.get_profile()
        except AulaAuthenticationError as refresh_err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
            ) from refresh_err
        except HttpRequestError as err:
            await client.close()
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="connection_failed",
            ) from err
    except HttpRequestError as err:
        await client.close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="connection_failed",
        ) from err

    presence_coordinator = AulaPresenceCoordinator(hass, client, profile, token_manager)
    calendar_coordinator = AulaCalendarCoordinator(hass, client, profile, token_manager)
    notifications_coordinator = AulaNotificationsCoordinator(
        hass, client, token_manager
    )
    messages_coordinator = AulaMessagesCoordinator(hass, client, token_manager)

    # Create widget coordinators if any widgets are enabled
    wc = _WidgetCoordinators()
    widget_context = await _try_build_widget_context(entry, client, profile)
    if widget_context:
        wc = _create_widget_coordinators(
            hass, entry, client, profile, widget_context, token_manager
        )

    if wc.meebook is None:
        async_delete_meebook_login_issue(hass, entry.entry_id)

    unconfirmed = UnconfirmedShapes(hass, entry)
    await unconfirmed.async_load()

    widget_coordinators = [
        coord
        for coord in (
            wc.library,
            wc.mu_tasks,
            wc.mu_ugeplan,
            wc.easyiq,
            wc.meebook,
            wc.huskelisten,
        )
        if coord
    ]
    for coord in (
        presence_coordinator,
        calendar_coordinator,
        notifications_coordinator,
        messages_coordinator,
        *widget_coordinators,
    ):
        coord.unconfirmed = unconfirmed

    # Set before the first refresh: a poll that renews the session swaps the new
    # client in through it.
    entry.runtime_data = AulaRuntimeData(
        client=client,
        token_manager=token_manager,
        profile=profile,
        presence_coordinator=presence_coordinator,
        calendar_coordinator=calendar_coordinator,
        notifications_coordinator=notifications_coordinator,
        messages_coordinator=messages_coordinator,
        unconfirmed=unconfirmed,
        library_coordinator=wc.library,
        mu_tasks_coordinator=wc.mu_tasks,
        mu_ugeplan_coordinator=wc.mu_ugeplan,
        easyiq_coordinator=wc.easyiq,
        meebook_coordinator=wc.meebook,
        huskelisten_coordinator=wc.huskelisten,
    )

    # First refresh all coordinators in parallel. Widgets come from other
    # providers than Aula, so one that fails only leaves its own entities
    # unavailable until a later poll succeeds.
    await asyncio.gather(
        presence_coordinator.async_config_entry_first_refresh(),
        calendar_coordinator.async_config_entry_first_refresh(),
        notifications_coordinator.async_config_entry_first_refresh(),
        messages_coordinator.async_config_entry_first_refresh(),
        *(coord.async_refresh() for coord in widget_coordinators),
    )

    _async_remove_stale_devices(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
) -> bool:
    """Unload an Aula config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and (runtime_data := getattr(entry, "runtime_data", None)):
        await runtime_data.client.close()
    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
) -> None:
    """Delete the entry's samples of unconfirmed shapes and its repair issues."""
    async_delete_meebook_login_issue(hass, entry.entry_id)
    await async_remove_unconfirmed(hass, entry.entry_id)


def _async_remove_stale_devices(
    hass: HomeAssistant,
    entry: AulaConfigEntry,
) -> None:
    """Remove devices for children no longer in the profile."""
    device_registry = dr.async_get(hass)
    profile = entry.runtime_data.profile
    current_ids = {(DOMAIN, str(child.id)) for child in profile.children}
    current_ids.add((DOMAIN, f"profile_{profile.profile_id}"))

    for device_entry in dr.async_entries_for_config_entry(
        device_registry, entry.entry_id
    ):
        if not device_entry.identifiers & current_ids:
            LOGGER.info(
                "Removing stale device %s (%s)",
                device_entry.name,
                device_entry.id,
            )
            device_registry.async_remove_device(device_entry.id)
