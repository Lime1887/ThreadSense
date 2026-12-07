"""Room/link mapping helpers for area-level (never person-level) outputs."""
from __future__ import annotations

import re

# Room IDs become part of entity unique IDs, so keep them conservative.
_ROOM_ID_RE = re.compile(r"[^a-z0-9]+")


def parse_link_room_map(text: str | None) -> dict[str, str]:
    """Parse ``link_id = room_id`` lines into a mapping.

    Blank lines and ``#`` comments are ignored. The room id is normalized to
    lowercase with runs of non-alphanumerics collapsed to single underscores.
    Duplicate link ids keep the last assignment; malformed lines are skipped.
    """
    mapping: dict[str, str] = {}
    if not text:
        return mapping
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" in line:
            link_id, room_id = line.split("=", 1)
        elif line.count(":") == 1:
            # ``link: room`` — but only when the line has exactly one colon,
            # because link ids themselves look like ``observer:hash``.
            link_id, room_id = line.split(":", 1)
        elif ":" in line:
            # ``observer:hash: room`` — split off the room at the *last*
            # colon so the colon inside the link id survives.
            link_id, room_id = line.rsplit(":", 1)
        else:
            continue
        link_id = link_id.strip()
        room_id = room_id.strip()
        if link_id and room_id:
            mapping[link_id] = normalize_room_id(room_id)
    return mapping


def normalize_room_id(room_id: str) -> str:
    """Return a stable, entity-safe room identifier."""
    slug = _ROOM_ID_RE.sub("_", room_id.strip().lower()).strip("_")
    return slug or "room"


def entry_value(entry, key: str, default=None):
    """Return ``options[key]`` when present, otherwise ``data[key]``.

    Presence matters: an explicit empty/false option must override stored
    setup data instead of falling back to the old value.
    """
    options = getattr(entry, "options", None) or {}
    if key in options:
        return options[key]
    data = getattr(entry, "data", None) or {}
    return data.get(key, default)


def resolve_link_room(link_id: str, mapping: dict[str, str]) -> str | None:
    """Resolve a link id to its configured room, or ``None``.

    Mapping keys may be full link ids (``observer:hash``), a bare observer id
    (``observer``) covering all links reported by that node, or an
    ``observer:`` prefix. Exact matches win over prefix matches; the longest
    matching prefix wins among prefixes.
    """
    if not mapping or not link_id:
        return None
    if link_id in mapping:
        return mapping[link_id]
    observer = link_id.split(":", 1)[0]
    if observer in mapping:
        return mapping[observer]
    best: tuple[int, str] | None = None
    for key, room in mapping.items():
        if link_id.startswith(key + ":") and (best is None or len(key) > best[0]):
            best = (len(key), room)
    return best[1] if best else None


def _room_configs(entry) -> dict:
    raw = entry_value(entry, "rooms", {})
    return raw if isinstance(raw, dict) else {}


def room_link_assignments(entry) -> dict[str, str]:
    """Merged ``link_key -> room_id`` map.

    Sources: the free-text ``link_rooms`` mapping plus structured per-room
    configs (``options["rooms"][room_id]["links"]``). Structured entries win
    over the text mapping for the same key.
    """
    mapping = parse_link_room_map(entry_value(entry, "link_rooms"))
    for room_id, cfg in _room_configs(entry).items():
        if not isinstance(cfg, dict):
            continue
        rid = normalize_room_id(str(room_id))
        links = cfg.get("links")
        if isinstance(links, str):
            links = [links]
        if not isinstance(links, (list, tuple)):
            continue
        for key in links:
            if isinstance(key, str) and key.strip():
                mapping[key.strip()] = rid
    return mapping


def _configured_rooms(entry) -> set[str]:
    """Room ids explicitly configured via rooms config, areas or link mapping."""
    mapping = room_link_assignments(entry)
    areas = entry_value(entry, "room_areas", []) or []
    if isinstance(areas, str):
        areas = [areas]
    room_keys = {normalize_room_id(str(k)) for k in _room_configs(entry)}
    return (set(mapping.values())
            | {normalize_room_id(str(a)) for a in areas}
            | room_keys)


def configured_room_ids(entry) -> list[str]:
    """Explicitly configured room ids, or ``['unassigned']`` when none exist."""
    rooms = _configured_rooms(entry)
    return sorted(rooms) if rooms else ["unassigned"]


def entity_rooms(entry) -> list[str]:
    """Ordered room ids that should get entities for a config entry.

    Rooms come from the selected HA areas, the link mapping values and any
    per-room configs. ``unassigned`` is added whenever links could fall
    outside the configured rooms — always for the Matter source, whose
    observer devices may sit in unselected or unset areas.
    """
    mapping = room_link_assignments(entry)
    rooms = _configured_rooms(entry)
    if not rooms:
        return ["unassigned"]
    result = sorted(rooms)
    matter_source = entry_value(entry, "source") == "matter_thread_diagnostics"
    # With several configured rooms (or any explicit link assignment) unmapped
    # links need a visible home; a single room with no mapping takes all links.
    if (matter_source or mapping or len(result) > 1) and "unassigned" not in result:
        result.append("unassigned")
    return result


def safe_entity_rooms(entry) -> list[str]:
    """``entity_rooms`` that can never raise.

    Platform setup uses this so a malformed config entry degrades to the
    ``unassigned`` bucket instead of orphaning every entity on reload.
    """
    try:
        return entity_rooms(entry)
    except Exception:  # noqa: BLE001 - entity creation must not fail wholesale
        return ["unassigned"]
