"""DataUpdateCoordinators for the Aula integration."""

from __future__ import annotations

import asyncio
import functools
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from aula import (
    ActivityType,
    AulaAuthenticationError,
    AulaRejectedError,
    CalendarEvent,
    DailyOverview,
    HttpRequestError,
    collect_unconfirmed,
)
from aula.const import WIDGET_BIBLIOTEKET, WIDGET_EASYIQ_WEEKPLAN
from aula.models import (
    ClosedDay,
    Message,
    MessageThread,
    MUTask,
    MUWeeklyPerson,
    Notification,
    PickupPerson,
)
from aula.models.unconfirmed import shareable
from aula.widgets import EasyIQChildNotInPortal, EasyIQWrongChildSession
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    AULA_AUTHORIZATION_DENIED,
    CALENDAR_POLL_INTERVAL,
    CLOSED_DAYS_INTERVAL,
    DOMAIN,
    EASYIQ_POLL_INTERVAL,
    EVENT_NOTIFICATION,
    HUSKELISTEN_POLL_INTERVAL,
    LIBRARY_POLL_INTERVAL,
    LOGGER,
    MAX_MESSAGE_ITEMS,
    MAX_PREVIEW_CHARS,
    MEEBOOK_POLL_INTERVAL,
    MESSAGES_POLL_INTERVAL,
    MU_TASKS_POLL_INTERVAL,
    MU_UGEPLAN_POLL_INTERVAL,
    NOTIFICATIONS_POLL_INTERVAL,
    PICKUP_RESPONSIBLES_INTERVAL,
    PRESENCE_PLAN_DAYS,
    PRESENCE_POLL_INTERVAL,
    TRANSIENT_FAILURE_TOLERANCE,
)
from .data import (
    EasyIQChildData,
    HuskelistenChildData,
    LibraryChildData,
    MeebookWeekplanData,
    MessagePreview,
    MessagesData,
    WidgetContext,
)
from .unconfirmed import LocalKind

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

    from aula import AulaApiClient, Child, Profile
    from aula.models.meebook_weekplan import MeebookTask
    from aula.models.mu_weekly_letter import MUWeeklyLetter
    from aula.models.presence_template import DayTemplate, PresenceWeekTemplate
    from homeassistant.core import HomeAssistant

    from .data import AulaConfigEntry
    from .token_manager import AulaTokenManager
    from .unconfirmed import Report, UnconfirmedShapes


@asynccontextmanager
async def _aula_api_errors(
    token_manager: AulaTokenManager,
    client: AulaApiClient,
) -> AsyncIterator[None]:
    """
    Translate Aula API errors to Home Assistant exceptions.

    ``client`` is the client the wrapped requests run on, so the session is
    only rebuilt while that client is still the current one.
    """
    try:
        yield
    except AulaAuthenticationError as err:
        try:
            await token_manager.async_refresh_and_rebuild_client(client)
            msg = "Session refreshed, retrying"
            raise UpdateFailed(msg) from err
        except AulaAuthenticationError:
            pass
        except HttpRequestError as refresh_err:
            msg = f"Could not refresh the session: {refresh_err}"
            raise UpdateFailed(msg) from refresh_err
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="auth_failed",
        ) from err
    except HttpRequestError as err:
        # Besides its connection, server and rate-limit subclasses, aula raises
        # AulaRejectedError when Aula answers with an error code in the body,
        # often with HTTP 200.
        msg = f"Error communicating with Aula API: {err}"
        if isinstance(err, AulaRejectedError) and err.code == AULA_AUTHORIZATION_DENIED:
            msg = await _async_rebuild_after_rejection(token_manager, client, msg)
        raise UpdateFailed(msg) from err


async def _async_rebuild_after_rejection(
    token_manager: AulaTokenManager, client: AulaApiClient, msg: str
) -> str:
    """Rebuild a session Aula refused, returning the message to fail the poll with."""
    try:
        if await token_manager.async_rebuild_after_rejection(client):
            return f"{msg}; built a new session, retrying"
    except AulaAuthenticationError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="auth_failed",
        ) from err
    except HttpRequestError as err:
        return f"{msg}; building a new session failed: {err}"
    return msg


class _TransientFailureTolerance:
    """
    Mixin holding the consecutive transient failure counter.

    It also holds where a poll keeps what Aula sent in an unconfirmed shape; setup
    sets it before the first refresh.
    """

    _transient_failures: int = 0
    unconfirmed: UnconfirmedShapes | None = None
    _met_here: list[Report]

    def _report_unconfirmed(self, kind: LocalKind, sample: dict[str, Any]) -> None:
        """Report what this poll met in a shape only the integration can tell apart."""
        self._met_here.append((kind, sample))


async def _collecting_unconfirmed[DataT](
    self: Any, func: Callable[[Any], Coroutine[Any, Any, DataT]]
) -> DataT:
    """Run one poll, and keep what it met in an unconfirmed shape even if it fails."""
    self._met_here = []
    with collect_unconfirmed() as found:
        try:
            return await func(self)
        finally:
            reports = [(str(shape.kind), shape.sample) for shape in found]
            reports.extend(self._met_here)
            if reports and self.unconfirmed is not None:
                await self.unconfirmed.async_record(reports)


def _tolerate_transient_failures[DataT](
    func: Callable[[Any], Coroutine[Any, Any, DataT]],
) -> Callable[[Any], Coroutine[Any, Any, DataT]]:
    """Keep the previous data for up to TRANSIENT_FAILURE_TOLERANCE failed polls."""

    @functools.wraps(func)
    async def _wrapper(self: Any) -> DataT:
        try:
            data = await _collecting_unconfirmed(self, func)
        except UpdateFailed as err:
            # Only a success resets the count, so a long outage stays unavailable.
            self._transient_failures += 1
            if (
                self.data is None
                or self._transient_failures > TRANSIENT_FAILURE_TOLERANCE
            ):
                raise
            LOGGER.debug(
                "Transient failure %s/%s fetching %s data, keeping previous data: %s",
                self._transient_failures,
                TRANSIENT_FAILURE_TOLERANCE,
                self.name,
                err,
            )
            return cast("DataT", self.data)
        self._transient_failures = 0
        return data

    return _wrapper


def _name_form(name: str) -> dict[str, Any]:
    """Describe a name by its words' lengths, which say how two names differ."""
    return {"word_lengths": [len(word) for word in name.split()]}


def _get_child_widget_id(child: Child) -> str:
    """Get the widget user ID for a child: its UniLogin, else its Aula id."""
    return child.user_id or str(child.id)


class _PresenceChildData:
    """Presence data for a single child: today's overview and the days planned ahead."""

    __slots__ = (
        "activity_type",
        "closed_days",
        "overview",
        "pickup_responsibles",
        "planned_days",
        "self_decider_end",
        "self_decider_start",
    )

    def __init__(
        self,
        overview: DailyOverview | None,
        planned_days: list[DayTemplate],
        today: date,
        pickup_responsibles: list[str] | None = None,
        closed_days: list[ClosedDay] | None = None,
    ) -> None:
        self.overview = overview
        self.planned_days = planned_days
        self.pickup_responsibles = pickup_responsibles
        self.closed_days = closed_days or []
        planned = _todays_plan(planned_days, today)
        self.activity_type = _activity_name(planned.activity_type if planned else None)
        self.self_decider_start, self.self_decider_end = _self_decider_window(
            planned, overview
        )


class AulaPresenceCoordinator(
    _TransientFailureTolerance,
    DataUpdateCoordinator[dict[int, _PresenceChildData]],
):
    """Coordinator for fetching presence data for all children."""

    config_entry: AulaConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the presence coordinator."""
        super().__init__(
            hass,
            logger=LOGGER,
            name="Aula Presence",
            update_interval=timedelta(seconds=PRESENCE_POLL_INTERVAL),
        )
        self.client = client
        self.profile = profile
        self.token_manager = token_manager
        # Who may pick each child up, as the Aula app lists them; read again at
        # most every PICKUP_RESPONSIBLES_INTERVAL, since it rarely changes.
        self._pickup: dict[int, list[str]] | None = None
        self._pickup_read: datetime | None = None
        self._closed_days: list[ClosedDay] = []
        self._closed_days_read: datetime | None = None

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, _PresenceChildData]:
        """Fetch today's presence and the days planned ahead for all children."""
        child_ids = [child.id for child in self.profile.children]
        today = dt_util.now().date()

        async with _aula_api_errors(self.token_manager, self.client):
            overview_results, templates = await asyncio.gather(
                asyncio.gather(
                    *(self.client.get_daily_overview(cid) for cid in child_ids)
                ),
                self.client.get_presence_templates(
                    institution_profile_ids=child_ids,
                    from_date=today,
                    to_date=today + timedelta(days=PRESENCE_PLAN_DAYS),
                ),
            )
            await self._read_pickup_responsibles(child_ids)
            await self._read_closed_days()

        days_by_child = day_templates_by_child(templates)
        self._report_unknown_activity_types(days_by_child)
        pickup = self._pickup or {}

        return {
            child.id: _PresenceChildData(
                overview=overview,
                planned_days=days_by_child.get(child.id, []),
                today=today,
                pickup_responsibles=pickup.get(child.id),
                closed_days=[
                    closed
                    for closed in self._closed_days
                    if closed.institution_code == child.institution_code
                ],
            )
            for child, overview in zip(
                self.profile.children, overview_results, strict=False
            )
        }

    def _report_unknown_activity_types(
        self, days_by_child: dict[int, list[DayTemplate]]
    ) -> None:
        """Report a planned day the calendar leaves out, its activity type unknown."""
        for days in days_by_child.values():
            for day in days:
                if day.activity_type is None or _activity_name(day.activity_type):
                    continue
                self._report_unconfirmed(
                    LocalKind.ACTIVITY_TYPE,
                    {
                        "activityType": shareable(day.activity_type, "activityType"),
                        "day": shareable(day._raw),  # noqa: SLF001
                    },
                )

    async def _read_pickup_responsibles(self, child_ids: list[int]) -> None:
        """
        Read who may pick each child up, when the last reading is old.

        A failed reading keeps the last one: the list is a convenience for
        update_presence's exit_with, never a reason to fail today's presence.
        It is tried again after the same hour, so a reading Aula keeps
        refusing is not asked for on every poll.
        """
        now = dt_util.utcnow()
        if (
            self._pickup_read is not None
            and now - self._pickup_read < PICKUP_RESPONSIBLES_INTERVAL
        ):
            return
        self._pickup_read = now
        try:
            answers = await self.client.get_pickup_responsibles(child_ids)
        except HttpRequestError as err:
            LOGGER.debug("Could not read pickup responsibles: %s", err)
            return
        self._pickup = {
            answer.uni_student_id: pickup_names(answer.persons) for answer in answers
        }

    async def _read_closed_days(self) -> None:
        """Read when the institutions are closed, as rarely and leniently as above."""
        now = dt_util.utcnow()
        if (
            self._closed_days_read is not None
            and now - self._closed_days_read < CLOSED_DAYS_INTERVAL
        ):
            return
        self._closed_days_read = now
        codes = {child.institution_code for child in self.profile.children}
        known_codes = sorted(code for code in codes if code)
        if not known_codes:
            return
        try:
            self._closed_days = await self.client.get_closed_days(known_codes)
        except HttpRequestError as err:
            LOGGER.debug("Could not read closed days: %s", err)


def pickup_names(persons: list[PickupPerson]) -> list[str]:
    """
    Name each person as update_presence's exit_with wants them.

    A family member carries their relation, as the Aula app shows it
    ("Værge Et (Far)"); a saved suggestion is its name. Empty names and
    repeats are left out.
    """
    names: list[str] = []
    for person in persons:
        name = person.name.strip()
        if not name:
            continue
        if person.relation:
            name = f"{name} ({person.relation})"
        if name not in names:
            names.append(name)
    return names


def day_templates_by_child(
    templates: list[PresenceWeekTemplate],
) -> dict[int, list[DayTemplate]]:
    """Group the planned days by the child they belong to."""
    result: dict[int, list[DayTemplate]] = {}
    for week_tmpl in templates:
        ip = week_tmpl.institution_profile
        if ip and ip.id is not None:
            result.setdefault(ip.id, []).extend(week_tmpl.day_templates)
    return result


def _todays_plan(days: list[DayTemplate], today: date) -> DayTemplate | None:
    """
    Return today's planned day.

    A day changed for today alone comes back beside the repeating one it
    overrides; the one for today alone is today's.
    """
    today_iso = today.isoformat()
    todays = [day for day in days if day.by_date and day.by_date[:10] == today_iso]
    once = [day for day in todays if (day.repeat_pattern or "never").lower() == "never"]
    if once:
        return once[0]
    return todays[0] if todays else None


def _activity_name(value: int | None) -> str | None:
    """Name how the child leaves, as the update_presence action names it."""
    try:
        return ActivityType(value).name.lower() if value is not None else None
    except ValueError:
        return None


def _self_decider_window(
    planned: DayTemplate | None, overview: DailyOverview | None
) -> tuple[str | None, str | None]:
    """
    Return today's self-decider window, or no window on another kind of day.

    The day overview carries the window as it stands today, which is what the
    Aula app shows; the planned day is the fallback.
    """
    if planned is not None and planned.activity_type != ActivityType.SELF_DECIDER.value:
        return None, None
    start = getattr(overview, "self_decider_start_time", None) if overview else None
    end = getattr(overview, "self_decider_end_time", None) if overview else None
    if isinstance(start, str) or isinstance(end, str):
        return start, end
    if planned is None:
        return None, None
    return planned.self_decider_start_time, planned.self_decider_end_time


class AulaCalendarCoordinator(
    _TransientFailureTolerance,
    DataUpdateCoordinator[dict[int, list[CalendarEvent]]],
):
    """Coordinator for fetching calendar events for all children."""

    config_entry: AulaConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the calendar coordinator."""
        super().__init__(
            hass,
            logger=LOGGER,
            name="Aula Calendar",
            update_interval=timedelta(seconds=CALENDAR_POLL_INTERVAL),
        )
        self.client = client
        self.profile = profile
        self.token_manager = token_manager

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, list[CalendarEvent]]:
        """Fetch calendar events for all children."""
        async with _aula_api_errors(self.token_manager, self.client):
            now = dt_util.now()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return await self.client.get_calendar_events_by_child(
                [child.id for child in self.profile.children],
                start,
                start + timedelta(days=30),
            )


class AulaNotificationsCoordinator(
    _TransientFailureTolerance,
    DataUpdateCoordinator[list[Notification]],
):
    """Coordinator for fetching notifications for the active profile."""

    config_entry: AulaConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the notifications coordinator."""
        super().__init__(
            hass,
            logger=LOGGER,
            name="Aula Notifications",
            update_interval=timedelta(seconds=NOTIFICATIONS_POLL_INTERVAL),
        )
        self.client = client
        self.token_manager = token_manager
        self._known_ids: set[str] | None = None

    @_tolerate_transient_failures
    async def _async_update_data(self) -> list[Notification]:
        """Fetch notifications for the active profile."""
        async with _aula_api_errors(self.token_manager, self.client):
            notifications = await self.client.get_notifications_for_active_profile(
                limit=50
            )

        new_ids = {n.id for n in notifications}
        if self._known_ids is None:
            # First fetch — populate without firing events
            self._known_ids = new_ids
        else:
            for n in notifications:
                if n.id not in self._known_ids:
                    self.hass.bus.async_fire(
                        EVENT_NOTIFICATION,
                        {
                            "notification_id": n.id,
                            "title": n.title,
                            "module": n.module,
                            "event_type": n.event_type,
                            "related_child_name": n.related_child_name,
                            "created_at": n.created_at,
                        },
                    )
            self._known_ids = new_ids

        return notifications


def _message_preview(
    thread: MessageThread,
    messages: list[Message] | BaseException,
    unread_ids: set[str],
) -> MessagePreview:
    """Shape a thread and its newest message into a MessagePreview."""
    sender: str | None = None
    sent_at: str | None = None
    last_updated = thread.last_updated.isoformat() if thread.last_updated else None
    preview = ""
    has_attachments = False

    if isinstance(messages, BaseException):
        LOGGER.warning(
            "Could not fetch messages for thread %s: %s", thread.thread_id, messages
        )
    elif messages:
        message = messages[0]
        sender = message.sender_name
        if message.send_datetime is not None:
            sent_at = message.send_datetime.isoformat()
        preview = message.content[:MAX_PREVIEW_CHARS]
        has_attachments = message.has_attachments

    return MessagePreview(
        thread_id=thread.thread_id,
        subject=thread.subject,
        sender=sender,
        date=sent_at or last_updated,
        unread=thread.thread_id in unread_ids,
        preview=preview,
        has_attachments=has_attachments,
    )


class AulaMessagesCoordinator(
    _TransientFailureTolerance,
    DataUpdateCoordinator[MessagesData],
):
    """Coordinator for fetching the latest message threads for the active profile."""

    config_entry: AulaConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the messages coordinator."""
        super().__init__(
            hass,
            logger=LOGGER,
            name="Aula Messages",
            update_interval=timedelta(seconds=MESSAGES_POLL_INTERVAL),
        )
        self.client = client
        self.token_manager = token_manager

    @_tolerate_transient_failures
    async def _async_update_data(self) -> MessagesData:
        """Fetch the latest threads plus the newest message in each."""
        async with _aula_api_errors(self.token_manager, self.client):
            threads = await self.client.get_message_threads()
            unread_threads = await self.client.get_message_threads(filter_on="unread")
            latest = threads[:MAX_MESSAGE_ITEMS]
            # A single unreadable thread must not fail the whole update. An auth
            # problem would already have surfaced on the two calls above.
            thread_messages = await asyncio.gather(
                *(
                    self.client.get_messages_for_thread(thread.thread_id, limit=1)
                    for thread in latest
                ),
                return_exceptions=True,
            )

        unread_ids = {thread.thread_id for thread in unread_threads}
        return MessagesData(
            unread_count=len(unread_threads),
            messages=[
                _message_preview(thread, messages, unread_ids)
                for thread, messages in zip(latest, thread_messages, strict=True)
            ],
        )


class _AulaWidgetCoordinator[T](_TransientFailureTolerance, DataUpdateCoordinator[T]):
    """Shared base for all widget coordinators."""

    config_entry: AulaConfigEntry

    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
        *,
        name: str,
        update_interval: timedelta,
    ) -> None:
        """Initialize the widget coordinator."""
        super().__init__(
            hass,
            logger=LOGGER,
            name=name,
            update_interval=update_interval,
        )
        self.client = client
        self.profile = profile
        self.widget_context = widget_context
        self.token_manager = token_manager
        # Pre-build name lookup for child matching
        self._child_by_name: dict[str, Child] = {
            child.name: child for child in profile.children
        }

    def _match_child(self, name: str) -> Child | None:
        """
        Match a name string to a child, with partial-match fallback.

        Anything but an exact match is reported: the link between a widget's name and
        the child's name in Aula is inferred, and a miss drops the row.
        """
        child = self._child_by_name.get(name)
        if child:
            return child
        # Fallback: partial match
        for child_name, child in self._child_by_name.items():
            if child_name in name or name in child_name:
                self._report_child_match(name, matched="partial")
                return child
        self._report_child_match(name, matched="none")
        return None

    def _report_child_match(self, name: str, *, matched: str) -> None:
        """Report how a widget's name compares to the children's, by length only."""
        self._report_unconfirmed(
            LocalKind.WIDGET_CHILD_MATCH,
            {
                "source": self.name,
                "matched": matched,
                "name": _name_form(name),
                "child_names": [_name_form(n) for n in self._child_by_name],
            },
        )


class AulaLibraryCoordinator(
    _AulaWidgetCoordinator[dict[int, LibraryChildData]],
):
    """Coordinator for fetching library loan data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the library coordinator."""
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula Library",
            update_interval=timedelta(seconds=LIBRARY_POLL_INTERVAL),
        )

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, LibraryChildData]:
        """Fetch library status and distribute to children."""
        async with _aula_api_errors(self.token_manager, self.client):
            status = await self.client.widgets.get_library_status(
                widget_id=WIDGET_BIBLIOTEKET,
                children=self.widget_context.child_filter,
                institutions=self.widget_context.institution_filter,
                session_uuid=self.widget_context.session_uuid,
            )

        result: dict[int, LibraryChildData] = {
            child.id: LibraryChildData() for child in self.profile.children
        }

        for loan in status.loans:
            child = self._match_child(loan.patron_display_name)
            if child and child.id in result:
                result[child.id].loans.append(loan)

        for loan in status.longterm_loans:
            child = self._match_child(loan.patron_display_name)
            if child and child.id in result:
                result[child.id].longterm_loans.append(loan)

        # Reservations don't have patron info, assign to all children
        for child_data in result.values():
            child_data.reservations = status.reservations

        return result


class AulaMUTasksCoordinator(
    _AulaWidgetCoordinator[dict[int, list[MUTask]]],
):
    """Coordinator for fetching Min Uddannelse tasks."""

    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
        widget_id: str,
    ) -> None:
        """
        Initialize the MU tasks coordinator.

        ``widget_id`` is the widget whose token mints access to the opgaveliste
        endpoint; which one the account has is resolved when the coordinators
        are created.
        """
        self.widget_id = widget_id
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula MU Tasks",
            update_interval=timedelta(seconds=MU_TASKS_POLL_INTERVAL),
        )

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, list[MUTask]]:
        """Fetch MU tasks and distribute to children."""
        week = dt_util.now().strftime("%G-W%V")
        async with _aula_api_errors(self.token_manager, self.client):
            tasks = await self.client.widgets.get_mu_tasks(
                widget_id=self.widget_id,
                child_filter=self.widget_context.child_filter,
                institution_filter=self.widget_context.institution_filter,
                week=week,
                session_uuid=self.widget_context.session_uuid,
            )

        result: dict[int, list[MUTask]] = {
            child.id: [] for child in self.profile.children
        }

        for task in tasks:
            child = self._match_child(task.student_name)
            if child and child.id in result:
                result[child.id].append(task)

        return result


class _MUUgeplanData:
    """Data container for MU weekly notes (current + next week)."""

    __slots__ = ("current", "next_week")

    def __init__(
        self,
        current: dict[int, list[MUWeeklyLetter]],
        next_week: dict[int, list[MUWeeklyLetter]],
    ) -> None:
        self.current = current
        self.next_week = next_week


class AulaMUUgeplanCoordinator(
    _AulaWidgetCoordinator[_MUUgeplanData],
):
    """Coordinator for fetching Min Uddannelse weekly notes (ugenoter)."""

    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
        widget_id: str,
    ) -> None:
        """
        Initialize the MU ugeplan coordinator.

        ``widget_id`` is the widget whose token mints access to the ugebrev
        endpoint, resolved like the MU tasks coordinator's.
        """
        self.widget_id = widget_id
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula MU Ugeplan",
            update_interval=timedelta(seconds=MU_UGEPLAN_POLL_INTERVAL),
        )

    async def _fetch_week(self, week: str) -> dict[int, list[MUWeeklyLetter]]:
        """Fetch MU weekly notes for a single week and distribute to children."""
        persons: list[MUWeeklyPerson] = await self.client.widgets.get_ugeplan(
            widget_id=self.widget_id,
            child_filter=self.widget_context.child_filter,
            institution_filter=self.widget_context.institution_filter,
            week=week,
            session_uuid=self.widget_context.session_uuid,
        )

        result: dict[int, list[MUWeeklyLetter]] = {
            child.id: [] for child in self.profile.children
        }

        for person in persons:
            child = self._match_child(person.name)
            if child and child.id in result:
                for institution in person.institutions:
                    result[child.id].extend(institution.letters)

        return result

    @_tolerate_transient_failures
    async def _async_update_data(self) -> _MUUgeplanData:
        """Fetch MU weekly notes for current and next week."""
        now = dt_util.now()
        current_week = now.strftime("%G-W%V")
        next_week = (now + timedelta(weeks=1)).strftime("%G-W%V")

        async with _aula_api_errors(self.token_manager, self.client):
            current = await self._fetch_week(current_week)
            next_week_data = await self._fetch_week(next_week)

        return _MUUgeplanData(current=current, next_week=next_week_data)


class AulaEasyIQCoordinator(
    _AulaWidgetCoordinator[dict[int, EasyIQChildData]],
):
    """Coordinator for fetching EasyIQ weekplan and homework."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the EasyIQ coordinator."""
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula EasyIQ",
            update_interval=timedelta(seconds=EASYIQ_POLL_INTERVAL),
        )

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, EasyIQChildData]:
        """Fetch EasyIQ weekplan and homework per child."""
        week = dt_util.now().strftime("%G-W%V")

        async def _fetch_child(child: Child) -> tuple[int, EasyIQChildData]:
            child_id_str = _get_child_widget_id(child)
            inst_code = child.institution_code or ""
            if not inst_code and self.widget_context.institution_filter:
                inst_code = self.widget_context.institution_filter[0]
            inst_filter = [inst_code]

            # EasyIQ serves both views from its school portal, which needs the
            # child's institution profile ID alongside their UniLogin, plus
            # every child's UniLogin as the portal's child filter and every
            # institution the guardian has, which is what the portal session is
            # established under. Without the latter a child at a second school
            # is not found (aula 1.8.0).
            try:
                weekplan, homework = await asyncio.gather(
                    self.client.widgets.get_easyiq_weekplan(
                        week=week,
                        session_uuid=self.widget_context.session_uuid,
                        institution_filter=inst_filter,
                        child_id=child_id_str,
                        widget_id=WIDGET_EASYIQ_WEEKPLAN,
                        child_profile_id=str(child.id),
                        all_child_user_ids=self.widget_context.child_filter,
                        all_institution_filter=self.widget_context.institution_filter,
                    ),
                    self.client.widgets.get_easyiq_homework(
                        week=week,
                        session_uuid=self.widget_context.session_uuid,
                        institution_filter=inst_filter,
                        child_id=child_id_str,
                        child_profile_id=str(child.id),
                        all_child_user_ids=self.widget_context.child_filter,
                        all_institution_filter=self.widget_context.institution_filter,
                    ),
                )
            except EasyIQChildNotInPortal:
                # The child's institution is not on EasyIQ at all — daycare,
                # typically. An absence, not a failure, and permanent as far as
                # polling is concerned, so keep the other children's data and
                # leave this one's sensors empty.
                LOGGER.debug("EasyIQ has no record of child %s", child.id)
                return child.id, EasyIQChildData()
            # The week's general text ("Generelt om ugen") lives in the
            # portal's WeekPlan controller, which the weekplan read does not
            # cover. Best-effort: a failure costs the text, not the lesson
            # grid the weekplan read already served.
            try:
                week_text = await self.client.widgets.get_easyiq_weekplan_text(
                    week=week,
                    session_uuid=self.widget_context.session_uuid,
                    institution_filter=inst_filter,
                    child_id=child_id_str,
                    child_profile_id=str(child.id),
                    all_child_user_ids=self.widget_context.child_filter,
                    all_institution_filter=self.widget_context.institution_filter,
                )
            except Exception as err:  # noqa: BLE001
                LOGGER.debug("EasyIQ week text failed for child %s: %s", child.id, err)
                week_text = ""
            return child.id, EasyIQChildData(
                weekplan=weekplan, homework=homework, week_text=week_text
            )

        async with _aula_api_errors(self.token_manager, self.client):
            try:
                results = await asyncio.gather(
                    *(_fetch_child(child) for child in self.profile.children)
                )
            except EasyIQWrongChildSession as err:
                # The portal answered for a different child than we switched to,
                # so every row in this pass is suspect. Fail the update rather
                # than publish one child's week under another's name.
                msg = f"EasyIQ returned another child's data: {err}"
                raise UpdateFailed(msg) from err
            except RuntimeError as err:
                # With several children, aula refuses to read EasyIQ when the
                # portal does not say which child is which, rather than guess
                # and risk the same mix-up (aula 1.13.0).
                msg = f"EasyIQ could not tell the children apart: {err}"
                raise UpdateFailed(msg) from err

        return dict(results)


class AulaMeebookCoordinator(
    _AulaWidgetCoordinator[MeebookWeekplanData],
):
    """Coordinator for fetching Meebook weekplan data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the Meebook coordinator."""
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula Meebook",
            update_interval=timedelta(seconds=MEEBOOK_POLL_INTERVAL),
        )

    async def _fetch_week(self, week: str) -> dict[int, list[MeebookTask]]:
        """Fetch one Meebook weekplan and distribute tasks to children."""
        student_plans = await self.client.widgets.get_meebook_weekplan(
            child_filter=self.widget_context.child_filter,
            institution_filter=self.widget_context.institution_filter,
            week=week,
            session_uuid=self.widget_context.session_uuid,
        )

        result: dict[int, list[MeebookTask]] = {
            child.id: [] for child in self.profile.children
        }

        for plan in student_plans:
            child = self._match_child(plan.name)
            if child and child.id in result:
                for day_plan in plan.week_plan:
                    result[child.id].extend(day_plan.tasks)

        return result

    @_tolerate_transient_failures
    async def _async_update_data(self) -> MeebookWeekplanData:
        """Fetch Meebook tasks for current and next week."""
        now = dt_util.now()
        current_week = now.strftime("%G-W%V")
        next_week = (now + timedelta(weeks=1)).strftime("%G-W%V")

        async with _aula_api_errors(self.token_manager, self.client):
            current = await self._fetch_week(current_week)
            try:
                next_week_data = await self._fetch_week(next_week)
            except AulaAuthenticationError:
                raise
            except HttpRequestError:
                # Optional future data must not hide the current week's tasks.
                # Authentication errors still reach the outer error translator.
                LOGGER.warning("Could not fetch next week's Meebook tasks")
                next_week_data = None

        return MeebookWeekplanData(current=current, next_week=next_week_data)


class AulaHuskelistenCoordinator(
    _AulaWidgetCoordinator[dict[int, HuskelistenChildData]],
):
    """Coordinator for fetching Huskelisten reminders."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AulaApiClient,
        profile: Profile,
        widget_context: WidgetContext,
        token_manager: AulaTokenManager,
    ) -> None:
        """Initialize the Huskelisten coordinator."""
        super().__init__(
            hass,
            client,
            profile,
            widget_context,
            token_manager,
            name="Aula Huskelisten",
            update_interval=timedelta(seconds=HUSKELISTEN_POLL_INTERVAL),
        )

    @_tolerate_transient_failures
    async def _async_update_data(self) -> dict[int, HuskelistenChildData]:
        """Fetch Huskelisten reminders and distribute to children."""
        now = dt_util.now()
        from_date = now.strftime("%Y-%m-%d")
        due_no_later_than = (now + timedelta(days=30)).strftime("%Y-%m-%d")

        async with _aula_api_errors(self.token_manager, self.client):
            user_reminders_list = await self.client.widgets.get_momo_reminders(
                children=self.widget_context.child_filter,
                institutions=self.widget_context.institution_filter,
                session_uuid=self.widget_context.session_uuid,
                from_date=from_date,
                due_no_later_than=due_no_later_than,
            )

        result: dict[int, HuskelistenChildData] = {
            child.id: HuskelistenChildData() for child in self.profile.children
        }

        for user_reminders in user_reminders_list:
            child = self._match_child(user_reminders.user_name)
            if child and child.id in result:
                result[child.id].team_reminders.extend(user_reminders.team_reminders)
                result[child.id].assignment_reminders.extend(
                    user_reminders.assignment_reminders
                )

        return result
