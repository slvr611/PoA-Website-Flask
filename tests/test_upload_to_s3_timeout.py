"""
Regression test for app_core.upload_to_s3's S3 upload watchdog.

Context: archive_old_changes() (helpers/archive_helpers.py) calls this
unconditionally from inside the tick's detached background thread, with no
heartbeat step of its own around the upload itself. boto3's own
connect_timeout/read_timeout (set inside upload_to_s3) only bound a single
socket operation -- a 2026-12-09 incident found a tick stuck for 10+ hours
inside s3_client.upload_file() despite those bounds, almost certainly a
stuck worker thread/future inside its multipart TransferManager rather than
a plain socket read. upload_to_s3 now runs upload_file in its own thread and
gives up on the OUTER call after _S3_UPLOAD_TIMEOUT_SECONDS regardless of
what that inner thread is doing, so a genuinely-forever hang fails cleanly
instead of pinning the tick (and the tick_status.running lock it holds)
indefinitely.
"""
import os
import time
from unittest.mock import patch, MagicMock

import app_core


_ENV = {
    "S3_BUCKET_NAME": "test-bucket",
    "AWS_ACCESS_KEY_ID": "test-key",
    "AWS_SECRET_ACCESS_KEY": "test-secret",
}


def test_fast_upload_still_succeeds(tmp_path):
    file_path = tmp_path / "f.txt"
    file_path.write_text("hello")

    fake_client = MagicMock()
    with patch.dict(os.environ, _ENV, clear=False), \
         patch.object(app_core.boto3, "client", return_value=fake_client):
        success, message = app_core.upload_to_s3(str(file_path), "backups/f.txt")

    assert success is True, message
    fake_client.upload_file.assert_called_once_with(str(file_path), "test-bucket", "backups/f.txt")


def test_a_hung_upload_times_out_instead_of_blocking_forever(tmp_path):
    file_path = tmp_path / "f.txt"
    file_path.write_text("hello")

    def _hang(*args, **kwargs):
        # Longer than the shrunk timeout below, but short enough not to
        # noticeably delay the test suite's own process exit (the leaked
        # worker thread this creates is a non-daemon thread, so interpreter
        # shutdown waits for it -- exactly mirroring the accepted real-world
        # trade-off: the stuck upload thread itself keeps running, but the
        # caller is no longer blocked on it).
        time.sleep(0.3)

    fake_client = MagicMock()
    fake_client.upload_file.side_effect = _hang

    with patch.dict(os.environ, _ENV, clear=False), \
         patch.object(app_core.boto3, "client", return_value=fake_client), \
         patch.object(app_core, "_S3_UPLOAD_TIMEOUT_SECONDS", 0.05):
        start = time.monotonic()
        success, message = app_core.upload_to_s3(str(file_path), "backups/f.txt")
        elapsed = time.monotonic() - start

    assert success is False
    assert "did not finish within" in message
    assert elapsed < 2, "upload_to_s3 should return promptly instead of waiting for the stuck thread"
