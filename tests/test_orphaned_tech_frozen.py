"""
Regression test for a real production incident ("The Firenzian-Flow
Accord"): a nation carried ~60 tech entries retired by a past tech-tree
overhaul (json-data/tech.json) that are no longer in json_data["tech"] at
all. Those orphaned entries sat at `cost: 0`, `researched: False`, with no
`invested` -- so helpers/tick_helpers.py's nation_tech_tick unlock check
(`invested (0) >= cost (0)`) was trivially satisfied for every single one
of them, forever, since nothing about an orphaned entry (no form field
exists for a retired tech) ever changes it again.

The first real tick to run on such a nation would have completed all ~60
of them AT ONCE, each independently triggering its own "has researched"
line and its own resource_windfall_on_tech_researched roll -- looking like
a flood of retroactive windfalls for everything the nation had "already
researched", rather than just the one tech actually finished that tick.

Fixed by having nation_tech_tick skip any tech key not present in the
current json_data["tech"] entirely -- an orphaned/retired tech is now
frozen as-is and can never complete or grant a windfall.
"""
from unittest.mock import patch

import helpers.tick_helpers as th

_FAKE_JSON_DATA = {
    "tech": {"bronze_working": {"display_name": "Bronze Working", "cost": 10}},
    "general_resources": [{"key": "wood", "name": "Wood"}],
}


class TestOrphanedTechIsFrozen:
    def test_orphaned_tech_at_zero_cost_does_not_auto_complete(self, test_db):
        """The exact production shape: a retired tech key, cost 0,
        researched False, no invested at all."""
        old_nation = {
            "name": "Testland",
            "technologies": {
                "retired_tech": {"investing": 0, "cost": 0, "researched": False},
                "bronze_working": {"investing": 0, "invested": 0, "cost": 10},
            },
            "resource_production": {}, "resource_consumption": {},
        }
        new_nation = dict(old_nation)
        with patch("helpers.tick_helpers.json_data", _FAKE_JSON_DATA):
            full_result, windfall_result = th.nation_tech_tick(old_nation, new_nation, {})

        assert full_result == ""
        assert windfall_result == ""
        assert new_nation["technologies"]["retired_tech"]["researched"] is False

    def test_many_orphaned_techs_produce_no_windfall_even_with_a_modifier_set(self, test_db):
        """Reproduces the actual incident at scale: many orphaned entries,
        plus a nation-level resource_windfall_on_tech_researched modifier
        that would have fired once per orphaned tech if the guard were
        missing."""
        old_nation = {
            "name": "Testland",
            "technologies": {
                f"retired_tech_{i}": {"investing": 0, "cost": 0, "researched": False}
                for i in range(60)
            },
            "resource_production": {}, "resource_consumption": {},
            "resource_windfall_on_tech_researched": 2,
        }
        new_nation = dict(old_nation)
        with patch("helpers.tick_helpers.json_data", _FAKE_JSON_DATA), \
             patch("helpers.tick_helpers.random.choice", return_value="wood"):
            full_result, windfall_result = th.nation_tech_tick(old_nation, new_nation, {})

        assert full_result == ""
        assert windfall_result == ""
        assert all(not v["researched"] for v in new_nation["technologies"].values())

    def test_a_current_tech_still_completes_normally_alongside_orphaned_ones(self, test_db):
        """The guard must not affect real, current techs -- only ones
        missing from json_data["tech"] entirely."""
        old_nation = {
            "name": "Testland",
            "technologies": {
                "retired_tech": {"investing": 0, "cost": 0, "researched": False},
                "bronze_working": {"investing": 10, "invested": 0, "cost": 10},
            },
            "resource_production": {}, "resource_consumption": {},
        }
        new_nation = dict(old_nation)
        with patch("helpers.tick_helpers.json_data", _FAKE_JSON_DATA):
            full_result, windfall_result = th.nation_tech_tick(old_nation, new_nation, {})

        assert "Testland has researched Bronze Working" in full_result
        assert new_nation["technologies"]["bronze_working"]["researched"] is True
        assert new_nation["technologies"]["retired_tech"]["researched"] is False

    def test_investing_on_an_orphaned_tech_is_also_left_untouched(self, test_db):
        """Belt-and-suspenders: even if an orphaned entry somehow still
        carries a stray `investing` value, the guard skips it before the
        investing->invested accumulation step too."""
        old_nation = {
            "name": "Testland",
            "technologies": {
                "retired_tech": {"investing": 5, "invested": 0, "cost": 0, "researched": False},
            },
            "resource_production": {}, "resource_consumption": {},
        }
        new_nation = dict(old_nation)
        with patch("helpers.tick_helpers.json_data", _FAKE_JSON_DATA):
            th.nation_tech_tick(old_nation, new_nation, {})

        assert new_nation["technologies"]["retired_tech"]["investing"] == 5
        assert new_nation["technologies"]["retired_tech"]["invested"] == 0
