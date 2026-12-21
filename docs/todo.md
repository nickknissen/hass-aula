# Todo: "Help us confirm this"

When Aula sends a value or shape we only infer, keep a sample without personal data and
raise a repair issue that asks the user to attach diagnostics to an issue. Ported from
bilkatogo (`../bilkatogo`, commit 70f60aa: `src/bilkatogo/models/unconfirmed.py`,
`custom_components/bilkatogo/unconfirmed.py`).

Spans two repos: the `aula` library (`../aula`) detects and samples; hass-aula stores,
raises the repair issue and adds the samples to diagnostics.

## Decisions

- 2026-12-21: started; inventory below taken from aula v1.28.1 (the pin) and hass-aula
  `main` at cdf6072.
- 2026-12-21: first round confirmed: the aula PR comes first (model + `presence_status`,
  `message_type`, `widget_body`), then hass-aula.
- 2026-12-21: sample rule decided by the user: "keep what makes the best report", so
  bilkatogo's rule adapted (`shareable()` in `aula/models/unconfirmed.py`). Kept: keys,
  true/false/null, numbers < 1,000,000 not under a key ending in "id", text under
  `SAFE_TEXT_KEYS` (Aula's or a provider's own wording, max 80 chars). Dates and times
  keep their format with digits masked to 9; other text becomes `<text, N characters>`;
  ids become `<number>`; non-field-name keys become `<key>`; lists keep 10 items.
  Supersedes the stricter "keys plus one value" default first used in #316.
- 2026-12-21: aula API is a context manager, not a field on models:
  `with collect_unconfirmed() as found:` collects `UnconfirmedShape(kind, sample)` from
  every call inside the block (ContextVar; `asyncio.gather` tasks inherit it). Reports start
  in `from_dict` methods and module helpers that have no client. hass-aula wraps each
  coordinator's `_async_update_data` in it.
- 2026-12-21: `presence_status` also reports status 9 `NOT_ARRIVED`, a known value
  never seen on web. `message_type` knows `Message`, `MessageEdited`, `MessageDeleted`,
  `AutoReply`, `RecipientsAdded`, `RecipientsRemoved`. The Meebook JWT-expiry body is
  known and not reported.

## Open questions

- [x] Sample rule: decided 2026-12-21, see Decisions.
- [x] Fix the two bugs below: yes, decided 2026-12-21 (after #197), one PR per repo.
- [ ] hass-aula release: held until both bug fixes are in. Unreleased on `main` since
      v1.10.0 is more than this feature (#188 pick-up and report_sick, #178 refresh
      tokens, #194, dependency bumps); confirm with the user before releasing.

## Plan

### aula library
- [x] `UnconfirmedKind` / `UnconfirmedShape` / `collect_unconfirmed` in
      `src/aula/models/unconfirmed.py`; kinds `presence_status`, `message_type`,
      `widget_body`. PR nickknissen/aula#316, branch `feat/unconfirmed-shapes`, worktree
      `../aula-wt-unconfirmed`
- [x] Merge #316, release aula 1.30.0 (on PyPI 2026-12-21)
- [x] Bump the pin in `manifest.json` / `requirements.txt` to 1.30.0 (hass-aula branch
      `feat/unconfirmed-shapes`; 1.29's `RepeatPattern` is compatible, all tests pass)
- [ ] Later: `_SkippedRecords` records that fail to parse could report too

### hass-aula (branch `feat/unconfirmed-shapes`)
- [x] `unconfirmed.py`: first sample per kind per entry in a `Store`
      (`hass_aula.<entry_id>.unconfirmed`), dropped when the integration version changes
- [x] Hook: `_tolerate_transient_failures` runs each poll inside `collect_unconfirmed()`
      and records what it met, also when the poll fails. Setup sets
      `coordinator.unconfirmed` on every coordinator before the first refresh
- [x] Repair issue `unconfirmed_shape` (strings.json + en/da); `quality_scale.yaml`
      comment updated
- [x] Samples in `diagnostics.py` under `unconfirmed`
- [x] `async_remove_entry` removes the store and issue
- [x] README troubleshooting entry; tests in `tests/test_unconfirmed.py`
- [x] Open the PR: nickknissen/hass-aula#196 (merged 2026-12-21)
- [x] hass-side checks, PR #197 (merged 2026-12-21): `LocalKind` in
      `unconfirmed.py`; coordinators call `self._report_unconfirmed(kind, sample)`, which
      the poll records with aula's reports. `activity_type` (sample: the value and the day
      through aula's `shareable`) and `widget_child_match` (`matched` none/partial, source
      = coordinator name, names as word lengths only)
- [ ] `notification` moved to aula: the missing-id fallback is inside
      `Notification.from_dict`, so only aula sees the payload. The captured shape
      (aula test `test_notification_android_fields_are_mapped`) uses `notificationId`,
      `notificationArea`, `triggered`, `expires`, `postTitle`

## Kinds (candidates)

Detectable while polling:

- [x] (aula#316) `presence_status`: status outside 0–9 (`daily_overview.py`); 9 `NOT_ARRIVED` never
      seen on web. Today: warning, sensor shows unknown
- [x] (hass) `activity_type`: day plan activity outside 0–4 (`coordinator.py` ~344, `calendar.py`
      ~88). Today: day silently dropped from the presence calendar
- [ ] `presence_flags`: `is_default_*` / `selfDecider*` missing. Today: placeholder
      06:30/23:59 shown as real times
- [ ] `sleep_interval`: `sleepIntervals` shape undocumented; nap in progress never seen
- [ ] `notification`: guessed alias keys (`notification.py` 40–74); ids falling back to
      `"unknown"` collapse in the new-notification check
- [x] (aula#316) `message_type`: thread preview keeps only `Message` / `MessageEdited`
- [x] (aula#316) `widget_body`: EasyIQ envelope, Meebook/Huskelisten error bodies, MU body
- [x] (hass) `widget_child_match`: widget rows matched to children by display name; misses dropped

Only on user action (record the reply when the action runs):

- [ ] `report_sick` (`update_presence_status`): any non-bool reply counts as success
- [ ] `update_presence` (`update_presence_template`): reply ignored
- [ ] `download_attachment`: unknown attachment variants

Not detectable from hass-aula: the open live-session questions in `../aula/docs/backlog.md`
(P5), and employee-only presence endpoints that hass-aula never calls.

## Bugs found along the way

- [x] `coordinator.py` read `child._raw["userId"]`; now `Child.user_id`, falling back to
      the Aula id as before. A profile context without `data.userId` now skips the
      widgets with a warning instead of failing setup (`KeyError`). Branch
      `fix/widget-user-ids`
- [x] MU widget parser raised `AttributeError` / `KeyError` on an unexpected body, so HA
      logged "unexpected error". Fixed in aula PR nickknissen/aula#323
      (`_parse_widget_records`: non-object body -> warning + `widget_body` report -> [];
      a record that fails is skipped). Released in aula 1.30.1 (a patch, with six other
      fixes); hass-aula pin bumped on branch `chore/aula-1.30.1`.
      Not changed: a dict body without `opgaver`/`personer` still reads as empty with no
      warning, since we do not know if MU leaves the key out for an empty week. A
      candidate for a report once we know.
- [x] `.venv` had aula 1.27.0; now 1.30.0
- Note: `../aula` was on `feat/scriptable-login` (v1.19.0+5); branch library work off an
  up-to-date `main`

## Done

- 2026-12-21: aula PR #316 merged; aula 1.30.0 released.
