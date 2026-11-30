"""
Unit recruitment discounts (calculate_unit_recruitment_discount) and the
nation page's Cost tooltip rows (build_recruitment_cost_breakdown).

Discount keys (positive = cheaper, negative = pricier):
  unit_recruitment_discount                         -- every unit
  land_unit_discount / naval_unit_discount          -- one domain (support = land)
  unit_recruitment_discount_during_offensive_war    -- only while Attacker in a live war
  member_land_unit_discount / member_naval_unit_discount  -- markets.json market_type laws
The summed discount is capped at 50%.
"""
import pytest
from bson import ObjectId

import calculations.field_calculations as fc


@pytest.fixture
def db(monkeypatch, mock_mongo, test_db):
    monkeypatch.setattr(fc, "mongo", mock_mongo)
    test_db.global_modifiers.insert_one({"name": "global_modifiers", "session_counter": 10})
    return test_db


def _nation(**extra):
    return {"_id": ObjectId(), "name": "Testland", **extra}


def _tagged(label, **mods):
    return {"label": label, "modifiers": mods}


class TestDiscountSummingAndScope:
    def test_generic_discount_applies_to_every_domain(self, db):
        src = {"unit_recruitment_discount": 0.1}
        tagged = [_tagged("Law: A", unit_recruitment_discount=0.1)]
        for unit_type in ("land", "naval", "support"):
            d, sources = fc.calculate_unit_recruitment_discount(_nation(), unit_type, [src], tagged)
            assert d == pytest.approx(0.1)
            assert sources == [{"label": "Law: A", "value": pytest.approx(0.1)}]

    def test_naval_only_discount_skips_land_and_support(self, db):
        src = {"naval_unit_discount": 0.2}
        tagged = [_tagged("District: Port (Synergy)", naval_unit_discount=0.2)]
        assert fc.calculate_unit_recruitment_discount(_nation(), "naval", [src], tagged)[0] == pytest.approx(0.2)
        assert fc.calculate_unit_recruitment_discount(_nation(), "land", [src], tagged)[0] == 0
        assert fc.calculate_unit_recruitment_discount(_nation(), "support", [src], tagged)[0] == 0

    def test_land_only_discount_covers_support_units(self, db):
        src = {"land_unit_discount": 0.2}
        tagged = [_tagged("Tech: Drill", land_unit_discount=0.2)]
        assert fc.calculate_unit_recruitment_discount(_nation(), "support", [src], tagged)[0] == pytest.approx(0.2)
        assert fc.calculate_unit_recruitment_discount(_nation(), "naval", [src], tagged)[0] == 0

    def test_negative_discount_is_a_markup_and_uncapped(self, db):
        src = {"unit_recruitment_discount": -1}
        d, _ = fc.calculate_unit_recruitment_discount(_nation(), "land", [src], [_tagged("Funding: Extreme", unit_recruitment_discount=-1)])
        assert d == -1

    def test_total_is_capped_at_50_percent(self, db):
        srcs = [{"unit_recruitment_discount": 0.35}, {"land_unit_discount": 0.3}]
        tagged = [_tagged("A", unit_recruitment_discount=0.35), _tagged("B", land_unit_discount=0.3)]
        d, sources = fc.calculate_unit_recruitment_discount(_nation(), "land", srcs, tagged)
        assert d == 0.5
        assert sum(s["value"] for s in sources) == pytest.approx(0.65)

    def test_untagged_remainder_shows_as_other(self, db):
        src = {"unit_recruitment_discount": 0.3}
        d, sources = fc.calculate_unit_recruitment_discount(_nation(), "land", [src], [_tagged("A", unit_recruitment_discount=0.1)])
        assert d == pytest.approx(0.3)
        assert {"label": "Other", "value": pytest.approx(0.2)} in sources


class TestOffensiveWarDiscount:
    def _war(self, db, nation, stance, declared=5, ended=None):
        war_id = db.wars.insert_one({"session_declared": declared, "session_ended": ended}).inserted_id
        db.war_links.insert_one({"participant": str(nation["_id"]), "war": str(war_id), "stance": stance})

    SRC = {"unit_recruitment_discount": 0.05, "unit_recruitment_discount_during_offensive_war": 0.05}
    TAGGED = [_tagged("Diplomatic Stance: Belligerent", unit_recruitment_discount=0.05, unit_recruitment_discount_during_offensive_war=0.05)]

    def test_applies_while_attacking(self, db):
        n = _nation()
        self._war(db, n, "Attacker")
        d, sources = fc.calculate_unit_recruitment_discount(n, "land", [self.SRC], self.TAGGED)
        assert d == pytest.approx(0.1)
        assert sources[0]["label"].endswith("(incl. offensive war)")

    def test_not_applied_when_only_defending(self, db):
        n = _nation()
        self._war(db, n, "Defender")
        assert fc.calculate_unit_recruitment_discount(n, "land", [self.SRC], self.TAGGED)[0] == pytest.approx(0.05)

    def test_not_applied_for_ended_war(self, db):
        n = _nation()
        self._war(db, n, "Attacker", ended=8)
        assert fc.calculate_unit_recruitment_discount(n, "land", [self.SRC], self.TAGGED)[0] == pytest.approx(0.05)


class TestMarketMembershipDiscount:
    def _join(self, db, nation, market_type, name):
        mid = db.markets.insert_one({"name": name, "market_type": market_type}).inserted_id
        db.market_links.insert_one({"member": str(nation["_id"]), "market": str(mid)})

    def test_militant_market_discounts_land_not_naval(self, db):
        n = _nation()
        self._join(db, n, "Militant", "Iron League")
        d, sources = fc.calculate_unit_recruitment_discount(n, "land", [{}], [])
        assert d == pytest.approx(0.1)
        assert sources == [{"label": "Market: Iron League (Militant)", "value": pytest.approx(0.1)}]
        n2 = _nation()
        self._join(db, n2, "Militant", "Iron League 2")
        assert fc.calculate_unit_recruitment_discount(n2, "naval", [{}], [])[0] == 0

    def test_maritime_market_discounts_naval(self, db):
        n = _nation()
        self._join(db, n, "Maritime", "Sea Compact")
        assert fc.calculate_unit_recruitment_discount(n, "naval", [{}], [])[0] == pytest.approx(0.1)


class TestApplyAndBreakdown:
    def test_rounding(self):
        assert fc.apply_recruitment_discount(155, 0.25) == 117  # 116.25 -> up when cheaper
        assert fc.apply_recruitment_discount(155, -0.25) == 193  # 193.75 -> down when pricier
        assert fc.apply_recruitment_discount(200, 0.5) == 100
        assert fc.apply_recruitment_discount(200, 0) == 200

    def test_breakdown_rows_with_cap(self):
        sources = [{"label": "A", "value": 0.35}, {"label": "Market: X (Militant)", "value": 0.3}]
        rows = fc.build_recruitment_cost_breakdown(200, 100, 0.5, sources)
        assert rows == [
            {"label": "Base", "value": "$200"},
            {"label": "A", "value": "35% off"},
            {"label": "Market: X (Militant)", "value": "30% off"},
            {"label": "Before Cap", "value": "65% off"},
            {"label": "Cap", "value": "50% off max"},
            {"label": "Total", "value": "$100 (50% off)"},
        ]

    def test_breakdown_markup_and_no_discount(self):
        rows = fc.build_recruitment_cost_breakdown(200, 300, -0.5, [{"label": "Funding: Substantial", "value": -0.5}])
        assert {"label": "Funding: Substantial", "value": "+50% cost"} in rows
        assert rows[-1] == {"label": "Total", "value": "$300 (+50% cost)"}
        assert fc.build_recruitment_cost_breakdown(200, 200, 0, []) == [
            {"label": "Base", "value": "$200"}, {"label": "Total", "value": "$200"},
        ]


class TestRulerTitleDiscountReachesNation:
    """positive/negative_titles.json's recruitment titles use the nation_
    prefix so a ruler's title reaches their nation's modifier totals (via
    nations.json external_calculation_requirements.rulers) and its tooltip."""

    @pytest.mark.parametrize("title, expected", [
        ("the_adept", 0.15), ("the_journeyman", 0.25), ("the_master", 0.35),
        ("the_untrained", -0.10), ("the_amateur", -0.15), ("the_incapable", -0.25),
    ])
    def test_title_maps_to_nation_discount(self, title, expected):
        mods = fc.calculate_title_modifiers([title], "nation", {})
        assert mods == {"unit_recruitment_discount": pytest.approx(expected)}

    def test_ruler_title_in_external_totals_and_tooltip(self, db, monkeypatch):
        from app_core import category_data
        monkeypatch.setitem(category_data["characters"], "database", db["characters"])
        monkeypatch.setitem(category_data["nations"], "database", db["nations"])
        nation = _nation()
        db.nations.insert_one(dict(nation))
        db.characters.insert_one({"_id": ObjectId(), "name": "Test Ruler", "ruling_nation_org": str(nation["_id"]),
                                  "positive_titles": ["the_master"], "negative_titles": []})
        schema = category_data["nations"]["schema"]

        external = fc.collect_external_requirements(nation, schema, "nation")
        total = sum(e.get("unit_recruitment_discount", 0) for e in external)
        assert total == pytest.approx(0.35)

        tagged = fc._build_unit_tagged_sources(nation, schema, {})
        d, sources = fc.calculate_unit_recruitment_discount(
            nation, "land", [{"unit_recruitment_discount": total}], tagged)
        assert d == pytest.approx(0.35)
        assert sources == [{"label": "Ruler: Test Ruler (Titles)", "value": pytest.approx(0.35)}]
