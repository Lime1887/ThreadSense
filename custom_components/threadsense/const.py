"""Integration constants."""
DOMAIN = "threadsense"
CONF_SOURCE = "source"
CONF_LINK_ROOMS = "link_rooms"
CONF_DIAGNOSTICS_URL = "diagnostics_url"
CONF_FEED_TOKEN = "feed_token"
CONF_RECORD_RAW = "record_raw"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_OCCUPIED_THRESHOLD = "occupied_threshold"
CONF_AUTO_THRESHOLD = "auto_threshold"
CONF_ROOM_AREAS = "room_areas"
CONF_AUTO_BASELINE = "auto_baseline"
CONF_ADAPTIVE_BASELINE = "adaptive_baseline"
CONF_AWAY_ENTITY = "away_entity"
CONF_CALIBRATION_SOURCES = "calibration_sources"
# Raw-export downloads: JSONL files are written to ``www/<EXPORT_DIR_NAME>/``
# inside the integration and served read-only at ``EXPORT_URL_BASE`` through
# the same static route as ``panel.js`` — the only HTTP path guaranteed to
# exist on every HA release, so the panel's download button always works.
EXPORT_DIR_NAME = "exports"
EXPORT_URL_BASE = "/threadsense_static/exports"
DEFAULT_SCAN_INTERVAL = 5
MIN_SCAN_INTERVAL = 2
MAX_SCAN_INTERVAL = 3600
PLATFORMS = ["sensor", "binary_sensor", "button", "switch"]
