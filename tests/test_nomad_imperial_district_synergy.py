"""
A nomadic empire's imperial district follows the same territory-wide
synergy rule as its regular districts (DistrictAdapter.collect): the
synergy's modifiers apply when the required node is anywhere in territory,
not only on the imperial district's own tile. The node-active bump stays
tied to the district's own tile. Applies both to the real calculation
(collect_nation_districts) and to the tooltip's tagged sources
(_build_unit_tagged_sources).
"""
import pytest

import calculations.field_calculations as fc

IMPERIAL = {
    "test_forge": {
        "display_name": "Test Forge",
        "modifiers": {"money_income": 10},
        "synergies": [
            {"requirement": ["iron"], "modifiers": {"land_unit_discount": 0.2}, "node_active": True},
        ],
    },
}


@pytest.fixture(autouse=True)
def _imperial_defs(monkeypatch):
    monkeypatch.setitem(fc.json_data, "nation_imperial_districts", IMPERIAL)


def _nation(node="", territory=None):
    return {
        "name": "Testland", "empire": True,
        "imperial_district": {"type": "test_forge", "node": node},
        "_calc_cache": {"territory_node_counts": territory or {}},
    }


def _summed(mod_list):
    out = {}
    for m in mod_list:
        for k, v in m.items():
            out[k] = out.get(k, 0) + v
    return out


class TestCollectNationDistrictsImperial:
    def test_nomad_gets_synergy_from_node_anywhere_in_territory(self):
        mods = _summed(fc.collect_nation_districts(_nation(node="", territory={"iron": 2}), {"nomadic": 1}))
        assert mods.get("land_unit_discount") == pytest.approx(0.2)
        assert mods.get("money_income") == 10
        assert not any(k.endswith("_nodes") for k in mods)

    def test_nomad_without_the_node_gets_nothing(self):
        mods = _summed(fc.collect_nation_districts(_nation(node="iron", territory={"wood": 1}), {"nomadic": 1}))
        assert "land_unit_discount" not in mods

    def test_nomad_on_the_node_still_gets_tile_node_bump(self):
        mods = _summed(fc.collect_nation_districts(_nation(node="iron", territory={"iron": 1}), {"nomadic": 1}))
        assert mods.get("land_unit_discount") == pytest.approx(0.2)
        assert mods.get("iron_nodes") == 1

    def test_settled_nation_still_needs_own_tile(self):
        mods = _summed(fc.collect_nation_districts(_nation(node="", territory={"iron": 3}), {"nomadic": 0}))
        assert "land_unit_discount" not in mods
        mods = _summed(fc.collect_nation_districts(_nation(node="iron", territory={"iron": 3}), {"nomadic": 0}))
        assert mods.get("land_unit_discount") == pytest.approx(0.2)
        assert mods.get("iron_nodes") == 1


class TestImperialTaggedSources:
    def _labels(self, nation, law_totals):
        tagged = fc._build_unit_tagged_sources(nation, {"laws": [], "properties": {}}, {}, law_totals=law_totals)
        return {t["label"]: t["modifiers"] for t in tagged if t["label"].startswith("District:")}

    def test_nomad_tooltip_lists_territory_synergy(self):
        labels = self._labels(_nation(territory={"iron": 1}), {"nomadic": 1})
        assert labels.get("District: Test Forge (Synergy)") == {"land_unit_discount": 0.2}

    def test_settled_tooltip_needs_own_tile(self):
        labels = self._labels(_nation(territory={"iron": 1}), {"nomadic": 0})
        assert "District: Test Forge (Synergy)" not in labels


class TestNomadTerritoryNodeTypes:
    def test_law_totals_decides_when_given(self):
        n = _nation(territory={"iron": 1, "wood": 2})
        assert fc.nomad_territory_node_types(n, {"nomadic": 1}) == {"iron", "wood"}
        assert fc.nomad_territory_node_types(n, {"nomadic": 0}) is None

    def test_falls_back_to_cached_flag(self):
        n = _nation(territory={"iron": 1})
        n["is_nomadic"] = True
        assert fc.nomad_territory_node_types(n) == {"iron"}

    def test_any_requires_some_node(self):
        assert fc.territory_synergy_applies(["any"], {"wood"}) is True
        assert fc.territory_synergy_applies(["any"], set()) is False
        assert fc.territory_synergy_applies("iron", {"iron"}) is True
