#!/usr/bin/env python3
"""
Pure-Python NEXRAD Level-II backend for Small Portable Weather Radar.

Goals:
  * no Py-ART / NumPy / SciPy dependency
  * work on CPython/Linux and Termux/Android
  * decode Message 31 (and legacy Message 1 when encountered)
  * expose reflectivity, velocity, spectrum width and common dual-pol moments
  * feed the existing Flask/PPI state shape
  * derive simple velocity-couplet/rotation and storm-motion alerts

This is a deliberately lightweight decoder, not a replacement for a full
meteorological library. The raw Level-II fields are decoded using the NWS
WSR-88D ICD definitions and then reduced to the project's compact display
representation.
"""
from __future__ import annotations

import argparse
import bz2
import gzip
import math
import multiprocessing as mp
import queue as _queue
import re
import struct
import threading
import time
import urllib.request
import urllib.parse
import zlib
from datetime import datetime, timezone, timedelta
from statistics import median

import config
try:
    from gps import USBGPSInterface
except ImportError:
    USBGPSInterface = None

TGFTP_ROOT = "https://tgftp.nws.noaa.gov/data/radar/nexrad_level2"
AWS_ROOT = "https://unidata-nexrad-level2.s3.amazonaws.com"

RADAR_LOCATION = {
    "KIND": (39.7079, -86.2804, 241.0),
    "KLOT": (41.6044, -88.0847, 205.0),
    "KIWX": (41.3588, -85.7000, 293.0),
    "KILX": (40.1500, -89.3367, 177.0),
}

CTM_HEADER_SIZE = 12
AR2_BLOCKSIZE = 2432


def _http(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "PortableWeatherRadar-NEXRAD/1.1"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _http_text(url: str, timeout: int = 20) -> str:
    return _http(url, timeout).decode("utf-8", errors="replace")


def _parse_listing(text: str, site: str) -> list[str]:
    vals = re.findall(r'href=["\']?([^"\' >]+)', text, re.I)
    if not vals:
        vals = re.findall(r'\b[A-Z0-9]{4}\d{8}_\d{6}(?:_V\d+)?(?:\.gz|\.bz2)?\b', text)
    out = []
    for v in vals:
        v = v.split("/")[-1]
        if site in v.upper() and re.search(r"\d{8}_\d{6}", v) and v not in out:
            out.append(v)
    return out


def _s3_listing(prefix: str, timeout: int = 20) -> list[str]:
    url = AWS_ROOT + "/?list-type=2&prefix=" + urllib.parse.quote(prefix)
    text = _http_text(url, timeout)
    return re.findall(r"<Key>([^<]+)</Key>", text)


def newest_level2(site: str, timeout: int = 20) -> tuple[str, str]:
    site = site.upper()
    now = datetime.now(timezone.utc)
    # Prefer AWS because it is the current public Level-II archive; retain
    # TGFTP as a fallback for older installations.
    for day in (now, now - timedelta(days=1)):
        ymd = day.strftime("%Y/%m/%d")
        try:
            keys = _s3_listing(f"{ymd}/{site}/", timeout)
            if keys:
                key = sorted(keys)[-1]
                return key.rsplit("/", 1)[-1], f"{AWS_ROOT}/{key}"
        except Exception:
            pass
        try:
            base = f"{TGFTP_ROOT}/{site}/{ymd}/"
            names = _parse_listing(_http_text(base, timeout), site)
            if names:
                name = sorted(names)[-1]
                return name, base + name
        except Exception:
            pass
    raise RuntimeError(f"No NEXRAD Level-II files found for {site}")


def _gunzip_if_needed(data: bytes) -> bytes:
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def _bzip_blocks(data: bytes) -> bytes:
    """Decode Archive-II block-bzip2 stream: [4-byte length][BZh...]."""
    out = bytearray()
    off = 0
    while off + 4 <= len(data):
        n = int.from_bytes(data[off:off + 4], "big", signed=True)
        off += 4
        n = abs(n)
        if n == 0 or off + n > len(data):
            break
        block = data[off:off + n]
        if not block.startswith(b"BZh"):
            if not out:
                raise ValueError("not a block-bzip2 stream")
            break
        out.extend(bz2.decompress(block))
        off += n
    if not out:
        raise ValueError("empty block-bzip2 stream")
    return bytes(out)


def _decode_container(data: bytes) -> bytes:
    """Normalize common NEXRAD Level-II archive representations."""
    data = _gunzip_if_needed(data)

    # A volume header is 24 bytes and begins with ARCHIVE2/AR2V....
    if data.startswith((b"ARCHIVE2", b"AR2V")) and len(data) > 28:
        header = data[:24]
        rest = data[24:]
        try:
            return header + _bzip_blocks(rest)
        except ValueError:
            try:
                return header + bz2.decompress(rest)
            except Exception:
                return data

    if data.startswith(b"BZh"):
        return bz2.decompress(data)

    # Real-time/archive chunks can omit the volume header.
    try:
        if len(data) >= 7 and data[4:7] == b"BZh":
            return _bzip_blocks(data)
    except ValueError:
        pass

    # Some archives are already uncompressed message streams.
    return data


def _unpack_msg_header(buf: bytes, off: int):
    if off + 28 > len(buf):
        return None
    # CTM 12 bytes + 16-byte message header.
    base = off + CTM_HEADER_SIZE
    size_hw, channel, msg_type, seq, date, time_ms, num_seg, seg_num = struct.unpack_from(">HBBHHIHH", buf, base)
    return {
        "size_hw": size_hw,
        "msg_type": msg_type,
        "seq": seq,
        "date": date,
        "time_ms": time_ms,
        "num_segments": num_seg,
        "segment_num": seg_num,
        "msg_start": base + 16,
        "packet_start": off,
    }


def _msg31_header(buf: bytes, start: int):
    if start + 68 > len(buf):
        return None
    # 32-byte data header followed by up to 10 four-byte pointers.
    vals = struct.unpack_from(">4sI H H f B x H B B B B f B B H", buf, start)
    return {
        "stid": vals[0].decode("ascii", "replace").strip("\x00 "),
        "time_ms": vals[1],
        "date": vals[2],
        "az_num": vals[3],
        "az_angle": vals[4],
        "compression": vals[5],
        "rad_length": vals[6],
        "az_spacing": 0.5 if vals[7] == 1 else (1.0 if vals[7] == 2 else 0.0),
        "rad_status": vals[8],
        "el_num": vals[9],
        "sector_num": vals[10],
        "el_angle": vals[11],
        "spot_blanking": vals[12],
        "az_index_mode": vals[13] * 0.01,
        "num_blocks": vals[14],
        "pointers": [],
    }


def _decode_data_block(buf: bytes, msg_start: int, ptr: int):
    pos = msg_start + ptr
    if pos < 0 or pos + 28 > len(buf):
        return None
    block_type = chr(buf[pos])
    name = buf[pos + 1:pos + 4].decode("ascii", "replace").strip()
    if block_type != "D":
        return None
    reserved, gates, first_m, width_m, tover, snr, flags, data_size, scale, offset = struct.unpack_from(
        ">IHHHHhBBff", buf, pos + 4
    )
    if gates <= 0 or gates > 1840 or data_size not in (8, 16):
        return None
    data_pos = pos + 28
    width = data_size // 8
    end = data_pos + gates * width
    if end > len(buf):
        return None
    if data_size == 8:
        raw = list(buf[data_pos:end])
    else:
        raw = list(struct.unpack_from(f">{gates}H", buf, data_pos))
    vals = []
    for v in raw:
        if v == 0 or v == 1:
            vals.append(None)
        else:
            vals.append((v - offset) / scale if scale else None)
    return {
        "name": name,
        "gates": gates,
        "first_gate_km": first_m / 1000.0,
        "gate_width_km": width_m / 1000.0,
        "snr_db": snr / 10.0,
        "data_size": data_size,
        "values": vals,
    }


def _msg31_vcp(buf, pointers):
    # WSR-88D ICD Table XVII-E: the VCP number is at RVOL bytes 40–41.
    blocks_start = 32 + 4 * len(pointers)
    for ptr in pointers:
        if ptr < blocks_start or ptr + 42 > len(buf) or buf[ptr:ptr + 4] != b"RVOL":
            continue
        size = struct.unpack_from(">H", buf, ptr + 4)[0]
        if size < 42 or ptr + size > len(buf):
            continue
        vcp = struct.unpack_from(">H", buf, ptr + 40)[0]
        if 1 <= vcp <= 767:
            return vcp
    return None


def _decompress_msg31(buf: bytes, h: dict, msg_end: int) -> bytes:
    """Return a normalized uncompressed Message-31 payload."""
    if h["compression"] == 0:
        return buf[h["msg_start"]:msg_end]
    # Data Header Block is 32 bytes and is not compressed. Everything after it
    # is the compressed payload, per the NWS ICD.
    prefix = buf[h["msg_start"]:h["msg_start"] + 32]
    comp = buf[h["msg_start"] + 32:msg_end]
    if h["compression"] == 1:
        body = bz2.decompress(comp)
    elif h["compression"] == 2:
        body = zlib.decompress(comp)
    else:
        raise ValueError(f"unsupported Message 31 compression code {h['compression']}")
    return prefix + body


def decode_level2(raw: bytes, max_range_km: float = 230.0):
    """Decode Message 31/1 radials into compact Python dictionaries."""
    buf = _decode_container(raw)
    # If the volume header survived decompression, strip it before message scan.
    off = 24 if buf.startswith((b"ARCHIVE2", b"AR2V")) else 0

    radials = []
    legacy = []
    while off + 28 <= len(buf):
        hdr = _unpack_msg_header(buf, off)
        if not hdr:
            break
        size_hw = hdr["size_hw"]
        msg_type = hdr["msg_type"]
        if not size_hw:
            off += AR2_BLOCKSIZE
            continue
        if msg_type in (29, 31):
            msg_bytes = CTM_HEADER_SIZE + 2 * size_hw
        else:
            msg_bytes = AR2_BLOCKSIZE
        msg_end = min(len(buf), off + msg_bytes)
        try:
            if msg_type == 31:
                h = _msg31_header(buf, hdr["msg_start"])
                if h:
                    h["msg_start"] = hdr["msg_start"]
                    # Pointer table length is determined by block count.
                    p0 = hdr["msg_start"] + 32
                    h["pointers"] = list(struct.unpack_from(f">{min(h['num_blocks'], 10)}I", buf, p0))
                    normalized = _decompress_msg31(buf, h, msg_end)
                    # Rebase pointer parsing against normalized payload.
                    nh = dict(h)
                    nh["msg_start"] = 0
                    nh["pointers"] = h["pointers"]
                    moments = {}
                    for ptr in h["pointers"][:h["num_blocks"]]:
                        if ptr:
                            db = _decode_data_block(normalized, 0, ptr)
                            if db:
                                moments[db["name"]] = db
                    if moments:
                        h["vcp"] = _msg31_vcp(normalized, h["pointers"])
                        radials.append({"header": h, "moments": moments})
            elif msg_type == 1:
                m = _decode_message1(buf, hdr["msg_start"], msg_end)
                if m:
                    legacy.append(m)
        except (ValueError, struct.error, IndexError, EOFError, zlib.error, OSError):
            # Skip malformed individual messages; a single bad radial should
            # not discard the entire volume.
            pass
        off += msg_bytes

    if not radials and legacy:
        radials = legacy
    return radials


def _decode_message1(buf: bytes, start: int, end: int):
    if start + 96 > end:
        return None
    try:
        vals = struct.unpack_from(">IHHHHHHhhHHHHHHHfHHHHH14xHHHHHHHHHHHHHH32x", buf, start)
    except struct.error:
        return None
    # The legacy parser is only a compatibility path. Decode REF/VEL/SW using
    # documented offsets and one-byte moment data.
    time_ms, date, unamb, az_raw, az_num, status, el_raw, el_num = vals[:8]
    surv_first = vals[8] / 1000.0
    dop_first = vals[9] / 1000.0
    surv_width = vals[10] / 1000.0
    dop_width = vals[11] / 1000.0
    surv_n = vals[12]
    dop_n = vals[13]
    ref_ptr, vel_ptr, sw_ptr = vals[16:19]
    az = az_raw * 360.0 / 65536.0
    el = el_raw * 360.0 / 65536.0
    moments = {}
    for name, ptr, n, first, width, scale, offset in (
        ("REF", ref_ptr, surv_n, surv_first, surv_width, 2.0, 66.0),
        ("VEL", vel_ptr, dop_n, dop_first, dop_width, 1.0, 129.0),
        ("SW", sw_ptr, dop_n, dop_first, dop_width, 2.0, 129.0),
    ):
        if ptr and n and start + ptr + n <= end:
            rawv = buf[start + ptr:start + ptr + n]
            values = [None if v < 2 else (v - offset) / scale for v in rawv]
            moments[name] = {
                "name": name, "gates": n,
                "first_gate_km": first, "gate_width_km": width,
                "values": values, "data_size": 8, "snr_db": None,
            }
    # WSR-88D ICD Table III: the VCP number is at Message 1 data bytes 44–45.
    vcp = struct.unpack_from(">H", buf, start + 44)[0]
    return {"header": {"az_angle": az, "el_angle": el, "el_num": el_num, "rad_status": status,
                       "date": date, "time_ms": time_ms, "vcp": vcp if 1 <= vcp <= 767 else None},
            "moments": moments}


def _strength_from_dbz(dbz):
    if dbz is None or not math.isfinite(dbz):
        return 0.0
    # 0..80 dBZ maps cleanly to the existing project's 0..1 strength scale.
    return max(0.0, min(1.0, dbz / 80.0))


def _sweep_scan(sweep, *moments):
    """Report the first beam collection time and median measured tilt."""
    headers = [radial["header"] for radial in sweep if any(name in radial["moments"] for name in moments)]
    start = min(((h["date"], h["time_ms"]) for h in headers
                 if h.get("date", 0) >= 1 and 0 <= h.get("time_ms", -1) < 86400000), default=None)
    start_utc = None
    if start is not None:
        day, time_ms = start
        # Radar day 1 is January 1, 1970. Time is milliseconds since UTC midnight.
        start_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=day - 1, milliseconds=time_ms)
    angles = [h["el_angle"] for h in headers if math.isfinite(h.get("el_angle", math.nan))]
    # Legacy Message 1 can represent negative elevations as angles above 180°.
    tilt = median([angle - 360 if angle > 180 else angle for angle in angles]) if angles else None
    return {"time_utc": start_utc.isoformat() if start_utc else None,
            "tilt_deg": round(tilt, 2) if tilt is not None else None}


def _build_products(radials, max_range_km, *, sweep_scans=None):
    if not radials:
        return [], [], [], [], None, None
    # Prefer the lowest elevation cut for the main PPI. This mirrors what a
    # chase-oriented display normally wants for a near-surface overview.
    cuts = {}
    for r in radials:
        eln = r["header"].get("el_num", 1)
        cuts.setdefault(eln, []).append(r)
    chosen_num = min(cuts)
    sweep = sorted(cuts[chosen_num], key=lambda r: r["header"].get("az_angle", 0.0))
    if not sweep:
        return [], [], [], [], None, None

    returns = []
    velocity = []
    spectrum = []
    dual = []
    max_dbz = -999.0

    for r in sweep:
        h = r["header"]
        az = float(h.get("az_angle", 0.0)) % 360.0
        ref = r["moments"].get("REF") or r["moments"].get("REFH")
        vel = r["moments"].get("VEL")
        sw = r["moments"].get("SW")
        if ref:
            for i, dbz in enumerate(ref["values"]):
                if dbz is None:
                    continue
                rng = ref["first_gate_km"] + i * ref["gate_width_km"]
                if rng > max_range_km:
                    break
                max_dbz = max(max_dbz, dbz)
                strength = _strength_from_dbz(dbz)
                if strength >= config.SIGNAL_THRESHOLD:
                    returns.append([round(az, 2), round(rng, 3), round(strength, 3)])

        if vel:
            vals = []
            for i, v in enumerate(vel["values"]):
                if v is None:
                    continue
                rng = vel["first_gate_km"] + i * vel["gate_width_km"]
                if rng > max_range_km:
                    break
                vals.append({"az": round(az, 2), "range": round(rng, 3), "velocity_mps": round(v, 2)})
            velocity.extend(vals)

        if sw:
            for i, v in enumerate(sw["values"]):
                if v is None:
                    continue
                rng = sw["first_gate_km"] + i * sw["gate_width_km"]
                if rng > max_range_km:
                    break
                spectrum.append({"az": round(az, 2), "range": round(rng, 3), "width_mps": round(v, 2)})

        for key in ("ZDR", "RHO", "PHI"):
            db = r["moments"].get(key)
            if db:
                for i, v in enumerate(db["values"]):
                    if v is None:
                        continue
                    rng = db["first_gate_km"] + i * db["gate_width_km"]
                    if rng > max_range_km:
                        break
                    dual.append({"type": key, "az": round(az, 2), "range": round(rng, 3), "value": round(v, 3)})

    if sweep_scans is not None:
        sweep_scans.update(
            reflectivity=_sweep_scan(sweep, "REF", "REFH"),
            velocity=_sweep_scan(sweep, "VEL"),
            spectrum_width=_sweep_scan(sweep, "SW"),
        )
    return returns, velocity, spectrum, dual, chosen_num, sweep


def _rotation_alert(sweep, threshold):
    """Find the strongest adjacent-radial opposite-sign velocity couplet."""
    best = None
    ordered = sorted(sweep, key=lambda r: r["header"].get("az_angle", 0.0))
    for a, b in zip(ordered, ordered[1:]):
        va = a["moments"].get("VEL")
        vb = b["moments"].get("VEL")
        ra = a["moments"].get("REF")
        rb = b["moments"].get("REF")
        if not va or not vb:
            continue
        n = min(len(va["values"]), len(vb["values"]))
        for i in range(n):
            x, y = va["values"][i], vb["values"][i]
            if x is None or y is None or (x > 0) == (y > 0):
                continue
            shear = abs(y - x)
            if shear < threshold:
                continue
            # Require precipitation/echo support in the same neighborhood.
            dbz = None
            if ra and rb and i < len(ra["values"]) and i < len(rb["values"]):
                vals = [ra["values"][i], rb["values"][i]]
                vals = [v for v in vals if v is not None]
                if vals:
                    dbz = sum(vals) / len(vals)
            if dbz is not None and dbz < 20:
                continue
            rng = va["first_gate_km"] + i * va["gate_width_km"]
            if best is None or shear > best["shear"]:
                best = {
                    "type": "ROTATION",
                    "msg": f"Velocity couplet: {x:+.0f}/{y:+.0f} m/s -- possible rotation",
                    "range": f"{rng:.1f} km",
                    "az": f"{b['header'].get('az_angle', 0.0):.0f}°",
                    "rotation_sense": "cw" if x < 0 else "ccw",
                    "shear": shear,
                    "velocity_pair": [round(x, 1), round(y, 1)],
                }
    if best:
        # 1..10 quick-glance confidence, intentionally conservative.
        best["confidence"] = max(1, min(10, int(round(best["shear"] / 6.0))))
        best.pop("shear", None)
    return best


_COMPASS_16 = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]


def _compute_storm_track(returns, history):
    """Same math as before, but operating on a plain local history list
    instead of an instance attribute, so it can run inside the worker
    process. Returns None when there isn't enough new data yet."""
    strong = [r for r in returns if r[2] >= 0.5]
    if len(strong) < 5:
        return None
    az = sum(r[0] for r in strong) / len(strong)
    rng = sum(r[1] for r in strong) / len(strong)
    history.append((time.time(), az, rng))
    del history[:-6]
    if len(history) < 2:
        return None
    t0, a0, r0 = history[0]
    t1, a1, r1 = history[-1]
    dt = t1 - t0
    if dt < 30:
        return None

    def xy(a, r):
        th = math.radians(a)
        return r * math.sin(th), r * math.cos(th)

    x0, y0 = xy(a0, r0)
    x1, y1 = xy(a1, r1)
    speed = math.hypot(x1 - x0, y1 - y0) / dt * 3600
    heading = (math.degrees(math.atan2(x1 - x0, y1 - y0)) + 360) % 360
    return {
        "heading_deg": round(heading, 1),
        "compass": _COMPASS_16[int((heading + 11.25) // 22.5) % 16],
        "speed_kmh": round(speed, 1),
        "speed_mph": round(speed * 0.621371, 1),
        "projection": [],
    }


def _nexrad_worker_loop(site, poll_seconds, max_range_km, out_queue, stop_event):
    """Runs in its own OS process (via multiprocessing), not a thread.

    This is where ALL the CPU-heavy work lives: HTTP fetch, gzip/bz2
    decompression, and the pure-Python struct.unpack radial decode. It
    has its own separate Python interpreter and GIL, so no matter how
    long a volume takes to decode, it can never block the web server's
    request-handling threads in the main process -- they're not even in
    the same process. Only the small, already-reduced result dict
    crosses the process boundary via the queue.
    """
    last_file = None
    history = []
    while not stop_event.is_set():
        try:
            name, url = newest_level2(site)
            if name == last_file:
                out_queue.put({"type": "waiting", "volume_file": name})
            else:
                raw = _http(url)
                radials = decode_level2(raw, max_range_km)
                sweep_scans = {}
                returns, velocity, spectrum, dual, el_num, sweep = _build_products(
                    radials, max_range_km, sweep_scans=sweep_scans)
                if not sweep:
                    raise RuntimeError("NEXRAD volume contained no decodable Message 31/1 radial sweep")

                last_file = name
                max_dbz = round(max(r[2] for r in returns) * 80.0, 1) if returns else None
                storm_track = _compute_storm_track(returns, history)

                alerts = []
                if returns:
                    closest = min(returns, key=lambda x: x[1])
                    alerts.append({"type": "INFO", "msg": "NEXRAD precipitation detected",
                                    "range": f"{closest[1]:.1f} km", "az": f"{closest[0]:.0f}°"})
                    strongest = max(returns, key=lambda x: x[2])
                    if strongest[2] >= 0.5:
                        alerts.append({"type": "CAUTION", "msg": "Strong NEXRAD echo in range",
                                        "range": f"{strongest[1]:.1f} km", "az": f"{strongest[0]:.0f}°"})
                    if strongest[2] >= 0.75:
                        alerts.append({"type": "DANGER", "msg": "Very strong NEXRAD echo",
                                        "range": f"{strongest[1]:.1f} km", "az": f"{strongest[0]:.0f}°"})
                rot = _rotation_alert(sweep, getattr(config, "DOPPLER_COUPLET_THRESHOLD_MPS", 15.0))
                if rot:
                    alerts.insert(0, rot)

                result = {
                    "type": "volume",
                    "returns": returns,
                    "velocity": velocity,
                    "spectrum_width": spectrum,
                    "dual_pol": dual,
                    "volume_file": name,
                    "radar_scan": {
                        "vcp": next((r["header"]["vcp"] for r in radials if r["header"].get("vcp")), None),
                        "products": sweep_scans,
                    },
                    "last_scan_utc": datetime.now(timezone.utc).isoformat(),
                    "volume_age_sec": 0.0,
                    "current_azimuth": sweep[-1]["header"].get("az_angle", 0.0),
                    "selected_elevation_number": el_num,
                    "selected_elevation_angle": round(sweep[0]["header"].get("el_angle", 0.0), 2),
                    "max_dbz": max_dbz,
                    "alerts": alerts,
                    "status": f"NEXRAD {site} LIVE",
                }
                if storm_track:
                    result["storm_track"] = storm_track
                out_queue.put(result)
        except Exception as exc:
            out_queue.put({"type": "error", "error": str(exc)})

        for _ in range(poll_seconds):
            if stop_event.is_set():
                break
            time.sleep(1)


class NexradScanner(threading.Thread):
    def __init__(self, site="KIND", poll_seconds=30, max_range_km=230.0):
        super().__init__(daemon=True)
        self.site = site.upper()
        self.poll_seconds = max(5, int(poll_seconds))
        self.max_range_km = float(max_range_km)
        lat, lon, alt = RADAR_LOCATION.get(self.site, (config.MANUAL_LAT, config.MANUAL_LON, config.MANUAL_ALT))
        if USBGPSInterface is not None:
            self.gps = USBGPSInterface()
            self.gps.start() if getattr(config, "MAP_CENTER_MODE", "manual").lower() == "gps" else None
        else:
            class _NoGPS:
                lat = config.MANUAL_LAT
                lon = config.MANUAL_LON
                alt = config.MANUAL_ALT
                speed_mph = 0.0
                course_deg = 0.0
                has_fix = False
                def stop(self): pass
            self.gps = _NoGPS()
        self.state = {
            "sweep_count": 0,
            "current_azimuth": 0.0,
            "returns": [],
            "velocity": [],
            "spectrum_width": [],
            "dual_pol": [],
            "alerts": [],
            # location is the observer/display center, NOT the NEXRAD site.
            "location": {"lat": config.MANUAL_LAT, "lon": config.MANUAL_LON, "alt": config.MANUAL_ALT},
            "observer_location": {"lat": config.MANUAL_LAT, "lon": config.MANUAL_LON, "alt": config.MANUAL_ALT},
            "radar_location": {"lat": lat, "lon": lon, "alt": alt},
            "map_center_mode": getattr(config, "MAP_CENTER_MODE", "manual"),
            "view_range_km": getattr(config, "NEXRAD_VIEW_RANGE_KM", 30.0),
            "system": {"sdr": False, "sdr_backend": "nexrad", "motor": False, "gps": False},
            "source": "NEXRAD",
            "radar_site": self.site,
            "status": "NEXRAD INITIALIZING",
            "scan_mode": "nexrad",
            "elevation_deg": None,
            "elevation_mode": "remote-volume",
            "az_correction": 0.0,
            "max_range_km": self.max_range_km,
            "last_scan_utc": None,
            "volume_file": None,
            "volume_age_sec": None,
            "selected_elevation_number": None,
            "selected_elevation_angle": None,
            "max_dbz": None,
            "storm_track": {"heading_deg": None, "compass": None, "speed_kmh": None, "speed_mph": None, "projection": []},
        }
        self.running = False
        self._out_queue = mp.Queue()
        self._stop_event = mp.Event()
        self._worker = None

    def _apply_worker_result(self, msg):
        kind = msg.get("type")
        if kind == "volume":
            self.state.update({k: v for k, v in msg.items() if k != "type"})
            self.state["sweep_count"] = self.state["sweep_count"] + 1
            self.state.pop("error", None)
        elif kind == "waiting":
            self.state["status"] = f"NEXRAD {self.site} WAITING FOR NEW VOLUME"
            if msg.get("volume_file"):
                self.state["volume_file"] = msg["volume_file"]
            if self.state.get("_volume_epoch"):
                self.state["volume_age_sec"] = max(0.0, time.time() - self.state["_volume_epoch"])
        elif kind == "error":
            self.state["status"] = "NEXRAD ERROR"
            self.state["error"] = msg.get("error")

    def run(self):
        self.running = True
        # The heavy fetch/decode work runs in its own OS process (separate
        # interpreter, separate GIL) so it can never starve the web
        # server's threads -- see _nexrad_worker_loop for why.
        self._worker = mp.Process(
            target=_nexrad_worker_loop,
            args=(self.site, self.poll_seconds, self.max_range_km, self._out_queue, self._stop_event),
            daemon=True,
        )
        self._worker.start()

        while self.running:
            # GPS/observer bookkeeping is cheap and I/O-bound, not CPU-bound
            # -- safe to keep in this thread.
            if getattr(config, "MAP_CENTER_MODE", "manual").lower() == "gps" and self.gps.has_fix:
                observer = {"lat": self.gps.lat, "lon": self.gps.lon, "alt": self.gps.alt}
                gps_ok = True
            else:
                observer = {"lat": config.MANUAL_LAT, "lon": config.MANUAL_LON, "alt": config.MANUAL_ALT}
                gps_ok = bool(getattr(self.gps, "has_fix", False))
            self.state["observer_location"] = observer
            self.state["location"] = dict(observer)
            self.state["system"]["gps"] = gps_ok
            self.state["speed_mph"] = float(getattr(self.gps, "speed_mph", 0.0))
            self.state["course_deg"] = float(getattr(self.gps, "course_deg", 0.0))

            # Drain whatever the worker process has produced. This is a
            # non-blocking, near-instant operation -- no decoding happens
            # here, just merging an already-finished dict into self.state.
            try:
                while True:
                    self._apply_worker_result(self._out_queue.get_nowait())
            except _queue.Empty:
                pass

            time.sleep(1)

    def stop(self):
        self.running = False
        self._stop_event.set()
        try:
            self.gps.stop()
        except Exception:
            pass
        if self._worker is not None:
            self._worker.join(timeout=3)
            if self._worker.is_alive():
                self._worker.terminate()


if __name__ == "__main__":
    import urllib.parse
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="KIND")
    ap.add_argument("--poll", type=int, default=30)
    ap.add_argument("--range", type=float, default=230.0)
    args = ap.parse_args()
    s = NexradScanner(args.site, args.poll, args.range)
    s.start()
    try:
        while True:
            time.sleep(2)
            print(s.state["status"], s.state.get("volume_file"),
                  "returns=", len(s.state["returns"]),
                  "vel=", len(s.state["velocity"]),
                  "max_dBZ=", s.state.get("max_dbz"))
    except KeyboardInterrupt:
        s.stop()
        s.join(timeout=2)
