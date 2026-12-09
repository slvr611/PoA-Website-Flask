"""
Regression test for a real production tick crash:

    bson.errors.InvalidId: 'None' is not a valid ObjectId, it must be a
    12-byte input or a 24-character hex string

_memo_linked_find_one (calculations/field_calculations.py) is called from
collect_external_requirements with target.get(field) wherever a linked_object
field only has a truthiness guard ("if not object_id: continue") before
ObjectId(object_id) — which lets through any non-empty sentinel string that
isn't a real ObjectId, such as the literal string "None" (e.g. from a
character_death_tick-cleared ruling_nation_org somewhere getting str()'d) or
"Unknown"/"Lost"/"Lost in <region>" (artifacts' owner default_options).
collect_external_requirements has no try/except around this call, so it took
down the whole commit chunk mid-tick instead of just treating the link as
unset.
"""
from unittest.mock import MagicMock, patch
from bson import ObjectId

import mongomock

import calculations.field_calculations as fc
from app_core import category_data

CHARACTERS_SCHEMA = category_data["characters"]["schema"]


class TestMemoLinkedFindOneTreatsInvalidIdAsUnset:
    def test_direct_invalid_sentinel_string_does_not_raise(self):
        client = mongomock.MongoClient()
        db = client["test"]

        char_id = ObjectId()
        db["characters"].insert_one({
            "_id": char_id, "name": "Testlord",
            # Should never actually be a string, but this is exactly what
            # crashed production — ruling_nation_org holding the literal
            # string "None" instead of being empty/null.
            "ruling_nation_org": "None",
        })

        fake_mongo = MagicMock()
        fake_mongo.db = db
        char_doc = db["characters"].find_one({"_id": char_id})

        with patch.object(fc, "mongo", fake_mongo):
            # Must not raise bson.errors.InvalidId.
            result = fc.collect_external_requirements(char_doc, CHARACTERS_SCHEMA, "character")

        assert isinstance(result, list)

    def test_unknown_sentinel_string_does_not_raise(self):
        client = mongomock.MongoClient()
        db = client["test"]

        char_id = ObjectId()
        db["characters"].insert_one({
            "_id": char_id, "name": "Testlord",
            "ruling_nation_org": "Unknown",
        })

        fake_mongo = MagicMock()
        fake_mongo.db = db
        char_doc = db["characters"].find_one({"_id": char_id})

        with patch.object(fc, "mongo", fake_mongo):
            result = fc.collect_external_requirements(char_doc, CHARACTERS_SCHEMA, "character")

        assert isinstance(result, list)

    def test_valid_object_id_still_resolves(self):
        client = mongomock.MongoClient()
        db = client["test"]

        char_id = ObjectId()
        nation_id = ObjectId()
        db["nations"].insert_one({"_id": nation_id, "name": "Testland"})
        db["characters"].insert_one({
            "_id": char_id, "name": "Testlord",
            "ruling_nation_org": str(nation_id),
        })

        fake_mongo = MagicMock()
        fake_mongo.db = db

        with patch.object(fc, "mongo", fake_mongo):
            result = fc._memo_linked_find_one(None, "nations", str(nation_id))
        assert result is not None
        assert result["name"] == "Testland"

    def test_invalid_id_returns_none_directly(self):
        # These never even reach mongo.db, so no patching is needed —
        # that's the point of the fix.
        assert fc._memo_linked_find_one(None, "nations", "None") is None
        assert fc._memo_linked_find_one(None, "nations", "Unknown") is None
        assert fc._memo_linked_find_one(None, "nations", "") is None
        assert fc._memo_linked_find_one(None, "nations", None) is None
