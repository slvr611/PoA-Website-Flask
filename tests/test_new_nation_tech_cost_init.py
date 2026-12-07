"""
Regression test for a real production incident: a newly-created nation
("The Firenzian-Flow Accord") had every one of its techs' `cost` field
stored as 0 instead of the tech's real base cost.

Root cause: on the "New Nation" page (routes/data_item_routes.py's generic
data_item_new, which calls form_generator.get_form("nations", schema) with
no item), NationForm.create_form's no-formdata/no-nation branch just built
a bare form_class() with no population step at all — OverallTechDict's own
load_form_from_item (which calls IndividualTechDict.initialize_cost to
compute each tech's real base cost from json_data["tech"]) was never
called. Every tech's `cost` field was left at IndividualTechDict's raw
WTForms default of 0, which was then rendered into the hidden
"technologies-<tech>-cost" input, submitted verbatim on nation creation,
and saved as the new nation's permanent per-tech cost.

Consequence: with `cost` stuck at 0 for every tech, helpers/tick_helpers.py's
nation_tech_tick unlock check (`invested >= cost`) is trivially satisfied
for every tech from the very first real tick onward (invested defaults to
0, and 0 >= 0) -- so ALL of a brand-new nation's techs "complete"
simultaneously in that one tick, each independently triggering its own
"has researched" line AND its own resource_windfall_on_tech_researched
roll, looking exactly like a flood of undeserved windfalls rather than one
for the tech actually finished that tick.

Fixed by having OverallTechDict.load_form_from_item tolerate a falsy
`nation` (treating it as {} -- no modifiers) instead of returning
immediately, and having NationForm.create_form's bare form_class() branch
(no nation, no formdata -- the "New Nation" page) explicitly call it.
"""
from app_core import category_data, json_data
from forms import form_generator, OverallTechDict


def _nations_schema():
    return category_data["nations"]["schema"]


class TestOverallTechDictLoadFormFromItemToleratesNoNation:
    def test_none_nation_still_initializes_real_base_costs(self, flask_app):
        with flask_app.test_request_context("/nations/new"):
            OverallTechDict.create_form_class()
            sub_form = OverallTechDict()
            sub_form.load_form_from_item(None, {})

            for tech_id, tech_def in json_data["tech"].items():
                field = getattr(sub_form, tech_id, None)
                if field is None:
                    continue
                assert field.form.cost.data == tech_def.get("cost", 0), (
                    f"{tech_id}'s cost was not initialized to its real base cost"
                )

    def test_empty_dict_nation_behaves_the_same_as_none(self, flask_app):
        with flask_app.test_request_context("/nations/new"):
            OverallTechDict.create_form_class()
            sub_form = OverallTechDict()
            sub_form.load_form_from_item({}, {})

            for tech_id, tech_def in json_data["tech"].items():
                field = getattr(sub_form, tech_id, None)
                if field is None:
                    continue
                assert field.form.cost.data == tech_def.get("cost", 0)


class TestNewNationFormInitializesTechCosts:
    def test_new_nation_page_does_not_leave_every_tech_cost_at_zero(self, flask_app):
        """Reproduces the exact "New Nation" page path: no item, no
        formdata -- form_generator.get_form("nations", schema)."""
        schema = _nations_schema()

        with flask_app.test_request_context("/nations/new"):
            form = form_generator.get_form("nations", schema)

            zero_cost_techs = [
                tech_id for tech_id, tech_def in json_data["tech"].items()
                if tech_def.get("cost", 0) > 0
                and getattr(form.technologies.form, tech_id).form.cost.data == 0
            ]
        assert zero_cost_techs == [], (
            f"These techs with a real base cost were left at 0: {zero_cost_techs}"
        )

    def test_a_real_base_cost_of_zero_is_still_correct(self, flask_app):
        """A tech that genuinely costs 0 (e.g. a free Starting tech) must
        still read back as 0 -- this isn't about banning zero, only about
        not leaving every OTHER tech stuck there too."""
        schema = _nations_schema()
        free_techs = [t for t, d in json_data["tech"].items() if d.get("cost", 0) == 0]
        if not free_techs:
            return
        with flask_app.test_request_context("/nations/new"):
            form = form_generator.get_form("nations", schema)
            for tech_id in free_techs:
                assert getattr(form.technologies.form, tech_id).form.cost.data == 0
