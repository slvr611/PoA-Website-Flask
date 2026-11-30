"""
Regression test for a reported gap: players had no way to request that an
artifact they don't currently own be assigned to them.

Root cause: the generic "request a change" flow for data items
(data_item_edit_request in routes/data_item_routes.py) is gated by
gate_item_edit (helpers/visibility_helpers.py), which only lets the item's
current owner (or an admin) reach the edit form at all. A player with no
claim on an artifact could never even open the form that would let them
change its "owner" field, so there was no way to request ownership through
the existing UI.

Fixed by adding a narrow, dedicated claim flow
(artifact_claim_request/artifact_claim_approve) that lets any player submit
an owner-reassignment change request for one of their OWN characters,
without granting them edit access to the artifact's other fields (rarity,
effect_description, modifiers, etc.) the way loosening gate_item_edit would
have.
"""
from unittest.mock import MagicMock, patch
from bson import ObjectId

from routes.data_item_routes import artifact_claim_request, artifact_claim_approve


def _artifact(owner=None):
    return {"_id": ObjectId(), "name": "Old Crown", "owner": owner or "Unknown"}


class TestArtifactClaimRequest:
    def test_requires_login(self, flask_app):
        artifact = _artifact()
        with flask_app.test_request_context(
            "/artifacts/claim/Old Crown/request", method="POST", data={}
        ):
            with patch("routes.data_item_routes.g") as mock_g, \
                 patch("routes.data_item_routes.get_data_on_item", return_value=(None, None, artifact)):
                mock_g.user = None
                resp = artifact_claim_request("Old Crown")

            from flask import get_flashed_messages
            assert "logged in" in get_flashed_messages()[0]
        assert resp.status_code == 302

    def test_rejects_a_character_the_player_does_not_own(self, flask_app):
        artifact = _artifact()
        other_char_id = ObjectId()
        mock_mongo = MagicMock()
        mock_mongo.db.players.find_one.return_value = {"_id": ObjectId()}
        mock_mongo.db.characters.find_one.return_value = None  # not this player's character

        with flask_app.test_request_context(
            "/artifacts/claim/Old Crown/request",
            method="POST", data={"character_id": str(other_char_id), "reason": "gimme"},
        ):
            with patch("routes.data_item_routes.g") as mock_g, \
                 patch("routes.data_item_routes.get_data_on_item", return_value=(None, None, artifact)), \
                 patch("routes.data_item_routes.mongo", mock_mongo), \
                 patch("routes.data_item_routes.request_change") as mock_request_change:
                mock_g.user = {"id": "player1", "is_admin": False}
                artifact_claim_request("Old Crown")

            mock_request_change.assert_not_called()
            from flask import get_flashed_messages
            assert "your own characters" in get_flashed_messages()[0]

    def test_creates_an_update_change_request_for_the_players_own_character(self, flask_app):
        artifact = _artifact()
        char_id = ObjectId()
        player_id = ObjectId()
        mock_mongo = MagicMock()
        mock_mongo.db.players.find_one.return_value = {"_id": player_id}
        mock_mongo.db.characters.find_one.return_value = {"_id": char_id, "name": "Aria"}

        with flask_app.test_request_context(
            "/artifacts/claim/Old Crown/request",
            method="POST", data={"character_id": str(char_id), "reason": "found it fair and square"},
        ):
            with patch("routes.data_item_routes.g") as mock_g, \
                 patch("routes.data_item_routes.get_data_on_item", return_value=(None, None, artifact)), \
                 patch("routes.data_item_routes.mongo", mock_mongo), \
                 patch("routes.data_item_routes.request_change", return_value=42) as mock_request_change, \
                 patch("routes.data_item_routes.approve_change") as mock_approve_change:
                mock_g.user = {"id": "player1", "is_admin": False}
                resp = artifact_claim_request("Old Crown")

            mock_approve_change.assert_not_called()
            mock_request_change.assert_called_once()
            kwargs = mock_request_change.call_args.kwargs
            assert kwargs["data_type"] == "artifacts"
            assert kwargs["item_id"] == artifact["_id"]
            assert kwargs["change_type"] == "Update"
            assert kwargs["after_data"]["owner"] == str(char_id)
            assert "found it fair and square" in kwargs["reason"]

            from flask import get_flashed_messages
            assert "#42" in get_flashed_messages()[0]
        assert resp.status_code == 302
        assert resp.location == "/artifacts/item/Old Crown"


class TestArtifactClaimApprove:
    def test_invalid_character_flashes_error_without_creating_a_change(self, flask_app):
        artifact = _artifact()

        with flask_app.test_request_context(
            "/artifacts/claim/Old Crown/save",
            method="POST", data={"character_id": "not-an-object-id", "reason": "r"},
        ):
            with patch("routes.data_item_routes.g") as mock_g, \
                 patch("routes.data_item_routes.get_data_on_item", return_value=(None, None, artifact)), \
                 patch("routes.data_item_routes.request_change") as mock_request_change:
                mock_g.user = {"id": "admin1", "is_admin": True}
                artifact_claim_approve.__wrapped__("Old Crown")

            mock_request_change.assert_not_called()
            from flask import get_flashed_messages
            assert "valid character" in get_flashed_messages()[0]

    def test_assigns_ownership_immediately(self, flask_app):
        artifact = _artifact()
        char_id = ObjectId()
        mock_mongo = MagicMock()
        mock_mongo.db.characters.find_one.return_value = {"_id": char_id, "name": "Borin"}

        with flask_app.test_request_context(
            "/artifacts/claim/Old Crown/save",
            method="POST", data={"character_id": str(char_id), "reason": "admin grant"},
        ):
            with patch("routes.data_item_routes.g") as mock_g, \
                 patch("routes.data_item_routes.get_data_on_item", return_value=(None, None, artifact)), \
                 patch("routes.data_item_routes.mongo", mock_mongo), \
                 patch("routes.data_item_routes.request_change", return_value=7) as mock_request_change, \
                 patch("routes.data_item_routes.approve_change") as mock_approve_change:
                mock_g.user = {"id": "admin1", "is_admin": True}
                resp = artifact_claim_approve.__wrapped__("Old Crown")

            mock_request_change.assert_called_once()
            assert mock_request_change.call_args.kwargs["after_data"]["owner"] == str(char_id)
            mock_approve_change.assert_called_once_with(7)

            from flask import get_flashed_messages
            assert "#7" in get_flashed_messages()[0]
            assert "approved" in get_flashed_messages()[0]
        assert resp.status_code == 302
