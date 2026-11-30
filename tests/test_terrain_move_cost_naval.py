"""A terrain with both a land cost (speed_cost) and a naval one
(naval_speed_cost) — river is the only one in terrains.json today — must use
whichever is cheaper, for both trade distance and admin-range calculations.
Previously every movement-cost Dijkstra in the codebase picked speed_cost
whenever it was set, ignoring a cheaper naval_speed_cost entirely (river's
land cost of 3 was always used over its naval cost of 1)."""
from unittest.mock import patch

from helpers.hex_map_helpers import (
    terrain_move_cost,
    terrain_move_cost_table,
    compute_admin_range_out_of_range,
)
from helpers.trade_route_helpers import _terrain_move_costs


class TestTerrainMoveCostPicksTheCheaperOption:
    def test_land_only(self):
        assert terrain_move_cost({"speed_cost": 2}) == 2

    def test_naval_only(self):
        assert terrain_move_cost({"naval_speed_cost": 3}) == 3

    def test_both_present_uses_the_cheaper_one(self):
        assert terrain_move_cost({"speed_cost": 3, "naval_speed_cost": 1}) == 1
        assert terrain_move_cost({"speed_cost": 1, "naval_speed_cost": 3}) == 1

    def test_neither_present_is_impassable(self):
        assert terrain_move_cost({}, impassable=9999) == 9999

    def test_table_applies_the_rule_per_terrain(self):
        table = terrain_move_cost_table({
            "river": {"speed_cost": 3, "naval_speed_cost": 1},
            "plains": {"speed_cost": 2},
            "deep_water": {"naval_speed_cost": 3},
            "disconnected": {},
        })
        assert table == {"river": 1, "plains": 2, "deep_water": 3, "disconnected": 9999}


class TestTradeDistanceUsesTheCheaperCost:
    def test_river_uses_naval_cost_not_land_cost(self):
        fake_terrains = {"river": {"speed_cost": 3, "naval_speed_cost": 1}}
        with patch("helpers.trade_route_helpers.json_data", {"terrains": fake_terrains}):
            costs = _terrain_move_costs()
        assert costs["river"] == 1


class TestAdminRangeUsesTheCheaperCost:
    def test_a_tile_only_in_range_via_the_cheaper_naval_cost(self):
        """Three owned tiles in a line from the capital: a river tile, then
        two plains tiles beyond it. With river correctly costing 1 (naval,
        cheaper than its land cost of 3), the farthest tile's entrance is
        reached at cost 1+2=3, inside a limit of 4 — in range. Using the old
        land-cost-only rule it would cost 3+2=5, putting it out of range."""
        nation_name = "Rivermoor"
        all_tiles = [
            {"q": 0, "r": 0, "terrain": "urban", "owner": nation_name, "capital": True},
            {"q": 1, "r": 0, "terrain": "river",  "owner": nation_name},
            {"q": 2, "r": 0, "terrain": "plains", "owner": nation_name},
            {"q": 3, "r": 0, "terrain": "plains", "owner": nation_name},
        ]
        fake_terrains = {
            "urban":  {"speed_cost": 1},
            "river":  {"speed_cost": 3, "naval_speed_cost": 1},
            "plains": {"speed_cost": 2},
        }
        with patch("helpers.hex_map_helpers.json_data", {"terrains": fake_terrains}):
            oor = compute_admin_range_out_of_range(nation_name, admin=1, nomadic=False, all_tiles=all_tiles)
        assert (3, 0) not in oor, "farthest tile should be in range once the river uses its cheaper naval cost"
