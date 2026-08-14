#!/usr/bin/env python3
"""
simplify_maps.py — One-time GeoJSON optimization script
Run this once from inside the portable_radar folder to reduce
map file sizes for faster loading over the Cloudflare tunnel.

Usage:
    cd portable_radar
    python3 simplify_maps.py

Two passes, in order of actual impact (measured on the real files —
the point-thinning pass alone did 0% on this dataset since TIGER/Line
vertices here aren't densely oversampled at 0.001 deg tolerance):

  1. COORDINATE ROUNDING - source data carries ~14 significant digits
     per coordinate (sub-millimeter "precision" that's really just
     float noise). Rounded to 5 decimals (~1m, far under anything
     visible on a 20km radar display), this alone was the majority
     of the size reduction.
  2. PROPERTY STRIPPING - every feature carries a full TIGER/Line
     attribute block (objectid, linearid, fullname, fips codes,
     shape_Length, etc). The frontend only ever draws geometry and
     never reads any of these fields, so they're dead weight,
     duplicated across thousands of features.
  3. Point-thinning (original pass) still runs after the above, in
     case a given dataset does have redundant vertices.

Measured results on this project's files:
    indiana_roads.geojson:    11.0MB -> ~5.3MB
    indiana_counties.geojson:  1.7MB -> ~1.0MB

Safe to re-run — backs up originals before modifying.
"""

import json
import os
import shutil

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
FILES = [
    ("indiana_roads.geojson",    0.001),
    ("indiana_counties.geojson", 0.001),
]
COORD_DECIMALS = 5  # ~1m precision -- plenty for a 20km-scale display


def round_coords(coords, decimals):
    """Recursively round every [lon, lat] pair in a coordinate tree."""
    if isinstance(coords[0], (int, float)):
        return [round(coords[0], decimals), round(coords[1], decimals)]
    return [round_coords(c, decimals) for c in coords]


def simplify_coords(coords, tolerance):
    """
    Remove intermediate points closer than tolerance degrees
    to the previous kept point. Preserves first and last point.
    """
    if len(coords) < 3:
        return coords
    result = [coords[0]]
    for point in coords[1:-1]:
        last = result[-1]
        if abs(point[0] - last[0]) > tolerance or \
           abs(point[1] - last[1]) > tolerance:
            result.append(point)
    result.append(coords[-1])
    return result


def simplify_geometry(geometry, tolerance):
    """Apply coordinate simplification to any GeoJSON geometry type."""
    if not geometry:
        return
    gtype = geometry["type"]

    if gtype == "Polygon":
        geometry["coordinates"] = [
            simplify_coords(ring, tolerance)
            for ring in geometry["coordinates"]
        ]
    elif gtype == "MultiPolygon":
        geometry["coordinates"] = [
            [simplify_coords(ring, tolerance) for ring in poly]
            for poly in geometry["coordinates"]
        ]
    elif gtype == "LineString":
        geometry["coordinates"] = simplify_coords(
            geometry["coordinates"], tolerance
        )
    elif gtype == "MultiLineString":
        geometry["coordinates"] = [
            simplify_coords(line, tolerance)
            for line in geometry["coordinates"]
        ]


def simplify_file(filename, tolerance):
    filepath = os.path.join(STATIC_DIR, filename)
    backup   = filepath + ".backup"

    if not os.path.exists(filepath):
        print(f"  [SKIP] {filename} not found in static/")
        return

    original_size = os.path.getsize(filepath) / (1024 * 1024)

    # Back up original if no backup exists yet
    if not os.path.exists(backup):
        shutil.copy2(filepath, backup)
        print(f"  [BACKUP] {filename}.backup created")

    print(f"  [LOAD]  {filename} ({original_size:.1f} MB)...")
    with open(filepath, "r") as f:
        data = json.load(f)

    feature_count = len(data.get("features", []))
    point_count_before = sum(
        len(c)
        for feat in data.get("features", [])
        if feat.get("geometry")
        for ring in (
            feat["geometry"]["coordinates"]
            if feat["geometry"]["type"] in ("Polygon", "MultiLineString")
            else [feat["geometry"]["coordinates"]]
        )
        for c in (ring if isinstance(ring[0], list) else [ring])
    )

    print(f"  [PROC]  {feature_count} features, simplifying...")
    for feature in data["features"]:
        geom = feature.get("geometry")
        if geom:
            geom["coordinates"] = round_coords(geom["coordinates"], COORD_DECIMALS)
            simplify_geometry(geom, tolerance)
        # Frontend only ever renders geometry -- properties are never
        # read (no labels, no popups) -- so drop them entirely.
        feature["properties"] = {}

    # Write compacted JSON (no spaces)
    print(f"  [SAVE]  Writing simplified file...")
    with open(filepath, "w") as f:
        json.dump(data, f, separators=(",", ":"))

    new_size = os.path.getsize(filepath) / (1024 * 1024)
    reduction = (1 - new_size / original_size) * 100
    print(f"  [DONE]  {original_size:.1f} MB -> {new_size:.1f} MB "
          f"({reduction:.0f}% reduction)\n")


def main():
    print("=" * 50)
    print("  GeoJSON Map Simplifier")
    print("  portable_radar/simplify_maps.py")
    print("=" * 50 + "\n")

    if not os.path.isdir(STATIC_DIR):
        print(f"[ERROR] static/ directory not found at {STATIC_DIR}")
        print("        Run this script from inside the portable_radar folder.")
        return

    for filename, tolerance in FILES:
        print(f"Processing {filename} (tolerance: {tolerance} deg)...")
        simplify_file(filename, tolerance)

    print("All done. Restart Flask to serve the simplified files.")
    print("\nTo restore originals if needed:")
    for filename, _ in FILES:
        print(f"  cp static/{filename}.backup static/{filename}")


if __name__ == "__main__":
    main()
