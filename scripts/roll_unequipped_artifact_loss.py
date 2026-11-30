"""One-off report: for every unequipped artifact owned by a player-controlled
character (i.e. the owning character has a real "player" set -- AI-controlled
characters are skipped), roll a flat 25% chance per artifact.

This mirrors the "owner" convention artifact_loss_tick already uses
(helpers/tick_helpers.py) -- an artifact's owner is the owning character's
_id as a string -- but rolls independently per artifact instead of that
tick's one-roll-per-character-then-pick-one-at-random approach.

REPORT ONLY -- this never writes anything. Any artifact that rolls a hit is
listed for an admin to go update by hand; nothing is touched automatically.

Run from the project root:
  python -m scripts.roll_unequipped_artifact_loss
"""
import random
import sys

from app_core import mongo

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CHANCE = 0.25


def find_rolls():
    """Returns a list of (character, artifact, roll, hit) for every
    unequipped artifact owned by a player-controlled character."""
    rolls = []

    for character in mongo.db.characters.find(
        {"player": {"$nin": [None, ""]}}
    ).sort("name", 1):
        char_id_str = str(character["_id"])
        unequipped_artifacts = list(mongo.db.artifacts.find({
            "owner": char_id_str,
            "equipped": False,
        }).sort("name", 1))
        for artifact in unequipped_artifacts:
            roll = random.random()
            rolls.append((character, artifact, roll, roll <= CHANCE))

    return rolls


def main():
    rolls = find_rolls()
    hits = [r for r in rolls if r[3]]

    print(f"Rolled {len(rolls)} unequipped artifact(s) across player-controlled characters at {CHANCE:.0%} each.\n")

    current_char_id = None
    for character, artifact, roll, hit in rolls:
        if character["_id"] != current_char_id:
            current_char_id = character["_id"]
            print(f"{character.get('name', '?')}:")
        marker = "HIT " if hit else "    "
        print(f"  [{marker}] {artifact.get('name', '?')!r} -- roll {roll:.4f} (needed <= {CHANCE})")

    print(f"\n{len(hits)} artifact(s) rolled a hit -- update these manually:")
    if not hits:
        print("  (none)")
    for character, artifact, roll, _hit in hits:
        print(f"  {artifact.get('name', '?')!r} (owned by {character.get('name', '?')}), roll {roll:.4f}")


if __name__ == "__main__":
    main()
