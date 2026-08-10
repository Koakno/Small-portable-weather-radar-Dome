#!/usr/bin/env python3
"""
NOAA Weather Radio SAME/EAS alert decoder.

Deliberately decoupled from sdr.py / the Pluto entirely. The AD9363
that drives the radar has exactly one RX local oscillator shared by
both its RX channels -- RX1 and RX2 are always tuned to the same
center frequency (that's what "2x2 MIMO" means on this chip: same
frequency, two antennas, for diversity/beamforming). It cannot listen
to 850 MHz radar IF on one channel and 162 MHz NOAA Weather Radio on
the other at the same time. So this needs its own separate RX-only
SDR, full stop -- it is never going to share the radar's hardware.

That constraint is also why this module doesn't call into sdr.py at
all: it owns its own subprocess pipeline against whatever device
config.NOAA_CAPTURE_CMD points at. Swapping hardware (RTL-SDR, another
brand, whatever's on hand) is a one-line config change, not a code
change, as long as the replacement command demodulates wideband FM to
raw signed 16-bit mono audio on stdout at the sample rate multimon-ng
expects.

Requires `rtl_fm` (or your substitute capture tool) and `multimon-ng`
on PATH. Neither is a bug to work around if missing -- this thread
just marks itself disconnected and stays idle, same as sdr.py falling
back to simulation when no radar SDR is found. NOAA alerts are a
bonus feature; their absence should never take down the radar.
"""

import re
import subprocess
import threading
import time

import config

# SAME event codes -> human-readable warning names. Not exhaustive --
# these are the ones a storm chaser actually cares about. Full list:
# https://www.weather.gov/nwr/eventcodes
EVENT_NAMES = {
    "TOR": "Tornado Warning",
    "TOA": "Tornado Watch",
    "SVR": "Severe Thunderstorm Warning",
    "SVA": "Severe Thunderstorm Watch",
    "FFW": "Flash Flood Warning",
    "FFA": "Flash Flood Watch",
    "FFS": "Flash Flood Statement",
    "SVS": "Severe Weather Statement",
    "EWW": "Extreme Wind Warning",
    "HWW": "High Wind Warning",
    "SPS": "Special Weather Statement",
    "TSU": "Tsunami Warning",
    "NPT": "National Periodic Test",
    "RWT": "Required Weekly Test",
    "DMO": "Practice/Demo Warning",
}

# ZCZC-ORG-EEE-PSSCCC(-PSSCCC...)+TTTT-JJJHHMM-LLLLLLLL-
SAME_RE = re.compile(
    r"ZCZC-(?P<org>\w{3})-(?P<event>\w{3})-"
    r"(?P<locations>[\d\-]+)\+"
    r"(?P<duration>\d{4})-"
    r"(?P<issue>\d{7})-"
    r"(?P<sender>[\w/]{1,8})-?"
)


class NOAAWeatherRadio(threading.Thread):
    """
    Runs `capture_cmd | multimon-ng -a EAS` as a subprocess pipeline,
    parses decoded SAME headers off multimon-ng's stdout, and keeps a
    rolling list of currently-active alerts (filtered to
    config.NOAA_COUNTY_FIPS if set) in self.state -- same shape
    convention as radar_scanner.py's alerts, so app.py can merge both
    feeds for the web UI without special-casing this source.
    """

    def __init__(self):
        super().__init__(daemon=True)
        self.running = False
        self.proc_capture = None
        self.proc_decode = None
        self.state = {
            "connected": False,
            "alerts": [],       # list of dicts, newest first
            "last_heard": None, # unix time of most recent decoded SAME header
        }
        self._seen_recently = {}  # dedupe key -> last-seen unix time
        self.DEDUPE_WINDOW_SEC = 60  # NWR repeats each header 3x back-to-back

    def _spawn_pipeline(self):
        self.proc_capture = subprocess.Popen(
            config.NOAA_CAPTURE_CMD,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.proc_decode = subprocess.Popen(
            ["multimon-ng", "-a", "EAS", "-t", "raw", "-"],
            stdin=self.proc_capture.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )

    def _parse_same(self, line):
        m = SAME_RE.search(line)
        if not m:
            return None

        event = m.group("event")
        locations = [loc for loc in m.group("locations").split("-") if loc]
        duration_min = int(m.group("duration")[:2]) * 60 + int(m.group("duration")[2:])

        return {
            "type": "NWS",
            "event_code": event,
            "msg": EVENT_NAMES.get(event, f"Unknown alert ({event})"),
            "locations": locations,   # PSSCCC codes, P=county subdivision, SSCCC=state+county FIPS
            "duration_min": duration_min,
            "sender": m.group("sender"),
            "issued_at": time.time(),
        }

    def _matches_filter(self, alert):
        if not config.NOAA_COUNTY_FIPS:
            return True  # unfiltered -- surface everything heard
        # location codes are PSSCCC (6 digits); county FIPS is the SSCCC
        # (last 5), so compare against that regardless of the P prefix
        heard_counties = {loc[-5:] for loc in alert["locations"]}
        return bool(heard_counties & set(config.NOAA_COUNTY_FIPS))

    def _dedupe_key(self, alert):
        return (alert["event_code"], tuple(sorted(alert["locations"])))

    def run(self):
        self.running = True

        if not config.NOAA_ENABLED:
            print("[NOAA] Disabled in config (NOAA_ENABLED = False). Not starting.")
            return

        try:
            self._spawn_pipeline()
        except FileNotFoundError as e:
            print(f"[NOAA] Capture/decode tool not found ({e}). "
                  f"Install rtl-sdr + multimon-ng, or point "
                  f"config.NOAA_CAPTURE_CMD at your actual hardware. "
                  f"Continuing without weather radio alerts.")
            self.state["connected"] = False
            return

        self.state["connected"] = True
        print(f"[NOAA] Listening on {config.NOAA_FREQ_HZ / 1e6:.3f} MHz")

        try:
            for line in self.proc_decode.stdout:
                if not self.running:
                    break

                alert = self._parse_same(line.strip())
                if alert is None:
                    continue
                if not self._matches_filter(alert):
                    continue

                key = self._dedupe_key(alert)
                now = time.time()
                last_seen = self._seen_recently.get(key, 0)
                self._seen_recently[key] = now
                if now - last_seen < self.DEDUPE_WINDOW_SEC:
                    continue  # same header repeated within the 3x NWR retransmit window

                print(f"[NOAA] {alert['msg']} -- {alert['locations']} "
                      f"({alert['duration_min']} min)")
                self.state["alerts"].insert(0, alert)
                self.state["alerts"] = self.state["alerts"][:20]  # cap growth
                self.state["last_heard"] = now
        except Exception as e:
            print(f"[NOAA] Decode pipeline error: {e}")
        finally:
            self.state["connected"] = False
            self._teardown_pipeline()

    def _teardown_pipeline(self):
        for proc in (self.proc_decode, self.proc_capture):
            if proc is None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop(self):
        self.running = False
        self._teardown_pipeline()
