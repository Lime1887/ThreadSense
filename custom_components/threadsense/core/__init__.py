"""Home-Assistant-free ThreadSense core (models, algorithm, rooms)."""
from .algorithm import LinkProcessor, aggregate_links, infer_shadow_occupancy, robust_mad
from .model import MODEL_VERSION, RoomPresenceModel
from .rooms import (configured_room_ids, entity_rooms, entry_value, normalize_room_id,
                    parse_link_room_map, resolve_link_room)
from .samples import LinkState, RoomState, SignalSample
from .thread_diagnostics import diagnostic_capability_summary, parse_neighbor_table

__all__ = [
    "MODEL_VERSION", "LinkProcessor", "LinkState", "RoomPresenceModel", "RoomState",
    "SignalSample", "aggregate_links", "configured_room_ids", "diagnostic_capability_summary",
    "entity_rooms", "entry_value", "infer_shadow_occupancy", "normalize_room_id",
    "parse_link_room_map", "parse_neighbor_table", "resolve_link_room", "robust_mad",
]
