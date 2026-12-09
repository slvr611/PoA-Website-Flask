"""
Tests for helpers/change_helpers.py.

Structure
─────────
Section 1 – Pure function tests
    TestDeepMerge
    TestDeepCompare
    TestKeepOnlyDifferences
    TestCalculateIntChanges
    TestCheckNoOtherChanges

Section 2 – Integration tests  (mongomock + Flask app context)
    Fixtures: patch_helpers, db_with_players, nation_id
    TestRequestChange
    TestSystemRequestChange
    TestApproveChange
    TestSystemApproveChange
    TestDenyChange

All integration tests patch the following inside change_helpers so they run
against an isolated in-memory database and never touch real MongoDB:
  • ``mongo``                     → mock_mongo  (backed by mongomock)
  • ``category_data``             → fake_category_data
  • ``_calculate_and_attach_fields`` → identity function (returns object unchanged)
  • ``propagate_updates``         → no-op

Flask's ``g`` is populated inside each test via ``flask_app.test_request_context``.
"""
import pytest
from unittest.mock import patch, MagicMock
from bson import ObjectId
from copy import deepcopy
from datetime import datetime, timezone

import helpers.change_helpers as ch


# ============================================================================
# Section 1 — Pure function tests
# ============================================================================

class TestDeepMerge:
    """helpers.change_helpers.deep_merge"""

    def test_flat_merge_overwrites_existing_value(self):
        result = ch.deep_merge({"a": 1, "b": 2}, {"b": 99})
        assert result == {"a": 1, "b": 99}

    def test_flat_merge_adds_new_key(self):
        result = ch.deep_merge({"a": 1}, {"b": 2})
        assert result == {"a": 1, "b": 2}

    def test_nested_dict_merges_recursively(self):
        original = {"stats": {"hp": 10, "mp": 5}}
        updates  = {"stats": {"hp": 20}}
        result = ch.deep_merge(original, updates)
        # hp updated, mp preserved
        assert result == {"stats": {"hp": 20, "mp": 5}}

    def test_empty_dict_in_updates_wipes_nested_dict(self):
        original = {"stats": {"hp": 10, "mp": 5}}
        updates  = {"stats": {}}
        result = ch.deep_merge(original, updates)
        assert result == {"stats": {}}

    def test_list_replaced_positionally(self):
        # Lists are not deep-merged; the update list wins element-by-element
        original = {"items": [1, 2, 3]}
        updates  = {"items": [10, 20]}
        result = ch.deep_merge(original, updates)
        assert result == {"items": [10, 20]}

    def test_list_of_dicts_merged_positionally(self):
        # deep_merge iterates over the *updates* list, so the result is
        # truncated to its length — elements beyond updates are dropped.
        original = {"troops": [{"name": "A", "count": 5}, {"name": "B", "count": 3}]}
        updates  = {"troops": [{"count": 10}]}
        result = ch.deep_merge(original, updates)
        assert len(result["troops"]) == 1          # second element dropped
        assert result["troops"][0] == {"name": "A", "count": 10}  # first merged

    def test_does_not_mutate_original(self):
        original = {"a": {"x": 1}}
        snapshot = deepcopy(original)
        ch.deep_merge(original, {"a": {"x": 99}})
        assert original == snapshot

    def test_top_level_scalar_overwrite(self):
        assert ch.deep_merge({"v": "old"}, {"v": "new"}) == {"v": "new"}

    def test_id_based_replacement_requires_both_sides_to_have_ids(self):
        # When only the UPDATE list has _id but the EXISTING list does not,
        # deep_merge must NOT do a full list replacement.  Full replacement
        # would wipe all data on existing items, replacing them with minimal
        # {"_id": "hex"} dicts (the bug that wiped progress quest data).
        # Instead it should fall back to positional merge so existing data
        # is preserved and the new item is appended.
        existing = {
            "progress_quests": [
                {
                    "quest_name": "Existing Quest",
                    "current_progress": 6,
                    "required_progress": 19,
                    "slot": "no_slot",
                },
                {},
            ]
        }
        # Simulates after_data where _ensure_item_ids added _id to every item:
        # the first two quests are represented only by their new _id (unchanged
        # fields were stripped by keep_only_differences), and the third is new.
        after_data = {
            "progress_quests": [
                {"_id": "aaa1"},
                {"_id": "aaa2"},
                {
                    "_id": "aaa3",
                    "quest_name": "New Quest",
                    "current_progress": 0,
                    "required_progress": 10,
                    "slot": "no_slot",
                },
            ]
        }
        result = ch.deep_merge(existing, after_data)

        # Existing quest data must NOT be wiped
        assert result["progress_quests"][0].get("quest_name") == "Existing Quest", \
            "Existing quest data was wiped by deep_merge"
        assert result["progress_quests"][0].get("current_progress") == 6, \
            "current_progress was reset"
        # New quest must be appended
        assert len(result["progress_quests"]) == 3
        assert result["progress_quests"][2].get("quest_name") == "New Quest"

    def test_id_based_full_replacement_when_both_sides_have_ids(self):
        # When BOTH existing and update lists carry _id, full ID-based
        # replacement is correct (the after list is the authoritative state).
        existing = {
            "quests": [
                {"_id": "x1", "quest_name": "Old Quest", "current_progress": 5},
                {"_id": "x2", "quest_name": "Another", "current_progress": 3},
            ]
        }
        after_data = {
            "quests": [
                {"_id": "x1", "quest_name": "Old Quest", "current_progress": 7},
                {"_id": "x2", "quest_name": "Another", "current_progress": 3},
                {"_id": "x3", "quest_name": "Brand New", "current_progress": 0},
            ]
        }
        result = ch.deep_merge(existing, after_data)
        assert len(result["quests"]) == 3
        assert result["quests"][0]["current_progress"] == 7
        assert result["quests"][2]["quest_name"] == "Brand New"


class TestImperialDistrictItemIds:
    """_normalize_item_ids / _ensure_item_ids on nations.imperial_district.

    Regression for a reported bug: imperial districts never registered
    properly on the hex map. Root cause: imperial_district is a single
    DistrictDict-shaped sub-document (unlike districts/cities, which are
    lists of them), and both _normalize_item_ids and _ensure_item_ids only
    ever handled dicts found inside a list — so a placed imperial district
    could never get (or keep) a stable _id, and routes/hex_map_routes.py's
    _sync_district_node could never match it back to its tile.
    """

    def test_normalize_promotes_item_id_on_a_standalone_dict(self):
        data = {"imperial_district": {"item_id": "abc123", "type": "arsenal"}}
        ch._normalize_item_ids(data)
        assert data["imperial_district"] == {"_id": "abc123", "type": "arsenal"}

    def test_normalize_drops_empty_item_id_without_setting_id(self):
        data = {"imperial_district": {"item_id": "", "type": "arsenal"}}
        ch._normalize_item_ids(data)
        assert "_id" not in data["imperial_district"]
        assert "item_id" not in data["imperial_district"]

    def test_normalize_still_promotes_item_id_inside_a_list(self):
        # Existing districts/cities-list behavior must be unaffected.
        data = {"districts": [{"item_id": "d1", "def_key": "mine"}]}
        ch._normalize_item_ids(data)
        assert data["districts"][0] == {"_id": "d1", "def_key": "mine"}

    def test_ensure_stamps_a_fresh_id_when_type_is_set(self):
        data = {"imperial_district": {"type": "arsenal", "node": ""}}
        ch._ensure_item_ids(data)
        assert data["imperial_district"]["_id"]

    def test_ensure_does_not_stamp_a_blank_imperial_district(self):
        # No type set (non-empire nation / unused slot) -- no pointless id.
        data = {"imperial_district": {"type": "", "node": ""}}
        ch._ensure_item_ids(data)
        assert "_id" not in data["imperial_district"]

    def test_ensure_preserves_an_existing_id(self):
        data = {"imperial_district": {"type": "arsenal", "_id": "keep-me"}}
        ch._ensure_item_ids(data)
        assert data["imperial_district"]["_id"] == "keep-me"

    def test_ensure_still_stamps_list_items_without_ids(self):
        # Existing districts-list behavior must be unaffected.
        data = {"districts": [{"def_key": "mine"}]}
        ch._ensure_item_ids(data)
        assert data["districts"][0]["_id"]


class TestDeepCompare:
    """helpers.change_helpers.deep_compare"""

    def test_equal_flat_dicts(self):
        assert ch.deep_compare({"a": 1, "b": 2}, {"a": 1, "b": 2}) is True

    def test_different_values(self):
        assert ch.deep_compare({"a": 1}, {"a": 2}) is False

    def test_different_keys(self):
        assert ch.deep_compare({"a": 1}, {"b": 1}) is False

    def test_one_extra_key(self):
        assert ch.deep_compare({"a": 1}, {"a": 1, "b": 2}) is False

    def test_equal_nested_dicts(self):
        assert ch.deep_compare({"a": {"b": 1}}, {"a": {"b": 1}}) is True

    def test_different_nested_value(self):
        assert ch.deep_compare({"a": {"b": 1}}, {"a": {"b": 2}}) is False

    def test_equal_lists(self):
        assert ch.deep_compare([1, 2, 3], [1, 2, 3]) is True

    def test_different_list_values(self):
        assert ch.deep_compare([1, 2, 3], [1, 2, 4]) is False

    def test_different_list_lengths(self):
        assert ch.deep_compare([1, 2], [1, 2, 3]) is False

    def test_empty_dicts_are_equal(self):
        assert ch.deep_compare({}, {}) is True

    def test_equal_primitive(self):
        assert ch.deep_compare(42, 42) is True

    def test_different_primitive(self):
        assert ch.deep_compare(42, 43) is False


class TestKeepOnlyDifferences:
    """helpers.change_helpers.keep_only_differences (and its dict/list helpers)"""

    def test_no_differences_returns_empty_dicts(self):
        before = {"name": "A", "gold": 10}
        after  = {"name": "A", "gold": 10}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert new_before == {}
        assert new_after  == {}

    def test_single_value_change(self):
        before = {"name": "Old", "gold": 10}
        after  = {"name": "New", "gold": 10}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert new_before == {"name": "Old"}
        assert new_after  == {"name": "New"}

    def test_unchanged_fields_excluded(self):
        before = {"a": 1, "b": 2, "c": 3}
        after  = {"a": 1, "b": 99, "c": 3}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert "a" not in new_before
        assert "c" not in new_before
        assert new_before == {"b": 2}
        assert new_after  == {"b": 99}

    def test_nested_dict_change(self):
        before = {"stats": {"hp": 10, "mp": 5}}
        after  = {"stats": {"hp": 20, "mp": 5}}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert new_before == {"stats": {"hp": 10}}
        assert new_after  == {"stats": {"hp": 20}}

    def test_nested_dict_entirely_unchanged_excluded(self):
        before = {"stats": {"hp": 10}, "name": "A"}
        after  = {"stats": {"hp": 10}, "name": "B"}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert "stats" not in new_before
        assert new_before == {"name": "A"}

    def test_list_change_included(self):
        before = {"tags": ["x", "y"]}
        after  = {"tags": ["x", "z"]}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert "tags" in new_before
        assert "tags" in new_after

    def test_list_unchanged_excluded(self):
        before = {"tags": ["x", "y"]}
        after  = {"tags": ["x", "y"]}
        new_before, new_after = ch.keep_only_differences(before, after, "Update")
        assert "tags" not in new_before
        assert "tags" not in new_after

    def test_remove_type_maps_all_values_to_none(self):
        before = {"name": "A", "gold": 10}
        after  = {}
        new_before, new_after = ch.keep_only_differences(before, after, "Remove")
        assert new_before == {"name": "A", "gold": 10}
        assert new_after  == {"name": None, "gold": None}

    def test_add_type_new_doc_returns_all_after_fields(self):
        before = {}
        after  = {"name": "NewNation", "gold": 0}
        new_before, new_after = ch.keep_only_differences(before, after, "Add")
        assert new_after == {"name": "NewNation", "gold": 0}

    def test_empty_after_dict_with_non_empty_before_returns_empty(self):
        # When after_data is empty it means the form submitted nothing for this
        # sub-dict (e.g. a NavalUnitAssignmentDict with no registered fields).
        # There are no tracked keys to diff, so both sides return empty — no change.
        before = {"x": 1}
        after  = {}
        new_before, new_after = ch.keep_only_differences_dict(before, after)
        assert new_before == {}
        assert new_after  == {}


class TestCalculateIntChanges:
    """helpers.change_helpers.calculate_int_changes"""

    def test_positive_delta(self):
        assert ch.calculate_int_changes({"gold": 10}, {"gold": 25}) == {"gold": 15}

    def test_negative_delta(self):
        assert ch.calculate_int_changes({"troops": 100}, {"troops": 70}) == {"troops": -30}

    def test_zero_delta_included(self):
        assert ch.calculate_int_changes({"gold": 10}, {"gold": 10}) == {"gold": 0}

    def test_non_int_fields_excluded(self):
        result = ch.calculate_int_changes({"name": "A", "gold": 5}, {"name": "B", "gold": 10})
        assert "name" not in result
        assert result == {"gold": 5}

    def test_key_only_in_before_excluded(self):
        # silver only in before, gold only in after — neither has both int values
        result = ch.calculate_int_changes({"silver": 5}, {"gold": 10})
        assert result == {}

    def test_multiple_fields(self):
        before = {"gold": 5, "wood": 10, "food": 3}
        after  = {"gold": 15, "wood": 8,  "food": 3}
        result = ch.calculate_int_changes(before, after)
        assert result == {"gold": 10, "wood": -2, "food": 0}

    def test_mixed_types_only_ints_included(self):
        before = {"score": 100, "label": "old"}
        after  = {"score": 200, "label": "new"}
        result = ch.calculate_int_changes(before, after)
        assert result == {"score": 100}
        assert "label" not in result


class TestCheckNoOtherChanges:
    """helpers.change_helpers.check_no_other_changes"""

    def test_current_matches_before_returns_true(self):
        # Nothing has changed in the DB since the request was made
        before  = {"name": "OldName"}
        after   = {"name": "NewName"}
        current = {"name": "OldName", "unrelated": "ignored"}
        assert ch.check_no_other_changes(before, after, current) is True

    def test_current_matches_after_returns_true(self):
        # The change was already applied (perhaps by another process)
        before  = {"name": "OldName"}
        after   = {"name": "NewName"}
        current = {"name": "NewName"}
        assert ch.check_no_other_changes(before, after, current) is True

    def test_external_non_int_change_returns_false(self):
        # A third party changed the field to something neither before nor after
        before  = {"name": "OldName"}
        after   = {"name": "NewName"}
        current = {"name": "SomethingElse"}
        assert ch.check_no_other_changes(before, after, current) is False

    def test_external_int_change_is_allowed(self):
        # Integer fields are explicitly skipped — numeric drift is tolerated
        before  = {"gold": 10}
        after   = {"gold": 20}
        current = {"gold": 15}   # changed externally, but int → allowed
        assert ch.check_no_other_changes(before, after, current) is True

    def test_key_only_in_current_is_ignored(self):
        # Fields not mentioned in after_data are skipped entirely
        before  = {"name": "A"}
        after   = {"name": "B"}
        current = {"name": "A", "extra_field": "externally_added"}
        assert ch.check_no_other_changes(before, after, current) is True

    def test_nested_dict_external_change_returns_false(self):
        # The int exemption applies recursively, so use a string field to
        # trigger the False path for a genuine external non-int change.
        before  = {"stats": {"stance": "defensive"}}
        after   = {"stats": {"stance": "aggressive"}}
        current = {"stats": {"stance": "neutral"}}   # neither before nor after, non-int
        assert ch.check_no_other_changes(before, after, current) is False

    def test_nested_int_external_change_is_allowed(self):
        # The integer exemption applies at every nesting level
        before  = {"stats": {"hp": 10}}
        after   = {"stats": {"hp": 20}}
        current = {"stats": {"hp": 99}}   # int field → exempted even when nested
        assert ch.check_no_other_changes(before, after, current) is True

    def test_nested_dict_matches_before_returns_true(self):
        before  = {"stats": {"hp": 10}}
        after   = {"stats": {"hp": 20}}
        current = {"stats": {"hp": 10}}
        assert ch.check_no_other_changes(before, after, current) is True

    def test_list_same_length_matching_before_returns_true(self):
        before  = {"items": ["a", "b"]}
        after   = {"items": ["a", "c"]}
        current = {"items": ["a", "b"]}
        assert ch.check_no_other_changes(before, after, current) is True

    def test_list_wrong_length_and_neither_match_returns_false(self):
        before  = {"items": ["a", "b"]}
        after   = {"items": ["a", "c"]}
        current = {"items": ["a", "b", "d"]}  # different length from both
        assert ch.check_no_other_changes(before, after, current) is False

    def test_empty_dicts_return_true(self):
        assert ch.check_no_other_changes({}, {}, {}) is True


# ============================================================================
# Section 2 — Integration tests
# ============================================================================

# Sentinel Discord user IDs used across integration tests
_REGULAR_DISCORD_ID = "discord_user_regular"
_ADMIN_DISCORD_ID   = "discord_admin_user"


# ---------------------------------------------------------------------------
# Shared integration fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def patch_helpers(mock_mongo, fake_category_data):
    """Patch change_helpers to use the isolated in-memory database.

    Four things are patched:
    1. ``mongo``                      → mongomock-backed mock
    2. ``category_data``              → fake dict with mongomock collections
    3. ``_calculate_and_attach_fields`` → identity (avoids complex calculations)
    4. ``propagate_updates``          → no-op (avoids cascading DB queries)
    """
    with patch("helpers.change_helpers.mongo", mock_mongo), \
         patch("helpers.change_helpers.category_data", fake_category_data), \
         patch("helpers.change_helpers._calculate_and_attach_fields",
               side_effect=lambda data_type, obj: obj), \
         patch("helpers.change_helpers.propagate_updates", return_value=None):
        yield


@pytest.fixture
def db_with_players(test_db):
    """Seed the test DB with a regular player, an admin player, and a System player."""
    test_db["players"].insert_many([
        {"name": "RegularUser", "id": _REGULAR_DISCORD_ID, "is_admin": False},
        {"name": "AdminUser",   "id": _ADMIN_DISCORD_ID,   "is_admin": True},
        {"name": "System",                                   "is_admin": True},
    ])
    return test_db


@pytest.fixture
def nation_id(db_with_players):
    """Insert a test nation and return its ObjectId."""
    result = db_with_players["nations"].insert_one({
        "name": "TestNation",
        "gold": 100,
        "description": "A nation for testing",
    })
    return result.inserted_id


def _insert_pending_change(db, change_type, target_id, before, after,
                            target_collection="nations"):
    """Helper: insert a minimal Pending change document and return its _id."""
    doc = {
        "target_collection": target_collection,
        "target":            target_id,
        "change_type":       change_type,
        "before_requested_data": before,
        "after_requested_data":  after,
        "differential_data":     {},
        "request_reason":        "test",
        "status":                "Pending",
        "time_requested":        datetime.now(timezone.utc),
        "last_modified_time":    datetime.now(timezone.utc),
    }
    return db["changes"].insert_one(doc).inserted_id


# ---------------------------------------------------------------------------
# TestRequestChange
# ---------------------------------------------------------------------------

class TestRequestChange:
    """request_change() — creates a Pending change document."""

    def test_creates_pending_change_document(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Old"}, {"name": "New"}, "Test reason"
            )

        assert change_id is not None
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change is not None
        assert change["status"]           == "Pending"
        assert change["change_type"]      == "Update"
        assert change["target_collection"] == "nations"
        assert change["target"]           == nation_id
        assert change["request_reason"]   == "Test reason"

    def test_requester_field_set_to_player_id(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        player = db_with_players["players"].find_one({"id": _REGULAR_DISCORD_ID})
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Old"}, {"name": "New"}, "reason"
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["requester"] == player["_id"]

    def test_strips_underscore_id_from_before_and_after(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"_id": nation_id, "name": "Old"},
                {"_id": nation_id, "name": "New"},
                "strip _id test"
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "_id" not in change["before_requested_data"]
        assert "_id" not in change["after_requested_data"]

    def test_strips_reason_field_from_after_data(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Old"},
                {"name": "New", "reason": "stale form value"},
                "strip reason test"
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "reason" not in change["after_requested_data"]

    def test_stores_only_differing_fields(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Old", "gold": 100},
                {"name": "New", "gold": 100},   # gold unchanged
                "diff test"
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        # Only name changed; gold should not appear in the stored diff
        assert "gold" not in change["before_requested_data"]
        assert "gold" not in change["after_requested_data"]
        assert change["before_requested_data"] == {"name": "Old"}
        assert change["after_requested_data"]  == {"name": "New"}

    def test_computes_integer_differential(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"gold": 50}, {"gold": 80}, "diff test"
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["differential_data"] == {"gold": 30}

    def test_raises_if_player_not_found(self, test_db, patch_helpers, flask_app):
        """DB has no players; find_one returns None → subscripting None raises TypeError."""
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": "ghost_user"}
            with pytest.raises(TypeError):
                ch.request_change(
                    "nations", ObjectId(), "Update",
                    {}, {"name": "X"}, "reason"
                )


# ---------------------------------------------------------------------------
# TestSystemRequestChange
# ---------------------------------------------------------------------------

class TestSystemRequestChange:
    """system_request_change() — like request_change but uses the System player."""

    def test_creates_pending_change(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        system    = db_with_players["players"].find_one({"name": "System"})

        change_id = ch.system_request_change(
            "nations", nation_id, "Update",
            {"name": "Old"}, {"name": "New"}, "system test"
        )

        assert change_id is not None
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"]    == "Pending"
        assert change["requester"] == system

    def test_returns_none_when_system_player_missing(self, test_db, patch_helpers):
        """No players in DB → system_request_change returns None."""
        result = ch.system_request_change(
            "nations", ObjectId(), "Update",
            {}, {"name": "X"}, "no system player"
        )
        assert result is None


# ---------------------------------------------------------------------------
# TestApproveChange
# ---------------------------------------------------------------------------

class TestApproveChange:
    """approve_change() — applies Update / Add / Remove changes."""

    # ── Update ──────────────────────────────────────────────────────────────

    def test_update_modifies_target_in_db(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"},
            after ={"name": "RenamedNation"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        updated = db_with_players["nations"].find_one({"_id": nation_id})
        assert updated["name"] == "RenamedNation"

    def test_update_preserves_unchanged_fields(self, db_with_players, nation_id, patch_helpers, flask_app):
        # The nation has gold=100 and description; we only change name.
        # gold and description should be preserved after approval.
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"},
            after ={"name": "RenamedNation"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        updated = db_with_players["nations"].find_one({"_id": nation_id})
        assert updated["gold"]        == 100
        assert updated["description"] == "A nation for testing"

    def test_update_sets_approved_status(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"},
            after ={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"]          == "Approved"
        assert "time_implemented"        in change
        assert "approver"                in change
        assert "last_modified_time"      in change

    def test_update_records_correct_approver(self, db_with_players, nation_id, patch_helpers, flask_app):
        admin     = db_with_players["players"].find_one({"id": _ADMIN_DISCORD_ID})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["approver"] == admin["_id"]

    # ── Add ─────────────────────────────────────────────────────────────────

    def test_add_inserts_new_document(self, db_with_players, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "BrandNewNation", "gold": 0},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"name": "BrandNewNation"}) is not None

    def test_add_updates_change_target_with_inserted_id(self, db_with_players, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "AnotherNation"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        change   = db_with_players["changes"].find_one({"_id": change_id})
        inserted = db_with_players["nations"].find_one({"_id": change["target"]})
        assert inserted is not None
        assert inserted["name"] == "AnotherNation"

    def test_add_sets_approved_status(self, db_with_players, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "N"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Approved"

    # ── Remove ──────────────────────────────────────────────────────────────

    def test_remove_deletes_target_document(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Remove", nation_id,
            before={"name": "TestNation"}, after={"name": None},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id}) is None

    def test_remove_sets_approved_status(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Remove", nation_id,
            before={"name": "TestNation"}, after={"name": None},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.approve_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Approved"

    # ── Auth guard ──────────────────────────────────────────────────────────

    def test_non_admin_cannot_approve(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}   # not admin
            result = ch.approve_change(change_id)

        assert result is None
        # Target and change status must be untouched
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "TestNation"
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Pending"

    # ── Conflict detection ───────────────────────────────────────────────────

    def test_returns_false_when_target_changed_externally(self, db_with_players, nation_id,
                                                           patch_helpers, flask_app):
        # Change was requested when name was "TestNation"
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"},
            after ={"name": "RenamedNation"},
        )
        # A third party modifies the name before approval
        db_with_players["nations"].update_one(
            {"_id": nation_id}, {"$set": {"name": "ChangedExternally"}}
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is False
        # Name should remain as the external value; change still Pending
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "ChangedExternally"
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Pending"

    def test_integer_field_external_drift_does_not_block_approval(self, db_with_players, nation_id,
                                                                    patch_helpers, flask_app):
        # gold changed externally (int drift is tolerated)
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"gold": 100},
            after ={"gold": 200},
        )
        db_with_players["nations"].update_one(
            {"_id": nation_id}, {"$set": {"gold": 150}}  # drifted externally
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True


# ---------------------------------------------------------------------------
# TestNameUniquenessAtApproval
#
# approve_change / system_approve_change / force_approve_change /
# system_force_approve_change must all independently reject a Pending change
# that would create a duplicate "name" in its target collection — this is the
# gap identified where uniqueness was only checked at request time, leaving a
# race window before a later, separate approval step.
# ---------------------------------------------------------------------------

class TestNameUniquenessAtApproval:
    def test_approve_change_update_blocks_rename_collision(self, db_with_players, nation_id,
                                                             patch_helpers, flask_app):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "TakenName"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is False
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "TestNation"           # unchanged
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Pending"             # never approved

    def test_approve_change_update_allows_rename_to_free_name(self, db_with_players, nation_id,
                                                                patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "FreeName"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "FreeName"

    def test_approve_change_update_allows_keeping_own_name(self, db_with_players, nation_id,
                                                             patch_helpers, flask_app):
        # A no-op rename (name unchanged) must not collide with itself.
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "TestNation", "gold": 500},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id})["gold"] == 500

    def test_approve_change_add_blocks_new_item_collision(self, db_with_players, patch_helpers, flask_app):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "TakenName"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is False
        assert db_with_players["nations"].count_documents({"name": "TakenName"}) == 1

    def test_approve_change_race_window_closed(self, db_with_players, nation_id, patch_helpers, flask_app):
        # The exact reported gap: two Pending renames to the same name, both
        # passed their (now-stale) request-time check; approving the second
        # one after the first must fail instead of creating a duplicate.
        other_id = db_with_players["nations"].insert_one({"name": "Other"}).inserted_id
        change_1 = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "RaceWinner"},
        )
        change_2 = _insert_pending_change(
            db_with_players, "Update", other_id,
            before={"name": "Other"}, after={"name": "RaceWinner"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.approve_change(change_1) is True
            assert ch.approve_change(change_2) is False

        assert db_with_players["nations"].count_documents({"name": "RaceWinner"}) == 1
        assert db_with_players["nations"].find_one({"_id": other_id})["name"] == "Other"

    def test_system_approve_change_update_blocks_collision(self, db_with_players, nation_id, patch_helpers):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "TakenName"},
        )
        assert ch.system_approve_change(change_id) is False
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "TestNation"

    def test_system_approve_change_add_blocks_collision(self, db_with_players, patch_helpers):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "TakenName"},
        )
        assert ch.system_approve_change(change_id) is False
        assert db_with_players["nations"].count_documents({"name": "TakenName"}) == 1

    def test_force_approve_change_update_blocks_collision(self, db_with_players, nation_id,
                                                            patch_helpers, flask_app):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "TakenName"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.force_approve_change(change_id)

        assert result is False
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "TestNation"

    def test_force_approve_change_add_blocks_collision(self, db_with_players, patch_helpers, flask_app):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "TakenName"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.force_approve_change(change_id)

        assert result is False
        assert db_with_players["nations"].count_documents({"name": "TakenName"}) == 1

    def test_system_force_approve_change_update_blocks_collision(self, db_with_players, nation_id, patch_helpers):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "TakenName"},
        )
        assert ch.system_force_approve_change(change_id) is False
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "TestNation"

    def test_system_force_approve_change_add_blocks_collision(self, db_with_players, patch_helpers):
        db_with_players["nations"].insert_one({"name": "TakenName"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "TakenName"},
        )
        assert ch.system_force_approve_change(change_id) is False
        assert db_with_players["nations"].count_documents({"name": "TakenName"}) == 1

    def test_units_are_scoped_by_name_and_era(self, db_with_players, patch_helpers, flask_app):
        # Two different eras may share a unit name; only a same-era collision
        # should be blocked.
        db_with_players["units"].insert_one({"name": "Swordsman", "era": "Classical"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "Swordsman", "era": "Medieval"},
            target_collection="units",
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is True
        assert db_with_players["units"].count_documents({"name": "Swordsman"}) == 2

    def test_units_same_era_collision_blocked(self, db_with_players, patch_helpers, flask_app):
        db_with_players["units"].insert_one({"name": "Swordsman", "era": "Classical"})
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "Swordsman", "era": "Classical"},
            target_collection="units",
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id)

        assert result is False
        assert db_with_players["units"].count_documents({"name": "Swordsman"}) == 1


# ---------------------------------------------------------------------------
# TestSystemApproveChange
# ---------------------------------------------------------------------------

class TestSystemApproveChange:
    """system_approve_change() — same logic as approve_change but no g.user."""

    def test_update_modifies_target(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one(
            {"name": "SysNation", "gold": 10}
        ).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "SysNation"},
            after ={"name": "SysNationRenamed"},
        )
        result = ch.system_approve_change(change_id)

        assert result is True
        updated = db_with_players["nations"].find_one({"_id": nation_id})
        assert updated["name"] == "SysNationRenamed"

    def test_add_inserts_new_document(self, db_with_players, patch_helpers):
        change_id = _insert_pending_change(
            db_with_players, "Add", target_id=None,
            before={}, after={"name": "SystemAdded"},
        )
        result = ch.system_approve_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"name": "SystemAdded"}) is not None

    def test_remove_deletes_target(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one({"name": "ToDelete"}).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Remove", nation_id,
            before={"name": "ToDelete"}, after={"name": None},
        )
        result = ch.system_approve_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id}) is None

    def test_sets_approved_status_and_system_approver(self, db_with_players, patch_helpers):
        system    = db_with_players["players"].find_one({"name": "System"})
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "N"}, after={"name": "M"},
        )
        ch.system_approve_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"]   == "Approved"
        assert change["approver"] == system["_id"]


# ---------------------------------------------------------------------------
# TestDenyChange
# ---------------------------------------------------------------------------

class TestDenyChange:
    """deny_change() — rejects a Pending change."""

    def test_sets_rejected_status(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.deny_change(change_id)

        assert result is True
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Rejected"

    def test_records_denier_and_timestamp(self, db_with_players, nation_id, patch_helpers, flask_app):
        admin     = db_with_players["players"].find_one({"id": _ADMIN_DISCORD_ID})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.deny_change(change_id)

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["denier"]       == admin["_id"]
        assert "time_rejected"        in change   # stored as time_rejected per current code
        assert "last_modified_time"   in change

    def test_non_admin_cannot_deny(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}   # not admin
            result = ch.deny_change(change_id)

        assert result is False
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Pending"

    def test_deny_does_not_modify_target(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "X"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            ch.deny_change(change_id)

        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "TestNation"   # unchanged


# ============================================================================
# Section 3 — ID-based array tracking tests
# ============================================================================

class TestEnsureItemIds:
    """helpers.change_helpers._ensure_item_ids"""

    def test_assigns_id_to_list_item_without_one(self):
        data = {"modifiers": [{"field": "hp", "value": 1}]}
        ch._ensure_item_ids(data)
        assert "_id" in data["modifiers"][0]
        assert isinstance(data["modifiers"][0]["_id"], str)

    def test_does_not_overwrite_existing_id(self):
        data = {"modifiers": [{"_id": "abc12345", "field": "hp"}]}
        ch._ensure_item_ids(data)
        assert data["modifiers"][0]["_id"] == "abc12345"

    def test_assigns_ids_to_multiple_items(self):
        data = {"modifiers": [{"field": "a"}, {"field": "b"}, {"field": "c"}]}
        ch._ensure_item_ids(data)
        ids = [item["_id"] for item in data["modifiers"]]
        assert len(ids) == 3
        assert len(set(ids)) == 3   # all unique

    def test_handles_nested_list_in_item(self):
        """Items inside nested lists also get IDs."""
        data = {"cities": [{"name": "Testopolis", "districts": [{"type": "port"}]}]}
        ch._ensure_item_ids(data)
        assert "_id" in data["cities"][0]
        assert "_id" in data["cities"][0]["districts"][0]

    def test_ignores_non_dict_list_items(self):
        data = {"tags": ["alpha", "beta"]}
        ch._ensure_item_ids(data)   # should not raise
        assert data["tags"] == ["alpha", "beta"]

    def test_handles_empty_list(self):
        data = {"modifiers": []}
        ch._ensure_item_ids(data)
        assert data["modifiers"] == []


class TestAllHaveIds:
    """helpers.change_helpers._all_have_ids"""

    def test_empty_list_returns_false(self):
        assert ch._all_have_ids([]) is False

    def test_list_with_no_ids_returns_false(self):
        assert ch._all_have_ids([{"field": "hp"}, {"field": "mp"}]) is False

    def test_partial_ids_returns_false(self):
        assert ch._all_have_ids([{"_id": "x", "field": "hp"}, {"field": "mp"}]) is False

    def test_all_with_ids_returns_true(self):
        assert ch._all_have_ids([{"_id": "x", "field": "hp"}, {"_id": "y", "field": "mp"}]) is True

    def test_non_dict_items_ignored(self):
        # A list of scalars — no dict items → False
        assert ch._all_have_ids(["alpha", "beta"]) is False

    def test_mixed_dict_and_scalar_returns_false(self):
        # Non-dict entries in the list cause the whole check to fail
        assert ch._all_have_ids([{"_id": "x"}, "scalar"]) is False


class TestReconcileItemIds:
    """helpers.change_helpers._reconcile_item_ids

    Districts on a nation carry no 'name' field (unlike cities), so def_key is
    their only usable natural key. hex_map_tiles reference a district by this
    stable _id (tile.district.id) — if a resubmitted district loses its _id and
    can't be matched back, the tile's link to it is silently orphaned.
    """

    def test_matches_district_by_def_key_when_id_missing(self):
        before = {"districts": [
            {"_id": "abc12345", "def_key": "farm", "node": "n1", "upgrades": []},
            {"_id": "def67890", "def_key": "mine", "node": "n2", "upgrades": []},
        ]}
        after = {"districts": [
            {"def_key": "farm", "node": "n1", "upgrades": ["irrigation"]},
            {"_id": "def67890", "def_key": "mine", "node": "n2", "upgrades": []},
        ]}
        ch._reconcile_item_ids(before, after)
        assert after["districts"][0]["_id"] == "abc12345"
        assert after["districts"][1]["_id"] == "def67890"

    def test_blank_placeholder_slot_without_id_does_not_block_reconciliation(self):
        # A padding slot (unused district_slots capacity) with no _id used to
        # make _all_have_ids(before) False for the *entire* list, skipping
        # reconciliation for every real district too.
        before = {"districts": [
            {"_id": "abc12345", "def_key": "farm", "node": "n1"},
            {"def_key": "", "node": ""},
        ]}
        after = {"districts": [
            {"def_key": "farm", "node": "n1"},
            {"def_key": "", "node": ""},
        ]}
        ch._reconcile_item_ids(before, after)
        assert after["districts"][0]["_id"] == "abc12345"

    def test_does_not_reassign_an_already_valid_id(self):
        before = {"districts": [{"_id": "abc12345", "def_key": "farm"}]}
        after = {"districts": [{"_id": "abc12345", "def_key": "farm"}]}
        ch._reconcile_item_ids(before, after)
        assert after["districts"][0]["_id"] == "abc12345"

    def test_city_still_matches_by_name(self):
        before = {"cities": [{"_id": "c1", "name": "Testopolis", "type": "town"}]}
        after = {"cities": [{"name": "Testopolis", "type": "city"}]}
        ch._reconcile_item_ids(before, after)
        assert after["cities"][0]["_id"] == "c1"


class TestKeepOnlyDifferencesListIdBased:
    """keep_only_differences_list uses ID-based matching when all items have _id."""

    def test_reorder_only_produces_different_lists(self):
        """A pure reorder yields the full lists (non-equal), capturing the reorder."""
        before = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]
        after  = [{"_id": "y", "v": 2}, {"_id": "x", "v": 1}]
        rb, ra = ch.keep_only_differences_list(before, after)
        # The full lists are returned unchanged — they differ positionally
        assert rb == before
        assert ra == after

    def test_identical_lists_produce_equal_output(self):
        items = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]
        rb, ra = ch.keep_only_differences_list(items, deepcopy(items))
        assert rb == ra   # deep_compare(rb, ra) will be True → field excluded

    def test_no_ids_falls_back_to_positional(self):
        before = [{"v": 1}, {"v": 2}]
        after  = [{"v": 1}, {"v": 99}]
        rb, ra = ch.keep_only_differences_list(before, after)
        # Positional: item 0 diff = ({}, {}), item 1 diff = ({v:2}, {v:99})
        assert rb[0] == {}
        assert ra[0] == {}
        assert rb[1] == {"v": 2}
        assert ra[1] == {"v": 99}


class TestDeepMergeIdBased:
    """deep_merge uses ID-based list replacement when items carry _id."""

    def test_merge_replaces_list_by_id_when_ids_present(self):
        original = {"mods": [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]}
        # after_data has the full reordered + modified list
        updates  = {"mods": [{"_id": "y", "v": 2}, {"_id": "x", "v": 99}]}
        result = ch.deep_merge(original, updates)
        assert result["mods"] == [{"_id": "y", "v": 2}, {"_id": "x", "v": 99}]

    def test_merge_reorder_only(self):
        original = {"mods": [{"_id": "a", "v": 10}, {"_id": "b", "v": 20}]}
        updates  = {"mods": [{"_id": "b", "v": 20}, {"_id": "a", "v": 10}]}
        result = ch.deep_merge(original, updates)
        assert result["mods"][0]["_id"] == "b"
        assert result["mods"][1]["_id"] == "a"

    def test_merge_positional_when_no_ids(self):
        original = {"mods": [{"v": 1}, {"v": 2}]}
        updates  = {"mods": [{"v": 99}]}
        result = ch.deep_merge(original, updates)
        # Positional: update list is shorter, so result is truncated to update length
        assert len(result["mods"]) == 1
        assert result["mods"][0]["v"] == 99


class TestCheckNoOtherChangesIdBased:
    """check_no_other_changes uses ID-based comparison for lists with _ids."""

    def _ids(self, *items):
        """Build a list of dicts each with an _id and the provided extra fields."""
        return list(items)

    def test_reorder_alone_returns_true(self):
        """A pure reorder of existing items is NOT an external change."""
        b = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]
        a = [{"_id": "y", "v": 2}, {"_id": "x", "v": 1}]   # reordered
        c = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]   # current = before order
        assert ch.check_no_other_changes({"mods": b}, {"mods": a}, {"mods": c}) is True

    def test_current_matches_after_order_returns_true(self):
        b = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]
        a = [{"_id": "y", "v": 2}, {"_id": "x", "v": 1}]
        c = [{"_id": "y", "v": 2}, {"_id": "x", "v": 1}]   # current = after (already applied)
        assert ch.check_no_other_changes({"mods": b}, {"mods": a}, {"mods": c}) is True

    def test_external_content_change_returns_false(self):
        b = [{"_id": "x", "v": 1}]
        a = [{"_id": "x", "v": 5}]   # change intends v 1→5
        c = [{"_id": "x", "v": 99}]  # someone else set v=99
        assert ch.check_no_other_changes({"mods": b}, {"mods": a}, {"mods": c}) is False

    def test_externally_added_item_returns_false(self):
        b = [{"_id": "x", "v": 1}]
        a = [{"_id": "x", "v": 5}]
        c = [{"_id": "x", "v": 1}, {"_id": "z", "v": 7}]  # z added externally
        assert ch.check_no_other_changes({"mods": b}, {"mods": a}, {"mods": c}) is False

    def test_item_removed_externally_when_should_be_updated_returns_false(self):
        """If an item exists in both before and after (being modified) but is
        missing from current, someone removed it externally."""
        b = [{"_id": "x", "v": 1}, {"_id": "y", "v": 2}]
        a = [{"_id": "x", "v": 5}, {"_id": "y", "v": 2}]
        c = [{"_id": "y", "v": 2}]   # x is gone — external removal of modified item
        assert ch.check_no_other_changes({"mods": b}, {"mods": a}, {"mods": c}) is False

    def test_no_ids_falls_back_to_positional(self):
        """Without IDs, the existing positional logic is used."""
        b = {"mods": [{"v": 1}]}
        a = {"mods": [{"v": 5}]}
        c = {"mods": [{"v": 1}]}   # current matches before → OK
        assert ch.check_no_other_changes(b, a, c) is True

    def test_reorder_with_server_calculated_fields_in_current_returns_true(self):
        """Approval must succeed even when the live DB document has server-calculated
        fields that were stripped from the stored before/after items by
        keep_only_differences_list.

        Scenario
        --------
        Two progress_quest items exist.  The user reorders them (A, B → B, A).
        The stored change holds before/after items with only the fields the form
        submitted — no ``total_progress_per_tick`` (a server-calculated field).
        The live DB document includes ``total_progress_per_tick: 5`` on every item.

        check_no_other_changes must return True (no external conflict exists —
        the only difference between stored before and live DB is the extra
        calculated field, which the form never tracked).
        """
        id_a = "aaaaaaaaaaaaaaaaaaaaaaaa"
        id_b = "bbbbbbbbbbbbbbbbbbbbbbbb"

        # Stored before: no calculated fields (stripped by keep_only_differences_list)
        before = {"progress_quests": [
            {"_id": id_a, "quest_name": "Alpha", "slot": 1, "current_progress": 0,
             "required_progress": 10, "bonus_progress_per_tick": 1, "link": ""},
            {"_id": id_b, "quest_name": "Beta",  "slot": 2, "current_progress": 3,
             "required_progress": 10, "bonus_progress_per_tick": 2, "link": ""},
        ]}

        # Stored after: same items reordered (B now first), still no calculated fields
        after = {"progress_quests": [
            {"_id": id_b, "quest_name": "Beta",  "slot": 1, "current_progress": 3,
             "required_progress": 10, "bonus_progress_per_tick": 2, "link": ""},
            {"_id": id_a, "quest_name": "Alpha", "slot": 2, "current_progress": 0,
             "required_progress": 10, "bonus_progress_per_tick": 1, "link": ""},
        ]}

        # Live DB: same content as before-order, but WITH server-calculated field.
        # This extra field must NOT cause a false conflict.
        current = {"progress_quests": [
            {"_id": id_a, "quest_name": "Alpha", "slot": 1, "current_progress": 0,
             "required_progress": 10, "bonus_progress_per_tick": 1, "link": "",
             "total_progress_per_tick": 5},   # server-calculated — not in before/after
            {"_id": id_b, "quest_name": "Beta",  "slot": 2, "current_progress": 3,
             "required_progress": 10, "bonus_progress_per_tick": 2, "link": "",
             "total_progress_per_tick": 5},   # server-calculated — not in before/after
        ]}

        assert ch.check_no_other_changes(before, after, current) is True


class TestIdsAutoAssignedOnRequest:
    """_ensure_item_ids is called inside request_change so new list items get IDs."""

    def test_new_modifier_item_gets_id_on_request(
        self, fake_category_data, mock_mongo, flask_app
    ):
        """After request_change, after_requested_data modifier items have _id."""
        player_id = ObjectId()
        # Insert a real player into the mongomock database so find_one works
        mock_mongo.db.players.insert_one({"_id": player_id, "id": "12345"})

        with (
            patch("helpers.change_helpers.mongo", mock_mongo),
            patch("helpers.change_helpers.category_data", fake_category_data),
            patch("helpers.change_helpers._calculate_and_attach_fields",
                  side_effect=lambda dt, obj: obj),
            patch("helpers.change_helpers.propagate_updates", return_value=None),
        ):
            with flask_app.test_request_context("/"):
                from flask import g
                g.user = {"id": "12345"}

                before = {"modifiers": [{"_id": "existing", "field": "hp", "value": 1}]}
                after  = {"modifiers": [
                    {"_id": "existing", "field": "hp", "value": 1},
                    {"field": "mp", "value": 2},   # new item — no _id yet
                ]}
                change_id = ch.request_change(
                    "nations", ObjectId(), "Update", before, after, "test reason"
                )

        assert change_id is not None
        stored = mock_mongo.db.changes.find_one({"_id": change_id})
        after_mods = stored["after_requested_data"]["modifiers"]
        # New item must have received an _id
        new_item = next(m for m in after_mods if m.get("field") == "mp")
        assert "_id" in new_item
        assert len(new_item["_id"]) == 8


# ============================================================================
# Section 3 — Nation rename propagation
#
# Regression coverage for an incident where a nation was renamed but its
# hex_map_tiles (owner / route.owner) and trade_routes (nation_a / nation_b /
# proposer) references were left pointing at the old name — because
# _handle_nation_rename() existed but (a) never touched trade_routes at all,
# and (b) wasn't called from force_approve_change, system_force_approve_change,
# or revert_change, only from approve_change / system_approve_change.
# ============================================================================

@pytest.fixture
def patch_helpers_with_hexmap(mock_mongo, fake_category_data):
    """Same as patch_helpers, but also patches hex_map_helpers.mongo.

    _handle_nation_rename calls helpers.hex_map_helpers.bump_tile_version(),
    which reads its own module-level ``mongo`` — that must be redirected to
    the same in-memory database too, or these tests would silently write a
    tile_version bump to the real production database on every run.
    """
    with patch("helpers.change_helpers.mongo", mock_mongo), \
         patch("helpers.change_helpers.category_data", fake_category_data), \
         patch("helpers.change_helpers._calculate_and_attach_fields",
               side_effect=lambda data_type, obj: obj), \
         patch("helpers.change_helpers.propagate_updates", return_value=None), \
         patch("helpers.hex_map_helpers.mongo", mock_mongo):
        yield


class TestHandleNationRename:
    """helpers.change_helpers._handle_nation_rename — direct unit tests."""

    def test_updates_tile_territory_owner(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_many([
            {"q": 0, "r": 0, "owner": "OldName"},
            {"q": 1, "r": 0, "owner": "OtherNation"},
        ])
        ch._handle_nation_rename(ObjectId(), "OldName", "NewName")

        assert test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})["owner"] == "NewName"
        assert test_db["hex_map_tiles"].find_one({"q": 1, "r": 0})["owner"] == "OtherNation"

    def test_updates_tile_route_owner(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one({"q": 2, "r": 2, "route": {"owner": "OldName", "tier": 2}})
        ch._handle_nation_rename(ObjectId(), "OldName", "NewName")

        tile = test_db["hex_map_tiles"].find_one({"q": 2, "r": 2})
        assert tile["route"]["owner"] == "NewName"
        assert tile["route"]["tier"] == 2  # untouched sibling field

    def test_updates_trade_route_nation_a_and_b(self, test_db, patch_helpers_with_hexmap):
        test_db["trade_routes"].insert_many([
            {"nation_a": "OldName", "nation_b": "ThirdParty"},
            {"nation_a": "ThirdParty", "nation_b": "OldName"},
        ])
        ch._handle_nation_rename(ObjectId(), "OldName", "NewName")

        assert test_db["trade_routes"].find_one({"nation_a": "ThirdParty"})["nation_b"] == "NewName"
        assert test_db["trade_routes"].find_one({"nation_b": "ThirdParty"})["nation_a"] == "NewName"

    def test_updates_trade_route_proposer(self, test_db, patch_helpers_with_hexmap):
        test_db["trade_routes"].insert_one({
            "nation_a": "OldName", "nation_b": "ThirdParty", "proposer": "OldName",
        })
        ch._handle_nation_rename(ObjectId(), "OldName", "NewName")

        assert test_db["trade_routes"].find_one({})["proposer"] == "NewName"

    def test_records_previous_name_on_the_nation(self, test_db, patch_helpers_with_hexmap):
        nation_id = test_db["nations"].insert_one({"name": "NewName"}).inserted_id
        ch._handle_nation_rename(nation_id, "OldName", "NewName")

        nation = test_db["nations"].find_one({"_id": nation_id})
        assert "OldName" in nation["previous_names"]

    def test_renaming_twice_keeps_all_previous_names(self, test_db, patch_helpers_with_hexmap):
        nation_id = test_db["nations"].insert_one({"name": "ThirdName"}).inserted_id
        ch._handle_nation_rename(nation_id, "FirstName", "SecondName")
        ch._handle_nation_rename(nation_id, "SecondName", "ThirdName")

        nation = test_db["nations"].find_one({"_id": nation_id})
        assert set(nation["previous_names"]) == {"FirstName", "SecondName"}

    def test_noop_when_names_are_identical(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "SameName"})
        ch._handle_nation_rename(ObjectId(), "SameName", "SameName")

        assert test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})["owner"] == "SameName"

    def test_noop_when_old_name_missing(self, test_db, patch_helpers_with_hexmap):
        # Should not raise even with no old_name (e.g. brand-new nation)
        ch._handle_nation_rename(ObjectId(), "", "NewName")
        ch._handle_nation_rename(ObjectId(), None, "NewName")

    def test_unrelated_nations_not_touched(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "Unrelated"})
        test_db["trade_routes"].insert_one({"nation_a": "Unrelated", "nation_b": "AlsoUnrelated"})
        ch._handle_nation_rename(ObjectId(), "OldName", "NewName")

        assert test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})["owner"] == "Unrelated"
        route = test_db["trade_routes"].find_one({})
        assert route["nation_a"] == "Unrelated"
        assert route["nation_b"] == "AlsoUnrelated"


class TestNationRenamePropagationIntegration:
    """Verify every approval/revert path that can rename a nation actually
    triggers _handle_nation_rename — the exact set of gaps (force_approve_change,
    system_force_approve_change, revert_change never called it) that let a
    rename slip through with stale hex_map_tiles/trade_routes references."""

    def test_approve_change_propagates_rename(self, db_with_players, nation_id,
                                               patch_helpers_with_hexmap, flask_app):
        db_with_players["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "TestNation"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "RenamedNation"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["owner"] == "RenamedNation"

    def test_force_approve_change_propagates_rename(self, db_with_players, nation_id,
                                                      patch_helpers_with_hexmap, flask_app):
        db_with_players["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "TestNation"})
        db_with_players["trade_routes"].insert_one({"nation_a": "TestNation", "nation_b": "Other"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "RenamedNation"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.force_approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["owner"] == "RenamedNation"
        route = db_with_players["trade_routes"].find_one({})
        assert route["nation_a"] == "RenamedNation"

    def test_system_force_approve_change_propagates_rename(self, db_with_players, nation_id,
                                                             patch_helpers_with_hexmap):
        db_with_players["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "TestNation"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "RenamedNation"},
        )
        assert ch.system_force_approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["owner"] == "RenamedNation"

    def test_revert_change_propagates_rename_back(self, db_with_players, nation_id,
                                                   patch_helpers_with_hexmap, flask_app):
        # Nation currently named "RenamedNation"; the approved change recorded
        # that it used to be "TestNation" — reverting should restore that name
        # and sync tiles back to it.
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "RenamedNation"}})
        db_with_players["hex_map_tiles"].insert_one({"q": 0, "r": 0, "owner": "RenamedNation"})
        now = datetime.now(timezone.utc)
        change_id = db_with_players["changes"].insert_one({
            "target_collection": "nations",
            "target": nation_id,
            "change_type": "Update",
            "status": "Approved",
            "before_implemented_data": {"name": "TestNation"},
            "after_implemented_data": {"name": "RenamedNation"},
            "last_modified_time": now,
        }).inserted_id

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.revert_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["owner"] == "TestNation"


# ============================================================================
# Section 4 — City edit propagation to hex_map_tiles
#
# When a nation edits a city's name/type (or deletes one), any live tile whose
# denormalized `city` snapshot ({id, name, type}) references that city's _id
# should be kept in sync. hex_map_history snapshots from past sessions are
# separate, already-copied documents — they must NOT be touched, so a session
# from before the edit keeps showing whatever city was there at the time.
# ============================================================================

class TestHandleCityChanges:
    """helpers.change_helpers._handle_city_changes — direct unit tests."""

    def test_renamed_city_updates_matching_tile(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}
        )
        ch._handle_city_changes(
            old_cities=[{"_id": "city1", "name": "OldTown", "type": "generic"}],
            new_cities=[{"_id": "city1", "name": "NewTown", "type": "heritage"}],
        )
        tile = test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"] == {"id": "city1", "name": "NewTown", "type": "heritage"}

    def test_deleted_city_clears_tile(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "GoneTown", "type": "generic"}}
        )
        ch._handle_city_changes(
            old_cities=[{"_id": "city1", "name": "GoneTown", "type": "generic"}],
            new_cities=[],
        )
        tile = test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"] is None

    def test_unrelated_tile_not_touched(self, test_db, patch_helpers_with_hexmap):
        test_db["hex_map_tiles"].insert_one(
            {"q": 1, "r": 1, "city": {"id": "other_city", "name": "Untouched", "type": "generic"}}
        )
        ch._handle_city_changes(
            old_cities=[{"_id": "city1", "name": "OldTown", "type": "generic"}],
            new_cities=[{"_id": "city1", "name": "NewTown", "type": "generic"}],
        )
        tile = test_db["hex_map_tiles"].find_one({"q": 1, "r": 1})
        assert tile["city"]["name"] == "Untouched"

    def test_newly_created_city_is_a_noop(self, test_db, patch_helpers_with_hexmap):
        # A city with no matching entry in old_cities is brand new — no tile
        # references it yet, so there's nothing to sync.
        ch._handle_city_changes(
            old_cities=[],
            new_cities=[{"_id": "brand_new", "name": "Founded", "type": "generic"}],
        )
        assert test_db["hex_map_tiles"].count_documents({}) == 0

    def test_unchanged_city_does_not_rewrite_tile(self, test_db, patch_helpers_with_hexmap):
        ch._handle_city_changes(
            old_cities=[{"_id": "city1", "name": "SameTown", "type": "generic"}],
            new_cities=[{"_id": "city1", "name": "SameTown", "type": "generic"}],
        )
        # No tiles at all — just confirms no exception/DB error on a no-op diff.
        assert test_db["hex_map_tiles"].count_documents({}) == 0

    def test_noop_when_both_lists_empty(self, test_db, patch_helpers_with_hexmap):
        ch._handle_city_changes(old_cities=[], new_cities=[])
        assert test_db["hex_map_tiles"].count_documents({}) == 0

    def test_past_session_snapshot_is_never_touched(self, test_db, patch_helpers_with_hexmap):
        """The core guarantee the user asked for: renaming/deleting a city must
        never mutate hex_map_history — a past session keeps whatever city data
        was on its tiles at snapshot time."""
        frozen_tiles = [{"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}]
        test_db["hex_map_history"].insert_one({"session": 5, "tiles": frozen_tiles})
        test_db["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}
        )

        ch._handle_city_changes(
            old_cities=[{"_id": "city1", "name": "OldTown", "type": "generic"}],
            new_cities=[{"_id": "city1", "name": "NewTown", "type": "heritage"}],
        )

        # Live tile updated...
        live_tile = test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert live_tile["city"]["name"] == "NewTown"
        # ...but the frozen historical snapshot is byte-for-byte unchanged.
        snapshot = test_db["hex_map_history"].find_one({"session": 5})
        assert snapshot["tiles"] == frozen_tiles
        assert snapshot["tiles"][0]["city"]["name"] == "OldTown"


class TestCityChangePropagationIntegration:
    """Verify the nation-edit approval/revert paths actually call
    _handle_city_changes, mirroring the nation-rename propagation gaps found
    earlier — force_approve_change, system_force_approve_change, and
    revert_change must all trigger it, not just approve_change."""

    def test_approve_change_propagates_city_edit(self, db_with_players, nation_id,
                                                   patch_helpers_with_hexmap, flask_app):
        db_with_players["nations"].update_one(
            {"_id": nation_id},
            {"$set": {"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]}},
        )
        db_with_players["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}
        )
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]},
            after={"cities": [{"_id": "city1", "name": "NewTown", "type": "heritage"}]},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"]["name"] == "NewTown"

    def test_force_approve_change_propagates_city_edit(self, db_with_players, nation_id,
                                                          patch_helpers_with_hexmap, flask_app):
        db_with_players["nations"].update_one(
            {"_id": nation_id},
            {"$set": {"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]}},
        )
        db_with_players["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}
        )
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]},
            after={"cities": [{"_id": "city1", "name": "NewTown", "type": "heritage"}]},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.force_approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"]["name"] == "NewTown"

    def test_system_force_approve_change_propagates_city_edit(self, db_with_players, nation_id,
                                                                 patch_helpers_with_hexmap):
        db_with_players["nations"].update_one(
            {"_id": nation_id},
            {"$set": {"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]}},
        )
        db_with_players["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "OldTown", "type": "generic"}}
        )
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]},
            after={"cities": [{"_id": "city1", "name": "NewTown", "type": "heritage"}]},
        )
        assert ch.system_force_approve_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"]["name"] == "NewTown"

    def test_revert_change_propagates_city_edit_back(self, db_with_players, nation_id,
                                                       patch_helpers_with_hexmap, flask_app):
        db_with_players["nations"].update_one(
            {"_id": nation_id},
            {"$set": {"cities": [{"_id": "city1", "name": "NewTown", "type": "heritage"}]}},
        )
        db_with_players["hex_map_tiles"].insert_one(
            {"q": 0, "r": 0, "city": {"id": "city1", "name": "NewTown", "type": "heritage"}}
        )
        now = datetime.now(timezone.utc)
        change_id = db_with_players["changes"].insert_one({
            "target_collection": "nations",
            "target": nation_id,
            "change_type": "Update",
            "status": "Approved",
            "before_implemented_data": {"cities": [{"_id": "city1", "name": "OldTown", "type": "generic"}]},
            "after_implemented_data": {"cities": [{"_id": "city1", "name": "NewTown", "type": "heritage"}]},
            "last_modified_time": now,
        }).inserted_id

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.revert_change(change_id) is True

        tile = db_with_players["hex_map_tiles"].find_one({"q": 0, "r": 0})
        assert tile["city"]["name"] == "OldTown"


# ============================================================================
# Section 4 — Change-record storage-size mitigation
#
# Regression tests for the 2026-09-29 "database out of storage" incident:
# the `changes` collection reached ~479MB (94% of the Atlas M0 512MB quota)
# almost entirely because every approved change permanently snapshotted a
# FULL target document — including breakdowns/modifiers/technologies/etc,
# which calculate_all_fields recomputes from scratch on every single
# insert/update/revert regardless of what was stored. Two independent fixes:
# _strip_recalculable_fields removes schema "calculated" fields (plus
# breakdowns/visibility_modifiers/_pending_preview_cache) from every
# snapshot at the point it's written, and system_approve_change's Update
# branch now stores only the changed keys (a diff) as before_implemented_data
# instead of the entire live document.
# ============================================================================

class TestStripRecalculableFields:
    """helpers.change_helpers._strip_recalculable_fields"""

    def test_strips_schema_calculated_field(self, monkeypatch):
        fake_schema = {"properties": {"gold": {"calculated": True}, "name": {}}}
        monkeypatch.setattr(ch, "category_data", {"nations": {"schema": fake_schema}})

        result = ch._strip_recalculable_fields("nations", {"gold": 500, "name": "Testland"})
        assert result == {"name": "Testland"}

    def test_leaves_non_calculated_fields_untouched(self, monkeypatch):
        fake_schema = {"properties": {"gold": {"calculated": True}, "name": {}}}
        monkeypatch.setattr(ch, "category_data", {"nations": {"schema": fake_schema}})

        result = ch._strip_recalculable_fields("nations", {"name": "Testland", "founded_year": 100})
        assert result == {"name": "Testland", "founded_year": 100}

    def test_strips_breakdowns_visibility_modifiers_and_pending_preview_cache(self, monkeypatch):
        monkeypatch.setattr(ch, "category_data", {"nations": {"schema": {"properties": {}}}})
        data = {
            "name": "Testland",
            "breakdowns": {"prestige_gain": [{"label": "x", "value": 1}]},
            "visibility_modifiers": {"tier": 1},
            "_pending_preview_cache": {"signature": "stale"},
        }
        result = ch._strip_recalculable_fields("nations", data)
        assert result == {"name": "Testland"}

    def test_non_dict_input_returned_unchanged(self, monkeypatch):
        monkeypatch.setattr(ch, "category_data", {"nations": {"schema": {"properties": {}}}})
        assert ch._strip_recalculable_fields("nations", None) is None

    def test_unregistered_data_type_still_strips_hardcoded_extras(self, monkeypatch):
        # data_type absent from category_data entirely — schema lookup must
        # fall back to {} rather than raising, and the hardcoded extras
        # (breakdowns etc.) still get stripped regardless of schema.
        monkeypatch.setattr(ch, "category_data", {})
        result = ch._strip_recalculable_fields("units", {"a": 1, "breakdowns": {}})
        assert result == {"a": 1}

    def test_does_not_mutate_the_input_dict(self, monkeypatch):
        fake_schema = {"properties": {"gold": {"calculated": True}}}
        monkeypatch.setattr(ch, "category_data", {"nations": {"schema": fake_schema}})
        data = {"gold": 500, "name": "Testland"}
        ch._strip_recalculable_fields("nations", data)
        assert data == {"gold": 500, "name": "Testland"}


class TestRequestChangeStripsCalculatedFields:
    """request_change / system_request_change must strip calculated fields
    from before/after data before diffing — otherwise a diff computed
    between two fully-calculated tick snapshots keeps every recalculated
    field (breakdowns, modifiers, ...) that merely changed because the tick
    recomputed it, not because it was part of the actual edit."""

    @pytest.fixture
    def category_data_with_calculated_breakdowns(self, test_db):
        fake_schema = {"properties": {"breakdowns": {"calculated": True}, "name": {}}}
        return {
            "nations": {
                "pluralName": "Nations", "singularName": "Nation",
                "database": test_db["nations"], "schema": fake_schema,
            },
            "players": {
                "pluralName": "Players", "singularName": "Player",
                "database": test_db["players"], "schema": {"properties": {}},
            },
            "changes": {"database": test_db["changes"]},
        }

    def test_request_change_excludes_calculated_field_from_diff(
        self, db_with_players, mock_mongo, category_data_with_calculated_breakdowns, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with patch("helpers.change_helpers.mongo", mock_mongo), \
             patch("helpers.change_helpers.category_data", category_data_with_calculated_breakdowns):
            with flask_app.test_request_context("/"):
                from flask import g
                g.user = {"id": _REGULAR_DISCORD_ID}
                change_id = ch.request_change(
                    "nations", nation_id, "Update",
                    {"name": "Old", "breakdowns": {"prestige_gain": [{"value": 1}]}},
                    {"name": "New", "breakdowns": {"prestige_gain": [{"value": 99}]}},
                    "reason",
                )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "breakdowns" not in change["before_requested_data"]
        assert "breakdowns" not in change["after_requested_data"]
        assert change["before_requested_data"] == {"name": "Old"}
        assert change["after_requested_data"] == {"name": "New"}

    def test_system_request_change_excludes_calculated_field_from_diff(
        self, db_with_players, mock_mongo, category_data_with_calculated_breakdowns
    ):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with patch("helpers.change_helpers.mongo", mock_mongo), \
             patch("helpers.change_helpers.category_data", category_data_with_calculated_breakdowns):
            change_id = ch.system_request_change(
                "nations", nation_id, "Update",
                {"name": "Old", "breakdowns": {"x": []}},
                {"name": "New", "breakdowns": {"x": [1, 2, 3]}},
                "system reason",
            )

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "breakdowns" not in change["before_requested_data"]
        assert "breakdowns" not in change["after_requested_data"]


class TestSystemApproveChangeSnapshotIsADiff:
    """system_approve_change's Update branch used to store the ENTIRE
    target document (fetched fresh at commit time) as before_implemented_data
    instead of a diff — this was the dominant contributor to the changes
    collection's storage bloat. It must now snapshot only the keys the
    change actually touches; a Remove still needs the full document since
    there's no "after" to diff against (revert_change reinserts it whole)."""

    def test_update_before_snapshot_only_contains_changed_keys(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one({
            "name": "SysNation", "gold": 10, "unrelated_large_field": "x" * 500,
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "SysNation"},
            after={"name": "Renamed"},
        )
        assert ch.system_approve_change(change_id) is True

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["before_implemented_data"] == {"name": "SysNation"}
        assert "unrelated_large_field" not in change["before_implemented_data"]
        assert "gold" not in change["before_implemented_data"]

    def test_update_before_snapshot_reflects_current_value_not_stale_request_time_value(
        self, db_with_players, patch_helpers
    ):
        # If the live document drifted after the change was requested (e.g.
        # a same-tick change already touched this field), the snapshot must
        # reflect the CURRENT pre-merge value, not whatever before_requested_data
        # captured at request time.
        nation_id = db_with_players["nations"].insert_one({
            "name": "SysNation", "gold": 10,
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"gold": 10},   # captured at request time
            after={"gold": 20},
        )
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"gold": 15}})  # drifted

        assert ch.system_approve_change(change_id) is True

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["before_implemented_data"] == {"gold": 15}

    def test_remove_still_stores_the_full_document(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one({
            "name": "ToDelete", "gold": 42, "description": "full doc needed for revert",
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Remove", nation_id,
            before={"name": "ToDelete"}, after={"name": None},
        )
        assert ch.system_approve_change(change_id) is True

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["before_implemented_data"]["gold"] == 42
        assert change["before_implemented_data"]["description"] == "full doc needed for revert"

    def test_revert_still_restores_correctly_with_diff_based_snapshot(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        # The whole point of the diff-based snapshot is that revert_change's
        # deep_merge(existing, before_implemented_data) still works with a
        # partial dict — this is an end-to-end check that approving via the
        # new diff-based path, then reverting, actually restores the field.
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "SysNation"}})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "SysNation"}, after={"name": "Renamed"},
        )
        assert ch.system_approve_change(change_id) is True
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "Renamed"

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.revert_change(change_id) is True

        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "SysNation"


class TestAddChangeStripsCalculatedFieldsFromStoredSnapshot:
    """The Add branches of approve_change / system_approve_change /
    force_approve_change / system_force_approve_change all call
    _calculate_and_attach_fields on after_data before inserting, which adds
    breakdowns/etc. back onto that same dict. The actual inserted document
    needs those fields; the change record's after_implemented_data copy
    must not carry them."""

    def _fake_calculate(self, data_type, obj):
        obj["breakdowns"] = {"prestige_gain": [{"label": "x", "value": 1}]}
        return obj

    def test_system_approve_change_add_strips_recalculated_fields_from_stored_copy(
        self, db_with_players, mock_mongo, fake_category_data
    ):
        with patch("helpers.change_helpers.mongo", mock_mongo), \
             patch("helpers.change_helpers.category_data", fake_category_data), \
             patch("helpers.change_helpers._calculate_and_attach_fields", side_effect=self._fake_calculate), \
             patch("helpers.change_helpers.propagate_updates", return_value=None):

            change_id = _insert_pending_change(
                db_with_players, "Add", target_id=None,
                before={}, after={"name": "NewNation"},
            )
            result = ch.system_approve_change(change_id)

        assert result is True
        inserted = db_with_players["nations"].find_one({"name": "NewNation"})
        assert inserted is not None
        assert "breakdowns" in inserted  # the real inserted document does have it

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "breakdowns" not in change["after_implemented_data"]  # the audit copy does not

    def test_approve_change_add_strips_recalculated_fields_from_stored_copy(
        self, db_with_players, mock_mongo, fake_category_data, flask_app
    ):
        with patch("helpers.change_helpers.mongo", mock_mongo), \
             patch("helpers.change_helpers.category_data", fake_category_data), \
             patch("helpers.change_helpers._calculate_and_attach_fields", side_effect=self._fake_calculate), \
             patch("helpers.change_helpers.propagate_updates", return_value=None):

            change_id = _insert_pending_change(
                db_with_players, "Add", target_id=None,
                before={}, after={"name": "AdminAddedNation"},
            )
            with flask_app.test_request_context("/"):
                from flask import g
                g.user = {"id": _ADMIN_DISCORD_ID}
                result = ch.approve_change(change_id)

        assert result is True
        inserted = db_with_players["nations"].find_one({"name": "AdminAddedNation"})
        assert "breakdowns" in inserted

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert "breakdowns" not in change["after_implemented_data"]


# ---------------------------------------------------------------------------
# Automation-readiness fields (target_display_name, referenced_discord_links)
#
# Captured from the FULL before/after data before keep_only_differences
# reduces it to only the changed keys — a "name"-less diff (e.g. a Tick
# Update that never touches name) must still leave a display name behind.
# ---------------------------------------------------------------------------

class TestAutomationReadinessFieldsOnRequest:
    def test_request_change_captures_target_display_name_from_after_data(
        self, db_with_players, patch_helpers, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Old", "gold": 100}, {"name": "New", "gold": 100}, "reason",
            )
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["target_display_name"] == "New"

    def test_request_change_falls_back_to_before_name_when_name_unchanged(
        self, db_with_players, patch_helpers, flask_app
    ):
        # "name" isn't part of the diff at all (unchanged) — the snapshot
        # must still come from the full before/after data, not the
        # already-reduced before_requested_data/after_requested_data.
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update",
                {"name": "Unchanged", "gold": 100}, {"name": "Unchanged", "gold": 150}, "reason",
            )
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["target_display_name"] == "Unchanged"
        assert "name" not in change["after_requested_data"]  # confirms it was already stripped from the diff

    def test_request_change_extracts_discord_links_from_reason(
        self, db_with_players, patch_helpers, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        reason = "See https://discord.com/channels/111/222/333 for context"
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update", {"name": "A"}, {"name": "B"}, reason,
            )
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["referenced_discord_links"] == ["https://discord.com/channels/111/222/333"]

    def test_request_change_with_no_discord_link_stores_empty_list(
        self, db_with_players, patch_helpers, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _REGULAR_DISCORD_ID}
            change_id = ch.request_change(
                "nations", nation_id, "Update", {"name": "A"}, {"name": "B"}, "plain reason",
            )
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["referenced_discord_links"] == []

    def test_system_request_change_captures_automation_fields(self, db_with_players, patch_helpers):
        nation_id = db_with_players["nations"].insert_one({"name": "N"}).inserted_id
        change_id = ch.system_request_change(
            "nations", nation_id, "Update",
            {"name": "Old"}, {"name": "New"},
            "https://discord.com/channels/1/2/3",
        )
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["target_display_name"] == "New"
        assert change["referenced_discord_links"] == ["https://discord.com/channels/1/2/3"]


# ---------------------------------------------------------------------------
# describe_check_no_other_changes_conflicts / get_change_drift_conflicts
#
# Promoted from a print-only debug helper into structured data so the same
# breakdown can back both the debug log and the change-review page's
# page-load drift banner (see routes/change_routes.py's change_item).
# ---------------------------------------------------------------------------

class TestDescribeCheckNoOtherChangesConflicts:
    def test_field_matching_after_is_reported_as_matches_after(self):
        entries = ch.describe_check_no_other_changes_conflicts(
            {"name": "Old"}, {"name": "New"}, {"name": "New"},
        )
        assert entries == [{"path": "name", "before": "Old", "after": "New", "live": "New", "verdict": "matches_after"}]

    def test_field_matching_neither_is_reported_as_conflict(self):
        entries = ch.describe_check_no_other_changes_conflicts(
            {"name": "Old"}, {"name": "New"}, {"name": "SomethingElse"},
        )
        assert entries == [{"path": "name", "before": "Old", "after": "New", "live": "SomethingElse", "verdict": "conflict"}]

    def test_field_matching_before_is_excluded(self):
        entries = ch.describe_check_no_other_changes_conflicts(
            {"name": "Old"}, {"name": "New"}, {"name": "Old"},
        )
        assert entries == []

    def test_field_absent_from_after_data_is_skipped(self):
        entries = ch.describe_check_no_other_changes_conflicts(
            {"name": "Old", "extra": "x"}, {"name": "New"}, {"name": "Old", "extra": "y"},
        )
        assert entries == []

    def test_respects_max_fields(self):
        # Non-numeric values -- numeric drift is tolerated (matching
        # check_no_other_changes) and so is never reported as a conflict,
        # which would make an all-int fixture report zero entries here.
        before = {f"k{i}": f"before{i}" for i in range(10)}
        after = {f"k{i}": f"after{i}" for i in range(10)}
        current = {f"k{i}": "SomethingElse" for i in range(10)}
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current, max_fields=3)
        assert len(entries) == 3

    def test_numeric_drift_is_tolerated_like_check_no_other_changes(self):
        # Mirrors check_no_other_changes' own numeric-drift tolerance --
        # an int/float field that drifted externally is never reported as
        # a conflict, since approve_change wouldn't be blocked by it either.
        entries = ch.describe_check_no_other_changes_conflicts(
            {"gold": 10}, {"gold": 20}, {"gold": 15},
        )
        assert entries == []


class TestDescribeCheckNoOtherChangesConflictsNestedDict:
    """Leaf-granularity recursion: a conflict in one nested dict sub-key
    ("stockpiles.wood") must not drag its untouched sibling
    ("stockpiles.stone") into the report."""

    def test_only_the_conflicting_sub_key_is_reported(self):
        # Non-numeric values -- see TestNumericDriftIsTolerated above: a
        # numeric before/after pair is exempt from conflict reporting
        # entirely (matching check_no_other_changes), which would make
        # this fixture report nothing if it used ints.
        before = {"stockpiles": {"wood": "low", "stone": "low"}}
        after = {"stockpiles": {"wood": "high", "stone": "high"}}
        current = {"stockpiles": {"wood": "tampered", "stone": "low"}}   # stone untouched, still matches before
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert len(entries) == 1
        assert entries[0]["path"] == "stockpiles.wood"
        assert entries[0]["verdict"] == "conflict"

    def test_both_sub_keys_fine_reports_nothing(self):
        before = {"stockpiles": {"wood": "low", "stone": "low"}}
        after = {"stockpiles": {"wood": "high", "stone": "high"}}
        current = {"stockpiles": {"wood": "low", "stone": "low"}}   # matches before -- no drift
        assert ch.describe_check_no_other_changes_conflicts(before, after, current) == []

    def test_deeply_nested_dict_reports_the_full_dotted_path(self):
        before = {"a": {"b": {"c": "old"}}}
        after = {"a": {"b": {"c": "new"}}}
        current = {"a": {"b": {"c": "tampered"}}}
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert entries == [{"path": "a.b.c", "before": "old", "after": "new", "live": "tampered", "verdict": "conflict"}]


class TestDescribeCheckNoOtherChangesConflictsListItems:
    """Leaf-granularity recursion into ID-keyed lists: a conflict in one
    item must report only that item's own (small) value, not the field's
    entire list — the fix for a huge raw-list dump in the review-page
    warning when only one item out of many actually conflicted."""

    def test_only_the_conflicting_item_is_reported(self):
        before = {"modifiers": [{"_id": "a", "value": 1}, {"_id": "b", "value": 2}]}
        after = {"modifiers": [{"_id": "a", "value": 9}, {"_id": "b", "value": 2}]}
        current = {"modifiers": [{"_id": "a", "value": "tampered"}, {"_id": "b", "value": 2}]}
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert len(entries) == 1
        assert entries[0]["path"] == "modifiers[id=a]"
        assert entries[0]["live"] == {"_id": "a", "value": "tampered"}   # NOT the whole list

    def test_externally_added_item_is_reported_as_conflict(self):
        before = {"modifiers": [{"_id": "a", "value": 1}]}
        after = {"modifiers": [{"_id": "a", "value": 1}]}
        current = {"modifiers": [{"_id": "a", "value": 1}, {"_id": "intruder", "value": 99}]}
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert len(entries) == 1
        assert entries[0]["path"] == "modifiers[id=intruder]"
        assert entries[0]["verdict"] == "conflict"

    def test_externally_removed_expected_item_is_reported_as_conflict(self):
        before = {"modifiers": [{"_id": "a", "value": 1}]}
        after = {"modifiers": [{"_id": "a", "value": 9}]}
        current = {"modifiers": []}   # "a" vanished even though it should still be there
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert len(entries) == 1
        assert entries[0]["path"] == "modifiers[id=a]"
        assert entries[0]["live"] is None

    def test_no_conflicts_when_all_items_match(self):
        before = {"modifiers": [{"_id": "a", "value": 1}]}
        after = {"modifiers": [{"_id": "a", "value": 9}]}
        current = {"modifiers": [{"_id": "a", "value": 9}]}   # already applied
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert entries == [{"path": "modifiers[id=a]", "before": {"_id": "a", "value": 1},
                             "after": {"_id": "a", "value": 9}, "live": {"_id": "a", "value": 9},
                             "verdict": "matches_after"}]

    def test_non_id_list_reports_whole_field_as_one_unit(self):
        before = {"tags": ["a", "b"]}
        after = {"tags": ["a", "c"]}
        current = {"tags": ["x", "y"]}
        entries = ch.describe_check_no_other_changes_conflicts(before, after, current)
        assert entries == [{"path": "tags", "before": ["a", "b"], "after": ["a", "c"], "live": ["x", "y"], "verdict": "conflict"}]


class TestSummarizeDriftValue:
    """app_core.py's summarize_drift_value Jinja filter — keeps the
    change-review page's drift-warning text compact instead of dumping a
    raw dict/list repr()."""

    def test_none_value(self):
        from app_core import summarize_drift_value
        assert summarize_drift_value(None) == "None"

    def test_short_scalar_shown_as_is(self):
        from app_core import summarize_drift_value
        assert summarize_drift_value(42) == "42"
        assert summarize_drift_value("short") == "'short'"

    def test_list_shown_as_item_count(self):
        from app_core import summarize_drift_value
        assert summarize_drift_value([1, 2, 3]) == "[3 items]"
        assert summarize_drift_value([1]) == "[1 item]"
        assert summarize_drift_value([]) == "[0 items]"

    def test_dict_with_a_natural_label_uses_it(self):
        from app_core import summarize_drift_value
        value = {"modifier_type": "stability_gain_chance", "scaling": "flat", "value": 0.12, "duration": -1}
        result = summarize_drift_value(value)
        assert "modifier_type" in result
        assert "stability_gain_chance" in result
        assert len(result) < 80

    def test_dict_without_a_natural_label_falls_back_to_repr_truncated(self):
        from app_core import summarize_drift_value
        value = {"x" * 10: "y" * 200}
        result = summarize_drift_value(value, max_len=40)
        assert len(result) <= 40
        assert result.endswith("…")

    def test_long_scalar_is_truncated(self):
        from app_core import summarize_drift_value
        result = summarize_drift_value("x" * 200, max_len=50)
        assert len(result) == 50
        assert result.endswith("…")


class TestGetChangeDriftConflicts:
    def test_pending_change_with_no_drift_returns_empty(self, db_with_players, nation_id, patch_helpers):
        change = {
            "change_type": "Update", "status": "Pending", "target_collection": "nations",
            "target": nation_id,
            "before_requested_data": {"name": "TestNation"},
            "after_requested_data": {"name": "NewName"},
        }
        assert ch.get_change_drift_conflicts(change) == []

    def test_pending_change_with_drift_returns_conflict_entries(self, db_with_players, nation_id, patch_helpers):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "ChangedExternally"}})
        change = {
            "change_type": "Update", "status": "Pending", "target_collection": "nations",
            "target": nation_id,
            "before_requested_data": {"name": "TestNation"},
            "after_requested_data": {"name": "NewName"},
        }
        conflicts = ch.get_change_drift_conflicts(change)
        assert len(conflicts) == 1
        assert conflicts[0]["path"] == "name"
        assert conflicts[0]["verdict"] == "conflict"

    def test_approved_change_checks_before_after_swapped(self, db_with_players, nation_id, patch_helpers):
        # An Approved change is expected to have already applied after_implemented_data;
        # a live value that still matches before_implemented_data (not yet drifted since
        # approval) must not be reported as a conflict.
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "Applied"}})
        change = {
            "change_type": "Update", "status": "Approved", "target_collection": "nations",
            "target": nation_id,
            "before_implemented_data": {"name": "Original"},
            "after_implemented_data": {"name": "Applied"},
        }
        assert ch.get_change_drift_conflicts(change) == []

    def test_approved_change_with_post_approval_drift_is_a_conflict(self, db_with_players, nation_id, patch_helpers):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "SomeoneElseChangedThis"}})
        change = {
            "change_type": "Update", "status": "Approved", "target_collection": "nations",
            "target": nation_id,
            "before_implemented_data": {"name": "Original"},
            "after_implemented_data": {"name": "Applied"},
        }
        conflicts = ch.get_change_drift_conflicts(change)
        assert len(conflicts) == 1
        assert conflicts[0]["verdict"] == "conflict"

    def test_add_change_returns_empty(self, patch_helpers):
        change = {"change_type": "Add", "status": "Pending", "target_collection": "nations", "target": None}
        assert ch.get_change_drift_conflicts(change) == []

    def test_hex_map_change_returns_empty(self, patch_helpers):
        change = {"change_type": "Update", "status": "Pending", "target_collection": "hex_map", "target": "x"}
        assert ch.get_change_drift_conflicts(change) == []

    def test_missing_target_document_returns_empty(self, patch_helpers, fake_category_data):
        change = {
            "change_type": "Update", "status": "Pending", "target_collection": "nations",
            "target": ObjectId(),
            "before_requested_data": {"name": "A"}, "after_requested_data": {"name": "B"},
        }
        assert ch.get_change_drift_conflicts(change) == []

    def test_rejected_change_returns_empty(self, db_with_players, nation_id, patch_helpers):
        change = {
            "change_type": "Update", "status": "Rejected", "target_collection": "nations",
            "target": nation_id,
        }
        assert ch.get_change_drift_conflicts(change) == []


# ---------------------------------------------------------------------------
# run_in_transaction_with_retry
#
# Same resilience strategy as tick_helpers.py's _commit_chunk_with_retry
# (a fresh session.with_transaction() attempt retried up to max_attempts
# times on a PyMongoError), now shared with the interactive admin
# approve_change/revert_change path, which had no transaction at all
# before this. Mirrors test_tick_atomicity.py's TestCommitChunkWithRetry
# fake-session style.
# ---------------------------------------------------------------------------

def _fake_start_session_cm(session):
    """A MagicMock context manager whose __enter__ returns `session`, for
    patching mongo.cx.start_session()'s `with ... as session:` usage."""
    return MagicMock(__enter__=lambda s: session, __exit__=lambda *a: False)


class TestRunInTransactionWithRetry:
    def test_succeeds_on_first_attempt_without_sleeping(self):
        class _FakeSessionAlwaysSucceeds:
            def with_transaction(self, callback):
                return callback(None)

        fake_mongo = MagicMock()
        fake_mongo.cx = MagicMock(start_session=MagicMock(
            return_value=_fake_start_session_cm(_FakeSessionAlwaysSucceeds())
        ))
        with patch.object(ch, "mongo", fake_mongo), patch.object(ch, "sleep") as sleep_mock:
            result = ch.run_in_transaction_with_retry(lambda s: "ok")

        assert result == "ok"
        sleep_mock.assert_not_called()

    def test_retries_after_a_transient_pymongo_error_then_succeeds(self):
        from pymongo.errors import OperationFailure
        call_count = {"n": 0}

        class _FakeSessionFailsOnce:
            def with_transaction(self, callback):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise OperationFailure("Transaction aborted", code=251)
                return callback(None)

        fake_mongo = MagicMock()
        fake_mongo.cx = MagicMock(start_session=MagicMock(
            return_value=_fake_start_session_cm(_FakeSessionFailsOnce())
        ))
        with patch.object(ch, "mongo", fake_mongo), patch.object(ch, "sleep") as sleep_mock:
            result = ch.run_in_transaction_with_retry(lambda s: "ok", max_attempts=3, retry_delay_seconds=10)

        assert result == "ok"
        assert call_count["n"] == 2, "must have retried exactly once before succeeding"
        sleep_mock.assert_called_once_with(10)

    def test_gives_up_after_max_attempts_and_raises(self):
        from pymongo.errors import OperationFailure, PyMongoError

        class _FakeSessionAlwaysFails:
            def with_transaction(self, callback):
                raise OperationFailure("Transaction aborted", code=251)

        fake_mongo = MagicMock()
        fake_mongo.cx = MagicMock(start_session=MagicMock(
            return_value=_fake_start_session_cm(_FakeSessionAlwaysFails())
        ))
        with patch.object(ch, "mongo", fake_mongo), patch.object(ch, "sleep") as sleep_mock:
            with pytest.raises(PyMongoError):
                ch.run_in_transaction_with_retry(lambda s: "ok", max_attempts=3, retry_delay_seconds=10)

        assert sleep_mock.call_count == 2

    def test_non_pymongo_error_is_not_retried(self):
        """_ChangeApprovalRejected (and anything else that isn't a
        PyMongoError) must propagate on the very first attempt — retrying a
        name-collision/drift rejection would just fail the same way every
        time."""
        class _FakeSessionRaisesRejection:
            def with_transaction(self, callback):
                raise ch._ChangeApprovalRejected("nope")

        fake_mongo = MagicMock()
        fake_mongo.cx = MagicMock(start_session=MagicMock(
            return_value=_fake_start_session_cm(_FakeSessionRaisesRejection())
        ))
        with patch.object(ch, "mongo", fake_mongo), patch.object(ch, "sleep") as sleep_mock:
            with pytest.raises(ch._ChangeApprovalRejected):
                ch.run_in_transaction_with_retry(lambda s: "ok")

        sleep_mock.assert_not_called()


# ---------------------------------------------------------------------------
# revert_change's new drift check
#
# Previously revert_change had NO drift check at all — it blindly
# deep_merge'd before_implemented_data onto whatever was live. Closed by
# reusing check_no_other_changes with before/after swapped: the live target
# is expected to match after_implemented_data (what approval wrote) unless
# it already matches before_implemented_data (e.g. a repeated revert
# attempt) — anything else blocks the revert instead of silently
# clobbering an unrelated edit.
# ---------------------------------------------------------------------------

class TestRevertChangeDriftCheck:
    def test_revert_blocked_when_target_drifted_since_approval(self, db_with_players, nation_id, patch_helpers, flask_app):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "Original"}, after={"name": "Approved"},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"name": "Original"},
            "after_implemented_data": {"name": "Approved"},
        }})
        # Live name now drifted to something neither before nor after —
        # e.g. a later legitimate edit — set directly on the live document.
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "SomeoneElseChangedThis"}})

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.revert_change(change_id)

        assert result is False
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["name"] == "SomeoneElseChangedThis"   # untouched
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Approved"   # never flipped to Reverted

    def test_revert_allowed_when_target_still_matches_after_implemented(self, db_with_players, nation_id, patch_helpers, flask_app):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "Approved"}})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "Original"}, after={"name": "Approved"},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"name": "Original"},
            "after_implemented_data": {"name": "Approved"},
        }})

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.revert_change(change_id)

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "Original"

    def test_revert_allowed_when_target_already_matches_before_implemented(self, db_with_players, nation_id, patch_helpers, flask_app):
        # Target already matches the pre-change state (e.g. a repeated
        # revert attempt, or something else already restored it) — must
        # not be treated as a conflict.
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "Original"}})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "Original"}, after={"name": "Approved"},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"name": "Original"},
            "after_implemented_data": {"name": "Approved"},
        }})

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.revert_change(change_id)

        assert result is True


# ---------------------------------------------------------------------------
# Propagation outbox
#
# Durable alternative to the fire-and-forget background thread
# _dispatch_propagate_updates used to always start on the interactive admin
# path: _enqueue_propagation writes inside the caller's transaction, and a
# background worker (start_propagation_outbox_worker) later claims and
# runs entries via _claim_next_outbox_entry / _process_outbox_entry.
# ---------------------------------------------------------------------------

class TestEnqueuePropagation:
    def test_writes_a_pending_outbox_entry(self, db_with_players, patch_helpers):
        ch._enqueue_propagation(
            None, changed_data_type="nations", changed_object_id=ObjectId(),
            changed_object={"name": "N"}, reason="test reason",
        )
        entry = db_with_players["propagation_outbox"].find_one({})
        assert entry is not None
        assert entry["status"] == "pending"
        assert entry["changed_data_type"] == "nations"
        assert entry["reason"] == "test reason"
        assert entry["attempts"] == 0
        assert entry["claimed_at"] is None

    def test_skip_ids_stored_as_lists_not_tuples(self, db_with_players, patch_helpers):
        ch._enqueue_propagation(
            None, changed_data_type="nations", changed_object_id=ObjectId(),
            changed_object={}, reason="r", skip_ids={("nations", "abc123")},
        )
        entry = db_with_players["propagation_outbox"].find_one({})
        assert entry["skip_ids"] == [["nations", "abc123"]]

    def test_no_skip_ids_stores_none(self, db_with_players, patch_helpers):
        ch._enqueue_propagation(
            None, changed_data_type="nations", changed_object_id=ObjectId(),
            changed_object={}, reason="r",
        )
        entry = db_with_players["propagation_outbox"].find_one({})
        assert entry["skip_ids"] is None


class TestClaimNextOutboxEntry:
    def test_claims_oldest_pending_entry_and_marks_processing(self, db_with_players, patch_helpers):
        older = datetime(2026, 1, 1, tzinfo=timezone.utc)
        newer = datetime(2026, 1, 2, tzinfo=timezone.utc)
        db_with_players["propagation_outbox"].insert_many([
            {"status": "pending", "created_at": newer, "attempts": 0},
            {"status": "pending", "created_at": older, "attempts": 0},
        ])
        claimed = ch._claim_next_outbox_entry()
        assert claimed["created_at"].replace(tzinfo=timezone.utc) == older
        assert claimed["attempts"] == 1
        stored = db_with_players["propagation_outbox"].find_one({"_id": claimed["_id"]})
        assert stored["status"] == "processing"
        assert stored["claimed_at"] is not None

    def test_returns_none_when_nothing_pending(self, db_with_players, patch_helpers):
        db_with_players["propagation_outbox"].insert_one({"status": "done", "created_at": datetime.now(timezone.utc), "attempts": 1})
        assert ch._claim_next_outbox_entry() is None


class TestProcessOutboxEntry:
    def test_success_marks_entry_done(self, db_with_players, patch_helpers):
        entry_id = db_with_players["propagation_outbox"].insert_one({
            "status": "processing", "changed_data_type": "nations", "changed_object_id": ObjectId(),
            "changed_object": {}, "reason": "r", "skip_ids": None, "attempts": 1,
        }).inserted_id
        entry = db_with_players["propagation_outbox"].find_one({"_id": entry_id})

        with patch.object(ch, "propagate_updates", return_value=None) as prop_mock:
            ch._process_outbox_entry(entry)

        prop_mock.assert_called_once()
        stored = db_with_players["propagation_outbox"].find_one({"_id": entry_id})
        assert stored["status"] == "done"
        assert stored["completed_at"] is not None

    def test_failure_under_max_attempts_requeues_as_pending(self, db_with_players, patch_helpers):
        entry_id = db_with_players["propagation_outbox"].insert_one({
            "status": "processing", "changed_data_type": "nations", "changed_object_id": ObjectId(),
            "changed_object": {}, "reason": "r", "skip_ids": None, "attempts": 1,
        }).inserted_id
        entry = db_with_players["propagation_outbox"].find_one({"_id": entry_id})

        with patch.object(ch, "propagate_updates", side_effect=RuntimeError("boom")):
            ch._process_outbox_entry(entry)

        stored = db_with_players["propagation_outbox"].find_one({"_id": entry_id})
        assert stored["status"] == "pending"
        assert "boom" in stored["error"]

    def test_failure_at_max_attempts_marks_failed_permanently(self, db_with_players, patch_helpers):
        entry_id = db_with_players["propagation_outbox"].insert_one({
            "status": "processing", "changed_data_type": "nations", "changed_object_id": ObjectId(),
            "changed_object": {}, "reason": "r", "skip_ids": None, "attempts": ch._OUTBOX_MAX_ATTEMPTS,
        }).inserted_id
        entry = db_with_players["propagation_outbox"].find_one({"_id": entry_id})

        with patch.object(ch, "propagate_updates", side_effect=RuntimeError("boom")):
            ch._process_outbox_entry(entry)

        stored = db_with_players["propagation_outbox"].find_one({"_id": entry_id})
        assert stored["status"] == "failed"

    def test_skip_ids_round_trip_as_a_set_of_tuples(self, db_with_players, patch_helpers):
        entry_id = db_with_players["propagation_outbox"].insert_one({
            "status": "processing", "changed_data_type": "nations", "changed_object_id": ObjectId(),
            "changed_object": {}, "reason": "r", "skip_ids": [["nations", "abc"]], "attempts": 1,
        }).inserted_id
        entry = db_with_players["propagation_outbox"].find_one({"_id": entry_id})

        with patch.object(ch, "propagate_updates", return_value=None) as prop_mock:
            ch._process_outbox_entry(entry)

        _, kwargs = prop_mock.call_args
        assert kwargs["skip_ids"] == {("nations", "abc")}


class TestCountFailedPropagations:
    def test_counts_only_failed_status(self, db_with_players, patch_helpers):
        db_with_players["propagation_outbox"].insert_many([
            {"status": "failed"}, {"status": "failed"}, {"status": "pending"}, {"status": "done"},
        ])
        assert ch.count_failed_propagations() == 2


class TestStartPropagationOutboxWorker:
    def test_second_call_in_same_process_is_a_no_op(self, patch_helpers):
        ch._outbox_worker_started = False
        try:
            with patch.object(ch.threading, "Thread") as thread_cls:
                ch.start_propagation_outbox_worker()
                ch.start_propagation_outbox_worker()
            thread_cls.assert_called_once()
        finally:
            ch._outbox_worker_started = False


# ---------------------------------------------------------------------------
# Partial approval/revert — unit addressing (_list_change_unit_paths,
# _unit_selected) and split-on-apply (_partition_units,
# _apply_selected_units, _spin_off_remaining_change).
# ---------------------------------------------------------------------------

class TestListChangeUnitPaths:
    def test_whole_key_units(self):
        before = {"money": 10, "name": "Old"}
        after = {"money": 20, "name": "New"}
        assert set(ch._list_change_unit_paths(before, after)) == {"money", "name"}

    def test_id_keyed_list_becomes_one_unit_per_item(self):
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 9}, {"_id": "b", "x": 2}]}
        paths = ch._list_change_unit_paths(before, after)
        assert set(paths) == {"districts[id=a]", "districts[id=b]"}

    def test_removed_item_still_gets_a_unit_path(self):
        # "b" was removed -- present in before, absent from after.
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 1}]}
        paths = ch._list_change_unit_paths(before, after)
        assert set(paths) == {"districts[id=a]", "districts[id=b]"}

    def test_mixed_scalar_and_list_fields(self):
        before = {"money": 10, "districts": [{"_id": "a"}]}
        after = {"money": 20, "districts": [{"_id": "a"}, {"_id": "b"}]}
        paths = ch._list_change_unit_paths(before, after)
        assert set(paths) == {"money", "districts[id=a]", "districts[id=b]"}


class TestUnitSelected:
    def test_exact_path_match(self):
        assert ch._unit_selected("money", {"money"}) is True

    def test_no_match(self):
        assert ch._unit_selected("money", {"name"}) is False

    def test_bare_key_selects_every_list_item_path(self):
        assert ch._unit_selected("districts[id=a]", {"districts"}) is True


class TestPartitionUnits:
    def test_no_selection_selects_everything(self):
        before, after = {"money": 10}, {"money": 20}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, None)
        assert (sel_b, sel_a, rem_b, rem_a) == ({"money": 10}, {"money": 20}, {}, {})

    def test_whole_key_split(self):
        before = {"money": 10, "name": "Old"}
        after = {"money": 20, "name": "New"}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"money"})
        assert sel_b == {"money": 10}
        assert sel_a == {"money": 20}
        assert rem_b == {"name": "Old"}
        assert rem_a == {"name": "New"}

    def test_new_key_not_in_before_only_appears_on_selected_side(self):
        before = {}
        after = {"new_field": "X"}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"new_field"})
        assert sel_b == {}
        assert sel_a == {"new_field": "X"}
        assert rem_b == {} and rem_a == {}

    def test_list_item_partial_split_update(self):
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 9}, {"_id": "b", "x": 8}]}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"districts[id=a]"})
        assert sel_a["districts"] == [{"_id": "a", "x": 9}]
        assert sel_b["districts"] == [{"_id": "a", "x": 1}]
        assert rem_a["districts"] == [{"_id": "b", "x": 8}]
        assert rem_b["districts"] == [{"_id": "b", "x": 2}]

    def test_list_item_partial_split_removal(self):
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 1}]}   # "b" removed
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"districts[id=b]"})
        # "b"'s removal is selected -- goes to the selected side, before only.
        assert {"_id": "b", "x": 2} in sel_b["districts"]
        assert "districts" not in rem_b or {"_id": "b", "x": 2} not in rem_b.get("districts", [])

    def test_list_item_partial_split_addition(self):
        before = {"districts": [{"_id": "a", "x": 1}]}
        after = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}   # "b" added
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"districts[id=a]"})
        # "a" unchanged (not actually in the diff -- but addressed anyway);
        # "b" (the new item) was not selected, so it stays in remaining.
        assert rem_a["districts"] == [{"_id": "b", "x": 2}]


class TestApplySelectedUnits:
    def test_no_selection_matches_plain_deep_merge(self):
        existing = {"money": 5, "name": "Live"}
        before = {"money": 5}
        after = {"money": 20}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(existing, before, after, None)
        assert final == ch.deep_merge(existing, after)
        assert rem_b == {} and rem_a == {}

    def test_deselected_whole_key_resets_to_live_value(self):
        existing = {"money": 5, "name": "Live"}
        before = {"money": 5, "name": "Old"}
        after = {"money": 20, "name": "New"}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(existing, before, after, {"money"})
        assert final["money"] == 20          # selected -- applied
        assert final["name"] == "Live"        # deselected -- stays at live value
        assert rem_b == {"name": "Old"}
        assert rem_a == {"name": "New"}

    def test_deselected_list_item_update_resets_to_live_value(self):
        existing = {"districts": [{"_id": "a", "x": 100}, {"_id": "b", "x": 200}]}
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 9}, {"_id": "b", "x": 8}]}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"districts[id=a]"}
        )
        final_by_id = {d["_id"]: d for d in final["districts"]}
        assert final_by_id["a"]["x"] == 9      # selected -- applied
        assert final_by_id["b"]["x"] == 200    # deselected -- stays at LIVE value, not before or after
        assert rem_a["districts"] == [{"_id": "b", "x": 8}]

    def test_deselected_newly_added_item_is_dropped_from_final(self):
        existing = {"districts": [{"_id": "a", "x": 1}]}
        before = {"districts": [{"_id": "a", "x": 1}]}
        after = {"districts": [{"_id": "a", "x": 1}, {"_id": "new", "x": 5}]}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"districts[id=a]"}
        )
        final_ids = {d["_id"] for d in final["districts"]}
        assert "new" not in final_ids
        assert rem_a["districts"] == [{"_id": "new", "x": 5}]

    def test_deselected_removal_is_restored_from_live(self):
        existing = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 1}]}   # "b" removed by this change
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"districts[id=a]"}   # "b"'s removal deselected
        )
        final_ids = {d["_id"] for d in final["districts"]}
        assert "b" in final_ids, "deselected removal must leave the live item in place"

    def test_selected_removal_is_applied(self):
        existing = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "a", "x": 1}]}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"districts[id=a]", "districts[id=b]"}
        )
        final_ids = {d["_id"] for d in final["districts"]}
        assert "b" not in final_ids


class TestSpinOffRemainingChange:
    def test_inherits_requester_reason_and_time_requested(self, db_with_players, patch_helpers):
        player_id = db_with_players["players"].find_one({"name": "RegularUser"})["_id"]
        original_id = ObjectId()
        requested_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
        change = {
            "_id": original_id, "target_collection": "nations", "target": ObjectId(),
            "change_type": "Update", "requester": player_id, "time_requested": requested_time,
            "request_reason": "original reason", "target_display_name": "Testland",
            "referenced_discord_links": ["https://discord.com/channels/1/2/3"],
        }
        new_id = ch._spin_off_remaining_change(change, {"name": "Old"}, {"name": "New"})

        spun_off = db_with_players["changes"].find_one({"_id": new_id})
        assert spun_off["status"] == "Pending"
        assert spun_off["split_from"] == original_id
        assert spun_off["requester"] == player_id
        assert spun_off["request_reason"] == "original reason"
        assert spun_off["target_display_name"] == "Testland"
        assert spun_off["referenced_discord_links"] == ["https://discord.com/channels/1/2/3"]
        assert spun_off["before_requested_data"] == {"name": "Old"}
        assert spun_off["after_requested_data"] == {"name": "New"}


# ---------------------------------------------------------------------------
# Partial approval/deny/revert — end-to-end through the public functions.
# ---------------------------------------------------------------------------

class TestPartialApproveChange:
    def test_selected_field_applied_unselected_field_left_pending(
        self, db_with_players, patch_helpers, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({
            "name": "N", "money": 10, "wood": 10,
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10},
            after={"money": 20, "wood": 50},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id, selected_paths=["money"])

        assert result is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["money"] == 20     # selected -- applied
        assert nation["wood"] == 10      # deselected -- left untouched

        original = db_with_players["changes"].find_one({"_id": change_id})
        assert original["status"] == "Approved"
        assert original["partial"] is True
        assert original["before_implemented_data"] == {"money": 10}
        assert original["after_implemented_data"] == {"money": 20}

        split = db_with_players["changes"].find_one({"_id": original["split_into"]})
        assert split is not None
        assert split["status"] == "Pending"
        assert split["split_from"] == change_id
        assert split["before_requested_data"] == {"wood": 10}
        assert split["after_requested_data"] == {"wood": 50}

    def test_full_selection_behaves_like_whole_change_approval(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "Renamed"},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id, selected_paths=["name"])

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "Renamed"
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Approved"
        assert "partial" not in change or not change["partial"]
        assert "split_into" not in change


class TestPartialDenyChange:
    def test_selected_field_denied_unselected_field_still_pending(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10},
            after={"money": 20, "wood": 50},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.deny_change(change_id, selected_paths=["money"])

        assert result is True
        original = db_with_players["changes"].find_one({"_id": change_id})
        assert original["status"] == "Rejected"
        assert original["partial"] is True
        assert original["before_requested_data"] == {"money": 10}
        assert original["after_requested_data"] == {"money": 20}

        split = db_with_players["changes"].find_one({"_id": original["split_into"]})
        assert split["status"] == "Pending"
        assert split["before_requested_data"] == {"wood": 10}
        assert split["after_requested_data"] == {"wood": 50}


class TestPartialRevertChange:
    def test_selected_unit_reverted_unselected_unit_stays_applied(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {
            "name": "TestNation", "money": 20, "wood": 50,
        }})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10}, after={"money": 20, "wood": 50},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"money": 10, "wood": 10},
            "after_implemented_data": {"money": 20, "wood": 50},
        }})

        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.revert_change(change_id, selected_paths=["money"])

        assert result is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["money"] == 10     # selected -- reverted
        assert nation["wood"] == 50      # deselected -- stays at the approved value

        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Partially Reverted"
        assert change["reverted_units"] == ["money"]

    def test_partially_reverted_change_cannot_be_reverted_again(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {
            "name": "TestNation", "money": 20, "wood": 50,
        }})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10}, after={"money": 20, "wood": 50},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"money": 10, "wood": 10},
            "after_implemented_data": {"money": 20, "wood": 50},
        }})
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            assert ch.revert_change(change_id, selected_paths=["money"]) is True
            # Second attempt: status is now "Partially Reverted", not
            # "Approved" -- rejected by the existing status guard.
            result = ch.revert_change(change_id, selected_paths=["wood"])

        assert result is False
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Partially Reverted"

    def test_full_selection_behaves_like_whole_revert(
        self, db_with_players, nation_id, patch_helpers, flask_app
    ):
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "Renamed"}})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "Renamed"},
        )
        db_with_players["changes"].update_one({"_id": change_id}, {"$set": {
            "status": "Approved",
            "before_implemented_data": {"name": "TestNation"},
            "after_implemented_data": {"name": "Renamed"},
        }})
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.revert_change(change_id, selected_paths=["name"])

        assert result is True
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "TestNation"
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Reverted"
        assert "reverted_units" not in change


class TestPartialForceApproveChange:
    def test_selected_field_applied_rest_spun_off(self, db_with_players, patch_helpers, flask_app):
        nation_id = db_with_players["nations"].insert_one({
            "name": "N", "money": 10, "wood": 10,
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10}, after={"money": 20, "wood": 50},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.force_approve_change(change_id, selected_paths=["money"])

        assert result is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["money"] == 20
        assert nation["wood"] == 10

        original = db_with_players["changes"].find_one({"_id": change_id})
        assert original["partial"] is True
        split = db_with_players["changes"].find_one({"_id": original["split_into"]})
        assert split["status"] == "Pending"
        assert split["after_requested_data"] == {"wood": 50}


# ---------------------------------------------------------------------------
# Partial approval of a nested dict field ("stockpiles.stone" vs
# "stockpiles.wood") — the same split-on-apply unit addressing extended to
# recurse into nested dicts the way keep_only_differences_dict already
# does, rather than only top-level keys and ID-keyed list items.
# ---------------------------------------------------------------------------

class TestListChangeUnitPathsNestedDict:
    def test_nested_dict_produces_one_unit_per_sub_key(self):
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        paths = ch._list_change_unit_paths(before, after)
        assert set(paths) == {"stockpiles.wood", "stockpiles.stone"}

    def test_brand_new_nested_dict_is_still_addressable_by_sub_key(self):
        before = {}
        after = {"stockpiles": {"wood": 10, "stone": 5}}
        paths = ch._list_change_unit_paths(before, after)
        assert set(paths) == {"stockpiles.wood", "stockpiles.stone"}

    def test_deeply_nested_dict_recurses_fully(self):
        # _list_change_unit_paths (like _partition_units) assumes its input
        # is already diffed -- i.e. only the keys that actually changed are
        # present, exactly as keep_only_differences_dict already produces
        # for before_requested_data/after_requested_data. An unchanged
        # sub-key like "d" below would never actually be present in real
        # stored diff data.
        before = {"a": {"b": {"c": 1}}}
        after = {"a": {"b": {"c": 9}}}
        paths = ch._list_change_unit_paths(before, after)
        assert paths == ["a.b.c"]


class TestUnitSelectedNestedDict:
    def test_exact_dotted_path_match(self):
        assert ch._unit_selected("stockpiles.stone", {"stockpiles.stone"}) is True

    def test_selecting_the_parent_key_selects_every_sub_key(self):
        assert ch._unit_selected("stockpiles.stone", {"stockpiles"}) is True
        assert ch._unit_selected("stockpiles.wood", {"stockpiles"}) is True

    def test_sibling_not_selected(self):
        assert ch._unit_selected("stockpiles.wood", {"stockpiles.stone"}) is False

    def test_deep_ancestor_selects_descendant(self):
        assert ch._unit_selected("a.b.c", {"a"}) is True
        assert ch._unit_selected("a.b.c", {"a.b"}) is True
        assert ch._unit_selected("a.b.c", {"a.x"}) is False


class TestPartitionUnitsNestedDict:
    def test_stone_selected_wood_deferred(self):
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"stockpiles.stone"})
        assert sel_b == {"stockpiles": {"stone": 5}}
        assert sel_a == {"stockpiles": {"stone": 20}}
        assert rem_b == {"stockpiles": {"wood": 10}}
        assert rem_a == {"stockpiles": {"wood": 50}}

    def test_parent_key_selection_selects_whole_nested_dict(self):
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(before, after, {"stockpiles"})
        assert sel_b == before
        assert sel_a == after
        assert rem_b == {} and rem_a == {}

    def test_mixed_scalar_and_nested_dict_fields(self):
        before = {"money": 10, "stockpiles": {"wood": 10, "stone": 5}}
        after = {"money": 20, "stockpiles": {"wood": 50, "stone": 20}}
        sel_b, sel_a, rem_b, rem_a = ch._partition_units(
            before, after, {"money", "stockpiles.stone"}
        )
        assert sel_b == {"money": 10, "stockpiles": {"stone": 5}}
        assert sel_a == {"money": 20, "stockpiles": {"stone": 20}}
        assert rem_b == {"stockpiles": {"wood": 10}}
        assert rem_a == {"stockpiles": {"wood": 50}}


class TestApplySelectedUnitsNestedDict:
    def test_stone_applied_wood_stays_at_live_value(self):
        existing = {"stockpiles": {"wood": 999, "stone": 5}}
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"stockpiles.stone"}
        )
        assert final["stockpiles"]["stone"] == 20    # selected -- applied
        assert final["stockpiles"]["wood"] == 999    # deselected -- stays live
        assert rem_a == {"stockpiles": {"wood": 50}}

    def test_both_sub_keys_selected_matches_full_merge(self):
        existing = {"stockpiles": {"wood": 999, "stone": 5}}
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"stockpiles.wood", "stockpiles.stone"}
        )
        assert final == ch.deep_merge(existing, after)
        assert rem_b == {} and rem_a == {}

    def test_deselected_brand_new_nested_subkey_is_dropped(self):
        existing = {"stockpiles": {"wood": 10}}
        before = {"stockpiles": {"wood": 10}}
        after = {"stockpiles": {"wood": 50, "stone": 99}}   # "stone" is brand new
        final, sel_b, sel_a, rem_b, rem_a = ch._apply_selected_units(
            existing, before, after, {"stockpiles.wood"}
        )
        assert "stone" not in final["stockpiles"]
        assert rem_a == {"stockpiles": {"stone": 99}}


class TestPartialApproveChangeNestedDict:
    def test_stone_approved_wood_deferred_to_spun_off_change(
        self, db_with_players, patch_helpers, flask_app
    ):
        nation_id = db_with_players["nations"].insert_one({
            "name": "N", "stockpiles": {"wood": 10, "stone": 5},
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"stockpiles": {"wood": 10, "stone": 5}},
            after={"stockpiles": {"wood": 50, "stone": 20}},
        )
        with flask_app.test_request_context("/"):
            from flask import g
            g.user = {"id": _ADMIN_DISCORD_ID}
            result = ch.approve_change(change_id, selected_paths=["stockpiles.stone"])

        assert result is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["stockpiles"]["stone"] == 20    # selected -- applied
        assert nation["stockpiles"]["wood"] == 10     # deselected -- untouched

        original = db_with_players["changes"].find_one({"_id": change_id})
        assert original["status"] == "Approved"
        assert original["partial"] is True
        assert original["after_implemented_data"] == {"stockpiles": {"stone": 20}}

        split = db_with_players["changes"].find_one({"_id": original["split_into"]})
        assert split["status"] == "Pending"
        assert split["before_requested_data"] == {"stockpiles": {"wood": 10}}
        assert split["after_requested_data"] == {"stockpiles": {"wood": 50}}


# ---------------------------------------------------------------------------
# flatten_change_units
#
# Like _list_change_unit_paths, but also carries each unit's value — the
# AI reviewer (helpers/ai_review_helpers.py) needs this to show the model
# what's actually being judged, not just the address of each unit.
# ---------------------------------------------------------------------------

class TestFlattenChangeUnits:
    def test_whole_key_units_carry_values(self):
        before = {"money": 10, "name": "Old"}
        after = {"money": 20, "name": "New"}
        units = ch.flatten_change_units(before, after)
        by_path = {u["path"]: u for u in units}
        assert by_path["money"] == {"path": "money", "before": 10, "after": 20}
        assert by_path["name"] == {"path": "name", "before": "Old", "after": "New"}

    def test_nested_dict_sub_keys(self):
        before = {"stockpiles": {"wood": 10, "stone": 5}}
        after = {"stockpiles": {"wood": 50, "stone": 20}}
        units = ch.flatten_change_units(before, after)
        by_path = {u["path"]: u for u in units}
        assert by_path["stockpiles.wood"] == {"path": "stockpiles.wood", "before": 10, "after": 50}
        assert by_path["stockpiles.stone"] == {"path": "stockpiles.stone", "before": 5, "after": 20}

    def test_list_items_updated_and_added(self):
        before = {"districts": [{"_id": "a", "x": 1}]}
        after = {"districts": [{"_id": "a", "x": 9}, {"_id": "b", "x": 2}]}
        units = ch.flatten_change_units(before, after)
        by_path = {u["path"]: u for u in units}
        assert by_path["districts[id=a]"]["before"] == {"_id": "a", "x": 1}
        assert by_path["districts[id=a]"]["after"] == {"_id": "a", "x": 9}
        assert by_path["districts[id=b]"]["before"] is None
        assert by_path["districts[id=b]"]["after"] == {"_id": "b", "x": 2}

    def test_list_item_removed_has_no_after_value(self):
        # An empty after-list doesn't qualify as ID-keyed (_all_have_ids
        # requires a non-empty list), so a surviving sibling is needed for
        # the per-item removal path to apply rather than the whole-field one.
        # "b" is carried through unchanged -- keep_only_differences_list's
        # ID-based branch always stores the FULL after list, not just
        # changed items, so every surviving item is still its own unit.
        before = {"districts": [{"_id": "a", "x": 1}, {"_id": "b", "x": 2}]}
        after = {"districts": [{"_id": "b", "x": 2}]}
        units = ch.flatten_change_units(before, after)
        by_path = {u["path"]: u for u in units}
        assert by_path["districts[id=a]"] == {"path": "districts[id=a]", "before": {"_id": "a", "x": 1}, "after": None}
        assert by_path["districts[id=b]"] == {"path": "districts[id=b]", "before": {"_id": "b", "x": 2}, "after": {"_id": "b", "x": 2}}

    def test_empty_data_returns_empty_list(self):
        assert ch.flatten_change_units({}, {}) == []


# ---------------------------------------------------------------------------
# approve_change_as
#
# The non-interactive approval entry point the AI reviewer uses — no
# g.user/is_admin dependency, otherwise identical to approve_change.
# ---------------------------------------------------------------------------

class TestApproveChangeAs:
    def test_approves_with_a_given_approver_no_flask_context(self, db_with_players, nation_id, patch_helpers):
        approver = db_with_players["players"].find_one({"name": "AdminUser"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "Renamed"},
        )
        approved, error = ch.approve_change_as(change_id, approver)

        assert approved is True
        assert error is None
        assert db_with_players["nations"].find_one({"_id": nation_id})["name"] == "Renamed"
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["approver"] == approver["_id"]
        assert change["status"] == "Approved"

    def test_partial_selected_paths_supported(self, db_with_players, patch_helpers):
        approver = db_with_players["players"].find_one({"name": "AdminUser"})
        nation_id = db_with_players["nations"].insert_one({
            "name": "N", "money": 10, "wood": 10,
        }).inserted_id
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"money": 10, "wood": 10}, after={"money": 20, "wood": 50},
        )
        approved, error = ch.approve_change_as(change_id, approver, selected_paths=["money"])

        assert approved is True
        nation = db_with_players["nations"].find_one({"_id": nation_id})
        assert nation["money"] == 20
        assert nation["wood"] == 10   # deferred to a spun-off Pending change

    def test_returns_false_and_message_on_rejection(self, db_with_players, nation_id, patch_helpers):
        approver = db_with_players["players"].find_one({"name": "AdminUser"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "RenamedNation"},
        )
        db_with_players["nations"].update_one({"_id": nation_id}, {"$set": {"name": "ChangedExternally"}})

        approved, error = ch.approve_change_as(change_id, approver)

        assert approved is False
        assert error is not None
        change = db_with_players["changes"].find_one({"_id": change_id})
        assert change["status"] == "Pending"

    def test_skips_its_own_tick_locked_check_when_session_is_provided(self, db_with_players, nation_id, patch_helpers):
        # Providing a session means the caller already owns the
        # transaction (and is responsible for its own is_tick_locked()
        # check before opening it) -- confirmed here via mocking, since a
        # real mongomock session isn't available to pass through.
        approver = db_with_players["players"].find_one({"name": "AdminUser"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "Renamed"},
        )
        sentinel_session = object()
        with patch.object(ch, "is_tick_locked", return_value=True) as mock_locked, \
             patch.object(ch, "_approve_change_in_session", return_value=True) as mock_approve:
            approved, error = ch.approve_change_as(change_id, approver, session=sentinel_session)

        mock_locked.assert_not_called()
        mock_approve.assert_called_once_with(change_id, approver, sentinel_session, None)
        assert approved is True
        assert error is None

    def test_tick_locked_blocks_when_no_session_provided(self, db_with_players, nation_id, patch_helpers):
        approver = db_with_players["players"].find_one({"name": "AdminUser"})
        change_id = _insert_pending_change(
            db_with_players, "Update", nation_id,
            before={"name": "TestNation"}, after={"name": "Renamed"},
        )
        with patch.object(ch, "is_tick_locked", return_value=True):
            approved, error = ch.approve_change_as(change_id, approver)
        assert approved is False
        assert error == "tick_locked"


class TestLogNationRecalculationTiming:
    """2026-12-08: recalculating a nation was still slow on the live site
    after several rounds of code-level fixes, with no way to see which
    specific nation/phase was slow in production rather than against a
    local copy of the data. _log_nation_recalculation_timing prints one
    line per recalculation (grep `heroku logs` for "RECALC_TIMING")."""

    def test_prints_nation_total_and_phases_sorted_slowest_first(self, capsys):
        nation = {"name": "Khanya", "_id": "abc123"}
        instrumentation = {"slow_phase_ms": 100.4, "fast_phase_ms": 2.1, "medium_phase_ms": 40.0}

        ch._log_nation_recalculation_timing(nation, 142.5, instrumentation)

        out = capsys.readouterr().out
        assert "RECALC_TIMING" in out
        assert "nation='Khanya'" in out
        assert "id=abc123" in out
        assert "total_ms=142" in out
        assert out.index("slow_phase_ms") < out.index("medium_phase_ms") < out.index("fast_phase_ms"), (
            "phases must be listed slowest-first so the dominant cost is easy to spot in logs"
        )

    def test_limits_to_the_six_slowest_phases(self, capsys):
        nation = {"name": "Many Phases"}
        instrumentation = {f"phase_{i}_ms": float(i) for i in range(10)}

        ch._log_nation_recalculation_timing(nation, 50.0, instrumentation)

        out = capsys.readouterr().out
        for i in range(4, 10):
            assert f"phase_{i}_ms" in out
        for i in range(0, 4):
            assert f"phase_{i}_ms" not in out, "only the top 6 phases should be logged, not every one"

    def test_reports_background_context_outside_a_request(self, capsys):
        ch._log_nation_recalculation_timing({"name": "Test Nation"}, 10.0, {})
        out = capsys.readouterr().out
        assert "context=background" in out

    def test_reports_request_context_inside_a_request(self, capsys, flask_app):
        with flask_app.test_request_context("/"):
            ch._log_nation_recalculation_timing({"name": "Test Nation"}, 10.0, {})
        out = capsys.readouterr().out
        assert "context=request" in out


class TestCalculateAndAttachFieldsLogsNationRecalcTiming:
    def test_logs_once_with_real_instrumentation_from_calculate_all_fields(self, capsys):
        """Integration check that _calculate_and_attach_fields actually
        wires instrumentation through to calculate_all_fields and logs
        the real result, not just that the logging helper itself works in
        isolation."""
        def _fake_calculate_all_fields(target, schema, target_data_type, return_breakdowns=False, instrumentation=None):
            if instrumentation is not None:
                instrumentation["fake_phase_ms"] = 5.0
            return ({"name": target.get("name")}, {}) if return_breakdowns else {"name": target.get("name")}

        target = {"name": "Khanya", "_id": "abc", "districts": []}
        with patch.object(ch, "calculate_all_fields", side_effect=_fake_calculate_all_fields), \
             patch.object(ch, "category_data", {"nations": {"schema": {"properties": {}}, "singularName": "Nation"}}), \
             patch.object(ch, "_ensure_starting_techs", lambda t: None), \
             patch.object(ch, "purge_invalid_district_jobs", lambda t, j: None), \
             patch.object(ch, "_update_tech_costs", lambda t: None), \
             patch("calculations.visibility.collect_visibility_modifiers", return_value={}):
            ch._calculate_and_attach_fields("nations", target)

        out = capsys.readouterr().out
        assert "RECALC_TIMING nation='Khanya'" in out
        assert "fake_phase_ms" in out

    def test_does_not_log_for_non_nation_data_types(self, capsys):
        """Merchants/mercenaries/etc. don't hit the admin-range/external-
        requirements hotspots this is meant to diagnose — no need to log
        them."""
        with patch.object(ch, "calculate_all_fields", return_value={"name": "Some Merchant"}), \
             patch.object(ch, "category_data", {"merchants": {"schema": {"properties": {}}, "singularName": "Merchant"}}), \
             patch("calculations.visibility.collect_visibility_modifiers", return_value={}):
            ch._calculate_and_attach_fields("merchants", {"name": "Some Merchant", "_id": "m1"})

        out = capsys.readouterr().out
        assert "RECALC_TIMING" not in out
