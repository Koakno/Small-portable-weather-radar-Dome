#!/usr/bin/env python3
# main scan loop thread. takes elevation config from run.py and applies
# the azimuth correction for the offset dish geometry to every return.

import time
import math
import threading
from collections import deque
import config
from motor import CarryoutMotor
from sdr import RadarSDR
from gps import USBGPSInterface

EARTH_RADIUS_KM = 6371.0
COMPASS_POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                   "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def bearing_distance_km(lat1, lon1, lat2, lon2):
    # great-circle bearing + distance, point1 -> point2
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    distance_km = EARTH_RADIUS_KM * c

    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    bearing_deg = (math.degrees(math.atan2(y, x)) + 360) % 360

    return bearing_deg, distance_km


def project_latlon(lat, lon, bearing_deg, distance_km):
    # dest lat/lon given start point + bearing + distance
    phi1 = math.radians(lat)
    lambda1 = math.radians(lon)
    theta = math.radians(bearing_deg)
    delta = distance_km / EARTH_RADIUS_KM

    phi2 = math.asin(
        math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(theta)
    )
    lambda2 = lambda1 + math.atan2(
        math.sin(theta) * math.sin(delta) * math.cos(phi1),
        math.cos(delta) - math.sin(phi1) * math.sin(phi2)
    )
    return math.degrees(phi2), (math.degrees(lambda2) + 540) % 360 - 180


def bearing_to_compass(deg):
    idx = int((deg + 11.25) // 22.5) % 16
    return COMPASS_POINTS[idx]


class RadarScanner(threading.Thread):
    def __init__(self, elevation=None, az_correction=0.0, elevation_motor=False):
        super().__init__()
        self.daemon = True
        self.motor = CarryoutMotor(config.SERIAL_PORT, config.SERIAL_BAUD)
        self.sdr   = RadarSDR()
        self.gps   = USBGPSInterface()

        # from run.py's startup prompt
        self.elevation        = elevation         # float degrees or "auto"
        self.az_correction    = az_correction     # degrees subtracted from raw azimuth
        self.elevation_motor  = elevation_motor   # True if elevation motor detected

        self.state = {
            "current_azimuth":       0,
            "sweep_count":           0,
            "returns":               [],
            "system": {
                "sdr":         False,
                "sdr_backend": None,   # "pluto", "hackrf", or None
                "motor":       False,
                "gps":         False
            },
            "location": {
                "lat": config.MANUAL_LAT,
                "lon": config.MANUAL_LON,
                "alt": config.MANUAL_ALT
            },
            "observer_location_source": "manual",
            "alerts":                [],
            "unconfirmed_positions": 0,
            "speed_mph":             0.0,
            "scan_mode":             "scan",    # "scan" or "transit"

            # only populated when backend == "hackrf" -- see
            # sdr.py's get_signal_power() docstring. None on every
            # other backend, since it's not a ranging measurement.
            "aux_rx_power": None,

            # storm cell tracking / cone of uncertainty across sweeps
            "storm_track": {
                "heading_deg":        None,
                "compass":            None,
                "speed_kmh":          None,
                "speed_mph":          None,
                "cone_half_angle_deg": None,
                "projection":         []   # [{minutes, az, range, cone_half_angle}, ...]
            },

            "elevation_deg":    elevation if elevation != "auto" else "auto",
            "elevation_mode":   "auto" if elevation == "auto" else "fixed",
            "az_correction":    az_correction,
        }
        self.running = False

        # 1 = ascending (0->360), -1 = descending (360->0), flips after
        # every sweep so it keeps scanning on the way back instead of
        # idling while it re-homes to 0
        self.sweep_direction = 1

        # last 6 storm centroid fixes (timestamp, lat, lon)
        self.cell_history = deque(maxlen=6)

        # required station ID (47 CFR 97.119) -- fires at startup, then
        # every config.STATION_ID_INTERVAL_SEC while actively transmitting
        self.last_id_time = 0.0

        # alert debounce: an alert type must appear on 2 consecutive
        # sweeps before it's surfaced (cuts single-sweep false positives),
        # and once fired, that type won't fire again for 30s even if it
        # keeps qualifying every sweep.
        self._alert_streak  = {}   # type -> consecutive sweep count
        self._alert_last_fired = {}  # type -> time.time() last surfaced
        self.ALERT_CONFIRM_SWEEPS = 2
        self.ALERT_COOLDOWN_SEC   = 30.0

        # rotation/couplet detection state -- see check_rotation() and
        # config.DOPPLER_ENABLED. Compares each azimuth's per-range
        # velocity against the immediately preceding azimuth's, so we
        # only need to remember one azimuth back at a time.
        self._prev_doppler_by_range = None   # {range_km: velocity_mps} or None
        self._rotation_candidates = []       # collected across one sweep, drained by process_alerts

    def apply_az_correction(self, raw_azimuth):
        # offset dish geometry couples elevation into azimuth --
        # this backs that out so logged returns are true compass bearing
        if self.az_correction == 0.0:
            return raw_azimuth
        corrected = (raw_azimuth - self.az_correction) % 360
        return round(corrected, 1)

    def normalize_signal(self, raw_power):
        if raw_power <= config.NOISE_FLOOR:
            return 0.0
        norm = (raw_power - config.NOISE_FLOOR) / \
               (config.MAX_EXPECTED_POWER - config.NOISE_FLOOR)
        return min(1.0, max(0.0, norm))

    def update_storm_track(self, strong_returns):
        # tracks the strongest return cluster's centroid across sweeps,
        # derives heading/speed, projects forward 5/10/15/20 min as a
        # cone that widens with how much the heading's been wobbling
        site_lat = self.state["location"]["lat"]
        site_lon = self.state["location"]["lon"]
        if site_lat is None or site_lon is None:
            return

        if len(strong_returns) < 5:
            return  # not enough points to trust a centroid this sweep

        avg_az    = sum(r[0] for r in strong_returns) / len(strong_returns)
        avg_range = sum(r[1] for r in strong_returns) / len(strong_returns)

        # avg_az/avg_range is already bearing+distance from the site
        cell_lat, cell_lon = project_latlon(site_lat, site_lon, avg_az, avg_range)
        self.cell_history.append((time.time(), cell_lat, cell_lon))

        if len(self.cell_history) < 2:
            return

        # oldest-to-newest fix, not just the last two -- one sweep is only
        # ~9s, and dividing a noisy centroid shift by that short a window
        # blows up into bogus speeds (saw 265mph once). spanning the whole
        # history (up to 6 sweeps) averages the noise out
        (t0, lat0, lon0) = self.cell_history[0]
        (t1, lat1, lon1) = self.cell_history[-1]
        dt_hr = (t1 - t0) / 3600.0

        # also don't trust it until at least 30s has actually elapsed
        MIN_TRACK_BASELINE_SEC = 30.0
        if dt_hr <= 0 or (t1 - t0) < MIN_TRACK_BASELINE_SEC:
            return

        heading_deg, leg_distance_km = bearing_distance_km(lat0, lon0, lat1, lon1)
        speed_kmh = leg_distance_km / dt_hr

        # steady heading = tight cone, wobbly heading = wide cone
        hist = list(self.cell_history)
        bearings = [
            bearing_distance_km(hist[i - 1][1], hist[i - 1][2], hist[i][1], hist[i][2])[0]
            for i in range(1, len(hist))
        ]
        if len(bearings) >= 2:
            diffs = [abs((bearings[i] - bearings[i - 1] + 180) % 360 - 180)
                     for i in range(1, len(bearings))]
            heading_wobble = sum(diffs) / len(diffs)
        else:
            heading_wobble = 15.0  # not enough legs yet, assume moderate spread

        base_half_angle = 6.0   # floor, even for a dead-steady heading
        cone_half_angle = min(45.0, base_half_angle + heading_wobble * 1.5)

        projection = []
        for minutes in (5, 10, 15, 20):
            proj_km = speed_kmh * (minutes / 60.0)
            p_lat, p_lon = project_latlon(lat1, lon1, heading_deg, proj_km)
            # back to az/range from the current site so the frontend can
            # plot it straight onto the PPI canvas
            p_az, p_range = bearing_distance_km(site_lat, site_lon, p_lat, p_lon)
            projection.append({
                "minutes":         minutes,
                "az":              round(p_az, 1),
                "range":           round(p_range, 2),
                "cone_half_angle": round(cone_half_angle * (minutes / 20.0), 1)
            })

        self.state["storm_track"] = {
            "heading_deg":         round(heading_deg, 1),
            "compass":             bearing_to_compass(heading_deg),
            "speed_kmh":           round(speed_kmh, 1),
            "speed_mph":           round(speed_kmh * 0.621371, 1),
            "cone_half_angle_deg": round(cone_half_angle, 1),
            "projection":          projection
        }

    def check_rotation(self, azimuth, ranges_km, velocity_mps, strength):
        """
        Compares this azimuth's per-range velocity against the
        immediately preceding azimuth's, looking for a couplet: a
        sharp opposite-sign velocity swing between adjacent beam
        positions at the same range. That's the actual signature a
        real single-beam Doppler radar (NEXRAD, DOW) uses to flag
        rotation -- not a snapshot within one beam, but a comparison
        across the mechanical scan as it sweeps past a rotating column.

        Skips any range bin where either azimuth's velocity is nan
        (no real return there -- see dechirp_range_doppler's
        docstring for why that must never be treated as a genuine
        zero-velocity reading).

        Populates self._rotation_candidates, which process_alerts()
        drains and feeds through the same debounce pipeline as every
        other alert type.
        """
        current_by_range = dict(zip(ranges_km.tolist(), velocity_mps.tolist()))

        if self._prev_doppler_by_range is not None:
            for range_km, v_curr in current_by_range.items():
                if math.isnan(v_curr):
                    continue
                v_prev = self._prev_doppler_by_range.get(range_km)
                if v_prev is None or math.isnan(v_prev):
                    continue

                shear = v_curr - v_prev
                same_sign = (v_curr > 0) == (v_prev > 0)
                if abs(shear) >= config.DOPPLER_COUPLET_THRESHOLD_MPS and not same_sign:
                    # sense: the direction of the sign transition as azimuth
                    # increases. This is a real, well-defined quantity, but
                    # DON'T read it as "cyclonic" or "anticyclonic" -- that
                    # mapping depends on the sign convention in
                    # dechirp_range_doppler, which is explicitly flagged
                    # there as unverified against real hardware. "cw"/"ccw"
                    # here just means the two arrows drawn on the display
                    # curl consistently with what the beam actually saw,
                    # nothing more.
                    sense = "cw" if v_prev < 0 else "ccw"
                    self._rotation_candidates.append({
                        "type":  "ROTATION",
                        "msg":   f"Velocity couplet: {v_prev:+.0f}/{v_curr:+.0f} m/s "
                                 f"across {config.AZIMUTH_STEP}\u00b0 -- possible rotation",
                        "range": f"{range_km:.1f} km",
                        "az":    f"{azimuth}\u00b0",
                        "rotation_sense": sense,
                        "_shear_mps": abs(shear),   # internal use only, for
                                                     # picking the strongest
                                                     # candidate in process_alerts;
                                                     # not meant for display
                    })

        self._prev_doppler_by_range = current_by_range

    def process_alerts(self, returns):
        alerts = []

        # rotation candidates accumulated across this sweep by
        # check_rotation() -- collapsed to at most one per sweep before
        # debouncing. A rotating cell can trigger the couplet check on
        # several consecutive azimuth crossings within a single sweep,
        # and _debounce_alerts' "streak" counts occurrences per call,
        # not per sweep -- without collapsing here, multiple crossings
        # in one sweep could satisfy the 2-consecutive-SWEEPS threshold
        # from a single sweep alone, defeating the point of debouncing.
        if self._rotation_candidates:
            strongest = max(self._rotation_candidates, key=lambda a: a["_shear_mps"])
            strongest = {k: v for k, v in strongest.items() if k != "_shear_mps"}
            alerts.append(strongest)
        self._rotation_candidates = []

        strong_returns  = [r for r in returns if r[2] > 0.5]
        extreme_returns = [r for r in returns if r[2] > 0.75]

        # update the track first so the TRACK alert below is current
        self.update_storm_track(strong_returns)
        track = self.state["storm_track"]

        if len(returns) > 10:
            closest = min(returns, key=lambda x: x[1])
            alerts.append({
                "type":  "INFO",
                "msg":   "Precipitation detected",
                "range": f"{closest[1]:.1f} km",
                "az":    f"{closest[0]}°"
            })

        if strong_returns:
            max_r = max(strong_returns, key=lambda x: x[2])
            alerts.append({
                "type":  "CAUTION",
                "msg":   "Storm core in range",
                "range": f"{max_r[1]:.1f} km",
                "az":    f"{max_r[0]}°"
            })

        if len(strong_returns) > 40:
            avg_az    = sum(r[0] for r in strong_returns) / len(strong_returns)
            avg_range = sum(r[1] for r in strong_returns) / len(strong_returns)
            alerts.append({
                "type":  "WARNING",
                "msg":   "Supercell signatures identified",
                "range": f"{avg_range:.1f} km",
                "az":    f"{avg_az:.0f}°"
            })

        if extreme_returns:
            max_ex = max(extreme_returns, key=lambda x: x[2])
            if max_ex[1] < 5.0:
                alerts.append({
                    "type":  "DANGER",
                    "msg":   "Severe cell / Core within 5km zone",
                    "range": f"{max_ex[1]:.1f} km",
                    "az":    f"{max_ex[0]}°"
                })

        if track["heading_deg"] is not None:
            alerts.append({
                "type":  "TRACK",
                "msg":   f"Storm tracking {track['compass']} at {track['speed_mph']} mph "
                         f"(±{track['cone_half_angle_deg']}° cone)",
                "range": f"{track['speed_mph']} mph",
                "az":    f"{track['heading_deg']}°"
            })

        self.state["alerts"] = self._debounce_alerts(alerts)[::-1]

    def _debounce_alerts(self, candidate_alerts):
        """
        TRACK is informational and passes straight through -- it's not
        a threat alert, just current storm motion, so debouncing it
        would just make the displayed heading laggy.

        Every other alert type must appear on ALERT_CONFIRM_SWEEPS
        consecutive sweeps before it's surfaced, and won't re-surface
        for ALERT_COOLDOWN_SEC after it last fired even if it keeps
        qualifying every sweep.
        """
        now = time.time()
        seen_types = set()
        surfaced = []

        for alert in candidate_alerts:
            atype = alert["type"]
            if atype == "TRACK":
                surfaced.append(alert)
                continue

            seen_types.add(atype)
            streak = self._alert_streak.get(atype, 0) + 1
            self._alert_streak[atype] = streak

            if streak < self.ALERT_CONFIRM_SWEEPS:
                continue

            last_fired = self._alert_last_fired.get(atype, 0.0)
            if now - last_fired < self.ALERT_COOLDOWN_SEC:
                continue

            self._alert_last_fired[atype] = now
            surfaced.append(alert)

        # types that didn't qualify this sweep reset their streak so a
        # later reappearance has to re-confirm rather than inheriting
        # an old streak
        for atype in list(self._alert_streak):
            if atype not in seen_types:
                self._alert_streak[atype] = 0

        return surfaced

    def maybe_transmit_id(self):
        # only actually required while transmitting -- skip if hardware
        # isn't connected (nothing radiating) or before first pulse ever
        if not self.state["system"]["sdr"]:
            return
        now = time.time()
        if self.last_id_time == 0.0:
            self.last_id_time = now  # first pulse just went out, start the clock
            return
        if now - self.last_id_time >= config.STATION_ID_INTERVAL_SEC:
            self.sdr.transmit_morse_id(config.CALLSIGN, config.STATION_ID_WPM)
            self.last_id_time = now

    def run(self):
        self.running = True
        self.state["system"]["motor"] = self.motor.connect()
        self.state["system"]["sdr"] = self.sdr.connect()
        self.state["system"]["sdr_backend"] = self.sdr.backend

        if self.gps.connect():
            self.gps.start()

        if self.state["system"]["motor"]:
            self.motor.home()

        history_buffer = deque(maxlen=360 // config.AZIMUTH_STEP)

        while self.running:
            gps_locked = bool(self.gps.connected and self.gps.has_fix)
            if gps_locked:
                location = {"lat": self.gps.lat, "lon": self.gps.lon, "alt": self.gps.alt}
            else:
                location = {"lat": config.MANUAL_LAT, "lon": config.MANUAL_LON, "alt": config.MANUAL_ALT}
            self.state.update({
                "location": location,
                "observer_location_source": "gps" if gps_locked else "manual",
            })
            self.state["system"]["gps"] = gps_locked
            self.state["speed_mph"] = self.gps.speed_mph

            self.maybe_transmit_id()

            # HackRF is RX-only here -- this is the diagnostic reading
            # it's actually for (see sdr.py's get_signal_power()), not
            # a ranging measurement. No-op / stays None on every other
            # backend.
            if self.sdr.backend == "hackrf":
                self.state["aux_rx_power"] = self.sdr.get_signal_power()

            # transit mode -- lock dish forward while moving
            if self.gps.is_moving():
                self.state["scan_mode"] = "transit"

                if self.state["system"]["motor"]:
                    self.motor.move_to_azimuth(
                        config.TRANSIT_MODE_AZIMUTH, verify=True
                    )
                self.state["current_azimuth"] = config.TRANSIT_MODE_AZIMUTH

                profile = self.sdr.get_range_profile(config.TRANSIT_MODE_AZIMUTH)
                forward_returns = []
                for range_km, raw_power in profile:
                    strength = self.normalize_signal(raw_power)
                    if strength >= config.SIGNAL_THRESHOLD:
                        corrected_az = self.apply_az_correction(
                            config.TRANSIT_MODE_AZIMUTH
                        )
                        forward_returns.append([
                            corrected_az,
                            round(range_km, 2),
                            round(strength, 2)
                        ])
                self.state["returns"] = forward_returns
                self.process_alerts(forward_returns)
                time.sleep(1.0)
                continue

            # scan mode -- full azimuth sweep
            self.state["scan_mode"] = "scan"
            unconfirmed_count = 0

            # reset rotation-couplet comparison state at the start of each
            # sweep -- comparing the last azimuth of the previous sweep
            # against the first azimuth of this one would span a full
            # sweep's worth of real time (~20s), long enough for a storm
            # to have moved meaningfully, which would make the "adjacent
            # beam position" assumption behind couplet detection invalid
            self._prev_doppler_by_range = None

            # alternate direction each sweep so it's always scanning,
            # never idling on a return slew
            if self.sweep_direction == 1:
                sweep_start, sweep_end, step = config.SCAN_START_DEG, config.SCAN_END_DEG, config.AZIMUTH_STEP
            else:
                sweep_start, sweep_end, step = config.SCAN_END_DEG, config.SCAN_START_DEG, -config.AZIMUTH_STEP

            if self.state["system"]["motor"]:
                sweep_iter = self.motor.paced_sweep(
                    sweep_start,
                    sweep_end,
                    step
                )
            else:
                def _simulated_sweep():
                    az = sweep_start
                    going_up = step > 0
                    while (going_up and az <= sweep_end) or (not going_up and az >= sweep_end):
                        time.sleep(config.DWELL_TIME)
                        yield (az, True)
                        az += step
                sweep_iter = _simulated_sweep()

            for azimuth, confirmed in sweep_iter:
                if not self.running:
                    break

                if self.gps.is_moving():
                    break

                # true compass bearing, not raw motor position
                corrected_az = self.apply_az_correction(azimuth)
                self.state["current_azimuth"] = corrected_az

                if not confirmed:
                    unconfirmed_count += 1

                profile = self.sdr.get_range_profile(azimuth)

                # rotation/velocity burst -- opt-in, see config.DOPPLER_ENABLED.
                # Runs in addition to the normal reflectivity capture above,
                # not instead of it. Works in simulation mode too (backend
                # is None then) -- get_range_doppler_profile() falls back to
                # _simulate_range_doppler() the same way get_range_profile()
                # already falls back to simulated storm cells.
                if config.DOPPLER_ENABLED and self.sdr.backend in ("pluto", None):
                    d_ranges, d_strength, d_velocity = self.sdr.get_range_doppler_profile(azimuth)
                    if len(d_ranges) > 0:
                        self.check_rotation(corrected_az, d_ranges, d_velocity, d_strength)

                history_buffer = deque(
                    [r for r in history_buffer if r[0] != corrected_az]
                )

                for range_km, raw_power in profile:
                    strength = self.normalize_signal(raw_power)
                    if strength >= config.SIGNAL_THRESHOLD:
                        history_buffer.append([
                            corrected_az,
                            round(range_km, 2),
                            round(strength, 2)
                        ])

                self.state["returns"] = list(history_buffer)

            self.state["sweep_count"] += 1
            self.sweep_direction *= -1
            self.state["unconfirmed_positions"] = unconfirmed_count
            if unconfirmed_count > 0:
                print(f"[Scanner] Sweep {self.state['sweep_count']}: "
                      f"{unconfirmed_count} position(s) did not confirm -- "
                      f"dish may not be keeping pace with the sweep, try "
                      f"raising TARGET_SWEEP_SECONDS in config.py or "
                      f"loosening confirm_timeout in motor.py's paced_sweep()")
            self.process_alerts(self.state["returns"])

        self.gps.stop()
        self.motor.disconnect()
        self.sdr.close()
