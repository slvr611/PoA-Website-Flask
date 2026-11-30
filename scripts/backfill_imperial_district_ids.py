"""One-off backfill for nations whose imperial_district predates two related
fixes to the nation edit form/pipeline (2026-11-29):

  1. templates/nation_owner.html never rendered imperial_district's hidden
     `item_id` field, so its `_id` was silently dropped on every save.
  2. helpers/change_helpers.py's _normalize_item_ids/_ensure_item_ids only
     ever handled dicts found INSIDE a list (districts, cities) -- never a
     standalone dict like imperial_district -- so even with the template
     fixed, nothing would have assigned it a fresh id either.
  3. routes/nation_routes.py never ran imperial_district's `upgrades` field
     through the same JSON-string -> list parsing districts get, so it was
     saved to the DB as the literal string "[]" instead of an empty list.

Without a stable _id, a placed imperial district can never be matched back
to its map tile (routes/hex_map_routes.py's _sync_district_node compares
nation.imperial_district._id against the tile's district.id) -- so it never
properly "registers" on the hex map. This finds every nation with an
imperial_district that has a type set but is missing either fix, and
backfills them: a fresh _id where one is missing, and `upgrades` parsed from
its JSON string into a real list.

Going forward, both fixes above mean a normal nation-edit save keeps this
correct on its own -- this script only needs to run once, for data that
predates the fix.

SAFE BY DEFAULT: dry run only, no writes, unless run with --apply.

Run from the project root:
  python -m scripts.backfill_imperial_district_ids            # preview only
  python -m scripts.backfill_imperial_district_ids --apply     # writes for real
"""
import argparse
import json
import sys
import uuid

from app_core import mongo
from helpers.change_helpers import system_request_change, system_approve_change

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def find_candidates():
    """Returns a list of {"nation", "new_id_assigned", "old_upgrades",
    "new_upgrades"} for every nation needing a backfill."""
    candidates = []
    for nation in mongo.db.nations.find({"imperial_district.type": {"$nin": [None, ""]}}):
        imp = nation.get("imperial_district") or {}
        if not isinstance(imp, dict):
            continue

        needs_id = not imp.get("_id")
        old_upgrades = imp.get("upgrades")
        needs_upgrades_fix = isinstance(old_upgrades, str)
        if not needs_id and not needs_upgrades_fix:
            continue

        new_upgrades = old_upgrades
        if needs_upgrades_fix:
            try:
                new_upgrades = json.loads(old_upgrades)
                if not isinstance(new_upgrades, list):
                    new_upgrades = []
            except (json.JSONDecodeError, TypeError):
                new_upgrades = []

        candidates.append({
            "nation": nation,
            "needs_id": needs_id,
            "old_upgrades": old_upgrades,
            "new_upgrades": new_upgrades,
        })
    return candidates


def main(apply: bool):
    candidates = find_candidates()

    print(f"Nations needing an imperial_district backfill: {len(candidates)}")
    for entry in candidates:
        nation = entry["nation"]
        imp = nation.get("imperial_district") or {}
        bits = []
        if entry["needs_id"]:
            bits.append("missing _id")
        if isinstance(entry["old_upgrades"], str):
            bits.append(f"upgrades is a string {entry['old_upgrades']!r} -> {entry['new_upgrades']!r}")
        print(f"  {nation.get('name', '?')}: type={imp.get('type', '?')!r} -- {', '.join(bits)}")

    if not apply:
        print("\nDRY RUN -- no changes written. Re-run with --apply to commit.")
        return

    print("\nAPPLYING -- writing changes now...")
    written = 0
    for entry in candidates:
        nation = entry["nation"]
        imp = dict(nation.get("imperial_district") or {})
        if entry["needs_id"]:
            imp["_id"] = uuid.uuid4().hex[:8]
        imp["upgrades"] = entry["new_upgrades"]

        change_id = system_request_change(
            data_type="nations",
            item_id=nation["_id"],
            change_type="Update",
            before_data=nation,
            after_data={**nation, "imperial_district": imp},
            reason="Imperial district backfill: stable _id / upgrades list",
        )
        ok = change_id is not None and system_approve_change(change_id)
        if not ok:
            print(f"  FAILED to update {nation.get('name', '?')!r}")
            continue
        written += 1

    print(f"\nDone. {written}/{len(candidates)} nations updated.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Actually write changes (default: dry run)")
    args = parser.parse_args()
    main(apply=args.apply)
