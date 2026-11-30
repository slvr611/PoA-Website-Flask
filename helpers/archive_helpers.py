import os
from datetime import datetime, timezone
from bson import json_util
from app_core import mongo, upload_to_s3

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
    # allow_disk_use: a backlog grown large enough (e.g. from prior ticks
    # failing to fully archive it) can make this sort exceed MongoDB's
    # 32MB in-memory sort limit outright (QueryExceededMemoryLimitNoDiskUseAllowed)
    # rather than just running slowly — a real production failure, not a
    # hypothetical one. The session_number index above (see
    # app_core.ensure_mongo_indexes) should make this unnecessary once
    # built, but costs nothing when the index already covers the sort.
    #
    # max_time_ms: this exact read hung for 1.5+ hours in production with
    # the index and allow_disk_use already in place and zero further
    # signal — indistinguishable from "very slow" with no way to tell if
    # it would ever return. Same bounded-call philosophy as the Mongo pool
    # wait and S3 client timeouts elsewhere in this incident: turn an
    # indefinite hang into a catchable, reported failure so the next one
    # at least produces diagnosable evidence instead of silence.
    docs = list(mongo.db.changes.find(
        {"status": {"$ne": "Pending"}, "session_number": {"$lt": cutoff}}
    ).sort("session_number", 1).limit(_ARCHIVE_MAX_DOCS_PER_RUN).allow_disk_use(True).max_time_ms(300000))
    if not docs:
        return "No changes to archive."

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    filename = f"changes_archive_{timestamp}_session-{current_session}.json"
    tmp_path = os.path.join(os.getcwd(), filename)

    # Explicit UTF-8: without it, open() defaults to the OS's preferred
    # locale encoding — a legacy codepage on Windows — which can't
    # represent every character an archived change might contain and
    # raises UnicodeEncodeError (see the same fix in tick_helpers.py's
    # give_tick_summary).
    _set_archive_progress(f"writing {len(docs)} changes to a local file")
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(json_util.dumps(docs, indent=2))

    s3_key = f"backups/{filename}"
    _set_archive_progress(f"uploading {len(docs)} changes to S3")
    success, message = upload_to_s3(tmp_path, s3_key)
    os.remove(tmp_path)

    if not success:
        return f"Archive upload failed ({message}). Changes NOT deleted."

    ids = [d["_id"] for d in docs]
    _set_archive_progress(f"deleting {len(docs)} archived changes from MongoDB")
    mongo.db.changes.delete_many({"_id": {"$in": ids}})

    return f"Archived {len(docs)} changes to S3: {s3_key}"
