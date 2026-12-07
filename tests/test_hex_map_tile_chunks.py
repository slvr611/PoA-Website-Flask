"""
Tests for the hex_map_tile_chunks mirror (helpers/hex_map_helpers.py) — a
read-optimized copy of hex_map_tiles used only by "give me every tile"
consumers (_get_cached_all_tiles/get_all_tiles).

Background: a direct hex_map_tiles.find({}) scan of the full ~11,500-tile
map measured at ~8.6s live, dominated by per-document/round-trip overhead
rather than payload size (avgObjSize is only 114 bytes). Grouping tiles
into ~100 chunk documents cuts a full-map read to ~100 document fetches.
hex_map_tiles itself remains the single source of truth — every targeted
read/write elsewhere in the codebase is untouched; only the full-map-read
path changes.

Freshness model: a write that wants the mirror to stay warm calls
notify_tile_changed(tile_id) (or the _by_coord variant) right after
writing. Everything else only needs bump_tile_version() (already called by
every write path) — get_all_tiles_from_chunks self-heals via a full
rebuild whenever the chunk mirror's recorded chunk_synced_version doesn't
match the live tile_version, so a missed sync hook can only ever cost one
extra rebuild, never stale data.
"""
import os
from unittest.mock import patch, MagicMock

from bson import json_util

import helpers.hex_map_helpers as hmh


def _patch_mongo(test_db):
    m = MagicMock()
    m.db = test_db
    return patch("helpers.hex_map_helpers.mongo", m)


def _insert_tile(db, q, r, **extra):
    doc = {"q": q, "r": r, **extra}
    result = db["hex_map_tiles"].insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def _bump_version(db):
    db["global_modifiers"].update_one(
        {"name": "hex_map_config"}, {"$inc": {"tile_version": 1}}, upsert=True,
    )


class TestChunkId:
    def test_same_chunk_for_nearby_tiles(self):
        assert hmh._chunk_id(0, 0) == hmh._chunk_id(1, 1)

    def test_different_chunk_for_far_tiles(self):
        assert hmh._chunk_id(0, 0) != hmh._chunk_id(100, 100)

    def test_deterministic(self):
        assert hmh._chunk_id(5, -3) == hmh._chunk_id(5, -3)


class TestRebuildTileChunks:
    def test_groups_tiles_into_chunks_and_records_version(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains", owner="Testland")
        _insert_tile(test_db, 100, 100, terrain="forest")
        _bump_version(test_db)

        with _patch_mongo(test_db):
            synced_version = hmh.rebuild_tile_chunks()

        chunks = list(test_db["hex_map_tile_chunks"].find({}))
        all_tiles = [t for c in chunks for t in c["tiles"]]
        assert len(all_tiles) == 2
        assert {(t["q"], t["r"]) for t in all_tiles} == {(0, 0), (100, 100)}
        # Two far-apart tiles land in different chunk documents.
        assert len(chunks) == 2

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["chunk_synced_version"] == synced_version == 1

    def test_stale_chunks_are_dropped_on_rebuild(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()

        # Tile removed (e.g. a coordinate cleanup) — rebuilding again must
        # drop the now-empty chunk rather than leaving a stale copy behind.
        test_db["hex_map_tiles"].delete_many({})
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()

        assert list(test_db["hex_map_tile_chunks"].find({})) == []

    def test_excludes_id_field(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()

        chunk = test_db["hex_map_tile_chunks"].find_one({})
        assert "_id" not in chunk["tiles"][0]

    def test_concurrent_write_during_scan_does_not_falsely_mark_fully_synced(self, test_db):
        """Regression for the 2026-10-13 "tiles disappeared" report: a
        district placed on a tile went missing from hex_map_tile_chunks
        entirely despite chunk_synced_version == tile_version.

        Root cause: the full scan (list(hex_map_tiles.find({}))) takes
        several seconds in production — if a tile write (and its own
        notify_tile_changed, correctly patching that one tile into its
        chunk) lands WHILE the scan is still running, the scan's stale/
        incomplete result can get written over that correct patch via this
        function's own `$set: {tiles: [...]}` full-chunk replace. The old
        code then unconditionally stamped chunk_synced_version to whatever
        tile_version was AFTER the scan finished — falsely claiming the
        (actually stale) rebuild was fully caught up, so the mismatch could
        never be detected or self-healed again.

        This simulates that exact race: tile_version changes between the
        pre-scan and post-scan reads (standing in for a concurrent write
        landing mid-scan). The computed pre-scan version (1) still must
        never get vouched for once tile_version has since moved past it —
        2026-10-26: that unconditional stamp (even of the PRE-scan value)
        turned out to be its own remaining race (see
        test_final_stamp_is_guarded_against_a_later_concurrent_mark below),
        so the final write now goes through _mark_chunk_synced's guard
        instead, which no-ops here since tile_version is already 2, not 1.
        Either way the required property holds: the next read must still
        see a real mismatch and retry the heal instead of trusting a scan
        that raced with a write."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        _bump_version(test_db)  # tile_version = 1

        real_find = test_db["hex_map_tiles"].find

        def _find_with_concurrent_write(*args, **kwargs):
            # Stands in for a tile write landing while the scan is in
            # flight — bump tile_version again right as the scan starts.
            _bump_version(test_db)
            return real_find(*args, **kwargs)

        with _patch_mongo(test_db), \
             patch.object(test_db["hex_map_tiles"], "find", side_effect=_find_with_concurrent_write):
            synced_version = hmh.rebuild_tile_chunks()

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == 2
        assert synced_version == 1, "still computes/returns the pre-scan version"
        assert config.get("chunk_synced_version") != 2, "must never claim caught up to the live version"

    def test_final_stamp_is_guarded_against_a_later_concurrent_mark(self, test_db):
        """2026-10-26: confirmed live again (q=104, r=-34 and others served
        blank/no-data for multiple ticks) — the ORIGINAL fix above still
        unconditionally stamped chunk_synced_version to the pre-scan
        version at the very end, via a plain $set. That write itself could
        land after a concurrent single-tile sync's own GUARDED
        _mark_chunk_synced call for a LATER version already correctly
        matched tile_version — and since whichever write lands last simply
        wins a plain $set, this rebuild's stale, unconditional stamp could
        overwrite that correct, newer value with its own older one,
        reintroducing a mismatch where there no longer should be one (or,
        depending on timing, falsely erase evidence that something is
        still wrong). The final stamp must instead be guarded the same way
        (_mark_chunk_synced), so it only ever applies when tile_version is
        still exactly what this rebuild computed, never clobbering a
        legitimately newer state."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        _bump_version(test_db)  # tile_version = 1

        real_find_one = test_db["global_modifiers"].find_one
        calls = {"n": 0}

        def _find_one_with_later_concurrent_mark(*args, **kwargs):
            # The 1st call is rebuild_tile_chunks' own version_before read,
            # the 2nd is its version_after read (right after the scan,
            # before the per-chunk writes and final stamp below) — inject
            # the "concurrent write" exactly there, the narrow window this
            # test targets.
            calls["n"] += 1
            result = real_find_one(*args, **kwargs)
            if calls["n"] == 2:
                hmh.bump_tile_version()  # tile_version -> 2
                hmh._mark_chunk_synced(2)
            return result

        with _patch_mongo(test_db), \
             patch.object(test_db["global_modifiers"], "find_one", side_effect=_find_one_with_later_concurrent_mark):
            hmh.rebuild_tile_chunks()

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == 2
        assert config["chunk_synced_version"] == 2, "the later, correct mark must survive this rebuild's own stamp"

    def test_no_concurrent_write_stamps_the_matching_version_as_before(self, test_db):
        """Companion to the race test above: when nothing changes during the
        scan, behavior is unchanged from before this fix — synced_version
        matches the (single, stable) live tile_version."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        _bump_version(test_db)  # tile_version = 1

        with _patch_mongo(test_db):
            synced_version = hmh.rebuild_tile_chunks()

        assert synced_version == 1
        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["chunk_synced_version"] == 1 == config["tile_version"]


class TestRebuildTileChunksUntilConsistent:
    def test_retries_through_a_sustained_race_and_lands_clean(self, test_db):
        """Regression for the 2026-12-05 report: tiles (e.g. q=103, r=-28)
        went briefly blank during a tick and came back on a later read.

        rebuild_tile_chunks()'s own guard against a racing write is
        correct in isolation — it just leaves chunk_synced_version
        mismatched so the NEXT read retries — but a single caller that
        rebuilds once and trusts the result unconditionally can still
        serve that exact incomplete rebuild to whoever asked for it this
        time. During a long tick that keeps writing hex_map_tiles (AI
        Decision Tick can run over an hour), every concurrent full-map
        read's rebuild attempt can keep racing the SAME ongoing tick.
        Simulates a write landing during each of the first 3 rebuild
        scans, settling down on the 4th — the retry loop must keep
        rebuilding until one actually lands in sync, not give up after
        the first attempt."""
        _insert_tile(test_db, 103, -28, terrain="plains", owner="Testland")
        _bump_version(test_db)  # tile_version = 1

        racing_writes_left = {"n": 3}
        real_find = test_db["hex_map_tiles"].find

        def _find_with_racing_write(*args, **kwargs):
            if racing_writes_left["n"] > 0:
                racing_writes_left["n"] -= 1
                _bump_version(test_db)
            return real_find(*args, **kwargs)

        with _patch_mongo(test_db), \
             patch.object(test_db["hex_map_tiles"], "find", side_effect=_find_with_racing_write):
            tiles = hmh.get_all_tiles_from_chunks()

        assert racing_writes_left["n"] == 0, "test setup should have exhausted all 3 simulated races"
        assert {(t["q"], t["r"]) for t in tiles} == {(103, -28)}
        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["chunk_synced_version"] == config["tile_version"], \
            "must keep retrying until the mirror actually lands in sync"

    def test_gives_up_after_max_attempts_against_a_pathological_continuous_race(self, test_db):
        """Bounded, not infinite: if every single attempt keeps racing
        (a pathological, truly continuous write stream), this must still
        return instead of looping forever — the mismatch is left for the
        next read to retry again, same as any single missed sync hook."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        _bump_version(test_db)

        real_find = test_db["hex_map_tiles"].find

        def _always_racing(*args, **kwargs):
            _bump_version(test_db)
            return real_find(*args, **kwargs)

        with _patch_mongo(test_db), \
             patch.object(test_db["hex_map_tiles"], "find", side_effect=_always_racing):
            hmh.get_all_tiles_from_chunks()

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config.get("chunk_synced_version") != config["tile_version"]


class TestSyncTileChunk:
    def test_updates_existing_tile_in_its_chunk(self, test_db):
        tile = _insert_tile(test_db, 0, 0, terrain="plains", owner="Testland")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()
            test_db["hex_map_tiles"].update_one({"_id": tile["_id"]}, {"$set": {"owner": "Newland"}})
            hmh._sync_tile_chunk(tile["_id"])

        chunk = test_db["hex_map_tile_chunks"].find_one({"_id": hmh._chunk_id(0, 0)})
        assert len(chunk["tiles"]) == 1
        assert chunk["tiles"][0]["owner"] == "Newland"

    def test_adds_new_tile_to_a_not_yet_existing_chunk(self, test_db):
        tile = _insert_tile(test_db, 50, 50, terrain="desert")
        with _patch_mongo(test_db):
            hmh._sync_tile_chunk(tile["_id"])

        chunk = test_db["hex_map_tile_chunks"].find_one({"_id": hmh._chunk_id(50, 50)})
        assert chunk is not None
        assert chunk["tiles"][0]["q"] == 50 and chunk["tiles"][0]["r"] == 50

    def test_missing_tile_is_a_noop(self, test_db):
        with _patch_mongo(test_db):
            hmh._sync_tile_chunk("nonexistent-id")
        assert list(test_db["hex_map_tile_chunks"].find({})) == []


class TestSyncTileChunkByCoord:
    def test_resolves_by_coordinate_not_id(self, test_db):
        _insert_tile(test_db, 7, 7, terrain="mountain", district={"id": "d1"})
        with _patch_mongo(test_db):
            hmh._sync_tile_chunk_by_coord(7, 7)

        chunk = test_db["hex_map_tile_chunks"].find_one({"_id": hmh._chunk_id(7, 7)})
        assert chunk["tiles"][0]["district"]["id"] == "d1"


class TestNotifyTileChanged:
    def test_bumps_version_and_syncs_chunk(self, test_db):
        tile = _insert_tile(test_db, 1, 1, terrain="plains")
        with _patch_mongo(test_db):
            hmh.notify_tile_changed(tile["_id"])

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == 1
        chunk = test_db["hex_map_tile_chunks"].find_one({"_id": hmh._chunk_id(1, 1)})
        assert chunk["tiles"][0]["q"] == 1

    def test_marks_chunk_synced_to_the_version_it_just_bumped(self, test_db):
        """Regression for the 2026-10-04 investigation: chunk_synced_version
        used to only ever advance inside rebuild_tile_chunks()'s full scan,
        so it permanently lagged tile_version by however many single-tile
        writes had happened since the last rebuild. That made the very next
        full-map read after ANY notify_tile_changed() call see a version
        mismatch and pay a full ~11,500-document rebuild regardless of the
        chunk mirror already being correct — defeating the entire point of
        syncing per-tile. Measured live as the dominant cost (~12s of ~22s)
        of approving a nation change, enough to time out Heroku requests."""
        tile = _insert_tile(test_db, 1, 1, terrain="plains")
        with _patch_mongo(test_db):
            hmh.notify_tile_changed(tile["_id"])

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == config["chunk_synced_version"] == 1

    def test_fast_path_taken_on_the_very_next_read_after_a_single_tile_write(self, test_db):
        """End-to-end: after notify_tile_changed, get_all_tiles_from_chunks
        must NOT call rebuild_tile_chunks() at all."""
        tile = _insert_tile(test_db, 1, 1, terrain="plains")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()
            test_db["hex_map_tiles"].update_one({"_id": tile["_id"]}, {"$set": {"terrain": "forest"}})
            hmh.notify_tile_changed(tile["_id"])

            calls = []
            original = hmh.rebuild_tile_chunks
            hmh.rebuild_tile_chunks = lambda: (calls.append(1), original())[1]
            try:
                tiles = hmh.get_all_tiles_from_chunks()
            finally:
                hmh.rebuild_tile_chunks = original

        assert calls == []
        assert tiles[0]["terrain"] == "forest"

    def test_by_coord_variant_also_marks_chunk_synced(self, test_db):
        _insert_tile(test_db, 2, 2, terrain="plains")
        with _patch_mongo(test_db):
            hmh.notify_tile_changed_by_coord(2, 2)

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == config["chunk_synced_version"] == 1

    def test_concurrent_version_bump_leaves_chunk_synced_version_stale(self, test_db):
        """If some other write bumps tile_version in between this call's own
        bump and its mark-synced step, _mark_chunk_synced's filtered update
        must no-op rather than falsely claiming the mirror caught up to a
        version it never actually reached."""
        tile = _insert_tile(test_db, 1, 1, terrain="plains")
        with _patch_mongo(test_db):
            version = hmh.bump_tile_version()
            hmh._sync_tile_chunk(tile["_id"])
            _bump_version(test_db)  # a concurrent, unrelated bump
            hmh._mark_chunk_synced(version)  # stale by now — must not apply

        config = test_db["global_modifiers"].find_one({"name": "hex_map_config"})
        assert config["tile_version"] == 2
        assert config.get("chunk_synced_version") != 2


class TestProcessCachePatchedBySingleTileWrites:
    """_patch_process_tile_cache keeps the process-level full-tile-list
    cache warm across individual tile writes — without it, every single
    tile write (far more frequent in practice than full map reads) would
    force the next full-map read to pay the real aggregate-fetch cost all
    over again even with chunk_synced_version correctly tracked."""

    def test_warm_cache_reflects_an_update_without_rereading_mongo(self, test_db):
        tile = _insert_tile(test_db, 0, 0, terrain="plains", owner="Testland")
        with _patch_mongo(test_db):
            first = hmh.get_all_tiles_from_chunks()
            assert first[0]["owner"] == "Testland"

            test_db["hex_map_tiles"].update_one({"_id": tile["_id"]}, {"$set": {"owner": "Newland"}})
            hmh.notify_tile_changed(tile["_id"])

            # Corrupt the Mongo-side chunk mirror directly — if the cache
            # weren't patched and this fell back to a real read, it would
            # see this value instead of the true update.
            test_db["hex_map_tile_chunks"].update_many({}, {"$set": {"tiles.0.owner": "SHOULD_NOT_APPEAR"}})

            second = hmh.get_all_tiles_from_chunks()

        assert second[0]["owner"] == "Newland"

    def test_new_tile_is_appended_to_the_warm_cache(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            first = hmh.get_all_tiles_from_chunks()
            assert len(first) == 1

            new_tile = _insert_tile(test_db, 5, 5, terrain="forest")
            hmh.notify_tile_changed(new_tile["_id"])

            test_db["hex_map_tile_chunks"].delete_many({})  # prove no refetch happens
            second = hmh.get_all_tiles_from_chunks()

        assert len(second) == 2
        assert {(t["q"], t["r"]) for t in second} == {(0, 0), (5, 5)}

    def test_does_not_patch_an_unpopulated_cache(self, test_db):
        """Nothing has read the full tile list yet this process — patching
        must be a no-op, not an error."""
        tile = _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.notify_tile_changed(tile["_id"])  # cache not built yet — must not raise
            tiles = hmh.get_all_tiles_from_chunks()

        assert len(tiles) == 1


class TestGetAllTilesFromChunks:
    def test_fast_path_used_when_version_matches(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()

            # Directly corrupt the chunk mirror (simulating a stale-but-
            # version-matching mirror) to prove a matching version really
            # does take the fast path and skip a rebuild.
            test_db["hex_map_tile_chunks"].update_one(
                {}, {"$set": {"tiles.0.terrain": "CACHED_VALUE"}}
            )
            tiles = hmh.get_all_tiles_from_chunks()

        assert tiles[0]["terrain"] == "CACHED_VALUE"

    def test_self_heals_on_version_mismatch(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.rebuild_tile_chunks()
            # A write that bumped tile_version without syncing the chunk
            # (simulating a missed hook) — the mirror is now stale.
            _bump_version(test_db)
            test_db["hex_map_tiles"].update_one({"q": 0, "r": 0}, {"$set": {"terrain": "REAL_VALUE"}})

            tiles = hmh.get_all_tiles_from_chunks()

        assert tiles[0]["terrain"] == "REAL_VALUE"

    def test_process_cache_reused_across_calls_on_same_connection(self, test_db):
        """The process-level cache (get_all_tiles_from_chunks's in-memory
        layer, separate from the Mongo-persisted chunk mirror) must skip
        even the chunk read entirely on a second call at the same version —
        this is what actually eliminates the per-request full-tile-read
        cost, since reading the chunk mirror itself still costs real time
        (measured live: no cheaper than a direct hex_map_tiles scan on this
        connection — the win is not re-reading it at all when nothing
        changed)."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            first = hmh.get_all_tiles_from_chunks()
            # Corrupt the chunk mirror directly — if the second call still
            # hits Mongo instead of the process cache, it would see this.
            test_db["hex_map_tile_chunks"].update_many({}, {"$set": {"tiles.0.terrain": "SHOULD_NOT_APPEAR"}})
            second = hmh.get_all_tiles_from_chunks()

        assert first == second
        assert second[0]["terrain"] == "plains"

    def test_process_cache_does_not_leak_across_different_connections(self, test_db):
        """Two different `mongo` objects (e.g. two tests, or — in
        production — any future reconnect) must never share the process
        cache just because both happen to be at the same tile_version
        number (a fresh database always starts at version 0)."""
        _insert_tile(test_db, 0, 0, terrain="plains", owner="ConnectionOne")
        with _patch_mongo(test_db):
            first = hmh.get_all_tiles_from_chunks()
        assert first[0]["owner"] == "ConnectionOne"

        import mongomock
        other_db = mongomock.MongoClient()["other_test"]
        _insert_tile(other_db, 0, 0, terrain="plains", owner="ConnectionTwo")
        with _patch_mongo(other_db):
            second = hmh.get_all_tiles_from_chunks()

        assert second[0]["owner"] == "ConnectionTwo"

    def test_builds_chunks_on_first_call_when_none_exist(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            tiles = hmh.get_all_tiles_from_chunks()

        assert len(tiles) == 1
        assert tiles[0]["terrain"] == "plains"

    def test_matches_a_direct_full_scan(self, test_db):
        """Parity check: chunked output must be identical (as sets of
        (q, r, terrain, owner)) to a direct hex_map_tiles scan."""
        for i in range(20):
            _insert_tile(test_db, i, -i, terrain="plains", owner=f"Nation{i % 3}")

        with _patch_mongo(test_db):
            chunked = hmh.get_all_tiles_from_chunks()

        direct = list(test_db["hex_map_tiles"].find({}, {"_id": 0, "q": 1, "r": 1, "terrain": 1, "owner": 1}))

        def _key(t):
            return (t["q"], t["r"], t.get("terrain"), t.get("owner"))

        assert {_key(t) for t in chunked} == {_key(t) for t in direct}
        assert len(chunked) == len(direct) == 20


class TestGetAllTilesUsesChunkMirror:
    def test_get_all_tiles_returns_same_shape_as_before(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains", owner="Testland", extra_field="x")
        with _patch_mongo(test_db):
            tiles = hmh.get_all_tiles()

        assert len(tiles) == 1
        t = tiles[0]
        assert t["q"] == 0 and t["r"] == 0
        assert t["terrain"] == "plains"
        assert t["owner"] == "Testland"
        assert "extra_field" not in t
        assert "_id" not in t


class TestProcessCachePatchIsConstantTime:
    """Regression test for a reported "tick looks stuck/infinite" incident.

    _patch_process_tile_cache used to find-or-append a tile by scanning the
    ENTIRE cached tile list (O(n)) on every single call. notify_tile_changed
    (which calls it) runs once per tile in _commit_pending_tile_writes —
    the tick's single chokepoint for district/city/bandit-camp claims — so
    a tick that writes W tiles against an already-warm, N-tile cache paid
    O(W * N) comparisons, not O(W). With N ~11,500 in production and W in
    the hundreds for a full AI Decision Tick, that's millions of redundant
    comparisons (on top of the real DB round trips each write also makes)
    — slow enough to look indistinguishable from a hang to an admin
    watching the tick-status banner.

    Fixed by maintaining a {(q, r): position} index alongside the cached
    tile list, so each patch is an O(1) dict lookup instead of a linear
    scan. These tests don't assert a specific wall-clock threshold (too
    flaky across machines) — instead they prove the FIX's actual mechanism
    directly: patching tile N+1 does not re-scan tiles 1..N.
    """

    def test_patching_does_not_rescan_the_whole_cached_list(self, test_db, monkeypatch):
        for i in range(50):
            _insert_tile(test_db, i, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.get_all_tiles_from_chunks()  # populate the process-level cache + index

            scan_calls = {"n": 0}
            real_enumerate = enumerate

            def _counting_enumerate(iterable, *a, **kw):
                # Only the cached tile LIST can be this long in this test —
                # any enumerate() over something that size means the O(n)
                # scan path was taken instead of the O(1) index lookup.
                materialized = list(iterable)
                if len(materialized) >= 50:
                    scan_calls["n"] += 1
                return real_enumerate(materialized, *a, **kw)

            monkeypatch.setattr("helpers.hex_map_helpers.enumerate", _counting_enumerate, raising=False)

            tile25 = test_db["hex_map_tiles"].find_one({"q": 25, "r": 0})
            test_db["hex_map_tiles"].update_one({"_id": tile25["_id"]}, {"$set": {"terrain": "forest"}})
            hmh.notify_tile_changed(tile25["_id"])

        assert scan_calls["n"] == 0, "patching an existing tile must not scan the whole cached list"

    def test_index_stays_correct_across_many_sequential_patches(self, test_db):
        """Correctness companion to the O(1) test above: simulates a tick
        writing many tiles in a row (the real-world trigger) and confirms
        the cache (served straight from the warm index, no DB re-read)
        ends up with exactly the right, de-duplicated, fully-updated set."""
        for i in range(30):
            _insert_tile(test_db, i, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.get_all_tiles_from_chunks()

            for i in range(30):
                tile = test_db["hex_map_tiles"].find_one({"q": i, "r": 0})
                test_db["hex_map_tiles"].update_one(
                    {"_id": tile["_id"]}, {"$set": {"terrain": "forest", "owner": f"Nation{i}"}}
                )
                hmh.notify_tile_changed(tile["_id"])

            new_tile = _insert_tile(test_db, 99, 99, terrain="mountain")
            hmh.notify_tile_changed(new_tile["_id"])

            test_db["hex_map_tile_chunks"].delete_many({})  # prove no refetch happens
            tiles = hmh.get_all_tiles_from_chunks()

        assert len(tiles) == 31
        by_coord = {(t["q"], t["r"]): t for t in tiles}
        for i in range(30):
            assert by_coord[(i, 0)]["terrain"] == "forest"
            assert by_coord[(i, 0)]["owner"] == f"Nation{i}"


class TestWarmTileCacheAsync:
    """Regression for the 2026-12-07 "recalculating Khanya is slow" report.
    Nothing was wrong with Khanya's own data (modest pop/city/tile counts)
    — the ~12s cost was the full tile-list fetch (several seconds on this
    Atlas tier regardless of chunking — see this file's module docstring)
    being paid synchronously inside whichever admin request happened to be
    first to need it after the worker's process-level cache went cold
    (deploy/restart/dyno-cycle). warm_tile_cache_async moves that fetch to
    a background thread started at boot (see app.py) instead."""

    def test_populates_the_process_cache_in_the_background(self, test_db):
        _insert_tile(test_db, 0, 0, terrain="plains")
        _bump_version(test_db)

        with _patch_mongo(test_db), \
             patch("helpers.hex_map_helpers.threading.Thread", _SynchronousThread):
            hmh.warm_tile_cache_async()
            tiles = hmh.get_all_tiles_from_chunks()

            # A real fetch happened during warm-up (not deferred) — this
            # second call must be served from the now-warm process cache,
            # not Mongo: corrupting the mirror directly proves it, same
            # technique as test_process_cache_reused_across_calls_on_same_
            # connection above. Stays under the same _patch_mongo context
            # (same mongo object) so the process cache's id(mongo) check
            # still matches — a fresh context would create a new mock and
            # look like a different connection, same as
            # test_process_cache_does_not_leak_across_different_connections.
            test_db["hex_map_tile_chunks"].update_many({}, {"$set": {"tiles.0.terrain": "SHOULD_NOT_APPEAR"}})
            tiles_again = hmh.get_all_tiles_from_chunks()

        assert tiles[0]["terrain"] == "plains"
        assert tiles_again[0]["terrain"] == "plains"

    def test_a_failed_warm_up_does_not_raise_or_crash_the_caller(self, test_db):
        """warm_tile_cache_async runs at import/boot time with nothing to
        catch an exception for it — a transient Mongo error during warm-up
        must never propagate out and must leave the real on-demand fetch
        path (the existing fallback) working normally for the next real
        caller."""
        with patch("helpers.hex_map_helpers.get_all_tiles_from_chunks", side_effect=RuntimeError("boom")), \
             patch("helpers.hex_map_helpers.threading.Thread", _SynchronousThread):
            hmh.warm_tile_cache_async()  # must not raise

        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            tiles = hmh.get_all_tiles_from_chunks()
        assert tiles[0]["terrain"] == "plains"


class _SynchronousThread:
    """Stand-in for threading.Thread that runs the target immediately on
    .start() instead of on a real background thread, so tests can assert
    on warm_tile_cache_async's effect without a sleep/poll loop."""

    def __init__(self, target=None, daemon=None):
        self._target = target

    def start(self):
        self._target()


class TestSharedDiskTileCache:
    """Regression for the 2026-12-07 "recalculating Khanya a second time is
    still slow" follow-up. gunicorn runs 3 separate worker PROCESSES
    (Procfile: --workers=3) — _process_tile_cache is plain in-memory, so
    it's invisible across that process boundary. Worker A paying the full
    ~12s fetch tells workers B and C nothing, and Heroku's router has no
    notion of "which worker is warm" — so whichever one happens to serve
    the next recalculation can pay the exact same cost again, making a
    once-per-actual-change cost look like it recurs on every call. This
    file-backed layer, shared by every worker process on the same dyno,
    is what actually fixes that.

    _SHARED_TILE_CACHE_PATH is off (None) by default and only turned on by
    enable_shared_tile_cache_file (called once from app.py) — every test
    here must restore it to None afterward (via patch.object as a context
    manager, or a manual try/finally), since it's a module-level global
    that would otherwise leak into every other test in this file and this
    module's module docstring's "two unrelated mongomock databases... can
    coincidentally reach the same tile_version number" risk for exactly
    that reason.
    """

    def test_off_by_default_scripts_and_tests_never_touch_disk(self, test_db):
        assert hmh._SHARED_TILE_CACHE_PATH is None
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db):
            hmh.get_all_tiles_from_chunks()
        assert hmh._SHARED_TILE_CACHE_PATH is None  # nothing in this test enabled it

    def test_enable_sets_a_real_path(self, tmp_path):
        target = str(tmp_path / "cache.json")
        try:
            hmh.enable_shared_tile_cache_file(target)
            assert hmh._SHARED_TILE_CACHE_PATH == target
        finally:
            hmh._SHARED_TILE_CACHE_PATH = None

    def test_a_second_process_reads_the_first_processs_fetch_from_disk(self, test_db, tmp_path):
        """Simulates the reported symptom directly: "worker A" does the one
        real Mongo fetch and writes its result to the shared file;
        "worker B" — simulated by resetting _process_tile_cache to empty,
        standing in for a separate process that has never read anything —
        must then read worker A's result straight from disk instead of
        hitting Mongo again."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        cache_path = str(tmp_path / "cache.json")
        with _patch_mongo(test_db), patch.object(hmh, "_SHARED_TILE_CACHE_PATH", cache_path):
            first = hmh.get_all_tiles_from_chunks()  # "worker A"
            assert os.path.exists(cache_path)

            hmh._process_tile_cache["mongo_id"] = None
            hmh._process_tile_cache["version"] = None
            hmh._process_tile_cache["tiles"] = None
            hmh._process_tile_cache["index"] = None

            # Corrupt the Mongo-persisted mirror directly — if "worker B"
            # still hit Mongo instead of the shared disk file, it would see
            # this instead of the real data.
            test_db["hex_map_tile_chunks"].update_many({}, {"$set": {"tiles.0.terrain": "SHOULD_NOT_APPEAR"}})
            second = hmh.get_all_tiles_from_chunks()

        assert first == second
        assert second[0]["terrain"] == "plains"

    def test_stale_disk_cache_is_ignored_and_refreshed(self, test_db, tmp_path):
        """A disk snapshot from an older tile_version must never be served
        once a real write has moved the version on — same freshness
        guarantee as the in-memory cache, just one layer further out."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        cache_path = str(tmp_path / "cache.json")
        with _patch_mongo(test_db), patch.object(hmh, "_SHARED_TILE_CACHE_PATH", cache_path):
            hmh.get_all_tiles_from_chunks()  # writes the current version to disk

            # A write lands (bumps tile_version, keeps the mirror synced via
            # the normal notify_tile_changed path) — standing in for what a
            # sibling worker's own write would look like from here.
            tile = test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})
            test_db["hex_map_tiles"].update_one({"_id": tile["_id"]}, {"$set": {"terrain": "forest"}})
            hmh.notify_tile_changed(tile["_id"])

            hmh._process_tile_cache["mongo_id"] = None
            hmh._process_tile_cache["version"] = None
            hmh._process_tile_cache["tiles"] = None
            hmh._process_tile_cache["index"] = None

            tiles = hmh.get_all_tiles_from_chunks()

        assert tiles[0]["terrain"] == "forest"

    def test_single_tile_patch_writes_through_to_disk(self, test_db, tmp_path):
        """_patch_process_tile_cache must eventually propagate to the
        shared file too (not just the full-fetch path) — answers "can we
        recache when the map is updated": a sibling worker sitting idle
        during a long tick can pick up fresh data without that tick ever
        triggering a full Mongo re-fetch on its own."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        cache_path = str(tmp_path / "cache.json")
        with _patch_mongo(test_db), \
             patch.object(hmh, "_SHARED_TILE_CACHE_PATH", cache_path), \
             patch.object(hmh, "_last_disk_tile_cache_write", 0.0):
            hmh.get_all_tiles_from_chunks()

            tile = test_db["hex_map_tiles"].find_one({"q": 0, "r": 0})
            test_db["hex_map_tiles"].update_one({"_id": tile["_id"]}, {"$set": {"terrain": "forest"}})
            hmh.notify_tile_changed(tile["_id"])

            with open(cache_path, "r", encoding="utf-8") as f:
                on_disk = json_util.loads(f.read())

        assert on_disk["tiles"][0]["terrain"] == "forest"

    def test_rapid_successive_patches_do_not_each_rewrite_disk(self, test_db, tmp_path):
        """Throttle companion to the test above: a tick placing hundreds of
        tiles in a row must not rewrite the whole shared file hundreds of
        times — only the first patch in a burst should actually hit disk."""
        _insert_tile(test_db, 0, 0, terrain="plains")
        cache_path = str(tmp_path / "cache.json")
        write_calls = {"n": 0}
        real_write = hmh._write_disk_tile_cache

        def _spy(version, tiles):
            write_calls["n"] += 1
            real_write(version, tiles)

        with _patch_mongo(test_db), \
             patch.object(hmh, "_SHARED_TILE_CACHE_PATH", cache_path), \
             patch.object(hmh, "_last_disk_tile_cache_write", 0.0), \
             patch("helpers.hex_map_helpers._write_disk_tile_cache", side_effect=_spy):
            hmh.get_all_tiles_from_chunks()  # the initial full fetch's own (unthrottled) write
            write_calls["n"] = 0  # only interested in writes from the patches below

            for i in range(5):
                _insert_tile(test_db, i + 1, 0, terrain="plains")
                tile = test_db["hex_map_tiles"].find_one({"q": i + 1, "r": 0})
                hmh.notify_tile_changed(tile["_id"])

        assert write_calls["n"] == 1

    def test_disabled_when_mongo_fetch_fails_does_not_write_partial_data(self, test_db, tmp_path):
        """A write failure (disk full, permissions, ...) must be swallowed
        — the shared cache is a pure optimization, and a broken one must
        never take down a real request that doesn't even need it to
        succeed."""
        cache_path = str(tmp_path / "does-not-exist" / "cache.json")  # unwritable: parent dir missing
        _insert_tile(test_db, 0, 0, terrain="plains")
        with _patch_mongo(test_db), patch.object(hmh, "_SHARED_TILE_CACHE_PATH", cache_path):
            tiles = hmh.get_all_tiles_from_chunks()  # must not raise
        assert tiles[0]["terrain"] == "plains"
