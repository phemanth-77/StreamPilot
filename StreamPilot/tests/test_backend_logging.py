import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch


BACKEND_PATH = Path(__file__).parents[1] / "StreamPilot.py"
SPEC = importlib.util.spec_from_file_location("streampilot_backend", BACKEND_PATH)
backend = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backend)


class BackendLoggingTests(unittest.TestCase):
    def test_primary_success_skips_android_fallback(self):
        succeeded = subprocess.CompletedProcess(args=[], returncode=0, stdout="{}")
        with patch.object(backend.subprocess, "run", return_value=succeeded) as run:
            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                result = backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-success",
                )

        events = [json.loads(record.getMessage()) for record in captured.records]
        event_names = [event["event"] for event in events]
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_count, 1)
        self.assertIn("primary_extraction_succeeded", event_names)
        self.assertNotIn("android_fallback_started", event_names)
        self.assertEqual(events[-1]["status"], "success")

    def test_android_retry_logs_sanitized_attempt_details(self):
        proxy = "http://secret-user:secret-password@proxy.example:1234"
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=(
                "ERROR: Failed to extract any player response "
                "at https://youtube.com/watch?v=private-id "
                "Authorization: Bearer secret-token"
            ),
        )
        with patch.dict(backend.os.environ, {"YTDLP_PROXY": proxy}):
            with patch.object(backend.subprocess, "run", side_effect=[failed, failed]) as run:
                with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                    result = backend.run_yt_dlp(
                        "https://www.youtube.com/watch?v=private-id",
                        [],
                        "request-123",
                    )

        events = [json.loads(record.getMessage()) for record in captured.records]
        event_names = [event["event"] for event in events]
        self.assertEqual(result.returncode, 1)
        self.assertEqual(run.call_count, 2)
        self.assertIn("primary_extraction_failed", event_names)
        self.assertIn("android_fallback_started", event_names)
        self.assertIn("android_fallback_failed", event_names)
        self.assertEqual(events[-1]["status"], "failure")
        self.assertEqual(events[-1]["error_category"], "player_response_unavailable")
        self.assertTrue(events[-1]["proxy_configured"])
        self.assertTrue(events[-1]["proxy_used"])

        log_output = "\n".join(record.getMessage() for record in captured.records)
        for sensitive_value in (
            proxy,
            "secret-user",
            "secret-password",
            "proxy.example",
            "private-id",
            "secret-token",
        ):
            self.assertNotIn(sensitive_value, log_output)
        failed_event = next(event for event in events if event["event"] == "primary_extraction_failed")
        self.assertIn("player response", failed_event["error_detail"])

    def test_timeout_is_logged_without_command_arguments(self):
        proxy = "http://secret-user:secret-password@proxy.example:1234"
        timeout = subprocess.TimeoutExpired(["yt-dlp", "--proxy", proxy], 600)
        with patch.dict(backend.os.environ, {"YTDLP_PROXY": proxy}):
            with patch.object(backend.subprocess, "run", side_effect=timeout):
                with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                    result = backend.run_yt_dlp(
                        "https://www.youtube.com/watch?v=private-id",
                        [],
                        "request-timeout",
                    )

        events = [json.loads(record.getMessage()) for record in captured.records]
        self.assertEqual(result.returncode, 124)
        self.assertEqual(events[-1]["error_category"], "timeout")
        log_output = "\n".join(record.getMessage() for record in captured.records)
        self.assertNotIn(proxy, log_output)
        self.assertNotIn("private-id", log_output)


if __name__ == "__main__":
    unittest.main()
