"""Integration constants."""
DOMAIN = "threadsense"
CONF_SOURCE = "source"
CONF_LINK_ROOMS = "link_rooms"
CONF_DIAGNOSTICS_URL = "diagnostics_url"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_OCCUPIED_THRESHOLD = "occupied_threshold"
CONF_ROOM_AREAS = "room_areas"
CONF_AUTO_BASELINE = "auto_baseline"
DEFAULT_SCAN_INTERVAL = 5
MIN_SCAN_INTERVAL = 2
MAX_SCAN_INTERVAL = 3600
PLATFORMS = ["sensor", "binary_sensor", "button", "switch"]
