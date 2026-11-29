"""
Regression test for app_core.send_backup_email's SMTP timeout.

Context: backup_mongodb() (called synchronously by every tick, plus the
manual "Backup Database" admin action) reads the whole backup zip into
memory as a MIME attachment, then sent it via smtplib.SMTP with no timeout
at all. A stalled handshake with the mail server would block that call
forever -- and since backup/restore/tick all run in a detached background
Thread rather than inline in an HTTP request, gunicorn's --timeout never
applies to kill it, so the thread (and the attachment it's holding) stays
pinned in memory until the dyno is manually restarted.
"""
import os
import smtplib
import tempfile
from unittest.mock import patch, MagicMock

import app_core


def _make_attachment(tmp_path):
    path = os.path.join(tmp_path, "backup.zip")
    with open(path, "wb") as f:
        f.write(b"fake zip contents")
    return path


def test_smtp_client_is_constructed_with_a_timeout(tmp_path):
    attachment_path = _make_attachment(str(tmp_path))

    env = {
        "EMAIL_FROM": "from@example.com",
        "EMAIL_TO": "to@example.com",
        "EMAIL_PASSWORD": "secret",
        "SMTP_SERVER": "smtp.example.com",
        "SMTP_PORT": "587",
    }

    fake_server = MagicMock()
    fake_server.__enter__.return_value = fake_server

    with patch.dict(os.environ, env, clear=False), \
         patch.object(smtplib, "SMTP", return_value=fake_server) as fake_smtp_cls:
        success, message = app_core.send_backup_email(attachment_path, "pathofages", "20261128_000000")

    assert success is True, message
    assert fake_smtp_cls.call_count == 1
    _, kwargs = fake_smtp_cls.call_args
    assert kwargs.get("timeout") == 30


def test_a_hung_connection_times_out_instead_of_blocking_forever(tmp_path):
    attachment_path = _make_attachment(str(tmp_path))

    env = {
        "EMAIL_FROM": "from@example.com",
        "EMAIL_TO": "to@example.com",
        "EMAIL_PASSWORD": "secret",
    }

    def _raise_timeout(*args, **kwargs):
        assert kwargs.get("timeout") == 30
        raise smtplib.SMTPConnectError(421, "simulated stalled connection")

    with patch.dict(os.environ, env, clear=False), \
         patch.object(smtplib, "SMTP", side_effect=_raise_timeout):
        success, message = app_core.send_backup_email(attachment_path, "pathofages", "20261128_000000")

    assert success is False
    assert "simulated stalled connection" in message
