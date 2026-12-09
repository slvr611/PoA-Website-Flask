"""Tests for the tick_status heartbeat added to _run_tick_guarded.

Context: a tick got stuck for ~7.5 hours (2026-09-15/16) and produced no
summary at all — success or failure — so there was no way to tell it was
even still running, let alone which step it had reached. Heroku's log
buffer only covers roughly the last hour, so the `print(label)` calls that
already existed per tick-function weren't enough either: by the time
anyone investigated, that output was long gone. _tick_heartbeat_start/
_log_tick_step/_tick_heartbeat_end persist the same "which step, since
when" information into a `tick_status` document instead, so it survives
indefinitely and is queryable at any time, hung tick or not.
"""
from unittest.mock import patch
import datetime

from bson import ObjectId

import helpers.tick_helpers as th
from app_core import category_data


def _status(mock_mongo):
    return mock_mongo.db.tick_status.find_one({"_id": "current"})


class TestTickHeartbeatStart:
    def test_marks_running_with_tick_type_and_starting_step(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._tick_heartbeat_start("Tick")

        doc = _status(mock_mongo)
        assert doc["running"] is True
        assert doc["tick_type"] == "Tick"
        assert doc["current_step"] == "(starting)"
        assert isinstance(doc["tick_started_at"], datetime.datetime)

    def test_never_raises_if_the_write_fails(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db, "tick_status") as broken_collection:
            broken_collection.update_one.side_effect = RuntimeError("mongo down")
            th._tick_heartbeat_start("Tick")  # must not raise


class TestLogTickStep:
    def test_updates_current_step_and_leaves_running_true(self, mock_mongo, capsys):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._tick_heartbeat_start("Tick")
            th._log_tick_step("AI Decision Tick")

        doc = _status(mock_mongo)
        assert doc["current_step"] == "AI Decision Tick"
        assert doc["running"] is True  # still mid-tick
        assert "AI Decision Tick" in capsys.readouterr().out

    def test_never_raises_if_the_write_fails(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db, "tick_status") as broken_collection:
            broken_collection.update_one.side_effect = RuntimeError("mongo down")
            th._log_tick_step("AI Decision Tick")  # must not raise


class TestTickHeartbeatEnd:
    def test_marks_not_running_with_result(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._tick_heartbeat_start("Tick")
            th._tick_heartbeat_end("success")

        doc = _status(mock_mongo)
        assert doc["running"] is False
        assert doc["last_result"] == "success"
        assert isinstance(doc["last_finished_at"], datetime.datetime)


class TestRunTickGuardedMaintainsHeartbeat:
    def test_status_is_running_while_target_executes(self, mock_mongo):
        """Proves the heartbeat is visible WHILE the tick is still in
        progress (the exact thing missing during the stuck-tick incident) —
        not just before/after."""
        seen = {}

        def _target(form_data):
            seen["mid_run_status"] = dict(_status(mock_mongo))

        # _target isn't expected to raise, but if it ever does (a bug here,
        # an unpatched mock, whatever), _run_tick_guarded's except block
        # calls the REAL give_tick_summary — which, unmocked, writes local
        # files and uploads to the REAL S3 bucket using whatever credentials
        # happen to be in the environment. Patch it out unconditionally so a
        # test failure here can never have that side effect, regardless of
        # why _target failed.
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(th, "give_tick_summary"):
            th._run_tick_guarded(_target, {}, "Tick")

        assert seen["mid_run_status"]["running"] is True
        assert seen["mid_run_status"]["tick_type"] == "Tick"

    def test_marks_success_after_a_clean_run(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._run_tick_guarded(lambda form_data: None, {}, "Tick")

        doc = _status(mock_mongo)
        assert doc["running"] is False
        assert doc["last_result"] == "success"

    def test_marks_failed_on_exception(self, mock_mongo):
        def _target(form_data):
            raise RuntimeError("boom")

        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(th, "give_tick_summary"):
            th._run_tick_guarded(_target, {}, "Tick")

        doc = _status(mock_mongo)
        assert doc["running"] is False
        assert doc["last_result"] == "failed"

    def test_marks_failed_on_partial_commit_error(self, mock_mongo):
        def _target(form_data):
            raise th.TickPartialCommitError(RuntimeError("boom"), chunks_committed=2, items_committed=10)

        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(th, "give_tick_summary"):
            th._run_tick_guarded(_target, {}, "Tick")

        doc = _status(mock_mongo)
        assert doc["running"] is False
        assert doc["last_result"] == "failed"


def _global_modifiers(mock_mongo):
    return mock_mongo.db.global_modifiers.find_one({"name": "global_modifiers"})


class TestEnableRevertWarningAfterTick:
    """A tick finishing — win or lose — auto-enables the revert-warning
    banner (the automatic counterpart of routes/base_routes.py's manual
    toggle_revert_warning), at the same point tick_status.running is
    cleared, so it doubles as the change-approval lockout's release point
    (see helpers/change_helpers.py's is_tick_locked)."""

    def test_enabled_on_clean_success(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._run_tick_guarded(lambda form_data: None, {}, "Tick")

        assert _global_modifiers(mock_mongo)["revert_warning"] is True

    def test_enabled_on_failure_too(self, mock_mongo):
        def _target(form_data):
            raise RuntimeError("boom")

        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(th, "give_tick_summary"):
            th._run_tick_guarded(_target, {}, "Tick")

        assert _global_modifiers(mock_mongo)["revert_warning"] is True

    def test_never_raises_if_the_write_fails(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db, "global_modifiers") as broken_collection:
            broken_collection.update_one.side_effect = RuntimeError("mongo down")
            th._run_tick_guarded(lambda form_data: None, {}, "Tick")  # must not raise

    def test_upserts_when_no_document_exists_yet(self, mock_mongo):
        assert _global_modifiers(mock_mongo) is None
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._enable_revert_warning_after_tick()

        assert _global_modifiers(mock_mongo)["revert_warning"] is True


# ---------------------------------------------------------------------------
# Per-item progress within a long per-category loop
#
# Context: "AI Decision Tick" ran for 70+ minutes on production (2026-09-16)
# with no way to tell whether it was grinding slowly through all ~200
# nations or stuck on one specific nation — _log_tick_step alone only says
# which STEP is running, not which ITEM within it. _log_tick_item_progress
# adds that, throttled so the instrumentation itself doesn't add a
# meaningful number of extra round-trips to a step already suspected of
# being too slow.
# ---------------------------------------------------------------------------

class TestLogTickItemProgress:
    def test_first_call_writes_immediately(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 200, "Some Nation")

        doc = _status(mock_mongo)
        assert doc["current_item_index"] == 1
        assert doc["current_item_total"] == 200
        assert doc["current_item_label"] == "Some Nation"
        assert isinstance(doc["current_item_updated_at"], datetime.datetime)

    def test_throttles_rapid_successive_calls(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 200, "Nation A")
            th._log_tick_item_progress(2, 200, "Nation B")  # too soon — must not overwrite

        doc = _status(mock_mongo)
        assert doc["current_item_label"] == "Nation A"

    def test_force_bypasses_the_throttle(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 200, "Nation A")
            th._log_tick_item_progress(2, 200, "Nation B", force=True)

        doc = _status(mock_mongo)
        assert doc["current_item_label"] == "Nation B"

    def test_writes_again_once_the_interval_has_elapsed(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 200, "Nation A")
            th._last_item_progress_write["t"] -= (th._TICK_ITEM_PROGRESS_INTERVAL_SECONDS + 1)
            th._log_tick_item_progress(2, 200, "Nation B")

        doc = _status(mock_mongo)
        assert doc["current_item_label"] == "Nation B"

    def test_never_raises_if_the_write_fails(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo), \
             patch.object(mock_mongo.db, "tick_status") as broken_collection:
            broken_collection.update_one.side_effect = RuntimeError("mongo down")
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 200, "Nation A")  # must not raise


class TestLogTickStepClearsItemProgress:
    def test_log_tick_step_clears_stale_item_progress_from_a_previous_step(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(150, 200, "Some Nation")
            th._log_tick_step("Next Step")

        doc = _status(mock_mongo)
        assert doc["current_item_index"] is None
        assert doc["current_item_total"] is None
        assert doc["current_item_label"] is None

    def test_after_log_tick_step_the_next_item_call_writes_immediately(self, mock_mongo):
        """The throttle timer resets on a new step so the first item of a
        short step still gets at least one data point, instead of possibly
        waiting out the interval left over from the previous step."""
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(1, 5, "Item A")
            th._log_tick_step("Next Step")
            th._log_tick_item_progress(1, 3, "Different Item")

        doc = _status(mock_mongo)
        assert doc["current_item_label"] == "Different Item"


class TestTickHeartbeatStartClearsItemProgress:
    def test_clears_item_progress_from_a_previous_tick(self, mock_mongo):
        with patch("helpers.tick_helpers.mongo", mock_mongo):
            th._last_item_progress_write["t"] = 0.0
            th._log_tick_item_progress(150, 200, "Leftover Nation")
            th._tick_heartbeat_start("Tick")

        doc = _status(mock_mongo)
        assert doc["current_item_index"] is None
        assert doc["current_item_label"] is None


# ---------------------------------------------------------------------------
# Per-category recalculation heartbeat (the pre-dispatch "fetch all + run
# calculate_all_fields on each one" loop every category runs before its own
# tick-function dispatch loop starts — see tick()'s collect_*_data blocks).
#
# Context: a real production tick (2026-12-08) sat at tick_status.current_step
# == "(starting)" for over 10 hours with zero further heartbeat writes,
# because this recalculation phase had no logging of its own at all —
# _log_tick_step only ever fired once a category's dispatch loop began, and
# a stall anywhere in the recalculation phase (which, for 749 characters or
# 227 nations each going through the full calculate_all_fields pipeline,
# can legitimately take a long time) was therefore completely invisible.
# These tests run the real tick() end to end (mongomock-backed) and spy on
# calculate_all_fields to snapshot tick_status mid-recalculation, proving
# the new heartbeat is actually wired in rather than just existing as dead
# code.
# ---------------------------------------------------------------------------

class TestTickLogsRecalculationProgressPerCategory:
    def test_recalculating_nations_step_and_item_progress_are_logged(self, test_db, monkeypatch):
        monkeypatch.setitem(category_data["nations"], "database", test_db["nations"])

        nation_id = ObjectId()
        test_db["nations"].insert_one({"_id": nation_id, "name": "Testland", "temperament": "AI"})

        captured = {}
        real_calculate_all_fields = th.calculate_all_fields

        def _spy_calc(target, schema, target_type, *args, **kwargs):
            if target_type == "nation" and "mid_run_status" not in captured:
                captured["mid_run_status"] = dict(test_db.tick_status.find_one({"_id": "current"}))
            return real_calculate_all_fields(target, schema, target_type, *args, **kwargs)

        with patch.object(th, "mongo") as fake_mongo, \
             patch.object(th, "calculate_all_fields", side_effect=_spy_calc), \
             patch.object(th, "NATION_TICK_FUNCTIONS", {"Nation Stability Tick": lambda old, new, schema, **kw: ""}):
            fake_mongo.db = test_db
            th.tick({"run_Nation Stability Tick": "on"})

        status = captured["mid_run_status"]
        assert status["current_step"] == "Recalculating Nations"
        assert status["current_item_index"] == 1
        assert status["current_item_total"] == 1
        assert status["current_item_label"] == "Testland"

    def test_recalculating_characters_step_and_item_progress_are_logged(self, test_db, monkeypatch):
        monkeypatch.setitem(category_data["characters"], "database", test_db["characters"])

        char_id = ObjectId()
        test_db["characters"].insert_one({"_id": char_id, "name": "Testlord"})

        captured = {}
        real_calculate_all_fields = th.calculate_all_fields

        def _spy_calc(target, schema, target_type, *args, **kwargs):
            if target_type == "character" and "mid_run_status" not in captured:
                captured["mid_run_status"] = dict(test_db.tick_status.find_one({"_id": "current"}))
            return real_calculate_all_fields(target, schema, target_type, *args, **kwargs)

        with patch.object(th, "mongo") as fake_mongo, \
             patch.object(th, "calculate_all_fields", side_effect=_spy_calc), \
             patch.object(th, "CHARACTER_TICK_FUNCTIONS", {"Character Modifier Decay Tick": lambda old, new, schema, **kw: ""}):
            fake_mongo.db = test_db
            th.tick({"run_Character Modifier Decay Tick": "on"})

        status = captured["mid_run_status"]
        assert status["current_step"] == "Recalculating Characters"
        assert status["current_item_index"] == 1
        assert status["current_item_total"] == 1
        assert status["current_item_label"] == "Testlord"
