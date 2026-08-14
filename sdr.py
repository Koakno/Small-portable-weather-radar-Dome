#!/usr/bin/env python3
import numpy as np
import math
import time
import config

try:
    import SoapySDR
    from SoapySDR import SOAPY_SDR_TX, SOAPY_SDR_RX, SOAPY_SDR_CF32
    HACKRF_AVAILABLE = True
except ImportError:
    HACKRF_AVAILABLE = False

try:
    import adi   # pyadi-iio -- Analog Devices' library for Pluto/AD936x boards
    PLUTO_AVAILABLE = True
except ImportError:
    PLUTO_AVAILABLE = False

C = 3e8  # speed of light, m/s

MORSE_CODE = {
    'A': '.-',    'B': '-...',  'C': '-.-.',  'D': '-..',   'E': '.',
    'F': '..-.',  'G': '--.',   'H': '....',  'I': '..',    'J': '.---',
    'K': '-.-',   'L': '.-..',  'M': '--',    'N': '-.',    'O': '---',
    'P': '.--.',  'Q': '--.-',  'R': '.-.',   'S': '...',   'T': '-',
    'U': '..-',   'V': '...-',  'W': '.--',   'X': '-..-',  'Y': '-.--',
    'Z': '--..',
    '0': '-----', '1': '.----', '2': '..---', '3': '...--', '4': '....-',
    '5': '.....', '6': '-....', '7': '--...', '8': '---..', '9': '----.',
    '/': '-..-.'
}


def morse_timing_ms(callsign, wpm=18):
    """
    Encodes a call sign into CW keying timing using standard PARIS-word
    timing (1 dit = 1200/wpm ms). Returns a list of (key_on, key_off) ms
    pairs in transmission order -- caller keys the carrier on for
    key_on, off for key_off, repeated through the list.
    """
    dit = 1200.0 / wpm
    dah = dit * 3
    intra_char_gap = dit       # gap between dits/dahs in one character
    inter_char_gap = dit * 3   # gap between characters
    word_gap = dit * 7         # gap between words (not used, callsigns are one token)

    timing = []
    callsign = callsign.upper().strip()
    for i, ch in enumerate(callsign):
        code = MORSE_CODE.get(ch)
        if not code:
            continue
        for j, symbol in enumerate(code):
            key_on = dit if symbol == '.' else dah
            # gap after this element: intra-char, unless it's the last
            # element of the character, in which case the inter-char gap
            # gets added after the loop below
            is_last_symbol = (j == len(code) - 1)
            key_off = inter_char_gap if is_last_symbol else intra_char_gap
            timing.append((key_on, key_off))
    return timing


def build_fmcw_chirp(bandwidth_hz, duration_s, sample_rate_hz):
    """
    Linear FM chirp, baseband complex IQ, sweeping -bw/2 to +bw/2 over
    duration_s. Returns (iq_samples, chirp_rate_hz_per_s).
    Verified against synthetic delayed echoes at known ranges before
    this ever touches real hardware -- see the design notes.
    """
    n = int(sample_rate_hz * duration_s)
    t = np.arange(n) / sample_rate_hz
    chirp_rate = bandwidth_hz / duration_s   # Hz/s
    phase = 2 * np.pi * (-bandwidth_hz / 2 * t + 0.5 * chirp_rate * t**2)
    return np.exp(1j * phase).astype(np.complex64), chirp_rate


def dechirp_range_profile(tx_chirp, rx_samples, chirp_rate_hz_per_s, sample_rate_hz, max_range_km, min_range_km=0.0):
    """
    Software stretch processing (deramping): mix RX against the complex
    conjugate of the known TX reference, then FFT. Each FFT bin maps
    directly to a range. This is the software equivalent of the analog
    mixer a hardware FMCW radar would normally use for this step.

    NOTE on sign: for an up-chirp (frequency rising from -bw/2 to +bw/2)
    a positive round-trip delay produces a NEGATIVE beat frequency, not
    positive -- this tripped up the first version of this function.

    min_range_km excludes the near-zero-beat-frequency bins, which is
    where direct TX->RX leakage lands (~zero delay = ~zero beat
    frequency) rather than any real target. Without this floor, leakage
    shows up as a large-amplitude false return at range ~0 and competes
    with genuine echoes -- see config.MIN_RANGE_KM.
    """
    n = min(len(tx_chirp), len(rx_samples))
    mixed = rx_samples[:n] * np.conj(tx_chirp[:n])

    spectrum = np.fft.fft(mixed)
    freqs = np.fft.fftfreq(n, d=1 / sample_rate_hz)

    ranges_m = -freqs * C / (2 * chirp_rate_hz_per_s)

    valid = (ranges_m >= min_range_km * 1000) & (ranges_m <= max_range_km * 1000)
    return ranges_m[valid] / 1000.0, np.abs(spectrum[valid])   # (range_km array, strength array)


def dechirp_range_doppler(tx_chirp, rx_burst, chirp_rate_hz_per_s, sample_rate_hz,
                           max_range_km, min_range_km, wavelength_m, snr_floor=4.0):
    """
    Range-Doppler processing on a burst of consecutive chirps captured
    at one fixed azimuth. This is what actually gets you rotation
    detection instead of just reflectivity: range comes from the same
    fast-time dechirp+FFT as dechirp_range_profile (once per chirp),
    velocity comes from a second FFT across the chirp-to-chirp PHASE
    progression at each range bin (slow-time FFT) -- this only works
    because FMCW dechirp output is complex, not just magnitude; a
    target's phase advances chirp-to-chirp in proportion to its radial
    velocity, and that's the same principle every automotive FMCW radar
    uses to get range and speed from one waveform.

    rx_burst must be a flat array of n_chirps * len(tx_chirp) samples,
    n_chirps consecutive repeats of the same chirp back to back with no
    gap -- see get_range_doppler_profile()'s capture, which enforces this.

    Returns (ranges_km, strength, velocity_mps) as three same-length
    arrays. velocity_mps is np.nan for any range bin without a real
    return (SNR below snr_floor above the noise floor) -- callers MUST
    check for nan and skip those bins rather than treating them as a
    genuine zero-velocity return, or every empty range cell reports as
    "not rotating" instead of "no data," which would corrupt couplet
    detection (a real gap in coverage would look identical to
    confirmed non-rotating precipitation).

    Sign convention: positive velocity = receding (range increasing),
    consistent with dechirp_range_profile's delay sign. NOT yet
    confirmed against a real moving target on actual hardware --
    verify this before trusting the sign of any reported rotation
    direction.
    """
    n_per_chirp = len(tx_chirp)
    n_chirps = len(rx_burst) // n_per_chirp
    if n_chirps < 2:
        return np.array([]), np.array([]), np.array([])

    burst = rx_burst[:n_chirps * n_per_chirp].reshape(n_chirps, n_per_chirp)

    # fast-time: dechirp each chirp against the reference, keep COMPLEX
    # output (not magnitude) -- the slow-time FFT below needs phase
    mixed = burst * np.conj(tx_chirp)[np.newaxis, :]
    range_fft = np.fft.fft(mixed, axis=1)

    freqs = np.fft.fftfreq(n_per_chirp, d=1 / sample_rate_hz)
    ranges_m = -freqs * C / (2 * chirp_rate_hz_per_s)
    valid = (ranges_m >= min_range_km * 1000) & (ranges_m <= max_range_km * 1000)
    range_fft = range_fft[:, valid]          # (n_chirps, n_valid_ranges)
    ranges_km = ranges_m[valid] / 1000.0

    # slow-time: FFT across chirps (axis 0) at each range bin
    doppler_fft = np.fft.fft(range_fft, axis=0)
    doppler_fft = np.fft.fftshift(doppler_fft, axes=0)
    doppler_freqs = np.fft.fftshift(np.fft.fftfreq(n_chirps, d=(n_per_chirp / sample_rate_hz)))

    magnitude = np.abs(doppler_fft)          # (n_chirps, n_valid_ranges)
    strength = magnitude.max(axis=0)         # per-range reflectivity: strongest Doppler bin

    noise_floor = np.median(magnitude)
    peak_idx = np.argmax(magnitude, axis=0)
    peak_mag = magnitude[peak_idx, np.arange(magnitude.shape[1])]

    peak_freq = doppler_freqs[peak_idx]
    velocity_mps = peak_freq * wavelength_m / 2.0

    has_signal = peak_mag > (noise_floor * snr_floor)
    velocity_mps = np.where(has_signal, velocity_mps, np.nan)

    return ranges_km, strength, velocity_mps


class RadarSDR:
    def __init__(self):
        self.sdr = None
        self.tx_stream = None
        self.rx_stream = None
        self.connected = False
        self.sample_rate = 2e6  
        self.backend = None   # "pluto", "hackrf", or None (simulation)

        # FMCW state, only used when backend == "pluto"
        self._tx_chirp = None
        self._chirp_rate = None

        # fake storm cells for when there's no real SDR -- tracked as
        # x/y km around the radar so they can drift instead of just
        # painting the same ring every azimuth
        self._sim_cells = self._make_sim_cells()
        self._sim_last_update = time.time()

    def _make_sim_cells(self):
        def cell(bearing_deg, distance_km, heading_deg, speed_kmh, radius_km, core_strength,
                 rotating=False, tangential_velocity_mps=0.0, rotation_radius_km=1.0):
            return {
                "x": distance_km * math.sin(math.radians(bearing_deg)),
                "y": distance_km * math.cos(math.radians(bearing_deg)),
                "heading_deg": heading_deg,
                "speed_kmh": speed_kmh,
                "radius_km": radius_km,
                "core_strength": core_strength,
                # only used by get_range_doppler_profile's simulation
                # branch, when config.DOPPLER_ENABLED -- a real cell's
                # "rotating" and "core_strength" would be independent
                # properties, this is just for demoing the feature
                "rotating": rotating,
                "tangential_velocity_mps": tangential_velocity_mps,
                "rotation_radius_km": rotation_radius_km,
            }
        return [
            cell(bearing_deg=250, distance_km=16, heading_deg=70, speed_kmh=45, radius_km=2.5, core_strength=0.9),
            cell(bearing_deg=230, distance_km=10, heading_deg=75, speed_kmh=40, radius_km=3.0, core_strength=0.55),
            # close enough to fall within DOPPLER_MAX_RANGE_KM's shorter
            # range window (the other two cells are both well beyond it),
            # so rotation detection actually has something to find in
            # simulation mode -- see _simulate_range_doppler()
            cell(bearing_deg=45, distance_km=5, heading_deg=200, speed_kmh=30, radius_km=1.5, core_strength=0.8,
                 rotating=True, tangential_velocity_mps=42, rotation_radius_km=1.0),
        ]

    def _advance_sim_cells(self):
        # moves each cell based on real elapsed time + some heading wobble,
        # respawns anything that's drifted too far out
        now = time.time()
        dt_hr = (now - self._sim_last_update) / 3600.0
        self._sim_last_update = now

        for c in self._sim_cells:
            c["heading_deg"] = (c["heading_deg"] + np.random.uniform(-3, 3)) % 360
            dist_km = c["speed_kmh"] * dt_hr
            c["x"] += dist_km * math.sin(math.radians(c["heading_deg"]))
            c["y"] += dist_km * math.cos(math.radians(c["heading_deg"]))

            rng = math.hypot(c["x"], c["y"])
            if rng > config.MAX_RANGE_KM * 1.8:
                new_bearing = np.random.uniform(0, 360)
                new_dist = np.random.uniform(config.MAX_RANGE_KM * 1.1, config.MAX_RANGE_KM * 1.5)
                c["x"] = new_dist * math.sin(math.radians(new_bearing))
                c["y"] = new_dist * math.cos(math.radians(new_bearing))
                # generally head back toward the site, not straight back out
                c["heading_deg"] = (new_bearing + 180 + np.random.uniform(-30, 30)) % 360

    def connect(self):
        """
        Tries Pluto first, then HackRF, then falls back to simulation.
        Whichever one connects sets self.backend, and every other method
        on this class (transmit_morse_id, get_range_profile) branches on
        self.backend automatically. There's no user-facing "pick your
        radar mode" step anywhere in this project. Pluto/AD9363 is the
        only backend that transmits at all -- HackRF connects RX-only
        (see _connect_hackrf's docstring for why), so it never shows up
        in get_range_profile's ranging path, only in get_signal_power().
        """
        if self._connect_pluto():
            return True
        if self._connect_hackrf():
            return True
        print("[SDR] No SDR found (Pluto or HackRF). Running in simulation mode.")
        return False

    def _connect_pluto(self):
        # UNVERIFIED AGAINST REAL HARDWARE -- pyadi-iio's exact attribute
        # names/behavior can vary by library version. Treat this as a
        # starting point to debug against the real board, not a known-good path.
        if not PLUTO_AVAILABLE:
            return False
        try:
            self.sdr = adi.Pluto(uri=config.PLUTO_URI)

            self.sample_rate = config.FMCW_SAMPLE_RATE_HZ
            self.sdr.sample_rate = int(self.sample_rate)
            self.sdr.tx_rf_bandwidth = int(config.FMCW_CHIRP_BANDWIDTH_HZ)
            self.sdr.rx_rf_bandwidth = int(config.FMCW_CHIRP_BANDWIDTH_HZ)
            self.sdr.tx_lo = int(config.FMCW_TX_INJECT_HZ)
            self.sdr.rx_lo = int(config.FMCW_TX_INJECT_HZ)

            self._tx_chirp, self._chirp_rate = build_fmcw_chirp(
                config.FMCW_CHIRP_BANDWIDTH_HZ,
                config.FMCW_CHIRP_DURATION_S,
                self.sample_rate
            )

            # separate, much shorter chirp used only for Doppler/rotation
            # bursts (see get_range_doppler_profile) -- deliberately
            # different tradeoff than the main ranging chirp: short
            # enough to give a usable unambiguous velocity window, at
            # the cost of a much shorter usable range. Not transmitted
            # continuously -- swapped in temporarily per burst, same
            # pattern as the Morse ID buffer swap.
            self._tx_chirp_doppler, self._chirp_rate_doppler = build_fmcw_chirp(
                config.DOPPLER_CHIRP_BANDWIDTH_HZ,
                config.DOPPLER_CHIRP_DURATION_S,
                self.sample_rate
            )

            # scale unit-amplitude IQ to the board's expected sample range
            # and start the chirp transmitting continuously in a loop --
            # this replaces pulse-then-listen entirely, TX just runs the
            # whole time the radar is operating
            tx_samples = (self._tx_chirp * 2**14).astype(np.complex64)
            self.sdr.tx_cyclic_buffer = True
            self.sdr.tx(tx_samples)

            self.sdr.rx_buffer_size = len(self._tx_chirp)

            self.connected = True
            self.backend = "pluto"
            print("[SDR] Pluto/AD9363 connected, FMCW chirp transmitting continuously.")
            return True
        except Exception as e:
            print(f"[SDR] Pluto connection failed: {e}")
            self.sdr = None
            return False

    def _connect_hackrf(self):
        """
        HackRF is receive-only here -- no TX stream, no pulse buffer,
        nothing that keys the transmitter. See config.py's SDR section
        for why: it's genuinely half-duplex, and the Morse-callsign-as-
        pulse idea that would have made pulsed transmission possibly
        legal turned out to be structurally impossible to reconcile
        with 20 WPM's minimum dit length vs. real target round-trip
        times. Kept around as an auxiliary receiver/signal monitor --
        see get_signal_power() -- with zero transmit code path, so
        there's zero legal exposure running it.
        """
        if not HACKRF_AVAILABLE:
            return False
        try:
            results = SoapySDR.Device.enumerate("driver=hackrf")
            if not results:
                return False

            self.sample_rate = 2e6
            self.sdr = SoapySDR.Device({"driver": "hackrf"})
            self.sdr.setSampleRate(SOAPY_SDR_RX, 0, self.sample_rate)
            self.sdr.setFrequency(SOAPY_SDR_RX, 0, config.RX_FREQUENCY)
            self.sdr.setGain(SOAPY_SDR_RX, 0, config.RX_GAIN)

            self.rx_stream = self.sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)

            self.connected = True
            self.backend = "hackrf"
            print("[SDR] HackRF connected in receive-only mode (no TX capability).")
            return True
        except Exception as e:
            print(f"[SDR] HackRF initialization failure: {e}")
            return False

    def close(self):
        """
        Tears down whichever backend is active. Previously nothing
        called into the SDR on shutdown at all -- streams (and, on
        Pluto, the continuously-transmitting cyclic TX buffer) were
        just abandoned when the process exited.
        """
        if not self.connected:
            return
        try:
            if self.backend == "hackrf":
                if self.rx_stream is not None:
                    self.sdr.closeStream(self.rx_stream)
            elif self.backend == "pluto":
                # stop the cyclic TX buffer before dropping the handle so
                # the board isn't left radiating after the process exits
                try:
                    self.sdr.tx_destroy_buffer()
                except AttributeError:
                    pass
            print(f"[SDR] {self.backend} stream(s) closed cleanly.")
        except Exception as e:
            print(f"[SDR] Error while closing {self.backend} stream(s): {e}")
        finally:
            self.connected = False
            self.tx_stream = None
            self.rx_stream = None
            self.sdr = None

    def transmit_morse_id(self, callsign, wpm=18):
        """
        Keys the carrier on/off to CW-transmit the station call sign,
        required by 47 CFR 97.119 at least every 10 min while operating.
        No-op in simulation mode -- just logs what would have gone out.

        HackRF has no TX code path at all in this project (see
        _connect_hackrf's docstring), so there's nothing to ID for that
        backend -- the identification requirement only applies while
        transmitting, and this project never transmits from HackRF.
        """
        timing = morse_timing_ms(callsign, wpm)
        if not timing:
            return

        if not self.connected:
            print(f"[SDR-SIM] Would transmit station ID: {callsign} ({wpm} WPM)")
            return

        if self.backend == "pluto":
            self._transmit_morse_id_pluto(timing, callsign)
        # no hackrf branch -- nothing to ID, it never transmits

    def _transmit_morse_id_pluto(self, timing, callsign):
        # UNVERIFIED AGAINST REAL HARDWARE. Stops the continuous chirp
        # buffer, keys a plain carrier on/off for the ID, then restarts
        # the chirp. The dish briefly stops ranging during the ID --
        # a few seconds every 10 minutes, an acceptable tradeoff for
        # staying legal.
        try:
            self.sdr.tx_destroy_buffer()
            for key_on_ms, key_off_ms in timing:
                on_samples = int(self.sample_rate * (key_on_ms / 1000.0))
                carrier = (np.ones(on_samples, dtype=np.complex64) * 2**14).astype(np.complex64)
                self.sdr.tx_cyclic_buffer = False
                self.sdr.tx(carrier)
                time.sleep(key_off_ms / 1000.0)

            # resume continuous chirp transmission
            tx_samples = (self._tx_chirp * 2**14).astype(np.complex64)
            self.sdr.tx_cyclic_buffer = True
            self.sdr.tx(tx_samples)
            print(f"[SDR] Station ID transmitted: {callsign}")
        except Exception as e:
            print(f"[SDR] Station ID transmission failed: {e}")

    def get_range_profile(self, azimuth=0.0):
        # Simulation Fallback Matrix
        if not self.connected:
            self._advance_sim_cells()
            ranges = []
            for i in range(config.MAX_RANGE_KM):
                r_km = float(i)
                strength = np.random.random() * 0.04   # background clear-air noise

                for c in self._sim_cells:
                    bearing = math.degrees(math.atan2(c["x"], c["y"])) % 360
                    dist_km = math.hypot(c["x"], c["y"])

                    ang_diff = abs(((azimuth - bearing + 180) % 360) - 180)
                    angular_radius_deg = max(3.0, math.degrees(math.atan2(c["radius_km"], max(dist_km, 0.3))))
                    if ang_diff > angular_radius_deg * 1.4:
                        continue  # this cell isn't in the beam at this azimuth

                    range_diff = abs(r_km - dist_km)
                    if range_diff > c["radius_km"] * 1.3:
                        continue  # this cell isn't at this range bin

                    coverage = 1 - (ang_diff / (angular_radius_deg * 1.4))
                    falloff = max(0.0, 1 - range_diff / (c["radius_km"] * 1.3))
                    contribution = c["core_strength"] * falloff * (0.6 + 0.4 * coverage)
                    strength = max(strength, contribution * (0.85 + np.random.random() * 0.3))

                ranges.append((r_km, min(1.0, strength)))
            return ranges

        if self.backend == "pluto":
            return self._get_range_profile_pluto()
        # HackRF has no ranging capability at all here -- ranging needs a
        # known TX timing reference (a self-transmitted pulse or chirp)
        # to compute delay from, and HackRF never transmits in this
        # project. Returning [] rather than fabricating range data from
        # an untimed listen window, and rather than silently falling
        # back to fake simulated storms while the UI still says a real
        # SDR is connected -- both would be actively misleading about
        # what a receive-only radio can and can't do. Use
        # get_signal_power() for what HackRF is actually good for here.
        return []

    def _get_range_profile_pluto(self):
        # UNVERIFIED AGAINST REAL HARDWARE -- confirm sdr.rx() actually
        # returns rx_buffer_size samples synced reasonably to the TX
        # chirp cycle on your real board before trusting this output.
        try:
            rx_samples = self.sdr.rx()
            rx_samples = np.asarray(rx_samples, dtype=np.complex64) / 2**14  # undo TX-side scaling

            ranges_km, strength = dechirp_range_profile(
                self._tx_chirp, rx_samples, self._chirp_rate,
                self.sample_rate, config.MAX_RANGE_KM, config.MIN_RANGE_KM
            )

            # normalize strength to roughly 0-1 like the other backends,
            # scale factor is a guess -- tune once real return levels are known
            norm_strength = np.clip(strength / (np.max(strength) + 1e-9), 0, 1)
            return list(zip(ranges_km.tolist(), norm_strength.tolist()))
        except Exception as e:
            print(f"[SDR] Pluto capture failed: {e}")
            return []

    def _simulate_range_doppler(self, azimuth):
        """
        Simulation-mode counterpart to get_range_doppler_profile(), so
        rotation detection is actually demoable without real hardware --
        same principle as the rest of this class falling back to
        simulated storm cells. Only the sim cell(s) with "rotating":
        True (see _make_sim_cells) produce a couplet: azimuths on one
        side of the cell's center bearing simulate approaching motion,
        the other side simulates receding, so as the (real or
        simulated) sweep passes through it, check_rotation() in
        radar_scanner.py picks up the same opposite-sign swing it
        would from a real rotating column. Every other range bin
        reports nan (no data), same convention as the real capture.
        """
        ranges_km = np.arange(config.MIN_RANGE_KM, config.DOPPLER_MAX_RANGE_KM, 0.5)
        strength = np.zeros_like(ranges_km)
        velocity_mps = np.full_like(ranges_km, np.nan)

        for c in self._sim_cells:
            if not c.get("rotating"):
                continue

            bearing = math.degrees(math.atan2(c["x"], c["y"])) % 360
            dist_km = math.hypot(c["x"], c["y"])
            if dist_km > config.DOPPLER_MAX_RANGE_KM:
                continue  # rotating cell is currently outside Doppler-mode's shorter range

            az_offset = ((azimuth - bearing + 180) % 360) - 180   # signed, -180..180
            angular_radius_deg = max(2.0, math.degrees(math.atan2(c["rotation_radius_km"], max(dist_km, 0.3))))
            if abs(az_offset) > angular_radius_deg:
                continue  # this azimuth isn't within the simulated rotation core

            in_range = np.abs(ranges_km - dist_km) <= c["rotation_radius_km"]
            sign = 1.0 if az_offset > 0 else -1.0
            velocity_mps[in_range] = sign * c["tangential_velocity_mps"]
            strength[in_range] = c["core_strength"]

        return ranges_km, strength, velocity_mps

    def get_range_doppler_profile(self, azimuth=0.0):
        """
        Rotation/velocity detection burst -- Pluto only, opt-in via
        config.DOPPLER_ENABLED. Temporarily swaps the continuous
        ranging chirp out for config.FMCW_CHIRPS_PER_BURST back-to-back
        repeats of the shorter Doppler chirp, captures the whole burst
        in one rx(), runs range-Doppler processing, then swaps the
        ranging chirp back in. The dish briefly stops normal ranging
        during this -- same tradeoff as the Morse ID, a short pause in
        exchange for the burst.

        UNVERIFIED AGAINST REAL HARDWARE, same caveats as
        _get_range_profile_pluto -- this needs bench validation with a
        real target of known velocity before you trust the sign or
        magnitude of anything it reports.

        `azimuth` is only used by the simulation fallback below (real
        hardware doesn't need it -- the dish is physically pointed
        there already when the capture happens).

        Returns (ranges_km, strength, velocity_mps) as three same-
        length arrays -- velocity_mps is np.nan wherever there's no
        real return (see dechirp_range_doppler's docstring). Returns
        three empty arrays if this isn't the Pluto backend and
        simulation isn't active.
        """
        if not self.connected:
            return self._simulate_range_doppler(azimuth)
        if self.backend != "pluto":
            return np.array([]), np.array([]), np.array([])
        try:
            self.sdr.tx_destroy_buffer()

            burst_chirp = np.tile(self._tx_chirp_doppler, config.FMCW_CHIRPS_PER_BURST)
            tx_samples = (burst_chirp * 2**14).astype(np.complex64)
            self.sdr.tx_cyclic_buffer = False
            self.sdr.tx(tx_samples)

            prev_buffer_size = self.sdr.rx_buffer_size
            self.sdr.rx_buffer_size = len(burst_chirp)
            rx_samples = self.sdr.rx()
            self.sdr.rx_buffer_size = prev_buffer_size

            rx_samples = np.asarray(rx_samples, dtype=np.complex64) / 2**14

            ranges_km, strength, velocity_mps = dechirp_range_doppler(
                self._tx_chirp_doppler, rx_samples, self._chirp_rate_doppler,
                self.sample_rate, config.DOPPLER_MAX_RANGE_KM, config.MIN_RANGE_KM,
                config.RADAR_WAVELENGTH_M
            )

            # resume continuous ranging chirp
            tx_samples = (self._tx_chirp * 2**14).astype(np.complex64)
            self.sdr.tx_cyclic_buffer = True
            self.sdr.tx(tx_samples)

            return ranges_km, strength, velocity_mps
        except Exception as e:
            print(f"[SDR] Doppler burst capture failed: {e}")
            try:
                tx_samples = (self._tx_chirp * 2**14).astype(np.complex64)
                self.sdr.tx_cyclic_buffer = True
                self.sdr.tx(tx_samples)
            except Exception:
                pass
            return np.array([]), np.array([]), np.array([])

    def get_signal_power(self, capture_ms=10.0):
        """
        What HackRF is actually for in this project: a plain receive-
        power reading over the RX_FREQUENCY band, no timing/ranging
        implied. Useful for confirming the LNB signal chain is live
        (something's actually reaching the SDR), general spectrum
        monitoring, or as a diagnostic receiver alongside a separately-
        transmitting Pluto -- not for producing a range profile.
        Returns None if HackRF isn't the connected backend.
        """
        if self.backend != "hackrf" or not self.connected:
            return None
        try:
            num_samples = int(self.sample_rate * (capture_ms / 1000.0))
            self.sdr.activateStream(self.rx_stream)
            buffer = np.zeros(num_samples, dtype=np.complex64)
            sr = self.sdr.readStream(self.rx_stream, [buffer], num_samples, timeoutUs=1_000_000)
            self.sdr.deactivateStream(self.rx_stream)

            if sr.ret <= 0:
                return 0.0
            return float(np.mean(np.abs(buffer[:sr.ret]) ** 2))
        except Exception as e:
            print(f"[SDR] HackRF signal capture failed: {e}")
            return None