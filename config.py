#!/usr/bin/env python3
import os

# Motor
SERIAL_PORT = "/dev/ttyUSB0"    # RS-485 adapter, adjust if it enumerates elsewhere
SERIAL_BAUD = 57600

# GPS
GPS_PORT = "/dev/ttyACM0"
GPS_BAUD = 9600
USE_GPS = True                  # False = skip GPS, use manual lat/lon below

# SDR
# HackRF is receive-only in this project (see sdr.py's connect() and
# RX_FREQUENCY below for why -- it's genuinely half-duplex and the
# Morse-callsign-as-radar-pulse idea we spent a long time on turned out
# to be a legal and physical dead end: 20 WPM's minimum dit length is
# ~300x longer than the round-trip time to any real target, so there's
# no way to make it both compliant and useful for ranging). It's kept
# around purely as an auxiliary receiver/signal monitor -- see
# RadarSDR.get_signal_power() in sdr.py. Pluto/AD9363 is the only
# actively-transmitting backend.
RX_FREQUENCY = 850_000_000
RX_GAIN = 30

# Scan
AZIMUTH_STEP = 2

# time for one full 360 rotation, measured with a stopwatch off the real
# motor -- this drives the sim-mode pacing when no motor is connected
TARGET_SWEEP_SECONDS = 20.0
DWELL_TIME = TARGET_SWEEP_SECONDS / (360 / AZIMUTH_STEP)

# Realistic ground-level ceiling for the stock LNB/dish, not the
# theoretical free-space max. At ground level you're fighting Earth
# curvature, terrain/foliage clutter, and the stock LNB's noise figure
# and gain -- 40-60 km numbers assume ideal line-of-sight and a strong
# reflector. 30 km is a more honest expectation for stock hardware;
# a higher-gain LNB or an amplifier stage will genuinely extend this,
# so treat it as a starting point to tune against your own returns,
# not a hard physical limit.
MAX_RANGE_KM = 30

# Minimum range the dechirp will report a return for. Anything closer
# than this is discarded -- this matters specifically because direct
# TX->RX leakage (LNB cross-pol leakage, cable coupling, whatever the
# real source ends up being) shows up in the dechirped spectrum at
# ~zero beat frequency, i.e. range ~0 km, and without a floor it sits
# in the range profile as a large-amplitude false return competing
# with real echoes. Default assumes you don't need returns inside
# 300m of the dish; raise it if leakage is still showing up as a
# near-range false target after you've got dual-polarization TX/RX
# running.
MIN_RANGE_KM = 0.3

SCAN_START_DEG = 0
SCAN_END_DEG = 360

# Thresholds
SIGNAL_THRESHOLD = 0.15
NOISE_FLOOR = 0.001
MAX_EXPECTED_POWER = 1.0

# Manual location fallback if GPS is off / no fix
MANUAL_LAT = 40.4864
MANUAL_LON = -86.1336
MANUAL_ALT = 248

# mph threshold before it counts as "moving" -> transit mode.
# above idle GPS jitter so it doesn't flip modes while parked
MOVEMENT_SPEED_THRESHOLD_MPH = 2.0

# azimuth the dish locks to in transit mode -- depends on how it's
# actually mounted on the vehicle, 0 = facing straight forward
TRANSIT_MODE_AZIMUTH = 0

# Station identification (47 CFR 97.119 -- required while transmitting)
CALLSIGN = "N0CALL"             # set to your actual assigned call sign
STATION_ID_INTERVAL_SEC = 600   # max 10 min between IDs while transmitting
STATION_ID_WPM = 18             # CW speed, must not exceed 20 WPM (97.119(b)(1))

# FMCW (Pluto/AD9363 full-duplex mode -- alternative to the pulsed HackRF path)
LNB_LO_HZ = 11_250_000_000       # LNB local oscillator, fixed by the hardware
FMCW_TARGET_FREQ_HZ = 10_250_000_000   # radiated center freq, mid-band of the legal 10.0-10.5GHz allocation
FMCW_TX_INJECT_HZ = LNB_LO_HZ - FMCW_TARGET_FREQ_HZ   # what actually gets sent into the LNB

FMCW_CHIRP_BANDWIDTH_HZ = 10_000_000   # <= ~20MHz, the AD9363's real RF bandwidth ceiling
FMCW_SAMPLE_RATE_HZ     = 15_000_000   # must exceed bandwidth; verify actual sustained rate on real hardware
FMCW_CHIRP_DURATION_S   = 0.001        # 1ms, 5x margin over the 200us round trip to MAX_RANGE_KM
FMCW_CHIRPS_PER_BURST   = 32           # chirps per Doppler burst -- see DOPPLER_ENABLED below

# Rotation/velocity detection (Pluto only). This is what actually gets
# you a tornado-vortex-signature-style detection instead of just
# reflectivity: velocity comes from the phase progression across a
# burst of consecutive chirps at one azimuth (see sdr.py's
# dechirp_range_doppler for the how/why), and rotation gets flagged
# by comparing that velocity against the ADJACENT azimuth's velocity
# at the same range -- a sharp opposite-sign swing between neighboring
# beam positions is the same couplet signature NEXRAD/DOW look for.
#
# Deliberately uses a SEPARATE, much shorter chirp than normal ranging
# (DOPPLER_CHIRP_DURATION_S vs FMCW_CHIRP_DURATION_S) -- shorter chirps
# give a wider unambiguous velocity window before aliasing, at the
# direct cost of usable range, since the round-trip time to a target
# has to stay well under the chirp duration for the dechirp math to
# hold. This trades range for velocity range on purpose: rotation
# detection is inherently a close-range feature (see the README's
# beamwidth-vs-distance discussion), so DOPPLER_MAX_RANGE_KM is much
# smaller than MAX_RANGE_KM, not a bug.
#
# False by default -- costs a short pause in normal ranging every
# burst (see get_range_doppler_profile's docstring), and the whole
# pipeline is UNVERIFIED AGAINST REAL HARDWARE. Confirm the sign and
# magnitude of reported velocity against a real target of known speed
# before trusting anything this flags as rotation.
DOPPLER_ENABLED = False

DOPPLER_CHIRP_BANDWIDTH_HZ = 15_000_000
DOPPLER_CHIRP_DURATION_S = 150e-6       # 150us -- ~+/-109 mph unambiguous velocity
DOPPLER_MAX_RANGE_KM = 7                # usable range is short by design, see above

RADAR_WAVELENGTH_M = 3e8 / FMCW_TARGET_FREQ_HZ   # ~2.93cm at 10.25GHz, used for velocity conversion

# Minimum |velocity difference| between adjacent azimuth gates at the
# same range to flag as a rotation couplet. 15 m/s is a starting point
# (~34mph combined shear across one AZIMUTH_STEP), not a validated
# meteorological threshold -- tune against real observed data once you
# have some, this number has no field verification behind it yet.
DOPPLER_COUPLET_THRESHOLD_MPS = 15.0
PLUTO_URI = "ip:192.168.2.1"           # default Pluto/Zynq network address, change to match your setup

# Radar input backend
RADAR_SOURCE = "local"  # "local" or "nexrad"
NEXRAD_SITE = "KIND"
NEXRAD_POLL_SECONDS = 30
NEXRAD_MAX_RANGE_KM = 230.0

# NEXRAD observer location: "manual" = MANUAL_LAT/MANUAL_LON,
# "gps" = USB GPS with a manual fallback, "radar" = no observer location.
# With no observer coordinates, all NEXRAD products center on the radar site.
MAP_CENTER_MODE = "gps"
NEXRAD_VIEW_RANGE_KM = 100.0

# Web server
WEB_HOST = "0.0.0.0"            # needed for cloudflare tunnel / LAN access
WEB_PORT = 5000

# NOAA Weather Radio / SAME alert decoding -- entirely independent of the
# radar's Pluto SDR (see noaa_wx.py docstring for why: the AD9363's two
# RX channels share one LO, so they can't be tuned to different
# frequencies at once -- this needs its own separate RX-only SDR).
#
# NOAA_ENABLED = False by default so a missing/unplugged second SDR
# never blocks the radar from starting -- run.py only starts this
# thread if it's True.
NOAA_ENABLED = False
NOAA_FREQ_HZ = 162_400_000       # NWR channels run 162.400-162.550 MHz;
                                  # confirm your nearest transmitter's
                                  # exact frequency at weather.gov/nwr
NOAA_COUNTY_FIPS = ["18053"]     # SAME location codes to alert on, as
                                  # strings; 18053 = Grant County, IN.
                                  # Full FIPS list: weather.gov/nwr/coverage
                                  # Leave as [] to surface every alert
                                  # the receiver hears, unfiltered.

# The actual capture command, as an argv list, piped into multimon-ng's
# SAME/EAS decoder. Default targets any RTL2832U-based dongle via
# rtl_fm (the near-universal cheap RX-only SDR). To use a different
# receiver, replace this with whatever command line gets *that*
# hardware demodulating wideband FM to raw signed 16-bit audio on
# stdout -- nothing else in noaa_wx.py needs to change.
NOAA_CAPTURE_CMD = [
    "rtl_fm", "-f", str(NOAA_FREQ_HZ), "-M", "fm", "-s", "22050", "-"
]
NOAA_DEVICE_INDEX = 0            # rtl_fm -d index, only used if you have
                                  # more than one RTL-SDR plugged in
