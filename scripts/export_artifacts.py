"""
Export all artifacts and their name, quality (rarity), owner, and effects to
a CSV file.
Run from the project root: python scripts/export_artifacts.py
"""

import csv
import os
from pymongo import MongoClient

MONGO_URI = os.getenv("MONGO_URI")
if not MONGO_URI:
    from dotenv import load_dotenv
    load_dotenv(override=True)
    MONGO_URI = os.getenv("MONGO_URI")

client = MongoClient(MONGO_URI)
db = client["PoAWebsiteFlask"]

artifacts = list(db.artifacts.find(
    {},
    {"name": 1, "rarity": 1, "owner": 1, "effect_description": 1},
).sort("name", 1))

# Batch-resolve every referenced owner id to a character name in one query,
# rather than one find_one per artifact.
owner_ids = {a["owner"] for a in artifacts if a.get("owner") and a["owner"] not in ("None", "Unknown")}
owner_names = {}
if owner_ids:
    from bson import ObjectId
    valid_ids = []
    for oid in owner_ids:
        try:
            valid_ids.append(ObjectId(oid))
        except Exception:
            continue
    for character in db.characters.find({"_id": {"$in": valid_ids}}, {"name": 1}):
        owner_names[str(character["_id"])] = character["name"]

OUTPUT_FILE = "artifacts_export.csv"

with open(OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
    writer = csv.writer(f)
    writer.writerow(["Name", "Quality", "Owner", "Effects"])

    for artifact in artifacts:
        name = artifact.get("name", "(unnamed)")
        quality = artifact.get("rarity", "")
        owner_id = artifact.get("owner")
        owner_name = owner_names.get(owner_id, "Unknown") if owner_id else "Unknown"
        effects = artifact.get("effect_description", "")
        writer.writerow([name, quality, owner_name, effects])

print(f"Exported {len(artifacts)} artifacts to {OUTPUT_FILE}")
