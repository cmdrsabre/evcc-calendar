# Changelog

## 0.8.2
- Fix: no "car not plugged in" push after an appointment ended in the calendar while the car is still out. Started trips are remembered until return plus `return_buffer_min`.
- The charging window of the next planned appointment starts only once the car is back plus `return_buffer_min`, also when the calendar no longer lists the trip.
- An earlier trip inside the window is now also shown on the card of the next planned appointment ("12 % → 45 % by 15:24 (before the trip), then 44 % → 85 % 16:35 – 18:55") and added to the "plan set" push. The second part starts after return plus buffer.

## 0.8.1
- New `return_buffer_min` (default 30, also in the Settings tab): between chained appointments the return is assumed this much later, so more is charged before the earlier trip and a late departure or return does not leave you short.
- A plan past its time that evcc is still charging is no longer replaced by the next one.
- A later appointment whose charging window is interrupted by a trip now shows both parts: how much is charged before the departure and the rest after the return.
- Fix: city names of several words were cut after the first word before geocoding ("Neu Musterdorf" became "Neu"), and street names with a separate word like "Neue Straße" lost their name; both could match some other street with the same house number. The location text is now searched as written first, the cut-out address only second; a hit with a different postal code is rejected. For a hyphenated "town-district" the town alone is tried too. If the street is unknown but postal code and town are written, the distance is estimated to the town centre and marked as estimated.
- Fix: no "car not plugged in" push while the car is out on an earlier appointment or within `return_buffer_min` after its return, and the card shows the charging window starting only once it is back.
- Appointment cards show the expected charge levels with the charging window ("Planned charge: 30 % → 60 %, …"), also for appointments that follow one without charging need.
- MQTT for Home Assistant (with `publish`): the next three appointments as sensors with details (no addresses), a problem sensor, all announced through MQTT discovery. With the new `evcc.mqtt.control` (default off) Home Assistant can also switch preheating, set the charge target and car / no car, and press "check now" (always a dry run).
- A push goes out as soon as the car is plugged in with a charge limit below `vehicle_limit_min`, whether or not a charge is planned (at most every 12 h; before, only when a planned charge needed more).
- Optional preconditioning through Home Assistant: choose a `climate` entity per evcc vehicle (Settings tab, pick from the list or type the id). Before an appointment, with the car plugged in and colder than 15 °C, the climate is switched on to 20 °C, one minute of lead per degree below the target, so it is warm when you leave (appointment start minus travel time). Sent once per appointment, never switched off by the service. Every eligible appointment has its own on/off switch (default on; off for short trips below `min_car_km` or with a target at or below the evcc minimum).
- The temperature that counts is the forecast outside temperature at departure plus 3 K. Since beta.2 the car's own sensor is not used (vehicle clouds report it late or not at all), and the switch-on command is sent even if Home Assistant still shows the climate as on.
- The charge plan gets extra time for the energy the heater takes (`precond_heater_kw`, default 3 kW).
- While heating, evcc keeps charging at least at its minimum (`smart` with always charge "once", session limit 100 %; `minpv` on older evcc versions); the previous mode and limit are restored afterwards. In dry-run mode nothing is written.

## 0.8.0
- Optional MQTT link (`evcc.mqtt`, also in the Settings tab; plain MQTT with user and password, the password only via environment variable `EVCC_MQTT_PASSWORD`).
- Live status from evcc's retained MQTT topics instead of polling `/api/state`: updates arrive as soon as evcc publishes them. If MQTT does not deliver (broker down, wrong login, evcc offline), evcc is polled over HTTP as before and the live box says why. Topics with secrets (sponsor token, certificates, passwords) are never subscribed to or kept.
- The service can publish the next plan as retained topics under `evcc-calendar/` (`plan`, `plan/soc`, `plan/time`, `plan/title`, `plan/action`, `run/time`, `run/ok`, `run/dry_run`, `run/problems`, `status` = online/offline via last will), e.g. for a Home Assistant card.
- Calendars can also be read from ICS subscription URLs (`ics` in `config.yaml`, e.g. Google's secret iCal address; URL only via environment variable, never shown in errors or logs). Recurring appointments, exceptions, moved occurrences and time zones are supported; the same cache fallback, error notice and card label as for Home Assistant calendars apply. New dependencies: icalendar (BSD-2-Clause), recurring-ical-events and x-wr-timezone (LGPL-3.0-or-later, unmodified).

## 0.7.1
- Fix: OpenRouteService switched off `api.openrouteservice.org` (HTTP 410 "Gone"). Geocoding and routes now use the new `api.heigit.org` URLs (same API key). Before this fix, appointments without a stored route were not planned any more.

## 0.7.0
- Fix: the "plan not reachable in time (1–2 min late)" warning came almost daily although the charge buffer is configured. The buffer is subtracted from the plan time sent to evcc, and both lateness checks then measured against that already earlier time, so the buffer could never absorb a delay. Now a delay is only reported when evcc finishes later than plan time + the buffer that was planned in (stored with the plan, so the cold buffer counts too) and by at least `notify_min_late_min` (default 2, editable in the UI). The reported minutes are the delay beyond the buffer.
- One status chip at the top of the vehicle box: not plugged in / plugged in / charging with power / "not charging" when evcc has an active plan but no power has flowed for 3 minutes. The Live status box no longer repeats the chips.
- "evcc" button in the header opens the evcc web interface (`evcc.ui_url`, default `evcc.url`).
- New tab "Notifications": choose per message type (plan set/removed, planning hints, late/earlier start, not plugged in, car charge limit, outages and errors) which Home Assistant notify entities get it, with a test button, quiet hours (info and warnings are held back, errors always go out) and the minimum lateness. Without a custom choice `ha.notify_targets` applies as before.
- Settings tab: look-ahead days, check interval and minimum address match quality can be changed in the UI.
- New `ha.charge_limit`: when the car's charge limit is below `vehicle_limit_min`, it is raised via Home Assistant (e.g. Bluelink `number.ioniq_5_ac_charging_limit`). The warning says so, evcc's `vehicleLimitSoc` confirms it ("now at 100 %"), otherwise there is a new attempt after 3 hours and then a final warning. Can be switched off in the UI.
- Fix: the settings tab added one more click listener to "Show more" in the history on every load.

## 0.6.2
- Fix: appointments that follow each other directly are now planned as a tour (home → A → B → C → home) instead of as separate round trips from home. Before, every appointment counted its own return trip and the way out again, although there was no time to drive home, so three appointments of 48 km each needed 140 % instead of about 60 %. Between two chained appointments the car drives directly when there is no time at home, or when the charge gained at home in the gap is worth less than the detour (back home + out again − direct leg). The leg between the appointments is routed from place to place (cached like the others); otherwise the old behaviour (via home, with the charge gained in the gap) applies.
- The first card of a tour shows the whole tour in its bar (outbound, legs, return, reserve) and the tour length; the following cards show their own leg from the previous appointment and the expected charge on arrival. They get no charge window or cost, since the car does not come home in between.
- Fix: no more nonsensical charge window ("from 12:54 to 10:20") when the car is back home only after the planned end.

## 0.6.1
- Calendar view hides appointments that need no charging by default (status "below minimum", train, nearby, no location, manually off) and appointments that are not planned yet and whose own target is at or below evcc's minimum charge level, since evcc charges that anyway. A line above the list shows how many are hidden and shows them all on click; the choice is remembered in the browser. Planned and chained appointments and everything that needs attention stay visible.
- Fix: a push that one target rejected (e.g. Telegram refusing "(" in MarkdownV2, HA answers 500) was repeated every run, also to the targets that had already delivered it. Each target now gets its own call and a push counts as sent when at least one accepted it. Text for entities with `telegram` in the id is escaped for MarkdownV2.
- Fix: the "plan not effective" and "plan not reachable" warnings are no longer sent for plans whose time has already passed. The plan time in the "not effective" text is shown in local time instead of raw ISO.

## 0.6.0
- Several calendars: `ha.calendar` may be a list. All are read each run; a calendar that cannot be read falls back to its last state (own cache and error notice per calendar), the others are planned regardless. The same appointment (UID and start) in several calendars counts once.
- New pushes, checked once a minute from the cached live status (no planning run): warning 10 minutes before the planned charge start if the car is not plugged in; info when the car arrives with less charge than assumed so charging starts earlier (with the new start time; nothing for a higher charge level); warning when the plan can no longer be reached in time (shares its key with the existing evcc overrun warning, so it is sent once). The "earlier" info only comes when the car arrived below the reserve and the start moves at least 10 minutes earlier. A failed push is retried after 5 minutes at the earliest. For overlapping appointments the charge deadline is that of the trip that has to leave first.
- Each calendar card shows the display name of its source calendar as a small label behind the title (name from HA `GET /api/calendars`, falls back to the entity id).
- Overlapping car appointments (also ones outside the chain window) are no longer planned separately: the first one is planned with enough charge for the longest of the overlapping trips, the others get the status "overlap" and a conflict notice.
- Charge buffer: the plan time sent to evcc is earlier by `charge_buffer_min` (3) and, below `consumption.temp_threshold_c`, by `cold_buffer_min` (12) more, so small delays no longer trigger overrun reports. Both editable in the UI.

## 0.5.0
- Run history lists only runs with something to report (plan set or removed, problems, errors). Runs without changes are no longer stored; the tab shows the time of the last run instead.
- Identical consecutive entries are merged ("3× until ...").
- Problem texts are stored with each entry and shown in the history.
- History is paged (20 per page, "Show more"). `GET /api/history` takes `limit` (1 to 100) and `offset` and returns `total` and `last`.
- Charging info inside the calendar card of each planned charge: charging window as a timeline bar (planned start to end, now, plan time), duration, maximum cost, and for the charge under way whether it is ahead of or behind the plan. The card's own bar shows the actual state of charge ("Ist") and where the plan wants it right now ("Soll") next to the target. Later, already chained charges get an estimate (window, cost) too, `charge_est` per item in `/api/status`. A plan that belongs to no calendar card (e.g. a repeating plan in evcc) gets a panel above the calendar. Uses evcc's projected start and end while the car is plugged in, otherwise an estimate from the plan time and the configured charge power. Computed from evcc `/api/state` only (new module `chargeview.py`), `GET /api/live` carries it as `charge`.
- Cost forecast: maximum grid cost of the next charge (energy from the current or assumed state of charge to the target, charging losses included, no PV share). The price always comes from evcc (`tariffGrid`, plan slot prices, or the grid forecast over the estimated window); without an evcc price nothing is estimated. Away from home the state of charge on arrival is assumed to be the reserve and shown as estimated.
- Cost forecast with PV: "about X (max. Y without PV)". The PV share comes from evcc's solar forecast (`forecast.solar.timeseries`, reduced by `scale` when that is below 1) minus the current house consumption, capped at the charge power, over the charging window. The PV share is valued at the feed-in tariff (`tariffFeedIn`) like evcc does in its sessions; the tooltip shows what is actually paid to the grid. Without a solar forecast only the maximum is shown. While charging, the PV share of what is already charged is estimated with the solar forecast over the charge duration so far (evcc has no measured value for a running session). evcc drops forecast slots that have passed, so the live poller remembers the last forecast value of every quarter hour while it was still ahead and uses that for the time since the charge started (kept in memory, empty after a restart). The cost is for the whole charge from the start of the plan (state of charge at the start derived from the session energy), not for what is left.
- Cost, charging time and the energy planned for the trip (there, back, reserve) are shown as bubbles with the explanation as tooltip; the separate "behind the plan" line is gone (the delay in the "charged from - to" line comes from evcc).
- The bar of a card now fills left to right in the order the energy is used: there, back, reserve. With the actual ("Ist") and planned ("Soll") markers it shows at a glance what is already covered.
- The "Ladeplan gesetzt" push now adds the maximum cost.
- New warning when evcc reports that the plan cannot be reached in time (`planOverrun`), once per plan time.
- Real cost of finished charging sessions (evcc `GET /api/sessions`, read only): energy, price, PV share and state of charge are added to the history once per session.

## 0.4.0
- Live status on the vehicle card: plugged in, charging, charge power, SoC and charged energy from evcc. Optional PV generation, grid import / feed-in and home consumption when evcc reports them. Missing values are hidden, an unreachable evcc is shown as such.
- A background thread polls only evcc `GET /api/state` (new setting `live_poll_s`, default 10 s, 5 to 300, editable in the UI). It never starts a planning run and does no geocoding or routing. The new endpoint `GET /api/live` (login required) serves the cached value only.
- Planning runs stay serialized by the runner lock for every trigger (timer, UI change, "Jetzt prüfen"); covered by a test.
- Link to the GitHub page next to the version number.
- README: roadmap updated, "Future ideas" extended.

## 0.3.0
- New tab "Einstellungen": consumption values, reserve, cap for unclear classification, charge power, trip limits and the car/train rules can be edited in the UI. Values overlay `config.yaml`, are stored in the database and can be reset. Connection data and secrets stay in `config.yaml`.
- New tab "Verlauf": the last 300 runs (including "Jetzt prüfen") with the result of each run.
- New API endpoints `GET/POST /api/settings` and `GET /api/history` (login required).
- Saving settings triggers a run in the configured mode.
- Languages: English (default) and German for the UI, push messages and API errors, chosen with `language` in `config.yaml` or in the settings tab. Texts live in `evccplan/static/locales/<lang>.json`. **Existing installations that rely on German must set `language: de`.** Logs are English only.
- The keywords "car" and "train" work like "Auto" and "Bahn".
- Docker build uses the Python base image from the Amazon ECR Public mirror (`public.ecr.aws/docker/library/python`) to avoid Docker Hub rate limits in CI. Release workflow publishes only on version tags; pre-releases never get `latest`.

## 0.2.4
- Fix: no more warning "plan is not effective in evcc" when the battery is already at or above the plan target. evcc does not report such a plan as effective until the battery drops below the target, which is expected.
- The "Ladeplan gesetzt" push now adds "Nach dem aktuellen Ladestand (xx %) ist kein weiteres Laden nötig. Der Plan greift, falls der Ladestand darunter sinkt." when the battery is already at or above the target.

## 0.2.3
- Docker image carries OCI labels (source repository, description, license), so the GitHub package is linked to the repo.
- Unraid template (`templates/evcc-calendar.xml`) and icon.
- An example `config.yaml` is created in the data folder on first start if none exists.
- Example config and tests contain only fictional data.

## 0.2.1
- Docker image published to ghcr.io (`ghcr.io/cmdrsabre/evcc-calendar`), built on version tags (`v*.*.*`).
- `docker-compose.yml` uses the published image; `--build` still builds locally.
- English documentation and comments, MIT license.

## 0.2.0
- Login with a fixed user `admin`; the password is set on first access.
- Per-appointment overrides in the UI: automatic / car / no car and charge target (5 to 100 %), also for appointments without an address.
- New UI (timeline, charge bar, light/dark, mobile), optional images.
- Car is the default and counts as clear. "Unclear" only on contradiction (car and train both in the text).
- Routes below `min_car_km` (4 km) count as walk or bike.
- Chain window `chain_window_h` is now 5 h, statuses "Folgetermin" and "Später".
- Own vehicle image at `<data folder>/personal/car.webp`: visible only when logged in, overrides the default image, listed in `.gitignore`.
- New column and display of the consumption used, including temperature.
- New config values: `min_car_km`, `manual_drive_min`; `chain_window_h` defaults to 5.

## 0.1.0
- First working version: calendar via Home Assistant, route via OpenRouteService, plan in evcc, dry run, push via Home Assistant.
