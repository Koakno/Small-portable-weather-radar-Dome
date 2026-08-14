"""Select the radar input backend without changing the Flask server."""
from config import RADAR_SOURCE

def create_scanner():
    if RADAR_SOURCE.lower() == "nexrad":
        from nexrad_scanner import NexradScanner
        from config import NEXRAD_SITE, NEXRAD_POLL_SECONDS, NEXRAD_MAX_RANGE_KM
        return NexradScanner(NEXRAD_SITE, NEXRAD_POLL_SECONDS, NEXRAD_MAX_RANGE_KM)

    from radar_scanner import RadarScanner
    return RadarScanner()
