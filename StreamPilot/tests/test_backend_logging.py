import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch


BACKEND_PATH = Path(__file__).parents[1] / "StreamPilot.py"
SPEC = importlib.util.spec_from_file_location("streampilot_backend", BACKEND_PATH)
backend = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backend)


class BackendLoggingTests(unittest.TestCase):
    def test_browser_cookies_are_used_only_for_youtube_requests(self):
        succeeded = subprocess.CompletedProcess(args=[], returncode=0, stdout="{}", stderr="")
        with patch.dict(
            backend.os.environ,
            {
                "HOST": "100.70.115.46",
                "YTDLP_COOKIES_FROM_BROWSER": "chrome",
            },
        ):
            with patch.object(backend.subprocess, "run", return_value=succeeded) as run:
                backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-youtube-cookies",
                )
                youtube_command = run.call_args.args[0]
                backend.run_yt_dlp(
                    "https://example.com/video",
                    [],
                    "request-no-cookies",
                )
                other_command = run.call_args.args[0]

        self.assertIn("--cookies-from-browser", youtube_command)
        self.assertIn("chrome", youtube_command)
        self.assertNotIn("--cookies-from-browser", other_command)

    def test_browser_cookies_reject_public_bind_addresses(self):
        with patch.dict(backend.os.environ, {"YTDLP_COOKIES_FROM_BROWSER": "chrome"}):
            with self.assertRaisesRegex(RuntimeError, "requires HOST"):
                backend.validate_browser_cookie_configuration("0.0.0.0")
            with self.assertRaisesRegex(RuntimeError, "requires HOST"):
                backend.validate_browser_cookie_configuration("8.8.8.8")
            backend.validate_browser_cookie_configuration("100.70.115.46")

    def test_primary_success_skips_android_fallback(self):
        succeeded = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"id": "public-id"}',
            stderr="[debug] yt-dlp version test",
        )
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
        self.assertEqual(json.loads(result.stdout)["id"], "public-id")
        self.assertEqual(run.call_count, 1)
        self.assertIn("--verbose", run.call_args_list[0].args[0])
        self.assertIn("primary_extraction_succeeded", event_names)
        self.assertNotIn("android_fallback_started", event_names)
        self.assertEqual(events[-1]["status"], "success")

    def test_fallback_retries_log_sanitized_attempt_details(self):
        proxy = "http://secret-user:secret-password@proxy.example:1234"
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=(
                "ERROR: Failed to extract any player response "
                "at https://youtube.com/watch?v=private-id "
                "Authorization: Bearer secret-token"
            ),
            stderr="\n".join(
                [
                    "[debug] [youtube] Extracting URL: https://www.youtube.com/watch?v=private-id",
                    "[debug] Requesting https://youtubei.googleapis.com/youtubei/v1/player?key=secret-key",
                    "[debug] Proxy map: https://proxy-user:proxy-password@proxy.example:1234",
                    "[debug] Request headers: Authorization: Bearer secret-token",
                    "[debug] HTTP Error 403 for https://youtube.com/watch?v=private-id&token=secret",
                    "[debug] [youtube] Retrieved a gvs PO Token for mweb client",
                    "[debug] [youtube] Generated POT: secret-po-token",
                ]
            ),
        )
        with patch.dict(backend.os.environ, {"YTDLP_PROXY": proxy}):
            with patch.object(backend, "POT_PROVIDER_READY", True):
                with patch.object(
                    backend.subprocess, "run", side_effect=[failed, failed, failed, failed, failed]
                ) as run:
                    with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                        result = backend.run_yt_dlp(
                            "https://www.youtube.com/watch?v=private-id",
                            [],
                            "request-123",
                        )

        events = [json.loads(record.getMessage()) for record in captured.records]
        event_names = [event["event"] for event in events]
        self.assertEqual(result.returncode, 1)
        self.assertEqual(run.call_count, 5)
        self.assertIn("primary_extraction_failed", event_names)
        self.assertIn("android_fallback_started", event_names)
        self.assertIn("android_fallback_failed", event_names)
        self.assertIn("mweb_fallback_started", event_names)
        self.assertIn("mweb_fallback_failed", event_names)
        self.assertIn("ios_fallback_started", event_names)
        self.assertIn("ios_fallback_failed", event_names)
        self.assertIn("web_safari_fallback_started", event_names)
        self.assertIn("web_safari_fallback_failed", event_names)
        primary_start = next(event for event in events if event["event"] == "primary_extraction_started")
        android_start = next(event for event in events if event["event"] == "android_fallback_started")
        mweb_start = next(event for event in events if event["event"] == "mweb_fallback_started")
        self.assertEqual(primary_start["player_client"], "default")
        self.assertEqual(android_start["player_client"], "android")
        self.assertEqual(mweb_start["player_client"], "mweb")
        self.assertTrue(primary_start["pot_provider_http_server_ready"])
        self.assertTrue(
            any(
                "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416" in argument
                for argument in run.call_args_list[4].args[0]
            )
        )
        self.assertTrue(
            any(
                "youtube:player_client=web_safari" in argument
                for argument in run.call_args_list[4].args[0]
            )
        )
        self.assertIn("--remote-components", run.call_args_list[4].args[0])
        self.assertEqual(events[-1]["status"], "failure")
        self.assertEqual(events[-1]["error_category"], "http_403")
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
            "secret-key",
            "proxy-user",
            "proxy-password",
            "token=secret",
            "secret-po-token",
            "https://www.youtube.com/watch",
        ):
            self.assertNotIn(sensitive_value, log_output)
        failed_event = next(event for event in events if event["event"] == "primary_extraction_failed")
        self.assertIn("Failed to extract any player response", failed_event["error_detail"])
        self.assertTrue(
            any(
                "Retrieved a gvs PO Token for mweb client" in line
                for line in failed_event["verbose_diagnostics"]
            )
        )
        self.assertTrue(
            any("youtubei.googleapis.com/[redacted]" in line for line in failed_event["verbose_diagnostics"])
        )

    def test_ios_is_tried_if_android_and_mweb_cannot_extract_a_player_response(self):
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="ERROR: Failed to extract any player response",
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"id": "public-id"}',
            stderr="",
        )
        with patch.object(backend.subprocess, "run", side_effect=[failed, failed, failed, succeeded]) as run:
            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                result = backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-ios-fallback",
                )

        events = [json.loads(record.getMessage()) for record in captured.records]
        event_names = [event["event"] for event in events]
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_count, 4)
        self.assertIn("ios_fallback_started", event_names)
        self.assertIn("ios_fallback_succeeded", event_names)
        self.assertIn(
            "youtube:player_client=ios",
            run.call_args_list[-1].args[0],
        )
        self.assertEqual(events[-1]["status"], "success")

    def test_youtube_http_403_retries_with_an_alternate_client(self):
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="ERROR: HTTP Error 403: Forbidden",
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"id": "public-id"}',
            stderr="",
        )
        with patch.object(backend.subprocess, "run", side_effect=[failed, succeeded]) as run:
            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                result = backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-403-fallback",
                )

        events = [json.loads(record.getMessage()) for record in captured.records]
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_count, 2)
        self.assertIn("youtube:player_client=android", run.call_args_list[1].args[0])
        self.assertEqual(events[-1]["status"], "success")

    def test_web_safari_recovers_after_other_clients_fail(self):
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="ERROR: Failed to extract any player response",
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"id": "public-id"}',
            stderr="",
        )
        with patch.object(
            backend.subprocess, "run", side_effect=[failed, failed, failed, failed, succeeded]
        ) as run:
            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                result = backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-web-safari-fallback",
                )

        events = [json.loads(record.getMessage()) for record in captured.records]
        self.assertEqual(result.returncode, 0)
        self.assertEqual(run.call_count, 5)
        self.assertIn("web_safari_fallback_succeeded", [event["event"] for event in events])
        command = run.call_args_list[-1].args[0]
        self.assertIn("youtube:player_client=web_safari", command)
        self.assertIn("--remote-components", command)
        self.assertIn("ejs:github", command)

    def test_youtube_rate_limit_does_not_trigger_more_requests(self):
        rate_limited = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="ERROR: HTTP Error 429: Too Many Requests",
            stderr="",
        )
        with patch.object(backend.subprocess, "run", return_value=rate_limited) as run:
            with self.assertLogs(backend.LOGGER, level="INFO"):
                result = backend.run_yt_dlp(
                    "https://www.youtube.com/watch?v=public-id",
                    [],
                    "request-429-no-retry",
                )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(run.call_count, 1)

    def test_process_start_errors_are_logged_and_returned(self):
        with patch.object(backend.subprocess, "run", side_effect=OSError("runtime unavailable")):
            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                result = backend.run_yt_dlp(
                    "https://example.com/video",
                    [],
                    "request-process-start-error",
                )

        events = [json.loads(record.getMessage()) for record in captured.records]
        self.assertEqual(result.returncode, 127)
        self.assertEqual(events[-1]["error_category"], "process_start_error")
        self.assertIn("Could not start yt-dlp", events[-1]["error_detail"])

    def test_pot_http_server_starts_and_waits_for_ping(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            server_home = Path(temp_dir)
            (server_home / "src").mkdir()
            (server_home / "node_modules").mkdir()
            (server_home / "src" / "main.ts").touch()

            process = Mock()
            process.poll.return_value = None
            response = Mock(status=200)
            response.read.return_value = b'{"version":"2.0.2"}'
            connection = MagicMock()
            connection.__enter__.return_value = connection
            connection.getresponse.return_value = response
            with patch.object(backend, "POT_PROVIDER_HOME", server_home):
                with patch.object(backend.shutil, "which", return_value="deno"):
                    with patch.object(backend.subprocess, "Popen", return_value=process) as popen:
                        with patch.object(
                            backend.http.client, "HTTPConnection", return_value=connection
                        ):
                            with self.assertLogs(backend.LOGGER, level="INFO") as captured:
                                started = backend.start_pot_provider()

        self.assertIs(started, process)
        command = popen.call_args.args[0]
        self.assertIn(str(server_home / "src" / "main.ts"), command)
        self.assertEqual(command[-2:], ["--host", "127.0.0.1"])
        self.assertIn("pot_provider_ready", captured.output[0])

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
