#!/usr/bin/env python3
from flask import Flask, render_template, jsonify, request
import config

app = Flask(__name__)
# The county/road overlays are static (5MB+) and never change at runtime.
# Without this, every page load re-pulls them in full over the tunnel.
# The browser will still revalidate (conditional GET / 304), but won't
# re-download the body once it has a cached copy.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 86400
scanner_instance = None
noaa_instance = None

def init_web_server(scanner, noaa=None):
    global scanner_instance, noaa_instance
    scanner_instance = scanner
    noaa_instance = noaa
    return app

@app.after_request
def allow_sw_root_scope(response):
    # service-worker.js lives under /static/ but needs to control the
    # whole app ('/') for the PWA shell caching to actually help.
    if request.path == '/static/service-worker.js':
        response.headers['Service-Worker-Allowed'] = '/'
    return response

@app.route('/')
def index():
    max_range = config.NEXRAD_MAX_RANGE_KM if config.RADAR_SOURCE.lower() == 'nexrad' else config.MAX_RANGE_KM
    view_range = getattr(config, 'NEXRAD_VIEW_RANGE_KM', max_range) if config.RADAR_SOURCE.lower() == 'nexrad' else max_range
    return render_template('index.html', max_range=max_range, view_range=view_range,
                           reflectivity_cutoff=round(config.SIGNAL_THRESHOLD * 80.0, 10))

@app.route('/api/telemetry')
def telemetry():
    if not scanner_instance:
        return jsonify({"error": "Scanner system context offline"}), 500

    data = dict(scanner_instance.state)
    data.pop('_nexrad_reflectivity', None)

    # NOAA alerts are a separate thread/device (see noaa_wx.py) but get
    # merged into the same alerts feed the UI already renders, tagged
    # "type": "NWS" so they're visually distinguishable from radar-
    # derived alerts without the frontend needing a second code path.
    if noaa_instance is not None and noaa_instance.state.get("alerts"):
        data["alerts"] = noaa_instance.state["alerts"] + data.get("alerts", [])

    return jsonify(data)


@app.route('/api/nexrad/reflectivity')
def nexrad_reflectivity():
    snapshot = scanner_instance.state.get('_nexrad_reflectivity') if scanner_instance else None
    if snapshot is None:
        return jsonify({"error": "No NEXRAD reflectivity scan available"}), 404
    return jsonify(snapshot)
