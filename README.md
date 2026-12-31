# appdaemon-blinds-climate

An [AppDaemon](https://appdaemon.readthedocs.io/) app that **automatically
positions window shades** from the sun's position, the season, and a home/away
switch. It was written for Lutron Caséta roller shades at a mountain property
with a large stretch of SSW-facing glass, but the logic is generic to any
`cover.*` entities.

> Personal project, shared as-is. Everything is driven from
> `blinds_climate.yaml` — adapt the groups, entities, and geometry to your
> own home.

## What it does

Covers are organised into **groups**, and every group has a **behaviour** for
`home` and another for `away`. On a timer (default every 10 min) — and whenever
the sun, the away switch, or the ambient-light sensor changes — the app decides
an open/close target per group. It sends a command when the target changes, and
also when a cover has been moved away from its current target (for example by
hand). So a manual move is undone at the next evaluation, unless the group's
behaviour is in a no-op state (`manual`, or a privacy group inside its
`close_after_sunset_minutes` hold). It never re-sends to a cover that is
already in place, so it doesn't spam the Lutron hub.

### Behaviours

| Behaviour | What it does |
| --- | --- |
| `climate` | Manage solar heat gain from the **day's high** (not the live temp). In the **cooling** season, block sun during the day and (optionally) night-purge heat through the glass; in **heating**/**shoulder**, capture solar gain when the sun is on that group's glass and the sky is clear enough, and insulate otherwise. |
| `privacy` | Open when the sun is up (after a configurable morning floor so a 4:30 am sunrise doesn't fling them open), close when the sun is down. A group can set `close_after_sunset_minutes` to close that long after **today's** sunset instead. In between, its covers are left alone. A close that falls after midnight still happens, and the covers stay closed until the morning open. |
| `sun_block` | Close when direct sun is on the SSW glass **and it's genuinely bright out** (see the illuminance gate below); otherwise stay open. |
| `manual` | Never touched — fully occupant-controlled. |

### Sun geometry

Direct sun is "on the glass" when the sun is up **and** its azimuth is within
`azimuth_half_width` degrees of `window_azimuth`. With the defaults
(`202.5 ± 75`) that's a 127.5°–277.5° arc.

Each group can override `window_azimuth`, `azimuth_half_width` and
`min_elevation` (sun must also be above this, e.g. to clear a ridge) so covers
on different facades track the sun on *their* glass. The upper master bedroom is
split this way (SW 229°, NW 319°, NE 49°, bearings from the Willms drawings A1/A5).

### Cloud gate (climate, heating/shoulder)

In heating/shoulder the `climate` behaviour opens to capture solar gain only if
`heating_cloud_entity` (default attribute `cloud_coverage`, e.g. met.no
`weather.forecast_home`) is at or below `heating_max_cloud_pct`; under heavier
overcast the covers stay closed to insulate. Unset/unavailable => treated as
clear. The lux sensor isn't used here because it's shaded until mid-afternoon.

### Ambient illuminance gate (sun_block)

`sun_block` covers used to close purely on sun geometry, which meant they'd shut
even on heavily overcast days when the glass sees almost no solar gain — just
darkening the room for no benefit. If `illuminance_entity` is configured, the
app now only closes `sun_block` covers when that outdoor lux reading is at or
above `sun_block_min_lux`; below the threshold they stay open even though the
sun is geometrically on the glass. A missing/unset entity, or an
`unavailable`/garbage reading, is treated as **bright** so the behaviour safely
falls back to the pure sun-geometry rule.

> Calibration note (UniFi Protect lux sensor, 16-bit, ceiling 65535 lx):
> clear-sky midday pegs the sensor at ~61k–65535 lx, while heavy overcast peaks
> around 13k lx. A `sun_block_min_lux` of `35000` sits comfortably between the
> two.

### Season detection

The season is classified from the **day's high** = `max(current outdoor temp,
highest reading over the lookback window, forecast high)`, not the
instantaneous reading — otherwise a hot summer *night* that dips below the
cooling threshold would be misclassified as heating and disable the night
purge. The observed-high window is seeded from Home Assistant history on
startup so it survives restarts.

### Away logic

Home vs away is decided solely by `away_entity` (state `on` = away). Each group
swaps to its `away_behavior` when that switch is on.

## Installation

This app follows the
[`appdaemon-base`](https://github.com/sslivins/appdaemon-base) convention — a
self-contained public repo cloned into `conf/apps/blinds_climate/`, with its
`install/logs.yaml` fragment merged into the shared `appdaemon.yaml` by
`install_app.py`:

```sh
cd ~/docker/appdaemon-base
python3 install_app.py blinds_climate \
    --repo https://github.com/sslivins/appdaemon-blinds-climate \
    --conf ~/docker/appdaemon/conf \
    --restart
```

Then edit `conf/apps/blinds_climate/blinds_climate.yaml` for your covers,
sensors, and geometry. The app has no third-party dependencies (standard
AppDaemon/HA plugin only). App `.py`/`.yaml` edits hot-reload without a
restart.

To update: `git -C ~/docker/appdaemon/conf/apps/blinds_climate pull`.
To remove: re-run `install_app.py blinds_climate --remove`.

## Configuration (`blinds_climate.yaml`)

The shipped config documents every key inline. The headline ones:

| Key | What it is |
| --- | --- |
| `groups` | List of `{name, covers, home_behavior, away_behavior}`, plus optional per-group `window_azimuth`/`azimuth_half_width`/`min_elevation`, and `close_after_sunset_minutes` (privacy only, default 0 = close at sun-down). |
| `away_entity` | Entity whose `on` state means "away". |
| `outdoor_temp_entity` | Outdoor temperature sensor for season detection. |
| `forecast_high_entity` | Weather entity supplying the forecast daily high. |
| `sun_entity` | Sun entity (default `sun.sun`). |
| `window_azimuth` / `azimuth_half_width` | SSW glass bearing + half-arc for "sun on the glass". |
| `illuminance_entity` | Outdoor lux sensor gating `sun_block` closes (optional). |
| `sun_block_min_lux` | Brightness threshold for that gate (default 35000). |
| `heating_cloud_entity` / `heating_max_cloud_pct` | Cloud-cover gate for heating "capture gain" opens (optional, default max 75%). |
| `cooling_above_c` / `heating_below_c` | Season thresholds off the day's high. |
| `privacy_open_not_before` | Morning floor before which `privacy` covers stay closed. |
| `evaluate_interval_minutes` | Re-evaluation cadence (default 10). |
| `dry_run` | Log decisions without commanding the covers. |

## Tests

`tests/` holds pytest unit tests for the decision logic. If AppDaemon isn't
installed, a minimal stub stands in for it. `tests/test_scheduler_sun.py` drives
the real AppDaemon scheduler's sunrise/sunset, so it only runs where AppDaemon
is installed (for example, in the `acockburn/appdaemon` image); elsewhere it is
skipped:

```sh
pip install pytest pyyaml
python -m pytest -v
```

## Logging

`install/logs.yaml` registers a dedicated rotating log at
`/conf/apps/blinds_climate/blinds_climate.log` under the shared
`appdaemon.yaml` `logs:` section (wired automatically by `install_app.py`).

## Files

| File | Purpose |
| --- | --- |
| `blinds_climate.py` | The app logic. |
| `blinds_climate.yaml` | App configuration (edit for your setup). |
| `install/logs.yaml` | `logs:` fragment merged into `appdaemon.yaml`. |

## License

MIT
