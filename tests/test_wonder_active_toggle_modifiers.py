"""
Tests for the wonder "active" toggle's effect on modifier collection --
the mechanical half of "let players turn a wonder's effects on/off without
losing ownership," the same idea as unequipping an artifact.

calculate_unit_strength/artifacts already gate a linked modifier source by
an "equipped" boolean (see collect_external_requirements's two
queryTargetAttribute branches in calculations/field_calculations.py).
Wonders use "active" instead ("equipped" doesn't make sense for a fixed
structure), both now going through the shared _modifier_source_active
helper, so these tests cover the two call sites that actually reach a
wonder's modifiers in production:

  1. nations.json's own top-level "wonders" requirement (a nation's
     directly-owned wonders feeding its own computed fields).
  2. characters.json's nested {"wonders": [...]} requirement under
     ruling_nation_org (a ruling character receiving a "wonder_owner_characters"
     -scoped modifier from the nation's wonders).
"""
from unittest.mock import MagicMock, patch
from bson import ObjectId

import mongomock

import calculations.field_calculations as fc
from app_core import category_data

NATIONS_SCHEMA = category_data["nations"]["schema"]
CHARACTERS_SCHEMA = category_data["characters"]["schema"]


def _collect(db, entity_doc, schema, target_data_type):
    fake_mongo = MagicMock()
    fake_mongo.db = db
    with patch.object(fc, "mongo", fake_mongo):
        return fc.collect_external_requirements(entity_doc, schema, target_data_type)


def _totals(result):
    collected = {}
    for entry in result:
        for k, v in entry.items():
            collected[k] = collected.get(k, 0) + v
    return collected


class TestModifierSourceActiveHelper:
    def test_defaults_true_when_neither_field_present(self):
        assert fc._modifier_source_active({}) is True

    def test_false_when_equipped_is_false(self):
        assert fc._modifier_source_active({"equipped": False}) is False

    def test_false_when_active_is_false(self):
        assert fc._modifier_source_active({"active": False}) is False

    def test_true_when_explicitly_true(self):
        assert fc._modifier_source_active({"equipped": True}) is True
        assert fc._modifier_source_active({"active": True}) is True


class TestWonderActiveGatesNationModifiers:
    def _setup(self, active_value):
        client = mongomock.MongoClient()
        db = client["test"]
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation"})
        wonder_doc = {
            "_id": ObjectId(), "name": "Great Library", "owner_nation": str(nation_id),
            "modifiers": [
                {"modifier_type": "research_production", "value": 5, "scaling": "flat"},
            ],
        }
        if active_value is not None:
            wonder_doc["active"] = active_value
        db["wonders"].insert_one(wonder_doc)
        nation_doc = db["nations"].find_one({"_id": nation_id})
        return db, nation_doc

    def test_active_wonder_modifier_reaches_owner_nation(self):
        db, nation_doc = self._setup(active_value=True)
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("research_production") == 5

    def test_inactive_wonder_modifier_does_not_reach_owner_nation(self):
        db, nation_doc = self._setup(active_value=False)
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert "research_production" not in totals

    def test_wonder_with_no_active_field_defaults_to_active(self):
        """Pre-existing wonders created before this field existed must keep
        contributing their effects -- an absent "active" key is not the
        same as an explicit False."""
        db, nation_doc = self._setup(active_value=None)
        totals = _totals(_collect(db, nation_doc, NATIONS_SCHEMA, "nation"))
        assert totals.get("research_production") == 5


class TestWonderActiveGatesRulingCharacterModifiers:
    def _setup(self, active_value):
        client = mongomock.MongoClient()
        db = client["test"]
        nation_id = ObjectId()
        char_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "TestNation"})
        wonder_doc = {
            "_id": ObjectId(), "name": "Oracle's Spire", "owner_nation": str(nation_id),
            "modifiers": [
                {"modifier_type": "attribute", "scope": "wonder_owner_characters",
                 "attribute": "magic", "value": 2.0, "scaling": "flat"},
            ],
        }
        if active_value is not None:
            wonder_doc["active"] = active_value
        db["wonders"].insert_one(wonder_doc)
        db["characters"].insert_one({"_id": char_id, "name": "Ruler", "ruling_nation_org": str(nation_id)})
        char_doc = db["characters"].find_one({"_id": char_id})
        return db, char_doc

    def test_active_wonder_modifier_reaches_ruling_character(self):
        db, char_doc = self._setup(active_value=True)
        totals = _totals(_collect(db, char_doc, CHARACTERS_SCHEMA, "character"))
        assert totals.get("magic") == 2.0

    def test_inactive_wonder_modifier_does_not_reach_ruling_character(self):
        db, char_doc = self._setup(active_value=False)
        totals = _totals(_collect(db, char_doc, CHARACTERS_SCHEMA, "character"))
        assert "magic" not in totals
