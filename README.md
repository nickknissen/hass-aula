# Aula for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/nickknissen/hass-aula)](https://github.com/nickknissen/hass-aula/releases)
[![License](https://img.shields.io/github/license/nickknissen/hass-aula)](LICENSE)
[![GitHub Issues](https://img.shields.io/github/issues/nickknissen/hass-aula)](https://github.com/nickknissen/hass-aula/issues)

A Home Assistant integration for [Aula](https://www.aula.dk) — the Danish school communication platform. Track your children's school presence and school calendar directly in Home Assistant.

> **Note:** Aula is a Danish platform. Authentication requires a Danish **MitID** account.

---

## Features

- **Presence tracking** — Know whether your child is present, sick, absent, on a field trip, or checked out, with check-in/out times, entry/exit times, location, and registered naps as attributes
- **School calendar** — Upcoming events including teacher, substitute, and location info
- **Presence plan** calendar with each child's planned drop-off and pick-up for the coming days, and who picks them up
- **Notifications** — Fires a Home Assistant event for each new Aula notification, enabling automations to push alerts to your phone
- **Set pick-up times** — The `hass_aula.update_presence` action writes planned drop-off/pick-up times back to Aula for one or more children at once
- **Report sick** — The `hass_aula.report_sick` action reports a child sick for today, or takes the report back
- **Multi-child support** — Each child gets their own device with a full set of entities
- **Automatic re-authentication** — Prompts for re-login when your session expires

---

## Why a separate integration?

[scaarup/aula](https://github.com/scaarup/aula) came first, is in the HACS default store, and still works — if it covers what you need, use it. This project exists because of a structural difference, not a missing feature.

Everything Aula-specific here — the MitID login flow, the API client, the data models — lives in [`aula`](https://pypi.org/project/aula/), a standalone typed Python package with its own test suite and release cycle. It ships a CLI and can be used from any program, and this repository is only the thin Home Assistant layer on top. That split is what makes the rest practical: a coordinator per data domain with its own poll interval, typed models rather than dictionary lookups, reauthentication and reconfiguration flows, diagnostics, and translations.

Arriving there as a pull request would have meant replacing almost all of the existing integration's internals in one go — a rewrite wearing a PR's clothes, aimed at a codebase whose users are happy with it. Two integrations making different trade-offs seemed healthier than one disruptive change. Ideas still travel between them: `get_thread_messages` came from [a fork](https://github.com/dkpoulsen/hass-aula) of this project. And where the two look most alike — speaking the MitID protocol — both trace back to the same upstream, [Hundter/MitID-BrowserClient](https://github.com/Hundter/MitID-BrowserClient).

---

## Prerequisites

- Home Assistant **2026.3.0** or newer
- An [Aula](https://www.aula.dk) account with children registered
- A Danish **MitID** account, with either the MitID app on your phone or a MitID code display (kodeviser)

---

## Installation

### Via the Marketplace (Recommended)

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=nickknissen&repository=hass-aula&category=integration)

1. Go to **Settings → Marketplace**
2. Search for **Aula for Home Assistant** (by nickknissen) and click **Install**
3. Restart Home Assistant

On Home Assistant before 2026.11, the Marketplace is the HACS custom integration instead: open **HACS**, search for **Aula for Home Assistant** and click **Download**, then restart. The button above works there too.

### Manual

1. Download the [latest release](https://github.com/nickknissen/hass-aula/releases/latest)
2. Copy the `custom_components/hass_aula` folder into your Home Assistant `custom_components` directory
3. Restart Home Assistant

---

## Configuration

The integration is configured entirely through the UI — no YAML required.

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Aula**
3. Enter your **MitID username** and pick a login method

**MitID app**

4. A QR code will appear on screen — scan it with the **MitID app** on your phone
5. Approve the login on your phone, then click **Submit** in Home Assistant

**MitID code display (kodeviser)**

4. Enter your **MitID password** and the 6 digits shown on your code display
5. Read the code right before you submit, since it expires quickly

The password and the code are used for that one login only. Neither is stored in Home Assistant.

Once authenticated, the integration discovers all children on your account and creates a device for each one.

> If your session expires, Home Assistant will notify you and prompt you to re-authenticate with the same method you chose at setup.

---

## Entities

The following entities are created **per child**:

### Sensors

Attributes holding text from school, such as messages, notifications, homework, weekly plans, reminders and loans, are not saved in the history database. The sensor values are.

**Per child:**

| Entity | Description |
|--------|-------------|
| `sensor.<child>_presence` | Current presence status (see values below) |

**Presence sensor attributes:**

| Attribute | Description |
|-----------|-------------|
| `check_in_time` | Time the child checked in |
| `check_out_time` | Time the child checked out |
| `entry_time` | Today's planned drop-off time. Empty when none is planned |
| `exit_time` | Today's planned pick-up time. Empty when none is planned |
| `exit_with` | Name of the person who picked up the child, as Aula records it |
| `self_decider_start_time` | Start of today's self-decider window, as the day overview has it (what the Aula app shows); from today's presence template when the overview has none. Empty on a day that is not a self-decider day |
| `self_decider_end_time` | End of that window |
| `activity_type` | How the child leaves today: `picked_up_by`, `self_decider`, `send_home`, `go_home_with` or `drop_off_time`, as `update_presence` names them. A day changed for today alone wins over the repeating plan. Empty when nothing is planned today |
| `pickup_responsibles` | Who may pick the child up, as the Aula app lists them: family with their relation (`Værge Et (Far)`) and saved suggestions by name, written as `update_presence`'s `exit_with` wants them. Read at most hourly; `null` until Aula has answered. |
| `location` | Current reported location |
| `sleep_intervals` | Naps as the institution registered them, e.g. `[{"id": 27707363, "startTime": "12:05:00", "endTime": "13:15:00"}]`. Mostly relevant for daycare. Passed through as delivered, so the keys are whatever the API sends |

**Presence status values:**

| Value | Meaning |
|-------|---------|
| `present` | Child is at school |
| `not_present` | Child is not at school |
| `sick` | Reported sick |
| `reported_absent` | Reported absent |
| `fieldtrip` | On a field trip |
| `sleeping` | Sleeping (e.g. nursery) |
| `spare_time_activity` | In a spare time activity |
| `physical_placement` | Physical placement |
| `checked_out` | Checked out |
| `not_arrived` | Has not arrived |

**Per profile (parent account):**

| Entity | Description |
|--------|-------------|
| `sensor.<profile>_unread_notifications` | Number of unread Aula notifications |
| `sensor.<profile>_latest_messages` | Number of unread message threads |

**Unread notifications sensor attributes:**

| Attribute | Description |
|-----------|-------------|
| `total` | Total number of notifications |
| `recent` | List of the 5 most recent notification titles |

**Latest messages sensor attributes:**

| Attribute | Description |
|-----------|-------------|
| `messages` | The 5 most recent message threads |

Each entry in `messages` carries `thread_id`, `subject`, `sender`, `date`, `unread`,
`has_attachments` and a `preview` of the newest message in that thread (clipped to
200 characters). `has_attachments` describes that newest message, and is `false`
when the thread's messages could not be fetched.
Pass a `thread_id` to [`hass_aula.get_thread_messages`](#hass_aulaget_thread_messages)
to read the full text, or to [`hass_aula.mark_thread_read`](#hass_aulamark_thread_read)
to mark it as read.

### Meebook weekplan

Created per child when a Meebook data provider is selected during setup. Aula
advertises Meebook under two widget IDs — `0004` (ugeplan) and `0119` (Meebook
overblik) — and either one enables the sensor. Selecting both still yields a
single sensor per child.

| Entity | Description |
|--------|-------------|
| `sensor.<child>_meebook_weekplan` | Number of tasks in the **current** ISO week |

**Meebook weekplan sensor attributes:**

| Attribute | Description |
|-----------|-------------|
| `tasks` | This week's tasks, each with `title`, `type` and `content` (at most 20 items) |
| `next_week_tasks` | Next ISO week's tasks, same shape, with its own 20-item limit |
| `next_week_available` | `false` when next week could not be fetched on the last refresh |

The state counts this week's tasks only; next week's tasks never change it, and
`tasks` stays this week's list. Both lists are omitted when empty, so
`next_week_available` is what separates an empty week from a failed request — a
week that was fetched and simply has no tasks still reports `true`.

If only the next-week request fails (connection problem, server error, or rate
limit), this week's data stays available and `next_week_available` turns
`false`. Stale next-week tasks are dropped rather than carried over, and the
next successful poll brings them back. An expired session is not treated as
optional data: it still triggers the usual token refresh and, failing that,
re-authentication.

Meebook wants each guardian to log in there once before it shares anything. Until
then the sensor is unavailable, and a repair issue asks you to log in at
[Meebook](https://app.meebook.com). The sensor comes back on the next poll, or
right away if you reload the integration.

Because empty lists are omitted, default the attribute in templates:

```yaml
{% set next_week = state_attr('sensor.emma_meebook_weekplan', 'next_week_tasks') or [] %}
{{ next_week | map(attribute='title') | list | join(', ') }}
```

### EasyIQ weekplan

Created per child when EasyIQ is selected as a data provider during setup.

| Entity | Description |
|--------|-------------|
| `sensor.<child>_weekplan` | Number of entries in the current ISO week |

**EasyIQ weekplan sensor attributes:**

| Attribute | Description |
|-----------|-------------|
| `appointments` | This week's entries (at most 20 items) |

Each entry carries `title`, `start`, `end`, `class_name`, `description` and
`is_notice`. `description` is the body as the HTML EasyIQ authored.

`is_notice` marks the rows EasyIQ files under no subject — "Vigtig information"
and similar. These carry their own `start`, so the day a notice belongs to is
preserved rather than being flattened to the top of the week:

```yaml
{% set week = state_attr('sensor.emma_weekplan', 'appointments') or [] %}
{% for n in week if n.is_notice %}
{{ as_timestamp(n.start) | timestamp_custom('%A %d/%m') }}: {{ n.title }}
{% endfor %}
```

### Calendar

| Entity | Description |
|--------|-------------|
| `calendar.<child>_school` | Upcoming school events including teachers, substitutes, and location |
| `calendar.<child>_presence_plan` | Planned drop-off and pick-up for each day, from Aula's Komme/gå plan |

Aula returns a separate row for every adult attached to a lesson. These are
merged into a single event, so a co-taught lesson appears once, with every
teacher named in the event description.

A cancelled lesson stays in the calendar with a marked title, for example `Dansk (cancelled)`, in Home Assistant's language.

A booked parent meeting shows at the time slot you booked for that child. In Aula's own calendar data a meeting spans the whole period parents can book in, often several days. A meeting you have not booked yet still shows that whole period.

**Presence plan:** each planned day is one event, from drop-off to pick-up. The title says how the child gets home, for example `Picked up by Jane Doe (Mor)`, in Home Assistant's language. A self-decider day ends at the end of its window, and the title shows the window. The day's comment is the event description.

- A day with only one planned time is an all-day event.
- Days without a plan, and vacation days, have no event.
- A period the institution is closed is one all-day event, for example `Closed: Juleferie`, and replaces the planned days in it.
- The calendar is on while the child is planned to be at the institution, and also during a closed period. An automation that starts on any event in this calendar can check the title.

---

## Actions

All actions act on your Aula account, so only administrators can call them from a dashboard or the app. Automations and scripts can still use them.

### `hass_aula.update_presence`

Sets the planned drop-off and pick-up times for one or more children — the same thing you would otherwise do by hand under **Komme/gå** in Aula.

Target one or more **child devices** (or any entity belonging to them). Every targeted child gets the same times, so a single call can cover all your children.

| Field | Required | Description |
|-------|----------|-------------|
| `entry_time` | yes | Time the child is dropped off, e.g. `08:00` |
| `exit_time` | yes | Time the child is picked up or allowed to leave, e.g. `15:30`. With `self_decider`, the earliest time the child may leave |
| `date` | no | Day to update. Defaults to today |
| `activity_type` | no | `picked_up_by` (default), `self_decider`, `send_home`, `go_home_with`, `drop_off_time` |
| `self_decider_end_time` | no | Only with `self_decider`: the latest time the child may leave, so they may go any time from `exit_time` until then, as in Aula. Defaults to `exit_time` |
| `exit_with` | conditional | Who picks up the child. **Required** for `picked_up_by` and `go_home_with`. Include the relation exactly as Aula shows it, e.g. `"Nick Nissen (Far)"` |
| `comment` | no | Note for the staff |
| `repeat` | no | `never` (default), `weekly`, `every_2_weeks` |
| `expires_at` | no | When a repeating entry stops. Defaults to the end of the school year |

If a template already exists for that date it is **updated**, not duplicated. A spare-time activity (fritidsaktivitet) saved on that day is kept. The presence sensors refresh automatically once the change is accepted.

```yaml
action: hass_aula.update_presence
target:
  device_id:
    - abc123def456  # Emilie
    - 789ghi012jkl  # Karla
data:
  entry_time: "08:00"
  exit_time: "15:30"
  activity_type: picked_up_by
  exit_with: "Nick Nissen (Far)"
  comment: "Går til fodbold bagefter"
```

**Let a child walk home on their own between 14:00 and 16:00:**

```yaml
action: hass_aula.update_presence
target:
  device_id: abc123def456
data:
  entry_time: "08:00"
  exit_time: "14:00"
  activity_type: self_decider
  self_decider_end_time: "16:00"
```

**Leave work early on Fridays:**

```yaml
automation:
  - alias: "Early Friday pickup"
    triggers:
      - trigger: time
        at: "06:00:00"
    conditions:
      - condition: time
        weekday:
          - fri
    actions:
      - action: hass_aula.update_presence
        target:
          device_id: abc123def456
        data:
          entry_time: "08:00"
          exit_time: "13:00"
          exit_with: "Nick Nissen (Far)"
```

### `hass_aula.report_sick`

Reports one or more children sick for today, or takes the report back (`sick: false` sets them "not arrived", as the
guardian dashboard does). Aula has no sick report for another day; use `update_presence` or a vacation for a planned
absence. An institution can withhold sick reports from guardians, in which case Aula refuses the call.

```yaml
action: hass_aula.report_sick
target:
  device_id: abc123def456  # the child's device
data:
  sick: true
```

### `hass_aula.get_thread_messages`

Returns the full text of the messages in one thread, with each message's sender, send time and attachments. The `latest_messages` sensor only carries 200-character previews, so this is how you read a whole message.

| Field | Required | Description |
|-------|----------|-------------|
| `thread_id` | yes | Thread to read. Taken from the `messages` attribute of the Latest messages sensor |
| `limit` | no | How many of the newest messages to return, 1–50. Defaults to 5 |
| `config_entry_id` | no | Which Aula account to read. Only needed if you have more than one configured |

This action returns a response, so call it with `response_variable`:

```yaml
sequence:
  - action: hass_aula.get_thread_messages
    data:
      thread_id: >
        {{ state_attr('sensor.test_parent_latest_messages', 'messages')[0].thread_id }}
    response_variable: thread
  - action: notify.mobile_app_my_phone
    data:
      message: "{{ thread.messages[0].content }}"
```

Each entry in `messages` carries:

| Key | Description |
|-----|-------------|
| `id` | Message ID |
| `content` | The message as plain text |
| `content_markdown` | The message as Markdown |
| `sender` | Name of the sender, or `null` |
| `sent_at` | When the message was sent, as an ISO 8601 string, or `null` |
| `attachments` | The files and links attached to the message. An empty list when there are none |

Each entry in `attachments` carries:

| Key | Description |
|-----|-------------|
| `id` | Attachment ID, or `null` |
| `name` | File name, link name or document title |
| `type` | `file` (an uploaded file), `media` (a gallery image or video), `link` (a link to a cloud drive), `document` (a secure document), or `null` if Aula sent none of these |
| `url` | Where the file or link points. `null` for a secure document |
| `created` | When the attachment was added, as an ISO 8601 string, or `null` |

### `hass_aula.mark_thread_read`

Marks a message thread as read in Aula, the same way opening it in Aula does. Useful once an automation has passed a message on, for example read it aloud or sent it to your phone. The Latest messages sensor updates straight afterwards.

| Field | Required | Description |
|-------|----------|-------------|
| `thread_id` | yes | Thread to mark. Taken from the `messages` attribute of the Latest messages sensor |
| `config_entry_id` | no | Which Aula account the thread belongs to. Only needed if you have more than one configured |

Only threads in your own mailbox can be marked. A thread in a shared inbox, such as a class's common inbox, is refused with an error. A message that arrives while the thread is being marked may stay unread.

The action can return a response, `{"thread_id": ..., "marked": ...}`. `marked` is `false` when the thread holds no message that can be marked as read.

```yaml
sequence:
  - variables:
      thread_id: >
        {{ state_attr('sensor.test_parent_latest_messages', 'messages')[0].thread_id }}
  - action: hass_aula.get_thread_messages
    data:
      thread_id: "{{ thread_id }}"
    response_variable: thread
  - action: notify.mobile_app_my_phone
    data:
      message: "{{ thread.messages[0].content }}"
  - action: hass_aula.mark_thread_read
    data:
      thread_id: "{{ thread_id }}"
```

### `hass_aula.download_attachment`

Saves a message attachment in an `aula` folder in your media folder (`/media/aula/` on a default install) and returns where it landed. From there you can pass it to `ai_task.generate_data`, for example to let an AI read a spelling list or the plan for a theme day.

| Field | Required | Description |
|-------|----------|-------------|
| `thread_id` | yes | Thread the attachment is in |
| `attachment_id` | yes | The attachment's `id` from [`hass_aula.get_thread_messages`](#hass_aulaget_thread_messages). It must be in one of the 5 newest messages in the thread |
| `config_entry_id` | no | Which Aula account the thread belongs to. Only needed if you have more than one configured |

Only files and images stored in Aula can be downloaded (`type` is `file` or `media`), up to 25 MB. A link to a cloud drive or a secure document fails with an error. The action looks the attachment up again itself, so it does not depend on the `url` from an earlier `get_thread_messages` call still working.

The file is named after the attachment's ID and its cleaned-up name: `Ugeplan uge 47.pdf` with ID 123 becomes `123_ugeplan_uge_47.pdf`. Downloading the same attachment again replaces the file.

The action can return a response:

| Key | Description |
|-----|-------------|
| `path` | Where the file was saved |
| `media_content_id` | The file's media source ID, ready for an action that takes media |
| `content_type` | The file type guessed from its extension, such as `application/pdf`, or `null` if it is unknown |

```yaml
sequence:
  - action: hass_aula.get_thread_messages
    data:
      thread_id: "{{ thread_id }}"
    response_variable: thread
  - action: hass_aula.download_attachment
    data:
      thread_id: "{{ thread_id }}"
      attachment_id: "{{ thread.messages[0].attachments[0].id }}"
    response_variable: file
  - action: ai_task.generate_data
    data:
      task_name: School days
      instructions: List the special school days in this file.
      attachments:
        - media_content_id: "{{ file.media_content_id }}"
          media_content_type: "{{ file.content_type }}"
    response_variable: result
```

The AI providers in Home Assistant read images and PDFs. Other files, such as a DOCX, still download, but `ai_task.generate_data` refuses them.

The media browser only lists images, video and audio, so saved PDFs do not show up there. Use `hass_aula.clear_attachments` to delete them.

### `hass_aula.clear_attachments`

Deletes the files that `hass_aula.download_attachment` saved. Other files in your media folder are left alone. Only administrators can use this action.

| Field | Required | Description |
|-------|----------|-------------|
| `days` | no | Only delete files saved more than this many days ago, from 1 to 3650. Leave it out to delete all of them |

```yaml
action: hass_aula.clear_attachments
data:
  days: 30
```

---

## Events

### `hass_aula_notification`

Fired each time a **new** notification appears on your Aula account (checked every 5 minutes). The first fetch after startup is silent — events are only fired for notifications that arrive after Home Assistant starts.

| Field | Type | Description |
|-------|------|-------------|
| `notification_id` | `string` | Unique notification ID |
| `title` | `string` | Notification title |
| `module` | `string \| null` | Aula module that generated the notification (e.g. `"messaging"`) |
| `event_type` | `string \| null` | Event type within the module |
| `related_child_name` | `string \| null` | Name of the child this notification relates to |
| `created_at` | `string \| null` | ISO timestamp of when the notification was created |

Home Assistant saves events in its history database. To keep notification titles and child names out of it, exclude the event:

```yaml
recorder:
  exclude:
    event_types:
      - hass_aula_notification
```

---

## Automation Examples

**Notify when your child arrives at school:**

```yaml
automation:
  - alias: "Child arrived at school"
    trigger:
      - platform: state
        entity_id: sensor.emma_presence
        to: "present"
    action:
      - service: notify.mobile_app_my_phone
        data:
          message: "Emma has arrived at school"
```

**Notify when your child is reported sick:**

```yaml
automation:
  - alias: "Child reported sick"
    trigger:
      - platform: state
        entity_id: sensor.emma_presence
        to: "sick"
    action:
      - service: notify.mobile_app_my_phone
        data:
          message: "Emma has been reported sick today"
```

**Push a notification to your phone when a new Aula message arrives:**

```yaml
automation:
  - alias: "Forward Aula notification to phone"
    trigger:
      - platform: event
        event_type: hass_aula_notification
    action:
      - service: notify.mobile_app_my_phone
        data:
          title: "Aula: {{ trigger.event.data.title }}"
          message: >
            {% if trigger.event.data.related_child_name %}
              {{ trigger.event.data.related_child_name }}: {{ trigger.event.data.title }}
            {% else %}
              {{ trigger.event.data.title }}
            {% endif %}
```

**Only forward unread messages from a specific module:**

```yaml
automation:
  - alias: "Forward Aula messages"
    trigger:
      - platform: event
        event_type: hass_aula_notification
        event_data:
          module: messaging
    action:
      - service: notify.mobile_app_my_phone
        data:
          title: "New Aula message"
          message: "{{ trigger.event.data.title }}"
```

---

## Update Intervals

| Data | Interval |
|------|----------|
| Presence & times | Every 5 minutes |
| Notifications | Every 5 minutes |
| School calendar | Every 60 minutes |

If a poll fails with a connection problem, server error or rate limit, entities
keep their last data for up to two failed polls in a row. They go unavailable
on the third.

---

## Troubleshooting

**QR code does not appear**
- Make sure no browser extension is blocking iframes or SVGs
- Try opening the integration setup in a different browser

**Authentication fails after scanning QR**
- Ensure you are approving in the MitID app *before* clicking Submit
- Check that your MitID app is up to date

**No children found after setup**
- Verify that your Aula account has children linked to it
- Try re-authenticating via **Settings → Devices & Services → Aula → Reconfigure**

**Entities show unavailable**
- Check Home Assistant logs for connection or rate limit errors
- Aula may be temporarily unavailable — the integration will retry automatically

**A repair asks you to help confirm how the integration reads Aula**
- Aula sent something in a form the integration has not seen from a real account before, such as an unknown presence status. The integration keeps working, but that part may show wrong.
- To help, download the diagnostics (**Settings → Devices & Services → Aula → ⋮ → Download diagnostics**) and attach them to an [issue](https://github.com/nickknissen/hass-aula/issues). They hold a sample of what Aula sent, with field names, codes and counts but without names, messages or ids.
- You can also ignore it. It goes away when the integration is updated.

---

## Development

### Setup

1. Clone the repository and create a virtual environment:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. Install [prek](https://prek.j178.dev) and use the provided pre-commit config:

   ```bash
   uv tool install prek
   prek install
   ```

### Running Home Assistant locally

```bash
scripts/develop
```

This starts a local Home Assistant instance with the integration loaded from `custom_components/`.

## Contributing

Contributions are welcome! Please open an [issue](https://github.com/nickknissen/hass-aula/issues) or submit a pull request.

---

## License

This project is licensed under the [MIT License](LICENSE).
