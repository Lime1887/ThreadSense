"""Tests for room/link mapping helpers used by the HA integration."""
from types import SimpleNamespace

from custom_components.threadsense.core.rooms import (
    entity_rooms,
    normalize_room_id,
    parse_link_room_map,
)


def test_parse_link_room_map_accepts_equals_and_colon_and_comments():
    text = """
    # living area links
    sim-link-1 = Living Room
    sim-link-2: kitchen   # second link

    malformed line without separator
    = missing-link
    sim-link-3 =
    """
    mapping = parse_link_room_map(text)
    assert mapping == {"sim-link-1": "living_room", "sim-link-2": "kitchen"}


def test_parse_link_room_map_empty_and_none():
    assert parse_link_room_map(None) == {}
    assert parse_link_room_map("") == {}
    assert parse_link_room_map("# only comments\n\n") == {}


def test_parse_link_room_map_last_duplicate_wins():
    assert parse_link_room_map("a = one\na = two") == {"a": "two"}


def test_normalize_room_id_is_entity_safe():
    assert normalize_room_id("  Living Room!! ") == "living_room"
    assert normalize_room_id("---") == "room"
    assert normalize_room_id("büro") == "b_ro"


def test_entity_rooms_defaults_to_unassigned_without_mapping():
    entry = SimpleNamespace(options={}, data={})
    assert entity_rooms(entry) == ["unassigned"]


def test_entity_rooms_matter_source_always_adds_unassigned():
    # Observer devices may sit in unselected areas or have none at all.
    entry = SimpleNamespace(options={}, data={"source": "matter_thread_diagnostics",
                                              "room_areas": ["kitchen"]})
    assert entity_rooms(entry) == ["kitchen", "unassigned"]


def test_entity_rooms_lists_configured_rooms_plus_unassigned():
    entry = SimpleNamespace(options={"link_rooms": "l1 = b\nl2 = a"}, data={})
    assert entity_rooms(entry) == ["a", "b", "unassigned"]


def test_entity_rooms_options_override_data():
    entry = SimpleNamespace(options={"link_rooms": "l1 = new"},
                            data={"link_rooms": "l1 = old"})
    assert entity_rooms(entry) == ["new", "unassigned"]


def test_resolve_link_room_exact_observer_and_prefix():
    from custom_components.threadsense.core.rooms import resolve_link_room
    mapping = {"node-1:abc123": "kitchen", "node-2": "living_room", "node-3": "hall"}
    assert resolve_link_room("node-1:abc123", mapping) == "kitchen"
    assert resolve_link_room("node-1:def456", mapping) is None  # exact link only
    assert resolve_link_room("node-2:ff00", mapping) == "living_room"  # observer match
    assert resolve_link_room("node-3:00", mapping) == "hall"
    assert resolve_link_room("node-9:00", mapping) is None
    assert resolve_link_room("anything", {}) is None
    assert resolve_link_room("", mapping) is None


def test_resolve_link_room_prefix_requires_colon_boundary():
    from custom_components.threadsense.core.rooms import resolve_link_room
    mapping = {"node": "all", "node-1": "specific"}
    assert resolve_link_room("node-1:aa", mapping) == "specific"
    # "node" must not swallow the different observer "node-2"
    assert resolve_link_room("node-2:aa", mapping) is None
    assert resolve_link_room("node:aa", mapping) == "all"


def test_resolve_link_room_colon_prefix_for_nested_observer_ids():
    from custom_components.threadsense.core.rooms import resolve_link_room
    # Observer ids may themselves contain ':'; a 'observer:sub' key prefixes them.
    assert resolve_link_room("obs:pre:hash1", {"obs:pre": "room"}) == "room"
    assert resolve_link_room("obs:other:hash1", {"obs:pre": "room"}) is None


def test_room_link_assignments_merges_structured_rooms_and_text():
    from types import SimpleNamespace
    from custom_components.threadsense.core.rooms import room_link_assignments, entity_rooms
    entry = SimpleNamespace(
        options={"link_rooms": "node-a = kitchen",
                 "rooms": {"office": {"links": ["node-b", "node-c:ff"], "threshold": 0.6}}},
        data={})
    mapping = room_link_assignments(entry)
    assert mapping["node-a"] == "kitchen"
    assert mapping["node-b"] == "office"
    assert mapping["node-c:ff"] == "office"
    assert entity_rooms(entry) == ["kitchen", "office", "unassigned"]


def test_structured_rooms_keys_create_entities_without_links():
    from types import SimpleNamespace
    from custom_components.threadsense.core.rooms import entity_rooms
    entry = SimpleNamespace(options={"rooms": {"garage": {"threshold": 0.7}}}, data={})
    assert entity_rooms(entry) == ["garage"]


def test_empty_option_values_override_stale_setup_data():
    from types import SimpleNamespace
    from custom_components.threadsense.core.rooms import entity_rooms, entry_value, room_link_assignments
    entry = SimpleNamespace(
        options={"link_rooms": "", "room_areas": [], "rooms": {}, "diagnostics_url": ""},
        data={"link_rooms": "node = kitchen", "room_areas": ["office"],
              "rooms": {"garage": {"links": ["node"]}}, "diagnostics_url": "http://old"})
    assert room_link_assignments(entry) == {}
    assert entity_rooms(entry) == ["unassigned"]
    assert entry_value(entry, "diagnostics_url") == ""


def test_explicit_unassigned_room_is_not_duplicated():
    from types import SimpleNamespace
    from custom_components.threadsense.core.rooms import entity_rooms
    entry = SimpleNamespace(options={"link_rooms": "node = unassigned"}, data={})
    assert entity_rooms(entry) == ["unassigned"]


def test_malformed_structured_links_are_ignored():
    from types import SimpleNamespace
    from custom_components.threadsense.core.rooms import room_link_assignments
    entry = SimpleNamespace(
        options={"rooms": {
            "a": {"links": "node-x"},          # bare string: one key
            "b": {"links": {"node-y": 1}},     # dict: ignored entirely
            "c": {"links": [123, "  ", "node-z"]},
        }},
        data={})
    assert room_link_assignments(entry) == {"node-x": "a", "node-z": "c"}


def test_parse_link_room_map_colon_inside_link_id():
    # Link ids look like ``observer:hash``; a colon-separated assignment must
    # split at the LAST colon so the id keeps its own colon.
    mapping = parse_link_room_map(
        "matter-1:ab12cd: Kitchen\n"
        "matter-2:ef34 = Hallway\n"
        "plain-link: Bedroom\n")
    assert mapping == {"matter-1:ab12cd": "kitchen",
                       "matter-2:ef34": "hallway",
                       "plain-link": "bedroom"}
