#!/usr/bin/env python3
"""Offline self-test for the pure-Python NEXRAD decoder."""
import struct
import nexrad_scanner as n

def make(az, ref_values, vel_values):
    hdr = struct.pack('>4sIHHfBxHBBBBfBBH', b'KIND', 12345, 100, 1, az, 0, 0, 1, 0, 1, 0, 0.5, 0, 0, 5)
    ref = struct.pack('>4sIHHHHhBBff', b'DREF', 0, len(ref_values), 1000, 250, 0, 0, 0, 8, 2.0, 66.0) + bytes(ref_values)
    vel = struct.pack('>4sIHHHHhBBff', b'DVEL', 0, len(vel_values), 1000, 250, 0, 0, 0, 8, 1.0, 129.0) + bytes(vel_values)
    vp = 112 + len(ref)
    if vp & 1:
        vp += 1
    ptrs = [112, 0, 0, vp, 0]
    body = hdr + struct.pack('>5I', *ptrs) + bytes(112 - len(hdr) - 20) + ref
    body += bytes(vp - len(body)) + vel
    if (16 + len(body)) & 1:
        body += b'\0'
    mh = struct.pack('>HBBHHIHH', (16 + len(body)) // 2, 0, 31, 1, 100, 12345, 1, 1)
    return b'\0' * 12 + mh + body

raw = make(90, [66, 80, 100, 120], [119, 120, 140, 160]) + make(91, [66, 80, 100, 120], [140, 140, 120, 110])
radials = n.decode_level2(raw, 30)
assert len(radials) == 2
returns, velocity, spectrum, dual, _, sweep = n._build_products(radials, 30)
assert returns and velocity
rotation = n._rotation_alert(sweep, 15)
assert rotation and 1 <= rotation['confidence'] <= 10
print('NEXRAD decoder self-test: PASS')
print('  radials:', len(radials))
print('  reflectivity returns:', len(returns))
print('  velocity gates:', len(velocity))
print('  rotation confidence:', rotation['confidence'])
