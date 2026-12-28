"""Actions for the Aula integration."""

from __future__ import annotations

import asyncio
import math
import mimetypes
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, cast

import httpx

try:
    import probatio as vol
except ImportError:  # Home Assistant before 2026.9
    import voluptuous as vol  # type: ignore[no-redef]
from aula import (
    ActivityType,
    AulaAuthenticationError,
    DownloadTooLargeError,
    HttpRequestError,
    PresenceState,
)
from aula.api_client import ThreadScanLimitError
from homeassistant.components.media_source import generate_media_source_id
from homeassistant.components.media_source.const import (
    DOMAIN as MEDIA_SOURCE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_AREA_ID, ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.file import WriteError, write_utf8_file

from .const import (
    ACTIVITY_TYPE_PICKED_UP_BY,
    ACTIVITY_TYPES,
    ATTACHMENT_FOLDER,
    ATTR_ACTIVITY_TYPE,
    ATTR_ATTACHMENT_ID,
    ATTR_COMMENT,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DATE,
    ATTR_DAYS,
    ATTR_ENTRY_TIME,
    ATTR_EXIT_TIME,
    ATTR_EXIT_WITH,
    ATTR_EXPIRES_AT,
    ATTR_LIMIT,
    ATTR_REPEAT,
    ATTR_SELF_DECIDER_END_TIME,
    ATTR_SICK,
    ATTR_THREAD_ID,
    DEFAULT_THREAD_MESSAGES,
    DOMAIN,
    LOGGER,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_EXTENSION_LENGTH,
    MAX_ATTACHMENT_NAME_LENGTH,
    MAX_CLEAR_DAYS,
    MAX_THREAD_MESSAGES,
    REPEAT_NEVER,
    REPEAT_PATTERNS,
    SERVICE_CLEAR_ATTACHMENTS,
    SERVICE_DOWNLOAD_ATTACHMENT,
    SERVICE_GET_THREAD_MESSAGES,
    SERVICE_MARK_THREAD_READ,
    SERVICE_REPORT_SICK,
    SERVICE_UPDATE_PRESENCE,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from datetime import date, datetime, time

    from aula import Attachment, AulaApiClient
    from aula.models import DayTemplate
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from homeassistant.helpers.device_registry import AnyDeviceEntry
    from homeassistant.util.json import JsonObjectType

    from .data import AulaConfigEntry

UPDATE_PRESENCE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_AREA_ID, default=list): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_DEVICE_ID, default=list): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional(ATTR_ENTITY_ID, default=list): cv.entity_ids,
        vol.Required(ATTR_ENTRY_TIME): cv.time,
        vol.Required(ATTR_EXIT_TIME): cv.time,
        vol.Optional(ATTR_DATE): cv.date,
        vol.Optional(ATTR_ACTIVITY_TYPE, default=ACTIVITY_TYPE_PICKED_UP_BY): vol.In(
            ACTIVITY_TYPES
        ),
        vol.Optional(ATTR_EXIT_WITH): cv.string,
        vol.Optional(ATTR_COMMENT): cv.string,
        vol.Optional(ATTR_REPEAT, default=REPEAT_NEVER): vol.In(REPEAT_PATTERNS),
        vol.Optional(ATTR_EXPIRES_AT): cv.datetime,
        vol.Optional(ATTR_SELF_DECIDER_END_TIME): cv.time,
    }
)

REPORT_SICK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_AREA_ID, default=list): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_DEVICE_ID, default=list): vol.All(
            cv.ensure_list, [cv.string]
        ),
        vol.Optional(ATTR_ENTITY_ID, default=list): cv.entity_ids,
        vol.Required(ATTR_SICK): cv.boolean,
    }
)

GET_THREAD_MESSAGES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_THREAD_ID): cv.string,
        vol.Optional(ATTR_LIMIT, default=DEFAULT_THREAD_MESSAGES): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_THREAD_MESSAGES)
        ),
    }
)

MARK_THREAD_READ_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_THREAD_ID): cv.string,
    }
)

DOWNLOAD_ATTACHMENT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_THREAD_ID): cv.string,
        vol.Required(ATTR_ATTACHMENT_ID): vol.Coerce(int),
    }
)

CLEAR_ATTACHMENTS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DAYS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_CLEAR_DAYS)
        ),
    }
)


@dataclass(frozen=True, kw_only=True)
class _PresenceUpdate:
    """A validated update_presence payload, ready for the aula package."""

    by_date: date
    entry_time: str
    exit_time: str
    activity_type: ActivityType
    exit_with: str | None
    comment: str | None
    repeat_pattern: str
    expires_at: str | None
    self_decider_end_time: str | None


@callback
def _child_id_from_device(device: AnyDeviceEntry) -> int | None:
    """
    Return the child's institution profile ID for an Aula child device.

    Child devices are identified by ``(DOMAIN, "<child.id>")``; the account
    device uses ``(DOMAIN, "profile_<id>")`` and yields None.
    """
    for domain, identifier in device.identifiers:
        if domain == DOMAIN and identifier.isdigit():
            return int(identifier)
    return None


@callback
def _async_invalid_target(target: str) -> ServiceValidationError:
    """Build the error raised for a target that is not an Aula child."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_target",
        translation_placeholders={"target": target},
    )


@callback
def _async_resolve_device_ids(hass: HomeAssistant, call: ServiceCall) -> set[str]:
    """Expand the action's target into a set of device IDs."""
    device_ids: set[str] = set(call.data[ATTR_DEVICE_ID])

    entity_reg = er.async_get(hass)
    for entity_id in call.data[ATTR_ENTITY_ID]:
        entity_entry = entity_reg.async_get(entity_id)
        if entity_entry is None or entity_entry.device_id is None:
            raise _async_invalid_target(entity_id)
        device_ids.add(entity_entry.device_id)

    # Areas may hold unrelated devices, so filter rather than reject.
    device_reg = dr.async_get(hass)
    for area_id in call.data[ATTR_AREA_ID]:
        device_ids.update(
            device.id
            for device in dr.async_entries_for_area(device_reg, area_id)
            if _child_id_from_device(device) is not None
        )

    return device_ids


@callback
def _async_entry_for_device(
    hass: HomeAssistant, device: AnyDeviceEntry
) -> AulaConfigEntry:
    """Return the loaded Aula config entry that owns a device."""
    for entry_id in device.config_entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            continue
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded",
                translation_placeholders={"target": entry.title},
            )
        return cast("AulaConfigEntry", entry)

    raise _async_invalid_target(device.name or device.id)


@callback
def _async_resolve_targets(
    hass: HomeAssistant, call: ServiceCall
) -> list[tuple[AulaConfigEntry, list[int]]]:
    """Resolve the action's target into children grouped by config entry."""
    device_reg = dr.async_get(hass)
    grouped: dict[str, tuple[AulaConfigEntry, list[int]]] = {}

    for device_id in _async_resolve_device_ids(hass, call):
        device = device_reg.async_get(device_id)
        child_id = _child_id_from_device(device) if device is not None else None
        if device is None or child_id is None:
            raise _async_invalid_target(device_id)

        entry = _async_entry_for_device(hass, device)
        _, child_ids = grouped.setdefault(entry.entry_id, (entry, []))
        if child_id not in child_ids:
            child_ids.append(child_id)

    if not grouped:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_target",
        )

    return list(grouped.values())


@callback
def _async_resolve_entry(hass: HomeAssistant, call: ServiceCall) -> AulaConfigEntry:
    """
    Return the account to query for an action that has no device target.

    Defaults to the only loaded account, which is the normal case, and asks for
    config_entry_id rather than guessing when more than one is configured.
    """
    entry_id: str | None = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id is not None:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise _async_invalid_target(entry_id)
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded",
                translation_placeholders={"target": entry.title},
            )
        return cast("AulaConfigEntry", entry)

    loaded = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]
    if not loaded:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_loaded_account",
        )
    if len(loaded) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="ambiguous_account",
        )
    return cast("AulaConfigEntry", loaded[0])


def _build_update(call: ServiceCall) -> _PresenceUpdate:
    """Validate the call data and convert it to aula package arguments."""
    entry_time: time = call.data[ATTR_ENTRY_TIME]
    exit_time: time = call.data[ATTR_EXIT_TIME]
    if entry_time >= exit_time:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_time_range",
            translation_placeholders={
                "entry_time": entry_time.strftime("%H:%M"),
                "exit_time": exit_time.strftime("%H:%M"),
            },
        )

    activity_type = ACTIVITY_TYPES[call.data[ATTR_ACTIVITY_TYPE]]
    exit_with: str | None = call.data.get(ATTR_EXIT_WITH)
    if activity_type.requires_exit_with and not exit_with:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="exit_with_required",
            translation_placeholders={"activity_type": activity_type.display_name},
        )

    end_time: time | None = call.data.get(ATTR_SELF_DECIDER_END_TIME)
    if end_time is not None:
        if activity_type is not ActivityType.SELF_DECIDER:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="self_decider_end_time_not_allowed",
                translation_placeholders={"activity_type": activity_type.display_name},
            )
        # For a self-decider, exit_time is the start of the window.
        if end_time <= exit_time:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_self_decider_window",
                translation_placeholders={
                    "exit_time": exit_time.strftime("%H:%M"),
                    "end_time": end_time.strftime("%H:%M"),
                },
            )

    expires_at: datetime | None = call.data.get(ATTR_EXPIRES_AT)
    return _PresenceUpdate(
        by_date=call.data.get(ATTR_DATE) or dt_util.now().date(),
        entry_time=entry_time.strftime("%H:%M"),
        exit_time=exit_time.strftime("%H:%M"),
        activity_type=activity_type,
        exit_with=exit_with,
        comment=call.data.get(ATTR_COMMENT),
        repeat_pattern=REPEAT_PATTERNS[call.data[ATTR_REPEAT]],
        expires_at=expires_at.isoformat() if expires_at is not None else None,
        self_decider_end_time=end_time.strftime("%H:%M") if end_time else None,
    )


async def _async_call_aula[T](
    entry: AulaConfigEntry,
    operation: Callable[[AulaApiClient], Coroutine[Any, Any, T]],
) -> T:
    """Run an Aula API operation, refreshing the session once on auth failure."""
    runtime = entry.runtime_data
    client = runtime.client
    try:
        try:
            return await operation(client)
        except AulaAuthenticationError:
            LOGGER.debug("Aula rejected the action, refreshing session and retrying")
            client = await runtime.token_manager.async_refresh_and_rebuild_client(
                client
            )
            return await operation(client)
    except AulaAuthenticationError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="auth_failed",
        ) from err
    except HttpRequestError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_failed",
            translation_placeholders={"error": str(err)},
        ) from err


async def _async_saved_days(
    client: AulaApiClient,
    child_ids: list[int],
    by_date: date,
) -> dict[int, DayTemplate]:
    """
    Map child ID to the day template already saved for a date, when there is one.

    Passing the saved template's ID makes Aula update it instead of adding
    another one for the same day.
    """
    templates = await client.get_presence_templates(
        institution_profile_ids=child_ids,
        from_date=by_date,
        to_date=by_date,
    )

    target = by_date.isoformat()
    result: dict[int, DayTemplate] = {}
    for week_template in templates:
        profile = week_template.institution_profile
        if profile is None or profile.id is None:
            continue
        for day in week_template.day_templates:
            if day.id is not None and day.by_date and day.by_date[:10] == target:
                result[profile.id] = day

    return result


async def _async_apply(
    entry: AulaConfigEntry,
    child_ids: list[int],
    update: _PresenceUpdate,
) -> None:
    """Write one presence update to every targeted child of a config entry."""

    async def operation(client: AulaApiClient) -> None:
        # Re-resolved on retry, so replaying the whole operation stays idempotent.
        saved_days = await _async_saved_days(client, child_ids, update.by_date)

        async def update_child(child_id: int) -> bool:
            saved = saved_days.get(child_id)
            kept_comment = saved.comment if saved else None
            return await client.update_presence_template(
                institution_profile_id=child_id,
                by_date=update.by_date,
                entry_time=update.entry_time,
                exit_time=update.exit_time,
                activity_type=update.activity_type,
                exit_with=update.exit_with,
                comment=update.comment if update.comment is not None else kept_comment,
                template_id=saved.id if saved else None,
                repeat_pattern=update.repeat_pattern,
                expires_at=update.expires_at,
                self_decider_end_time=update.self_decider_end_time,
                # Aula replaces the whole day: leaving this out deletes it.
                spare_time_activity=saved.spare_time_activity if saved else None,
            )

        results = await asyncio.gather(
            *(update_child(child_id) for child_id in child_ids),
            return_exceptions=True,
        )

        failure: BaseException | None = None
        for child_id, result in zip(child_ids, results, strict=True):
            if isinstance(result, BaseException):
                LOGGER.error(
                    "Failed to update presence for child %s on %s: %s",
                    child_id,
                    update.by_date,
                    result,
                )
                failure = failure or result
            else:
                LOGGER.debug(
                    "Updated presence template for child %s on %s",
                    child_id,
                    update.by_date,
                )
        if failure is not None:
            raise failure

    await _async_call_aula(entry, operation)
    await entry.runtime_data.presence_coordinator.async_request_refresh()


async def _async_update_presence(call: ServiceCall) -> None:
    """Handle the update_presence action."""
    update = _build_update(call)
    for entry, child_ids in _async_resolve_targets(call.hass, call):
        await _async_apply(entry, child_ids, update)


async def _async_report_sick(call: ServiceCall) -> None:
    """
    Handle the report_sick action: report today's sickness, or take it back.

    Aula has no sick report for another day. Taking it back sets the child
    "not arrived", as the portal's guardian dashboard does.
    """
    status = PresenceState.SICK if call.data[ATTR_SICK] else PresenceState.NOT_PRESENT
    for entry, child_ids in _async_resolve_targets(call.hass, call):

        async def report(client: AulaApiClient, ids: list[int] = child_ids) -> bool:
            return await client.update_presence_status(ids, status)

        if not await _async_call_aula(entry, report):
            # Aula answers False when it refuses the change, for example when
            # the institution does not let guardians report sick.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sick_report_refused",
            )
        await entry.runtime_data.presence_coordinator.async_request_refresh()


def _isoformat(value: datetime | None) -> str | None:
    """Return a datetime as an ISO 8601 string."""
    return value.isoformat() if value is not None else None


def _attachment_type(attachment: Attachment) -> str | None:
    """Name the variant an attachment arrived as."""
    # A gallery item also carries its file, so media has to win over file.
    if attachment.media is not None:
        return "media"
    if attachment.file is not None:
        return "file"
    if attachment.link is not None:
        return "link"
    if attachment.document is not None:
        return "document"
    return None


def _attachment_response(attachment: Attachment) -> JsonObjectType:
    """Return the JSON-safe fields of an attachment."""
    return {
        "id": attachment.id,
        "name": attachment.name,
        "type": _attachment_type(attachment),
        "url": attachment.url,
        "created": _isoformat(attachment.created),
    }


async def _async_get_thread_messages(call: ServiceCall) -> ServiceResponse:
    """Handle the get_thread_messages action."""
    entry = _async_resolve_entry(call.hass, call)
    thread_id: str = call.data[ATTR_THREAD_ID]
    limit: int = call.data[ATTR_LIMIT]

    # The subject is deliberately not resolved here: it would cost a second
    # request per call, and the latest-messages sensor already pairs each
    # thread_id with its subject.
    messages = await _async_call_aula(
        entry,
        lambda client: client.get_messages_for_thread(thread_id, limit=limit),
    )

    return {
        "thread_id": thread_id,
        "messages": [
            {
                "id": message.id,
                "content": message.content,
                "content_markdown": message.content_markdown,
                "sender": message.sender_name,
                "sent_at": _isoformat(message.send_datetime),
                "attachments": [
                    _attachment_response(attachment)
                    for attachment in message.attachments
                ],
            }
            for message in messages
        ],
    }


async def _async_mark_thread_read(call: ServiceCall) -> ServiceResponse:
    """Handle the mark_thread_read action."""
    entry = _async_resolve_entry(call.hass, call)
    thread_id: str = call.data[ATTR_THREAD_ID]

    try:
        marked = await _async_call_aula(
            entry, lambda client: client.mark_thread_read(thread_id)
        )
    except ValueError as err:
        # aula refuses, before writing anything, a thread it cannot show to be
        # in the guardian's own mailbox: common and OTP inboxes need an inbox
        # ID it does not send.
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="thread_not_in_own_mailbox",
            translation_placeholders={"thread_id": thread_id},
        ) from err
    except ThreadScanLimitError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    # Let the unread count catch up now rather than at the next poll.
    await entry.runtime_data.messages_coordinator.async_request_refresh()

    return {"thread_id": thread_id, "marked": marked}


def _attachment_folder(hass: HomeAssistant) -> tuple[str, Path]:
    """Return the first media folder's id and the attachment folder inside it."""
    if not hass.config.media_dirs:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="no_media_folder",
        )
    source_dir_id, media_dir = next(iter(hass.config.media_dirs.items()))
    return source_dir_id, Path(media_dir, ATTACHMENT_FOLDER)


def _attachment_file_name(attachment: Attachment) -> str:
    """Name the saved file after the attachment's id and its cleaned-up name."""
    name = PurePath(attachment.name)
    stem, extension = name.stem, name.suffix.removeprefix(".")
    if not extension.isalnum() or len(extension) > MAX_ATTACHMENT_EXTENSION_LENGTH:
        stem, extension = name.name, ""
    slug = slugify(stem)[:MAX_ATTACHMENT_NAME_LENGTH] or "unknown"
    if not extension:
        return f"{attachment.id}_{slug}"
    return f"{attachment.id}_{slug}.{slugify(extension)}"


def _write_attachment(path: Path, content: bytes) -> None:
    """Write a downloaded attachment, creating its folder when needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_file(str(path), content, mode="wb")


async def _async_download_attachment(call: ServiceCall) -> ServiceResponse:
    """Handle the download_attachment action."""
    entry = _async_resolve_entry(call.hass, call)
    thread_id: str = call.data[ATTR_THREAD_ID]
    attachment_id: int = call.data[ATTR_ATTACHMENT_ID]
    source_dir_id, folder = _attachment_folder(call.hass)

    async def operation(client: AulaApiClient) -> tuple[Attachment, bytes]:
        messages = await client.get_messages_for_thread(
            thread_id, limit=DEFAULT_THREAD_MESSAGES
        )
        attachment = next(
            (
                attachment
                for message in messages
                for attachment in message.attachments
                if attachment.id == attachment_id
            ),
            None,
        )
        if attachment is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="attachment_not_found",
                translation_placeholders={
                    "attachment_id": str(attachment_id),
                    "thread_id": thread_id,
                },
            )
        # Uploads and gallery items carry a stored file; links and documents do not.
        url = attachment.file.url if attachment.file is not None else None
        if url is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="attachment_not_downloadable",
                translation_placeholders={"name": attachment.name},
            )
        try:
            content = await client.download_file(url, max_bytes=MAX_ATTACHMENT_BYTES)
        except DownloadTooLargeError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="attachment_too_large",
                translation_placeholders={
                    "name": attachment.name,
                    "max_mb": str(MAX_ATTACHMENT_BYTES // (1024 * 1024)),
                },
            ) from err
        except httpx.HTTPStatusError as err:
            # Not chained: the httpx message carries the signed download URL.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="attachment_download_failed",
                translation_placeholders={
                    "name": attachment.name,
                    "status": str(err.response.status_code),
                },
            ) from None
        return attachment, content

    attachment, content = await _async_call_aula(entry, operation)
    file_name = _attachment_file_name(attachment)
    path = folder / file_name
    try:
        await call.hass.async_add_executor_job(_write_attachment, path, content)
    except (OSError, WriteError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="attachment_save_failed",
            translation_placeholders={"path": str(path), "error": str(err)},
        ) from err

    return {
        "path": str(path),
        "media_content_id": generate_media_source_id(
            MEDIA_SOURCE_DOMAIN, f"{source_dir_id}/{ATTACHMENT_FOLDER}/{file_name}"
        ),
        "content_type": mimetypes.guess_type(file_name)[0],
    }


def _remove_attachments(folder: Path, saved_before: float) -> None:
    """Delete the saved attachments last written before a timestamp."""
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        try:
            if path.is_file() and path.stat().st_mtime < saved_before:
                path.unlink()
        except OSError as err:
            LOGGER.warning("Could not remove attachment %s: %s", path.name, err)


async def _async_clear_attachments(call: ServiceCall) -> None:
    """Handle the clear_attachments action."""
    _, folder = _attachment_folder(call.hass)
    days: int | None = call.data.get(ATTR_DAYS)
    saved_before = (
        (dt_util.utcnow() - timedelta(days=days)).timestamp() if days else math.inf
    )
    await call.hass.async_add_executor_job(_remove_attachments, folder, saved_before)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Aula actions."""
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_UPDATE_PRESENCE,
        _async_update_presence,
        schema=UPDATE_PRESENCE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REPORT_SICK,
        _async_report_sick,
        schema=REPORT_SICK_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_THREAD_MESSAGES,
        _async_get_thread_messages,
        schema=GET_THREAD_MESSAGES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_MARK_THREAD_READ,
        _async_mark_thread_read,
        schema=MARK_THREAD_READ_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DOWNLOAD_ATTACHMENT,
        _async_download_attachment,
        schema=DOWNLOAD_ATTACHMENT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_ATTACHMENTS,
        _async_clear_attachments,
        schema=CLEAR_ATTACHMENTS_SCHEMA,
    )
