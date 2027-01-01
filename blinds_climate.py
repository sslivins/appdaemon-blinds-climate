"""Blinds Climate - AppDaemon app (Black Diamond Lodge / Sun Peaks).

Drives the interior Lutron window shades from sun position, season and
home/away state, to save heating/cooling energy and manage comfort/privacy.

Covers are organised into **groups**, and each group picks a **behavior**
depending on whether the house is in AWAY or HOME mode:

    climate    Seasonal energy logic (an XOR of "do we want heat?" and "is the
               sun up / on the glass?"):
                 Cooling season (hot out, AC running)
                   * Day   -> CLOSE (block solar gain)
                   * Night -> OPEN  (purge heat through the poor glass) -- only
                              if inside is warmer than outside by a margin.
                 Heating season (cold out)
                   * Sun on the group's glass & clear sky -> OPEN (capture gain)
                   * Otherwise                            -> CLOSE (insulate)
                 Shoulder season -> same as heating.

    privacy    Open while the sun is up, close once it is down (so neighbours
               can't see in after dark). Season-independent. A group may set
               ``close_after_sunset_minutes`` to close that long after today's
               sunset instead (no-op in between; a close past midnight still
               happens and the covers stay closed until the morning open).

    sun_block  Close when direct sun is on the SSW glass (sun up & within the
               azimuth arc), open otherwise. Blocks glare/heat year-round.

    manual     Do nothing -- leave those covers to the occupants.

Typical setup: AWAY = ``climate`` for every group (whole-house energy mode),
HOME = per-room comfort/privacy (e.g. kitchen=privacy, living_room=privacy
closing 30 min after sunset, office/bedrooms=manual).

Season is classified from an **outdoor temperature** sensor (configurable),
because the AC holds the *indoor* temperature roughly constant in summer.

Everything -- entities, thresholds, the window azimuth and its arc half-width,
and the group/behavior layout -- comes from ``blinds_climate.yaml``. Each group
may override ``window_azimuth``, ``azimuth_half_width`` and ``min_elevation``
so covers on different facades track the sun on their own glass. A service
call is only sent when a cover is not already in the desired position (no
command spam). ``dry_run: true`` logs decisions without moving anything.
"""

import appdaemon.plugins.hass.hassapi as hass

import datetime as _dt
import time as _time


VALID_BEHAVIORS = {"climate", "privacy", "sun_block", "manual"}


def _parse_ts(v):
    """Best-effort parse of an HA history timestamp -> epoch float, or None."""
    if v is None:
        return None
    if isinstance(v, _dt.datetime):
        return v.timestamp()
    try:
        s = str(v).replace("Z", "+00:00")
        return _dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _parse_hhmm(s):
    """Parse 'HH:MM' -> datetime.time, or None if empty/invalid."""
    if not s:
        return None
    try:
        return _dt.datetime.strptime(str(s).strip(), "%H:%M").time()
    except ValueError:
        return None


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]


def _angular_within(angle, center, half_width):
    """True if `angle` is within +/- half_width of `center` (degrees, wrapping)."""
    diff = abs((angle - center + 180.0) % 360.0 - 180.0)
    return diff <= half_width


def _median(vals):
    """Median of a non-empty sequence. Even counts average the middle pair."""
    s = sorted(vals)
    if not s:
        return None
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


class BlindsClimate(hass.Hass):

    def initialize(self):
        # --- Away gating ---------------------------------------------------
        self.away_entity = self.args["away_entity"]
        self.away_state = str(self.args.get("away_state", "on"))

        # --- Groups (each: covers + home/away behavior) --------------------
        self.groups = []
        raw_groups = self.args.get("groups")
        if raw_groups:
            for g in raw_groups:
                self.groups.append(
                    {
                        "name": str(g.get("name", "group")),
                        "covers": _as_list(g.get("covers")),
                        "home": str(g.get("home_behavior", "manual")),
                        "away": str(g.get("away_behavior", "climate")),
                        # Per-group facade geometry; None => global default.
                        "window_azimuth": g.get("window_azimuth"),
                        "azimuth_half_width": g.get("azimuth_half_width"),
                        "min_elevation": g.get("min_elevation"),
                        # privacy only: close this long after today's sunset
                        # instead of at sun-down (0 = at sun-down).
                        "close_after_sunset_minutes": float(
                            g.get("close_after_sunset_minutes") or 0
                        ),
                    }
                )
        else:
            # Backward-compat: a flat `covers:` list => one climate group.
            self.groups.append(
                {
                    "name": "all",
                    "covers": _as_list(self.args.get("covers")),
                    "home": "manual",
                    "away": "climate",
                    "close_after_sunset_minutes": 0.0,
                }
            )
        # Validate behaviors; unknown -> manual (safe no-op).
        for g in self.groups:
            for role in ("home", "away"):
                if g[role] not in VALID_BEHAVIORS:
                    self.log(
                        "Group %s: invalid %s_behavior '%s' -> manual",
                        g["name"], role, g[role], level="WARNING",
                    )
                    g[role] = "manual"
        total_covers = sum(len(g["covers"]) for g in self.groups)
        if total_covers == 0:
            self.log("No covers configured -- nothing to control.", level="WARNING")

        # --- Sun / geometry ------------------------------------------------
        self.sun_entity = self.args.get("sun_entity", "sun.sun")
        self.sun_down_elevation = float(self.args.get("sun_down_elevation", 0.0))
        self.window_azimuth = float(self.args.get("window_azimuth", 202.5))
        self.azimuth_half_width = float(self.args.get("azimuth_half_width", 75.0))
        # Resolve each group's facade geometry (falls back to the globals).
        for g in self.groups:
            g["window_azimuth"] = float(
                self.window_azimuth if g["window_azimuth"] is None else g["window_azimuth"]
            )
            g["azimuth_half_width"] = float(
                self.azimuth_half_width if g["azimuth_half_width"] is None
                else g["azimuth_half_width"]
            )
            g["min_elevation"] = float(
                self.sun_down_elevation if g["min_elevation"] is None
                else g["min_elevation"]
            )

        # --- Cloud gate (climate heating/shoulder) -------------------------
        # Only open climate covers to "capture gain" when the sky is clear
        # enough for real direct sun; under heavy overcast the glass loses
        # more heat than the diffuse light brings in, so stay closed. Unset or
        # unavailable => treated as clear (pure sun-geometry behaviour).
        self.heating_cloud_entity = self.args.get("heating_cloud_entity")
        self.heating_cloud_attribute = self.args.get(
            "heating_cloud_attribute", "cloud_coverage"
        )
        self.heating_max_cloud_pct = float(
            self.args.get("heating_max_cloud_pct", 75.0)
        )

        # --- Ambient illuminance gate (sun_block) --------------------------
        # Only close `sun_block` covers for direct sun when it's actually
        # bright out. On overcast days the SSW glass sees little solar gain, so
        # closing just darkens the room for no benefit. If no entity is
        # configured (or the reading is unavailable) we treat it as "bright" so
        # behaviour falls back to the pure sun-geometry rule.
        self.illuminance_entity = self.args.get("illuminance_entity")
        self.sun_block_min_lux = float(self.args.get("sun_block_min_lux", 35000.0))

        # --- Season detection (from the DAY'S HIGH, not the live reading) --
        # Using the instantaneous outdoor temp misclassifies a hot summer NIGHT
        # (which cools below the cooling threshold) as heating/shoulder and
        # would disable the night-purge. Instead we classify from the day's
        # high = max(forecast high, highest reading in the last N hours,
        # current reading).
        # Outdoor air temperature is read from SEVERAL sensors and combined
        # with a MEDIAN. Every outdoor sensor here is sky-exposed, and solar
        # loading is a one-sided error -- a sun-hit sensor reads high, never
        # low. An average would inherit that bias; a median just outvotes the
        # affected sensor regardless of how far off it is.
        ents = self.args.get("outdoor_temp_entities")
        if isinstance(ents, str):
            ents = [ents]
        if not ents:
            single = self.args.get("outdoor_temp_entity")
            ents = [single] if single else []
        self.outdoor_temp_entities = [e for e in ents if e]
        if not self.outdoor_temp_entities:
            raise ValueError(
                "blinds_climate: outdoor_temp_entities (or outdoor_temp_entity) is required"
            )
        # Retained for back-compat and logging.
        self.outdoor_temp_entity = self.outdoor_temp_entities[0]
        self.outdoor_min_sensors = int(self.args.get("outdoor_min_sensors", 2))
        # A sensor that has not reported recently must not keep voting with a
        # stale value (some of these update only a handful of times a day).
        self.outdoor_max_age_s = float(
            self.args.get("outdoor_sensor_max_age_min", 60)
        ) * 60.0
        self.outdoor_sane_min = float(self.args.get("outdoor_sane_min_c", -60.0))
        self.outdoor_sane_max = float(self.args.get("outdoor_sane_max_c", 60.0))
        self.cooling_above_c = float(self.args.get("cooling_above_c", 22.0))
        self.heating_below_c = float(self.args.get("heating_below_c", 12.0))
        self.season_lookback_hours = float(self.args.get("season_lookback_hours", 24))
        self.forecast_high_entity = self.args.get(
            "forecast_high_entity", "weather.forecast_home"
        )
        # Rolling (epoch, temp) samples of the outdoor sensor -> observed high.
        self._temp_samples = []
        self._seed_observed_high_from_history()
        # Cached forecast high (value, epoch fetched).
        self._forecast_cache = (None, 0.0)

        # --- Night purge (cooling season, at night) ------------------------
        self.indoor_temp_entity = self.args.get("indoor_temp_entity")
        self.night_purge_min_delta_c = float(
            self.args.get("night_purge_min_delta_c", 2.0)
        )

        # --- Privacy morning floor -----------------------------------------
        # Don't open `privacy` covers before this local time even if the sun is
        # already up (a 4:30am summer sunrise shouldn't fling them open). Set to
        # null to disable the floor.
        self.privacy_open_not_before = _parse_hhmm(
            self.args.get("privacy_open_not_before", "07:00")
        )

        # --- Behaviour -----------------------------------------------------
        self.evaluate_interval_minutes = float(
            self.args.get("evaluate_interval_minutes", 10)
        )
        self.dry_run = bool(self.args.get("dry_run", False))

        # Remember the last desired action per cover so we only act on change.
        self._last_desired = {}
        self._initial_evaluation = True
        # Log a group's reason line only when it changes.
        self._last_group_reason = {}
        # Log the "sun/away unavailable" idle reason only when it changes.
        self._last_idle_reason = None
        # Log the sun_block bright/overcast state only when it flips.
        self._last_bright = None
        # Log the heating cloud-gate state only when it flips.
        self._last_clear = None

        # --- Triggers ------------------------------------------------------
        self.run_every(
            self._on_timer,
            "now+5",
            self.evaluate_interval_minutes * 60,
        )
        self.listen_state(self._on_event, self.away_entity)
        self.listen_state(self._on_event, self.sun_entity)  # sunrise/sunset
        if self.illuminance_entity:
            self.listen_state(self._on_event, self.illuminance_entity)

        self.log(
            "BlindsClimate initialised: %d group(s)/%d cover(s), away=%s, "
            "outdoor=%s, azimuth=%.1f+/-%.1f, cool>=%.1f heat<=%.1f, dry_run=%s",
            len(self.groups),
            total_covers,
            self.away_entity,
            "median of %d sensor(s)" % len(self.outdoor_temp_entities),
            self.window_azimuth,
            self.azimuth_half_width,
            self.cooling_above_c,
            self.heating_below_c,
            self.dry_run,
        )
        self.evaluate()

    # -- trigger shims -------------------------------------------------------
    def _on_timer(self, kwargs):
        self.evaluate()

    def _on_event(self, entity, attribute, old, new, kwargs):
        self.evaluate()

    # -- helpers -------------------------------------------------------------
    def _float_state(self, entity):
        try:
            v = self.get_state(entity)
            if v in (None, "unknown", "unavailable", ""):
                return None
            return float(v)
        except (ValueError, TypeError):
            return None

    def _float_state_attr(self, entity, attr):
        try:
            v = self.get_state(entity, attribute=attr)
            return None if v is None else float(v)
        except (ValueError, TypeError):
            return None

    def _fresh_float(self, entity, max_age_s):
        """Numeric state, or None if missing, non-numeric, implausible or stale."""
        try:
            st = self.get_state(entity, attribute="all")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(st, dict):
            return None
        raw = st.get("state")
        if raw in (None, "unknown", "unavailable", ""):
            return None
        try:
            v = float(raw)
        except (ValueError, TypeError):
            return None
        if not (self.outdoor_sane_min <= v <= self.outdoor_sane_max):
            self.log("Outdoor sensor %s out of range (%.1fC) - ignored",
                     entity, v, level="WARNING")
            return None
        if max_age_s > 0:
            ts = _parse_ts(st.get("last_updated") or st.get("last_changed"))
            if ts is not None and (_time.time() - ts) > max_age_s:
                return None
        return v

    def _outdoor_median(self):
        """Median outdoor air temperature across all configured sensors."""
        vals, used = [], []
        for e in self.outdoor_temp_entities:
            v = self._fresh_float(e, self.outdoor_max_age_s)
            if v is not None:
                vals.append(v)
                used.append(e)
        if not vals:
            self.log("No outdoor sensor is reporting a usable value", level="WARNING")
            return None
        if len(vals) < self.outdoor_min_sensors:
            # Still act, but say so -- with one sensor there is no outlier
            # protection and a sun-loaded reading can drive the season again.
            self.log("Outdoor median: only %d fresh sensor(s) of %d (%s); "
                     "below outdoor_min_sensors=%d, outlier protection reduced",
                     len(vals), len(self.outdoor_temp_entities), ", ".join(used),
                     self.outdoor_min_sensors, level="WARNING")
        return _median(vals)

    def _is_bright(self):
        """True if ambient light is at/above the sun_block lux gate.

        No entity configured, or an unavailable/garbage reading, is treated as
        bright so sun_block falls back to the pure sun-geometry behaviour.
        """
        if not self.illuminance_entity:
            return True
        lux = self._float_state(self.illuminance_entity)
        if lux is None:
            return True
        return lux >= self.sun_block_min_lux

    def _cloud_pct(self):
        if not self.heating_cloud_entity:
            return None
        if self.heating_cloud_attribute:
            return self._float_state_attr(
                self.heating_cloud_entity, self.heating_cloud_attribute
            )
        return self._float_state(self.heating_cloud_entity)

    def _is_clear(self):
        """True if cloud cover allows useful direct solar gain (heating gate)."""
        pct = self._cloud_pct()
        if pct is None:
            return True
        return pct <= self.heating_max_cloud_pct

    def _idle(self, reason):
        if reason != self._last_idle_reason:
            self.log("Idle: %s", reason)
            self._last_idle_reason = reason

    # -- core decision -------------------------------------------------------
    def evaluate(self, *_):
        is_away = str(self.get_state(self.away_entity)) == self.away_state
        mode = "away" if is_away else "home"

        # Sun geometry (needed by every behavior except manual).
        elevation = self._float_state_attr(self.sun_entity, "elevation")
        azimuth = self._float_state_attr(self.sun_entity, "azimuth")
        if elevation is None or azimuth is None:
            self._idle("sun elevation/azimuth unavailable")
            return
        sun_up = elevation > self.sun_down_elevation
        self._last_idle_reason = None

        # Season context (only needed by the climate behavior); computed once.
        climate = self._climate_context()

        # Privacy morning floor: is it late enough to open privacy covers?
        privacy_open_allowed = self._privacy_open_allowed()

        # Ambient brightness gate for sun_block (see _is_bright).
        bright = self._is_bright()
        if bright != self._last_bright:
            if self.illuminance_entity:
                lux = self._float_state(self.illuminance_entity)
                self.log(
                    "sun_block brightness gate: %s (lux=%s, threshold=%.0f)",
                    "BRIGHT" if bright else "OVERCAST",
                    "n/a" if lux is None else "%.0f" % lux,
                    self.sun_block_min_lux,
                )
            self._last_bright = bright

        clear = self._is_clear()
        if clear != self._last_clear:
            if self.heating_cloud_entity:
                pct = self._cloud_pct()
                self.log(
                    "heating cloud gate: %s (cloud=%s, max=%.0f%%)",
                    "CLEAR" if clear else "OVERCAST",
                    "n/a" if pct is None else "%.0f%%" % pct,
                    self.heating_max_cloud_pct,
                )
            self._last_clear = clear

        for g in self.groups:
            behavior = g["away"] if is_away else g["home"]
            in_arc = (
                elevation > max(self.sun_down_elevation, g["min_elevation"])
                and _angular_within(
                    azimuth, g["window_azimuth"], g["azimuth_half_width"]
                )
            )
            # privacy with a sunset offset: inside the post-sunset hold?
            # Checked whatever the elevation says (clock-based window).
            sunset_hold = False
            if behavior == "privacy":
                sunset_hold = self._privacy_sunset_hold(
                    g["close_after_sunset_minutes"], sun_up
                )
            desired, why = self._decide(
                behavior, sun_up, in_arc, climate, privacy_open_allowed, bright,
                clear, sunset_hold,
            )
            reason = "%s/%s/%s: %s -> %s" % (
                mode, g["name"], behavior, why,
                desired.upper() if desired else "no-op",
            )
            if self._last_group_reason.get(g["name"]) != reason:
                self.log(
                    "[%s] group=%s behavior=%s | %s | outdoor=%.1fC dayhigh=%.1fC "
                    "elev=%.1f az=%.1f in_arc=%s -> %s",
                    mode, g["name"], behavior, why,
                    climate["outdoor"] if climate else float("nan"),
                    climate["high"] if climate else float("nan"),
                    elevation, azimuth, in_arc,
                    desired.upper() if desired else "NO-OP",
                )
                self._last_group_reason[g["name"]] = reason
            if desired:
                self._apply(
                    desired, g["covers"],
                    preserve_existing=self._initial_evaluation and behavior == "privacy",
                )
        self._initial_evaluation = False

    def _climate_context(self):
        outdoor = self._outdoor_median()
        if outdoor is None:
            return None
        # Record the live reading for the rolling observed-high window.
        self._temp_samples.append((_time.time(), outdoor))
        # Classify the SEASON from the day's high, not the live reading.
        high = self._season_high(outdoor)
        if high >= self.cooling_above_c:
            season = "cooling"
        elif high <= self.heating_below_c:
            season = "heating"
        else:
            season = "shoulder"
        return {"outdoor": outdoor, "high": high, "season": season}

    def _season_high(self, outdoor_now):
        """max(current, observed high over lookback, forecast high)."""
        vals = [outdoor_now]
        obs = self._observed_high()
        if obs is not None:
            vals.append(obs)
        fc = self._forecast_high()
        if fc is not None:
            vals.append(fc)
        return max(vals)

    def _observed_high(self):
        cutoff = _time.time() - self.season_lookback_hours * 3600.0
        self._temp_samples = [(t, v) for (t, v) in self._temp_samples if t >= cutoff]
        if not self._temp_samples:
            return None
        return max(v for (_, v) in self._temp_samples)

    def _seed_observed_high_from_history(self):
        """Backfill the observed-high window from HA history (survives restarts).

        Seeds from the MEDIAN ACROSS SENSORS AT EACH POINT IN TIME -- not from
        a single sensor, and not from the median of each sensor's own maximum.
        That ordering is the whole point: taking each sensor's max first would
        let one sun-loaded sensor's midday spike set the day's high anyway.
        """
        days = max(1, int(round(self.season_lookback_hours / 24.0)))
        cutoff = _time.time() - self.season_lookback_hours * 3600.0

        per = {}
        for e in self.outdoor_temp_entities:
            try:
                data = self.get_history(entity_id=e, days=days)
            except Exception as exc:  # noqa: BLE001
                self.log("Season history seed failed for %s: %s", e, exc, level="WARNING")
                continue
            rows = []
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, list):
                        rows.extend(item)
                    elif isinstance(item, dict):
                        rows.append(item)
            pts = []
            for d in rows:
                if not isinstance(d, dict):
                    continue
                try:
                    v = float(d.get("state"))
                except (TypeError, ValueError):
                    continue
                if not (self.outdoor_sane_min <= v <= self.outdoor_sane_max):
                    continue
                ts = _parse_ts(d.get("last_changed") or d.get("last_updated"))
                if ts is None or ts < cutoff:
                    continue
                pts.append((ts, v))
            if pts:
                pts.sort()
                per[e] = pts

        if not per:
            self.log("Season seed: no usable history from any outdoor sensor",
                     level="WARNING")
            return

        # Forward-fill each sensor onto the union timeline so sensors that
        # report rarely still contribute between their own updates, then take
        # the median at every step.
        idx = {e: 0 for e in per}
        last = {}
        stamps = sorted({t for pts in per.values() for (t, _) in pts})
        need = min(self.outdoor_min_sensors, len(per))
        seeded = 0
        for t in stamps:
            for e, pts in per.items():
                i = idx[e]
                while i < len(pts) and pts[i][0] <= t:
                    last[e] = pts[i][1]
                    i += 1
                idx[e] = i
            vals = list(last.values())
            if len(vals) >= need:
                self._temp_samples.append((t, _median(vals)))
                seeded += 1

        if seeded:
            self.log(
                "Season seed: %d point(s) from %d sensor(s) [%s], observed high=%.1fC",
                seeded, len(per), ", ".join(sorted(per)), self._observed_high(),
            )

    def _forecast_high(self):
        """Today's forecast high from a weather entity (cached ~1h). None if n/a."""
        if not self.forecast_high_entity:
            return None
        val, fetched = self._forecast_cache
        age = _time.time() - fetched
        # Successful lookups are cached for an hour; failures are retried sooner so a
        # transient HA hiccup doesn't blind the season logic for a full hour.
        if age < (3600.0 if val is not None else 300.0):
            return val
        high = None
        try:
            # AppDaemon 4.5+ returns the full websocket envelope and injects
            # "return_response" itself, so we must NOT pass return_result/return_response
            # (they would be forwarded into service_data and rejected by HA).
            # Payload lives at ["result"]["response"][<entity>]["forecast"].
            resp = self.call_service(
                "weather/get_forecasts",
                entity_id=self.forecast_high_entity,
                type="daily",
            )
            fc = None
            if isinstance(resp, dict):
                if resp.get("success") is False:
                    raise RuntimeError(resp.get("error") or "call rejected by Home Assistant")
                payload = resp.get("result", resp)
                if isinstance(payload, dict):
                    payload = payload.get("response", payload)
                if isinstance(payload, dict):
                    ent = payload.get(self.forecast_high_entity, payload)
                    if isinstance(ent, dict):
                        fc = ent.get("forecast")
            if fc:
                high = float(fc[0].get("temperature"))
            else:
                self.log("Forecast high: no forecast data in response for %s",
                         self.forecast_high_entity, level="WARNING")
        except Exception as e:  # noqa: BLE001
            # Previously DEBUG, which hid a two-year-old breakage. Forecast lookahead is
            # load-bearing for season selection, so a failure should be visible.
            self.log("Forecast high fetch failed: %s", e, level="WARNING")
        self._forecast_cache = (high, _time.time())
        return high

    def _privacy_open_allowed(self):
        """False if a morning floor is set and the local time is before it."""
        if self.privacy_open_not_before is None:
            return True
        try:
            now = self.time()  # AppDaemon: current local datetime.time()
        except Exception:
            return True
        return now >= self.privacy_open_not_before

    def _last_sunset(self, now):
        """The sunset that started the current night (or today's, in daytime).

        Before today's sunrise (i.e. after midnight) that is YESTERDAY's
        sunset. Otherwise it is TODAY's sunset (even if still a few minutes
        ahead: elevation crosses sun_down_elevation before astral sunset).
        sun.sun next_setting can't be used: it jumps to tomorrow at sunset.
        """
        if now < self.sunrise(aware=True, today=True):
            return self.sunset(aware=True, today=True, days_offset=-1)
        return self.sunset(aware=True, today=True)

    def _privacy_sunset_hold(self, minutes, sun_up):
        """True while privacy must leave the covers alone (no command at all).

        The hold runs from sunset until sunset + `minutes`, by the CLOCK, so a
        stale or still-positive elevation sample can't take the open path.
        It also starts early if the elevation already says the sun is down a
        few minutes before astral sunset. 0 => no hold (close at sun-down, the
        original behaviour). If the sunset time can't be computed, there is
        no hold either, so privacy falls back to closing at sun-down.
        """
        if minutes <= 0:
            return False
        try:
            now = self.datetime(aware=True)
            last = self._last_sunset(now)
        except Exception as e:  # noqa: BLE001
            self.log("privacy: sunset time unavailable (%s), no sunset hold", e,
                     level="WARNING")
            return False
        if now >= last + _dt.timedelta(minutes=minutes):
            return False
        return now >= last or not sun_up

    def _decide(self, behavior, sun_up, in_arc, climate,
                privacy_open_allowed=True, bright=True, clear=True,
                sunset_hold=False):
        """Return (desired, why). desired is 'open'/'close' or None (no action).

        `sunset_hold` (privacy only): True between sunset and sunset + the
        group's close_after_sunset_minutes -> no command, whatever the sun
        elevation says. Checked before both the open and the close path.
        """
        if behavior == "manual":
            return None, "manual (occupant controlled)"

        if behavior == "privacy":
            if sunset_hold:
                return None, "privacy: after sunset, holding until close_after_sunset_minutes"
            if not sun_up:
                return "close", "privacy: sun down, close for privacy"
            if not privacy_open_allowed:
                return "close", "privacy: before morning open floor, stay closed"
            return "open", "privacy: sun up, open for light"

        if behavior == "sun_block":
            if in_arc and bright:
                return "close", "sun_block: direct sun on SSW glass"
            if in_arc:
                return "open", "sun_block: sun on glass but overcast (below lux gate)"
            return "open", "sun_block: no direct sun, open"

        if behavior == "climate":
            if climate is None:
                return None, "climate: outdoor temp unavailable"
            season = climate["season"]
            outdoor = climate["outdoor"]
            if season == "cooling":
                if sun_up:
                    return "close", "cooling+day: block solar gain"
                if self._night_purge_helpful(outdoor):
                    return "open", "cooling+night: purge heat through glass"
                return "close", "cooling+night: nothing to purge"
            # heating AND shoulder both use the heating rule: grab solar gain
            # when the sun is on this group's glass, otherwise insulate.
            if in_arc and clear:
                return "open", "%s: sun on glass, capture gain" % season
            if in_arc:
                return "close", "%s: sun on glass but overcast, insulate" % season
            return "close", "%s: insulate (sun not on glass)" % season

        return None, "unknown behavior"

    def _night_purge_helpful(self, outdoor):
        # If no indoor sensor configured, always purge at night in cooling.
        if not self.indoor_temp_entity:
            return True
        indoor = self._float_state(self.indoor_temp_entity)
        if indoor is None:
            return True  # unknown -> don't block the purge
        return (indoor - outdoor) >= self.night_purge_min_delta_c

    # -- actuation -----------------------------------------------------------
    def _apply(self, desired, covers, preserve_existing=False):
        service = "cover/open_cover" if desired == "open" else "cover/close_cover"
        for cover in covers:
            if self._last_desired.get(cover) == desired:
                continue
            state = str(self.get_state(cover))
            # A reload must not undo an occupant's position in this schedule.
            if preserve_existing and state in {"open", "closed", "opening", "closing"}:
                self._last_desired[cover] = desired
                continue
            if state in {"unknown", "unavailable"}:
                continue
            if self._already(cover, desired):
                self._last_desired[cover] = desired
                continue
            if self.dry_run:
                self._last_desired[cover] = desired
                self.log("[dry_run] would %s %s", desired, cover)
                continue
            self.log("%s %s", desired, cover)
            self.call_service(service, entity_id=cover)
            self._last_desired[cover] = desired

    def _already(self, cover, desired):
        """Best-effort check that the cover is already in the desired position."""
        state = str(self.get_state(cover))
        pos = self._float_state_attr(cover, "current_position")
        if pos is not None:
            return pos >= 99 if desired == "open" else pos <= 1
        if desired == "open":
            return state == "open"
        return state == "closed"
