# Termux/Linux NEXRAD mode

Set `RADAR_SOURCE = "nexrad"` in `config.py`.

The NEXRAD backend now:

- downloads the latest public NEXRAD Level-II volume for the configured site;
- handles common gzip, bzip2, and Archive-II block-bzip2 containers;
- decodes Message 31 and legacy Message 1 where encountered;
- extracts reflectivity (`REF`), mean radial velocity (`VEL`), spectrum width (`SW`),
  and common dual-pol moments (`ZDR`, `RHO`, `PHI`);
- converts reflectivity into the existing `returns = [[azimuth, range_km, strength], ...]`
  format used by the existing PPI;
- exposes velocity/spectrum/dual-pol arrays through Flask telemetry;
- performs a lightweight adjacent-radial velocity-couplet check and produces a
  quick-glance 1-10 rotation confidence -- this runs automatically on every
  decoded volume, unlike the local SDR path where it's gated behind
  `config.DOPPLER_ENABLED`; NEXRAD already carries real measured Doppler
  velocity, so there's no opt-in flag for it here;
- keeps the physical radar path intact when `RADAR_SOURCE = "local"`.

No Py-ART, NumPy, SciPy, Cartopy, or other compiled scientific dependency is required
for the NEXRAD backend.

Run the offline parser test with:

    python test_nexrad_decoder.py

The decoder is intentionally not a replacement for a full meteorological package.
It is a lightweight transport/display backend for this project; derived products,
quality control, attenuation correction, and sophisticated storm algorithms remain
outside its scope.

## Decode runs in a separate process, not a thread

The fetch/decompress/parse chain in `nexrad_scanner.py` is genuine CPU work in
pure Python (no vectorized/compiled fast path by design, see above). Running
it as a plain background thread shares the GIL with the Flask/waitress web
server -- while a volume is decoding, the server's request-handling threads
effectively stall too, since only one thread can run Python bytecode at a
time regardless of thread count. That's invisible on localhost (fast enough
nobody notices), but becomes request pileups and a UI that won't finish
loading once real network latency is in play, e.g. over a Cloudflare Tunnel.

The decode now runs inside its own `multiprocessing.Process`, spawned by
`NexradScanner.run()` -- a fully separate OS process with its own
interpreter and GIL. Only the final, already-reduced result (`returns`,
`velocity`, `alerts`, a few scalars) crosses back to the main process
through a `multiprocessing.Queue`; the raw radial data never does. The
`NexradScanner` thread in the main process does almost nothing now besides
GPS bookkeeping and draining that queue once a second -- it can't block
anything, so it can't starve the web server either.

## Web server: use waitress, not the Flask dev server

`run.py` runs the app through `waitress` if it's installed
(`pip install waitress`), falling back to Flask's built-in dev server with a
warning if it isn't. The dev server is not reliable for tunnel/proxied
remote access even with `threaded=True` set -- it's explicitly documented by
its own maintainers as unfit for that. If you're only ever testing on LAN,
the fallback is fine; for anything served over a Cloudflare Tunnel, ngrok,
or similar, install waitress.


## NEXRAD map center

Set `MAP_CENTER_MODE = "manual"` to use `MANUAL_LAT/MANUAL_LON` for the reflectivity view, or `MAP_CENTER_MODE = "gps"` to use the USB GPS with the manual coordinates as the no-fix fallback. With the NEXRAD product selector, velocity and spectrum width use the radar site when its coordinates are known.

Set `MAP_CENTER_MODE = "radar"` for a radar-only view. All available NEXRAD products center on the radar site in this mode or whenever observer coordinates are unavailable. The radar coordinates come from the Level-II volume, with a bundled [NOAA NCEI station directory](https://www.ncei.noaa.gov/access/homr/file/nexrad-stations.txt) as a latitude and longitude fallback.

`NEXRAD_MAX_RANGE_KM` controls how much radar data is decoded.
`NEXRAD_VIEW_RANGE_KM` controls only the on-screen map radius; changing it does
not change azimuths, ranges, radar-site coordinates, or decoded weather data.
The Coordinates panel labels the observer and the NEXRAD site separately.
