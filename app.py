#!/usr/bin/env python3
from flask import Flask, render_template, jsonify
import config

app = Flask(__name__)
scanner_instance = None
noaa_instance = None

def init_web_server(scanner, noaa=None):
    global scanner_instance, noaa_instance
    scanner_instance = scanner
    noaa_instance = noaa
    return app

@app.route('/')
def index():
    return render_template('index.html', max_range=config.MAX_RANGE_KM)

@app.route('/api/telemetry')
def telemetry():
    if not scanner_instance:
        return jsonify({"error": "Scanner system context offline"}), 500

    data = dict(scanner_instance.state)

    # NOAA alerts are a separate thread/device (see noaa_wx.py) but get
    # merged into the same alerts feed the UI already renders, tagged
    # "type": "NWS" so they're visually distinguishable from radar-
    # derived alerts without the frontend needing a second code path.
    if noaa_instance is not None and noaa_instance.state.get("alerts"):
        data["alerts"] = noaa_instance.state["alerts"] + data.get("alerts", [])

    return jsonify(data)