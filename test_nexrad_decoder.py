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
returns, velocity, spectrum, dual, _, sweep, velocity_sweep = n._build_products(radials, 30)
assert returns and velocity
assert velocity_sweep == sweep
rotation = n._rotation_alert(velocity_sweep, 15)
assert rotation and 1 <= rotation['confidence'] <= 10


def make_cut(number, angle, moment_names):
    return [
        {
            "header": {**radial["header"], "el_num": number, "el_angle": angle},
            "moments": {name: radial["moments"][name] for name in moment_names},
        }
        for radial in radials
    ]


surveillance = make_cut(1, 0.527, ("REF",))
doppler = make_cut(2, 0.483, ("VEL",))
for radial in doppler:
    radial["moments"]["SW"] = {**radial["moments"]["VEL"], "values": [None, 2, 3, 4]}

split = n._build_products(surveillance + doppler, 1.5)
split_returns, split_velocity, split_spectrum, _, elevation, split_sweep, split_doppler = split
assert elevation == 1 and split_sweep == surveillance and split_doppler == doppler
assert split_returns == [gate for gate in returns if gate[1] <= 1.5]
assert split_velocity == [gate for gate in velocity if gate["range"] <= 1.5]
assert len(split_spectrum) == 4 and split_spectrum[0] == {"az": 90.0, "range": 1.25, "width_mps": 2}
assert n._rotation_alert(split_doppler, 15)

# A later low sweep must not be substituted when the adjacent cut is at a
# different tilt or when the intervening cut is missing from the volume.
higher = make_cut(2, 0.9, ("VEL",))
later = make_cut(3, 0.5, ("VEL",))
assert n._build_products(surveillance + higher + later, 30)[1] == []
assert n._build_products(surveillance + later, 30)[1] == []

preferred = n._build_products(radials + doppler, 30)
assert preferred[1] == velocity and preferred[-1] == sweep
assert len(preferred[2]) == 6

print('NEXRAD decoder self-test: PASS')
print('  radials:', len(radials))
print('  reflectivity returns:', len(returns))
print('  velocity gates:', len(velocity))
print('  rotation confidence:', rotation['confidence'])
print('  split-cut selection, range, and unrelated-cut checks: PASS')
