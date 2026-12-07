"""
Pytest configuration and shared fixtures for the PoA test suite.

This module must be imported before any app code so that environment variables
and the working directory are set correctly before app_core initialises.
"""
import os
import sys

# ---------------------------------------------------------------------------
# Environment setup — must happen before any app import
# ---------------------------------------------------------------------------
_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Add the project root to sys.path so ``import app_core`` etc. work.
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

# Set the working directory to the project root so app_core can find JSON
# schema files at their relative paths (e.g. "json-data/schemas/…").
os.chdir(_project_root)

# Provide dummy values for every env var that app_core or Flask-Discord reads
# at import time.  The values are never used for real network connections in
# tests, but they must be present to avoid KeyError / None-config errors.
#
# CRITICAL: app_core.py calls load_dotenv(override=True) at module import
# time — if the real .env is ever loadable (true for every normal dev/CI
# checkout), that call OVERWRITES the setdefault() below with the real
# production MONGO_URI the moment anything first imports app_core, and
# every test that doesn't perfectly patch every `mongo` reference it
# touches then silently reads/writes the REAL production database. This
# was caught live: two tests in test_tick_atomicity.py called
# _run_tick_guarded without patching helpers.tick_helpers.mongo, and every
# pytest run was flipping the production revert-warning banner on and
# writing to the production tick_status document. Neutralizing
# dotenv.load_dotenv here (the same technique scripts/run_local_tick.py
# already uses for its own safety) makes app_core's load_dotenv() call a
# no-op, so the setdefault() below actually sticks for the rest of the
# process. Must happen before anything could possibly import app_core.
os.environ["MONGO_URI"] = "mongodb://localhost:27017/poa_test"
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DISCORD_CLIENT_ID", "test-client-id")
os.environ.setdefault("DISCORD_CLIENT_SECRET", "test-client-secret")
os.environ.setdefault("DISCORD_REDIRECT_URI", "http://localhost/callback")

import dotenv
dotenv.load_dotenv = lambda *a, **kw: False

# ---------------------------------------------------------------------------
# Regular imports (after path/env are ready)
# ---------------------------------------------------------------------------
import pytest
import mongomock
from unittest.mock import MagicMock
from bson import ObjectId


def _looks_local(uri):
    from urllib.parse import urlparse
    return (urlparse(uri).hostname or "").lower() in ("localhost", "127.0.0.1", "::1")


# ---------------------------------------------------------------------------
# Session-scoped Flask app
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def flask_app():
    """Return the real Flask app in testing mode.

    Session-scoped so app_core is only imported once — importing it triggers
    schema JSON loading and index creation, which are expensive side effects.
    """
    from app_core import app, mongo

    # Last-resort safety net: even with dotenv neutralized above, verify the
    # connection app_core actually ended up with isn't production before any
    # test can run against it. See the MONGO_URI comment above this fixture's
    # module for why this matters — a single test forgetting to patch
    # `mongo` would otherwise read/write the real site's database.
    effective_uri = app.config.get("MONGO_URI") or os.environ.get("MONGO_URI", "")
    if not _looks_local(effective_uri):
        pytest.exit(
            f"SAFETY ABORT: the test suite's MongoClient is not pointed at a "
            f"local database (MONGO_URI={effective_uri!r}, db={mongo.db.name!r}). "
            f"Refusing to run any test against what might be production.",
            returncode=1,
        )

    app.config["TESTING"] = True
    return app


# ---------------------------------------------------------------------------
# Per-test isolated in-memory MongoDB
# ---------------------------------------------------------------------------

@pytest.fixture
def test_db():
    """Provide a fresh, empty mongomock database for each test.

    Each test gets its own MongoClient instance so data never leaks between
    tests.
    """
    client = mongomock.MongoClient()
    db = client["poa_test"]
    yield db
    client.close()


# ---------------------------------------------------------------------------
# Helpers that wire change_helpers to the test database
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_tick_thread_local_caches():
    """Several per-nation-calculation lookups (district_defs, titles,
    undead-horde race check, current session counter) fall back to a
    threading.local cache outside a Flask request context — a real
    optimization for the session tick, which always runs in its own fresh
    background Thread (see field_calculations._district_defs_thread_cache's
    module comment) and so never collides with a previous tick's cached
    data. Pytest, however, runs every test in the SAME OS thread by default,
    with a fresh mongomock db per test — without a reset, one test's cached
    data would silently leak into the next test that calls the same helper
    outside a Flask request context (caught live: test_district_def_synergy_
    parsing.py's courthouse-synergy test started failing once the
    district_defs cache existed, because an earlier test in the same file
    had already cached different courthouse data).
    """
    import calculations.field_calculations as field_calculations
    import helpers.undead_horde_helpers as undead_horde_helpers
    import helpers.trade_route_helpers as trade_route_helpers
    field_calculations._district_defs_thread_cache.by_key = None
    field_calculations._all_titles_thread_cache.title_data = None
    undead_horde_helpers._undead_horde_thread_cache.by_race_id = None
    trade_route_helpers._current_session_thread_cache.value = None
    yield


@pytest.fixture(autouse=True)
def _reset_hex_map_tile_process_cache():
    """helpers.hex_map_helpers.get_all_tiles_from_chunks keeps a process-wide,
    in-memory cache of the full tile list, keyed by id(mongo) + tile_version —
    a real optimization in production, where `mongo` is one long-lived object
    for the process's whole life (see that module's own comment). In this
    test suite, every test's `mongo`/`test_db` is a short-lived object that
    gets garbage collected right after the test, and CPython can and does
    reuse the same memory address for the next one's `id()` — combined with
    every fresh mongomock database starting at tile_version 0, two unrelated
    tests can collide on the exact same cache key, and one would silently
    see the other's cached tile data (this is exactly what broke
    test_nation_passive_expansion_pending_tiles.py once nation_passive_
    expansion_tick started reading tiles through this cache). Reset before
    every test so no test can ever leak tile-cache state into another,
    regardless of id() reuse.
    """
    import helpers.hex_map_helpers as hex_map_helpers
    hex_map_helpers._process_tile_cache["mongo_id"] = None
    hex_map_helpers._process_tile_cache["version"] = None
    hex_map_helpers._process_tile_cache["tiles"] = None
    hex_map_helpers._process_tile_cache["index"] = None
    yield


class _AutoTransactionSession:
    """Default fake pymongo ClientSession for tests: ``with_transaction``
    just calls the callback immediately with ``session=None``. mongomock
    accepts ``session=None`` on every CRUD call (it's the normal default),
    so code that threads a real session through — approve_change,
    revert_change, run_in_transaction_with_retry — actually executes its
    callback under test instead of silently no-op'ing against a bare
    MagicMock (a plain ``MagicMock().with_transaction(callback)`` returns a
    new MagicMock and never calls ``callback`` at all).

    mongomock's own ``start_session()`` raises NotImplementedError, so this
    is also why ``mock_mongo.cx`` can't just be left as an unconfigured
    MagicMock attribute. Not a real transaction — mongomock has no
    multi-document atomicity to simulate — so a test that specifically
    needs retry/failure behavior still overrides ``mock_mongo.cx`` locally
    with its own fake session class (see tests/test_tick_atomicity.py).
    """
    def with_transaction(self, callback):
        return callback(None)


class _FakeSessionContextManager:
    def __init__(self, session):
        self._session = session

    def __enter__(self):
        return self._session

    def __exit__(self, *args):
        return False


@pytest.fixture
def mock_mongo(test_db):
    """A MagicMock whose ``.db`` attribute is the mongomock test database.

    Patching ``helpers.change_helpers.mongo`` with this object redirects all
    database calls in that module to the isolated in-memory database.

    ``.cx.start_session()`` is pre-wired to _AutoTransactionSession (see
    above) so transactional code paths run for real under test by default;
    a test can still override ``mock_mongo.cx`` locally for retry-specific
    scenarios without affecting any other test.
    """
    m = MagicMock()
    m.db = test_db
    m.cx = MagicMock(start_session=MagicMock(
        return_value=_FakeSessionContextManager(_AutoTransactionSession())
    ))
    return m


@pytest.fixture
def fake_category_data(test_db):
    """Minimal ``category_data`` structure backed by mongomock collections.

    Only the collections exercised by the changes helpers are included.
    The schema stubs are enough for the helpers to run without errors when
    ``_calculate_and_attach_fields`` and ``propagate_updates`` are mocked out.
    """
    _empty_schema = {
        "properties": {},
        "external_calculation_requirements": {},
    }
    return {
        "nations": {
            "pluralName": "Nations",
            "singularName": "Nation",
            "database": test_db["nations"],
            "schema": _empty_schema,
        },
        "characters": {
            "pluralName": "Characters",
            "singularName": "Character",
            "database": test_db["characters"],
            "schema": _empty_schema,
        },
        "players": {
            "pluralName": "Players",
            "singularName": "Player",
            "database": test_db["players"],
            "schema": _empty_schema,
        },
        "changes": {
            "pluralName": "Changes",
            "singularName": "Change",
            "database": test_db["changes"],
            "schema": _empty_schema,
        },
        "units": {
            "pluralName": "Units",
            "singularName": "Unit",
            "database": test_db["units"],
            "schema": _empty_schema,
        },
        "mercenaries": {
            "pluralName": "Mercenaries",
            "singularName": "Mercenary",
            "database": test_db["mercenaries"],
            "schema": _empty_schema,
        },
    }
