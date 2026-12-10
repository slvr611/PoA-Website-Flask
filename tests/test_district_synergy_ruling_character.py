"""
Regression test for a real reported bug: Odirile (ruler of Khanya) was not
receiving the University district's "research node" synergy bonus
(stat_cap_bonus_for_weakness, scope nation_ruling_characters) despite Khanya's
only University sitting on a tile with a "research" node -- exactly the
condition that should activate it.

Root cause: DistrictAdapter.collect_for_character (calculations/source_adapters.py)
-- the sole pathway that feeds a ruling nation's district modifiers into its
ruling character's own calculation (see field_calculations.py's
calculate_all_fields, target_data_type == "character" branch) -- only ever
read dd.get("modifiers", []) and each district's "upgrades". It never called
get_synergies(dd) or checked a synergy's requirement against the district's
node at all, unlike the nation-facing DistrictAdapter.collect, which already
handles synergies correctly. So ANY district synergy whose modifiers are
scoped to nation_ruling_characters (not just University's) silently never
reached the ruling character, no matter how clearly the requirement was met.

Fixed by giving collect_for_character the same synergy-matching logic
DistrictAdapter.collect already uses: an authoritative node lookup built
from hex_map_tiles (district.node is often stale), the same
synergy_matches/synergy_bonus_applies requirement check, and
_db_dist_mods_to_dict(..., target_type="character") to pick only the
character-scoped modifiers out of a synergy's (list-shaped) modifiers.
"""
from unittest.mock import MagicMock, patch
from bson import ObjectId

import mongomock

from calculations.source_adapters import DistrictAdapter


def _collect(db, char_doc):
    fake_mongo = MagicMock(db=db)
    with patch("app_core.mongo", fake_mongo), \
         patch("calculations.field_calculations.mongo", fake_mongo):
        return DistrictAdapter.collect_for_character(char_doc)


def _totals(contributions):
    collected = {}
    for c in contributions:
        for k, v in c.modifiers.items():
            collected[k] = collected.get(k, 0) + v
    return collected


UNIVERSITY_DEF = {
    "key": "university", "display_name": "University",
    "modifiers": [
        {"modifier_type": "stat_cap_bonus_for_strength", "value": 1.0, "scope": "nation_ruling_characters"},
        {"modifier_type": "administration", "value": 1.0, "scope": "nation_self"},
    ],
    "synergies": [{
        "requirement": "research",
        "modifiers": [
            {"modifier_type": "stat_cap_bonus_for_weakness", "value": 1.0, "scope": "nation_ruling_characters"},
        ],
        "node_active": True,
    }],
}


class TestDistrictSynergyReachesRulingCharacter:
    def _seed(self, district_defs, node_resource_type):
        client = mongomock.MongoClient()
        db = client["test"]
        nation_id = ObjectId()
        char_id = ObjectId()
        district_id = "d1"

        db["district_defs"].insert_many([dict(d) for d in district_defs])
        db["nations"].insert_one({
            "_id": nation_id, "name": "Khanya",
            "districts": [{"def_key": "university", "_id": district_id}],
        })
        db["hex_map_tiles"].insert_one({
            "q": 111, "r": -32, "owner": "Khanya",
            "node": {"resource_type": node_resource_type, "type": "resource"} if node_resource_type else None,
            "district": {"def_key": "university", "id": district_id},
        })
        db["characters"].insert_one({"_id": char_id, "name": "Odirile", "ruling_nation_org": str(nation_id)})
        char_doc = db["characters"].find_one({"_id": char_id})
        return db, char_doc

    def test_ruling_character_gets_the_synergy_bonus_when_node_matches(self):
        db, char_doc = self._seed([UNIVERSITY_DEF], "research")
        collected = _totals(_collect(db, char_doc))

        assert collected.get("stat_cap_bonus_for_weakness") == 1.0, (
            f"University's research-node synergy bonus should reach its ruling character: {collected}"
        )
        # The base (non-synergy) modifier must still work too -- this is the
        # pre-existing, already-correct behavior; the fix must not break it.
        assert collected.get("stat_cap_bonus_for_strength") == 1.0

    def test_no_bonus_when_the_tile_has_a_different_node(self):
        """Control: a university NOT sitting on a research node must not
        get the synergy bonus -- the requirement genuinely isn't met."""
        db, char_doc = self._seed([UNIVERSITY_DEF], "magic")
        collected = _totals(_collect(db, char_doc))

        assert collected.get("stat_cap_bonus_for_weakness", 0) == 0

    def test_nation_self_scoped_synergy_modifier_does_not_leak_to_character(self):
        district_def = {
            "key": "university", "display_name": "University",
            "modifiers": [],
            "synergies": [{
                "requirement": "research",
                "modifiers": [
                    {"modifier_type": "administration", "value": 1.0, "scope": "nation_self"},
                ],
                "node_active": True,
            }],
        }
        db, char_doc = self._seed([district_def], "research")
        collected = _totals(_collect(db, char_doc))

        assert "administration" not in collected, f"nation_self synergy modifier leaked to ruling character: {collected}"
