import os
from app_core import app, mongo, discord, category_data, json_data
from routes import register_routes
from flask import request, redirect
from helpers.change_helpers import start_propagation_outbox_worker
from helpers.ai_review_helpers import start_ai_review_worker
from helpers.hex_map_helpers import warm_tile_cache_async, enable_shared_tile_cache_file

register_routes(app, mongo, discord)

# Started here (not at change_helpers'/ai_review_helpers'/hex_map_helpers'
# own import time) so scripts, tests, and migrations that import those
# modules directly never spawn a persistent polling thread or touch disk
# for the tile cache file — see start_propagation_outbox_worker's and
# enable_shared_tile_cache_file's own docstrings. gunicorn (Procfile:
# --workers=3) imports this module once per worker process, so each runs
# once per worker; idempotent per-process.
#
# enable_shared_tile_cache_file before warm_tile_cache_async so the
# warm-up fetch itself also populates the shared file — all 3 workers'
# warm-ups race to do the same fetch at boot, but only the first to finish
# actually matters; the other two will find the file already warm.
start_propagation_outbox_worker()
start_ai_review_worker()
enable_shared_tile_cache_file()
warm_tile_cache_async()

@app.before_request
def before_request():
    if not request.is_secure and not app.debug:
        url = request.url.replace("http://", "https://", 1)
        return redirect(url, code=301)

if __name__ == "__main__":
    # Only reached when running `python app.py` directly (local dev) —
    # production serves `app` via gunicorn (see Procfile), which imports
    # this module without executing this block at all, so app.debug there
    # is Flask's own safe default (False) regardless of this flag. Debug
    # mode defaults OFF here too and must be opted into explicitly, since
    # Werkzeug's interactive debugger is a real remote-code-execution risk
    # if this script is ever run somewhere reachable from the internet.
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
