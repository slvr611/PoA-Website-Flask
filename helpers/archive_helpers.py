import os
from datetime import datetime, timezone
from bson import json_util
from app_core import mongo, upload_to_s3, _S3_SMALL_FILE_UPLOAD_TIMEOUT_SECONDS

# Number of sessions (ticks) of non-pending changes to retain.
# Changes approved/denied more than this many sessions ago will be
# exported to S3 and deleted from MongoDB on each tick.
#
# Kept low deliberately: `changes` is the largest collection in the DB by
# far (each non-pending change is a full before/after document snapshot,
# tens of KB each) and its size directly drives how long the nightly
# backup's dump phase takes — every session's worth left unarchived is
# ~2,000+ extra documents the backup has to read. At 20 this collection
# was on track to grow to ~4x its size at 5. Archived changes are still
# searchable via the admin "Archived Change Search" tool, so this is a
# storage/backup-speed tradeoff, not a data-loss one.
ARCHIVE_AFTER_N_SESSIONS = 5

# Caps how many documents a single archive_old_changes call will export,
# oldest-eligible-session first. Without this, a backlog that's grown
# large (e.g. from several prior ticks failing to reach/complete this step
# — exactly what happened leading up to this) makes one run's export file
# arbitrarily large, which in turn makes the S3 upload arbitrarily slow —
# indistinguishable from a true hang on a heartbeat with no progress
# logging inside this function. Same bounded-cost-per-run idea as
# tick_helpers.py's _COMMIT_CHUNK_SIZE: any backlog bigger than this just
# takes a few more ticks to fully clear, instead of one tick paying for
# all of it (and risking never finishing at all).
_ARCHIVE_MAX_DOCS_PER_RUN = 2000

# How many full change documents are read from Mongo / written to a file /
# uploaded to S3 / deleted at once within a single archive_old_changes
# call. On 2026-11-30 the "reading backlog from MongoDB" step — which used
# to materialize up to _ARCHIVE_MAX_DOCS_PER_RUN full before/after document
# snapshots into one Python list before writing anything — froze exactly
# when the dyno restarted (tick_status's heartbeat stopped updating within
# 3 minutes of the dyno's recorded boot time), almost certainly an R14 OOM
# kill: a hard process kill never reaches the try/except in
# _run_tick_guarded that would otherwise mark the tick failed, so
# tick_status was left claiming running=True indefinitely. Processing in
# small batches — mirroring scripts/archive_old_changes.py's manual
# equivalent, which already used this pattern for the same memory reason —
# bounds how much of the backlog is ever held in memory at once, and means
# a crash mid-run only loses the one in-flight batch instead of starting
# the whole backlog over from scratch next time (every earlier batch was
# already uploaded and deleted).
_ARCHIVE_BATCH_SIZE = 250


def _set_archive_progress(label):
    """Best-effort heartbeat update so a hang inside this function shows
    which sub-step it's actually in (read / write / upload / delete)
    instead of leaving tick_status stuck on the bare "Archiving Old
    Changes" step with no further detail — the exact blind spot that made
    this function indistinguishable from "just slow" vs. "truly hung" when
    it was first instrumented only from the outside. Mirrors
    tick_helpers.py's _log_tick_item_progress fields directly rather than
    importing it, to avoid a circular import (tick_helpers imports this
    module)."""
    try:
        mongo.db.tick_status.update_one(
            {"_id": "current"},
            {"$set": {
                "current_item_label": label,
                "current_item_updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
    except Exception:
        pass


def archive_old_changes(current_session):
    """Export old non-pending changes to S3 then delete them from MongoDB.

    Called automatically at the end of each tick.  Returns a short summary
    string suitable for appending to the tick summary.
    """
    # Migration step: stamp session_number = current_session - 1 on any
    # existing non-pending changes that predate this feature.  This means
    # they will survive ARCHIVE_AFTER_N_SESSIONS more ticks before being
    # archived rather than being swept up immediately.
    mongo.db.changes.update_many(
        {"status": {"$ne": "Pending"}, "session_number": {"$exists": False}},
        {"$set": {"session_number": current_session - 1}}
    )

    cutoff = current_session - ARCHIVE_AFTER_N_SESSIONS
    _set_archive_progress("reading backlog from MongoDB")
    # Projected to _id only: this read's whole job is deciding WHICH
    # documents are eligible, not fetching their (potentially large) full
    # before/after bodies — that happens per-batch below instead, so this
    # step's own memory footprint stays tiny regardless of how big the
    # backlog has grown.
    #
    # allow_disk_use: a backlog grown large enough (e.g. from prior ticks
    # failing to fully archive it) can make this sort exceed MongoDB's
    # 32MB in-memory sort limit outright (QueryExceededMemoryLimitNoDiskUseAllowed)
    # rather than just running slowly — a real production failure, not a
    # hypothetical one. The session_number index above (see
    # app_core.ensure_mongo_indexes) should make this unnecessary once
    # built, but costs nothing when the index already covers the sort.
    #
    # max_time_ms: bounds how long MongoDB itself spends executing this
    # query. It does NOT bound this process's own memory use while
    # materializing the result (that's what the _id-only projection and
    # the per-batch loop below are for) — conflating the two is what let
    # the 2026-11-30 OOM happen even with this already in place.
    ids = [d["_id"] for d in mongo.db.changes.find(
        {"status": {"$ne": "Pending"}, "session_number": {"$lt": cutoff}}, {"_id": 1},
    ).sort("session_number", 1).limit(_ARCHIVE_MAX_DOCS_PER_RUN).allow_disk_use(True).max_time_ms(300000)]
    if not ids:
        return "No changes to archive."

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    archived_total = 0
    batch_num = 0
    total_batches = -(-len(ids) // _ARCHIVE_BATCH_SIZE)  # ceil division
    last_s3_key = None

    for start in range(0, len(ids), _ARCHIVE_BATCH_SIZE):
        batch_num += 1
        batch_ids = ids[start:start + _ARCHIVE_BATCH_SIZE]
        _set_archive_progress(
            f"archiving batch {batch_num}/{total_batches} "
            f"({archived_total}/{len(ids)} changes done)"
        )
        docs = list(mongo.db.changes.find({"_id": {"$in": batch_ids}}))
        if not docs:
            continue

        filename = f"changes_archive_{timestamp}_session-{current_session}_batch{batch_num:04d}.json"
        tmp_path = os.path.join(os.getcwd(), filename)

        # Explicit UTF-8: without it, open() defaults to the OS's preferred
        # locale encoding — a legacy codepage on Windows — which can't
        # represent every character an archived change might contain and
        # raises UnicodeEncodeError (see the same fix in tick_helpers.py's
        # give_tick_summary).
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(json_util.dumps(docs, indent=2))

        s3_key = f"backups/{filename}"
        success, message = upload_to_s3(tmp_path, s3_key, timeout_seconds=_S3_SMALL_FILE_UPLOAD_TIMEOUT_SECONDS)
        os.remove(tmp_path)

        if not success:
            return (
                f"Archive upload failed on batch {batch_num}/{total_batches} ({message}). "
                f"{archived_total}/{len(ids)} changes archived so far; the rest "
                f"were NOT deleted and remain for the next tick."
            )

        doc_ids = [d["_id"] for d in docs]
        mongo.db.changes.delete_many({"_id": {"$in": doc_ids}})
        archived_total += len(docs)
        last_s3_key = s3_key

    return f"Archived {archived_total} changes to S3 across {batch_num} file(s), e.g. {last_s3_key}."
