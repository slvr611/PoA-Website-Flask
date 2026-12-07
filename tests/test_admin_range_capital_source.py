"""Regression tests for compute_admin_range_out_of_range's source selection
(helpers/hex_map_helpers.py).

2026-12-07: the capital tile is now always a source for a non-nomadic
nation's admin range, in addition to every building tile (city/district/
wonder) — previously it was only used as a fallback source when the nation
had NO building tiles at all, so a nation whose capital carried no
building of its own (just the "capital" flag) and that also owned even one
other building tile elsewhere would have its range measured from that
other building alone, ignoring the capital entirely.

static/js/hex-map.js's _computeAllAdminRanges implements the identical
rule (see that function's own comment) for the live map preview — this
file only covers the Python side, since there's no JS test runner in this
project; test_admin_range_parity.py covers the pieces of the two
implementations that ARE cross-checked automatically (terrain costs, route
reduction, the limit formula).
"""
from unittest.mock import patch

from helpers.hex_map_helpers import compute_admin_range_out_of_range

NATION = "Testland"

FAKE_TERRAINS = {
    "urban":  {"speed_cost": 1},
    "plains": {"speed_cost": 1},
}


def _run(all_tiles, admin=1, nomadic=False):
    with patch("helpers.hex_map_helpers.json_data", {"terrains": FAKE_TERRAINS}):
        return compute_admin_range_out_of_range(NATION, admin, nomadic=nomadic, all_tiles=all_tiles)


class TestCapitalIsAlwaysASourceAlongsideBuildings:
    def test_capital_without_a_building_extends_range_even_with_other_buildings_present(self):
        """Capital at (0,0) has no building. A district at (0,3) is the
        nation's only building tile. A far tile at (0,6) is only in range
        if measured from the CAPITAL (distance 6, limit = 1*4 = 4 -> out)
        — wait: use a tile reachable from the capital but NOT from the
        district, to prove the capital itself is contributing as a source.
        Layout: capital (0,0) -- (0,1) -- (0,2) is a chain near the
        capital; district (10,0) is far away and isolated from that chain.
        (0,2) is only in range because the capital is a source, not
        because of the district."""
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": NATION, "capital": True},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 2, "terrain": "plains", "owner": NATION},
            {"q": 10, "r": 0, "terrain": "urban", "owner": NATION, "district": {"id": "d1"}},
        ]
        oor = _run(all_tiles, admin=1)  # limit = 4
        assert (0, 2) not in oor, "capital must extend range to its own nearby tiles"
        assert (10, 0) not in oor, "the district tile itself is always in range"

    def test_without_the_fix_a_lone_far_building_would_have_stranded_the_capitals_own_tiles(self):
        """Same layout as above, but the chain near the capital is just
        past the district-only range so this fails if sources were
        building-only (old fallback behavior) instead of the union."""
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": NATION, "capital": True},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 2, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 3, "terrain": "plains", "owner": NATION},
            {"q": 10, "r": 0, "terrain": "urban", "owner": NATION, "district": {"id": "d1"}},
        ]
        oor = _run(all_tiles, admin=1)  # limit = 4
        assert (0, 3) not in oor, "distance 3 from the capital, well inside limit 4"

    def test_building_only_nation_unaffected(self):
        """No capital tile at all — behavior must be identical to before:
        measured from the building."""
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": NATION, "city": {"type": "generic"}},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 10, "terrain": "plains", "owner": NATION},
        ]
        oor = _run(all_tiles, admin=1)  # limit = 4
        assert (0, 1) not in oor
        assert (0, 10) in oor

    def test_capital_only_fallback_still_works_with_no_buildings(self):
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": NATION, "capital": True},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 10, "terrain": "plains", "owner": NATION},
        ]
        oor = _run(all_tiles, admin=1)
        assert (0, 1) not in oor
        assert (0, 10) in oor

    def test_no_capital_and_no_buildings_everything_out_of_range(self):
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "plains", "owner": NATION},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
        ]
        oor = _run(all_tiles, admin=1)
        assert oor == {(0, 0), (0, 1)}

    def test_nomadic_still_ignores_buildings_and_uses_capital_only(self):
        """Nomadic nations' source selection is untouched by this change —
        still capital-only, buildings never considered."""
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": NATION, "capital": True},
            {"q": 0, "r": 1, "terrain": "plains", "owner": NATION},
            {"q": 10, "r": 0, "terrain": "urban", "owner": NATION, "city": {"type": "generic"}},
        ]
        oor = _run(all_tiles, admin=1, nomadic=True)  # limit = 1*8 = 8
        assert (0, 1) not in oor, "in range of the capital"
        assert (10, 0) in oor, "the city tile is NOT a source for a nomadic nation, and distance 10 > limit 8"
