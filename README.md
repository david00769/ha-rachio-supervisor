# Rachio Supervisor for Home Assistant

Rachio Supervisor is a Rachio-first irrigation supervision layer for Home Assistant.

It is designed for operators who want better answers to the questions Rachio
does not answer well on its own:

- Why did a zone water, skip, or get delayed?
- Did enough rain actually fall to justify the skip?
- Which zones are dry, stable, or trending wet?
- Which zones are catch-up candidates, and why?
- Is the Rachio + Home Assistant evidence chain healthy?

## What it does, and what it does not

Out of the box Rachio Supervisor only **observes and recommends**. It never
starts watering, and it never changes Rachio, until you turn that on yourself.
Moisture write-back and automatic catch-up are both off by default.

The manual services are different: they act when you call them. `run_catch_up_now`
waters a listed schedule even with observe-first mode on, and the moisture write
services write when called. Observe-first mode only stops the automatic start.

Automatic catch-up is the one feature that waters on its own; services such as
`quick_run_zone` water when you call them. Automatic catch-up needs both of these:
observe-first mode turned off, and the schedule chosen in the catch-up list.
Before it starts anything it checks that the skip is from today and at least two
hours old, that nothing has watered since, that no zone is running or about to
run, that Rachio's own evidence is under 30 minutes old, that a rain gauge you
configured has reported recently and shows little rain, and that the start was
saved to disk before it was sent. If any check cannot be made, it does not start.
Run it from one Home Assistant per controller. A schedule chosen for both
missed-run recovery and catch-up is never started automatically.

Release notes are in the [changelog](CHANGELOG.md). Thanks to
[lunaroja](https://github.com/lunaroja) for the Flex, physical-zone and calendar
work, and for the forecast-units fix in 0.2.12.

The integration now includes the first cron-replacement runtime path while
still keeping the default install observe-first:

- config flow links to an existing Home Assistant `rachio` entry
- the integration discovers the linked Rachio entity surface from the entity
  registry
- site-level supervisor sensors expose health, linked controller posture,
  actual-rain input status, and discovered zone counts
- the site-level `Zone overview` sensor exposes a visual dashboard payload with
  one row per enabled physical zone (a zone in several schedules appears once,
  listing every schedule it belongs to): resolved image path/source, optional
  Rachio-import status, zone/schedule ids, per-zone quick-run minutes, the next
  run and predicted skips from Rachio's official 14-day forecast, day chips,
  water/skip badge, rain-skip state, Supervisor badge, moisture band,
  flow-alert state, and plant/detail notes
- fixed and Flex schedules are both discovered; schedules and zones are matched
  to Home Assistant entities by their registry ids, not by name
- a read-only `Upcoming runs` calendar entity shows Rachio's 14-day forecast,
  with predicted skips labelled; these are predictions, not watering evidence,
  and the forecast refreshes at most every 15 minutes; if a refresh fails, the
  last good forecast stays up to 24 hours, marked `stale`, with its fetch time
- the integration serves a lightweight Lovelace custom card at
  `/rachio_supervisor/rachio-supervisor-zone-grid-card.js`; this is the
  recommended zone-first dashboard surface and renders zone photos, compact
  badges, editable Quick Run minutes, and confirmation-gated Quick Run actions
- the dashboard card is a packaged Home Assistant resource, not pasted inline
  JavaScript; HACS installs should use a versioned Lovelace resource URL such
  as `/rachio_supervisor/rachio-supervisor-zone-grid-card.js?v=0.3.0` so
  browser and Lovelace caches pick up card updates cleanly
- actual-rain diagnostics now include source status, reporting window,
  confidence, likely Home Assistant rain-source candidates, and a Rachio
  weather-source probe that is diagnostic-only
- the coordinator now reads real Rachio public API event history using the
  linked HA `rachio` API key
- site-level sensors now expose `last run` and `last skip`
- the site-level sensor surface also carries `last run event` and `last skip
  decision` aliases (deprecated: use `last run` and `last skip`; they will be
  removed in a later release) so migrations can compare the new
  integration against an existing operator surface without forcing an immediate
  semantic rename
- multi-controller accounts now use site-name-aware controller selection instead
  of zone-count-only matching
- site-level sensors now expose webhook registration health using the linked HA
  Rachio webhook: its cloudhook address, or an address ending in its webhook id
- when fresh Rachio evidence reports a missing or mismatched HA-managed Rachio
  webhook, the integration raises a Home Assistant Repair issue with a guided
  verification flow instead of leaving the dashboard warning as a dead end
- config flow and options now include a schedule-policy step so individual
  discovered Rachio schedules can be opted into automatic catch-up while the
  default posture stays observe-only
- the coordinator can execute opt-in weather-skip catch-up through Home
  Assistant's built-in `rachio.start_watering` service when observe-first mode
  is disabled; the same safety checks and duplicate lockout back the manual
  `run_catch_up_now` service
- setup/options now also accept candidate moisture sensors, and schedule-level
  sensors now expose moisture mapping, a dated last-valid observation,
  freshness, confidence, quality notes, and the compatible `dry` / `target` /
  `wet` band
- the integration exposes a manual `write_moisture_now` service that writes
  the currently mapped moisture value into one resolved Rachio zone, but only
  when moisture write-back mode is enabled for that entry; this updates
  Rachio's moisture estimate and does not start watering
- the integration exposes a `quick_run_zone` service for confirmation-gated,
  operator-initiated zone runs; this is deliberately separate from Supervisor
  automation and is meant for Rachio-app-style zone cards
- the integration also exposes `write_recommended_moisture_now` and
  `acknowledge_all_recommendations` so the packaged dashboard can use real
  generic actions instead of placeholder per-schedule service data
- the integration also supports opt-in moisture auto-write per schedule; it is
  off by default, requires global moisture write-back mode, writes only the
  fresh non-boundary mapped HA moisture value into the resolved Rachio zone,
  and writes each zone at most once every 24 hours
- moisture support now uses an explicit per-schedule mapping step in config and
  options instead of guessing by name overlap at runtime
- the write path now prefers a stable `schedule_entity_id` target and records
  the last manual moisture-write result as supervisor state
- the site-level entity model now exposes which schedules are ready for manual
  moisture write-back through `Ready moisture writes` and `Moisture write queue`
- the site-level entity model now also exposes which schedules are actually
  recommended for manual moisture write-back through `Recommended moisture
  writes` and `Recommended moisture queue`
- the operator surface now also exposes which recommendations are still pending
  review versus already acknowledged in the current runtime session through
  `Active recommendations`, `Active recommendation queue`, `Acknowledged
  recommendations`, and `Acknowledged recommendation queue`
- the integration now also exposes parity-oriented supervisor surfaces for
  `last event`, `last reconciliation`, `observed rain 24h`, read-only `heat
  assist` weather outlook, `catch-up evidence`, `last catch-up decision`, and
  `supervisor mode`
- site-level supervisor sensors now set explicit names in the entity model so
  a fresh shadow install gets stable, readable entity ids instead of generic
  registry fallbacks
- `Health` now reflects runtime integrity only; optional rain/moisture gaps are
  exposed as data-completeness warnings instead of top-level degradation
- `Webhook health` remains a narrower signal than `Health`; it only reports
  whether the Home Assistant-managed Rachio webhook registration still looks
  valid
- site-level moisture review now stays visible even when recommended writes are
  `0`, so mapped schedules still expose `dry` / `target` / `wet` posture in
  the dashboard during wet conditions; review items now show the proposed write
  contract as `HA sensor -> Rachio zone moisture`, with Rachio's current value
  marked `not_reported` when the public API does not expose it; mapped moisture
  review items also expose last check-in age, last valid observation age,
  freshness, confidence, source state, and quality notes so sleeping MQTT/
  Zigbee probes do not erase useful evidence
- the supervisor now inspects recent Rachio event history for low-flow and
  high-flow alerts across the 7-day inspection window, compares later native
  calibration events against the prior baseline when both are present,
  auto-clears the Supervisor-side review item when the post-calibration baseline
  is within tolerance, and keeps ambiguous cases visible for review
- unmatched pending Rachio flow alerts are still surfaced as review-only zone
  overview items instead of being hidden just because no current schedule row
  matched the event text
- site-level health attributes include `data_warning_summary`,
  `data_warning_count`, and structured `data_warnings` so dashboards can show
  operator-readable setup warnings without exposing raw internal flags
- schedule policy now distinguishes between:
  - automatic catch-up after weather skip
  - automatic missed-run recovery
- schedule-level sensors now expose:
  - status
  - reason
  - policy
  - moisture
  - write-back
  - recommendation
  - review
  - catch-up candidate
- site-level diagnostics now also expose:
  - last moisture write
  - ready moisture writes
  - moisture write queue
  - recommended moisture writes
  - recommended moisture queue
  - active recommendations
  - active recommendation queue
  - acknowledged recommendations
  - acknowledged recommendation queue
  - active flow alerts
  - flow alert queue
  - last flow alert decision

The deeper irrigation logic is still pending:

- richer missed-run recurrence handling beyond the current conservative model
- deeper webhook-quality reasoning beyond registration health
- more polished dashboard/action workflow for operator execution
- optional zone photos can be imported from Rachio or provided as local Home
  Assistant overrides, but the packaged placeholder is always available
- native flow calibration execution through Rachio is not implemented because
  Rachio's public API does not currently expose the native calibration command
  or calibrated-flow fields; the Supervisor can verify and auto-clear its own
  review state after a calibration event appears in Rachio history

## Local verification bar

The current local verification work now includes deterministic coverage for:

- config flow with optional rain inputs and no moisture sensors
- options flow moisture-mapping behavior
- site-level entity naming and state exposure
- runtime-only health evaluation and cached-evidence freshness handling
- site-level moisture review payload exposure even when recommendation counts
  are zero
- diagnostics payload shape
- observed-rain `unknown / not_reported` semantics
- degraded/healthy cadence transitions
- flow-alert lifecycle and clear-review restrictions

The current deterministic suite lives in:

- [`tests/test_supervisor_logic.py`](./tests/test_supervisor_logic.py)

For production cutover from an old cron-based supervisor, the integration must
be installed/reloaded in Home Assistant, its health/webhook/reconciliation and
catch-up sensors must be fresh, selected schedules must be explicitly opted into
automatic catch-up, and `observe_first` must be disabled only after that review.
The old cron runner can then be paused; deleting old scripts or state files is a
separate cleanup step.

## Webhook repair

`Webhook health` is based on a fresh Rachio public API reconciliation against
the linked Home Assistant `rachio` entry's webhook id/cloudhook details. If that
evidence reports `missing` or `mismatch`, Rachio Supervisor now creates a Home
Assistant Repair issue for the affected Supervisor entry.

The repair flow is intentionally a guided verification path, not a hidden
Rachio rewrite. The Home Assistant Rachio integration owns the actual webhook
registration, so the operator should:

1. Open the linked Home Assistant Rachio integration.
2. Reload or reconfigure it so Home Assistant recreates its Rachio
   cloudhook/webhook registration.
3. If Supervisor is linked to the wrong Rachio entry, open Rachio Supervisor
   options and select the correct linked entry.
4. Return to the Repair issue and submit it. The repair forces fresh Rachio
   evidence and only closes after the webhook registration matches.

Some integrations can flap briefly after a Home Assistant reboot, but a Rachio
webhook warning that survives `rachio_supervisor.evaluate_now` is treated as a
real recovery item, not reboot-only noise.

### Permanent fix boundary

Rachio Supervisor is the detection and verification layer for this condition.
It should not directly delete, recreate, or overwrite the webhook registration
owned by Home Assistant's built-in `rachio` integration.

If the root cause is that the built-in Rachio integration did not recreate a
missing or stale cloudhook/webhook during reload or reconfigure, the permanent
upstream fix belongs in Home Assistant core's `rachio` integration. A core
`rachio` fix should own the mutation path: regenerate the HA webhook/cloudhook
when needed, delete stale `homeassistant.rachio:` registrations from Rachio, and
persist the corrected webhook id/url on the Rachio config entry. Rachio
Supervisor should continue to verify the result from fresh Rachio evidence and
keep its Repair issue open until that evidence matches.

## Flow alert review contract

Flow alert handling is intentionally conservative.

The Supervisor treats low-flow and high-flow alerts as a review workflow with a
specific gate:

1. alert observed in Rachio history
2. later native Rachio calibration observed for the same zone
3. post-alert baseline compared to the most recent pre-alert baseline
4. Supervisor review may only be cleared when the new baseline remains within
   the configured stable-baseline tolerance

That means:

- `calibration_required` stays active until a later calibration appears
- `calibrated_needs_review` stays active when there is no earlier comparable
  baseline
- `problem_suspected` stays active when the new baseline moved materially
- `normal_after_calibration` is auto-cleared by the Supervisor and remains
  eligible for manual `clear_flow_alert_review` if an operator runs the service
  before the next automatic reconciliation

The current product only clears the Supervisor-side review item. Rachio's
documented public API exposes webhook notification management, but no endpoint
to start native flow calibration, read calibrated-flow fields directly, or
dismiss native in-app flow alerts. When flow has been debugged and the
post-alert calibration is normal, the Supervisor auto-clears its own review item
and posts an operator notice with the baseline comparison. Native Rachio app
calibration and native alert dismissal remain manual/out-of-band steps until
Rachio publishes supported public API endpoints for those actions.

Zone and baseline matching are still inferred from Rachio event text. The
runtime should therefore stay conservative: if the evidence chain is ambiguous,
keep the review item active instead of pretending the alert is safely cleared.

## Setup compatibility notes

The current runtime is now shaped to support a practical shadow install in a
real Home Assistant instance without forcing optional inputs too early.

- the config flow links to an existing Home Assistant `rachio` entry using the
  entity registry, and it now works against registry rows that expose either
  `config_entry_ids` or the older single `config_entry_id`
- `rain_actuals_entity` is optional during initial setup and options edits
- `Observed rain source` can be left unconfigured, mapped to a Home Assistant
  observed-rain entity, or set to a Weather Underground PWS station override
- `rain_actuals_entity` may be a numeric observed-rain sensor/helper, or a
  weather entity only when that weather entity exposes a numeric observed
  precipitation total; forecast-only weather entities are reported as data
  warnings instead of being treated as valid actual rain
- local gauge entities are preferred when present, including gauges delivered
  through Ecowitt, WeatherFlow/Tempest, Netatmo, Ambient Weather, MQTT,
  ESPHome, or similar Home Assistant integrations
- international or regional integrations can be used when they expose a numeric
  observed total; the resolver understands common attribute names such as
  `rain_today`, `rain_since_9am`, `precipTotal`,
  `precipitation_today`, and `observed_precipitation`
- Australian users without a local gauge can use the community
  [Bureau of Meteorology](https://github.com/bremor/bureau_of_meteorology)
  integration (HACS). Enable its observations, select the nearest station's
  `Rain Since 9am` sensor as the rain source, and the supervisor reads it with
  window `since_9am` and medium confidence. This route has been run live. Any
  other integration that exposes a numeric observed rainfall sensor works the
  same way; the dashboard labels the source window honestly, such as
  `since_9am` or `today`, instead of pretending every source is rolling 24h
- Weather Underground / The Weather Company PWS stations can be used when Home
  Assistant exposes the station's observed total through a REST or custom
  sensor. A station `precipTotal` value is treated as a daily observed total
  unless the HA entity or attribute clearly says it is rolling 24h. If Home
  Assistant owns the REST/custom sensor, keep API keys in Home Assistant
  secrets and select the resulting sensor as
  `rain_actuals_entity`; do not map a forecast-only WU/weather entity as
  observed rain.
- Alternatively, choose the Weather Underground PWS source mode in the
  integration options, enter the station ID and API key, and the supervisor will
  poll the station's current `precipTotal` directly. Diagnostics redact the
  saved key. This is a station-specific observed-rain override and is not
  discovered from the Rachio controller. Since 2019 Weather Underground issues
  free API keys only to owners of a personal weather station that uploads to
  it; a key whose station has stopped uploading, or that is over its limit,
  answers `401 API key is throttled`, and the rain sensor's `reason` says so.
  Without a station of your own, use a Home Assistant rain entity instead.
- Rachio's public forecast endpoint is used for source/provider hints and the
  read-only `Heat assist` outlook. Forecast precipitation is not treated as
  observed rainfall unless a future API payload exposes a clearly observed
  historical total
- Rachio's forecast does not label its units and can ignore the requested ones,
  so the `Rachio account forecast units` setting says which scale your account
  reports. Automatic follows Home Assistant's unit system; if your Rachio account
  and Home Assistant differ, or `Heat assist` temperatures look wrong, set it
  explicitly
- rain-source discovery filters out Supervisor bookkeeping entities and old
  helper/automation state so the candidate list stays focused on actual
  sensor or weather entities
- candidate moisture sensors are optional during initial setup and options edits
- each schedule maps to one moisture sensor; a zone with two probes uses the
  one you pick
- sleeping Zigbee probes (for example COOLO CS-201Z through Zigbee2MQTT) read
  `unknown` after a Home Assistant restart until each reports again, because
  the supervisor's last-sample cache does not survive a restart. Turning on
  `retain` for those devices in Zigbee2MQTT keeps their last value across
  restarts
- if no moisture sensors are selected, the flow skips the schedule moisture
  mapping step entirely and stores an empty explicit mapping instead of showing
  an empty form
- when moisture mapping is required, the form uses one stable
  `moisture_sensor_entity` field and a separate ignored `schedule_name` display
  field; this keeps the current schedule visible without using dynamic human
  schedule names as submitted field keys
- saving options reloads the integration entry so the dashboard immediately
  rebuilds coordinator state from the new schedule-to-moisture mapping
- the optional rain selector no longer injects an invalid blank entity id as a
  default

That setup posture is deliberate. It keeps the integration installable in
observe-first shadow mode before a property has finalized rain-source or
moisture-sensor choices.

## Product stance

- `Rachio` remains the actuator and schedule authority.
- `Rachio Supervisor` becomes the policy, verification, and audit layer.
- v1 defaults to `observe-first`.
- automatic behavior is `per-zone opt-in`.
- moisture support is `generic Home Assistant sensor input`.
- actual rainfall comes from `user-selected observed-rain sources`: either a
  Home Assistant rainfall entity or an explicit Weather Underground / The
  Weather Company PWS station override.
- Rachio-observed rain from skip events is also surfaced separately because it
  is often the most useful parity signal for irrigation review.

## Why this exists

This project is intentionally not a generic ET engine.

It is aimed at the operational gap between:

- the stock Home Assistant `rachio` integration
- Smart Irrigation-style calculation helpers
- real-world operator needs around skip visibility, actual rain, catch-up
  reasoning, webhook health, and per-zone trust

## Repository map

- [PRD.md](./PRD.md) - decision-complete product requirements
- [docs/index.html](./docs/index.html) - polished public landing page
- [docs/architecture.md](./docs/architecture.md) - integration and runtime shape
- [docs/dashboard-package.md](./docs/dashboard-package.md) - recommended Lovelace surface
- [examples/lovelace-irrigation-dashboard.yaml](./examples/lovelace-irrigation-dashboard.yaml) - operator dashboard example
- [docs/assets/screenshots/production-dashboard-desktop.png](./docs/assets/screenshots/production-dashboard-desktop.png) - sanitized product screenshot used for public docs
- [`custom_components/rachio_supervisor/`](./custom_components/rachio_supervisor) - custom integration scaffold

## Dashboard resource

The recommended dashboard uses the packaged zone grid custom card. Add this
Lovelace resource after installing the integration:

- URL: `/rachio_supervisor/rachio-supervisor-zone-grid-card.js?v=0.3.0`
- type: `JavaScript module`

The unversioned path also works, but the versioned query is the recommended
HACS path because Home Assistant and browsers may keep an older module loaded
after an integration update. When upgrading the integration, update or
redownload the custom component in HACS, restart Home Assistant, then bump the
resource query to the installed version if Lovelace still serves an older card.

Do not paste the card as an inline `data:text/javascript` Lovelace resource.
If an older dashboard used an inline copy, replace that resource with the
packaged module URL above so future HACS updates can take effect.

The example dashboard then uses:

```yaml
type: custom:rachio-supervisor-zone-grid-card
entity: sensor.rachio_site_zone_overview
title: Zones
auto_detect_calibration_entities: true
```

The card includes a thin Supervisor overlay above the zone grid. It stays quiet
when the runtime is healthy and only adds weight for degraded health, webhook
issues, catch-up review, recommended moisture writes, flow alerts, or data
warnings.

Zone photos are optional. The card always has a packaged placeholder. If
`import_rachio_zone_photos` is enabled, the integration caches available Rachio
zone photos under:

`/local/rachio-supervisor/imported-zones/<zone-id>.jpg`

Manual local overrides win over imported photos. Upload overrides to:

`/local/rachio-supervisor/zones/<zone-slug>.jpg`

The zone overview sensor also publishes `photo_import_counts` and
`photo_import_summary` so users can see how many zones are cached, imported,
missing, rejected, failed, or disabled without opening Developer Tools for each
zone row.
Rejected or failed Rachio photo imports are not shown as status pills on the
zone image. The card hides the unusable image and shows an in-place error such
as `image too large`.

Quick Run from the card is manual, editable, and confirmation-gated. It starts
the selected Rachio zone only for the chosen duration and does not enable
Supervisor catch-up or moisture automation.

The packaged card also includes a narrow moisture calibration assistant in each
zone detail drawer when a mapped soil-calibration `number` entity is available.
It compares the current mapped moisture reading with an operator-entered target,
calculates the next offset, and applies that offset through Home Assistant's
`number.set_value` service after confirmation. Apply stays disabled until both
the moisture sensor and the calibration number have numeric states. It does not
run watering, write to Rachio, update firmware, or model soil science.

By default the card tries to auto-detect common Zigbee2MQTT-style calibration
entities from the mapped moisture sensor name. Prefer configuring moisture
sensors through the integration options so the zone overview payload carries
the mapped `moisture_entity_id`. The `calibration_entities` card option is an
override for unusual entity names or temporary migration work, not the primary
source of operational truth:

```yaml
type: custom:rachio-supervisor-zone-grid-card
entity: sensor.rachio_site_zone_overview
title: Zones
calibration_entities:
  sensor.example_moisture:
    moisture: sensor.example_moisture
    soil: number.example_soil_calibration
```

## Planned v1 capabilities

- native Home Assistant config flow
- Rachio-specific status and audit entities
- webhook/API freshness visibility
- actual-rain aware catch-up reasoning
- Rachio-observed rain review
- optional moisture write-back to Rachio
- recommended irrigation workspace dashboard

## Current runtime milestone

Today the custom integration provides a narrow but real runtime:

- config flow selects an existing Home Assistant `rachio` entry
- actual rainfall can be mapped from a selected sensor entity, but that input is
  optional at setup time
- the coordinator inspects the linked Rachio entry and Rachio public API and publishes:
  - health
  - supervisor mode
  - webhook health
  - linked Rachio entry
  - operating mode
  - action posture
  - heat assist weather outlook
  - actual rain, 24h
  - observed rain, 24h
  - last event
  - last run
  - last run event
  - last skip
  - last skip decision
  - last reconciliation
  - catch-up evidence
  - last catch-up decision
  - active-zone count
  - configured-zone count
  - last refresh
  - recommended moisture writes
  - recommended moisture queue
  - ready moisture writes
  - moisture write queue
  - last moisture write
  - active recommendations
  - active recommendation queue
  - acknowledged recommendations
  - acknowledged recommendation queue
- schedule-level sensors for each active Rachio schedule:
  - status
  - reason
  - policy
  - moisture
  - write-back
  - recommendation
  - review
  - catch-up candidate

- a site-level `Zone overview` sensor with one row per enabled physical zone,
  including zones in no enabled schedule, and each zone's schedules, per-zone
  durations, next run, predicted skips and forecast status (`available`,
  `stale` or `unavailable`)
- a read-only `Upcoming runs` calendar entity from Rachio's 14-day
  `upcoming_runs` forecast, refreshed at most every 15 minutes and shared with
  the zone rows; its dates are predictions, not watering evidence

This milestone is still intentionally narrow. It does not execute automatic
moisture-assisted watering. Moisture support currently means candidate sensor
selection, explicit per-schedule mapping, dated moisture evidence with
freshness and confidence guards, coarse moisture-band state, a runtime review
queue, manual write-back, opt-in moisture estimate auto-write, and review
acknowledgement services. CS-201Z-style probes can sleep or report
intermittently; repeated `0%` or `100%` readings should be calibrated or
manually accepted rather than treated as proof of extreme soil condition.
Review acknowledgements are not persisted yet; they reset when the integration
reloads. Automatic watering remains opt-in and narrow: weather-skip catch-up
can only execute for explicitly selected schedules, and missed-run recovery is
still conservative. Do not run automatic catch-up from two Home Assistants
that share one controller: each keeps its own record of what it has started, so
they could both water the same skip.

## Cron cutover checklist

Use this sequence when replacing a local cron supervisor:

1. Install or reload the custom integration in Home Assistant.
2. Verify fresh core sensors: `Health`, `Webhook health`, `Last reconciliation`,
   `Catch-up evidence`, and `Last catch-up decision`.
3. Configure only the schedules allowed to run automatic catch-up.
4. Set `observe_first` to `false` only after the selected schedules and zone
   entities are correct.
5. Call `rachio_supervisor.evaluate_now` once. This forces fresh Rachio
   evidence, including webhook and optional photo-import evidence, then confirm
   the dashboard card still loads from
   `/rachio_supervisor/rachio-supervisor-zone-grid-card.js?v=0.3.0` or a newer
   installed version query.
6. Pause the old cron automation after the integration is healthy and publishing
   catch-up decision state.

## HACS status

The repository is structured as a single custom integration repo for HACS.
Initial HACS packaging is in place via:

- `hacs.json`
- `custom_components/rachio_supervisor/manifest.json`

Use `v0.2.14` or newer for HACS installs. That build adds Flex schedule
discovery, physical zone rows, the `Upcoming runs` calendar, the kept
forecast on a failed refresh, provider messages in rain-source errors,
translated settings screens, and forecast display in Home Assistant's units,
on top of the dashboard cutover fixes, heat-assist outlook, actual-rain source
handling, forced fresh evidence on `evaluate_now`, options-flow hardening,
photo import diagnostics and the Weather Underground PWS station override.

Install and update through HACS rather than copying files: HACS only knows the
version it installed itself, so a manual copy leaves it offering an update for
a version that is already running.

## Known limitations

- Rachio `imageUrl` may be absent for some zones or accounts.
- Large Rachio original images are resized and compressed during import before
  being cached for the dashboard.
- Extremely large, unsupported, or undecodable images are still rejected. The
  card hides rejected images and shows the operator-facing reason in the image
  area, such as `image too large`.
- Photo import is opt-in and read-only.
- Manual local photo overrides always win over imported Rachio photos.
- Unresolved Rachio zones fall back to the packaged placeholder.
- `Upcoming runs` is Rachio's rolling two-week forecast, not a history of what
  watered; it omits runs already started, and Flex predictions move with the
  weather.
- Each schedule maps to one moisture sensor.
- Moisture write-back sends Rachio a fraction of one (24 percent as 0.24). That
  matches Rachio's documentation but has not been checked against a live
  controller, so leave write-back off until you have tried one write by hand.
- Forecast-unit behaviour on a US Rachio account is unverified
  ([#2](https://github.com/david00769/ha-rachio-supervisor/issues/2)).
- Dropdown choices in the settings screens (rain source, forecast units) are
  not yet translated; field labels are.

## License

MIT up to commit `3beaa50`; david00769's later work is under the
[PolyForm Noncommercial License 1.0.0](LICENSES/PolyForm-Noncommercial-1.0.0.md),
free for personal, hobby, research, educational, charitable and government use.
Commercial use needs a license from [david00769](https://github.com/david00769);
ask by opening an issue in this repository.
See [LICENSE](LICENSE).
