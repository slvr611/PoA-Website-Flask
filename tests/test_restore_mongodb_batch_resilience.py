"""
Regression test for app_core.restore_mongodb's per-batch resilience.

Context (2026-12 incident): restore_mongodb streams each backed-up
collection's JSON array and inserts it in fixed-size batches via
insert_many(batch, ordered=False). ordered=False only controls whether
Mongo keeps inserting the REST OF THAT ONE BATCH after a bad document in
it -- pymongo still raises a BulkWriteError for the batch as a whole, and
that exception was only caught at the PER-COLLECTION level, which aborted
the rest of that collection's restore entirely. Every document still left
in the file after the failing batch was silently never even attempted,
with no trace beyond a buried log line that scrolls out of Heroku's log
buffer within a couple of hours. This is believed to be why a large,
contiguous-ish chunk of hex_map_tiles documents vanished after a database
restore, surfacing later as "blank" map tiles.

Catching the error per-batch instead means one bad batch is skipped (and
reported) while every other batch in the collection still restores.
"""
import io
import json
import os
import zipfile
import tempfile
from unittest.mock import patch
from bson import ObjectId

import app_core


class FakeCollection:
    def __init__(self, fail_on_calls=None):
        self.docs = []
        self.insert_calls = []
        self.dropped = False
        self.fail_on_calls = fail_on_calls or set()

    def drop(self):
        self.dropped = True
        self.docs = []

    def insert_many(self, batch, ordered=False):
        call_index = len(self.insert_calls)
        self.insert_calls.append(list(batch))
        if call_index in self.fail_on_calls:
            raise Exception(f"simulated BulkWriteError on batch {call_index}")
        self.docs.extend(batch)


class FakeDB:
    def __init__(self):
        self.collections = {}

    def list_collection_names(self):
        return list(self.collections.keys())

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


class FakeClient:
    def __init__(self, db):
        self._db = db

    def __getitem__(self, name):
        return self._db


def _make_backup_zip(tmp_dir, collection_name, docs):
    zip_path = os.path.join(tmp_dir, "backup.zip")
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"testdb/{collection_name}.json", json.dumps(docs))
    return zip_path


class TestRestoreMongodbSkipsOnlyTheFailingBatch:
    def test_batches_after_a_failing_one_still_get_inserted(self):
        # 3 batches worth of docs (batch_size is 200 for a non-"changes"
        # collection) — the middle batch is the one that will fail.
        docs = [{"_id": str(ObjectId()), "q": i, "r": -i} for i in range(600)]

        tmp_dir = tempfile.mkdtemp()
        try:
            zip_path = _make_backup_zip(tmp_dir, "hex_map_tiles", docs)
            fake_db = FakeDB()

            with patch.dict(os.environ, {"MONGO_URI": "mongodb://localhost/testdb"}), \
                 patch("pymongo.MongoClient", return_value=FakeClient(fake_db)):
                # Fail the second batch (call index 1) only.
                fake_db.collections["hex_map_tiles"] = FakeCollection(fail_on_calls={1})
                success, message = app_core.restore_mongodb(backup_path=zip_path)
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        assert success is True, message
        collection = fake_db.collections["hex_map_tiles"]
        # Batch 0 (docs 0-199) and batch 2 (docs 400-599) must have landed
        # even though batch 1 (docs 200-399) failed.
        assert len(collection.insert_calls) == 3, "all three batches should have been attempted"
        restored_q_values = {d["q"] for d in collection.docs}
        assert all(q in restored_q_values for q in range(0, 200)), "batch 0 should be fully restored"
        assert all(q in restored_q_values for q in range(400, 600)), "batch 2 should be fully restored (this is what the bug lost)"
        assert not any(q in restored_q_values for q in range(200, 400)), "the failing batch's docs were never inserted, as expected"

        # The failure must be visible in the per-collection summary, not silently swallowed.
        assert "hex_map_tiles(400/600)" in message

    def test_no_failures_reports_plain_count(self):
        docs = [{"_id": str(ObjectId()), "q": i} for i in range(5)]
        tmp_dir = tempfile.mkdtemp()
        try:
            zip_path = _make_backup_zip(tmp_dir, "nations", docs)
            fake_db = FakeDB()
            with patch.dict(os.environ, {"MONGO_URI": "mongodb://localhost/testdb"}), \
                 patch("pymongo.MongoClient", return_value=FakeClient(fake_db)):
                success, message = app_core.restore_mongodb(backup_path=zip_path)
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        assert success is True, message
        assert len(fake_db.collections["nations"].docs) == 5
        assert "nations(5)" in message


class TestRestoreMongodbSkipsTickStatus:
    def test_tick_status_is_left_untouched(self):
        # A restore should never wipe the live tick_status heartbeat -- the
        # backup's copy may have been taken mid-tick, and overwriting the
        # live doc with it would leave the UI claiming a tick is running
        # forever, with nothing left to ever clear that flag.
        docs = [{"_id": str(ObjectId()), "q": i} for i in range(3)]
        tmp_dir = tempfile.mkdtemp()
        try:
            zip_path = os.path.join(tmp_dir, "backup.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("testdb/nations.json", json.dumps(docs))
                zf.writestr(
                    "testdb/tick_status.json",
                    json.dumps([{"_id": "current", "running": True, "current_step": "Stale backup step"}]),
                )

            fake_db = FakeDB()
            live_tick_status = FakeCollection()
            live_tick_status.docs = [{"_id": "current", "running": False, "last_result": "success"}]
            fake_db.collections["tick_status"] = live_tick_status

            with patch.dict(os.environ, {"MONGO_URI": "mongodb://localhost/testdb"}), \
                 patch("pymongo.MongoClient", return_value=FakeClient(fake_db)):
                success, message = app_core.restore_mongodb(backup_path=zip_path)
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        assert success is True, message
        assert live_tick_status.dropped is False
        assert live_tick_status.insert_calls == []
        assert live_tick_status.docs == [{"_id": "current", "running": False, "last_result": "success"}]
        assert "tick_status(skipped)" in message
        # Other collections in the same backup still restore normally.
        assert len(fake_db.collections["nations"].docs) == 3
