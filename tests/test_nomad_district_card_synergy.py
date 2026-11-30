"""
Nomad district cards (templates/_district_macros.html district_card with
territory_nodes) must match how DistrictAdapter.collect applies synergies to
nomads: no map-node tag (nomad districts aren't on a tile), and a synergy is
active when its required node is anywhere in the nation's territory rather
than on the district's own tile. Non-nomads (territory_nodes=None) keep the
per-tile behavior.
"""
import importlib

import pytest

nr = importlib.import_module("routes.nation_routes")

DD = {
    "key": "quarry", "display_name": "Quarry", "tier": 1,
    "modifiers": [],
    "synergies": [
        {"requirement": ["stone"], "modifiers": [{"modifier_type": "stone_production", "value": 1}], "node_active": True},
        {"requirement": ["gold"], "modifiers": [{"modifier_type": "money_income", "value": 5}], "node_active": False},
    ],
}


def _render(flask_app, cur_node="", territory_nodes=None, dd=DD):
    from flask import render_template_string, g
    with flask_app.test_request_context("/"):
        g.user = None
        # render_template_string runs the app's context processors
        # (modifier_types etc. that modifier_row needs).
        return render_template_string(
            '{% from "_district_macros.html" import district_card with context %}'
            '{{ district_card(dd, cur_node, [], territory_nodes=territory_nodes) }}',
            dd=dd, cur_node=cur_node, territory_nodes=territory_nodes,
        )


def _syn_block(html, req_label):
    start = html.index(f'<span class="dc-syn-node">{req_label}</span>')
    end = html.find('<div class="dc-syn-item">', start)
    return html[start:end if end != -1 else len(html)]


class TestNomadCard:
    def test_map_node_tag_hidden(self, flask_app):
        html = _render(flask_app, territory_nodes=["stone"])
        assert "Map node" not in html

    def test_synergy_active_from_territory_node(self, flask_app):
        html = _render(flask_app, cur_node="", territory_nodes=["stone", "wood"])
        stone = _syn_block(html, "Stone")
        assert "✓ active" in stone
        assert "(in territory: Stone)" in stone
        assert "(node active)" not in stone
        assert "✓ active" not in _syn_block(html, "Gold")

    def test_own_tile_node_alone_does_not_activate(self, flask_app):
        html = _render(flask_app, cur_node="gold", territory_nodes=["stone"])
        assert "✓ active" not in _syn_block(html, "Gold")

    def test_any_requires_some_territory_node(self, flask_app):
        dd = dict(DD, synergies=[{"requirement": ["any"], "modifiers": [], "node_active": False}])
        assert "✓ active" in _render(flask_app, territory_nodes=["wood"], dd=dd)
        assert "✓ active" not in _render(flask_app, territory_nodes=[], dd=dd)


class TestNonNomadCardUnchanged:
    def test_map_node_tag_and_tile_based_synergy(self, flask_app):
        html = _render(flask_app, cur_node="stone", territory_nodes=None)
        assert "Map node:" in html
        stone = _syn_block(html, "Stone")
        assert "✓ active" in stone and "(node active)" in stone
        assert "in territory" not in html
        assert "✓ active" not in _syn_block(html, "Gold")


class TestNomadTerritoryNodeTypes:
    def test_none_for_settled_nation(self, monkeypatch):
        monkeypatch.setattr("helpers.ai_decision_helpers._nation_is_nomadic", lambda n: False)
        assert nr._nomad_territory_node_types({"name": "X"}, []) is None

    def test_types_from_prefetched_tiles(self, monkeypatch):
        monkeypatch.setattr("helpers.ai_decision_helpers._nation_is_nomadic", lambda n: True)
        tiles = [{"node": {"resource_type": "wood"}}, {"node": {"resource_type": "stone"}},
                 {"node": {"resource_type": "wood"}}, {"node": {"resource_type": "resource"}}, {"node": {}}]
        assert nr._nomad_territory_node_types({"name": "X"}, tiles) == ["stone", "wood"]

    def test_types_from_db_when_not_prefetched(self, monkeypatch, mock_mongo, test_db):
        monkeypatch.setattr("helpers.ai_decision_helpers._nation_is_nomadic", lambda n: True)
        monkeypatch.setattr(nr, "mongo", mock_mongo)
        test_db.hex_map_tiles.insert_many([
            {"owner": "X", "node": {"resource_type": "iron"}},
            {"owner": "Y", "node": {"resource_type": "gold"}},
            {"owner": "X"},
        ])
        assert nr._nomad_territory_node_types({"name": "X"}) == ["iron"]
