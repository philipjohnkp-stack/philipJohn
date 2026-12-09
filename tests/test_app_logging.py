import logging
import re
import tempfile
import unittest
from pathlib import Path

from app_logging import (
    LOG_BACKUP_COUNT,
    LOG_CONTEXT,
    MAX_LOG_BYTES,
    configure_logging,
)


class ApplicationLoggingTests(unittest.TestCase):
    def test_structured_logs_include_context_and_redact_credentials_and_tracebacks(self):
        with tempfile.TemporaryDirectory() as directory:
            handler = configure_logging(
                Path(directory),
                debug=True,
                secrets=("actual-secret-password", "azure-secret-api-key"),
            )
            root = logging.getLogger()
            self.addCleanup(root.removeHandler, handler)
            self.addCleanup(handler.close)
            token = LOG_CONTEXT.set({
                "user": "anonymous", "session_id": "1234567890abcdef",
                "action": "email.request", "status": "started",
            })
            self.addCleanup(LOG_CONTEXT.reset, token)
            logger = logging.getLogger("test.audit")
            logger.info(
                "SMTP_APP_PASSWORD=%s",
                "actual-secret-password",
                extra={"action": "email.request", "status": "started"},
            )
            try:
                raise RuntimeError("SMTP auth failed api_key=azure-secret-api-key")
            except RuntimeError:
                logger.exception(
                    "SMTP authentication error",
                    extra={"action": "email.smtp", "status": "failed"},
                )
            handler.flush()
            content = (Path(directory) / "app.log").read_text()
            self.assertIn("user=anonymous session_id=1234567890abcdef", content)
            self.assertIn("action=email.request status=started", content)
            self.assertIn("action=email.smtp status=failed", content)
            self.assertIn("Traceback (most recent call last)", content)
            self.assertIn("[REDACTED]", content)
            self.assertNotIn("actual-secret-password", content)
            self.assertNotIn("azure-secret-api-key", content)
            self.assertRegex(content, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
            self.assertRegex(content, r"\d+ MainThread")

    def test_logs_rotate_after_ten_megabytes(self):
        with tempfile.TemporaryDirectory() as directory:
            handler = configure_logging(Path(directory))
            root = logging.getLogger()
            self.addCleanup(root.removeHandler, handler)
            self.addCleanup(handler.close)
            self.assertEqual(handler.maxBytes, MAX_LOG_BYTES)
            self.assertEqual(handler.backupCount, LOG_BACKUP_COUNT)
            logger = logging.getLogger("test.rotation")
            logger.info("x" * (MAX_LOG_BYTES + 100))
            logger.info("after rollover")
            handler.flush()
            self.assertTrue((Path(directory) / "app.log.1").exists())


if __name__ == "__main__":
    unittest.main()
